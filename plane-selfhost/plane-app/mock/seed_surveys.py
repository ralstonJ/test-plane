"""Mock survey jobs and visits for the surveyors of one workspace, in Plane's own models.

Runs inside the `api` container, fed to `python manage.py shell` on stdin by seed.py --surveys-only.
It has to: a visit's times are the created_at of its clock-in and clock-out comments, and Plane's API
stamps those itself, so history can only be written here (the API cannot set a time in the past).

What it makes, in the workspace's Surveyor project (identifier SRV), for the last SURVEY_DAYS days:
  * survey jobs (work items "Survey at <workshop>") with the description lines of the Workshop survey
    template, a label (Motor, Re-inspection, Property, when the project has them), priority None (a work
    item of the Surveyor project has none: org/surveyor.py), the Head of Claims as creator and assignee,
    and the surveyor of the last visit as second assignee
  * one or two visits per job: a clock-in comment and a clock-out ("assessment submitted") or
    "Released" comment, exactly as plane-app/surveyor/survey.sh writes them (external_source
    surveyor-clock, external_id <KEY>:in:<n> / <KEY>:out:<n>, the surveyor as a mention), back-dated
  * a released job is picked again by another surveyor (visit 2) and submitted
  * one open visit (state In survey) for the first surveyor when it is a weekday, 09:00-18:00, in the
    workspace's time zone
Every job carries external_source "mock-seed": a run hard-deletes the jobs of the previous run (and
their comments) first, so the history always ends yesterday. Jobs made by people are never touched.

Who the surveyors are: everyone in the role map (custom_person, today) with a Plane login whose role
or department has "survey" in its name, as on the attendance page. Each gets one of SURVEY_PROFILES,
people with "survey" in their role name first; it decides the length of their surveys, how many a
day, the gap between them and how often they work, separately for the last 7 days, the 8-30 days
before, and the 31-60 before that, so the page's 7-day and 30-day comparisons both show a change.
Surveys last 10 to 25 minutes, about 15 on average for the team; a released visit 3 to 8.
A surveyor who is not a member of the project is added (role 15), as survey.sh needs.

Input, from the environment: S_SLUG (workspace slug). Output: one JSON line (counts per surveyor).
"""
import json
import os
import random
import re
import uuid
from datetime import date, datetime, time, timedelta

from django.db import connection, transaction
from django.utils import timezone as dj_tz

from plane.db.models import (Description, Issue, IssueAssignee, IssueComment, IssueLabel, Label, Project,
                             ProjectMember, State, User, Workspace)

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

SEED_SOURCE = "mock-seed"
CLOCK_SOURCE = "surveyor-clock"
SURVEY_DAYS = 62          # history: the 30 days the page compares with the 30 before, plus a margin
RELEASE_CHANCE = 0.06
# Per phase (days ago 1-7 "week", 8-30 "month", 31-62 "older"):
#   survey minutes (min, max), jobs a day (min, max), gap between jobs in minutes (min, max), chance of working a weekday
# The survey lengths are chosen so that the team's average time per survey is about 15 minutes in both the
# 7-day and the 30-day view, while each surveyor and each period differs from the one before.
# In the order the surveyors are sorted (people with "survey" in their role name first, then by name), so in
# axxion Harry gets the first (the least busy), Wasim the second and Leon (Head of Claims) the third.
SURVEY_PROFILES = [
    {"name": "part-time, long gaps between jobs",
     "week": ((13, 17), (2, 2), (70, 150), 1.0), "month": ((13, 19), (1, 2), (60, 160), 0.6), "older": ((14, 20), (1, 2), (60, 160), 0.6)},
    {"name": "slow, improving this week",
     "week": ((11, 15), (3, 4), (15, 35), 1.0), "month": ((16, 22), (2, 3), (20, 50), 0.9), "older": ((19, 25), (2, 3), (25, 55), 0.9)},
    {"name": "quick and busy, slower this week",
     "week": ((14, 19), (2, 3), (15, 35), 1.0), "month": ((10, 14), (3, 4), (10, 30), 0.95), "older": ((12, 16), (3, 4), (10, 30), 0.95)},
]
WORKSHOPS = [
    ("Al Quoz Auto Care", "Street 8, Al Quoz Industrial 3"), ("Al Safa Motors", "Al Wasl Road, Al Safa 2"),
    ("Racer Garage", "Street 17, Ras Al Khor Industrial 2"), ("Deira Car Clinic", "Abu Baker Al Siddique Road, Deira"),
    ("Jebel Ali Body Shop", "Street 5, Jebel Ali Industrial 1"), ("Karama Auto Works", "Street 12b, Al Karama"),
    ("Mirdif Motors", "Algeria Street, Mirdif"), ("Al Barsha Garage", "Street 23, Al Barsha 1"),
]
VEHICLES = ["Toyota Camry 2021", "Nissan Patrol 2020", "Honda Accord 2019", "Hyundai Elantra 2022", "Kia Sportage 2021",
            "Mitsubishi Pajero 2018", "Toyota Land Cruiser 2022", "Lexus ES 2020", "Ford Explorer 2019", "Chevrolet Tahoe 2021"]

