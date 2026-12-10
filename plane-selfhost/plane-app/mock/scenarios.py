#!/usr/bin/env python3
"""End-to-end scenarios: sign in as the mock people and drive each flow the way the pages do,
through the proxy, checking what comes back. Run it after the seed, from plane-selfhost/:

    python3 -I plane-app/mock/scenarios.py [--only chart,tasks,tickets] [--quick] [--keep]

  --only   run only the named groups (default: all)
  --quick  skip the slow steps (walking a claim to the end of its chain)
  --keep   leave the work items the scenarios created (default: they are deleted at the end)

Groups: chart (who may edit, the role-map rules, and the same rules on two other companies imported
from structure-example-corporate.json and structure-example-bands.json), tasks (intake, chain,
assignment, moves and leavers, Plane's own screens, another system) and tickets (routing to a queue,
the inbox, duplicates, saved filters, search, bulk reassign, escalation, recurring, archive).

What a run leaves behind even without --keep:
  - two more workspaces, /scenario-corporate and /scenario-bands, created on the first run the way
    God mode creates one (through Plane's ORM, seed.create_workspace_as_instance_admin: the web app
    cannot create a workspace), with the example structures imported (people the checks add there
    get an end date at once);
  - in the mock workspace: rows in the role map's history and the audit log (one person is moved to
    another department and back and gets an end date that is cleared again, her own open tasks are
    handed back to her; a role and a person are added and retired), the invitations the chart
    checks leave in workspace_member_invites (invite first: nobody is added to the chart before
    they were invited, so the checks write one as Plane's members page would, without sending the
    email; they expire after 7 days), a new key on the intake
    template "New motor claim" (the previous key stops working), soft-deleted work items, a retired
    task type with its Plane label, and notifications in the mock people's inboxes;
  - the rules are run several times (POST /org/api/rules/run), which is what the scheduler does
    every five minutes anyway.
Settings are put back as they were.

Standard library only. Exit code 1 when a check fails.
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import seed  # noqa: E402  (the HTTP session, the people and the workspace of the mock company)

SLUG = seed.WORKSPACE["slug"]
STAMP = time.strftime("%H%M%S")


class Report:
    def __init__(self):
        self.passed, self.failed = 0, []

    def group(self, title):
        print(f"\n{title}", flush=True)

    def check(self, what, ok, detail=""):
        if ok:
            self.passed += 1
            print(f"  ok    {what}", flush=True)
        else:
            self.failed.append(what)
            print(f"  FAIL  {what}" + (f"  ->  {detail}" if detail != "" else ""), flush=True)
        return ok

    def note(self, text):
        print(f"  note  {text}", flush=True)


R = Report()
_sessions = {}


def session(key):
    """A signed-in session of one mock person (signed in once per run; Plane allows 10 sign-ins a minute)."""
    if key not in _sessions:
        person = next(p for p in seed.PEOPLE if p["key"] == key)
        password = json.load(open(seed.CREDENTIALS_FILE))["password"]
        s = seed.Session(key)
        ok, err = seed.auth_form_paced(s, "/auth/sign-in/", person["email"], password)
        if not ok:
            raise RuntimeError(f"could not sign in as {key}: {err} (run the seed first)")
        _sessions[key] = s
    return _sessions[key]


def call(who, method, path, body=None, headers=None, raw=False):
    """(status, JSON) of one request as `who` (a person key, or None for no session). Paths that
    start with /org/api get the workspace added."""
    if path.startswith("/org/api") and "workspace=" not in path and not raw:
        path += ("&" if "?" in path else "?") + "workspace=" + SLUG
    data = json.dumps(body).encode() if body is not None else None
    hdrs = {"Content-Type": "application/json", "Accept": "application/json", **(headers or {})}
    if who is None:
        req = urllib.request.Request(seed.BASE + path, data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                status, text = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            status, text = exc.code, exc.read()
    else:
        status, _, text = session(who)._open(method, path, data=data, headers=hdrs)
    try:
        return status, (json.loads(text) if text else None)
    except ValueError:
        return status, text.decode("utf-8", "replace")[:300]


def ok(who, method, path, body=None):
    status, data = call(who, method, path, body)
    if status not in (200, 201):
        raise RuntimeError(f"[{who}] {method} {path} -> {status}: {data}")
    return data


def wait_for(fn, seconds=90, every=3):
    """Poll until fn() returns something truthy (the scheduler and Plane's worker act a few seconds later)."""
    end = time.time() + seconds
    while True:
        value = fn()
        if value or time.time() > end:
            return value
        time.sleep(every)


def working_days_after(start, days):
    day, left = start, days
    while day.weekday() >= 5:
        day += timedelta(days=1)
    while left:
        day += timedelta(days=1)
        if day.weekday() < 5:
            left -= 1
    return day


# --------------------------------------------------------------------------- tasks

def tasks_scenarios(args):
    made = []                                  # work item ids to delete at the end

    def task(who, task_id):
        return ok(who, "GET", f"/org/api/tasks/{task_id}")

    meta = ok("maya", "GET", "/org/api/tasks/meta")
    if not meta["ready"] or not meta["system_user"]:
        raise RuntimeError("tasks are not set up in the mock workspace: run the seed first")
    today = date.fromisoformat(meta["today"])
    dept = {d["name"]: d["id"] for d in meta["departments"]}
    lead_of = {d["name"]: d["lead_user_id"] for d in meta["departments"]}
    person = {p["name"]: p for p in meta["people"]}
    uid = {name: p["user_id"] for name, p in person.items()}
    types = {t["name"]: t for t in meta["types"]}
    template = next(t for t in meta["templates"] if t["name"] == "New motor claim")
    project_id = meta["project"]["id"]
    limit_before = meta["open_limit"]
    structure = ok("maya", "GET", "/org/api/structure")
    role_id = {r["name"]: r["id"] for r in structure["roles"]}
    grace = next(p for p in structure["people"] if p["full_name"] == "Grace Kim")

    def expected_owner(type_name):
        lead = lead_of[types[type_name]["default_department_id"] and next(n for n, i in dept.items() if i == types[type_name]["default_department_id"])]
        who = next((p for p in meta["people"] if p["user_id"] == lead), None)
        return who["user_id"] if who else None

    try:
        # ---- intake ---------------------------------------------------------------------------
        R.group("Tasks 1. A new claim comes in through the intake form")
        ref = f"SCN-{STAMP}"
        status, data = call("grace", "POST", f"/org/api/intake-templates/{template['id']}/submit", {"values": {"reference": ref}})
        R.check("a missing required field is refused", status == 400, (status, data))
        made_claim = ok("grace", "POST", f"/org/api/intake-templates/{template['id']}/submit",
                        {"values": {"reference": ref, "customer": "Scenario Driver", "vehicle": "Test car"}})
        parent, first = made_claim["parent"], made_claim["tasks"][0]
        made += [parent["id"], first["id"]]
        R.check("the claim record is created as a parent record", parent["is_parent"] and parent["name"] == f"Claim {ref}: Scenario Driver", parent["name"])
        R.check("its first task has the type the template starts with", first["type_name"] == "Register claim", first["type_name"])
        owner = expected_owner("Register claim")
        R.check("the first task goes to the lead of the type's default team (or its queue when the lead has no login)",
                first["owner_user_id"] == owner and first["status"] == ("todo" if owner else "backlog"), (first["owner_name"], first["status"]))
        R.check("the team is the type's default team", first["department_name"] == "Claim handling", first["department_name"])
        want = working_days_after(today, types["Register claim"]["turnaround_days"]).isoformat()
        R.check("the deadline is the turnaround in working days", first["deadline"] == want, (first["deadline"], want))
        worker = "carol" if first["owner_user_id"] == uid["Carol Singh"] else "maya"

        # ---- working a task ---------------------------------------------------------------------
        R.group("Tasks 2. Working a task")
        t = ok(worker, "PATCH", f"/org/api/tasks/{first['id']}", {"status": "in_progress"})["task"]
        R.check("In progress sets the start date to today", t["start_date"] == today.isoformat(), t["start_date"])
        later = (date.fromisoformat(t["deadline"]) + timedelta(days=7)).isoformat()
        status, data = call(worker, "PATCH", f"/org/api/tasks/{first['id']}", {"deadline": later})
        R.check("changing the deadline without a reason is refused", status == 400 and (data or {}).get("needs_reason"), (status, data))
        t = ok(worker, "PATCH", f"/org/api/tasks/{first['id']}", {"deadline": later, "deadline_reason": "Customer abroad"})["task"]
        detail = task(worker, first["id"])
        R.check("with a reason the deadline changes and the reason is kept as a comment",
                t["deadline"] == later and any("Customer abroad" in c["html"] for c in detail["comments"]), t["deadline"])
        status, data = call(worker, "PATCH", f"/org/api/tasks/{first['id']}", {"start_date": (date.fromisoformat(later) + timedelta(days=1)).isoformat()})
        R.check("a start date after the deadline is refused", status == 400, (status, data))
        t = ok(worker, "PATCH", f"/org/api/tasks/{first['id']}", {"status": "done"})["task"]
        R.check("Done sets the end date", t["status"] == "done" and t["end_date"], t["end_date"])

        # ---- the chain --------------------------------------------------------------------------
        R.group("Tasks 3. Done creates the next task in the chain")
        nxt = wait_for(lambda: task("maya", first["id"])["next"])
        if R.check("the next task appears by itself", bool(nxt), "nothing after 90 s: is the scheduler running, and Plane's worker?"):
            made.append(nxt["id"])
            owner = expected_owner("First survey")
            R.check("it has the next type, in that type's default team", (nxt["type_name"], nxt["department_name"]) == ("First survey", "Surveying"),
                    (nxt["type_name"], nxt["department_name"]))
            R.check("it goes to that team's lead (or its queue when the lead has no login)",
                    nxt["owner_user_id"] == owner and nxt["status"] == ("todo" if owner else "backlog"), (nxt["owner_name"], nxt["status"]))
            want = working_days_after(today, types["First survey"]["turnaround_days"]).isoformat()
            R.check("its deadline is its own turnaround in working days", nxt["deadline"] == want, (nxt["deadline"], want))
            detail = task("maya", nxt["id"])
            R.check("the two tasks are linked as previous and next", (detail["previous"] or {}).get("id") == first["id"])
            R.check("it was created by the system user", nxt["created_by_name"] == "System" and nxt["origin"] == "chain", (nxt["created_by_name"], nxt["origin"]))
            R.check("the claim record moved to In progress",
                    wait_for(lambda: task("maya", parent["id"])["task"]["status"] == "in_progress", 30), task("maya", parent["id"])["task"]["status"])
            if args.quick:
                R.note("--quick: not walking the claim to the end of its chain")
            else:
                R.group("Tasks 4. The last task of the chain closes the claim record")
                current, steps = nxt, 1
                while current and steps < 10:
                    ok("maya", "PATCH", f"/org/api/tasks/{current['id']}", {"status": "in_progress"})
                    ok("maya", "PATCH", f"/org/api/tasks/{current['id']}", {"status": "done"})
                    if not types[current["type_name"]]["next_type_id"]:
                        break
                    following = wait_for(lambda c=current: task("maya", c["id"])["next"])
                    if not R.check(f"after \"{current['type_name']}\" comes the next task", bool(following)):
                        break
                    made.append(following["id"])
                    current, steps = following, steps + 1
                chain = task("maya", parent["id"])["chain"]
                R.check("the record lists its tasks in chain order",
                        [c["type_name"] for c in chain] == ["Register claim", "First survey", "Authorise repair", "Settle payout", "Close claim with the customer"],
                        [c["type_name"] for c in chain])
                R.check("the claim record is Done when its chain has ended",
                        wait_for(lambda: task("maya", parent["id"])["task"]["status"] == "done", 60), task("maya", parent["id"])["task"]["status"])

        # ---- assignment -------------------------------------------------------------------------
        R.group("Tasks 5. Assigning, the team queue and taking a task")
        status, data = call("grace", "POST", "/org/api/tasks", {"name": f"[scenario] {STAMP} officer assigns", "owner_user_id": uid["Carol Singh"]})
        routed = status in (200, 201) and data.get("routed") and data["task"]
        if routed:
            made.append(routed["id"])
        R.check("a role without the right to assign cannot give a task to someone else: it waits in that person's team queue",
                bool(routed) and routed["owner_user_id"] is None and routed["status"] == "backlog", (status, data))
        q = ok("grace", "POST", "/org/api/tasks", {"name": f"[scenario] {STAMP} call the customer back"})["task"]
        made.append(q["id"])
        R.check("a task without an owner waits in Backlog in the creator's team queue",
                (q["status"], q["owner_user_id"], q["department_name"]) == ("backlog", None, "Claim handling"), (q["status"], q["department_name"]))
        team = ok("carol", "GET", "/org/api/tasks?view=team&status=open")
        R.check("the team lead sees it in the team queue, with the team's members",
                any(x["id"] == q["id"] for x in team["tasks"]) and team["can_run_queue"] and any(m["full_name"] == "Grace Kim" for m in team["members"]))
        member = next(m for m in team["members"] if m["full_name"] == "Grace Kim")
        R.check("each member comes with their open tasks", "open_tasks" in member, sorted(member))
        t = ok("grace", "POST", f"/org/api/tasks/{q['id']}/take")["task"]
        R.check("a member of the team takes it: they own it and it is To do", (t["status"], t["owner_user_id"]) == ("todo", uid["Grace Kim"]), t["status"])
        status, data = call("carol", "POST", f"/org/api/tasks/{q['id']}/take")
        R.check("it cannot be taken twice", status == 409, (status, data))

        # ---- overload ---------------------------------------------------------------------------
        R.group("Tasks 6. The open-task limit")
        grace_open = next(m["open_tasks"] for m in ok("carol", "GET", "/org/api/tasks?view=team&status=open")["members"] if m["full_name"] == "Grace Kim")
        ok("maya", "PATCH", "/org/api/settings", {"open_task_limit": max(1, grace_open)})
        body = {"name": f"[scenario] {STAMP} one too many", "owner_user_id": uid["Grace Kim"]}
        status, data = call("carol", "POST", "/org/api/tasks", body)
        R.check("assigning to someone at the limit asks for a confirmation", status == 409 and (data or {}).get("needs_confirm"), (status, data))
        extra = ok("carol", "POST", "/org/api/tasks", {**body, "confirm": True})["task"]
        made.append(extra["id"])
        R.check("with the confirmation the task is assigned", extra["owner_user_id"] == uid["Grace Kim"])
        q2 = ok("grace", "POST", "/org/api/tasks", {"name": f"[scenario] {STAMP} another for the queue"})["task"]
        made.append(q2["id"])
        status, data = call("grace", "POST", f"/org/api/tasks/{q2['id']}/take")
        R.check("someone at the limit cannot take more from the queue", status == 409 and (data or {}).get("over_limit"), (status, data))
        ok("maya", "PATCH", "/org/api/settings", {"open_task_limit": limit_before})

        # ---- reassign ---------------------------------------------------------------------------
        R.group("Tasks 7. Reassigning: the team follows an owner from another department")
        t = ok("maya", "PATCH", f"/org/api/tasks/{extra['id']}",
               {"owner_user_id": uid["Henry Walsh"], "handover_note": "Customer prefers mornings", "confirm": True})["task"]
        detail = task("maya", extra["id"])
        R.check("the task's team becomes the new owner's department", t["department_name"] == "Surveying", t["department_name"])
        R.check("the handover note is kept as a comment", any("Customer prefers mornings" in c["html"] for c in detail["comments"]))
        owners = wait_for(lambda: [h for h in task("maya", extra["id"])["history"] if h["field"] == "assignees"], 45)
        R.check("the owner history shows who had it and when", len(owners or []) >= 2, owners)
        t = ok("maya", "PATCH", f"/org/api/tasks/{extra['id']}", {"owner_user_id": None})["task"]
        R.check("put back in the queue it has no owner, is Backlog and keeps its team",
                (t["owner_user_id"], t["status"], t["department_name"]) == (None, "backlog", "Surveying"), (t["status"], t["department_name"]))

        # ---- a person moves ---------------------------------------------------------------------
        R.group("Tasks 8. A person moves to another department")
        try:
            ok("maya", "PATCH", f"/org/api/people/{grace['id']}", {"role_id": role_id["Motor Surveyor"]})
            t = task("carol", q["id"])["task"]
            R.check("their open task stays with the old team, marked as moved",
                    t["moved"] and t["department_name"] == "Claim handling" and t["moved_to_department_id"] == dept["Surveying"],
                    (t["moved"], t["department_name"]))
            team = ok("carol", "GET", "/org/api/tasks?view=team&status=open")
            R.check("the old lead still sees it in the team queue", any(x["id"] == q["id"] and x["moved"] for x in team["tasks"]))
            status, data = call("grace", "POST", f"/org/api/tasks/{q['id']}/release")
            R.check("only whoever runs the old team's queue can release it", status == 403, (status, data))
            t = ok("carol", "POST", f"/org/api/tasks/{q['id']}/release")["task"]
            R.check("released, it follows its owner to the new team", (t["moved"], t["department_name"]) == (False, "Surveying"), (t["moved"], t["department_name"]))
        finally:
            ok("maya", "PATCH", f"/org/api/people/{grace['id']}", {"role_id": role_id["Claim Handler"]})

        # ---- a person leaves --------------------------------------------------------------------
        R.group("Tasks 9. A person leaves: their open tasks go back to the queue")
        hers = [t for t in ok("maya", "GET", f"/org/api/tasks?view=all&status=open&owner={uid['Grace Kim']}")["tasks"] if t["id"] not in made]
        try:
            ok("maya", "PATCH", f"/org/api/people/{grace['id']}", {"end_date": today.isoformat()})
            back = wait_for(lambda: task("maya", q["id"])["task"]["owner_user_id"] is None, 60)
            detail = task("maya", q["id"])
            R.check("the task has no owner any more and waits in Backlog", back and detail["task"]["status"] == "backlog", detail["task"]["status"])
            R.check("a comment by the system says why", any("has left" in c["html"] and c["actor_name"] == "System" for c in detail["comments"]),
                    [c["html"] for c in detail["comments"]][-1:])
        finally:
            ok("maya", "PATCH", f"/org/api/people/{grace['id']}", {"end_date": None})
            # the seeded tasks she had before go back to her, so a run leaves the mock company as it was
            wait_for(lambda: all(task("maya", t["id"])["task"]["owner_user_id"] is None for t in hers), 60)
            for t in hers:
                ok("maya", "PATCH", f"/org/api/tasks/{t['id']}", {"owner_user_id": uid["Grace Kim"], "status": t["status"], "confirm": True})
            if hers:
                R.note(f"gave Grace Kim her {len(hers)} earlier task(s) back")

        # ---- made in Plane's own screens --------------------------------------------------------
        R.group("Tasks 10. A work item made in Plane's own screens")
        base = f"/api/workspaces/{SLUG}/projects/{project_id}"
        status, issue = call("maya", "POST", f"{base}/issues/", {"name": f"[scenario] {STAMP} made in Plane",
                                                                 "assignee_ids": [uid["Carol Singh"], uid["Henry Walsh"]]})
        if R.check("Plane accepts it with two assignees", status in (200, 201), (status, issue)):
            made.append(issue["id"])
            def adopted():
                s, d = call("maya", "GET", f"/org/api/tasks/{issue['id']}")
                return d if s == 200 and d["task"]["origin"] == "plane" and d["task"]["department_id"] and d["task"]["extra_owner_count"] == 0 else None
            d = wait_for(adopted, 90)
            R.check("org-api adopts it and keeps one owner", bool(d), call("maya", "GET", f"/org/api/tasks/{issue['id']}")[1])
            if d:
                owner = next(n for n, i in uid.items() if i == d["task"]["owner_user_id"])
                R.check("its team is its owner's department", d["task"]["department_id"] == person[owner]["department_id"], (owner, d["task"]["department_name"]))
            states = seed.as_list(ok("maya", "GET", f"{base}/states/"))
            started = next(s for s in states if s["group"] == "started" and s["name"].lower() != "blocked")
            call("maya", "PATCH", f"{base}/issues/{issue['id']}/", {"state_id": started["id"]})
            R.check("moved to In progress in Plane, it gets its start date",
                    wait_for(lambda: task("maya", issue["id"])["task"]["start_date"] == today.isoformat(), 60), task("maya", issue["id"])["task"]["start_date"])

        # ---- another system ---------------------------------------------------------------------
        R.group("Tasks 11. Another system sends an intake")
        key = ok("maya", "POST", f"/org/api/intake-templates/{template['id']}/key")
        R.note("the intake template has a new key now; the previous one stopped working")
        body = {"reference": f"EXT-{STAMP}", "values": {"reference": f"EXT-{STAMP}", "customer": "Portal User"}}
        status, data = call(None, "POST", key["url"], body, headers={"X-Intake-Key": "wrong"}, raw=True)
        R.check("a wrong key is refused", status == 403, (status, data))
        status, data = call(None, "POST", key["url"], body, headers={"X-Intake-Key": key["key"]}, raw=True)
        if R.check("with the key the record and its first task are created, without a sign-in", status == 201 and data.get("record", "").startswith("TSK-"), (status, data)):
            made += [data["id"], *data["tasks"]]
            first_ext = task("maya", data["tasks"][0])["task"]
            R.check("they are created by the system user", first_ext["created_by_name"] == "System", first_ext["created_by_name"])
            status, again = call(None, "POST", key["url"], body, headers={"X-Intake-Key": key["key"]}, raw=True)
            R.check("the same reference twice is refused, so a retry makes no second record", status == 409 and (again or {}).get("duplicate"), (status, again))
    finally:
        try:
            ok("maya", "PATCH", "/org/api/settings", {"open_task_limit": limit_before})
        except RuntimeError as exc:
            R.note(f"could not put the open-task limit back to {limit_before}: {exc}")
        if args.keep:
            R.note(f"--keep: {len(made)} work items left in the Tasks project")
        else:
            gone = 0
            for issue_id in dict.fromkeys(made):
                status, _ = call("maya", "DELETE", f"/api/workspaces/{SLUG}/projects/{project_id}/issues/{issue_id}/")
                gone += status in (200, 204)
            R.note(f"deleted {gone} of {len(dict.fromkeys(made))} work items the scenarios created")


def psql(sql):
    """One statement in Plane's database (used to back-date a scenario's own work item, which Plane's
    API cannot do, and to leave an invitation without sending its email)."""
    return seed.compose_exec("plane-db", {}, sql, "sh", "-c",
                             'PGPASSWORD="$POSTGRES_PASSWORD" psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At')


def invite(slug, email):
    """An open invitation to the workspace, as Plane's members page leaves it (the chart adds nobody
    who was not invited). Written straight to the table: Plane's endpoint would email the address."""
    psql(f"INSERT INTO workspace_member_invites (id, email, accepted, token, role, workspace_id, created_at, updated_at) "
         f"SELECT gen_random_uuid(), '{email}', false, md5(random()::text), 15, id, now(), now() FROM workspaces WHERE slug = '{slug}'")
    return email


# --------------------------------------------------------------------------- tickets from anyone to anyone

def tickets_scenarios(args):
    made, made_types, made_filters = [], [], []
    meta = ok("maya", "GET", "/org/api/tasks/meta")
    if not meta["ready"] or not meta["system_user"]:
        raise RuntimeError("tasks are not set up in the mock workspace: run the seed first")
    today = date.fromisoformat(meta["today"])
    dept = {d["name"]: d["id"] for d in meta["departments"]}
    lead_of = {d["name"]: d["lead_user_id"] for d in meta["departments"]}
    uid = {p["name"]: p["user_id"] for p in meta["people"]}
    key_of = {uid[f"{p['first']} {p['last']}"]: p["key"] for p in seed.PEOPLE if f"{p['first']} {p['last']}" in uid}
    project_id = meta["project"]["id"]
    before = {s["key"]: s["value"] for s in ok("maya", "GET", "/org/api/settings")["settings"]}

    def task(who, task_id):
        return ok(who, "GET", f"/org/api/tasks/{task_id}")

    def inbox(who, kind, issue_id):
        rows = ok(who, "GET", "/org/api/notifications?limit=200")["notifications"]
        return [n for n in rows if n["kind"] == kind and n["issue_id"] == issue_id]

    def new(who, name, **fields):
        t = ok(who, "POST", "/org/api/tasks", {"name": f"[scenario] {STAMP} {name}", **fields})
        made.append(t["task"]["id"])
        return t

    def days_back(n):
        day = today
        while n:
            day -= timedelta(days=1)
            if day.weekday() < 5:
                n -= 1
        return day

    try:
        # ---- routing ---------------------------------------------------------------------------
        R.group("Tickets 1. A ticket for another department drops on that department's queue")
        surveyor = next(p for p in meta["people"] if p["department_id"] == dept["Surveying"])
        made_t = new("grace", "please survey the blue hatchback", owner_user_id=surveyor["user_id"])
        t, routed = made_t["task"], made_t["routed"]
        R.check("the person may not assign directly, so the ticket has no owner and waits in Surveying's queue",
                bool(routed) and (t["owner_user_id"], t["status"], t["department_name"]) == (None, "backlog", "Surveying"), (routed, t["status"], t["department_name"]))
        R.check("the answer says where it went", bool(routed) and "Surveying" in routed["message"], routed)
        waiting = ok("grace", "GET", "/org/api/tasks?view=waiting")["tasks"]
        R.check("the creator follows it under the tickets that wait on others", any(x["id"] == t["id"] for x in waiting))
        R.check("the creator can open it although it belongs to another department", call("grace", "GET", f"/org/api/tasks/{t['id']}")[0] == 200)
        lead_key = key_of.get(lead_of["Surveying"])
        if lead_key:
            R.check("the lead of that department is told about the new ticket in the queue", bool(inbox(lead_key, "queue", t["id"])))
            took = ok(lead_key, "PATCH", f"/org/api/tasks/{t['id']}", {"owner_user_id": surveyor["user_id"], "confirm": True})["task"]
            R.check("the lead of that department assigns it to a member", took["owner_user_id"] == surveyor["user_id"], took["owner_name"])
        else:
            R.note("Surveying has no lead with a login today: the queue notification was not checked")

        # ---- notifications -----------------------------------------------------------------------
        R.group("Tickets 2. The inbox: assigned, reassigned, mentioned, my ticket done")
        a = new("carol", "ring the workshop", owner_user_id=uid["Grace Kim"], confirm=True)["task"]
        R.check("the new owner is told the ticket is assigned to them", bool(wait_for(lambda: inbox("grace", "assigned", a["id"]), 75)))
        ok("carol", "PATCH", f"/org/api/tasks/{a['id']}", {"owner_user_id": uid["Carol Singh"], "handover_note": "I will take this one myself"})
        ok("carol", "PATCH", f"/org/api/tasks/{a['id']}", {"owner_user_id": uid["Grace Kim"], "handover_note": "Back to you", "confirm": True})
        R.check("the previous owner is told when a ticket leaves them", bool(wait_for(lambda: inbox("grace", "reassigned", a["id"]), 75)))
        done = ok("grace", "POST", f"/org/api/tasks/{a['id']}/comments", {"text": "@Carol Singh the workshop is closed today", "mentions": [uid["Carol Singh"]]})
        detail = task("grace", a["id"])
        R.check("a mention is shown by name in the comment", done["mentioned"] == 1 and any("@Carol Singh" in c["html"] for c in detail["comments"]),
                [c["html"] for c in detail["comments"]][-1:])
        R.check("the mentioned person is told", bool(wait_for(lambda: inbox("carol", "mentioned", a["id"]), 75)))
        ok("grace", "PATCH", f"/org/api/tasks/{a['id']}", {"status": "done"})
        R.check("the creator is told when their ticket is done", bool(wait_for(lambda: inbox("carol", "done", a["id"]), 75)))
        unread = ok("carol", "GET", "/org/api/notifications?unread=1")
        marked = ok("carol", "POST", "/org/api/notifications/read", {"ids": [n["id"] for n in unread["notifications"] if n["issue_id"] == a["id"]]})
        R.check("notifications can be marked as read", marked["marked"] >= 1 and marked["unread"] == unread["unread"] - marked["marked"], marked)
        prefs = ok("grace", "GET", "/org/api/notifications/prefs")
        changed = ok("grace", "PATCH", "/org/api/notifications/prefs", {"channel": "both", "muted": ["due_tomorrow"]})
        R.check("each person picks in-app, email or both, and can switch a kind off",
                changed["channel"] == "both" and changed["muted"] == ["due_tomorrow"] and changed["email_note"], changed["channel"])
        ok("grace", "PATCH", "/org/api/notifications/prefs", {"channel": prefs["channel"], "muted": prefs["muted"]})

        # ---- duplicates --------------------------------------------------------------------------
        R.group("Tickets 3. Linking duplicate tickets")
        d1 = new("carol", "customer cannot open the portal")["task"]
        d2 = new("carol", "portal login broken for a customer")["task"]
        linked = ok("carol", "POST", f"/org/api/tasks/{d2['id']}/duplicates", {"key": d1["key"], "close": True})
        R.check("a ticket is linked to another by its number", linked["linked"] == d1["key"] and linked["closed"], linked)
        one, two = task("carol", d1["id"]), task("carol", d2["id"])
        R.check("both tickets show the link", [x["id"] for x in one["duplicates"]] == [d2["id"]] and [x["id"] for x in two["duplicates"]] == [d1["id"]])
        R.check("the duplicate was closed as Cancelled, with a comment naming the other ticket",
                two["task"]["status"] == "cancelled" and any(d1["key"] in c["html"] for c in two["comments"]), two["task"]["status"])
        status, data = call("carol", "POST", f"/org/api/tasks/{d1['id']}/duplicates", {"task_id": d1["id"]})
        R.check("a ticket cannot be its own duplicate", status == 400, (status, data))
        ok("carol", "DELETE", f"/org/api/tasks/{d1['id']}/duplicates/{d2['id']}")
        R.check("the link can be removed again", task("carol", d1["id"])["duplicates"] == [])

        # ---- saved filters and search --------------------------------------------------------------
        R.group("Tickets 4. Saved filters and one search box")
        f = ok("carol", "POST", "/org/api/filters", {"name": f"Scenario {STAMP} overdue", "pinned": True,
                                                      "filter": {"view": "team", "overdue": "1", "layout": "board"}})["filter"]
        made_filters.append(("carol", f["id"]))
        R.check("a filter is saved with its settings and pinned", f["pinned"] and f["filter"] == {"view": "team", "overdue": "1", "layout": "board"}, f)
        status, data = call("carol", "POST", "/org/api/filters", {"name": f"scenario {STAMP} OVERDUE", "filter": {}})
        R.check("two filters of one person cannot share a name", status == 409, (status, data))
        R.check("a saved filter belongs to its owner only", all(x["id"] != f["id"] for x in ok("grace", "GET", "/org/api/filters")["filters"]))
        f2 = ok("carol", "PATCH", f"/org/api/filters/{f['id']}", {"pinned": False})["filter"]
        R.check("a filter can be unpinned", f2["pinned"] is False)
        found = ok("carol", "GET", "/org/api/search?q=" + urllib.parse.quote("cannot open the portal"))
        R.check("search finds a ticket by words of its name", any(x["id"] == d1["id"] for x in found["tasks"]), [x["key"] for x in found["tasks"]])
        found = ok("carol", "GET", "/org/api/search?q=" + d1["key"])
        R.check("search finds a ticket by its number", found["tasks"] and found["tasks"][0]["id"] == d1["id"], [x["key"] for x in found["tasks"]])
        found = ok("grace", "GET", "/org/api/search?q=survey")
        R.check("the same box finds people, roles and departments",
                any(r["name"] == "Motor Surveyor" for r in found["roles"]) and any(d["name"] == "Surveying" for d in found["departments"])
                and any(p["role_name"] in ("Motor Surveyor", "Chief Surveyor") for p in found["people"]), found)
        hidden = new("maya", "finance only reconciliation", department_id=dept["Finance & payouts"])["task"]
        found = ok("grace", "GET", "/org/api/search?q=" + urllib.parse.quote("finance only reconciliation"))
        R.check("search does not show tickets outside what the role may see", all(x["id"] != hidden["id"] for x in found["tasks"]))

        # ---- bulk reassign -----------------------------------------------------------------------
        R.group("Tickets 5. Bulk reassign the open tickets of one person")
        b1 = new("carol", "bulk one", owner_user_id=uid["Grace Kim"], confirm=True)["task"]
        b2 = new("carol", "bulk two", owner_user_id=uid["Grace Kim"], confirm=True)["task"]
        mine = [b1["id"], b2["id"]]
        dry = ok("carol", "POST", "/org/api/tasks/bulk-reassign", {"from_user_id": uid["Grace Kim"], "to_user_id": None, "dry_run": True})
        R.check("a dry run lists what would move and changes nothing",
                dry["moved"] == 0 and {b1["id"], b2["id"]} <= {x["id"] for x in dry["tasks"]} and task("carol", b1["id"])["task"]["owner_user_id"] == uid["Grace Kim"],
                dry["moved"])
        status, data = call("grace", "POST", "/org/api/tasks/bulk-reassign", {"from_user_id": uid["Carol Singh"], "to_user_id": None, "dry_run": True})
        R.check("someone who does not run a queue moves nothing", status == 200 and data["tasks"] == [], (status, data))
        moved = ok("carol", "POST", "/org/api/tasks/bulk-reassign",
                   {"from_user_id": uid["Grace Kim"], "to_user_id": uid["Carol Singh"], "task_ids": mine, "handover_note": "Grace is away for a month", "confirm": True})
        after = [task("carol", i) for i in mine]
        R.check("the chosen tickets go to the new owner", moved["moved"] == 2 and all(x["task"]["owner_user_id"] == uid["Carol Singh"] for x in after), moved["moved"])
        R.check("each carries the handover note", all(any("Grace is away for a month" in c["html"] for c in x["comments"]) for x in after))
        back = ok("carol", "POST", "/org/api/tasks/bulk-reassign", {"from_user_id": uid["Carol Singh"], "to_user_id": None, "task_ids": mine})
        after = [task("carol", i)["task"] for i in mine]
        R.check("or back to the team queue: no owner, Backlog", back["moved"] == 2 and all((x["owner_user_id"], x["status"]) == (None, "backlog") for x in after),
                [(x["owner_name"], x["status"]) for x in after])
        audit_rows = ok("maya", "GET", "/org/api/audit?area=tickets&limit=20")["entries"]
        R.check("the bulk reassign is in the audit log", any(e["action"] == "bulk_reassigned" for e in audit_rows))

        # ---- escalation --------------------------------------------------------------------------
        R.group("Tickets 6. Overdue goes to the lead, still overdue goes to the role above")
        ok("maya", "PATCH", "/org/api/settings", {"escalation_days": 2})
        e = new("carol", "overdue callback", owner_user_id=uid["Grace Kim"], deadline=days_back(5).isoformat(), confirm=True)["task"]
        ran = ok("maya", "POST", "/org/api/rules/run")["ran"]
        d = task("maya", e["id"])
        R.check("the first run escalates to the team lead", d["task"]["escalation_level"] == 1 and any("Escalation 1" in c["html"] and "team lead" in c["html"] for c in d["comments"]),
                (ran, d["task"]["escalation_level"]))
        R.check("the lead is told", bool(inbox("carol", "escalated", e["id"])))
        R.check("the owner is told the ticket is overdue", bool(inbox("grace", "overdue", e["id"])))
        ok("maya", "POST", "/org/api/rules/run")
        d = task("maya", e["id"])
        above = key_of.get(lead_of["Claims"])
        R.check("still overdue, the next run escalates to the role above", d["task"]["escalation_level"] == 2 and any("Escalation 2" in c["html"] and "role above" in c["html"] for c in d["comments"]),
                d["task"]["escalation_level"])
        if above:
            R.check("the holder of the role above is told", bool(inbox(above, "escalated", e["id"])))
        ok("maya", "POST", "/org/api/rules/run")
        R.check("it does not escalate a third time", task("maya", e["id"])["task"]["escalation_level"] == 2)
        steps = [x for x in ok("maya", "GET", f"/org/api/audit?area=tickets&entity={e['id']}")["entries"] if x["action"] == "escalated"]
        R.check("each step is recorded in the audit log", len(steps) == 2, len(steps))
        ok("carol", "PATCH", f"/org/api/tasks/{e['id']}", {"deadline": (today + timedelta(days=7)).isoformat(), "deadline_reason": "Agreed a new date with the customer"})
        ok("maya", "POST", "/org/api/rules/run")
        R.check("with a new deadline the escalation is cleared", task("maya", e["id"])["task"]["escalation_level"] == 0)
        soon = new("carol", "due tomorrow", owner_user_id=uid["Grace Kim"], deadline=(today + timedelta(days=1)).isoformat(), confirm=True)["task"]
        ok("maya", "POST", "/org/api/rules/run")
        R.check("a ticket due tomorrow is announced to its owner, once", len(inbox("grace", "due_tomorrow", soon["id"])) == 1)

        # ---- recurring ---------------------------------------------------------------------------
        R.group("Tickets 7. A weekly type is created on a schedule")
        rt = ok("maya", "POST", "/org/api/task-types", {"name": f"Scenario {STAMP} weekly check", "default_department_id": dept["Claim handling"],
                                                         "default_priority": "low", "turnaround_days": 2, "recurrence": "weekly"})["type"]
        made_types.append(rt["id"])
        ok("maya", "POST", "/org/api/rules/run")
        mine_r = [x for x in ok("maya", "GET", f"/org/api/tasks?view=all&type={rt['id']}")["tasks"]]
        made += [x["id"] for x in mine_r]
        week = today.isocalendar()[1]
        R.check("the rules create this week's ticket of the type", len(mine_r) == 1 and mine_r[0]["origin"] == "recurring" and f"week {week}" in mine_r[0]["name"],
                [(x["name"], x["origin"]) for x in mine_r])
        if mine_r:
            R.check("it has the type's team, priority and turnaround",
                    (mine_r[0]["department_name"], mine_r[0]["priority"], mine_r[0]["deadline"]) == ("Claim handling", "low", working_days_after(today, 2).isoformat()),
                    (mine_r[0]["department_name"], mine_r[0]["priority"], mine_r[0]["deadline"]))
        ok("maya", "POST", "/org/api/rules/run")
        R.check("a second run in the same week creates no second ticket", len(ok("maya", "GET", f"/org/api/tasks?view=all&type={rt['id']}")["tasks"]) == 1)

        # ---- archive -----------------------------------------------------------------------------
        R.group("Tickets 8. Done tickets are archived after a set number of days")
        ok("maya", "PATCH", "/org/api/settings", {"archive_days": 30})
        z = new("carol", "finished long ago", owner_user_id=uid["Carol Singh"], confirm=True)["task"]
        ok("carol", "PATCH", f"/org/api/tasks/{z['id']}", {"status": "done"})
        ok("maya", "POST", "/org/api/rules/run")
        R.check("a ticket closed today stays in the lists", task("carol", z["id"])["task"]["archived"] is False)
        psql(f"UPDATE issues SET completed_at = now() - interval '40 days', updated_at = now() - interval '40 days' "
             f"WHERE id = '{z['id']}' AND project_id = '{project_id}';")
        ok("maya", "POST", "/org/api/rules/run")
        d = task("carol", z["id"])
        R.check("closed 40 days ago, it is archived", d["task"]["archived"] is True, d["task"]["archived_at"])
        R.check("it has left the normal lists", all(x["id"] != z["id"] for x in ok("carol", "GET", "/org/api/tasks?view=created")["tasks"]))
        R.check("it is in the archived list", any(x["id"] == z["id"] for x in ok("carol", "GET", "/org/api/tasks?view=created&archived=1")["tasks"]))
        restored = ok("carol", "POST", f"/org/api/tasks/{z['id']}/restore")["task"]
        R.check("it can be restored", restored["archived"] is False and any(x["id"] == z["id"] for x in ok("carol", "GET", "/org/api/tasks?view=created")["tasks"]))
        ok("maya", "POST", "/org/api/rules/run")
        R.check("a restored ticket is not archived again by the next run", task("carol", z["id"])["task"]["archived"] is False)
    finally:
        for key in ("escalation_days", "archive_days"):
            try:
                ok("maya", "PATCH", "/org/api/settings", {key: before[key]})
            except RuntimeError as exc:
                R.note(f"could not put {key} back to {before[key]}: {exc}")
        for who, filter_id in made_filters:
            call(who, "DELETE", f"/org/api/filters/{filter_id}")
        for type_id in made_types:
            call("maya", "DELETE", f"/org/api/task-types/{type_id}")
        if args.keep:
            R.note(f"--keep: {len(made)} work items left in the Tasks project")
        else:
            gone = 0
            for issue_id in dict.fromkeys(made):
                status, _ = call("maya", "DELETE", f"/api/workspaces/{SLUG}/projects/{project_id}/issues/{issue_id}/")
                gone += status in (200, 204)
            R.note(f"deleted {gone} of {len(dict.fromkeys(made))} work items the scenarios created; their notifications stay in the inboxes")


# --------------------------------------------------------------------------- the org chart, on any company's structure

SCENARIO_COMPANIES = [
    ("scenario-corporate", "Scenario: corporate ladder", "structure-example-corporate.json"),
    ("scenario-bands", "Scenario: banded ladder", "structure-example-bands.json"),
]


def chart_scenarios(args):
    # ---- Northwind: who may edit, the rules of the role map, a person's way through the chart ----
    R.group("Chart 1. HR and admins edit the chart; everyone else may view it")
    st = ok("priya", "GET", "/org/api/structure")
    member = ok("grace", "GET", "/org/api/structure")
    R.check("HR (a role that may edit the chart) gets the edit rights", st["can_edit"] and not st["is_admin"], (st["can_edit"], st["is_admin"]))
    R.check("a member sees the chart but not the HR lists",
            not member["can_edit"] and len(member["roles"]) == len(st["roles"]) and "pending_changes" not in member
            and "members" not in member, sorted(member))
    level = {l["name"]: l for l in st["levels"]}
    dept = {d["name"]: d for d in st["departments"]}
    role = {r["name"]: r for r in st["roles"]}
    status, data = call("grace", "POST", "/org/api/roles", {"name": "Not allowed", "department_id": dept["Claim handling"]["id"],
                                                             "level_id": level["Officer"]["id"], "reports_to_role_id": role["Claims Team Lead"]["id"]})
    R.check("a member cannot change it", status == 403, (status, data))
    me = ok("grace", "GET", "/org/api/me")
    R.check("everyone sees their own profile, manager and team",
            me["person"]["role_name"] == "Claim Handler" and me["manager"]["full_name"] == "Carol Singh" and me["person"]["department_name"] == "Claim handling",
            (me["person"]["role_name"], (me["manager"] or {}).get("full_name")))

    R.group("Chart 2. Adding a role and a person takes one short form each")
    made_role = made_person = None
    try:
        name = f"Scenario Assessor {STAMP}"
        base = {"name": name, "department_id": dept["Claim handling"]["id"], "level_id": level["Officer"]["id"]}
        status, data = call("priya", "POST", "/org/api/roles", {**base, "reports_to_role_id": role["Claim Handler"]["id"]})
        R.check("a role cannot report to a role on its own level", status == 400, (status, data))
        made_role = ok("priya", "POST", "/org/api/roles", {**base, "reports_to_role_id": role["Claims Team Lead"]["id"]})["role"]
        fresh = next(r for r in ok("priya", "GET", "/org/api/structure")["roles"] if r["id"] == made_role["id"])
        R.check("the new role is in the department's tree at once, vacant", fresh["vacant"] and fresh["reports_to_role_id"] == role["Claims Team Lead"]["id"])
        status, data = call("priya", "PATCH", f"/org/api/roles/{role['Claims Team Lead']['id']}", {"reports_to_role_id": made_role["id"]})
        R.check("a role cannot report to one of the roles below it", status == 400, (status, data))
        email = f"scenario.person.{STAMP}@example.invalid"
        person = {"full_name": f"Scenario Person {STAMP}", "email": email, "role_id": made_role["id"]}
        status, data = call("priya", "POST", "/org/api/people?dry_run=1", person)
        R.check("invite first: nobody is added to the chart before they were invited to the workspace",
                status == 400 and f"Invite {email} to the workspace first" in str(data), (status, data))
        invite(SLUG, email)
        R.check("an open invitation is listed for the editors as waiting to be added",
                email in {i["email"] for i in ok("priya", "GET", "/org/api/structure").get("invited", [])})
        preview = ok("priya", "POST", "/org/api/people?dry_run=1", person)["preview"]
        R.check("the review step shows where the person lands and who their manager is, before anything is saved",
                preview["department"]["name"] == "Claim handling" and preview["manager"]["name"] == "Carol Singh"
                and all(p["full_name"] != person["full_name"] for p in ok("priya", "GET", "/org/api/structure")["people"]), preview)
        made_person = ok("priya", "POST", "/org/api/people", person)["person"]
        view = ok("priya", "GET", f"/org/api/people/{made_person['id']}")
        R.check("saved, the person reports to the holder of the reporting role", view["manager"]["full_name"] == "Carol Singh", view["manager"])
        R.check("once on the chart, the invitation is no longer listed as waiting",
                email not in {i["email"] for i in ok("priya", "GET", "/org/api/structure").get("invited", [])})
        status, data = call("priya", "DELETE", f"/org/api/roles/{made_role['id']}")
        R.check("a role cannot be retired while a person holds it", status == 400, (status, data))
        entries = ok("priya", "GET", f"/org/api/audit?area=chart&entity={made_person['id']}")["entries"]
        R.check("the change is in the audit trail with who made it", any(e["actor_name"] == "Priya Nair" for e in entries), entries[:1])
        status, data = call("priya", "PATCH", f"/org/api/roles/{made_role['id']}", {"can_assign": True, "assign_scope": "own"})
        perms = next(r for r in ok("priya", "GET", "/org/api/structure")["roles"] if r["id"] == made_role["id"])
        R.check("a permission can be set on one role, over what its level gives",
                status == 200 and perms["permissions"]["can_assign"] is True and perms["permission_sources"]["can_assign"] == "role", (status, data))
    finally:
        if made_person:
            ok("priya", "PATCH", f"/org/api/people/{made_person['id']}", {"end_date": date.today().isoformat()})
        if made_role:
            status, data = call("priya", "DELETE", f"/org/api/roles/{made_role['id']}")
            R.check("with an end date the person leaves the chart, and the vacant role can be retired", status == 200, (status, data))

    # ---- the same rules on two other companies, imported from a file ------------------------------
    mine = {w["slug"] for w in seed.as_list(ok("maya", "GET", "/api/users/me/workspaces/"))}
    status, data = call("maya", "POST", "/api/workspaces/", {"name": f"Scenario {STAMP}", "slug": f"scenario-web-{STAMP}", "organization_size": "2-10"})
    R.check("the web app cannot create a workspace, only God mode can (403 WORKSPACE_CREATION_IN_GOD_MODE_ONLY)",
            status == 403 and isinstance(data, dict) and data.get("error_code") == "WORKSPACE_CREATION_IN_GOD_MODE_ONLY", (status, data))
    for n, (slug, title, filename) in enumerate(SCENARIO_COMPANIES, start=3):
        R.group(f"Chart {n}. Another company's structure, imported from {filename}")
        doc = json.load(open(os.path.join(HERE, filename)))
        if slug not in mine:
            try:                                            # as God mode would: through Plane's ORM, owned by the instance admin
                status, data = 201, seed.create_workspace_as_instance_admin(title, slug, seed.ADMIN["email"])
            except RuntimeError as exc:
                status, data = 403, str(exc)
                if "limited to" in data:
                    R.note("an installation holds one workspace: set MAX_WORKSPACES=3 (or 0, no limit) in plane-app/plane.env "
                           "and recreate org-api to run this part")
            if not R.check(f"a second workspace exists for it (/{slug})", status in (200, 201), (status, data)):
                continue
            R.note(f"created the workspace /{slug} as God mode would; it stays for later runs")
        at = lambda path: path + ("&" if "?" in path else "?") + "workspace=" + slug
        first = ok("maya", "POST", at("/org/api/structure/import"), doc)
        again = ok("maya", "POST", at("/org/api/structure/import"), doc)
        R.check("importing the same file twice changes nothing the second time",
                not any(v for v in (again.get("created") or again.get("counts") or {}).values()), again)
        st = ok("maya", "GET", at("/org/api/structure"))
        levels = sorted(st["levels"], key=lambda l: l["rank"])
        R.check("the ladder is the company's own, top first", [l["name"] for l in levels] == [l["name"] if isinstance(l, dict) else l for l in doc["levels"]],
                [l["name"] for l in levels])
        R.check("a step of the ladder is called what the company calls it", st["terms"]["level"] == doc.get("level_term", "Level"), st["terms"])
        by_id = {r["id"]: r for r in st["roles"]}
        dept_name = {d["id"]: d["name"] for d in st["departments"]}
        level_name = {l["id"]: l["name"] for l in st["levels"]}
        got = {r["name"]: (dept_name[r["department_id"]], level_name[r["level_id"]],
                           by_id[r["reports_to_role_id"]]["name"] if r["reports_to_role_id"] else None) for r in st["roles"]}
        want = {r["name"]: (r["department"], r["level"], r.get("reports_to")) for r in doc["roles"]}
        R.check("every role has its department, its step and the role it reports to", all(got.get(k) == v for k, v in want.items()),
                {k: (got.get(k), v) for k, v in want.items() if got.get(k) != v})
        rank = {l["id"]: l["rank"] for l in st["levels"]}
        R.check("no role reports to a role on its own step or below",
                all(r["reports_to_role_id"] is None or rank[by_id[r["reports_to_role_id"]]["level_id"]] < rank[r["level_id"]] for r in st["roles"]))
        top = next(r for r in st["roles"] if r["reports_to_role_id"] is None)
        leaf = next(r for r in sorted(st["roles"], key=lambda r: -rank[r["level_id"]]) if not r["leads_others"])
        middle = next(r for r in st["roles"] if r["leads_others"] and r["reports_to_role_id"] and r["id"] != top["id"])
        R.check("permissions follow the position: the top sees and assigns everywhere",
                (top["permissions"]["visibility_scope"], top["permissions"]["assign_scope"], top["permissions"]["can_assign"]) == ("all", "any", True), top["permissions"])
        R.check("a role that leads others assigns in its own department and sees it and what is below",
                (middle["permissions"]["can_assign"], middle["permissions"]["assign_scope"], middle["permissions"]["visibility_scope"]) == (True, "own", "below"),
                (middle["name"], middle["permissions"]))
        R.check("a role that leads nobody sees its own work and assigns nothing",
                (leaf["permissions"]["can_assign"], leaf["permissions"]["visibility_scope"], leaf["permissions"]["can_edit_chart"]) == (False, "self", False),
                (leaf["name"], leaf["permissions"]))
        same_step = next((r for r in st["roles"] if r["level_id"] == leaf["level_id"] and r["id"] != leaf["id"]), None)
        if same_step:
            status, data = call("maya", "POST", at("/org/api/roles"), {"name": f"Scenario {STAMP}", "department_id": leaf["department_id"],
                                                                        "level_id": leaf["level_id"], "reports_to_role_id": same_step["id"]})
            R.check("the rule holds here too: a new role cannot report to a role on its own step", status == 400, (status, data))
        # someone under a vacant role is still reachable through the role above
        chain = [leaf]
        while chain[-1]["reports_to_role_id"]:
            chain.append(by_id[chain[-1]["reports_to_role_id"]])
        people = []
        try:
            if len(chain) >= 3:
                boss = ok("maya", "POST", at("/org/api/people"), {"full_name": f"Scenario Boss {STAMP}", "role_id": chain[-1]["id"],
                                                                   "email": invite(slug, f"scenario.boss.{STAMP}@example.invalid")})["person"]
                people.append(boss)
                preview = ok("maya", "POST", at("/org/api/people?dry_run=1"), {"full_name": f"Scenario Junior {STAMP}", "role_id": leaf["id"]})["preview"]
                R.check(f"with \"{chain[1]['name']}\" vacant, someone new under it still has a manager: whoever answers for a role above",
                        (preview["manager"] or {}).get("name") == boss["full_name"], preview.get("manager"))
        finally:
            for p in people:
                ok("maya", "PATCH", at(f"/org/api/people/{p['id']}"), {"end_date": date.today().isoformat()})
        if doc.get("level_term"):
            R.check("the company's word for a step of the ladder travels with the document", st["terms"]["level"] == doc["level_term"], st["terms"])
            titles = {}
            for r in st["roles"]:
                titles.setdefault(level_name[r["level_id"]], {}).setdefault(dept_name[r["department_id"]], []).append(r["name"])
            shared = {step: by_dept for step, by_dept in titles.items() if len(by_dept) > 1}
            R.check("one step holds different job titles in different departments", bool(shared), titles)
            if shared:
                step, by_dept = sorted(shared.items())[0]
                R.note(f"{step}: " + "; ".join(f"{d}: {', '.join(sorted(t))}" for d, t in sorted(by_dept.items())))
        exported = ok("maya", "GET", at("/org/api/structure/export"))
        R.check("the structure exports as one file again, with the same ladder and roles",
                [l["name"] for l in exported["levels"]] == [l["name"] if isinstance(l, dict) else l for l in doc["levels"]]
                and {r["name"] for r in exported["roles"]} >= set(want), [l["name"] for l in exported["levels"]])


GROUPS = {"chart": chart_scenarios, "tasks": tasks_scenarios, "tickets": tickets_scenarios}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", default="", help=f"comma-separated groups to run (default: all of {', '.join(GROUPS)})")
    ap.add_argument("--quick", action="store_true", help="skip the slow steps")
    ap.add_argument("--keep", action="store_true", help="leave the work items the scenarios created")
    args = ap.parse_args()
    wanted = [g for g in args.only.split(",") if g] or list(GROUPS)
    unknown = [g for g in wanted if g not in GROUPS]
    if unknown:
        ap.error(f"unknown group: {', '.join(unknown)}")
    print(f"Scenarios against {seed.BASE}/{SLUG}")
    for name in wanted:
        try:
            GROUPS[name](args)
        except RuntimeError as exc:
            R.check(f"{name}: the scenarios ran to the end", False, str(exc)[:400])
    print(f"\n{R.passed} checks passed, {len(R.failed)} failed")
    for what in R.failed:
        print(f"  failed: {what}")
    sys.exit(1 if R.failed else 0)


if __name__ == "__main__":
    main()
