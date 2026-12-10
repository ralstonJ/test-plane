#!/usr/bin/env python3
"""Seed a local Plane instance with a mock motor-claims company: mock people, the company's role
map (levels, departments, roles, who holds which role) and tasks and tickets, all stored in Plane
and its database.

Standard library only. Run from the host:

    python3 -I plane-app/mock/seed.py [--invite you@example.com[:ROLE]] [--workspace-name NAME --workspace-slug SLUG]
                                      [--structure FILE] [--reset-passwords]
    python3 -I plane-app/mock/seed.py --surveys-only --workspace-slug SLUG

What it creates (idempotent: re-running updates rather than duplicates):
  * mock accounts (sign-up through Plane's own auth), credentials in mock-users.json
  * workspace "Northwind Claims" (slug `northwind-claims`, override with --workspace-*), created the
    way God mode creates one, through Plane's ORM: workspaces are created in God mode only (org-api
    refuses the web app's request), so it is owned by the instance admin, the account that set up
    the instance, with the mock admin as a workspace admin
  * the role map in Plane's own Postgres (tables custom_level, custom_department,
    custom_role, custom_person; not a project): the company's ladder of levels, its
    departments, the roles with the role each reports to, and who holds which role.
    It is read from mock/structure.json (or --structure FILE) and loaded through the
    org-api service (POST /org/api/structure/import), so the same rules apply as on
    http://localhost/org. Reporting lines are derived from it, never stored.
  * project "Tasks" (identifier TSK), set up by org-api (POST /org/api/tasks/setup): six
    statuses, every member, plus the workspace's system bot user and its API key
    (org/bootstrap_system.py in the api container). Then, through org-api like a person
    would: the claim chain of task types (Register claim -> First survey -> Authorise
    repair -> Settle payout -> Close claim with the customer) and three standalone types,
    the intake template "New motor claim", three claims at different points of the chain
    (each Done waits for org-api's scheduler to create the next task) and nine tickets
    between people and team queues.
  * --invite EMAIL[:ROLE] puts an existing Plane account into the workspace
    (default role 20 = Admin) as the Head of Claims: under Maya in
    the org chart, with the Claim handling, Surveying and Workshop network team
    leads reporting to them. Without it the Head of Claims role is vacant and
    those leads report to the role above it (Maya).

--surveys-only does nothing of the above. In a workspace that already has the Surveyor project (SRV)
and a role map, it writes about 60 days of survey jobs with back-dated clock-in / clock-out visits
for everyone whose role or department has "survey" in its name, so the attendance page's 7-day and
30-day views have something to compare (mock/seed_surveys.py, in the api container). A run first
deletes the jobs of the previous run (marked external_source "mock-seed"); jobs made by people stay.
"""

import argparse
import http.cookiejar
import json
import os
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
PLANE_APP_DIR = os.path.dirname(HERE)
BASE = os.environ.get("PLANE_URL", "http://localhost").rstrip("/")
# The company: a motor-claims operation. Claim handlers run each claim, surveyors visit twice (first
# to assess the damage and estimate the repair, then to sign off the finished repair), approved
# workshops bid for the repair with quotes, and the Head of Claims awards the best bid.
# --workspace-name / --workspace-slug override these (for example with the real company name).
WORKSPACE = {"name": "Northwind Claims", "slug": "northwind-claims"}
ROLE_ADMIN, ROLE_MEMBER = 20, 15

