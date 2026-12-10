"""Tasks: work items of the Tasks project (identifier TSK) with the business rules Plane lacks.

A task is a Plane work item; what Plane cannot hold is in custom_task (type, team, origin, chain
links, moved marker). Every write a person makes goes to Plane with that person's own session, so
Plane's history shows who did it; this module checks the rules first.

  GET    /org/api/tasks/meta                    what the pages need: statuses, types, departments, people, my rights
  POST   /org/api/tasks/setup                   create the Tasks project, its states and members (workspace admin)
  GET    /org/api/tasks?view=mine|team|created|waiting|all&department=&type=&status=&owner=&parent=&q=
                        &due_from=&due_to=&overdue=1&parents=1|only&archived=1
  POST   /org/api/tasks                         create a task (a person); an owner the caller may not assign
                                                to turns into that person's team queue ("routed" in the answer)
  GET    /org/api/tasks/{id}                    one task: fields, comments, history, chain, duplicates, attachments
  PATCH  /org/api/tasks/{id}                    status, owner, deadline (+reason), priority, dates, name, description
  POST   /org/api/tasks/{id}/take               take an unassigned task from the team queue
  POST   /org/api/tasks/{id}/release            the old lead lets a moved person's task go with them
  POST   /org/api/tasks/{id}/comments           add a comment {text, mentions: [user ids]}
  POST   /org/api/tasks/{id}/restore            un-archive
  (bulk reassign, duplicate links, saved filters and search are in tickets.py)
  GET    /org/api/task-types  POST /org/api/task-types  PATCH|DELETE /org/api/task-types/{id}
  GET    /org/api/intake-templates  POST ...  PATCH|DELETE /org/api/intake-templates/{id}
  POST   /org/api/intake-templates/{id}/key     new key for another system (shown once)
  POST   /org/api/intake-templates/{id}/submit  a person fills in the intake form
  POST   /org/api/intake/{id}                   another system submits (header X-Intake-Key; no sign-in)
"""

import hashlib
import html
import re
import secrets
import uuid

from psycopg.types.json import Jsonb

import audit
import avail
import notify
import orgchart
import plane
import settings
from core import (ApiError, as_bool, as_date, as_text, as_uuid, member_rows, person_name, project_by_identifier, route)
from taskrules import (OPEN_STATUSES, PRIORITIES, STATE_COLORS, STATUS_LABELS, STATUSES, add_working_days,
                       chain_order, clean_fields, intake_values, render_title, status_key)

PROJECT = {"name": "Tasks", "identifier": "TSK",
           "description": "Tasks and tickets, written by http://localhost/tasks. Each work item is one task: the assignee is its "
                          "one owner (none = waiting in the team queue), the due date is the deadline, the label is the task "
                          "type, the parent is the record it belongs to. Type, team and chain links are kept by org-api."}
TASK_SQL = """
SELECT i.id, i.sequence_id, i.name, i.priority, i.start_date, i.target_date, i.completed_at, i.created_at, i.updated_at, i.archived_at,
       i.parent_id, i.created_by_id, s.id AS state_id, s.name AS state_name, s."group" AS state_group,
       t.type_id, t.department_id, t.origin, coalesce(t.is_parent, false) AS is_parent, t.previous_issue_id, t.next_issue_id,
       t.moved_at, t.moved_from_user_id, t.moved_to_department_id, coalesce(t.escalation_level, 0) AS escalation_level,
       ARRAY(SELECT a.assignee_id FROM issue_assignees a WHERE a.issue_id = i.id AND a.deleted_at IS NULL ORDER BY a.created_at) AS assignee_ids
  FROM issues i
  JOIN states s ON s.id = i.state_id
  LEFT JOIN custom_task t ON t.issue_id = i.id
 WHERE i.project_id = %s AND i.deleted_at IS NULL AND i.archived_at IS NULL AND NOT i.is_draft"""
TASK_SQL_ANY = TASK_SQL.replace(" AND i.archived_at IS NULL", "")             # archived work items too
TASK_SQL_ARCHIVED = TASK_SQL.replace("i.archived_at IS NULL", "i.archived_at IS NOT NULL")


# --------------------------------------------------------------------------- the Tasks project

def board(conn, workspace_id):
    """The Tasks project with its states by status key, or None when it is not set up."""
    project = project_by_identifier(conn, workspace_id, PROJECT["identifier"])
    if not project:
        return None
    states = conn.execute(
        'SELECT id, name, "group", sequence FROM states WHERE project_id = %s AND deleted_at IS NULL ORDER BY sequence', (project["id"],)).fetchall()
    by_key = {}
    for s in states:
        by_key.setdefault(status_key(s["name"], s["group"]), s)
    return {"project": project, "states": by_key, "missing": [STATUS_LABELS[k] for k in STATUSES if k not in by_key]}


def require_board(ctx):
    b = board(ctx.conn, ctx.ws_id)
    if not b or b["missing"]:
        raise ApiError(409, "Tasks are not set up in this workspace yet: a workspace admin does that on the Admin page"
                       + (f" (missing status: {', '.join(b['missing'])})" if b else ""), not_set_up=True)
    return b


def open_limit(conn, workspace_id):
    return settings.get(conn, workspace_id, "open_task_limit")


def project_member_ids(conn, project_id):
    return {r["member_id"] for r in conn.execute(
        "SELECT member_id FROM project_members WHERE project_id = %s AND is_active AND deleted_at IS NULL", (project_id,)).fetchall()}


def ensure_member(ctx, b, user_id):
    """An owner must be a member of the Tasks project, or Plane silently drops the assignment."""
    if user_id in project_member_ids(ctx.conn, b["project"]["id"]):
        return
    try:
        plane.as_system(ctx.conn, ctx.ws, "POST", f"/projects/{b['project']['id']}/project-members/",
                        {"member": str(user_id), "role": 15})
    except ApiError as exc:
        raise ApiError(409, "That person is not a member of the Tasks project yet, and the system user could not add them "
                            f"({exc.message}). A workspace admin can add them on the Admin page (Set up tasks).")


@route("POST", "/tasks/setup", write=True)
def setup(ctx):
    """Create what tasks need in Plane, as the workspace admin who clicks: the project, the six
    statuses (Plane's defaults renamed, Blocked added), and every workspace member as a member."""
    if not ctx.is_admin:
        raise ApiError(403, "Only a workspace admin can set up tasks")
    slug, done = ctx.ws["slug"], []
    project = project_by_identifier(ctx.conn, ctx.ws_id, PROJECT["identifier"])
    if not project:
        made = plane.as_user(ctx, "POST", f"/api/workspaces/{slug}/projects/", {**PROJECT, "network": 2})
        project = {"id": uuid.UUID(made["id"]), "name": made["name"], "identifier": made["identifier"]}
        done.append("created the Tasks project (TSK)")
    base = f"/api/workspaces/{slug}/projects/{project['id']}"
    states = plane.as_user(ctx, "GET", f"{base}/states/")
    states = states if isinstance(states, list) else states.get("results", [])
    by_key = {}
    for s in sorted(states, key=lambda s: s.get("sequence") or 0):
        by_key.setdefault(status_key(s["name"], s["group"]), s)
    for key, (name, group) in STATUSES.items():
        have = by_key.get(key)
        if have and key != "blocked" and have["name"] != name and have["group"] == group:
            plane.as_user(ctx, "PATCH", f"{base}/states/{have['id']}/", {"name": name})
            done.append(f"renamed status \"{have['name']}\" to \"{name}\"")
        elif not have:
            seq = (by_key.get("in_progress") or {}).get("sequence") or 35000
            made = plane.as_user(ctx, "POST", f"{base}/states/", {"name": name, "group": group, "color": STATE_COLORS[key]})
            if key == "blocked":                         # Plane puts a new state last; Blocked belongs after In progress
                plane.as_user(ctx, "PATCH", f"{base}/states/{made['id']}/", {"sequence": seq + 5000})
            done.append(f"added status \"{name}\"")
    have = project_member_ids(ctx.conn, project["id"])
    new = [m for m in member_rows(ctx.conn, ctx.ws_id) if m["user_id"] not in have and m["workspace_role"] >= 15]
    if new:
        # Plane refuses a project role below the person's workspace role, so admins join as admins
        plane.as_user(ctx, "POST", f"{base}/members/",
                      {"members": [{"member_id": str(m["user_id"]), "role": 20 if m["workspace_role"] >= 20 else 15} for m in new]})
        done.append(f"added {len(new)} member(s) to the project")
    bot = plane.system_user(ctx.conn, ctx.ws_id)
    if done:
        audit.record(ctx, "settings", "tasks_set_up", "project", project["id"], "Set up tasks: " + "; ".join(done))
    return {"project": project, "done": done, "system_user": bool(bot),
            "next": None if bot else f"Run plane-app/org/setup-system.sh {slug} once, so that the system can create follow-up tasks"}


