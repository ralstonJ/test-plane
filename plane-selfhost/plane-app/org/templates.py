"""Work item templates: what a new work item of a project starts with, and the fields it must carry.

Plane Community Edition has no templates and no custom fields. A template here belongs to one
project and holds a title, a description, a state, a priority, labels, assignees, and fields of its
own (a workshop's name and address, say), each one optional or required. The project's admins keep
them under "Templates" in Plane's project settings (static/worktemplates.html, opened there by
static/apps.js), and Plane's own "Create new work item" form offers them (apps.js again): picking one
fills the form, asks for the fields and writes their values into the description, one
"Label: value" line each, under a "Template: <name>" line.

A required field is enforced here as well, so it cannot be skipped by the quick add of a list or
board, a copy, a draft or an API client: the proxy (Caddyfile) sends Plane's requests that create a
work item to this module first. It reads the description being sent, finds the template it names
(the "Template:" line; without one, the project's default template, if any) and refuses the work
item when a required field of that template has no "Label: value" line with a value. Otherwise the
request goes on to Plane as it came, and Plane answers it.

A template can also say who is assigned: an assignee is required, and/or only the holder of a role of
the org chart (custom_role, "Head of Claims", say) may be assigned. The holder is looked up when the work
item is created (orgchart.load_structure: whoever holds the role today, or its acting holder while it is
vacant), so the rule follows the role when it changes hands. The assignees checked are the ones Plane will
keep: those the request names that are members of the project, else the project's default assignee. The
rule holds at creation only; a later change of assignee (survey.sh pick adding the surveyor) is Plane's.

  GET    /org/api/templates?workspace=<slug>&project=<id>      the project's templates, and its states, labels
                                                               and people to choose from (members of the
                                                               project and workspace admins)
  POST   /org/api/templates?workspace=<slug>&project=<id>      add one          (admins of the project and of
  PATCH  /org/api/templates/{id}?workspace=<slug>              change one        the workspace)
  DELETE /org/api/templates/{id}?workspace=<slug>              remove one

  POST   /org/api/templates/check/create?workspace=<slug>&project=<id>
         was POST /api/workspaces/<slug>/projects/<id>/issues/        (Plane's create form, quick add, copy)
  POST   /org/api/templates/check/draft?workspace=<slug>&draft=<id>
         was POST /api/workspaces/<slug>/draft-to-issue/<id>/          (a draft becoming a work item)
  POST   /org/api/templates/check/api?workspace=<slug>&project=<id>&kind=issues|work-items
         was POST /api/v1/workspaces/<slug>/projects/<id>/<kind>/      (the public API, with X-Api-Key)

The same three checks refuse a new work item of the Surveyor project (SRV) that is given a priority
(surveyor.py, which also checks a change of priority); a template of that project cannot set one.

Before any of that they refuse a new work item, in every project, from a person whose role may not create
one: "Create tickets" set to No for the role or its level on the org chart (Structure -> Permissions,
rolemap.PERMISSIONS: can_create_tickets). A workspace admin, and a login that is not in the chart today,
may (orgchart.refusal). The 403 carries error_code ROLE_MAY_NOT_CREATE; static/apps.js hides Plane's create
buttons from such a person (GET /org/api/can-create says whether) and shows this reason when a request is
refused anyway.

Plane's intake (a request accepted into the project) does not go through here.
"""

import html
import re
import uuid
from html.parser import HTMLParser
from urllib.parse import quote

from psycopg.types.json import Jsonb

import audit
import core
import plane
import surveyor
from core import ApiError, as_text, as_uuid, route

ADMIN = 20                                  # Plane's role for an admin, in a workspace and in a project
MEMBER = 15
PRIORITIES = ("urgent", "high", "medium", "low", "none")
FIELD_TYPES = {"text": "Text", "number": "Number", "date": "Date", "choice": "Choice"}
MAX_FIELDS = 30
MAX_OPTIONS = 50
TEMPLATE_LABEL = "Template"                  # the description line that names the template
LABEL_BAD = re.compile(r"[:\n\r{}<>]")
PLACEHOLDER = re.compile(r"\{([^{}]+)\}")
REFUSED = "TEMPLATE_FIELDS_REQUIRED"
MAY_NOT_CREATE = "ROLE_MAY_NOT_CREATE"      # the org chart says the caller's role may not create work items


# --------------------------------------------------------------------------- the description

