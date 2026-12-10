"""Unit tests for the Notion mapping, both ways (import, webhook, Plane to Notion), with no database and no network (notion.py)."""

import unittest

from notion import (KNOWN_OPTIONS, STATUSES, TEMPLATE_FIELDS, TEMPLATE_HTML, TEMPLATE_NAME, ImportFailed, blocks_html,
                    changed_fields, description, match_people, notion_properties, parse_notion_id, rich_html,
                    schema_options, work_item)
from templates import clean_fields, clean_html, label_values

PAGE_ID = "2fe2b43d-9e62-8145-b3b1-db410196c3cf"
ANNA, BEN = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"


def text(s, **annotations):
    return {"type": "text", "plain_text": s, "annotations": annotations, "href": annotations.pop("href", None)}


def page(**props):
    base = {
        "Task name": {"type": "title", "title": [text("Telephone system procurement")]},
        "Status": {"type": "status", "status": {"name": "In progress", "color": "blue"}},
        "Priority": {"type": "select", "select": {"name": "Medium", "color": "yellow"}},
        "Due date": {"type": "date", "date": {"start": "2026-10-30", "end": None}},
        "Group": {"type": "select", "select": {"name": "TPA services", "color": "green"}},
        "Origin": {"type": "select", "select": None},
        "Reporting": {"type": "multi_select", "multi_select": [{"name": "ExCo pack", "color": "purple"}]},
        "Assigned to": {"type": "people", "people": [
            {"object": "user", "id": "n-flo", "name": "Flo", "person": {"email": "Flo@Example.com"}},
            {"object": "user", "id": "n-knika", "name": "Knika Munoz", "person": {"email": "knika@example.org"}}]},
        "Source Detail": {"type": "rich_text", "rich_text": []},
        "Project": {"type": "relation", "relation": [{"id": "3bd2b43d-9e62-818f-8aad-c2b241391479"}]},
        "Meeting notes": {"type": "relation", "relation": []},
    }
    base.update(props)
    return {"object": "page", "id": PAGE_ID, "created_time": "2026-02-05T02:38:30.000Z",
            "url": "https://www.notion.so/Telephone-system-procurement-2fe2b43d9e628145b3b1db410196c3cf", "properties": base}


STATES = {name: f"state-{i}" for i, name in enumerate(STATUSES)}
LABELS = {("Group", "TPA services"): "lbl-tpa", ("Reporting", "ExCo pack"): "lbl-exco"}


class Ids(unittest.TestCase):
    def test_the_database_id_comes_from_the_path_not_the_view(self):
        link = "https://app.notion.com/p/2fe2b43d9e62817a89a7e62193d646f1?v=2fe2b43d9e628142a8f1000cd7ad2dca&vh=2.x"
        self.assertEqual(parse_notion_id(link), "2fe2b43d-9e62-817a-89a7-e62193d646f1")

    def test_a_bare_or_dashed_id_is_taken_as_it_is(self):
        self.assertEqual(parse_notion_id("2fe2b43d9e62817a89a7e62193d646f1"), "2fe2b43d-9e62-817a-89a7-e62193d646f1")
        self.assertEqual(parse_notion_id("2FE2B43D-9E62-8121-A833-000BAA3A099D"), "2fe2b43d-9e62-8121-a833-000baa3a099d")

    def test_no_id_is_refused_with_the_reason(self):
        with self.assertRaisesRegex(ImportFailed, "No Notion id"):
            parse_notion_id("https://www.notion.so/my-tasks")


