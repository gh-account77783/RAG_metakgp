"""The Documents page: administrators add and delete documents; readers only look."""
from dataclasses import replace
from unittest.mock import patch

from starlette.testclient import TestClient

from graphmind.errors import ManifestUnavailableError, QueryCapacityError
from graphmind.product_server import ACCESS_COOKIE, CSRF_COOKIE, create_product_server
from tests.contracts.test_app_isolation import CALLERS, READ, WRITE, IsolationCase, principal
from tests.support.identity import FakeAuthority


class LibraryCase(IsolationCase):
    def setUp(self):
        super().setUp()
        self.authority = FakeAuthority()
        # The web sign-in asks for the upload permission for everyone; the role decides.
        self.authority.valid_tokens = dict(CALLERS) | {
            "web-admin": principal("boss", "person", "admin", (READ, WRITE)),
            "web-reader": principal("guest", "person", "reader", (READ, WRITE))}
        _, asgi = create_product_server(self.settings, self.app, authority=self.authority)
        self.client = TestClient(asgi, base_url=self.settings.public_base_url, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def post(self, path, token="web-admin", headers=None, **options):
        self.client.cookies.clear()
        if token:
            self.client.cookies.set(ACCESS_COOKIE, token)
        self.client.cookies.set(CSRF_COOKIE, "fixture")
        return self.client.post(path, headers={"Origin": self.settings.public_base_url,
                                               "X-GraphMind-CSRF": "fixture"} | (headers or {}), **options)

    def upload_file(self, name="guide.txt", content=b"The harbour gate opens at 06:30.", token="web-admin",
                    query="", **headers):
        return self.post("/api/upload" + query, token, headers={"X-GraphMind-Filename": name} | headers,
                         content=content)

    def library(self, token="web-admin"):
        response = self.post("/api/documents", token, json={})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def names(self, token="web-admin"):
        return {item["collection_id"]: [doc["name"] for doc in item["documents"]]
                for item in self.library(token)["collections"]}

    def assert_error(self, response, status, code):
        self.assertEqual((response.status_code, response.json()["error"]), (status, code), response.text)


class AdministratorTests(LibraryCase):
    def test_upload_ask_and_delete_from_the_page(self):
        response = self.upload_file("Gate%20hours.txt")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["document"]["status"], "processing")
        self.assertIn("Gate hours.txt", self.names()["default"])
        self.app.jobs.run_job(body["job"]["job_id"])
        identifier = body["document"]["document_id"]
        found = {doc["document_id"]: doc for item in self.library()["collections"] for doc in item["documents"]}
        self.assertEqual(found[identifier]["status"], "ready")
        answer = self.post("/api/ask", json={"question": "When does the harbour gate open?",
                                             "document_ids": [identifier]}).json()
        self.assertIn("06:30", answer["answer"])
        self.assertIn(answer["sentences"][0]["support"], ("supported", "unsupported", "unchecked"))
        deleted = self.post("/api/documents/delete", json={"document_id": identifier})
        self.assertEqual((deleted.status_code, deleted.json()["operation"]), (200, "delete"))
        self.assertNotIn("Gate hours.txt", self.names()["default"])
        self.assert_error(self.post("/api/documents/delete", json={"document_id": identifier}),
                          404, "document_not_found")

    def test_the_list_groups_documents_by_collection_and_explains_failures(self):
        library = self.library()
        self.assertTrue(library["can_upload"])
        self.assertEqual(self.names(), {"default": ["codes.txt"], "collection-red": ["codes.txt", "extra-red.txt"],
                                        "collection-blue": ["codes.txt", "extra-blue.txt"]})
        self.assertEqual([item["collection_id"] for item in library["collections"] if item["shared"]], ["default"])
        submission = self.app.ingestion.prepare_upload(b"Words", "bad.txt", collection_id="default")
        with patch.object(self.app.hybrid.vector, "upsert_version", side_effect=RuntimeError("broken store")):
            with self.assertRaises(Exception):
                self.app.jobs.run_job(submission.job.job_id)
        shared = next(item for item in self.library()["collections"] if item["shared"])
        failed = next(doc for doc in shared["documents"] if doc["name"] == "bad.txt")
        self.assertEqual((failed["status"], failed["error_code"]), ("failed", "internal_error"))

    def test_a_document_can_go_into_a_chosen_collection(self):
        self.assertEqual(self.upload_file(query="?collection_id=collection-red").status_code, 200)
        self.assertIn("guide.txt", self.names()["collection-red"])
        self.assertNotIn("guide.txt", self.names()["default"])
        self.assert_error(self.upload_file(query="?collection_id=unknown"), 404, "collection_not_found")

    def test_bad_files_get_a_useful_reason(self):
        self.assert_error(self.upload_file("tool.exe"), 415, "unsupported_file")
        self.assert_error(self.upload_file(content=b""), 422, "empty_document")
        self.assert_error(self.upload_file("a%00b.txt"), 422, "invalid_path")
        self.assert_error(self.upload_file("%ff.txt"), 400, "invalid_request")
        self.assertEqual(self.upload_file("..%2Fescape.txt").json()["document"]["name"], "escape.txt")
        self.assert_error(self.upload_file(""), 422, "invalid_path")

    def test_a_file_that_is_too_large_is_refused_while_it_streams(self):
        _, asgi = create_product_server(replace(self.settings, max_file_bytes=1000), self.app,
                                        authority=self.authority)
        read = 0

        def chunks():
            nonlocal read
            for _ in range(1000):
                read += 10_000
                yield b"a" * 10_000
        with TestClient(asgi, base_url=self.settings.public_base_url) as self.client:
            self.assert_error(self.upload_file(content=chunks()), 413, "document_too_large")
            self.assert_error(self.upload_file(**{"Content-Length": "999999999"}), 413, "document_too_large")
            self.assertNotIn("guide.txt", self.names()["default"])

    def test_another_upload_in_progress_is_a_clear_retry(self):
        with patch.object(self.app.ingestion, "prepare_upload", side_effect=QueryCapacityError("busy")):
            self.assert_error(self.upload_file(), 503, "query_capacity_exceeded")

    def test_internal_details_never_reach_the_page(self):
        with patch.object(self.app.ingestion, "prepare_upload", side_effect=ManifestUnavailableError("C:/secret")):
            response = self.upload_file()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("secret", response.text)


