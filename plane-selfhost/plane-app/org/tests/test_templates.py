"""Tests for templates.py: work item templates of a project, and the check that refuses a new work item
missing a required field of its template. The parsing and cleaning of descriptions is tested on its
own; the rest runs against the real database, in a throw-away workspace and project inside a
transaction that is rolled back (the fixture is test_members.WorkspaceCase). Plane itself is not
called: plane.forward is replaced, and what would have been handed on to Plane is looked at instead."""

import unittest
import uuid
from unittest import mock

import core
import templates
from core import ApiError, Ctx
from test_members import ADMIN, GUEST, MEMBER, WorkspaceCase

CREATED = (201, {"id": "new-work-item"})
PLANE_HTML = ('<p class="editor-paragraph-block" data-id="1"><strong>Template:</strong> Workshop survey</p>'
              '<p class="editor-paragraph-block" data-id="2"><strong>Workshop name:</strong>&nbsp;Al Quoz Auto Care</p>'
              '<p class="editor-paragraph-block" data-id="3"><strong>Workshop address:</strong> Street 18, Al Quoz 3</p>'
              '<p class="editor-paragraph-block" data-id="4">Inspect the vehicle.</p>')
WORKSHOP = {"name": "Workshop survey", "about": "A survey at a repair workshop", "is_default": True, "title": "Survey at {Workshop name}",
            "fields": [{"label": "Workshop name", "type": "text", "required": True},
                       {"label": "Workshop address", "type": "text", "required": True},
                       {"label": "Contact", "type": "text", "required": False}]}


class Descriptions(unittest.TestCase):
    def test_label_lines_are_read_as_plane_s_editor_writes_them(self):
        values = templates.label_values(PLANE_HTML)
        self.assertEqual(values["template"], "Workshop survey")
        self.assertEqual(values["workshop name"], "Al Quoz Auto Care")          # &nbsp; after the colon is a space
        self.assertEqual(values["workshop address"], "Street 18, Al Quoz 3")
        self.assertNotIn("inspect the vehicle.", values)

    def test_lines_split_at_breaks_and_list_items_and_the_first_line_of_a_label_counts(self):
        values = templates.label_values("<p>Workshop name: A<br>Workshop address: B</p><ul><li><p>Contact: C</p></li></ul><p>Workshop name: later</p>")
        self.assertEqual((values["workshop name"], values["workshop address"], values["contact"]), ("A", "B", "C"))

    def test_an_empty_value_is_no_value(self):
        self.assertEqual(templates.label_values("<p><strong>Workshop name:</strong> </p>")["workshop name"], "")

    def test_a_description_is_kept_to_the_tags_plane_reads_back(self):
        out = templates.clean_html('<h2 onclick="x()">Steps</h2><script>alert(1)</script><p style="color:red">Look <b>here</b> '
                                   '<a href="javascript:alert(1)">bad</a> <a href="https://example.com">good</a></p>'
                                   '<img src="x" onerror="alert(1)"><ul data-type="taskList"><li data-type="taskItem" data-checked="true">done</li></ul>')
        self.assertNotIn("script", out)
        self.assertNotIn("alert", out.replace("alert(1)</", ""))                 # no handler and no javascript: link survives
        self.assertNotIn("onclick", out)
        self.assertNotIn("style", out)
        self.assertNotIn("<img", out)
        self.assertIn("<h2>Steps</h2>", out)
        self.assertIn("<b>here</b>", out)
        self.assertIn('<a href="https://example.com" rel="noopener noreferrer nofollow" target="_blank">good</a>', out)
        self.assertIn("bad", out)                                                # the text of a refused link stays
        self.assertIn('<ul data-type="taskList"><li data-type="taskItem" data-checked="true">done</li></ul>', out)

    def test_an_empty_description_is_none(self):
        self.assertIsNone(templates.clean_html("<p> </p><p></p>"))


