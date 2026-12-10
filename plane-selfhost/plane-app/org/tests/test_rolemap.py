"""Unit tests for the role-map rules (rolemap.py). No database: structures are built from the same
kind of document /org/api/structure/import takes. Run inside the org-api container:

    docker compose -f plane-app/docker-compose.yaml --env-file plane-app/plane.env exec org-api \
        sh -c 'cd /app && python -m unittest discover -s tests -v'

Two differently shaped companies are used on purpose: nothing may depend on names or depth.
"""

import unittest
from datetime import date, timedelta

from rolemap import RuleError, Structure, parse_ladder

TODAY = date(2026, 12, 3)

NORTHWIND = {
    "levels": ["Managing director", "Head", "Team lead", "Officer"],
    "departments": {"Executive office": "Managing Director", "Claims": "Head of Claims", "Claim handling": "Claims Team Lead",
                    "Surveying": "Chief Surveyor", "Finance & payouts": "Finance & Payouts Manager", "People": "HR Manager"},
    "roles": [  # name, department, level, reports to
        ("Managing Director", "Executive office", "Managing director", None),
        ("Head of Claims", "Claims", "Head", "Managing Director"),
        ("Finance & Payouts Manager", "Finance & payouts", "Head", "Managing Director"),
        ("HR Manager", "People", "Head", "Managing Director"),
        ("Claims Team Lead", "Claim handling", "Team lead", "Head of Claims"),
        ("Chief Surveyor", "Surveying", "Team lead", "Head of Claims"),
        ("Claim Handler", "Claim handling", "Officer", "Claims Team Lead"),
        ("Motor Surveyor", "Surveying", "Officer", "Chief Surveyor"),
        ("Payments Officer", "Finance & payouts", "Officer", "Finance & Payouts Manager"),
    ],
    "people": [("Maya", "Managing Director"), ("Carol", "Claims Team Lead"), ("Bob", "Claim Handler"), ("Grace", "Claim Handler"),
               ("Alice", "Chief Surveyor"), ("Elena", "Motor Surveyor"), ("Ines", "Finance & Payouts Manager"),
               ("Kwame", "Payments Officer"), ("Priya", "HR Manager")],
}

CORPORATE = {
    "levels": ["CEO", "VP", "AVP", "Senior manager", "Analyst"],
    "departments": {"Executive": "Chief Executive", "Finance": "VP Finance", "Operations": "VP Operations"},
    "roles": [
        ("Chief Executive", "Executive", "CEO", None),
        ("VP Finance", "Finance", "VP", "Chief Executive"),
        ("VP Operations", "Operations", "VP", "Chief Executive"),
        ("AVP Controllership", "Finance", "AVP", "VP Finance"),
        ("Senior manager, Payables", "Finance", "Senior manager", "AVP Controllership"),
        ("Payables analyst", "Finance", "Analyst", "Senior manager, Payables"),
        ("Senior manager, Fulfilment", "Operations", "Senior manager", "VP Operations"),   # skips the AVP level
        ("Fulfilment analyst", "Operations", "Analyst", "Senior manager, Fulfilment"),
    ],
    "people": [("Chen", "Chief Executive"), ("Dana", "VP Finance"), ("Eli", "AVP Controllership"),
               ("Fay", "Senior manager, Payables"), ("Gus", "Payables analyst"), ("Hana", "Payables analyst"),
               ("Ivo", "VP Operations"), ("Jo", "Fulfilment analyst")],
}


def build(doc, today=TODAY):
    levels = [{"id": "L:" + n, "name": n, "rank": i + 1} for i, n in enumerate(doc["levels"])]
    depts = [{"id": "D:" + n, "name": n, "lead_role_id": "R:" + lead if lead else None} for n, lead in doc["departments"].items()]
    roles = [{"id": "R:" + n, "name": n, "department_id": "D:" + d, "level_id": "L:" + l,
              "reports_to_role_id": "R:" + up if up else None, "acting_person_id": None} for n, d, l, up in doc["roles"]]
    people = [{"id": "P:" + n, "full_name": n, "user_id": "U:" + n, "email": None, "role_id": "R:" + r,
               "reports_to_role_id": None, "start_date": today - timedelta(days=400 - i), "end_date": None}
              for i, (n, r) in enumerate(doc["people"])]
    return Structure(levels, depts, roles, people, today)


