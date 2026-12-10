-- Custom tables, not part of Plane. They live in Plane's own PostgreSQL database and are read and
-- written only by plane-app/org/ (the org-api service), reached through the proxy at /org/api/.
-- Idempotent: safe to run on every start. Every table is scoped to a workspace (= one company),
-- except custom_setup_invitation, which is about the instance before it has one.

-- --------------------------------------------------------------------------------------------
-- Invite first for the first account too (org/setup.py): God mode's instance setup form sends an
-- invitation to the address typed and goes on only once its link was opened. One row per email
-- sent; accepted_at when the link was opened, used_at when the account was then created.
CREATE TABLE IF NOT EXISTS custom_setup_invitation (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email        text NOT NULL,
    token        text NOT NULL UNIQUE,
    first_name   text,
    last_name    text,
    company      text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    accepted_at  timestamptz,
    used_at      timestamptz
);
CREATE INDEX IF NOT EXISTS custom_setup_invitation_email ON custom_setup_invitation (email, created_at DESC);

-- --------------------------------------------------------------------------------------------
-- Legacy: person-reports-to-person. Superseded by the role map below; kept so that an instance
-- that already has rows can be migrated once with migrate_legacy.sql. Nothing reads it any more.
CREATE TABLE IF NOT EXISTS custom_org_chart (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id    uuid NOT NULL REFERENCES workspaces (id) ON DELETE CASCADE,
    user_id         uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    manager_user_id uuid REFERENCES users (id) ON DELETE SET NULL,
    role            text NOT NULL CHECK (role IN ('executive', 'manager', 'individual_contributor')),
    title           text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT custom_org_chart_person_unique UNIQUE (workspace_id, user_id),
    CONSTRAINT custom_org_chart_not_self CHECK (manager_user_id IS DISTINCT FROM user_id)
);
CREATE INDEX IF NOT EXISTS custom_org_chart_manager_idx ON custom_org_chart (workspace_id, manager_user_id);
COMMENT ON TABLE custom_org_chart IS 'Custom (not Plane), legacy: superseded by custom_level / custom_department / custom_role / custom_person.';

-- --------------------------------------------------------------------------------------------
-- The role map. A company defines its own ladder of levels, its departments, and its roles; a
-- role reports to exactly one other role on a higher level. People hold roles. Nothing in the
-- code refers to a level, department or role by name.