class TemplateCase(WorkspaceCase):
    """The workspace of WorkspaceCase with a project: admin is its admin, member a member; root is an admin
    of the workspace only, and guest and outsider are a guest of the project and a member of the workspace only."""

    def setUp(self):
        super().setUp()
        for name in ("guest", "outsider"):
            self.user(name)
        self.join("guest", MEMBER)
        self.join("outsider", MEMBER)
        self.project = self.add_project("Surveyor", "S" + self.tag[:5].upper())
        self.other = self.add_project("Other", "O" + self.tag[:5].upper())
        for name, role in (("admin", ADMIN), ("member", MEMBER), ("guest", GUEST)):
            self.project_member(self.project, name, role)
        self.project_member(self.other, "admin", ADMIN)
        self.state = self.add_state(self.project, "Ready for survey", "unstarted", default=True)
        self.foreign_state = self.add_state(self.other, "Elsewhere", "unstarted", default=True)
        self.label = self.add_label(self.project, "Motor")

    def add_project(self, name, identifier):
        pid = uuid.uuid4()
        self.conn.execute(
            """INSERT INTO projects (id, name, description, network, identifier, workspace_id, cycle_view, module_view, issue_views_view,
                                     page_view, intake_view, archive_in, close_in, logo_props, is_time_tracking_enabled,
                                     is_issue_type_enabled, guest_view_all_features, timezone, created_at, updated_at)
               VALUES (%s, %s, '', 0, %s, %s, true, true, true, true, false, 0, 0, '{}', false, false, false, 'UTC', now(), now())""",
            (pid, name, identifier, self.ws["id"]))
        return pid

    def project_member(self, project, name, role):
        self.conn.execute(
            """INSERT INTO project_members (id, role, member_id, project_id, workspace_id, view_props, default_props, sort_order,
                                            preferences, is_active, created_at, updated_at)
               VALUES (%s, %s, %s, %s, %s, '{}', '{}', 65535, '{}', true, now(), now())""",
            (uuid.uuid4(), role, self.users[name], project, self.ws["id"]))

    def add_state(self, project, name, group, default=False):
        sid = uuid.uuid4()
        self.conn.execute(
            """INSERT INTO states (id, name, description, color, slug, project_id, workspace_id, sequence, "group", "default", is_triage,
                                   created_at, updated_at)
               VALUES (%s, %s, '', '#888888', %s, %s, %s, 1000, %s, %s, false, now(), now())""",
            (sid, name, name.lower().replace(" ", "-"), project, self.ws["id"], group, default))
        return sid

    def add_label(self, project, name):
        lid = uuid.uuid4()
        self.conn.execute(
            """INSERT INTO labels (id, name, description, color, sort_order, project_id, workspace_id, created_at, updated_at)
               VALUES (%s, %s, '', '#888888', 65535, %s, %s, now(), now())""", (lid, name, project, self.ws["id"]))
        return lid

    def call(self, who, method, path, query=None, body=None, params=None, plane_says=CREATED):
        """The endpoint as server.py calls it, with Plane's answer to a request handed on replaced."""
        for m, regex, handler, flags in core.ROUTES:
            if m == method and regex.match("/org/api" + path):
                break
        else:
            self.fail(f"no route for {method} {path}")
        role = core.membership(self.conn, self.ws["id"], self.users[who])["role"]
        ctx = Ctx(self.conn, {"id": str(self.users[who]), "display_name": who}, self.ws, role,
                  {"workspace": self.ws["slug"], **(query or {})}, body or {}, params or {}, cookie="session-id=abc123", host="plane.test")
        with mock.patch.object(templates.plane, "forward", return_value=plane_says) as forward:
            try:
                return handler(ctx), forward
            except ApiError as exc:
                return exc, forward

    def call_api(self, key, body, kind="work-items"):
        """The public API's create request (POST /api/v1/.../<kind>/) as the proxy hands it on, with an API key."""
        for m, regex, handler, flags in core.ROUTES:
            if m == "POST" and regex.match("/org/api/templates/check/api"):
                break
        self.assertIs(flags["auth"], False)                 # an API client has a key, not a session
        ctx = Ctx(self.conn, None, None, None, {"workspace": self.ws["slug"], "project": str(self.project), "kind": kind}, body, {},
                  headers={"X-Api-Key": key} if key else {}, host="plane.test")
        with mock.patch.object(templates.plane, "forward", return_value=CREATED) as forward:
            try:
                return handler(ctx), forward
            except ApiError as exc:
                return exc, forward

    def add(self, who="admin", body=None, project=None):
        result, _ = self.call(who, "POST", "/templates", {"project": str(project or self.project)}, body or WORKSHOP)
        return result

    def refused(self, result, code, text=None):
        self.assertIsInstance(result, ApiError, result)
        self.assertEqual(result.code, code, result.message)
        if text:
            self.assertIn(text, result.message)


