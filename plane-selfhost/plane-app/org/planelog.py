"""What is done on Plane's own settings pages, written to the audit log.

Plane keeps a history of work items, but none of its settings: who renamed the workspace, invited
somebody, changed a role, removed a member, made a project public or archived it leaves no trace.
The company rule: what is changed under workspace settings (General, Members) and under project
settings (General, Members) is in the audit log (custom_audit, shown under Admin → Audit log), in
the areas "workspace" and "project".

Plane writes those changes itself, so the proxy (Caddyfile) sends the requests of those pages here
instead of to Plane. Each is handled the same way: read what the workspace or the project looks
like in Plane's tables, hand the request on to Plane as it came, and when Plane answers 2xx read
it again and write one audit row per difference, with the caller as the actor. A request Plane
refuses, or one that changes nothing, writes nothing. Plane's status and body go back unchanged.

  PATCH, PUT          /org/api/plane/workspace                     was /api/workspaces/<slug>/
  PATCH, DELETE       /org/api/plane/workspace/asset?asset=<id>    was /api/assets/v2/workspaces/<slug>/<id>/
                                                                   (the workspace logo and a project's cover picture are saved by this request)
  POST                /org/api/plane/invitations                   was /api/workspaces/<slug>/invitations/
  PATCH, DELETE       /org/api/plane/invitations/one?invitation=   was /api/workspaces/<slug>/invitations/<id>/
  PATCH, PUT, DELETE  /org/api/plane/project?project=<id>          was /api/workspaces/<slug>/projects/<id>/
  POST, DELETE        /org/api/plane/project/archive?project=      was /api/workspaces/<slug>/projects/<id>/archive/
  POST                /org/api/plane/project/members?project=      was /api/workspaces/<slug>/projects/<id>/members/
  PATCH, DELETE       /org/api/plane/project/members/one?project=&member=<id>   was …/members/<id>/
  POST                /org/api/plane/project/members/leave?project=             was …/members/leave/
  POST                /org/api/plane/projects                      was /api/workspaces/<slug>/projects/      (not logged;
  POST                /org/api/plane/projects/api                  was /api/v1/workspaces/<slug>/projects/    the org chart's
                                                                   "Create projects" is checked first: see the end of this file)

The workspace's own requests are the instance admin's alone (wssettings.py): the workspace, its
invitations, and the asset request when the asset is the workspace logo are refused for anybody else
before Plane is called. A project's settings stay as Plane has them.

All take ?workspace=<slug>. The requests other modules already stand in front of are logged from
there with workspace(): a member's role, removal and leaving (members.py), sending an invitation
again and accepting or declining one (invitations.py), creating a workspace (workspaces.py).

The difference is taken between two reads, so a change somebody else makes to the same workspace
or project in the moment between them is written under this caller's name. Not logged: deleting
the workspace (its audit rows go with it), creating a project (which only passes through here, to be
refused for a role that may not create projects), and what org-api itself changes in Plane (those have
their own audit rows).
"""

from urllib.parse import quote

import audit
import core
import plane
from core import ApiError, as_uuid, person_name, route

ROLES = {20: "Admin", 15: "Member", 5: "Guest"}
NETWORKS = {0: "Private", 2: "Public"}
TEXT_LIMIT = 80


def role_name(role):
    return ROLES.get(role, f"role {role}")


def quoted(value):
    text = " ".join(str(value or "").split())
    return f"\"{text[:TEXT_LIMIT]}{'…' if len(text) > TEXT_LIMIT else ''}\"" if text else "(empty)"


def names_of(conn, user_ids):
    ids = [i for i in set(user_ids) if i]
    if not ids:
        return {}
    rows = conn.execute("SELECT id, display_name, first_name, last_name, email FROM users WHERE id = ANY(%s)", (ids,)).fetchall()
    return {r["id"]: person_name({**r, "user_id": r["email"]}) for r in rows}


def caller(ctx):
    """Who is calling: (user id, name). The session is asked for it, once, on the endpoints that take no sign-in."""
    if getattr(ctx, "_caller", None) is None:
        ctx._caller = _caller(ctx)
    return ctx._caller


def _caller(ctx):
    user = ctx.user
    if not user and plane.session_cookie(ctx.cookie):
        status, payload = plane.forward(ctx.host, "GET", "/api/users/me/", None, session(ctx))
        user = payload if status == 200 and isinstance(payload, dict) else None
    return _named(ctx, user)