class ReaderTests(LibraryCase):
    def test_readers_see_the_shared_documents_and_cannot_change_anything(self):
        for token in ("person-token", "web-reader"):
            with self.subTest(token=token):
                library = self.library(token)
                self.assertFalse(library["can_upload"])
                self.assertEqual(self.names(token), {"default": ["codes.txt"]})
                self.assert_error(self.upload_file(token=token), 403, "authorization_denied")
                self.assert_error(self.post("/api/documents/delete", token, json={
                    "document_id": self.documents["shared"]}), 403, "authorization_denied")
                # Someone else's document looks like a missing one, not a forbidden one.
                for hidden in (self.documents["red"], "unknown"):
                    self.assert_error(self.post("/api/documents/delete", token, json={"document_id": hidden}),
                                      404, "document_not_found")
        self.assertEqual(self.names("admin-token")["default"], ["codes.txt"])

    def test_an_administrator_without_the_upload_permission_only_looks(self):
        self.assertFalse(self.library("admin-token")["can_upload"])
        self.assert_error(self.upload_file(token="admin-token"), 403, "authorization_denied")

    def test_apps_and_strangers_have_no_page(self):
        for token in ("red-token", None):
            for path in ("/api/documents", "/api/documents/delete", "/api/upload"):
                with self.subTest(token=token, path=path):
                    self.assert_error(self.post(path, token, json={}), 401, "authentication_required")

    def test_a_foreign_site_cannot_upload_or_delete(self):
        for headers in ({"Origin": "https://evil.example"}, {"X-GraphMind-CSRF": "guess"}):
            self.assert_error(self.upload_file(**headers), 403, "csrf_denied")
            self.assert_error(self.post("/api/documents/delete", headers=headers, json={
                "document_id": self.documents["red"]}), 403, "csrf_denied")
        self.assertIn("codes.txt", self.names()["collection-red"])

    def test_access_removed_while_listing_withholds_the_list(self):
        original = self.app.metadata.list_documents

        def revoke():
            self.authority.valid_tokens.pop("web-admin")
            return original()
        with patch.object(self.app.metadata, "list_documents", side_effect=revoke):
            response = self.post("/api/documents", json={})
        self.assert_error(response, 401, "authorization_revoked")
        self.assertNotIn("codes.txt", response.text)

    def test_the_access_log_hides_names_and_identifiers(self):
        with self.assertLogs("graphmind.access", "INFO") as logs:
            self.upload_file("private-name.txt", query="?collection_id=collection-red")
            self.post("/api/documents", json={})
        self.assertIn("POST /api/upload 200", logs.output[0])
        self.assertNotIn("private-name", "".join(logs.output))
        self.assertNotIn("collection-red", "".join(logs.output))
