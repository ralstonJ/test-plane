"""Background rules: one thread inside org-api that reacts to what happened in the Tasks project,
whoever did it and wherever (a custom page or Plane's own screens).

Every TICK seconds, for each workspace that has the Tasks project and a system user:

  1. adopt       work items made in Plane's own UI get their custom_task row (team from the owner or creator)
  2. activity    Plane's activity log of the last WINDOW is re-read; each row is handled once
                 (custom_processed_activity):
                   status -> Done         the next task in the chain is created (type's "next type"),
                                          and the parent record is closed when its chain has ended
                   status -> In progress  the start date is set when empty; the parent record follows
                   owner changed          one owner only (the latest wins); the team follows an owner
                                          from another department
  3. leavers     open tasks of someone whose end date arrived go back to their team's queue
     movers      open tasks of someone whose planned move took effect get the moved marker
  4. members     people in the chart who are not members of the Tasks project are added

The activity pass also fills the in-app inbox (notify.py): assigned, reassigned, my ticket done, mentioned.

Every SLOW_SECONDS (and at once on POST /org/api/rules/run) the slow pass runs, Run.slow():

  due            "due tomorrow" and "overdue" notifications (the owner; overdue also the team lead)
  escalate       an open ticket `escalation_days` working days past its deadline goes to the team lead,
                 after the same again to the role above; one step per run, each recorded as a comment,
                 an audit row (area tickets) and a notification. The owner does not change.
  archive        Done / Cancelled tickets are archived `archive_days` days after they closed; a parent
                 record goes with all its tasks, once the whole record is closed
  recurring      a weekly / monthly task type gets its ticket for the current week / month
  managers       someone whose manager changed in the org chart is told

Everything the scheduler writes to Plane goes through the system user (plane.as_system), so Plane's
history says "System". A failure is logged and tried again on the next tick while the activity row
is inside the window; the window overlaps on purpose, because Plane writes its activity rows from a
background worker, a few seconds after the change itself.
"""

import html
import logging
import threading
import time
import uuid
from datetime import timedelta

import audit
import notify
import orgchart
import plane
import settings
import tasks
from core import ApiError, connect, member_rows, route
from taskrules import STATUS_LABELS, add_working_days, escalation_step, recurrence_period, status_key, working_days_between

TICK_SECONDS = 15
SLOW_SECONDS = 300
WINDOW = "10 minutes"
_last_slow = {}                      # workspace id -> time.time() of the last slow pass
log = logging.getLogger("org.rules")


def workspaces(conn):
    return conn.execute(
        """SELECT w.id, w.slug, w.name, w.timezone FROM workspaces w
            WHERE w.deleted_at IS NULL
              AND EXISTS (SELECT 1 FROM projects p WHERE p.workspace_id = w.id AND p.identifier = 'TSK' AND p.deleted_at IS NULL AND p.archived_at IS NULL)
              AND EXISTS (SELECT 1 FROM users u WHERE u.is_bot AND u.username = 'system_bot_' || w.id)""").fetchall()


def today_in(conn, ws):
    tz = ws["timezone"] if conn.execute("SELECT 1 FROM pg_timezone_names WHERE name = %s", (ws["timezone"],)).fetchone() else "UTC"
    return tz, conn.execute("SELECT (now() AT TIME ZONE %s)::date AS d", (tz,)).fetchone()["d"]


