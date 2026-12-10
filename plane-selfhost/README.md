# Plane Community Edition, self-hosted, plus a mock claims company: home, tasks and tickets, org chart, dashboard and attendance analytics

This folder is a stock Plane CE v1.5.0 install made with Plane's own `setup.sh`,
with a handful of extra pages ("apps") served by Plane's proxy and reachable
from a Google-style **9-dot app launcher** in Plane's top bar. Nothing in Plane's
images is modified, and **every piece of data the pages show lives in Plane's
own database**: work items in Plane projects, plus a few `custom_*` tables next
to Plane's. The pages are static HTML. The newer ones (home, tasks, org chart,
admin) go through a small service, `org-api`, that checks the business rules
and the caller's permissions and then writes to Plane's API as that person; the
dashboard and the attendance analytics page only read Plane's API, with your
Plane session. (Clock in / out, leave and absence, approvals and OKRs were
removed on 2026-12-10: they were not finished. Their Plane projects, `ATT`,
`LVE`, `APR` and `OKR`, stay in a workspace that has them, for an admin to
archive.)

The mock company is a motor-claims operation: claim handlers run each claim,
surveyors visit twice (first to assess the damage and estimate the repair, then
to sign off the finished repair), approved workshops bid for the repair with
quotes, and the Head of Claims (your account) awards the best bid.

| URL | What it is |
|---|---|
| http://localhost | Plane itself |
| http://localhost/northwind-claims | The **Northwind Claims** workspace (mock company; the slug changes with `--workspace-slug`) |
| http://localhost/home | **Home**: my open tickets by status, due today, overdue, tickets I created that wait on others, pinned filters and my notifications; a team lead also sees the team queue and the team's open tasks, HR also sees chart changes pending. Also shown on Plane's own workspace home (`#plane-home` shows Plane's) |
| http://localhost/tasks | **Tasks and tickets**: my work, the team queue, created by me, waiting on others, records (claims) with their chain of tasks; list, board, calendar and team board; saved filters, bulk reassign, duplicates, mentions, attachments |
| http://localhost/dashboard | **Dashboard**: work items across the projects you are a member of (totals, trends and workload); reads Plane's API only |
| http://localhost/admin | **Admin** (workspace admins and HR): set up tasks, task types and chains, intake templates (also for another system), settings, the scheduled rules, and the audit log |
| http://localhost/blank | **Attendance analytics**: the surveyors' hours, from the visits recorded on their survey jobs (Surveyor project, `SRV`): who is on a survey now, average time per survey, most and least busy, every surveyor ranked with their visits, over 7, 30 or 90 days |
| http://localhost/docs | **Technical documentation**: every feature, the project and runtime structure, the data model and the database, as a paginated reader with PDF exports under `/docs/pdf/`. Must be updated with every change to the project (see below) |
| http://localhost/org | **Org chart**: the company's role map. A chart centred on you (up to your managers, down to your reports), a team view, a roles view and your own profile; HR and workspace admins set up the levels, departments, roles and people on its Structure and People tabs. The **Org chart** item in Plane's own sidebar, between Home and Drafts, opens the same chart inside Plane |
| the 9-dot button in Plane's top bar | **Apps launcher**: opens any of the pages above inside Plane's page area, with Plane's sidebar and top bar left in place (⌘-click a tile for the full page) |
| http://localhost/org/api/… | JSON API of the `org-api` service: the role map, who reports to whom, permissions (see `plane-app/org/orgchart.py`) |

## Run / stop

```bash
./setup.sh start
./setup.sh stop
```

`./setup.sh` also takes `restart`, `logs`, `backup` and `upgrade`.

## How it is modelled in Plane

Plane CE has no org chart or task rules, so the project uses what Plane does have:

* **Workspace** `Northwind Claims` is the company.
* **Project** `Tasks` (identifier `TSK`) holds tasks and tickets. **Each work
  item is one task**: its single assignee is the owner (none = waiting in the
  team queue), its due date is the deadline, its label is the task type, its
  parent is the record it belongs to (a claim, a case). Six states: Backlog,
  To do, In progress, Blocked (a second state in Plane's "started" group),
  Done, Cancelled. The type, team, chain links, moved marker and escalation of
  each task are kept by org-api in `custom_task`; task types and intake
  templates in `custom_task_type` and `custom_intake_template`. See "Tasks,
  tickets and the rules" below.

* **The org chart is a role map in custom tables in Plane's own PostgreSQL
  database** (not a Plane project), and it is the company's own: nothing about
  it is fixed in code.
  * **Levels** (`custom_level`) are the company's ladder, top to bottom, with
    any names and any length: Managing director → Head → Team lead → Officer
    here; CEO → VP → AVP → Senior manager → Analyst in the second example file.
  * **Departments** (`custom_department`) each have one lead role.
  * **Roles** (`custom_role`) have a name, a department, a level and the one
    role they report to. A role may only report to a role on a higher level;
    skipping levels is allowed.
  * **People** (`custom_person`) hold one role, have a start date and, when
    they leave, an end date, and are linked to a Plane login (or not yet).
  * **Who reports to whom is derived, never stored**: a person's manager is
    whoever holds the role their role reports to. A vacant role resolves to its
    acting holder, then to the role above. A department's parent is the
    department of the role its lead role reports to.
  * **Permissions** (create tickets, assign, reassign, edit the chart,
    assignment scope, visibility scope) are set once per level, can be
    overridden on a single role, and are otherwise automatic: whoever leads
    others may assign in their own department and sees it and everything below.
    "HR" is simply a level or role that may edit the chart. Workspace admins
    (role 20 in `workspace_members`) can always do everything.

  Plane's REST API cannot read custom tables, so a small service, `org-api`
  (`plane-app/org/`, Plane's backend image, psycopg), serves them at
  `/org/api/`: it checks the caller's Plane session with Plane's own
  `/api/users/me/`. `plane-app/org/schema.sql` holds the table definitions, run
  on every service start. Every change to the chart is written to an audit
  table (`custom_audit`) with the values before and after. The whole structure
  can be exported and imported as one JSON file
  (`GET /org/api/structure/export`, `POST /org/api/structure/import`; the
  `/org` page has no import or export buttons), so another company starts from a file:
  `plane-app/mock/structure.json` is Northwind's, and
  `plane-app/mock/structure-example-corporate.json` is a differently shaped one.
  The earlier person-reports-to-person table, `custom_org_chart`, is no longer
  read; `plane-app/org/migrate_legacy.sql` copies a hand-edited one into the
  role map once. `GET /org/api/chart` still answers in the person-reports-to-person
  shape the removed pages read; `/docs` uses it to pick its admin view.

Open the Tasks project in Plane and you are looking at the same data the
custom pages show. The org
chart is the one thing Plane's UI does not show itself: the **Org chart** app
opens `/org`, where HR and workspace admins also edit it, or query the
`custom_level`, `custom_department`, `custom_role` and `custom_person` tables
directly.

### Tasks, tickets and the rules

org-api (`plane-app/org/`) checks every task rule before anything reaches
Plane: one owner; a confirmation above the
open-task limit; a reason for a changed deadline; the team follows an owner
from another department; a ticket for someone the creator may not assign to
drops on that person's team queue instead. A person's write goes to Plane's
session API as that person, so Plane's history shows who did it. What nobody
clicked (the next task of a chain, recurring tickets, escalation, a leaver's
tasks back to the queue, intake from another system) is done by a **system
user**, a Plane bot with an API key, created once per workspace by
`plane-app/org/setup-system.sh <slug>` (the seed runs it); Plane's history
shows those changes as "System".

A scheduler thread inside org-api (`plane-app/org/rules.py`) reads Plane's
activity log every 15 seconds, so changes made in Plane's own screens get the
same treatment: next task in the chain, start date on In progress, one owner,
the team, the parent record following its tasks, and the in-app notifications
(assigned, reassigned, mentioned, my ticket done). Every five minutes, or at
once from the Admin page, it also sends due-tomorrow and overdue notices,
escalates overdue tickets (team lead, then the role above), archives closed
tickets after a set number of days, creates weekly and monthly recurring
tickets and tells people whose manager changed. It
only runs for workspaces that have the Tasks project and the system user.

Limits and thresholds (open-task limit, escalation and archive days, the
company's word for a ladder step) are per-workspace settings
on the Admin page (`custom_setting`). Notifications are in-app; each person
can choose email or both, which is stored but **no email is sent yet**.

### The app launcher and the sidebar item

Plane's web app is a compiled React bundle, so neither its top bar nor its
sidebar can be configured. Instead the `web` container serves a copy of Plane's
`index.html` (`plane-app/web/index.html`, bind-mounted over the original) that
carries one extra tag, `<script src="/apps/launcher.js" defer>`. That script
(`plane-app/static/apps.js`, served by the proxy) does two things:

* It puts a **9-dot "Apps" button** at the right end of Plane's top bar (a clone
  of Plane's own icon buttons, so it matches the theme). The popover lists the
  apps: Org chart, Tasks, Dashboard, Attendance, Admin, Technical docs. Add an app by adding a line to the `APPS` list at the top of the script.
* It clones the Drafts item in each sidebar, relabels it "Org chart", and keeps
  it in place when Plane re-renders.

Opening an app adds `#app=<id>` to the current address and mounts the page
(`/tasks?embed=1&workspace=<slug>&theme=<light|dark>`, an iframe) inside
Plane's page area, next to the sidebar and under the top bar, so both stay
usable; clicking anything else in Plane, or the Back button, closes it, and
reloading an address that ends in `#app=…` reopens it. The page gets the
workspace Plane is showing and Plane's theme; in embed mode it hides its own
header and opens links to Plane in the top window. Plane has no route of its
own for these pages (an unknown route shows Plane's 404 page without the
sidebar), which is why the address uses a hash. Every page also works on its
own at its URL. **After every Plane upgrade run `plane-app/web/update-index.sh`**:
it copies the new image's `index.html` (whose asset file names change with
each release) and re-adds the tag; then recreate the `web` container.

### Survey jobs (Surveyor project) and the surveyor's clock-in by curl

The Head of Claims creates a work item in the **Surveyor** project (identifier
`SRV`) in Plane's own screens: the claim details as `Label: value` lines in the
description (`Claim:`, `Customer:`, `Vehicle:`, `Location:` …), the deadline as
the due date, the assessment type as a label (Motor, Property, Re-inspection).
New items start in *Ready for survey*. There is no assessment app yet, so the
surveyor's two events are sent with curl:

```bash
export PLANE_API_KEY=...        # token of a member of the Surveyor project; never in a file
plane-app/surveyor/survey.sh pick    SRV-12 surveyor@example.com   # add as assignee, In survey, start date, clock-in
plane-app/surveyor/survey.sh submit  SRV-12                        # clock-out, Submitted
plane-app/surveyor/survey.sh release SRV-12                        # give it back (closes the visit, surveyor unassigned)
plane-app/surveyor/survey.sh show    SRV-12                        # surveyor, assignees, visits with their times
```

`PLANE_URL` (default `http://localhost`) and `PLANE_WORKSPACE` (default
`axxion`) choose the instance. The clock-in and clock-out are two comments,
"Clocked in by @surveyor." and "Clocked out by @surveyor, assessment
submitted.", with `external_source` `surveyor-clock` and `external_id`
`SRV-12:in:1` / `SRV-12:out:1`. **Their time stamps are the exact times**:
Plane's start and due dates hold a day only, and Community Edition has no
custom fields. Plane refuses a second comment with the same id, so a repeated
call records nothing twice. The token used so far belongs to the bot account
*Assessment app* (`assessment_app_<workspace id>`, a member of the Surveyor
project only, token label `survey.sh` in `api_tokens`); the surveyors must be
members of the Surveyor project to be assigned. Their hours appear on
`/blank` (attendance analytics): average time per survey, time on survey and
idle time per working day, and each surveyor's visits under their name, in the
workspace's time zone.

The Surveyor project's default work item template, **Workshop survey** (see
below), makes the workshop's name and address mandatory on every new job, and
requires it to be assigned to the holder of the org chart's role "Head of
CLaims" (Leon today) and nobody else. `pick` therefore adds the surveyor next
to the Head of Claims instead of refusing an assigned job (any job in *Ready
for survey* can be picked), and `release` takes only the surveyor off again
(not someone who was assigned before the pick: their clock-in comment says
"(already assigned)"). Who did a visit is the mention in its clock-in comment.

### Work item templates (project settings → Templates)

Plane Community Edition has no work item templates and no custom fields. A
project's admins keep templates under **Templates** in Plane's project settings
(the page is `static/worktemplates.html`, opened there by `apps.js`): a name,
whether it is the project's default, a title with `{Field}` placeholders, a
description, state, priority, labels, assignees, and **fields** (text, number,
date or choice; optional or required), and an **assignee rule**: *An assignee
is required* and *Who may be assigned* (anyone, or whoever holds one role of
the org chart when the work item is created; the create form assigns that
person). Plane's "Create new work item" form then
shows a template picker and the fields; their values are written into the
description as `Label: value` lines under `Template: <name>`, and Save is held
back while a required field is empty.

The rule is enforced by org-api (`org/templates.py`, table
`custom_work_item_template`) for every new work item, whatever creates it: the
create form, a quick add, a copy, a draft, the public API. Caddy sends Plane's
three create requests (`@workitemcreate`, `@drafttoissue`,
`@apiworkitemcreate`) to org-api first; a work item missing a required line is
refused with 400 `TEMPLATE_FIELDS_REQUIRED` and a sentence naming the fields,
and so is one whose assignees break the template's assignee rule (the
assignees Plane would keep, else the project's default assignee, checked
against the role's holders today); anything else goes on to Plane unchanged.
There is no fallback: while org-api is down no work item can be created. An API
client adds the lines itself:

```
<p>Template: Workshop survey</p><p>Workshop name: …</p><p>Workshop address: …</p>
```

and, for Workshop survey, the Head of Claims' user id in `assignees` (public
API) or `assignee_ids` (web app).