# The role map (levels, departments, roles, who holds which role) is not in this file: it is
# mock/structure.json, loaded through org-api. "you" in its people list is the account passed with
# --invite: the Head of Claims. Without --invite that role is vacant, so the three claims team
# leads report to the role above it (Maya). Reporting lines are derived by org-api, never stored.
STRUCTURE_FILE = os.path.join(HERE, "structure.json")
# Tasks (project TSK, created by org-api). A motor claim runs through a chain of task types: when
# one is Done, org-api creates the next one for the lead of its default team.
#   (name, default team, default priority, turnaround in working days, next type, description)
TASK_TYPES = [
    ("Register claim", "Claim handling", "medium", 1, "First survey", "Check the policy, open the claim file and confirm cover."),
    ("First survey", "Surveying", "high", 3, "Authorise repair", "Inspect the vehicle and write the survey report."),
    ("Authorise repair", "Workshop network", "medium", 2, "Settle payout", "Agree the estimate with the workshop and authorise the repair."),
    ("Settle payout", "Finance & payouts", "high", 2, "Close claim with the customer", "Pay the workshop or the customer."),
    ("Close claim with the customer", "Customer care", "low", 1, None, "Confirm with the customer that the claim is settled."),
    ("Customer callback", "Customer care", "medium", 1, None, "Call a customer back."),
    ("Workshop audit", "Workshop network", "low", 10, None, "Visit a partner workshop and check its repairs."),
    ("Payroll query", "People", "medium", 2, None, "A question about pay or payslips."),
]
# Types the scheduler creates by itself, one ticket per week or month (org-api's slow pass).
RECURRING_TYPES = {"Workshop audit": "monthly"}
# Saved filters of the Tasks page: (person, name, filter, pinned to the home page).
SAVED_FILTERS = [
    ("carol", "My team's overdue", {"view": "team", "overdue": "1"}, True),
    ("carol", "Unassigned in my team", {"view": "team", "owner": "none"}, True),
    ("maya", "Everything overdue", {"view": "all", "overdue": "1"}, True),
    ("grace", "Tickets I wait for", {"view": "waiting"}, True),
]
INTAKE_TEMPLATES = [
    {"name": "New motor claim", "description": "A new claim: creates the claim record and its first task.",
     "title_pattern": "Claim {reference}: {customer}", "first": ["Register claim"],
     "fields": [{"key": "reference", "label": "Claim reference", "required": True},
                {"key": "customer", "label": "Customer", "required": True},
                {"key": "vehicle", "label": "Vehicle"},
                {"key": "incident", "label": "What happened"}]},
]
# Claims entered through the intake form. `advance` = how many tasks of the chain are already Done
# (each Done makes org-api create the next task); `then` = status given to the task that is open now.
MOCK_CLAIMS = [
    {"by": "nia", "advance": 0, "then": None,
     "values": {"reference": "NW-2041", "customer": "Amara Diallo", "vehicle": "Toyota Corolla 2019, white", "incident": "Rear-ended at a junction"}},
    {"by": "grace", "advance": 1, "then": "in_progress",
     "values": {"reference": "NW-2038", "customer": "Jonas Weber", "vehicle": "VW Golf 2021, grey", "incident": "Hail damage to roof and bonnet"}},
    {"by": "nia", "advance": 2, "then": None,
     "values": {"reference": "NW-2035", "customer": "Lucia Marino", "vehicle": "Fiat 500 2020, red", "incident": "Scraped a bollard, left door"}},
]
# Tickets from one person to another (or to a team queue when owner is None).
#   (creator, name, type or None, owner or None, status, deadline in days from today or None, priority or None, blocked reason)
MOCK_TICKETS = [
    ("carol", "Call Mr Weber back about the courtesy car", "Customer callback", "grace", "todo", 1, None, None),
    ("grace", "Chase the police report for NW-2041", None, None, "backlog", 3, "high", None),
    ("nia", "Customer asks for a copy of the survey report (NW-2035)", "Customer callback", None, "backlog", 1, None, None),
    ("david", "Workshop audit: Eastside Motors", "Workshop audit", "farid", "in_progress", 9, None, None),
    ("ines", "Reconcile October workshop payouts", None, "kwame", "in_progress", -2, "high", None),
    ("priya", "Update the leave policy page", None, None, "backlog", 10, "low", None),
    ("alice", "Re-inspect the Corolla at Eastside Motors", None, "henry", "blocked", 2, None, "Waiting for the workshop to strip the bumper"),
    ("alice", "Photos for the NW-2035 survey report", None, "henry", "done", 0, None, None),
    ("maya", "Monthly claims backlog report", None, "carol", "todo", 4, "high", None),
]

CREDENTIALS_FILE = os.path.join(HERE, "mock-users.json")

# --------------------------------------------------------------------------- mock data

ADMIN = {"key": "maya", "first": "Maya", "last": "Okonkwo", "email": "maya.okonkwo@example.com"}

PEOPLE = [
    ADMIN,
    {"key": "alice", "first": "Alice", "last": "Chen", "email": "alice.chen@example.com"},
    {"key": "bob", "first": "Bob", "last": "Martinez", "email": "bob.martinez@example.com"},
    {"key": "carol", "first": "Carol", "last": "Singh", "email": "carol.singh@example.com"},
    {"key": "david", "first": "David", "last": "Okafor", "email": "david.okafor@example.com"},
    {"key": "elena", "first": "Elena", "last": "Petrova", "email": "elena.petrova@example.com"},
    {"key": "farid", "first": "Farid", "last": "Haddad", "email": "farid.haddad@example.com"},
    {"key": "grace", "first": "Grace", "last": "Kim", "email": "grace.kim@example.com"},
    {"key": "henry", "first": "Henry", "last": "Walsh", "email": "henry.walsh@example.com"},
    {"key": "ines", "first": "Ines", "last": "Moreau", "email": "ines.moreau@example.com"},
    {"key": "kwame", "first": "Kwame", "last": "Mensah", "email": "kwame.mensah@example.com"},
    {"key": "nia", "first": "Nia", "last": "Thompson", "email": "nia.thompson@example.com"},
    {"key": "priya", "first": "Priya", "last": "Nair", "email": "priya.nair@example.com"},  # HR Manager: may edit the chart
]

# --------------------------------------------------------------------------- HTTP client

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Session:
    """One Plane browser session: a cookie jar plus the headers Plane expects."""

    def __init__(self, label):
        self.label = label
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar), NoRedirect())

    def _open(self, method, path, data=None, headers=None):
        req = urllib.request.Request(BASE + path, data=data, method=method)
        req.add_header("Origin", BASE)
        req.add_header("Referer", BASE + "/")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with self.opener.open(req, timeout=30) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers, exc.read()

    def cookie(self, name):
        for c in self.jar:
            if c.name == name:
                return c.value
        return None

    def csrf_token(self):
        status, _, body = self._open("GET", "/auth/get-csrf-token/")
        if status != 200:
            raise RuntimeError(f"get-csrf-token failed: {status}")
        return json.loads(body)["csrf_token"]

    def auth_form(self, path, email, password):
        """POST a sign-in/sign-up form. Returns (ok, error_message)."""
        token = self.csrf_token()
        fields = {"email": email, "password": password, "csrfmiddlewaretoken": token}
        data = urllib.parse.urlencode(fields).encode()
        status, headers, _ = self._open("POST", path, data=data, headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "X-CSRFToken": token,
        })
        location = headers.get("Location", "") if headers else ""
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)
        error = query.get("error_message", [""])[0]
        code = query.get("error_code", [""])[0]
        if self.cookie("session-id") and not error:
            return True, ""
        return False, f"{code} {error}".strip() or f"HTTP {status} -> {location}"

    def json(self, method, path, payload=None, ok=(200, 201)):
        data = json.dumps(payload).encode() if payload is not None else None
        status, _, body = self._open(method, path, data=data, headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
        })
        try:
            parsed = json.loads(body) if body else None
        except ValueError:
            parsed = body.decode("utf-8", "replace")
        if status not in ok:
            raise RuntimeError(f"[{self.label}] {method} {path} -> {status}: {parsed}")
        return parsed


