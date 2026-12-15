"""Shared local model transport and resource admission contracts."""
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from graphmind.errors import ProviderResponseError, QueryCapacityError
from graphmind.locking import exclusive_file_lock
from graphmind.providers import OllamaProvider
from graphmind.rag.components.local_inference import LocalInference
from graphmind.rag.components.embeddings import OllamaEmbedding


class LocalModelAdmissionTests(unittest.TestCase):
    def test_only_a_question_gets_the_instruction_its_model_was_trained_with(self):
        sent = []

        class Transport:
            def request_json(self, method, url, **options):
                if method == "GET":
                    return {"models": [{"name": name, "digest": "a" * 64, "details": {"quantization_level": "Q8_0"}}
                                       for name in ("qwen3-embedding:0.6b", "bge-m3:latest")]}
                sent.extend(options["payload"]["input"])
                return {"embeddings": [[1.0] * 64 for _ in options["payload"]["input"]]}
        for model in ("qwen3-embedding:0.6b", "bge-m3"):
            embedding = OllamaEmbedding("http://127.0.0.1:21434", model, model, dimension=64, transport=Transport())
            embedding.embed("Who manages Payments?")
            embedding.embed_many(["Asha manages Payments."])
        self.assertTrue(sent[0].startswith("Instruct: "))
        self.assertTrue(sent[0].endswith("\nQuery:Who manages Payments?"))
        self.assertEqual(sent[1:], ["Asha manages Payments.", "Who manages Payments?", "Asha manages Payments."])

    def test_local_chat_and_workers_share_admission_and_release_ollama_weights(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            inference = LocalInference(root)
            class Transport:
                post_calls = 0
                def request_json(self, method, url, **options):
                    if method == "GET":
                        return {"models": [{"name": "bge-m3:latest", "digest": "a" * 64,
                                            "details": {"quantization_level": "F16"}}]}
                    self.post_calls += 1
                    self.body = options["payload"]
                    if url.endswith("/api/embed"):
                        return {"embeddings": [[1.0] * 64]}
                    return {"message": {"content": '{"verdicts":[{"id":"C1","supported":true}]}'}}
            transport = Transport()
            provider = OllamaProvider("http://127.0.0.1:21434", "", "gemma4:e2b", mode="local",
                max_retries=0, transport=transport, inference_lock=inference.lock_path)
            embedding = OllamaEmbedding("http://127.0.0.1:21434", "bge-m3", "BAAI/bge-m3",
                                        dimension=64, transport=transport)
            embedding.inference_lock = inference.lock_path
            with exclusive_file_lock(inference.lock_path) as acquired:
                self.assertTrue(acquired)
                with self.assertRaises(QueryCapacityError):
                    provider.check([("A claim", ["A passage"])], "Interval?")
                with self.assertRaises(QueryCapacityError):
                    embedding.embed("Original source text")
                with patch("graphmind.rag.components.local_inference.subprocess.run") as worker:
                    with self.assertRaises(QueryCapacityError):
                        inference.run("rerank", {"pairs": []})
                    worker.assert_not_called()
            self.assertEqual(provider.call_count, 0)
            self.assertEqual(transport.post_calls, 0)
            self.assertEqual(len(embedding.embed("Original source text")), 64)
            self.assertEqual(transport.body["keep_alive"], "0")
            provider.check([("A claim", ["A passage"])], "Interval?")
            self.assertEqual(transport.body["keep_alive"], "0")
            # Storing texts lets a question go first; a question's own search does not wait for itself.
            turns = []
            embedding.take_turn = lambda: turns.append(1)
            embedding.embed("A question")
            self.assertEqual(turns, [])
            embedding.embed_many(["A passage"])
            self.assertEqual(turns, [1])
            # A model in use is waited for, within limits.
            provider.inference_wait = embedding.inference_wait = 5.0
            for request in (lambda: provider.check([("A claim", ["A passage"])], "Interval?"),
                            lambda: embedding.embed("Original source text")):
                held, calls = threading.Event(), transport.post_calls

                def hold():
                    with exclusive_file_lock(inference.lock_path):
                        held.set()
                        time.sleep(0.3)
                other = threading.Thread(target=hold)
                other.start()
                held.wait()
                started = time.monotonic()
                request()
                self.assertGreater(time.monotonic() - started, 0.2)
                self.assertEqual(transport.post_calls, calls + 1)
                other.join()