The rule holds at creation only (editing the description afterwards is not
checked), and Plane's intake is not covered.

### Notion tasks (project Notion Tasks, `NOTION`): import and webhook

The Notion "Tasks tracker" is kept in Plane as the project **Notion Tasks**
(`NOTION`), written by the system user (`org/notion.py`, `org/notionhook.py`):
Notion's eight statuses are its states, Priority, Due date and Assigned to (by
email, else by first name) its fields, Group / Origin / Reporting its labels,
and its default template "Notion task" has the tracker's own shape (fields
Source Detail, Project, Meeting notes; body Task description, Sub-tasks,
Supporting files). Each change in Notion rewrites the work item, and a page
deleted in Notion deletes it. A change made in Plane to such a work item (title,
state, priority, due date, assignees, labels; not the description) is written
back to its Notion page a second or two later; the last change wins.

```bash
plane-app/org/notion-import.sh axxion                                 # the project, its labels and template only
plane-app/org/notion-import.sh axxion '<the tracker database link>'   # link the database and copy its pages (needs NOTION_TOKEN)
plane-app/org/notion-webhook.sh start                                 # the URL for Notion's webhook; waits an hour for its token
plane-app/org/notion-webhook.sh token                                 # the verification token, to paste into Notion's Verify box
plane-app/org/notion-webhook.sh status                                # the tunnel, the linked databases, the last events
```

