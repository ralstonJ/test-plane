"""The in-app inbox: org-api tells a person once about each event that concerns them.

  GET   /org/api/notifications?unread=1&limit=     my inbox, newest first, with the unread count
  POST  /org/api/notifications/read                {"ids": [...]} or {"all": true}
  GET   /org/api/notifications/prefs               my channel and the kinds I switched off
  PATCH /org/api/notifications/prefs               {"channel": "in_app|email|both", "muted": ["due_tomorrow", ...]}

Plane has its own notifications (assignment, mentions and comments made by people in Plane's
screens); this inbox covers what the customer's list asks for, including what Plane never tells
anyone (changes made by the system user, deadlines, the org chart). Each person chooses
in-app, email or both; the choice is stored with every notification, but no email is sent yet.
"""

from psycopg.types.json import Jsonb

from core import ApiError, as_uuid, route

# kind -> (label on the preferences form, what triggers it)
KINDS = {
    "assigned": ("Assigned to me", "A ticket gets you as its owner."),
    "reassigned": ("Reassigned", "A ticket you own goes to someone else, or someone else's ticket comes to you."),
    "due_tomorrow": ("Due tomorrow", "An open ticket of yours has its deadline tomorrow."),
    "overdue": ("Overdue", "An open ticket of yours is past its deadline."),
    "mentioned": ("Mentioned", "Someone mentions you in a comment on a ticket."),
    "done": ("My ticket done", "A ticket you created is Done."),
    "manager_changed": ("My manager changed", "The org chart gives you another manager."),
    "escalated": ("Escalation", "An overdue ticket is escalated to you as team lead or as the role above."),
    "queue": ("New in my team's queue", "A ticket without an owner lands in the queue of a team you lead."),
}
CHANNELS = ("in_app", "email", "both")


def prefs_of(conn, workspace_id, user_id):
    row = conn.execute("SELECT channel, muted FROM custom_notification_pref WHERE workspace_id = %s AND user_id = %s",
                       (workspace_id, user_id)).fetchone()
    return {"channel": row["channel"] if row else "in_app", "muted": [k for k in (row["muted"] if row else []) if k in KINDS]}


def send(conn, workspace_id, user_id, kind, title, body=None, issue_id=None, link=None, dedupe=None):
    """Put one notification in a person's inbox, unless they switched that kind off or were told
    already (same dedupe key). Returns True when a row was written."""
    if user_id is None or kind not in KINDS:
        return False
    prefs = prefs_of(conn, workspace_id, user_id)
    if kind in prefs["muted"]:
        return False
    row = conn.execute(
        """INSERT INTO custom_notification (workspace_id, user_id, kind, title, body, issue_id, link, dedupe_key, channel)
           VALUES (%s, %s, %s, %s, %s, %s, %s, coalesce(%s, gen_random_uuid()::text), %s)
           ON CONFLICT (workspace_id, user_id, dedupe_key) DO NOTHING RETURNING id""",
        (workspace_id, user_id, kind, title[:300], (body or None) and body[:2000], issue_id, link, dedupe, prefs["channel"])).fetchone()
    return row is not None


def unread_count(conn, workspace_id, user_id):
    return conn.execute("SELECT count(*) AS n FROM custom_notification WHERE workspace_id = %s AND user_id = %s AND read_at IS NULL",
                        (workspace_id, user_id)).fetchone()["n"]


def inbox(conn, workspace_id, user_id, unread=False, limit=50):
    rows = conn.execute(
        f"""SELECT n.id, n.kind, n.title, n.body, n.issue_id, n.link, n.channel, n.created_at, n.read_at,
                   CASE WHEN i.id IS NOT NULL THEN 'TSK-' || i.sequence_id END AS task_key
              FROM custom_notification n
              LEFT JOIN issues i ON i.id = n.issue_id AND i.project_id IN (
                  SELECT p.id FROM projects p WHERE p.workspace_id = n.workspace_id AND p.identifier = 'TSK' AND p.deleted_at IS NULL)
             WHERE n.workspace_id = %s AND n.user_id = %s {'AND n.read_at IS NULL' if unread else ''}
             ORDER BY n.created_at DESC LIMIT %s""", (workspace_id, user_id, max(1, min(int(limit), 200)))).fetchall()
    for r in rows:
        r["kind_label"] = KINDS.get(r["kind"], (r["kind"],))[0]
    return rows


@route("GET", "/notifications")
def get_inbox(ctx):
    try:
        limit = int(ctx.query.get("limit") or 50)
    except ValueError:
        raise ApiError(400, "limit must be a number")
    return {"unread": unread_count(ctx.conn, ctx.ws_id, ctx.user_id),
            "notifications": inbox(ctx.conn, ctx.ws_id, ctx.user_id, ctx.query.get("unread") == "1", limit)}


@route("POST", "/notifications/read", write=True)
def mark_read(ctx):
    if ctx.body.get("all") is True:
        n = ctx.conn.execute("UPDATE custom_notification SET read_at = now() WHERE workspace_id = %s AND user_id = %s AND read_at IS NULL",
                             (ctx.ws_id, ctx.user_id)).rowcount
    else:
        ids = ctx.body.get("ids")
        if not isinstance(ids, list) or not ids:
            raise ApiError(400, "Send {\"ids\": [...]} or {\"all\": true}")
        ids = [as_uuid(v, "ids", required=True) for v in ids]
        n = ctx.conn.execute(
            "UPDATE custom_notification SET read_at = now() WHERE workspace_id = %s AND user_id = %s AND read_at IS NULL AND id = ANY(%s)",
            (ctx.ws_id, ctx.user_id, ids)).rowcount
    return {"marked": n, "unread": unread_count(ctx.conn, ctx.ws_id, ctx.user_id)}


def prefs_view(ctx):
    prefs = prefs_of(ctx.conn, ctx.ws_id, ctx.user_id)
    return {**prefs, "channels": [{"key": "in_app", "label": "In the app"}, {"key": "email", "label": "Email"}, {"key": "both", "label": "Both"}],
            "email_note": "Email is not sent yet: your choice is saved and will apply when email is switched on.",
            "kinds": [{"key": k, "label": label, "help": text, "on": k not in prefs["muted"]} for k, (label, text) in KINDS.items()]}


@route("GET", "/notifications/prefs")
def get_prefs(ctx):
    return prefs_view(ctx)


@route("PATCH", "/notifications/prefs", write=True)
def set_prefs(ctx):
    prefs = prefs_of(ctx.conn, ctx.ws_id, ctx.user_id)
    if "channel" in ctx.body:
        if ctx.body["channel"] not in CHANNELS:
            raise ApiError(400, "channel must be in_app, email or both")
        prefs["channel"] = ctx.body["channel"]
    if "muted" in ctx.body:
        muted = ctx.body["muted"]
        if not isinstance(muted, list) or any(k not in KINDS for k in muted):
            raise ApiError(400, f"muted must be a list of kinds: {', '.join(KINDS)}")
        prefs["muted"] = sorted(set(muted))
    ctx.conn.execute(
        """INSERT INTO custom_notification_pref (workspace_id, user_id, channel, muted) VALUES (%s, %s, %s, %s)
           ON CONFLICT (workspace_id, user_id) DO UPDATE SET channel = EXCLUDED.channel, muted = EXCLUDED.muted, updated_at = now()""",
        (ctx.ws_id, ctx.user_id, prefs["channel"], Jsonb(prefs["muted"])))
    return prefs_view(ctx)
