"""The org chart endpoints: the company's levels, departments, roles and people.

The rules live in rolemap.py (pure Python); this module loads the rows, checks who is calling,
applies a change inside one transaction and writes the audit row.

  GET    /org/api/me                         who am I: person, role, manager, permissions
  GET    /org/api/can-create                 may I create work items / projects in Plane, and if not, why
  GET    /org/api/chart                      people with their manager (the legacy shape; /docs reads its can_edit)
  GET    /org/api/structure                  levels, departments, roles, people, permission matrix
  GET    /org/api/structure/export           the structure as one JSON document
  POST   /org/api/structure/import           create or update a structure from that document
  POST   /org/api/levels  PATCH|DELETE /org/api/levels/{id}  POST /org/api/levels/reorder  POST /org/api/levels/paste  POST /org/api/levels/rename
  POST   /org/api/departments  PATCH|DELETE /org/api/departments/{id}  POST .../{id}/merge  POST .../{id}/split
  POST   /org/api/roles  PATCH|DELETE /org/api/roles/{id}
  POST   /org/api/people  GET|PATCH /org/api/people/{id}  POST /org/api/people/{id}/cancel-pending
  GET    /org/api/team?department=<id>       one department's members with their open-task count
  GET    /org/api/audit                      the audit trail (chart editors and workspace admins)

Every call takes ?workspace=<slug>. Add ?dry_run=1 to POST/PATCH /people for the review step.

A login that is removed from the workspace, or leaves it (members.py), takes the person it is
linked to out of the chart that day: login_left_workspace() below.

Invite first: a person is added to the chart (or given a new email) only with the address of a
member of the workspace or of an invitation that is still open (sent, not accepted, within its
days), and no other person who has not left may carry it. /structure tells editors who is waiting.
"""

import re
import uuid
from datetime import timezone

import audit
import settings
import avail
from core import (ApiError, as_bool, as_date, as_text, as_uuid, member_rows, person_name, route)
from invitations import EXPIRES_AT, VALID_DAYS
from rolemap import (ASSIGN_SCOPES, PERMISSION_LABELS, PERMISSIONS, SCOPES, VISIBILITY_SCOPES, RuleError, Structure, parse_ladder)

LEVEL_COLS = ("id, name, rank, can_create_tickets, can_create_projects, can_assign, can_reassign, can_edit_chart, "
              "assign_scope, assign_departments, visibility_scope")
ROLE_COLS = ("id, name, department_id, level_id, reports_to_role_id, acting_person_id, can_create_tickets, can_create_projects, can_assign, "
             "can_reassign, can_edit_chart, assign_scope, assign_departments, visibility_scope")
PERSON_COLS = "id, user_id, full_name, email, role_id, reports_to_role_id, start_date, end_date, updated_at, link_by_email"

# Other modules (tasks) register callbacks here; each is called as fn(ctx, structure_before, person_row, ...).
on_person_moved, on_person_left, on_department_merged = [], [], []


# --------------------------------------------------------------------------- loading

def apply_due_changes(conn, workspace_id, today):
    """Apply role changes whose effective date has arrived. Runs before every read of the chart."""
    due = conn.execute(
        """SELECT h.id, h.person_id, h.role_id, h.reports_to_role_id, p.full_name, p.role_id AS old_role_id
             FROM custom_person_history h JOIN custom_person p ON p.id = h.person_id
            WHERE h.workspace_id = %s AND h.kind = 'move' AND h.applied_at IS NULL AND h.cancelled_at IS NULL
              AND h.effective_date <= %s AND h.role_id IS NOT NULL
            ORDER BY h.effective_date, h.created_at""", (workspace_id, today)).fetchall()
    for row in due:
        conn.execute("UPDATE custom_person SET role_id = %s, reports_to_role_id = %s, updated_at = now() WHERE id = %s",
                     (row["role_id"], row["reports_to_role_id"], row["person_id"]))
        conn.execute("UPDATE custom_person_history SET applied_at = now() WHERE id = %s", (row["id"],))
        audit.record_system(conn, workspace_id, "chart", "move_applied", "person", row["person_id"],
                            f"Planned role change for {row['full_name']} took effect",
                            before={"role_id": row["old_role_id"]}, after={"role_id": row["role_id"]})
    return len(due)


def link_logins(conn, workspace_id, today):
    """Link a login to the employee record that carries its email address. Runs before every read
    of the chart, so a person who signs up and joins the workspace is in the chart the first time
    anybody (or the scheduler) looks, without HR claiming the parked login.

    A person is linked when they have no login, an email, have not left, and link_by_email is set
    (it is cleared when HR unlinks a login by hand); the login when it is an active, human member
    of this workspace with that address and is not linked to anybody else. Two people without a
    login who carry the same address are left for HR: nothing says which of them the login is."""
    linked = conn.execute(
        """WITH candidate AS (
               SELECT p.id AS person_id, u.id AS user_id, u.email, count(*) OVER (PARTITION BY u.id) AS people
                 FROM custom_person p
                 JOIN users u ON u.email = lower(btrim(p.email)) AND u.is_active AND NOT u.is_bot
                 JOIN workspace_members wm ON wm.workspace_id = p.workspace_id AND wm.member_id = u.id
                                          AND wm.is_active AND wm.deleted_at IS NULL
                WHERE p.workspace_id = %s AND p.user_id IS NULL AND p.link_by_email
                  AND (p.end_date IS NULL OR p.end_date > %s)
                  AND NOT EXISTS (SELECT 1 FROM custom_person o WHERE o.workspace_id = p.workspace_id AND o.user_id = u.id))
           UPDATE custom_person p SET user_id = c.user_id, updated_at = now()
             FROM candidate c
            WHERE p.id = c.person_id AND c.people = 1 AND p.user_id IS NULL
        RETURNING p.id, p.full_name, c.user_id, c.email""", (workspace_id, today)).fetchall()
    for row in linked:
        audit.record_system(conn, workspace_id, "chart", "login_linked", "person", row["id"],
                            f"{row['full_name']}: login linked automatically ({row['email']} joined the workspace "
                            "and is the email on their employee record)",
                            before={"user_id": None}, after={"user_id": row["user_id"]})
    return len(linked)


def load_structure(conn, workspace_id, today):
    apply_due_changes(conn, workspace_id, today)
    link_logins(conn, workspace_id, today)
    levels = conn.execute(f"SELECT {LEVEL_COLS} FROM custom_level WHERE workspace_id = %s AND retired_at IS NULL ORDER BY rank",
                          (workspace_id,)).fetchall()
    departments = conn.execute(
        "SELECT id, name, lead_role_id FROM custom_department WHERE workspace_id = %s AND retired_at IS NULL ORDER BY lower(name)",
        (workspace_id,)).fetchall()
    roles = conn.execute(f"SELECT {ROLE_COLS} FROM custom_role WHERE workspace_id = %s AND retired_at IS NULL ORDER BY lower(name)",
                         (workspace_id,)).fetchall()
    people = conn.execute(f"SELECT {PERSON_COLS} FROM custom_person WHERE workspace_id = %s ORDER BY lower(full_name)",
                          (workspace_id,)).fetchall()
    return Structure(levels, departments, roles, people, today)


def structure_of(ctx):
    return load_structure(ctx.conn, ctx.ws_id, ctx.today)


def person_of_user(S, user_id):
    """The chart entry of a Plane login, if HR has linked one and the person is in the chart today."""
    return next((p for p in S.active.values() if p["user_id"] == user_id), None)


def can_edit_chart(ctx, S):
    return ctx.is_admin or S.permissions(person_of_user(S, ctx.user_id))["can_edit_chart"]


# What a person may create in Plane: the permission that decides it, and the words for it in a refusal.
CREATE_KINDS = {"work_items": ("can_create_tickets", "create work items"), "projects": ("can_create_projects", "create projects")}


def refusal(conn, ws_id, today, user_id, is_admin, key, what, S=None):
    """Why the org chart keeps this login from doing `what` ("create projects"): the permission `key` is No for
    its role, or for the role's level. None when it may: a workspace admin, a login that is not in the chart
    today, and a role whose value is Yes or automatic. Used in front of Plane's create requests
    (templates.py for work items, planelog.py for projects) and by GET /can-create."""
    if is_admin or not user_id:
        return None
    S = S or load_structure(conn, ws_id, today)
    me = person_of_user(S, user_id)
    if not me:
        return None
    perms, sources = S.role_permissions(me["role_id"], with_sources=True)
    if perms[key]:
        return None
    role = S.roles[me["role_id"]]
    level = S.levels.get(role["level_id"]) or {}
    term = settings.terms(conn, ws_id)["level"].lower()
    where = f"for its {term}, {level['name']}" if sources.get(key) == "level" else "for the role"
    named = f"{role['name']} ({level['name']})" if level.get("name") else role["name"]
    return (f"Your role, {named}, may not {what}. On the org chart, \"{PERMISSION_LABELS[key]}\" is set to No {where} "
            "(Structure → Permissions); HR or a workspace admin can change it.")


