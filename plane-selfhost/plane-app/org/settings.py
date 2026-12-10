"""Per-workspace settings: the limits and thresholds the rules read (custom_setting, one row per key).

  GET   /org/api/settings      every setting with its value, default and meaning (any member)
  PATCH /org/api/settings      {key: value, ...}   (workspace admin, or a role that may edit the chart)

A key that has no row has its default. Other keys in custom_setting (for example return_tasks:<user>)
are internal markers of the scheduler and are not listed here.
"""

from psycopg.types.json import Jsonb

import audit
from core import ApiError, route

# key -> (default, kind, lowest, highest, label, help). For "text" lowest/highest are lengths; for
# "choice" lowest is the tuple of allowed values.
SETTINGS = {
    "level_term": ("Level", "text", 1, 30, "What a step of the ladder is called",
                   "Level, Band, Grade, or the company's own word. The org chart pages use it in their labels."),
    "open_task_limit": (10, "int", 1, 200, "Open tasks before a warning",
                        "Assigning to someone who already has this many open tasks asks for a confirmation; "
                        "taking a task from the queue is refused at this number."),
    "escalation_days": (2, "int", 0, 60, "Working days overdue before a ticket escalates",
                        "An open ticket this many working days past its deadline goes to the team lead, "
                        "and after the same again to the role above. 0 switches escalation off."),
    "archive_days": (30, "int", 0, 3650, "Days after Done before a ticket is archived",
                     "Done and Cancelled tickets are archived this many days after they closed. 0 = never."),
}


def get(conn, workspace_id, key):
    """The value of one setting (its default when it was never changed or the stored value is unusable)."""
    default, kind = SETTINGS[key][0], SETTINGS[key][1]
    row = conn.execute("SELECT value FROM custom_setting WHERE workspace_id = %s AND key = %s", (workspace_id, key)).fetchone()
    if not row:
        return default
    try:
        return clean(key, row["value"])
    except ValueError:
        return default


def clean(key, value):
    default, kind, low, high, label, _ = SETTINGS[key]
    if kind == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{label}: a whole number is needed")
        if not low <= value <= high:
            raise ValueError(f"{label}: must be between {low} and {high}")
        return value
    if kind == "text":
        if not isinstance(value, str):
            raise ValueError(f"{label}: text is needed")
        value = " ".join(value.split())
        if not low <= len(value) <= high:
            raise ValueError(f"{label}: between {low} and {high} characters")
        return value
    if kind == "choice":
        if value not in low:
            raise ValueError(f"{label}: must be one of {', '.join(low)}")
        return value
    raise ValueError(f"{label}: this setting cannot be changed")


def plural(word):
    """Band -> Bands, Class -> Classes, Category -> Categories."""
    low = word.lower()
    if low.endswith(("s", "x", "ch", "sh")):
        return word + "es"
    if low.endswith("y") and len(low) > 1 and low[-2] not in "aeiou":
        return word[:-1] + "ies"
    return word + "s"


def terms(conn, workspace_id):
    """The company's own word for a step of the ladder, for the pages: singular and plural."""
    term = get(conn, workspace_id, "level_term")
    return {"level": term, "levels": plural(term)}


def put(conn, workspace_id, key, value):
    conn.execute(
        """INSERT INTO custom_setting (workspace_id, key, value) VALUES (%s, %s, %s)
           ON CONFLICT (workspace_id, key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()""",
        (workspace_id, key, Jsonb(value)))


def all_of(conn, workspace_id):
    stored = {r["key"]: r["value"] for r in conn.execute(
        "SELECT key, value FROM custom_setting WHERE workspace_id = %s AND key = ANY(%s)", (workspace_id, list(SETTINGS))).fetchall()}
    out = []
    for key, (default, kind, low, high, label, text) in SETTINGS.items():
        value = default
        if key in stored:
            try:
                value = clean(key, stored[key])
            except ValueError:
                pass
        out.append({"key": key, "value": value, "default": default, "kind": kind, "label": label, "help": text,
                    "min": low if kind != "choice" else None, "max": high, "options": list(low) if kind == "choice" else None})
    return out


def can_edit(ctx):
    if ctx.is_admin:
        return True
    import orgchart                         # not at the top: orgchart reads settings too
    S = orgchart.structure_of(ctx)
    return bool(S.permissions(orgchart.person_of_user(S, ctx.user_id), False)["can_edit_chart"])


@route("GET", "/settings")
def list_settings(ctx):
    return {"settings": all_of(ctx.conn, ctx.ws_id), "can_edit": can_edit(ctx)}


@route("PATCH", "/settings", write=True)
def update_settings(ctx):
    if not can_edit(ctx):
        raise ApiError(403, "Only workspace admins and HR (a role that may edit the chart) change settings")
    body = ctx.body if isinstance(ctx.body, dict) else {}
    unknown = [k for k in body if k not in SETTINGS]
    if unknown:
        raise ApiError(400, f"Unknown setting: {', '.join(unknown)}")
    before = {s["key"]: s["value"] for s in all_of(ctx.conn, ctx.ws_id)}
    changed = {}
    for key, value in body.items():
        try:
            value = clean(key, value)
        except ValueError as exc:
            raise ApiError(400, str(exc))
        if value != before[key]:
            changed[key] = value
            put(ctx.conn, ctx.ws_id, key, value)
    if changed:
        audit.record(ctx, "settings", "settings_changed", "setting", None,
                     "Changed settings: " + ", ".join(f"{SETTINGS[k][4]} {before[k]} → {v}" for k, v in changed.items()),
                     before={k: before[k] for k in changed}, after=changed)
    return {"settings": all_of(ctx.conn, ctx.ws_id), "can_edit": True, "changed": list(changed)}