class Run:
    """One workspace in one tick."""

    def __init__(self, conn, ws):
        self.conn, self.ws = conn, ws
        self.b = tasks.board(conn, ws["id"])
        self.tz, self.today = today_in(conn, ws)
        self.S = orgchart.load_structure(conn, ws["id"], self.today)
        self.types = tasks.types_of(conn, ws["id"])
        self.bot = plane.system_user(conn, ws["id"])
        self.create, self.patch = tasks.system_writers(conn, ws, self.b)
        self.by_user = {p["user_id"]: p for p in self.S.active.values() if p["user_id"]}
        self.names = tasks.names_of(conn, ws["id"])

    def key(self, task):
        return f"TSK-{task['sequence_id']}"

    def tell(self, user_id, kind, title, body=None, issue_id=None, link=None, dedupe=None):
        if user_id is None or (self.bot and user_id == self.bot["user_id"]):
            return False
        return notify.send(self.conn, self.ws["id"], user_id, kind, title, body, issue_id, link, dedupe)

    def task(self, issue_id):
        return self.conn.execute(tasks.TASK_SQL + " AND i.id = %s", (self.b["project"]["id"], issue_id)).fetchone()

    def department_of(self, user_id):
        p = self.by_user.get(user_id)
        return self.S.roles[p["role_id"]]["department_id"] if p else None

    def comment(self, issue_id, html_text):
        plane.as_system(self.conn, self.ws, "POST", f"/projects/{self.b['project']['id']}/work-items/{issue_id}/comments/",
                        {"comment_html": html_text})

    # ---- 1. work items made in Plane's own UI --------------------------------------------
    def adopt(self):
        rows = self.conn.execute(
            tasks.TASK_SQL + " AND t.issue_id IS NULL ORDER BY i.created_at LIMIT 50", (self.b["project"]["id"],)).fetchall()
        labels = {t["label_id"]: t["id"] for t in self.types.values() if t["label_id"] and not t["retired_at"]}
        for row in rows:
            owner = (row["assignee_ids"] or [None])[-1]
            type_id = next((labels[r["label_id"]] for r in self.conn.execute(
                "SELECT label_id FROM issue_labels WHERE issue_id = %s AND deleted_at IS NULL", (row["id"],)).fetchall()
                if r["label_id"] in labels), None)
            dept = self.department_of(owner) or self.department_of(row["created_by_id"])
            if dept is None and type_id:
                dept = self.types[type_id]["default_department_id"]
            tasks.track(self.conn, self.ws["id"], self.b["project"]["id"], row["id"], type_id=type_id, department_id=dept, origin="plane")
        return len(rows)

    # ---- 2. Plane's activity log ----------------------------------------------------------
    def activity(self):
        rows = self.conn.execute(
            f"""SELECT a.id, a.issue_id, a.field, a.verb, a.actor_id, a.old_identifier, a.new_identifier, a.new_value, a.created_at
                  FROM issue_activities a
                 WHERE a.project_id = %s AND a.deleted_at IS NULL AND a.created_at > now() - interval '{WINDOW}'
                   AND (a.field IN ('state', 'assignees') OR (a.field = 'comment' AND a.verb = 'created'))
                   AND NOT EXISTS (SELECT 1 FROM custom_processed_activity p WHERE p.activity_id = a.id)
                 ORDER BY a.created_at LIMIT 200""", (self.b["project"]["id"],)).fetchall()
        done = 0
        for a in rows:
            try:
                with self.conn.transaction():
                    self.conn.execute("INSERT INTO custom_processed_activity (activity_id) VALUES (%s) ON CONFLICT DO NOTHING", (a["id"],))
                    task = self.task(a["issue_id"])
                    if task:
                        if a["field"] == "state":
                            self.status_changed(task, a)
                            self.tell_done(task, a)
                        elif a["field"] == "comment":
                            self.tell_mentioned(task, a)
                        else:
                            self.tell_owner(task, a)
                            if a["new_identifier"]:
                                self.owner_changed(task, a)
                done += 1
            except ApiError as exc:
                log.warning("%s: activity %s on %s not handled yet: %s", self.ws["slug"], a["field"], a["issue_id"], exc.message)
            self.conn.commit()
        return done

    # ---- 2b. the inbox: what the activity log says concerns someone ---------------------------
    def tell_owner(self, task, a):
        """One assignee row of Plane's log: someone became the owner (new_identifier) or stopped
        being it (old_identifier). The two halves of a reassignment are a few milliseconds apart."""
        actor, who = a["actor_id"], self.names.get(a["actor_id"], "Someone")
        other = self.conn.execute(
            """SELECT old_identifier, new_identifier FROM issue_activities
                WHERE issue_id = %s AND field = 'assignees' AND id <> %s AND deleted_at IS NULL AND actor_id IS NOT DISTINCT FROM %s
                  AND created_at BETWEEN %s - interval '5 seconds' AND %s + interval '5 seconds'
                ORDER BY abs(extract(epoch FROM created_at - %s)) LIMIT 1""",
            (task["id"], a["id"], actor, a["created_at"], a["created_at"], a["created_at"])).fetchone()
        label = f"{self.key(task)}: {task['name']}"
        if a["new_identifier"]:
            gained, lost = a["new_identifier"], other["old_identifier"] if other else None
            if gained == actor:
                return
            if lost and lost != gained:
                self.tell(gained, "reassigned", f"{label} was reassigned to you", f"By {who}, from {self.names.get(lost, 'someone else')}.",
                          task["id"], dedupe=f"act:{a['id']}")
            else:
                self.tell(gained, "assigned", f"{label} is assigned to you", f"By {who}.", task["id"], dedupe=f"act:{a['id']}")
        elif a["old_identifier"] and a["old_identifier"] != actor:
            gained = other["new_identifier"] if other else None
            self.tell(a["old_identifier"], "reassigned", f"{label} is no longer yours",
                      f"{who} gave it to {self.names.get(gained, 'someone else')}." if gained else f"{who} put it back in the team queue.",
                      task["id"], dedupe=f"act:{a['id']}")

    def tell_done(self, task, a):
        if status_key(task["state_name"], task["state_group"]) != "done" or task["is_parent"]:
            return
        if task["created_by_id"] and task["created_by_id"] != a["actor_id"]:
            self.tell(task["created_by_id"], "done", f"{self.key(task)} is done: {task['name']}",
                      f"Closed by {self.names.get(a['actor_id'], 'someone')}.", task["id"], dedupe=f"done:{task['id']}:{task['completed_at']}")

    def tell_mentioned(self, task, a):
        for user_id in tasks.mention_ids(a["new_value"] or ""):
            if user_id != a["actor_id"]:
                self.tell(user_id, "mentioned", f"{self.names.get(a['actor_id'], 'Someone')} mentioned you on {self.key(task)}: {task['name']}",
                          None, task["id"], dedupe=f"act:{a['id']}")

    def status_changed(self, task, a):
        # act on what the task is now, not on what one activity row said: several may be waiting
        status = status_key(task["state_name"], task["state_group"])
        if status == "in_progress" and task["start_date"] is None and (task["target_date"] is None or self.today <= task["target_date"]):
            self.patch(task["id"], {"start_date": self.today.isoformat()})
        if status == "done" and not task["is_parent"]:
            self.next_in_chain(task)
        if task["parent_id"]:
            self.parent_follows(task["parent_id"])

    def next_in_chain(self, task):
        ttype = self.types.get(task["type_id"])
        nxt = self.types.get(ttype["next_type_id"]) if ttype and ttype["next_type_id"] else None
        if not nxt or nxt["retired_at"]:
            return
        row = self.conn.execute("SELECT next_issue_id FROM custom_task WHERE issue_id = %s FOR UPDATE", (task["id"],)).fetchone()
        if not row or row["next_issue_id"]:
            return                                          # already has its follow-up (reopened and closed again)
        parent = self.task(task["parent_id"]) if task["parent_id"] else None

        def create(payload):
            body = {tasks.V1_NAMES.get(k, k): v for k, v in payload.items() if v is not None}
            body.update(external_source="org-api-chain", external_id=str(task["id"]))     # Plane refuses a second one
            status, made = plane.as_system(self.conn, self.ws, "POST", f"/projects/{self.b['project']['id']}/work-items/", body, allow=(409,))
            return uuid.UUID(made["id"])

        new_id = tasks.spawn(self.conn, self.ws, self.b, self.S, nxt, task["parent_id"], parent["name"] if parent else None, "chain",
                             self.today, self.tz, create, self.patch, previous_id=task["id"])
        log.info("%s: TSK-%s done -> created \"%s\" (%s)", self.ws["slug"], task["sequence_id"], nxt["name"], new_id)

    def parent_follows(self, parent_id):
        parent = self.task(parent_id)
        if not parent or not parent["is_parent"]:
            return
        kids = self.conn.execute(tasks.TASK_SQL + " AND i.parent_id = %s", (self.b["project"]["id"], parent_id)).fetchall()
        if not kids:
            return
        statuses = [status_key(k["state_name"], k["state_group"]) for k in kids]
        now = status_key(parent["state_name"], parent["state_group"])
        target = None
        if all(s in ("done", "cancelled") for s in statuses):
            # the chain has ended when no finished task still owes a follow-up
            owed = any(s == "done" and k["next_issue_id"] is None and (self.types.get(k["type_id"]) or {}).get("next_type_id")
                       and not (self.types.get(self.types[k["type_id"]]["next_type_id"]) or {"retired_at": True})["retired_at"]
                       for s, k in zip(statuses, kids))
            if not owed:
                target = "done" if "done" in statuses else "cancelled"
        elif any(s in ("in_progress", "blocked", "done") for s in statuses):
            target = "in_progress"
        if target and target != now:
            self.patch(parent_id, {"state_id": str(self.b["states"][target]["id"])})

    def owner_changed(self, task, a):
        owners = list(task["assignee_ids"] or [])
        if len(owners) > 1:                                 # Plane allows several assignees; a task has one owner
            keep = owners[-1]
            self.patch(task["id"], {"assignee_ids": [str(keep)]})
            self.comment(task["id"], "<p>A task has one owner: the latest assignee was kept as the owner.</p>")
            owners = [keep]
        if not owners or task["moved_at"] is not None:
            return
        dept = self.department_of(owners[0])
        if dept and dept != task["department_id"]:          # the team changes only when the new owner is in another department
            tasks.track(self.conn, self.ws["id"], self.b["project"]["id"], task["id"], department_id=dept)

    # ---- 3. people who left ----------------------------------------------------------------
    def leavers(self):
        """Open tasks of people whose end date has arrived go back to the queue. org-api leaves a
        marker when HR enters an end date of today or earlier; an end date that was in the future
        when it was entered is found here on the day, from the chart itself."""
        keys = {k["key"]: k["key"].split(":", 1)[1] for k in self.conn.execute(
            "SELECT key FROM custom_setting WHERE workspace_id = %s AND key LIKE 'return_tasks:%%'", (self.ws["id"],)).fetchall()}
        gone = {str(p["user_id"]) for p in self.S.people.values()
                if p["user_id"] and p["user_id"] not in self.by_user and p["end_date"] and p["end_date"] <= self.today}
        for user_id in sorted(set(keys.values()) | gone):
            if uuid.UUID(user_id) in self.by_user:
                rows = []                                   # back in the chart since: nothing to return
            else:
                rows = self.conn.execute(
                    tasks.TASK_SQL + """ AND s."group" NOT IN ('completed', 'cancelled')
                        AND EXISTS (SELECT 1 FROM issue_assignees x WHERE x.issue_id = i.id AND x.deleted_at IS NULL AND x.assignee_id = %s)""",
                    (self.b["project"]["id"], user_id)).fetchall()
            name = self.conn.execute("SELECT full_name FROM custom_person WHERE workspace_id = %s AND user_id = %s", (self.ws["id"], user_id)).fetchone()
            for row in rows:
                payload = {"assignee_ids": []}
                if status_key(row["state_name"], row["state_group"]) == "todo":
                    payload["state_id"] = str(self.b["states"]["backlog"]["id"])
                self.patch(row["id"], payload)
                self.comment(row["id"], f"<p>Back in the team queue: {name['full_name'] if name else 'the owner'} has left.</p>")
                self.conn.execute("UPDATE custom_task SET moved_at = NULL, moved_from_user_id = NULL, moved_to_department_id = NULL WHERE issue_id = %s", (row["id"],))
            self.conn.execute("DELETE FROM custom_setting WHERE workspace_id = %s AND key = %s", (self.ws["id"], f"return_tasks:{user_id}"))
            self.conn.commit()
            if rows:
                log.info("%s: returned %d open task(s) of a leaver to the queue", self.ws["slug"], len(rows))

    # ---- 3b. people who moved on a planned date ----------------------------------------------
    def movers(self):
        """An open task whose owner now sits in another department than the task, with no marker:
        the owner's planned move has taken effect (a move made today is marked at once by org-api).
        Assignments younger than two minutes are left to the activity pass, which moves the team."""
        rows = self.conn.execute(
            tasks.TASK_SQL + """ AND s."group" NOT IN ('completed', 'cancelled') AND t.moved_at IS NULL AND t.department_id IS NOT NULL
                AND NOT coalesce(t.is_parent, false)
                AND EXISTS (SELECT 1 FROM issue_assignees x WHERE x.issue_id = i.id AND x.deleted_at IS NULL)
                AND NOT EXISTS (SELECT 1 FROM issue_assignees x WHERE x.issue_id = i.id AND x.deleted_at IS NULL
                                   AND x.created_at > now() - interval '2 minutes')""", (self.b["project"]["id"],)).fetchall()
        n = 0
        for row in rows:
            owner = row["assignee_ids"][-1]
            dept = self.department_of(owner)
            if dept and dept != row["department_id"]:
                tasks.track(self.conn, self.ws["id"], self.b["project"]["id"], row["id"], moved_at=self.now(), moved_from_user_id=owner,
                            moved_to_department_id=dept)
                n += 1
        return n

    def now(self):
        return self.conn.execute("SELECT now() AS n").fetchone()["n"]

    # ---- 4. project membership ---------------------------------------------------------------
    def members(self):
        """People in the chart who are not members of the Tasks project yet (at most 5 a tick).
        Plane refuses a project role below the person's workspace role, so admins join as admins."""
        have = tasks.project_member_ids(self.conn, self.b["project"]["id"])
        roles = {m["user_id"]: m["workspace_role"] for m in member_rows(self.conn, self.ws["id"])}
        missing = [u for u in self.by_user if u not in have and roles.get(u, 0) >= 15][:5]
        for user_id in missing:
            try:
                plane.as_system(self.conn, self.ws, "POST", f"/projects/{self.b['project']['id']}/project-members/",
                                {"member": str(user_id), "role": 20 if roles[user_id] >= 20 else 15})
            except ApiError as exc:
                log.warning("%s: could not add %s to the Tasks project: %s", self.ws["slug"], user_id, exc.message)
        return len(missing)


    # ---- 5. the slow pass ---------------------------------------------------------------------
    def open_rows(self, extra, args=()):
        return self.conn.execute(
            tasks.TASK_SQL + """ AND s."group" NOT IN ('completed', 'cancelled') AND NOT coalesce(t.is_parent, false) """ + extra,
            (self.b["project"]["id"], *args)).fetchall()

    def lead_user(self, department_id):
        lead = self.S.department_lead(department_id) if department_id else None
        return lead

    def due(self):
        """Due tomorrow (the owner) and overdue (the owner and the team lead), once per ticket and deadline."""
        n = 0
        for row in self.open_rows("AND i.target_date = %s", (self.today + timedelta(days=1),)):
            owner = (row["assignee_ids"] or [None])[-1]
            n += self.tell(owner, "due_tomorrow", f"{self.key(row)} is due tomorrow: {row['name']}", None, row["id"],
                           dedupe=f"due:{row['id']}:{row['target_date']}")
        for row in self.open_rows("AND i.target_date < %s", (self.today,)):
            owner = (row["assignee_ids"] or [None])[-1]
            title = f"{self.key(row)} is overdue: {row['name']}"
            body = f"The deadline was {row['target_date'].isoformat()}."
            n += self.tell(owner, "overdue", title, body, row["id"], dedupe=f"overdue:{row['id']}:{row['target_date']}")
            lead = self.lead_user(row["department_id"])
            if lead and lead["user_id"] and lead["user_id"] != owner:
                n += self.tell(lead["user_id"], "overdue", title, body + f" Owner: {self.names.get(owner, 'nobody (team queue)')}.", row["id"],
                               dedupe=f"overdue:{row['id']}:{row['target_date']}")
        return n

    def escalate(self):
        """Overdue goes to the team lead, still overdue goes to the role above: one step per run."""
        days = settings.get(self.conn, self.ws["id"], "escalation_days")
        self.conn.execute(
            """UPDATE custom_task t SET escalation_level = 0, escalated_at = NULL, updated_at = now()
                FROM issues i JOIN states s ON s.id = i.state_id
               WHERE t.issue_id = i.id AND t.workspace_id = %s AND t.escalation_level > 0
                 AND (s."group" IN ('completed', 'cancelled') OR i.target_date IS NULL OR i.target_date >= %s OR %s = 0)""",
            (self.ws["id"], self.today, days))
        if not days:
            return 0
        n = 0
        for row in self.open_rows("AND i.target_date < %s AND coalesce(t.escalation_level, 0) < 2", (self.today,)):
            overdue = working_days_between(row["target_date"], self.today)
            level = row["escalation_level"]
            if escalation_step(overdue, days) <= level:
                continue
            owner = (row["assignee_ids"] or [None])[-1]
            lead = self.lead_user(row["department_id"])
            first = lead
            if lead and lead["user_id"] and lead["user_id"] == owner:       # the lead's own ticket starts one step higher
                first = self.S.manager_of(lead)
            target = first if level == 0 else (self.S.manager_of(first) if first else None)
            if not target:
                continue                                                    # nobody above: it stays where it is
            role = self.S.roles[target["role_id"]]["name"]
            step = "the team lead" if level == 0 and target is lead else "the role above"
            text = (f"Escalated to {step}, {target['full_name']} ({role}): {overdue} working day(s) past the deadline "
                    f"of {row['target_date'].isoformat()}.")
            self.comment(row["id"], f"<p><strong>Escalation {level + 1}:</strong> {html.escape(text)}</p>")
            self.conn.execute("UPDATE custom_task SET escalation_level = %s, escalated_at = now(), updated_at = now() WHERE issue_id = %s",
                              (level + 1, row["id"]))
            audit.record_system(self.conn, self.ws["id"], "tickets", "escalated", "task", row["id"], f"{self.key(row)} \"{row['name']}\": {text}",
                                before={"escalation_level": level}, after={"escalation_level": level + 1, "to": target["full_name"]})
            self.tell(target["user_id"], "escalated", f"{self.key(row)} is escalated to you: {row['name']}",
                      f"{overdue} working day(s) overdue. Owner: {self.names.get(owner, 'nobody (team queue)')}.", row["id"],
                      dedupe=f"escalated:{row['id']}:{level + 1}:{row['target_date']}")
            n += 1
        return n

    def archive(self):
        """Closed tickets leave the lists `archive_days` days after they closed. Plane's own
        auto-archive counts in months and its API has no archive call for a key, so the date is
        written by SQL together with the activity row Plane itself writes."""
        days = settings.get(self.conn, self.ws["id"], "archive_days")
        if not days:
            return 0
        # closed, and not touched since, for that long (a restored ticket is not archived again the next minute)
        closed = """ AND s."group" IN ('completed', 'cancelled')
                     AND greatest(coalesce(i.completed_at, i.updated_at), i.updated_at) < now() - make_interval(days => %s)"""
        alone = self.conn.execute(tasks.TASK_SQL + closed + """ AND (i.parent_id IS NULL OR NOT EXISTS (
                    SELECT 1 FROM custom_task pt WHERE pt.issue_id = i.parent_id AND pt.is_parent))
                AND NOT EXISTS (SELECT 1 FROM issues k JOIN states ks ON ks.id = k.state_id
                                 WHERE k.parent_id = i.id AND k.deleted_at IS NULL AND k.archived_at IS NULL
                                   AND NOT (ks."group" IN ('completed', 'cancelled')
                                            AND greatest(coalesce(k.completed_at, k.updated_at), k.updated_at) < now() - make_interval(days => %s)))
                LIMIT 200""", (self.b["project"]["id"], days, days)).fetchall()
        ids = [r["id"] for r in alone]
        if ids:                                              # a parent record takes its (closed) tasks along
            ids += [r["id"] for r in self.conn.execute(
                "SELECT id FROM issues WHERE parent_id = ANY(%s) AND deleted_at IS NULL AND archived_at IS NULL", (ids,)).fetchall()]
        for issue_id in ids:
            self.conn.execute("UPDATE issues SET archived_at = %s WHERE id = %s AND archived_at IS NULL", (self.today, issue_id))
            self.conn.execute(
                """INSERT INTO issue_activities (id, created_at, updated_at, verb, field, old_value, new_value, comment, attachments,
                                                 issue_id, project_id, workspace_id, actor_id, epoch)
                   VALUES (gen_random_uuid(), now(), now(), 'updated', 'archived_at', NULL, 'archive', 'Plane has archived the issue', '{}',
                           %s, %s, %s, %s, extract(epoch FROM now()))""",
                (issue_id, self.b["project"]["id"], self.ws["id"], self.bot["user_id"]))
        if ids:
            audit.record_system(self.conn, self.ws["id"], "tickets", "archived", "project", self.b["project"]["id"],
                                f"Archived {len(ids)} closed ticket(s) that were closed more than {days} days ago")
        return len(ids)

    def recurring(self):
        """A weekly or monthly type is created on a schedule, not by hand: one ticket per period."""
        n = 0
        for ttype in self.types.values():
            if ttype["retired_at"] or ttype["recurrence"] not in ("weekly", "monthly"):
                continue
            period, label = recurrence_period(ttype["recurrence"], self.today)
            external = f"{ttype['id']}:{period}"
            if self.conn.execute("SELECT 1 FROM issues WHERE project_id = %s AND external_source = 'org-api-recurring' AND external_id = %s",
                                 (self.b["project"]["id"], external)).fetchone():
                continue                                     # made already (also when it was deleted since)

            def create(payload, external=external):
                body = {tasks.V1_NAMES.get(k, k): v for k, v in payload.items() if v is not None}
                body.update(external_source="org-api-recurring", external_id=external)
                status, made = plane.as_system(self.conn, self.ws, "POST", f"/projects/{self.b['project']['id']}/work-items/", body, allow=(409,))
                return uuid.UUID(made["id"])

            issue_id = tasks.spawn(self.conn, self.ws, self.b, self.S, ttype, None, label, "recurring", self.today, self.tz, create, self.patch)
            log.info("%s: recurring \"%s\" for %s (%s)", self.ws["slug"], ttype["name"], label, issue_id)
            n += 1
        return n

    def manager_changes(self):
        """Tell someone when the org chart gives them another manager. The first sight of a person
        only records who their manager is."""
        known = {r["person_id"]: r["manager_person_id"] for r in self.conn.execute(
            "SELECT person_id, manager_person_id FROM custom_manager_snapshot WHERE workspace_id = %s", (self.ws["id"],)).fetchall()}
        n = 0
        for person_id, manager_id in self.S.managers().items():
            if person_id in known and known[person_id] == manager_id:
                continue
            self.conn.execute(
                """INSERT INTO custom_manager_snapshot (workspace_id, person_id, manager_person_id) VALUES (%s, %s, %s)
                   ON CONFLICT (workspace_id, person_id) DO UPDATE SET manager_person_id = EXCLUDED.manager_person_id""",
                (self.ws["id"], person_id, manager_id))
            if person_id in known:
                person, manager = self.S.active[person_id], self.S.active.get(manager_id)
                title = (f"Your manager is now {manager['full_name']}" if manager else "You no longer have a manager in the org chart")
                body = f"{self.S.roles[manager['role_id']]['name']}, by the org chart." if manager else None
                n += self.tell(person["user_id"], "manager_changed", title, body, None, "/org",
                               dedupe=f"manager:{person_id}:{manager_id}:{self.today}")
        return n

    def slow(self):
        out = {}
        for name in ("due", "escalate", "archive", "recurring", "manager_changes"):
            try:
                with self.conn.transaction():
                    out[name] = getattr(self, name)()
            except ApiError as exc:
                out[name] = f"failed: {exc.message}"
                log.warning("%s: %s failed: %s", self.ws["slug"], name, exc.message)
        return out