# --------------------------------------------------------------------------- who may see and do what

class Scope:
    """The caller's position: who they are in the chart, what they may see and whom they may assign."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.S = orgchart.structure_of(ctx)
        self.me = orgchart.person_of_user(self.S, ctx.user_id)
        self.perms = self.S.permissions(self.me, ctx.is_admin)
        self.visible = self.S.visible_department_ids(self.me, ctx.is_admin)        # None = every department
        self.assignable = self.S.assignable_department_ids(self.me, ctx.is_admin)  # None = anywhere
        self.own_department = self.S.roles[self.me["role_id"]]["department_id"] if self.me else None
        self.by_user = {p["user_id"]: p for p in self.S.active.values() if p["user_id"]}

    def department_of_user(self, user_id):
        p = self.by_user.get(user_id)
        return self.S.roles[p["role_id"]]["department_id"] if p else None

    def can_see(self, task):
        if self.visible is None or self.ctx.user_id in (task["owner_user_id"], task["created_by_id"]):
            return True
        if task["department_id"] is not None and task["department_id"] in self.visible:
            return True
        return task["owner_user_id"] is None and task["department_id"] is not None and task["department_id"] == self.own_department

    def leads(self, department_id):
        """True when the caller may run this department's queue (assign and reassign in it)."""
        if self.ctx.is_admin:
            return True
        if department_id is None or not (self.perms["can_assign"] or self.perms["can_reassign"]):
            return False
        return self.assignable is None or department_id in self.assignable

    def can_edit(self, task):
        return self.ctx.is_admin or self.ctx.user_id in (task["owner_user_id"], task["created_by_id"]) or self.leads(task["department_id"])


def shape(row, names=None, types=None, S=None):
    """A work item row as the pages get it."""
    owners = [u for u in (row["assignee_ids"] or [])]
    owner = owners[-1] if owners else None            # the latest assignee is the owner; more than one is repaired by the rules
    status = status_key(row["state_name"], row["state_group"])
    dept = S.departments.get(row["department_id"]) if S and row["department_id"] else None
    ttype = (types or {}).get(row["type_id"])
    return {
        "id": row["id"], "key": f"TSK-{row['sequence_id']}", "name": row["name"], "status": status, "status_label": STATUS_LABELS[status],
        "priority": row["priority"] or "none", "start_date": row["start_date"], "deadline": row["target_date"],
        "end_date": row["completed_at"], "created_at": row["created_at"], "updated_at": row["updated_at"],
        "owner_user_id": owner, "owner_name": (names or {}).get(owner) if owner else None, "extra_owner_count": max(0, len(owners) - 1),
        "created_by_id": row["created_by_id"], "created_by_name": (names or {}).get(row["created_by_id"]),
        "type_id": row["type_id"], "type_name": ttype["name"] if ttype else None,
        "department_id": row["department_id"], "department_name": dept["name"] if dept else None,
        "parent_id": row["parent_id"], "is_parent": row["is_parent"], "origin": row["origin"] or "plane",
        "previous_issue_id": row["previous_issue_id"], "next_issue_id": row["next_issue_id"],
        "moved": row["moved_at"] is not None, "moved_at": row["moved_at"], "moved_from_user_id": row["moved_from_user_id"],
        "moved_to_department_id": row["moved_to_department_id"], "escalation_level": row["escalation_level"],
        "open": status in OPEN_STATUSES, "archived": row["archived_at"] is not None, "archived_at": row["archived_at"],
    }


def names_of(conn, workspace_id):
    names = {m["user_id"]: person_name(m) for m in member_rows(conn, workspace_id)}
    for r in conn.execute("SELECT id FROM users WHERE is_bot AND username = %s", (f"system_bot_{workspace_id}",)).fetchall():
        names[r["id"]] = "System"
    return names


def types_of(conn, workspace_id, with_retired=True):
    rows = conn.execute(
        f"""SELECT id, name, description, default_department_id, default_priority, turnaround_days, next_type_id, recurrence,
                   label_id, retired_at FROM custom_task_type WHERE workspace_id = %s
                   {'' if with_retired else 'AND retired_at IS NULL'} ORDER BY lower(name)""", (workspace_id,)).fetchall()
    return {r["id"]: r for r in rows}


def load_task(ctx, b, issue_id, archived_too=False):
    row = ctx.conn.execute((TASK_SQL_ANY if archived_too else TASK_SQL) + " AND i.id = %s", (b["project"]["id"], issue_id)).fetchone()
    if not row:
        raise ApiError(404, "No such task")
    return row


# --------------------------------------------------------------------------- reads

@route("GET", "/tasks/meta")
def meta(ctx):
    sc = Scope(ctx)
    S, b = sc.S, board(ctx.conn, ctx.ws_id)
    ready = bool(b) and not b["missing"]
    types = types_of(ctx.conn, ctx.ws_id, with_retired=False)
    people = [p for p in S.active.values()]
    status = avail.for_users(ctx.conn, ctx.ws_id, [p["user_id"] for p in people if p["user_id"]], ctx.tz) if ready else {}
    members = project_member_ids(ctx.conn, b["project"]["id"]) if b else set()
    return {
        "ready": ready, "missing_statuses": b["missing"] if b else list(STATUS_LABELS.values()),
        "project": b["project"] if b else None, "system_user": bool(plane.system_user(ctx.conn, ctx.ws_id)),
        "statuses": [{"key": k, "label": STATUS_LABELS[k], "open": k in OPEN_STATUSES} for k in STATUSES],
        "priorities": list(PRIORITIES), "open_limit": open_limit(ctx.conn, ctx.ws_id), "today": ctx.today,
        "types": list(types.values()),
        "templates": ctx.conn.execute(
            """SELECT id, name, description, title_pattern, fields, first_type_ids FROM custom_intake_template
                WHERE workspace_id = %s AND retired_at IS NULL ORDER BY lower(name)""", (ctx.ws_id,)).fetchall(),
        "departments": [{"id": d["id"], "name": d["name"], "path": S.department_path(d["id"]),
                         "lead_user_id": (S.department_lead(d["id"]) or {}).get("user_id")} for d in S.departments.values()],
        "people": [{"person_id": p["id"], "user_id": p["user_id"], "name": p["full_name"], "role_name": S.roles[p["role_id"]]["name"],
                    "department_id": S.roles[p["role_id"]]["department_id"], "project_member": p["user_id"] in members,
                    "open_tasks": (status.get(p["user_id"]) or {}).get("open_tasks")}
                   for p in sorted(people, key=lambda p: p["full_name"].lower())],
        "me": {"user_id": ctx.user_id, "person_id": sc.me["id"] if sc.me else None, "department_id": sc.own_department,
               "is_admin": ctx.is_admin, "permissions": sc.perms, "visible_department_ids": sc.visible,
               "assignable_department_ids": sc.assignable,
               "can_manage_types": ctx.is_admin or sc.perms["can_edit_chart"]},
    }


