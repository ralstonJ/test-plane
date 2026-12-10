"""The Surveyor project (identifier SRV): its work items, the survey jobs, have no priority.

A survey job's priority is always None. The proxy (Caddyfile) sends Plane's requests that create or
change a work item to org-api first, and a request that gives a work item of the SRV project any other
priority is refused here with a 400 that says why (error_code SURVEYOR_NO_PRIORITY); everything else goes
on to Plane as it came, and Plane answers it. A request that sends priority "none", or no priority at
all, is never held back. Which project is the Surveyor project is decided by its identifier, SRV, as the
attendance page (static/blank.html) and the seed (mock/seed_surveys.py) find it.

  creating: templates.py's three checks (create form, quick add, copy; a draft made into a work item;
            the public API) call refuse_priority before their own template check.
  changing:
  PATCH|PUT /org/api/surveyor/check/update?workspace=<slug>&project=<id>&item=<id>
            was PATCH|PUT /api/workspaces/<slug>/projects/<id>/issues/<id>/        (the web app: the
            priority menu, a board grouped by priority, the work item's page)
  PATCH     /org/api/surveyor/check/api?workspace=<slug>&project=<id>&item=<id>&kind=issues|work-items
            was PATCH /api/v1/workspaces/<slug>/projects/<id>/<kind>/<id>/          (the public API, X-Api-Key)

The web app's requests come with the caller's session, which org-api checks as for any of its pages (a
member of the workspace; otherwise 401/403). On the public API only a key Plane would accept, of a member
of the project, is told about the rule; any other request goes on to Plane, which answers it.
Once Plane has accepted a change, a work item that came from a linked Notion database has the change
queued for its Notion page (notionhook.queue_push), whatever the project.
Plane's intake (a request accepted into the project) does not come through here; the Surveyor project
has intake off. Work items made in Plane's database directly (the seed) are not checked: the seed
writes None itself.
"""

import logging
from urllib.parse import quote

import core
import notionhook
import plane
from core import ApiError, as_uuid, route

log = logging.getLogger("org-api.surveyor")

IDENTIFIER = "SRV"
NONE = "none"
REFUSED = "SURVEYOR_NO_PRIORITY"


def is_surveyor(project):
    return bool(project) and (project.get("identifier") or "").upper() == IDENTIFIER


def sets_a_priority(body):
    """The priority the request gives the work item, when it is one other than None (else None). A request
    without a priority, or with an empty one, leaves it to Plane (which keeps None, or refuses the value)."""
    value = body.get("priority") if isinstance(body, dict) else None
    if value is None or value == "" or (isinstance(value, str) and value.lower() == NONE):
        return None
    return value


def refuse_priority(project, body, creating):
    """Raise the 400 when the request gives a work item of the Surveyor project a priority."""
    value = sets_a_priority(body)
    if value is None or not is_surveyor(project):
        return
    shown = value.capitalize() if isinstance(value, str) else str(value)
    if creating:
        text = (f"Work item not created: work items of the {project['name']} project ({IDENTIFIER}) have no priority, "
                f"and this one was given {shown}. Set Priority to None and save again.")
    else:
        text = (f"Priority not changed: work items of the {project['name']} project ({IDENTIFIER}) have no priority, "
                f"so it stays None (asked for: {shown}).")
    raise ApiError(400, text, error_code=REFUSED, priority=value)


def project_in(conn, ws_id, project_id):
    return conn.execute("SELECT id, name, identifier FROM projects WHERE id = %s AND workspace_id = %s AND deleted_at IS NULL",
                        (project_id, ws_id)).fetchone()


def _update(ctx, method):
    project_id = as_uuid(ctx.query.get("project"), "project", required=True)
    item_id = as_uuid(ctx.query.get("item"), "item", required=True)
    if sets_a_priority(ctx.body) is not None:
        refuse_priority(project_in(ctx.conn, ctx.ws_id, project_id), ctx.body, creating=False)
    sid = plane.session_cookie(ctx.cookie)
    if not sid:
        raise ApiError(401, "Your Plane session has ended; sign in again")
    path = f"/api/workspaces/{quote(ctx.ws['slug'], safe='')}/projects/{project_id}/issues/{item_id}/"
    return _then_notion(ctx, project_id, item_id, plane.forward(ctx.host, method, path, ctx.body, {"Cookie": f"session-id={sid}"}))


def _then_notion(ctx, project_id, item_id, answer):
    """Plane's answer, unchanged; once Plane has accepted the change, a work item that came from Notion
    has it queued for its Notion page (notionhook.py)."""
    status = answer[0]
    if 200 <= status < 300:
        try:
            notionhook.queue_push(ctx.conn, project_id, item_id, ctx.body)
        except Exception:  # noqa: BLE001  (Plane has the change: its answer goes back whatever happens here)
            ctx.conn.rollback()
            log.exception("could not queue the change of %s for Notion", item_id)
    return answer


@route("PATCH", "/surveyor/check/update", write=True)
def check_update(ctx):
    return _update(ctx, "PATCH")


@route("PUT", "/surveyor/check/update", write=True)
def check_replace(ctx):
    return _update(ctx, "PUT")


@route("PATCH", "/surveyor/check/api", write=True, auth=False)
def check_api(ctx):
    """The public API: no session, an API key. Only a key Plane would accept for this workspace and project
    is told about the rule; anything else goes on to Plane, which answers it."""
    slug = ctx.query.get("workspace") or ""
    kind = ctx.query.get("kind")
    if kind not in ("issues", "work-items"):
        raise ApiError(404, "not found")
    project_id = as_uuid(ctx.query.get("project"), "project", required=True)
    item_id = as_uuid(ctx.query.get("item"), "item", required=True)
    key = ctx.headers.get("X-Api-Key") or ""
    if key and sets_a_priority(ctx.body) is not None:
        ws = core.workspace_by_slug(ctx.conn, slug) if slug else None
        project = project_in(ctx.conn, ws["id"], project_id) if ws else None
        if is_surveyor(project):
            token = ctx.conn.execute(
                """SELECT user_id FROM api_tokens WHERE token = %s AND is_active AND deleted_at IS NULL
                      AND (expired_at IS NULL OR expired_at > now()) AND (workspace_id IS NULL OR workspace_id = %s)""",
                (key, ws["id"])).fetchone()
            member = token and ctx.conn.execute(
                "SELECT 1 FROM project_members WHERE project_id = %s AND member_id = %s AND is_active AND deleted_at IS NULL",
                (project_id, token["user_id"])).fetchone()
            if member:
                refuse_priority(project, ctx.body, creating=False)
    headers = {"X-Api-Key": key} if key else {}
    return _then_notion(ctx, project_id, item_id, plane.forward(
        ctx.host, "PATCH", f"/api/v1/workspaces/{quote(slug, safe='')}/projects/{project_id}/{kind}/{item_id}/", ctx.body, headers))
