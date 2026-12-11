"""OpenAI-compatible adapters against a scripted transport; no request leaves the machine."""
import json
from pathlib import Path
import tempfile
import unittest

from graphmind.config import Settings
from graphmind.domain import Evidence, Outcome
from graphmind.errors import (
    ConfigurationError, EmbeddingDimensionError, EmbeddingModelNotFoundError, EmbeddingUnavailableError,
    ProviderAuthenticationError, ProviderError, ProviderRateLimitError, ProviderResponseError,
)
from graphmind.http_client import HttpStatusError, HttpTimeoutError
from graphmind.providers import OpenAIProvider
from graphmind.rag.components.openai_compatible import CohereReranker, NvidiaReranker, OpenAIClient, OpenAIEmbedding, RequestPace
from graphmind.service import build_answer_provider, build_embedding, build_reranker

KEY, BASE = "fixture-openai-key", "https://models.example.test/v1"
EVIDENCE = [Evidence("c1", "d", "v", "Guide.pdf", "page 4", "Leave is 21 days.", "hybrid", 1.0)]
REPLY = json.dumps({"outcome": "answer", "sentences": [{"text": "Leave is 21 days.", "citation_ids": ["E1"]}]})


class Transport:
    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []

    def request_json(self, method, url, *, headers, payload, timeout):
        self.calls.append((method, url, headers, payload))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def client(*replies, key=KEY, **options):
    transport = Transport(*replies)
    return OpenAIClient(BASE, key, transport=transport, sleep=lambda _: None, **options), transport


def chat(text, finish="stop"):
    return {"choices": [{"finish_reason": finish, "message": {"content": text, "reasoning_content": "hidden"}}]}


def vectors(*rows):
    return {"data": [{"index": index, "embedding": row} for index, row in rows]}


class RerankerTests(unittest.TestCase):
    def test_the_best_passage_scores_highest_whatever_order_the_service_returns(self):
        api, transport = client({"rankings": [{"index": 1, "logit": 2.0}, {"index": 0, "logit": -9.0}]})
        scores = NvidiaReranker(api, "nvidia/m").score("q", ["a", "b"])
        self.assertGreater(scores[1], scores[0])
        self.assertTrue(all(0 < value < 1 for value in scores))  # Low logits must not drop a passage.
        self.assertEqual(transport.calls[0][1], BASE + "/reranking")
        self.assertEqual(transport.calls[0][3], {"model": "nvidia/m", "query": {"text": "q"}, "truncate": "END",
                                                 "passages": [{"text": "a"}, {"text": "b"}]})

    def test_search_order_is_kept_when_the_service_is_gone(self):
        for replies in ([HttpStatusError(410)], [HttpStatusError(503)] * 2, [{"rankings": []}], [{}],
                        [{"rankings": [{"index": 0, "logit": 1.0}, {"index": 0, "logit": 2.0}]}]):
            api, _ = client(*replies)
            with self.subTest(replies=replies), self.assertLogs("graphmind", "WARNING") as logged:
                scores = NvidiaReranker(api, "nvidia/m").score("q", ["a", "b"])
                self.assertGreater(scores[0], scores[1])
                self.assertNotIn(KEY, str(logged.output))

    def test_the_key_is_only_ever_sent_to_the_service_it_belongs_to(self):
        with tempfile.TemporaryDirectory() as temporary:
            def settings(base):
                return Settings.load(dotenv_path=Path(temporary) / "missing.env", environ={}, explicit={
                    "reranker_provider": "nvidia", "reranker_model": "nvidia/m", "openai_base_url": base,
                    "openai_api_key": KEY, "data_dir": Path(temporary)})
            reranker = build_reranker(settings("https://integrate.api.nvidia.com/v1"), None)
            self.assertEqual(reranker.client.base_url, "https://ai.api.nvidia.com/v1/retrieval/nvidia/m")
            for base in ("https://models.example.test/v1", "https://nvidia.com.example.test/v1", ""):
                with self.subTest(base=base), self.assertRaises(ConfigurationError):
                    settings(base)