slug = os.environ["S_SLUG"]
ws = Workspace.objects.get(slug=slug)
project = Project.objects.filter(workspace=ws, identifier="SRV", archived_at__isnull=True).first()
if not project:
    raise SystemExit(f"SURVEYS_ERROR workspace {slug} has no Surveyor project (identifier SRV); create it in Plane first")
try:
    tz = ZoneInfo(ws.timezone or "UTC")
except Exception:
    tz = ZoneInfo("UTC")
now = dj_tz.now().astimezone(tz)
today = now.date()


def rows(sql, args):
    with connection.cursor() as cur:
        cur.execute(sql, args)
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


people = rows(
    """SELECT p.user_id, p.full_name, r.name AS role, d.name AS department
         FROM custom_person p JOIN custom_role r ON r.id = p.role_id
         LEFT JOIN custom_department d ON d.id = r.department_id
        WHERE p.workspace_id = %s AND p.user_id IS NOT NULL
          AND (p.start_date IS NULL OR p.start_date <= %s) AND (p.end_date IS NULL OR p.end_date > %s)""",
    [ws.id, today, today])
SURVEY = re.compile("survey", re.I)
surveyors = [p for p in people if SURVEY.search(p["role"] or "") or SURVEY.search(p["department"] or "")]
if not surveyors:
    raise SystemExit(f'SURVEYS_ERROR nobody in the role map of {slug} has a role or department with "survey" in its name')
surveyors.sort(key=lambda p: (not SURVEY.search(p["role"] or ""), p["full_name"] or ""))
users = {u.id: u for u in User.objects.filter(id__in=[p["user_id"] for p in people])}
head = next((users.get(p["user_id"]) for p in people if re.search("head of claims", p["role"] or "", re.I)), None)
actor = (User.objects.filter(username=f"assessment_app_{ws.id}").first()
         or User.objects.filter(username=f"system_bot_{ws.id}").first())
creator = head or project.project_lead or ws.owner

states = list(State.objects.filter(project=project).order_by("sequence"))
first_of = lambda group: next((s for s in states if s.group == group), None)
SUBMITTED, IN_SURVEY = first_of("completed"), first_of("started")
READY = next((s for s in states if s.default), None) or first_of("unstarted")
labels = {l.name.lower(): l for l in Label.objects.filter(project=project)}

rng = random.Random(f"surveys:{slug}")


def at(day, minutes):
    return datetime.combine(day, time(0, 0), tzinfo=tz) + timedelta(minutes=minutes)


# ---- the plan: every working day, every surveyor's visits; a released job goes to the next other surveyor
jobs, queue = [], []   # queue: (job, released_by user id, released at)
def new_job(created):
    shop, addr = rng.choice(WORKSHOPS)
    r = rng.random()
    label = "motor" if r < 0.75 else ("re-inspection" if r < 0.9 else "property")
    job = {"shop": shop, "addr": addr, "vehicle": rng.choice(VEHICLES), "claim": 4000 + len(jobs) + 1,
           "label": label,
           "created": created, "visits": []}
    jobs.append(job)
    return job


for back in range(SURVEY_DAYS, 0, -1):
    day = today - timedelta(days=back)
    if day.weekday() >= 5:          # Saturday, Sunday
        continue
    phase = "week" if back <= 7 else ("month" if back <= 30 else "older")
    slots = []
    for i, s in enumerate(surveyors):
        prof = SURVEY_PROFILES[i % len(SURVEY_PROFILES)][phase]
        (smin, smax), (jmin, jmax), (gmin, gmax), works = prof
        if rng.random() > works:
            continue
        t = 8 * 60 + 30 + rng.randint(0, 45)
        for _ in range(rng.randint(jmin, jmax)):
            released = rng.random() < RELEASE_CHANCE
            length = rng.randint(3, 8) if released else rng.randint(smin, smax)
            slots.append((t, s["user_id"], length, released))
            t += length + rng.randint(gmin, gmax)
    for t, who, length, released in sorted(slots, key=lambda x: (x[0], str(x[1]))):
        start = at(day, t)
        waiting = next((q for q in queue if q[1] != who and q[2] < start), None)
        if waiting:
            queue.remove(waiting)
            job = waiting[0]
        else:
            job = new_job(start - timedelta(hours=rng.randint(1, 20)))
        end = start + timedelta(minutes=length)
        job["visits"].append({"who": who, "in": start, "out": end, "released": released})
        if released:
            queue.append((job, who, end))