@route("GET", "/tasks")
def list_tasks(ctx):
    b, sc, q = require_board(ctx), Scope(ctx), ctx.query
    view = q.get("view") or "mine"
    if view not in ("mine", "team", "created", "waiting", "all"):
        raise ApiError(400, "view must be mine, team, created, waiting or all")
    where, args = [], [b["project"]["id"]]
    if view == "mine":
        where.append("EXISTS (SELECT 1 FROM issue_assignees a WHERE a.issue_id = i.id AND a.deleted_at IS NULL AND a.assignee_id = %s)")
        args.append(ctx.user_id)
    elif view == "created":
        where.append("i.created_by_id = %s")
        args.append(ctx.user_id)
    elif view == "waiting":                      # tickets I created that wait on someone else
        where.append("""i.created_by_id = %s AND s."group" NOT IN ('completed', 'cancelled')
                        AND NOT EXISTS (SELECT 1 FROM issue_assignees a WHERE a.issue_id = i.id AND a.deleted_at IS NULL AND a.assignee_id = %s)""")
        args += [ctx.user_id, ctx.user_id]
    for key, op in (("due_from", ">="), ("due_to", "<=")):
        day = as_date(q.get(key), key)
        if day:
            where.append(f"i.target_date {op} %s")
            args.append(day)
    if q.get("overdue") == "1":
        where.append("""i.target_date < %s AND s."group" NOT IN ('completed', 'cancelled')""")
        args.append(ctx.today)
    department = as_uuid(q.get("department"), "department")
    if view == "team":
        department = department or sc.own_department
        if department is None:
            raise ApiError(400, "You are not in the org chart, so there is no team queue to show; choose a department")
    if department:
        where.append("t.department_id = %s")
        args.append(department)
    for key, col in (("type", "t.type_id"), ("parent", "i.parent_id")):
        value = as_uuid(q.get(key), key)
        if value:
            where.append(f"{col} = %s")
            args.append(value)
    owner = q.get("owner")
    if owner == "none":
        where.append("NOT EXISTS (SELECT 1 FROM issue_assignees a WHERE a.issue_id = i.id AND a.deleted_at IS NULL)")
    elif owner:
        where.append("EXISTS (SELECT 1 FROM issue_assignees a WHERE a.issue_id = i.id AND a.deleted_at IS NULL AND a.assignee_id = %s)")
        args.append(as_uuid(owner, "owner"))
    if q.get("q"):
        where.append("(i.name ILIKE %s OR ('TSK-' || i.sequence_id) ILIKE %s)")
        args += [f"%{q['q']}%", f"%{q['q']}%"]
    if q.get("parents") == "only":
        where.append("coalesce(t.is_parent, false)")
    elif q.get("parents") != "1" and not q.get("parent"):
        where.append("NOT coalesce(t.is_parent, false)")
    base = TASK_SQL_ARCHIVED if q.get("archived") == "1" else TASK_SQL
    sql = base + "".join(f" AND {w}" for w in where) + " ORDER BY i.target_date NULLS LAST, i.created_at LIMIT 1000"
    names, types = names_of(ctx.conn, ctx.ws_id), types_of(ctx.conn, ctx.ws_id)
    tasks = [shape(r, names, types, sc.S) for r in ctx.conn.execute(sql, args).fetchall()]
    statuses = [s for s in (q.get("status") or "").split(",") if s]
    if statuses == ["open"]:
        statuses = list(OPEN_STATUSES)
    tasks = [t for t in tasks if sc.can_see(t) and (not statuses or t["status"] in statuses)]
    parents = {}
    parent_ids = list({t["parent_id"] for t in tasks if t["parent_id"]})
    if parent_ids:
        parents = {r["id"]: shape(r, names, types, sc.S) for r in ctx.conn.execute(
            TASK_SQL_ANY + " AND i.id = ANY(%s)", (b["project"]["id"], parent_ids)).fetchall()}
    for t in tasks:
        t["overdue"] = bool(t["open"] and t["deadline"] and t["deadline"] < ctx.today)
        t["can_edit"] = sc.can_edit(t)
        t["can_take"] = bool(t["owner_user_id"] is None and t["open"] and not t["is_parent"]
                             and (sc.own_department == t["department_id"] or sc.leads(t["department_id"])))
        parent = parents.get(t["parent_id"])
        t["parent_key"], t["parent_name"] = (parent["key"], parent["name"]) if parent else (None, None)
        t["parent_can_open"] = bool(parent) and sc.can_see(parent)
    out = {"view": view, "department_id": department, "tasks": tasks}
    if view == "team":
        team = orgchart.team_view(ctx, sc.S, sc.me, department)
        out["members"], out["department"], out["lead_person_id"] = team["members"], team["department"], team["lead_person_id"]
        out["can_run_queue"] = sc.leads(department)
    return out


def activity_text(r, names, states=None, thing="task"):
    """One row of Plane's activity log as a readable phrase, or None for rows that are not shown."""
    field, states = r["field"], states or {}
    if field == "assignees":
        return (f"made {names.get(r['new_identifier'], r['new_value'] or 'someone')} the owner" if r["new_identifier"]
                else f"removed {names.get(r['old_identifier'], r['old_value'] or 'the owner')} as owner")
    if field == "state":
        old, new = states.get(str(r["old_identifier"])), states.get(str(r["new_identifier"]))
        return f"changed status from {old or r['old_value']} to {new or r['new_value']}"
    if field == "target_date":
        return f"changed the deadline from {r['old_value'] or 'none'} to {r['new_value'] or 'none'}"
    if field == "start_date":
        return f"set the start date to {r['new_value'] or 'none'}"
    if field == "priority":
        return f"changed priority from {r['old_value'] or 'none'} to {r['new_value'] or 'none'}"
    if field == "name":
        return f"renamed the {thing}"
    if field == "description":
        return "edited the description"
    if field == "archived_at":
        return f"archived the {thing}" if r["new_value"] == "archive" else f"restored the {thing} from the archive"
    if field is None and r["verb"] == "created":
        return f"created the {thing}"
    if r["verb"] == "deleted" and field in (None, "issue"):
        return f"deleted the {thing}"
    if field in ("labels", "parent"):
        return f"changed {field}"
    if field == "relates_to" or field == "duplicate":
        return "changed the duplicate links"
    if field == "attachment":
        return "added an attachment" if r["verb"] == "created" else "removed an attachment"
    return None


def activity_rows(conn, issue_id, names, states):
    """Plane's own activity log for the work item, as readable history lines (newest first)."""
    rows = conn.execute(
        """SELECT id, created_at, actor_id, verb, field, old_value, new_value, old_identifier, new_identifier, comment
             FROM issue_activities WHERE issue_id = %s AND deleted_at IS NULL ORDER BY created_at DESC LIMIT 200""", (issue_id,)).fetchall()
    out = []
    for r in rows:
        text = None if r["field"] == "comment" else activity_text(r, names, states)     # comments are listed on their own
        if not text:
            continue
        out.append({"id": r["id"], "at": r["created_at"], "actor_id": r["actor_id"], "actor_name": names.get(r["actor_id"], "Someone"),
                    "field": r["field"] or "created", "text": text,
                    "owner_user_id": r["new_identifier"] if r["field"] == "assignees" else None})
    return out


@route("GET", "/tasks/{id}")
def get_task(ctx):
    b, sc = require_board(ctx), Scope(ctx)
    names, types = names_of(ctx.conn, ctx.ws_id), types_of(ctx.conn, ctx.ws_id)
    row = load_task(ctx, b, ctx.uuid_param(), archived_too=True)
    task = shape(row, names, types, sc.S)
    if not sc.can_see(task):
        raise ApiError(403, "This task is outside what your role lets you see")
    extra = ctx.conn.execute("SELECT description_html FROM issues WHERE id = %s", (task["id"],)).fetchone()
    task["description_html"] = extra["description_html"] or ""
    task["overdue"] = bool(task["open"] and task["deadline"] and task["deadline"] < ctx.today)
    states = {str(s["id"]): STATUS_LABELS[k] for k, s in b["states"].items()}
    related = ctx.conn.execute(TASK_SQL_ANY + " AND (i.parent_id = %s OR i.id = ANY(%s))",
                               (b["project"]["id"], task["id"] if task["is_parent"] else task["parent_id"],
                                [x for x in (task["parent_id"], task["previous_issue_id"], task["next_issue_id"]) if x])).fetchall()
    related = {r["id"]: shape(r, names, types, sc.S) for r in related}
    for t in related.values():
        t["can_open"] = sc.can_see(t)
    siblings = chain_order([t for t in related.values() if t["parent_id"] == (task["id"] if task["is_parent"] else task["parent_id"])
                            and t["parent_id"] is not None])
    comments = ctx.conn.execute(
        """SELECT c.id, c.comment_html, c.created_at, c.actor_id FROM issue_comments c
            WHERE c.issue_id = %s AND c.deleted_at IS NULL ORDER BY c.created_at""", (task["id"],)).fetchall()
    intake = ctx.conn.execute(
        """SELECT t.template_id, t.intake_data, tpl.name AS template_name, tpl.fields FROM custom_task t
             LEFT JOIN custom_intake_template tpl ON tpl.id = t.template_id WHERE t.issue_id = %s""", (task["id"],)).fetchone()
    return {
        "task": task, "can_edit": sc.can_edit(task), "can_run_queue": sc.leads(task["department_id"]),
        "can_take": task["owner_user_id"] is None and task["open"] and not task["is_parent"]
                    and (sc.own_department == task["department_id"] or sc.leads(task["department_id"])),
        "parent": related.get(task["parent_id"]), "previous": related.get(task["previous_issue_id"]), "next": related.get(task["next_issue_id"]),
        "chain": siblings, "intake": intake["intake_data"] if intake else None,
        # the template's own labels (also when it was retired since), so the page need not guess them from the keys
        "intake_template_name": intake["template_name"] if intake else None,
        "intake_fields": (intake["fields"] or []) if intake and intake["intake_data"] else [],
        "comments": [{"id": c["id"], "html": show_mentions(c["comment_html"], names), "at": c["created_at"], "actor_id": c["actor_id"],
                      "actor_name": names.get(c["actor_id"], "Someone")} for c in comments],
        "history": activity_rows(ctx.conn, task["id"], names, states),
        "duplicates": duplicates_of(ctx, b, task["id"], names, types, sc),
        "attachments": attachments_of(ctx, b, task["id"], names),
        # Plane's own attachment endpoints, which the page calls with the person's session (see docs: three steps)
        "attachment_api": f"/api/assets/v2/workspaces/{ctx.ws['slug']}/projects/{b['project']['id']}/issues/{task['id']}/attachments/",
        "plane_url": f"/{ctx.ws['slug']}/browse/TSK-{row['sequence_id']}/",
    }


