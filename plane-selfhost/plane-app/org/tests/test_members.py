"""Tests for members.py: nobody else changes the workspace role of an instance admin, an instance
admin cannot be removed from a workspace or leave it, and the page is told who they are; and, since
the workspace settings are the instance admin's alone (wssettings.py), nobody but the instance admin
changes a member's role or removes a member. Run against the real database, in a throw-away
workspace with its own users inside a transaction that is rolled back. Plane itself is not called:
plane.forward is replaced, and what would have been handed on to Plane is looked at instead.
WorkspaceCase, the fixture, is also used by test_invitations.py."""

import json
import unittest
import uuid
from unittest import mock

import core
import members
from core import ApiError, Ctx, dumps
from test_orgchart_db import DB_READY, USER_DEFAULTS

ADMIN, MEMBER, GUEST = 20, 15, 5
PLANE_OK = (200, {"role": "as Plane answered"})
LOCKED = "This member is the instance admin. The instance admin's role in a workspace cannot be changed."
SETTINGS_LOCKED = "WORKSPACE_SETTINGS_INSTANCE_ADMIN_ONLY"


@unittest.skipUnless(DB_READY, "no database with the role-map tables reachable")
class WorkspaceCase(unittest.TestCase):
    """A workspace with two admins (root is also the instance admin) and a member."""

    def setUp(self):
        self.conn = core.connect()
        self.tag = uuid.uuid4().hex[:10]
        instance = self.conn.execute("SELECT id FROM instances LIMIT 1").fetchone()
        if not instance:
            self.conn.close()
            self.skipTest("Plane has not registered its instance yet")
        self.instance_id = instance["id"]
        self.users, self.rows = {}, {}
        for name in ("root", "admin", "member"):
            self.user(name)
        self.ws = self.workspace("test")
        self.join("root", ADMIN)
        self.join("admin", ADMIN)
        self.join("member", MEMBER)
        self.instance_admin("root")

    def tearDown(self):
        self.conn.rollback()
        self.conn.close()

    # ---- fixtures ------------------------------------------------------------------------
    def user(self, name):
        row = {**USER_DEFAULTS, "id": uuid.uuid4(), "username": f"{name}-{self.tag}", "email": f"{name}.{self.tag}@example.invalid",
               "first_name": name, "last_name": "Test", "display_name": name}
        cols = list(row)
        self.conn.execute(
            f"INSERT INTO users ({', '.join(cols)}, date_joined, created_at, updated_at) "
            f"VALUES ({', '.join(['%s'] * len(cols))}, now(), now(), now())", list(row.values()))
        self.users[name] = row["id"]

    def workspace(self, label):
        self.conn.execute(
            """INSERT INTO workspaces (id, name, slug, owner_id, timezone, background_color, created_at, updated_at)
               VALUES (%s, %s, %s, %s, 'UTC', '#000000', now(), now())""",
            (uuid.uuid4(), f"{label} {self.tag}", f"{label}-{self.tag}", self.users["admin"]))
        return core.workspace_by_slug(self.conn, f"{label}-{self.tag}")

    def join(self, name, role, ws=None, active=True):
        row_id = uuid.uuid4()
        self.conn.execute(
            """INSERT INTO workspace_members (id, role, member_id, workspace_id, view_props, default_props, issue_props, is_active,
                                              explored_features, getting_started_checklist, tips, created_at, updated_at)
               VALUES (%s, %s, %s, %s, '{}', '{}', '{}', %s, '{}', '{}', '{}', now(), now())""",
            (row_id, role, self.users[name], (ws or self.ws)["id"], active))
        if ws is None:
            self.rows[name] = row_id
        return row_id

    def instance_admin(self, name, deleted="NULL"):
        self.conn.execute(
            f"""INSERT INTO instance_admins (id, role, is_verified, instance_id, user_id, deleted_at, created_at, updated_at)
                VALUES (%s, 20, true, %s, %s, {deleted}, now(), now())""", (uuid.uuid4(), self.instance_id, self.users[name]))

    def set_role(self, name, role):
        self.conn.execute("UPDATE workspace_members SET role = %s WHERE id = %s", (role, self.rows[name]))

    # ---- calling an endpoint the way server.py does ----------------------------------------
    def ctx_for(self, who, method, path, query, body=None, cookie="session-id=abc123"):
        for m, regex, handler, flags in core.ROUTES:
            if m == method and regex.match("/org/api" + path):
                break
        else:
            self.fail(f"no route for {method} {path}")
        self.assertIs(flags["auth"], True)                  # a session and membership of the workspace are needed
        caller = core.membership(self.conn, self.ws["id"], self.users[who])
        return handler, Ctx(self.conn, {"id": str(self.users[who])}, self.ws, caller["role"], {"workspace": self.ws["slug"], **query},
                            body or {}, {}, cookie=cookie, host="plane.test")



