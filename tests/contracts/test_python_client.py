"""The Python client against the real API, so a change to either one shows up here."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx

from graphmind.reader import ReaderService
from tests.contracts.test_api import ApiCase

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "clients" / "python"))
from graphmind_client import GraphMind, GraphMindError  # noqa: E402

TOKEN_URL = "http://localhost/token"


class ClientCase(ApiCase):
    """Sends the client's requests to the real server application, in this process."""

    def setUp(self):
        super().setUp()
        self.tokens, self.seen, self.intercept = ["new-token"], [], None
        patcher = patch("graphmind_client.time.sleep")
        self.slept = patcher.start()
        self.addCleanup(patcher.stop)
        self.rag = GraphMind("http://localhost", "app-new", "fixture-app-secret", TOKEN_URL,
                             transport=httpx.MockTransport(self.serve))
        self.addCleanup(self.rag.close)

    def serve(self, request):
        path = request.url.path
        self.seen.append((request.method, path))
        if path == "/token":
            if not self.tokens:
                return httpx.Response(401, json={"error": "invalid_client"})
            return httpx.Response(200, json={"access_token": self.tokens.pop(0), "expires_in": 300})
        if self.intercept is not None and (reply := self.intercept(request)) is not None:
            return reply
        if path.startswith("/v1/jobs/"):
            self.app.jobs.run_job(path.rsplit("/", 1)[1])
        reply = self.client.request(request.method, request.url.raw_path.decode(), content=request.read(),
                                    headers={key: value for key, value in request.headers.items() if key != "host"})
        return httpx.Response(reply.status_code, content=reply.content,
                              headers={key: value for key, value in reply.headers.items() if key == "retry-after"})


class UseTests(ClientCase):
    def test_upload_ask_replace_and_delete(self):
        document = self.rag.upload(b"The harbour gate opens at 06:30 every day.", "guide.txt")
        self.assertEqual((document.name, document.status), ("guide.txt", "ready"))
        answer = self.rag.ask("When does the harbour gate open?")
        self.assertTrue(answer.found)
        self.assertIn("06:30", answer.text)
        source = answer.sentences[0].sources[0]
        self.assertEqual((source.document_id, source.version_id, source.document),
                         (document.id, document.version_id, "guide.txt"))
        self.assertEqual(answer.fully_supported, all(item.support == "supported" for item in answer.sentences))
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "guide.txt"
            path.write_text("The harbour gate opens at 07:15 every day.", encoding="utf-8")
            again = self.rag.upload(path)
        self.assertEqual(again.id, document.id)
        self.assertNotEqual(again.version_id, document.version_id)
        self.assertEqual([item.id for item in self.rag.documents()], [document.id])
        self.rag.delete(document.id)
        self.assertEqual(self.rag.documents(), [])
        with self.assertRaises(GraphMindError) as caught:
            self.rag.document(document.id)
        self.assertEqual((caught.exception.status, caught.exception.code), (404, "document_not_found"))

    def test_a_question_can_be_limited_to_one_collection(self):
        trips = self.rag.create_collection("Trips")
        self.rag.upload(b"The harbour gate opens at 06:30 every day.", "guide.txt", collection=trips.id)
        other = self.rag.create_collection("Other")
        self.assertIn(trips, self.rag.collections())
        self.assertTrue(self.rag.ask("When does the harbour gate open?", collections=[trips.id]).found)
        answer = self.rag.ask("When does the harbour gate open?", collections=[other.id])
        self.assertFalse(answer.found or answer.sources or answer.fully_supported)
        self.assertEqual(len(self.rag.documents(collection=trips.id)), 1)

    def test_a_question_can_leave_the_graph_out(self):
        self.rag.upload(b"The harbour gate opens at 06:30 every day.", "guide.txt")
        with patch.object(ReaderService, "ask", autospec=True, side_effect=ReaderService.ask) as asked:
            self.assertTrue(self.rag.ask("When does the harbour gate open?", use_graph=False).found)
            self.assertIs(asked.call_args.kwargs["use_graph"], False)

    def test_passages_for_your_own_model_and_a_check_for_any_answer(self):
        self.rag.upload(b"The harbour gate opens at 06:30 every day.", "guide.txt")
        passages = self.rag.search("When does the harbour gate open?", limit=5)
        guide = next(item for item in passages if item.name == "guide.txt")
        self.assertIn("06:30", guide.text)
        checked = self.rag.verify(["The gate opens at 09:00."], {"guide": guide.text})
        self.assertEqual(checked, [("The gate opens at 09:00.", "unsupported")])

    def test_a_file_that_cannot_be_processed_is_reported(self):
        for content, name, status in ((b"MZ", "program.exe", 415), (b"", "empty.txt", 422)):
            with self.subTest(name=name), self.assertRaises(GraphMindError) as caught:
                self.rag.upload(content, name)
            self.assertEqual(caught.exception.status, status)
        with self.assertRaises(ValueError):
            self.rag.upload(b"no name")

    def test_a_failed_job_is_an_error_not_a_ready_document(self):
        self.intercept = lambda request: (httpx.Response(200, json={"status": "failed", "error_code": "ocr_required"})
                                          if "/jobs/" in request.url.path else None)
        with self.assertRaises(GraphMindError) as caught:
            self.rag.upload(b"Some text.", "scan.txt")
        self.assertEqual(caught.exception.code, "ocr_required")