# --------------------------------------------------------------------------- helpers

def log(msg):
    print(msg, flush=True)


def as_list(resp):
    """Some list endpoints return a bare list, others a paginated {"results": [...]}."""
    if isinstance(resp, dict):
        return resp.get("results", [])
    return resp or []


def compose_exec(service, env, stdin_code, *args):
    """Run a command inside a compose service (used for Plane's Django shell)."""
    cmd = ["docker", "compose", "-f", os.path.join(PLANE_APP_DIR, "docker-compose.yaml"),
           "--env-file", os.path.join(PLANE_APP_DIR, "plane.env"), "exec", "-T"]
    for k, v in env.items():
        cmd += ["-e", f"{k}={v}"]
    cmd += [service, *args]
    result = subprocess.run(cmd, input=stdin_code, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"{' '.join(args)} failed:\n{result.stdout}{result.stderr}")
    return "\n".join(line for line in result.stdout.splitlines() if "objects imported automatically" not in line).strip()


def django_shell(code, env=None):
    return compose_exec("api", env or {}, code, "python", "manage.py", "shell")


# --------------------------------------------------------------------------- accounts

def load_or_create_credentials():
    """Returns (password, set of emails whose accounts an earlier run already created)."""
    if os.path.exists(CREDENTIALS_FILE):
        with open(CREDENTIALS_FILE, encoding="utf-8") as fh:
            saved = json.load(fh)
        if saved.get("password"):
            known = {a["email"] for a in saved.get("accounts", []) if a.get("user_id")}
            return saved["password"], known
    # One shared password for every mock account: 18 random url-safe chars plus a
    # fixed suffix so it passes Plane's strength check.
    return secrets.token_urlsafe(13) + "-Mock1", set()