class MemberRoles(WorkspaceCase):
    def change(self, who, target, body, cookie="session-id=abc123", member=None):
        member = member if member is not None else str(self.rows[target])
        handler, ctx = self.ctx_for(who, "PATCH", "/members/role", {"member": member}, body, cookie)
        with mock.patch.object(members.plane, "forward", return_value=PLANE_OK) as forward:
            try:
                return handler(ctx), forward
            except ApiError as exc:
                return exc, forward

    def handed_on(self, who, target, body):
        result, forward = self.change(who, target, body)
        self.assertEqual(result, PLANE_OK, body)            # Plane's status and body, unchanged
        forward.assert_called_once_with("plane.test", "PATCH", f"/api/workspaces/{self.ws['slug']}/members/{self.rows[target]}/",
                                        body, {"Cookie": "session-id=abc123"})

    def refused(self, who, target, body):
        result, forward = self.change(who, target, body)
        self.assertIsInstance(result, ApiError, body)
        self.assertEqual((result.code, result.message, result.extra), (400, LOCKED, {"error_code": "INSTANCE_ADMIN_ROLE_LOCKED"}), body)
        forward.assert_not_called()                         # Plane never sees the request

    def call(self, who, method, path, query=None, body=None, cookie="session-id=abc123", plane_says=(204, None)):
        handler, ctx = self.ctx_for(who, method, path, query or {}, body, cookie)
        with mock.patch.object(members.plane, "forward", return_value=plane_says) as forward:
            try:
                return handler(ctx), forward
            except ApiError as exc:
                return exc, forward

    def assert_refused(self, outcome, message, error_code):
        result, forward = outcome
        self.assertIsInstance(result, ApiError)
        self.assertEqual((result.code, result.message, result.extra), (400, message, {"error_code": error_code}))
        forward.assert_not_called()                         # Plane never sees the request

    def remove(self, who, target, **kw):
        return self.call(who, "DELETE", "/members/remove", {"member": str(self.rows[target])}, **kw)

    def protected(self, who):
        handler, ctx = self.ctx_for(who, "GET", "/members/protected", {})
        return json.loads(dumps(handler(ctx)))["members"]

    # ---- the rule --------------------------------------------------------------------------
    def test_another_admin_cannot_lower_the_instance_admin(self):
        self.refused("admin", "root", {"role": MEMBER})
        self.refused("admin", "root", {"role": GUEST})
        self.refused("admin", "root", {"role": "15"})

    def test_nor_raise_them_or_send_the_role_they_have(self):
        self.refused("admin", "root", {"role": ADMIN})
        self.set_role("root", MEMBER)                       # an instance admin who is a member of this workspace
        self.refused("admin", "root", {"role": ADMIN})
        self.refused("admin", "root", {"role": MEMBER})
        self.refused("admin", "root", {"role": GUEST})

    def test_whatever_the_body_says(self):
        for body in ({}, {"role": None}, {"role": "member"}, {"is_active": False}, {"role": ADMIN, "workspace": "x"}):
            self.refused("admin", "root", body)

    def test_other_members_are_plane_s_business(self):
        self.handed_on("root", "member", {"role": GUEST})
        self.handed_on("root", "admin", {"role": MEMBER})   # the instance admin changes another admin
        self.handed_on("root", "member", {})                # Plane answers "Only the role of a workspace member can be updated"

    def test_only_the_instance_admin_changes_a_role(self):
        for who, target in (("admin", "member"), ("admin", "admin"), ("member", "admin")):
            result, forward = self.change(who, target, {"role": GUEST})
            self.assertIsInstance(result, ApiError, (who, target))
            self.assertEqual((result.code, result.message, result.extra),
                             (403, "Only the instance admin can change a member's role.", {"error_code": SETTINGS_LOCKED}), (who, target))
            forward.assert_not_called()                     # Plane never sees the request

    def test_the_instance_admin_s_own_role_is_left_to_plane(self):
        self.handed_on("root", "root", {"role": MEMBER})    # Plane answers "You cannot update your own role"

    def test_a_removed_instance_admin_is_an_ordinary_member(self):
        self.user("former")
        self.join("former", ADMIN)
        self.instance_admin("former", deleted="now()")
        self.handed_on("root", "former", {"role": GUEST})

    def test_the_member_is_looked_up_in_this_workspace(self):
        elsewhere = self.join("root", ADMIN, ws=self.workspace("other"))   # the instance admin's membership of another workspace
        result, forward = self.change("root", "root", {"role": GUEST}, member=str(elsewhere))
        self.assertEqual(result, PLANE_OK)                  # not a member row of this workspace: Plane answers 404
        self.assertEqual(forward.call_args.args[2], f"/api/workspaces/{self.ws['slug']}/members/{elsewhere}/")

    def test_the_member_id_must_be_a_uuid(self):
        for member in ("", "leave", "1 OR 1=1", "abc/../def"):
            result, forward = self.change("admin", "root", {"role": GUEST}, member=member)
            self.assertEqual(result.code, 400, member)
            forward.assert_not_called()

    def test_an_id_in_another_spelling_is_the_same_member(self):
        result, forward = self.change("admin", "root", {"role": GUEST}, member=str(self.rows["root"]).upper())
        self.assertEqual((result.code, result.message), (400, LOCKED))
        spelled = str(self.rows["member"]).upper().replace("-", "")
        result, forward = self.change("root", "member", {"role": GUEST}, member=spelled)
        self.assertEqual(forward.call_args.args[2], f"/api/workspaces/{self.ws['slug']}/members/{self.rows['member']}/")

    def test_without_a_session_cookie_nothing_is_handed_on(self):
        result, forward = self.change("root", "member", {"role": GUEST}, cookie="csrftoken=x")
        self.assertEqual(result.code, 401)
        forward.assert_not_called()

    # ---- removing ---------------------------------------------------------------------------
    def test_the_instance_admin_cannot_be_removed_by_another_admin(self):
        cannot = "This member is the instance admin. The instance admin cannot be removed from a workspace."
        self.assert_refused(self.remove("admin", "root"), cannot, "INSTANCE_ADMIN_CANNOT_BE_REMOVED")
        for role in (MEMBER, GUEST):                        # whatever role they hold here
            self.set_role("root", role)
            self.assert_refused(self.remove("admin", "root"), cannot, "INSTANCE_ADMIN_CANNOT_BE_REMOVED")

    def test_the_instance_admin_removes_another_workspace_admin_and_any_other_member(self):
        self.user("second")
        self.join("second", ADMIN)
        for who, target in (("root", "second"), ("root", "admin"), ("root", "member")):
            result, forward = self.remove(who, target)
            self.assertEqual(result, (204, None), (who, target))            # Plane's answer, unchanged
            forward.assert_called_once_with("plane.test", "DELETE", f"/api/workspaces/{self.ws['slug']}/members/{self.rows[target]}/",
                                            None, {"Cookie": "session-id=abc123"})

    def test_only_the_instance_admin_removes_a_member(self):
        for who, target in (("admin", "member"), ("admin", "admin"), ("member", "admin")):
            result, forward = self.remove(who, target)
            self.assertIsInstance(result, ApiError, (who, target))
            self.assertEqual((result.code, result.message, result.extra),
                             (403, "Only the instance admin can remove a member from the workspace.", {"error_code": SETTINGS_LOCKED}))
            forward.assert_not_called()

    def test_removing_oneself_and_a_former_instance_admin_are_plane_s_business(self):
        result, forward = self.remove("root", "root")       # Plane answers "You cannot remove yourself ... Please use leave workspace"
        self.assertEqual((result, forward.call_count), ((204, None), 1))
        self.user("former")
        self.join("former", ADMIN)
        self.instance_admin("former", deleted="now()")
        result, forward = self.remove("root", "former")
        self.assertEqual((result, forward.call_count), ((204, None), 1))

    def test_removing_needs_a_member_id_and_a_session(self):
        result, forward = self.call("root", "DELETE", "/members/remove", {"member": "leave"})
        self.assertEqual((result.code, forward.call_count), (400, 0))
        result, forward = self.remove("root", "member", cookie="csrftoken=x")
        self.assertEqual((result.code, forward.call_count), (401, 0))

    # ---- leaving ----------------------------------------------------------------------------
    def test_the_instance_admin_cannot_leave(self):
        cannot = "You are the instance admin. The instance admin cannot leave a workspace."
        self.assert_refused(self.call("root", "POST", "/members/leave"), cannot, "INSTANCE_ADMIN_CANNOT_LEAVE")
        self.set_role("root", GUEST)                        # whatever role they hold here
        self.assert_refused(self.call("root", "POST", "/members/leave"), cannot, "INSTANCE_ADMIN_CANNOT_LEAVE")

    def test_another_workspace_admin_and_any_other_member_can_leave(self):
        for who in ("admin", "member"):
            result, forward = self.call(who, "POST", "/members/leave")
            self.assertEqual(result, (204, None), who)      # or Plane's refusal: the only admin of the workspace or of a project
            forward.assert_called_once_with("plane.test", "POST", f"/api/workspaces/{self.ws['slug']}/members/leave/",
                                            None, {"Cookie": "session-id=abc123"})

    def test_a_former_instance_admin_can_leave_and_leaving_needs_a_session(self):
        self.user("former")
        self.join("former", ADMIN)
        self.instance_admin("former", deleted="now()")
        result, forward = self.call("former", "POST", "/members/leave")
        self.assertEqual((result, forward.call_count), ((204, None), 1))
        result, forward = self.call("admin", "POST", "/members/leave", cookie=None)
        self.assertEqual((result.code, forward.call_count), (401, 0))

    # ---- who the page disables -------------------------------------------------------------
    def test_an_admin_is_told_who_the_instance_admins_are(self):
        expected = [{"member_id": str(self.rows["root"]), "user_id": str(self.users["root"])}]
        self.assertEqual(self.protected("admin"), expected)
        self.assertEqual(self.protected("root"), expected)
        self.set_role("root", GUEST)                        # whatever role they have here
        self.assertEqual(self.protected("admin"), expected)

    def test_someone_who_is_not_an_admin_is_told_about_themselves_only(self):
        self.assertEqual(self.protected("member"), [])      # sees no role selects and no menu on other rows
        self.user("second")
        self.join("second", GUEST)
        self.instance_admin("second")                       # an instance admin who is a guest of this workspace
        self.assertEqual(self.protected("second"), [{"member_id": str(self.rows["second"]), "user_id": str(self.users["second"])}])
        self.assertEqual(len(self.protected("admin")), 2)

    def test_only_active_members_of_this_workspace_who_are_still_instance_admins(self):
        for name, active, deleted in (("gone", False, "NULL"), ("former", True, "now()")):
            self.user(name)
            self.join(name, ADMIN, active=active)
            self.instance_admin(name, deleted=deleted)
        self.user("elsewhere")
        self.join("elsewhere", ADMIN, ws=self.workspace("other"))
        self.instance_admin("elsewhere")
        self.assertEqual([m["user_id"] for m in self.protected("admin")], [str(self.users["root"])])


if __name__ == "__main__":
    unittest.main()
