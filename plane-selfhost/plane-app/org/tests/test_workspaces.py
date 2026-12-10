"""Tests for workspaces.py: workspaces are created in God mode only, and an installation holds
MAX_WORKSPACES of them. Run against the real database inside a transaction that is rolled back (the
fixture is test_members.WorkspaceCase, which adds one throw-away workspace to whatever the database
holds). Plane itself is not called: plane.forward is replaced, and what would have been handed on to
Plane is looked at instead."""

import json
from unittest import mock

import core
import workspaces
from core import ApiError, Ctx, dumps
from test_members import WorkspaceCase

CREATED = (201, {"id": "new", "slug": "second"})
BODY = {"name": "Second", "slug": "second", "organization_size": "2-10"}
GOD_MODE = {"Cookie": "admin-session-id=god123"}                     # what is handed on: God mode's cookie alone
BOTH = "admin-session-id=god123; session-id=abc123; csrftoken=x"     # a browser signed in to God mode and to the web app
WEB = "session-id=abc123; csrftoken=x"                               # a browser signed in to the web app only


class WorkspaceCreation(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.here = workspaces.existing(self.conn)          # the database's own workspaces and the fixture's one

    def call(self, method, path, limit, query=None, body=None, cookie=BOTH, plane_says=CREATED):
        """An endpoint that asks for no sign-in and no workspace, called the way server.py does, with the limit set.
        `plane_says` is Plane's (status, body), or a function of (host, method, path, body, headers)."""
        for m, regex, handler, flags in core.ROUTES:
            if m == method and regex.match("/org/api" + path):
                break
        else:
            self.fail(f"no route for {method} {path}")
        self.assertIs(flags["auth"], False)                 # the instance admin creating the first workspace is in none yet
        ctx = Ctx(self.conn, None, None, None, query or {}, body or {}, {}, cookie=cookie, host="plane.test")
        answers = {"side_effect": plane_says} if callable(plane_says) else {"return_value": plane_says}
        with mock.patch.object(workspaces, "LIMIT", limit), mock.patch.object(workspaces.plane, "forward", **answers) as forward:
            try:
                return handler(ctx), forward
            except ApiError as exc:
                return exc, forward

    def god_mode(self, limit, **kw):
        """God mode's request, POST /api/instances/workspaces/ as the proxy rewrites it."""
        return self.call("POST", "/workspaces/create", limit, query={"via": "instance"}, body=BODY, **kw)

    def web_app(self, limit, **kw):
        """The web app's request, POST /api/workspaces/ as the proxy rewrites it."""
        return self.call("POST", "/workspaces/create", limit, body=BODY, **kw)

    def assert_refused(self, result, forward, error_code="WORKSPACE_LIMIT_REACHED"):
        self.assertIsInstance(result, ApiError)
        self.assertEqual((result.code, result.extra.get("error_code")), (403, error_code))
        forward.assert_not_called()                         # Plane never sees the request

    def test_god_mode_s_request_is_handed_on_with_god_mode_s_cookie(self):
        result, forward = self.god_mode(self.here + 1)
        self.assertEqual(result, CREATED)                   # Plane's status and body, unchanged
        forward.assert_called_once_with("plane.test", "POST", "/api/instances/workspaces/", BODY, GOD_MODE)

    def test_the_web_app_s_request_is_refused_whatever_the_limit(self):
        for limit in (self.here + 1, self.here, 0):
            result, forward = self.web_app(limit)
            self.assert_refused(result, forward, "WORKSPACE_CREATION_IN_GOD_MODE_ONLY")
            self.assertIn("created by the instance admin in God mode (/god-mode/workspace/create)", result.message)
            self.assertIn("ask the instance admin for an invitation", result.message)
        self.assert_refused(*self.web_app(self.here + 1, cookie=None), "WORKSPACE_CREATION_IN_GOD_MODE_ONLY")   # before any cookie is looked at

    def test_at_the_limit_god_mode_creates_none_either(self):
        self.assert_refused(*self.god_mode(self.here))
        self.assert_refused(*self.god_mode(1))              # workspaces over the limit stay, and still count

    def test_the_refusal_says_why_and_what_to_do(self):
        result, _ = self.god_mode(self.here)
        self.assertEqual(result.extra["limit"], self.here)
        self.assertIn(f"limited to {self.here} workspaces" if self.here > 1 else "limited to one workspace", result.message)
        self.assertIn("ask the instance admin for an invitation", result.message)
        over, _ = self.god_mode(1)
        self.assertIn("limited to one workspace", over.message)
        self.assertIn("it already exists" if self.here == 1 else f"it already has {self.here}", over.message)

    def test_a_deleted_workspace_makes_room_again(self):
        self.assert_refused(*self.god_mode(self.here))
        self.conn.execute("UPDATE workspaces SET deleted_at = now() WHERE id = %s", (self.ws["id"],))
        result, forward = self.god_mode(self.here)
        self.assertEqual(result, CREATED)
        self.assertEqual(forward.call_count, 1)

    def test_zero_means_no_limit(self):
        result, forward = self.god_mode(0)
        self.assertEqual(result, CREATED)
        self.assertEqual(forward.call_count, 1)

    def test_without_god_mode_s_cookie_nothing_is_handed_on(self):
        for cookie in (None, WEB):                          # the web app's session-id is not a God mode session
            result, forward = self.god_mode(self.here + 1, cookie=cookie)
            self.assertEqual(result.code, 401)
            self.assertIn("Your God mode session has ended", result.message)
            forward.assert_not_called()
        self.assert_refused(*self.god_mode(self.here, cookie=None))        # at the limit the reason comes first

    def test_the_new_workspace_s_audit_log_starts_with_the_instance_admin_who_created_it(self):
        def plane_answers(host, method, path, body, headers):
            self.assertEqual(headers, GOD_MODE)             # both calls as God mode's session
            if path == "/api/instances/admins/me/":
                return 200, {"id": str(self.users["root"]), "display_name": "root"}
            return 201, {"id": str(self.ws["id"]), "slug": self.ws["slug"], "name": "Test"}   # Plane "created" the fixture's workspace
        self.conn.execute("DELETE FROM custom_audit WHERE workspace_id = %s", (self.ws["id"],))
        result, forward = self.god_mode(self.here + 1, plane_says=plane_answers)
        self.assertEqual(result[0], 201)
        self.assertEqual([c.args[2] for c in forward.call_args_list], ["/api/instances/workspaces/", "/api/instances/admins/me/"])
        rows = self.conn.execute("SELECT actor_user_id, actor_name, area, action, entity_type, summary, after FROM custom_audit "
                                 "WHERE workspace_id = %s", (self.ws["id"],)).fetchall()
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual((rows[0]["actor_user_id"], rows[0]["actor_name"], rows[0]["area"], rows[0]["action"], rows[0]["entity_type"]),
                         (self.users["root"], "root", "workspace", "workspace_created", "workspace"))
        self.assertEqual(rows[0]["after"]["slug"], self.ws["slug"])

    def test_plane_s_instance_information_always_says_creation_is_disabled(self):
        for limit in (self.here + 1, self.here, 0):         # below the limit, at it, and with no limit
            plane_says = (200, {"instance": {"id": "i"}, "config": {"is_workspace_creation_disabled": False, "enable_signup": True}})
            result, forward = self.call("GET", "/workspaces/instance", limit, plane_says=plane_says, cookie=None)
            forward.assert_called_once_with("plane.test", "GET", "/api/instances/", None, {})
            self.assertEqual(result, (200, {"instance": {"id": "i"}, "config": {"is_workspace_creation_disabled": True, "enable_signup": True}}))

    def test_the_instance_information_is_asked_for_with_the_caller_s_session_cookies(self):
        plane_says = (200, {"instance": {"id": "i"}, "config": {}})
        for cookie, sent in ((BOTH, "session-id=abc123; admin-session-id=god123"), (WEB, "session-id=abc123"),
                             ("admin-session-id=god123", "admin-session-id=god123")):
            _, forward = self.call("GET", "/workspaces/instance", self.here, plane_says=plane_says, cookie=cookie)
            forward.assert_called_once_with("plane.test", "GET", "/api/instances/", None, {"Cookie": sent})

    def test_any_other_answer_of_plane_is_passed_on_untouched(self):
        for other in ((200, {"is_activated": False, "is_setup_done": False}), (500, None), (200, []), (401, {"error": "x"})):
            self.assertEqual(self.call("GET", "/workspaces/instance", self.here + 1, plane_says=other)[0], other)

    def test_the_pages_are_told_the_limit_and_the_reason(self):
        result, _ = self.call("GET", "/workspaces/limit", self.here)
        answer = json.loads(dumps(result))
        self.assertEqual((answer["limit"], answer["reached"]), (self.here, True))
        self.assertIn("Another workspace cannot be created", answer["message"])
        result, _ = self.call("GET", "/workspaces/limit", self.here + 1)
        self.assertEqual(json.loads(dumps(result)), {"limit": self.here + 1, "reached": False, "message": None})