def write_credentials(password, people):
    doc = {
        "note": "Mock accounts created by seed.py on this local Plane instance. All share one password.",
        "plane_url": BASE,
        "workspace_url": f"{BASE}/{WORKSPACE['slug']}",
        "password": password,
        "accounts": [
            {"name": f"{p['first']} {p['last']}", "email": p["email"], "user_id": p.get("id"),
             "role": "workspace admin" if p is ADMIN else "member"}
            for p in people
        ],
    }
    with open(CREDENTIALS_FILE, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
    log(f"  credentials written to {CREDENTIALS_FILE}")


_auth_calls = []


def pace_auth():
    """Plane throttles sign-in/sign-up to 10 per minute per IP; stay at 9 per 62 s."""
    now = time.time()
    _auth_calls[:] = [t for t in _auth_calls if now - t < 62]
    if len(_auth_calls) >= 9:
        wait = 62 - (now - _auth_calls[0]) + 1
        log(f"  (pausing {wait:.0f}s for Plane's sign-in rate limit)")
        time.sleep(wait)
    _auth_calls.append(time.time())


def auth_form_paced(session, path, email, password):
    """One sign-in or sign-up attempt, paced; when Plane still answers RATE_LIMIT_EXCEEDED (someone
    else signed in from this machine in the same minute), wait out the window and try once more."""
    pace_auth()
    ok, err = session.auth_form(path, email, password)
    if not ok and "RATE_LIMIT" in str(err):
        log("  (rate limited by Plane; waiting 62s and trying again)")
        time.sleep(62)
        _auth_calls[:] = [time.time()]
        ok, err = session.auth_form(path, email, password)
    return ok, err


def sign_in_or_up(person, password, known):
    """Return an authenticated Session for the person, creating the account if needed.
    `known` says the account was created by an earlier run, so sign-in is tried first."""
    s = Session(person["key"])
    first, second = ("/auth/sign-in/", "/auth/sign-up/") if known else ("/auth/sign-up/", "/auth/sign-in/")
    ok, err = auth_form_paced(s, first, person["email"], password)
    if not ok:
        ok, err2 = auth_form_paced(s, second, person["email"], password)
        if not ok:
            raise RuntimeError(
                f"could not sign in or sign up as {person['email']} ({err}; {err2}). "
                f"If the account exists with a different password, re-run with --reset-passwords."
            )
        first = second
    log(f"  {'signed in ' if first.endswith('sign-in/') else 'signed up '} {person['email']}")
    me = s.json("GET", "/api/users/me/")
    person["id"] = me["id"]
    # Profile details and onboarding flags, so the web app goes straight to the workspace.
    s.json("PATCH", "/api/users/me/", {
        "first_name": person["first"], "last_name": person["last"],
        "display_name": f"{person['first']} {person['last']}",
    })
    s.json("PATCH", "/api/users/me/onboard/", {"is_onboarded": True})
    s.json("PATCH", "/api/users/me/profile/", {
        "onboarding_step": {"profile_complete": True, "workspace_create": True,
                            "workspace_invite": True, "workspace_join": True},
    })
    return s


def reset_passwords(password, people):
    """Set every mock account's password through Plane's own Django shell (api container)."""
    code = (
        "import os\n"
        "from plane.db.models import User\n"
        "pw = os.environ['MOCK_PASSWORD']\n"
        "emails = os.environ['MOCK_EMAILS'].split(',')\n"
        "for u in User.objects.filter(email__in=emails):\n"
        "    u.set_password(pw); u.is_password_autoset = False; u.save(update_fields=['password', 'is_password_autoset'])\n"
        "    print('  password reset:', u.email)\n"
    )
    out = django_shell(code, {"MOCK_PASSWORD": password, "MOCK_EMAILS": ",".join(p["email"] for p in people)})
    log(out or "  (no matching accounts yet)")


# --------------------------------------------------------------------------- workspace, projects

def ensure_workspace(admin):
    """The mock company's workspace, as the mock admin sees it. Workspaces are created in God mode only
    (org/workspaces.py refuses POST /api/workspaces/), so it is created the way God mode does it."""
    for ws in as_list(admin.json("GET", "/api/users/me/workspaces/")):
        if ws["slug"] == WORKSPACE["slug"]:
            log(f"  workspace exists: {ws['name']} (/{ws['slug']})")
            return ws
    create_workspace_as_instance_admin(WORKSPACE["name"], WORKSPACE["slug"], ADMIN["email"])
    for ws in as_list(admin.json("GET", "/api/users/me/workspaces/")):
        if ws["slug"] == WORKSPACE["slug"]:
            return ws
    raise RuntimeError(f"workspace /{WORKSPACE['slug']} exists but {ADMIN['email']} does not see it")


def workspace_limit():
    """org-api's GET /org/api/workspaces/limit: {limit, reached, message}. No sign-in needed."""
    with urllib.request.urlopen(BASE + "/org/api/workspaces/limit", timeout=30) as resp:
        return json.loads(resp.read())


def create_workspace_as_instance_admin(name, slug, admin_email, organization_size="2-10"):
    """Create a workspace the way God mode does (Plane's POST /api/instances/workspaces/), through Plane's
    ORM in the api container: owned by the instance admin, who is its first admin member, and with the
    account `admin_email` as a workspace admin too. No sample project, as in God mode. Idempotent.
    org-api's workspace limit (MAX_WORKSPACES) is respected: the limit is asked first and a full
    installation stops here with org-api's own sentence."""
    limit = workspace_limit()
    if limit.get("reached"):
        raise RuntimeError(f"{limit['message']} To seed another workspace next to the existing one, set MAX_WORKSPACES=3 "
                           "(or 0) in plane-app/plane.env and recreate org-api.")
    code = (
        "import json, os\n"
        "from plane.db.models import User, Workspace, WorkspaceMember\n"
        "from plane.license.models import InstanceAdmin\n"
        "from plane.utils.cache import invalidate_cache_directly\n"
        "name, slug, size, admin_email = os.environ['W_NAME'], os.environ['W_SLUG'], os.environ['W_SIZE'], os.environ['W_ADMIN']\n"
        "ia = InstanceAdmin.objects.filter(deleted_at__isnull=True).select_related('user').order_by('created_at').first()\n"
        "if not ia:\n"
        "    raise SystemExit('no instance admin yet: set up the instance in God mode (http://localhost/god-mode/) first')\n"
        "admin = User.objects.filter(email=admin_email).first()\n"
        "if not admin:\n"
        "    raise SystemExit('no account for ' + admin_email)\n"
        "ws = Workspace.objects.filter(slug=slug, deleted_at__isnull=True).first()\n"
        "made = ws is None\n"
        "if made:\n"
        "    ws = Workspace.objects.create(name=name, slug=slug, owner=ia.user, organization_size=size)\n"
        "for user in (ia.user, admin):\n"
        "    wm, created = WorkspaceMember.objects.get_or_create(workspace=ws, member=user, defaults={'role': 20})\n"
        "    if not created and (wm.role != 20 or not wm.is_active):\n"
        "        wm.role = 20; wm.is_active = True; wm.save()\n"
        "for path in ('/api/workspaces/', '/api/users/me/workspaces/', f'/api/workspaces/{slug}/members/'):\n"
        "    invalidate_cache_directly(path=path, url_params=False, user=False, multiple=True)\n"
        "print('WORKSPACE_JSON', json.dumps({'id': str(ws.id), 'name': ws.name, 'slug': ws.slug, 'owner': ia.user.email, 'created': made}))\n"
    )
    out = django_shell(code, {"W_NAME": name, "W_SLUG": slug, "W_SIZE": organization_size, "W_ADMIN": admin_email})
    for line in out.splitlines():
        if line.startswith("WORKSPACE_JSON "):
            ws = json.loads(line[len("WORKSPACE_JSON "):])
            log(f"  workspace {'created' if ws['created'] else 'exists'}, as God mode would create it: {ws['name']} (/{ws['slug']}), "
                f"owned by the instance admin {ws['owner']}; {admin_email} is a workspace admin")
            return ws
    raise RuntimeError(f"could not create the workspace /{slug}:\n{out}")


def invite(slug, invitees):
    """invitees: list of (email, role). Only the instance admin may invite people to a workspace
    (org/wssettings.py refuses Plane's request for anybody else, the mock admin included), and the seed
    has no session of theirs, so the invitations are written through Plane's ORM in the api container,
    as Plane's Members page writes them for the instance admin, without the email: each mock account
    accepts its own below. A pending one is renewed (its 7 days start again). Idempotent."""
    code = (
        "import json, os, jwt\n"
        "from datetime import datetime\n"
        "from django.conf import settings\n"
        "from django.utils import timezone\n"
        "from plane.db.models import Workspace, WorkspaceMember, WorkspaceMemberInvite\n"
        "from plane.license.models import InstanceAdmin\n"
        "slug, wanted = os.environ['I_SLUG'], json.loads(os.environ['I_INVITEES'])\n"
        "ia = InstanceAdmin.objects.filter(deleted_at__isnull=True).select_related('user').order_by('created_at').first()\n"
        "if not ia:\n"
        "    raise SystemExit('no instance admin yet: set up the instance in God mode (http://localhost/god-mode/) first')\n"
        "ws = Workspace.objects.get(slug=slug, deleted_at__isnull=True)\n"
        "members = {e.lower() for e in WorkspaceMember.objects.filter(workspace=ws, is_active=True).values_list('member__email', flat=True)}\n"
        "made, renewed = [], []\n"
        "for email, role in wanted:\n"
        "    email = email.strip().lower()\n"
        "    if email in members:\n"
        "        continue\n"
        "    pending = WorkspaceMemberInvite.objects.filter(workspace=ws, email=email, accepted=False).first()\n"
        "    if pending:\n"
        "        WorkspaceMemberInvite.objects.filter(id=pending.id).update(created_at=timezone.now())\n"
        "        renewed.append(email)\n"
        "        continue\n"
        "    token = jwt.encode({'email': email, 'timestamp': datetime.now().timestamp()}, settings.SECRET_KEY, algorithm='HS256')\n"
        "    inv = WorkspaceMemberInvite.objects.create(workspace=ws, email=email, role=role, token=token)\n"
        "    WorkspaceMemberInvite.objects.filter(id=inv.id).update(created_by=ia.user, updated_by=ia.user)   # save() takes the request's user: none here\n"
        "    made.append(email)\n"
        "print('INVITED_JSON', json.dumps({'made': made, 'renewed': renewed, 'by': ia.user.email}))\n"
    )
    out = django_shell(code, {"I_SLUG": slug, "I_INVITEES": json.dumps(invitees)})
    for line in out.splitlines():
        if line.startswith("INVITED_JSON "):
            done = json.loads(line[len("INVITED_JSON "):])
            if not done["made"] and not done["renewed"]:
                log("  invitations: everyone is already a member, nothing to send")
            else:
                log(f"  invited as the instance admin ({done['by']}), without the email: " + ", ".join(done["made"] + done["renewed"]))
            return done
    raise RuntimeError(f"could not invite to the workspace /{slug}:\n{out}")


def ensure_membership(session, slug, email):
    for ws in as_list(session.json("GET", "/api/users/me/workspaces/")):
        if ws["slug"] == slug:
            return True
    # Invitations only auto-join after the emailed token is used; accept it through the API instead.
    for inv in as_list(session.json("GET", "/api/users/me/workspaces/invitations/")):
        if (inv.get("workspace") or {}).get("slug") == slug:
            session.json("POST", "/api/users/me/workspaces/invitations/", {"invitations": [inv["id"]]}, ok=(200, 201, 204))
            log(f"  accepted pending invitation for {email}")
            return True
    return False


def add_existing_member(email, role, slug):
    """Put an existing Plane account straight into the workspace through Plane's ORM in the api
    container (the Tasks project takes in every workspace member when org-api sets it up).
    Unknown emails stay as invitations."""
    code = (
        "import os\n"
        "from plane.db.models import User, Workspace, WorkspaceMember, WorkspaceMemberInvite\n"
        "from plane.utils.cache import invalidate_cache_directly\n"
        "email, role, slug = os.environ['M_EMAIL'], int(os.environ['M_ROLE']), os.environ['M_SLUG']\n"
        "user = User.objects.filter(email=email).first()\n"
        "ws = Workspace.objects.get(slug=slug)\n"
        "if not user:\n"
        "    print('  no account for', email, '- left as a pending invitation')\n"
        "else:\n"
        "    wm, created = WorkspaceMember.objects.get_or_create(workspace=ws, member=user, defaults={'role': role})\n"
        "    if not created and (wm.role != role or not wm.is_active):\n"
        "        wm.role = role; wm.is_active = True; wm.save()\n"
        "    WorkspaceMemberInvite.objects.filter(workspace=ws, email=email).delete()\n"
        "    for path in ('/api/workspaces/', '/api/users/me/workspaces/', f'/api/workspaces/{slug}/members/'):\n"
        "        invalidate_cache_directly(path=path, url_params=False, user=False, multiple=True)\n"
        "    print('  workspace member:', email, 'role', role, '(added)' if created else '(already present)')\n"
        "    import json as _j; print('MEMBER_JSON', _j.dumps({'id': str(user.id), 'email': user.email,\n"
        "        'name': user.display_name or (user.first_name + ' ' + user.last_name).strip() or user.email}))\n"
    )
    out = django_shell(code, {"M_EMAIL": email, "M_ROLE": str(role), "M_SLUG": slug})
    member = None
    for line in out.splitlines():
        if line.startswith("MEMBER_JSON "):
            member = json.loads(line[len("MEMBER_JSON "):])
        else:
            log(line)
    return member


# --------------------------------------------------------------------------- org chart

def load_structure_file(path, people_by_key, you):
    """The structure document for org-api, from structure.json. Entries of its "people" list name a
    mock person by key ("person": "bob"; "you" is the --invite account) or give full_name and email
    themselves. A key that is not present in this run ("you" without --invite) is left out, which
    leaves that role vacant."""
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"cannot read the structure file {path}: {exc}")
    if not isinstance(doc, dict) or not isinstance(doc.get("levels"), list):
        raise RuntimeError(f"{path} is not a structure document: it needs a \"levels\" list")
    out = {k: v for k, v in doc.items() if not k.startswith("_")}
    placed = []
    for entry in doc.get("people") or []:
        key = entry.get("person")
        if not key:
            placed.append(entry)
            continue
        if key == "you":
            if you:
                placed.append({"full_name": you["name"], "email": you["email"], "user_id": you["id"], "role": entry.get("role")})
            continue
        person = people_by_key.get(key)
        if not person:
            raise RuntimeError(f"{path}: \"person\": \"{key}\" is not one of the mock people in seed.py")
        placed.append({"full_name": f"{person['first']} {person['last']}", "email": person["email"],
                       "user_id": person["id"], "role": entry.get("role")})
    out["people"] = placed
    return out