`NOTION_TOKEN` in `plane.env` is the key of a Notion internal integration with
"Read content", "Update content" (for changes made in Plane) and "Read user
information including email addresses"; the
tracker is shared with it under ••• → Connections. The webhook subscription is
made on that integration's Webhooks tab with the URL `start` printed. That URL
is a Cloudflare quick tunnel (`cloudflared`; `brew install cloudflared`) to the
proxy's port 8090 on this machine, which serves `POST /notion/webhook` and
nothing else. It changes each time the tunnel starts: give the subscription the
new one and verify again.

## Mock data

`plane-app/mock/seed.py` creates everything above: thirteen mock accounts, the
workspace, the role map from `plane-app/mock/structure.json` (four levels, eight
departments, fourteen roles and who holds which), which gives the reporting
lines below, and the Tasks project with its task types, claims and tickets. (It
no longer creates the Attendance, Approvals, Leave and absence and OKRs
projects, requests, objectives or clock history: those apps were removed on
2026-12-10. It does not create the Surveyor project either.)

| Person | Job title | Department |
|---|---|---|
| Maya Okonkwo (workspace admin) | Managing Director | Executive office |
| *you* (`--invite`) | Head of Claims | Claims |
| Carol Singh | Claims Team Lead | Claims › Claim handling |
| Bob Martinez | Claim Handler | Claims › Claim handling |
| Grace Kim | Claim Handler | Claims › Claim handling |
| Alice Chen | Chief Surveyor | Claims › Surveying |
| Elena Petrova | Motor Surveyor | Claims › Surveying |
| Henry Walsh | Motor Surveyor | Claims › Surveying |
| David Okafor | Workshop Network Manager | Claims › Workshop network |
| Farid Haddad | Repair Coordinator | Claims › Workshop network |
| Ines Moreau | Finance & Payouts Manager | Finance & payouts |
| Kwame Mensah | Payments Officer | Finance & payouts |
| Nia Thompson | Customer Care Lead | Customer care |
| Priya Nair | HR Manager (may edit the org chart) | People |