open_visit = None
if today.weekday() < 5 and 9 <= now.hour < 18:
    job = new_job(now - timedelta(hours=3))
    job["visits"].append({"who": surveyors[0]["user_id"], "in": now - timedelta(minutes=10), "out": None, "released": False})
    open_visit = job


def mention(user_id):
    return f'<mention-component entity_identifier="{user_id}" entity_name="user_mention" id="{uuid.uuid4()}"></mention-component>'


def description(job):
    lines = [("Template", "Workshop survey"), ("Workshop name", job["shop"]), ("Workshop address", job["addr"]),
             ("Claim", f"CLM-2026-{job['claim']:04d}"), ("Vehicle", job["vehicle"]),
             ("Notes", "Mock data from plane-app/mock/seed.py --surveys-only")]
    return "".join(f"<p><strong>{k}:</strong> {v}</p>" for k, v in lines)


with transaction.atomic():
    # The previous run's jobs, hard-deleted with their comments (and the comments' description rows).
    old = Issue.all_objects.filter(project=project, external_source=SEED_SOURCE)
    removed = old.count()
    desc_ids = list(IssueComment.all_objects.filter(issue__in=old).exclude(description_id=None).values_list("description_id", flat=True))
    getattr(Description, "all_objects", Description.objects).filter(id__in=desc_ids).delete()
    old.delete()

    added_members = []
    for s in surveyors:
        pm = ProjectMember.all_objects.filter(project=project, member_id=s["user_id"]).order_by("deleted_at").first()
        if not pm:
            ProjectMember.objects.create(project=project, workspace=ws, member_id=s["user_id"], role=15)
            added_members.append(s["full_name"])
        elif pm.deleted_at or not pm.is_active:
            ProjectMember.all_objects.filter(pk=pm.pk).update(deleted_at=None, is_active=True)
            added_members.append(s["full_name"])

    count = {s["user_id"]: {"name": s["full_name"], "role": s["role"], "visits": 0, "submitted": 0, "released": 0,
                            "profile": SURVEY_PROFILES[i % len(SURVEY_PROFILES)]["name"]} for i, s in enumerate(surveyors)}
    for k, job in enumerate(jobs, 1):
        last = job["visits"][-1]
        if last["out"] is None:
            state = IN_SURVEY
        elif last["released"]:
            state = READY
        else:
            state = SUBMITTED
        issue = Issue(project=project, workspace=ws, name=f"Survey at {job['shop']}", description_html=description(job),
                      priority="none", state=state, start_date=last["in"].date(),
                      target_date=(job["created"] + timedelta(days=3)).date(),
                      external_source=SEED_SOURCE, external_id=f"surveys:{k}", created_by=creator, updated_by=creator)
        issue.save()
        key = f"{project.identifier}-{issue.sequence_id}"
        assignees = [head] if head else []
        if not last["released"] and last["who"] not in [u.id for u in assignees]:
            assignees.append(users[last["who"]])
        for u in assignees:
            IssueAssignee.objects.create(issue=issue, assignee=u, project=project, workspace=ws, created_by=creator)
        if labels.get(job["label"]):
            IssueLabel.objects.create(issue=issue, label=labels[job["label"]], project=project, workspace=ws, created_by=creator)
        for n, v in enumerate(job["visits"], 1):
            already = " (already assigned)" if head and v["who"] == head.id else ""
            notes = [("in", v["in"], f"<p>Clocked in by {mention(v['who'])}{already}.</p>")]
            if v["out"]:
                text = (f"<p>Released by {mention(v['who'])}, back to the queue.</p>" if v["released"]
                        else f"<p>Clocked out by {mention(v['who'])}, assessment submitted.</p>")
                notes.append(("out", v["out"], text))
            for kind, when, html in notes:
                c = IssueComment(issue=issue, project=project, workspace=ws, comment_html=html, actor=actor or users[v["who"]],
                                 access="INTERNAL", external_source=CLOCK_SOURCE, external_id=f"{key}:{kind}:{n}",
                                 created_by=actor or users[v["who"]], updated_by=actor or users[v["who"]])
                c.save()
                IssueComment.all_objects.filter(pk=c.pk).update(created_at=when, updated_at=when)
            count[v["who"]]["visits"] += 1
            count[v["who"]]["released"] += 1 if v["released"] else 0
            count[v["who"]]["submitted"] += 1 if (v["out"] and not v["released"]) else 0
        done_at = last["out"] if state == SUBMITTED else None
        Issue.all_objects.filter(pk=issue.pk).update(created_at=job["created"], updated_at=last["out"] or last["in"],
                                                     completed_at=done_at)

print(json.dumps({"workspace": slug, "timezone": str(tz), "removed": removed, "jobs": len(jobs),
                  "first_day": str(today - timedelta(days=SURVEY_DAYS)), "open_visit": bool(open_visit),
                  "head_of_claims": head.display_name if head else None, "added_to_project": added_members,
                  "surveyors": list(count.values())}))