def ensure_structure(admin, slug, doc):
    """Load the role map through org-api (POST /org/api/structure/import): levels, departments and
    roles are matched by name and people by login, so a second run changes nothing."""
    try:
        result = admin.json("POST", f"/org/api/structure/import?workspace={slug}", {"structure": doc})
    except RuntimeError as exc:
        if "-> 4" in str(exc):  # org-api answered: a rule in the file is broken, show its message
            raise
        raise RuntimeError("the org-api service is not reachable (" + str(exc)[:120] + "). Start it with: "
                           "docker compose -f plane-app/docker-compose.yaml --env-file plane-app/plane.env up -d org-api")
    created = result.get("created") or {}
    log("  role map: " + (", ".join(f"{n} new {k}" for k, n in created.items() if n) or "nothing new")
        + f" (of {len(doc['levels'])} levels, {len(doc.get('departments') or [])} departments, "
          f"{len(doc.get('roles') or [])} roles, {len(doc['people'])} people in the file)")


# --------------------------------------------------------------------------- tasks (org-api)

def org(session, method, path, payload=None, slug=None, ok=(200, 201)):
    """One call to org-api for the mock workspace."""
    sep = "&" if "?" in path else "?"
    return session.json(method, f"/org/api{path}{sep}workspace={slug or WORKSPACE['slug']}", payload, ok=ok)


