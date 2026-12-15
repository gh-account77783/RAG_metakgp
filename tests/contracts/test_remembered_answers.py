"""A repeated question may reuse its answer, but never across callers, documents or settings."""
from dataclasses import replace
from functools import partial
import json
from unittest.mock import patch

from starlette.testclient import TestClient

from graphmind.errors import GraphMindError
from graphmind.product_server import ACCESS_COOKIE, CSRF_COOKIE, create_product_server
from graphmind.reader import ReaderService
from graphmind.shared_state import AnswerCache, RateLimit
from tests.contracts.test_app_isolation import CALLERS, QUESTION, SECRETS, IsolationCase
from tests.support.identity import FakeAuthority
from tests.unit.test_shared_state import FakeRedis


class RememberedCase(IsolationCase):
    def setUp(self):
        super().setUp()
        self.redis = FakeRedis()
        self.app.cache = AnswerCache(self.redis, 3600)
        self.reader = ReaderService(self.app)
        self.worked = 0
        original = self.app.answers.query

        def counted(*args, **kwargs):
            self.worked += 1
            return original(*args, **kwargs)
        patcher = patch.object(self.app.answers, "query", side_effect=counted)
        patcher.start()
        self.addCleanup(patcher.stop)

    def ask(self, token="red-token", question=QUESTION, **options):
        return self.reader.ask(question, access=self.access(token), **options)


class RememberedAnswerTests(RememberedCase):
    def test_the_same_question_is_answered_once(self):
        first, second = self.ask(), self.ask()
        self.assertEqual(self.worked, 1)
        for key in ("outcome", "answer", "sentences", "citations"):
            self.assertEqual(first[key], second[key])
        self.assertNotEqual(first["request_id"], second["request_id"])
        self.assertTrue(second["verification"]["cached"])
        self.assertNotIn("cached", first["verification"])
        self.assertEqual(second["verification"]["provider_calls"], 0)

    def test_every_caller_gets_only_their_own_answers(self):
        for token, secret in (("red-token", "red"), ("blue-token", "blue"), ("person-token", "shared")):
            for _ in range(2):
                self.assert_only(token, self.ask(token))
                self.assertIn(SECRETS[secret], json.dumps(self.ask(token)))
        self.ask("admin-token")
        self.assertEqual(self.worked, 4)

    def test_anything_that_could_change_the_answer_counts_as_a_new_question(self):
        self.ask()
        for options in ({"question": QUESTION + " Please."}, {"question": QUESTION.upper()},
                        {"document_ids": (self.documents["red"],)}, {"remove_unsupported": True},
                        {"use_graph": False}):
            before = self.worked
            self.ask(**options)
            self.assertEqual(self.worked, before + 1, options)
        for values in ({"answer_model": "other"}, {"retrieval_max_evidence": 5}, {"answer_check": False}):
            before = self.worked
            self.app.settings = replace(self.settings, **values)
            self.reader = ReaderService(self.app)
            self.ask()
            self.assertEqual(self.worked, before + 1, values)

    def test_switching_checking_counts_as_a_new_question(self):
        self.ask()
        self.app.metadata.set_checking_answers(False)
        self.ask()
        self.assertEqual(self.worked, 2)
        self.app.metadata.set_checking_answers(True)
        self.ask()
        self.assertEqual(self.worked, 2)

    def test_a_replaced_document_is_never_answered_from_memory(self):
        self.assertIn("ORCHID", json.dumps(self.ask()))
        self.app.cache = None  # As if the clearing step had been missed.
        self.upload("red", "codes.txt", "The zephyr launch code is JASMINE.")
        self.upload("red", "extra-red.txt", "Nothing about codes.")
        self.assertNotIn("ORCHID", json.dumps(self.ask()))

    def test_a_new_document_counts_even_if_clearing_was_missed(self):
        self.ask()
        self.app.cache = None
        self.upload("red", "new.txt", "A newer zephyr launch code is JASMINE.")
        self.ask()
        self.assertEqual(self.worked, 2)

    def test_a_deleted_document_leaves_no_text_in_memory(self):
        self.ask()
        self.assertIn("ORCHID", str(self.redis.values))
        for name in ("codes", "extra"):
            identifier = (self.documents if name == "codes" else self.extra)["red"]
            self.app.jobs.run_job(self.app.ingestion.prepare_delete(identifier).job.job_id)
        self.assertNotIn("ORCHID", str(self.redis.values))
        self.assertNotIn("ORCHID", json.dumps(self.ask()))

    def test_a_document_deleted_while_its_answer_was_being_written_is_not_kept(self):
        original = self.redis.set

        def deleted_meanwhile(*args, **kwargs):
            original(*args, **kwargs)
            self.app.jobs.run_job(self.app.ingestion.prepare_delete(self.documents["red"]).job.job_id)
            original(*args, **kwargs)  # The write lands after the clearing.
        with patch.object(self.redis, "set", side_effect=deleted_meanwhile):
            with self.assertRaises(GraphMindError):
                self.ask()
        self.assertNotIn("ORCHID", str(self.redis.values))

    def test_unfinished_checks_and_failures_are_not_remembered(self):
        real = self.app.answers.query
        with patch.object(self.app.answers, "query", side_effect=lambda *a, **k: replace(
                real(*a, **k), verification={"sentence_check": "unavailable"})):
            self.ask()
        self.assertEqual(self.redis.values, {})

    def test_an_outage_or_a_tampered_entry_only_costs_time(self):
        self.ask()
        key = next(iter(self.redis.values))
        blue = json.loads(json.dumps(self.ask("blue-token")))
        self.redis.values[key] = json.dumps(blue).encode()  # Someone else's answer under this name.
        self.assert_only("red-token", self.ask())
        self.redis.down = True
        self.assert_only("red-token", self.ask())

    def test_question_text_is_not_used_as_a_name(self):
        self.ask()
        self.assertNotIn("zephyr", "".join(self.redis.values))


