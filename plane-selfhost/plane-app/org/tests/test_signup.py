"""Tests for signup.py: an address gets past the email step only when it is in a workspace or has an
invitation that can still be accepted. Run against the real database inside a transaction that
is rolled back (the fixture is test_invitations.InvitationCase). Plane itself is not called:
plane.forward is replaced, and what would have been handed on to Plane is looked at instead. God
mode's authentication switches (instance_configurations rows) are set per case, inside the same
transaction: passwords on unless a case says otherwise, so that Plane's answer comes back as it is."""

import os
from unittest import mock

import core
import signup
import workspaces
from core import ApiError, Ctx
from test_invitations import InvitationCase
from test_members import MEMBER

NEW = (200, {"existing": False, "status": "CREDENTIAL"})
ACCOUNT = (200, {"existing": True, "status": "CREDENTIAL"})
NEW_BY_CODE = (200, {"existing": False, "status": "MAGIC_CODE"})      # Plane's own answer for a new address when codes are on
CODE = (200, {"existing": True, "status": "MAGIC_CODE"})
SMTP = {"EMAIL_HOST": "smtp.test"}


class SignUpByInvitation(InvitationCase):
    def setUp(self):
        super().setUp()
        self.here = workspaces.existing(self.conn)
        self.address = f"new.{self.tag}@example.invalid"
        self.configure(ENABLE_EMAIL_PASSWORD="1", ENABLE_MAGIC_LINK_LOGIN="1", **SMTP)

    def configure(self, **switches):
        """God mode's switches (instance_configurations rows), for this transaction."""
        for key, value in switches.items():
            self.conn.execute(
                """INSERT INTO instance_configurations (id, created_at, updated_at, key, value, category, is_encrypted)
                   VALUES (gen_random_uuid(), now(), now(), %s, %s, 'AUTHENTICATION', false)
                   ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", (key, value))

    def check(self, email, plane_says=NEW, limit=None, cookie=None, me=401, headers=None):
        """The email step, called the way server.py does. `me` is what Plane answers to "who am I?"."""
        for m, regex, handler, flags in core.ROUTES:
            if m == "POST" and regex.match("/org/api/signup/email-check"):
                break
        else:
            self.fail("no route for the email step")
        self.assertIs(flags["auth"], False)                 # the person has no account yet
        sent = {**({"Cookie": cookie} if cookie else {}), **(headers or {})}
        ctx = Ctx(self.conn, None, None, None, {}, {"email": email}, {}, cookie=cookie, host="plane.test", headers=sent)
        answer = lambda host, method, path, body, headers: (me, None) if path == "/api/users/me/" else plane_says
        with mock.patch.object(workspaces, "LIMIT", self.here if limit is None else limit), \
                mock.patch.object(signup.plane, "forward", side_effect=answer) as forward:
            try:
                return handler(ctx), forward
            except ApiError as exc:
                return exc, forward

    def assert_refused(self, result, reason_code):
        self.assertIsInstance(result, ApiError)
        self.assertEqual(result.code, 400)
        self.assertEqual((result.extra["error_code"], result.extra["error_message"]), (5015, "SIGNUP_DISABLED"))   # Plane's banner
        self.assertEqual(result.extra["reason_code"], reason_code)

    def email_of(self, name):
        return f"{name}.{self.tag}@example.invalid"

    def sign_in(self, name, **kw):
        """The email step for somebody who has an account."""
        return self.check(self.email_of(name), plane_says=ACCOUNT, **kw)

    def test_a_new_address_nobody_invited_is_refused_at_the_email_step(self):
        result, forward = self.check(self.address)
        self.assert_refused(result, "INVITATION_REQUIRED")
        self.assertIn(f"{self.address} has not been invited", result.message)
        self.assertIn("ask the instance admin to invite this address", result.message)
        forward.assert_called_once_with("plane.test", "POST", "/auth/email-check/", {"email": self.address}, {})

    def test_an_invited_address_goes_on_to_sign_up(self):
        self.invite(self.address, MEMBER, days=6, hours=23)
        result, _ = self.check(self.address)
        self.assertEqual(result, NEW)                       # Plane's answer, unchanged: the page goes to the password step

    def test_the_address_is_matched_as_plane_stores_it(self):
        self.invite(self.address, MEMBER)
        self.assertEqual(self.check("  " + self.address.upper() + " ")[0], NEW)

    def test_an_invitation_older_than_seven_days_does_not_count_and_the_reason_says_so(self):
        self.invite(self.address, MEMBER, days=7, hours=1)
        result, _ = self.check(self.address)
        self.assert_refused(result, "INVITATION_EXPIRED")
        self.assertIn(f"The invitation for {self.address} expired on ", result.message)
        self.assertIn("ask the instance admin to send it again", result.message)
        self.invite(self.address, MEMBER, ws=self.workspace("other"))          # sent again, or invited elsewhere
        self.assertEqual(self.check(self.address)[0], NEW)

    def test_a_withdrawn_invitation_is_no_invitation(self):
        self.invite(self.address, MEMBER, deleted="now()")
        self.assert_refused(self.check(self.address)[0], "INVITATION_REQUIRED")

    def test_a_member_of_a_workspace_and_an_instance_admin_sign_in(self):
        for name in ("member", "admin", "root"):
            result, forward = self.sign_in(name)
            self.assertEqual(result, ACCOUNT, name)         # Plane's answer, unchanged: the page goes to the password step
            self.assertEqual(forward.call_count, 1)
        self.user("operator")
        self.instance_admin("operator")                     # the instance admin, whatever workspace they are in
        self.assertEqual(self.sign_in("operator")[0], ACCOUNT)

    def test_an_account_that_is_in_no_workspace_stops_at_the_email_step(self):
        self.user("stray")                                  # signed up once, was never invited
        result, _ = self.sign_in("stray")
        self.assert_refused(result, "NOT_A_MEMBER")
        self.assertIn(f"{self.email_of('stray')} has an account, but it is not a member of the workspace", result.message)
        self.join("stray", MEMBER, ws=self.workspace("other"))
        self.assertEqual(self.sign_in("stray")[0], ACCOUNT)                  # a member of any workspace of the installation

    def test_a_removed_member_stops_there_too_and_is_told_so(self):
        self.user("gone")
        self.join("gone", MEMBER, active=False)             # Plane's "Remove" on the Members page
        result, _ = self.sign_in("gone")
        self.assert_refused(result, "NOT_A_MEMBER_ANY_MORE")
        self.assertIn("is no longer a member of the workspace", result.message)
        self.assertIn("invite this address again", result.message)

    def test_an_account_with_an_invitation_signs_in_to_accept_it(self):
        self.user("stray")
        self.user("gone")
        self.join("gone", MEMBER, active=False)
        self.invite(self.email_of("stray"), MEMBER)
        self.invite(self.email_of("gone"), MEMBER, days=6)
        self.assertEqual(self.sign_in("stray")[0], ACCOUNT)
        self.assertEqual(self.sign_in("gone")[0], ACCOUNT)

    def test_an_account_whose_invitation_expired_is_told_that(self):
        self.user("stray")
        self.invite(self.email_of("stray"), MEMBER, days=8)
        result, _ = self.sign_in("stray")
        self.assert_refused(result, "INVITATION_EXPIRED")
        self.assertIn(f"The invitation for {self.email_of('stray')} expired on ", result.message)

    def test_plane_s_own_refusals_are_passed_on(self):
        for plane_says in ((400, {"error_code": 5005, "error_message": "INVALID_EMAIL"}), (429, {"error_code": 5900}), (500, None)):
            self.assertEqual(self.check("x", plane_says=plane_says)[0], plane_says)

    def test_the_rule_holds_before_the_first_workspace_and_without_a_limit_too(self):
        """Workspaces are created in God mode only (workspaces.py), so a stranger has nothing to sign up for even then."""
        for limit in (self.here + 1, 0):
            self.assert_refused(self.check(self.address, limit=limit)[0], "INVITATION_REQUIRED")
        self.user("stray")
        for limit in (self.here + 1, 0):
            self.assert_refused(self.sign_in("stray", limit=limit)[0], "NOT_A_MEMBER")

    def test_somebody_who_is_signed_in_is_asking_about_an_email_change(self):
        result, forward = self.check(self.address, cookie="session-id=abc123; csrftoken=x", me=200)
        self.assertEqual(result, NEW)
        self.assertEqual([c.args[2] for c in forward.call_args_list], ["/auth/email-check/", "/api/users/me/"])
        stale, _ = self.check(self.address, cookie="session-id=gone; csrftoken=x", me=401)
        self.assert_refused(stale, "INVITATION_REQUIRED")   # a cookie Plane no longer knows is nobody
        self.user("stray")                                  # ... and may ask about an address that is taken
        self.assertEqual(self.sign_in("stray", cookie="session-id=abc123; csrftoken=x", me=200)[0], ACCOUNT)

    def test_with_codes_only_an_account_that_has_a_password_is_sent_to_the_code_not_the_password_form(self):
        """Plane's email step answers CREDENTIAL for an account that has a password whatever the switches say,
        and then refuses the password (EMAIL_PASSWORD_AUTHENTICATION_DISABLED): on 2026-12-08 the instance admin,
        who set one in the setup form, could not sign in to the web app."""
        self.configure(ENABLE_EMAIL_PASSWORD="0", ENABLE_MAGIC_LINK_LOGIN="1", **SMTP)
        for name in ("member", "admin", "root"):
            result, forward = self.sign_in(name)
            self.assertEqual(result, CODE, name)
            self.assertEqual(forward.call_count, 1)             # Plane is asked once; the answer is corrected here
        self.user("operator")
        self.instance_admin("operator")
        self.assertEqual(self.sign_in("operator")[0], CODE)
        self.assertEqual(self.sign_in("member", cookie="session-id=abc123; csrftoken=x", me=200)[0], CODE)   # signed in or not
        self.invite(self.address, MEMBER)
        self.assertEqual(self.check(self.address, plane_says=NEW_BY_CODE)[0], NEW_BY_CODE)    # a new address: Plane says code itself
        self.user("stray")                                  # the rule itself is unchanged
        self.assert_refused(self.sign_in("stray")[0], "NOT_A_MEMBER")
        self.assertEqual(self.check("x", plane_says=(429, {"error_code": 5900}))[0], (429, {"error_code": 5900}))

    def test_with_passwords_on_or_codes_off_plane_s_answer_is_passed_on_as_it_is(self):
        """Plane's own choice stands unless codes are the only way in: passwords on, codes off, or no mail host
        (with nothing in the environment either, which mail.settings would fall back to)."""
        self.invite(self.address, MEMBER)
        for switches in ({"ENABLE_EMAIL_PASSWORD": "1", "ENABLE_MAGIC_LINK_LOGIN": "1", **SMTP},
                         {"ENABLE_EMAIL_PASSWORD": "0", "ENABLE_MAGIC_LINK_LOGIN": "0", **SMTP},
                         {"ENABLE_EMAIL_PASSWORD": "0", "ENABLE_MAGIC_LINK_LOGIN": "1", "EMAIL_HOST": ""}):
            self.configure(**switches)
            with mock.patch.dict(os.environ, {"EMAIL_HOST": ""}):
                self.assertEqual(self.sign_in("member")[0], ACCOUNT, switches)
                self.assertEqual(self.check(self.address, plane_says=NEW_BY_CODE)[0], NEW_BY_CODE, switches)

    def test_what_plane_needs_to_know_the_caller_is_handed_on(self):
        sent = {"X-CSRFToken": "x", "X-Forwarded-For": "203.0.113.9", "Origin": "http://plane.test", "Accept-Language": "en"}
        _, forward = self.check(self.address, plane_says=ACCOUNT, cookie="session-id=abc123; csrftoken=x", headers=sent)
        handed = forward.call_args_list[0].args[4]
        self.assertEqual(handed, {"Cookie": "session-id=abc123; csrftoken=x", "X-CSRFToken": "x", "Origin": "http://plane.test",
                                  "X-Forwarded-For": "203.0.113.9"})          # Plane's rate limit is per client address
