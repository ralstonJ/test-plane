"""The home page and the audit log viewer: one read each, put together from the other modules.

  GET /org/api/home                 everything the home page shows for the caller: my open tickets by status,
                                    due today, overdue, tickets I created that wait on others,
                                    pinned filters, unread notifications; for a lead also the team queue and
                                    the team's open tasks; for HR (a role that may edit the chart) also what waits in the chart
  GET /org/api/audit/log?area=chart|tickets|settings|workspace|project&q=&from=&to=&before=&limit=
                                    the audit log for HR and admins: org-api's own audit rows (custom_audit)
                                    merged with Plane's activity log of the Tasks project (TSK)
"""

from datetime import timedelta

import audit
import notify
import orgchart
import tasks
import tickets
from core import ApiError, as_date, member_rows, person_name, project_by_identifier, route
from taskrules import OPEN_STATUSES, STATUS_LABELS

BRIEF = ("id", "key", "name", "status", "status_label", "priority", "deadline", "overdue", "owner_user_id", "owner_name",
         "created_by_name", "department_id", "department_name", "type_name", "moved", "escalation_level")


def brief(task, today):
    task["overdue"] = bool(task["open"] and task["deadline"] and task["deadline"] < today)
    return {k: task[k] for k in BRIEF}


def by_deadline(t):
    return (t["deadline"] is None, t["deadline"] or "", t["key"])


