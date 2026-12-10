"""Workspace invitations: the 7 days an invitation is valid for, and sending one again.

Plane's invitations never expire, and Plane cannot send one again. Both are company rules added
here, in front of Plane's own endpoints where the proxy (Caddyfile) sends them, and next to them.

An invitation is valid for VALID_DAYS days from the moment Plane wrote it (created_at). After that
it cannot be accepted, by either of Plane's two ways of accepting one:

  GET, POST /org/api/invitations/join?workspace=<slug>&invitation=<id>
        was /api/workspaces/<slug>/invitations/<id>/join/: the page the link in the email opens
        (GET shows the invitation, POST answers it). Expired: 410, and Plane's page then says the
        link is not active anymore; apps.js adds the reason.
  GET, POST /org/api/invitations/mine
        was /api/users/me/workspaces/invitations/: the signed-in person's own invitations (Plane's
        /invitations page and its onboarding). GET leaves the expired ones out, POST refuses them.

These four are called by people who are not members of the workspace yet (the first even without
a session), so they take no workspace membership: they only look at the invitation's age and hand
everything else on to Plane as it came, with the caller's session cookie.

  GET  /org/api/invitations?workspace=<slug>          the pending invitations with their expiry, for the admin's
                                                      Members settings page (apps.js shows "Expired" / "Expires in N days")
  POST /org/api/invitations/resend?workspace=<slug>   {"email"}: the "Resend invite" button on that page; only the
                                                      instance admin, whose page it is (wssettings.py)

Plane can invite somebody and withdraw an invitation, but it cannot send one again: inviting an
address that already has a pending invitation answers "Emails sent successfully" and sends nothing.
Resending does what an admin would do by hand, through Plane's own API and as the caller: withdraw
the pending invitation, then invite the same address with the same role. Plane writes the new
invitation and queues the email, so the link in the earlier email stops working, the new invitation
has a new id, and its 7 days start again. It is also how an expired invitation is renewed.

The expired invitation itself is left alone (nothing is written to Plane's table): the admin sees
it as "Expired" and resends or removes it.
"""

import uuid
from datetime import timezone
from urllib.parse import quote

import plane
import planelog
from core import ApiError, as_text, as_uuid, route, workspace_by_slug

VALID_DAYS = 7
EXPIRES_AT = f"i.created_at + make_interval(days => {VALID_DAYS})"     # SQL, for a workspace_member_invites row named i
MINE = "/api/users/me/workspaces/invitations/"


def expired_message(expires_at):
    day = expires_at.astimezone(timezone.utc)
    return (f"This invitation expired on {day.day} {day:%B %Y}. Invitations are valid for {VALID_DAYS} days; "
            "ask the instance admin to send it again.")


def caller(ctx):
    """What identifies the caller to Plane: their session cookie, when they have one."""
    sid = plane.session_cookie(ctx.cookie)
    return {"Cookie": f"session-id={sid}"} if sid else {}


def uuids(values):
    """The well-formed ids in a list from outside; Plane deals with the others."""
    found = []
    for value in values if isinstance(values, list) else []:
        try:
            found.append(uuid.UUID(str(value)))
        except (ValueError, TypeError):
            pass
    return found


def expired_among(conn, ids):
    """Which of these invitations (by primary key) are past their 7 days, as strings."""
    if not ids:
        return set()
    rows = conn.execute(
        f"SELECT i.id FROM workspace_member_invites i WHERE i.id = ANY(%s) AND i.deleted_at IS NULL AND {EXPIRES_AT} <= now()",
        (ids,)).fetchall()
    return {str(row["id"]) for row in rows}


# --------------------------------------------------------------------------- the link in the email

def join(ctx, method):
    invitation_id = as_uuid(ctx.query.get("invitation"), "invitation", required=True)
    slug = ctx.query.get("workspace") or ""
    late = ctx.conn.execute(
        f"""SELECT {EXPIRES_AT} AS expires_at
              FROM workspace_member_invites i JOIN workspaces w ON w.id = i.workspace_id
             WHERE i.id = %s AND w.slug = %s AND i.deleted_at IS NULL AND {EXPIRES_AT} <= now()""",
        (invitation_id, slug)).fetchone()
    if late:
        raise ApiError(410, expired_message(late["expires_at"]), error_code="INVITATION_EXPIRED", expired_at=late["expires_at"])
    target = f"/api/workspaces/{quote(slug, safe='')}/invitations/{invitation_id}/join/"
    if method != "POST":
        return plane.forward(ctx.host, method, target, None, caller(ctx))
    ws = workspace_by_slug(ctx.conn, slug)             # the answer (joined, declined) goes to the audit log
    answer = lambda: plane.forward(ctx.host, "POST", target, ctx.body, caller(ctx))
    return planelog.workspace(ctx, ws["id"], answer) if ws else answer()


@route("GET", "/invitations/join", auth=False)
def show_invitation(ctx):
    return join(ctx, "GET")


@route("POST", "/invitations/join", write=True, auth=False)
def answer_invitation(ctx):
    """{"accepted": true | false, "token"}: Plane checks the token and that the caller is the invited person."""
    return join(ctx, "POST")


# --------------------------------------------------------------------------- the signed-in person's own invitations

@route("GET", "/invitations/mine", auth=False)
def my_invitations(ctx):
    """Plane's list, without the invitations that have expired."""
    status, payload = plane.forward(ctx.host, "GET", MINE, None, caller(ctx))
    items = payload.get("results") if isinstance(payload, dict) else payload
    if status != 200 or not isinstance(items, list):
        return status, payload
    late = expired_among(ctx.conn, uuids([item.get("id") for item in items if isinstance(item, dict)]))
    keep = [item for item in items if not (isinstance(item, dict) and str(item.get("id")) in late)]
    return status, ({**payload, "results": keep} if isinstance(payload, dict) else keep)


