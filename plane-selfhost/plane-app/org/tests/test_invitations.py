"""Tests for invitations.py: an invitation is valid for 7 days (InvitationExpiry) and can be sent
again (ResendInvitation). Run against the real database, in a throw-away workspace with its own
users inside a transaction that is rolled back (the fixture is test_members.WorkspaceCase). Plane
itself is not called: plane.forward and plane.as_user are replaced, and what would have been handed
on to Plane is looked at instead."""

import json
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest import mock

import core
import invitations
from core import ApiError, Ctx, dumps
from test_members import GUEST, MEMBER, WorkspaceCase

PLANE_SAYS = (200, {"as": "Plane answered"})
COOKIE = {"Cookie": "session-id=abc123"}


class InvitationCase(WorkspaceCase):
    def invite(self, email, role, ws=None, deleted="NULL", days=0, hours=0):
        """An invitation Plane wrote `days` and `hours` ago."""
        row_id = uuid.uuid4()
        self.conn.execute(
            f"""INSERT INTO workspace_member_invites (id, email, accepted, token, role, workspace_id, created_by_id, deleted_at, created_at, updated_at)
                VALUES (%s, %s, false, %s, %s, %s, %s, {deleted}, now() - make_interval(days => %s, hours => %s), now())""",
            (row_id, email, uuid.uuid4().hex, role, (ws or self.ws)["id"], self.users["admin"], days, hours))
        return row_id

    def pending(self, who):
        handler, ctx = self.ctx_for(who, "GET", "/invitations", {})
        answer = json.loads(dumps(handler(ctx)))
        self.assertEqual(answer["valid_days"], 7)
        return answer["invitations"]

    def open_call(self, method, path, query=None, body=None, cookie="session-id=abc123; csrftoken=x", plane_says=PLANE_SAYS):
        """An endpoint that asks for no sign-in and no workspace membership, called the way server.py does."""
        for m, regex, handler, flags in core.ROUTES:
            if m == method and regex.match("/org/api" + path):
                break
        else:
            self.fail(f"no route for {method} {path}")
        self.assertIs(flags["auth"], False)                 # the invited person is not a member yet
        ctx = Ctx(self.conn, None, None, None, query or {}, body or {}, {}, cookie=cookie, host="plane.test")
        with mock.patch.object(invitations.plane, "forward", return_value=plane_says) as forward:
            try:
                return handler(ctx), forward
            except ApiError as exc:
                return exc, forward