class People(unittest.TestCase):
    MEMBERS = [{"user_id": ANNA, "email": "flo@example.com", "first_name": "Florence", "display_name": "flo"},
               {"user_id": BEN, "email": "ben+knika@gmail.com", "first_name": "Knika", "display_name": "knika"}]

    def test_the_same_email_wins_whatever_the_case(self):
        self.assertEqual(match_people([{"id": "n1", "name": "Someone", "person": {"email": "FLO@example.com"}}], self.MEMBERS), {"n1": ANNA})

    def test_else_a_first_name_that_is_a_word_of_the_notion_name(self):
        self.assertEqual(match_people([{"id": "n2", "name": "Knika Munoz", "person": {"email": "k@other.org"}}], self.MEMBERS), {"n2": BEN})

    def test_two_people_who_fit_the_name_match_nobody(self):
        members = self.MEMBERS + [{"user_id": "3", "email": "x@y.z", "first_name": "Knika", "display_name": "k2"}]
        self.assertEqual(match_people([{"id": "n2", "name": "Knika Munoz", "person": {}}], members), {})

    def test_no_email_and_no_name_matches_nobody(self):
        self.assertEqual(match_people([{"id": "n3", "name": "Pierre", "person": {}}], self.MEMBERS), {})


class WorkItem(unittest.TestCase):
    def test_fields(self):
        body = work_item(page(), STATES, LABELS, {"n-flo": ANNA})
        self.assertEqual(body["name"], "Telephone system procurement")
        self.assertEqual(body["state"], STATES["In progress"])
        self.assertEqual(body["priority"], "medium")
        self.assertEqual(body["target_date"], "2026-10-30")
        self.assertEqual(body["assignees"], [ANNA])
        self.assertEqual(body["labels"], ["lbl-tpa", "lbl-exco"])
        self.assertEqual((body["external_source"], body["external_id"]), ("notion", PAGE_ID))

    def test_every_notion_status_has_a_state_and_its_group(self):
        groups = {s: g for s, (g, _) in STATUSES.items()}
        self.assertEqual(groups["Killed"], "cancelled")
        self.assertEqual(groups["On hold"], "unstarted")
        self.assertEqual(groups["For AIOS"], "backlog")
        for status in STATUSES:
            p = page(Status={"type": "status", "status": {"name": status}})
            self.assertEqual(work_item(p, STATES, LABELS, {})["state"], STATES[status])

    def test_empty_fields(self):
        p = page(**{"Task name": {"type": "title", "title": []}, "Status": {"type": "status", "status": None},
                    "Priority": {"type": "select", "select": None}, "Due date": {"type": "date", "date": None},
                    "Group": {"type": "select", "select": None}, "Reporting": {"type": "multi_select", "multi_select": []}})
        body = work_item(p, STATES, LABELS, {})
        self.assertEqual((body["name"], body["state"], body["priority"], body["target_date"], body["labels"]),
                         ("Untitled", STATES["Not started"], "none", None, []))

    def test_a_date_range_gives_its_end_and_a_time_is_cut_to_the_day(self):
        p = page(**{"Due date": {"type": "date", "date": {"start": "2026-10-01", "end": "2026-10-09T17:00:00.000+04:00"}}})
        self.assertEqual(work_item(p, STATES, LABELS, {})["target_date"], "2026-10-09")

    def test_a_long_title_is_cut_to_what_plane_takes(self):
        p = page(**{"Task name": {"type": "title", "title": [text("x" * 300)]}})
        self.assertEqual(len(work_item(p, STATES, LABELS, {})["name"]), 255)


