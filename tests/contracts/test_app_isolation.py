"""Nobody reads a document outside their own collections, through any interface."""
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from starlette.testclient import TestClient

from graphmind.access import HOST_ACCESS, SHARED_OWNER, Access, access_for
from graphmind.domain import Outcome
from graphmind.embeddings import HashEmbedding
from graphmind.errors import (
    CollectionConflictError, DocumentNotFoundError, GraphMindError, ManifestUnavailableError,
    PathValidationError, UnsupportedFileError,
)
from graphmind.identity import IdentityPrincipal
from graphmind.product_server import ACCESS_COOKIE, CSRF_COOKIE, create_product_server
from graphmind.providers import ExtractiveProvider
from graphmind.reader import ReaderService
from graphmind.service import GraphMindApplication
from graphmind.storage import MemoryGraphStore, MemoryVectorStore
from tests.support.identity import FakeAuthority, identity_settings

READ, WRITE = "graphmind:read", "graphmind:write"
QUESTION = "What is the zephyr launch code?"
SECRETS = {"red": "ORCHID", "blue": "MAGNOLIA", "shared": "TULIP"}


class FixtureReranker:
    def score(self, question, passages):
        return [0.9] * len(passages)

    def score_pairs(self, pairs):
        return [0.9] * len(pairs)


def principal(subject, kind="app", role="app", scopes=(READ, WRITE)):
    return IdentityPrincipal(
        subject=subject, email="" if kind == "app" else f"{subject}@example.test",
        client_id=f"app-{subject}" if kind == "app" else "graphmind-web", scopes=scopes,
        expires_at=int(time.time()) + 600, issuer=FakeAuthority.issuer_url,
        audience=("https://rag.example.test/mcp",), kind=kind, role=role)


CALLERS = {
    "red-token": principal("red"),
    "blue-token": principal("blue"),
    "person-token": principal("person", "person", "reader", (READ,)),
    "admin-token": principal("admin", "person", "admin", (READ,)),
}
VISIBLE = {"red-token": {"red"}, "blue-token": {"blue"}, "person-token": {"shared"},
           "admin-token": {"red", "blue", "shared"}}


class IsolationCase(unittest.TestCase):
    profile = "hybrid"

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.settings = replace(identity_settings(root), retrieval_profile=self.profile,
                                reranker_dir=str(root / "unused"), embedding_dimension=64,
                                retrieval_graph_scope="document")
        embedding = HashEmbedding(64)
        self.app = GraphMindApplication(
            self.settings, vector=MemoryVectorStore(embedding), hybrid_vector=MemoryVectorStore(embedding),
            graph=MemoryGraphStore(), provider=ExtractiveProvider(), reranker=FixtureReranker())
        self.addCleanup(self.app.close)
        self.collections = {"shared": self.settings.collection_id}
        for owner in ("red", "blue"):
            self.collections[owner] = f"collection-{owner}"
            self.app.metadata.register_collection(self.collections[owner], owner, "Manuals")
        # Every collection holds the same file name and links to the others' files.
        self.documents = {name: self.upload(name, "codes.txt",
            f"The zephyr launch code is {SECRETS[name]}. See [[codes.txt]] and [[extra-red.txt]] "
            "and [[extra-blue.txt]].") for name in self.collections}
        self.extra = {name: self.upload(name, f"extra-{name}.txt",
            f"More zephyr launch code detail: {SECRETS[name]}.") for name in ("red", "blue")}
        self.reader = ReaderService(self.app)

    def upload(self, name, filename, text):
        submission = self.app.ingestion.prepare_upload(text.encode(), filename,
                                                       collection_id=self.collections[name])
        self.app.jobs.run_job(submission.job.job_id)
        return submission.document.document_id

    def access(self, token):
        return access_for(CALLERS[token], self.app.metadata, write_scope=WRITE)

    def assert_only(self, token, payload):
        """The payload shows something the caller may see and nothing they may not."""
        text = payload if isinstance(payload, str) else json.dumps(payload)
        for name, secret in SECRETS.items():
            if name not in VISIBLE[token]:
                self.assertNotIn(secret, text, f"{token} saw {name}")
                self.assertNotIn(self.documents[name], text, f"{token} learned about a {name} document")