class CohereRerankerTests(unittest.TestCase):
    def test_the_usual_and_the_other_name_for_the_list_are_both_read(self):
        for name in ("results", "data"):
            api, transport = client({name: [{"index": 1, "relevance_score": 0.9}, {"index": 0, "relevance_score": 0.1}]})
            self.assertEqual(CohereReranker(api, "rank-1").score("q", ["a", "b"]), [0.1, 0.9])
            self.assertEqual(transport.calls[0][1], BASE + "/rerank")
            self.assertEqual(transport.calls[0][3], {"model": "rank-1", "query": "q", "documents": ["a", "b"]})

    def test_search_order_is_kept_when_it_fails(self):
        for replies in ([HttpStatusError(404)], [{"results": []}], [{"results": [{"index": 0}]}], [{"results": None}]):
            api, _ = client(*replies)
            with self.subTest(replies=replies), self.assertLogs("graphmind", "WARNING") as logged:
                scores = CohereReranker(api, "rank-1").score("q", ["a", "b"])
                self.assertGreater(scores[0], scores[1])
                self.assertNotIn(KEY, str(logged.output))


class AnswerTests(unittest.TestCase):
    def provider(self, *replies, **options):
        api, transport = client(*replies, **options)
        return OpenAIProvider(api, "vendor/model", max_retries=1, sleep=lambda _: None), transport

    def test_it_answers_with_the_key_in_the_header_only(self):
        provider, transport = self.provider(chat(REPLY))
        answer = provider.answer("How much leave?", EVIDENCE)
        self.assertEqual((answer.outcome, answer.citation_ids), (Outcome.ANSWER, ("c1",)))
        method, url, headers, payload = transport.calls[0]
        self.assertEqual((method, url), ("POST", BASE + "/chat/completions"))
        self.assertEqual(headers["Authorization"], f"Bearer {KEY}")
        self.assertNotIn(KEY, url + json.dumps(payload) + json.dumps(provider.identity()))

    def test_failures_are_typed_and_only_temporary_ones_are_retried(self):
        for failure, expected, calls in ((HttpStatusError(401), ProviderAuthenticationError, 1),
                                         (HttpStatusError(429), ProviderRateLimitError, 2)):
            provider, transport = self.provider(failure, failure)
            with self.subTest(expected=expected), self.assertRaises(expected):
                provider.answer("Q?", EVIDENCE)
            self.assertEqual(len(transport.calls), calls)

    def test_a_cut_off_or_malformed_reply_is_not_an_answer(self):
        for reply in (chat(REPLY, "length"), chat(None), {"choices": []}, {}, chat("not json")):
            provider, _ = self.provider(reply)
            with self.subTest(reply=reply), self.assertRaises(ProviderResponseError):
                provider.answer("Q?", EVIDENCE)

    def test_a_service_that_refuses_an_option_is_asked_again_without_it(self):
        refusal = HttpStatusError(400)
        for refusals, kept in ((1, {"max_tokens", "temperature", "response_format"}),
                               (2, {"max_completion_tokens", "response_format"}), (3, {"max_tokens"})):
            provider, transport = self.provider(*[refusal] * refusals, chat(REPLY), chat(REPLY))
            with self.subTest(refusals=refusals):
                self.assertEqual(provider.answer("Q?", EVIDENCE).outcome, Outcome.ANSWER)
                provider.answer("Q?", EVIDENCE)
                for call in transport.calls[refusals:]:  # What worked is kept for the next request.
                    self.assertEqual(set(call[3]) - {"model", "messages"}, kept)

    def test_a_refused_question_is_not_repeated_once_the_options_are_known(self):
        provider, transport = self.provider(chat(REPLY), HttpStatusError(400))
        provider.answer("Q?", EVIDENCE)
        with self.assertRaises(ProviderError):
            provider.answer("Q?", EVIDENCE)
        self.assertEqual(len(transport.calls), 2)
        provider, transport = self.provider(*[HttpStatusError(422)] * 4)
        with self.assertRaises(ProviderError):
            provider.answer("Q?", EVIDENCE)
        self.assertEqual(len(transport.calls), 4)

    def test_a_service_is_told_the_form_of_the_answer(self):
        provider, transport = self.provider(chat(REPLY))
        provider.answer("Q?", EVIDENCE)
        form = transport.calls[0][3]["response_format"]
        self.assertEqual(form["type"], "json_schema")
        self.assertIn("sentences", form["json_schema"]["schema"]["properties"])
        transport = Transport(chat(REPLY))
        OpenAIProvider(OpenAIClient("https://integrate.api.nvidia.com/v1", KEY, transport=transport),
                       "nvidia/m").answer("Q?", EVIDENCE)
        self.assertEqual(transport.calls[0][3]["response_format"], {"type": "json_object"})

    def test_a_missing_key_sends_nothing(self):
        provider, transport = self.provider(key="")
        self.assertFalse(provider.readiness().available)
        with self.assertRaises(ProviderAuthenticationError):
            provider.answer("Q?", EVIDENCE)
        self.assertEqual(transport.calls, [])