class Managing(TemplateCase):
    def test_a_project_admin_adds_a_template_and_every_member_of_the_project_reads_it(self):
        status, t = self.add()
        self.assertEqual(status, 201)
        self.assertEqual([f["label"] for f in t["fields"]], ["Workshop name", "Workshop address", "Contact"])
        self.assertTrue(all(f["key"] for f in t["fields"]))
        for who in ("member", "guest", "root"):                       # root: a workspace admin outside the project
            listed, _ = self.call(who, "GET", "/templates", {"project": str(self.project)})
            self.assertEqual([x["name"] for x in listed["templates"]], ["Workshop survey"], who)
        self.assertFalse(self.call("member", "GET", "/templates", {"project": str(self.project)})[0]["can_edit"])
        self.assertTrue(self.call("root", "GET", "/templates", {"project": str(self.project)})[0]["can_edit"])

    def test_someone_outside_the_project_cannot_read_them_and_only_admins_change_them(self):
        self.refused(self.call("outsider", "GET", "/templates", {"project": str(self.project)})[0], 403, "not a member of the Surveyor project")
        for who in ("member", "guest", "outsider"):
            self.refused(self.add(who), 403, "Only an admin of the Surveyor project")
        self.assertEqual(self.add("root")[0], 201)

    def test_the_options_are_the_project_s_own(self):
        listed, _ = self.call("member", "GET", "/templates", {"project": str(self.project)})
        o = listed["options"]
        self.assertEqual([s["id"] for s in o["states"]], [self.state])
        self.assertEqual([x["name"] for x in o["labels"]], ["Motor"])
        self.assertEqual(sorted(p["display_name"] for p in o["people"]), ["admin", "member"])      # a guest cannot be assigned

    def test_what_is_refused_says_why(self):
        cases = [
            ({"fields": [{"label": "Name"}, {"label": "name"}]}, 'Two fields are called "name"'),
            ({"fields": [{"label": "Template"}]}, '"Template" is taken'),
            ({"fields": [{"label": "Workshop: name"}]}, "may not contain"),
            ({"fields": [{"label": "Kind", "type": "choice", "options": []}]}, 'The choice field "Kind" needs at least one option'),
            ({"fields": [{"label": "Kind", "type": "colour"}]}, "unknown type"),
            ({"title": "Survey at {Garage}"}, "The title uses {Garage}, which is not one of this template's fields"),
            ({"state_id": str(self.foreign_state)}, "The state chosen no longer belongs to this project"),
            ({"label_ids": [str(uuid.uuid4())]}, "of the labels chosen no longer belong to this project"),
            ({"assignee_ids": [str(self.users["guest"])]}, "of the assignees chosen no longer belong to this project"),
            ({"priority": "asap"}, "priority must be one of"),
            ({"name": "  "}, "The template's name is required"),
        ]
        for change, text in cases:
            self.refused(self.add(body={**WORKSHOP, "name": "Check", "is_default": False, **change}), 400, text)

    def test_a_name_is_used_once_per_project_and_there_is_one_default(self):
        self.assertEqual(self.add()[0], 201)
        self.refused(self.add(body={**WORKSHOP, "name": "workshop SURVEY"}), 409, 'already has a template called "workshop SURVEY"')
        self.assertEqual(self.add(body={**WORKSHOP, "name": "Workshop survey"}, project=self.other)[0], 201)   # another project
        status, second = self.add(body={**WORKSHOP, "name": "Re-inspection", "is_default": True})
        self.assertEqual(status, 201)
        listed, _ = self.call("member", "GET", "/templates", {"project": str(self.project)})
        self.assertEqual([(t["name"], t["is_default"]) for t in listed["templates"]], [("Re-inspection", True), ("Workshop survey", False)])

    def test_a_change_keeps_what_it_does_not_name_and_removing_ends_it(self):
        _, t = self.add(body={**WORKSHOP, "state_id": str(self.state), "label_ids": [str(self.label)], "priority": "high"})
        changed, _ = self.call("admin", "PATCH", f"/templates/{t['id']}", body={"about": "Changed"}, params={"id": str(t["id"])})
        self.assertEqual((changed["about"], changed["priority"], changed["state_id"], changed["label_ids"]), ("Changed", "high", self.state, [self.label]))
        self.assertEqual([f["key"] for f in changed["fields"]], [f["key"] for f in t["fields"]])          # the fields keep their keys
        self.refused(self.call("member", "PATCH", f"/templates/{t['id']}", body={"about": "x"}, params={"id": str(t["id"])})[0], 403)
        removed, _ = self.call("admin", "DELETE", f"/templates/{t['id']}", params={"id": str(t["id"])})
        self.assertEqual(removed, {"removed": True})
        self.assertEqual(self.call("member", "GET", "/templates", {"project": str(self.project)})[0]["templates"], [])
        self.refused(self.call("admin", "PATCH", f"/templates/{t['id']}", body={"about": "x"}, params={"id": str(t["id"])})[0], 404, "no longer exists")
        actions = [r["action"] for r in self.conn.execute(
            "SELECT action FROM custom_audit WHERE workspace_id = %s AND entity_type = 'work_item_template'", (self.ws["id"],)).fetchall()]
        self.assertEqual(sorted(actions), ["template_changed", "template_created", "template_removed"])


