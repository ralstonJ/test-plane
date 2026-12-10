"""Tests for planelog.py: what is changed on Plane's workspace and project settings pages is written
to the audit log. Run against the real database inside a transaction that is rolled back (the
fixture is test_invitations.InvitationCase). Plane itself is not called: plane.forward is replaced
by a function that does to Plane's tables what Plane would have done, on the test's connection, and
answers as Plane does; what was handed on and what was logged is then looked at."""

import uuid
from unittest import mock

import core
import planelog
from core import ApiError, Ctx
from test_invitations import InvitationCase
from test_members import ADMIN, GUEST, MEMBER

COOKIE = {"Cookie": "session-id=abc123"}


class SettingsLog(InvitationCase):
    def setUp(self):
        super().setUp()
        self.project = uuid.uuid4()
        self.conn.execute(
            """INSERT INTO projects (id, name, description, network, identifier, workspace_id, cycle_view, module_view, issue_views_view,
                                     page_view, intake_view, archive_in, close_in, logo_props, is_time_tracking_enabled,
                                     is_issue_type_enabled, guest_view_all_features, timezone, created_at, updated_at)
               VALUES (%s, 'Claims', 'Open claims', 0, %s, %s, true, true, true, true, false, 0, 0, '{}', false, false, false, 'UTC', now(), now())""",
            (self.project, f"C{self.tag[:6]}".upper(), self.ws["id"]))
        self.key = f"C{self.tag[:6]}".upper()
        self.in_project = {}
        for name, role in (("admin", ADMIN), ("member", MEMBER)):
            self.in_project[name] = self.project_member(name, role)
        self.base = f"/api/workspaces/{self.ws['slug']}/"

    def project_member(self, name, role, active=True):
        row_id = uuid.uuid4()
        self.conn.execute(
            """INSERT INTO project_members (id, role, member_id, project_id, workspace_id, view_props, default_props, sort_order,
                                            preferences, is_active, created_at, updated_at)
               VALUES (%s, %s, %s, %s, %s, '{}', '{}', 65535, '{}', %s, now(), now())""",
            (row_id, role, self.users[name], self.project, self.ws["id"], active))
        return row_id

    def call(self, who, method, path, query=None, body=None, plane_does=None, plane_says=(200, {"ok": True}), sign_in=True):
        """The endpoint as server.py calls it. `plane_does` is SQL (or a list of it) Plane would have run."""
        for m, regex, handler, flags in core.ROUTES:
            if m == method and regex.match("/org/api" + path):
                break
        else:
            self.fail(f"no route for {method} {path}")
        if sign_in:
            self.assertIs(flags["auth"], True)
            role = core.membership(self.conn, self.ws["id"], self.users[who])
            ctx = Ctx(self.conn, {"id": str(self.users[who])}, self.ws, role["role"], {"workspace": self.ws["slug"], **(query or {})},
                      body or {}, {}, cookie="session-id=abc123", host="plane.test")
        else:
            ctx = Ctx(self.conn, None, None, None, query or {}, body or {}, {}, cookie="session-id=abc123", host="plane.test")

        def plane_answers(host, method, path, body, headers):
            if path == "/api/users/me/":
                return 200, {"id": str(self.users[who])}
            for sql in [plane_does] if isinstance(plane_does, (str, tuple)) else plane_does or []:
                self.conn.execute(*((sql,) if isinstance(sql, str) else sql))
            return plane_says

        self.conn.execute("DELETE FROM custom_audit WHERE workspace_id = %s", (self.ws["id"],))
        with mock.patch.object(planelog.plane, "forward", side_effect=plane_answers) as forward:
            try:
                result = handler(ctx)
            except ApiError as exc:
                result = exc
        return result, forward, self.logged()

    def logged(self):
        return self.conn.execute(
            "SELECT actor_user_id, actor_name, area, action, entity_type, entity_id, summary, before, after FROM custom_audit "
            "WHERE workspace_id = %s ORDER BY at", (self.ws["id"],)).fetchall()

    def one(self, rows):
        self.assertEqual(len(rows), 1, [r["summary"] for r in rows])
        return rows[0]

    # ---- workspace settings, General ---------------------------------------------------------
    def test_a_change_to_the_workspace_s_details_is_logged_with_who_made_it(self):
        body = {"name": "Northwind", "organization_size": "11-50"}
        result, forward, rows = self.call("root", "PATCH", "/plane/workspace", body=body, plane_does=(
            "UPDATE workspaces SET name = 'Northwind', organization_size = '11-50' WHERE id = %s", (self.ws["id"],)))
        self.assertEqual(result, (200, {"ok": True}))       # Plane's answer, unchanged
        forward.assert_called_once_with("plane.test", "PATCH", self.base, body, COOKIE)
        row = self.one(rows)
        self.assertEqual((row["area"], row["action"], row["entity_id"]), ("workspace", "workspace_changed", self.ws["id"]))
        self.assertEqual((row["actor_user_id"], row["actor_name"]), (self.users["root"], "root"))
        self.assertEqual(row["summary"], f"Workspace settings: name \"test {self.tag}\" → \"Northwind\"; company size (empty) → \"11-50\"")
        self.assertEqual((row["before"]["name"], row["after"]), (f"test {self.tag}", {"name": "Northwind", "organization_size": "11-50"}))

    def test_what_plane_refuses_and_what_changes_nothing_is_not_logged(self):
        refused = (403, {"error": "You don't have the required permissions."})
        result, _, rows = self.call("root", "PATCH", "/plane/workspace", body={"name": "Mine"}, plane_says=refused)
        self.assertEqual((result, rows), (refused, []))
        result, _, rows = self.call("root", "PATCH", "/plane/workspace", body={"name": f"test {self.tag}"})
        self.assertEqual(rows, [])                          # saved with the same values

    def test_a_new_logo_and_a_project_s_cover_picture_are_logged(self):
        asset = uuid.uuid4()
        self.conn.execute("SET CONSTRAINTS ALL DEFERRED")   # the pictures themselves are not made here
        _, forward, rows = self.call("root", "PATCH", "/plane/workspace/asset", {"asset": str(asset)}, plane_says=(204, None), plane_does=[
            ("UPDATE workspaces SET logo = 'https://example.invalid/logo.png' WHERE id = %s", (self.ws["id"],)),
            ("UPDATE projects SET cover_image = 'https://example.invalid/cover.png' WHERE id = %s", (self.project,))])
        forward.assert_called_once_with("plane.test", "PATCH", f"/api/assets/v2/workspaces/{self.ws['slug']}/{asset}/", {}, COOKIE)
        self.assertEqual([(r["area"], r["summary"]) for r in rows], [
            ("workspace", "Workspace settings: logo added"), ("project", f"Project {self.key} \"Claims\": cover image added")])
        _, forward, rows = self.call("root", "DELETE", "/plane/workspace/asset", {"asset": str(asset)}, plane_says=(204, None), plane_does=(
            "UPDATE workspaces SET logo = '' WHERE id = %s", (self.ws["id"],)))
        self.assertIsNone(forward.call_args.args[3])        # a DELETE carries no body
        self.assertEqual(self.one(rows)["summary"], "Workspace settings: logo removed")

    # ---- workspace settings, Members ---------------------------------------------------------
    def test_inviting_people_is_logged_one_row_for_each(self):
        emails = [f"ada.{self.tag}@example.invalid", f"bob.{self.tag}@example.invalid"]
        body = {"emails": [{"email": emails[0], "role": MEMBER}, {"email": emails[1], "role": GUEST}]}
        self.invite(emails[1], GUEST)                       # already invited: Plane writes nothing for it
        ada = uuid.uuid4()
        result, forward, rows = self.call("root", "POST", "/plane/invitations", body=body, plane_does=(
            """INSERT INTO workspace_member_invites (id, email, accepted, token, role, workspace_id, created_at, updated_at)
               VALUES (%s, %s, false, 't', 15, %s, now(), now())""", (ada, emails[0], self.ws["id"])))
        forward.assert_called_once_with("plane.test", "POST", self.base + "invitations/", body, COOKIE)
        row = self.one(rows)
        self.assertEqual((row["action"], row["entity_type"], row["entity_id"]), ("invitation_sent", "invitation", ada))
        self.assertEqual((row["summary"], row["after"]), (f"Invited {emails[0]} as Member", {"email": emails[0], "role": "Member"}))

    def test_changing_and_removing_an_invitation_is_logged(self):
        email = f"ada.{self.tag}@example.invalid"
        invitation = self.invite(email, MEMBER)
        query = {"invitation": str(invitation)}
        _, forward, rows = self.call("root", "PATCH", "/plane/invitations/one", query, {"role": ADMIN}, plane_does=(
            "UPDATE workspace_member_invites SET role = 20 WHERE id = %s", (invitation,)))
        forward.assert_called_once_with("plane.test", "PATCH", f"{self.base}invitations/{invitation}/", {"role": ADMIN}, COOKIE)
        self.assertEqual(self.one(rows)["summary"], f"Changed the invitation of {email} from Member to Admin")
        _, _, rows = self.call("root", "DELETE", "/plane/invitations/one", query, plane_says=(204, None), plane_does=(
            "UPDATE workspace_member_invites SET deleted_at = now() WHERE id = %s", (invitation,)))
        row = self.one(rows)
        self.assertEqual((row["action"], row["summary"]), ("invitation_removed", f"Removed the invitation of {email} (Admin)"))
        result, _, _ = self.call("root", "DELETE", "/plane/invitations/one", {"invitation": "x"})
        self.assertEqual((result.code, result.message), (400, "invitation must be a UUID"))

    def test_a_role_change_a_removal_and_leaving_are_logged(self):
        _, _, rows = self.call("root", "PATCH", "/members/role", {"member": str(self.rows["member"])}, {"role": ADMIN}, plane_does=(
            "UPDATE workspace_members SET role = 20 WHERE id = %s", (self.rows["member"],)))
        row = self.one(rows)
        self.assertEqual((row["action"], row["entity_id"], row["actor_name"]), ("member_role_changed", self.users["member"], "root"))
        self.assertEqual((row["summary"], row["before"], row["after"]),
                         ("Changed the workspace role of member from Member to Admin", {"role": "Member"}, {"role": "Admin"}))
        _, _, rows = self.call("root", "DELETE", "/members/remove", {"member": str(self.rows["member"])}, plane_says=(204, None), plane_does=(
            "UPDATE workspace_members SET is_active = false WHERE id = %s", (self.rows["member"],)))
        self.assertEqual(self.one(rows)["summary"], "Removed member from the workspace (was Admin)")
        _, _, rows = self.call("admin", "POST", "/members/leave", plane_says=(204, None), plane_does=(
            "UPDATE workspace_members SET is_active = false WHERE id = %s", (self.rows["admin"],)))
        row = self.one(rows)
        self.assertEqual((row["action"], row["summary"], row["actor_name"]), ("member_left", "Left the workspace (was Admin)", "admin"))

    def test_accepting_an_invitation_is_logged_under_the_name_of_who_joined(self):
        self.user("ada")
        invitation = self.invite(self.email_of("ada"), GUEST)
        joins = [("UPDATE workspace_member_invites SET deleted_at = now() WHERE id = %s", (invitation,)),
                 ("""INSERT INTO workspace_members (id, role, member_id, workspace_id, view_props, default_props, issue_props, is_active,
                                                    explored_features, getting_started_checklist, tips, created_at, updated_at)
                     VALUES (%s, 5, %s, %s, '{}', '{}', '{}', true, '{}', '{}', '{}', now(), now())""",
                  (uuid.uuid4(), self.users["ada"], self.ws["id"]))]
        _, _, rows = self.call("ada", "POST", "/invitations/join", {"workspace": self.ws["slug"], "invitation": str(invitation)},
                               {"accepted": True, "token": "t"}, plane_does=joins, sign_in=False)
        row = self.one(rows)
        self.assertEqual((row["action"], row["actor_user_id"], row["actor_name"]), ("member_joined", self.users["ada"], "ada"))
        self.assertEqual(row["summary"], "Accepted the invitation and joined the workspace as Guest")

    def test_declining_an_invitation_and_accepting_from_the_own_list_are_logged(self):
        self.user("ada")
        invitation = self.invite(self.email_of("ada"), MEMBER)
        _, _, rows = self.call("ada", "POST", "/invitations/join", {"workspace": self.ws["slug"], "invitation": str(invitation)},
                               {"accepted": False, "token": "t"}, sign_in=False, plane_does=(
            "UPDATE workspace_member_invites SET responded_at = now(), accepted = false WHERE id = %s", (invitation,)))
        row = self.one(rows)
        self.assertEqual((row["action"], row["actor_name"]), ("invitation_declined", "ada"))
        self.assertEqual(row["summary"], f"{self.email_of('ada')} declined the invitation (Member)")
        self.join("ada", GUEST, active=False)               # was a member once: accepting brings the membership back
        _, _, rows = self.call("ada", "POST", "/invitations/mine", body={"invitations": [str(invitation)]}, sign_in=False,
                               plane_says=(204, None), plane_does=[
            ("UPDATE workspace_member_invites SET deleted_at = now() WHERE id = %s", (invitation,)),
            ("UPDATE workspace_members SET is_active = true, role = 15 WHERE workspace_id = %s AND member_id = %s", (self.ws["id"], self.users["ada"]))])
        self.assertEqual(self.one(rows)["summary"], "Accepted the invitation and joined the workspace as Member")

    def email_of(self, name):
        return f"{name}.{self.tag}@example.invalid"

    # ---- project settings, General -----------------------------------------------------------
    def test_a_change_to_a_project_s_details_is_logged(self):
        query = {"project": str(self.project)}
        body = {"name": "Claims 2027", "network": 2, "project_lead": str(self.users["admin"]), "cycle_view": False}
        result, forward, rows = self.call("admin", "PATCH", "/plane/project", query, body, plane_does=(
            "UPDATE projects SET name = 'Claims 2027', network = 2, project_lead_id = %s, cycle_view = false, description = 'Open claims' WHERE id = %s",
            (self.users["admin"], self.project)))
        self.assertEqual(result, (200, {"ok": True}))
        forward.assert_called_once_with("plane.test", "PATCH", f"{self.base}projects/{self.project}/", body, COOKIE)
        row = self.one(rows)
        self.assertEqual((row["area"], row["action"], row["entity_type"], row["entity_id"]), ("project", "project_changed", "project", self.project))
        self.assertEqual(row["summary"], f"Project {self.key} \"Claims\": name \"Claims\" → \"Claims 2027\"; access Private → Public; "
                                         "project lead nobody → admin; Cycles on → off")
        self.assertEqual(row["after"], {"name": "Claims 2027", "network": "Public", "project_lead_id": str(self.users["admin"]), "cycle_view": False})

    def test_archiving_restoring_and_deleting_a_project_are_logged(self):
        query = {"project": str(self.project)}
        _, forward, rows = self.call("admin", "POST", "/plane/project/archive", query, plane_does=(
            "UPDATE projects SET archived_at = now() WHERE id = %s", (self.project,)))
        forward.assert_called_once_with("plane.test", "POST", f"{self.base}projects/{self.project}/archive/", None, COOKIE)
        self.assertEqual(self.one(rows)["summary"], f"Archived project {self.key} \"Claims\"")
        _, _, rows = self.call("admin", "DELETE", "/plane/project/archive", query, plane_says=(204, None), plane_does=(
            "UPDATE projects SET archived_at = NULL WHERE id = %s", (self.project,)))
        self.assertEqual(self.one(rows)["summary"], f"Restored project {self.key} \"Claims\" from the archive")
        _, _, rows = self.call("admin", "DELETE", "/plane/project", query, plane_says=(204, None), plane_does=[
            ("UPDATE projects SET deleted_at = now() WHERE id = %s", (self.project,)),
            ("UPDATE project_members SET deleted_at = now() WHERE project_id = %s", (self.project,))])
        row = self.one(rows)                                # one row, not one for every member that went with it
        self.assertEqual((row["action"], row["summary"]), ("project_deleted", f"Deleted project {self.key} \"Claims\""))

    # ---- project settings, Members -----------------------------------------------------------
    def test_adding_a_member_a_role_change_a_removal_and_leaving_are_logged(self):
        query = {"project": str(self.project)}
        self.project_member("root", ADMIN, active=False)    # was in the project once: Plane makes the row active again
        body = {"members": [{"member_id": str(self.users["root"]), "role": MEMBER}]}
        _, forward, rows = self.call("admin", "POST", "/plane/project/members", query, body, plane_says=(201, []), plane_does=(
            "UPDATE project_members SET is_active = true, role = 15 WHERE project_id = %s AND member_id = %s", (self.project, self.users["root"])))
        forward.assert_called_once_with("plane.test", "POST", f"{self.base}projects/{self.project}/members/", body, COOKIE)
        row = self.one(rows)
        self.assertEqual((row["action"], row["entity_type"], row["entity_id"]), ("project_member_added", "project_member", self.users["root"]))
        self.assertEqual(row["summary"], f"Added root to project {self.key} \"Claims\" as Member")
        one = {**query, "member": str(self.in_project["member"])}
        _, forward, rows = self.call("admin", "PATCH", "/plane/project/members/one", one, {"role": GUEST}, plane_does=(
            "UPDATE project_members SET role = 5 WHERE id = %s", (self.in_project["member"],)))
        forward.assert_called_once_with("plane.test", "PATCH", f"{self.base}projects/{self.project}/members/{self.in_project['member']}/", {"role": GUEST}, COOKIE)
        self.assertEqual(self.one(rows)["summary"], f"Changed the role of member in project {self.key} \"Claims\" from Member to Guest")
        _, _, rows = self.call("admin", "DELETE", "/plane/project/members/one", one, plane_says=(204, None), plane_does=(
            "UPDATE project_members SET is_active = false WHERE id = %s", (self.in_project["member"],)))
        self.assertEqual(self.one(rows)["summary"], f"Removed member from project {self.key} \"Claims\" (was Guest)")
        _, forward, rows = self.call("admin", "POST", "/plane/project/members/leave", query, plane_says=(204, None), plane_does=(
            "UPDATE project_members SET is_active = false WHERE id = %s", (self.in_project["admin"],)))
        forward.assert_called_once_with("plane.test", "POST", f"{self.base}projects/{self.project}/members/leave/", None, COOKIE)
        row = self.one(rows)
        self.assertEqual((row["action"], row["summary"]), ("project_member_left", f"Left project {self.key} \"Claims\" (was Admin)"))

    def test_a_project_of_another_workspace_is_handed_on_and_nothing_is_logged(self):
        result, forward, rows = self.call("admin", "PATCH", "/plane/project", {"project": str(uuid.uuid4())}, {"name": "x"},
                                          plane_says=(404, {"error": "The requested resource does not exist."}))
        self.assertEqual((result[0], forward.call_count, rows), (404, 1, []))        # Plane says what is wrong with it

    def test_the_audit_log_shows_both_areas(self):
        self.conn.execute("DELETE FROM custom_audit WHERE workspace_id = %s", (self.ws["id"],))
        for area in ("workspace", "project"):
            self.conn.execute("INSERT INTO custom_audit (workspace_id, actor_name, area, action, entity_type, summary) "
                              "VALUES (%s, 'x', %s, 'a', 'e', 's')", (self.ws["id"], area))
        self.assertEqual(sorted(r["area"] for r in self.logged()), ["project", "workspace"])