Every department sits under Executive office in the chart, because each lead
role reports, directly or through the Head of Claims, to the Managing Director.
Two roles are vacant on purpose: Customer Care Agent and HR Officer.

Reporting lines: Maya (Executive) → *you* (Head of Claims) → Carol → Bob and
Grace; *you* → Alice → Elena and Henry; *you* → David → Farid; Maya → Ines →
Kwame; Maya → Nia; Maya → Priya. Without `--invite` the Head of Claims role is
vacant, so Carol, Alice and David report to the role above it: Maya.

To seed the same thing under a real company name, pass `--workspace-name "Acme
Claims" --workspace-slug acme-claims`; the pages find the workspace by its
org chart or its projects, not its name.

Tasks: the Tasks project, the system user, eight task types (the claim chain
Register claim → First survey → Authorise repair → Settle payout → Close claim
with the customer, plus Customer callback, a monthly Workshop audit and Payroll
query), the intake template "New motor claim", three claims at different
points of their chain, nine tickets between people and teams (one overdue, one
blocked, some waiting in a queue), four saved filters, and one run of the
scheduled rules.

Sign-in details for the mock accounts are in `plane-app/mock/mock-users.json`
(all share one password). Your own Plane account was added to the workspace as
an admin; the Tasks project takes in every workspace member.

**Caveat (2026-12-08):** the web app takes unique codes only, no passwords, so the seed's sign-up
and sign-in of the mock accounts (`/auth/sign-up/`, `/auth/sign-in/` with the shared password) and
the scenarios' sign-ins are refused by Plane until they sign in another way (a session made through
Plane's shell in the `api` container, or the code Plane keeps in Redis). `--reset-passwords` is
pointless meanwhile.

Re-run the seed any time; it is idempotent:

```bash
python3 -I plane-app/mock/seed.py --invite you@example.com
```

* `--invite EMAIL[:ROLE]` adds an existing Plane account to the workspace
  (role 20 admin, 15 member, 5 guest), and places it in the org
  chart as Head of Claims under Maya, with Carol, Alice and David reporting to it.
* `--workspace-name` / `--workspace-slug` choose the company name and URL slug.
* `--structure FILE` loads another role map instead of `mock/structure.json`
  (same format as `GET /org/api/structure/export`).
* `--reset-passwords` first resets every mock account's password to the one in
  `mock-users.json`.
* `--surveys-only --workspace-slug SLUG` does none of the above: it writes about
  60 days of survey jobs with back-dated clock-in / clock-out visits into the
  workspace's Surveyor project (SRV) for everyone whose role or department has
  "survey" in its name, so the attendance page's 7-day and 30-day views have data
  to compare. Each run replaces the previous run's jobs (marked `mock-seed`).

## Files added on top of stock Plane