@route("GET", "/can-create")
def get_can_create(ctx):
    """What the caller may create in Plane, and if not, why. static/apps.js hides Plane's create buttons accordingly."""
    S = structure_of(ctx)
    out = {}
    for kind, (key, what) in CREATE_KINDS.items():
        reason = refusal(ctx.conn, ctx.ws_id, ctx.today, ctx.user_id, ctx.is_admin, key, what, S)
        out[kind] = {"can_create": reason is None, "reason": reason}
    return out


def require_editor(ctx, S):
    if not can_edit_chart(ctx, S):
        raise ApiError(403, "Only HR (a role that may edit the chart) and workspace admins can change the org chart")


def rule(fn, *args, **kwargs):
    """Run a rolemap check and turn a broken rule into a 400 with its message."""
    try:
        return fn(*args, **kwargs)
    except RuleError as exc:
        raise ApiError(400, str(exc))


# --------------------------------------------------------------------------- reads

def person_view(S, p, names=None):
    role = S.roles.get(p["role_id"])
    dept = S.departments.get(role["department_id"]) if role else None
    manager_id = S.managers().get(p["id"])
    status = "active" if p["id"] in S.active else ("upcoming" if S.is_upcoming(p) else "left")
    return {
        "id": p["id"], "full_name": p["full_name"], "email": p["email"], "user_id": p["user_id"],
        "display_name": (names or {}).get(p["user_id"]) or p["full_name"],
        "role_id": p["role_id"], "role_name": role["name"] if role else None,
        "level_id": role["level_id"] if role else None,
        "level_name": S.levels[role["level_id"]]["name"] if role and role["level_id"] in S.levels else None,
        "department_id": dept["id"] if dept else None, "department_name": dept["name"] if dept else None,
        "reports_to_role_id": p["reports_to_role_id"], "reporting_role_id": S.reporting_role_id(p) if role else None,
        "manager_id": manager_id, "start_date": p["start_date"], "end_date": p["end_date"], "status": status,
        "link_by_email": p.get("link_by_email", True),
    }


@route("GET", "/me")
def get_me(ctx):
    S = structure_of(ctx)
    me = person_of_user(S, ctx.user_id)
    perms = S.permissions(me, ctx.is_admin)
    out = {
        "user_id": ctx.user_id, "name": person_name(ctx.user), "workspace": ctx.ws, "is_admin": ctx.is_admin,
        "today": ctx.today, "person": None, "parked": me is None, "manager": None, "reports": 0,
        "permissions": perms, "can_edit_chart": ctx.is_admin or perms["can_edit_chart"],
        "visible_department_ids": S.visible_department_ids(me, ctx.is_admin),
        "assignable_department_ids": S.assignable_department_ids(me, ctx.is_admin),
        "leads_department_ids": [], "structure_empty": not S.roles, "terms": settings.terms(ctx.conn, ctx.ws_id),
    }
    if me:
        view = person_view(S, me)
        manager = S.active.get(view["manager_id"])
        out["person"] = view
        out["manager"] = person_view(S, manager) if manager else None
        out["reports"] = len(S.reports_of(me["id"]))
        out["department_path"] = S.department_path(view["department_id"])
        lead_of = {d["id"]: S.department_lead(d["id"]) for d in S.departments.values()}
        out["leads_department_ids"] = [d for d, lead in lead_of.items() if lead and lead["id"] == me["id"]]
    return out


@route("GET", "/chart")
def get_chart(ctx):
    """People with a Plane login and the manager they report to today, in the shape the leave,
    approvals and OKR pages read until they were removed (2026-12-10); kept for the docs page
    (its can_edit picks the admin view), API clients and the tests. Role, title and manager are derived."""
    S = structure_of(ctx)
    members = member_rows(ctx.conn, ctx.ws_id)
    by_user = {m["user_id"]: m for m in members}
    linked = {p["id"]: p for p in S.active.values() if p["user_id"] in by_user}

    def linked_manager(person_id):
        for m in S.chain_above(person_id):
            if m["id"] in linked:
                return m["user_id"]
        return None

    people = []
    for p in linked.values():
        m, v = by_user[p["user_id"]], person_view(S, p)
        people.append({
            "user_id": p["user_id"], "manager_user_id": linked_manager(p["id"]), "role": S.legacy_class(p["id"]),
            "title": v["role_name"], "updated_at": p["updated_at"], "display_name": m["display_name"],
            "first_name": m["first_name"], "last_name": m["last_name"], "person_id": p["id"], "full_name": p["full_name"],
            "role_id": p["role_id"], "level": v["level_name"], "department_id": v["department_id"],
            "department": v["department_name"], "department_path": S.department_path(v["department_id"]),
        })
    people.sort(key=lambda r: (r["display_name"] or "").lower())
    return {"workspace": ctx.ws, "can_edit": can_edit_chart(ctx, S), "me": ctx.user_id, "people": people,
            "members": [{k: m[k] for k in ("user_id", "display_name", "first_name", "last_name", "workspace_role")} for m in members]}


@route("GET", "/structure")
def get_structure(ctx):
    S = structure_of(ctx)
    editor = can_edit_chart(ctx, S)
    members = member_rows(ctx.conn, ctx.ws_id)
    names = {m["user_id"]: person_name(m) for m in members}
    me = person_of_user(S, ctx.user_id)
    roles = []
    for r in S.roles.values():
        perms, sources = S.role_permissions(r["id"], with_sources=True)
        roles.append({**r, "holder_ids": [p["id"] for p in S.holders(r["id"])], "vacant": not S.holders(r["id"]),
                      "leads_others": S.leads_others(r["id"]), "permissions": perms, "permission_sources": sources})
    people = [person_view(S, p, names) for p in S.people.values()
              if p["id"] in S.active or (editor and (S.is_upcoming(p) or p["end_date"] is not None))]
    out = {
        "workspace": ctx.ws, "me": ctx.user_id, "me_person_id": me["id"] if me else None, "can_edit": editor,
        "is_admin": ctx.is_admin, "instance_admin": ctx.is_instance_admin, "today": ctx.today,
        "terms": settings.terms(ctx.conn, ctx.ws_id),
        "levels": [{**l, "role_count": sum(1 for r in S.roles.values() if r["level_id"] == l["id"])} for l in S.levels.values()],
        "departments": [{**d, "parent_id": S.department_parent_id(d["id"]), "path": S.department_path(d["id"]),
                         "member_count": len(S.department_members(d["id"])),
                         "lead_person_id": (S.department_lead(d["id"]) or {}).get("id")} for d in S.departments.values()],
        "roles": roles, "people": people,
    }
    if editor:
        linked = {p["user_id"] for p in S.people.values() if p["user_id"]}
        out["members"] = [{"user_id": m["user_id"], "name": person_name(m), "email": m["email"]} for m in members]
        out["parked_logins"] = [{"user_id": m["user_id"], "name": person_name(m), "email": m["email"]}
                                for m in members if m["user_id"] not in linked]
        taken = {(m["email"] or "").lower() for m in members} | set(carrying(S))
        out["invited"] = [i for i in open_invitations(ctx.conn, ctx.ws_id) if i["email"] not in taken]
        out["invitation_days"] = VALID_DAYS
        out["pending_changes"] = ctx.conn.execute(
            """SELECT h.id, h.person_id, p.full_name, h.role_id, h.role_name, h.department_name, h.effective_date, h.created_at
                 FROM custom_person_history h JOIN custom_person p ON p.id = h.person_id
                WHERE h.workspace_id = %s AND h.kind = 'move' AND h.applied_at IS NULL AND h.cancelled_at IS NULL
                ORDER BY h.effective_date""", (ctx.ws_id,)).fetchall()
    return out


