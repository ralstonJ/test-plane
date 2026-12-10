"""Shared plumbing for the org-api modules: the route table, the request context, errors, the
database connection and a few lookups on Plane's own tables.

Every module (orgchart, audit, ...) registers its endpoints with @route; server.py dispatches.
"""

import json
import os
import re
import uuid
from datetime import date, datetime, time as dtime
from decimal import Decimal

import psycopg
from psycopg.rows import dict_row

DSN = "host={} port={} dbname={} user={} password={}".format(
    os.environ.get("PGHOST", "plane-db"), os.environ.get("POSTGRES_PORT", "5432"),
    os.environ.get("PGDATABASE") or os.environ.get("POSTGRES_DB", "plane"),
    os.environ.get("POSTGRES_USER", "plane"), os.environ.get("POSTGRES_PASSWORD", "plane"))
ADMIN_ROLE = 20          # Plane's workspace_members.role for a workspace admin
# SQL: is {user} (a column or a %s placeholder) an instance admin, the account that set the instance up (/god-mode/)?
INSTANCE_ADMIN = "EXISTS (SELECT 1 FROM instance_admins ia WHERE ia.user_id = {user} AND ia.deleted_at IS NULL)"
SETTINGS_LOCKED = "WORKSPACE_SETTINGS_INSTANCE_ADMIN_ONLY"   # error_code of a change only the instance admin may make (wssettings.py)
UUID_RE = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"


class ApiError(Exception):
    """Raised by a handler; the dispatcher turns it into {"error": message} with this status."""

    def __init__(self, code, message, **extra):
        super().__init__(message)
        self.code, self.message, self.extra = code, message, extra


class Raw:
    """A handler's answer that is not JSON: a status, headers and bytes, written as they are
    (setup.py hands God mode's form and Plane's redirect through)."""

    def __init__(self, status, headers=(), body=b""):
        self.status, self.headers, self.body = status, list(headers), body


def connect():
    return psycopg.connect(DSN, row_factory=dict_row)


