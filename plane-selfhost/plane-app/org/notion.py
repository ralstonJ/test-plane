"""The Notion "Tasks tracker" in Plane: its project, its work item template, the import of what
is there, and the one-page sync the Notion webhook runs on each change (notionhook.py).

    plane-app/org/notion-import.sh <workspace-slug> [<Notion database link or id>] [--update]

Run from plane-selfhost/. The wrapper makes sure the workspace has its system user and runs this
file inside the org-api container. Without a database it only makes (or repairs) the project and
its template. With one, it also links the database to the project, so that the webhook keeps its
pages in step from then on, and copies every page there is now. NOTION_TOKEN (plane-app/plane.env,
passed to org-api by docker-compose.yaml) is the key of a Notion internal integration that the
database is shared with; the integration needs "Read content" and "Read user information
including email addresses".

What it does, all through Plane's public API as the workspace's system user (plane.as_system), so
Plane's history shows "System":

  project    "Notion Tasks" (identifier NOTION), made when it is missing, public to the workspace;
             every active person of the workspace is added as a member (their workspace role)
  statuses   Notion's eight: Plane's default states are renamed (Backlog -> Intake, Todo -> Not
             started, In Progress -> In progress, Cancelled -> Killed) and For AIOS, AIOS need
             feedback and On hold are added
  labels     parent labels Group, Origin and Reporting, with the tracker's options as their children
             (KNOWN_OPTIONS, and whatever else the database's schema or a page has)
  template   "Notion task" (TEMPLATE_NAME), the project's default work item template
             (custom_work_item_template, templates.py): the body of Notion's "New task" template and
             the fields Plane has no property for (Source Detail, Project, Meeting notes)
  link       custom_notion_link: this database -> this project (what the webhook looks up)
  tasks      one work item per Notion page, oldest first (POST .../work-items/ with external_source
             "notion" and external_id the Notion page id). Plane refuses a second work item with
             the same external id (409), so a second run never makes a second copy. A run skips
             the pages already in Plane unless --update is given, which rewrites them from Notion
             (PATCH on the id Plane's 409 names). The webhook always rewrites.
  quiet      the in-app notifications Plane makes for the imported work items are marked as read
             at the end: an import is not news (the webhook's are left: a change is)

Field by field (see work_item() and description()): Task name -> title, Status -> state, Priority
-> priority, Due date -> due date (the end of a range), Group / Origin / Reporting -> labels,
Assigned to -> assignees (matched by email, else by a unique first name, see match_people()). The
description starts with the template's lines, as Plane's create form writes them: "Template:
Notion task", "Source Detail: ...", "Project: ...", "Meeting notes: ...", then "Notion page" (the
link back), "Created in Notion" (Notion's Date) and the Notion people who are not in Plane; the
page's text follows, to-dos as Plane task lists. Images and files are links to the Notion page
(Notion's file links expire after an hour).
"""

import html
import json
import os
import re
import sys
import time
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

NOTION_API = "https://api.notion.com/v1"
NOTION_VERSION = "2025-09-03"
NOTION_GAP = 0.34                     # Notion allows about three requests a second per integration
EXTERNAL_SOURCE = "notion"
PROJECT = {"name": "Notion Tasks", "identifier": "NOTION",
           "description": "The tasks of the Notion Tasks tracker, kept in step by the Notion webhook (plane-app/org/notion.py)."}

# Notion status -> (Plane state group, Plane default state renamed to it, or None to create it)
STATUSES = {
    "Intake": ("backlog", "Backlog"),
    "For AIOS": ("backlog", None),
    "AIOS need feedback": ("backlog", None),
    "Not started": ("unstarted", "Todo"),
    "On hold": ("unstarted", None),
    "In progress": ("started", "In Progress"),
    "Done": ("completed", "Done"),
    "Killed": ("cancelled", "Cancelled"),
}
PRIORITIES = {"high": "high", "medium": "medium", "low": "low", "urgent": "urgent"}
LABEL_PROPERTIES = ("Group", "Origin", "Reporting")       # Notion property -> parent label of the same name
NOTION_COLORS = {"default": "#9B9A97", "gray": "#787774", "brown": "#9F6B53", "orange": "#D9730D", "yellow": "#CB912F",
                 "green": "#448361", "blue": "#337EA9", "purple": "#9065B0", "pink": "#C14C8A", "red": "#D44C47"}
STATUS_COLORS = {"backlog": "#A3A3A3", "unstarted": "#3A3A3A", "started": "#F59E0B", "completed": "#16A34A", "cancelled": "#9AA4BC"}
MAX_DEPTH = 3                         # nested blocks read below a top-level block