def manager_name(S, name):
    m = S.manager_of(S.people["P:" + name])
    return m["full_name"] if m else None


class ReportingLines(unittest.TestCase):
    def test_manager_is_the_holder_of_the_role_reported_to(self):
        S = build(NORTHWIND)
        self.assertEqual(manager_name(S, "Bob"), "Carol")
        self.assertEqual(manager_name(S, "Elena"), "Alice")
        self.assertEqual(manager_name(S, "Kwame"), "Ines")
        self.assertIsNone(manager_name(S, "Maya"))

    def test_vacant_role_is_reached_through_the_role_above(self):
        S = build(NORTHWIND)                       # nobody holds Head of Claims
        self.assertEqual(manager_name(S, "Carol"), "Maya")
        self.assertEqual(manager_name(S, "Alice"), "Maya")
        self.assertEqual([p["full_name"] for p in S.chain_above("P:Bob")], ["Carol", "Maya"])

    def test_acting_holder_fills_a_vacant_role(self):
        S = build(NORTHWIND)
        S.roles["R:Head of Claims"]["acting_person_id"] = "P:Ines"
        self.assertEqual(manager_name(S, "Carol"), "Ines")
        self.assertEqual(manager_name(S, "Ines"), "Maya")

    def test_same_rules_on_a_differently_shaped_company(self):
        S = build(CORPORATE)
        self.assertEqual(manager_name(S, "Gus"), "Fay")
        self.assertEqual(manager_name(S, "Fay"), "Eli")
        self.assertEqual(manager_name(S, "Eli"), "Dana")
        self.assertEqual(manager_name(S, "Dana"), "Chen")
        self.assertEqual(manager_name(S, "Jo"), "Ivo")          # Senior manager, Fulfilment is vacant
        self.assertEqual([p["full_name"] for p in S.chain_above("P:Gus")], ["Fay", "Eli", "Dana", "Chen"])

    def test_two_holders_of_one_role_do_not_manage_each_other(self):
        S = build(CORPORATE)
        self.assertEqual(manager_name(S, "Gus"), "Fay")
        self.assertEqual(manager_name(S, "Hana"), "Fay")
        self.assertEqual(sorted(p["full_name"] for p in S.reports_of("P:Fay")), ["Gus", "Hana"])

    def test_person_override_reports_elsewhere(self):
        S = build(CORPORATE)
        S.people["P:Hana"]["reports_to_role_id"] = "R:VP Finance"
        S = Structure(list(S.levels.values()), list(S.departments.values()), list(S.roles.values()), list(S.people.values()), TODAY)
        self.assertEqual(manager_name(S, "Hana"), "Dana")

    def test_end_date_removes_from_that_date(self):
        S = build(NORTHWIND)
        people = list(S.people.values())
        S.people["P:Carol"]["end_date"] = TODAY
        S = Structure(list(S.levels.values()), list(S.departments.values()), list(S.roles.values()), people, TODAY)
        self.assertNotIn("P:Carol", S.active)
        self.assertEqual(S.holders("R:Claims Team Lead"), [])
        self.assertIn("R:Claims Team Lead", S.roles)            # the role stays, vacant
        self.assertEqual(manager_name(S, "Bob"), "Maya")
        S.people["P:Carol"]["end_date"] = TODAY + timedelta(days=1)
        S = Structure(list(S.levels.values()), list(S.departments.values()), list(S.roles.values()), people, TODAY)
        self.assertIn("P:Carol", S.active)

    def test_legacy_classes_come_from_the_tree(self):
        S = build(CORPORATE)
        self.assertEqual(S.legacy_class("P:Chen"), "executive")
        self.assertEqual(S.legacy_class("P:Fay"), "manager")
        self.assertEqual(S.legacy_class("P:Gus"), "individual_contributor")
        # a department lead with nobody under her yet still reads as a manager
        N = build(NORTHWIND)
        self.assertEqual(N.reports_of("P:Priya"), [])
        self.assertEqual(N.legacy_class("P:Priya"), "manager")
        self.assertEqual(N.legacy_class("P:Bob"), "individual_contributor")


