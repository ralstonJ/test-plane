"""The Notion webhook, both ways. Notion calls Plane on each change of a linked task database, and
the page's work item in the Notion Tasks project (NOTION) is made, rewritten or deleted; a change made
in Plane to such a work item is written back to its Notion page.

  POST /org/api/notion/webhook     no Plane session: Notion calls it. From the internet it is reached
                                   only through the tunnel of notion-webhook.sh, at <tunnel>/notion/webhook
                                   (the proxy's port 8090 serves that one path and nothing else).

The subscription is made in Notion, on the integration's Webhooks tab, with that address. Notion
first sends {"verification_token": "..."}: it is kept (custom_notion_webhook) only while the window
that `notion-webhook.sh start` opens is open (an hour), so nobody else can plant a key. The person
pastes it into Notion's "Verify" box (`notion-webhook.sh token` shows it). Every event after that is
signed with it: X-Notion-Signature = "sha256=" + HMAC-SHA256(token, body); an event without a good
signature is refused (401).

An event only says which page changed. It is stored (custom_notion_event; Notion's retries carry the
same id and are kept once) and answered 200 at once; a worker thread then reads the page from Notion,
so what Plane gets is always the page as it is now, whatever the event said:

  the page is in a linked database (custom_notion_link)   -> its work item is made, or rewritten from Notion
  the page is in Notion's trash, or moved out             -> its work item is deleted (Plane keeps it as deleted;
                                                             a page restored in Notion comes back as a new one)
  the integration cannot read the page, or it was never   -> nothing; the event's result says why
  in a linked database

All the events of one page waiting at that moment are answered by that one read.

From Plane to Notion: Plane's requests that change a work item pass through org-api (surveyor.py, for
the Surveyor rule), which calls queue_push() once Plane has accepted one. For a work item of a linked
project that came from Notion, the fields the request set (title, state, priority, due date, assignees,
labels: notion.changed_fields) are queued as an event of type "plane.work_item_updated"; the worker then
reads the work item and the page and PATCHes the page's properties where they differ
(notion.notion_properties). The description is not sent: the page's text stays Notion's. Notion then
reports that change as an event of its own, authored by the integration's bot user: an event whose
authors are only that bot is not read back ("ignored: the change came from Plane"). The last change
wins, on either side; when both sides change one field within a few seconds, the one handled last stays.

A try that fails (Notion or Plane unreachable, NOTION_TOKEN missing) is tried again after 1, 5, 30 and
120 minutes and then given up ("failed", with the reason). `notion-webhook.sh status` lists the last
events, both ways, and their results.

Run as a script inside org-api (by notion-webhook.sh):  python -u /app/notionhook.py open|token|status
"""

import hashlib
import hmac
import json
import logging
import os
import sys
import threading
import time

import core
import notion
import plane
from core import ApiError, route

log = logging.getLogger("org-api.notion")

WINDOW_MINUTES = 60                  # how long a new verification token is waited for
RETRY_MINUTES = (1, 5, 30, 120)      # waits before the 2nd ... 5th try
MAX_TRIES = len(RETRY_MINUTES) + 1
PAGE_EVENTS = ("page.created", "page.content_updated", "page.properties_updated", "page.moved", "page.deleted", "page.undeleted")
PUSH = "plane.work_item_updated"     # the type of the events Plane's own changes are queued as
_wake = threading.Event()
_bot = {}                            # {NOTION_TOKEN: the integration's bot user id}


# --------------------------------------------------------------------------- rules (no I/O)

def signature_ok(token, raw, header):
    """Notion signs the body with the verification token: X-Notion-Signature: sha256=<hex>."""
    if not token or not header:
        return False
    want = "sha256=" + hmac.new(token.encode("utf-8"), raw or b"", hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, header.strip())


def event_parts(event):
    """(event id, type, page id or None) of a Notion event; (None, None, None) when it is not one."""
    if not isinstance(event, dict) or not isinstance(event.get("id"), str) or not isinstance(event.get("type"), str):
        return None, None, None
    entity = event.get("entity") if isinstance(event.get("entity"), dict) else {}
    page_id = entity.get("id") if entity.get("type") == "page" and event["type"] in PAGE_EVENTS else None
    try:
        event_id = notion.parse_notion_id(event["id"])
        page_id = notion.parse_notion_id(page_id) if page_id else None
    except notion.ImportFailed:
        return None, None, None
    return event_id, event["type"][:80], page_id