class InvitationExpiry(InvitationCase):
    def setUp(self):
        super().setUp()
        self.fresh = self.invite(f"fresh.{self.tag}@example.invalid", MEMBER, days=6, hours=23)
        self.late = self.invite(f"late.{self.tag}@example.invalid", MEMBER, days=7, hours=1)
        self.old = self.invite(f"old.{self.tag}@example.invalid", GUEST, days=40)

    def link(self, method, invitation, slug=None, **kw):
        return self.open_call(method, "/invitations/join", {"workspace": slug or self.ws["slug"], "invitation": str(invitation)}, **kw)

    def join_path(self, invitation):
        return f"/api/workspaces/{self.ws['slug']}/invitations/{invitation}/join/"

    def assert_expired(self, result, forward):
        self.assertIsInstance(result, ApiError)
        self.assertEqual((result.code, result.extra.get("error_code")), (410, "INVITATION_EXPIRED"))
        forward.assert_not_called()                         # Plane never sees the request

    # ---- the link in the email -------------------------------------------------------------
    def test_within_seven_days_the_link_is_plane_s_business(self):
        result, forward = self.link("GET", self.fresh)
        self.assertEqual(result, PLANE_SAYS)                # Plane's status and body, unchanged
        forward.assert_called_once_with("plane.test", "GET", self.join_path(self.fresh), None, COOKIE)
        answer = {"accepted": True, "token": "t0k3n"}
        result, forward = self.link("POST", self.fresh, body=answer)
        self.assertEqual(result, PLANE_SAYS)
        forward.assert_called_once_with("plane.test", "POST", self.join_path(self.fresh), answer, COOKIE)

    def test_after_seven_days_it_can_neither_be_shown_nor_answered(self):
        for invitation in (self.late, self.old):
            self.assert_expired(*self.link("GET", invitation))
            self.assert_expired(*self.link("POST", invitation, body={"accepted": True, "token": "t0k3n"}))
            self.assert_expired(*self.link("POST", invitation, body={"accepted": False, "token": "t0k3n"}))

    def test_the_refusal_says_when_it_expired_and_what_to_do(self):
        result, _ = self.link("GET", self.old)
        day = datetime.fromisoformat(result.extra["expired_at"].isoformat()).astimezone(timezone.utc)
        self.assertAlmostEqual(day, datetime.now(timezone.utc) - timedelta(days=33), delta=timedelta(minutes=5))
        self.assertEqual(result.message, f"This invitation expired on {day.day} {day:%B %Y}. Invitations are valid for 7 days; "
                                         "ask the instance admin to send it again.")
        self.assertEqual(invitations.expired_message(datetime(2026, 12, 5, 23, 30, tzinfo=timezone(timedelta(hours=2)))),
                         "This invitation expired on 5 December 2026. Invitations are valid for 7 days; ask the instance admin to send it again.")

    def test_a_visitor_without_a_session_is_handed_on_without_one(self):
        result, forward = self.link("GET", self.fresh, cookie=None)
        forward.assert_called_once_with("plane.test", "GET", self.join_path(self.fresh), None, {})
        self.assert_expired(*self.link("GET", self.late, cookie=None))

    def test_what_is_not_a_live_invitation_of_that_workspace_is_left_to_plane(self):
        withdrawn = self.invite(f"gone.{self.tag}@example.invalid", MEMBER, deleted="now()", days=30)
        for invitation, slug in ((withdrawn, None), (uuid.uuid4(), None), (self.old, "some-other-workspace")):
            result, forward = self.link("GET", invitation, slug=slug)
            self.assertEqual(result, PLANE_SAYS, (invitation, slug))     # Plane answers 404
            self.assertEqual(forward.call_count, 1)

    def test_the_invitation_id_must_be_a_uuid(self):
        for invitation in ("", "join", "1 OR 1=1"):
            result, forward = self.link("POST", invitation)
            self.assertEqual(result.code, 400, invitation)
            forward.assert_not_called()

    # ---- the signed-in person's own invitations --------------------------------------------
    def test_their_list_leaves_the_expired_ones_out(self):
        listed = [{"id": str(i), "workspace": {"name": "W"}} for i in (self.old, self.fresh, self.late)]
        result, forward = self.open_call("GET", "/invitations/mine", plane_says=(200, listed))
        self.assertEqual(result, (200, [listed[1]]))
        forward.assert_called_once_with("plane.test", "GET", "/api/users/me/workspaces/invitations/", None, COOKIE)
        paged = {"count": 3, "results": listed}
        result, _ = self.open_call("GET", "/invitations/mine", plane_says=(200, paged))
        self.assertEqual(result, (200, {"count": 3, "results": [listed[1]]}))

    def test_what_plane_answers_otherwise_is_passed_on_as_it_is(self):
        for answer in ((401, {"detail": "Authentication credentials were not provided."}), (200, []), (200, None), (200, {"odd": 1}),
                       (200, [{"no": "id"}, "text", {"id": "not-a-uuid"}])):
            result, _ = self.open_call("GET", "/invitations/mine", plane_says=answer)
            self.assertEqual(result, answer)

    def test_accepting_from_the_list_is_all_or_nothing(self):
        chosen = {"invitations": [str(self.fresh)]}
        result, forward = self.open_call("POST", "/invitations/mine", body=chosen, plane_says=(204, None))
        self.assertEqual(result, (204, None))
        forward.assert_called_once_with("plane.test", "POST", "/api/users/me/workspaces/invitations/", chosen, COOKIE)
        result, forward = self.open_call("POST", "/invitations/mine", body={"invitations": [str(self.fresh), str(self.late)]})
        self.assert_expired(result, forward)
        self.assertEqual(result.extra["expired"], [str(self.late)])
        self.assertEqual(result.message, "An invitation you selected expired. Invitations are valid for 7 days; "
                                         "reload the page and ask the instance admin to send it again.")
        result, forward = self.open_call("POST", "/invitations/mine", body={"invitations": [str(self.old), str(self.late)]})
        self.assert_expired(result, forward)
        self.assertTrue(result.message.startswith("Some invitations you selected expired."))

    def test_a_list_plane_would_not_act_on_is_left_to_plane(self):
        withdrawn = self.invite(f"gone.{self.tag}@example.invalid", MEMBER, deleted="now()", days=30)
        for body in ({}, {"invitations": "all"}, {"invitations": ["x", None, 7]}, {"invitations": [str(withdrawn), str(uuid.uuid4())]}):
            result, forward = self.open_call("POST", "/invitations/mine", body=body)
            self.assertEqual(result, PLANE_SAYS, body)
            self.assertEqual(forward.call_args.args[3], body)

    # ---- what the admin's Members page is told ---------------------------------------------
    def test_an_admin_sees_each_pending_invitation_with_its_expiry(self):
        rows = self.pending("admin")
        self.assertEqual([(r["id"], r["expired"]) for r in rows], [(str(self.fresh), False), (str(self.late), True), (str(self.old), True)])
        self.assertEqual({(r["email"], r["role"]) for r in rows[2:]}, {(f"old.{self.tag}@example.invalid", GUEST)})
        for r in rows:                                      # newest first; expires exactly 7 days after it was sent
            self.assertEqual(datetime.fromisoformat(r["expires_at"]) - datetime.fromisoformat(r["sent_at"]), timedelta(days=7))
        self.assertEqual(self.pending("root"), rows)

    def test_only_of_this_workspace_and_not_the_withdrawn_ones(self):
        self.invite(f"elsewhere.{self.tag}@example.invalid", MEMBER, ws=self.workspace("other"))
        self.invite(f"gone.{self.tag}@example.invalid", MEMBER, deleted="now()")
        self.assertEqual({r["id"] for r in self.pending("admin")}, {str(self.fresh), str(self.late), str(self.old)})

    def test_someone_who_is_not_an_admin_is_told_nothing(self):
        self.assertEqual(self.pending("member"), [])