# The tracker's options (its schema on 2026-12-10), so that the project has every label before any
# page is read; an option added in Notion later is made when the schema or a page shows it.
KNOWN_OPTIONS = {
    ("Group", "TPA services"): "green", ("Group", "Go to market"): "red", ("Group", "Software & data"): "default",
    ("Group", "Data services"): "brown", ("Group", "Legal"): "blue", ("Group", "HR and administration"): "orange",
    ("Group", "Claims management"): "pink", ("Group", "Finance"): "gray", ("Group", "Operations"): "yellow",
    ("Group", "ClaimOS"): "purple", ("Group", "NGI Integration"): "pink",
    ("Origin", "ExCo"): "gray", ("Origin", "Email"): "blue", ("Origin", "AI"): "purple", ("Origin", "Human"): "green",
    ("Reporting", "ExCo pack"): "purple",
}

# The project's default work item template: Notion's "New task" template, and what Plane has no
# property for as fields ("Label: value" lines at the top of the description, templates.py).
TEMPLATE_NAME = "Notion task"
TEMPLATE_ABOUT = "A task of the Notion Tasks tracker: the same sections as Notion's \"New task\" template."
TEMPLATE_FIELDS = [
    {"key": "source-detail", "label": "Source Detail", "type": "text", "required": False},
    {"key": "project", "label": "Project", "type": "text", "required": False},
    {"key": "meeting-notes", "label": "Meeting notes", "type": "text", "required": False},
]
TEMPLATE_HTML = ("<h2>Task description</h2><p>Provide an overview of the task and related details.</p>"
                 "<h2>Sub-tasks</h2><ul data-type=\"taskList\">"
                 + "<li data-type=\"taskItem\" data-checked=\"false\"><p></p></li>" * 3 +
                 "</ul><h2>Supporting files</h2><p>Attach the PDF, Google Drive and Figma files, or link them here.</p>")


class ImportFailed(Exception):
    pass


# --------------------------------------------------------------------------- reading Notion

_last_call = [0.0]


def notion_call(method, path, body=None, token=None):
    token = token or os.environ.get("NOTION_TOKEN", "").strip()
    if not token:
        raise ImportFailed("NOTION_TOKEN is not set: put the Notion integration key in plane-app/plane.env and recreate org-api")
    data = json.dumps(body).encode("utf-8") if body is not None else None
    for attempt in range(6):
        wait = NOTION_GAP - (time.time() - _last_call[0])
        if wait > 0:
            time.sleep(wait)
        _last_call[0] = time.time()
        req = urlrequest.Request(NOTION_API + path, data=data, method=method, headers={
            "Authorization": f"Bearer {token}", "Notion-Version": NOTION_VERSION, "Accept": "application/json",
            **({"Content-Type": "application/json"} if data is not None else {})})
        try:
            with urlrequest.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read() or b"null")
        except urlerror.HTTPError as exc:
            raw = exc.read()
            try:
                payload = json.loads(raw)
            except ValueError:
                payload = {"message": raw.decode("utf-8", "replace")[:300]}
            if exc.code in (429, 500, 502, 503, 504) and attempt < 5:
                time.sleep(min(float(exc.headers.get("Retry-After") or 2 ** attempt), 30))
                continue
            raise ImportFailed(f"Notion answered {exc.code} to {method} {path}: {payload.get('message') or payload}")
        except (urlerror.URLError, TimeoutError, OSError) as exc:
            if attempt < 5:
                time.sleep(2 ** attempt)
                continue
            raise ImportFailed(f"Notion is not reachable: {exc}")


def parse_notion_id(text):
    """The 32-hex id in a Notion link (its path, not the ?v= view) or a bare id, as a dashed UUID."""
    text = (text or "").strip()
    path = urlparse.urlparse(text).path if "://" in text else text
    found = re.findall(r"[0-9a-fA-F]{32}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", path)
    if not found:
        raise ImportFailed(f"No Notion id in {text!r}: give the database's link or its 32-character id")
    h = found[-1].replace("-", "").lower()
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def data_source_of(notion_id):
    """(data source id, name, database id) of a database id (its first data source) or of a data
    source id (taken as it is)."""
    try:
        db = notion_call("GET", f"/databases/{notion_id}")
    except ImportFailed as exc:
        if " 404 " not in str(exc) and " 400 " not in str(exc):
            raise
        ds = notion_call("GET", f"/data_sources/{notion_id}")
        parent = ds.get("parent") or {}
        return ds["id"], plain(ds.get("title")), parent.get("database_id")
    sources = db.get("data_sources") or []
    if not sources:
        raise ImportFailed("The Notion database has no data source the integration can read")
    return sources[0]["id"], sources[0].get("name") or plain(db.get("title")), db["id"]