class NewWorkItems(TemplateCase):
    def create(self, description, who="member", project=None):
        body = {"name": "A survey", "description_html": description}
        return self.call(who, "POST", "/templates/check/create", {"project": str(project or self.project)}, body)

    def test_a_work_item_with_the_required_lines_goes_on_to_plane_as_it_came(self):
        self.add()
        result, forward = self.create(PLANE_HTML)
        self.assertEqual(result, CREATED)
        forward.assert_called_once_with("plane.test", "POST", f"/api/workspaces/{self.ws['slug']}/projects/{self.project}/issues/",
                                        {"name": "A survey", "description_html": PLANE_HTML}, {"Cookie": "session-id=abc123"})

    def test_a_missing_or_empty_required_line_is_refused_and_plane_never_sees_it(self):
        self.add()
        for description, missing in (("", ["Workshop name", "Workshop address"]),
                                     ("<p>Workshop name: Al Quoz</p><p>Workshop address: </p>", ["Workshop address"]),
                                     ("<p>Template: Workshop survey</p><p>Workshop name: Al Quoz</p>", ["Workshop address"])):
            result, forward = self.create(description)
            self.refused(result, 400, 'the Surveyor template "Workshop survey" requires')
            self.assertEqual((result.extra["error_code"], result.extra["missing"]), ("TEMPLATE_FIELDS_REQUIRED", missing))
            forward.assert_not_called()

    def test_the_template_named_in_the_description_decides(self):
        self.add()
        self.add(body={"name": "Re-inspection", "fields": [{"label": "Previous survey", "required": True}]})
        self.refused(self.create("<p>Template: Re-inspection</p>")[0], 400, '"Previous survey"')
        self.assertEqual(self.create("<p>Template: re-inspection</p><p>Previous survey: SRV-1</p>")[0], CREATED)   # not the default's fields
        self.refused(self.create("<p>Template: No such one</p>")[0], 400, '"Workshop survey" requires')     # unknown: the default applies

    def test_without_a_default_a_work_item_that_names_no_template_is_free(self):
        self.add(body={**WORKSHOP, "is_default": False})
        self.assertEqual(self.create("<p>Just a note</p>")[0], CREATED)
        self.refused(self.create("<p>Template: Workshop survey</p>")[0], 400)

    def test_other_projects_and_removed_templates_are_not_held_to_it(self):
        _, t = self.add()
        self.assertEqual(self.create("", who="admin", project=self.other)[0], CREATED)
        self.call("admin", "DELETE", f"/templates/{t['id']}", params={"id": str(t["id"])})
        self.assertEqual(self.create("")[0], CREATED)

    def test_a_draft_made_into_a_work_item_is_checked_against_the_draft_s_project(self):
        self.add()
        draft = uuid.uuid4()
        self.conn.execute(
            """INSERT INTO draft_issues (id, name, description_json, description_html, priority, sort_order, workspace_id, project_id,
                                         created_at, updated_at)
               VALUES (%s, 'Draft', '{}', '<p></p>', 'none', 65535, %s, %s, now(), now())""", (draft, self.ws["id"], self.project))
        result, forward = self.call("member", "POST", "/templates/check/draft", {"draft": str(draft)}, {"description_html": "<p>nothing</p>"})
        self.refused(result, 400, "requires")
        forward.assert_not_called()
        result, forward = self.call("member", "POST", "/templates/check/draft", {"draft": str(draft)}, {"description_html": PLANE_HTML})
        self.assertEqual(result, CREATED)
        forward.assert_called_once_with("plane.test", "POST", f"/api/workspaces/{self.ws['slug']}/draft-to-issue/{draft}/",
                                        {"description_html": PLANE_HTML}, {"Cookie": "session-id=abc123"})


