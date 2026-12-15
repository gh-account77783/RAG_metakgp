"""What an administrator sees about an installation."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from graphmind.config import Settings
from graphmind.errors import ProviderAuthenticationError
from graphmind.http_client import HttpStatusError
from graphmind.overview import check_models, models_in_use

SECRET = "fixture-secret-value"


class ModelTests(unittest.TestCase):
    def settings(self, **values):
        with tempfile.TemporaryDirectory() as temporary:
            return Settings.load(dotenv_path=Path(temporary) / "missing.env", environ={}, explicit={
                "data_dir": temporary, "retrieval_profile": "hybrid", "answer_provider": "openai",
                "openai_base_url": "https://models.example.test/v1", "openai_api_key": SECRET,
                "answer_model": "chat-1", "embedding_provider": "openai", "embedding_model": "search-1",
                "reranker_provider": "none", **values})

    def found(self, **values):
        return [(item["use"], item["model"], item["where"]) for item in models_in_use(self.settings(**values))]

    def test_each_model_is_named_with_where_it_runs_and_never_its_key(self):
        self.assertEqual(self.found(), [("answers", "chat-1", "models.example.test"),
                                        ("search", "search-1", "models.example.test")])
        self.assertEqual(self.found(embedding_provider="ollama", embedding_model="m", embedding_dimension=1024,
                                    reranker_provider="bedrock",
                                    reranker_model="rank-1", facts_base_url="https://facts.example.test/v1",
                                    facts_model="facts-1", facts_api_key=SECRET),
                         [("answers", "chat-1", "models.example.test"), ("search", "m", "this computer"),
                          ("ranking", "rank-1", "Amazon Bedrock, us-west-2"),
                          ("facts", "facts-1", "facts.example.test")])
        own = {"check_base_url": "https://check.example.test/v1", "check_model": "check-1", "check_api_key": SECRET}
        self.assertIn(("checks", "check-1", "check.example.test"), self.found(**own))
        self.assertNotIn("checks", [use for use, *_ in self.found(**own, answer_check=False)])
        self.assertEqual(self.found(answer_provider="extractive", embedding_provider="hash"), [])
        self.assertNotIn(SECRET, json.dumps(models_in_use(self.settings(embedding_api_key=SECRET))))

    def test_the_checking_model_is_tried_too(self):
        tried = []
        app = SimpleNamespace(
            settings=self.settings(check_base_url="https://check.example.test/v1", check_model="check-1",
                                   check_api_key=SECRET),
            answers=SimpleNamespace(provider=SimpleNamespace(answer=lambda *_: None),
                                    checker=SimpleNamespace(check=lambda *asked: tried.append(asked) or [True])),
            embedding=SimpleNamespace(embed=lambda text: [0.0]))
        self.assertTrue(all(item["works"] for item in check_models(app)))
        self.assertEqual(len(tried), 1)

    def test_checking_says_which_model_fails_and_why(self):
        def refuse(*_):
            raise ProviderAuthenticationError("Answer-provider credentials were rejected") from HttpStatusError(401)

        def unclear(*_):
            raise KeyError("results")
        app = SimpleNamespace(
            settings=self.settings(reranker_provider="cohere", reranker_base_url="https://rank.example.test",
                                   reranker_api_key=SECRET, reranker_model="rank-1"),
            answers=SimpleNamespace(provider=SimpleNamespace(answer=refuse)),
            embedding=SimpleNamespace(embed=lambda text: [0.0]),
            hybrid=SimpleNamespace(reranker=SimpleNamespace(ask=unclear, score=lambda *_: [1.0, 0.5])))
        found = {item["use"]: (item["works"], item["problem"]) for item in check_models(app)}
        self.assertEqual(found["search"], (True, ""))
        self.assertEqual(found["answers"][0], False)
        self.assertIn("credentials were rejected: HTTP request failed with status 401", found["answers"][1])
        self.assertEqual(found["ranking"], (False, "It answered in a form that is not understood"))


if __name__ == "__main__":
    unittest.main()