def schema_options(data_source):
    """{(property, option): Notion colour} of the label properties in a data source's schema."""
    out = {}
    for name in LABEL_PROPERTIES:
        p = (data_source.get("properties") or {}).get(name) or {}
        for o in (p.get(p.get("type")) or {}).get("options") or []:
            if o.get("name"):
                out[(name, o["name"])] = o.get("color")
    return out


def pages(data_source_id):
    cursor = None
    while True:
        body = {"page_size": 100, "sorts": [{"timestamp": "created_time", "direction": "ascending"}]}
        if cursor:
            body["start_cursor"] = cursor
        res = notion_call("POST", f"/data_sources/{data_source_id}/query", body)
        yield from res.get("results") or []
        if not res.get("has_more"):
            return
        cursor = res.get("next_cursor")


def children(block_id, depth=0):
    """The blocks of a page (or a block), with nested blocks under "children", MAX_DEPTH deep."""
    out, cursor = [], None
    while True:
        q = "?page_size=100" + (f"&start_cursor={urlparse.quote(cursor)}" if cursor else "")
        res = notion_call("GET", f"/blocks/{block_id}/children{q}")
        for b in res.get("results") or []:
            if b.get("has_children") and depth < MAX_DEPTH and b.get("type") not in ("child_page", "child_database"):
                b["children"] = children(b["id"], depth + 1)
            out.append(b)
        if not res.get("has_more"):
            return out
        cursor = res.get("next_cursor")


_titles = {}


def page_title(page_id):
    """The title of a related page (Project, Meeting notes), or None when the integration may not read it."""
    if page_id not in _titles:
        try:
            p = notion_call("GET", f"/pages/{page_id}")
            _titles[page_id] = next((plain(v.get("title")) for v in (p.get("properties") or {}).values() if v.get("type") == "title"), None)
        except ImportFailed:
            _titles[page_id] = None
    return _titles[page_id]


# --------------------------------------------------------------------------- Notion -> HTML (no I/O)

def plain(rich):
    return "".join(r.get("plain_text") or "" for r in rich or [])


def rich_html(rich):
    out = []
    for r in rich or []:
        text = html.escape(r.get("plain_text") or "").replace("\n", "<br>")
        if not text:
            continue
        a = r.get("annotations") or {}
        if a.get("code"):
            text = f"<code>{text}</code>"
        if a.get("bold"):
            text = f"<strong>{text}</strong>"
        if a.get("italic"):
            text = f"<em>{text}</em>"
        if a.get("strikethrough"):
            text = f"<s>{text}</s>"
        if a.get("underline"):
            text = f"<u>{text}</u>"
        href = r.get("href")
        if href and href.startswith(("http://", "https://", "mailto:")):
            text = f'<a href="{html.escape(href, quote=True)}" target="_blank" rel="noopener noreferrer">{text}</a>'
        out.append(text)
    return "".join(out)


def _link(url, text):
    return f'<a href="{html.escape(url, quote=True)}" target="_blank" rel="noopener noreferrer">{html.escape(text)}</a>'


def blocks_html(blocks, page_url=""):
    """Notion blocks as the HTML Plane's editor keeps: paragraphs, headings, lists, to-dos (as
    list items with a box), quotes, code, dividers. Files and images become links."""
    out, i = [], 0
    while i < len(blocks):
        b = blocks[i]
        kind = b.get("type")
        if kind in ("bulleted_list_item", "numbered_list_item", "to_do"):
            tag = "ol" if kind == "numbered_list_item" else "ul"
            attrs = ' data-type="taskList"' if kind == "to_do" else ""
            items = []
            while i < len(blocks) and blocks[i].get("type") == kind:
                items.append(_list_item(blocks[i], page_url))
                i += 1
            out.append(f"<{tag}{attrs}>{''.join(items)}</{tag}>")
            continue
        out.append(_block(b, page_url))
        i += 1
    return "".join(x for x in out if x)


def _list_item(b, page_url):
    v = b.get(b.get("type")) or {}
    text = rich_html(v.get("rich_text"))
    inner = blocks_html(b.get("children") or [], page_url)
    if b.get("type") == "to_do":           # a Plane task list item: a box that can be ticked in Plane
        return f'<li data-type="taskItem" data-checked="{"true" if v.get("checked") else "false"}"><p>{text}</p>{inner}</li>'
    return f"<li><p>{text}</p>{inner}</li>"


