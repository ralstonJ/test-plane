"""Workspace settings: the instance admin's alone.

Plane opens its workspace settings (/<slug>/settings/...: General, Members, Billing & Plans,
Exports, Webhooks) to every workspace admin. The company rule: only the instance admin (the account
that set the instance up, /god-mode/) opens them and changes anything there; nobody else,
workspace admins included. Plane has no setting for this, so it is held in two places:

  - apps.js takes the way in away from everybody else: the "Settings" and "Invite members"
    buttons of Plane's workspace menu, and any other link to those pages, are hidden, and an
    address of one of them opened anyway goes to the workspace's home with "Only the instance
    admin can open the workspace settings." It asks here first (GET .../access below).
  - org-api refuses the changes those pages make, from whoever sends them, before Plane sees them:
    403 "Only the instance admin can <what>." with error_code WORKSPACE_SETTINGS_INSTANCE_ADMIN_ONLY
    (core.Ctx.require_instance_admin).
      General   the workspace's name, size, time zone (planelog.py), its logo (planelog.py: only an
                asset of type WORKSPACE_LOGO; the same request saves every other picture), deleting
                the workspace (here)
      Members   inviting, changing or withdrawing an invitation (planelog.py), sending one again
                (invitations.py), changing a member's role and removing a member (members.py)
      Exports   starting an export (here)
      Webhooks  adding, changing and deleting one, regenerating its secret key (here)
      and the public API's invitations (X-Api-Key, here), which would be a way round the Members page.

Reading (GET) stays Plane's: the member list feeds every assignee picker. Leaving a workspace is
not a setting and stays open to every member but the instance admin (members.py). Project settings
(/<slug>/settings/projects/...) are not workspace settings: they stay as Plane has them.

  GET               /org/api/workspace-settings/access?workspace=<slug>      {"instance_admin", "message"}, for apps.js
  DELETE            /org/api/workspace-settings/workspace?workspace=<slug>   was DELETE /api/workspaces/<slug>/
  POST              /org/api/workspace-settings/export?workspace=<slug>      was POST /api/workspaces/<slug>/export-issues/
  POST/PATCH/DELETE /org/api/workspace-settings/webhooks?workspace=<slug>&webhook=<id>&regenerate=regenerate
                                                                             was /api/workspaces/<slug>/webhooks/[<id>/[regenerate/]]
  POST/PATCH/PUT/DELETE /org/api/workspace-settings/api-invitations?workspace=<slug>&invitation=<id>
                                                                             was /api/v1/workspaces/<slug>/invitations/[<id>/]

The instance admin's requests are handed on to Plane as they came, with their session cookie (or
API key), and Plane's status and body go back unchanged; Plane still decides everything else.
"""

from urllib.parse import quote

import core
import plane
import planelog
from core import SETTINGS_LOCKED, ApiError, as_uuid, route

OPEN_LOCKED = "Only the instance admin can open the workspace settings."


@route("GET", "/workspace-settings/access")
def access(ctx):
    """Whether the caller may open this workspace's settings pages (apps.js hides them otherwise)."""
    return {"instance_admin": ctx.is_instance_admin, "message": None if ctx.is_instance_admin else OPEN_LOCKED}


def hand_on(ctx, method, rest):
    body = None if method == "DELETE" else ctx.body
    return plane.forward(ctx.host, method, planelog.workspace_path(ctx, rest), body, planelog.session(ctx))


@route("DELETE", "/workspace-settings/workspace", write=True)
def delete_workspace(ctx):
    ctx.require_instance_admin("delete the workspace")
    return hand_on(ctx, "DELETE", "")


@route("POST", "/workspace-settings/export", write=True)
def export(ctx):
    ctx.require_instance_admin("export the workspace's work items")
    return hand_on(ctx, "POST", "export-issues/")


def webhooks(method):
    def handler(ctx):
        hook = as_uuid(ctx.query.get("webhook"), "webhook")
        regenerate = ctx.query.get("regenerate") == "regenerate"
        if regenerate:
            what = "regenerate a webhook's secret key"
        else:
            what = {"POST": "add a webhook", "PATCH": "change a webhook", "DELETE": "delete a webhook"}[method]
        ctx.require_instance_admin(what)
        rest = "webhooks/" + (f"{hook}/" if hook else "") + ("regenerate/" if regenerate else "")
        return hand_on(ctx, method, rest)
    return handler


for _method in ("POST", "PATCH", "DELETE"):
    route(_method, "/workspace-settings/webhooks", write=True)(webhooks(_method))


def api_invitations(method):
    """The public API: no session, an API key. A key Plane would accept for this workspace is refused
    unless it is the instance admin's; anything else goes on to Plane, which answers it (401, 404, ...)."""
    def handler(ctx):
        slug = ctx.query.get("workspace") or ""
        invitation = as_uuid(ctx.query.get("invitation"), "invitation")
        key = ctx.headers.get("X-Api-Key") or ""
        ws = core.workspace_by_slug(ctx.conn, slug) if slug else None
        user_id = core.api_key_user(ctx.conn, key, ws["id"]) if ws else None
        if user_id and not core.is_instance_admin(ctx.conn, user_id):
            what = {"POST": "invite people to the workspace", "DELETE": "withdraw an invitation"}.get(method, "change an invitation")
            raise ApiError(403, f"Only the instance admin can {what}.", error_code=SETTINGS_LOCKED)
        path = f"/api/v1/workspaces/{quote(slug, safe='')}/invitations/" + (f"{invitation}/" if invitation else "")
        body = None if method == "DELETE" else ctx.body
        return plane.forward(ctx.host, method, path, body, {"X-Api-Key": key} if key else {})
    return handler


for _method in ("POST", "PATCH", "PUT", "DELETE"):
    route(_method, "/workspace-settings/api-invitations", write=True, auth=False)(api_invitations(_method))