@route("GET", "/home")
def home(ctx):
    sc = tasks.Scope(ctx)
    S, me = sc.S, sc.me
    role = S.roles[me["role_id"]] if me else None
    manager = S.manager_of(me) if me else None
    editor = ctx.is_admin or bool(sc.perms["can_edit_chart"])
    out = {
        "today": ctx.today, "workspace": ctx.ws,
        "me": {"user_id": ctx.user_id, "name": person_name(ctx.user), "person_id": me["id"] if me else None, "in_chart": me is not None,
               "role_name": role["name"] if role else None,
               "department_id": sc.own_department, "department_name": S.departments[sc.own_department]["name"] if sc.own_department else None,
               "manager_name": manager["full_name"] if manager else None, "is_admin": ctx.is_admin, "can_edit_chart": editor,
               "can_create_tickets": ctx.is_admin or bool(sc.perms["can_create_tickets"])},
        "tasks": None, "team": None, "hr": None, "filters": [],
        "notifications": {"unread": notify.unread_count(ctx.conn, ctx.ws_id, ctx.user_id),
                          "latest": notify.inbox(ctx.conn, ctx.ws_id, ctx.user_id, limit=8)},
    }
    b = tasks.board(ctx.conn, ctx.ws_id)
    ready = bool(b) and not b["missing"]
    names, types = tasks.names_of(ctx.conn, ctx.ws_id), tasks.types_of(ctx.conn, ctx.ws_id)
    open_sql = tasks.TASK_SQL + """ AND s."group" NOT IN ('completed', 'cancelled') AND NOT coalesce(t.is_parent, false) """
    if ready:
        project = b["project"]["id"]
        mine = [brief(tasks.shape(r, names, types, S), ctx.today) for r in ctx.conn.execute(
            open_sql + "AND EXISTS (SELECT 1 FROM issue_assignees a WHERE a.issue_id = i.id AND a.deleted_at IS NULL AND a.assignee_id = %s)",
            (project, ctx.user_id)).fetchall()]
        mine.sort(key=by_deadline)
        waiting = [brief(tasks.shape(r, names, types, S), ctx.today) for r in ctx.conn.execute(
            open_sql + """AND i.created_by_id = %s AND NOT EXISTS (
                SELECT 1 FROM issue_assignees a WHERE a.issue_id = i.id AND a.deleted_at IS NULL AND a.assignee_id = %s)""",
            (project, ctx.user_id, ctx.user_id)).fetchall()]
        waiting.sort(key=by_deadline)
        out["tasks"] = {
            "open": mine, "open_limit": tasks.open_limit(ctx.conn, ctx.ws_id),
            "by_status": [{"status": k, "label": STATUS_LABELS[k], "count": sum(1 for t in mine if t["status"] == k)} for k in OPEN_STATUSES],
            "due_today": [t for t in mine if t["deadline"] == ctx.today],
            "overdue": [t for t in mine if t["overdue"]],
            "waiting": waiting,
        }
        pinned = [f for f in tickets.filter_rows(ctx) if f["pinned"]]
        counts = tickets.filter_counts(ctx, b, sc, pinned)
        out["filters"] = [{**f, "count": counts.get(f["id"])} for f in pinned]

    # a lead also sees the team queue and the team's open tasks: every department whose lead the caller is
    led = [d for d in S.departments if me and (S.department_lead(d) or {}).get("id") == me["id"]] if me else []
    if me and not led and sc.own_department and sc.leads(sc.own_department) and not ctx.is_admin:
        led = [sc.own_department]
    if led:
        teams = []
        for dept_id in led:
            view = orgchart.team_view(ctx, S, me, dept_id)
            members = [{"person_id": m["id"], "user_id": m["user_id"], "name": m["full_name"], "role_name": m["role_name"],
                        "open_tasks": m["open_tasks"]}
                       for m in view["members"]]
            queue = []
            if ready:
                queue = [brief(tasks.shape(r, names, types, S), ctx.today) for r in ctx.conn.execute(
                    open_sql + "AND t.department_id = %s", (b["project"]["id"], dept_id)).fetchall()]
                queue.sort(key=by_deadline)
            unassigned = [t for t in queue if t["owner_user_id"] is None]
            teams.append({
                "department_id": dept_id, "department_name": S.departments[dept_id]["name"], "members": members,
                "queue": {"open": len(queue), "unassigned": len(unassigned), "overdue": sum(1 for t in queue if t["overdue"]),
                          "moved": sum(1 for t in queue if t["moved"]), "escalated": sum(1 for t in queue if t["escalation_level"]),
                          "waiting": unassigned[:8], "late": [t for t in queue if t["overdue"]][:8]},
            })
        out["team"] = teams

    # HR also sees chart changes pending
    if editor:
        linked = {p["user_id"] for p in S.people.values() if p["user_id"]}
        pending = ctx.conn.execute(
            """SELECT h.id, h.person_id, p.full_name, h.role_name, h.department_name, h.effective_date
                 FROM custom_person_history h JOIN custom_person p ON p.id = h.person_id
                WHERE h.workspace_id = %s AND h.kind = 'move' AND h.applied_at IS NULL AND h.cancelled_at IS NULL
                ORDER BY h.effective_date""", (ctx.ws_id,)).fetchall()
        out["hr"] = {
            "pending_moves": pending,
            "joining": [{"person_id": p["id"], "name": p["full_name"], "role_name": S.roles[p["role_id"]]["name"] if p["role_id"] in S.roles else None,
                         "date": p["start_date"]} for p in sorted(S.people.values(), key=lambda p: p["start_date"]) if S.is_upcoming(p)],
            "leaving": [{"person_id": p["id"], "name": p["full_name"], "role_name": S.roles[p["role_id"]]["name"], "date": p["end_date"]}
                        for p in sorted(S.active.values(), key=lambda p: p["end_date"] or ctx.today) if p["end_date"]],
            "parked_logins": [{"user_id": m["user_id"], "name": person_name(m)} for m in member_rows(ctx.conn, ctx.ws_id)
                              if m["user_id"] not in linked],
            "without_login": [{"person_id": p["id"], "name": p["full_name"]} for p in S.active.values() if not p["user_id"]],
            "vacant_roles": [{"role_id": r["id"], "name": r["name"], "department_name": S.departments[r["department_id"]]["name"],
                              "acting_name": (S.active.get(r.get("acting_person_id")) or {}).get("full_name")}
                             for r in S.roles.values() if not S.holders(r["id"])],
            "recent_changes": [{k: e[k] for k in ("id", "at", "actor_name", "summary")} for e in audit.rows(ctx.conn, ctx.ws_id, area="chart", limit=5)],
        }
    return out


# --------------------------------------------------------------------------- audit log viewer