def _block(b, page_url):
    kind = b.get("type")
    v = b.get(kind) or {}
    inner = blocks_html(b.get("children") or [], page_url)
    text = rich_html(v.get("rich_text"))
    if kind == "paragraph":
        return (f"<p>{text}</p>" if text else "") + inner
    if kind in ("heading_1", "heading_2", "heading_3"):
        return f"<h{kind[-1]}>{text}</h{kind[-1]}>" + inner
    if kind == "quote":
        return f"<blockquote><p>{text}</p>{inner}</blockquote>"
    if kind == "callout":
        icon = (v.get("icon") or {}).get("emoji") or ""
        return f"<blockquote><p>{html.escape(icon + ' ') if icon else ''}{text}</p>{inner}</blockquote>"
    if kind == "toggle":
        return f"<p><strong>{text}</strong></p>{inner}"
    if kind == "code":
        return f"<pre><code>{html.escape(plain(v.get('rich_text')))}</code></pre>"
    if kind == "divider":
        return "<hr>"
    if kind in ("image", "file", "pdf", "video", "audio"):
        name = plain(v.get("caption")) or v.get("name") or kind.capitalize()
        url = (v.get("external") or {}).get("url") if v.get("type") == "external" else page_url
        return f"<p>{_link(url, name + ('' if v.get('type') == 'external' else ' (in Notion)'))}</p>" if url else ""
    if kind in ("bookmark", "embed", "link_preview"):
        url = v.get("url")
        return f"<p>{_link(url, plain(v.get('caption')) or url)}</p>" if url else ""
    if kind == "child_page":
        return f"<p>Sub-page in Notion: {html.escape(v.get('title') or '')}</p>"
    if kind == "child_database":
        return f"<p>Database in Notion: {html.escape(v.get('title') or '')}</p>"
    if kind == "table":
        rows = []
        for r in b.get("children") or []:
            cells = (r.get("table_row") or {}).get("cells") or []
            rows.append("<tr>" + "".join(f"<td><p>{rich_html(c)}</p></td>" for c in cells) + "</tr>")
        return f"<table><tbody>{''.join(rows)}</tbody></table>" if rows else ""
    if text:                                   # any other block that has text keeps it
        return f"<p>{text}</p>" + inner
    return inner


# --------------------------------------------------------------------------- Notion page -> Plane work item (no I/O)

def prop(page, name):
    return (page.get("properties") or {}).get(name) or {}


def options(page, name):
    """The option names of a select, status or multi-select property, with their Notion colours."""
    p = prop(page, name)
    v = p.get(p.get("type"))
    if not v:
        return []
    return [(o.get("name"), o.get("color")) for o in (v if isinstance(v, list) else [v]) if o.get("name")]


def match_people(notion_people, members):
    """{Notion user id: Plane user id}. The same email wins; else a Plane person whose first name
    (or display name) is one of the words of the Notion name, when exactly one person fits."""
    by_email = {(m.get("email") or "").strip().lower(): m["user_id"] for m in members if m.get("email")}
    out = {}
    for p in notion_people:
        email = ((p.get("person") or {}).get("email") or "").strip().lower()
        if email and email in by_email:
            out[p["id"]] = by_email[email]
            continue
        words = {w for w in re.split(r"[\s.@_+-]+", (p.get("name") or "").lower()) if len(w) > 1}
        fits = {m["user_id"] for m in members
                if any(n and n.strip().lower() in words for n in (m.get("first_name"), m.get("display_name")))}
        if len(fits) == 1:
            out[p["id"]] = fits.pop()
    return out


def work_item(page, states, labels, people):
    """The body of Plane's POST .../work-items/ for one Notion page, without the description.
    `states` {Notion status: state id}, `labels` {(parent, option): label id}, `people` from match_people()."""
    status = (options(page, "Status") or [("Not started", None)])[0][0]
    priority = (options(page, "Priority") or [("", None)])[0][0]
    due = (prop(page, "Due date").get("date") or {})
    target = (due.get("end") or due.get("start") or "")[:10] or None
    assignees = []
    for p in prop(page, "Assigned to").get("people") or []:
        uid = people.get(p.get("id"))
        if uid and str(uid) not in assignees:
            assignees.append(str(uid))
    label_ids = [str(labels[(parent, name)]) for parent in LABEL_PROPERTIES for name, _ in options(page, parent) if (parent, name) in labels]
    return {
        "name": (plain(prop(page, "Task name").get("title")).strip() or "Untitled")[:255],
        "state": str(states.get(status) or states["Not started"]),
        "priority": PRIORITIES.get((priority or "").lower(), "none"),
        "target_date": target,
        "assignees": assignees,
        "labels": label_ids,
        "external_source": EXTERNAL_SOURCE,
        "external_id": page["id"],
    }