def god_mode_caller(ctx):
    """Who is calling from God mode: (user id, name) of the instance admin, asked of Plane with God mode's
    own session cookie (GET /api/instances/admins/me/). The browser's web app session, if it has one
    too, may be another account, so it is not asked."""
    status, payload = plane.forward(ctx.host, "GET", "/api/instances/admins/me/", None, admin_session(ctx))
    return _named(ctx, payload if status == 200 and isinstance(payload, dict) else None)


def _named(ctx, user):
    if not user or not user.get("id"):
        return None, None
    row = ctx.conn.execute("SELECT id, display_name, first_name, last_name, email FROM users WHERE id = %s", (str(user["id"]),)).fetchone()
    return (row["id"], person_name({**row, "user_id": row["email"]})) if row else (None, None)


def session(ctx):
    sid = plane.session_cookie(ctx.cookie)
    if not sid:
        raise ApiError(401, "Your Plane session has ended; sign in again")
    return {"Cookie": f"{plane.SESSION_COOKIE}={sid}"}


def admin_session(ctx):
    """God mode's session cookie alone, for Plane's /api/instances/… endpoints (workspaces.py)."""
    sid = plane.admin_session_cookie(ctx.cookie)
    if not sid:
        raise ApiError(401, "Your God mode session has ended; sign in to God mode again")
    return {"Cookie": f"{plane.ADMIN_SESSION_COOKIE}={sid}"}


def write(ctx, workspace_id, entries):
    """One audit row per entry. An entry may name its own actor (the person who accepted an invitation)."""
    if not entries:
        return
    actor = None
    for e in entries:
        if "actor" not in e and actor is None:
            actor = caller(ctx)
        actor_id, actor_name = e.get("actor") or actor
        audit.record_for(ctx.conn, workspace_id, actor_id, actor_name or "Someone", e["area"], e["action"], e["entity_type"],
                         e.get("entity_id"), e["summary"], e.get("before"), e.get("after"))


def ok(status):
    return isinstance(status, int) and 200 <= status < 300


# --------------------------------------------------------------------------- the workspace

WORKSPACE_FIELDS = (("name", "name"), ("slug", "URL"), ("organization_size", "company size"), ("timezone", "time zone"))


def workspace_state(conn, workspace_id):
    return {
        "row": conn.execute("SELECT id, name, slug, organization_size, timezone, logo, logo_asset_id FROM workspaces WHERE id = %s",
                            (workspace_id,)).fetchone(),
        "members": {r["member_id"]: r for r in conn.execute(
            "SELECT member_id, role, is_active FROM workspace_members WHERE workspace_id = %s AND deleted_at IS NULL", (workspace_id,)).fetchall()},
        "invitations": {r["id"]: r for r in conn.execute(
            "SELECT id, lower(email) AS email, role, accepted, responded_at FROM workspace_member_invites WHERE workspace_id = %s AND deleted_at IS NULL",
            (workspace_id,)).fetchall()},
        "covers": {r["id"]: r for r in conn.execute(
            "SELECT id, name, identifier, cover_image, cover_image_asset_id FROM projects WHERE workspace_id = %s AND deleted_at IS NULL",
            (workspace_id,)).fetchall()},
    }


def picture(was, now):
    return "added" if not was else "removed" if not now else "changed"