class ProjectCreate(InvitationCase):
    """Creating a project, by the web app and the public API: the org chart's "Create projects" set to No for a level (or a
    role) keeps its holders from it. member holds a role of that level, lead a role above it, admin (a workspace admin) a
    role of that level too, and may all the same."""

    NO = ('Project not created: your role, Surveyor (Staff), may not create projects. On the org chart, "Create projects" '
          'is set to No for its level, Staff (Structure → Permissions); HR or a workspace admin can change it.')
    BODY = {"name": "Motor claims", "identifier": "MOTOR", "network": 2}

    def setUp(self):
        super().setUp()
        self.user("lead")
        self.join("lead", MEMBER)
        doc = {"version": 1, "levels": [{"name": "Head"}, {"name": "Staff", "permissions": {"can_create_projects": False}}],
               "departments": [{"name": "Claims", "lead_role": "Head of Claims"}],
               "roles": [{"name": "Head of Claims", "department": "Claims", "level": "Head", "reports_to": None},
                         {"name": "Surveyor", "department": "Claims", "level": "Staff", "reports_to": "Head of Claims"},
                         {"name": "Clerk", "department": "Claims", "level": "Staff", "reports_to": "Head of Claims"}],
               "people": [{"full_name": "Lee Lead", "email": f"lead.{self.tag}@example.invalid", "role": "Head of Claims"},
                          {"full_name": "Sam Survey", "email": f"member.{self.tag}@example.invalid", "role": "Surveyor"},
                          {"full_name": "Ada Admin", "email": f"admin.{self.tag}@example.invalid", "role": "Clerk"}]}
        handler, ctx = self.ctx_for("root", "POST", "/structure/import", {}, {"structure": doc})
        handler(ctx)

    def create(self, who):
        handler, ctx = self.ctx_for(who, "POST", "/plane/projects", {}, dict(self.BODY))
        with mock.patch.object(planelog.plane, "forward", return_value=(201, {"id": "new-project"})) as forward:
            try:
                return handler(ctx), forward
            except ApiError as exc:
                return exc, forward

    def create_api(self, key):
        for m, regex, handler, flags in core.ROUTES:
            if m == "POST" and regex.match("/org/api/plane/projects/api"):
                break
        self.assertIs(flags["auth"], False)                 # an API client has a key, not a session
        ctx = Ctx(self.conn, None, None, None, {"workspace": self.ws["slug"]}, dict(self.BODY), {},
                  headers={"X-Api-Key": key} if key else {}, host="plane.test")
        with mock.patch.object(planelog.plane, "forward", return_value=(201, {"id": "new-project"})) as forward:
            try:
                return handler(ctx), forward
            except ApiError as exc:
                return exc, forward

    def key_of(self, who):
        key = "plane_api_" + uuid.uuid4().hex
        self.conn.execute(
            """INSERT INTO api_tokens (id, token, label, user_type, user_id, workspace_id, description, is_active, created_at, updated_at)
               VALUES (%s, %s, 'test', 0, %s, %s, '', true, now(), now())""", (uuid.uuid4(), key, self.users[who], self.ws["id"]))
        return key

    def test_a_role_of_that_level_is_refused_and_plane_never_sees_it(self):
        result, forward = self.create("member")
        self.assertIsInstance(result, ApiError)
        self.assertEqual((result.code, result.message, result.extra), (403, self.NO, {"error_code": "ROLE_MAY_NOT_CREATE_PROJECT"}))
        forward.assert_not_called()

    def test_a_role_above_it_and_a_workspace_admin_go_on_to_plane_as_they_came(self):
        for who in ("lead", "admin", "root"):
            result, forward = self.create(who)
            self.assertEqual(result, (201, {"id": "new-project"}), who)
            forward.assert_called_once_with("plane.test", "POST", f"/api/workspaces/{self.ws['slug']}/projects/", self.BODY, COOKIE)

    def test_the_role_s_own_value_wins_and_the_sentence_says_so(self):
        self.conn.execute("UPDATE custom_role SET can_create_projects = true WHERE workspace_id = %s AND name = 'Surveyor'", (self.ws["id"],))
        self.assertEqual(self.create("member")[0], (201, {"id": "new-project"}))
        self.conn.execute("UPDATE custom_level SET can_create_projects = NULL WHERE workspace_id = %s", (self.ws["id"],))
        self.conn.execute("UPDATE custom_role SET can_create_projects = false WHERE workspace_id = %s AND name = 'Surveyor'", (self.ws["id"],))
        result, _ = self.create("member")
        self.assertIn('"Create projects" is set to No for the role (Structure → Permissions)', result.message)

    def test_create_tickets_and_create_projects_are_apart(self):
        handler, ctx = self.ctx_for("member", "GET", "/can-create", {})
        told = handler(ctx)
        self.assertEqual(told["work_items"], {"can_create": True, "reason": None})
        self.assertEqual(told["projects"], {"can_create": False, "reason": "Your role, Surveyor (Staff), may not create projects." + self.NO.split("projects.", 1)[1]})
        handler, ctx = self.ctx_for("lead", "GET", "/can-create", {})
        self.assertTrue(handler(ctx)["projects"]["can_create"])

    def test_the_public_api_holds_a_member_s_key_to_it_and_hands_anything_else_on(self):
        result, forward = self.create_api(self.key_of("member"))
        self.assertEqual((result.code, result.message), (403, self.NO))
        forward.assert_not_called()
        for key in (self.key_of("lead"), self.key_of("admin"), "not-a-key", None):
            result, forward = self.create_api(key)
            self.assertEqual(result, (201, {"id": "new-project"}), key)
            forward.assert_called_once_with("plane.test", "POST", f"/api/v1/workspaces/{self.ws['slug']}/projects/", self.BODY,
                                            {"X-Api-Key": key} if key else {})

