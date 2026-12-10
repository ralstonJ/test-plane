"""The org chart endpoints against the real database, without touching its data: every test
builds a throw-away workspace with its own users inside one transaction and rolls it back.

Handlers are called the way server.py calls them (same Ctx, same route table), so this covers the
SQL, the permission checks and the JSON shape of each endpoint. Run inside the org-api container:

    docker compose -f plane-app/docker-compose.yaml --env-file plane-app/plane.env exec -T org-api \
        sh -c 'cd /app && python -m unittest discover -s tests -v'

To also load structure files that live outside the container (mock/structure.json and the corporate
example), pass them in ORG_TEST_STRUCTURES as a JSON list of documents:

    docker compose ... exec -T -e ORG_TEST_STRUCTURES="$(python3 -I -c 'import json,sys; \
        print(json.dumps([json.load(open(f)) for f in sys.argv[1:]]))' plane-app/mock/structure*.json)" org-api \
        sh -c 'cd /app && python -m unittest discover -s tests -v'
"""

import json
import os
import unittest
import uuid
from datetime import timedelta
from unittest import mock
from urllib.parse import urlsplit

import psycopg

import core
import members  # noqa: F401  (registers the routes)
import orgchart  # noqa: F401  (registers the routes)
import settings  # noqa: F401  (registers the routes)
import tasks  # noqa: F401  (registers its on_person_left hook: a leaver's open tasks go back to the queue)
from core import ApiError, Ctx, dumps

HR = {"can_edit_chart": True, "visibility_scope": "all"}
NORTHWIND = {
    "levels": ["Managing director", "Head", "Team lead", "Officer"],
    "departments": [
        {"name": "Executive office", "lead_role": "Managing Director"}, {"name": "Claims", "lead_role": "Head of Claims"},
        {"name": "Claim handling", "lead_role": "Claims Team Lead"}, {"name": "Surveying", "lead_role": "Chief Surveyor"},
        {"name": "People", "lead_role": "HR Manager"},
    ],
    "roles": [
        {"name": "Managing Director", "department": "Executive office", "level": "Managing director", "reports_to": None},
        {"name": "Head of Claims", "department": "Claims", "level": "Head", "reports_to": "Managing Director"},
        {"name": "HR Manager", "department": "People", "level": "Head", "reports_to": "Managing Director", "permissions": HR},
        {"name": "Claims Team Lead", "department": "Claim handling", "level": "Team lead", "reports_to": "Head of Claims"},
        {"name": "Chief Surveyor", "department": "Surveying", "level": "Team lead", "reports_to": "Head of Claims"},
        {"name": "Claim Handler", "department": "Claim handling", "level": "Officer", "reports_to": "Claims Team Lead"},
        {"name": "Motor Surveyor", "department": "Surveying", "level": "Officer", "reports_to": "Chief Surveyor"},
    ],
    "people": [("Maya", "Managing Director"), ("Carol", "Claims Team Lead"), ("Bob", "Claim Handler"), ("Grace", "Claim Handler"),
               ("Alice", "Chief Surveyor"), ("Elena", "Motor Surveyor"), ("Priya", "HR Manager")],
}

USER_DEFAULTS = dict(
    password="!", avatar="", last_location="", created_location="", is_superuser=False, is_managed=False,
    is_password_expired=False, is_active=True, is_staff=False, is_email_verified=True, is_password_autoset=False,
    token="", user_timezone="UTC", last_login_ip="", last_logout_ip="", last_login_medium="email", last_login_uagent="",
    is_bot=False, is_email_valid=True, is_password_reset_required=False)

try:
    with core.connect() as _c:
        _c.execute("SELECT 1 FROM custom_role LIMIT 1")
    DB_READY = True
except psycopg.Error:
    DB_READY = False