@route("GET", "/people/{id}")
def get_person(ctx):
    S = structure_of(ctx)
    p = S.people.get(ctx.uuid_param())
    if not p:
        raise ApiError(404, "No such person in this workspace")
    me = person_of_user(S, ctx.user_id)
    view = person_view(S, p)
    manager = S.active.get(view["manager_id"])
    out = {"person": view, "manager": person_view(S, manager) if manager else None,
           "department_path": S.department_path(view["department_id"]),
           "reports": [person_view(S, r) for r in S.reports_of(p["id"])],
           "team": [person_view(S, r) for r in S.department_members(view["department_id"])] if view["department_id"] else []}
    is_self = me is not None and me["id"] == p["id"]
    above = me is not None and any(m["id"] == me["id"] for m in S.chain_above(p["id"]))
    if is_self or above or can_edit_chart(ctx, S):
        out["history"] = ctx.conn.execute(
            """SELECT h.id, h.kind, h.role_name, h.department_name, h.effective_date, h.applied_at, h.cancelled_at, h.created_at,
                      u.display_name AS changed_by
                 FROM custom_person_history h LEFT JOIN users u ON u.id = h.changed_by_id
                WHERE h.person_id = %s ORDER BY h.effective_date DESC, h.created_at DESC""", (p["id"],)).fetchall()
    return out


@route("GET", "/team")
def get_team(ctx):
    """One department with its members, each with their open-task count."""
    S = structure_of(ctx)
    me = person_of_user(S, ctx.user_id)
    dept_id = as_uuid(ctx.query.get("department"), "department") or (S.roles[me["role_id"]]["department_id"] if me else None)
    return team_view(ctx, S, me, dept_id)


def team_view(ctx, S, me, dept_id):
    """The team view of one department for the caller `me` (also used by the task pages' team queue)."""
    dept = S.departments.get(dept_id)
    if not dept:
        raise ApiError(404, "No such department" if dept_id else "You are not in the org chart, so there is no team to show")
    visible = S.visible_department_ids(me, ctx.is_admin)
    own = me is not None and S.roles[me["role_id"]]["department_id"] == dept_id
    detail = visible is None or dept_id in visible or own
    members = sorted(S.department_members(dept_id), key=lambda p: (S.rank(p["role_id"]), p["full_name"].lower()))
    status = avail.for_users(ctx.conn, ctx.ws_id, [p["user_id"] for p in members if p["user_id"]], ctx.tz) if detail else {}
    lead = S.department_lead(dept_id)
    return {"department": {**dept, "path": S.department_path(dept_id)}, "detail": detail,
            "lead_person_id": lead["id"] if lead else None,
            "members": [{**person_view(S, p), **status.get(p["user_id"], avail.UNKNOWN if not p["user_id"] or not detail else avail.NOTHING)}
                        for p in members]}


@route("GET", "/audit")
def get_audit(ctx):
    S = structure_of(ctx)
    require_editor(ctx, S)
    area = ctx.query.get("area") or None
    if area and area not in ("chart", "tickets", "settings"):
        raise ApiError(400, "area must be chart, tickets or settings")
    try:
        limit = int(ctx.query.get("limit") or 100)
    except ValueError:
        raise ApiError(400, "limit must be a number")
    return {"entries": audit.rows(ctx.conn, ctx.ws_id, area=area, entity_id=as_uuid(ctx.query.get("entity"), "entity"),
                                  limit=limit, before_at=ctx.query.get("before") or None)}


# --------------------------------------------------------------------------- input for permissions

def permission_fields(body, S):
    """The permission and scope fields present in a request body, validated. None clears a value
    (back to the level's setting, or to automatic)."""
    out = {}
    for key in PERMISSIONS:
        if key in body:
            out[key] = None if body[key] is None else as_bool(body[key], key)
    for key, allowed in (("assign_scope", ASSIGN_SCOPES), ("visibility_scope", VISIBILITY_SCOPES)):
        if key in body:
            if body[key] is not None and body[key] not in allowed:
                raise ApiError(400, f"{key} must be one of {', '.join(allowed)}")
            out[key] = body[key]
    if "assign_departments" in body:
        value = body["assign_departments"]
        if value is not None:
            if not isinstance(value, list):
                raise ApiError(400, "assign_departments must be a list of department ids")
            value = [as_uuid(v, "assign_departments") for v in value]
            if any(v not in S.departments for v in value):
                raise ApiError(400, "assign_departments names a department that does not exist")
        out["assign_departments"] = value
    return out


def update_row(conn, table, row_id, fields):
    if not fields:
        return
    cols = ", ".join(f"{k} = %s" for k in fields)
    conn.execute(f"UPDATE {table} SET {cols}, updated_at = now() WHERE id = %s", (*fields.values(), row_id))


# --------------------------------------------------------------------------- levels

def name_taken(conn, table, scope_col, scope_id, name, except_id=None):
    return conn.execute(
        f"SELECT 1 FROM {table} WHERE {scope_col} = %s AND lower(name) = lower(%s) AND retired_at IS NULL AND id IS DISTINCT FROM %s",
        (scope_id, name, except_id)).fetchone() is not None


def insert_level(ctx, name, position=None, perms=None):
    """Add a level at `position` (1 = top); by default at the bottom of the ladder."""
    count = ctx.conn.execute("SELECT count(*) AS n FROM custom_level WHERE workspace_id = %s AND retired_at IS NULL",
                             (ctx.ws_id,)).fetchone()["n"]
    position = count + 1 if position is None else max(1, min(int(position), count + 1))
    ctx.conn.execute("UPDATE custom_level SET rank = rank + 1 WHERE workspace_id = %s AND retired_at IS NULL AND rank >= %s",
                     (ctx.ws_id, position))
    perms = perms or {}
    cols = ["workspace_id", "name", "rank", *perms]
    row = ctx.conn.execute(
        f"INSERT INTO custom_level ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) RETURNING {LEVEL_COLS}",
        (ctx.ws_id, name, position, *perms.values())).fetchone()
    return row


@route("POST", "/levels", write=True)
def create_level(ctx):
    S = structure_of(ctx)
    require_editor(ctx, S)
    name = as_text(ctx.body.get("name"), "name", required=True, limit=120)
    if name_taken(ctx.conn, "custom_level", "workspace_id", ctx.ws_id, name):
        raise ApiError(409, f"There is already a level called \"{name}\"")
    position = ctx.body.get("position")
    if position is not None and not isinstance(position, int):
        raise ApiError(400, "position must be a whole number (1 = top)")
    # A new rung may be placed anywhere: existing roles keep their relative order.
    row = insert_level(ctx, name, position, permission_fields(ctx.body, S))
    audit.record(ctx, "chart", "level_added", "level", row["id"], f"Added level \"{name}\" at position {row['rank']}", after=row)
    return {"level": row}


@route("PATCH", "/levels/{id}", write=True)
def update_level(ctx):
    S = structure_of(ctx)
    require_editor(ctx, S)
    level = S.levels.get(ctx.uuid_param())
    if not level:
        raise ApiError(404, "No such level")
    fields = permission_fields(ctx.body, S)
    if "name" in ctx.body:
        name = as_text(ctx.body["name"], "name", required=True, limit=120)
        if name_taken(ctx.conn, "custom_level", "workspace_id", ctx.ws_id, name, level["id"]):
            raise ApiError(409, f"There is already a level called \"{name}\"")
        fields["name"] = name
    update_row(ctx.conn, "custom_level", level["id"], fields)
    row = ctx.conn.execute(f"SELECT {LEVEL_COLS} FROM custom_level WHERE id = %s", (level["id"],)).fetchone()
    changed = [k for k in fields if level.get(k) != row.get(k)]
    if changed:
        audit.record(ctx, "chart", "level_changed", "level", level["id"],
                     f"Changed level \"{level['name']}\": {', '.join(changed)}",
                     before={k: level.get(k) for k in changed}, after={k: row.get(k) for k in changed})
    return {"level": row}


@route("POST", "/levels/reorder", write=True)
def reorder_levels(ctx):
    S = structure_of(ctx)
    require_editor(ctx, S)
    order = ctx.body.get("order")
    if not isinstance(order, list):
        raise ApiError(400, "order must be the list of level ids, top first")
    order = [as_uuid(v, "order", required=True) for v in order]
    rule(S.check_level_order, order)
    before = [l["name"] for l in sorted(S.levels.values(), key=lambda l: l["rank"])]
    for i, level_id in enumerate(order):
        ctx.conn.execute("UPDATE custom_level SET rank = %s, updated_at = now() WHERE id = %s", (i + 1, level_id))
    after = [S.levels[i]["name"] for i in order]
    if before != after:
        audit.record(ctx, "chart", "levels_reordered", "level", None, "Reordered the levels: " + " > ".join(after),
                     before={"order": before}, after={"order": after})
    return {"order": order}