def ensure_system_user(slug):
    """The workspace's system bot user and API key (plane-app/org/bootstrap_system.py, in the api container)."""
    with open(os.path.join(PLANE_APP_DIR, "org", "bootstrap_system.py")) as fh:
        out = django_shell(fh.read(), {"SYS_SLUG": slug, "SYS_PROJECTS": "TSK"})
    for line in out.splitlines():
        log("  " + line.strip())


def seed_surveys(slug):
    """Survey jobs and back-dated visits for the workspace's surveyors (mock/seed_surveys.py, in the api container)."""
    with open(os.path.join(HERE, "seed_surveys.py")) as fh:
        try:
            out = django_shell(fh.read(), {"S_SLUG": slug})
        except RuntimeError as exc:
            reason = next((line.split("SURVEYS_ERROR ", 1)[1] for line in str(exc).splitlines() if "SURVEYS_ERROR " in line), None)
            raise RuntimeError(reason or str(exc))
    summary = json.loads(out.splitlines()[-1])
    log(f"  workspace {summary['workspace']} ({summary['timezone']}): {summary['jobs']} survey jobs since {summary['first_day']}, "
        f"{summary['removed']} jobs of the previous run removed" + (", one visit open now" if summary["open_visit"] else ""))
    if summary["added_to_project"]:
        log("  added to the Surveyor project: " + ", ".join(summary["added_to_project"]))
    for s in summary["surveyors"]:
        log(f"  {s['name']} ({s['role']}): {s['visits']} visits, {s['submitted']} submitted, {s['released']} released; {s['profile']}")
    return summary


def ensure_task_setup(admin, slug):
    result = org(admin, "POST", "/tasks/setup", {}, slug)
    log("  tasks project: " + ("; ".join(result["done"]) or "already set up") + f" ({result['project']['identifier']})")
    ensure_system_user(slug)
    meta = org(admin, "GET", "/tasks/meta", slug=slug)
    if not meta["ready"] or not meta["system_user"]:
        raise RuntimeError(f"tasks are not ready after setup: missing statuses {meta['missing_statuses']}, system user {meta['system_user']}")
    return meta