```
plane-app/
  Caddyfile            proxy config: stock Caddyfile + the /home, /tasks, /dashboard, /admin, /blank, /templates, /org, /org/api, /docs, /docs/pdf, /apps/launcher.js, /apps/lib.js, /apps/lib.css and /apps/img/* routes,
                       and Plane's three work item create requests, sent to org-api first (work item templates);
                       and the Notion webhook's own site on port 8090, which serves POST /notion/webhook only
  docker-compose.yaml  stock compose file + two proxy mounts, the Notion webhook's port (127.0.0.1:8090), the web index.html mount, and the org-api service
  plane.env.example    plane.env with the generated secrets replaced by placeholders (committed; plane.env itself is not)
  make-env.sh          writes plane.env from plane.env.example with fresh secrets (run once on a new machine);
                       the SMTP block at the end of plane.env is yours to fill in before the first start
  static/home.html     home page (my work, notifications; team and HR sections); not in the repository yet, see the caveats in /docs
  static/tasks.html    tasks and tickets page
  static/admin.html    admin page (set up, task types, intake templates, settings, audit log)
  static/dashboard.html dashboard page (work items across your projects; reads Plane's API only)
  static/blank.html    attendance analytics page (surveyors' hours from their Surveyor tasks)
  surveyor/survey.sh   surveyor clock-in / clock-out with curl: pick, submit, release, show (Plane's public API)
  static/worktemplates.html  work item templates of a project (/templates; opened under Templates in Plane's project settings)
  static/org.html      org chart page (my chart, roles, people, structure, my profile; a profile image on profiles and chart cards)
  static/img/          images of the custom pages, served at /apps/img/ (profile-placeholder.svg: the org chart's profile image on profiles and chart cards, a placeholder)
  static/lib.js        shared helper of the pages that talk to org-api (sign-in, workspace, fetch, dialogs, dates)
  static/lib.css       their shared styles
  static/apps.js       the script that adds the 9-dot app launcher and the Org chart item to Plane,
                       and the Templates item in project settings and the template row in Plane's create form
  static/docs.html     technical documentation module (served at /docs; see "Technical documentation" below)
  static/docs/         PDF exports of it (served at /docs/pdf/) and export-pdf.sh, which regenerates them
  web/index.html       Plane's index.html plus that script tag (mounted into the web container)
  web/update-index.sh  regenerates web/index.html from the current frontend image,
                       and admin/index.html (God mode) from the current admin image
  org/server.py        org-api service: HTTP, sign-in check, one transaction per request
  org/core.py          its route table, request context and lookups on Plane's tables
  org/orgchart.py      the org chart endpoints (/org/api/…)
  org/rolemap.py       the role-map rules: reporting lines, permissions, checks (no database)
  org/avail.py         open tasks per person (the org chart's People tab, one department)
  org/audit.py         the audit trail
  org/planelog.py      Plane's workspace and project settings pages (General, Members), logged to the audit trail
  org/wssettings.py    workspace settings are the instance admin's only: refuses their changes for anybody else
  org/templates.py     work item templates, and the rule that a new work item carries its template's required fields
  org/settings.py      per-workspace settings (limits, thresholds, the company's words)
  org/tasks.py         tasks: lists, detail, create, assign, take, release, comments, task types, intake templates
  org/taskrules.py     task rules without a database: statuses, working days, escalation steps, recurrence, chain order
  org/tickets.py       bulk reassign, duplicate links, saved filters, search
  org/notify.py        the in-app inbox and each person's notification choices
  org/home.py          the home page's one read, and the audit log viewer
  org/rules.py         the scheduler thread (activity tail every 15 s, slower rules every 5 min)
  org/plane.py         calls to Plane: as the signed-in person, or as the system user
  org/notion.py        the Notion mapping, import and link: project NOTION, its labels and the template "Notion task"
  org/notionhook.py    the Notion webhook (POST /org/api/notion/webhook), the queue of changes made in Plane, and the thread that applies both
  org/notion-import.sh, org/notion-webhook.sh  the import, and the webhook's tunnel, token and status
  org/bootstrap_system.py, org/setup-system.sh  create the system user and its API key in a workspace
  org/schema.sql       the custom tables (idempotent, run on every start)
  org/migrate_legacy.sql  one-off copy of the old custom_org_chart table into the role map
  org/import_from_project.sql  one-off import from the old Org Chart project (historical)
  org/tests/           unit tests of the rules and tests of every endpoint against the database
  mock/structure.json  the mock company's role map, loaded by seed.py
  mock/structure-example-corporate.json  a second, differently shaped company (CEO > VP > AVP > Senior manager > Analyst)
  mock/structure-example-bands.json      a third: Band 8 … Band 1, different job titles per department on one band
  mock/seed.py         mock data generator
  mock/seed_surveys.py mock survey jobs and visits, run in the api container by seed.py --surveys-only
  mock/scenarios.py    end-to-end checks that sign in as the mock people and drive every flow
  mock/mock-users.json mock account credentials (written by seed.py)
```