def workspace_changes(conn, before, after, actor_id=None):
    """The audit entries for what differs between two workspace_state() reads."""
    entries = []

    def entry(action, entity_type, entity_id, summary, was=None, now=None, **more):
        entries.append({"area": "workspace", "action": action, "entity_type": entity_type, "entity_id": entity_id,
                        "summary": summary, "before": was, "after": now, **more})

    # ---- General: the workspace's own details
    b, a = before["row"], after["row"]
    if b and a:
        what, was, now = [], {}, {}
        for col, label in WORKSPACE_FIELDS:
            if b[col] != a[col]:
                what.append(f"{label} {quoted(b[col])} → {quoted(a[col])}")
                was[col], now[col] = b[col], a[col]
        if (b["logo_asset_id"], b["logo"] or "") != (a["logo_asset_id"], a["logo"] or ""):
            what.append("logo " + picture(b["logo_asset_id"] or b["logo"], a["logo_asset_id"] or a["logo"]))
        if what:
            entry("workspace_changed", "workspace", a["id"], "Workspace settings: " + "; ".join(what), was or None, now or None)

    # ---- Members: who is in, with which role
    bm, am = before["members"], after["members"]
    active = lambda m: bool(m and m["is_active"])
    joined = [u for u in am if active(am[u]) and not active(bm.get(u))]
    gone = [u for u in bm if active(bm[u]) and not active(am.get(u))]
    moved = [u for u in am if active(am[u]) and active(bm.get(u)) and am[u]["role"] != bm[u]["role"]]
    names = names_of(conn, [*joined, *gone, *moved])
    emails = {}
    if joined:
        emails = {r["id"]: r["email"].lower() for r in conn.execute("SELECT id, email FROM users WHERE id = ANY(%s)", (joined,)).fetchall()}
    name = lambda u: names.get(u) or "a member"

    # ---- Members: invitations
    bi, ai = before["invitations"], after["invitations"]
    sent = {i: ai[i] for i in ai if i not in bi}
    withdrawn = {i: bi[i] for i in bi if i not in ai}
    accepted_emails = set()
    for u in joined:
        invitation = next((i for i in withdrawn.values() if i["email"] == emails.get(u)), None)
        role = role_name(am[u]["role"])
        if invitation:
            accepted_emails.add(invitation["email"])
            entry("member_joined", "member", u, f"Accepted the invitation and joined the workspace as {role}",
                  None, {"email": invitation["email"], "role": role}, actor=(u, name(u)))
        else:
            entry("member_joined", "member", u, f"{name(u)} joined the workspace as {role}", None, {"role": role})
    for u in gone:
        role = role_name(bm[u]["role"])
        if actor_id is not None and u == actor_id:
            entry("member_left", "member", u, f"Left the workspace (was {role})", {"role": role})
        else:
            entry("member_removed", "member", u, f"Removed {name(u)} from the workspace (was {role})", {"role": role})
    for u in moved:
        was, now = role_name(bm[u]["role"]), role_name(am[u]["role"])
        entry("member_role_changed", "member", u, f"Changed the workspace role of {name(u)} from {was} to {now}", {"role": was}, {"role": now})

    for i, new in sent.items():
        old = next((w for w in withdrawn.values() if w["email"] == new["email"]), None)
        role = role_name(new["role"])
        if old:
            changed = "" if old["role"] == new["role"] else f", was {role_name(old['role'])}"
            entry("invitation_resent", "invitation", i, f"Sent the invitation of {new['email']} again ({role}{changed})",
                  None, {"email": new["email"], "role": role})
        else:
            entry("invitation_sent", "invitation", i, f"Invited {new['email']} as {role}", None, {"email": new["email"], "role": role})
    resent = {new["email"] for new in sent.values()}
    for i, old in withdrawn.items():
        if old["email"] not in resent and old["email"] not in accepted_emails:
            entry("invitation_removed", "invitation", i, f"Removed the invitation of {old['email']} ({role_name(old['role'])})",
                  {"email": old["email"], "role": role_name(old["role"])})
    for i in ai:
        if i not in bi:
            continue
        old, new = bi[i], ai[i]
        if old["role"] != new["role"]:
            was, now = role_name(old["role"]), role_name(new["role"])
            entry("invitation_changed", "invitation", i, f"Changed the invitation of {new['email']} from {was} to {now}",
                  {"email": new["email"], "role": was}, {"email": new["email"], "role": now})
        if old["responded_at"] is None and new["responded_at"] is not None:
            done = "accepted" if new["accepted"] else "declined"
            entry(f"invitation_{done}", "invitation", i, f"{new['email']} {done} the invitation ({role_name(new['role'])})",
                  None, {"email": new["email"], "role": role_name(new["role"])})

    # ---- a project's cover picture, saved through the workspace's asset request
    for pid, new in after["covers"].items():
        old = before["covers"].get(pid)
        if old and (old["cover_image_asset_id"], old["cover_image"] or "") != (new["cover_image_asset_id"], new["cover_image"] or ""):
            how = picture(old["cover_image_asset_id"] or old["cover_image"], new["cover_image_asset_id"] or new["cover_image"])
            entries.append({"area": "project", "action": "project_changed", "entity_type": "project", "entity_id": pid,
                            "summary": f"Project {new['identifier']} {quoted(new['name'])}: cover image {how}"})
    return entries


