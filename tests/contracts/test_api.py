"""The REST API: sign-in on every route, one app per set of documents, honest errors."""
from dataclasses import replace
import json
from pathlib import Path
from unittest.mock import patch

from starlette.testclient import TestClient

from graphmind.api import _STATUS
from graphmind.errors import IdentityUnavailableError, OcrRequiredError
from graphmind.product_server import ACCESS_COOKIE, create_product_server
from graphmind.reader import ReaderService
from tests.contracts.test_app_isolation import CALLERS, QUESTION, READ, IsolationCase, principal
from tests.support.identity import FakeAuthority


class ApiCase(IsolationCase):
    def setUp(self):
        super().setUp()
        self.authority = FakeAuthority()
        self.authority.valid_tokens = dict(CALLERS) | {
            "read-only-token": principal("red", scopes=(READ,)), "new-token": principal("new")}
        _, asgi = create_product_server(self.settings, self.app, authority=self.authority)
        self.client = TestClient(asgi, base_url=self.settings.public_base_url, raise_server_exceptions=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def call(self, method, path, token="red-token", **options):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return self.client.request(method, "/v1" + path, headers=headers | options.pop("headers", {}), **options)

    def send(self, name, text, token="red-token", **fields):
        return self.call("POST", "/documents", token, files={"file": (name, text)}, data=fields)

    def finish(self, response):
        self.app.jobs.run_job(response.json()["job"]["job_id"])

    def assert_error(self, response, status, code):
        self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(response.json()["error"]["code"], code)
        self.assertEqual(set(response.json()), {"error"})


class SignInTests(ApiCase):
    def test_every_route_needs_a_valid_token_before_anything_else_happens(self):
        paths = json.loads(self.client.get("/v1/openapi.json").text)["paths"]
        self.assertGreaterEqual(len(paths), 6)
        for path, methods in paths.items():
            for method in methods:
                target = path.replace("{document_id}", self.documents["red"]).replace("{job_id}", "any")
                for token in (None, "wrong-token"):
                    with self.subTest(method=method, path=path, token=token):
                        response = self.call(method.upper(), target, token)
                        self.assert_error(response, 401, "authentication_required")
                        self.assertEqual(response.headers["www-authenticate"], "Bearer")
        self.assertEqual(self.client.get("/v1/unknown").status_code, 401)

    def test_a_browser_cookie_is_not_accepted(self):
        self.client.cookies.set(ACCESS_COOKIE, "admin-token")
        self.assert_error(self.call("GET", "/documents", None), 401, "authentication_required")

    def test_an_identity_outage_is_not_mistaken_for_a_bad_token(self):
        with patch.object(self.authority, "verify_token", side_effect=IdentityUnavailableError("offline")):
            self.assert_error(self.call("GET", "/me"), 503, "identity_unavailable")

    def test_access_removed_during_a_request_withholds_the_answer(self):
        original = self.app.answers.query

        def revoke(*args, **kwargs):
            self.authority.valid_tokens.pop("red-token")
            return original(*args, **kwargs)
        with patch.object(self.app.answers, "query", side_effect=revoke):
            response = self.call("POST", "/answer", json={"question": QUESTION})
        self.assert_error(response, 401, "authorization_revoked")
        self.assertNotIn("ORCHID", response.text)

    def test_a_changed_role_or_permission_also_withholds_the_answer(self):
        original = self.app.answers.query
        for change in ({"scopes": (READ,)}, {"role": "admin"}, {"kind": "person"}):
            self.authority.valid_tokens["red-token"] = CALLERS["red-token"]

            def alter(*args, **kwargs):
                self.authority.valid_tokens["red-token"] = replace(CALLERS["red-token"], **change)
                return original(*args, **kwargs)
            with self.subTest(change=change), patch.object(self.app.answers, "query", side_effect=alter):
                self.assert_error(self.call("POST", "/answer", json={"question": QUESTION}), 401,
                                  "authorization_revoked")

    def test_the_published_description_matches_how_calls_really_behave(self):
        schema = json.loads(self.client.get("/v1/openapi.json").text)
        self.assertEqual(schema["servers"], [{"url": "/v1"}])
        self.assertIn("HTTPBearer", schema["components"]["securitySchemes"])
        self.assertNotIn("HTTPValidationError", json.dumps(schema))
        for path, methods in schema["paths"].items():
            for method, call in methods.items():
                with self.subTest(method=method, path=path):
                    self.assertEqual(call["security"], [{"HTTPBearer": []}])
                    self.assertIn("ErrorReply", json.dumps(call["responses"]["401"]))
                    self.assertLessEqual({str(status) for status in _STATUS.values()}, set(call["responses"]))
        refused = self.call("PUT", "/me")
        self.assert_error(refused, 405, "method_not_allowed")
        self.assertIn("GET", refused.headers["allow"])

    def test_me_describes_the_caller(self):
        self.assertEqual(self.call("GET", "/me").json(),
                         {"kind": "app", "client_id": "app-red", "can_upload": True})
        self.assertFalse(self.call("GET", "/me", "read-only-token").json()["can_upload"])
        self.assertEqual(self.call("GET", "/me", "person-token").json()["kind"], "person")


class UploadTests(ApiCase):
    def test_upload_ask_and_delete_from_start_to_finish(self):
        response = self.send("guide.txt", "The harbour gate opens at 06:30 every day.", "new-token")
        self.assertEqual(response.status_code, 202, response.text)
        body = response.json()
        self.assertEqual((body["document"]["status"], body["job"]["status"]), ("processing", "queued"))
        self.finish(response)
        identifier = body["document"]["document_id"]
        self.assertEqual(self.call("GET", f"/documents/{identifier}", "new-token").json()["status"], "ready")
        self.assertEqual(self.call("GET", f"/jobs/{body['job']['job_id']}", "new-token").json()["status"], "succeeded")
        answer = self.call("POST", "/answer", "new-token", json={"question": "When does the harbour gate open?"})
        self.assertEqual(answer.status_code, 200, answer.text)
        result = answer.json()
        self.assertEqual(result["outcome"], "answer")
        self.assertIn("06:30", result["answer"])
        self.assertEqual(result["sentences"][0]["citation_ids"], [result["citations"][0]["citation_id"]])
        self.assertEqual(result["citations"][0]["document_id"], identifier)
        self.assertEqual(answer.headers["cache-control"], "no-store")
        deleted = self.call("DELETE", f"/documents/{identifier}", "new-token")
        self.assertEqual((deleted.status_code, deleted.json()["operation"]), (202, "delete"))
        self.assert_error(self.call("GET", f"/documents/{identifier}", "new-token"), 404, "document_not_found")
        self.assertEqual(self.call("GET", f"/jobs/{deleted.json()['job_id']}", "new-token").status_code, 200)
        again = self.call("POST", "/answer", "new-token", json={"question": "When does the harbour gate open?"})
        self.assertEqual(again.json()["outcome"], "insufficient_evidence")

    def test_the_first_upload_creates_one_default_collection(self):
        for name in ("a.txt", "b.txt"):
            self.finish(self.send(name, f"Text of {name}", "new-token"))
        listed = self.call("GET", "/collections", "new-token").json()["collections"]
        self.assertEqual([item["name"] for item in listed], ["default"])
        self.assertEqual(len(self.call("GET", "/documents", "new-token").json()["documents"]), 2)

    def test_a_failed_document_says_why(self):
        response = self.send("later.txt", "Text", "new-token")
        with patch.object(self.app.hybrid.vector, "upsert_version", side_effect=RuntimeError("broken store")):
            with self.assertRaises(Exception):
                self.finish(response)
        view = self.call("GET", f"/documents/{response.json()['document']['document_id']}", "new-token").json()
        self.assertEqual((view["status"], view["error_code"]), ("failed", "internal_error"))

    def test_bad_files_are_refused_with_a_useful_reason(self):
        self.assert_error(self.send("run.exe", "MZ"), 415, "unsupported_file")
        self.assert_error(self.send("empty.txt", ""), 422, "empty_document")
        self.assert_error(self.send("bad.txt", b"\xff\xfe\x00bad"), 422, "document_encoding_error")
        self.assert_error(self.send("broken.pdf", b"not a pdf"), 422, "document_parse_error")
        with patch.object(self.app.ingestion.extractor, "extract", side_effect=OcrRequiredError("Scanned pages need OCR")):
            response = self.send("scan.pdf", b"%PDF-1.4")
        self.assert_error(response, 422, "ocr_required")
        self.assertEqual(response.json()["error"]["message"], "Scanned pages need OCR")
        self.assert_error(self.call("POST", "/documents", data={"x": "y"}), 422, "invalid_request")

    def test_a_file_that_is_too_large_is_refused_while_it_streams(self):
        _, asgi = create_product_server(replace(self.settings, max_file_bytes=1000), self.app, authority=self.authority)
        boundary = "x"
        head = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="big.txt"\r\n\r\n').encode()
        read = 0

        def chunks():
            nonlocal read
            yield head
            for _ in range(1000):
                read += 10_000
                yield b"a" * 10_000
        headers = {"Authorization": "Bearer red-token", "Content-Type": f"multipart/form-data; boundary={boundary}"}
        with TestClient(asgi, base_url=self.settings.public_base_url) as client:
            self.assert_error(client.post("/v1/documents", headers=headers, content=chunks()), 413, "document_too_large")
            self.assert_error(client.post("/v1/documents", headers=headers | {"Content-Length": "999999999"},
                                          content=b"x"), 413, "document_too_large")
            self.assert_error(client.post("/v1/answer", headers={"Authorization": "Bearer red-token"},
                                          content=b"x" * 70_000), 413, "invalid_request")

    def test_people_and_read_only_tokens_cannot_change_anything(self):
        for token in ("person-token", "admin-token", "read-only-token"):
            with self.subTest(token=token):
                self.assert_error(self.send("a.txt", "Text", token), 403, "authorization_denied")
                self.assert_error(self.call("POST", "/collections", token, json={"name": "x"}), 403,
                                  "authorization_denied")
        self.assert_error(self.send("a.txt", "Text", "person-token", collection_id="default"), 403, "authorization_denied")
        self.assert_error(self.send("a.txt", "Text", "read-only-token", collection_id="collection-red"), 403,
                          "authorization_denied")
        for token, name in (("person-token", "shared"), ("read-only-token", "red"), ("admin-token", "blue")):
            self.assert_error(self.call("DELETE", f"/documents/{self.documents[name]}", token), 403,
                              "authorization_denied")


class ApiIsolationTests(ApiCase):
    def test_answers_lists_and_documents_stay_with_their_owner(self):
        for token in CALLERS:
            with self.subTest(token=token):
                answer = self.call("POST", "/answer", token, json={"question": QUESTION})
                self.assertEqual(answer.status_code, 200, answer.text)
                self.assert_only(token, answer.text)
                self.assert_only(token, self.call("GET", "/documents", token).text)
                for name, identifier in self.documents.items():
                    from tests.contracts.test_app_isolation import VISIBLE
                    expected = 200 if name in VISIBLE[token] else 404
                    self.assertEqual(self.call("GET", f"/documents/{identifier}", token).status_code, expected)

    def test_one_app_cannot_touch_another_apps_things_even_by_name(self):
        foreign_document, missing = self.documents["blue"], "00000000-0000-0000-0000-000000000000"
        foreign_job = self.app.metadata.latest_jobs(foreign_document)[foreign_document].job_id
        for make in (lambda i: self.call("GET", f"/documents/{i}"), lambda i: self.call("DELETE", f"/documents/{i}"),
                     lambda i: self.call("POST", "/answer", json={"question": QUESTION, "document_ids": [i]})):
            foreign, absent = make(foreign_document), make(missing)
            self.assert_error(foreign, 404, "document_not_found")
            self.assertEqual(foreign.json(), absent.json())
        self.assertIsNone(self.app.metadata.document(foreign_document).deleted_at)
        self.assertEqual(self.call("GET", f"/jobs/{foreign_job}").json(), self.call("GET", "/jobs/nothing").json())
        for make in (lambda c: self.send("a.txt", "Text", collection_id=c),
                     lambda c: self.call("GET", f"/documents?collection_id={c}"),
                     lambda c: self.call("POST", "/answer", json={"question": QUESTION, "collection_ids": [c]})):
            for collection in ("collection-blue", "default", "missing"):
                self.assert_error(make(collection), 404, "collection_not_found")
        self.assertEqual([item["collection_id"] for item in self.call("GET", "/collections").json()["collections"]],
                         ["collection-red"])

    def test_a_question_can_leave_the_graph_out(self):
        with patch.object(ReaderService, "ask", autospec=True, side_effect=ReaderService.ask) as asked:
            reply = self.call("POST", "/answer", json={"question": QUESTION, "use_graph": False})
            self.assertEqual(reply.status_code, 200, reply.text)
            self.assertIs(asked.call_args.kwargs["use_graph"], False)
            self.call("POST", "/answer", json={"question": QUESTION})
            self.assertIs(asked.call_args.kwargs["use_graph"], True)
        self.assert_error(self.call("POST", "/answer", json={"question": QUESTION, "use_graph": "maybe"}),
                          422, "invalid_request")

    def test_an_app_can_narrow_a_question_to_one_of_its_collections(self):
        made = self.call("POST", "/collections", json={"name": "Other manuals"})
        self.assertEqual(made.status_code, 201, made.text)
        other = made.json()["collection_id"]
        self.finish(self.send("codes.txt", "The zephyr launch code is PEONY.", collection_id=other))
        both = self.call("POST", "/answer", json={"question": QUESTION}).json()
        self.assertEqual({item["support"] for item in both["sentences"]}, {"unchecked"})
        narrowed = self.call("POST", "/answer", json={"question": QUESTION, "collection_ids": [other]}).text
        self.assertIn("PEONY", narrowed)
        self.assertNotIn("ORCHID", narrowed)
        none = self.call("POST", "/answer", json={"question": QUESTION, "collection_ids": []}).json()
        self.assertEqual(none["outcome"], "insufficient_evidence")
        self.assert_error(self.call("POST", "/collections", json={"name": "Other manuals"}), 409, "collection_conflict")


class ErrorFormatTests(ApiCase):
    def test_bad_requests_name_the_field_and_never_echo_the_value(self):
        for body, field in (({}, "question"), ({"question": ""}, "question"), ({"question": "x" * 3000}, "question"),
                            ({"question": "q", "unsupported": "SECRET-VALUE"}, "unsupported"),
                            ({"question": "q", "SECRET-VALUE": 1}, "SECRET-VALUE")):
            with self.subTest(field=field):
                response = self.call("POST", "/answer", json=body)
                self.assert_error(response, 422, "invalid_request")
                self.assertEqual(response.json()["error"]["fields"], [field])
        self.assert_error(self.call("POST", "/answer", json={"question": "q", "document_ids": ["../x"]}), 422,
                          "invalid_request")
        self.assert_error(self.call("GET", "/nothing"), 404, "not_found")
        self.assert_error(self.call("PUT", "/answer", json={}), 405, "method_not_allowed")
        self.assert_error(self.call("POST", "/answer", content=b"{bad"), 422, "invalid_request")

    def test_internal_details_never_reach_the_caller(self):
        for failure in (RuntimeError("password=hunter2 at /var/lib"), ValueError("hunter2")):
            with patch.object(self.app.answers, "query", side_effect=failure):
                response = self.call("POST", "/answer", json={"question": QUESTION})
            with self.subTest(failure=failure):
                self.assertGreaterEqual(response.status_code, 422)
                self.assertNotIn("hunter2", response.text)

    def test_the_access_log_hides_identifiers(self):
        with self.assertLogs("graphmind.access", "INFO") as logs:
            self.call("GET", f"/documents/{self.documents['red']}")
            self.call("GET", "/secret-path")
        self.assertIn("GET /v1/documents/{id} 200", logs.output[0])
        self.assertIn("<unmatched>", logs.output[1])
        self.assertNotIn(self.documents["red"], "".join(logs.output))
