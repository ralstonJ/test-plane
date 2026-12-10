"""Tickets from anyone to anyone: what sits on top of the task rules in tasks.py.

  POST   /org/api/tasks/bulk-reassign            every open ticket of one person to another person or back to the queue
                                                 {from_user_id, to_user_id|null, task_ids?, handover_note?, confirm?, dry_run?}
  POST   /org/api/tasks/{id}/duplicates          link a duplicate {task_id | key: "TSK-12", close?: true}
  DELETE /org/api/tasks/{id}/duplicates/{other}  remove the link
  GET    /org/api/filters                        my saved filters
  POST   /org/api/filters                        {name, filter: {...hash parameters of /tasks...}, pinned?}
  PATCH  /org/api/filters/{id}    DELETE /org/api/filters/{id}
  GET    /org/api/search?q=                      tickets, people, roles and departments from one box
"""

import html
import re
import uuid

from psycopg.types.json import Jsonb

import audit
import avail
import orgchart
import plane
import tasks
from core import ApiError, as_bool, as_text, as_uuid, route
from taskrules import OPEN_STATUSES


# --------------------------------------------------------------------------- bulk reassign

@route("POST", "/tasks/bulk-reassign", write=True)
def bulk_reassign(ctx):
    """All open tickets of one person (a leaver, say) to one new owner or back to their
    team queues. Only tickets of teams whose queue the caller runs are moved; the rest are listed
    as skipped with the reason."""
    b, sc, body = tasks.require_board(ctx), tasks.Scope(ctx), ctx.body
    source = as_uuid(body.get("from_user_id"), "from_user_id", required=True)
    target = as_uuid(body.get("to_user_id"), "to_user_id")
    if target == source:
        raise ApiError(400, "Choose someone else, or the queue")
    wanted = body.get("task_ids")
    if wanted is not None:
        if not isinstance(wanted, list):
            raise ApiError(400, "task_ids must be a list")
        wanted = {as_uuid(v, "task_ids", required=True) for v in wanted}
    note = as_text(body.get("handover_note"), "handover_note", limit=2000)
    names, types = tasks.names_of(ctx.conn, ctx.ws_id), tasks.types_of(ctx.conn, ctx.ws_id)
    rows = ctx.conn.execute(
        tasks.TASK_SQL + """ AND s."group" NOT IN ('completed', 'cancelled') AND NOT coalesce(t.is_parent, false)
            AND EXISTS (SELECT 1 FROM issue_assignees a WHERE a.issue_id = i.id AND a.deleted_at IS NULL AND a.assignee_id = %s)
            ORDER BY i.target_date NULLS LAST, i.created_at""", (b["project"]["id"], source)).fetchall()
    found = [tasks.shape(r, names, types, sc.S) for r in rows]
    if wanted is not None:
        found = [t for t in found if t["id"] in wanted]
    movable = [t for t in found if sc.leads(t["department_id"])]
    skipped = [{"id": t["id"], "key": t["key"], "name": t["name"], "reason": "You do not run this ticket's team queue"}
               for t in found if not sc.leads(t["department_id"])]
    target_dept = None
    if target:
        person = sc.by_user.get(target)
        if not person:
            raise ApiError(400, "The new owner must be someone who is in the org chart today and has a Plane login")
        target_dept = sc.S.roles[person["role_id"]]["department_id"]
        if not ctx.is_admin and sc.assignable is not None and target_dept not in sc.assignable:
            raise ApiError(403, f"Your role may not assign to {sc.S.departments[target_dept]['name']}")
        state = avail.for_users(ctx.conn, ctx.ws_id, [target], ctx.tz)[target]
        limit, after = tasks.open_limit(ctx.conn, ctx.ws_id), (state["open_tasks"] or 0) + len(movable)
        if movable and after > limit and body.get("confirm") is not True and body.get("dry_run") is not True:
            raise ApiError(409, f"{person['full_name']} would have {after} open tasks (the limit is {limit}). Reassign anyway?",
                           needs_confirm=True, open_tasks=after)
    summary = {"from_name": names.get(source, "that person"), "to_name": names.get(target) if target else None,
               "tasks": [{k: t[k] for k in ("id", "key", "name", "status_label", "department_name", "deadline")} for t in movable],
               "skipped": skipped}
    if body.get("dry_run") is True or not movable:
        return {**summary, "moved": 0}
    if target:
        tasks.ensure_member(ctx, b, target)
    base = f"/api/workspaces/{ctx.ws['slug']}/projects/{b['project']['id']}/issues/"
    for t in movable:
        payload = {"assignee_ids": [str(target)] if target else []}
        if not target and t["status"] == "todo":
            payload["state_id"] = str(b["states"]["backlog"]["id"])
        if target and t["status"] == "backlog":
            payload["state_id"] = str(b["states"]["todo"]["id"])
        plane.as_user(ctx, "PATCH", f"{base}{t['id']}/", payload)
        fields = {"moved_at": None, "moved_from_user_id": None, "moved_to_department_id": None}
        if target and target_dept != t["department_id"]:
            fields["department_id"] = target_dept            # the team follows an owner from another department
        tasks.track(ctx.conn, ctx.ws_id, b["project"]["id"], t["id"], **fields)
        if note:
            tasks.post_comment(ctx, b, t["id"], f"<p><strong>Handover note:</strong> {html.escape(note)}</p>")
    audit.record(ctx, "tickets", "bulk_reassigned", "user", source,
                 f"Moved {len(movable)} open ticket(s) of {summary['from_name']} to "
                 + (summary["to_name"] or "their team queues") + (f". Note: {note}" if note else ""),
                 after={"tickets": [t["key"] for t in movable], "to": summary["to_name"]})
    return {**summary, "moved": len(movable)}