def ensure_task_types(admin, slug, meta):
    dept = {d["name"]: d["id"] for d in meta["departments"]}
    have = {t["name"]: t for t in org(admin, "GET", "/task-types", slug=slug)["types"] if not t["retired_at"]}
    created = 0
    for name, team, priority, days, _next, text in TASK_TYPES:
        if name not in have:
            have[name] = org(admin, "POST", "/task-types", {
                "name": name, "description": text, "default_department_id": dept.get(team), "default_priority": priority,
                "turnaround_days": days}, slug)["type"]
            created += 1
    linked = 0
    for name, _team, _priority, _days, nxt, _text in TASK_TYPES:
        want = have[nxt]["id"] if nxt else None
        if have[name]["next_type_id"] != want:
            have[name] = org(admin, "PATCH", f"/task-types/{have[name]['id']}", {"next_type_id": want}, slug)["type"]
            linked += 1
    recurring = 0
    for name, every in RECURRING_TYPES.items():
        if have[name]["recurrence"] != every:
            have[name] = org(admin, "PATCH", f"/task-types/{have[name]['id']}", {"recurrence": every}, slug)["type"]
            recurring += 1
    log(f"  task types: {created} created, {linked} chain link(s) set, {recurring} made recurring, {len(TASK_TYPES)} in the seed")
    return have


def ensure_intake_templates(admin, slug, types):
    have = {t["name"]: t for t in org(admin, "GET", "/intake-templates", slug=slug)["templates"]}
    created = updated = 0
    for spec in INTAKE_TEMPLATES:
        if spec["name"] not in have:
            have[spec["name"]] = org(admin, "POST", "/intake-templates", {
                "name": spec["name"], "description": spec["description"], "title_pattern": spec["title_pattern"],
                "fields": spec["fields"], "first_type_ids": [types[n]["id"] for n in spec["first"]]}, slug)["template"]
            created += 1
            continue
        # an older run (or a hand-made template of the same name) may differ from the seed: bring it in line
        now, want = have[spec["name"]], {"description": spec["description"], "title_pattern": spec["title_pattern"],
                                         "fields": [{"required": False, **f} for f in spec["fields"]],
                                         "first_type_ids": [types[n]["id"] for n in spec["first"]]}
        diff = {k: v for k, v in want.items() if now.get(k) != v}
        if diff:
            have[spec["name"]] = org(admin, "PATCH", f"/intake-templates/{now['id']}", diff, slug)["template"]
            updated += 1
    log(f"  intake templates: {created} created, {updated} brought in line, {len(INTAKE_TEMPLATES)} in the seed")
    return have


def ensure_saved_filters(sessions, slug):
    created = 0
    for who, name, spec, pinned in SAVED_FILTERS:
        have = {f["name"] for f in org(sessions[who], "GET", "/filters", slug=slug)["filters"]}
        if name not in have:
            org(sessions[who], "POST", "/filters", {"name": name, "filter": {k: v for k, v in spec.items() if v}, "pinned": pinned}, slug)
            created += 1
    log(f"  saved filters: {created} created, {len(SAVED_FILTERS)} in the seed")


def run_rules(admin, slug):
    """org-api's slow pass, now instead of within five minutes: this month's recurring ticket,
    escalation of the overdue ticket, due-tomorrow and overdue notifications."""
    ran = org(admin, "POST", "/rules/run", {}, slug)["ran"]
    log("  rules run now: " + ", ".join(f"{k} {v}" for k, v in ran.items()))


