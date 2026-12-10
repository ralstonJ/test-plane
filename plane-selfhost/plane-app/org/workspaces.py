"""Workspaces are created in God mode only, and an installation holds one.

Plane lets every signed-in person create a workspace of their own (POST /api/workspaces/: the
onboarding step, /create-workspace, the workspace switcher) and the instance admin create one in
God mode (POST /api/instances/workspaces/). The company rules: a workspace is created by the
instance admin in God mode and nowhere else; and an installation holds MAX_WORKSPACES workspaces
(1 unless the operator sets the variable; 0 means no limit), so once that many exist God mode
creates none either. Workspaces that are already there stay, also when there are more of them
than the limit.

Plane's only setting for this ("Prevent anyone else from creating a workspace",
DISABLE_WORKSPACE_CREATION) lives in its database, where the instance admin can switch it off
again, and has no number. So the proxy (Caddyfile) sends Plane's two create requests here instead
of to Plane: the web app's is refused, God mode's is handed on to Plane as it came while there is
room. Plane's web app takes its "Create workspace" entries away, and shows a "disabled" card
instead of the form, when the instance says workspace creation is disabled
(config.is_workspace_creation_disabled in GET /api/instances/). That answer is sent through here
too and the flag is always set, so the web app offers nothing that would be refused. God mode's
pages do not read the flag; god.js takes their buttons away at the limit.

God mode has its own session cookie, admin-session-id, which Plane reads in place of the web
app's session-id for every /api/instances/… request: that one is handed on (the web app's would
make the request anonymous), and the audit row names the instance admin who created the workspace.

  POST /org/api/workspaces/create                 was POST /api/workspaces/              refused (403)
  POST /org/api/workspaces/create?via=instance    was POST /api/instances/workspaces/   (God mode)
  GET  /org/api/workspaces/instance               was GET  /api/instances/              (flag set)
  GET  /org/api/workspaces/limit                  {limit, reached, message} for apps.js and god.js,
                                                  which show the reason on the create pages at the limit

None of them asks for a sign-in or a workspace: the instance admin creating the first workspace is
in none yet, and Plane's instance information is public. Plane still checks who is calling.
"""

import os

import plane
import planelog
from core import ApiError, route

try:
    LIMIT = max(0, int(os.environ.get("MAX_WORKSPACES") or 1))
except ValueError:
    LIMIT = 1
LOCK = 7_770_001            # advisory lock: two instance admins creating the first workspace at the same moment
GOD_MODE_ONLY = ("Workspaces are created by the instance admin in God mode (/god-mode/workspace/create). "
                 "To work in an existing one, ask the instance admin for an invitation.")


def existing(conn):
    return conn.execute("SELECT count(*) AS n FROM workspaces WHERE deleted_at IS NULL").fetchone()["n"]


def reached(conn):
    """(the limit is reached, how many workspaces there are)."""
    n = existing(conn)
    return bool(LIMIT) and n >= LIMIT, n


def reason(n):
    allowed = "one workspace" if LIMIT == 1 else f"{LIMIT} workspaces"
    has = "it already exists" if LIMIT == 1 and n == 1 else f"it already has {n}"
    return (f"This installation is limited to {allowed} and {has}. Another workspace cannot be created. "
            "To work in an existing one, ask the instance admin for an invitation.")


@route("POST", "/workspaces/create", write=True, auth=False)
def create(ctx):
    """God mode's request (Plane's body: {"name", "slug", ...}), handed on unchanged while there is room.
    The web app's request, the one without ?via=instance, is refused."""
    if ctx.query.get("via") != "instance":
        raise ApiError(403, GOD_MODE_ONLY, error_code="WORKSPACE_CREATION_IN_GOD_MODE_ONLY")
    ctx.conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))      # held until Plane has answered
    full, n = reached(ctx.conn)
    if full:
        raise ApiError(403, reason(n), error_code="WORKSPACE_LIMIT_REACHED", limit=LIMIT)
    status, payload = plane.forward(ctx.host, "POST", "/api/instances/workspaces/", ctx.body, planelog.admin_session(ctx))
    made = ctx.conn.execute("SELECT id, name, slug FROM workspaces WHERE id::text = %s AND deleted_at IS NULL",
                            (str(payload.get("id")),)).fetchone() if planelog.ok(status) and isinstance(payload, dict) else None
    if made:                                           # the first row of the new workspace's audit log, by the instance admin
        planelog.write(ctx, made["id"], [{"area": "workspace", "action": "workspace_created", "entity_type": "workspace",
                                          "entity_id": made["id"], "summary": f"Created the workspace \"{made['name']}\"",
                                          "after": {"name": made["name"], "slug": made["slug"]}, "actor": planelog.god_mode_caller(ctx)}])
    return status, payload


@route("GET", "/workspaces/instance", auth=False)
def instance(ctx):
    """Plane's instance information, with workspace creation shown as disabled, so that the web app offers it nowhere."""
    cookies = [(name, plane.session_cookie(ctx.cookie, name)) for name in (plane.SESSION_COOKIE, plane.ADMIN_SESSION_COOKIE)]
    headers = {"Cookie": "; ".join(f"{name}={value}" for name, value in cookies if value)} if any(v for _, v in cookies) else {}
    status, payload = plane.forward(ctx.host, "GET", "/api/instances/", None, headers)
    if status == 200 and isinstance(payload, dict) and isinstance(payload.get("config"), dict):
        payload["config"]["is_workspace_creation_disabled"] = True
    return status, payload


@route("GET", "/workspaces/limit", auth=False)
def limit(ctx):
    full, n = reached(ctx.conn)
    return {"limit": LIMIT, "reached": full, "message": reason(n) if full else None}