# --------------------------------------------------------------------------- duplicates

def other_task(ctx, b, sc, body):
    other = as_uuid(body.get("task_id"), "task_id")
    if not other and body.get("key"):
        m = re.fullmatch(r"\s*(?:TSK-)?(\d+)\s*", str(body["key"]), re.I)
        if not m:
            raise ApiError(400, "Name the other ticket by its number, for example TSK-12")
        row = ctx.conn.execute("SELECT id FROM issues WHERE project_id = %s AND sequence_id = %s AND deleted_at IS NULL",
                               (b["project"]["id"], int(m.group(1)))).fetchone()
        if not row:
            raise ApiError(404, f"There is no ticket TSK-{m.group(1)}")
        other = row["id"]
    if not other:
        raise ApiError(400, "Name the other ticket (task_id, or key such as TSK-12)")
    return tasks.shape(tasks.load_task(ctx, b, other, archived_too=True), {}, {}, sc.S)


@route("POST", "/tasks/{id}/duplicates", write=True)
def add_duplicate(ctx):
    """Link two tickets as duplicates of each other (Plane's own "duplicate" relation). With
    close: true this ticket is also cancelled, with a comment saying which ticket carries on."""
    b, sc = tasks.require_board(ctx), tasks.Scope(ctx)
    task = tasks.shape(tasks.load_task(ctx, b, ctx.uuid_param()), {}, {}, sc.S)
    if not sc.can_see(task):
        raise ApiError(403, "This task is outside what your role lets you see")
    other = other_task(ctx, b, sc, ctx.body)
    if other["id"] == task["id"]:
        raise ApiError(400, "A ticket cannot be a duplicate of itself")
    if not sc.can_see(other):
        raise ApiError(403, f"{other['key']} is outside what your role lets you see")
    base = f"/api/workspaces/{ctx.ws['slug']}/projects/{b['project']['id']}/issues/{task['id']}/"
    exists = ctx.conn.execute(
        """SELECT 1 FROM issue_relations WHERE relation_type = 'duplicate' AND deleted_at IS NULL
            AND ((issue_id = %s AND related_issue_id = %s) OR (issue_id = %s AND related_issue_id = %s))""",
        (task["id"], other["id"], other["id"], task["id"])).fetchone()
    if not exists:
        plane.as_user(ctx, "POST", base + "issue-relation/", {"relation_type": "duplicate", "issues": [str(other["id"])]})
    closed = False
    if ctx.body.get("close") is True and task["open"]:
        if not sc.can_edit(task):
            raise ApiError(403, "The link is made, but only the owner, the creator or whoever runs the team's queue can close this ticket")
        plane.as_user(ctx, "PATCH", base, {"state_id": str(b["states"]["cancelled"]["id"])})
        tasks.post_comment(ctx, b, task["id"], f"<p>Closed as a duplicate of {other['key']}.</p>")
        closed = True
    return {"linked": other["key"], "already": bool(exists), "closed": closed}