class Html(unittest.TestCase):
    def test_text_is_escaped_and_keeps_its_marks_and_links(self):
        self.assertEqual(rich_html([text("a <b> & c", bold=True)]), "<strong>a &lt;b&gt; &amp; c</strong>")
        self.assertIn('href="https://x.example/?a=1&amp;b=2"', rich_html([text("link", href="https://x.example/?a=1&b=2")]))
        self.assertNotIn("href", rich_html([text("bad", href="javascript:alert(1)")]))

    def test_list_items_are_grouped_and_nested(self):
        blocks = [{"type": "bulleted_list_item", "bulleted_list_item": {"rich_text": [text("one")]},
                   "children": [{"type": "bulleted_list_item", "bulleted_list_item": {"rich_text": [text("inner")]}}]},
                  {"type": "bulleted_list_item", "bulleted_list_item": {"rich_text": [text("two")]}},
                  {"type": "paragraph", "paragraph": {"rich_text": [text("after")]}}]
        self.assertEqual(blocks_html(blocks), "<ul><li><p>one</p><ul><li><p>inner</p></li></ul></li><li><p>two</p></li></ul><p>after</p>")

    def test_to_dos_are_plane_task_lists_and_files_link_to_notion(self):
        blocks = [{"type": "to_do", "to_do": {"rich_text": [text("call")], "checked": True}},
                  {"type": "to_do", "to_do": {"rich_text": [], "checked": False}},
                  {"type": "image", "image": {"type": "file", "file": {"url": "https://s3.example/x"}, "caption": []}}]
        out = blocks_html(blocks, "https://www.notion.so/p")
        self.assertIn('<ul data-type="taskList"><li data-type="taskItem" data-checked="true"><p>call</p></li>'
                      '<li data-type="taskItem" data-checked="false"><p></p></li></ul>', out)
        self.assertIn('href="https://www.notion.so/p"', out)
        self.assertNotIn("s3.example", out)
        self.assertEqual(clean_html(out).count('data-type="taskItem"'), 2)     # what Plane's editor keeps

    def test_the_description_starts_with_the_template_lines(self):
        p = page(**{"Source Detail": {"type": "rich_text", "rich_text": [text("Email from ExCo")]}})
        out = description(p, "<p>body</p>", {"n-flo": ANNA}, {"3bd2b43d-9e62-818f-8aad-c2b241391479": "Phone system"})
        self.assertTrue(out.startswith("<p><strong>Template:</strong> Notion task</p>"))
        self.assertTrue(out.endswith("<p>body</p>"))
        values = label_values(out)
        self.assertEqual(values["template"], TEMPLATE_NAME)
        self.assertEqual(values["source detail"], "Email from ExCo")
        self.assertEqual(values["project"], "Phone system")
        self.assertEqual(values["meeting notes"], "")
        self.assertEqual(values["notion page"], "open in Notion")
        self.assertEqual(values["created in notion"], "2026-02-05")
        self.assertEqual(values["assigned in notion (not in plane)"], "Knika Munoz")
        self.assertNotIn("notion status", values)                    # In progress is a state of its own

    def test_a_status_plane_does_not_have_is_named(self):
        p = page(Status={"type": "status", "status": {"name": "Parked"}})
        self.assertEqual(label_values(description(p, "", {}, {}))["notion status"], "Parked (no such state in Plane: Not started)")


class Template(unittest.TestCase):
    def test_the_template_fields_are_valid_and_match_the_description(self):
        fields = clean_fields(TEMPLATE_FIELDS)
        self.assertEqual([f["label"] for f in fields], ["Source Detail", "Project", "Meeting notes"])
        self.assertFalse(any(f["required"] for f in fields))
        values = label_values(description(page(), "", {}, {}))
        self.assertTrue(all(f["label"].lower() in values for f in fields))

    def test_the_template_body_is_notions_new_task(self):
        out = clean_html(TEMPLATE_HTML)
        for part in ("<h2>Task description</h2>", "<h2>Sub-tasks</h2>", "<h2>Supporting files</h2>"):
            self.assertIn(part, out)
        self.assertEqual(out.count('data-type="taskItem" data-checked="false"'), 3)

    def test_known_options_and_the_schema(self):
        self.assertEqual(sum(1 for parent, _ in KNOWN_OPTIONS if parent == "Group"), 11)
        ds = {"properties": {"Group": {"type": "select", "select": {"options": [{"name": "New team", "color": "blue"}]}},
                             "Reporting": {"type": "multi_select", "multi_select": {"options": [{"name": "ExCo pack", "color": "purple"}]}},
                             "Status": {"type": "status", "status": {"options": [{"name": "Done"}]}}}}
        self.assertEqual(schema_options(ds), {("Group", "New team"): "blue", ("Reporting", "ExCo pack"): "purple"})


