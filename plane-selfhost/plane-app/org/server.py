#!/usr/bin/env python3
"""org-api: the custom API behind the company apps, served through Plane's proxy at /org/api/*.

Runs as the `org-api` compose service (Plane's backend image, which has psycopg). It keeps its own
tables (`custom_*`, see schema.sql) in Plane's Postgres and reads Plane's tables next to them.
Callers are identified by forwarding their Plane session cookie to Plane's `/api/users/me/`.

This file is the HTTP layer only: it authenticates the caller, resolves the workspace, opens one
transaction per request and dispatches to the handler registered for the path. The endpoints
themselves are in the modules imported below; each module's docstring lists its routes.

  GET /org/api/health        liveness, no sign-in needed
  POST /org/api/notion/webhook   Notion's webhook, no sign-in: signed by Notion (notionhook.py)
  everything else            ?workspace=<slug> (defaults to the caller's first workspace)
"""

import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

import psycopg

import core
from core import ApiError, Ctx, connect, dumps

import home  # noqa: F401  (registers its routes)
import invitations  # noqa: F401  (registers its routes)
import members  # noqa: F401  (registers its routes)
import notify  # noqa: F401  (registers its routes)
import notionhook
import orgchart  # noqa: F401  (registers its routes)
import planelog  # noqa: F401  (registers its routes)
import rules
import settings  # noqa: F401  (registers its routes)
import setup  # noqa: F401  (registers its routes)
import signup  # noqa: F401  (registers its routes)
import surveyor  # noqa: F401  (registers its routes)
import tasks  # noqa: F401  (registers its routes)
import templates  # noqa: F401  (registers its routes)
import tickets  # noqa: F401  (registers its routes)
import workspaces  # noqa: F401  (registers its routes)
import wssettings  # noqa: F401  (registers its routes)

PLANE_API_URL = os.environ.get("PLANE_API_URL", "http://api:8000").rstrip("/")
PORT = int(os.environ.get("PORT", "8080"))
AUTH_CACHE_SECONDS = 30
HERE = os.path.dirname(os.path.abspath(__file__))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("org")


def ensure_schema():
    with open(os.path.join(HERE, "schema.sql"), encoding="utf-8") as fh:
        ddl = fh.read()
    with connect() as conn:
        conn.execute(ddl)


# --------------------------------------------------------------------------- Plane auth

_auth_cache, _auth_lock = {}, threading.Lock()


def plane_user(cookie, host):
    if not cookie:
        return None
    now = time.time()
    with _auth_lock:
        hit = _auth_cache.get(cookie)
        if hit and hit[0] > now:
            return hit[1]
    headers = {"Cookie": cookie, "Accept": "application/json"}
    if host:
        headers["Host"] = host
    req = urlrequest.Request(PLANE_API_URL + "/api/users/me/", headers=headers)
    try:
        with urlrequest.urlopen(req, timeout=5) as resp:
            user = json.load(resp)
    except urlerror.HTTPError as exc:
        if exc.code in (401, 403):
            user = None
        else:
            raise
    with _auth_lock:
        if len(_auth_cache) > 1000:
            _auth_cache.clear()
        _auth_cache[cookie] = (now + AUTH_CACHE_SECONDS, user)
    return user