@route("DELETE", "/tasks/{id}/duplicates/{other}", write=True)
def remove_duplicate(ctx):
    b, sc = tasks.require_board(ctx), tasks.Scope(ctx)
    task = tasks.shape(tasks.load_task(ctx, b, ctx.uuid_param(), archived_too=True), {}, {}, sc.S)
    if not sc.can_see(task):
        raise ApiError(403, "This task is outside what your role lets you see")
    other = ctx.uuid_param("other")
    row = ctx.conn.execute(
        """SELECT issue_id, related_issue_id FROM issue_relations WHERE relation_type = 'duplicate' AND deleted_at IS NULL
            AND ((issue_id = %s AND related_issue_id = %s) OR (issue_id = %s AND related_issue_id = %s))""",
        (task["id"], other, other, task["id"])).fetchone()
    if not row:
        raise ApiError(404, "These two tickets are not linked as duplicates")
    plane.as_user(ctx, "POST", f"/api/workspaces/{ctx.ws['slug']}/projects/{b['project']['id']}/issues/{row['issue_id']}/remove-relation/",
                  {"relation_type": "duplicate", "related_issue": str(row["related_issue_id"])})
    return {"removed": True}


# --------------------------------------------------------------------------- saved filters

FILTER_KEYS = ("view", "department", "type", "status", "owner", "q", "overdue", "due_from", "due_to", "parents", "layout", "archived")


def clean_filter(value):
    if not isinstance(value, dict):
        raise ApiError(400, "filter must be an object of the page's filter settings")
    out = {}
    for key, v in value.items():
        if key not in FILTER_KEYS:
            raise ApiError(400, f"Unknown filter setting: {key}")
        if v in (None, ""):
            continue
        if not isinstance(v, (str, int)) or isinstance(v, bool) or len(str(v)) > 200:
            raise ApiError(400, f"The filter setting {key} must be a short text")
        out[key] = str(v)
    return out


def filter_rows(ctx, only_id=None):
    return ctx.conn.execute(
        f"""SELECT id, name, filter, pinned, created_at, updated_at FROM custom_saved_filter
             WHERE workspace_id = %s AND user_id = %s {'AND id = %s' if only_id else ''} ORDER BY pinned DESC, lower(name)""",
        (ctx.ws_id, ctx.user_id, *([only_id] if only_id else []))).fetchall()


@route("GET", "/filters")
def list_filters(ctx):
    return {"filters": filter_rows(ctx)}


def filter_name(ctx, name, except_id=None):
    name = as_text(name, "name", required=True, limit=80)
    taken = ctx.conn.execute(
        "SELECT 1 FROM custom_saved_filter WHERE workspace_id = %s AND user_id = %s AND lower(name) = lower(%s) AND id IS DISTINCT FROM %s",
        (ctx.ws_id, ctx.user_id, name, except_id)).fetchone()
    if taken:
        raise ApiError(409, f"You already have a saved filter called \"{name}\"")
    return name


@route("POST", "/filters", write=True)
def create_filter(ctx):
    n = ctx.conn.execute("SELECT count(*) AS n FROM custom_saved_filter WHERE workspace_id = %s AND user_id = %s", (ctx.ws_id, ctx.user_id)).fetchone()["n"]
    if n >= 50:
        raise ApiError(400, "You have 50 saved filters; delete one first")
    row = ctx.conn.execute(
        "INSERT INTO custom_saved_filter (workspace_id, user_id, name, filter, pinned) VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (ctx.ws_id, ctx.user_id, filter_name(ctx, ctx.body.get("name")), Jsonb(clean_filter(ctx.body.get("filter") or {})),
         as_bool(ctx.body.get("pinned", False), "pinned"))).fetchone()
    return {"filter": filter_rows(ctx, row["id"])[0]}


