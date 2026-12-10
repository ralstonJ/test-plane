"""Unit tests for the Notion webhook's rules, which need no database and no network (notionhook.py)."""

import hashlib
import hmac
import unittest

from notionhook import MAX_TRIES, authors_of, decide, event_parts, link_of, only_from, refused, retry_at_minutes, signature_ok

TOKEN = "secret_test_verification_token"
PAGE = "2fe2b43d-9e62-8145-b3b1-db410196c3cf"
DS, DB = "2fe2b43d-9e62-8121-a833-000baa3a099d", "2fe2b43d-9e62-817a-89a7-e62193d646f1"


def signed(body, token=TOKEN):
    return "sha256=" + hmac.new(token.encode(), body, hashlib.sha256).hexdigest()


class Signature(unittest.TestCase):
    BODY = b'{"id":"1","type":"page.created"}'

    def test_notions_signature_is_accepted(self):
        self.assertTrue(signature_ok(TOKEN, self.BODY, signed(self.BODY)))

    def test_another_key_a_changed_body_or_no_header_is_refused(self):
        self.assertFalse(signature_ok(TOKEN, self.BODY, signed(self.BODY, "secret_other")))
        self.assertFalse(signature_ok(TOKEN, self.BODY + b" ", signed(self.BODY)))
        self.assertFalse(signature_ok(TOKEN, self.BODY, None))
        self.assertFalse(signature_ok(TOKEN, self.BODY, signed(self.BODY)[7:]))       # without "sha256="
        self.assertFalse(signature_ok(None, self.BODY, signed(self.BODY)))


class Events(unittest.TestCase):
    def test_a_page_event_names_its_page(self):
        ev = {"id": "367cba44-b6f3-4c92-81e7-6a2e9659efd4", "type": "page.properties_updated",
              "entity": {"id": PAGE.replace("-", ""), "type": "page"}, "data": {"parent": {"id": DS, "type": "database"}}}
        self.assertEqual(event_parts(ev), ("367cba44-b6f3-4c92-81e7-6a2e9659efd4", "page.properties_updated", PAGE))

    def test_other_events_have_no_page(self):
        ev = {"id": "367cba44-b6f3-4c92-81e7-6a2e9659efd4", "type": "comment.created", "entity": {"id": PAGE, "type": "comment"}}
        self.assertEqual(event_parts(ev)[2], None)
        ev = {"id": "367cba44-b6f3-4c92-81e7-6a2e9659efd4", "type": "data_source.schema_updated", "entity": {"id": DS, "type": "data_source"}}
        self.assertEqual(event_parts(ev)[2], None)

    def test_what_is_not_an_event(self):
        self.assertEqual(event_parts({"type": "page.created"}), (None, None, None))
        self.assertEqual(event_parts({"id": "not an id", "type": "page.created"}), (None, None, None))
        self.assertEqual(event_parts([]), (None, None, None))


class Echo(unittest.TestCase):
    BOT = "bot-1"

    def test_the_authors_of_an_event(self):
        self.assertEqual(authors_of({"authors": [{"id": "p-1", "type": "person"}, {"id": self.BOT, "type": "bot"}]}), ["p-1", self.BOT])
        self.assertEqual(authors_of({"authors": "nobody"}), [])
        self.assertEqual(authors_of({}), [])

    def test_only_plane_s_own_changes_are_not_read_back(self):
        self.assertTrue(only_from([[self.BOT], [self.BOT]], self.BOT))
        self.assertFalse(only_from([[self.BOT], ["p-1"]], self.BOT))        # a person edited too
        self.assertFalse(only_from([[self.BOT, "p-1"]], self.BOT))
        self.assertFalse(only_from([[]], self.BOT))                          # no authors named: read it
        self.assertFalse(only_from([None], self.BOT))                        # an event from before authors were kept
        self.assertFalse(only_from([[self.BOT]], None))

    def test_a_refusal_is_not_tried_again(self):
        self.assertTrue(refused("Notion answered 400 to PATCH /pages/x: Invalid status option."))
        self.assertTrue(refused("Notion answered 403 to PATCH /pages/x: Insufficient permissions"))
        self.assertFalse(refused("Notion answered 502 to PATCH /pages/x: bad gateway"))
        self.assertFalse(refused("Notion is not reachable: timed out"))


class Rules(unittest.TestCase):
    LINKS = [{"data_source_id": DS, "database_id": DB, "project_id": "p"}]

    def test_the_link_is_found_by_data_source_or_database(self):
        self.assertIs(link_of({"parent": {"type": "data_source_id", "data_source_id": DS, "database_id": DB}}, self.LINKS), self.LINKS[0])
        self.assertIs(link_of({"parent": {"type": "database_id", "database_id": DB}}, self.LINKS), self.LINKS[0])
        self.assertIsNone(link_of({"parent": {"type": "workspace", "workspace": True}}, self.LINKS))

    def test_what_is_done_with_a_page(self):
        self.assertEqual(decide(True, False, False), "sync")       # new in a linked database
        self.assertEqual(decide(True, False, True), "sync")        # changed
        self.assertEqual(decide(True, True, True), "delete")       # in Notion's trash
        self.assertEqual(decide(False, False, True), "delete")     # moved out of the database
        self.assertEqual(decide(True, True, False), "ignore")
        self.assertEqual(decide(False, False, False), "ignore")    # another page the integration can see

    def test_tries(self):
        self.assertEqual([retry_at_minutes(n) for n in range(1, MAX_TRIES + 1)], [1, 5, 30, 120, None])


if __name__ == "__main__":
    unittest.main()