class LimitTests(RememberedCase):
    def setUp(self):
        super().setUp()
        self.authority = FakeAuthority()
        self.authority.valid_tokens = dict(CALLERS)
        settings = replace(self.settings, caller_requests_per_minute=4)
        # A fixed clock, so that a test cannot straddle two minutes.
        with patch("graphmind.product_server.RateLimit", partial(RateLimit, clock=lambda: 1230.0)):
            _, asgi = create_product_server(settings, self.app, authority=self.authority)
        self.client = TestClient(asgi, base_url=self.settings.public_base_url)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def test_the_api_limits_each_app_by_itself(self):
        call = lambda token: self.client.get("/v1/me", headers={"Authorization": f"Bearer {token}"})
        replies = [call("red-token") for _ in range(6)]
        self.assertEqual([reply.status_code for reply in replies], [200] * 4 + [429] * 2)
        self.assertEqual(replies[-1].json()["error"]["code"], "rate_limited")
        self.assertTrue(1 <= int(replies[-1].headers["retry-after"]) <= 60)
        self.assertEqual(call("blue-token").status_code, 200)
        self.assertEqual(call("wrong-token").status_code, 401)

    def test_the_web_pages_and_mcp_have_the_same_limit(self):
        self.client.cookies.set(ACCESS_COOKIE, "person-token")
        self.client.cookies.set(CSRF_COOKIE, "fixture")
        headers = {"Origin": self.settings.public_base_url, "X-GraphMind-CSRF": "fixture"}
        page = f"/documents/{self.documents['shared']}"
        codes = [self.client.post("/api/documents", json={}, headers=headers).status_code,
                 self.client.get(page).status_code, self.client.get(page + "/original").status_code,
                 self.client.post("/api/documents", json={}, headers=headers).status_code,
                 self.client.post("/api/documents", json={}, headers=headers).status_code,
                 self.client.get(page).status_code, self.client.get(page + "/original").status_code]
        self.assertEqual(codes, [200] * 4 + [429] * 3)
        self.client.cookies.clear()
        texts = [self.client.post("/mcp", headers={
            "Accept": "application/json, text/event-stream", "Authorization": "Bearer blue-token",
            "Mcp-Protocol-Version": "2025-11-25"}, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "list_documents", "arguments": {}}}).text for _ in range(5)]
        self.assertIn('"isError":false', texts[3])
        self.assertIn("rate_limited", texts[4])