def authors_of(event):
    """The ids of the people (or bots) a Notion event names as its authors."""
    authors = event.get("authors") if isinstance(event, dict) else None
    return [a["id"] for a in authors if isinstance(a, dict) and isinstance(a.get("id"), str)][:20] if isinstance(authors, list) else []


def only_from(batch_authors, bot_id):
    """True when every event of a batch was made by the integration's bot alone: Plane's own change, echoed."""
    return bool(bot_id) and bool(batch_authors) and all(a and set(a) <= {bot_id} for a in batch_authors)


def refused(message):
    """True when Notion refused a call for good (400, 403, 404): trying again would change nothing."""
    return any(f"Notion answered {code} " in (message or "") for code in (400, 403, 404))


def link_of(page, links):
    """The link of the page's database, or None: a page's parent names its data source and database."""
    parent = page.get("parent") or {}
    ds, db = parent.get("data_source_id"), parent.get("database_id")
    for link in links:
        if (ds and str(link["data_source_id"]) == ds) or (db and link.get("database_id") and str(link["database_id"]) == db):
            return link
    return None


def decide(linked, gone, in_plane):
    """"sync" (make or rewrite), "delete" or "ignore", from where the page is now."""
    if linked and not gone:
        return "sync"
    return "delete" if in_plane else "ignore"


def retry_at_minutes(attempts):
    """Minutes until the next try after `attempts` failed ones, or None: give up."""
    return RETRY_MINUTES[attempts - 1] if 1 <= attempts <= len(RETRY_MINUTES) else None


# --------------------------------------------------------------------------- the endpoint

