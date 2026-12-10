"""The role map as plain data: levels, departments, roles and people, and everything derived
from them (who manages whom, who leads a department, what a person may do).

Pure Python on dict rows, no database and no HTTP, so it can be unit-tested on its own
(tests/test_rolemap.py). orgchart.py loads the rows and serves the results.

Nothing here looks at a name: every rule reads positions in the tree and the order of levels.
"""

PERMISSIONS = ("can_create_tickets", "can_create_projects", "can_assign", "can_reassign", "can_edit_chart")
PERMISSION_LABELS = {"can_create_tickets": "Create tickets", "can_create_projects": "Create projects", "can_assign": "Assign",
                     "can_reassign": "Reassign", "can_edit_chart": "Edit chart"}     # as the Permissions grid names them (org.html)
SCOPES = ("assign_scope", "assign_departments", "visibility_scope")
ASSIGN_SCOPES = ("own", "named", "any")
VISIBILITY_SCOPES = ("self", "own", "below", "all")
ALL_PERMISSIONS = {"can_create_tickets": True, "can_create_projects": True, "can_assign": True, "can_reassign": True,
                   "can_edit_chart": True, "assign_scope": "any", "assign_departments": [], "visibility_scope": "all"}
NO_PERMISSIONS = {"can_create_tickets": True, "can_create_projects": True, "can_assign": False, "can_reassign": False,
                  "can_edit_chart": False, "assign_scope": "own", "assign_departments": [], "visibility_scope": "self"}


class RuleError(ValueError):
    """A change that would break the role map; the message is shown to the person making it."""