# --------------------------------------------------------------------------- Plane -> Notion

# The fields a change made in Plane sends to the Notion page, by the names Plane's requests use for
# them: the web app's PATCH (name, state_id, ...) and the public API's (state, assignees, labels).
# The description is not sent: the page's text stays Notion's.
REQUEST_FIELDS = {"name": "title", "state_id": "state", "state": "state", "priority": "priority",
                  "target_date": "due", "assignee_ids": "assignees", "assignees": "assignees",
                  "label_ids": "labels", "labels": "labels"}
PUSH_ORDER = ("title", "state", "priority", "due", "assignees", "labels")


def changed_fields(body):
    """The fields a Plane change request sets that the Notion page has too, in PUSH_ORDER."""
    keys = {REQUEST_FIELDS[k] for k in body if k in REQUEST_FIELDS} if isinstance(body, dict) else set()
    return [f for f in PUSH_ORDER if f in keys]


def _typed(page, name, kind_value):
    """{name: {type: value}} in the type the page's property has (select or status, select or multi_select)."""
    kind = prop(page, name).get("type")
    return {name: {kind: kind_value(kind)}}


def notion_properties(page, item, fields, to_notion, from_notion):
    """What to PATCH on the Notion page so that it says what the work item says, for `fields` only, and
    only where the two differ. Returns ({property: value}, [notes on what could not be sent]).

    item        {"name", "state" (the state's name), "priority", "target_date" ("YYYY-MM-DD" or None),
                 "assignees" [(Plane user id, display name)], "labels" [(parent label, label)]}
    to_notion   {Plane user id: Notion user id} for the Notion workspace's people (match_people, inverted)
    from_notion {Notion user id: Plane user id} for the people on the page (match_people)
    """
    props, notes = {}, []
    present = lambda name: bool(prop(page, name).get("type"))  # noqa: E731
    if "title" in fields and present("Task name"):
        want = (item.get("name") or "").strip()
        if want and want != plain(prop(page, "Task name").get("title")).strip():
            props["Task name"] = {"title": [{"type": "text", "text": {"content": want[:2000]}}]}
    if "state" in fields and present("Status"):
        want = item.get("state")
        have = (options(page, "Status") or [(None, None)])[0][0]
        if want not in STATUSES:
            notes.append(f"the state {want} has no Notion status")
        elif want != have:
            props.update(_typed(page, "Status", lambda kind: {"name": want}))
    if "priority" in fields and present("Priority"):
        value = (item.get("priority") or "none").lower()
        want = None if value == "none" else value.capitalize()
        have = (options(page, "Priority") or [(None, None)])[0][0]
        if (want or "").lower() != (have or "").lower():
            props["Priority"] = {"select": {"name": want} if want else None}
    if "due" in fields and present("Due date"):
        want = item.get("target_date") or None
        date = prop(page, "Due date").get("date") or {}
        have = (date.get("end") or date.get("start") or "")[:10] or None
        if want != have:
            props["Due date"] = {"date": {"start": want} if want else None}
    if "assignees" in fields and present("Assigned to"):
        current = [p.get("id") for p in prop(page, "Assigned to").get("people") or [] if p.get("id")]
        want = [nid for nid in current if nid not in from_notion]           # Notion people who are not in Plane stay
        for uid, name in item.get("assignees") or []:
            nid = to_notion.get(str(uid))
            if not nid:
                notes.append(f"{name} is not in Notion")
            elif nid not in want:
                want.append(nid)
        if set(want) != set(current):
            props["Assigned to"] = {"people": [{"id": nid} for nid in want]}
    if "labels" in fields:
        for parent in LABEL_PROPERTIES:
            if not present(parent):
                continue
            want = sorted(name for p, name in item.get("labels") or [] if p == parent)
            have = sorted(name for name, _ in options(page, parent))
            if prop(page, parent).get("type") == "multi_select":
                if want != have:
                    props[parent] = {"multi_select": [{"name": n} for n in want]}
                continue
            if len(want) > 1:
                notes.append(f"{parent} takes one option in Notion: {want[0]} was sent, not {', '.join(want[1:])}")
            if want[:1] != have[:1]:
                props[parent] = {"select": {"name": want[0]} if want else None}
    return props, notes


def notion_url(page_id):
    return "https://www.notion.so/" + page_id.replace("-", "")


def _line(label, value_html):
    return f"<p><strong>{html.escape(label)}:</strong> {value_html}</p>"


