"""/v1/search gives an app's own model the passages; /v1/verify checks any answer against given sources."""
import json
from unittest.mock import patch

from tests.contracts.test_api import ApiCase
from tests.contracts.test_app_isolation import QUESTION

SOURCES = [{"source_id": "s1", "title": "Harbour guide", "text": "The harbour gate opens at 06:30 every day."},
           {"source_id": "s2", "text": "Parking costs 4 euros an hour."}]


class SearchTests(ApiCase):
    def search(self, token="red-token", **body):
        return self.call("POST", "/search", token, json={"question": QUESTION, **body})

    def test_passages_come_only_from_the_callers_documents(self):
        for token, own, others in (("red-token", "ORCHID", ("MAGNOLIA", "TULIP")),
                                   ("blue-token", "MAGNOLIA", ("ORCHID", "TULIP"))):
            with self.subTest(token=token):
                reply = self.search(token)
                self.assertEqual(reply.status_code, 200, reply.text)
                passages = reply.json()["passages"]
                self.assertTrue(passages)
                self.assertIn(own, json.dumps(passages))
                for other in others:
                    self.assertNotIn(other, reply.text)
        first = self.search().json()["passages"][0]
        self.assertLessEqual({"document_id", "version_id", "display_name", "locator", "text", "score"}, set(first))

    def test_no_answer_is_written_and_limits_hold(self):
        with patch.object(self.app.answers.provider, "answer", side_effect=AssertionError("no answer model")):
            reply = self.search(limit=1, use_graph=False)
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(len(reply.json()["passages"]), 1)
        for wrong in ({"limit": 0}, {"limit": 21}, {"question": ""}, {"use_graph": "no"}):
            with self.subTest(wrong=wrong):
                self.assert_error(self.search(**wrong), 422, "invalid_request")
        self.assert_error(self.search(collection_ids=["not-mine"]), 404, "collection_not_found")
        self.assert_error(self.call("POST", "/search", None, json={"question": QUESTION}), 401,
                          "authentication_required")


class VerifyTests(ApiCase):
    def verify(self, sentences, sources=SOURCES, **body):
        return self.call("POST", "/verify", json={"question": "When does the gate open?", "sentences": sentences,
                                                  "sources": sources, **body})

    def judged(self, verdict):
        return patch.object(self.app.answers.provider, "check", create=True,
                            new=lambda claims, question: [verdict(claim, sources) for claim, sources in claims])

    def test_each_sentence_is_labelled_against_the_sources_given(self):
        with self.judged(lambda claim, sources: "06:30" in claim and any("06:30" in text for text in sources)):
            reply = self.verify([{"text": "The gate opens at 06:30.", "source_ids": ["s1"]},
                                 {"text": "The gate opens at 09:00.", "source_ids": ["s1"]},
                                 {"text": "The gate opens at 06:30 and is free."}])
        self.assertEqual(reply.status_code, 200, reply.text)
        found = reply.json()
        self.assertEqual([item["support"] for item in found["sentences"]], ["supported", "unsupported", "supported"])
        # A sentence that names no source is checked against all of them.
        self.assertEqual(found["sentences"][2]["source_ids"], ["s1", "s2"])
        self.assertEqual(found["check"], "complete")
        self.assertNotIn("ORCHID", reply.text)  # Stored documents are never read.

    def test_a_check_that_cannot_run_never_says_supported(self):
        from graphmind.errors import ProviderUnavailableError
        with patch.object(self.app.answers.provider, "check", create=True,
                          side_effect=ProviderUnavailableError("down")):
            reply = self.verify([{"text": "The gate opens at 06:30.", "source_ids": ["s1"]}])
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(reply.json()["sentences"][0]["support"], "unchecked")
        self.assertEqual(reply.json()["check"], "incomplete")

    def test_bad_or_oversized_requests_are_refused(self):
        sentence = {"text": "The gate opens at 06:30.", "source_ids": ["s1"]}
        for sentences, sources in (([], SOURCES), ([{"text": "x", "source_ids": ["missing"]}], SOURCES),
                                   ([sentence] * 31, SOURCES), ([sentence], [SOURCES[0]] * 21),
                                   ([sentence], [{"source_id": "s1", "text": "x" * 8001}]),
                                   ([sentence], [SOURCES[0], SOURCES[0]])):
            with self.subTest(sentences=len(sentences), sources=len(sources)):
                self.assert_error(self.verify(sentences, sources), 422, "invalid_request")