-- A level is one rung of the company's ladder (CEO, VP, AVP, ... or anything else). rank 1 is the
-- top. Permissions and scopes are set here once per level; a role may override them. NULL means
-- "automatic": the value the role map itself implies (rolemap.py, auto_permissions).
CREATE TABLE IF NOT EXISTS custom_level (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id       uuid NOT NULL REFERENCES workspaces (id) ON DELETE CASCADE,
    name               text NOT NULL,
    rank               integer NOT NULL,
    can_create_tickets boolean,
    can_create_projects boolean,
    can_assign         boolean,
    can_reassign       boolean,
    can_edit_chart     boolean,
    assign_scope       text CHECK (assign_scope IN ('own', 'named', 'any')),
    assign_departments uuid[],
    visibility_scope   text CHECK (visibility_scope IN ('self', 'own', 'below', 'all')),
    retired_at         timestamptz,
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS custom_level_name_unique ON custom_level (workspace_id, lower(name)) WHERE retired_at IS NULL;
CREATE INDEX IF NOT EXISTS custom_level_rank_idx ON custom_level (workspace_id, rank);
-- 2026-12-08: the pay band of a level (salary_min, salary_max) was removed; an installation that had it loses the columns.
ALTER TABLE custom_level DROP COLUMN IF EXISTS salary_min;
ALTER TABLE custom_level DROP COLUMN IF EXISTS salary_max;
-- 2026-12-10: clock in / out was removed, and with it the "Fix shifts" permission; an installation that had it loses the columns.
ALTER TABLE custom_level DROP COLUMN IF EXISTS can_fix_shifts;
ALTER TABLE custom_level ADD COLUMN IF NOT EXISTS can_create_projects boolean;   -- 2026-12-10: "Create projects" (NULL = automatic: yes)
COMMENT ON TABLE custom_level IS 'Custom (not Plane): the company''s ladder of levels, top (rank 1) to bottom, with the default permissions of each level.';

-- A department is a named unit with one lead role. Which department sits above it is not stored:
-- it follows from the role its lead role reports to.
CREATE TABLE IF NOT EXISTS custom_department (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id   uuid NOT NULL REFERENCES workspaces (id) ON DELETE CASCADE,
    name           text NOT NULL,
    lead_role_id   uuid,
    merged_into_id uuid REFERENCES custom_department (id) ON DELETE SET NULL,
    retired_at     timestamptz,
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS custom_department_name_unique ON custom_department (workspace_id, lower(name)) WHERE retired_at IS NULL;
COMMENT ON TABLE custom_department IS 'Custom (not Plane): a department and its lead role. The parent department is derived from the role map.';

-- A role is a job title in one department, on one level, reporting to one other role. The
-- permission columns are overrides: NULL means "as the level says" (and, if the level says
-- nothing either, automatic).
CREATE TABLE IF NOT EXISTS custom_role (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id       uuid NOT NULL REFERENCES workspaces (id) ON DELETE CASCADE,
    department_id      uuid NOT NULL REFERENCES custom_department (id) ON DELETE RESTRICT,
    level_id           uuid NOT NULL REFERENCES custom_level (id) ON DELETE RESTRICT,
    name               text NOT NULL,
    reports_to_role_id uuid REFERENCES custom_role (id) ON DELETE RESTRICT,
    acting_person_id   uuid,
    can_create_tickets boolean,
    can_create_projects boolean,
    can_assign         boolean,
    can_reassign       boolean,
    can_edit_chart     boolean,
    assign_scope       text CHECK (assign_scope IN ('own', 'named', 'any')),
    assign_departments uuid[],
    visibility_scope   text CHECK (visibility_scope IN ('self', 'own', 'below', 'all')),
    retired_at         timestamptz,
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT custom_role_not_self CHECK (reports_to_role_id IS DISTINCT FROM id)
);
CREATE UNIQUE INDEX IF NOT EXISTS custom_role_name_unique ON custom_role (department_id, lower(name)) WHERE retired_at IS NULL;
CREATE INDEX IF NOT EXISTS custom_role_reports_idx ON custom_role (workspace_id, reports_to_role_id);
ALTER TABLE custom_role DROP COLUMN IF EXISTS can_fix_shifts;   -- 2026-12-10, with clock in / out (see custom_level)
ALTER TABLE custom_role ADD COLUMN IF NOT EXISTS can_create_projects boolean;    -- 2026-12-10 (see custom_level)
COMMENT ON TABLE custom_role IS 'Custom (not Plane): the role map. Each role reports to one role on a higher level; permission columns override the level.';

-- A person is an employee who holds one role. user_id is their Plane login, empty until it is
-- linked: by HR, or by itself when a login with the person's email joins the workspace. reports_to_role_id is an override and is normally NULL (the role map decides). A person is
-- in the chart from start_date until the day before end_date.
CREATE TABLE IF NOT EXISTS custom_person (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id       uuid NOT NULL REFERENCES workspaces (id) ON DELETE CASCADE,
    user_id            uuid REFERENCES users (id) ON DELETE SET NULL,
    full_name          text NOT NULL,
    email              text,
    role_id            uuid NOT NULL REFERENCES custom_role (id) ON DELETE RESTRICT,
    reports_to_role_id uuid REFERENCES custom_role (id) ON DELETE SET NULL,
    start_date         date NOT NULL DEFAULT current_date,
    end_date           date,
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT custom_person_dates CHECK (end_date IS NULL OR end_date >= start_date)
);
-- link_by_email: the login that joins the workspace with this person's email address is linked
-- to them without HR doing it (orgchart.link_logins). False once HR has unlinked a login by hand,
-- so that it is not linked straight back; true again when the person's email is changed.
ALTER TABLE custom_person ADD COLUMN IF NOT EXISTS link_by_email boolean NOT NULL DEFAULT true;
CREATE UNIQUE INDEX IF NOT EXISTS custom_person_user_unique ON custom_person (workspace_id, user_id) WHERE user_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS custom_person_role_idx ON custom_person (workspace_id, role_id);
COMMENT ON TABLE custom_person IS 'Custom (not Plane): an employee, the role they hold and (once linked) their Plane login.';

-- Every role a person has held. A row whose effective_date is still in the future and whose
-- applied_at is NULL is a pending change; it is applied on or after that date.
CREATE TABLE IF NOT EXISTS custom_person_history (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id       uuid NOT NULL REFERENCES workspaces (id) ON DELETE CASCADE,
    person_id          uuid NOT NULL REFERENCES custom_person (id) ON DELETE CASCADE,
    kind               text NOT NULL CHECK (kind IN ('join', 'move', 'leave', 'return')),
    role_id            uuid REFERENCES custom_role (id) ON DELETE SET NULL,
    reports_to_role_id uuid REFERENCES custom_role (id) ON DELETE SET NULL,
    role_name          text,
    department_name    text,
    effective_date     date NOT NULL,
    applied_at         timestamptz,
    cancelled_at       timestamptz,
    changed_by_id      uuid REFERENCES users (id) ON DELETE SET NULL,
    created_at         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS custom_person_history_person_idx ON custom_person_history (person_id, effective_date);
CREATE INDEX IF NOT EXISTS custom_person_history_pending_idx ON custom_person_history (workspace_id, effective_date) WHERE applied_at IS NULL AND cancelled_at IS NULL;
COMMENT ON TABLE custom_person_history IS 'Custom (not Plane): role history per person, including changes dated in the future that are not applied yet.';

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'custom_department_lead_role_fk') THEN
        ALTER TABLE custom_department ADD CONSTRAINT custom_department_lead_role_fk
            FOREIGN KEY (lead_role_id) REFERENCES custom_role (id) ON DELETE SET NULL;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'custom_role_acting_person_fk') THEN
        ALTER TABLE custom_role ADD CONSTRAINT custom_role_acting_person_fk
            FOREIGN KEY (acting_person_id) REFERENCES custom_person (id) ON DELETE SET NULL;
    END IF;
END $$;

-- --------------------------------------------------------------------------------------------
-- Audit trail: who changed what and when, with the values before and after.
CREATE TABLE IF NOT EXISTS custom_audit (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id  uuid NOT NULL REFERENCES workspaces (id) ON DELETE CASCADE,
    at            timestamptz NOT NULL DEFAULT clock_timestamp(),
    actor_user_id uuid REFERENCES users (id) ON DELETE SET NULL,
    actor_name    text,
    area          text NOT NULL CHECK (area IN ('chart', 'tickets', 'shifts', 'settings', 'workspace', 'project')),
    action        text NOT NULL,
    entity_type   text NOT NULL,
    entity_id     uuid,
    summary       text NOT NULL,
    before        jsonb,
    after         jsonb
);
-- Wall-clock time, not transaction time: several rows written by one request keep their order.
ALTER TABLE custom_audit ALTER COLUMN at SET DEFAULT clock_timestamp();
-- The areas 'workspace' and 'project' (planelog.py: Plane's settings pages) came later. 'shifts' is
-- no longer written (clock in / out was removed on 2026-12-10) and stays allowed for the rows written before.
ALTER TABLE custom_audit DROP CONSTRAINT IF EXISTS custom_audit_area_check;
ALTER TABLE custom_audit ADD CONSTRAINT custom_audit_area_check
    CHECK (area IN ('chart', 'tickets', 'shifts', 'settings', 'workspace', 'project'));
CREATE INDEX IF NOT EXISTS custom_audit_at_idx ON custom_audit (workspace_id, at DESC);
CREATE INDEX IF NOT EXISTS custom_audit_entity_idx ON custom_audit (entity_id);
COMMENT ON TABLE custom_audit IS 'Custom (not Plane): audit trail of chart, ticket and settings changes made through org-api, and of what is changed on Plane''s workspace and project settings pages.';

-- Per-workspace settings (limits and thresholds), one row per key.
CREATE TABLE IF NOT EXISTS custom_setting (
    workspace_id uuid NOT NULL REFERENCES workspaces (id) ON DELETE CASCADE,
    key          text NOT NULL,
    value        jsonb NOT NULL,
    updated_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, key)
);
COMMENT ON TABLE custom_setting IS 'Custom (not Plane): per-workspace settings read by org-api.';

-- --------------------------------------------------------------------------------------------
-- Tasks. A task itself is a Plane work item in the Tasks project (identifier TSK); these tables
-- hold what Plane has no field for.

-- A task type: its default team and priority, how many working days it should take, and the type
-- that follows it in a chain (the next task is created when a task of this type is done).
CREATE TABLE IF NOT EXISTS custom_task_type (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id          uuid NOT NULL REFERENCES workspaces (id) ON DELETE CASCADE,
    name                  text NOT NULL,
    description           text,
    default_department_id uuid REFERENCES custom_department (id) ON DELETE SET NULL,
    default_priority      text NOT NULL DEFAULT 'medium' CHECK (default_priority IN ('urgent', 'high', 'medium', 'low', 'none')),
    turnaround_days       integer CHECK (turnaround_days BETWEEN 0 AND 365),
    next_type_id          uuid REFERENCES custom_task_type (id) ON DELETE SET NULL,
    recurrence            text NOT NULL DEFAULT 'none' CHECK (recurrence IN ('none', 'weekly', 'monthly')),
    label_id              uuid,                 -- the Plane label that mirrors the type in Plane's own lists
    retired_at            timestamptz,
    created_at            timestamptz NOT NULL DEFAULT now(),
    updated_at            timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT custom_task_type_not_self CHECK (next_type_id IS DISTINCT FROM id)
);
CREATE UNIQUE INDEX IF NOT EXISTS custom_task_type_name_unique ON custom_task_type (workspace_id, lower(name)) WHERE retired_at IS NULL;
COMMENT ON TABLE custom_task_type IS 'Custom (not Plane): task types with default team, priority, turnaround in working days and the next type in the chain.';

-- An intake template: a form (or another system) that opens a parent record and its first task(s).
CREATE TABLE IF NOT EXISTS custom_intake_template (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id   uuid NOT NULL REFERENCES workspaces (id) ON DELETE CASCADE,
    name           text NOT NULL,
    description    text,
    title_pattern  text NOT NULL,                    -- e.g. 'Claim {reference}: {customer}'
    fields         jsonb NOT NULL DEFAULT '[]',      -- [{key, label, required}]
    first_type_ids uuid[] NOT NULL DEFAULT '{}',     -- the task types the intake starts with
    key_hash       text,                             -- SHA-256 of the key another system sends; the key itself is not stored
    key_hint       text,                             -- its last four characters, to tell keys apart
    retired_at     timestamptz,
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS custom_intake_template_name_unique ON custom_intake_template (workspace_id, lower(name)) WHERE retired_at IS NULL;
COMMENT ON TABLE custom_intake_template IS 'Custom (not Plane): intake templates that open a parent record and its first tasks, from a form or another system.';

-- One row per work item of the Tasks project.
CREATE TABLE IF NOT EXISTS custom_task (
    issue_id               uuid PRIMARY KEY REFERENCES issues (id) ON DELETE CASCADE,
    workspace_id           uuid NOT NULL REFERENCES workspaces (id) ON DELETE CASCADE,
    project_id             uuid NOT NULL,
    type_id                uuid REFERENCES custom_task_type (id) ON DELETE SET NULL,
    department_id          uuid REFERENCES custom_department (id) ON DELETE SET NULL,   -- the team; stays with the task
    origin                 text CHECK (origin IN ('person', 'intake', 'chain', 'recurring', 'system', 'plane')),
    is_parent              boolean NOT NULL DEFAULT false,   -- a parent record (a claim, a case), not a task to do
    template_id            uuid REFERENCES custom_intake_template (id) ON DELETE SET NULL,
    intake_data            jsonb,
    previous_issue_id      uuid,                             -- the task whose completion created this one
    next_issue_id          uuid,                             -- the task created when this one was done
    moved_at               timestamptz,                      -- the owner moved to another department; waits for the old lead
    moved_from_user_id     uuid,
    moved_to_department_id uuid,
    escalation_level       integer NOT NULL DEFAULT 0,
    escalated_at           timestamptz,
    created_at             timestamptz NOT NULL DEFAULT now(),
    updated_at             timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS custom_task_department_idx ON custom_task (workspace_id, department_id);
CREATE INDEX IF NOT EXISTS custom_task_type_idx ON custom_task (type_id);
COMMENT ON TABLE custom_task IS 'Custom (not Plane): per work item of the Tasks project: type, team, origin, chain links, moved marker.';

-- Plane activity rows the scheduler has already acted on (rules.py re-reads a sliding window).
CREATE TABLE IF NOT EXISTS custom_processed_activity (
    activity_id  uuid PRIMARY KEY,
    processed_at timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE custom_processed_activity IS 'Custom (not Plane): ids of issue_activities rows already handled by the org-api scheduler.';

-- --------------------------------------------------------------------------------------------
-- 2026-12-10: clock in / out was removed. Its table of managers' clock-out corrections goes with it.
DROP TABLE IF EXISTS custom_shift_fix;

-- --------------------------------------------------------------------------------------------
-- Views and notifications.

-- A person's saved ticket filter (the hash parameters of /tasks), optionally pinned to the home page.
CREATE TABLE IF NOT EXISTS custom_saved_filter (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id uuid NOT NULL REFERENCES workspaces (id) ON DELETE CASCADE,
    user_id      uuid NOT NULL,
    name         text NOT NULL,
    filter       jsonb NOT NULL DEFAULT '{}'::jsonb,
    pinned       boolean NOT NULL DEFAULT false,
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS custom_saved_filter_name_unique ON custom_saved_filter (workspace_id, user_id, lower(name));
COMMENT ON TABLE custom_saved_filter IS 'Custom (not Plane): a person''s saved ticket filters; pinned ones show on the home page.';

-- The in-app inbox. dedupe_key makes each event tell a person once (e.g. overdue:<issue>:<deadline>).
CREATE TABLE IF NOT EXISTS custom_notification (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id uuid NOT NULL REFERENCES workspaces (id) ON DELETE CASCADE,
    user_id      uuid NOT NULL,
    kind         text NOT NULL,
    title        text NOT NULL,
    body         text,
    issue_id     uuid,
    link         text,
    dedupe_key   text NOT NULL,
    channel      text NOT NULL DEFAULT 'in_app',
    created_at   timestamptz NOT NULL DEFAULT clock_timestamp(),
    read_at      timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS custom_notification_dedupe ON custom_notification (workspace_id, user_id, dedupe_key);
CREATE INDEX IF NOT EXISTS custom_notification_inbox_idx ON custom_notification (workspace_id, user_id, created_at DESC);
COMMENT ON TABLE custom_notification IS 'Custom (not Plane): the in-app inbox written by org-api (assigned, reassigned, due tomorrow, overdue, mentioned, done, manager changed, escalation, new in my team''s queue).';

-- How each person wants to be told: in_app, email or both (email is stored, not sent yet), and which kinds are switched off.
CREATE TABLE IF NOT EXISTS custom_notification_pref (
    workspace_id uuid NOT NULL REFERENCES workspaces (id) ON DELETE CASCADE,
    user_id      uuid NOT NULL,
    channel      text NOT NULL DEFAULT 'in_app' CHECK (channel IN ('in_app', 'email', 'both')),
    muted        jsonb NOT NULL DEFAULT '[]'::jsonb,
    updated_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, user_id)
);
COMMENT ON TABLE custom_notification_pref IS 'Custom (not Plane): notification channel per person (in_app, email, both) and the kinds they switched off.';

-- Who each person's manager was when the scheduler last looked, to tell people when it changes.
CREATE TABLE IF NOT EXISTS custom_manager_snapshot (
    workspace_id      uuid NOT NULL REFERENCES workspaces (id) ON DELETE CASCADE,
    person_id         uuid NOT NULL,
    manager_person_id uuid,
    PRIMARY KEY (workspace_id, person_id)
);
COMMENT ON TABLE custom_manager_snapshot IS 'Custom (not Plane): each person''s derived manager at the scheduler''s last look, for the "my manager changed" notification.';

-- A work item template of one project (Plane Community Edition has none): what a new work item starts
-- with, and the fields it must carry. Managed under "Templates" in Plane's project settings
-- (static/worktemplates.html); applied in Plane's create form by static/apps.js. A field's value is
-- written into the work item's description as a "Label: value" line, under a "Template: <name>" line,
-- and org-api refuses a new work item of the project that misses a required one, or whose assignee breaks
-- the template's assignee rule (templates.py).
CREATE TABLE IF NOT EXISTS custom_work_item_template (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id     uuid NOT NULL REFERENCES workspaces (id) ON DELETE CASCADE,
    project_id       uuid NOT NULL REFERENCES projects (id) ON DELETE CASCADE,
    name             text NOT NULL,
    about            text,                              -- what it is for, shown in the picker
    is_default       boolean NOT NULL DEFAULT false,    -- picked for every new work item of the project
    title            text,                              -- the title to start with; {Field label} is replaced by that field's value
    description_html text,                              -- the description to start with (cleaned to a few tags)
    state_id         uuid,
    priority         text CHECK (priority IN ('urgent', 'high', 'medium', 'low', 'none')),
    label_ids        uuid[] NOT NULL DEFAULT '{}',
    assignee_ids     uuid[] NOT NULL DEFAULT '{}',
    assignee_required boolean NOT NULL DEFAULT false,   -- a new work item must have an assignee
    assignee_role_ids uuid[] NOT NULL DEFAULT '{}',     -- custom_role ids: only their holders may be assigned (empty: anyone)
    fields           jsonb NOT NULL DEFAULT '[]',       -- [{key, label, type: text|number|date|choice, required, options}]
    created_by       uuid,
    updated_by       uuid,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    deleted_at       timestamptz
);
-- Added after the table was first created: who may be assigned to a new work item from the template.
ALTER TABLE custom_work_item_template ADD COLUMN IF NOT EXISTS assignee_required boolean NOT NULL DEFAULT false;
ALTER TABLE custom_work_item_template ADD COLUMN IF NOT EXISTS assignee_role_ids uuid[] NOT NULL DEFAULT '{}';
CREATE UNIQUE INDEX IF NOT EXISTS custom_work_item_template_name_unique ON custom_work_item_template (project_id, lower(name)) WHERE deleted_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS custom_work_item_template_one_default ON custom_work_item_template (project_id) WHERE is_default AND deleted_at IS NULL;
COMMENT ON TABLE custom_work_item_template IS 'Custom (not Plane): work item templates of a project (title, description, state, priority, labels, assignees) and the fields a new work item must carry.';

-- --------------------------------------------------------------------------------------------
-- Notion sync (org/notion.py, org/notionhook.py). The work items themselves are Plane's, in the
-- Notion Tasks project (identifier NOTION), each with external_source 'notion' and the page id.

-- A Notion database linked to a workspace's project: its pages are kept in step by the webhook.
-- Made (or moved to another project) by notion-import.sh.
CREATE TABLE IF NOT EXISTS custom_notion_link (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id   uuid NOT NULL REFERENCES workspaces (id) ON DELETE CASCADE,
    project_id     uuid NOT NULL REFERENCES projects (id) ON DELETE CASCADE,
    database_id    uuid,                                -- Notion's database (the page's parent database_id)
    data_source_id uuid NOT NULL UNIQUE,                -- its data source (the page's parent data_source_id)
    name           text,                                -- the database's name in Notion, for the status
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE custom_notion_link IS 'Custom (not Plane): a Notion database whose pages the Notion webhook keeps as work items of a project.';

-- The webhook subscription's secret, one row. Notion sends the verification token once, when the
-- subscription is made; it is taken only while accept_token_until is ahead (notion-webhook.sh start
-- opens an hour), and every later event is signed with it (X-Notion-Signature).
CREATE TABLE IF NOT EXISTS custom_notion_webhook (
    id                 integer PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    verification_token text,
    token_received_at  timestamptz,
    accept_token_until timestamptz,
    updated_at         timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE custom_notion_webhook IS 'Custom (not Plane): the Notion webhook''s verification token (the key of its signatures) and the window in which a new one is taken.';

-- Every event Notion sent, and what was done with it. Notion retries an event it was not answered
-- 200 for, with the same id: a second copy is not kept. Events of one page are handled together.
CREATE TABLE IF NOT EXISTS custom_notion_event (
    id          uuid PRIMARY KEY,                       -- Notion's event id
    type        text NOT NULL,                          -- page.created, page.properties_updated, …, plane.work_item_updated
    page_id     uuid,                                   -- the page it is about (none for other entities)
    received_at timestamptz NOT NULL DEFAULT now(),
    attempts    integer NOT NULL DEFAULT 0,
    next_try_at timestamptz NOT NULL DEFAULT now(),
    done_at     timestamptz,                            -- handled (or given up on after five tries)
    result      text,                                   -- "made NOTION-3", "updated …", "deleted …", "sent … to Notion: …", "ignored: …", "failed"
    error       text                                    -- the reason of the last failed try
);
-- Added with the way back to Notion: who made a Notion event (its authors: the integration's bot when the
-- change came from Plane), and, for a change made in Plane (type plane.work_item_updated), the fields it set.
ALTER TABLE custom_notion_event ADD COLUMN IF NOT EXISTS authors text[];
ALTER TABLE custom_notion_event ADD COLUMN IF NOT EXISTS fields text[];
CREATE INDEX IF NOT EXISTS custom_notion_event_todo_idx ON custom_notion_event (next_try_at) WHERE done_at IS NULL;
CREATE INDEX IF NOT EXISTS custom_notion_event_received_idx ON custom_notion_event (received_at DESC);
COMMENT ON TABLE custom_notion_event IS 'Custom (not Plane): the events the Notion webhook received, and the changes made in Plane to send to Notion, and what was done with each.';