Pages under `static/` are served straight from disk: edit and reload. A change
to `Caddyfile` needs the proxy recreated, and a change to any file under `org/`
needs `org-api` recreated (add it to the command below):

```bash
docker compose -f plane-app/docker-compose.yaml --env-file plane-app/plane.env up -d --no-deps --force-recreate proxy
```

### Tests of the org-api service

```bash
docker compose -f plane-app/docker-compose.yaml --env-file plane-app/plane.env exec -T org-api sh -c 'cd /app && python -m unittest discover -s tests'
```

`tests/test_rolemap.py` and `tests/test_taskrules.py` check the rules without a
database. `tests/test_orgchart_db.py` calls the org chart endpoints against the
real database: each test builds a throw-away workspace with its own users inside
one transaction and rolls it back, so no data is left behind. To run the
database tests on other structures too, pass them as a JSON list:

```bash
docker compose -f plane-app/docker-compose.yaml --env-file plane-app/plane.env exec -T -e ORG_TEST_STRUCTURES="$(python3 -I -c 'import json,sys; print(json.dumps([json.load(open(f)) for f in sys.argv[1:]]))' plane-app/mock/structure.json plane-app/mock/structure-example-corporate.json plane-app/mock/structure-example-bands.json)" org-api sh -c 'cd /app && python -m unittest discover -s tests'
```

### End-to-end scenarios

After the seed, `plane-app/mock/scenarios.py` signs in as the mock people and
drives each flow through the proxy the way the pages do, checking what comes
back (about 200 checks; a few minutes, because it waits for the scheduler):

```bash
python3 -I plane-app/mock/scenarios.py
python3 -I plane-app/mock/scenarios.py --only chart,tickets --quick
```

Workspaces are created in God mode only (`org-api` refuses the web app's
request), and an installation holds one (`MAX_WORKSPACES`, read by `org-api`).
The seed and the scenarios create theirs the way God mode does, through Plane's
ORM in the `api` container, owned by the instance admin
(`seed.create_workspace_as_instance_admin`), and ask `org-api` for the limit
first. The chart group creates two more workspaces: put `MAX_WORKSPACES=3` (or
`0`, no limit) in `plane-app/plane.env` and recreate `org-api` before a first
run, and take it out again afterwards. The seed needs the same on an
installation that already has another workspace.

Groups: `chart` (who may edit, the role-map rules, and the same rules on the
two example companies imported into the workspaces `/scenario-corporate` and
`/scenario-bands`, created on the first run), `tasks`, `tickets`. (The `clock`
group went with clock in / out on 2026-12-10.)
`--keep` leaves the work items it created. A run leaves audit rows, a new key
on the intake template "New motor claim" and notifications behind; the
script's docstring lists everything.

## Technical documentation

`plane-app/static/docs.html`, served at http://localhost/docs and listed as **Technical docs** in
the 9-dot launcher, is the technical source of truth for this project: every feature, the file and
runtime structure, routing, the launcher, each app, the data model, the database structure, the
Plane API usage, operations, the seed, configuration, a glossary, an FAQ and the known caveats. It is
one self-contained HTML file (no build step) that paginates itself into chapters, with a `member`
and an `admin` reading view (`?audience=`), a print mode (`?print=1`, `&part=<group>`) and PDF
exports in `plane-app/static/docs/` (regenerate with `plane-app/static/docs/export-pdf.sh`, needs
Google Chrome).