class EmbeddingTests(unittest.TestCase):
    def test_vectors_follow_the_input_order_whatever_the_reply_order(self):
        api, transport = client(vectors((1, [0, 1]), (0, [1, 0])))
        self.assertEqual(OpenAIEmbedding(api, "m", dimension=2).embed_many(["a", "b"]), [[1, 0], [0, 1]])
        self.assertNotIn("input_type", transport.calls[0][3])

    def test_nvidia_never_takes_text_for_a_link_to_an_image(self):
        sent = []

        class Client:
            base_url, api_key = "https://models.example.test/v1", "x"

            def post(self, path, body, *, timeout):
                sent.extend(body["input"])
                return {"data": [{"index": number, "embedding": [1.0, 0.0]} for number in range(len(body["input"]))]}
        texts = ["https://a.example/x", " HTTP://A.EXAMPLE says no", "data:image/png;base64,AA", "file:///etc/hosts",
                 "Note: see https://a.example", "data is here"]
        OpenAIEmbedding(Client(), "nvidia/embed", dimension=2).embed_many(texts)
        self.assertEqual(sent, [*("text: " + text for text in texts[:4]), *texts[4:]])
        sent.clear()
        OpenAIEmbedding(Client(), "other/embed", dimension=2).embed_many(texts)
        self.assertEqual(sent, texts)

    def test_nvidia_models_are_told_questions_from_passages(self):
        api, transport = client(vectors((0, [1, 0])), vectors((0, [1, 0])))
        embedding = OpenAIEmbedding(api, "nvidia/m", dimension=2)
        embedding.embed("question")
        embedding.embed_many(["passage"])
        self.assertEqual([call[3]["input_type"] for call in transport.calls], ["query", "passage"])

    def test_a_busy_service_is_retried_and_a_refusal_is_not(self):
        api, transport = client(HttpStatusError(429), HttpTimeoutError(), vectors((0, [1, 0])))
        self.assertEqual(OpenAIEmbedding(api, "m", dimension=2).embed("text"), [1, 0])
        self.assertEqual(len(transport.calls), 3)
        for status, expected in ((401, EmbeddingUnavailableError), (404, EmbeddingModelNotFoundError)):
            api, transport = client(HttpStatusError(status))
            with self.subTest(status=status), self.assertRaises(expected):
                OpenAIEmbedding(api, "m", dimension=2).embed("text")

    def test_a_service_that_cannot_choose_its_vector_size_is_asked_without_one(self):
        api, transport = client(HttpStatusError(400), *[vectors((0, [1, 0]))] * 2)
        embedding = OpenAIEmbedding(api, "m", dimension=2)
        for _ in range(2):
            self.assertEqual(embedding.embed("text"), [1, 0])
        self.assertEqual(["dimensions" in call[3] for call in transport.calls], [True, False, False])
        api, transport = client(vectors((0, [1, 0])), HttpStatusError(422))  # A refused text, not an option.
        embedding = OpenAIEmbedding(api, "m", dimension=2)
        embedding.embed("text")
        with self.assertRaises(EmbeddingUnavailableError):
            embedding.embed("refused")
        self.assertEqual(len(transport.calls), 2)

    def test_a_wrong_vector_is_refused(self):
        for reply, expected in ((vectors((0, [1])), EmbeddingDimensionError),):
            api, _ = client(reply)
            with self.assertRaises(expected):
                OpenAIEmbedding(api, "m", dimension=2).embed("text")

    def test_the_index_is_tied_to_the_service_and_model(self):
        api, _ = client()
        other = OpenAIClient("https://other.example.test/v1", KEY)
        prints = {OpenAIEmbedding(where, model, dimension=2).fingerprint
                  for where in (api, other) for model in ("a", "b")}
        self.assertEqual(len(prints), 4)