class PublicApi(TemplateCase):
    def setUp(self):
        super().setUp()
        self.add()
        self.key = "plane_api_" + uuid.uuid4().hex
        self.conn.execute(
            """INSERT INTO api_tokens (id, token, label, user_type, user_id, workspace_id, description, is_active, created_at, updated_at)
               VALUES (%s, %s, 'test', 0, %s, %s, '', true, now(), now())""", (uuid.uuid4(), self.key, self.users["member"], self.ws["id"]))

    def test_a_key_of_a_member_of_the_project_is_held_to_the_template(self):
        for kind in ("work-items", "issues"):
            result, forward = self.call_api(self.key, {"name": "x"}, kind)
            self.refused(result, 400, "requires")
            forward.assert_not_called()
        result, forward = self.call_api(self.key, {"name": "x", "description_html": PLANE_HTML})
        self.assertEqual(result, CREATED)
        forward.assert_called_once_with("plane.test", "POST", f"/api/v1/workspaces/{self.ws['slug']}/projects/{self.project}/work-items/",
                                        {"name": "x", "description_html": PLANE_HTML}, {"X-Api-Key": self.key})

    def test_any_other_caller_is_answered_by_plane_and_told_nothing_about_templates(self):
        for key in ("not-a-key", None):
            result, forward = self.call_api(key, {"name": "x"})
            self.assertEqual(result, CREATED)                   # here Plane's answer; for a real call Plane refuses the key
            forward.assert_called_once()
        self.conn.execute("UPDATE api_tokens SET is_active = false WHERE token = %s", (self.key,))
        self.assertEqual(self.call_api(self.key, {"name": "x"})[0], CREATED)


