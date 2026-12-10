# test-plane- working rules

The project is `plane-selfhost/`: a stock Plane Community Edition v1.5.0 self-host (`setup.sh`,
Docker Compose) plus the Northwind Claims company apps layered on top: static pages under
`plane-app/static/` (home, tasks and tickets, dashboard, org chart, admin, attendance analytics of the
surveyors), the `org-api` sidecar (`plane-app/org/`, which owns the company's
role map, tasks rules, settings, notifications and the other `custom_*` tables in Plane's database,
and runs the scheduler thread in `rules.py`), the shared page helper (`plane-app/static/lib.js`,
`lib.css`), the launcher script (`plane-app/static/apps.js`), the mock-data seed
(`plane-app/mock/seed.py`, with the role map in `plane-app/mock/structure.json`), the end-to-end
scenarios (`plane-app/mock/scenarios.py`) and the custom Caddy/compose wiring. Operator notes are
in `plane-selfhost/README.md`.

## The technical documentation module is part of every change

`plane-selfhost/plane-app/static/docs.html` is the **technical source of truth** for this project:
every feature, the file and runtime structure, routing, the launcher, each app, the data model, the
database structure, the Plane API usage, operations, the seed, configuration, glossary, FAQ and known
caveats. It is served at http://localhost/docs and listed as **Technical docs** in the 9-dot launcher.

**Rule: any change to the project is also made in `docs.html`, in the same change.** A change is not
finished until the document says the same thing as the system. This applies to:

- a new, changed or removed feature, button, label, message, status, rule or edge case in any page;
- a new, renamed or removed file, route (`Caddyfile`), service or mount (`docker-compose.yaml`),
  environment variable of note, launcher tile (`apps.js`), or `org-api` endpoint;
- a change to how a concept maps onto Plane (labels, states, assignees, comments, descriptions),
  to a text format a page parses or writes, to a project description policy, to a `custom_*` table
  (`plane-app/org/schema.sql`) or to which Plane tables / API endpoints are used;
- a change to the seed (people, the role map in `structure.json`, requests, flags, steps);
- a Plane upgrade (version in the edition badge, hero and services table; re-check DOM anchors);
- anything noticed to be inconsistent (add it to "Known inconsistencies and caveats"; remove it when fixed).

For each change: update every chapter that describes it (start from the Feature inventory, which has
one row per feature, then the app chapter, Project structure, Runtime/Routing, Data model/Database/
Plane API, Configuration reference), quote UI text, file names, identifiers and regular expressions
exactly as the code has them, add a Glossary entry for a new term and an FAQ entry for a likely
question, update **both** "Last updated" dates (hero `.meta` and sidebar `.foot`), add a line at the
top of the changelog (`<footer class="docfoot">`), then regenerate the PDFs with
`plane-app/static/docs/export-pdf.sh` and open http://localhost/docs to check the chapter, a deep link
to the section, and both the `member` and `admin` views (`?audience=`).

Pure internals (a comment, a refactor with no behaviour change, formatting) do not need an entry,
except that a changed file name or line count still updates the file table.

Never put secrets in the document: no values from `plane.env`, no password from
`plane-app/mock/mock-users.json`. Name the file, not its contents.

## Applying changes to the running system

- Pages under `plane-app/static/` are bind-mounted: edit and reload, no restart.
- `Caddyfile` → recreate the proxy; any file under `org/` → recreate `org-api`; `web/index.html` → recreate `web`;
  `admin/index.html` (God mode, with the script tag for `static/god.js`) → recreate `admin`:
  `docker compose -f plane-app/docker-compose.yaml --env-file plane-app/plane.env up -d --no-deps --force-recreate <service>`
  (run from `plane-selfhost/`).
- Run the seed from `plane-selfhost/` with `python3 -I plane-app/mock/seed.py …`.
- The custom pages and `org-api` find their projects by identifier (`TSK`, `SRV`); keep those.
  (`DEPT`, the old Departments project, is retired: departments come from the role map in `org-api`.
  `ATT`, `APR`, `LVE` and `OKR` are no longer used: clock in / out, leave & absence, approvals and OKRs
  were removed on 2026-12-10; a workspace that has those projects keeps them as plain Plane projects.)
- After a change under `org/`, run its tests (from `plane-selfhost/`):
  `docker compose -f plane-app/docker-compose.yaml --env-file plane-app/plane.env exec -T org-api sh -c 'cd /app && python -m unittest discover -s tests'`
  They build a throw-away workspace inside a transaction and roll it back, so they leave no data.
  Add `-e ORG_TEST_STRUCTURES='[…structure documents…]'` after `exec -T` to run the database tests on
  other structures too (the README has the one-liner that passes the three files under `plane-app/mock/`).
- After a change to org-api or a page's flow, run the live scenarios from `plane-selfhost/` (after the seed):
  `python3 -I plane-app/mock/scenarios.py [--only chart,tasks,tickets] [--quick] [--keep]`.
  They sign in as the mock people; never print the mock password. A run leaves audit rows, notifications and
  two workspaces (`scenario-corporate`, `scenario-bands`) behind, as its docstring says.
  Workspaces are created in God mode only (`org/workspaces.py` refuses the web app's `POST /api/workspaces/`);
  the seed and the scenarios create theirs through Plane's ORM in the `api` container, as God mode would
  (`seed.create_workspace_as_instance_admin`). An installation holds one workspace (`MAX_WORKSPACES`): the
  scenarios, and the seed when another workspace exists, need `MAX_WORKSPACES=3` (or `0`) in `plane-app/plane.env`
  and `org-api` recreated.
- The scheduler only acts in workspaces that have the `TSK` project and the system user
  (`plane-app/org/setup-system.sh <slug>`; the seed runs it). `POST /org/api/rules/run` runs its slow pass now.