MENTION_RE = re.compile(r'<mention-component\b[^>]*?entity_identifier="([0-9a-fA-F-]{36})"[^>]*>(?:\s*</mention-component>)?')


def show_mentions(comment_html, names):
    """Plane stores a mention as an empty <mention-component>; the pages get it as readable text."""
    def name(m):
        try:
            who = names.get(uuid.UUID(m.group(1)))
        except ValueError:
            who = None
        return f'<span class="mention">@{html.escape(who or "someone")}</span>'
    return MENTION_RE.sub(name, comment_html or "")


def mention_ids(comment_html):
    out = []
    for m in MENTION_RE.finditer(comment_html or ""):
        try:
            out.append(uuid.UUID(m.group(1)))
        except ValueError:
            pass
    return out


def duplicates_of(ctx, b, issue_id, names, types, sc):
    ids = [r["other"] for r in ctx.conn.execute(
        """SELECT CASE WHEN r.issue_id = %s THEN r.related_issue_id ELSE r.issue_id END AS other
             FROM issue_relations r
            WHERE r.relation_type = 'duplicate' AND r.deleted_at IS NULL AND (r.issue_id = %s OR r.related_issue_id = %s)""",
        (issue_id, issue_id, issue_id)).fetchall()]
    if not ids:
        return []
    rows = ctx.conn.execute(TASK_SQL_ANY + " AND i.id = ANY(%s)", (b["project"]["id"], ids)).fetchall()
    return [{k: t[k] for k in ("id", "key", "name", "status", "status_label", "owner_name", "archived")}
            for t in (shape(r, names, types, sc.S) for r in rows)]


def attachments_of(ctx, b, issue_id, names):
    rows = ctx.conn.execute(
        """SELECT id, attributes, size, created_at, created_by_id FROM file_assets
            WHERE issue_id = %s AND entity_type = 'ISSUE_ATTACHMENT' AND is_uploaded AND deleted_at IS NULL AND NOT is_deleted
            ORDER BY created_at""", (issue_id,)).fetchall()
    base = f"/api/assets/v2/workspaces/{ctx.ws['slug']}/projects/{b['project']['id']}/issues/{issue_id}/attachments/"
    return [{"id": r["id"], "name": (r["attributes"] or {}).get("name") or "file", "type": (r["attributes"] or {}).get("type"),
             "size": int(r["size"] or (r["attributes"] or {}).get("size") or 0), "at": r["created_at"],
             "by_name": names.get(r["created_by_id"], "Someone"), "url": f"{base}{r['id']}/"} for r in rows]


# --------------------------------------------------------------------------- rules for an owner

def check_owner(ctx, sc, b, owner_user_id, confirm, current_owner=None, taking=False, reassign=False):
    """May `owner_user_id` become the owner? Raises 409 with a reason; returns their department."""
    person = sc.by_user.get(owner_user_id)
    if not person:
        raise ApiError(400, "The owner must be someone who is in the org chart today and has a Plane login")
    dept = sc.S.roles[person["role_id"]]["department_id"]
    if owner_user_id != ctx.user_id:
        right = "can_reassign" if reassign else "can_assign"
        if not ctx.is_admin and not sc.perms[right]:
            raise ApiError(403, "Your role may not " + ("reassign tasks" if reassign else "assign tasks to other people")
                           + "; leave the owner empty and the task waits in the team queue")
        if not ctx.is_admin and sc.assignable is not None and dept not in sc.assignable:
            raise ApiError(403, f"Your role may not assign to {sc.S.departments[dept]['name']}; "
                                "leave the owner empty and the task goes to that team's queue")
    state = avail.for_users(ctx.conn, ctx.ws_id, [owner_user_id], ctx.tz)[owner_user_id]
    limit, n = open_limit(ctx.conn, ctx.ws_id), state["open_tasks"] or 0
    if owner_user_id != current_owner and n >= limit:
        if taking:
            raise ApiError(409, f"You already have {n} open tasks; the limit for taking more is {limit}", over_limit=True)
        if not confirm:
            raise ApiError(409, f"{person['full_name']} already has {n} open tasks (the limit is {limit}). Assign anyway?",
                           needs_confirm=True, open_tasks=n)
    ensure_member(ctx, b, owner_user_id)
    return dept


def clean_dates(start, deadline):
    if start and deadline and start > deadline:
        raise ApiError(400, "The start date cannot be after the deadline")


def text_html(text):
    """Plain text typed on a custom page, as the HTML Plane stores (escaped, one <p> per line)."""
    lines = [html.escape(line) for line in (text or "").replace("\r", "").split("\n")]
    return "".join(f"<p>{line}</p>" for line in lines) or "<p></p>"


def track(conn, ws_id, project_id, issue_id, **fields):
    """Create or update the custom_task row of a work item."""
    cols = ["issue_id", "workspace_id", "project_id", *fields]
    updates = ", ".join(f"{k} = EXCLUDED.{k}" for k in fields) or "updated_at = now()"
    conn.execute(
        f"""INSERT INTO custom_task ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})
            ON CONFLICT (issue_id) DO UPDATE SET {updates}, updated_at = now()""",
        (issue_id, ws_id, project_id, *[Jsonb(v) if isinstance(v, (dict, list)) and k == "intake_data" else v for k, v in fields.items()]))


# --------------------------------------------------------------------------- create and change

@route("POST", "/tasks", write=True)
def create_task(ctx):
    b, sc, body = require_board(ctx), Scope(ctx), ctx.body
    if not ctx.is_admin and not sc.perms["can_create_tickets"]:
        raise ApiError(403, "Your role may not create tasks")
    name = as_text(body.get("name"), "name", required=True, limit=250)
    types = types_of(ctx.conn, ctx.ws_id, with_retired=False)
    type_id = as_uuid(body.get("type_id"), "type_id")
    ttype = types.get(type_id) if type_id else None
    if type_id and not ttype:
        raise ApiError(400, "The task type does not exist (or is retired)")
    owner = as_uuid(body.get("owner_user_id"), "owner_user_id")
    department = as_uuid(body.get("department_id"), "department_id")
    if department and department not in sc.S.departments:
        raise ApiError(400, "The team (department) does not exist (or is retired)")
    routed = None
    if owner:
        try:
            department = check_owner(ctx, sc, b, owner, body.get("confirm") is True)   # the team is the owner's
        except ApiError as exc:
            if exc.code != 403:
                raise
            # may not assign directly: the ticket drops on that person's team queue and its creator follows it
            wanted = sc.by_user[owner]
            department = sc.S.roles[wanted["role_id"]]["department_id"]
            routed = {"wanted_owner_name": wanted["full_name"], "department_name": sc.S.departments[department]["name"],
                      "message": f"Your role may not assign to {wanted['full_name']} directly, so the ticket is waiting in the "
                                 f"{sc.S.departments[department]['name']} team queue. You follow it under \"Created by me\"."}
            owner = None
    else:
        department = department or (ttype["default_department_id"] if ttype else None) or sc.own_department
        if department is None:
            raise ApiError(400, "Choose a team: the task has no owner and its type has no default team")
    priority = body.get("priority") or (ttype["default_priority"] if ttype else "none")
    if priority not in PRIORITIES:
        raise ApiError(400, f"priority must be one of {', '.join(PRIORITIES)}")
    start = as_date(body.get("start_date"), "start_date")
    deadline = as_date(body.get("deadline"), "deadline")
    if deadline is None and ttype and ttype["turnaround_days"] is not None:
        deadline = add_working_days(start or ctx.today, ttype["turnaround_days"])
    clean_dates(start, deadline)
    parent = as_uuid(body.get("parent_id"), "parent_id")
    if parent:
        load_task(ctx, b, parent)
    status = "todo" if owner else "backlog"
    payload = {"name": name, "description_html": text_html(as_text(body.get("description"), "description", limit=20000)),
               "state_id": str(b["states"][status]["id"]), "priority": priority,
               "assignee_ids": [str(owner)] if owner else [], "label_ids": [str(ttype["label_id"])] if ttype and ttype["label_id"] else [],
               "start_date": start.isoformat() if start else None, "target_date": deadline.isoformat() if deadline else None,
               "parent_id": str(parent) if parent else None}
    made = plane.as_user(ctx, "POST", f"/api/workspaces/{ctx.ws['slug']}/projects/{b['project']['id']}/issues/", payload)
    issue_id = uuid.UUID(made["id"])
    track(ctx.conn, ctx.ws_id, b["project"]["id"], issue_id, type_id=type_id, department_id=department, origin="person")
    task = shape(load_task(ctx, b, issue_id), names_of(ctx.conn, ctx.ws_id), types, sc.S)
    if not owner:
        lead = sc.S.department_lead(department)
        if lead and lead["user_id"] and lead["user_id"] != ctx.user_id:
            notify.send(ctx.conn, ctx.ws_id, lead["user_id"], "queue", f"{task['key']} is waiting in the {task['department_name']} queue: {name}",
                        f"Created by {person_name(ctx.user)}, no owner yet.", issue_id, dedupe=f"queue:{issue_id}")
    return {"task": task, "routed": routed}


