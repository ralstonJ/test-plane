"""Today's workload of people, read straight from Plane's tables: open tasks from Tasks (TSK)."""

from core import project_by_identifier

UNKNOWN = {"open_tasks": None}
NOTHING = {"open_tasks": 0}
OPEN_ISSUE = "i.deleted_at IS NULL AND i.archived_at IS NULL AND NOT i.is_draft"


def for_users(conn, workspace_id, user_ids, tz="UTC"):
    """{user_id: {open_tasks}}: each person's open tasks in the Tasks project."""
    out = {u: dict(NOTHING) for u in user_ids}
    if not user_ids:
        return out
    ids = list(user_ids)
    tsk = project_by_identifier(conn, workspace_id, "TSK")
    if tsk:
        rows = conn.execute(
            f"""SELECT ia.assignee_id AS user_id, count(*) AS n
                  FROM issues i
                  JOIN states s ON s.id = i.state_id
                  JOIN issue_assignees ia ON ia.issue_id = i.id AND ia.deleted_at IS NULL
                 WHERE i.project_id = %s AND {OPEN_ISSUE} AND s."group" NOT IN ('completed', 'cancelled')
                   AND ia.assignee_id = ANY(%s)
                 GROUP BY ia.assignee_id""", (tsk["id"], ids)).fetchall()
        for r in rows:
            out[r["user_id"]]["open_tasks"] = r["n"]
    return out
