"""Programs sign in with their own Keycloak account; people keep every existing check."""
import json
from pathlib import Path
import tempfile
import time
import unittest

from graphmind.errors import AccountNotFoundError, AccountStateError
from graphmind.identity import KeycloakAdminClient, KeycloakAuthority
from tests.support.identity import FakeIdTokenValidator, FakeTransport, identity_settings
from tests.support.paths import REPOSITORY


class ProgramTokenTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.settings = identity_settings(Path(self.temporary.name))
        self.common = {
            "active": True, "iss": self.settings.identity_issuer_url,
            "aud": [self.settings.identity_resource_client_id, self.settings.identity_mcp_audience],
            "scope": "graphmind:read graphmind:write", "exp": int(time.time()) + 300,
        }
        self.program = self.common | {
            "sub": "service-1", "client_id": "app-invoices", "username": "service-account-app-invoices",
            "graphmind_kind": "app", "graphmind_status": "active"}
        self.person = self.common | {
            "sub": "user-1", "client_id": "graphmind-web", "username": "reader@example.test",
            "email": "reader@example.test", "email_verified": True, "scope": "openid email graphmind:read"}

    async def verify(self, payload):
        authority = KeycloakAuthority(self.settings, transport=FakeTransport(payload),
                                      id_token_validator=FakeIdTokenValidator())
        return await authority.verify_token("opaque")

    async def test_an_active_program_is_accepted_without_an_email(self):
        principal = await self.verify(self.program)
        self.assertEqual((principal.kind, principal.role, principal.email), ("app", "app", ""))
        self.assertEqual((principal.subject, principal.client_id), ("service-1", "app-invoices"))

    async def test_a_program_that_is_not_fully_set_up_is_refused(self):
        without_status = {key: value for key, value in self.program.items() if key != "graphmind_status"}
        without_name = {key: value for key, value in self.program.items() if key != "username"}
        self.assertIsNone(await self.verify(without_status))
        self.assertIsNone(await self.verify(without_name))
        for change in ({"graphmind_status": "disabled"}, {"graphmind_status": ""}, {"active": False},
                       {"client_id": "graphmind-web"}, {"username": "reader@example.test"},
                       {"username": "service-account-app-other"}, {"graphmind_kind": "App"},
                       {"graphmind_kind": ["app"]}, {"sub": ""}, {"scope": "graphmind:write"},
                       {"aud": [self.settings.identity_resource_client_id]},
                       {"iss": "https://foreign.example/realms/x"}, {"exp": int(time.time()) - 1}):
            with self.subTest(change=change):
                self.assertIsNone(await self.verify(self.program | change))

    async def test_an_ordinary_service_account_is_still_refused(self):
        plain = {key: value for key, value in self.program.items() if key != "graphmind_kind"}
        self.assertIsNone(await self.verify(plain))
        self.assertIsNone(await self.verify(plain | {"email_verified": True}))

    async def test_a_person_keeps_every_check_and_a_missing_status_still_means_active(self):
        principal = await self.verify(self.person)
        self.assertEqual((principal.kind, principal.role), ("person", "reader"))
        for change in ({"email_verified": False}, {"email": ""}, {"email": "no-at-sign"},
                       {"graphmind_status": "disabled"}, {"graphmind_status": "deleted"}):
            with self.subTest(change=change):
                self.assertIsNone(await self.verify(self.person | change))

    async def test_only_the_exact_admin_role_makes_an_administrator(self):
        self.assertEqual((await self.verify(self.person | {"graphmind_role": "admin"})).role, "admin")
        for role in ("Admin", "reader", "", "administrator", ["admin"], True, None):
            with self.subTest(role=role):
                self.assertEqual((await self.verify(self.person | {"graphmind_role": role})).role, "reader")
        # The role of a program never comes from this claim.
        self.assertEqual((await self.verify(self.program | {"graphmind_role": "admin"})).role, "app")


class FakeKeycloak:
    """Just enough of the Keycloak admin API to create people and programs."""

    def __init__(self):
        self.clients, self.users, self.calls = {}, {}, []
        self.drop_attributes = False

    def request_json(self, method, url, **kwargs):
        self.calls.append((method, url))
        payload = kwargs.get("payload")
        if url.endswith("/protocol/openid-connect/token"):
            return {"access_token": "admin-token"}
        path = url.split("/admin/realms/graphmind", 1)[1]
        if path.startswith("/clients?"):
            wanted = path.split("clientId=")[1].split("&")[0]
            return [dict(item) for item in self.clients.values()
                    if item["clientId"] == wanted or ("search=true" in path and wanted in item["clientId"])]
        if path == "/clients":
            identifier = f"client-{len(self.clients)}"
            self.clients[identifier] = {**payload, "id": identifier}
            self.users[f"user-{identifier}"] = {"id": f"user-{identifier}", "enabled": True,
                                                "username": "service-account-" + payload["clientId"]}
            return {}
        if path.endswith("/service-account-user"):
            return dict(self.users["user-" + path.split("/")[2]])
        if path.startswith("/clients/"):
            self.clients[path.split("/")[2]].update(payload)
            return {}
        if path.startswith("/users?"):
            from urllib.parse import parse_qs
            email = parse_qs(path.split("?", 1)[1]).get("email", [""])[0]
            return [dict(user) for user in self.users.values() if user.get("email") == email]
        if path == "/users":
            identifier = f"person-{len(self.users)}"
            self.users[identifier] = {"id": identifier, **payload}
            return {}
        if path.endswith("/logout"):
            return {}
        identifier = path.split("/")[2]
        if method == "PUT":
            self.users[identifier].update(payload)
            if self.drop_attributes:
                self.users[identifier].pop("attributes", None)
            return {}
        return dict(self.users[identifier])


class ProgramAdministrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.keycloak = FakeKeycloak()
        settings = identity_settings(Path(self.temporary.name))
        settings.data_dir.mkdir(parents=True)
        self.admin = KeycloakAdminClient(settings, transport=self.keycloak)

    async def test_a_new_app_can_only_use_its_own_credentials_and_is_marked_active(self):
        created = await self.admin.create_app("invoices")
        self.assertEqual(created["client_id"], "app-invoices")
        self.assertGreaterEqual(len(created["client_secret"]), 32)
        # Everything the Python client needs to connect.
        self.assertEqual(set(created), {"api_url", "client_id", "client_secret", "token_url"})
        client = next(iter(self.keycloak.clients.values()))
        for flow in ("standardFlowEnabled", "implicitFlowEnabled", "directAccessGrantsEnabled",
                     "publicClient", "fullScopeAllowed"):
            self.assertIs(client[flow], False, flow)
        self.assertTrue(client["serviceAccountsEnabled"])
        self.assertEqual(client["defaultClientScopes"], ["graphmind:read", "graphmind:write"])
        self.assertEqual(self.keycloak.users["user-client-0"]["attributes"]["graphmind_status"], ["active"])
        self.assertEqual(await self.admin.list_apps(), [{"client_id": "app-invoices", "enabled": True}])
        with self.assertRaises(AccountStateError):
            await self.admin.create_app("invoices")

    async def test_disabling_an_app_disables_its_client_and_its_status(self):
        await self.admin.create_app("invoices")
        self.assertEqual(await self.admin.set_app_state("invoices", "disable"),
                         {"client_id": "app-invoices", "enabled": False})
        self.assertFalse(self.keycloak.clients["client-0"]["enabled"])
        self.assertEqual(self.keycloak.users["user-client-0"]["attributes"]["graphmind_status"], ["disabled"])
        await self.admin.set_app_state("app-invoices", "enable")
        self.assertEqual(self.keycloak.users["user-client-0"]["attributes"]["graphmind_status"], ["active"])
        with self.assertRaises(AccountNotFoundError):
            await self.admin.set_app_state("missing", "disable")

    async def test_bad_names_and_unsaved_changes_are_reported(self):
        for name in ("", "Invoices", "-a", "a-", "a b", "a/b", "x" * 41):
            with self.subTest(name=name), self.assertRaises(AccountStateError):
                await self.admin.create_app(name)
        self.keycloak.drop_attributes = True
        with self.assertRaises(AccountStateError):
            await self.admin.create_app("invoices")

    async def test_people_are_created_ready_to_sign_in_with_a_one_time_password(self):
        created = await self.admin.create_account("Owner@Example.Test", role="admin")
        user = next(iter(self.keycloak.users.values()))
        self.assertEqual((created["email"], created["role"]), ("owner@example.test", "admin"))
        self.assertTrue(user["credentials"][0]["temporary"])
        self.assertEqual(user["credentials"][0]["value"], created["one_time_password"])
        self.assertEqual(user["attributes"], {"graphmind_status": ["active"], "graphmind_role": ["admin"]})
        with self.assertRaises(AccountStateError):
            await self.admin.create_account("owner@example.test")
        with self.assertRaises(AccountStateError):
            await self.admin.create_account("not-an-email")

    async def test_changing_a_role_ends_existing_sign_ins_and_never_applies_to_a_program(self):
        await self.admin.create_account("reader@example.test")
        await self.admin.set_role("reader@example.test", "admin")
        self.assertTrue(any(url.endswith("/logout") for _, url in self.keycloak.calls))
        await self.admin.create_app("invoices")
        with self.assertRaises(AccountStateError):
            await self.admin.set_role("user-client-0", "admin")


class RealmTests(unittest.TestCase):
    def test_the_realm_template_carries_the_role_and_write_permission(self):
        realm = json.loads((REPOSITORY / "deploy/keycloak/graphmind-realm.template.json").read_text("utf-8"))
        self.assertFalse(realm["registrationAllowed"])
        scopes = {scope["name"]: scope for scope in realm["clientScopes"]}
        claims = {item["config"].get("claim.name") for item in scopes["graphmind:read"]["protocolMappers"]}
        self.assertTrue({"graphmind_status", "graphmind_role"} <= claims)
        self.assertNotIn("graphmind_kind", claims)  # Set on each program, never on a shared scope.
        # Of the shipped clients only the web sign-in may carry it, where it has an effect for
        # administrators alone. An MCP sign-in never can, whoever signs in.
        self.assertIn("graphmind:write", scopes)
        for client in realm["clients"]:
            with self.subTest(client=client["clientId"]):
                self.assertEqual("graphmind:write" in client.get("defaultClientScopes", []),
                                 client["clientId"] == "graphmind-web")
                self.assertNotIn("graphmind:write", client.get("optionalClientScopes", []))