def post_comment(ctx, b, issue_id, html_text):
    plane.as_user(ctx, "POST", f"/api/workspaces/{ctx.ws['slug']}/projects/{b['project']['id']}/issues/{issue_id}/comments/",
                  {"comment_html": html_text})


@route("PATCH", "/tasks/{id}", write=True)
def update_task(ctx):
    b, sc, body = require_board(ctx), Scope(ctx), ctx.body
    names, types = names_of(ctx.conn, ctx.ws_id), types_of(ctx.conn, ctx.ws_id)
    row = load_task(ctx, b, ctx.uuid_param())
    task = shape(row, names, types, sc.S)
    if not sc.can_see(task):
        raise ApiError(403, "This task is outside what your role lets you see")
    if not sc.can_edit(task):
        raise ApiError(403, "Only the owner, the person who created it, or whoever runs its team's queue can change this task")
    payload, tracked, comments = {}, {}, []

    if "name" in body:
        payload["name"] = as_text(body["name"], "name", required=True, limit=250)
    if "description" in body:
        payload["description_html"] = text_html(as_text(body["description"], "description", limit=20000))
    if "priority" in body:
        if body["priority"] not in PRIORITIES:
            raise ApiError(400, f"priority must be one of {', '.join(PRIORITIES)}")
        payload["priority"] = body["priority"]
    start = as_date(body["start_date"], "start_date") if "start_date" in body else task["start_date"]
    deadline = as_date(body["deadline"], "deadline") if "deadline" in body else task["deadline"]
    if "start_date" in body and start != task["start_date"]:
        payload["start_date"] = start.isoformat() if start else None
    if "deadline" in body and deadline != task["deadline"]:
        reason = as_text(body.get("deadline_reason"), "deadline_reason", limit=1000)
        if task["deadline"] is not None and not reason:
            raise ApiError(400, "Give a reason for changing the deadline", needs_reason=True)
        payload["target_date"] = deadline.isoformat() if deadline else None
        if task["deadline"] is not None:
            comments.append(f"<p><strong>Deadline changed</strong> from {task['deadline'].isoformat()} to "
                            f"{deadline.isoformat() if deadline else 'none'}. Reason: {html.escape(reason)}</p>")
    clean_dates(start, deadline)

    if "owner_user_id" in body:
        owner = as_uuid(body["owner_user_id"], "owner_user_id")
        if owner is not None and task["is_parent"]:
            raise ApiError(400, "A record has no owner: its tasks have")
        if owner != task["owner_user_id"] or task["extra_owner_count"]:
            if owner is None:
                if not (ctx.user_id == task["owner_user_id"] or sc.leads(task["department_id"])):
                    raise ApiError(403, "Only the owner or whoever runs the team's queue can put a task back in the queue")
            else:
                if owner == ctx.user_id and task["owner_user_id"] is None:
                    dept = check_owner(ctx, sc, b, owner, False, taking=True)
                else:
                    if not ctx.is_admin and owner != ctx.user_id and not (sc.leads(task["department_id"]) or ctx.user_id == task["owner_user_id"]):
                        raise ApiError(403, "Only the owner or whoever runs the team's queue can hand this task to someone else")
                    dept = check_owner(ctx, sc, b, owner, body.get("confirm") is True, current_owner=task["owner_user_id"],
                                       reassign=task["owner_user_id"] is not None)
                # the team changes only when the new owner is in another department
                if dept != task["department_id"]:
                    tracked["department_id"] = dept
                tracked.update(moved_at=None, moved_from_user_id=None, moved_to_department_id=None)
            payload["assignee_ids"] = [str(owner)] if owner else []
            note = as_text(body.get("handover_note"), "handover_note", limit=2000)
            if note:
                comments.append(f"<p><strong>Handover note:</strong> {html.escape(note)}</p>")
            if owner and task["status"] == "backlog" and "status" not in body:
                payload["state_id"] = str(b["states"]["todo"]["id"])
            if owner is None and task["status"] == "todo" and "status" not in body:
                payload["state_id"] = str(b["states"]["backlog"]["id"])
    if "department_id" in body and "department_id" not in tracked:
        dept = as_uuid(body["department_id"], "department_id", required=True)
        if dept not in sc.S.departments:
            raise ApiError(400, "The team (department) does not exist (or is retired)")
        if dept != task["department_id"]:
            if (payload.get("assignee_ids", [task["owner_user_id"]] if task["owner_user_id"] else [])):
                raise ApiError(400, "A task follows its owner's team; put it back in the queue (no owner) to send it to another team")
            tracked["department_id"] = dept
    if "status" in body:
        if body["status"] not in STATUSES:
            raise ApiError(400, f"status must be one of {', '.join(STATUSES)}")
        if body["status"] != task["status"]:
            payload["state_id"] = str(b["states"][body["status"]]["id"])
            if body["status"] == "in_progress" and start is None and (deadline is None or ctx.today <= deadline):
                # work started today. An overdue task keeps an empty start date: Plane refuses a start
                # after the due date, and the history shows when it went In progress anyway.
                payload["start_date"] = ctx.today.isoformat()
            if body["status"] == "blocked":
                reason = as_text(body.get("blocked_reason"), "blocked_reason", limit=1000)
                if reason:
                    comments.append(f"<p><strong>Blocked:</strong> {html.escape(reason)}</p>")

    if payload:
        plane.as_user(ctx, "PATCH", f"/api/workspaces/{ctx.ws['slug']}/projects/{b['project']['id']}/issues/{task['id']}/", payload)
    if tracked or row["type_id"] is None and row["origin"] is None:
        track(ctx.conn, ctx.ws_id, b["project"]["id"], task["id"], **tracked)
    for c in comments:
        post_comment(ctx, b, task["id"], c)
    return {"task": shape(load_task(ctx, b, task["id"]), names, types, sc.S)}


@route("POST", "/tasks/{id}/take", write=True)
def take_task(ctx):
    b, sc = require_board(ctx), Scope(ctx)
    task = shape(load_task(ctx, b, ctx.uuid_param()), {}, {}, sc.S)
    if task["is_parent"]:
        raise ApiError(400, "A record has no owner: its tasks have")
    if task["owner_user_id"] is not None:
        raise ApiError(409, "Someone already owns this task")
    if not task["open"]:
        raise ApiError(409, "This task is closed")
    if not (task["department_id"] == sc.own_department or sc.leads(task["department_id"])):
        raise ApiError(403, "You can take tasks from your own team's queue")
    dept = check_owner(ctx, sc, b, ctx.user_id, False, taking=True)
    payload = {"assignee_ids": [str(ctx.user_id)]}
    if task["status"] == "backlog":
        payload["state_id"] = str(b["states"]["todo"]["id"])
    plane.as_user(ctx, "PATCH", f"/api/workspaces/{ctx.ws['slug']}/projects/{b['project']['id']}/issues/{task['id']}/", payload)
    if dept != task["department_id"]:
        track(ctx.conn, ctx.ws_id, b["project"]["id"], task["id"], department_id=dept)
    return {"task": shape(load_task(ctx, b, task["id"]), names_of(ctx.conn, ctx.ws_id), types_of(ctx.conn, ctx.ws_id), sc.S)}