def workspace(ctx, workspace_id, call):
    """Run `call` (which hands a request on to Plane and returns Plane's (status, payload)) and
    log what it changed in this workspace. Used by every module that stands in front of a request
    of the workspace's settings pages."""
    before = workspace_state(ctx.conn, workspace_id)
    status, payload = call()
    if ok(status):
        after = workspace_state(ctx.conn, workspace_id)
        if after != before:
            write(ctx, workspace_id, workspace_changes(ctx.conn, before, after, ctx.user_id or caller(ctx)[0]))
    return status, payload


def workspace_path(ctx, rest=""):
    return f"/api/workspaces/{quote(ctx.ws['slug'], safe='')}/{rest}"


def hand_on(ctx, method, path, body=None):
    return plane.forward(ctx.host, method, path, body, session(ctx))


def body_of(ctx, method):
    return None if method == "DELETE" else ctx.body


def workspace_request(method, path, guard=None):
    """A route that hands `method` on to path(ctx) under /api/workspaces/<slug>/ and logs the workspace's changes.
    guard(ctx), when given, runs first and refuses what the caller may not do (wssettings.py)."""
    def handler(ctx):
        if guard:
            guard(ctx)
        target = path(ctx)
        return workspace(ctx, ctx.ws_id, lambda: hand_on(ctx, method, target, body_of(ctx, method)))
    return handler


def only_instance_admin(what):
    """A guard: the workspace settings are the instance admin's alone (wssettings.py)."""
    return lambda ctx: ctx.require_instance_admin(what)


def logo_guard(ctx):
    """The asset request saves every picture of the workspace (a work item's image, a project's cover, ...);
    only the workspace logo is a workspace setting, so only an asset of that type is the instance admin's."""
    asset = as_uuid(ctx.query.get("asset"), "asset", required=True)
    row = ctx.conn.execute("SELECT entity_type FROM file_assets WHERE id = %s AND workspace_id = %s", (asset, ctx.ws_id)).fetchone()
    if row and row["entity_type"] == "WORKSPACE_LOGO":
        ctx.require_instance_admin("change the workspace logo")


for _method in ("PATCH", "PUT"):
    route(_method, "/plane/workspace", write=True)(workspace_request(
        _method, lambda ctx: workspace_path(ctx), only_instance_admin("change the workspace settings")))
route("POST", "/plane/invitations", write=True)(workspace_request(
    "POST", lambda ctx: workspace_path(ctx, "invitations/"), only_instance_admin("invite people to the workspace")))
for _method, _what in (("PATCH", "change an invitation"), ("DELETE", "withdraw an invitation")):
    route(_method, "/plane/invitations/one", write=True)(workspace_request(
        _method, lambda ctx: workspace_path(ctx, f"invitations/{as_uuid(ctx.query.get('invitation'), 'invitation', required=True)}/"),
        only_instance_admin(_what)))
for _method in ("PATCH", "DELETE"):
    route(_method, "/plane/workspace/asset", write=True)(workspace_request(
        _method, lambda ctx: f"/api/assets/v2/workspaces/{quote(ctx.ws['slug'], safe='')}/{as_uuid(ctx.query.get('asset'), 'asset', required=True)}/",
        logo_guard))


# --------------------------------------------------------------------------- a project

# (column, what the summary calls it, kind). The General page saves the first group, the Members
# page the second; the rest is saved by the same request from the project's other settings pages.
PROJECT_FIELDS = (
    ("name", "name", "text"), ("identifier", "project ID", "text"), ("description", "description", "text"),
    ("network", "access", "network"), ("timezone", "time zone", "text"),
    ("logo_props", "icon", "picture"), ("emoji", "icon", "picture"), ("icon_prop", "icon", "picture"),
    ("cover_image", "cover image", "picture"), ("cover_image_asset_id", "cover image", "picture"),
    ("project_lead_id", "project lead", "person"), ("default_assignee_id", "default assignee", "person"),
    ("guest_view_all_features", "guests see all work items", "switch"),
    ("cycle_view", "Cycles", "switch"), ("module_view", "Modules", "switch"), ("issue_views_view", "Views", "switch"),
    ("page_view", "Pages", "switch"), ("intake_view", "Intake", "switch"), ("is_time_tracking_enabled", "Time tracking", "switch"),
    ("is_issue_type_enabled", "Work item types", "switch"),
    ("archive_in", "auto-archive after months", "number"), ("close_in", "auto-close after months", "number"),
    ("default_state_id", "state of auto-closed work items", "state"), ("estimate_id", "estimates", "picture"),
)