class AccessRuleTests(IsolationCase):
    def test_each_kind_of_caller_gets_the_documented_collections(self):
        self.assertEqual(self.access("red-token"), Access(frozenset({"collection-red"}), frozenset({"collection-red"})))
        self.assertEqual(self.access("person-token"), Access(frozenset({"default"})))
        self.assertEqual(self.access("admin-token"), Access(None, frozenset()))
        rules = lambda who: access_for(who, self.app.metadata, write_scope=WRITE)
        # Reading never implies writing, and an ordinary person can never write.
        self.assertFalse(rules(principal("red", scopes=(READ,))).can_write("collection-red"))
        self.assertFalse(rules(principal("p", "person", "reader", (READ, WRITE))).can_write("default"))
        self.assertTrue(rules(principal("a", "person", "admin", (READ, WRITE))).can_write("collection-red"))
        # Unknown kinds and apps without collections see nothing.
        self.assertEqual(rules(principal("red", kind="robot")), Access(frozenset()))
        self.assertEqual(rules(principal("nobody")).readable, frozenset())
        # An app cannot reach another app's data by having a similar name.
        self.assertFalse(rules(principal("RED")).can_read("collection-red"))

    def test_a_collection_keeps_its_owner(self):
        for owner, name in (("blue", "Anything"), (SHARED_OWNER, "Anything")):
            with self.assertRaises(CollectionConflictError):
                self.app.metadata.register_collection("collection-red", owner, name)
        with self.assertRaises(CollectionConflictError):
            self.app.metadata.register_collection("another-id", "red", "Manuals")
        self.assertEqual(self.app.metadata.collection_ids("red"), frozenset({"collection-red"}))

    def test_reader_methods_cannot_be_called_without_saying_whose_access(self):
        for call in (lambda: self.reader.ask(QUESTION), lambda: self.reader.search_documents(QUESTION),
                     lambda: self.reader.catalog(), lambda: self.reader.fetch_document(self.documents["red"]),
                     lambda: self.reader.fetch_asset(self.documents["red"]),
                     lambda: self.reader.validate_result({})):
            with self.assertRaises(TypeError):
                call()


class SearchIsolationTests(IsolationCase):
    def test_search_and_answers_stay_inside_the_callers_collections(self):
        for token in CALLERS:
            with self.subTest(token=token):
                found = self.reader.search_documents(QUESTION, access=self.access(token), limit=20)
                self.assertTrue(found["results"])
                self.assert_only(token, found)
                self.assert_only(token, self.reader.ask(QUESTION, access=self.access(token)))
                self.assert_only(token, self.reader.catalog(access=self.access(token)))

    def test_naming_another_apps_document_looks_like_a_missing_one(self):
        access = self.access("red-token")
        foreign = self.documents["blue"]
        for call in (lambda i: self.reader.ask(QUESTION, access=access, document_ids=(i,)),
                     lambda i: self.reader.search_documents(QUESTION, access=access, document_ids=(i,)),
                     lambda i: self.reader.fetch_document(i, access=access),
                     lambda i: self.reader.fetch_asset(i, access=access),
                     lambda i: self.reader.fetch_asset(i, access=access, page_number=1)):
            errors = []
            for identifier in (foreign, "no-such-document"):
                with self.assertRaises(DocumentNotFoundError) as raised:
                    call(identifier)
                errors.append((raised.exception.code, str(raised.exception)))
            self.assertEqual(errors[0], errors[1])

    def test_a_search_mistake_is_stopped_before_any_text_reaches_the_model(self):
        leaked = self.app.retrieval.retrieve(QUESTION)
        self.assertTrue(any("MAGNOLIA" in item.excerpt for item in leaked))
        with patch.object(self.app.retrieval, "retrieve_scoped", return_value=leaked), \
                patch.object(self.app.answers.provider, "answer") as model:
            with self.assertRaises(GraphMindError):
                self.reader.ask(QUESTION, access=self.access("red-token"))
            with self.assertRaises(ManifestUnavailableError):
                self.reader.search_documents(QUESTION, access=self.access("red-token"))
            model.assert_not_called()

    def test_a_caller_with_no_collections_gets_nothing(self):
        result = self.reader.ask(QUESTION, access=Access(frozenset()))
        self.assertEqual(result["outcome"], Outcome.INSUFFICIENT_EVIDENCE.value)
        self.assertEqual(self.reader.catalog(access=Access(frozenset()))["documents"], [])

    def test_the_host_operator_still_sees_everything(self):
        listed = {item["document_id"] for item in self.reader.catalog(access=HOST_ACCESS)["documents"]}
        self.assertEqual(listed, {*self.documents.values(), *self.extra.values()})


class LegacySearchIsolationTests(SearchIsolationTests):
    profile = "legacy"


class UploadIdentityTests(IsolationCase):
    def test_the_same_file_name_in_two_collections_is_two_documents(self):
        self.assertEqual(len(set(self.documents.values())), 3)

    def test_uploading_the_same_name_again_replaces_that_document(self):
        again = self.upload("red", "Codes.TXT", "The zephyr launch code is now PEONY.")
        self.assertEqual(again, self.documents["red"])
        found = json.dumps(self.reader.search_documents(QUESTION, access=self.access("red-token")))
        self.assertIn("PEONY", found)
        self.assertNotIn("MAGNOLIA", found)

    def test_unsafe_or_unsupported_names_are_rejected(self):
        for name, error in (("", PathValidationError), ("../..", UnsupportedFileError),
                            ("a\x00b.txt", PathValidationError), ("x" * 300 + ".txt", PathValidationError),
                            ("run.exe", UnsupportedFileError), (".pdf", UnsupportedFileError)):
            with self.subTest(name=name), self.assertRaises(error):
                self.app.ingestion.prepare_upload(b"text", name, collection_id="collection-red")
        submission = self.app.ingestion.prepare_upload(b"text", "C:\\private\\..\\notes.txt",
                                                       collection_id="collection-red")
        self.assertEqual(submission.document.display_name, "notes.txt")