@route("POST", "/levels/paste", write=True)
def paste_levels(ctx):
    """Create a ladder from one line such as 'CEO > VP > AVP > Senior manager'. Levels that exist
    are kept; when the line names every existing level, the ladder also takes the line's order."""
    S = structure_of(ctx)
    require_editor(ctx, S)
    names = parse_ladder(as_text(ctx.body.get("line"), "line", required=True, limit=4000))
    if not names:
        raise ApiError(400, "Type the levels from top to bottom, separated by >")
    existing = {l["name"].lower(): l for l in S.levels.values()}
    created = []
    for name in names:
        if name.lower() not in existing:
            row = insert_level(ctx, name)
            existing[name.lower()] = row
            created.append(name)
    if all(l["name"].lower() in {n.lower() for n in names} for l in existing.values()):
        S2 = structure_of(ctx)
        order = [existing[n.lower()]["id"] for n in names]
        rule(S2.check_level_order, order)
        for i, level_id in enumerate(order):
            ctx.conn.execute("UPDATE custom_level SET rank = %s WHERE id = %s", (i + 1, level_id))
    if created:
        audit.record(ctx, "chart", "levels_pasted", "level", None, "Added levels: " + " > ".join(created), after={"levels": names})
    if ctx.body.get("level_term") is not None:          # the name the steps share is what a step is called
        set_level_term(ctx, ctx.body["level_term"])
    return {"created": created, "levels": [l["name"] for l in sorted(structure_of(ctx).levels.values(), key=lambda l: l["rank"])]}


def set_level_term(ctx, value):
    """Save what the company calls a step of the ladder (the level_term setting) when it changes,
    with the same audit row the settings page writes."""
    try:
        value = settings.clean("level_term", value)
    except ValueError as exc:
        raise ApiError(400, str(exc))
    before = settings.get(ctx.conn, ctx.ws_id, "level_term")
    if value != before:
        settings.put(ctx.conn, ctx.ws_id, "level_term", value)
        audit.record(ctx, "settings", "settings_changed", "setting", None,
                     f"Changed settings: {settings.SETTINGS['level_term'][4]} {before} → {value}",
                     before={"level_term": before}, after={"level_term": value})
    return value


NUMBERED_STEP = re.compile(r"^(.*\S)\s+(\d+)$")       # "Band 8": the name the steps share, and the number


@route("POST", "/levels/rename", write=True)
def rename_levels(ctx):
    """Rename the numbered steps together: every level "<old> <n>" becomes "<name> <n>", in one
    transaction, and the new name becomes what a step of the ladder is called. A level without a
    number keeps its name. A new name that is already taken refuses the whole request."""
    S = structure_of(ctx)
    require_editor(ctx, S)
    name = as_text(ctx.body.get("name"), "name", required=True, limit=30)
    if re.search(r"[>,→]", name):
        raise ApiError(400, "Type the name the steps share, without > or a comma")
    steps = [(l, NUMBERED_STEP.match(l["name"])) for l in sorted(S.levels.values(), key=lambda l: l["rank"])]
    steps = [(l, m.group(2)) for l, m in steps if m]
    if not steps:
        raise ApiError(400, "There are no numbered steps to rename")
    renamed = []
    for level, number in steps:
        new = f"{name} {number}"
        if new == level["name"]:
            continue
        if name_taken(ctx.conn, "custom_level", "workspace_id", ctx.ws_id, new, level["id"]):
            raise ApiError(409, f"There is already a level called \"{new}\"")
        ctx.conn.execute("UPDATE custom_level SET name = %s, updated_at = now() WHERE id = %s", (new, level["id"]))
        renamed.append((level["name"], new))
    set_level_term(ctx, name)
    if renamed:
        audit.record(ctx, "chart", "levels_renamed", "level", None,
                     f"Renamed {len(renamed)} numbered steps of the ladder to \"{name} …\"",
                     before={"levels": [a for a, _ in renamed]}, after={"levels": [b for _, b in renamed]})
    return {"renamed": [b for _, b in renamed], "levels": [l["name"] for l in sorted(structure_of(ctx).levels.values(), key=lambda l: l["rank"])]}


@route("DELETE", "/levels/{id}", write=True)
def retire_level(ctx):
    S = structure_of(ctx)
    require_editor(ctx, S)
    level = S.levels.get(ctx.uuid_param())
    if not level:
        raise ApiError(404, "No such level")
    rule(S.check_retire_level, level["id"])
    ctx.conn.execute("UPDATE custom_level SET retired_at = now(), updated_at = now() WHERE id = %s", (level["id"],))
    ctx.conn.execute("UPDATE custom_level SET rank = rank - 1 WHERE workspace_id = %s AND retired_at IS NULL AND rank > %s",
                     (ctx.ws_id, level["rank"]))
    audit.record(ctx, "chart", "level_retired", "level", level["id"], f"Retired level \"{level['name']}\"", before=level)
    return {"retired": level["id"]}


# --------------------------------------------------------------------------- departments

def lead_role_for(S, department_id, role_id):
    if role_id is None:
        return None
    role = S.roles.get(role_id)
    if not role:
        raise ApiError(400, "The lead role does not exist (or is retired)")
    if department_id is not None and role["department_id"] != department_id:
        raise ApiError(400, "A department's lead role must be one of its own roles")
    return role_id


@route("POST", "/departments", write=True)
def create_department(ctx):
    S = structure_of(ctx)
    require_editor(ctx, S)
    name = as_text(ctx.body.get("name"), "name", required=True, limit=160)
    if name_taken(ctx.conn, "custom_department", "workspace_id", ctx.ws_id, name):
        raise ApiError(409, f"There is already a department called \"{name}\"")
    row = ctx.conn.execute("INSERT INTO custom_department (workspace_id, name) VALUES (%s, %s) RETURNING id, name, lead_role_id",
                           (ctx.ws_id, name)).fetchone()
    audit.record(ctx, "chart", "department_added", "department", row["id"], f"Added department \"{name}\"", after=row)
    return {"department": row}


@route("PATCH", "/departments/{id}", write=True)
def update_department(ctx):
    S = structure_of(ctx)
    require_editor(ctx, S)
    dept = S.departments.get(ctx.uuid_param())
    if not dept:
        raise ApiError(404, "No such department")
    fields = {}
    if "name" in ctx.body:
        name = as_text(ctx.body["name"], "name", required=True, limit=160)
        if name_taken(ctx.conn, "custom_department", "workspace_id", ctx.ws_id, name, dept["id"]):
            raise ApiError(409, f"There is already a department called \"{name}\"")
        fields["name"] = name
    if "lead_role_id" in ctx.body:
        fields["lead_role_id"] = lead_role_for(S, dept["id"], as_uuid(ctx.body["lead_role_id"], "lead_role_id"))
    update_row(ctx.conn, "custom_department", dept["id"], fields)
    changed = {k: v for k, v in fields.items() if dept.get(k) != v}
    if changed:
        what = []
        if "name" in changed:
            what.append(f"renamed \"{dept['name']}\" to \"{changed['name']}\"")
        if "lead_role_id" in changed:
            what.append("lead role set to " + (f"\"{S.roles[changed['lead_role_id']]['name']}\"" if changed["lead_role_id"] else "none"))
        audit.record(ctx, "chart", "department_changed", "department", dept["id"], "Department: " + "; ".join(what),
                     before={k: dept.get(k) for k in changed}, after=changed)
    return {"department": {**dept, **fields}}


@route("DELETE", "/departments/{id}", write=True)
def retire_department(ctx):
    S = structure_of(ctx)
    require_editor(ctx, S)
    dept = S.departments.get(ctx.uuid_param())
    if not dept:
        raise ApiError(404, "No such department")
    rule(S.check_retire_department, dept["id"])
    ctx.conn.execute("UPDATE custom_department SET retired_at = now(), lead_role_id = NULL, updated_at = now() WHERE id = %s", (dept["id"],))
    audit.record(ctx, "chart", "department_retired", "department", dept["id"], f"Retired department \"{dept['name']}\"", before=dept)
    return {"retired": dept["id"]}


def move_roles(ctx, S, role_ids, target):
    """Move roles into another department; a role name may exist only once per department."""
    taken = {r["name"].lower() for r in S.roles.values() if r["department_id"] == target["id"]}
    for role_id in role_ids:
        role = S.roles[role_id]
        if role["name"].lower() in taken:
            raise ApiError(409, f"\"{target['name']}\" already has a role called \"{role['name']}\"; rename one of them first")
        taken.add(role["name"].lower())
    if role_ids:
        ctx.conn.execute("UPDATE custom_role SET department_id = %s, updated_at = now() WHERE id = ANY(%s)", (target["id"], list(role_ids)))