class PlaneToNotion(unittest.TestCase):
    """What a change made in Plane writes to the Notion page (notion_properties)."""
    ITEM = {"name": "Telephone system procurement", "state": "In progress", "priority": "medium", "target_date": "2026-10-30",
            "assignees": [(ANNA, "Anna")], "labels": [("Group", "TPA services"), ("Reporting", "ExCo pack")]}
    ALL = ["title", "state", "priority", "due", "assignees", "labels"]

    def props(self, fields=None, to_notion=None, from_notion=None, p=None, **item):
        return notion_properties(p or page(), {**self.ITEM, **item}, fields or self.ALL,
                                 to_notion if to_notion is not None else {ANNA: "n-flo"},
                                 from_notion if from_notion is not None else {"n-flo": ANNA})

    def test_the_fields_a_request_sets(self):
        self.assertEqual(changed_fields({"state_id": "x", "name": "y", "description_html": "<p>z</p>"}), ["title", "state"])
        self.assertEqual(changed_fields({"assignees": [], "labels": [], "target_date": None, "priority": "low"}),
                         ["priority", "due", "assignees", "labels"])
        self.assertEqual(changed_fields({"description_html": "<p>z</p>", "start_date": "2026-01-01"}), [])
        self.assertEqual(changed_fields(None), [])

    def test_nothing_is_sent_when_notion_has_it_already(self):
        self.assertEqual(self.props(), ({}, []))

    def test_only_the_fields_the_change_set_are_compared(self):
        props, _ = self.props(fields=["priority"], name="Renamed in Plane", priority="high")
        self.assertEqual(props, {"Priority": {"select": {"name": "High"}}})

    def test_title_state_priority_and_due_date(self):
        props, notes = self.props(name="New name", state="Done", priority="none", target_date=None)
        self.assertEqual(props["Task name"], {"title": [{"type": "text", "text": {"content": "New name"}}]})
        self.assertEqual(props["Status"], {"status": {"name": "Done"}})
        self.assertEqual(props["Priority"], {"select": None})
        self.assertEqual(props["Due date"], {"date": None})
        self.assertEqual(notes, [])
        props, _ = self.props(fields=["due"], target_date="2026-11-02")
        self.assertEqual(props, {"Due date": {"date": {"start": "2026-11-02"}}})

    def test_a_range_ending_on_the_same_day_is_left_alone(self):
        p = page(**{"Due date": {"type": "date", "date": {"start": "2026-10-28", "end": "2026-10-30"}}})
        self.assertEqual(self.props(fields=["due"], p=p), ({}, []))

    def test_a_state_notion_does_not_have_is_not_sent(self):
        props, notes = self.props(fields=["state"], state="Triage")
        self.assertEqual(props, {})
        self.assertEqual(notes, ["the state Triage has no Notion status"])

    def test_assignees_keep_the_notion_people_who_are_not_in_plane(self):
        props, notes = self.props(fields=["assignees"], assignees=[(BEN, "Ben")], to_notion={ANNA: "n-flo", BEN: "n-ben"})
        self.assertEqual(props, {"Assigned to": {"people": [{"id": "n-knika"}, {"id": "n-ben"}]}})
        props, notes = self.props(fields=["assignees"], assignees=[(ANNA, "Anna"), (BEN, "Ben")])
        self.assertEqual(props, {})
        self.assertEqual(notes, ["Ben is not in Notion"])

    def test_labels_by_parent(self):
        props, notes = self.props(fields=["labels"], labels=[("Group", "Legal"), ("Origin", "AI"), ("Origin", "Email")])
        self.assertEqual(props["Group"], {"select": {"name": "Legal"}})
        self.assertEqual(props["Origin"], {"select": {"name": "AI"}})
        self.assertEqual(props["Reporting"], {"multi_select": []})
        self.assertEqual(notes, ["Origin takes one option in Notion: AI was sent, not Email"])

    def test_a_property_the_page_lacks_is_skipped(self):
        p = page()
        del p["properties"]["Priority"]
        self.assertEqual(self.props(fields=["priority"], p=p, priority="high"), ({}, []))


if __name__ == "__main__":
    unittest.main()