def description(page, body_html, people, titles):
    """The lines of the "Notion task" template at the top, as Plane's create form writes them, then
    what only a Notion page has, then the page's text. `titles` {page id: title or None}."""
    rows = [_line("Template", html.escape(TEMPLATE_NAME)),
            _line("Source Detail", rich_html(prop(page, "Source Detail").get("rich_text")))]
    for name in ("Project", "Meeting notes"):
        rel = prop(page, name).get("relation") or []
        rows.append(_line(name, ", ".join(_link(notion_url(r["id"]), titles.get(r["id"]) or "Notion page") for r in rel)))
    rows.append(_line("Notion page", _link(page.get("url") or notion_url(page["id"]), "open in Notion")))
    created = (page.get("created_time") or "")[:10]
    if created:
        rows.append(_line("Created in Notion", html.escape(created)))
    status = (options(page, "Status") or [(None, None)])[0][0]
    if status and status not in STATUSES:
        rows.append(_line("Notion status", html.escape(status) + " (no such state in Plane: Not started)"))
    missing = [p.get("name") or "someone" for p in prop(page, "Assigned to").get("people") or [] if p.get("id") not in people]
    if missing:
        rows.append(_line("Assigned in Notion (not in Plane)", html.escape(", ".join(missing))))
    return "".join(rows) + (body_html or "")


def build(page, states, labels, people):
    """The whole body of Plane's POST .../work-items/ for one page: reads the page's text and the
    titles of its related pages from Notion."""
    body = work_item(page, states, labels, people)
    titles = {r["id"]: page_title(r["id"]) for name in ("Project", "Meeting notes") for r in prop(page, name).get("relation") or []}
    body["description_html"] = description(page, blocks_html(children(page["id"]), page.get("url") or ""), people, titles)
    return body


# --------------------------------------------------------------------------- Plane side

def ensure_project(conn, ws, plane, core, project_id=None):
    """The NOTION project (or the linked one, `project_id`) with Notion's statuses and members;
    made or repaired, never duplicated."""
    if project_id:
        project = conn.execute("SELECT id, identifier, name FROM projects WHERE id = %s AND deleted_at IS NULL", (project_id,)).fetchone()
        if not project:
            raise ImportFailed("The project this Notion database is linked to was deleted: run notion-import.sh again")
    else:
        project = core.project_by_identifier(conn, ws["id"], PROJECT["identifier"])
    if not project:
        made = plane.as_system(conn, ws, "POST", "/projects/", {**PROJECT, "network": 2})
        print(f"  made the project {PROJECT['name']} ({PROJECT['identifier']})")
        project = {"id": made["id"], "identifier": PROJECT["identifier"], "name": PROJECT["name"]}
    pid = str(project["id"])
    rows = conn.execute('SELECT id, name, "group" FROM states WHERE project_id = %s AND deleted_at IS NULL', (pid,)).fetchall()
    by_name = {r["name"]: r for r in rows}
    states = {}
    for status, (group, default_name) in STATUSES.items():
        if status in by_name:
            states[status] = str(by_name[status]["id"])
        elif default_name and default_name in by_name and by_name[default_name]["group"] == group:
            plane.as_system(conn, ws, "PATCH", f"/projects/{pid}/states/{by_name[default_name]['id']}/", {"name": status})
            states[status] = str(by_name.pop(default_name)["id"])
        else:
            made = plane.as_system(conn, ws, "POST", f"/projects/{pid}/states/", {"name": status, "group": group, "color": STATUS_COLORS[group]})
            states[status] = str(made["id"])
    default = conn.execute("SELECT name FROM states WHERE project_id = %s AND deleted_at IS NULL AND \"default\"", (pid,)).fetchone()
    if not default or default["name"] != "Not started":
        plane.as_system(conn, ws, "PATCH", f"/projects/{pid}/states/{states['Not started']}/", {"default": True})
    member_ids = {r["member_id"] for r in conn.execute(
        "SELECT member_id FROM project_members WHERE project_id = %s AND is_active AND deleted_at IS NULL", (pid,)).fetchall()}
    for m in core.member_rows(conn, ws["id"]):
        if m["user_id"] not in member_ids:
            role = 20 if m["workspace_role"] >= 20 else 15 if m["workspace_role"] >= 15 else 5
            plane.as_system(conn, ws, "POST", f"/projects/{pid}/project-members/", {"member": str(m["user_id"]), "role": role}, allow=(400, 409))
    return project, states