@route("POST", "/rules/run", write=True)
def run_now(ctx):
    """Run the slow pass now instead of waiting for the next one (admins and HR; used by the
    Admin page's "Run the rules now" and by the scenario checks)."""
    if not settings.can_edit(ctx):
        raise ApiError(403, "Only workspace admins and HR (a role that may edit the chart) can run the rules")
    ws = ctx.conn.execute("SELECT id, slug, name, timezone FROM workspaces WHERE id = %s", (ctx.ws_id,)).fetchone()
    b = tasks.board(ctx.conn, ctx.ws_id)
    run = Run(ctx.conn, ws) if b and not b["missing"] else None
    if not run or not run.bot:
        raise ApiError(409, "The rules need the Tasks project and the system user: set tasks up on the Admin page first", not_set_up=True)
    result = run.slow()
    _last_slow[ws["id"]] = time.time()
    return {"ran": result}


def tick():
    with connect() as conn:
        for ws in workspaces(conn):
            try:
                run = Run(conn, ws)
                if not run.b or run.b["missing"] or not run.bot:
                    continue
                run.adopt()
                conn.commit()
                run.activity()
                run.leavers()
                run.movers()
                run.members()
                conn.commit()
                if time.time() - _last_slow.get(ws["id"], 0) >= SLOW_SECONDS:
                    _last_slow[ws["id"]] = time.time()
                    done = run.slow()
                    conn.commit()
                    if any(done.values()):
                        log.info("%s: slow pass %s", ws["slug"], done)
            except ApiError as exc:
                conn.rollback()
                log.warning("%s: %s", ws["slug"], exc.message)
            except Exception:  # noqa: BLE001  (the loop must survive one workspace's trouble)
                conn.rollback()
                log.exception("%s: rules failed this tick", ws["slug"])


def loop():
    time.sleep(5)
    while True:
        started = time.time()
        try:
            tick()
        except Exception:  # noqa: BLE001
            log.exception("rules tick failed")
        time.sleep(max(1.0, TICK_SECONDS - (time.time() - started)))


def start():
    thread = threading.Thread(target=loop, name="rules", daemon=True)
    thread.start()
    return thread