class PaceTests(unittest.TestCase):
    def test_two_processes_sharing_a_folder_share_one_limit(self):
        with tempfile.TemporaryDirectory() as temporary:
            waits, now = [], [1000.0]
            paces = [RequestPace(Path(temporary) / "pace", 30, clock=lambda: now[0], sleep=waits.append)
                     for _ in range(2)]
            for pace in (paces[0], paces[1], paces[0]):
                pace.wait()
            self.assertEqual(waits, [2.0, 4.0])  # The first may go at once.
            now[0] = 1100.0
            paces[1].wait()
            self.assertEqual(waits, [2.0, 4.0])
            now[0] = 10.0  # A corrected clock must not stall requests for minutes.
            paces[0].wait()
            self.assertEqual(waits, [2.0, 4.0])

    def test_every_request_is_paced(self):
        calls = []
        api, _ = client(chat(REPLY), vectors((0, [1, 0])))
        api.pace = lambda: calls.append(1)
        OpenAIProvider(api, "m").answer("Q?", EVIDENCE)
        OpenAIEmbedding(api, "m", dimension=2).embed("text")
        self.assertEqual(calls, [1, 1])


class SeparateServiceTests(unittest.TestCase):
    """Answering, searching and ranking may come from three services, each with its own key."""

    def settings(self, **values):
        with tempfile.TemporaryDirectory() as temporary:
            return Settings.load(dotenv_path=Path(temporary) / "missing.env", environ={}, explicit={
                "data_dir": temporary, "answer_provider": "openai", "openai_base_url": BASE, "openai_api_key": KEY,
                "embedding_provider": "openai", "reranker_provider": "none", **values})

    def test_each_key_goes_only_to_its_own_service(self):
        settings = self.settings(embedding_base_url="https://search.example.test/v1", embedding_api_key="search-key",
                                 reranker_provider="cohere", reranker_base_url="https://rank.example.test/v2",
                                 reranker_api_key="rank-key", reranker_model="rank-1")
        found = [(item.base_url, item.api_key) for item in (
            build_answer_provider(settings, None).client, build_embedding(settings).client,
            build_reranker(settings, None).client)]
        self.assertEqual(found, [(BASE, KEY), ("https://search.example.test/v1", "search-key"),
                                 ("https://rank.example.test/v2", "rank-key")])
        self.assertNotIn("-key", json.dumps(settings.diagnostics()).replace("_key", ""))

    def test_searching_uses_the_answering_service_unless_it_has_its_own_key(self):
        one = build_embedding(self.settings()).client
        self.assertEqual((one.base_url, one.api_key), (BASE, KEY))

    def test_no_key_travels_unencrypted(self):
        for wrong in ("http://search.example.test/v1", "search.example.test", "https://a@search.example.test",
                      "https://search.example.test/v1?key=1"):
            for values in ({"embedding_base_url": wrong, "embedding_api_key": "search-key"},
                           {"reranker_provider": "cohere", "reranker_base_url": wrong, "reranker_api_key": "rank-key"}):
                with self.subTest(values=values), self.assertRaises(ConfigurationError):
                    self.settings(**values)


class ConfigurationTests(unittest.TestCase):
    def settings(self, **values):
        with tempfile.TemporaryDirectory() as temporary:
            return Settings.load(dotenv_path=Path(temporary) / "missing.env", environ={}, explicit={
                "data_dir": temporary, "embedding_provider": "openai", "answer_provider": "openai",
                "openai_base_url": BASE, "openai_api_key": KEY, "openai_requests_per_minute": 30, **values})

    def test_one_configuration_selects_answers_and_search_without_revealing_the_key(self):
        settings = self.settings()
        self.assertIsInstance(build_embedding(settings), OpenAIEmbedding)
        provider = build_answer_provider(settings, None)
        self.assertIsInstance(provider, OpenAIProvider)
        self.assertNotIn(KEY, json.dumps(settings.diagnostics()) + repr(settings))

    def test_a_key_is_never_sent_over_an_unprotected_address(self):
        for url in ("", "http://models.example.test/v1", "https://user:pass@models.example.test/v1",
                    "ftp://models.example.test", "https://models.example.test/v1?x=1"):
            with self.subTest(url=url), self.assertRaises(ConfigurationError):
                self.settings(openai_base_url=url)
        self.settings(openai_base_url="http://127.0.0.1:9000/v1")
        with self.assertRaises(ConfigurationError):
            self.settings(openai_requests_per_minute=-1)


if __name__ == "__main__":
    unittest.main()
