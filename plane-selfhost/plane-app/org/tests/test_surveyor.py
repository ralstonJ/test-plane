"""Tests for surveyor.py: a work item of the Surveyor project (identifier SRV) has no priority. Creating one
with a priority (templates.py's three checks) and changing its priority (the web app's PATCH / PUT and the
public API's PATCH) are refused; everything else is handed on to Plane as it came. Runs against the real
database in the throw-away workspace of test_templates.TemplateCase, with plane.forward replaced."""

import uuid
from unittest import mock

import core
import surveyor
from core import ApiError, Ctx
from test_members import MEMBER
from test_templates import CREATED, TemplateCase

CHANGED = (200, {"id": "changed"})


class SurveyorCase(TemplateCase):
    """TemplateCase's workspace with a Surveyor project of its own (identifier SRV): admin is its admin,
    member a member. self.project stays a project with another identifier."""

    def setUp(self):
        super().setUp()
        self.srv = self.add_project("Surveys", "SRV")              # TemplateCase has a "Surveyor" already
        self.project_member(self.srv, "admin", 20)
        self.project_member(self.srv, "member", MEMBER)
        self.item = uuid.uuid4()

    def create(self, project, body, who="member"):
        return self.call(who, "POST", "/templates/check/create", {"project": str(project)}, body)

    def change(self, project, body, method="PATCH", who="member"):
        return self.call(who, method, "/surveyor/check/update", {"project": str(project), "item": str(self.item)}, body,
                         plane_says=CHANGED)

    def no_priority(self, result):
        self.refused(result, 400, "work items of the Surveys project (SRV) have no priority")
        self.assertEqual(result.extra["error_code"], "SURVEYOR_NO_PRIORITY")


class Creating(SurveyorCase):
    def test_a_new_srv_work_item_with_a_priority_is_refused_and_plane_never_sees_it(self):
        for value in ("urgent", "high", "medium", "low"):
            result, forward = self.create(self.srv, {"name": "Survey at X", "priority": value})
            self.no_priority(result)
            self.assertIn("Work item not created", result.message)
            self.assertIn(value.capitalize(), result.message)
            forward.assert_not_called()

    def test_none_or_no_priority_goes_on_to_plane_as_it_came(self):
        for body in ({"name": "Survey at X", "priority": "none"}, {"name": "Survey at X"}, {"name": "Survey at X", "priority": None}):
            result, forward = self.create(self.srv, body)
            self.assertEqual(result, CREATED, body)
            forward.assert_called_once_with("plane.test", "POST", f"/api/workspaces/{self.ws['slug']}/projects/{self.srv}/issues/",
                                            body, {"Cookie": "session-id=abc123"})

    def test_other_projects_keep_their_priorities(self):
        result, forward = self.create(self.project, {"name": "Other", "priority": "urgent"})
        self.assertEqual(result, CREATED)
        forward.assert_called_once()

    def test_a_draft_of_the_srv_project_made_into_a_work_item_is_checked_too(self):
        draft = uuid.uuid4()
        self.conn.execute(
            """INSERT INTO draft_issues (id, name, description_json, description_html, priority, sort_order, workspace_id, project_id,
                                         created_at, updated_at)
               VALUES (%s, 'Draft', '{}', '<p></p>', 'high', 65535, %s, %s, now(), now())""", (draft, self.ws["id"], self.srv))
        result, forward = self.call("member", "POST", "/templates/check/draft", {"draft": str(draft)}, {"name": "Draft", "priority": "high"})
        self.no_priority(result)
        forward.assert_not_called()
        result, forward = self.call("member", "POST", "/templates/check/draft", {"draft": str(draft)}, {"name": "Draft", "priority": "none"})
        self.assertEqual(result, CREATED)

    def test_the_public_api_is_held_to_it_for_a_key_of_a_project_member(self):
        key = "plane_api_" + uuid.uuid4().hex
        self.conn.execute(
            """INSERT INTO api_tokens (id, token, label, user_type, user_id, workspace_id, description, is_active, created_at, updated_at)
               VALUES (%s, %s, 'test', 0, %s, %s, '', true, now(), now())""", (uuid.uuid4(), key, self.users["member"], self.ws["id"]))
        for m, regex, handler, flags in core.ROUTES:
            if m == "POST" and regex.match("/org/api/templates/check/api"):
                break
        ctx = Ctx(self.conn, None, None, None, {"workspace": self.ws["slug"], "project": str(self.srv), "kind": "work-items"},
                  {"name": "x", "priority": "low"}, {}, headers={"X-Api-Key": key}, host="plane.test")
        with mock.patch.object(surveyor.plane, "forward", return_value=CREATED) as forward:
            with self.assertRaises(ApiError) as caught:
                handler(ctx)
        self.no_priority(caught.exception)
        forward.assert_not_called()