class AssigneeRule(TemplateCase):
    """A template whose new work items must be assigned to the holder of a role of the org chart."""

    def setUp(self):
        super().setUp()
        self.user("surveyor")
        self.join("surveyor", MEMBER)
        self.project_member(self.project, "surveyor", MEMBER)
        doc = {"version": 1, "levels": [{"name": "Head"}, {"name": "Staff"}],
               "departments": [{"name": "Claims", "lead_role": "Head of Claims"}],
               "roles": [{"name": "Head of Claims", "department": "Claims", "level": "Head", "reports_to": None},
                         {"name": "Surveyor", "department": "Claims", "level": "Staff", "reports_to": "Head of Claims"}],
               "people": [{"full_name": "Hanna Head", "email": f"member.{self.tag}@example.invalid", "role": "Head of Claims"},
                          {"full_name": "Sam Survey", "email": f"surveyor.{self.tag}@example.invalid", "role": "Surveyor"}]}
        result, _ = self.call("root", "POST", "/structure/import", body={"structure": doc})
        self.assertNotIsInstance(result, ApiError, result)
        self.roles = {r["name"]: r["id"] for r in self.conn.execute(
            "SELECT id, name FROM custom_role WHERE workspace_id = %s", (self.ws["id"],)).fetchall()}
        self.hoc = self.roles["Head of Claims"]

    def rule(self, **more):
        return self.add(body={**WORKSHOP, "assignee_required": True, "assignee_role_ids": [str(self.hoc)], **more})

    def create(self, assignees=None, description=PLANE_HTML):
        body = {"name": "A survey", "description_html": description}
        if assignees is not None:
            body["assignee_ids"] = [str(self.users[a]) for a in assignees]
        return self.call("member", "POST", "/templates/check/create", {"project": str(self.project)}, body)

    def test_the_page_offers_the_roles_with_who_holds_them(self):
        listed, _ = self.call("admin", "GET", "/templates", {"project": str(self.project)})
        roles = {r["name"]: r for r in listed["options"]["roles"]}
        self.assertEqual(roles["Head of Claims"]["department"], "Claims")
        self.assertEqual(roles["Head of Claims"]["holders"], [{"user_id": self.users["member"], "name": "Hanna Head", "in_project": True}])
        status, t = self.rule()
        self.assertEqual(status, 201)
        self.assertEqual((t["assignee_required"], t["assignee_role_ids"]), (True, [self.hoc]))
        self.assertEqual(t["assignee_allowed"], [self.users["member"]])
        self.assertEqual([r["name"] for r in t["assignee_roles"]], ["Head of Claims"])
        listed, _ = self.call("member", "GET", "/templates", {"project": str(self.project)})
        self.assertEqual(listed["templates"][0]["assignee_allowed"], [self.users["member"]])

    def test_what_is_refused_says_why(self):
        self.refused(self.rule(assignee_role_ids=[str(uuid.uuid4())]), 400, "The role chosen for the assignee is no longer in the org chart")
        self.refused(self.rule(assignee_ids=[str(self.users["member"])]), 400, "Choose either the assignees or a role")
        self.refused(self.rule(assignee_required="yes"), 400, "assignee_required must be true or false")

    def test_a_new_work_item_must_be_assigned_to_the_holder(self):
        self.rule()
        result, forward = self.create()
        self.refused(result, 400, 'the Surveyor template "Workshop survey" says a new work item must be assigned to the Head of Claims (Hanna Head).')
        self.assertEqual(result.extra["assignee"]["roles"], ["Head of Claims"])
        forward.assert_not_called()
        result, forward = self.create(["surveyor"])
        self.refused(result, 400, "be assigned to the Head of Claims (Hanna Head) only, and surveyor Test does not hold that role.")
        forward.assert_not_called()
        self.refused(self.create(["member", "surveyor"])[0], 400, "does not hold that role")
        result, forward = self.create(["member"])
        self.assertEqual(result, CREATED)
        forward.assert_called_once()

    def test_fields_and_assignee_are_said_together(self):
        self.rule()
        result, _ = self.create(description="")
        self.refused(result, 400, 'requires "Workshop name" and "Workshop address".')
        self.assertIn("It must also be assigned to the Head of Claims (Hanna Head).", result.message)

    def test_the_project_s_default_assignee_counts_as_plane_assigns_it(self):
        self.rule()
        self.conn.execute("UPDATE projects SET default_assignee_id = %s WHERE id = %s", (self.users["member"], self.project))
        self.assertEqual(self.create()[0], CREATED)
        self.conn.execute("UPDATE projects SET default_assignee_id = %s WHERE id = %s", (self.users["surveyor"], self.project))
        self.refused(self.create()[0], 400, "surveyor Test does not hold that role")
        self.refused(self.create(["guest"])[0], 400, "surveyor Test does not hold")       # a guest cannot be assigned: Plane drops them

    def test_the_rule_follows_the_role(self):
        self.rule()
        self.conn.execute("UPDATE custom_person SET end_date = current_date WHERE user_id = %s", (self.users["member"],))
        self.refused(self.create()[0], 400, "the Head of Claims (nobody holds this role in the org chart today); fill the role on the org chart")
        self.conn.execute("UPDATE custom_person SET role_id = %s WHERE user_id = %s", (self.hoc, self.users["surveyor"]))
        self.assertEqual(self.create(["surveyor"])[0], CREATED)
        self.refused(self.create(["member"])[0], 400, "member Test does not hold that role")

    def test_a_holder_outside_the_project_is_named_as_such(self):
        self.rule()
        self.conn.execute("UPDATE custom_person SET user_id = %s WHERE user_id = %s", (self.users["outsider"], self.users["member"]))
        self.refused(self.create()[0], 400, "(Hanna Head, who is not a member of the Surveyor project)")

    def test_required_without_a_role_means_anybody(self):
        self.add(body={**WORKSHOP, "assignee_required": True})
        self.refused(self.create()[0], 400, "says a new work item must be assigned to somebody.")
        self.assertEqual(self.create(["surveyor"])[0], CREATED)

    def test_the_public_api_names_assignees_differently(self):
        self.assertEqual(templates.effective_assignees(self.conn, self.project, {"assignees": [str(self.users["member"])]}, api=True),
                         [self.users["member"]])
        self.assertEqual(templates.effective_assignees(self.conn, self.project, {"assignee_ids": [str(self.users["member"])]}, api=True), [])
        self.assertEqual(templates.effective_assignees(self.conn, self.project, {"assignee_ids": ["not-a-uuid", str(self.users["outsider"])]}), [])