@route("PATCH", "/filters/{id}", write=True)
def update_filter(ctx):
    rows = filter_rows(ctx, ctx.uuid_param())
    if not rows:
        raise ApiError(404, "No such saved filter")
    fields = {}
    if "name" in ctx.body:
        fields["name"] = filter_name(ctx, ctx.body["name"], rows[0]["id"])
    if "filter" in ctx.body:
        fields["filter"] = Jsonb(clean_filter(ctx.body["filter"]))
    if "pinned" in ctx.body:
        fields["pinned"] = as_bool(ctx.body["pinned"], "pinned")
    orgchart.update_row(ctx.conn, "custom_saved_filter", rows[0]["id"], fields)
    return {"filter": filter_rows(ctx, rows[0]["id"])[0]}


@route("DELETE", "/filters/{id}", write=True)
def delete_filter(ctx):
    n = ctx.conn.execute("DELETE FROM custom_saved_filter WHERE workspace_id = %s AND user_id = %s AND id = %s",
                         (ctx.ws_id, ctx.user_id, ctx.uuid_param())).rowcount
    if not n:
        raise ApiError(404, "No such saved filter")
    return {"deleted": True}


def filter_counts(ctx, b, sc, filters):
    """How many tickets each saved filter shows now (for the home page), by running the list query."""
    out = {}
    for f in filters:
        query = {k: v for k, v in (f["filter"] or {}).items() if k != "layout"}
        probe = type(ctx)(ctx.conn, ctx.user, ctx.ws, ctx.member_role, {**query, "tz": ctx.query.get("tz") or ""}, {}, {}, ctx.cookie, ctx.host, ctx.headers)
        try:
            out[f["id"]] = len(tasks.list_tasks(probe)["tasks"])
        except ApiError:
            out[f["id"]] = None
    return out


# --------------------------------------------------------------------------- search

@route("GET", "/search")
def search(ctx):
    """One box over tickets (number or words of the name), people, roles and departments. Tickets
    follow the caller's visibility; the org chart is visible to everyone."""
    q = (ctx.query.get("q") or "").strip()
    if len(q) < 2:
        return {"q": q, "tasks": [], "people": [], "roles": [], "departments": []}
    sc = tasks.Scope(ctx)
    S, low = sc.S, q.lower()
    found = []
    b = tasks.board(ctx.conn, ctx.ws_id)
    if b and not b["missing"]:
        names, types = tasks.names_of(ctx.conn, ctx.ws_id), tasks.types_of(ctx.conn, ctx.ws_id)
        number = re.fullmatch(r"(?:tsk-)?(\d+)", low)
        rows = ctx.conn.execute(
            tasks.TASK_SQL_ANY + " AND (i.name ILIKE %s OR i.sequence_id = %s) ORDER BY (i.sequence_id = %s) DESC, i.updated_at DESC LIMIT 60",
            (b["project"]["id"], f"%{q}%", int(number.group(1)) if number else -1, int(number.group(1)) if number else -1)).fetchall()
        for r in rows:
            t = tasks.shape(r, names, types, S)
            if sc.can_see(t):
                found.append({k: t[k] for k in ("id", "key", "name", "status", "status_label", "owner_name", "department_name",
                                                "deadline", "is_parent", "archived")})
            if len(found) >= 12:
                break
    people = []
    for p in S.active.values():
        role = S.roles[p["role_id"]]
        if low in p["full_name"].lower() or low in role["name"].lower() or low in (p["email"] or "").lower():
            people.append({"person_id": p["id"], "user_id": p["user_id"], "name": p["full_name"], "role_name": role["name"],
                           "department_name": S.departments[role["department_id"]]["name"]})
    roles = [{"role_id": r["id"], "name": r["name"], "department_name": S.departments[r["department_id"]]["name"],
              "level_name": S.levels[r["level_id"]]["name"] if r["level_id"] in S.levels else None,
              "holders": [h["full_name"] for h in S.holders(r["id"])]}
             for r in S.roles.values() if low in r["name"].lower()]
    departments = [{"department_id": d["id"], "name": d["name"], "path": S.department_path(d["id"]),
                    "members": len(S.department_members(d["id"]))} for d in S.departments.values() if low in d["name"].lower()]
    by_name = lambda x: x["name"].lower()
    return {"q": q, "tasks": found, "people": sorted(people, key=by_name)[:12], "roles": sorted(roles, key=by_name)[:12],
            "departments": sorted(departments, key=by_name)[:12]}