class Changing(SurveyorCase):
    def test_giving_an_srv_work_item_a_priority_is_refused_and_plane_never_sees_it(self):
        for method in ("PATCH", "PUT"):
            result, forward = self.change(self.srv, {"priority": "high", "sort_order": 65535}, method)
            self.no_priority(result)
            self.assertIn("Priority not changed", result.message)
            forward.assert_not_called()

    def test_any_other_change_and_priority_none_go_on_to_plane_as_they_came(self):
        for method, body in (("PATCH", {"name": "Survey at Y"}), ("PATCH", {"priority": "none"}), ("PUT", {"name": "Z", "priority": "none"})):
            result, forward = self.change(self.srv, body, method)
            self.assertEqual(result, CHANGED, body)
            forward.assert_called_once_with("plane.test", method,
                                            f"/api/workspaces/{self.ws['slug']}/projects/{self.srv}/issues/{self.item}/",
                                            body, {"Cookie": "session-id=abc123"})

    def test_other_projects_keep_their_priorities(self):
        result, forward = self.change(self.project, {"priority": "urgent"})
        self.assertEqual(result, CHANGED)
        forward.assert_called_once()

    def call_api(self, key, project, body, kind="work-items"):
        for m, regex, handler, flags in core.ROUTES:
            if m == "PATCH" and regex.match("/org/api/surveyor/check/api"):
                break
        self.assertIs(flags["auth"], False)                 # an API client has a key, not a session
        ctx = Ctx(self.conn, None, None, None,
                  {"workspace": self.ws["slug"], "project": str(project), "kind": kind, "item": str(self.item)}, body, {},
                  headers={"X-Api-Key": key} if key else {}, host="plane.test")
        with mock.patch.object(surveyor.plane, "forward", return_value=CHANGED) as forward:
            try:
                return handler(ctx), forward
            except ApiError as exc:
                return exc, forward

    def test_the_public_api_refuses_it_for_a_key_of_a_project_member_only(self):
        key = "plane_api_" + uuid.uuid4().hex
        self.conn.execute(
            """INSERT INTO api_tokens (id, token, label, user_type, user_id, workspace_id, description, is_active, created_at, updated_at)
               VALUES (%s, %s, 'test', 0, %s, %s, '', true, now(), now())""", (uuid.uuid4(), key, self.users["member"], self.ws["id"]))
        for kind in ("work-items", "issues"):
            result, forward = self.call_api(key, self.srv, {"priority": "medium"}, kind)
            self.no_priority(result)
            forward.assert_not_called()
        result, forward = self.call_api(key, self.srv, {"name": "x"})
        self.assertEqual(result, CHANGED)
        forward.assert_called_once_with("plane.test", "PATCH",
                                        f"/api/v1/workspaces/{self.ws['slug']}/projects/{self.srv}/work-items/{self.item}/",
                                        {"name": "x"}, {"X-Api-Key": key})
        for other in ("not-a-key", None):                   # Plane answers these; they are told nothing here
            self.assertEqual(self.call_api(other, self.srv, {"priority": "medium"})[0], CHANGED)
        self.assertEqual(self.call_api(key, self.project, {"priority": "medium"})[0], CHANGED)


class Templates(SurveyorCase):
    def test_a_template_of_the_srv_project_cannot_set_a_priority(self):
        body = {"name": "Workshop survey", "fields": [{"label": "Workshop name", "required": True}]}
        self.refused(self.add(body={**body, "priority": "high"}, project=self.srv), 400, "have no priority")
        for n, value in enumerate((None, "none")):
            result = self.add(body={**body, "name": f"Survey {n}", "priority": value}, project=self.srv)
            self.assertNotIsInstance(result, ApiError, getattr(result, "message", None))
            self.assertEqual(result[0], 201, value)
        self.assertEqual(self.add(body={**body, "priority": "high"})[0], 201)          # another project
        listed, _ = self.call("member", "GET", "/templates", {"project": str(self.srv)})
        self.assertTrue(listed["no_priority"])
        self.assertFalse(self.call("member", "GET", "/templates", {"project": str(self.project)})[0]["no_priority"])