def ensure_labels(conn, ws, plane, pid, wanted):
    """Parent labels Group / Origin / Reporting with the Notion options as children. `wanted`
    {(parent, option): Notion colour}. Returns {(parent, option): label id}."""
    rows = conn.execute("SELECT id, name, parent_id FROM labels WHERE project_id = %s AND deleted_at IS NULL", (pid,)).fetchall()
    parents = {r["name"]: r["id"] for r in rows if r["parent_id"] is None and r["name"] in LABEL_PROPERTIES}
    kids = {(r["parent_id"], r["name"]): r["id"] for r in rows if r["parent_id"] is not None}
    out = {}
    for parent, name in sorted(wanted):
        if parent not in parents:
            parents[parent] = plane.as_system(conn, ws, "POST", f"/projects/{pid}/labels/", {"name": parent, "color": "#6B7280"})["id"]
        key = (str(parents[parent]), name)
        found = next((v for (p, n), v in kids.items() if str(p) == key[0] and n == name), None)
        if not found:
            found = plane.as_system(conn, ws, "POST", f"/projects/{pid}/labels/",
                                    {"name": name, "color": NOTION_COLORS.get(wanted[(parent, name)] or "default", "#9B9A97"),
                                     "parent": str(parents[parent])})["id"]
        out[(parent, name)] = str(found)
    return out


def save(conn, ws, plane, pid, body):
    """Create the work item; when Plane answers 409 (this external id is there already), rewrite
    that one instead. True when it was made. (Plane 1.5.0 has a PUT "create or update by external
    id" in its code, but its URL table does not route PUT, so it answers 405.)"""
    status, made = plane.as_system(conn, ws, "POST", f"/projects/{pid}/work-items/", body, allow=(409,))
    if status != 409:
        return True
    if not (made or {}).get("id"):
        raise ImportFailed(f"Plane says {body['external_id']} is there already but gave no id")
    change = {k: v for k, v in body.items() if k not in ("external_source", "external_id")}
    plane.as_system(conn, ws, "PATCH", f"/projects/{pid}/work-items/{made['id']}/", change)
    return False


def ensure_template(conn, ws, pid, states):
    """The "Notion task" template of the project, made when it is missing (and then the default
    when the project has no other default). Returns its id."""
    import audit
    import templates
    from psycopg.types.json import Jsonb
    row = conn.execute("""SELECT id FROM custom_work_item_template
                           WHERE project_id = %s AND lower(name) = lower(%s) AND deleted_at IS NULL""", (pid, TEMPLATE_NAME)).fetchone()
    if row:
        return row["id"]
    has_default = conn.execute("SELECT 1 FROM custom_work_item_template WHERE project_id = %s AND is_default AND deleted_at IS NULL",
                               (pid,)).fetchone()
    fields = templates.clean_fields(TEMPLATE_FIELDS)
    made = conn.execute(
        """INSERT INTO custom_work_item_template (workspace_id, project_id, name, about, is_default, description_html, state_id,
                  priority, fields)
           VALUES (%s, %s, %s, %s, %s, %s, %s, NULL, %s) RETURNING id""",
        (ws["id"], pid, TEMPLATE_NAME, TEMPLATE_ABOUT, not has_default, templates.clean_html(TEMPLATE_HTML),
         states["Not started"], Jsonb(fields))).fetchone()
    audit.record_system(conn, ws["id"], "project", "template_created", "work_item_template", made["id"],
                        f"Added the work item template \"{TEMPLATE_NAME}\" to the {PROJECT['name']} project",
                        after={"name": TEMPLATE_NAME, "fields": fields, "is_default": not has_default})
    print(f"  made the work item template \"{TEMPLATE_NAME}\"")
    return made["id"]


def link_database(conn, ws, pid, data_source_id, database_id, name):
    """Links the database to the project: from now on the webhook keeps its pages in step there."""
    conn.execute(
        """INSERT INTO custom_notion_link (workspace_id, project_id, data_source_id, database_id, name)
           VALUES (%s, %s, %s, %s, %s)
           ON CONFLICT (data_source_id) DO UPDATE SET workspace_id = EXCLUDED.workspace_id, project_id = EXCLUDED.project_id,
                  database_id = EXCLUDED.database_id, name = EXCLUDED.name, updated_at = now()""",
        (ws["id"], pid, data_source_id, database_id, name))


def sync_page(conn, ws, plane, core, pid, states, page):
    """Makes or rewrites the work item of one Notion page (the webhook's job). True when it was made."""
    wanted = {(parent, name): color for parent in LABEL_PROPERTIES for name, color in options(page, parent)}
    labels = ensure_labels(conn, ws, plane, pid, wanted) if wanted else {}
    people = match_people(prop(page, "Assigned to").get("people") or [], core.member_rows(conn, ws["id"]))
    return save(conn, ws, plane, pid, build(page, states, labels, people))