class ConnectionTests(ClientCase):
    def test_one_sign_in_serves_many_requests_and_an_ended_one_is_renewed_once(self):
        self.rag.documents()
        self.rag.documents()
        self.assertEqual(self.seen.count(("POST", "/token")), 1)
        self.tokens = ["ended-token", "ended-token"]
        self.rag._token = "ended-token"
        with self.assertRaises(GraphMindError) as caught:
            self.rag.documents()
        self.assertEqual(caught.exception.status, 401)
        self.assertEqual(self.seen.count(("POST", "/token")), 2)

    def test_a_disabled_app_gets_a_plain_message(self):
        self.tokens = []
        with self.assertRaises(GraphMindError) as caught:
            self.rag.documents()
        self.assertEqual(caught.exception.code, "sign_in_refused")

    def test_a_busy_server_is_asked_again_and_a_refusal_is_not(self):
        replies = [httpx.Response(503, headers={"Retry-After": "5"}, json={}), None]
        self.intercept = lambda _: replies.pop(0)
        self.assertEqual(self.rag.documents(), [])
        self.slept.assert_called_once_with(5.0)
        self.intercept = lambda _: httpx.Response(503, json={"error": {"code": "busy", "message": "Busy"}})
        with self.assertRaises(GraphMindError) as caught:
            self.rag.documents()
        self.assertEqual((caught.exception.status, caught.exception.code), (503, "busy"))
        self.seen.clear()
        self.intercept = lambda _: httpx.Response(403, json={"error": {"code": "no", "message": "No"}})
        with self.assertRaises(GraphMindError):
            self.rag.documents()
        self.assertEqual(len(self.seen), 1)

    def test_an_unreachable_or_confused_server_gives_one_kind_of_error(self):
        def unreachable(_):
            raise httpx.ConnectError("refused")
        for intercept in (unreachable, lambda _: httpx.Response(502, text="<html>"),
                          lambda _: httpx.Response(200, json=[]), lambda _: httpx.Response(500, json={"error": "x"})):
            self.intercept = intercept
            with self.subTest(intercept=intercept), self.assertRaises(GraphMindError):
                self.rag.documents()

    def test_the_secret_is_never_shown_or_sent_over_an_unprotected_address(self):
        self.assertNotIn("fixture-app-secret", repr(self.rag))
        for url, token_url in (("http://rag.example.com", "https://auth.example.com/token"),
                               ("https://rag.example.com", "http://auth.example.com/token")):
            with self.subTest(url=url), self.assertRaises(ValueError):
                GraphMind(url, "app", "secret", token_url)

    def test_settings_come_from_the_private_file_or_the_environment(self):
        values = {"api_url": "https://rag.example.com", "client_id": "app-x", "client_secret": "s",
                  "token_url": "https://auth.example.com/token"}
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "app.json"
            path.write_text(json.dumps(values), encoding="utf-8")
            with GraphMind.from_file(path) as rag:
                self.assertIn("app-x", repr(rag))
        with patch.dict("os.environ", {"GRAPHMIND_URL": values["api_url"], "GRAPHMIND_CLIENT_ID": "app-y",
                                       "GRAPHMIND_CLIENT_SECRET": "s", "GRAPHMIND_TOKEN_URL": values["token_url"]}):
            with GraphMind.from_env() as rag:
                self.assertIn("app-y", repr(rag))


if __name__ == "__main__":
    unittest.main()