@route("POST", "/invitations/mine", write=True, auth=False)
def accept_my_invitations(ctx):
    """{"invitations": [id, ...]}: all of them or none, so nobody joins fewer workspaces than they chose without being told."""
    late = expired_among(ctx.conn, uuids(ctx.body.get("invitations")))
    if late:
        raise ApiError(410, f"{'An invitation' if len(late) == 1 else 'Some invitations'} you selected expired. Invitations are valid for "
                            f"{VALID_DAYS} days; reload the page and ask the instance admin to send it again.",
                       error_code="INVITATION_EXPIRED", expired=sorted(late))
    ids = uuids(ctx.body.get("invitations"))
    spaces = [r["workspace_id"] for r in ctx.conn.execute(
        "SELECT DISTINCT workspace_id FROM workspace_member_invites WHERE id = ANY(%s) AND deleted_at IS NULL", (ids,)).fetchall()] if ids else []
    call = lambda: plane.forward(ctx.host, "POST", MINE, ctx.body, caller(ctx))
    for workspace_id in spaces[1:]:                    # each workspace joined gets its audit row
        call = (lambda inner, w: lambda: planelog.workspace(ctx, w, inner))(call, workspace_id)
    return planelog.workspace(ctx, spaces[0], call) if spaces else call()


# --------------------------------------------------------------------------- for the admin's Members settings page

@route("GET", "/invitations")
def pending(ctx):
    """{"valid_days", "invitations": [{id, email, role, sent_at, expires_at, expired}]}, newest first.
    Only workspace admins see invitations in Plane, so everybody else gets an empty list."""
    if not ctx.is_admin:
        return {"valid_days": VALID_DAYS, "invitations": []}
    rows = ctx.conn.execute(
        f"""SELECT i.id, i.email, i.role, i.created_at AS sent_at, {EXPIRES_AT} AS expires_at, {EXPIRES_AT} <= now() AS expired
              FROM workspace_member_invites i
             WHERE i.workspace_id = %s AND i.deleted_at IS NULL
             ORDER BY i.created_at DESC, i.id""", (ctx.ws_id,)).fetchall()
    return {"valid_days": VALID_DAYS, "invitations": rows}


@route("POST", "/invitations/resend", write=True)
def resend_invitation(ctx):
    """{"email": the address of a pending invitation of this workspace}."""
    ctx.require_instance_admin("send an invitation again")
    given = as_text(ctx.body.get("email"), "email", required=True)
    email = given.lower()                  # how Plane's page stores it; `given` covers one made through Plane's public API
    # Both lookups are by Plane's own unique indexes: (email, workspace_id) of the live invitations,
    # users.email, and (workspace_id, member_id) of the live memberships.
    invitation = ctx.conn.execute(
        """SELECT i.id, i.email, i.role,
                  EXISTS (SELECT 1 FROM users u JOIN workspace_members wm ON wm.member_id = u.id
                           WHERE u.email = lower(i.email) AND wm.workspace_id = i.workspace_id
                             AND wm.is_active AND wm.deleted_at IS NULL) AS already_member
             FROM workspace_member_invites i
            WHERE i.workspace_id = %s AND i.email IN (%s, %s) AND i.deleted_at IS NULL
            ORDER BY i.created_at DESC LIMIT 1""", (ctx.ws_id, email, given)).fetchone()
    if not invitation:
        raise ApiError(404, f"There is no pending invitation for {email} in this workspace", error_code="INVITATION_NOT_FOUND")
    if invitation["already_member"]:
        # Plane would refuse the new invitation ("Some users are already member of workspace"),
        # and the old one would be gone by then.
        raise ApiError(400, f"{invitation['email']} is already a member of this workspace; remove the invitation instead",
                       error_code="ALREADY_A_MEMBER")
    base = f"/api/workspaces/{quote(ctx.ws['slug'], safe='')}/invitations/"
    before = planelog.workspace_state(ctx.conn, ctx.ws_id)
    plane.as_user(ctx, "DELETE", f"{base}{invitation['id']}/")
    try:
        plane.as_user(ctx, "POST", base, {"emails": [{"email": invitation["email"], "role": invitation["role"]}]})
    except ApiError as exc:
        raise ApiError(exc.code, f"The earlier invitation to {invitation['email']} was withdrawn, but the new one was not sent "
                                 f"({exc.message}). Invite {invitation['email']} again with Add member.",
                       error_code="INVITATION_WITHDRAWN_NOT_SENT")
    # Plane answers 200 even when it wrote nothing, so look for the invitation it should have made.
    fresh = ctx.conn.execute(
        "SELECT id, email, role FROM workspace_member_invites WHERE workspace_id = %s AND email = %s AND deleted_at IS NULL AND id <> %s",
        (ctx.ws_id, invitation["email"].strip().lower(), invitation["id"])).fetchone()
    if not fresh:
        raise ApiError(502, f"The earlier invitation to {invitation['email']} was withdrawn, but Plane did not make a new one. "
                            f"Invite {invitation['email']} again with Add member.", error_code="INVITATION_WITHDRAWN_NOT_SENT")
    planelog.write(ctx, ctx.ws_id, planelog.workspace_changes(ctx.conn, before, planelog.workspace_state(ctx.conn, ctx.ws_id), ctx.user_id))
    return {"invitation": fresh, "valid_days": VALID_DAYS,
            "message": f"A new invitation was sent to {fresh['email']}, valid for {VALID_DAYS} days. The link in the earlier email no longer works."}