def jsonable(value):
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [jsonable(v) for v in value]
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (datetime, date, dtime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


def dumps(value):
    return json.dumps(jsonable(value))


# --------------------------------------------------------------------------- routes

ROUTES = []


def route(method, pattern, write=False, auth=True, raw=False):
    """Register a handler. `pattern` is a path under /org/api with {name} placeholders for UUIDs,
    e.g. "/roles/{id}". Handlers take a Ctx and return a JSON-able payload (or (status, payload)),
    or a Raw. With raw=True the body is not parsed as JSON: it is on ctx.raw as it came."""
    regex = re.compile("^/org/api" + re.sub(r"\{(\w+)\}", lambda m: f"(?P<{m.group(1)}>{UUID_RE})", pattern) + "$")

    def register(fn):
        ROUTES.append((method, regex, fn, {"write": write, "auth": auth, "raw": raw}))
        return fn
    return register


class Ctx:
    """One request: who is calling, in which workspace, with what input."""

    def __init__(self, conn, user, ws, member_role, query, body, params, cookie=None, host=None, headers=None, raw=b""):
        self.conn, self.user, self.ws, self.member_role = conn, user, ws, member_role
        self.query, self.body, self.params = query, body, params
        self.cookie, self.host, self.headers = cookie, host, headers or {}
        self.raw = raw                      # the body as it came, for a raw route (setup.py)
        self._today = None
        self._instance_admin = None

    @property
    def user_id(self):
        return uuid.UUID(str(self.user["id"])) if self.user else None

    @property
    def is_admin(self):
        return self.member_role == ADMIN_ROLE

    @property
    def is_instance_admin(self):
        if self._instance_admin is None:
            self._instance_admin = is_instance_admin(self.conn, self.user_id)
        return self._instance_admin

    def require_instance_admin(self, what):
        """The workspace settings are the instance admin's alone (wssettings.py): a change made there by
        anybody else is refused with "Only the instance admin can <what>." and Plane never sees it."""
        if not self.is_instance_admin:
            raise ApiError(403, f"Only the instance admin can {what}.", error_code=SETTINGS_LOCKED)

    @property
    def ws_id(self):
        return self.ws["id"]

    @property
    def tz(self):
        """The caller's IANA time zone (?tz=), checked against Postgres' own list; UTC otherwise."""
        name = self.query.get("tz") or "UTC"
        ok = self.conn.execute("SELECT 1 FROM pg_timezone_names WHERE name = %s", (name,)).fetchone()
        return name if ok else "UTC"

    @property
    def today(self):
        if self._today is None:
            self._today = self.conn.execute("SELECT (now() AT TIME ZONE %s)::date AS d", (self.tz,)).fetchone()["d"]
        return self._today

    def uuid_param(self, name="id"):
        return uuid.UUID(self.params[name])


# --------------------------------------------------------------------------- input helpers

def as_uuid(value, field, required=False):
    if value in (None, ""):
        if required:
            raise ApiError(400, f"{field} is required")
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        raise ApiError(400, f"{field} must be a UUID")


def as_text(value, field, required=False, limit=255):
    text = (value or "").strip() if isinstance(value, str) or value is None else None
    if text is None:
        raise ApiError(400, f"{field} must be text")
    if required and not text:
        raise ApiError(400, f"{field} is required")
    if len(text) > limit:
        raise ApiError(400, f"{field} is longer than {limit} characters")
    return text or None


def as_date(value, field, required=False):
    if value in (None, ""):
        if required:
            raise ApiError(400, f"{field} is required")
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        raise ApiError(400, f"{field} must be a date (YYYY-MM-DD)")


def as_bool(value, field):
    if not isinstance(value, bool):
        raise ApiError(400, f"{field} must be true or false")
    return value


# --------------------------------------------------------------------------- Plane lookups (read-only SQL)

def workspace_by_slug(conn, slug):
    return conn.execute("SELECT id, slug, name FROM workspaces WHERE slug = %s AND deleted_at IS NULL", (slug,)).fetchone()


def first_workspace_of(conn, user_id):
    """Used when a caller gives no ?workspace=: their oldest workspace membership."""
    return conn.execute(
        """SELECT w.id, w.slug, w.name FROM workspace_members wm JOIN workspaces w ON w.id = wm.workspace_id
            WHERE wm.member_id = %s AND wm.is_active AND wm.deleted_at IS NULL AND w.deleted_at IS NULL
            ORDER BY wm.created_at LIMIT 1""", (user_id,)).fetchone()


def is_instance_admin(conn, user_id):
    return bool(user_id) and conn.execute(f"SELECT {INSTANCE_ADMIN.format(user='%s')} AS yes", (user_id,)).fetchone()["yes"]


def api_key_user(conn, key, workspace_id):
    """The user a public-API key (X-Api-Key) belongs to, when Plane would accept it for this workspace; else None."""
    if not key:
        return None
    row = conn.execute(
        """SELECT user_id FROM api_tokens WHERE token = %s AND is_active AND deleted_at IS NULL
              AND (expired_at IS NULL OR expired_at > now()) AND (workspace_id IS NULL OR workspace_id = %s)""",
        (key, workspace_id)).fetchone()
    return row["user_id"] if row else None


def membership(conn, workspace_id, user_id):
    return conn.execute(
        "SELECT role FROM workspace_members WHERE workspace_id = %s AND member_id = %s AND is_active AND deleted_at IS NULL",
        (workspace_id, user_id)).fetchone()


def member_rows(conn, workspace_id):
    """Active, human members of the workspace (Plane's own bot users are left out)."""
    return conn.execute(
        """SELECT u.id AS user_id, u.display_name, u.first_name, u.last_name, u.email, wm.role AS workspace_role
             FROM workspace_members wm JOIN users u ON u.id = wm.member_id
            WHERE wm.workspace_id = %s AND wm.is_active AND wm.deleted_at IS NULL AND NOT u.is_bot AND u.is_active
            ORDER BY lower(u.display_name)""", (workspace_id,)).fetchall()


def project_by_identifier(conn, workspace_id, identifier):
    return conn.execute(
        """SELECT id, name, identifier FROM projects
            WHERE workspace_id = %s AND identifier = %s AND deleted_at IS NULL AND archived_at IS NULL""",
        (workspace_id, identifier)).fetchone()


def person_name(row):
    return row.get("display_name") or " ".join(x for x in (row.get("first_name"), row.get("last_name")) if x) or str(row.get("user_id"))