class DeletionTests(IsolationCase):
    def test_deleting_a_document_removes_its_text_from_the_database(self):
        identifier = self.documents["red"]
        database = self.app.settings.sqlite_path
        deletion = self.app.ingestion.prepare_delete(identifier)
        self.app.jobs.run_job(deletion.job.job_id)
        connection = sqlite3.connect(database)
        self.addCleanup(connection.close)
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM chunks WHERE document_id=?",
                                            (identifier,)).fetchone()[0], 0)
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM graphmind_lexical WHERE body LIKE '%ORCHID. See%'")
                         .fetchone()[0], 0)
        # Other documents keep theirs.
        self.assertGreater(connection.execute("SELECT COUNT(*) FROM chunks WHERE document_id=?",
                                              (self.extra["red"],)).fetchone()[0], 0)
        self.app.jobs.run_job(self.app.ingestion.prepare_delete(self.extra["red"]).job.job_id)
        # Nothing readable is left anywhere in the file, not even in freed pages.
        self.assertNotIn(b"ORCHID", database.read_bytes())
        self.assertNotIn(b"orchid", database.read_bytes())

    def test_a_deleted_document_can_be_uploaded_again(self):
        self.app.jobs.run_job(self.app.ingestion.prepare_delete(self.documents["red"]).job.job_id)
        again = self.upload("red", "codes.txt", "The zephyr launch code is ORCHID. Restored.")
        self.assertEqual(again, self.documents["red"])
        self.assertIn("Restored", json.dumps(
            self.reader.search_documents(QUESTION, access=self.access("red-token"))))


class InterfaceIsolationTests(IsolationCase):
    """The same rules through the real web and MCP routes."""

    def setUp(self):
        super().setUp()
        authority = FakeAuthority()
        authority.valid_tokens = dict(CALLERS)
        _, asgi = create_product_server(self.settings, self.app, authority=authority)
        self.client = TestClient(asgi, base_url=self.settings.public_base_url)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def browser(self, token):
        self.client.cookies.clear()
        self.client.cookies.set(ACCESS_COOKIE, token)
        self.client.cookies.set(CSRF_COOKIE, "fixture")
        return {"Origin": self.settings.public_base_url, "X-GraphMind-CSRF": "fixture"}

    def mcp(self, token, method, params):
        self.client.cookies.clear()
        response = self.client.post("/mcp", headers={
            "Accept": "application/json, text/event-stream", "Authorization": f"Bearer {token}",
            "Mcp-Protocol-Version": "2025-11-25"},
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        self.assertEqual(response.status_code, 200, response.text)
        return response.text

    def test_browser_pages_respect_the_rules(self):
        for token in ("person-token", "admin-token"):
            headers = self.browser(token)
            for path, body in (("/api/ask", {"question": QUESTION}), ("/api/catalog", {}),
                               ("/api/search", {"query": QUESTION, "limit": 20})):
                with self.subTest(token=token, path=path):
                    response = self.client.post(path, json=body, headers=headers)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assert_only(token, response.text)
            for name, identifier in self.documents.items():
                expected = 200 if name in VISIBLE[token] else 404
                for path in (f"/documents/{identifier}", f"/documents/{identifier}/original"):
                    with self.subTest(token=token, path=path, name=name):
                        self.assertEqual(self.client.get(path).status_code, expected)
            denied = self.client.post("/api/ask", headers=headers, json={
                "question": QUESTION, "document_ids": [self.documents["blue"]]})
            self.assertEqual(denied.status_code, 200 if token == "admin-token" else 404)

    def test_a_program_cannot_use_a_browser_session(self):
        headers = self.browser("red-token")
        self.assertEqual(self.client.post("/api/ask", json={"question": QUESTION}, headers=headers).status_code, 401)
        self.assertEqual(self.client.get(f"/documents/{self.documents['red']}").status_code, 401)

    def test_mcp_tools_and_resources_respect_the_rules(self):
        for token in CALLERS:
            for tool, arguments in (("ask", {"question": QUESTION}), ("list_documents", {}),
                                    ("search_documents", {"query": QUESTION, "limit": 20})):
                with self.subTest(token=token, tool=tool):
                    text = self.mcp(token, "tools/call", {"name": tool, "arguments": arguments})
                    self.assertIn('"isError":false', text)
                    self.assert_only(token, text)
            for name, identifier in self.documents.items():
                with self.subTest(token=token, name=name):
                    fetched = self.mcp(token, "tools/call", {"name": "fetch_document",
                                                             "arguments": {"document_id": identifier}})
                    resource = self.mcp(token, "resources/read", {"uri": f"graphmind://documents/{identifier}"})
                    for text in (fetched, resource):
                        if name in VISIBLE[token]:
                            self.assertIn(SECRETS[name], text)
                        else:
                            self.assertNotIn(SECRETS[name], text)