def wait_for_next(session, slug, task_id, seconds=90):
    """The task org-api's scheduler creates after `task_id` was set to Done (None when it never came)."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        detail = org(session, "GET", f"/tasks/{task_id}", slug=slug)
        if detail["next"]:
            return detail["next"]
        time.sleep(3)
    return None


def ensure_claims(sessions, slug, templates, people):
    """Mock claims through the intake form, each advanced along the chain by the people who own its tasks."""
    admin = sessions["maya"]
    key_of = {p["id"]: key for key, p in people.items()}
    template = templates["New motor claim"]
    created = 0
    for claim in MOCK_CLAIMS:
        ref = claim["values"]["reference"]
        found = org(admin, "GET", f"/tasks?view=all&parents=1&q={urllib.parse.quote(ref)}", slug=slug)["tasks"]
        if any(t["is_parent"] for t in found):
            continue
        made = org(sessions[claim["by"]], "POST", f"/intake-templates/{template['id']}/submit", {"values": claim["values"]}, slug)
        created += 1
        task = made["tasks"][0]
        for _ in range(claim["advance"]):
            actor = sessions.get(key_of.get(task["owner_user_id"]), admin)
            org(actor, "PATCH", f"/tasks/{task['id']}", {"status": "in_progress"}, slug)
            org(actor, "PATCH", f"/tasks/{task['id']}", {"status": "done"}, slug)
            nxt = wait_for_next(actor, slug, task["id"])
            if not nxt:
                log(f"  ! {made['parent']['key']}: no follow-up after \"{task['name']}\" within 90 s "
                    "(is the org-api scheduler running, and Plane's worker container?)")
                break
            task = nxt
        else:
            if claim["then"]:
                actor = sessions.get(key_of.get(task["owner_user_id"]), admin)
                org(actor, "PATCH", f"/tasks/{task['id']}", {"status": claim["then"]}, slug)
        log(f"  claim {made['parent']['key']} \"{made['parent']['name']}\": now at \"{task['name']}\"")
    log(f"  claims: {created} created, {len(MOCK_CLAIMS)} in the seed")


def ensure_tickets(sessions, slug, types, people, today):
    admin = sessions["maya"]
    existing = {t["name"] for t in org(admin, "GET", "/tasks?view=all", slug=slug)["tasks"]}
    created = 0
    for creator, name, type_name, owner, status, due, priority, blocked in MOCK_TICKETS:
        if name in existing:
            continue
        body = {"name": name, "confirm": True}
        if type_name:
            body["type_id"] = types[type_name]["id"]
        if owner:
            body["owner_user_id"] = people[owner]["id"]
        if due is not None:
            body["deadline"] = (today + timedelta(days=due)).isoformat()
        if priority:
            body["priority"] = priority
        task = org(sessions[creator], "POST", "/tasks", body, slug)["task"]
        created += 1
        actor = sessions[owner] if owner else sessions[creator]
        steps = {"in_progress": ["in_progress"], "blocked": ["in_progress", "blocked"], "done": ["in_progress", "done"]}.get(status, [])
        for step in steps:
            body = {"status": step}
            if step == "blocked" and blocked:
                body["blocked_reason"] = blocked
            org(actor, "PATCH", f"/tasks/{task['id']}", body, slug)
    log(f"  tickets: {created} created, {len(MOCK_TICKETS)} in the seed")


# --------------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--invite", action="append", default=[], metavar="EMAIL[:ROLE]",
                    help="existing Plane account to add to the workspace (role 20=admin, 15=member, 5=guest); "
                         "the first one becomes the Head of Claims in the org chart")
    ap.add_argument("--structure", default=STRUCTURE_FILE, metavar="FILE",
                    help="the company's role map to load: levels, departments, roles and who holds which role "
                         "(default: mock/structure.json; same format as GET /org/api/structure/export)")
    ap.add_argument("--reset-passwords", action="store_true",
                    help="first reset every mock account's password to the one in mock-users.json (via the api container)")
    ap.add_argument("--workspace-name", default=WORKSPACE["name"], help=f"company / workspace name (default: {WORKSPACE['name']})")
    ap.add_argument("--workspace-slug", default=WORKSPACE["slug"], help=f"workspace slug in Plane's URLs (default: {WORKSPACE['slug']})")
    ap.add_argument("--surveys-only", action="store_true",
                    help="only write ~60 days of mock survey jobs and visits for the surveyors of --workspace-slug "
                         "(needs its Surveyor project, SRV, and a role map); replaces the previous run's jobs")
    args = ap.parse_args()
    WORKSPACE["name"], WORKSPACE["slug"] = args.workspace_name, args.workspace_slug

    if args.surveys_only:
        log(f"Survey jobs and visits (project SRV of /{args.workspace_slug}, via the api container)")
        seed_surveys(args.workspace_slug)
        log(f"Done. Attendance analytics: {BASE}/{args.workspace_slug}/#app=attendance")
        return

    password, known = load_or_create_credentials()
    people_by_key = {p["key"]: p for p in PEOPLE}

    # Persist the password before any account is created, so an interrupted run never strands accounts.
    write_credentials(password, PEOPLE)

    if args.reset_passwords:
        log("0/6 Resetting mock account passwords")
        reset_passwords(password, PEOPLE)
        known = {p["email"] for p in PEOPLE}

    log("1/6 Accounts")
    sessions = {}
    for p in PEOPLE:
        sessions[p["key"]] = sign_in_or_up(p, password, p["email"] in known)
        if p is ADMIN:
            # Invite everyone before the other accounts sign up.
            log("2/6 Workspace")
            ws = ensure_workspace(sessions["maya"])
            invite(ws["slug"], [(q["email"], ROLE_MEMBER) for q in PEOPLE if q is not ADMIN])
            log("3/6 Mock people")
    write_credentials(password, PEOPLE)

    slug = ws["slug"]
    for p in PEOPLE:
        if p is ADMIN:
            continue
        if not ensure_membership(sessions[p["key"]], slug, p["email"]):
            raise RuntimeError(f"{p['email']} did not join workspace /{slug}")

    log("4/6 Invited accounts (--invite)")
    admin = sessions["maya"]
    you = None
    for item in args.invite:
        email, _, role = item.partition(":")
        member = add_existing_member(email, int(role or ROLE_ADMIN), slug)
        if member and not you:
            you = member
    people = {p["key"]: {"id": p["id"], "name": f"{p['first']} {p['last']}"} for p in PEOPLE}
    if you:
        people["you"] = {"id": you["id"], "name": you["name"]}
        people_by_key["you"] = {"id": you["id"], "first": you["name"], "last": ""}

    log("5/6 Role map (levels, departments, roles and people, via org-api)")
    ensure_structure(admin, slug, load_structure_file(args.structure, people_by_key, you))

    log("6/6 Tasks (project TSK, system user, task types, intake template, claims, tickets, saved filters, rules, via org-api)")
    task_meta = ensure_task_setup(admin, slug)
    task_types = ensure_task_types(admin, slug, task_meta)
    templates = ensure_intake_templates(admin, slug, task_types)
    ensure_claims(sessions, slug, templates, people)
    ensure_tickets(sessions, slug, task_types, people, date.today())
    ensure_saved_filters(sessions, slug)
    run_rules(admin, slug)

    log("")
    log(f"Done. Workspace: {BASE}/{slug}")
    log(f"  Org chart:   {BASE}/org  (role map tables custom_level, custom_department, custom_role, custom_person)")
    log(f"  Tasks:       {BASE}/tasks  (project TSK; task types and intake templates on {BASE}/admin)")
    log(f"Mock sign-in details: {CREDENTIALS_FILE}")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