@route("POST", "/departments/{id}/merge", write=True)
def merge_department(ctx):
    """Merge this department into another: its roles (and their people) move there, the department
    is retired and remembers where it went, so earlier records still resolve."""
    S = structure_of(ctx)
    require_editor(ctx, S)
    dept = S.departments.get(ctx.uuid_param())
    target = S.departments.get(as_uuid(ctx.body.get("into_department_id"), "into_department_id", required=True))
    if not dept or not target:
        raise ApiError(404, "No such department")
    if dept["id"] == target["id"]:
        raise ApiError(400, "A department cannot be merged into itself")
    role_ids = [r["id"] for r in S.roles.values() if r["department_id"] == dept["id"]]
    move_roles(ctx, S, role_ids, target)
    ctx.conn.execute(
        "UPDATE custom_department SET retired_at = now(), merged_into_id = %s, lead_role_id = NULL, updated_at = now() WHERE id = %s",
        (target["id"], dept["id"]))
    for hook in on_department_merged:
        hook(ctx, dept, target)
    audit.record(ctx, "chart", "department_merged", "department", dept["id"],
                 f"Merged department \"{dept['name']}\" into \"{target['name']}\" ({len(role_ids)} role(s) moved)",
                 before={"department": dept, "role_ids": role_ids}, after={"merged_into_id": target["id"]})
    return {"merged": dept["id"], "into": target["id"], "roles_moved": len(role_ids)}


@route("POST", "/departments/{id}/split", write=True)
def split_department(ctx):
    """Split roles out of this department into a new one."""
    S = structure_of(ctx)
    require_editor(ctx, S)
    dept = S.departments.get(ctx.uuid_param())
    if not dept:
        raise ApiError(404, "No such department")
    name = as_text(ctx.body.get("name"), "name", required=True, limit=160)
    if name_taken(ctx.conn, "custom_department", "workspace_id", ctx.ws_id, name):
        raise ApiError(409, f"There is already a department called \"{name}\"")
    role_ids = ctx.body.get("role_ids")
    if not isinstance(role_ids, list) or not role_ids:
        raise ApiError(400, "Choose at least one role to move into the new department")
    role_ids = [as_uuid(v, "role_ids", required=True) for v in role_ids]
    if any(r not in S.roles or S.roles[r]["department_id"] != dept["id"] for r in role_ids):
        raise ApiError(400, "Every role to move must belong to the department being split")
    lead = as_uuid(ctx.body.get("lead_role_id"), "lead_role_id")
    if lead is not None and lead not in role_ids:
        raise ApiError(400, "The new department's lead role must be one of the roles being moved")
    new = ctx.conn.execute("INSERT INTO custom_department (workspace_id, name, lead_role_id) VALUES (%s, %s, %s) RETURNING id, name, lead_role_id",
                           (ctx.ws_id, name, lead)).fetchone()
    ctx.conn.execute("UPDATE custom_role SET department_id = %s, updated_at = now() WHERE id = ANY(%s)", (new["id"], role_ids))
    if dept["lead_role_id"] in role_ids:
        ctx.conn.execute("UPDATE custom_department SET lead_role_id = NULL, updated_at = now() WHERE id = %s", (dept["id"],))
    audit.record(ctx, "chart", "department_split", "department", dept["id"],
                 f"Split \"{name}\" out of \"{dept['name']}\" ({len(role_ids)} role(s) moved)",
                 before={"department_id": dept["id"], "role_ids": role_ids}, after={"new_department": new})
    return {"department": new, "roles_moved": len(role_ids)}


# --------------------------------------------------------------------------- roles

@route("POST", "/roles", write=True)
def create_role(ctx):
    S = structure_of(ctx)
    require_editor(ctx, S)
    name = as_text(ctx.body.get("name"), "name", required=True, limit=160)
    dept = S.departments.get(as_uuid(ctx.body.get("department_id"), "department_id", required=True))
    level_id = as_uuid(ctx.body.get("level_id"), "level_id", required=True)
    reports_to = as_uuid(ctx.body.get("reports_to_role_id"), "reports_to_role_id")
    if not dept:
        raise ApiError(400, "The department does not exist (or is retired)")
    if level_id not in S.levels:
        raise ApiError(400, "The level does not exist (or is retired)")
    if name_taken(ctx.conn, "custom_role", "department_id", dept["id"], name):
        raise ApiError(409, f"\"{dept['name']}\" already has a role called \"{name}\"")
    rule(S.check_reports_to, None, level_id, reports_to)
    acting = as_uuid(ctx.body.get("acting_person_id"), "acting_person_id")
    if acting is not None and acting not in S.active:
        raise ApiError(400, "The acting holder must be someone who is in the chart today")
    perms = permission_fields(ctx.body, S)
    cols = ["workspace_id", "department_id", "level_id", "name", "reports_to_role_id", "acting_person_id", *perms]
    row = ctx.conn.execute(
        f"INSERT INTO custom_role ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) RETURNING {ROLE_COLS}",
        (ctx.ws_id, dept["id"], level_id, name, reports_to, acting, *perms.values())).fetchone()
    lead = ctx.body.get("make_lead") is True or (dept["lead_role_id"] is None and not any(r["department_id"] == dept["id"] for r in S.roles.values()))
    if lead:
        ctx.conn.execute("UPDATE custom_department SET lead_role_id = %s, updated_at = now() WHERE id = %s", (row["id"], dept["id"]))
    audit.record(ctx, "chart", "role_added", "role", row["id"],
                 f"Added role \"{name}\" in \"{dept['name']}\" on level \"{S.levels[level_id]['name']}\", reporting to "
                 + (f"\"{S.roles[reports_to]['name']}\"" if reports_to else "no one") + (" (lead role)" if lead else ""), after=row)
    return {"role": row, "lead": lead}


@route("PATCH", "/roles/{id}", write=True)
def update_role(ctx):
    S = structure_of(ctx)
    require_editor(ctx, S)
    role = S.roles.get(ctx.uuid_param())
    if not role:
        raise ApiError(404, "No such role")
    b, fields = ctx.body, permission_fields(ctx.body, S)
    dept_id = role["department_id"]
    if "department_id" in b:
        dept_id = as_uuid(b["department_id"], "department_id", required=True)
        if dept_id not in S.departments:
            raise ApiError(400, "The department does not exist (or is retired)")
        fields["department_id"] = dept_id
    if "name" in b or "department_id" in b:
        name = as_text(b.get("name", role["name"]), "name", required=True, limit=160)
        if name_taken(ctx.conn, "custom_role", "department_id", dept_id, name, role["id"]):
            raise ApiError(409, f"\"{S.departments[dept_id]['name']}\" already has a role called \"{name}\"")
        fields["name"] = name
    level_id = role["level_id"]
    if "level_id" in b:
        level_id = as_uuid(b["level_id"], "level_id", required=True)
        rule(S.check_level_of_role, role["id"], level_id)
        fields["level_id"] = level_id
    reports_to = role["reports_to_role_id"]
    if "reports_to_role_id" in b:
        reports_to = as_uuid(b["reports_to_role_id"], "reports_to_role_id")
        fields["reports_to_role_id"] = reports_to
    if "level_id" in b or "reports_to_role_id" in b:
        rule(S.check_reports_to, role["id"], level_id, reports_to)
    if "acting_person_id" in b:
        acting = as_uuid(b["acting_person_id"], "acting_person_id")
        if acting is not None and acting not in S.active:
            raise ApiError(400, "The acting holder must be someone who is in the chart today")
        fields["acting_person_id"] = acting
    update_row(ctx.conn, "custom_role", role["id"], fields)
    if fields.get("department_id") not in (None, role["department_id"]):
        ctx.conn.execute("UPDATE custom_department SET lead_role_id = NULL, updated_at = now() WHERE lead_role_id = %s", (role["id"],))
    if b.get("make_lead") is True:
        ctx.conn.execute("UPDATE custom_department SET lead_role_id = %s, updated_at = now() WHERE id = %s", (role["id"], dept_id))
    changed = {k: v for k, v in fields.items() if role.get(k) != v}
    if changed or b.get("make_lead") is True:
        audit.record(ctx, "chart", "role_changed", "role", role["id"],
                     f"Changed role \"{role['name']}\": {', '.join(changed) or 'made lead role'}",
                     before={k: role.get(k) for k in changed}, after={**changed, **({"make_lead": True} if b.get("make_lead") is True else {})})
    return {"role": ctx.conn.execute(f"SELECT {ROLE_COLS} FROM custom_role WHERE id = %s", (role["id"],)).fetchone()}