class ResendInvitation(InvitationCase):
    def setUp(self):
        super().setUp()
        self.address = f"new.{self.tag}@example.invalid"
        self.invited = self.invite(self.address, MEMBER)

    def live(self, email=None):
        return self.conn.execute(
            "SELECT id, email, role FROM workspace_member_invites WHERE workspace_id = %s AND email = %s AND deleted_at IS NULL",
            (self.ws["id"], email or self.address)).fetchall()

    def plane_stand_in(self, fail=None, forget=False):
        """What Plane does with the two calls, done in the test's own transaction. `fail` is the
        method Plane refuses; `forget` makes it answer the invitation without writing one."""
        calls = []

        def as_user(ctx, method, path, body=None, ok=(200, 201, 204)):
            calls.append((method, path, body))
            if method == fail:
                raise ApiError(403, "Plane refused this for your account: no")
            if method == "DELETE":
                # clock_timestamp(): now() is the same for the whole test transaction, and (email, workspace, deleted_at) is unique
                self.conn.execute("UPDATE workspace_member_invites SET deleted_at = clock_timestamp() WHERE id = %s", (path.rstrip("/").rsplit("/", 1)[1],))
            elif not forget:
                for item in body["emails"]:
                    self.invite(item["email"].strip().lower(), item["role"])
            return {"message": "Emails sent successfully"}
        return calls, as_user

    def resend(self, who, body, **plane_does):
        handler, ctx = self.ctx_for(who, "POST", "/invitations/resend", {}, body)
        calls, as_user = self.plane_stand_in(**plane_does)
        with mock.patch.object(invitations.plane, "as_user", side_effect=as_user):
            try:
                return json.loads(dumps(handler(ctx))), calls
            except ApiError as exc:
                return exc, calls

    def refused(self, who, body, code, message, error_code=None):
        result, calls = self.resend(who, body)
        self.assertIsInstance(result, ApiError, body)
        self.assertEqual((result.code, result.message), (code, message), body)
        if error_code:
            self.assertEqual(result.extra, {"error_code": error_code})
        self.assertEqual(calls, [])                         # Plane never sees a request
        self.assertEqual([r["id"] for r in self.live()], [self.invited])   # and the invitation is as it was

    # ---- sending again ---------------------------------------------------------------------
    def test_withdraws_the_invitation_and_invites_the_same_address_with_the_same_role(self):
        result, calls = self.resend("root", {"email": self.address})
        base = f"/api/workspaces/{self.ws['slug']}/invitations/"
        self.assertEqual(calls, [("DELETE", f"{base}{self.invited}/", None),
                                 ("POST", base, {"emails": [{"email": self.address, "role": MEMBER}]})])
        (fresh,) = self.live()
        self.assertNotEqual(fresh["id"], self.invited)      # a new invitation, so a new link
        self.assertEqual(result["invitation"], {"id": str(fresh["id"]), "email": self.address, "role": MEMBER})
        self.assertEqual(result["valid_days"], 7)
        self.assertEqual(result["message"], f"A new invitation was sent to {self.address}, valid for 7 days. The link in the earlier email no longer works.")

    def test_it_can_be_sent_again_and_again(self):
        first, _ = self.resend("root", {"email": self.address})
        second, calls = self.resend("root", {"email": self.address})
        self.assertEqual(calls[0][1], f"/api/workspaces/{self.ws['slug']}/invitations/{first['invitation']['id']}/")
        self.assertNotEqual(second["invitation"]["id"], first["invitation"]["id"])
        self.assertEqual(len(self.live()), 1)

    def test_the_address_is_found_however_it_is_typed(self):
        result, calls = self.resend("root", {"email": f"  NEW.{self.tag}@Example.Invalid "})
        self.assertEqual(calls[0], ("DELETE", f"/api/workspaces/{self.ws['slug']}/invitations/{self.invited}/", None))
        self.assertEqual(result["invitation"]["email"], self.address)

    def test_an_address_stored_in_capitals_is_found_as_the_page_shows_it(self):
        shown = f"Mixed.{self.tag}@Example.invalid"         # made through Plane's public API, which keeps the spelling
        mixed = self.invite(shown, GUEST)
        result, calls = self.resend("root", {"email": shown})
        self.assertEqual(calls, [("DELETE", f"/api/workspaces/{self.ws['slug']}/invitations/{mixed}/", None),
                                 ("POST", f"/api/workspaces/{self.ws['slug']}/invitations/", {"emails": [{"email": shown, "role": GUEST}]})])
        self.assertEqual(result["invitation"]["email"], shown.lower())

    def test_an_expired_invitation_is_renewed_by_sending_it_again(self):
        old = f"old.{self.tag}@example.invalid"
        self.invite(old, GUEST, days=30)
        self.assertEqual([i["expired"] for i in self.pending("admin") if i["email"] == old], [True])
        result, _ = self.resend("root", {"email": old})
        (now,) = [i for i in self.pending("admin") if i["email"] == old]
        self.assertEqual((now["id"], now["expired"]), (result["invitation"]["id"], False))

    # ---- refused before Plane is asked -----------------------------------------------------
    def test_only_the_instance_admin(self):
        for who in ("admin", "member"):                    # a workspace admin too: the Members page is the instance admin's
            self.refused(who, {"email": self.address}, 403, "Only the instance admin can send an invitation again.",
                         "WORKSPACE_SETTINGS_INSTANCE_ADMIN_ONLY")

    def test_the_address_is_required_and_must_be_text(self):
        self.refused("root", {}, 400, "email is required")
        self.refused("root", {"email": "   "}, 400, "email is required")
        self.refused("root", {"email": ["a@b.c"]}, 400, "email must be text")

    def test_there_must_be_a_pending_invitation_in_this_workspace(self):
        other = f"other.{self.tag}@example.invalid"
        self.invite(other, MEMBER, ws=self.workspace("other"))           # invited to another workspace
        gone = f"gone.{self.tag}@example.invalid"
        self.invite(gone, MEMBER, deleted="now()")                       # withdrawn
        for email in (other, gone, f"nobody.{self.tag}@example.invalid"):
            self.refused("root", {"email": email}, 404, f"There is no pending invitation for {email} in this workspace", "INVITATION_NOT_FOUND")

    def test_somebody_who_is_a_member_by_now_is_not_invited_again(self):
        self.conn.execute("UPDATE users SET email = %s WHERE id = %s", (self.address, self.users["member"]))
        self.refused("root", {"email": self.address}, 400,
                     f"{self.address} is already a member of this workspace; remove the invitation instead", "ALREADY_A_MEMBER")

    # ---- when Plane does not do its part ---------------------------------------------------
    def test_if_plane_does_not_withdraw_nothing_else_is_asked(self):
        result, calls = self.resend("root", {"email": self.address}, fail="DELETE")
        self.assertEqual((result.code, result.message), (403, "Plane refused this for your account: no"))
        self.assertEqual([c[0] for c in calls], ["DELETE"])
        self.assertEqual([r["id"] for r in self.live()], [self.invited])

    def test_if_plane_withdraws_but_does_not_invite_the_answer_says_so(self):
        result, calls = self.resend("root", {"email": self.address}, fail="POST")
        self.assertEqual(result.code, 403)
        self.assertEqual(result.message, f"The earlier invitation to {self.address} was withdrawn, but the new one was not sent "
                                         f"(Plane refused this for your account: no). Invite {self.address} again with Add member.")
        self.assertEqual(result.extra, {"error_code": "INVITATION_WITHDRAWN_NOT_SENT"})

    def test_plane_saying_yes_without_making_an_invitation_is_not_believed(self):
        result, calls = self.resend("root", {"email": self.address}, forget=True)
        self.assertEqual((result.code, result.extra), (502, {"error_code": "INVITATION_WITHDRAWN_NOT_SENT"}))
        self.assertEqual(result.message, f"The earlier invitation to {self.address} was withdrawn, but Plane did not make a new one. "
                                         f"Invite {self.address} again with Add member.")


if __name__ == "__main__":
    unittest.main()