class Structure:
    def __init__(self, levels, departments, roles, people, today):
        """levels, departments, roles: rows that are not retired. people: every row; who is in
        the chart today is decided here from start_date / end_date."""
        self.today = today
        self.levels = {l["id"]: l for l in levels}
        self.departments = {d["id"]: d for d in departments}
        self.roles = {r["id"]: r for r in roles}
        self.people = {p["id"]: p for p in people}
        self.active = {pid: p for pid, p in self.people.items() if self.is_active(p) and p["role_id"] in self.roles}
        self._holders = {}
        for p in sorted(self.active.values(), key=lambda p: (p["start_date"], (p["full_name"] or "").lower())):
            self._holders.setdefault(p["role_id"], []).append(p)
        self._children = {}
        for r in self.roles.values():
            if r.get("reports_to_role_id") in self.roles:
                self._children.setdefault(r["reports_to_role_id"], []).append(r)
        self._managers = None

    # ---- people in the chart ----------------------------------------------------------------
    def is_active(self, person):
        return person["start_date"] <= self.today and (person.get("end_date") is None or person["end_date"] > self.today)

    def is_upcoming(self, person):
        return person["start_date"] > self.today and person.get("end_date") is None

    def holders(self, role_id):
        return list(self._holders.get(role_id, []))

    def effective_holders(self, role_id):
        """The people who hold a role, or its acting holder while it is vacant."""
        held = self.holders(role_id)
        if held:
            return held
        role = self.roles.get(role_id)
        acting = self.active.get(role.get("acting_person_id")) if role else None
        return [acting] if acting else []

    # ---- the tree of roles ------------------------------------------------------------------
    def rank(self, role_or_level_id):
        role = self.roles.get(role_or_level_id)
        level = self.levels.get(role["level_id"] if role else role_or_level_id)
        return level["rank"] if level else None

    def children(self, role_id):
        return list(self._children.get(role_id, []))

    def roles_above(self, role_id):
        """The roles a role reports up through, nearest first. Safe against a loop in bad data."""
        out, seen = [], {role_id}
        cur = self.roles.get(role_id)
        while cur and cur.get("reports_to_role_id") in self.roles and cur["reports_to_role_id"] not in seen:
            cur = self.roles[cur["reports_to_role_id"]]
            seen.add(cur["id"])
            out.append(cur)
        return out

    def roles_below(self, role_id):
        out, stack, seen = [], [role_id], {role_id}
        while stack:
            for child in self.children(stack.pop()):
                if child["id"] not in seen:
                    seen.add(child["id"])
                    out.append(child)
                    stack.append(child["id"])
        return out

    # ---- reporting lines --------------------------------------------------------------------
    def reporting_role_id(self, person):
        """The role this person reports to: their own override, else what the role map says."""
        if person.get("reports_to_role_id") in self.roles:
            return person["reports_to_role_id"]
        role = self.roles.get(person["role_id"])
        return role.get("reports_to_role_id") if role else None

    def resolve_holder(self, role_id, exclude_id=None):
        """Who answers for a role today: a holder, else the acting holder, else whoever answers
        for the role above. This keeps everyone under a vacant role reachable."""
        seen = set()
        while role_id in self.roles and role_id not in seen:
            seen.add(role_id)
            for p in self.effective_holders(role_id):
                if p["id"] != exclude_id:
                    return p
            role_id = self.roles[role_id].get("reports_to_role_id")
        return None

    def manager_of(self, person):
        if person["id"] not in self.active:
            return None
        return self.resolve_holder(self.reporting_role_id(person), exclude_id=person["id"])

    def managers(self):
        if self._managers is None:
            self._managers = {}
            for p in self.active.values():
                m = self.manager_of(p)
                self._managers[p["id"]] = m["id"] if m else None
        return self._managers

    def reports_of(self, person_id):
        m = self.managers()
        return [self.active[pid] for pid, mid in m.items() if mid == person_id]

    def chain_above(self, person_id):
        """Managers above a person, nearest first."""
        m, out, seen = self.managers(), [], {person_id}
        cur = m.get(person_id)
        while cur and cur not in seen:
            seen.add(cur)
            out.append(self.active[cur])
            cur = m.get(cur)
        return out

    def everyone_below(self, person_id):
        out, stack, seen = [], [person_id], {person_id}
        while stack:
            for p in self.reports_of(stack.pop()):
                if p["id"] not in seen:
                    seen.add(p["id"])
                    out.append(p)
                    stack.append(p["id"])
        return out

    def legacy_class(self, person_id):
        """The three fixed classes the older pages still expect, derived from the tree: nobody above
        is an executive; someone who has reports, or whose role leads others (other roles report to
        it, or it is a department's lead role) even while those roles are vacant, is a manager."""
        if not self.managers().get(person_id):
            return "executive"
        person = self.people.get(person_id)
        leads = bool(person) and self.leads_others(person["role_id"])
        return "manager" if leads or self.reports_of(person_id) else "individual_contributor"

    # ---- departments ------------------------------------------------------------------------
    def department_of(self, person):
        role = self.roles.get(person["role_id"])
        return self.departments.get(role["department_id"]) if role else None

    def department_parent_id(self, department_id):
        """The department above: the department of the role this department's lead role reports to."""
        dept = self.departments.get(department_id)
        lead = self.roles.get(dept.get("lead_role_id")) if dept else None
        seen = set()
        while lead and lead["id"] not in seen:
            seen.add(lead["id"])
            above = self.roles.get(lead.get("reports_to_role_id"))
            if not above:
                return None
            if above["department_id"] != department_id:
                return above["department_id"] if above["department_id"] in self.departments else None
            lead = above
        return None

    def departments_below(self, department_id):
        out, stack, seen = [], [department_id], {department_id}
        parents = {d: self.department_parent_id(d) for d in self.departments}
        while stack:
            cur = stack.pop()
            for d, parent in parents.items():
                if parent == cur and d not in seen:
                    seen.add(d)
                    out.append(d)
                    stack.append(d)
        return out

    def department_path(self, department_id):
        names, seen = [], set()
        while department_id in self.departments and department_id not in seen:
            seen.add(department_id)
            names.append(self.departments[department_id]["name"])
            department_id = self.department_parent_id(department_id)
        return list(reversed(names))

    def department_lead(self, department_id):
        dept = self.departments.get(department_id)
        return self.resolve_holder(dept.get("lead_role_id")) if dept and dept.get("lead_role_id") else None

    def department_members(self, department_id):
        return [p for p in self.active.values() if self.roles[p["role_id"]]["department_id"] == department_id]

    # ---- permissions ------------------------------------------------------------------------
    def leads_others(self, role_id):
        """True when other roles report to this role, or it is a department's lead role."""
        return bool(self.children(role_id)) or any(d.get("lead_role_id") == role_id for d in self.departments.values())

    def auto_permissions(self, role_id):
        """The matrix as the role map alone implies it, used wherever neither the level nor the
        role sets a value: whoever leads others may assign and reassign in their own
        department and sees it and everything below; the top of the chart sees and assigns
        everywhere; everybody may create tickets and projects (Plane's own default for a member);
        editing the chart is never automatic."""
        role = self.roles[role_id]
        leads = self.leads_others(role_id)
        top = leads and role.get("reports_to_role_id") not in self.roles
        return {"can_create_tickets": True, "can_create_projects": True, "can_assign": leads, "can_reassign": leads, "can_edit_chart": False,
                "assign_scope": "any" if top else "own", "assign_departments": [],
                "visibility_scope": "all" if top else ("below" if leads else "self")}

    def role_permissions(self, role_id, with_sources=False):
        """What a role may do. Each value comes from the role's own override, else its level's
        setting, else what the role map implies (auto_permissions)."""
        role = self.roles.get(role_id)
        level = self.levels.get(role["level_id"]) if role else None
        if not level:
            return (dict(NO_PERMISSIONS), {}) if with_sources else dict(NO_PERMISSIONS)
        auto, out, sources = self.auto_permissions(role_id), {}, {}
        for key in PERMISSIONS + SCOPES:
            if role.get(key) is not None:
                out[key], sources[key] = role[key], "role"
            elif level.get(key) is not None:
                out[key], sources[key] = level[key], "level"
            else:
                out[key], sources[key] = auto[key], "auto"
        out["assign_departments"] = list(out.get("assign_departments") or [])
        return (out, sources) if with_sources else out

    def permissions(self, person, is_admin=False):
        if is_admin:
            return dict(ALL_PERMISSIONS)
        if not person or person["id"] not in self.active:
            return dict(NO_PERMISSIONS)
        return self.role_permissions(person["role_id"])

    def visible_department_ids(self, person, is_admin=False):
        """The departments whose queue and people this person may see. None means all."""
        perms = self.permissions(person, is_admin)
        scope = perms["visibility_scope"]
        if scope == "all":
            return None
        if not person or scope == "self":
            return []
        own = self.roles[person["role_id"]]["department_id"]
        return [own] + (self.departments_below(own) if scope == "below" else [])

    def assignable_department_ids(self, person, is_admin=False):
        """The departments whose members this person may assign tickets to. None means anywhere."""
        perms = self.permissions(person, is_admin)
        if not (perms["can_assign"] or perms["can_reassign"]):
            return []
        if perms["assign_scope"] == "any":
            return None
        own = [self.roles[person["role_id"]]["department_id"]] if person else []
        if perms["assign_scope"] == "named":
            return own + [d for d in perms["assign_departments"] if d in self.departments and d not in own]
        return own

    # ---- rules: each raises RuleError with a message for the person making the change --------
    def check_reports_to(self, role_id, level_id, reports_to_role_id):
        """A role reports to one role on a higher level, never to itself or to a role below it."""
        if reports_to_role_id is None:
            return
        above = self.roles.get(reports_to_role_id)
        if not above:
            raise RuleError("The role it reports to does not exist (or is retired)")
        if role_id is not None:
            if reports_to_role_id == role_id:
                raise RuleError("A role cannot report to itself")
            if any(r["id"] == reports_to_role_id for r in self.roles_below(role_id)):
                raise RuleError("A role cannot report to one of the roles below it")
        level = self.levels.get(level_id)
        if not level:
            raise RuleError("The level does not exist (or is retired)")
        if self.rank(above["id"]) >= level["rank"]:
            raise RuleError(f"A role may only report to a role on a higher level: \"{above['name']}\" is on level "
                            f"\"{self.levels[above['level_id']]['name']}\", which is not above \"{level['name']}\"")

    def check_level_of_role(self, role_id, level_id):
        """Changing a role's level must keep it below the role it reports to and above its reports."""
        level = self.levels.get(level_id)
        if not level:
            raise RuleError("The level does not exist (or is retired)")
        for child in self.children(role_id):
            if self.rank(child["id"]) <= level["rank"]:
                raise RuleError(f"\"{child['name']}\" reports to this role and is on level "
                                f"\"{self.levels[child['level_id']]['name']}\", which would no longer be below it")

    def check_level_order(self, ordered_level_ids):
        """Reordering the ladder must not put a role above the role it reports to."""
        if sorted(map(str, ordered_level_ids)) != sorted(map(str, self.levels)):
            raise RuleError("The new order must list every level exactly once")
        new_rank = {lid: i + 1 for i, lid in enumerate(ordered_level_ids)}
        for role in self.roles.values():
            above = self.roles.get(role.get("reports_to_role_id"))
            if above and new_rank[above["level_id"]] >= new_rank[role["level_id"]]:
                raise RuleError(f"\"{role['name']}\" reports to \"{above['name']}\"; in this order level "
                                f"\"{self.levels[above['level_id']]['name']}\" would no longer be above "
                                f"\"{self.levels[role['level_id']]['name']}\"")

    def check_retire_role(self, role_id):
        """A role can be retired only once it is vacant and nothing reports to it."""
        if self.holders(role_id):
            names = ", ".join(p["full_name"] for p in self.holders(role_id)[:3])
            raise RuleError(f"This role is still held by {names}; move them or give them an end date first")
        if any(self.is_upcoming(p) and p["role_id"] == role_id for p in self.people.values()):
            raise RuleError("Someone is due to start in this role; change their role first")
        if self.children(role_id):
            names = ", ".join(r["name"] for r in self.children(role_id)[:3])
            raise RuleError(f"Other roles still report to this role ({names}); move them under another role first")

    def check_retire_level(self, level_id):
        used = [r["name"] for r in self.roles.values() if r["level_id"] == level_id]
        if used:
            raise RuleError(f"{len(used)} role(s) are still on this level ({', '.join(used[:3])}); move them to another level first")

    def check_retire_department(self, department_id):
        used = [r["name"] for r in self.roles.values() if r["department_id"] == department_id]
        if used:
            raise RuleError(f"{len(used)} role(s) still belong to this department ({', '.join(used[:3])}); "
                            "move them, merge the department into another, or retire the roles first")

    def check_person_reports_to(self, role_id, reports_to_role_id):
        """A person's own reporting role, when it differs from the role map, must still be above them."""
        if reports_to_role_id is None:
            return
        if reports_to_role_id not in self.roles:
            raise RuleError("The role they report to does not exist (or is retired)")
        if reports_to_role_id == role_id:
            raise RuleError("A person cannot report to their own role")
        if self.rank(reports_to_role_id) >= self.rank(role_id):
            raise RuleError("A person may only report to a role on a higher level than their own")

    # ---- the review step of the add / move form ----------------------------------------------
    def preview_person(self, role_id, reports_to_role_id=None, person_id=None):
        """Where a person lands and who their manager will be, before anything is saved."""
        role = self.roles.get(role_id)
        if not role:
            raise RuleError("The role does not exist (or is retired)")
        self.check_person_reports_to(role_id, reports_to_role_id)
        default = role.get("reports_to_role_id")
        reporting = reports_to_role_id or default
        manager = self.resolve_holder(reporting, exclude_id=person_id) if reporting else None
        direct = [p for p in self.effective_holders(reporting) if p["id"] != person_id] if reporting else []
        notes = []
        if reporting and not direct:
            reporting_name = self.roles[reporting]["name"]
            notes.append(f"The role \"{reporting_name}\" is vacant, so they report to "
                         f"{manager['full_name']} ({self.roles[manager['role_id']]['name']}) until it is filled."
                         if manager else f"The role \"{reporting_name}\" is vacant and nobody above it is in the chart yet.")
        if not reporting:
            notes.append("This role reports to no one: it is the top of the chart.")
        if reports_to_role_id and reports_to_role_id != default:
            notes.append("This differs from the role map, which is kept for this person only.")
        others = [p for p in self.holders(role_id) if p["id"] != person_id]
        if others:
            notes.append(f"{len(others)} other {'person holds' if len(others) == 1 else 'people hold'} this role.")
        dept = self.departments.get(role["department_id"])
        return {
            "role": {"id": role["id"], "name": role["name"]},
            "level": {"id": role["level_id"], "name": self.levels[role["level_id"]]["name"]},
            "department": {"id": dept["id"], "name": dept["name"], "path": self.department_path(dept["id"])} if dept else None,
            "reports_to_role": {"id": reporting, "name": self.roles[reporting]["name"]} if reporting else None,
            "default_reports_to_role_id": default,
            "manager": {"id": manager["id"], "name": manager["full_name"],
                        "role": self.roles[manager["role_id"]]["name"]} if manager else None,
            "notes": notes,
        }


def parse_ladder(line):
    """'CEO > VP > AVP > Senior manager' (also →, ->, commas or one per line) into level names, top first."""
    text = line.replace("→", ">").replace("->", ">").replace("\n", ">").replace(",", ">")
    names, seen = [], set()
    for part in text.split(">"):
        name = " ".join(part.split())
        if name and name.lower() not in seen:
            seen.add(name.lower())
            names.append(name[:120])
    return names