@route("DELETE", "/roles/{id}", write=True)
def retire_role(ctx):
    S = structure_of(ctx)
    require_editor(ctx, S)
    role = S.roles.get(ctx.uuid_param())
    if not role:
        raise ApiError(404, "No such role")
    rule(S.check_retire_role, role["id"])
    ctx.conn.execute("UPDATE custom_department SET lead_role_id = NULL, updated_at = now() WHERE lead_role_id = %s", (role["id"],))
    ctx.conn.execute("UPDATE custom_role SET retired_at = now(), acting_person_id = NULL, updated_at = now() WHERE id = %s", (role["id"],))
    audit.record(ctx, "chart", "role_retired", "role", role["id"], f"Retired role \"{role['name']}\"", before=role)
    return {"retired": role["id"]}


# --------------------------------------------------------------------------- people

def check_login(ctx, S, user_id, person_id=None):
    """A Plane login can be linked to one person, and must be a member of this workspace."""
    if user_id is None:
        return
    if not any(m["user_id"] == user_id for m in member_rows(ctx.conn, ctx.ws_id)):
        raise ApiError(400, "That login is not a member of this workspace")
    other = next((p for p in S.people.values() if p["user_id"] == user_id and p["id"] != person_id), None)
    if other:
        raise ApiError(409, f"That login is already linked to {other['full_name']}")


def open_invitations(conn, workspace_id):
    """The workspace's invitations that are still open: sent, not accepted, within their VALID_DAYS
    (newest first). The address is lower-cased, as Plane's page stores it."""
    return conn.execute(
        f"""SELECT lower(i.email) AS email, i.created_at AS sent_at, {EXPIRES_AT} AS expires_at
              FROM workspace_member_invites i
             WHERE i.workspace_id = %s AND i.deleted_at IS NULL AND NOT i.accepted AND {EXPIRES_AT} > now()
             ORDER BY i.created_at DESC, i.id""", (workspace_id,)).fetchall()


def carrying(S):
    """{lower-cased email: person} of the people who have not left (today or earlier)."""
    return {(p["email"] or "").strip().lower(): p for p in S.people.values()
            if p.get("email") and (p.get("end_date") is None or p["end_date"] > S.today)}


def require_invited(ctx, S, email, person_id=None, members=None):
    """Invite first: a person joins the chart only with the email of a member of this workspace (an
    accepted invitation) or of an invitation that is still open, and no other person who has not left
    may carry that address. Returns the address as given, trimmed."""
    email = (email or "").strip()
    if not email:
        raise ApiError(400, "Choose the person's email: that of a member of the workspace, or one with a pending invitation")
    low = email.lower()
    members = member_rows(ctx.conn, ctx.ws_id) if members is None else members
    if not any((m["email"] or "").lower() == low for m in members) \
            and low not in {i["email"] for i in open_invitations(ctx.conn, ctx.ws_id)}:
        late = ctx.conn.execute(
            f"""SELECT {EXPIRES_AT} AS expires_at FROM workspace_member_invites i
                 WHERE i.workspace_id = %s AND lower(i.email) = %s AND i.deleted_at IS NULL AND NOT i.accepted
                 ORDER BY i.created_at DESC LIMIT 1""", (ctx.ws_id, low)).fetchone()
        if late:
            day = late["expires_at"].astimezone(timezone.utc)
            raise ApiError(400, f"The invitation to {email} expired on {day.day} {day:%B %Y}: the instance admin must "
                                f"send it again (invitations are valid for {VALID_DAYS} days) before they can be added")
        raise ApiError(400, f"Invite {email} to the workspace first: only someone whose invitation is pending "
                            "or accepted can be added to the chart")
    other = carrying(S).get(low)
    if other and other["id"] != person_id:
        raise ApiError(409, f"{other['full_name']} already carries {email}")
    return email


def add_history(ctx, person_id, kind, role_id, reports_to, S, effective, applied=True):
    role = S.roles.get(role_id)
    dept = S.departments.get(role["department_id"]) if role else None
    ctx.conn.execute(
        """INSERT INTO custom_person_history (workspace_id, person_id, kind, role_id, reports_to_role_id, role_name, department_name,
                                             effective_date, applied_at, changed_by_id)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, CASE WHEN %s THEN now() END, %s)""",
        (ctx.ws_id, person_id, kind, role_id, reports_to, role["name"] if role else None, dept["name"] if dept else None,
         effective, applied, ctx.user_id))


@route("POST", "/people", write=True)
def create_person(ctx):
    S = structure_of(ctx)
    require_editor(ctx, S)
    b = ctx.body
    name = as_text(b.get("full_name"), "full_name", required=True, limit=200)
    role_id = as_uuid(b.get("role_id"), "role_id", required=True)
    reports_to = as_uuid(b.get("reports_to_role_id"), "reports_to_role_id")
    preview = rule(S.preview_person, role_id, reports_to)
    if reports_to == preview["default_reports_to_role_id"]:
        reports_to = None          # the same as the role map: keep following the map
    user_id = as_uuid(b.get("user_id"), "user_id")
    check_login(ctx, S, user_id)
    start = as_date(b.get("start_date"), "start_date") or ctx.today
    members = member_rows(ctx.conn, ctx.ws_id)
    email = as_text(b.get("email"), "email", limit=254) or next((m["email"] for m in members if m["user_id"] == user_id), None)
    email = require_invited(ctx, S, email, members=members)
    if ctx.query.get("dry_run") == "1":
        return {"preview": preview}
    row = ctx.conn.execute(
        f"""INSERT INTO custom_person (workspace_id, user_id, full_name, email, role_id, reports_to_role_id, start_date)
            VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING {PERSON_COLS}""",
        (ctx.ws_id, user_id, name, email, role_id, reports_to, start)).fetchone()
    add_history(ctx, row["id"], "join", role_id, reports_to, S, start)
    audit.record(ctx, "chart", "person_added", "person", row["id"],
                 f"Added {name} as \"{preview['role']['name']}\" in \"{preview['department']['name']}\""
                 + (f", manager {preview['manager']['name']}" if preview["manager"] else ""), after=row)
    return {"person": row, "preview": preview}