@unittest.skipUnless(DB_READY, "no database with the role-map tables reachable")
class OrgChartApi(unittest.TestCase):
    def setUp(self):
        self.conn = core.connect()
        self.tag = uuid.uuid4().hex[:10]
        self.users = {}
        self.admin = self.user("Admin")
        self.ws = self.workspace("one", self.admin)
        for name, _ in NORTHWIND["people"]:
            self.join(self.ws, self.user(name))
        self.join(self.ws, self.user("Parked"))
        doc = {**NORTHWIND, "people": [{"full_name": n, "email": self.email(n), "role": r} for n, r in NORTHWIND["people"]]}
        self.created = self.ok("Admin", "POST", "/structure/import", {"structure": doc})["created"]
        self.doc = doc

    def tearDown(self):
        self.conn.rollback()
        self.conn.close()

    # ---- fixtures ------------------------------------------------------------------------
    def email(self, name):
        return f"{name.lower()}.{self.tag}@example.invalid"

    def user(self, name):
        uid = uuid.uuid4()
        row = {**USER_DEFAULTS, "id": uid, "username": f"{name.lower()}-{self.tag}", "email": self.email(name),
               "first_name": name, "last_name": "Test", "display_name": name}
        cols = list(row)
        self.conn.execute(
            f"INSERT INTO users ({', '.join(cols)}, date_joined, created_at, updated_at) "
            f"VALUES ({', '.join(['%s'] * len(cols))}, now(), now(), now())", list(row.values()))
        self.users[name] = {"id": str(uid), "display_name": name, "first_name": name, "last_name": "Test", "email": row["email"]}
        return name

    def workspace(self, label, owner):
        wid = uuid.uuid4()
        self.conn.execute(
            """INSERT INTO workspaces (id, name, slug, owner_id, timezone, background_color, created_at, updated_at)
               VALUES (%s, %s, %s, %s, 'UTC', '#000000', now(), now())""",
            (wid, f"Test {label} {self.tag}", f"test-{label}-{self.tag}", self.users[owner]["id"]))
        ws = core.workspace_by_slug(self.conn, f"test-{label}-{self.tag}")
        self.join(ws, owner, role=20)
        return ws

    def invite(self, ws, email, role=15, days_ago=0):
        """An open invitation to the workspace, as Plane's members page leaves it (lower-cased)."""
        self.conn.execute(
            """INSERT INTO workspace_member_invites (id, email, accepted, token, role, workspace_id, created_at, updated_at)
               VALUES (%s, lower(%s), false, %s, %s, %s, now() - make_interval(days => %s), now())""",
            (uuid.uuid4(), email, uuid.uuid4().hex, role, ws["id"], days_ago))
        return email

    def join(self, ws, name, role=15):
        self.conn.execute(
            """INSERT INTO workspace_members (id, role, member_id, workspace_id, view_props, default_props, issue_props, is_active,
                                              explored_features, getting_started_checklist, tips, created_at, updated_at)
               VALUES (%s, %s, %s, %s, '{}', '{}', '{}', true, '{}', '{}', '{}', now(), now())""",
            (uuid.uuid4(), role, self.users[name]["id"], ws["id"]))

    # ---- calling an endpoint the way server.py does ---------------------------------------
    def call(self, who, method, path, body=None, ws=None, today=None):
        url = urlsplit(path)
        full = "/org/api" + url.path
        query = dict(p.split("=", 1) for p in url.query.split("&") if p)
        for m, regex, handler, flags in core.ROUTES:
            match = regex.match(full)
            if m == method and match:
                break
        else:
            self.fail(f"no route for {method} {path}")
        ws = ws or self.ws
        user = self.users[who]
        member = core.membership(self.conn, ws["id"], user["id"])
        self.assertIsNotNone(member, f"{who} is not a member of the test workspace")
        ctx = Ctx(self.conn, user, ws, member["role"], query, body or {}, match.groupdict())
        if today:
            ctx._today = today
        try:
            with self.conn.transaction():
                result = handler(ctx)
        except ApiError as exc:
            return exc.code, {"error": exc.message, **exc.extra}
        code, payload = result if isinstance(result, tuple) else (200, result)
        return code, json.loads(dumps(payload))

    def ok(self, who, method, path, body=None, **kw):
        code, payload = self.call(who, method, path, body, **kw)
        self.assertEqual(code, 200, payload)
        return payload

    def refused(self, code, who, method, path, body=None, **kw):
        got, payload = self.call(who, method, path, body, **kw)
        self.assertEqual(got, code, payload)
        return payload["error"]

    def structure(self, who="Priya", **kw):
        return self.ok(who, "GET", "/structure", **kw)

    def ids(self, kind, s=None):
        """{name: id} of the levels, departments or roles; people by full name."""
        s = s or self.structure()
        return {row["full_name" if kind == "people" else "name"]: row["id"] for row in s[kind]}

    def uid(self, name):
        return self.users[name]["id"]

    # ---- import and reads ----------------------------------------------------------------
    def test_import_is_idempotent(self):
        self.assertEqual(self.created, {"levels": 4, "departments": 5, "roles": 7, "people": 7})
        again = self.ok("Admin", "POST", "/structure/import", {"structure": self.doc})
        self.assertEqual(again["created"], {"levels": 0, "departments": 0, "roles": 0, "people": 0})
        s = self.structure()
        self.assertEqual([l["name"] for l in sorted(s["levels"], key=lambda l: l["rank"])], NORTHWIND["levels"])
        self.assertEqual(len(s["roles"]), 7)
        self.assertEqual(len(s["people"]), 7)

    def test_chart_keeps_the_legacy_shape_and_derives_managers(self):
        chart = self.ok("Bob", "GET", "/chart")
        by_user = {p["user_id"]: p for p in chart["people"]}
        self.assertEqual(set(by_user), {self.uid(n) for n, _ in NORTHWIND["people"]})
        bob, carol, maya = by_user[self.uid("Bob")], by_user[self.uid("Carol")], by_user[self.uid("Maya")]
        self.assertEqual(bob["manager_user_id"], self.uid("Carol"))
        self.assertEqual(bob["role"], "individual_contributor")
        self.assertEqual(bob["title"], "Claim Handler")
        self.assertEqual(bob["department_path"], ["Executive office", "Claims", "Claim handling"])
        self.assertEqual(bob["full_name"], "Bob")   # the name in the role map, not the login's display name
        # Head of Claims is vacant: its reports report to the role above
        self.assertEqual(carol["manager_user_id"], self.uid("Maya"))
        self.assertEqual(carol["role"], "manager")
        self.assertIsNone(maya["manager_user_id"])
        self.assertEqual(maya["role"], "executive")
        self.assertFalse(chart["can_edit"])
        self.assertIn(self.uid("Parked"), {m["user_id"] for m in chart["members"]})

    def test_me(self):
        bob = self.ok("Bob", "GET", "/me")
        self.assertEqual(bob["person"]["role_name"], "Claim Handler")
        self.assertEqual(bob["manager"]["full_name"], "Carol")
        self.assertFalse(bob["can_edit_chart"])
        self.assertFalse(bob["parked"])
        self.assertEqual(bob["permissions"]["visibility_scope"], "self")
        carol = self.ok("Carol", "GET", "/me")
        self.assertEqual(carol["reports"], 2)
        self.assertTrue(carol["permissions"]["can_assign"])
        self.assertEqual(len(carol["leads_department_ids"]), 1)
        priya = self.ok("Priya", "GET", "/me")
        self.assertTrue(priya["can_edit_chart"])
        self.assertIsNone(priya["visible_department_ids"])
        parked = self.ok("Parked", "GET", "/me")
        self.assertTrue(parked["parked"])
        self.assertIsNone(parked["person"])
        self.assertTrue(self.ok("Admin", "GET", "/me")["can_edit_chart"])

    def test_structure_shows_hr_what_members_do_not_see(self):
        member, hr = self.structure("Bob"), self.structure("Priya")
        self.assertNotIn("members", member)
        self.assertNotIn("parked_logins", member)
        self.assertEqual({m["name"] for m in hr["parked_logins"]}, {"Admin", "Parked"})
        vacant = {r["name"] for r in hr["roles"] if r["vacant"]}
        self.assertEqual(vacant, {"Head of Claims"})
        claims = next(d for d in hr["departments"] if d["name"] == "Claim handling")
        self.assertEqual(claims["path"], ["Executive office", "Claims", "Claim handling"])
        self.assertEqual(claims["member_count"], 3)
        hr_role = next(r for r in hr["roles"] if r["name"] == "HR Manager")
        self.assertTrue(hr_role["permissions"]["can_edit_chart"])
        self.assertEqual(hr_role["permission_sources"]["can_edit_chart"], "role")

    def test_only_editors_change_the_chart(self):
        for who in ("Bob", "Carol", "Parked"):
            self.refused(403, who, "POST", "/levels", {"name": "Intern"})
            self.refused(403, who, "GET", "/audit")
        self.ok("Priya", "POST", "/levels", {"name": "Intern"})
        entries = self.ok("Priya", "GET", "/audit?area=chart")["entries"]
        self.assertEqual(entries[0]["action"], "level_added")
        self.assertEqual(entries[0]["actor_name"], "Priya")

    # ---- levels --------------------------------------------------------------------------
    def test_levels(self):
        levels = self.ids("levels")
        self.refused(409, "Priya", "POST", "/levels", {"name": "head"})
        self.refused(400, "Priya", "DELETE", f"/levels/{levels['Officer']}")
        # a ladder order that puts a role above the role it reports to is refused
        order = [levels[n] for n in ("Managing director", "Team lead", "Head", "Officer")]
        self.refused(400, "Priya", "POST", "/levels/reorder", {"order": order})
        new = self.ok("Priya", "POST", "/levels", {"name": "Deputy head", "position": 3})["level"]
        self.assertEqual(new["rank"], 3)
        names = [l["name"] for l in sorted(self.structure()["levels"], key=lambda l: l["rank"])]
        self.assertEqual(names, ["Managing director", "Head", "Deputy head", "Team lead", "Officer"])
        self.ok("Priya", "PATCH", f"/levels/{new['id']}", {"name": "Deputy", "can_assign": True, "assign_scope": "any"})
        self.ok("Priya", "DELETE", f"/levels/{new['id']}")
        pasted = self.ok("Priya", "POST", "/levels/paste", {"line": "Managing director > Head > Team lead > Officer > Trainee"})
        self.assertEqual(pasted["created"], ["Trainee"])
        self.assertEqual(pasted["levels"][-1], "Trainee")

    # ---- roles ---------------------------------------------------------------------------
    def test_roles(self):
        s = self.structure()
        levels, depts, roles = self.ids("levels", s), self.ids("departments", s), self.ids("roles", s)
        base = {"name": "Senior Handler", "department_id": depts["Claim handling"], "level_id": levels["Team lead"]}
        # a role may only report to a role on a higher level
        self.refused(400, "Priya", "POST", "/roles", {**base, "reports_to_role_id": roles["Claim Handler"]})
        self.refused(400, "Priya", "POST", "/roles", {**base, "reports_to_role_id": roles["Claims Team Lead"]})
        role = self.ok("Priya", "POST", "/roles", {**base, "reports_to_role_id": roles["Head of Claims"]})["role"]
        self.refused(409, "Priya", "POST", "/roles", {**base, "reports_to_role_id": roles["Head of Claims"]})
        # skipping a level is allowed: an Officer role straight under a Head
        self.ok("Priya", "PATCH", f"/roles/{roles['Motor Surveyor']}", {"reports_to_role_id": roles["Head of Claims"]})
        # a held role, or one that others report to, cannot be retired
        self.refused(400, "Priya", "DELETE", f"/roles/{roles['Claim Handler']}")
        self.refused(400, "Priya", "DELETE", f"/roles/{roles['Head of Claims']}")
        self.ok("Priya", "DELETE", f"/roles/{role['id']}")
        self.assertNotIn("Senior Handler", self.ids("roles"))

    def test_acting_holder_fills_a_vacant_role(self):
        s = self.structure()
        roles, people = self.ids("roles", s), self.ids("people", s)
        self.ok("Priya", "PATCH", f"/roles/{roles['Head of Claims']}", {"acting_person_id": people["Alice"]})
        chart = {p["user_id"]: p for p in self.ok("Bob", "GET", "/chart")["people"]}
        self.assertEqual(chart[self.uid("Carol")]["manager_user_id"], self.uid("Alice"))
        self.assertEqual(chart[self.uid("Alice")]["manager_user_id"], self.uid("Maya"))

    # ---- people --------------------------------------------------------------------------
    def test_add_person_with_review_step(self):
        s = self.structure()
        roles = self.ids("roles", s)
        body = {"full_name": "Hana New", "email": "hana@example.invalid", "role_id": roles["Motor Surveyor"]}
        self.invite(self.ws, "hana@example.invalid")
        preview = self.ok("Priya", "POST", "/people?dry_run=1", body)["preview"]
        self.assertEqual(preview["role"]["name"], "Motor Surveyor")
        self.assertEqual(preview["department"]["path"], ["Executive office", "Claims", "Surveying"])
        self.assertEqual(preview["manager"]["name"], "Alice")
        self.assertNotIn("Hana New", self.ids("people"))            # the review step saved nothing
        made = self.ok("Priya", "POST", "/people", body)["person"]
        self.assertIsNone(made["user_id"])
        self.refused(409, "Priya", "PATCH", f"/people/{made['id']}", {"user_id": self.uid("Bob")})
        self.ok("Priya", "PATCH", f"/people/{made['id']}", {"user_id": self.uid("Parked")})
        self.assertFalse(self.ok("Parked", "GET", "/me")["parked"])
        detail = self.ok("Priya", "GET", f"/people/{made['id']}")
        self.assertEqual(detail["manager"]["full_name"], "Alice")
        self.assertEqual([h["kind"] for h in detail["history"]], ["join"])
        self.assertNotIn("history", self.ok("Bob", "GET", f"/people/{made['id']}"))

    # ---- invite first: only an invited or member email joins the chart -------------------
    def test_a_person_is_added_only_after_an_invitation(self):
        role = self.ids("roles")["Claim Handler"]
        add = lambda email, **more: self.call("Priya", "POST", "/people", {"full_name": "Someone New", "email": email, "role_id": role, **more})
        status, data = add("stranger@example.invalid")
        self.assertEqual(status, 400)
        self.assertIn("Invite stranger@example.invalid to the workspace first", data["error"])
        status, data = add(None)
        self.assertEqual(status, 400)
        self.assertIn("Choose the person's email", data["error"])
        self.invite(self.ws, "late@example.invalid", days_ago=8)                  # expired: 7 days
        status, data = add("late@example.invalid")
        self.assertEqual(status, 400)
        self.assertIn("The invitation to late@example.invalid expired on", data["error"])
        self.invite(self.ws, "Fresh@example.invalid")
        self.assertEqual(self.call("Priya", "POST", "/people?dry_run=1", {"full_name": "Someone New", "email": "FRESH@example.invalid", "role_id": role})[0], 200)
        made = self.ok("Priya", "POST", "/people", {"full_name": "Someone New", "email": "FRESH@example.invalid", "role_id": role})["person"]
        self.assertEqual(made["email"], "FRESH@example.invalid")                    # as given; matched without case
        status, data = add("fresh@example.invalid")
        self.assertEqual(status, 409)                                               # one record per address, among people who are here
        self.assertIn("Someone New already carries fresh@example.invalid", data["error"])
        # a member's address (an accepted invitation) is the other way in; a login without an email is filled in
        self.assertEqual(self.ok("Priya", "POST", "/people", {"full_name": "Parked", "role_id": role, "user_id": self.uid("Parked")})["person"]["email"],
                         self.email("Parked"))
        # the email of an existing person changes only to an invited or member address
        bob = self.ids("people")["Bob"]
        self.refused(400, "Priya", "PATCH", f"/people/{bob}", {"email": "stranger@example.invalid"})
        self.refused(400, "Priya", "PATCH", f"/people/{bob}", {"email": None})
        self.ok("Priya", "PATCH", f"/people/{bob}", {"email": self.email("Bob").upper()})       # the same address is not re-checked
        self.refused(409, "Priya", "PATCH", f"/people/{bob}", {"email": "fresh@example.invalid"})
        # the import follows the same rule
        doc = {**self.doc, "people": [{"full_name": "Imported Stranger", "email": "nobody@example.invalid", "role": "Claim Handler"}]}
        self.refused(400, "Admin", "POST", "/structure/import", {"structure": doc})
        self.invite(self.ws, "nobody@example.invalid")
        self.assertEqual(self.ok("Admin", "POST", "/structure/import", {"structure": doc})["created"]["people"], 1)

    def test_editors_see_who_is_waiting_to_be_added(self):
        self.invite(self.ws, "waiting@example.invalid")
        self.invite(self.ws, "old@example.invalid", days_ago=9)                   # expired
        self.invite(self.ws, self.email("Parked"))                                # a member already: not listed twice
        s = self.structure()
        self.assertEqual([i["email"] for i in s["invited"]], ["waiting@example.invalid"])
        self.assertEqual(s["invitation_days"], 7)
        self.assertIn("Parked", {m["name"] for m in s["parked_logins"]})
        self.person("Waiting Person", "waiting@example.invalid")
        self.assertEqual(self.structure()["invited"], [])                           # on the chart now
        self.assertNotIn("invited", self.structure("Bob"))                          # editors only

    # ---- a login is linked to the person who carries its email ---------------------------
    def person(self, name, email, role="Claim Handler", **more):
        body = {"full_name": name, "email": email, "role_id": self.ids("roles")[role], **more}
        return self.ok("Priya", "POST", "/people", body)["person"]

    def carrying(self, name, email, **more):
        """A record with an address nobody was invited by (data from before the invite-first rule)."""
        placeholder = self.invite(self.ws, f"{uuid.uuid4().hex[:8]}@example.invalid")
        made = self.person(name, placeholder, **more)
        self.conn.execute("UPDATE custom_person SET email = %s WHERE id = %s", (email, made["id"]))
        return made

    def person_now(self, person_id):
        return next(p for p in self.structure()["people"] if p["id"] == person_id)

    def links_recorded(self, person_id):
        return self.conn.execute(
            "SELECT actor_name, summary FROM custom_audit WHERE workspace_id = %s AND action = 'login_linked' AND entity_id = %s",
            (self.ws["id"], person_id)).fetchall()

    def test_a_login_that_joins_with_a_person_s_email_is_linked(self):
        self.user("Nina")                                           # has signed up, is not in the workspace yet
        self.invite(self.ws, self.email("Nina"))
        nina = self.person("Nina New", "  " + self.email("Nina").upper() + " ")
        self.assertIsNone(self.person_now(nina["id"])["user_id"])
        self.assertEqual(self.links_recorded(nina["id"]), [])
        self.join(self.ws, "Nina")                                  # accepts the invitation
        me = self.ok("Nina", "GET", "/me")                          # her first page already knows her
        self.assertFalse(me["parked"])
        self.assertEqual(me["person"]["id"], nina["id"])
        self.assertEqual(self.person_now(nina["id"])["user_id"], self.uid("Nina"))
        self.assertNotIn("Nina", {m["name"] for m in self.structure()["parked_logins"]})
        recorded = self.links_recorded(nina["id"])                  # once, however often the chart is read
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0]["actor_name"], "System")
        self.assertIn(self.email("Nina"), recorded[0]["summary"])

    def test_a_person_added_for_a_login_that_is_already_here_is_linked_too(self):
        made = self.person("Parked Person", self.email("Parked"))
        self.assertIsNone(made["user_id"])
        self.assertEqual(self.person_now(made["id"])["user_id"], self.uid("Parked"))
        self.assertFalse(self.ok("Parked", "GET", "/me")["parked"])

    def test_a_login_unlinked_by_hand_stays_unlinked_until_the_email_changes(self):
        bob = self.ids("people")["Bob"]
        notes = self.ok("Priya", "PATCH", f"/people/{bob}", {"user_id": None})["notes"]
        self.assertEqual(notes, ["login unlinked (it is not linked again by email)"])
        now = self.person_now(bob)
        self.assertIsNone(now["user_id"])
        self.assertFalse(now["link_by_email"])
        self.assertTrue(self.ok("Bob", "GET", "/me")["parked"])
        self.invite(self.ws, "someone.else@example.invalid")
        self.ok("Priya", "PATCH", f"/people/{bob}", {"email": "someone.else@example.invalid"})
        self.assertTrue(self.person_now(bob)["link_by_email"])
        self.assertIsNone(self.person_now(bob)["user_id"])
        self.ok("Priya", "PATCH", f"/people/{bob}", {"email": self.email("Bob")})
        self.assertEqual(self.person_now(bob)["user_id"], self.uid("Bob"))
        self.ok("Priya", "PATCH", f"/people/{bob}", {"user_id": None})      # and linking by hand still works
        self.ok("Priya", "PATCH", f"/people/{bob}", {"user_id": self.uid("Bob")})
        self.assertEqual(self.person_now(bob)["user_id"], self.uid("Bob"))

    def test_only_a_member_of_this_workspace_is_linked(self):
        self.user("Nina")
        other = self.workspace("two", "Admin")
        self.join(other, "Nina")
        self.invite(self.ws, self.email("Nina"))
        nina = self.person("Nina New", self.email("Nina"))
        self.assertIsNone(self.person_now(nina["id"])["user_id"])           # a member of another workspace only
        self.join(self.ws, "Nina")
        self.conn.execute("UPDATE workspace_members SET is_active = false WHERE workspace_id = %s AND member_id = %s",
                          (self.ws["id"], self.uid("Nina")))
        self.assertIsNone(self.person_now(nina["id"])["user_id"])           # removed from the workspace again
        self.conn.execute("UPDATE workspace_members SET is_active = true WHERE workspace_id = %s AND member_id = %s",
                          (self.ws["id"], self.uid("Nina")))
        self.conn.execute("UPDATE users SET is_active = false WHERE id = %s", (self.uid("Nina"),))
        self.assertIsNone(self.person_now(nina["id"])["user_id"])           # an account that is deactivated
        self.conn.execute("UPDATE users SET is_active = true, is_bot = true WHERE id = %s", (self.uid("Nina"),))
        self.assertIsNone(self.person_now(nina["id"])["user_id"])           # a bot
        self.conn.execute("UPDATE users SET is_bot = false WHERE id = %s", (self.uid("Nina"),))
        self.assertEqual(self.person_now(nina["id"])["user_id"], self.uid("Nina"))

    def test_what_is_not_clear_is_left_to_hr(self):
        today = core.date.fromisoformat(self.structure()["today"])
        # two people without a login who carry the same address: nothing says which one it is
        first = self.carrying("Parked One", self.email("Parked"))
        second = self.carrying("Parked Two", self.email("Parked"))
        self.conn.execute("UPDATE custom_person SET user_id = NULL WHERE id IN (%s, %s)", (first["id"], second["id"]))
        self.assertIsNone(self.person_now(first["id"])["user_id"])
        self.assertIsNone(self.person_now(second["id"])["user_id"])
        self.assertIn("Parked", {m["name"] for m in self.structure()["parked_logins"]})
        # ... until one of them has left, which leaves one
        self.conn.execute("UPDATE custom_person SET start_date = %s, end_date = %s WHERE id = %s",
                          (today - timedelta(days=30), today, first["id"]))
        self.assertIsNone(self.person_now(first["id"])["user_id"])
        self.assertEqual(self.person_now(second["id"])["user_id"], self.uid("Parked"))
        # a login that is linked to somebody is not moved to a second record with its address
        twin = self.carrying("Bob Twin", self.email("Bob"))
        self.assertIsNone(self.person_now(twin["id"])["user_id"])
        self.assertFalse(self.ok("Bob", "GET", "/me")["parked"])
        # a person without an email is nobody's match
        blank = self.carrying("No Email", None)
        self.assertIsNone(self.person_now(blank["id"])["user_id"])

    def test_move_now_later_and_cancel(self):
        s = self.structure()
        roles, people = self.ids("roles", s), self.ids("people", s)
        today = core.date.fromisoformat(s["today"])
        later = (today + timedelta(days=10)).isoformat()
        bob = people["Bob"]
        planned = self.ok("Priya", "PATCH", f"/people/{bob}", {"role_id": roles["Motor Surveyor"], "effective_date": later})
        self.assertIn("planned for " + later, planned["notes"][0])
        self.assertEqual(planned["person"]["role_id"], roles["Claim Handler"])
        self.assertEqual([c["full_name"] for c in self.structure()["pending_changes"]], ["Bob"])
        self.assertEqual(self.ok("Priya", "POST", f"/people/{bob}/cancel-pending")["cancelled"], 1)
        self.assertEqual(self.structure()["pending_changes"], [])
        # planned again, and the day arrives: the next read of the chart applies it
        self.ok("Priya", "PATCH", f"/people/{bob}", {"role_id": roles["Motor Surveyor"], "effective_date": later})
        me = self.ok("Bob", "GET", "/me", today=today + timedelta(days=10))
        self.assertEqual(me["person"]["role_name"], "Motor Surveyor")
        self.assertEqual(me["manager"]["full_name"], "Alice")
        # a move today applies at once
        moved = self.ok("Priya", "PATCH", f"/people/{bob}", {"role_id": roles["Claim Handler"]})
        self.assertEqual(moved["person"]["role_id"], roles["Claim Handler"])
        kinds = [h["kind"] for h in self.ok("Priya", "GET", f"/people/{bob}")["history"]]
        self.assertEqual(kinds.count("move"), 3)
        # an override that says what the role map says is not a move, and neither is a rename
        same = self.ok("Priya", "PATCH", f"/people/{bob}", {"reports_to_role_id": roles["Claims Team Lead"], "full_name": "Bob M"})
        self.assertEqual(same["notes"], ["renamed"])
        self.conn.execute("UPDATE custom_person SET reports_to_role_id = %s WHERE id = %s", (roles["Claims Team Lead"], bob))
        self.assertEqual(self.ok("Priya", "PATCH", f"/people/{bob}", {"full_name": "Bob"})["notes"], ["renamed"])
        # a real override: Bob reports straight to the Head of Claims role
        over = self.ok("Priya", "PATCH", f"/people/{bob}", {"reports_to_role_id": roles["Head of Claims"]})
        self.assertEqual(over["person"]["reports_to_role_id"], roles["Head of Claims"])
        self.assertEqual(self.ok("Bob", "GET", "/me")["manager"]["full_name"], "Maya")

    def test_end_date_takes_a_person_out_of_the_chart(self):
        s = self.structure()
        people = self.ids("people", s)
        today = core.date.fromisoformat(s["today"])
        self.refused(400, "Priya", "PATCH", f"/people/{people['Carol']}", {"end_date": "1999-01-01"})
        self.ok("Priya", "PATCH", f"/people/{people['Carol']}", {"end_date": today.isoformat()})
        chart = {p["user_id"]: p for p in self.ok("Bob", "GET", "/chart")["people"]}
        self.assertNotIn(self.uid("Carol"), chart)
        self.assertEqual(chart[self.uid("Bob")]["manager_user_id"], self.uid("Maya"))   # two vacant roles up
        self.assertTrue(self.ok("Carol", "GET", "/me")["parked"])
        left = next(p for p in self.structure()["people"] if p["full_name"] == "Carol")
        self.assertEqual(left["status"], "left")
        self.assertNotIn("Carol", {p["full_name"] for p in self.structure("Bob")["people"]})

    def test_someone_who_left_can_still_be_edited_after_their_role_is_retired(self):
        s = self.structure()
        roles, people = self.ids("roles", s), self.ids("people", s)
        today = core.date.fromisoformat(s["today"])
        elena = people["Elena"]
        self.ok("Priya", "PATCH", f"/people/{elena}", {"end_date": today.isoformat()})
        self.ok("Priya", "DELETE", f"/roles/{roles['Motor Surveyor']}")
        self.assertEqual(self.ok("Priya", "PATCH", f"/people/{elena}", {"full_name": "Elena P"})["notes"], ["renamed"])
        self.assertIn("retired", self.refused(400, "Priya", "PATCH", f"/people/{elena}", {"end_date": None}))
        back = self.ok("Priya", "PATCH", f"/people/{elena}", {"end_date": None, "role_id": roles["Claim Handler"]})
        self.assertEqual(back["person"]["role_id"], roles["Claim Handler"])
        self.assertFalse(self.ok("Elena", "GET", "/me")["parked"])

    def test_new_role_with_an_acting_holder(self):
        s = self.structure()
        levels, depts, roles, people = (self.ids(k, s) for k in ("levels", "departments", "roles", "people"))
        made = self.ok("Priya", "POST", "/roles", {"name": "Deputy Head of Claims", "department_id": depts["Claims"],
                                                    "level_id": levels["Team lead"], "reports_to_role_id": roles["Head of Claims"],
                                                    "acting_person_id": people["Alice"]})["role"]
        self.assertEqual(made["acting_person_id"], people["Alice"])

    # ---- a login put out of the workspace (members.py) ---------------------------------------
    def put_out(self, who, target=None, plane_says=(204, None), plane_does=True):
        """`who` removes `target` on Plane's Members settings page, or leaves when there is no target,
        the way members.py hands it on. The stand-in for Plane deactivates the membership, as Plane
        does, when it answers 2xx and `plane_does`."""
        leaving = self.uid(target or who)

        def plane(host, method, path, body, headers):
            if plane_does and 200 <= plane_says[0] < 300:
                self.conn.execute("UPDATE workspace_members SET is_active = false WHERE workspace_id = %s AND member_id = %s",
                                  (self.ws["id"], leaving))
            return plane_says
        if target:
            row = self.conn.execute("SELECT id FROM workspace_members WHERE workspace_id = %s AND member_id = %s",
                                    (self.ws["id"], leaving)).fetchone()
            method, path, query = "DELETE", "/members/remove", {"member": str(row["id"])}
            # Only the instance admin removes a member (wssettings.py): the remover is made one here.
            instance = self.conn.execute("SELECT id FROM instances LIMIT 1").fetchone()
            if not instance:
                self.skipTest("Plane has not registered its instance yet")
            self.conn.execute(
                """INSERT INTO instance_admins (id, role, is_verified, instance_id, user_id, created_at, updated_at)
                   SELECT %s, 20, true, %s, %s, now(), now()
                    WHERE NOT EXISTS (SELECT 1 FROM instance_admins WHERE user_id = %s AND deleted_at IS NULL)""",
                (uuid.uuid4(), instance["id"], self.uid(who), self.uid(who)))
        else:
            method, path, query = "POST", "/members/leave", {}
        handler = next(h for m, regex, h, _ in core.ROUTES if m == method and regex.match("/org/api" + path))
        role = core.membership(self.conn, self.ws["id"], self.uid(who))["role"]
        ctx = Ctx(self.conn, self.users[who], self.ws, role, {"workspace": self.ws["slug"], **query}, {}, {},
                  cookie="session-id=abc123", host="plane.test")
        with mock.patch.object(members.plane, "forward", side_effect=plane) as forward, self.conn.transaction():
            result = handler(ctx)
        self.assertEqual(forward.call_count, 1)
        return result

    def chart_rows(self, person_id, action="person_left_workspace"):
        return self.conn.execute("SELECT actor_name, summary FROM custom_audit WHERE workspace_id = %s AND area = 'chart' AND action = %s "
                                 "AND entity_id = %s", (self.ws["id"], action, person_id)).fetchall()

    def test_a_member_removed_from_the_workspace_leaves_the_chart(self):
        s = self.structure()
        carol, today = self.ids("people", s)["Carol"], s["today"]
        self.assertEqual(self.put_out("Admin", "Carol"), (204, None))            # Plane's answer, unchanged
        left = self.person_now(carol)
        self.assertEqual((left["status"], left["end_date"], left["user_id"]), ("left", today, self.uid("Carol")))
        self.assertNotIn("Carol", {p["full_name"] for p in self.structure("Bob")["people"]})
        chart = {p["user_id"]: p for p in self.ok("Bob", "GET", "/chart")["people"]}
        self.assertNotIn(self.uid("Carol"), chart)
        self.assertEqual(chart[self.uid("Bob")]["manager_user_id"], self.uid("Maya"))
        history = self.ok("Priya", "GET", f"/people/{carol}")["history"]
        self.assertIn(("leave", today), [(h["kind"], h["effective_date"]) for h in history])
        rows = self.chart_rows(carol)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["actor_name"], "Admin")
        self.assertEqual(rows[0]["summary"], f"Carol left the org chart: their login was removed from the workspace; end date set to {today}")
        marker = self.conn.execute("SELECT 1 FROM custom_setting WHERE workspace_id = %s AND key = %s",
                                   (self.ws["id"], f"return_tasks:{self.uid('Carol')}")).fetchone()
        self.assertIsNotNone(marker)                                             # her open tasks go back to the queue
        self.assertEqual(self.conn.execute("SELECT count(*) AS n FROM custom_audit WHERE workspace_id = %s AND action = 'member_removed'",
                                           (self.ws["id"],)).fetchone()["n"], 1)

    def test_a_member_who_leaves_the_workspace_leaves_the_chart(self):
        bob = self.ids("people")["Bob"]
        self.assertEqual(self.put_out("Bob"), (204, None))
        self.assertEqual(self.person_now(bob)["status"], "left")
        self.assertIn("their login left the workspace", self.chart_rows(bob)[0]["summary"])

    def test_the_end_date_is_today_in_the_workspace_s_time_zone(self):
        bob = self.ids("people")["Bob"]
        for zone in ("Pacific/Kiritimati", "Pacific/Pago_Pago"):        # UTC+14 and UTC-11: a day apart nearly all day
            self.conn.execute("UPDATE workspaces SET timezone = %s WHERE id = %s", (zone, self.ws["id"]))
            # (started a month ago: imported today in UTC, he would not have started yet in Pago Pago)
            self.conn.execute("UPDATE custom_person SET start_date = current_date - 30, end_date = NULL WHERE id = %s", (bob,))
            self.conn.execute("UPDATE workspace_members SET is_active = true WHERE workspace_id = %s AND member_id = %s",
                              (self.ws["id"], self.uid("Bob")))
            self.put_out("Admin", "Bob")
            day = self.conn.execute("SELECT (now() AT TIME ZONE %s)::date AS d", (zone,)).fetchone()["d"]
            self.assertEqual(self.conn.execute("SELECT end_date FROM custom_person WHERE id = %s", (bob,)).fetchone()["end_date"], day, zone)

    def test_the_chart_is_not_changed_when_plane_does_not_remove_the_member(self):
        carol = self.ids("people")["Carol"]
        refused = (400, {"error": "User is a part of some projects where they are the only admin, ..."})
        self.assertEqual(self.put_out("Admin", "Carol", plane_says=refused), refused)
        self.assertEqual(self.put_out("Admin", "Carol", plane_does=False), (204, None))   # 2xx, yet still a member
        self.assertEqual(self.person_now(carol)["status"], "active")
        self.assertEqual(self.chart_rows(carol), [])

    def test_a_login_the_chart_has_not_linked_yet_is_linked_before_it_goes(self):
        self.user("Nina")
        self.invite(self.ws, self.email("Nina"))
        nina = self.person("Nina New", self.email("Nina"))
        self.join(self.ws, "Nina")                                  # joins, and is removed before anybody reads the chart
        self.put_out("Admin", "Nina")
        now = self.person_now(nina["id"])
        self.assertEqual((now["status"], now["user_id"]), ("left", self.uid("Nina")))
        self.assertEqual(len(self.links_recorded(nina["id"])), 1)

    def test_what_else_a_leaver_held_in_the_chart_is_let_go(self):
        s = self.structure()
        roles, people, today = self.ids("roles", s), self.ids("people", s), core.date.fromisoformat(s["today"])
        alice = people["Alice"]
        self.ok("Priya", "PATCH", f"/roles/{roles['Head of Claims']}", {"acting_person_id": alice})
        later = (today + timedelta(days=10)).isoformat()
        self.ok("Priya", "PATCH", f"/people/{alice}", {"role_id": roles["Claim Handler"], "effective_date": later})
        self.put_out("Admin", "Alice")
        s = self.structure()
        self.assertIsNone(next(r for r in s["roles"] if r["name"] == "Head of Claims")["acting_person_id"])
        self.assertEqual(s["pending_changes"], [])
        self.assertTrue(self.chart_rows(alice)[0]["summary"].endswith("; planned role change cancelled"))

    def test_someone_who_has_not_started_ends_on_their_start_date(self):
        self.user("Nina")
        self.join(self.ws, "Nina")
        start = (core.date.fromisoformat(self.structure()["today"]) + timedelta(days=14)).isoformat()
        nina = self.person("Nina New", self.email("Nina"), start_date=start)
        self.assertEqual(self.person_now(nina["id"])["status"], "upcoming")
        self.put_out("Admin", "Nina")
        now = self.person_now(nina["id"])
        self.assertEqual((now["status"], now["start_date"], now["end_date"]), ("left", start, start))

    def test_nothing_to_do_for_a_login_outside_the_chart_or_someone_who_has_left(self):
        self.put_out("Admin", "Parked")                             # a login nobody in the chart carries
        self.assertEqual(self.conn.execute("SELECT count(*) AS n FROM custom_audit WHERE workspace_id = %s AND action = 'person_left_workspace'",
                                           (self.ws["id"],)).fetchone()["n"], 0)
        s = self.structure()
        grace, today = self.ids("people", s)["Grace"], core.date.fromisoformat(s["today"])
        self.ok("Priya", "PATCH", f"/people/{grace}", {"end_date": today.isoformat()})
        self.put_out("Admin", "Grace")
        self.assertEqual(self.chart_rows(grace), [])
        soon = self.ids("people")["Elena"]                          # an end date still to come is brought forward to today
        self.ok("Priya", "PATCH", f"/people/{soon}", {"end_date": (today + timedelta(days=30)).isoformat()})
        self.put_out("Admin", "Elena")
        self.assertEqual(self.person_now(soon)["end_date"], today.isoformat())

    # ---- departments ---------------------------------------------------------------------
    def test_rename_split_and_merge(self):
        s = self.structure()
        depts, roles = self.ids("departments", s), self.ids("roles", s)
        self.refused(409, "Priya", "PATCH", f"/departments/{depts['Surveying']}", {"name": "claims"})
        self.ok("Priya", "PATCH", f"/departments/{depts['Surveying']}", {"name": "Field surveying"})
        self.refused(400, "Priya", "DELETE", f"/departments/{depts['Surveying']}")
        split = self.ok("Priya", "POST", f"/departments/{depts['Claim handling']}/split",
                        {"name": "Claims desk", "role_ids": [roles["Claim Handler"]], "lead_role_id": roles["Claim Handler"]})
        self.assertEqual(split["roles_moved"], 1)
        s = self.structure()
        desk = next(d for d in s["departments"] if d["name"] == "Claims desk")
        self.assertEqual(desk["path"], ["Executive office", "Claims", "Claim handling", "Claims desk"])
        self.assertEqual(desk["member_count"], 2)
        merged = self.ok("Priya", "POST", f"/departments/{desk['id']}/merge", {"into_department_id": depts["Claim handling"]})
        self.assertEqual(merged["roles_moved"], 1)
        s = self.structure()
        self.assertNotIn("Claims desk", self.ids("departments", s))
        self.assertEqual(next(d for d in s["departments"] if d["name"] == "Claim handling")["member_count"], 3)
        row = self.conn.execute("SELECT merged_into_id FROM custom_department WHERE id = %s", (desk["id"],)).fetchone()
        self.assertEqual(str(row["merged_into_id"]), depts["Claim handling"])

    def test_team_view(self):
        dept = self.ids("departments")["Claim handling"]
        team = self.ok("Carol", "GET", f"/team?department={dept}")
        self.assertTrue(team["detail"])
        self.assertEqual([m["full_name"] for m in team["members"]], ["Carol", "Bob", "Grace"])
        self.assertEqual({m["open_tasks"] for m in team["members"]}, {0})
        other = self.ok("Elena", "GET", f"/team?department={dept}")     # another department's officer: names only
        self.assertFalse(other["detail"])
        self.assertEqual(self.ok("Bob", "GET", "/team")["department"]["name"], "Claim handling")

    # ---- export / import -----------------------------------------------------------------
    def test_export_loads_into_another_workspace(self):
        other = self.workspace("two", "Admin")
        exported = self.ok("Priya", "GET", "/structure/export?people=1")
        self.assertEqual(len(exported["people"]), 7)
        self.assertNotIn("people", self.ok("Bob", "GET", "/structure/export?people=1"))
        # invite first holds for a file too: nobody of workspace one was invited to workspace two yet
        self.assertIn("to the workspace first", self.refused(400, "Admin", "POST", "/structure/import", {"structure": exported}, ws=other))
        for person in exported["people"]:
            self.invite(other, person["email"])
        result = self.ok("Admin", "POST", "/structure/import", {"structure": exported}, ws=other)
        self.assertEqual(result["created"], {"levels": 4, "departments": 5, "roles": 7, "people": 7})
        again = self.ok("Admin", "GET", "/structure/export", ws=other)
        plain = self.ok("Priya", "GET", "/structure/export")
        key = lambda d: d["name"]
        self.assertEqual(again["levels"], plain["levels"])
        self.assertEqual(sorted(again["departments"], key=key), sorted(plain["departments"], key=key))
        self.assertEqual(sorted(again["roles"], key=key), sorted(plain["roles"], key=key))
        # nobody of workspace one is a member of workspace two yet, so its people are placed without a login
        people = self.ok("Admin", "GET", "/structure", ws=other)["people"]
        self.assertEqual({p["user_id"] for p in people}, {None})

    def test_bands_have_their_own_name(self):
        # the company calls a step of its ladder a "Band"; the pages get that word
        self.assertEqual(self.ok("Bob", "GET", "/me")["terms"]["level"], "Level")
        self.refused(403, "Bob", "PATCH", "/settings", {"level_term": "Band"})
        self.ok("Priya", "PATCH", "/settings", {"level_term": "Band"})
        terms = self.ok("Bob", "GET", "/me")["terms"]
        self.assertEqual(terms, {"level": "Band", "levels": "Bands"})
        self.refused(400, "Priya", "PATCH", "/settings", {"level_term": ""})
        # a level has no salary limit any more: the old settings and columns are unknown
        self.refused(400, "Priya", "PATCH", "/settings", {"salary_currency": "USD"})
        officer = self.ids("levels")["Officer"]
        row = self.ok("Priya", "PATCH", f"/levels/{officer}", {"salary_min": 2500, "salary_max": 4200.5})["level"]      # ignored
        self.assertNotIn("salary_min", row)
        self.assertEqual(self.structure("Priya")["terms"]["level"], "Band")
        self.assertNotIn("salary", json.dumps(self.structure("Priya")["levels"]))
        made = self.ok("Priya", "POST", "/levels", {"name": "Trainee"})["level"]
        self.assertEqual(made["name"], "Trainee")
        # the word travels with the exported structure; salary fields in an older document are ignored
        exported = self.ok("Priya", "GET", "/structure/export")
        self.assertEqual(exported["level_term"], "Band")
        self.assertNotIn("salary", json.dumps(exported))
        other = self.workspace("bands", "Admin")
        old_doc = {**exported, "salary_currency": "USD", "salary_period": "month",
                   "levels": [{**l, "salary_max": 1000} for l in exported["levels"]]}
        self.ok("Admin", "POST", "/structure/import", {"structure": old_doc}, ws=other)
        s = self.ok("Admin", "GET", "/structure", ws=other)
        self.assertEqual(s["terms"]["level"], "Band")
        self.assertEqual([l["name"] for l in s["levels"]], [l["name"] for l in exported["levels"]])
        self.assertNotIn("salary", json.dumps(s["levels"]))

    def test_numbered_steps_are_renamed_together(self):
        self.refused(403, "Bob", "POST", "/levels/rename", {"name": "Band"})
        # the steps are created with the company's word for a step, which the pages then use
        made = self.ok("Priya", "POST", "/levels/paste", {"line": "Grade 3 > Grade 2 > Grade 1", "level_term": "Grade"})
        self.assertEqual(made["created"], ["Grade 3", "Grade 2", "Grade 1"])
        self.assertEqual(self.ok("Bob", "GET", "/me")["terms"], {"level": "Grade", "levels": "Grades"})
        self.refused(400, "Priya", "POST", "/levels/paste", {"line": "Grade 4", "level_term": ""})
        # renamed all at once; the levels with names of their own are left alone; the word follows
        r = self.ok("Priya", "POST", "/levels/rename", {"name": "Band"})
        self.assertEqual(r["renamed"], ["Band 3", "Band 2", "Band 1"])
        names = [l["name"] for l in self.structure("Priya")["levels"]]
        self.assertEqual(names, ["Managing director", "Head", "Team lead", "Officer", "Band 3", "Band 2", "Band 1"])
        self.assertEqual(self.structure("Bob")["terms"], {"level": "Band", "levels": "Bands"})
        rows = self.ok("Priya", "GET", "/audit?area=chart&limit=1")["entries"]
        self.assertEqual(rows[0]["action"], "levels_renamed")
        # the same name again changes nothing; a taken name refuses the whole rename; so does > in the name
        self.assertEqual(self.ok("Priya", "POST", "/levels/rename", {"name": "Band"})["renamed"], [])
        self.ok("Priya", "POST", "/levels", {"name": "Tier 2"})
        self.refused(409, "Priya", "POST", "/levels/rename", {"name": "Tier"})
        self.assertEqual([l["name"] for l in self.structure("Priya")["levels"]][-4:], ["Band 3", "Band 2", "Band 1", "Tier 2"])
        self.refused(400, "Priya", "POST", "/levels/rename", {"name": "A > B"})
        self.refused(400, "Priya", "POST", "/levels/rename", {"name": ""})
        # a ladder without numbered steps has nothing to rename this way
        other = self.workspace("named", "Admin")
        self.ok("Admin", "POST", "/levels/paste", {"line": "CEO > VP"}, ws=other)
        self.refused(400, "Admin", "POST", "/levels/rename", {"name": "Band"}, ws=other)

    def test_one_band_holds_different_job_titles_per_department(self):
        other = self.workspace("titles", "Admin")
        doc = {"level_term": "Band", "levels": ["Band 3", "Band 2", "Band 1"], "roles": [
            {"name": "Head of Company", "department": "Office", "level": "Band 3", "reports_to": None},
            {"name": "Senior Software Developer", "department": "Technology", "level": "Band 2", "reports_to": "Head of Company"},
            {"name": "Senior Product Manager", "department": "Technology", "level": "Band 2", "reports_to": "Head of Company"},
            {"name": "Software Developer", "department": "Technology", "level": "Band 1", "reports_to": "Senior Software Developer"},
            {"name": "Product Manager", "department": "Technology", "level": "Band 1", "reports_to": "Senior Product Manager"},
            {"name": "Senior Copy Writer", "department": "Marketing", "level": "Band 2", "reports_to": "Head of Company"},
            {"name": "Copy Writer", "department": "Marketing", "level": "Band 1", "reports_to": "Senior Copy Writer"}]}
        self.ok("Admin", "POST", "/structure/import", {"structure": doc}, ws=other)
        s = self.ok("Admin", "GET", "/structure", ws=other)
        levels, depts = {l["id"]: l["name"] for l in s["levels"]}, {d["id"]: d["name"] for d in s["departments"]}
        grid = {}
        for r in s["roles"]:
            grid.setdefault((levels[r["level_id"]], depts[r["department_id"]]), set()).add(r["name"])
        self.assertEqual(grid[("Band 1", "Technology")], {"Software Developer", "Product Manager"})
        self.assertEqual(grid[("Band 2", "Technology")], {"Senior Software Developer", "Senior Product Manager"})
        self.assertEqual(grid[("Band 1", "Marketing")], {"Copy Writer"})
        self.assertEqual(grid[("Band 2", "Marketing")], {"Senior Copy Writer"})
        # the same title may exist in two departments, on different bands
        tech, band2 = next(i for i, n in depts.items() if n == "Technology"), next(i for i, n in levels.items() if n == "Band 2")
        head = next(r["id"] for r in s["roles"] if r["name"] == "Head of Company")
        self.ok("Admin", "POST", "/roles", {"name": "Copy Writer", "department_id": tech, "level_id": band2, "reports_to_role_id": head}, ws=other)

    def test_a_broken_document_changes_nothing(self):
        other = self.workspace("three", "Admin")
        bad = {"levels": ["Top", "Bottom"], "roles": [
            {"name": "Boss", "department": "Office", "level": "Bottom", "reports_to": None},
            {"name": "Worker", "department": "Office", "level": "Top", "reports_to": "Boss"}]}
        self.refused(400, "Admin", "POST", "/structure/import", {"structure": bad}, ws=other)
        s = self.ok("Admin", "GET", "/structure", ws=other)
        self.assertEqual((s["levels"], s["departments"], s["roles"]), ([], [], []))

    def test_structure_files(self):
        docs = json.loads(os.environ.get("ORG_TEST_STRUCTURES") or "[]")
        if not docs:
            self.skipTest("ORG_TEST_STRUCTURES not set")
        for n, doc in enumerate(docs):
            ws = self.workspace(f"file{n}", "Admin")
            # the seed replaces "person" keys by real people; here a name is enough
            doc = {**doc, "people": [{"full_name": p.get("full_name") or p["person"].title(), "role": p["role"]}
                                     for p in doc.get("people") or []]}
            created = self.ok("Admin", "POST", "/structure/import", {"structure": doc}, ws=ws)["created"]
            self.assertEqual(created["levels"], len(doc["levels"]))
            self.assertEqual(created["roles"], len(doc["roles"]))
            self.assertEqual(created["people"], len(doc["people"]))
            s = self.ok("Admin", "GET", "/structure", ws=ws)
            self.assertTrue(all(d["lead_role_id"] for d in s["departments"]), "every department has a lead role")
            self.assertEqual(sum(1 for r in s["roles"] if r["reports_to_role_id"] is None), 1, "one role at the top")
            again = self.ok("Admin", "POST", "/structure/import", {"structure": doc}, ws=ws)["created"]
            self.assertEqual(set(again.values()), {0})


if __name__ == "__main__":
    unittest.main()