def open_workspace(slug):
    import core
    import plane
    conn = core.connect()
    ws = conn.execute("SELECT id, slug, name FROM workspaces WHERE slug = %s AND deleted_at IS NULL", (slug,)).fetchone()
    if not ws:
        raise ImportFailed(f"There is no workspace {slug!r}")
    if not plane.system_user(conn, ws["id"]):
        raise ImportFailed(f"The workspace {slug!r} has no system user yet: run plane-app/org/setup-system.sh {slug}")
    return conn, ws


def setup(slug):
    """The project, its labels and its template, without reading Notion."""
    import core
    import plane
    conn, ws = open_workspace(slug)
    project, states = ensure_project(conn, ws, plane, core)
    pid = str(project["id"])
    labels = ensure_labels(conn, ws, plane, pid, KNOWN_OPTIONS)
    ensure_template(conn, ws, pid, states)
    conn.commit()
    print(f"Done: the project {PROJECT['name']} ({PROJECT['identifier']}) has {len(states)} states, {len(labels)} labels "
          f"under Group / Origin / Reporting and the template \"{TEMPLATE_NAME}\".")
    return 0


def run(slug, database, update=False):
    import core
    import plane
    conn, ws = open_workspace(slug)
    ds_id, ds_name, db_id = data_source_of(parse_notion_id(database))
    print(f"Reading the Notion database \"{ds_name}\" …")
    schema = notion_call("GET", f"/data_sources/{ds_id}")
    all_pages = list(pages(ds_id))
    print(f"  {len(all_pages)} task(s) in Notion")
    project, states = ensure_project(conn, ws, plane, core)
    pid = str(project["id"])
    wanted = {**KNOWN_OPTIONS, **schema_options(schema)}
    wanted.update({(parent, name): color for page in all_pages for parent in LABEL_PROPERTIES for name, color in options(page, parent)})
    labels = ensure_labels(conn, ws, plane, pid, wanted)
    ensure_template(conn, ws, pid, states)
    link_database(conn, ws, pid, ds_id, db_id, ds_name)
    print(f"  linked \"{ds_name}\" to {PROJECT['name']}: the Notion webhook keeps its pages in step from now on")
    conn.commit()
    notion_people = {p["id"]: p for page in all_pages for p in prop(page, "Assigned to").get("people") or [] if p.get("id")}
    people = match_people(notion_people.values(), core.member_rows(conn, ws["id"]))
    for nid, p in notion_people.items():
        print(f"  {p.get('name') or nid}: {'matched' if nid in people else 'not in Plane'}")
    have = {r["external_id"] for r in conn.execute(
        "SELECT external_id FROM issues WHERE project_id = %s AND external_source = %s AND deleted_at IS NULL", (pid, EXTERNAL_SOURCE)).fetchall()}
    conn.commit()
    started, made, updated, skipped, failed = time.time(), 0, 0, 0, []
    for n, page in enumerate(all_pages, 1):
        if page["id"] in have and not update:
            skipped += 1
            continue
        try:
            if save(conn, ws, plane, pid, build(page, states, labels, people)):
                made += 1
            else:
                updated += 1
            conn.commit()
        except Exception as exc:  # noqa: BLE001  (one page's trouble must not stop the import)
            conn.rollback()
            failed.append((page.get("url") or page["id"], getattr(exc, "message", None) or str(exc)))
            print(f"  FAILED {page.get('url') or page['id']}: {failed[-1][1]}")
        if n % 25 == 0 or n == len(all_pages):
            mins = (time.time() - started) / 60
            print(f"  {n}/{len(all_pages)}: {made} made, {updated} updated, {skipped} already there, {len(failed)} failed ({mins:.1f} min)")
    time.sleep(15)                           # Plane's worker writes the notifications a few seconds after each call
    quiet = conn.execute(
        "UPDATE notifications SET read_at = now() WHERE project_id = %s AND triggered_by_id = %s AND read_at IS NULL",
        (pid, plane.system_user(conn, ws["id"])["user_id"])).rowcount
    conn.commit()
    print(f"Done: {made} made, {updated} updated, {skipped} already there, {len(failed)} failed; "
          f"{quiet} notification(s) about the import marked as read.")
    for url, why in failed:
        print(f"  not imported: {url}: {why}")
    return 1 if failed else 0


def main(argv):
    args = [a for a in argv if not a.startswith("--")]
    if len(args) not in (1, 2) or any(a not in ("--update",) for a in argv if a.startswith("--")):
        print("usage: notion.py <workspace-slug> [<Notion database link or id>] [--update]", file=sys.stderr)
        return 2
    try:
        return run(args[0], args[1], update="--update" in argv) if len(args) == 2 else setup(args[0])
    except ImportFailed as exc:
        print(f"Import stopped: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