@route("PATCH", "/people/{id}", write=True)
def update_person(ctx):
    """Edit, move or end a person. A new role (or reporting role) is a move and takes an
    effective_date; a date in the future is stored and applied on that day."""
    S = structure_of(ctx)
    require_editor(ctx, S)
    p = S.people.get(ctx.uuid_param())
    if not p:
        raise ApiError(404, "No such person in this workspace")
    b, fields, notes = ctx.body, {}, []
    if "full_name" in b:
        fields["full_name"] = as_text(b["full_name"], "full_name", required=True, limit=200)
    if "email" in b:
        given = as_text(b["email"], "email", required=True, limit=254)
        same = given.lower() == (p["email"] or "").strip().lower()
        fields["email"] = given if same else require_invited(ctx, S, given, p["id"])
    if "user_id" in b:
        fields["user_id"] = as_uuid(b["user_id"], "user_id")
        check_login(ctx, S, fields["user_id"], p["id"])
    # link_logins() links the login that carries the person's email. A login HR takes off by hand
    # must stay off, or the next read of the chart would put it straight back; a new address is a
    # new question, so it is asked again.
    if "user_id" in fields and fields["user_id"] is None and p["user_id"] is not None:
        fields["link_by_email"] = False
    if "email" in fields and (fields["email"] or "").strip().lower() != (p["email"] or "").strip().lower():
        fields["link_by_email"] = True
    if "start_date" in b:
        fields["start_date"] = as_date(b["start_date"], "start_date", required=True)

    role_id = as_uuid(b["role_id"], "role_id", required=True) if "role_id" in b else p["role_id"]
    reports_to = as_uuid(b["reports_to_role_id"], "reports_to_role_id") if "reports_to_role_id" in b else p["reports_to_role_id"]
    if "role_id" in b and "reports_to_role_id" not in b:
        reports_to = None          # a new role follows the role map unless told otherwise
    placing = "role_id" in b or "reports_to_role_id" in b
    old_role = S.roles.get(p["role_id"])
    # an override that says the same as the role map is no override
    old_reports_to = p["reports_to_role_id"]
    if old_role and old_reports_to == old_role["reports_to_role_id"]:
        old_reports_to = None
    if placing or old_role or ctx.query.get("dry_run") == "1":
        preview = rule(S.preview_person, role_id, reports_to, p["id"])
        if reports_to == preview["default_reports_to_role_id"]:
            reports_to = None
    else:
        preview = None             # their role has been retired since they left: nothing to place
    moving = placing and (role_id != p["role_id"] or reports_to != old_reports_to)
    effective = as_date(b.get("effective_date"), "effective_date") or ctx.today

    end_changed = "end_date" in b
    end_date = as_date(b["end_date"], "end_date") if end_changed else p["end_date"]
    start = fields.get("start_date", p["start_date"])
    if end_date is not None and end_date < start:
        raise ApiError(400, "The end date cannot be before the start date")
    if preview is None and end_changed and end_date != p["end_date"] and (end_date is None or end_date > ctx.today):
        raise ApiError(400, f"{p['full_name']}'s role has been retired; give them a role to bring them back")
    if ctx.query.get("dry_run") == "1":
        return {"preview": preview, "moving": moving, "effective_date": effective, "applies_now": effective <= ctx.today}

    if moving and effective > ctx.today:
        ctx.conn.execute(
            "UPDATE custom_person_history SET cancelled_at = now() WHERE person_id = %s AND kind = 'move' AND applied_at IS NULL AND cancelled_at IS NULL",
            (p["id"],))
        add_history(ctx, p["id"], "move", role_id, reports_to, S, effective, applied=False)
        notes.append(f"role change to \"{preview['role']['name']}\" planned for {effective.isoformat()}")
    elif moving:
        fields["role_id"], fields["reports_to_role_id"] = role_id, reports_to
        add_history(ctx, p["id"], "move", role_id, reports_to, S, effective)
        notes.append(f"moved to \"{preview['role']['name']}\" in \"{preview['department']['name']}\"")
    if end_changed and end_date != p["end_date"]:
        fields["end_date"] = end_date
        add_history(ctx, p["id"], "leave" if end_date else "return", p["role_id"], p["reports_to_role_id"], S, end_date or ctx.today)
        notes.append(f"end date set to {end_date.isoformat()}" if end_date else "end date cleared")
    update_row(ctx.conn, "custom_person", p["id"], fields)
    row = ctx.conn.execute(f"SELECT {PERSON_COLS} FROM custom_person WHERE id = %s", (p["id"],)).fetchone()
    if "role_id" in fields:
        ctx.conn.execute("UPDATE custom_role SET acting_person_id = NULL WHERE acting_person_id = %s AND id = %s", (p["id"], role_id))
        for hook in on_person_moved:
            hook(ctx, S, p, row)
    if fields.get("end_date") is not None and fields["end_date"] <= ctx.today:
        ctx.conn.execute("UPDATE custom_role SET acting_person_id = NULL WHERE acting_person_id = %s", (p["id"],))
        for hook in on_person_left:
            hook(ctx, S, p, row)
    for key in ("full_name", "email", "user_id", "start_date"):
        if key in fields and fields[key] != p[key]:
            notes.append({"full_name": "renamed", "email": "email changed", "start_date": "start date changed",
                          "user_id": "login linked" if fields[key] else "login unlinked (it is not linked again by email)"}[key])
    if notes:
        changed = {k: v for k, v in fields.items() if p.get(k) != v}
        audit.record(ctx, "chart", "person_changed", "person", p["id"], f"{p['full_name']}: " + "; ".join(notes),
                     before={k: p.get(k) for k in changed}, after=changed)
    return {"person": row, "preview": preview, "notes": notes}


def login_left_workspace(ctx, S, user_id, how):
    """The login `user_id` is no longer a member of the workspace: a workspace admin removed it on
    Plane's Members settings page (how="removed"), or it left (how="left"). Called by members.py
    once Plane has done it. The person the login is linked to leaves the org chart today, as if HR
    had entered an end date of today: a "leave" history row, an acting role they held is vacated,
    a planned role change is cancelled, the on_person_left hooks run (tasks.py: their open tasks
    go back to the team queue) and one audit row in the area "chart". The employee record, its
    history and the login stay, so HR can bring them back by clearing the end date. A person who
    has not started yet ends on their start date (an end date cannot be before it). A person who
    has already left, or a login that is linked to nobody, changes nothing.

    S is the structure read before Plane was called, while the login was still a member, so a
    login that joined with a person's email is linked to them (link_logins) in time.
    Returns the person's row after the change, or None."""
    p = next((p for p in S.people.values() if p["user_id"] == user_id), None)
    if not p or (p["end_date"] is not None and p["end_date"] <= ctx.today):
        return None
    end = max(ctx.today, p["start_date"])
    ctx.conn.execute("UPDATE custom_person SET end_date = %s, updated_at = now() WHERE id = %s", (end, p["id"]))
    add_history(ctx, p["id"], "leave", p["role_id"], p["reports_to_role_id"], S, end)
    cancelled = ctx.conn.execute(
        "UPDATE custom_person_history SET cancelled_at = now() WHERE person_id = %s AND kind = 'move' AND applied_at IS NULL AND cancelled_at IS NULL",
        (p["id"],)).rowcount
    ctx.conn.execute("UPDATE custom_role SET acting_person_id = NULL WHERE acting_person_id = %s", (p["id"],))
    row = ctx.conn.execute(f"SELECT {PERSON_COLS} FROM custom_person WHERE id = %s", (p["id"],)).fetchone()
    for hook in on_person_left:
        hook(ctx, S, p, row)
    why = "their login was removed from the workspace" if how == "removed" else "their login left the workspace"
    notes = [f"end date set to {end.isoformat()}"] + (["planned role change cancelled"] if cancelled else [])
    audit.record(ctx, "chart", "person_left_workspace", "person", p["id"],
                 f"{p['full_name']} left the org chart: {why}; " + "; ".join(notes),
                 before={"end_date": p["end_date"]}, after={"end_date": end})
    return row


@route("POST", "/people/{id}/cancel-pending", write=True)
def cancel_pending(ctx):
    S = structure_of(ctx)
    require_editor(ctx, S)
    p = S.people.get(ctx.uuid_param())
    if not p:
        raise ApiError(404, "No such person in this workspace")
    n = ctx.conn.execute(
        "UPDATE custom_person_history SET cancelled_at = now() WHERE person_id = %s AND kind = 'move' AND applied_at IS NULL AND cancelled_at IS NULL",
        (p["id"],)).rowcount
    if n:
        audit.record(ctx, "chart", "move_cancelled", "person", p["id"], f"Cancelled the planned role change for {p['full_name']}")
    return {"cancelled": n}


# --------------------------------------------------------------------------- export / import

def export_structure(S, with_people=False, terms=None):
    def ref(role_id):
        role = S.roles.get(role_id)
        return {"department": S.departments[role["department_id"]]["name"], "role": role["name"]} if role else None

    def perms(row):
        out = {k: row[k] for k in PERMISSIONS + ("assign_scope", "visibility_scope") if row.get(k) is not None}
        if row.get("assign_departments"):
            out["assign_departments"] = [S.departments[d]["name"] for d in row["assign_departments"] if d in S.departments]
        return out

    doc = {
        "version": 1,
        **({"level_term": terms["level"]} if terms else {}),
        "levels": [{"name": l["name"], **({"permissions": perms(l)} if perms(l) else {})}
                   for l in sorted(S.levels.values(), key=lambda l: l["rank"])],
        "departments": [{"name": d["name"], "lead_role": S.roles[d["lead_role_id"]]["name"] if d["lead_role_id"] in S.roles else None}
                        for d in S.departments.values()],
        "roles": [{"name": r["name"], "department": S.departments[r["department_id"]]["name"],
                   "level": S.levels[r["level_id"]]["name"], "reports_to": ref(r["reports_to_role_id"]),
                   **({"permissions": perms(r)} if perms(r) else {})}
                  for r in sorted(S.roles.values(), key=lambda r: (S.rank(r["id"]), r["name"].lower()))],
    }
    if with_people:
        doc["people"] = [{"full_name": p["full_name"], "email": p["email"], "role": ref(p["role_id"]),
                          "start_date": p["start_date"]} for p in S.active.values()]
    return doc


@route("GET", "/structure/export")
def get_export(ctx):
    S = structure_of(ctx)
    editor = can_edit_chart(ctx, S)
    return export_structure(S, with_people=ctx.query.get("people") == "1" and editor, terms=settings.terms(ctx.conn, ctx.ws_id))


def import_permissions(spec, dept_ids):
    """Permission settings of a level or role in an import document, as column values."""
    if spec is None:
        return {}
    if not isinstance(spec, dict):
        raise ApiError(400, "permissions must be an object")
    out = {}
    for key in PERMISSIONS:
        if key in spec:
            out[key] = None if spec[key] is None else as_bool(spec[key], key)
    for key, allowed in (("assign_scope", ASSIGN_SCOPES), ("visibility_scope", VISIBILITY_SCOPES)):
        if key in spec:
            if spec[key] is not None and spec[key] not in allowed:
                raise ApiError(400, f"{key} must be one of {', '.join(allowed)}")
            out[key] = spec[key]
    if "assign_departments" in spec:
        names = spec["assign_departments"] or []
        missing = [n for n in names if str(n).lower() not in dept_ids]
        if missing:
            raise ApiError(400, f"assign_departments names an unknown department: {missing[0]}")
        out["assign_departments"] = [dept_ids[str(n).lower()] for n in names]
    return out