# --------------------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "plane-org/2.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        log.info("%s " + fmt, self.client_address[0], *args)

    def send_json(self, code, payload):
        if code == 204:                    # handed on from Plane (invitations.py): "No Content" carries no body
            self.send_response(code)
            self.send_header("Cache-Control", "no-store")
            return self.end_headers()
        body = dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_raw(self, answer):
        """A handler's core.Raw as it is (setup.py: Plane's redirect, with its cookies)."""
        self.send_response(answer.status)
        for name, value in answer.headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(answer.body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if answer.body:
            self.wfile.write(answer.body)

    def read_body(self):
        """Consume the body before answering: the proxy reuses upstream connections."""
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            self.send_json(411, {"error": "Content-Length required"})
            return None
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > 1048576:
            self.close_connection = True
            self.send_json(413 if length > 0 else 400, {"error": "bad Content-Length"})
            return None
        return self.rfile.read(length) if length else b""

    def same_origin(self):
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        return origin.split("://", 1)[-1].lower() == (self.headers.get("Host") or "").lower()

    def require_user(self):
        try:
            user = plane_user(self.headers.get("Cookie"), self.headers.get("Host"))
        except Exception as exc:
            log.error("auth lookup failed: %s", exc)
            self.send_json(502, {"error": "Could not reach Plane to verify your session"})
            return None
        if not user:
            self.send_json(401, {"error": "Sign in to Plane first"})
            return None
        return user

    def dispatch(self, method):
        url = urlparse.urlsplit(self.path)
        path = url.path.rstrip("/") or "/"
        raw = self.read_body()
        if raw is None:
            return
        if path == "/org/api/health" and method == "GET":
            return self.send_json(200, {"ok": True})
        match = handler = flags = None
        known_path = False
        for m, regex, fn, fl in core.ROUTES:
            found = regex.match(path)
            if found:
                known_path = True
                if m == method:
                    match, handler, flags = found, fn, fl
                    break
        if not handler:
            return self.send_json(405 if known_path else 404, {"error": "method not allowed" if known_path else "not found"})
        if method != "GET" and not self.same_origin():
            return self.send_json(403, {"error": "origin not allowed"})
        query = {k: v[0] for k, v in urlparse.parse_qs(url.query).items()}
        body = {}
        if raw and not flags.get("raw"):
            try:
                body = json.loads(raw.decode("utf-8"))
                if not isinstance(body, dict):
                    raise ValueError
            except (ValueError, UnicodeDecodeError):
                return self.send_json(400, {"error": "body must be a JSON object"})
        user = None
        if flags["auth"]:
            user = self.require_user()
            if not user:
                return
        try:
            with connect() as conn:
                ws = role = None
                if flags["auth"]:
                    slug = query.get("workspace")
                    ws = core.workspace_by_slug(conn, slug) if slug else core.first_workspace_of(conn, user["id"])
                    if not ws:
                        return self.send_json(404, {"error": f"No workspace '{slug}'" if slug else "Your account is not in any workspace yet"})
                    m = core.membership(conn, ws["id"], user["id"])
                    if not m:
                        return self.send_json(403, {"error": f"You are not a member of the {ws['name']} workspace"})
                    role = m["role"]
                ctx = Ctx(conn, user, ws, role, query, body, match.groupdict(),
                          cookie=self.headers.get("Cookie"), host=self.headers.get("Host"), headers=self.headers,
                          raw=raw if flags.get("raw") else b"")
                try:
                    result = handler(ctx)
                except ApiError as exc:
                    conn.rollback()
                    return self.send_json(exc.code, {"error": exc.message, **exc.extra})
                conn.commit()
                if isinstance(result, core.Raw):
                    return self.send_raw(result)
                code, payload = result if isinstance(result, tuple) else (200, result)
                return self.send_json(code, payload)
        except psycopg.Error as exc:
            log.exception("database error on %s %s", method, path)
            return self.send_json(500, {"error": "Database error: " + str(exc).splitlines()[0]})
        except Exception as exc:  # noqa: BLE001  (the service must answer, whatever went wrong)
            log.exception("unhandled error on %s %s", method, path)
            return self.send_json(500, {"error": f"Internal error: {type(exc).__name__}"})

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def do_PATCH(self):
        self.dispatch("PATCH")

    def do_PUT(self):
        self.dispatch("PUT")

    def do_DELETE(self):
        self.dispatch("DELETE")


def serve():
    for attempt in range(60):
        try:
            ensure_schema()
            break
        except psycopg.OperationalError as exc:
            log.warning("database not ready (%s); retrying", exc)
            time.sleep(2)
        except psycopg.errors.UndefinedTable as exc:
            # Plane's own tables are created by the migrator on a first start; wait for it.
            log.warning("Plane's schema is not migrated yet (%s); retrying", str(exc).splitlines()[0])
            time.sleep(3)
    else:
        raise SystemExit("could not prepare the database")
    rules.start()
    notionhook.start()
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    log.info("org-api listening on :%d, plane=%s, %d routes", PORT, PLANE_API_URL, len(core.ROUTES))
    httpd.serve_forever()


if __name__ == "__main__":
    serve()