@route("POST", "/tasks/{id}/release", write=True)
def release_task(ctx):
    """A person moved to another department and their open task stayed, marked, in the old team's
    queue view. The old lead releases it: the task goes with the person to their new team."""
    b, sc = require_board(ctx), Scope(ctx)
    task = shape(load_task(ctx, b, ctx.uuid_param()), {}, {}, sc.S)
    if not task["moved"]:
        raise ApiError(409, "This task is not waiting to be released")
    if not sc.leads(task["department_id"]):
        raise ApiError(403, "Only whoever runs the old team's queue can release this task")
    new_dept = sc.department_of_user(task["owner_user_id"]) or task["moved_to_department_id"] or task["department_id"]
    track(ctx.conn, ctx.ws_id, b["project"]["id"], task["id"], department_id=new_dept, moved_at=None, moved_from_user_id=None,
          moved_to_department_id=None)
    name = sc.S.departments[new_dept]["name"] if new_dept in sc.S.departments else "the new team"
    post_comment(ctx, b, task["id"], f"<p>Released to {html.escape(name)}: the task follows its owner to their new team.</p>")
    return {"task": shape(load_task(ctx, b, task["id"]), names_of(ctx.conn, ctx.ws_id), types_of(ctx.conn, ctx.ws_id), sc.S)}


@route("POST", "/tasks/{id}/comments", write=True)
def add_comment(ctx):
    b, sc = require_board(ctx), Scope(ctx)
    task = shape(load_task(ctx, b, ctx.uuid_param()), {}, {}, sc.S)
    if not sc.can_see(task):
        raise ApiError(403, "This task is outside what your role lets you see")
    text = as_text(ctx.body.get("text"), "text", required=True, limit=10000)
    body = text_html(text)
    mentions = ctx.body.get("mentions") or []
    if not isinstance(mentions, list):
        raise ApiError(400, "mentions must be a list of user ids")
    for user_id in dict.fromkeys(as_uuid(v, "mentions", required=True) for v in mentions):
        person = sc.by_user.get(user_id)
        if not person:
            raise ApiError(400, "Only people who are in the org chart today can be mentioned")
        # Plane's own mention node: its editor shows it as @Name, and Plane notifies the person
        node = (f'<mention-component entity_identifier="{user_id}" entity_name="user_mention" id="{uuid.uuid4()}">'
                "</mention-component>")
        marker = "@" + html.escape(person["full_name"])
        body = body.replace(marker, node, 1) if marker in body else body + f"<p>{node}</p>"
    post_comment(ctx, b, task["id"], body)
    return {"ok": True, "mentioned": len(mentions)}


@route("POST", "/tasks/{id}/restore", write=True)
def restore_task(ctx):
    """Bring an archived task back into the lists (Plane's own un-archive, as the caller)."""
    b, sc = require_board(ctx), Scope(ctx)
    task = shape(load_task(ctx, b, ctx.uuid_param(), archived_too=True), {}, {}, sc.S)
    if not task["archived"]:
        raise ApiError(409, "This task is not archived")
    if not sc.can_edit(task):
        raise ApiError(403, "Only the owner, the person who created it, or whoever runs its team's queue can restore this task")
    plane.as_user(ctx, "DELETE", f"/api/workspaces/{ctx.ws['slug']}/projects/{b['project']['id']}/issues/{task['id']}/archive/")
    return {"task": shape(load_task(ctx, b, task["id"], archived_too=True), names_of(ctx.conn, ctx.ws_id), types_of(ctx.conn, ctx.ws_id), sc.S)}


# --------------------------------------------------------------------------- task types

def require_manager(ctx):
    sc = Scope(ctx)
    if not (ctx.is_admin or sc.perms["can_edit_chart"]):
        raise ApiError(403, "Only workspace admins and HR (a role that may edit the chart) maintain task types and intake templates")
    return sc


def type_fields(ctx, sc, body, current=None):
    """The validated fields of a task type present in the request body."""
    out = {}
    if "name" in body or current is None:
        out["name"] = as_text(body.get("name"), "name", required=True, limit=120)
        taken = ctx.conn.execute(
            "SELECT 1 FROM custom_task_type WHERE workspace_id = %s AND lower(name) = lower(%s) AND retired_at IS NULL AND id IS DISTINCT FROM %s",
            (ctx.ws_id, out["name"], current["id"] if current else None)).fetchone()
        if taken:
            raise ApiError(409, f"There is already a task type called \"{out['name']}\"")
    if "description" in body:
        out["description"] = as_text(body["description"], "description", limit=1000)
    if "default_department_id" in body:
        dept = as_uuid(body["default_department_id"], "default_department_id")
        if dept is not None and dept not in sc.S.departments:
            raise ApiError(400, "The default team does not exist (or is retired)")
        out["default_department_id"] = dept
    if "default_priority" in body:
        if body["default_priority"] not in PRIORITIES:
            raise ApiError(400, f"default_priority must be one of {', '.join(PRIORITIES)}")
        out["default_priority"] = body["default_priority"]
    if "turnaround_days" in body:
        days = body["turnaround_days"]
        if days is not None and (not isinstance(days, int) or isinstance(days, bool) or not 0 <= days <= 365):
            raise ApiError(400, "turnaround_days must be a whole number of working days between 0 and 365, or empty")
        out["turnaround_days"] = days
    if "next_type_id" in body:
        nxt = as_uuid(body["next_type_id"], "next_type_id")
        types = types_of(ctx.conn, ctx.ws_id, with_retired=False)
        if nxt is not None:
            if nxt not in types:
                raise ApiError(400, "The next type does not exist (or is retired)")
            seen, cur = {current["id"]} if current else set(), nxt
            while cur is not None:                      # a chain must end: no type may lead back to itself
                if cur in seen:
                    raise ApiError(400, "That would make the chain go round in a circle")
                seen.add(cur)
                cur = types[cur]["next_type_id"] if cur in types else None
        out["next_type_id"] = nxt
    if "recurrence" in body:
        if body["recurrence"] not in ("none", "weekly", "monthly"):
            raise ApiError(400, "recurrence must be none, weekly or monthly")
        out["recurrence"] = body["recurrence"]
    # a task the system creates goes to the type's default team: without one it would be in no queue
    merged = {**(current or {}), **out}
    if merged.get("default_department_id") is None:
        if merged.get("recurrence", "none") != "none":
            raise ApiError(400, "A weekly or monthly type needs a default team: its tasks are created for that team")
        if current:
            types = types_of(ctx.conn, ctx.ws_id, with_retired=False)
            before = next((t["name"] for t in types.values() if t["next_type_id"] == current["id"]), None)
            if before:
                raise ApiError(400, f"\"{before}\" has this type as its next type, so it needs a default team")
            used = ctx.conn.execute(
                "SELECT name FROM custom_intake_template WHERE workspace_id = %s AND retired_at IS NULL AND %s = ANY(first_type_ids)",
                (ctx.ws_id, current["id"])).fetchone()
            if used:
                raise ApiError(400, f"Intake template \"{used['name']}\" starts with this type, so it needs a default team")
    if out.get("next_type_id") is not None:
        nxt_type = types_of(ctx.conn, ctx.ws_id, with_retired=False)[out["next_type_id"]]
        if nxt_type["default_department_id"] is None:
            raise ApiError(400, f"\"{nxt_type['name']}\" has no default team, so it cannot be a next type: give it a default team first")
    return out


def sync_label(ctx, b, name, label_id=None):
    """The Plane label that mirrors a task type (so the type shows in Plane's own lists too)."""
    base = f"/api/workspaces/{ctx.ws['slug']}/projects/{b['project']['id']}/issue-labels/"
    if label_id:
        plane.as_user(ctx, "PATCH", f"{base}{label_id}/", {"name": name})
        return label_id
    have = ctx.conn.execute("SELECT id FROM labels WHERE project_id = %s AND lower(name) = lower(%s) AND deleted_at IS NULL",
                            (b["project"]["id"], name)).fetchone()
    if have:
        return have["id"]
    return uuid.UUID(plane.as_user(ctx, "POST", base, {"name": name, "color": "#2a78d6"})["id"])


@route("GET", "/task-types")
def list_types(ctx):
    counts = {r["type_id"]: r["n"] for r in ctx.conn.execute(
        "SELECT type_id, count(*) AS n FROM custom_task WHERE workspace_id = %s AND type_id IS NOT NULL GROUP BY type_id", (ctx.ws_id,)).fetchall()}
    return {"types": [{**t, "task_count": counts.get(t["id"], 0)} for t in types_of(ctx.conn, ctx.ws_id).values()]}