@route("POST", "/structure/import", write=True)
def post_import(ctx):
    """Create or update the structure from a document like the one /structure/export returns.
    Levels, departments and roles are matched by name, so importing twice changes nothing. People
    (optional) are matched by email, then by name, and linked to the login with the same email.
    The whole import is one transaction: a broken rule anywhere leaves everything as it was."""
    S = structure_of(ctx)
    require_editor(ctx, S)
    doc = ctx.body.get("structure", ctx.body)
    if not isinstance(doc, dict) or not isinstance(doc.get("levels"), list):
        raise ApiError(400, "The document needs a \"levels\" list (top first), and may have departments, roles and people")
    counts = {"levels": 0, "departments": 0, "roles": 0, "people": 0}
    conn = ctx.conn
    # the company's own word for a step of the ladder, when the document carries it
    if doc.get("level_term") is not None:
        set_level_term(ctx, doc["level_term"])

    # departments first, so that level permissions can name them
    dept_ids = {d["name"].lower(): d["id"] for d in S.departments.values()}
    for d in doc.get("departments") or []:
        name = as_text(d.get("name") if isinstance(d, dict) else d, "department name", required=True, limit=160)
        if name.lower() not in dept_ids:
            dept_ids[name.lower()] = conn.execute("INSERT INTO custom_department (workspace_id, name) VALUES (%s, %s) RETURNING id",
                                                  (ctx.ws_id, name)).fetchone()["id"]
            counts["departments"] += 1

    # levels, in the order given
    level_ids = {l["name"].lower(): l["id"] for l in S.levels.values()}
    names = []
    for l in doc["levels"]:
        spec = l if isinstance(l, dict) else {"name": l}
        name = as_text(spec.get("name"), "level name", required=True, limit=120)
        names.append(name)
        known = next((l for l in S.levels.values() if l["name"].lower() == name.lower()), None)
        perms = import_permissions(spec.get("permissions"), dept_ids)
        if name.lower() not in level_ids:
            level_ids[name.lower()] = insert_level(ctx, name, None, perms)["id"]
            counts["levels"] += 1
        else:
            update_row(conn, "custom_level", level_ids[name.lower()], perms)

    # roles: create or update without reporting lines, then set and check the lines
    role_ids = {(S.departments[r["department_id"]]["name"].lower(), r["name"].lower()): r["id"] for r in S.roles.values()}
    specs = []
    for r in doc.get("roles") or []:
        if not isinstance(r, dict):
            raise ApiError(400, "Each role must be an object with name, department, level and reports_to")
        name = as_text(r.get("name"), "role name", required=True, limit=160)
        dept = as_text(r.get("department"), f"department of role {name}", required=True, limit=160)
        level = as_text(r.get("level"), f"level of role {name}", required=True, limit=120)
        if dept.lower() not in dept_ids:
            dept_ids[dept.lower()] = conn.execute("INSERT INTO custom_department (workspace_id, name) VALUES (%s, %s) RETURNING id",
                                                  (ctx.ws_id, dept)).fetchone()["id"]
            counts["departments"] += 1
        if level.lower() not in level_ids:
            raise ApiError(400, f"Role \"{name}\" is on level \"{level}\", which is not in the levels list")
        perms = import_permissions(r.get("permissions"), dept_ids)
        key = (dept.lower(), name.lower())
        if key not in role_ids:
            cols = ["workspace_id", "department_id", "level_id", "name", *perms]
            role_ids[key] = conn.execute(
                f"INSERT INTO custom_role ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) RETURNING id",
                (ctx.ws_id, dept_ids[dept.lower()], level_ids[level.lower()], name, *perms.values())).fetchone()["id"]
            counts["roles"] += 1
        else:
            update_row(conn, "custom_role", role_ids[key], {"level_id": level_ids[level.lower()], **perms})
        specs.append((key, r.get("reports_to"), name))

    def find_role(ref, near_dept, what):
        if ref is None:
            return None
        if isinstance(ref, dict):
            key = (str(ref.get("department", "")).lower(), str(ref.get("role", "")).lower())
            if key in role_ids:
                return role_ids[key]
            raise ApiError(400, f"{what}: there is no role \"{ref.get('role')}\" in \"{ref.get('department')}\"")
        name = str(ref).lower()
        if (near_dept, name) in role_ids:
            return role_ids[(near_dept, name)]
        hits = [rid for (d, n), rid in role_ids.items() if n == name]
        if len(hits) == 1:
            return hits[0]
        raise ApiError(400, f"{what}: " + (f"no role called \"{ref}\"" if not hits else
                                           f"several roles are called \"{ref}\"; name the department too"))

    for key, ref, name in specs:
        conn.execute("UPDATE custom_role SET reports_to_role_id = %s, updated_at = now() WHERE id = %s",
                     (find_role(ref, key[0], f"Role \"{name}\" reports to"), role_ids[key]))
    for d in doc.get("departments") or []:
        if isinstance(d, dict) and d.get("lead_role"):
            dept = d["name"].strip().lower()
            lead = role_ids.get((dept, str(d["lead_role"]).lower()))
            if not lead:
                raise ApiError(400, f"Department \"{d['name']}\" names a lead role \"{d['lead_role']}\" that it does not have")
            conn.execute("UPDATE custom_department SET lead_role_id = %s, updated_at = now() WHERE id = %s", (lead, dept_ids[dept]))

    # ladder order as given, when the document lists every level; then check every reporting line
    S2 = structure_of(ctx)
    if {l["name"].lower() for l in S2.levels.values()} == {n.lower() for n in names}:
        for i, name in enumerate(names):
            conn.execute("UPDATE custom_level SET rank = %s WHERE id = %s", (i + 1, level_ids[name.lower()]))
        S2 = structure_of(ctx)
    for role in S2.roles.values():
        rule(S2.check_reports_to, role["id"], role["level_id"], role["reports_to_role_id"])

    # people
    if doc.get("people"):
        members = member_rows(conn, ctx.ws_id)
        login_by_email = {(m["email"] or "").lower(): m["user_id"] for m in members}
        for spec in doc["people"]:
            if not isinstance(spec, dict):
                raise ApiError(400, "Each person must be an object with full_name and role")
            name = as_text(spec.get("full_name"), "full_name", required=True, limit=200)
            email = as_text(spec.get("email"), "email", limit=254)
            role_id = find_role(spec.get("role"), str(spec.get("department", "")).lower(), f"{name}'s role")
            if role_id is None:
                raise ApiError(400, f"{name} has no role")
            user_id = as_uuid(spec.get("user_id"), "user_id") or login_by_email.get((email or "").lower())
            email = email or next((m["email"] for m in members if m["user_id"] == user_id), None)
            existing = next((p for p in S2.people.values() if (user_id and p["user_id"] == user_id)
                             or (email and (p["email"] or "").lower() == email.lower())
                             or (not email and not user_id and p["full_name"].lower() == name.lower())), None)
            if user_id and any(p["user_id"] == user_id and (not existing or p["id"] != existing["id"]) for p in S2.people.values()):
                user_id = None
            start = as_date(spec.get("start_date"), "start_date") or ctx.today
            if existing:
                fields = {"full_name": name, "end_date": None}
                if email and email.lower() != (existing["email"] or "").strip().lower():
                    fields["email"] = require_invited(ctx, S2, email, existing["id"], members)
                if user_id and not existing["user_id"]:
                    fields["user_id"] = user_id
                if existing["role_id"] != role_id:
                    fields["role_id"], fields["reports_to_role_id"] = role_id, None
                    add_history(ctx, existing["id"], "move", role_id, None, S2, ctx.today)
                update_row(conn, "custom_person", existing["id"], fields)
            else:
                email = require_invited(ctx, S2, email, members=members)
                pid = conn.execute(
                    """INSERT INTO custom_person (workspace_id, user_id, full_name, email, role_id, start_date)
                       VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""", (ctx.ws_id, user_id, name, email, role_id, start)).fetchone()["id"]
                add_history(ctx, pid, "join", role_id, None, S2, start)
                counts["people"] += 1
                S2.people[pid] = {"id": pid, "user_id": user_id, "email": email, "full_name": name, "role_id": role_id}
    if any(counts.values()):
        audit.record(ctx, "chart", "structure_imported", "structure", None,
                     "Imported structure: " + ", ".join(f"{n} new {k}" for k, n in counts.items() if n), after=counts)
    return {"created": counts}
