"""Tests for wssettings.py: the workspace settings are the instance admin's alone. Run against the
real database, in a throw-away workspace with its own users inside a transaction that is rolled back
(the fixture is test_members.WorkspaceCase: root is the instance admin and a workspace admin, admin a
workspace admin, member a member). Plane itself is not called: plane.forward is replaced, and what
would have been handed on to Plane is looked at instead."""

import json
import unittest
import uuid
from unittest import mock

import core
import planelog
import wssettings
from core import ApiError, Ctx, dumps
from test_members import WorkspaceCase

COOKIE = {"Cookie": "session-id=abc123"}
LOCKED = "WORKSPACE_SETTINGS_INSTANCE_ADMIN_ONLY"


class WorkspaceSettings(WorkspaceCase):
    def call(self, who, method, path, query=None, body=None, plane_says=(204, None), module=wssettings):
        handler, ctx = self.ctx_for(who, method, path, query or {}, body)
        with mock.patch.object(module.plane, "forward", return_value=plane_says) as forward:
            try:
                return handler(ctx), forward
            except ApiError as exc:
                return exc, forward

    def assert_refused(self, outcome, message):
        result, forward = outcome
        self.assertIsInstance(result, ApiError)
        self.assertEqual((result.code, result.message, result.extra), (403, message, {"error_code": LOCKED}))
        forward.assert_not_called()                         # Plane never sees the request

    # ---- what the page is told ----------------------------------------------------------------
    def test_only_the_instance_admin_may_open_the_settings(self):
        for who, allowed in (("root", True), ("admin", False), ("member", False)):
            handler, ctx = self.ctx_for(who, "GET", "/workspace-settings/access", {})
            answer = json.loads(dumps(handler(ctx)))
            self.assertEqual(answer["instance_admin"], allowed, who)
            self.assertEqual(answer["message"], None if allowed else "Only the instance admin can open the workspace settings.", who)

    def test_a_former_instance_admin_is_an_ordinary_member(self):
        self.user("former")
        self.join("former", 20)
        self.instance_admin("former", deleted="now()")
        handler, ctx = self.ctx_for("former", "GET", "/workspace-settings/access", {})
        self.assertIs(handler(ctx)["instance_admin"], False)

    # ---- General, Exports, Webhooks ------------------------------------------------------------
    def test_deleting_the_workspace(self):
        for who in ("admin", "member"):
            self.assert_refused(self.call(who, "DELETE", "/workspace-settings/workspace"), "Only the instance admin can delete the workspace.")
        result, forward = self.call("root", "DELETE", "/workspace-settings/workspace")
        self.assertEqual(result, (204, None))
        forward.assert_called_once_with("plane.test", "DELETE", f"/api/workspaces/{self.ws['slug']}/", None, COOKIE)

    def test_exporting(self):
        body = {"provider": "csv", "project": []}
        self.assert_refused(self.call("admin", "POST", "/workspace-settings/export", body=body),
                            "Only the instance admin can export the workspace's work items.")
        result, forward = self.call("root", "POST", "/workspace-settings/export", body=body, plane_says=(200, {"message": "ok"}))
        self.assertEqual(result, (200, {"message": "ok"}))
        forward.assert_called_once_with("plane.test", "POST", f"/api/workspaces/{self.ws['slug']}/export-issues/", body, COOKIE)

    def test_webhooks(self):
        hook = str(uuid.uuid4())
        base = f"/api/workspaces/{self.ws['slug']}/webhooks/"
        cases = (("POST", {}, "add a webhook", base),
                 ("PATCH", {"webhook": hook}, "change a webhook", f"{base}{hook}/"),
                 ("DELETE", {"webhook": hook}, "delete a webhook", f"{base}{hook}/"),
                 ("POST", {"webhook": hook, "regenerate": "regenerate"}, "regenerate a webhook's secret key", f"{base}{hook}/regenerate/"))
        for method, query, what, path in cases:
            self.assert_refused(self.call("admin", method, "/workspace-settings/webhooks", query, {"url": "https://example.invalid"}),
                                f"Only the instance admin can {what}.")
            result, forward = self.call("root", method, "/workspace-settings/webhooks", query, {"url": "https://example.invalid"})
            self.assertEqual(forward.call_args.args[1:3], (method, path), (method, query))
            self.assertEqual(forward.call_args.args[3], None if method == "DELETE" else {"url": "https://example.invalid"})

    def test_the_webhook_id_must_be_a_uuid(self):
        result, forward = self.call("root", "PATCH", "/workspace-settings/webhooks", {"webhook": "../members"})
        self.assertEqual((result.code, forward.call_count), (400, 0))

    def test_without_a_session_nothing_is_handed_on(self):
        handler, ctx = self.ctx_for("root", "DELETE", "/workspace-settings/workspace", {}, cookie="csrftoken=x")
        with mock.patch.object(wssettings.plane, "forward") as forward:
            with self.assertRaises(ApiError) as caught:
                handler(ctx)
        self.assertEqual((caught.exception.code, forward.call_count), (401, 0))

    # ---- the requests planelog.py and members.py stand in front of ------------------------------
    def test_the_workspace_s_details_and_invitations(self):
        invitation = str(uuid.uuid4())
        for method, path, query, what in (
                ("PATCH", "/plane/workspace", {}, "change the workspace settings"),
                ("PUT", "/plane/workspace", {}, "change the workspace settings"),
                ("POST", "/plane/invitations", {}, "invite people to the workspace"),
                ("PATCH", "/plane/invitations/one", {"invitation": invitation}, "change an invitation"),
                ("DELETE", "/plane/invitations/one", {"invitation": invitation}, "withdraw an invitation")):
            for who in ("admin", "member"):
                self.assert_refused(self.call(who, method, path, query, {"name": "x"}, module=planelog), f"Only the instance admin can {what}.")
            result, forward = self.call("root", method, path, query, {"name": "x"}, module=planelog)
            self.assertEqual(forward.call_count, 1, (method, path))

    def asset(self, entity_type):
        asset = uuid.uuid4()
        self.conn.execute(
            """INSERT INTO file_assets (id, attributes, asset, is_deleted, is_archived, is_uploaded, size, entity_type, workspace_id,
                                        created_at, updated_at)
               VALUES (%s, '{}', %s, false, false, false, 1, %s, %s, now(), now())""", (asset, f"{asset}.png", entity_type, self.ws["id"]))
        return str(asset)

    def test_the_workspace_logo_but_no_other_picture(self):
        logo, image = self.asset("WORKSPACE_LOGO"), self.asset("ISSUE_DESCRIPTION")
        for method in ("PATCH", "DELETE"):
            self.assert_refused(self.call("admin", method, "/plane/workspace/asset", {"asset": logo}, module=planelog),
                                "Only the instance admin can change the workspace logo.")
            for who in ("root", "admin", "member"):     # a work item's image: anybody, as Plane has it
                result, forward = self.call(who, method, "/plane/workspace/asset", {"asset": image}, module=planelog)
                self.assertEqual((result, forward.call_count), ((204, None), 1), (method, who))
            result, forward = self.call("root", method, "/plane/workspace/asset", {"asset": logo}, module=planelog)
            self.assertEqual(forward.call_count, 1)

    # ---- the public API ---------------------------------------------------------------------------
    def key_of(self, who):
        key = "plane_api_" + uuid.uuid4().hex
        self.conn.execute(
            """INSERT INTO api_tokens (id, token, label, user_type, user_id, workspace_id, description, is_active, created_at, updated_at)
               VALUES (%s, %s, 'test', 0, %s, %s, '', true, now(), now())""", (uuid.uuid4(), key, self.users[who], self.ws["id"]))
        return key

    def call_api(self, method, key, invitation=None, body=None):
        for m, regex, handler, flags in core.ROUTES:
            if m == method and regex.match("/org/api/workspace-settings/api-invitations"):
                break
        self.assertIs(flags["auth"], False)                 # an API client has a key, not a session
        query = {"workspace": self.ws["slug"], **({"invitation": invitation} if invitation else {})}
        ctx = Ctx(self.conn, None, None, None, query, body or {}, {}, host="plane.test", headers={"X-Api-Key": key} if key else {})
        with mock.patch.object(wssettings.plane, "forward", return_value=(201, {"id": "x"})) as forward:
            try:
                return handler(ctx), forward
            except ApiError as exc:
                return exc, forward

    def test_the_public_api_s_invitations(self):
        base = f"/api/v1/workspaces/{self.ws['slug']}/invitations/"
        invitation = str(uuid.uuid4())
        for who in ("admin", "member"):
            key = self.key_of(who)
            self.assert_refused(self.call_api("POST", key, body={"email": "x@example.invalid"}), "Only the instance admin can invite people to the workspace.")
            self.assert_refused(self.call_api("DELETE", key, invitation), "Only the instance admin can withdraw an invitation.")
            self.assert_refused(self.call_api("PATCH", key, invitation), "Only the instance admin can change an invitation.")
        key = self.key_of("root")
        result, forward = self.call_api("POST", key, body={"email": "x@example.invalid"})
        forward.assert_called_once_with("plane.test", "POST", base, {"email": "x@example.invalid"}, {"X-Api-Key": key})
        result, forward = self.call_api("DELETE", key, invitation)
        forward.assert_called_once_with("plane.test", "DELETE", f"{base}{invitation}/", None, {"X-Api-Key": key})

    def test_a_key_plane_would_not_accept_is_left_to_plane(self):
        for key in ("", "plane_api_unknown"):
            result, forward = self.call_api("POST", key, body={"email": "x@example.invalid"})
            self.assertEqual(forward.call_count, 1, key)    # Plane answers 401


if __name__ == "__main__":
    unittest.main()