AREAS = ("chart", "tickets", "settings", "workspace", "project")
PLANE_SQL = """
SELECT a.id, a.created_at, a.actor_id, a.verb, a.field, a.old_value, a.new_value, a.old_identifier, a.new_identifier,
       a.issue_id, i.sequence_id, i.name
  FROM issue_activities a LEFT JOIN issues i ON i.id = a.issue_id
 WHERE a.project_id = %s AND a.deleted_at IS NULL
   AND (a.field IN ('state', 'assignees', 'target_date', 'start_date', 'priority', 'name', 'archived_at') OR a.field IS NULL
        OR a.verb = 'deleted')"""


@route("GET", "/audit/log")
def audit_log(ctx):
    S = orgchart.structure_of(ctx)
    orgchart.require_editor(ctx, S)
    q = ctx.query
    area = q.get("area") or None
    if area and area not in AREAS:
        raise ApiError(400, f"area must be one of {', '.join(AREAS)}")
    try:
        limit = max(1, min(int(q.get("limit") or 100), 300))
    except ValueError:
        raise ApiError(400, "limit must be a number")
    start, end = as_date(q.get("from"), "from"), as_date(q.get("to"), "to")
    text = (q.get("q") or "").strip().lower()
    fetch = 2000 if text else limit + 1
    args = []

    def when(col):
        parts = []
        if start:
            parts.append(f" AND ({col} AT TIME ZONE %s)::date >= %s")
        if end:
            parts.append(f" AND ({col} AT TIME ZONE %s)::date <= %s")
        if q.get("before"):
            parts.append(f" AND {col} < %s")
        return "".join(parts)

    for value in (start, end):
        if value:
            args += [ctx.tz, value]
    if q.get("before"):
        args.append(q["before"])
    entries = []
    try:
        rows = ctx.conn.execute(
            f"""SELECT id, at, actor_name, area, action, entity_type, entity_id, summary, before, after FROM custom_audit
                 WHERE workspace_id = %s {'AND area = %s' if area else ''} {when('at')}
                 ORDER BY at DESC LIMIT %s""", [ctx.ws_id, *([area] if area else []), *args, fetch]).fetchall()
        for r in rows:
            entries.append({"id": r["id"], "at": r["at"], "actor_name": r["actor_name"], "area": r["area"], "action": r["action"],
                            "summary": r["summary"], "source": "plane-settings" if r["area"] in ("workspace", "project") else "org-api", "key": None, "entity_id": r["entity_id"],
                            "before": r["before"], "after": r["after"]})
        names = tasks.names_of(ctx.conn, ctx.ws_id)
        project = project_by_identifier(ctx.conn, ctx.ws_id, "TSK") if area in (None, "tickets") else None
        if project:
            rows = ctx.conn.execute(PLANE_SQL + when("a.created_at") + " ORDER BY a.created_at DESC LIMIT %s",
                                    [project["id"], *args, fetch]).fetchall()
            for r in rows:
                phrase = tasks.activity_text(r, names, thing="ticket")
                if not phrase:
                    continue
                key = f"TSK-{r['sequence_id']}" if r["sequence_id"] else None
                who = names.get(r["actor_id"], "Someone")
                title = f" ({r['name']})" if r["name"] else ""
                entries.append({"id": r["id"], "at": r["created_at"], "actor_name": who, "area": "tickets",
                                "action": r["field"] or r["verb"], "summary": f"{key or 'A work item'}{title}: {who} {phrase}",
                                "source": "plane", "key": key, "entity_id": r["issue_id"], "before": None, "after": None})
    except Exception as exc:                              # a malformed ?before= reaches the database as a bad timestamp
        if exc.__class__.__name__ in ("InvalidDatetimeFormat", "DatetimeFieldOverflow"):
            raise ApiError(400, "before must be a timestamp")
        raise
    if text:
        entries = [e for e in entries if text in (e["summary"] or "").lower() or text in (e["actor_name"] or "").lower()
                   or text in (e["key"] or "").lower()]
    entries.sort(key=lambda e: e["at"], reverse=True)
    more = len(entries) > limit
    entries = entries[:limit]
    return {"entries": entries, "more": more, "next_before": entries[-1]["at"] if more and entries else None,
            "areas": [{"key": "chart", "label": "Org chart"}, {"key": "tickets", "label": "Tickets"},
                      {"key": "settings", "label": "Settings"},
                      {"key": "workspace", "label": "Workspace settings"}, {"key": "project", "label": "Project settings"}]}