class Departments(unittest.TestCase):
    def test_parent_follows_the_lead_roles_reporting_line(self):
        S = build(NORTHWIND)
        self.assertEqual(S.department_parent_id("D:Claim handling"), "D:Claims")
        self.assertEqual(S.department_parent_id("D:Claims"), "D:Executive office")
        self.assertIsNone(S.department_parent_id("D:Executive office"))
        self.assertEqual(S.department_path("D:Surveying"), ["Executive office", "Claims", "Surveying"])
        self.assertEqual(sorted(S.departments_below("D:Claims")), ["D:Claim handling", "D:Surveying"])

    def test_lead_resolves_through_vacancy(self):
        S = build(NORTHWIND)
        self.assertEqual(S.department_lead("D:Claim handling")["full_name"], "Carol")
        self.assertEqual(S.department_lead("D:Claims")["full_name"], "Maya")       # Head of Claims is vacant
        self.assertEqual(sorted(p["full_name"] for p in S.department_members("D:Claim handling")), ["Bob", "Carol", "Grace"])


class Rules(unittest.TestCase):
    def test_role_cannot_report_to_itself_or_below(self):
        S = build(CORPORATE)
        with self.assertRaisesRegex(RuleError, "itself"):
            S.check_reports_to("R:VP Finance", "L:VP", "R:VP Finance")
        with self.assertRaisesRegex(RuleError, "below it"):
            S.check_reports_to("R:VP Finance", "L:VP", "R:Payables analyst")

    def test_role_reports_only_to_a_higher_level(self):
        S = build(CORPORATE)
        S.check_reports_to(None, "L:Analyst", "R:VP Finance")                       # skipping levels is allowed
        with self.assertRaisesRegex(RuleError, "higher level"):
            S.check_reports_to(None, "L:VP", "R:VP Operations")                     # same level
        with self.assertRaisesRegex(RuleError, "higher level"):
            S.check_reports_to(None, "L:AVP", "R:Senior manager, Payables")         # lower level

    def test_level_change_must_stay_above_reports(self):
        S = build(CORPORATE)
        S.check_level_of_role("R:AVP Controllership", "L:VP")
        with self.assertRaisesRegex(RuleError, "no longer be below"):
            S.check_level_of_role("R:AVP Controllership", "L:Senior manager")

    def test_ladder_reorder_is_checked_against_the_roles(self):
        S = build(CORPORATE)
        S.check_level_order(["L:CEO", "L:VP", "L:AVP", "L:Senior manager", "L:Analyst"])
        with self.assertRaisesRegex(RuleError, "no longer be above"):
            S.check_level_order(["L:CEO", "L:AVP", "L:VP", "L:Senior manager", "L:Analyst"])
        with self.assertRaisesRegex(RuleError, "every level"):
            S.check_level_order(["L:CEO", "L:VP"])

    def test_retire_rules(self):
        S = build(CORPORATE)
        with self.assertRaisesRegex(RuleError, "still held"):
            S.check_retire_role("R:Payables analyst")
        with self.assertRaisesRegex(RuleError, "still report"):
            S.check_retire_role("R:Senior manager, Fulfilment")
        with self.assertRaisesRegex(RuleError, "still on this level"):
            S.check_retire_level("L:AVP")
        with self.assertRaisesRegex(RuleError, "still belong"):
            S.check_retire_department("D:Finance")

    def test_preview_shows_where_a_person_lands(self):
        S = build(NORTHWIND)
        view = S.preview_person("R:Motor Surveyor")
        self.assertEqual(view["department"]["path"], ["Executive office", "Claims", "Surveying"])
        self.assertEqual(view["manager"]["name"], "Alice")
        self.assertEqual(view["reports_to_role"]["name"], "Chief Surveyor")
        vacant = S.preview_person("R:Chief Surveyor", person_id="P:Alice")
        self.assertEqual(vacant["manager"]["name"], "Maya")
        self.assertTrue(any("vacant" in n for n in vacant["notes"]))
        with self.assertRaisesRegex(RuleError, "higher level"):
            S.preview_person("R:Chief Surveyor", "R:Claim Handler")