**Rule: any change to the project is also made in `docs.html`, in the same change**, together with
the two "Last updated" dates, a changelog line and regenerated PDFs. The full rule and checklist are
in the document's "Keeping this document current" chapter and in `../CLAUDE.md`.

## Running on another computer

The project is a git repository. Its root is the parent folder (`..`, which also holds `CLAUDE.md`
and the Phase 1 PDFs); this folder is `plane-selfhost/` inside it. Not committed, because they hold
secrets or are written per machine: `plane-app/plane.env` (and `plane.env.bak`),
`plane-app/archive/`, `plane-app/backup/` and `plane-app/mock/mock-users.json`.

On the new machine, with Docker Desktop and Python 3 installed:

```bash
git clone <repository url> test-plane
cd test-plane/plane-selfhost
plane-app/make-env.sh   # writes plane-app/plane.env from plane.env.example with fresh secrets
# fill in the SMTP block at the end of plane-app/plane.env (EMAIL_HOST, EMAIL_PORT, EMAIL_HOST_USER,
# EMAIL_HOST_PASSWORD, EMAIL_FROM, EMAIL_USE_TLS or EMAIL_USE_SSL): the first account needs it
./setup.sh start        # pulls the v1.5.0 images (setup.sh reads APP_RELEASE from plane.env) and starts everything
```

Then open http://localhost. On a fresh instance Plane first asks you to set up the instance (your
admin account, at http://localhost/god-mode). **Invite first holds for that account too**: the form
asks for your email alone and emails you a link (`org-api` sends it with the instance's SMTP
settings, which Plane loads from `plane.env` on the first start); nothing is saved until you open
the link, valid for 7 days, in the browser where you want to finish. That browser gets the full form
(name, company, password), and no other browser can submit it: knowing the address is not enough.
Plane wants a long password, a phrase of several unrelated words: a short one built on a word, a
name or a year is refused as too weak even when it ticks the checklist, and the notice above the
form says so (God mode itself says nothing). Without working email settings the form says so and
the instance cannot be set up. **Sign-up and
sign-in go by unique code only**: the web app takes no password (`ENABLE_EMAIL_PASSWORD=0` and
`ENABLE_MAGIC_LINK_LOGIN=1` in `plane.env`, loaded at the first start; God mode → Authentication
afterwards), so an invited address is taken only by whoever reads its inbox. That goes for you too:
the password from the setup form is God mode's (http://localhost/god-mode), and the web app emails
you a code (until 2026-12-08 Plane sent an account with a password to a password form it then
refused; `org-api` corrects that at the email step). Workspaces are created
in God mode only: create the company's there (God mode → Workspaces), or let the seed do it the
same way, and seed the mock company with your email:

```bash
python3 -I plane-app/mock/seed.py --invite you@example.com
```

**Only the instance admin opens the workspace settings** (General, Members, Billing & Plans, Exports,
Webhooks): for anybody else, workspace admins included, the Settings and Invite members buttons are
hidden and `org-api` refuses those pages' changes. So the instance admin is the one who invites
people, changes roles and removes members (the seed writes its invitations as theirs).

Do **not** run `./setup.sh install` (or `upgrade`) to get started: both replace
`plane-app/docker-compose.yaml` and `plane.env` with stock downloads (see "Upgrading Plane" below).
The data lives in Docker volumes, so a second machine starts empty; `./setup.sh backup` makes the
archives to restore there by hand.

## Upgrading Plane

`./setup.sh upgrade` (and `install`) replaces `plane-app/docker-compose.yaml`
with a fresh download. Afterwards, re-add the two `proxy` volume lines
(`./Caddyfile:/etc/caddy/Caddyfile:ro` and `./static:/srv/static:ro`), the
`web` volume line (`./web/index.html:/usr/share/caddy/html/index.html:ro`) and
the `org-api` service; a previous copy is kept in `plane-app/archive/`. Then run
`plane-app/web/update-index.sh` so the mounted `index.html` matches the new
frontend image. The
custom tables (`custom_*`) live in the Postgres volume, so they survive upgrades;
Plane's migrations never touch them. `Caddyfile` is a copy of the
proxy image's own file plus the custom routes, so after a Plane upgrade compare
it with the new image's `/etc/caddy/Caddyfile`.