@route("POST", "/notion/webhook", write=True, auth=False, raw=True)
def webhook(ctx):
    try:
        body = json.loads((ctx.raw or b"").decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        raise ApiError(400, "The body is not JSON")
    if not isinstance(body, dict):
        raise ApiError(400, "The body is not a JSON object")
    hook = ctx.conn.execute("""SELECT verification_token, accept_token_until IS NOT NULL AND accept_token_until > now() AS waiting
                                 FROM custom_notion_webhook WHERE id = 1""").fetchone()
    if "verification_token" in body and "type" not in body:
        token = body.get("verification_token")
        if not isinstance(token, str) or not 8 <= len(token) <= 300:
            raise ApiError(400, "verification_token is not a token")
        if not hook or not hook["waiting"]:
            log.warning("a Notion verification token arrived while none was waited for; refused")
            raise ApiError(403, "Not waiting for a Notion verification token: run plane-app/org/notion-webhook.sh start, then make the subscription")
        ctx.conn.execute("""UPDATE custom_notion_webhook SET verification_token = %s, token_received_at = now(),
                                   accept_token_until = NULL, updated_at = now() WHERE id = 1""", (token,))
        log.info("Notion verification token received; paste it into Notion (notion-webhook.sh token)")
        return {"ok": True}
    if not hook or not hook["verification_token"]:
        raise ApiError(401, "This webhook has no verification token yet: the subscription is not verified")
    if not signature_ok(hook["verification_token"], ctx.raw, ctx.headers.get("X-Notion-Signature") if ctx.headers else None):
        log.warning("a Notion event with a wrong or missing X-Notion-Signature was refused")
        raise ApiError(401, "X-Notion-Signature does not match this webhook's verification token")
    event_id, kind, page_id = event_parts(body)
    if not event_id:
        raise ApiError(400, "Not a Notion event: it needs an id and a type")
    ignored = None if page_id else f"ignored: {kind} is not about a page"
    ctx.conn.execute(
        """INSERT INTO custom_notion_event (id, type, page_id, authors, done_at, result)
           VALUES (%s, %s, %s, %s, CASE WHEN %s THEN now() END, %s)
           ON CONFLICT (id) DO NOTHING""",
        (event_id, kind, page_id, authors_of(body), ignored is not None, ignored))
    ctx.conn.commit()
    if page_id:
        _wake.set()
    return {"ok": True}


def queue_push(conn, project_id, item_id, body):
    """Called once Plane has accepted a change to a work item (surveyor.py): queues the change for its
    Notion page when the work item came from a linked Notion database and the request set a field the
    page has. Commits, so the worker sees it at once. True when something was queued."""
    fields = notion.changed_fields(body)
    if not fields:
        return False
    row = conn.execute(
        """SELECT i.external_id FROM issues i JOIN custom_notion_link l ON l.project_id = i.project_id
            WHERE i.id = %s AND i.project_id = %s AND i.external_source = %s AND i.deleted_at IS NULL""",
        (item_id, project_id, notion.EXTERNAL_SOURCE)).fetchone()
    if not row:
        return False
    try:
        page_id = notion.parse_notion_id(row["external_id"])
    except notion.ImportFailed:
        return False
    conn.execute("INSERT INTO custom_notion_event (id, type, page_id, fields) VALUES (gen_random_uuid(), %s, %s, %s)",
                 (PUSH, page_id, fields))
    conn.commit()
    _wake.set()
    return True


def bot_id():
    """The integration's own user id (GET /users/me): the author of the changes Plane writes to Notion."""
    token = os.environ.get("NOTION_TOKEN", "").strip()
    if token not in _bot:
        _bot[token] = notion.notion_call("GET", "/users/me")["id"]
    return _bot[token]


def notion_people_by_user(members):
    """{Plane user id: Notion user id} for the Notion workspace's people (GET /users), matched as the import does."""
    people, cursor = [], None
    while True:
        page = notion.notion_call("GET", "/users?page_size=100" + (f"&start_cursor={cursor}" if cursor else ""))
        people += [u for u in page.get("results") or [] if u.get("type") == "person"]
        if not page.get("has_more"):
            break
        cursor = page.get("next_cursor")
    out = {}
    for nid, uid in notion.match_people(people, members).items():
        out.setdefault(str(uid), nid)
    return out


def push_item(conn, page_id, fields):
    """Writes the work item's `fields` to its Notion page. Returns what was done, in words."""
    row = conn.execute(
        """SELECT i.id, i.name, i.priority, i.target_date, s.name AS state, i.project_id, pr.identifier, i.sequence_id,
                  w.id AS workspace_id
             FROM issues i JOIN custom_notion_link l ON l.project_id = i.project_id
             JOIN projects pr ON pr.id = i.project_id JOIN workspaces w ON w.id = pr.workspace_id
             LEFT JOIN states s ON s.id = i.state_id
            WHERE i.external_source = %s AND i.external_id = %s AND i.deleted_at IS NULL
            ORDER BY i.created_at DESC LIMIT 1""", (notion.EXTERNAL_SOURCE, page_id)).fetchone()
    if not row:
        return "ignored: no work item of a linked project has this page any more"
    key = f"{row['identifier']}-{row['sequence_id']}"
    try:
        page = notion.notion_call("GET", f"/pages/{page_id}")
    except notion.ImportFailed as exc:
        if " 404 " not in str(exc):
            raise
        return f"not sent ({key}): the integration cannot read the Notion page"
    if page.get("in_trash") or page.get("archived") or page.get("is_archived"):
        return f"not sent ({key}): the Notion page is in Notion's trash"
    item = {
        "name": row["name"], "state": row["state"], "priority": row["priority"],
        "target_date": row["target_date"].isoformat() if row["target_date"] else None,
        "assignees": [(str(r["id"]), r["display_name"]) for r in conn.execute(
            """SELECT u.id, u.display_name FROM issue_assignees a JOIN users u ON u.id = a.assignee_id
                WHERE a.issue_id = %s AND a.deleted_at IS NULL ORDER BY a.created_at""", (row["id"],)).fetchall()],
        "labels": [(r["parent"], r["name"]) for r in conn.execute(
            """SELECT pl.name AS parent, l.name FROM issue_labels il JOIN labels l ON l.id = il.label_id
                 LEFT JOIN labels pl ON pl.id = l.parent_id
                WHERE il.issue_id = %s AND il.deleted_at IS NULL AND l.deleted_at IS NULL""", (row["id"],)).fetchall()],
    }
    members = core.member_rows(conn, row["workspace_id"])
    from_notion = {nid: str(uid) for nid, uid in
                   notion.match_people(notion.prop(page, "Assigned to").get("people") or [], members).items()}
    to_notion = notion_people_by_user(members) if "assignees" in fields else {}
    props, notes = notion.notion_properties(page, item, fields, to_notion, from_notion)
    if props:
        try:
            notion.notion_call("PATCH", f"/pages/{page_id}", {"properties": props})
        except notion.ImportFailed as exc:
            if not refused(str(exc)):
                raise
            return f"not sent ({key}): {exc}"
    done = f"sent {key} to Notion: {', '.join(props)}" if props else f"nothing to send ({key}): Notion has it already"
    return done + (f"; not sent: {'; '.join(notes)}" if notes else "")


# --------------------------------------------------------------------------- the worker

def apply_page(conn, page_id):
    """Brings one page's work item in step with Notion. Returns what was done, in words."""
    notion._titles.clear()                  # titles of related pages: read again for each event
    links = conn.execute(
        """SELECT l.workspace_id, l.project_id, l.database_id, l.data_source_id, w.slug, w.name
             FROM custom_notion_link l JOIN workspaces w ON w.id = l.workspace_id JOIN projects p ON p.id = l.project_id
            WHERE w.deleted_at IS NULL AND p.deleted_at IS NULL""").fetchall()
    if not links:
        return "ignored: no Notion database is linked to a project (run plane-app/org/notion-import.sh with the database's link)"
    try:
        page = notion.notion_call("GET", f"/pages/{page_id}")
    except notion.ImportFailed as exc:
        if " 404 " not in str(exc):
            raise
        return "ignored: the integration cannot read this page (not shared with it, or deleted for good)"
    in_plane = conn.execute(
        """SELECT i.id, i.project_id, i.sequence_id, pr.identifier, w.id AS workspace_id, w.slug, w.name
             FROM issues i JOIN projects pr ON pr.id = i.project_id JOIN workspaces w ON w.id = pr.workspace_id
            WHERE i.external_source = %s AND i.external_id = %s AND i.deleted_at IS NULL AND i.project_id = ANY(%s)""",
        (notion.EXTERNAL_SOURCE, page_id, [r["project_id"] for r in links])).fetchall()
    link = link_of(page, links)
    gone = bool(page.get("in_trash") or page.get("archived") or page.get("is_archived"))
    action = decide(link is not None, gone, bool(in_plane))
    elsewhere = [r for r in in_plane if action == "delete" or (link and r["project_id"] != link["project_id"])]
    deleted = []
    for r in elsewhere:
        ws = {"id": r["workspace_id"], "slug": r["slug"], "name": r["name"]}
        plane.as_system(conn, ws, "DELETE", f"/projects/{r['project_id']}/work-items/{r['id']}/", allow=(404,))
        deleted.append(f"{r['identifier']}-{r['sequence_id']}")
    if action == "delete":
        return f"deleted {', '.join(deleted)} ({'deleted in Notion' if gone else 'moved out of the linked database in Notion'})"
    if action == "ignore":
        return "ignored: " + ("deleted in Notion and not in Plane" if gone else "not a page of a linked database")
    ws = {"id": link["workspace_id"], "slug": link["slug"], "name": link["name"]}
    pid = str(link["project_id"])
    _, states = notion.ensure_project(conn, ws, plane, core, project_id=pid)
    made = notion.sync_page(conn, ws, plane, core, pid, states, page)
    row = conn.execute(
        """SELECT pr.identifier, i.sequence_id FROM issues i JOIN projects pr ON pr.id = i.project_id
            WHERE i.project_id = %s AND i.external_source = %s AND i.external_id = %s AND i.deleted_at IS NULL""",
        (pid, notion.EXTERNAL_SOURCE, page_id)).fetchone()
    name = f"{row['identifier']}-{row['sequence_id']}" if row else "the work item"
    return ("made " if made else "updated ") + name + (f"; deleted {', '.join(deleted)} of the other project" if deleted else "")


def work_once():
    """Handles the oldest event that is due, with the other due events of its page and its direction
    (from Notion, or Plane's own changes), in one go. False when none is due."""
    with core.connect() as conn:
        ev = conn.execute(
            """SELECT id, page_id, attempts, type FROM custom_notion_event
                WHERE done_at IS NULL AND next_try_at <= now() ORDER BY received_at LIMIT 1""").fetchone()
        conn.commit()
        if not ev:
            return False
        push = ev["type"] == PUSH
        batch = conn.execute(
            """SELECT id, attempts, fields, authors FROM custom_notion_event
                WHERE page_id = %s AND done_at IS NULL AND next_try_at <= now() AND (type = %s) = %s""",
            (ev["page_id"], PUSH, push)).fetchall()
        conn.commit()
        ids = [r["id"] for r in batch]
        page_id = str(ev["page_id"])
        try:
            if push:
                result = push_item(conn, page_id, [f for f in notion.PUSH_ORDER if any(f in (r["fields"] or []) for r in batch)])
            elif only_from([r["authors"] for r in batch], bot_id()):
                result = "ignored: the change came from Plane"
            else:
                result = apply_page(conn, page_id)
            conn.commit()
            conn.execute("""UPDATE custom_notion_event SET done_at = now(), result = %s, error = NULL, attempts = attempts + 1
                             WHERE id = ANY(%s)""", (result[:500], ids))
            conn.commit()
            log.info("Notion page %s: %s", page_id, result)
        except Exception as exc:  # noqa: BLE001  (one page's trouble must not stop the others)
            conn.rollback()
            why = (getattr(exc, "message", None) or str(exc) or type(exc).__name__)[:500]
            wait = retry_at_minutes(ev["attempts"] + 1)
            if wait is None:
                conn.execute("""UPDATE custom_notion_event SET done_at = now(), result = 'failed', error = %s,
                                       attempts = attempts + 1 WHERE id = ANY(%s)""", (why, ids))
                log.error("Notion page %s: given up after %d tries: %s", page_id, MAX_TRIES, why)
            else:
                conn.execute("""UPDATE custom_notion_event SET error = %s, attempts = attempts + 1,
                                       next_try_at = now() + make_interval(mins => %s) WHERE id = ANY(%s)""",
                             (why, wait, ids))
                log.warning("Notion page %s: %s; trying again in %d min", page_id, why, wait)
            conn.commit()
        return True


def loop():
    while True:
        _wake.wait(60)                       # an event wakes it; the minute is for the tries that wait
        _wake.clear()
        try:
            while work_once():
                pass
        except Exception:  # noqa: BLE001  (the database was away: try again on the next round)
            log.exception("Notion worker")
            time.sleep(5)


def start():
    thread = threading.Thread(target=loop, name="notion", daemon=True)
    thread.start()
    _wake.set()                              # events left waiting by the last run
    return thread


# --------------------------------------------------------------------------- notion-webhook.sh

def _when(ts):
    return ts.strftime("%Y-%m-%d %H:%M UTC") if ts else "—"


def main(argv):
    cmd = argv[0] if argv else ""
    if cmd not in ("open", "token", "status"):
        print("usage: notionhook.py open|token|status", file=sys.stderr)
        return 2
    with core.connect() as conn:
        conn.execute("SET TIME ZONE 'UTC'")
        if cmd == "open":
            row = conn.execute(
                """INSERT INTO custom_notion_webhook (id, accept_token_until) VALUES (1, now() + make_interval(mins => %s))
                   ON CONFLICT (id) DO UPDATE SET accept_token_until = EXCLUDED.accept_token_until, updated_at = now()
                   RETURNING accept_token_until""", (WINDOW_MINUTES,)).fetchone()
            print(f"Waiting for Notion's verification request until {_when(row['accept_token_until'])}.")
            return 0
        hook = conn.execute("SELECT * FROM custom_notion_webhook WHERE id = 1").fetchone()
        if cmd == "token":
            if not hook or not hook["verification_token"]:
                print("Notion has not sent a verification token yet. Run notion-webhook.sh start, make the subscription in "
                      "Notion with the URL it printed, then run this again.", file=sys.stderr)
                return 1
            print(f"Verification token (received {_when(hook['token_received_at'])}); paste it into Notion's Verify box:")
            print(hook["verification_token"])
            return 0
        if hook and hook["verification_token"]:
            print(f"Verification token: received {_when(hook['token_received_at'])}"
                  + (f"; a new one is waited for until {_when(hook['accept_token_until'])}" if hook["accept_token_until"] else ""))
        elif hook and hook["accept_token_until"]:
            print(f"Verification token: not received yet; waited for until {_when(hook['accept_token_until'])}")
        else:
            print("Verification token: not received (run notion-webhook.sh start)")
        links = conn.execute(
            """SELECT w.slug, p.identifier, l.name, l.data_source_id FROM custom_notion_link l
                 JOIN workspaces w ON w.id = l.workspace_id JOIN projects p ON p.id = l.project_id
                WHERE w.deleted_at IS NULL AND p.deleted_at IS NULL ORDER BY l.created_at""").fetchall()
        print("Linked Notion databases:" if links else "Linked Notion databases: none (run notion-import.sh with the database's link)")
        for r in links:
            print(f"  \"{r['name'] or '?'}\" -> {r['slug']} / {r['identifier']}  (data source {r['data_source_id']})")
        events = conn.execute("SELECT * FROM custom_notion_event ORDER BY received_at DESC LIMIT 15").fetchall()
        print("Last events:" if events else "Last events: none yet")
        for e in events:
            if e["done_at"]:
                what = e["result"] + (f" after {e['attempts']} tries: {e['error']}" if e["result"] == "failed" else "")
            else:
                what = f"waiting, try {e['attempts'] + 1} at {_when(e['next_try_at'])}" + (f" (last: {e['error']})" if e["error"] else "")
            print(f"  {_when(e['received_at'])}  {e['type']:<24} {str(e['page_id'] or ''):<36}  {what}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
