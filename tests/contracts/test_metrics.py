"""Operating figures: useful to the operator, never public, and without anyone's data."""
from dataclasses import replace
from functools import partial
import socket
import urllib.request
from unittest.mock import patch

from starlette.testclient import TestClient

from graphmind.errors import ProviderUnavailableError
from graphmind.metrics import Metrics
from graphmind.product_server import create_product_server
from graphmind.shared_state import RateLimit
from tests.contracts.test_app_isolation import CALLERS, QUESTION, IsolationCase
from tests.support.identity import FakeAuthority


class MetricsTests(IsolationCase):
    def setUp(self):
        super().setUp()
        authority = FakeAuthority()
        authority.valid_tokens = dict(CALLERS)
        # A fixed clock, so that a test cannot straddle two minutes.
        with patch("graphmind.product_server.RateLimit", partial(RateLimit, clock=lambda: 1230.0)):
            _, self.asgi = create_product_server(replace(self.settings, caller_requests_per_minute=6), self.app,
                                                 authority=authority)
        self.client = TestClient(self.asgi, base_url=self.settings.public_base_url)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def call(self, method, path, token="red-token", **options):
        return self.client.request(method, path, headers={"Authorization": f"Bearer {token}"}, **options)

    def value(self, name, **labels):
        return self.asgi.metrics.registry.get_sample_value(name, labels)

    def test_requests_answers_and_documents_are_counted(self):
        self.assertEqual(self.call("POST", "/v1/answer", json={"question": QUESTION}).status_code, 200)
        self.call("GET", f"/v1/documents/{self.documents['red']}")
        self.call("GET", "/v1/documents/missing")
        self.assertEqual(self.value("graphmind_answers_total", outcome="answer"), 1)
        self.assertEqual(self.value("graphmind_answer_seconds_count"), 1)
        self.assertEqual(sum(self.value("graphmind_sentences_total", support=item) or 0
                             for item in ("supported", "unsupported", "unchecked")), 1)
        for status, count in (("200", 1), ("404", 1)):
            self.assertEqual(self.value("graphmind_requests_total", route="/v1/documents/{id}", method="GET",
                                        status=status), count)
        self.assertEqual(self.value("graphmind_documents", status="ready"), 5)
        self.assertEqual(self.value("graphmind_documents", status="processing"), 0)

    def test_failures_and_refusals_are_counted(self):
        with patch.object(self.app.answers.provider, "answer", side_effect=ProviderUnavailableError("down")):
            for _ in range(8):
                self.call("POST", "/v1/answer", json={"question": QUESTION})
        self.assertEqual(self.value("graphmind_answers_total", outcome="error"), 6)
        self.assertEqual(self.value("graphmind_requests_total", route="/v1/answer", method="POST", status="429"), 2)

    def test_the_figures_hold_nobodys_data(self):
        self.call("POST", "/v1/answer", json={"question": QUESTION})
        self.call("GET", "/v1/documents/" + self.documents["red"])
        self.call("GET", "/secret-path")
        text = self.asgi.metrics.text()
        for private in ("zephyr", "ORCHID", "codes.txt", "collection-red", "app-red", "secret-path",
                        self.documents["red"], "example.test"):
            self.assertNotIn(private, text)

    def test_the_public_server_has_no_figures_page(self):
        for path in ("/metrics", "/v1/metrics"):
            for token in ("admin-token", "red-token"):
                response = self.call("GET", path, token)
                self.assertEqual(response.status_code, 404)
                self.assertNotIn("graphmind_", response.text)

    def test_the_figures_are_served_to_this_computer_only(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        stop = self.asgi.metrics.serve(port)
        self.addCleanup(stop)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics") as response:
            self.assertIn(b"graphmind_requests_total", response.read())
        others = {item[4][0] for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)} - {"127.0.0.1"}
        for address in others:
            with self.subTest(), socket.socket() as outside:
                outside.settimeout(1)
                self.assertNotEqual(outside.connect_ex((address, port)), 0)

    def test_a_failing_database_does_not_break_the_page(self):
        metrics = Metrics(library=object())
        self.assertIn("graphmind_answers_total", metrics.text())