@route("POST", "/task-types", write=True)
def create_type(ctx):
    sc, b = require_manager(ctx), require_board(ctx)
    fields = type_fields(ctx, sc, ctx.body)
    fields["label_id"] = sync_label(ctx, b, fields["name"])
    cols = ["workspace_id", *fields]
    row = ctx.conn.execute(
        f"INSERT INTO custom_task_type ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) RETURNING id",
        (ctx.ws_id, *fields.values())).fetchone()
    audit.record(ctx, "settings", "task_type_added", "task_type", row["id"], f"Added task type \"{fields['name']}\"", after=fields)
    return {"type": types_of(ctx.conn, ctx.ws_id)[row["id"]]}


@route("PATCH", "/task-types/{id}", write=True)
def update_type(ctx):
    sc, b = require_manager(ctx), require_board(ctx)
    current = types_of(ctx.conn, ctx.ws_id).get(ctx.uuid_param())
    if not current or current["retired_at"]:
        raise ApiError(404, "No such task type")
    fields = type_fields(ctx, sc, ctx.body, current)
    if fields.get("name") and fields["name"] != current["name"]:
        fields["label_id"] = sync_label(ctx, b, fields["name"], current["label_id"])
    orgchart.update_row(ctx.conn, "custom_task_type", current["id"], fields)
    changed = {k: v for k, v in fields.items() if current.get(k) != v}
    if changed:
        audit.record(ctx, "settings", "task_type_changed", "task_type", current["id"],
                     f"Changed task type \"{current['name']}\": {', '.join(changed)}",
                     before={k: current.get(k) for k in changed}, after=changed)
    return {"type": types_of(ctx.conn, ctx.ws_id)[current["id"]]}


@route("DELETE", "/task-types/{id}", write=True)
def retire_type(ctx):
    require_manager(ctx)
    current = types_of(ctx.conn, ctx.ws_id).get(ctx.uuid_param())
    if not current or current["retired_at"]:
        raise ApiError(404, "No such task type")
    used = ctx.conn.execute(
        """SELECT name FROM custom_intake_template WHERE workspace_id = %s AND retired_at IS NULL AND %s = ANY(first_type_ids)""",
        (ctx.ws_id, current["id"])).fetchall()
    if used:
        raise ApiError(400, f"Intake template \"{used[0]['name']}\" starts with this type; change the template first")
    ctx.conn.execute("UPDATE custom_task_type SET next_type_id = NULL, updated_at = now() WHERE workspace_id = %s AND next_type_id = %s",
                     (ctx.ws_id, current["id"]))
    ctx.conn.execute("UPDATE custom_task_type SET retired_at = now(), updated_at = now() WHERE id = %s", (current["id"],))
    audit.record(ctx, "settings", "task_type_retired", "task_type", current["id"], f"Retired task type \"{current['name']}\"", before=current)
    return {"retired": current["id"]}


# --------------------------------------------------------------------------- intake templates

TEMPLATE_COLS = "id, name, description, title_pattern, fields, first_type_ids, key_hint, (key_hash IS NOT NULL) AS has_key, retired_at"


def template_fields(ctx, body, current=None):
    out = {}
    if "name" in body or current is None:
        out["name"] = as_text(body.get("name"), "name", required=True, limit=120)
        taken = ctx.conn.execute(
            "SELECT 1 FROM custom_intake_template WHERE workspace_id = %s AND lower(name) = lower(%s) AND retired_at IS NULL AND id IS DISTINCT FROM %s",
            (ctx.ws_id, out["name"], current["id"] if current else None)).fetchone()
        if taken:
            raise ApiError(409, f"There is already an intake template called \"{out['name']}\"")
    if "description" in body:
        out["description"] = as_text(body["description"], "description", limit=1000)
    if "title_pattern" in body or current is None:
        out["title_pattern"] = as_text(body.get("title_pattern"), "title_pattern", required=True, limit=250)
    if "fields" in body or current is None:
        try:
            out["fields"] = Jsonb(clean_fields(body.get("fields") or []))
        except ValueError as exc:
            raise ApiError(400, str(exc))
    if "first_type_ids" in body or current is None:
        ids = body.get("first_type_ids") or []
        if not isinstance(ids, list):
            raise ApiError(400, "first_type_ids must be a list of task type ids")
        ids = [as_uuid(v, "first_type_ids", required=True) for v in ids]
        types = types_of(ctx.conn, ctx.ws_id, with_retired=False)
        if any(i not in types for i in ids):
            raise ApiError(400, "A first task type does not exist (or is retired)")
        if not ids:
            raise ApiError(400, "Choose at least one task type the intake starts with")
        loose = next((types[i]["name"] for i in ids if types[i]["default_department_id"] is None), None)
        if loose:
            raise ApiError(400, f"\"{loose}\" has no default team, so an intake cannot start with it: give it a default team first")
        out["first_type_ids"] = ids
    return out


def template_row(ctx, template_id, retired_ok=False):
    row = ctx.conn.execute(f"SELECT {TEMPLATE_COLS} FROM custom_intake_template WHERE workspace_id = %s AND id = %s",
                           (ctx.ws_id, template_id)).fetchone()
    if not row or (row["retired_at"] and not retired_ok):
        raise ApiError(404, "No such intake template")
    return row


@route("GET", "/intake-templates")
def list_templates(ctx):
    rows = ctx.conn.execute(
        f"SELECT {TEMPLATE_COLS} FROM custom_intake_template WHERE workspace_id = %s AND retired_at IS NULL ORDER BY lower(name)",
        (ctx.ws_id,)).fetchall()
    sc = Scope(ctx)
    if not (ctx.is_admin or sc.perms["can_edit_chart"]):       # whether a template has a key is for those who manage it
        for r in rows:
            r["key_hint"], r["has_key"] = None, None
    return {"templates": rows}


@route("POST", "/intake-templates", write=True)
def create_template(ctx):
    require_manager(ctx)
    fields = template_fields(ctx, ctx.body)
    cols = ["workspace_id", *fields]
    row = ctx.conn.execute(
        f"INSERT INTO custom_intake_template ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) RETURNING id",
        (ctx.ws_id, *fields.values())).fetchone()
    audit.record(ctx, "settings", "intake_template_added", "intake_template", row["id"], f"Added intake template \"{fields['name']}\"")
    return {"template": template_row(ctx, row["id"])}


@route("PATCH", "/intake-templates/{id}", write=True)
def update_template(ctx):
    require_manager(ctx)
    current = template_row(ctx, ctx.uuid_param())
    fields = template_fields(ctx, ctx.body, current)
    orgchart.update_row(ctx.conn, "custom_intake_template", current["id"], fields)
    if fields:
        audit.record(ctx, "settings", "intake_template_changed", "intake_template", current["id"],
                     f"Changed intake template \"{current['name']}\": {', '.join(fields)}")
    return {"template": template_row(ctx, current["id"])}


@route("DELETE", "/intake-templates/{id}", write=True)
def retire_template(ctx):
    require_manager(ctx)
    current = template_row(ctx, ctx.uuid_param())
    ctx.conn.execute("UPDATE custom_intake_template SET retired_at = now(), key_hash = NULL, key_hint = NULL, updated_at = now() WHERE id = %s",
                     (current["id"],))
    audit.record(ctx, "settings", "intake_template_retired", "intake_template", current["id"], f"Retired intake template \"{current['name']}\"")
    return {"retired": current["id"]}


def key_digest(key):
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


@route("POST", "/intake-templates/{id}/key", write=True)
def new_template_key(ctx):
    """A new key for another system to submit this intake with. Only its hash is stored, so the
    key is shown this once; making a new one stops the old one."""
    require_manager(ctx)
    current = template_row(ctx, ctx.uuid_param())
    key = "intake_" + secrets.token_urlsafe(32)
    ctx.conn.execute("UPDATE custom_intake_template SET key_hash = %s, key_hint = %s, updated_at = now() WHERE id = %s",
                     (key_digest(key), key[-4:], current["id"]))
    audit.record(ctx, "settings", "intake_key_made", "intake_template", current["id"], f"Made a new key for intake template \"{current['name']}\"")
    return {"key": key, "hint": key[-4:], "url": f"/org/api/intake/{current['id']}"}


def system_owner(conn, ws_id, S, ttype, tz):
    """Who a task nobody assigned goes to: the lead of the type's default team, unless they have
    no login, in which case it waits in that team's queue."""
    dept = ttype["default_department_id"] if ttype else None
    lead = S.department_lead(dept) if dept else None
    if not lead or not lead["user_id"]:
        return None
    return lead["user_id"]


def values_html(fields, values):
    rows = "".join(f"<li><strong>{html.escape(f['label'])}:</strong> {html.escape(values.get(f['key']) or '—')}</li>" for f in fields)
    return f"<ul>{rows}</ul>" if rows else "<p></p>"