class RoleMayNotCreate(TemplateCase):
    """The org chart's "Create tickets" set to No for a level or a role: its holders create no work item, in any project.
    member holds a role of that level; lead (a member of the workspace) a role above it; admin (a workspace admin) a role of
    that level too, and may all the same."""

    STAFF_NO = 'Work item not created: your role, Surveyor (Staff), may not create work items. On the org chart, "Create tickets" is set to No for its level, Staff'

    def setUp(self):
        super().setUp()
        self.user("lead")
        self.join("lead", MEMBER)
        self.project_member(self.project, "lead", MEMBER)
        doc = {"version": 1, "levels": [{"name": "Head"}, {"name": "Staff", "permissions": {"can_create_tickets": False}}],
               "departments": [{"name": "Claims", "lead_role": "Head of Claims"}],
               "roles": [{"name": "Head of Claims", "department": "Claims", "level": "Head", "reports_to": None},
                         {"name": "Surveyor", "department": "Claims", "level": "Staff", "reports_to": "Head of Claims"},
                         {"name": "Clerk", "department": "Claims", "level": "Staff", "reports_to": "Head of Claims"}],
               "people": [{"full_name": "Lee Lead", "email": f"lead.{self.tag}@example.invalid", "role": "Head of Claims"},
                          {"full_name": "Sam Survey", "email": f"member.{self.tag}@example.invalid", "role": "Surveyor"},
                          {"full_name": "Ada Admin", "email": f"admin.{self.tag}@example.invalid", "role": "Clerk"}]}
        result, _ = self.call("root", "POST", "/structure/import", body={"structure": doc})
        self.assertNotIsInstance(result, ApiError, result)
        self.surveyor = self.conn.execute("SELECT id FROM custom_role WHERE workspace_id = %s AND name = 'Surveyor'", (self.ws["id"],)).fetchone()["id"]

    def create(self, who, project=None):
        return self.call(who, "POST", "/templates/check/create", {"project": str(project or self.project)}, {"name": "x", "description_html": PLANE_HTML})

    def test_a_role_of_that_level_is_refused_in_every_project_and_plane_never_sees_it(self):
        for project in (self.project, self.other):
            result, forward = self.create("member", project)
            self.refused(result, 403, self.STAFF_NO)
            self.assertEqual(result.extra, {"error_code": "ROLE_MAY_NOT_CREATE"})
            forward.assert_not_called()

    def test_a_role_above_it_a_workspace_admin_and_a_login_outside_the_chart_may(self):
        for who in ("lead", "admin", "guest"):
            self.assertEqual(self.create(who)[0], CREATED, who)

    def test_it_is_checked_before_the_template_s_fields(self):
        self.add()
        result, _ = self.call("member", "POST", "/templates/check/create", {"project": str(self.project)}, {"name": "x"})
        self.refused(result, 403, "may not create work items")

    def test_the_role_s_own_setting_wins_over_its_level(self):
        self.conn.execute("UPDATE custom_role SET can_create_tickets = true WHERE id = %s", (self.surveyor,))
        self.assertEqual(self.create("member")[0], CREATED)
        self.conn.execute("UPDATE custom_level SET can_create_tickets = NULL WHERE workspace_id = %s", (self.ws["id"],))
        self.conn.execute("UPDATE custom_role SET can_create_tickets = false WHERE id = %s", (self.surveyor,))
        self.refused(self.create("member")[0], 403, '"Create tickets" is set to No for the role (Structure → Permissions)')
        self.assertEqual(self.create("lead")[0], CREATED)

    def test_the_page_script_is_told_whether_and_why(self):
        told, _ = self.call("member", "GET", "/can-create")
        self.assertEqual(told["work_items"]["can_create"], False)
        self.assertTrue(told["work_items"]["reason"].startswith('Your role, Surveyor (Staff), may not create work items. On the org chart, "Create tickets"'), told)
        self.assertEqual(told["projects"], {"can_create": True, "reason": None})          # the other permission is its own
        for who in ("lead", "admin", "guest"):
            told, _ = self.call(who, "GET", "/can-create")
            self.assertEqual(told["work_items"], {"can_create": True, "reason": None}, who)

    def test_a_draft_made_into_a_work_item_and_an_api_key_are_refused_too(self):
        draft = uuid.uuid4()
        self.conn.execute(
            """INSERT INTO draft_issues (id, name, description_json, description_html, priority, sort_order, workspace_id, project_id,
                                         created_at, updated_at)
               VALUES (%s, 'Draft', '{}', '<p></p>', 'none', 65535, %s, %s, now(), now())""", (draft, self.ws["id"], self.project))
        result, forward = self.call("member", "POST", "/templates/check/draft", {"draft": str(draft)}, {"description_html": PLANE_HTML})
        self.refused(result, 403, self.STAFF_NO)
        forward.assert_not_called()
        self.assertEqual(self.call("lead", "POST", "/templates/check/draft", {"draft": str(draft)}, {"description_html": PLANE_HTML})[0], CREATED)
        for who, outcome in (("member", 403), ("lead", CREATED), ("admin", CREATED)):
            key = "plane_api_" + uuid.uuid4().hex
            self.conn.execute(
                """INSERT INTO api_tokens (id, token, label, user_type, user_id, workspace_id, description, is_active, created_at, updated_at)
                   VALUES (%s, %s, 'test', 0, %s, %s, '', true, now(), now())""", (uuid.uuid4(), key, self.users[who], self.ws["id"]))
            result, forward = self.call_api(key, {"name": "x", "description_html": PLANE_HTML})
            if outcome == 403:
                self.refused(result, 403, self.STAFF_NO)
                forward.assert_not_called()
            else:
                self.assertEqual(result, CREATED, who)


if __name__ == "__main__":
    unittest.main()