class _Clean(HTMLParser):
    """Keeps a description to the tags Plane's editor reads back: paragraphs, headings, lists (task
    lists too), emphasis, code, quotes, rules and links. Anything else is dropped, its text kept
    (script and style lose their text as well)."""

    TAGS = {"p", "br", "strong", "b", "em", "i", "u", "s", "code", "pre", "blockquote", "h1", "h2", "h3",
            "ul", "ol", "li", "a", "hr"}
    VOID = {"br", "hr"}
    DROP = {"script", "style", "template", "iframe", "object", "embed"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.open, self.skip = [], [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self.DROP:
            self.skip += 1
            return
        if self.skip or tag not in self.TAGS:
            return
        keep = []
        a = dict(attrs)
        if tag == "a":
            href = (a.get("href") or "").strip()
            if not re.match(r"^(https?:|mailto:)", href, re.I):
                return                      # a link to anything else is kept as its text only
            keep.append(("href", href))
            keep.append(("rel", "noopener noreferrer nofollow"))
            keep.append(("target", "_blank"))
        elif tag == "ul" and a.get("data-type") == "taskList":
            keep.append(("data-type", "taskList"))
        elif tag == "li" and a.get("data-type") == "taskItem":
            keep.append(("data-type", "taskItem"))
            keep.append(("data-checked", "true" if a.get("data-checked") == "true" else "false"))
        self.out.append("<" + tag + "".join(f' {k}="{html.escape(v, quote=True)}"' for k, v in keep) + ">")
        if tag not in self.VOID:
            self.open.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag in self.TAGS and tag not in self.VOID and self.open and self.open[-1] == tag:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in self.DROP:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip or tag not in self.open:
            return
        while self.open:                    # close what was left open inside it
            top = self.open.pop()
            self.out.append(f"</{top}>")
            if top == tag:
                break

    def handle_data(self, data):
        if not self.skip:
            self.out.append(html.escape(data, quote=False))

    def result(self):
        while self.open:
            self.out.append(f"</{self.open.pop()}>")
        return "".join(self.out)


def clean_html(value, field="description_html", limit=100000):
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise ApiError(400, f"{field} must be text")
    if len(value) > limit:
        raise ApiError(400, f"The description is longer than {limit} characters")
    parser = _Clean()
    parser.feed(value)
    parser.close()
    out = parser.result().strip()
    return out if re.sub(r"<[^>]*>", "", out).strip() or "<hr>" in out else None


_BREAK = re.compile(r"<\s*(br|/p|/li|/h[1-6]|/div|/blockquote|/pre|hr)\b[^>]*>", re.I)
_TAG = re.compile(r"<[^>]*>")


def text_lines(description_html):
    """The description as lines of text: one per paragraph, list item, heading or line break."""
    text = _BREAK.sub("\n", description_html or "")
    text = html.unescape(_TAG.sub("", text)).replace(" ", " ")
    return [" ".join(line.split()) for line in text.split("\n") if line.strip()]


def label_values(description_html):
    """{label in lower case: value} for every "Label: value" line; the first line of a label counts."""
    found = {}
    for line in text_lines(description_html):
        label, sep, value = line.partition(":")
        label = " ".join(label.split()).lower()
        if sep and label and len(label) <= 80 and label not in found:
            found[label] = value.strip()
    return found


# --------------------------------------------------------------------------- who may do what

def project_of(ctx, project_id=None):
    pid = as_uuid(project_id if project_id is not None else ctx.query.get("project"), "project", required=True)
    row = ctx.conn.execute(
        """SELECT id, name, identifier FROM projects
            WHERE id = %s AND workspace_id = %s AND deleted_at IS NULL""", (pid, ctx.ws_id)).fetchone()
    if not row:
        raise ApiError(404, f"There is no such project in the {ctx.ws['name']} workspace")
    return row


def project_role(conn, project_id, user_id):
    row = conn.execute(
        "SELECT role FROM project_members WHERE project_id = %s AND member_id = %s AND is_active AND deleted_at IS NULL",
        (project_id, user_id)).fetchone()
    return row["role"] if row else None


def can_read(ctx, project):
    return ctx.is_admin or project_role(ctx.conn, project["id"], ctx.user_id) is not None


def can_edit(ctx, project):
    return ctx.is_admin or project_role(ctx.conn, project["id"], ctx.user_id) == ADMIN


def require_edit(ctx, project):
    if not can_edit(ctx, project):
        raise ApiError(403, f"Only an admin of the {project['name']} project (or of the workspace) can change its templates")


# --------------------------------------------------------------------------- reading

COLUMNS = """t.id, t.project_id, t.name, t.about, t.is_default, t.title, t.description_html, t.state_id, t.priority,
             t.label_ids, t.assignee_ids, t.assignee_required, t.assignee_role_ids, t.fields, t.created_at, t.updated_at,
             COALESCE(NULLIF(u.display_name, ''), u.first_name) AS updated_by_name"""


def templates_of(conn, project_id):
    return conn.execute(
        f"""SELECT {COLUMNS} FROM custom_work_item_template t LEFT JOIN users u ON u.id = t.updated_by
             WHERE t.project_id = %s AND t.deleted_at IS NULL ORDER BY t.is_default DESC, lower(t.name)""",
        (project_id,)).fetchall()


def template_by_id(ctx, template_id):
    row = ctx.conn.execute(
        f"""SELECT {COLUMNS} FROM custom_work_item_template t LEFT JOIN users u ON u.id = t.updated_by
             WHERE t.id = %s AND t.workspace_id = %s AND t.deleted_at IS NULL""", (template_id, ctx.ws_id)).fetchone()
    if not row:
        raise ApiError(404, "This template no longer exists; it may have been removed. Reload the page.")
    return row


def options(conn, project_id):
    """What a template may choose from: the project's states, labels and the people who can be assigned
    (active members of the project with the role Member or Admin, as Plane allows; bot accounts left out)."""
    states = conn.execute(
        """SELECT id, name, "group", color, "default" AS is_default FROM states
            WHERE project_id = %s AND deleted_at IS NULL AND NOT COALESCE(is_triage, false) AND "group" <> 'triage'
            ORDER BY sequence""", (project_id,)).fetchall()
    labels = conn.execute(
        "SELECT id, name, color FROM labels WHERE project_id = %s AND deleted_at IS NULL ORDER BY sort_order, lower(name)",
        (project_id,)).fetchall()
    people = conn.execute(
        """SELECT u.id, COALESCE(NULLIF(trim(concat_ws(' ', u.first_name, u.last_name)), ''), u.display_name) AS name,
                  u.display_name, pm.role
             FROM project_members pm JOIN users u ON u.id = pm.member_id
            WHERE pm.project_id = %s AND pm.is_active AND pm.deleted_at IS NULL AND pm.role >= %s AND u.is_active AND NOT u.is_bot
            ORDER BY lower(u.display_name)""", (project_id, MEMBER)).fetchall()
    return {"states": states, "labels": labels, "people": people}


def workspace_today(conn, ws_id):
    """Today in the workspace's time zone (Plane: workspace settings -> General), UTC when it has none."""
    return conn.execute(
        """SELECT (now() AT TIME ZONE COALESCE((SELECT name FROM pg_timezone_names WHERE name = w.timezone LIMIT 1), 'UTC'))::date AS d
             FROM workspaces w WHERE w.id = %s""", (ws_id,)).fetchone()["d"]


def assignable(conn, project_id):
    """The people Plane lets be assigned in the project: active members with the role Member or Admin."""
    return {r["member_id"] for r in conn.execute(
        "SELECT member_id FROM project_members WHERE project_id = %s AND is_active AND deleted_at IS NULL AND role >= %s",
        (project_id, MEMBER)).fetchall()}


def org_roles(conn, ws_id, project_id, role_ids=None):
    """Roles of the org chart with who holds each today (its acting holder while it is vacant), in the order
    given (all roles, by department and name, when role_ids is None). A role that is retired or gone is left out.
    in_project: whether the holder's login can be assigned in the project."""
    import orgchart                                     # here: orgchart is a large module that templates need rarely
    struct = orgchart.load_structure(conn, ws_id, workspace_today(conn, ws_id))
    members = assignable(conn, project_id)
    if role_ids is None:
        dept = lambda r: (struct.departments.get(r["department_id"]) or {}).get("name") or ""
        role_ids = [r["id"] for r in sorted(struct.roles.values(), key=lambda r: (dept(r).lower(), r["name"].lower()))]
    out = []
    for rid in role_ids:
        role = struct.roles.get(rid)
        if not role:
            continue
        dept = struct.departments.get(role["department_id"])
        out.append({"id": rid, "name": role["name"], "department": dept["name"] if dept else None,
                    "holders": [{"user_id": p.get("user_id"), "name": p["full_name"],
                                 "in_project": bool(p.get("user_id")) and p["user_id"] in members}
                                for p in struct.effective_holders(rid)]})
    return out


def with_rule(conn, ws_id, project_id, t):
    """The template as the page and the create form read it: plus assignee_roles (the roles of its assignee rule,
    with their holders) and assignee_allowed (the user ids that may be assigned under it; null = anyone)."""
    t = dict(t)
    roles = org_roles(conn, ws_id, project_id, list(t.get("assignee_role_ids") or [])) if t.get("assignee_role_ids") else []
    t["assignee_roles"] = roles
    t["assignee_allowed"] = ([h["user_id"] for r in roles for h in r["holders"] if h["in_project"]]
                             if t.get("assignee_role_ids") else None)
    return t


@route("GET", "/templates")
def list_templates(ctx):
    project = project_of(ctx)
    if not can_read(ctx, project):
        raise ApiError(403, f"You are not a member of the {project['name']} project")
    opts = options(ctx.conn, project["id"])
    opts["roles"] = org_roles(ctx.conn, ctx.ws_id, project["id"])
    return {"project": project, "can_edit": can_edit(ctx, project), "no_priority": surveyor.is_surveyor(project),
            "templates": [with_rule(ctx.conn, ctx.ws_id, project["id"], t) for t in templates_of(ctx.conn, project["id"])],
            "options": opts, "field_types": FIELD_TYPES}


# --------------------------------------------------------------------------- writing

def clean_fields(value):
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        raise ApiError(400, "fields must be a list")
    if len(value) > MAX_FIELDS:
        raise ApiError(400, f"A template has at most {MAX_FIELDS} fields")
    out, seen = [], set()
    for n, f in enumerate(value, 1):
        if not isinstance(f, dict):
            raise ApiError(400, f"Field {n} must be an object")
        label = " ".join(str(f.get("label") or "").split())
        if not label:
            raise ApiError(400, f"Field {n} has no name")
        if len(label) > 60:
            raise ApiError(400, f"The field name \"{label[:60]}…\" is longer than 60 characters")
        if LABEL_BAD.search(label):
            raise ApiError(400, f"The field name \"{label}\" may not contain : {{ }} < or >, because the value is written as \"{label}: value\" in the description")
        if label.lower() == TEMPLATE_LABEL.lower():
            raise ApiError(400, "\"Template\" is taken: the description's \"Template:\" line names the template")
        if label.lower() in seen:
            raise ApiError(400, f"Two fields are called \"{label}\"; each field needs its own name")
        seen.add(label.lower())
        kind = f.get("type") or "text"
        if kind not in FIELD_TYPES:
            raise ApiError(400, f"The field \"{label}\" has an unknown type; use {', '.join(FIELD_TYPES)}")
        required = f.get("required", False)
        if not isinstance(required, bool):
            raise ApiError(400, f"required of the field \"{label}\" must be true or false")
        opts = []
        if kind == "choice":
            raw = f.get("options") or []
            if not isinstance(raw, list):
                raise ApiError(400, f"The options of \"{label}\" must be a list")
            for o in raw:
                o = " ".join(str(o).split())
                if o and o.lower() not in (x.lower() for x in opts):
                    if len(o) > 80:
                        raise ApiError(400, f"An option of \"{label}\" is longer than 80 characters")
                    opts.append(o)
            if not opts:
                raise ApiError(400, f"The choice field \"{label}\" needs at least one option")
            if len(opts) > MAX_OPTIONS:
                raise ApiError(400, f"The choice field \"{label}\" has more than {MAX_OPTIONS} options")
        key = str(f.get("key") or "")
        if not re.fullmatch(r"[a-z0-9_-]{1,40}", key):
            key = "f" + uuid.uuid4().hex[:8]
        out.append({"key": key, "label": label, "type": kind, "required": required, "options": opts})
    return out


def clean_ids(conn, value, field, sql, project_id, what):
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        raise ApiError(400, f"{field} must be a list")
    ids = []
    for v in value:
        i = as_uuid(v, field)
        if i and i not in ids:
            ids.append(i)
    if ids:
        known = {r["id"] for r in conn.execute(sql, (project_id, ids)).fetchall()}
        missing = [str(i) for i in ids if i not in known]
        if missing:
            raise ApiError(400, f"{len(missing)} of the {what} chosen no longer belong to this project; reload the page and choose again")
    return ids


def clean_template(ctx, project, body, current=None):
    """The full template as it will be stored: the current one (on a change) with the body's keys over it."""
    t = dict(current or {})
    t.update({k: body[k] for k in ("name", "about", "is_default", "title", "description_html", "state_id", "priority",
                                    "label_ids", "assignee_ids", "assignee_required", "assignee_role_ids", "fields") if k in body})
    name = as_text(t.get("name"), "The template's name", required=True, limit=80)
    if "\n" in name:
        raise ApiError(400, "The template's name must be one line")
    about = as_text(t.get("about"), "What the template is for", limit=300)
    is_default = t.get("is_default", False)
    if not isinstance(is_default, bool):
        raise ApiError(400, "is_default must be true or false")
    title = as_text(t.get("title"), "The title", limit=255)
    fields = clean_fields(t.get("fields"))
    labels = {f["label"].lower() for f in fields}
    for ph in PLACEHOLDER.findall(title or ""):
        if " ".join(ph.split()).lower() not in labels:
            raise ApiError(400, f"The title uses {{{ph}}}, which is not one of this template's fields")
    state_id = as_uuid(t.get("state_id"), "state_id")
    if state_id and not ctx.conn.execute(
            "SELECT 1 FROM states WHERE id = %s AND project_id = %s AND deleted_at IS NULL", (state_id, project["id"])).fetchone():
        raise ApiError(400, "The state chosen no longer belongs to this project; reload the page and choose again")
    priority = t.get("priority") or None
    if priority is not None and priority not in PRIORITIES:
        raise ApiError(400, f"priority must be one of {', '.join(PRIORITIES)}")
    if surveyor.sets_a_priority({"priority": priority}) and surveyor.is_surveyor(project):
        raise ApiError(400, f"Work items of the {project['name']} project ({surveyor.IDENTIFIER}) have no priority: "
                            "leave the template's Priority at \"Not set by the template\" or None")
    label_ids = clean_ids(ctx.conn, t.get("label_ids"), "label_ids",
                          "SELECT id FROM labels WHERE project_id = %s AND id = ANY(%s) AND deleted_at IS NULL", project["id"], "labels")
    assignee_ids = clean_ids(ctx.conn, t.get("assignee_ids"), "assignee_ids",
                             f"""SELECT member_id AS id FROM project_members WHERE project_id = %s AND member_id = ANY(%s)
                                    AND is_active AND deleted_at IS NULL AND role >= {MEMBER}""", project["id"], "assignees")
    assignee_required = t.get("assignee_required", False)
    if not isinstance(assignee_required, bool):
        raise ApiError(400, "assignee_required must be true or false")
    role_ids = t.get("assignee_role_ids") or []
    if not isinstance(role_ids, list):
        raise ApiError(400, "assignee_role_ids must be a list")
    role_ids = list(dict.fromkeys(as_uuid(r, "assignee_role_ids") for r in role_ids))
    if role_ids:
        known = {r["id"] for r in ctx.conn.execute(
            "SELECT id FROM custom_role WHERE workspace_id = %s AND id = ANY(%s) AND retired_at IS NULL", (ctx.ws_id, role_ids)).fetchall()}
        if any(r not in known for r in role_ids):
            raise ApiError(400, "The role chosen for the assignee is no longer in the org chart; reload the page and choose again")
        if assignee_ids:
            raise ApiError(400, "Choose either the assignees or a role whose holder is assigned, not both")
    return {"name": name, "about": about, "is_default": is_default, "title": title,
            "description_html": clean_html(t.get("description_html")), "state_id": state_id, "priority": priority,
            "label_ids": label_ids, "assignee_ids": assignee_ids, "assignee_required": assignee_required,
            "assignee_role_ids": role_ids, "fields": fields}


def name_taken(ctx, project_id, name, but=None):
    return ctx.conn.execute(
        """SELECT 1 FROM custom_work_item_template WHERE project_id = %s AND lower(name) = lower(%s)
              AND deleted_at IS NULL AND id IS DISTINCT FROM %s""", (project_id, name, but)).fetchone()


def summary_of(t):
    """What the audit log keeps of a template."""
    return {k: t.get(k) for k in ("name", "about", "is_default", "title", "state_id", "priority", "label_ids", "assignee_ids",
                                  "assignee_required", "assignee_role_ids", "fields")}


@route("POST", "/templates", write=True)
def add_template(ctx):
    project = project_of(ctx)
    require_edit(ctx, project)
    t = clean_template(ctx, project, ctx.body)
    if name_taken(ctx, project["id"], t["name"]):
        raise ApiError(409, f"The {project['name']} project already has a template called \"{t['name']}\"")
    if t["is_default"]:
        ctx.conn.execute("UPDATE custom_work_item_template SET is_default = false, updated_at = now() "
                         "WHERE project_id = %s AND is_default AND deleted_at IS NULL", (project["id"],))
    row = ctx.conn.execute(
        """INSERT INTO custom_work_item_template (workspace_id, project_id, name, about, is_default, title, description_html,
                  state_id, priority, label_ids, assignee_ids, assignee_required, assignee_role_ids, fields, created_by, updated_by)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
        (ctx.ws_id, project["id"], t["name"], t["about"], t["is_default"], t["title"], t["description_html"], t["state_id"],
         t["priority"], t["label_ids"], t["assignee_ids"], t["assignee_required"], t["assignee_role_ids"], Jsonb(t["fields"]),
         ctx.user_id, ctx.user_id)).fetchone()
    audit.record(ctx, "project", "template_created", "work_item_template", row["id"],
                 f"Added the work item template \"{t['name']}\" to the {project['name']} project", after=summary_of(t))
    return 201, with_rule(ctx.conn, ctx.ws_id, project["id"], template_by_id(ctx, row["id"]))


@route("PATCH", "/templates/{id}", write=True)
def change_template(ctx):
    current = template_by_id(ctx, ctx.uuid_param())
    project = project_of(ctx, current["project_id"])
    require_edit(ctx, project)
    t = clean_template(ctx, project, ctx.body, current)
    if name_taken(ctx, project["id"], t["name"], current["id"]):
        raise ApiError(409, f"The {project['name']} project already has a template called \"{t['name']}\"")
    if t["is_default"] and not current["is_default"]:
        ctx.conn.execute("UPDATE custom_work_item_template SET is_default = false, updated_at = now() "
                         "WHERE project_id = %s AND is_default AND deleted_at IS NULL", (project["id"],))
    ctx.conn.execute(
        """UPDATE custom_work_item_template SET name = %s, about = %s, is_default = %s, title = %s, description_html = %s,
                  state_id = %s, priority = %s, label_ids = %s, assignee_ids = %s, assignee_required = %s, assignee_role_ids = %s,
                  fields = %s, updated_by = %s, updated_at = now()
            WHERE id = %s""",
        (t["name"], t["about"], t["is_default"], t["title"], t["description_html"], t["state_id"], t["priority"],
         t["label_ids"], t["assignee_ids"], t["assignee_required"], t["assignee_role_ids"], Jsonb(t["fields"]),
         ctx.user_id, current["id"]))
    audit.record(ctx, "project", "template_changed", "work_item_template", current["id"],
                 f"Changed the work item template \"{t['name']}\" of the {project['name']} project",
                 before=summary_of(current), after=summary_of(t))
    return with_rule(ctx.conn, ctx.ws_id, project["id"], template_by_id(ctx, current["id"]))


@route("DELETE", "/templates/{id}", write=True)
def remove_template(ctx):
    current = template_by_id(ctx, ctx.uuid_param())
    project = project_of(ctx, current["project_id"])
    require_edit(ctx, project)
    ctx.conn.execute("UPDATE custom_work_item_template SET deleted_at = now(), is_default = false, updated_by = %s, updated_at = now() "
                     "WHERE id = %s", (ctx.user_id, current["id"]))
    audit.record(ctx, "project", "template_removed", "work_item_template", current["id"],
                 f"Removed the work item template \"{current['name']}\" from the {project['name']} project", before=summary_of(current))
    return {"removed": True}


# --------------------------------------------------------------------------- the check on a new work item

def and_list(items):
    items = [f"\"{i}\"" for i in items]
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def template_for(conn, project_id, description_html):
    """(template, values of the description's "Label: value" lines) for a new work item of the project, or
    (None, values) when no template applies: the description names none and the project has no default."""
    values = label_values(description_html)
    templates = conn.execute(
        """SELECT id, name, is_default, fields, assignee_required, assignee_role_ids FROM custom_work_item_template
            WHERE project_id = %s AND deleted_at IS NULL""", (project_id,)).fetchall()
    named = values.get(TEMPLATE_LABEL.lower())
    template = None
    if named:
        template = next((t for t in templates if t["name"].lower() == " ".join(named.split()).lower()), None)
    if template is None:
        template = next((t for t in templates if t["is_default"]), None)
    return template, values


def missing_fields(conn, project_id, description_html):
    """(template, [labels of its required fields with no value]) for a new work item of the project, or
    (None, []) when no template applies."""
    template, values = template_for(conn, project_id, description_html)
    if template is None:
        return None, []
    return template, [f["label"] for f in template["fields"] if f.get("required") and not values.get(f["label"].lower())]


def effective_assignees(conn, project_id, body, api=False):
    """The assignees Plane will give the new work item: those the request names (assignee_ids from the web app,
    assignees from the public API) that can be assigned in the project; with none, the project's default assignee
    when it can be assigned (Plane's IssueCreateSerializer does the same)."""
    raw = body.get("assignees" if api else "assignee_ids") if isinstance(body, dict) else None
    ids = []
    for v in raw if isinstance(raw, list) else []:
        try:
            u = uuid.UUID(str(v))
        except (ValueError, TypeError, AttributeError):
            continue
        if u not in ids:
            ids.append(u)
    members = assignable(conn, project_id)
    kept = [i for i in ids if i in members]
    if kept:
        return kept
    row = conn.execute("SELECT default_assignee_id FROM projects WHERE id = %s", (project_id,)).fetchone()
    default = row["default_assignee_id"] if row else None
    return [default] if default and default in members else []


def plain_list(items):
    items = list(items)
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def user_names(conn, ids):
    rows = {r["id"]: r["name"] for r in conn.execute(
        """SELECT id, COALESCE(NULLIF(trim(concat_ws(' ', first_name, last_name)), ''), display_name) AS name
             FROM users WHERE id = ANY(%s)""", (list(ids),)).fetchall()}
    return [rows.get(i, "someone") for i in ids]


def assignee_problem(conn, ws_id, project, template, assignees):
    """None, or (what the work item must still be, detail) under the template's assignee rule."""
    role_ids = list(template.get("assignee_role_ids") or [])
    required = bool(template.get("assignee_required"))
    if not role_ids:
        if required and not assignees:
            return "be assigned to somebody", {"required": True, "roles": [], "allowed": None, "wrong": []}
        return None
    if not required and not assignees:
        return None
    roles = org_roles(conn, ws_id, project["id"], role_ids)
    allowed = [h["user_id"] for r in roles for h in r["holders"] if h["in_project"]]
    detail = {"required": required, "roles": [r["name"] for r in roles], "allowed": [str(a) for a in allowed], "wrong": []}
    if not roles:
        return ("be assigned to the holder of a role that is no longer in the org chart, so the template's assignee rule cannot be met: "
                "change it under Templates in the project's settings"), detail

    def holder_text(r):
        if not r["holders"]:
            return f"the {r['name']} (nobody holds this role in the org chart today)"
        names = [h["name"] + ("" if h["in_project"] else f", who is not a member of the {project['name']} project") for h in r["holders"]]
        return f"the {r['name']} ({' or '.join(names)})"
    who = " or ".join(holder_text(r) for r in roles)
    if not assignees:
        if not allowed:
            return (f"be assigned to {who}; fill the role on the org chart (/org) or add its holder to the project first"), detail
        return f"be assigned to {who}", detail
    wrong = [a for a in assignees if a not in allowed]
    if not wrong:
        return None
    detail["wrong"] = [str(w) for w in wrong]
    names = user_names(conn, wrong)
    holds = "that role" if len(roles) == 1 else "those roles"
    return f"be assigned to {who} only, and {plain_list(names)} {'does' if len(names) == 1 else 'do'} not hold {holds}", detail


def refuse_if_missing(conn, ws_id, project, body, api=False):
    """Raise the 400 when a new work item of the project misses what its template requires, or is a work item
    of the Surveyor project with a priority (surveyor.py)."""
    surveyor.refuse_priority(project, body, creating=True)
    template, values = template_for(conn, project["id"], description_of(body))
    if template is None:
        return
    missing = [f["label"] for f in template["fields"] if f.get("required") and not values.get(f["label"].lower())]
    problem = assignee_problem(conn, ws_id, project, template, effective_assignees(conn, project["id"], body, api))
    if not missing and not problem:
        return
    text = f"Work item not created: the {project['name']} template \"{template['name']}\""
    if missing:
        what = and_list(missing)
        lines = and_list([f"{m}: …" for m in missing])
        text += (f" requires {what}. Fill {'it' if len(missing) == 1 else 'them'} in the create form (Add work item), "
                 f"or add {'the line' if len(missing) == 1 else 'the lines'} {lines} to the description.")
    if problem:
        text += (" It must also " if missing else " says a new work item must ") + problem[0] + "."
    raise ApiError(400, text, error_code=REFUSED, template=template["name"], missing=missing,
                   assignee=problem[1] if problem else None)


def refuse_if_role_may_not_create(conn, ws_id, user_id, is_admin):
    """The org chart's "Create tickets" set to No for the caller's role (or its level): 403, Plane is not called."""
    import orgchart                                     # here, as in org_roles
    key, what = orgchart.CREATE_KINDS["work_items"]
    reason = orgchart.refusal(conn, ws_id, workspace_today(conn, ws_id), user_id, is_admin, key, what)
    if reason:
        raise ApiError(403, "Work item not created: y" + reason[1:], error_code=MAY_NOT_CREATE)


def description_of(body):
    value = body.get("description_html") if isinstance(body, dict) else None
    return value if isinstance(value, str) else ""


@route("POST", "/templates/check/create", write=True)
def check_create(ctx):
    project = project_of(ctx)
    refuse_if_role_may_not_create(ctx.conn, ctx.ws_id, ctx.user_id, ctx.is_admin)
    refuse_if_missing(ctx.conn, ctx.ws_id, project, ctx.body)
    sid = plane.session_cookie(ctx.cookie)
    if not sid:
        raise ApiError(401, "Your Plane session has ended; sign in again")
    path = f"/api/workspaces/{quote(ctx.ws['slug'], safe='')}/projects/{project['id']}/issues/"
    return plane.forward(ctx.host, "POST", path, ctx.body, {"Cookie": f"session-id={sid}"})


@route("POST", "/templates/check/draft", write=True)
def check_draft(ctx):
    draft_id = as_uuid(ctx.query.get("draft"), "draft", required=True)
    refuse_if_role_may_not_create(ctx.conn, ctx.ws_id, ctx.user_id, ctx.is_admin)
    draft = ctx.conn.execute("SELECT project_id FROM draft_issues WHERE id = %s AND workspace_id = %s AND deleted_at IS NULL",
                             (draft_id, ctx.ws_id)).fetchone()
    if draft and draft["project_id"]:
        refuse_if_missing(ctx.conn, ctx.ws_id, project_of(ctx, draft["project_id"]), ctx.body)
    sid = plane.session_cookie(ctx.cookie)
    if not sid:
        raise ApiError(401, "Your Plane session has ended; sign in again")
    return plane.forward(ctx.host, "POST", f"/api/workspaces/{quote(ctx.ws['slug'], safe='')}/draft-to-issue/{draft_id}/",
                         ctx.body, {"Cookie": f"session-id={sid}"})


@route("POST", "/templates/check/api", write=True, auth=False)
def check_api(ctx):
    """The public API: no session, an API key. Only a key Plane would accept for this workspace is told
    about templates; anything else goes on to Plane, which answers it."""
    slug = ctx.query.get("workspace") or ""
    kind = ctx.query.get("kind")
    if kind not in ("issues", "work-items"):
        raise ApiError(404, "not found")
    project_id = as_uuid(ctx.query.get("project"), "project", required=True)
    key = ctx.headers.get("X-Api-Key") or ""
    ws = core.workspace_by_slug(ctx.conn, slug) if slug else None
    if ws and key:
        user_id = core.api_key_user(ctx.conn, key, ws["id"])
        project = ctx.conn.execute("SELECT id, name, identifier FROM projects WHERE id = %s AND workspace_id = %s AND deleted_at IS NULL",
                                   (project_id, ws["id"])).fetchone()
        if user_id and project and project_role(ctx.conn, project_id, user_id) is not None:
            member = core.membership(ctx.conn, ws["id"], user_id)
            refuse_if_role_may_not_create(ctx.conn, ws["id"], user_id, bool(member) and member["role"] == ADMIN)
            refuse_if_missing(ctx.conn, ws["id"], project, ctx.body, api=True)
    headers = {"X-Api-Key": key} if key else {}
    return plane.forward(ctx.host, "POST", f"/api/v1/workspaces/{quote(slug, safe='')}/projects/{project_id}/{kind}/", ctx.body, headers)