def run_intake(ctx, template, values, create, patch, source):
    """Create the parent record and the first task(s) of an intake. `create(payload)` and
    `patch(issue_id, payload)` write to Plane (as the person, or as the system user)."""
    b = require_board(ctx)
    S = orgchart.structure_of(ctx)
    types = types_of(ctx.conn, ctx.ws_id, with_retired=False)
    try:
        values = intake_values(template["fields"], values)
    except ValueError as exc:
        raise ApiError(400, str(exc))
    title = render_title(template["title_pattern"], values) or template["name"]
    parent_id = create({"name": title, "description_html": f"<p>{html.escape(template['name'])}, received {ctx.today.isoformat()} "
                                                              f"({html.escape(source)}).</p>" + values_html(template["fields"], values),
                        "state_id": str(b["states"]["backlog"]["id"]), "priority": "none"})
    first = [types[t] for t in template["first_type_ids"] if t in types]
    dept = first[0]["default_department_id"] if first else None
    track(ctx.conn, ctx.ws_id, b["project"]["id"], parent_id, is_parent=True, origin="intake", template_id=template["id"],
          intake_data=values, department_id=dept)
    made = []
    for ttype in first:
        made.append(spawn(ctx.conn, ctx.ws, b, S, ttype, parent_id, title, "intake", ctx.today, ctx.tz, create, patch))
    return parent_id, made


def spawn(conn, ws, b, S, ttype, parent_id, parent_title, origin, today, tz, create, patch, previous_id=None):
    """One task of a type, the way the system makes it: default team, default priority, deadline
    from the turnaround in working days, and the lead of the default team as owner."""
    owner = system_owner(conn, ws["id"], S, ttype, tz)
    if owner and owner not in project_member_ids(conn, b["project"]["id"]):
        owner = None                                # not a project member yet: wait in the queue instead of losing the owner
    deadline = add_working_days(today, ttype["turnaround_days"]) if ttype["turnaround_days"] is not None else None
    name = f"{ttype['name']}: {parent_title}" if parent_title else ttype["name"]
    issue_id = create({"name": name[:250], "state_id": str(b["states"]["todo" if owner else "backlog"]["id"]),
                       "priority": ttype["default_priority"], "parent_id": str(parent_id) if parent_id else None,
                       "label_ids": [str(ttype["label_id"])] if ttype["label_id"] else [],
                       "target_date": deadline.isoformat() if deadline else None})
    if owner:
        patch(issue_id, {"assignee_ids": [str(owner)]})   # after the create, so Plane records and announces the assignment
    track(conn, ws["id"], b["project"]["id"], issue_id, type_id=ttype["id"], department_id=ttype["default_department_id"],
          origin=origin, previous_issue_id=previous_id)
    if previous_id:
        conn.execute("UPDATE custom_task SET next_issue_id = %s, updated_at = now() WHERE issue_id = %s", (issue_id, previous_id))
    return issue_id


def user_writers(ctx, b):
    base = f"/api/workspaces/{ctx.ws['slug']}/projects/{b['project']['id']}/issues/"
    return (lambda payload: uuid.UUID(plane.as_user(ctx, "POST", base, payload)["id"]),
            lambda issue_id, payload: plane.as_user(ctx, "PATCH", f"{base}{issue_id}/", payload))


V1_NAMES = {"state_id": "state", "parent_id": "parent", "assignee_ids": "assignees", "label_ids": "labels"}


def system_writers(conn, ws, b, external=None):
    """The same two writers for the system user, on Plane's public API (other field names)."""
    base = f"/projects/{b['project']['id']}/work-items/"
    v1 = lambda payload: {V1_NAMES.get(k, k): v for k, v in payload.items() if v is not None}

    def create(payload):
        body = v1(payload)
        if external and "parent" not in body:           # only the parent record carries the other system's reference
            body.update(external_id=external[1], external_source=external[0])
        status, made = plane.as_system(conn, ws, "POST", base, body, allow=(409,))
        if status == 409:
            raise ApiError(409, "This intake was already received", duplicate=True, issue_id=(made or {}).get("id"))
        return uuid.UUID(made["id"])

    return create, (lambda issue_id, payload: plane.as_system(conn, ws, "PATCH", f"{base}{issue_id}/", v1(payload)))


@route("POST", "/intake-templates/{id}/submit", write=True)
def submit_intake(ctx):
    sc = Scope(ctx)
    if not ctx.is_admin and not sc.perms["can_create_tickets"]:
        raise ApiError(403, "Your role may not create tasks")
    template = template_row(ctx, ctx.uuid_param())
    b = require_board(ctx)
    parent_id, made = run_intake(ctx, template, ctx.body.get("values") or {}, *user_writers(ctx, b),
                                 source=f"entered by {person_name(ctx.user)}")
    names, types = names_of(ctx.conn, ctx.ws_id), types_of(ctx.conn, ctx.ws_id)
    return {"parent": shape(load_task(ctx, b, parent_id), names, types, sc.S),
            "tasks": [shape(load_task(ctx, b, i), names, types, sc.S) for i in made]}


@route("POST", "/intake/{id}", write=True, auth=False)
def external_intake(ctx):
    """Another system submits an intake: JSON {"values": {...}, "reference": "its own id"} with the
    template's key in the X-Intake-Key header. The parent record and first tasks are created by the
    system user; the same reference twice is refused, so a retry cannot make a second record."""
    row = ctx.conn.execute(
        f"""SELECT t.workspace_id, w.slug, w.name AS workspace_name, t.key_hash, {', '.join('t.' + c.strip() for c in 'id, name, description, title_pattern, fields, first_type_ids, retired_at'.split(','))}
              FROM custom_intake_template t JOIN workspaces w ON w.id = t.workspace_id WHERE t.id = %s""", (ctx.uuid_param(),)).fetchone()
    key = ctx.headers.get("X-Intake-Key") or ""
    if not row or row["retired_at"] or not row["key_hash"] or not secrets.compare_digest(row["key_hash"], key_digest(key)):
        raise ApiError(403, "Unknown intake or wrong key")
    ctx.ws = {"id": row["workspace_id"], "slug": row["slug"], "name": row["workspace_name"]}
    b = require_board(ctx)
    reference = as_text(ctx.body.get("reference"), "reference", limit=200)
    external = ("intake:" + str(row["id"]), reference) if reference else None
    parent_id, made = run_intake(ctx, row, ctx.body.get("values") or {}, *system_writers(ctx.conn, ctx.ws, b, external),
                                 source="sent by another system" + (f", reference {reference}" if reference else ""))
    seq = ctx.conn.execute("SELECT sequence_id FROM issues WHERE id = %s", (parent_id,)).fetchone()["sequence_id"]
    return 201, {"record": f"TSK-{seq}", "id": parent_id, "tasks": made}


# --------------------------------------------------------------------------- when the chart changes

def person_moved(ctx, S_before, before, after):
    """Someone moved to another department: their open tasks stay with the old team, marked, until
    the old lead releases each one (or hands it to someone else)."""
    b = board(ctx.conn, ctx.ws_id)
    if not b or not before["user_id"]:
        return
    S = orgchart.structure_of(ctx)
    old = S_before.roles.get(before["role_id"])
    new = S.roles.get(after["role_id"])
    if not old or not new or old["department_id"] == new["department_id"]:
        return
    ctx.conn.execute(
        """UPDATE custom_task t SET moved_at = now(), moved_from_user_id = %s, moved_to_department_id = %s, updated_at = now()
            WHERE t.workspace_id = %s AND t.department_id = %s AND t.moved_at IS NULL
              AND EXISTS (SELECT 1 FROM issues i JOIN states s ON s.id = i.state_id
                           JOIN issue_assignees a ON a.issue_id = i.id AND a.deleted_at IS NULL AND a.assignee_id = %s
                          WHERE i.id = t.issue_id AND i.deleted_at IS NULL AND i.archived_at IS NULL
                            AND s."group" NOT IN ('completed', 'cancelled'))""",
        (before["user_id"], new["department_id"], ctx.ws_id, old["department_id"], before["user_id"]))


def person_left(ctx, S_before, before, after):
    """Someone's end date has arrived: their open tasks go back to their team's queue. The system
    user does it (the leaver's session is not ours to use), so the scheduler picks it up."""
    if before["user_id"]:
        ctx.conn.execute(
            """INSERT INTO custom_setting (workspace_id, key, value) VALUES (%s, %s, 'true'::jsonb)
               ON CONFLICT (workspace_id, key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()""",
            (ctx.ws_id, f"return_tasks:{before['user_id']}"))


orgchart.on_person_moved.append(person_moved)
orgchart.on_person_left.append(person_left)