def project_state(conn, workspace_id, project_id):
    cols = ", ".join(col for col, _, _ in PROJECT_FIELDS)
    row = conn.execute(f"SELECT id, archived_at, deleted_at, {cols} FROM projects WHERE id = %s AND workspace_id = %s",
                       (project_id, workspace_id)).fetchone()
    members = {r["member_id"]: r for r in conn.execute(
        "SELECT member_id, role, is_active FROM project_members WHERE project_id = %s AND workspace_id = %s AND deleted_at IS NULL",
        (project_id, workspace_id)).fetchall()}
    return {"row": row, "members": members}


def project_changes(conn, before, after, actor_id=None):
    """The audit entries for what differs between two project_state() reads."""
    b, a = before["row"], after["row"]
    if not b:
        return []
    entries = []
    title = f"project {b['identifier']} {quoted(b['name'])}"

    def entry(action, entity_type, entity_id, summary, was=None, now=None):
        entries.append({"area": "project", "action": action, "entity_type": entity_type, "entity_id": entity_id,
                        "summary": summary, "before": was, "after": now})

    if not a or (a["deleted_at"] and not b["deleted_at"]):
        entry("project_deleted", "project", b["id"], f"Deleted {title}", {"name": b["name"], "identifier": b["identifier"]})
        return entries
    if a["archived_at"] and not b["archived_at"]:
        entry("project_archived", "project", b["id"], f"Archived {title}")
    if b["archived_at"] and not a["archived_at"]:
        entry("project_restored", "project", b["id"], f"Restored {title} from the archive")

    # ---- General (and the switches the project's other settings pages save with the same request)
    people = names_of(conn, [x[c] for x in (b, a) for c in ("project_lead_id", "default_assignee_id")])
    states = [x["default_state_id"] for x in (b, a) if x["default_state_id"]]
    state_names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM states WHERE id = ANY(%s)", (states,)).fetchall()} if states else {}
    what, was, now, said = [], {}, {}, set()
    for col, label, kind in PROJECT_FIELDS:
        old, new = b[col], a[col]
        if (old or None) == (new or None) and kind != "switch" or old == new:
            continue
        if kind == "picture":
            if label not in said:
                group = [c for c, l, _ in PROJECT_FIELDS if l == label]
                what.append(f"{label} {picture(any(b[c] for c in group), any(a[c] for c in group))}")
                said.add(label)
            continue
        if kind == "text":
            text = f"{quoted(old)} → {quoted(new)}"
        elif kind == "network":
            text = f"{NETWORKS.get(old, old)} → {NETWORKS.get(new, new)}"
            old, new = NETWORKS.get(old, old), NETWORKS.get(new, new)
        elif kind == "switch":
            text = f"{'on' if old else 'off'} → {'on' if new else 'off'}"
        elif kind == "person":
            text = f"{people.get(old) or 'nobody'} → {people.get(new) or 'nobody'}"
        elif kind == "state":
            text = f"{state_names.get(old) or 'none'} → {state_names.get(new) or 'none'}"
        else:
            text = f"{old if old is not None else 'none'} → {new if new is not None else 'none'}"
        what.append(f"{label} {text}")
        was[col], now[col] = old, new
    if what:
        entry("project_changed", "project", b["id"], f"{title[0].upper()}{title[1:]}: " + "; ".join(what), was or None, now or None)

    # ---- Members
    bm, am = before["members"], after["members"]
    active = lambda m: bool(m and m["is_active"])
    joined = [u for u in am if active(am[u]) and not active(bm.get(u))]
    gone = [u for u in bm if active(bm[u]) and not active(am.get(u))]
    moved = [u for u in am if active(am[u]) and active(bm.get(u)) and am[u]["role"] != bm[u]["role"]]
    names = names_of(conn, [*joined, *gone, *moved])
    name = lambda u: names.get(u) or "a member"
    for u in joined:
        role = role_name(am[u]["role"])
        entry("project_member_added", "project_member", u, f"Added {name(u)} to {title} as {role}", None, {"role": role})
    for u in gone:
        role = role_name(bm[u]["role"])
        if actor_id is not None and u == actor_id:
            entry("project_member_left", "project_member", u, f"Left {title} (was {role})", {"role": role})
        else:
            entry("project_member_removed", "project_member", u, f"Removed {name(u)} from {title} (was {role})", {"role": role})
    for u in moved:
        old, new = role_name(bm[u]["role"]), role_name(am[u]["role"])
        entry("project_member_role_changed", "project_member", u, f"Changed the role of {name(u)} in {title} from {old} to {new}",
              {"role": old}, {"role": new})
    return entries