class Permissions(unittest.TestCase):
    def test_automatic_matrix_follows_the_role_map(self):
        for doc, top, lead, member in ((NORTHWIND, "Maya", "Carol", "Bob"), (CORPORATE, "Chen", "Fay", "Gus")):
            S = build(doc)
            t, l, m = (S.permissions(S.people["P:" + n]) for n in (top, lead, member))
            self.assertEqual((t["visibility_scope"], t["assign_scope"], t["can_assign"]), ("all", "any", True))
            self.assertEqual((l["visibility_scope"], l["assign_scope"], l["can_assign"], l["can_reassign"]), ("below", "own", True, True))
            self.assertEqual((m["visibility_scope"], m["can_assign"], m["can_reassign"], m["can_edit_chart"]), ("self", False, False, False))
            self.assertTrue(all(p["can_create_tickets"] and p["can_create_projects"] for p in (t, l, m)))   # Plane's default for a member
            self.assertFalse(any(p["can_edit_chart"] for p in (t, l, m)))          # never automatic

    def test_level_setting_then_role_override(self):
        S = build(CORPORATE)
        S.levels["L:Analyst"]["visibility_scope"] = "own"
        self.assertEqual(S.permissions(S.people["P:Gus"])["visibility_scope"], "own")
        self.assertEqual(S.permissions(S.people["P:Jo"])["visibility_scope"], "own")
        S.roles["R:Payables analyst"]["visibility_scope"] = "all"
        S.roles["R:Payables analyst"]["can_edit_chart"] = True
        perms, sources = S.role_permissions("R:Payables analyst", with_sources=True)
        self.assertEqual((perms["visibility_scope"], perms["can_edit_chart"]), ("all", True))
        self.assertEqual((sources["visibility_scope"], sources["can_assign"]), ("role", "auto"))
        self.assertEqual(S.role_permissions("R:Fulfilment analyst", with_sources=True)[1]["visibility_scope"], "level")

    def test_scopes_resolve_to_departments(self):
        S = build(NORTHWIND)
        self.assertIsNone(S.visible_department_ids(S.people["P:Maya"]))
        self.assertEqual(S.visible_department_ids(S.people["P:Bob"]), [])
        self.assertEqual(S.visible_department_ids(S.people["P:Carol"]), ["D:Claim handling"])
        self.assertEqual(S.assignable_department_ids(S.people["P:Carol"]), ["D:Claim handling"])
        self.assertEqual(S.assignable_department_ids(S.people["P:Bob"]), [])
        S.roles["R:Claims Team Lead"]["assign_scope"] = "named"
        S.roles["R:Claims Team Lead"]["assign_departments"] = ["D:Surveying"]
        self.assertEqual(S.assignable_department_ids(S.people["P:Carol"]), ["D:Claim handling", "D:Surveying"])
        self.assertIsNone(S.visible_department_ids(None, is_admin=True))
        self.assertEqual(S.visible_department_ids(None), [])


class Ladder(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_ladder("CEO > VP > AVP > Senior manager"), ["CEO", "VP", "AVP", "Senior manager"])
        self.assertEqual(parse_ladder("CEO → VP -> AVP,  Senior   manager\nAnalyst"), ["CEO", "VP", "AVP", "Senior manager", "Analyst"])
        self.assertEqual(parse_ladder("Head > head > Lead"), ["Head", "Lead"])
        self.assertEqual(parse_ladder("  >  > "), [])


if __name__ == "__main__":
    unittest.main()
