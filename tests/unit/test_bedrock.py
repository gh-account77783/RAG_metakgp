"""Bedrock adapters against a scripted transport; no request leaves the machine."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from graphmind.config import Settings
from graphmind.domain import Evidence, Outcome
from graphmind.errors import (
    ConfigurationError, DependencyUnavailableError, EmbeddingDimensionError, EmbeddingResponseError,
    EmbeddingUnavailableError, ModelNotFoundError, ProviderAuthenticationError, ProviderRateLimitError,
    ProviderResponseError,
)
from graphmind.http_client import HttpStatusError, HttpTimeoutError
from graphmind.providers import BedrockProvider, ExtractiveProvider
from graphmind.rag.components.bedrock import BedrockClient, BedrockEmbedding, BedrockReranker, NoReranker
from graphmind.service import build_answer_provider, build_embedding, build_reranker

KEY = "fixture-bedrock-key"


class Transport:
    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []

    def request_json(self, method, url, *, headers, payload, timeout):
        self.calls.append((method, url, headers, payload))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply(payload) if callable(reply) else reply


def client(*replies, key=KEY):
    transport = Transport(*replies)
    return BedrockClient("us-west-2", key, transport=transport), transport


EVIDENCE = [Evidence("c1", "d", "v", "Guide.pdf", "page 4", "Leave is 21 days.", "hybrid", 1.0)]


def converse(text, **extra):
    return {"output": {"message": {"content": [{"reasoningContent": {"reasoningText": {"text": "hidden"}}},
                                               {"text": text}]}},
            "stopReason": "end_turn", "usage": {"inputTokens": 100, "outputTokens": 20}, **extra}


class ProviderTests(unittest.TestCase):
    reply = json.dumps({"outcome": "answer", "sentences": [{"text": "Leave is 21 days.", "citation_ids": ["E1"]}]})

    def test_it_answers_through_converse_with_the_key_in_the_header_only(self):
        bedrock, transport = client(converse("```json\n" + self.reply + "\n```"))
        provider = BedrockProvider(bedrock, "us.anthropic.claude-haiku-5-5")
        answer = provider.answer("How much leave?", EVIDENCE)
        self.assertEqual((answer.outcome, answer.citation_ids), (Outcome.ANSWER, ("c1",)))
        method, url, headers, payload = transport.calls[0]
        self.assertEqual((method, url), ("POST", "https://bedrock-runtime.us-west-2.amazonaws.com/model/"
                                                 "us.anthropic.claude-haiku-5-5/converse"))
        self.assertEqual(headers["Authorization"], f"Bearer {KEY}")
        self.assertNotIn(KEY, url + json.dumps(payload))
        self.assertNotIn("temperature", payload["inferenceConfig"])
        self.assertEqual((provider.input_tokens, provider.output_tokens, provider.call_count), (100, 20, 1))

    def test_model_names_cannot_change_the_address(self):
        bedrock, _ = client()
        self.assertEqual(bedrock.url("a/../b?x:0", "invoke"),
                         "https://bedrock-runtime.us-west-2.amazonaws.com/model/a%2F..%2Fb%3Fx%3A0/invoke")

    def test_failures_are_typed_and_retries_are_bounded(self):
        for failure, expected, calls in ((HttpStatusError(403), ProviderAuthenticationError, 1),
                                         (HttpStatusError(404), ModelNotFoundError, 1),
                                         (HttpStatusError(429), ProviderRateLimitError, 2)):
            bedrock, transport = client(failure, failure)
            provider = BedrockProvider(bedrock, "m", max_retries=1, sleep=lambda _: None)
            with self.subTest(failure=failure), self.assertRaises(expected):
                provider.answer("Q?", EVIDENCE)
            self.assertEqual(len(transport.calls), calls)
        for broken in (converse("{}", stopReason="max_tokens"), {}, {"output": {"message": {"content": "x"}}}):
            bedrock, _ = client(broken)
            with self.subTest(broken=broken), self.assertRaises(ProviderResponseError):
                BedrockProvider(bedrock, "m").answer("Q?", EVIDENCE)

    def test_a_missing_key_fails_before_any_request(self):
        bedrock, transport = client(key="")
        provider = BedrockProvider(bedrock, "m")
        with self.assertRaises(ProviderAuthenticationError):
            provider.answer("Q?", EVIDENCE)
        self.assertFalse(provider.readiness().available)
        self.assertEqual(transport.calls, [])


class EmbeddingTests(unittest.TestCase):
    def test_cohere_batches_and_distinguishes_documents_from_questions(self):
        def reply(payload):
            return {"embeddings": {"float": [[float(len(text))] * 4 for text in payload["texts"]]}}
        bedrock, transport = client(reply, reply, reply)
        embedding = BedrockEmbedding(bedrock, "cohere.embed-v4:0", dimension=4)
        vectors = embedding.embed_many(["x" * (number + 1) for number in range(100)])
        self.assertEqual([vector[0] for vector in vectors], [float(number + 1) for number in range(100)])
        self.assertEqual([len(call[3]["texts"]) for call in transport.calls], [96, 4])
        embedding.embed("question")
        self.assertEqual([call[3]["input_type"] for call in transport.calls],
                         ["search_document", "search_document", "search_query"])

    def test_titan_sends_one_text_at_a_time(self):
        bedrock, transport = client({"embedding": [1, 0]}, {"embedding": [0, 1]})
        self.assertEqual(BedrockEmbedding(bedrock, "amazon.titan-embed-text-v2:0", dimension=2)
                         .embed_many(["a", "b"]), [[1.0, 0.0], [0.0, 1.0]])
        self.assertEqual(transport.calls[0][3]["inputText"], "a")

    def test_bad_vectors_and_outages_are_rejected(self):
        for reply, expected in (({"embeddings": {"float": [[1.0]]}}, EmbeddingDimensionError),
                                ({"embeddings": {"float": []}}, EmbeddingResponseError),
                                ({"embeddings": {"float": [[float("nan"), 1.0]]}}, EmbeddingResponseError),
                                ({}, EmbeddingResponseError), (HttpStatusError(400), EmbeddingUnavailableError),
                                (HttpTimeoutError(), EmbeddingUnavailableError)):
            bedrock, _ = client(reply)
            with self.subTest(reply=reply), self.assertRaises(expected):
                BedrockEmbedding(bedrock, "cohere.embed-v4:0", dimension=2).embed("text")


class RerankerTests(unittest.TestCase):
    def test_scores_return_in_passage_order(self):
        bedrock, transport = client({"results": [{"index": 1, "relevance_score": 0.9},
                                                 {"index": 0, "relevance_score": 0.1}]})
        self.assertEqual(BedrockReranker(bedrock, "cohere.rerank-v3-5:0").score("q", ["a", "b"]), [0.1, 0.9])
        self.assertEqual(transport.calls[0][3], {"query": "q", "documents": ["a", "b"], "top_n": 2, "api_version": 2})
        bedrock, transport = client({"results": [{"index": 0, "relevance_score": 0.5}]})
        BedrockReranker(bedrock, "amazon.rerank-v1:0").score("q", ["a"])
        self.assertNotIn("api_version", transport.calls[0][3])

    def test_pairs_use_one_request_per_question(self):
        def reply(payload):
            return {"results": [{"index": n, "relevance_score": len(text) / 10}
                                for n, text in enumerate(payload["documents"])]}
        bedrock, transport = client(reply, reply)
        scores = BedrockReranker(bedrock, "cohere.rerank-v3-5:0").score_pairs(
            [("q1", "a"), ("q2", "bb"), ("q1", "ccc")])
        self.assertEqual(scores, [0.1, 0.2, 0.3])
        self.assertEqual([call[3]["documents"] for call in transport.calls], [["a", "ccc"], ["bb"]])

    def test_incomplete_rankings_and_outages_fail_closed(self):
        for reply in ({"results": []}, {"results": [{"index": 5, "relevance_score": 1}]}, {}, HttpStatusError(500)):
            bedrock, _ = client(reply)
            with self.subTest(reply=reply), self.assertRaises(DependencyUnavailableError):
                BedrockReranker(bedrock, "cohere.rerank-v3-5:0").score("q", ["a"])

    def test_without_a_reranker_the_search_order_is_kept(self):
        scores = NoReranker().score("q", ["a", "b", "c"])
        self.assertEqual(scores, sorted(scores, reverse=True))


class ConfigurationTests(unittest.TestCase):
    def settings(self, **values):
        with tempfile.TemporaryDirectory() as temporary:
            return Settings.load(dotenv_path=Path(temporary) / "missing.env", environ={}, explicit=values)

    def test_one_configuration_selects_every_bedrock_part_without_local_models(self):
        settings = self.settings(embedding_provider="bedrock", embedding_model="cohere.embed-v4:0",
                                 embedding_dimension=1024, reranker_provider="bedrock", answer_provider="bedrock",
                                 answer_model="m", retrieval_profile="hybrid", bedrock_api_key=KEY)
        self.assertIsInstance(build_embedding(settings), BedrockEmbedding)
        self.assertIsInstance(build_reranker(settings, None), BedrockReranker)
        provider = build_answer_provider(settings, None)
        self.assertIsInstance(provider, BedrockProvider)
        self.assertTrue(provider.readiness().available)
        self.assertNotIn(KEY, json.dumps(settings.diagnostics()) + repr(settings) + json.dumps(provider.identity()))

    def test_the_model_free_configuration_needs_nothing(self):
        settings = self.settings(answer_provider="extractive", reranker_provider="none", retrieval_profile="hybrid")
        self.assertIsInstance(build_answer_provider(settings, None), ExtractiveProvider)

    def test_bad_values_are_rejected(self):
        for values in ({"bedrock_region": "evil.example/"}, {"bedrock_region": ""}, {"answer_provider": "other"},
                       {"reranker_provider": "other"}, {"embedding_provider": "other"},
                       {"retrieval_profile": "hybrid"}):
            with self.subTest(values=values), self.assertRaises(ConfigurationError):
                self.settings(**values)

    def test_adapters_never_open_a_connection_when_built(self):
        with patch("urllib.request.urlopen", side_effect=AssertionError("no network")):
            settings = self.settings(embedding_provider="bedrock", answer_provider="bedrock",
                                     reranker_provider="bedrock")
            build_embedding(settings).readiness()
            build_answer_provider(settings, None).readiness()