def project_request(method, rest):
    """A route that hands `method` on to /api/workspaces/<slug>/projects/<id>/<rest> and logs the project's changes."""
    def handler(ctx):
        project_id = as_uuid(ctx.query.get("project"), "project", required=True)
        target = workspace_path(ctx, f"projects/{project_id}/{rest(ctx)}")
        before = project_state(ctx.conn, ctx.ws_id, project_id)
        status, payload = hand_on(ctx, method, target, body_of(ctx, method) or None if method == "POST" else body_of(ctx, method))
        if ok(status):
            write(ctx, ctx.ws_id, project_changes(ctx.conn, before, project_state(ctx.conn, ctx.ws_id, project_id), ctx.user_id))
        return status, payload
    return handler


for _method in ("PATCH", "PUT", "DELETE"):
    route(_method, "/plane/project", write=True)(project_request(_method, lambda ctx: ""))
for _method in ("POST", "DELETE"):
    route(_method, "/plane/project/archive", write=True)(project_request(_method, lambda ctx: "archive/"))
route("POST", "/plane/project/members", write=True)(project_request("POST", lambda ctx: "members/"))
route("POST", "/plane/project/members/leave", write=True)(project_request("POST", lambda ctx: "members/leave/"))
for _method in ("PATCH", "DELETE"):
    route(_method, "/plane/project/members/one", write=True)(project_request(
        _method, lambda ctx: f"members/{as_uuid(ctx.query.get('member'), 'member', required=True)}/"))


# --------------------------------------------------------------------------- creating a project
# The org chart's "Create projects" (can_create_projects) set to No for a role, or for its level, means its
# holders create no project: Plane's two ways of creating one come here first and are refused before Plane is
# called (orgchart.refusal; a workspace admin, and a login not in the chart today, always may). Anything else
# goes on to Plane as it came. static/apps.js hides Plane's "Add project" buttons from such a person.

PROJECT_REFUSED = "ROLE_MAY_NOT_CREATE_PROJECT"


def refuse_if_role_may_not_create_project(conn, workspace_id, user_id, is_admin):
    import orgchart                                     # here: orgchart is large and imports much
    import templates
    key, what = orgchart.CREATE_KINDS["projects"]
    reason = orgchart.refusal(conn, workspace_id, templates.workspace_today(conn, workspace_id), user_id, is_admin, key, what)
    if reason:
        raise ApiError(403, "Project not created: y" + reason[1:], error_code=PROJECT_REFUSED)


@route("POST", "/plane/projects", write=True)
def create_project(ctx):
    """The web app's "Create project" (was POST /api/workspaces/<slug>/projects/). Not logged."""
    refuse_if_role_may_not_create_project(ctx.conn, ctx.ws_id, ctx.user_id, ctx.is_admin)
    return hand_on(ctx, "POST", workspace_path(ctx, "projects/"), ctx.body)


@route("POST", "/plane/projects/api", write=True, auth=False)
def create_project_api(ctx):
    """The public API's (was POST /api/v1/workspaces/<slug>/projects/, with X-Api-Key): only a key Plane would take
    for this workspace, of a member of it, is held to the rule; anything else goes on to Plane, which answers it."""
    slug = ctx.query.get("workspace") or ""
    key = ctx.headers.get("X-Api-Key") or ""
    ws = core.workspace_by_slug(ctx.conn, slug) if slug else None
    if ws and key:
        user_id = core.api_key_user(ctx.conn, key, ws["id"])
        member = core.membership(ctx.conn, ws["id"], user_id) if user_id else None
        if member:
            refuse_if_role_may_not_create_project(ctx.conn, ws["id"], user_id, member["role"] == core.ADMIN_ROLE)
    headers = {"X-Api-Key": key} if key else {}
    return plane.forward(ctx.host, "POST", f"/api/v1/workspaces/{quote(slug, safe='')}/projects/", ctx.body, headers)
