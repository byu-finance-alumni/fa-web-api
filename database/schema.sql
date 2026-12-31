-- =============================================================================
-- Finance Alumni Database — PostgreSQL Schema
-- Source of truth for the schema. Maintained by hand (the original dbdiagram.io
-- ERD PDF was removed once it fell out of date).
--
-- Conventions:
--   * bigint identity surrogate primary keys
--   * created_at / updated_at default to now()
--   * Foreign keys named fk_<table>_<column>
--   * source_id references are provenance pointers and are nullable
--   * alumni_id / user_id ownership references are NOT NULL where the row
--     cannot exist without its parent
--
-- ROW-LEVEL SECURITY IS NOT DECLARED HERE. Every table in `public` must run with
-- deny-all RLS; that is applied by ./rls_lockdown.sql, which sweeps whatever is
-- actually in the database rather than reading this file. Keeping the two apart
-- means a table missing from this snapshot still gets locked down (#424).
-- =============================================================================

BEGIN;

-- -----------------------------------------------------------------------------
-- Migration bookkeeping
-- -----------------------------------------------------------------------------

-- Created by ./migrate.sh's own bootstrap statement before it
-- applies anything, NOT by this file or by any migration — it has to exist
-- before the first migration can be recorded. Documented here anyway (#424):
-- being invisible to every schema file is exactly how it ended up as the one
-- table in the database running without RLS. One row per applied migration
-- filename; no data, no FKs, never read by the application.
CREATE TABLE IF NOT EXISTS schema_migrations (
    filename   text PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
);

-- -----------------------------------------------------------------------------
-- Identity & access control
-- -----------------------------------------------------------------------------

CREATE TABLE users (
    user_id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    auth_user_id    uuid UNIQUE NOT NULL,
    first_name      varchar(100),
    last_name       varchar(100),
    email           varchar(255) NOT NULL UNIQUE,
    active          boolean NOT NULL DEFAULT true,
    auth_provider   varchar(50),
    last_login_at   timestamptz,
    -- Force a password change on next login. Set true on account creation (temp
    -- password) or a super_admin password reset; cleared by the user themselves
    -- via POST /auth/password/change. See app/api/routes/auth.py.
    must_change_password boolean NOT NULL DEFAULT false,
    -- Hard account lock after too many failed logins (see login_attempts and
    -- app/services/login_lockout.py). Cleared by a super_admin password reset.
    locked_at       timestamptz,
    locked_reason   text,
    -- Single active session per account (#147): the Supabase session_id of the
    -- MOST RECENT sign-in. A newer login overwrites it, so any earlier device's
    -- session no longer matches and is rejected (forced logout) on the backend.
    -- NULL until the user's first sign-in after this feature shipped.
    active_session_id  text,
    -- Last authenticated request made by that session (#684). Written by the
    -- auth resolver, throttled to one write a minute. NULL means NOT YET
    -- STAMPED and is treated as fresh -- never as idle, or the first request
    -- after deploy would sign out every session that predates the column.
    -- Unused: the 24h server-side idle expiry it fed was removed (#684).
    session_last_seen_at timestamptz,
    active_session_at  timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);

-- Rolling failed-login counter driving the pre-login cooldown. One row per
-- (lowercased email, source address), so a cooldown only affects sign-ins from
-- the address its failures were reported for; ip_address is '' when no usable
-- address was forwarded. Intentionally NOT a FK to users so the cooldown path
-- works for non-existent emails too and cannot be used to enumerate accounts.
CREATE TABLE login_attempts (
    email_lc        text NOT NULL,
    ip_address      text NOT NULL DEFAULT '',
    failed_count    int NOT NULL DEFAULT 0,
    first_failed_at timestamptz,
    last_failed_at  timestamptz,
    cooldown_until  timestamptz,
    updated_at      timestamptz NOT NULL DEFAULT now(),
    -- email_lc must already be lowercased by the writer (#176). See
    -- migrations/2026-07-03_fleet_audit_constraints_indexes.sql.
    CONSTRAINT ck_login_attempts_email_lc_lower CHECK (email_lc = lower(email_lc)),
    CONSTRAINT login_attempts_pkey PRIMARY KEY (email_lc, ip_address)
);

-- Login history (security log). One row per successful sign-in, written by
-- POST /auth/login (which also stamps users.last_login_at). Kept separate from
-- audit_logs: sign-in events are a security log, not the record-change audit
-- trail. email is snapshotted and user_id is ON DELETE SET NULL so the history
-- survives a later user deletion with attribution intact.
CREATE TABLE login_events (
    login_event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id        bigint,
    email          varchar(255) NOT NULL,
    occurred_at    timestamptz NOT NULL DEFAULT now(),
    -- Client IP + approximate (IP-based) location captured by the Next.js login
    -- action from the incoming request (x-forwarded-for + Vercel geo headers).
    -- Nullable: absent in local dev / on logins recorded before this was added.
    ip_address     varchar(64),
    city           varchar(128),
    region         varchar(128),
    country        varchar(64),
    CONSTRAINT fk_login_events_user_id FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE SET NULL
);
CREATE INDEX idx_login_events_occurred_at ON login_events (occurred_at DESC);
CREATE INDEX idx_login_events_user_id ON login_events (user_id);
CREATE INDEX idx_login_events_email ON login_events (email);
-- Retention: a pg_cron job ('purge-login-events-90d') deletes rows older than
-- 90 days daily — IP + location are personal data and shouldn't be kept forever.
-- See migration 2026-06-18_login_events_retention.sql.

-- Per-attempt FAILED-login security log (the counterpart to login_events). One
-- row per failed sign-in, written by POST /auth/login/record on a failure, so an
-- engineer can see who failed, when, and from what IP. Separate from
-- login_attempts (the rolling counter that drives cooldown/lock). email is the
-- attempted address, snapshotted; intentionally NOT a FK to users because a
-- failure may be for an email with no account (a probe). See migration
-- 2026-07-16_add_login_failures.sql.
CREATE TABLE login_failures (
    login_failure_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    email            varchar(255) NOT NULL,
    occurred_at      timestamptz NOT NULL DEFAULT now(),
    ip_address       varchar(64),
    city             varchar(128),
    region           varchar(128),
    country          varchar(64),
    reason           varchar(64)
);
CREATE INDEX idx_login_failures_occurred_at ON login_failures (occurred_at DESC);
-- The abuse detector aggregates over ONE source inside a 15-minute window (#456);
-- the time-only index above would make that a scan of every source in the window.
CREATE INDEX idx_login_failures_ip_occurred ON login_failures (ip_address, occurred_at DESC);

CREATE TABLE roles (
    role_id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    role_name        varchar(100) NOT NULL UNIQUE,
    role_description text,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE user_roles (
    user_role_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id      bigint NOT NULL,
    role_id      bigint NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_user_roles_user_id FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE CASCADE,
    CONSTRAINT fk_user_roles_role_id FOREIGN KEY (role_id) REFERENCES roles (role_id) ON DELETE CASCADE,
    CONSTRAINT uq_user_roles UNIQUE (user_id, role_id)
);

-- Editable permission config (#164): which capabilities each role holds. A row's
-- presence grants the capability; capability codes are defined in code
-- (app/core/capabilities.py). Seeded from the historical guard mapping; the
-- engineer edits it via the permission editor. See migration
-- 2026-06-26_role_capabilities.
CREATE TABLE role_capabilities (
    role_capability_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    role_id            bigint NOT NULL,
    capability_code    varchar(100) NOT NULL,
    created_at         timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_role_capabilities_role_id FOREIGN KEY (role_id) REFERENCES roles (role_id) ON DELETE CASCADE,
    CONSTRAINT uq_role_capabilities UNIQUE (role_id, capability_code)
);

-- -----------------------------------------------------------------------------
-- Data provenance / imports
-- -----------------------------------------------------------------------------

CREATE TABLE data_sources (
    source_id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_name        varchar(255) NOT NULL,
    source_type        varchar(100),
    source_description text,
    imported_at        timestamptz,
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE import_batches (
    import_batch_id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    imported_by_user_id     bigint,
    source_id               bigint,
    import_file_name        varchar(255),
    imported_at             timestamptz NOT NULL DEFAULT now(),
    total_rows              int,
    created_count           int,
    updated_count           int,
    skipped_count           int,
    duplicate_warning_count int,
    import_notes            text,
    CONSTRAINT fk_import_batches_user_id FOREIGN KEY (imported_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL,
    CONSTRAINT fk_import_batches_source_id FOREIGN KEY (source_id) REFERENCES data_sources (source_id) ON DELETE SET NULL
);

-- -----------------------------------------------------------------------------
-- Alumni core
-- -----------------------------------------------------------------------------

CREATE TABLE alumni (
    alumni_id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_id            bigint,
    byu_id               varchar(50),
    mst_id               varchar(50),
    net_id               varchar(50),
    first_name           varchar(100),
    middle_name          varchar(100),
    last_name            varchar(100),
    preferred_first_name varchar(100),
    birth_name           varchar(100),
    gender               varchar(30),
    birth_year           int,
    birth_date           date,
    graduation_year      int,
    -- graduation_month retained physically but no longer exposed in the API read
    -- schema (superseded by graduation_semester + graduation_class below).
    graduation_month     int,
    -- Semester + graduating class replace the raw month in the API surface.
    -- graduation_semester is one of Fall / Winter / Spring / Summer; the
    -- graduation_class is the graduating cohort/class, DISTINCT from
    -- graduation_year (they usually match but need not).
    graduation_semester  varchar(20),
    graduation_class     int,
    finance_program_year int,
    graduate_degree      varchar(100),
    -- Graduation year of a GRADUATE program (distinct from graduation_year).
    graduate_graduation_year int,
    -- Survey / demographics captured on the alumni survey. Optional/nullable
    -- additive fields. home_country is the country of ORIGIN (distinct from the
    -- current-address country on the contact record); employment_status is
    -- person-level (Employed / Unemployed / Retired / Student / Seeking, ...);
    -- other_designations is free-text (e.g. "Series 7, Series 63").
    citizenship          varchar(100),
    marital_status       varchar(50),
    -- Home town of ORIGIN (paired with home_country); distinct from the
    -- current-address city. Backs the profile "Hometown" line (#366).
    hometown             varchar(100),
    home_country         varchar(100),
    employment_status    varchar(50),
    other_designations   text,
    -- Free-text list of languages the alum speaks (e.g. "English; Spanish").
    -- Stored + import/export only; not shown on the profile.
    languages            varchar(255),
    survey_completed_date date,
    -- Manual-edit provenance for the profile ("Profile updated by Amy"): the
    -- date of the last manual profile update and the user who made it. FK ->
    -- users(user_id) ON DELETE SET NULL, mirroring spouse_alumni_id.
    profile_updated_date date,
    profile_updated_by_user_id bigint,
    -- Free-text "updated by" NAME from the intake sheet (as typed). DISTINCT from
    -- profile_updated_by_user_id (the resolved app-user FK); backs the "Profile
    -- updated by ..." hover fallback when no user FK is linked. See
    -- migrations/2026-07-08_add_profile_updated_by.sql.
    profile_updated_by   varchar(200),
    -- Secondary affiliation / education (#47, PRD section 6). Optional/nullable
    -- additive fields extending the record beyond the core program/employment
    -- fields. Short single-value fields are varchar; narrative fields are text.
    mba_program          varchar(255),
    law_school           varchar(255),
    medical_school       varchar(255),
    graduate_school      varchar(255),
    startup_involvement  text,
    advisory_roles       text,
    secondary_employment text,
    spouse_first_name    varchar(100),
    spouse_last_name     varchar(100),
    spouse_birth_date    date,
    spouse_alumni_id     bigint,
    deceased             boolean NOT NULL DEFAULT false,
    linkedin_url         varchar(500),
    notes                text,
    archived             boolean NOT NULL DEFAULT false,
    manually_edited_at   timestamptz,
    last_imported_at     timestamptz,
    created_at           timestamptz NOT NULL DEFAULT now(),
    updated_at           timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_alumni_source_id FOREIGN KEY (source_id) REFERENCES data_sources (source_id) ON DELETE SET NULL,
    CONSTRAINT fk_alumni_spouse_alumni_id FOREIGN KEY (spouse_alumni_id) REFERENCES alumni (alumni_id) ON DELETE SET NULL,
    CONSTRAINT fk_alumni_profile_updated_by_user_id FOREIGN KEY (profile_updated_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL,
    CONSTRAINT ck_alumni_spouse_not_self CHECK (spouse_alumni_id IS NULL OR spouse_alumni_id <> alumni_id)
);

CREATE INDEX IF NOT EXISTS idx_alumni_spouse_alumni_id ON alumni (spouse_alumni_id);
CREATE INDEX IF NOT EXISTS idx_alumni_profile_updated_by_user_id ON alumni (profile_updated_by_user_id);

-- Partial unique indexes: an active (non-archived) alum's byu_id / net_id must
-- be unique. These are the authoritative guard behind the application-layer
-- duplicate detection (closes a TOCTOU race between concurrent writes). NULL ids
-- and archived rows are excluded. byu_id is stored digits-only by the cleaner.
-- net_id is matched case-insensitively (lower(trim(...))) per #175.
-- See migrations/2026-06-12_alumni_unique_byu_net.sql and
-- migrations/2026-07-03_fleet_audit_constraints_indexes.sql.
CREATE UNIQUE INDEX IF NOT EXISTS uq_alumni_byu_id_active
    ON alumni (byu_id) WHERE archived = false AND byu_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_alumni_net_id_lower_active
    ON alumni (lower(trim(net_id))) WHERE archived = false AND net_id IS NOT NULL;

CREATE TABLE alumni_contact_info (
    contact_info_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alumni_id       bigint NOT NULL,
    source_id       bigint,
    personal_email  varchar(255),
    work_email      varchar(255),
    phone           varchar(50),
    address_line_1  varchar(255),
    address_line_2  varchar(255),
    city            varchar(100),
    state           varchar(100),
    zip             varchar(20),
    country         varchar(100),
    region          varchar(100),
    -- Which contact method is flagged "preferred"; allowed values validated in
    -- the app layer (personal_email/work_email/phone/linkedin, or NULL = none).
    preferred_contact_method varchar(30),
    -- The literal "best contact" value from the intake sheet (a phone or email
    -- the alum flagged as best). Free text; distinct from preferred_contact_method
    -- (which names a method, not a value). See migrations/2026-07-08_add_best_contact.sql.
    best_contact    varchar(255),
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_alumni_contact_info_alumni_id FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT fk_alumni_contact_info_source_id FOREIGN KEY (source_id) REFERENCES data_sources (source_id) ON DELETE SET NULL
);

-- One contact-info row per alum (#171). See
-- migrations/2026-07-03_fleet_audit_constraints_indexes.sql.
CREATE UNIQUE INDEX IF NOT EXISTS uq_alumni_contact_info_alumni_id
    ON alumni_contact_info (alumni_id);

CREATE TABLE current_employment (
    current_employment_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alumni_id                 bigint NOT NULL,
    source_id                 bigint,
    current_employer          varchar(255),
    current_title             varchar(255),
    current_industry          varchar(255),
    current_industry_secondary varchar(255),
    -- Company street address line ("Company Address" on the profile, #366);
    -- the city/state/country/zip below are the finer-grained location fields.
    company_address           varchar(255),
    current_city              varchar(100),
    current_state             varchar(100),
    current_country           varchar(100),
    current_zip               varchar(20),
    seniority_level           varchar(100),
    last_verified_at          timestamptz,
    created_at                timestamptz NOT NULL DEFAULT now(),
    updated_at                timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_current_employment_alumni_id FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT fk_current_employment_source_id FOREIGN KEY (source_id) REFERENCES data_sources (source_id) ON DELETE SET NULL
);

-- One current-employment row per alum (#171). See
-- migrations/2026-07-03_fleet_audit_constraints_indexes.sql.
CREATE UNIQUE INDEX IF NOT EXISTS uq_current_employment_alumni_id
    ON current_employment (alumni_id);

CREATE TABLE education_history (
    education_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alumni_id     bigint NOT NULL,
    source_id     bigint,
    university    varchar(255),
    college       varchar(255),
    department    varchar(255),
    degree        varchar(255),
    major         varchar(255),
    degree_status varchar(100),
    degree_year   int,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_education_history_alumni_id FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT fk_education_history_source_id FOREIGN KEY (source_id) REFERENCES data_sources (source_id) ON DELETE SET NULL
);

CREATE TABLE employment_history (
    employment_history_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alumni_id             bigint NOT NULL,
    source_id             bigint,
    employer_name         varchar(255),
    employment_title      varchar(255),
    employment_industry   varchar(255),
    city                  varchar(100),
    state                 varchar(100),
    start_year            int,
    end_year              int,
    is_current            boolean NOT NULL DEFAULT false,
    created_at            timestamptz NOT NULL DEFAULT now(),
    updated_at            timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_employment_history_alumni_id FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT fk_employment_history_source_id FOREIGN KEY (source_id) REFERENCES data_sources (source_id) ON DELETE SET NULL
);

-- -----------------------------------------------------------------------------
-- Verification & research
-- -----------------------------------------------------------------------------

CREATE TABLE verification_log (
    verification_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alumni_id           bigint NOT NULL,
    user_id             bigint,
    source_id           bigint,
    verified_field_name varchar(255),
    old_value           text,
    new_value           text,
    verification_notes  text,
    verified_at         timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_verification_log_alumni_id FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT fk_verification_log_user_id FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE SET NULL,
    CONSTRAINT fk_verification_log_source_id FOREIGN KEY (source_id) REFERENCES data_sources (source_id) ON DELETE SET NULL
);

CREATE TABLE alumni_engagement (
    engagement_id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alumni_id               bigint NOT NULL,
    source_id               bigint,
    engagement_interest_type varchar(255),
    engagement_notes        text,
    created_at              timestamptz NOT NULL DEFAULT now(),
    updated_at              timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_alumni_engagement_alumni_id FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT fk_alumni_engagement_source_id FOREIGN KEY (source_id) REFERENCES data_sources (source_id) ON DELETE SET NULL
);

CREATE TABLE research_tracking (
    research_id    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alumni_id      bigint NOT NULL,
    user_id        bigint,
    checked_out    boolean NOT NULL DEFAULT false,
    research_flag  varchar(100),
    research_notes text,
    started_at     timestamptz,
    completed_at   timestamptz,
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_research_tracking_alumni_id FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT fk_research_tracking_user_id FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE SET NULL
);

-- -----------------------------------------------------------------------------
-- Tags & status labels (many-to-many)
-- -----------------------------------------------------------------------------

CREATE TABLE tags (
    tag_id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tag_name        varchar(100) NOT NULL UNIQUE,
    tag_description text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE alumni_tags (
    alumni_tag_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alumni_id     bigint NOT NULL,
    tag_id        bigint NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_alumni_tags_alumni_id FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT fk_alumni_tags_tag_id FOREIGN KEY (tag_id) REFERENCES tags (tag_id) ON DELETE CASCADE,
    CONSTRAINT uq_alumni_tags UNIQUE (alumni_id, tag_id)
);

CREATE TABLE status_labels (
    status_label_id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    status_label_name        varchar(100) NOT NULL UNIQUE,
    status_label_description text,
    created_at               timestamptz NOT NULL DEFAULT now(),
    updated_at               timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE alumni_status_labels (
    alumni_status_label_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alumni_id              bigint NOT NULL,
    status_label_id        bigint NOT NULL,
    created_at             timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_alumni_status_labels_alumni_id FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT fk_alumni_status_labels_status_label_id FOREIGN KEY (status_label_id) REFERENCES status_labels (status_label_id) ON DELETE CASCADE,
    CONSTRAINT uq_alumni_status_labels UNIQUE (alumni_id, status_label_id)
);

-- Editable controlled vocabulary (#82): one row per dropdown option in a
-- category (industry, event_type, attendance_status, interaction_type).
-- Engineer/super_admin manage these at runtime; active=false soft-hides a term.
CREATE TABLE vocabulary_terms (
    term_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    category    varchar(50) NOT NULL,
    value       varchar(100) NOT NULL,
    sort_order  integer NOT NULL DEFAULT 0,
    active      boolean NOT NULL DEFAULT true,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_vocabulary_terms_category_value UNIQUE (category, value)
);
CREATE INDEX ix_vocabulary_terms_category_active ON vocabulary_terms (category, active);

-- Engineer-curated "who to contact" entries shown to logged-in users on the
-- in-app error screen. See migration 2026-06-17_support_contacts.sql.
CREATE TABLE support_contacts (
    support_contact_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    role_label         varchar(100) NOT NULL,
    name               varchar(255) NOT NULL,
    email              varchar(255) NOT NULL,
    sort_order         integer NOT NULL DEFAULT 0,
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now()
);

-- -----------------------------------------------------------------------------
-- CRM activity: interactions, tasks, events, surveys, attachments
-- -----------------------------------------------------------------------------

CREATE TABLE interactions (
    interaction_id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alumni_id             bigint NOT NULL,
    user_id               bigint,
    interaction_type      varchar(100),
    interaction_date_time timestamptz,
    interaction_notes     text,
    created_at            timestamptz NOT NULL DEFAULT now(),
    updated_at            timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_interactions_alumni_id FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT fk_interactions_user_id FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE SET NULL
);

-- Staff-typed engagements on the profile's "Engagement history" row (api#744):
-- a free-text label plus a month and year. Same label on several rows shows as
-- one chip. See migrations/2026-12-10_custom_engagements.sql.
CREATE TABLE custom_engagements (
    custom_engagement_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alumni_id             bigint NOT NULL,
    label                 varchar(100) NOT NULL,
    month                 smallint NOT NULL,
    year                  smallint NOT NULL,
    created_by_user_id    bigint,
    created_at            timestamptz NOT NULL DEFAULT now(),
    updated_at            timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_custom_engagements_label CHECK (btrim(label) <> ''),
    CONSTRAINT ck_custom_engagements_month CHECK (month BETWEEN 1 AND 12),
    CONSTRAINT ck_custom_engagements_year CHECK (year BETWEEN 1900 AND 2100),
    CONSTRAINT fk_custom_engagements_alumni_id FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT fk_custom_engagements_created_by FOREIGN KEY (created_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_custom_engagements_alumni_id ON custom_engagements (alumni_id);

CREATE TABLE follow_up_tasks (
    follow_up_task_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alumni_id          bigint NOT NULL,
    assigned_to_user_id bigint,
    task_title         varchar(255),
    due_date           date,
    completed          boolean NOT NULL DEFAULT false,
    completed_at       timestamptz,
    task_notes         text,
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_follow_up_tasks_alumni_id FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT fk_follow_up_tasks_user_id FOREIGN KEY (assigned_to_user_id) REFERENCES users (user_id) ON DELETE SET NULL
);

CREATE TABLE events (
    event_id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    logged_by_user_id bigint,
    event_name        varchar(255) NOT NULL,
    event_type        varchar(100),
    event_date        date,
    event_location    varchar(255),
    event_notes       text,
    keynote_speaker   varchar(255), -- plain typed name, api#695
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_events_user_id FOREIGN KEY (logged_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL
);

CREATE TABLE event_attendance (
    event_attendance_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_id            bigint NOT NULL,
    alumni_id           bigint NOT NULL,
    attendance_status   varchar(100),
    attendance_notes    text,
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_event_attendance_event_id FOREIGN KEY (event_id) REFERENCES events (event_id) ON DELETE CASCADE,
    CONSTRAINT fk_event_attendance_alumni_id FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT uq_event_attendance UNIQUE (event_id, alumni_id)
);

-- Pay It Forward Fund donations (#161): a per-alumnus ledger of gifts, each an
-- amount tied to a month + year. Dollar amounts are gated to full_access+ in the
-- API (field-level); donor identity is view-access. See migration
-- 2026-06-27_donations.sql.
CREATE TABLE donations (
    donation_id       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alumni_id         bigint NOT NULL,
    amount            numeric(12, 2) NOT NULL,
    donation_month    smallint,
    donation_year     smallint NOT NULL,
    notes             text,
    logged_by_user_id bigint,
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_donations_amount_positive CHECK (amount > 0),
    CONSTRAINT ck_donations_month_range CHECK (donation_month IS NULL OR donation_month BETWEEN 1 AND 12),
    CONSTRAINT ck_donations_year_range CHECK (donation_year BETWEEN 1900 AND 2200),
    CONSTRAINT ck_donations_notes_length CHECK (char_length(notes) <= 10000),
    CONSTRAINT fk_donations_alumni_id FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT fk_donations_user_id FOREIGN KEY (logged_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL
);

-- Unified notes (#39): free-text notes attached to exactly one of an alumni,
-- an interaction, or an event. The CHECK enforces single-target; each FK
-- cascades so a note never outlives its parent. See migration
-- 2026-06-22_unified_notes.sql.
CREATE TABLE notes (
    note_id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alumni_id          bigint,
    interaction_id     bigint,
    event_id           bigint,
    body               text NOT NULL,
    created_by_user_id bigint,
    updated_by_user_id bigint,
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_notes_single_target CHECK (num_nonnulls(alumni_id, interaction_id, event_id) = 1),
    CONSTRAINT ck_notes_body_length CHECK (char_length(body) <= 10000),
    CONSTRAINT fk_notes_alumni_id FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT fk_notes_interaction_id FOREIGN KEY (interaction_id) REFERENCES interactions (interaction_id) ON DELETE CASCADE,
    CONSTRAINT fk_notes_event_id FOREIGN KEY (event_id) REFERENCES events (event_id) ON DELETE CASCADE,
    CONSTRAINT fk_notes_created_by FOREIGN KEY (created_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL,
    CONSTRAINT fk_notes_updated_by FOREIGN KEY (updated_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL
);

CREATE TABLE surveys (
    survey_id       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alumni_id       bigint NOT NULL,
    survey_year     int,
    survey_due_date date,
    completed       boolean NOT NULL DEFAULT false,
    completed_at    timestamptz,
    survey_status   varchar(100),
    survey_notes    text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_surveys_alumni_id FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE
);

-- Alum "confirm your info" submissions from the public survey link, STAGED for
-- admin review (per the email's "reviewed before applied" promise). `payload` is
-- the submitted values keyed by survey field keys (table.column). See
-- migrations/2026-07-27_survey_responses.sql.
-- `cycle_seq` / `stage` record WHICH campaign email this answers (#497), copied
-- at submit time from the `survey_send_log` row for the email the alum was
-- actually sent. Both are NULLABLE and NOT backfilled: a response that predates
-- the stamp has no knowable cycle, and a guessed number is indistinguishable
-- from a real one in a report. NEVER derive either from `submitted_at` — a
-- campaign starting in late December sends its reminders in January, so a
-- date-derived cycle splits one campaign in two (see the `survey_schedule` note
-- below). See migrations/2026-08-17_survey_response_cycle_stamp.sql.
-- `status` has FOUR values (#755). Three describe a submission that carried
-- CHANGES: `pending` (queued for review), `applied` (staff wrote it to the
-- record), `rejected` (staff threw it away, so it is NOT a reply and the alum
-- stays surveyable). The fourth, `confirmed`, is "yes, everything is correct" --
-- a REPLY that changed nothing, with an empty `payload` and nothing to review.
-- It counts toward the response rate and holds the alum out of reminders
-- (`survey_email.RESPONDED_STATUSES`) but never enters the review queue or the
-- applied/rejected outcome columns. A confirmation the alum later follows with
-- real edits is UPGRADED IN PLACE to `pending` -- one reply, one row. See
-- migrations/2026-08-25_survey_response_confirmed_status.sql.
CREATE TABLE survey_responses (
    survey_response_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alumni_id           bigint NOT NULL,
    graduation_year     int,
    payload             jsonb NOT NULL,
    status              varchar(20) NOT NULL DEFAULT 'pending',
    -- Staging key of a NEW profile photo the alum uploaded with this response
    -- (headshots bucket, `survey-pending/<id>`), pending admin review. See
    -- migrations/2026-07-28_survey_response_photo.sql.
    staged_photo_path   varchar(255),
    -- Which campaign asked, and which email in it the alum had most recently
    -- been sent (0 = initial, 1 = 1-week, 2 = 2-week). NULL = unknown.
    cycle_seq           int,
    stage               smallint,
    -- Active seconds the alum spent filling the survey (tab-visible wall-time,
    -- paused while hidden). NULL = not measured or not usable. The value is
    -- ATTACKER-CONTROLLABLE (public token-gated submit) and NEVER backfilled:
    -- the service clamps it and drops anything out of range to NULL before it is
    -- stored. Feeds the campaign's median time-to-complete. See
    -- migrations/2026-09-30_survey_response_fill_seconds.sql.
    fill_seconds        int,
    submitted_at        timestamptz NOT NULL DEFAULT now(),
    reviewed_by_user_id bigint,
    reviewed_at         timestamptz,
    CONSTRAINT fk_survey_responses_alumni_id FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT fk_survey_responses_reviewer FOREIGN KEY (reviewed_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL,
    CONSTRAINT ck_survey_responses_status CHECK (status IN ('pending', 'applied', 'rejected', 'confirmed')),
    CONSTRAINT ck_survey_responses_cycle_seq CHECK (cycle_seq IS NULL OR cycle_seq >= 1),
    CONSTRAINT ck_survey_responses_stage CHECK (stage IS NULL OR stage BETWEEN 0 AND 2),
    CONSTRAINT ck_survey_responses_fill_seconds CHECK (fill_seconds IS NULL OR fill_seconds >= 0)
);
CREATE INDEX IF NOT EXISTS idx_survey_responses_status_year ON survey_responses (status, graduation_year);
CREATE INDEX IF NOT EXISTS idx_survey_responses_alumni_id ON survey_responses (alumni_id);
CREATE INDEX IF NOT EXISTS ix_survey_responses_year_cycle ON survey_responses (graduation_year, cycle_seq);

-- Survey send scheduler (#542). `survey_schedule` holds one row per graduation
-- year (initial send date + campaign state); a daily Vercel cron sends the due
-- stage. `survey_send_log` is the append-only record of every delivered email —
-- its UNIQUE (graduation_year, alumni_id, stage, cycle_seq) prevents
-- double-emailing across cron runs. See migrations/2026-07-29_survey_scheduler.sql.
-- `cycle_seq` is the CAMPAIGN identity (#357): a year's first campaign is cycle
-- 1, and starting the next annual one increments it. Without it the send log was
-- an ALL-TIME record, so a re-surveyed year selected zero targets at every stage
-- and "completed" having emailed nobody. It is deliberately an opaque counter,
-- not a date — a campaign starting in late December sends its reminders in
-- January, so a year-derived cycle would flip mid-campaign and re-send the
-- initial to the whole cohort. See migrations/2026-08-03_survey_campaign_cycle.sql.
-- `paused` is the REVERSIBLE stop (`cancelled` is terminal). `paused_at` is load-
-- bearing, not just an audit stamp: the send stage is derived from
-- `today - start_date`, so resume shifts `start_date` forward by the paused
-- duration to keep the cadence. `paused_from_status` is what resume restores.
-- Both are NULL unless the campaign is paused. See
-- migrations/2026-08-03_survey_schedule_pause.sql.
CREATE TABLE survey_schedule (
    survey_schedule_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    graduation_year     int NOT NULL UNIQUE,
    start_date          date NOT NULL,
    status              varchar(20) NOT NULL DEFAULT 'scheduled',
    created_by_user_id  bigint,
    last_run_at         timestamptz,
    paused_at           timestamptz,
    paused_from_status  varchar(20),
    cycle_seq           int NOT NULL DEFAULT 1,
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_survey_schedule_created_by FOREIGN KEY (created_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL,
    CONSTRAINT ck_survey_schedule_status CHECK (status IN ('scheduled', 'active', 'paused', 'completed', 'cancelled')),
    CONSTRAINT ck_survey_schedule_paused_from_status CHECK (paused_from_status IS NULL OR paused_from_status IN ('scheduled', 'active')),
    CONSTRAINT ck_survey_schedule_cycle_seq CHECK (cycle_seq >= 1)
);

CREATE TABLE survey_send_log (
    survey_send_log_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    graduation_year     int NOT NULL,
    alumni_id           bigint NOT NULL,
    stage               smallint NOT NULL,
    cycle_seq           int NOT NULL DEFAULT 1,
    -- Which engineer-reset generation this email belongs to (#395). 0 = the
    -- alumnus had never been reset when it went out. It is in the unique key
    -- because a reset must let the same (year, alumni, stage, cycle) be emailed
    -- again WITHOUT deleting the row recording the first one — ignoring the old
    -- row in the reads is not enough, the constraint itself refuses the insert
    -- and the claim's ON CONFLICT DO NOTHING would silently skip the recipient.
    -- See migrations/2026-08-05_survey_reset_log.sql.
    reset_seq           int NOT NULL DEFAULT 0,
    sent_at             timestamptz NOT NULL DEFAULT now(),
    -- Resend's message id and the address it went to (#858). Written
    -- best-effort right after a successful batch; NULL for rows that predate
    -- it. A bounce webhook names only the message id, so this is how a bounce
    -- is tied back to an alum. See migrations/2026-10-07_survey_email_bounces.sql.
    resend_email_id     varchar(100),
    sent_to             varchar(320),
    CONSTRAINT fk_survey_send_log_alumni FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT ck_survey_send_log_cycle_seq CHECK (cycle_seq >= 1),
    CONSTRAINT ck_survey_send_log_reset_seq CHECK (reset_seq >= 0),
    CONSTRAINT uq_survey_send_log_year_alumni_stage UNIQUE (graduation_year, alumni_id, stage, cycle_seq, reset_seq)
);
CREATE INDEX IF NOT EXISTS idx_survey_send_log_year_stage ON survey_send_log (graduation_year, stage);
CREATE INDEX IF NOT EXISTS ix_survey_send_log_year_cycle_stage ON survey_send_log (graduation_year, cycle_seq, stage);
CREATE INDEX IF NOT EXISTS ix_survey_send_log_resend_email_id ON survey_send_log (resend_email_id);

-- Resend delivery events for survey emails (#858): bounces and complaints,
-- received on POST /webhooks/resend (Svix-signed). `svix_id` UNIQUE makes a
-- redelivery a no-op. `alumni_id` is resolved at receipt (message id -> send
-- log, else the email's alumni_id tag). No address and no raw payload is
-- stored. The console lists PERMANENT bounces only and changes no alumni data.
-- See migrations/2026-10-07_survey_email_bounces.sql.
CREATE TABLE survey_email_events (
    survey_email_event_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    resend_email_id        varchar(100),
    alumni_id              bigint,
    graduation_year        int,
    event_type             varchar(40) NOT NULL,
    bounce_type            varchar(40),
    bounce_subtype         varchar(60),
    occurred_at            timestamptz NOT NULL DEFAULT now(),
    svix_id                varchar(100) NOT NULL,
    created_at             timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_survey_email_events_alumni FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE SET NULL,
    CONSTRAINT uq_survey_email_events_svix_id UNIQUE (svix_id)
);
CREATE INDEX IF NOT EXISTS ix_survey_email_events_year_type ON survey_email_events (graduation_year, event_type, bounce_type);
CREATE INDEX IF NOT EXISTS ix_survey_email_events_resend_email_id ON survey_email_events (resend_email_id);
CREATE INDEX IF NOT EXISTS idx_survey_email_events_alumni_type ON survey_email_events (alumni_id, event_type);

-- Per-alumnus survey campaign resets (#395). A reset makes ONE person surveyable
-- again and DELETES NOTHING: their responses and send-log rows stay exactly as
-- they are, and every eligibility query ignores what predates the latest reset
-- here. `reset_seq` is a per-alumnus counter starting at 1; it is also the value
-- their next survey email's `survey_send_log.reset_seq` carries, which is what
-- keeps the unique key above from refusing the re-send. See
-- migrations/2026-08-05_survey_reset_log.sql.
CREATE TABLE survey_reset_log (
    survey_reset_id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alumni_id            bigint NOT NULL,
    reset_seq            int NOT NULL,
    reset_at             timestamptz NOT NULL DEFAULT now(),
    reset_by_user_id     bigint,
    sends_superseded     int NOT NULL DEFAULT 0,
    responses_superseded int NOT NULL DEFAULT 0,
    CONSTRAINT fk_survey_reset_log_alumni FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT fk_survey_reset_log_user FOREIGN KEY (reset_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL,
    CONSTRAINT ck_survey_reset_log_seq CHECK (reset_seq >= 1),
    CONSTRAINT uq_survey_reset_log_alumni_seq UNIQUE (alumni_id, reset_seq)
);
CREATE INDEX IF NOT EXISTS ix_survey_reset_log_alumni_at ON survey_reset_log (alumni_id, reset_at DESC);

-- Deleted survey campaigns (#398). Any campaign can be deleted, whatever its
-- status, and none of its emails or answers are removed with it. `survey_schedule`
-- is the sole holder of a year's `cycle_seq`, so this row is where that number
-- survives the delete: `survey_email.current_cycle_seq` resolves a year with no
-- schedule to max(cycle_seq) + 1 here, which puts the next campaign for the year
-- ABOVE the retired send-log rows -- so the cycle-scoped double-send guard no
-- longer sees them and the send log's unique key cannot refuse the new claims.
-- Resolving to 1 instead is #357: everyone reads as already emailed and the
-- campaign completes having sent nothing. Same event-that-supersedes shape as
-- survey_reset_log, one level up (campaign rather than alumnus). See
-- migrations/2026-08-05_survey_campaign_retirement.sql.
CREATE TABLE survey_campaign_retirement (
    survey_campaign_retirement_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    graduation_year     int NOT NULL,
    cycle_seq           int NOT NULL,
    retired_at          timestamptz NOT NULL DEFAULT now(),
    retired_by_user_id  bigint,
    previous_status     varchar(20),
    start_date          date,
    sends_retired       int NOT NULL DEFAULT 0,
    responses_kept      int NOT NULL DEFAULT 0,
    CONSTRAINT fk_survey_campaign_retirement_user FOREIGN KEY (retired_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL,
    CONSTRAINT ck_survey_campaign_retirement_cycle CHECK (cycle_seq >= 1),
    CONSTRAINT uq_survey_campaign_retirement_year_cycle UNIQUE (graduation_year, cycle_seq)
);
CREATE INDEX IF NOT EXISTS ix_survey_campaign_retirement_year_cycle ON survey_campaign_retirement (graduation_year, cycle_seq DESC);

-- Survey send cap (#542 follow-up). Single-row config (id pinned to 1) the
-- scheduler paces against: when `enabled`, sends at most `daily_limit`/day and
-- `monthly_limit`/month across every graduation year. See
-- migrations/2026-07-29_survey_send_config.sql.
CREATE TABLE survey_send_config (
    id                  int PRIMARY KEY DEFAULT 1,
    enabled             boolean NOT NULL DEFAULT true,
    daily_limit         int NOT NULL DEFAULT 100,
    monthly_limit       int NOT NULL DEFAULT 3000,
    updated_by_user_id  bigint,
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_survey_send_config_singleton CHECK (id = 1),
    CONSTRAINT ck_survey_send_config_daily   CHECK (daily_limit   >= 0),
    CONSTRAINT ck_survey_send_config_monthly CHECK (monthly_limit >= 0),
    CONSTRAINT fk_survey_send_config_updated_by FOREIGN KEY (updated_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL
);

-- Staff-editable copy of the alumni survey email (#524). Single-row config (id
-- pinned to 1): subject / intro / closing, plus which "here's what we have on
-- file" rows the email shows. A ROW IS AN OVERRIDE, NOT THE SOURCE OF TRUTH —
-- the Career Directors' authored text is compiled into
-- app/services/survey_message.py, and no row / a blank column / an unreadable
-- table all resolve to it field by field, so this feature can change what the
-- email says and can never make it empty or stop a send. Deliberately NOT
-- seeded. `on_file_fields` is always a subset of survey_message.ON_FILE_FIELDS in
-- that canonical order (validated on write, re-filtered at render time), so it
-- can only hide rows, never add one. See
-- migrations/2026-09-09_survey_email_message.sql.
CREATE TABLE survey_email_message (
    id                  int PRIMARY KEY DEFAULT 1,
    subject             text NOT NULL,
    intro               text NOT NULL,
    closing             text NOT NULL,
    on_file_fields      text[] NOT NULL DEFAULT '{}',
    updated_by_user_id  bigint,
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_survey_email_message_singleton CHECK (id = 1),
    CONSTRAINT ck_survey_email_message_subject_len CHECK (char_length(subject) BETWEEN 1 AND 200),
    CONSTRAINT ck_survey_email_message_intro_len   CHECK (char_length(intro)   BETWEEN 1 AND 5000),
    CONSTRAINT ck_survey_email_message_closing_len CHECK (char_length(closing) BETWEEN 1 AND 5000),
    CONSTRAINT fk_survey_email_message_updated_by FOREIGN KEY (updated_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL
);

-- Site-wide maintenance mode. Single-row config (id pinned to 1) holding the
-- engineer's pause switch: while `enabled`, non-engineers cannot sign in or call
-- the API (503 / maintenance_mode) and the frontend shows a maintenance page.
-- `message` is PUBLIC copy (NULL = application default); `enabled_at` /
-- `enabled_by_user_id` are engineer-console-only and are never returned by the
-- public status endpoint. Engineers are exempt from the pause, which is what
-- makes the switch reversible. Force-logout reuses users.active_session_id
-- (#147) and needs no column here. See
-- migrations/2026-08-03_maintenance_mode.sql.
CREATE TABLE maintenance_mode (
    id                  int PRIMARY KEY DEFAULT 1,
    enabled             boolean NOT NULL DEFAULT false,
    message             text,
    enabled_at          timestamptz,
    enabled_by_user_id  bigint,
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_maintenance_mode_singleton CHECK (id = 1),
    CONSTRAINT fk_maintenance_mode_enabled_by FOREIGN KEY (enabled_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL
);

-- Where an alert goes (#458). Single-row config (id pinned to 1) holding the
-- engineer's choice between `slack_only` -- Slack is the channel and e-mail is
-- the BACKSTOP, sent only when the Slack post does not land -- and
-- `slack_and_email`, both channels every time (the pre-2026-08-19 behaviour). A
-- table and not an env var because the requirement is to change it WITHOUT a
-- redeploy, and a fact about the SERVICE rather than about one serverless
-- invocation. ⚠️ NEITHER MODE CAN PRODUCE SILENCE: in `slack_only` a failed,
-- rejected or unconfigured Slack post still falls through to e-mail, which is
-- enforced in app/services/failure_alert.deliver_alert. Reads fail safe to
-- `slack_only`. See migrations/2026-08-19_alert_delivery_config.sql.
CREATE TABLE alert_delivery_config (
    id                  int PRIMARY KEY DEFAULT 1,
    mode                varchar(20) NOT NULL DEFAULT 'slack_only',
    updated_by_user_id  bigint,
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_alert_delivery_config_singleton CHECK (id = 1),
    CONSTRAINT ck_alert_delivery_config_mode
        CHECK (mode IN ('slack_only', 'slack_and_email')),
    CONSTRAINT fk_alert_delivery_config_updated_by FOREIGN KEY (updated_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL
);

CREATE TABLE attachments (
    attachment_id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alumni_id          bigint NOT NULL,
    uploaded_by_user_id bigint,
    file_name          varchar(255) NOT NULL,
    storage_key        varchar(500) NOT NULL,
    file_type          varchar(100),
    attachment_notes   text,
    uploaded_at        timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_attachments_alumni_id FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT fk_attachments_user_id FOREIGN KEY (uploaded_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL
);

-- -----------------------------------------------------------------------------
-- Auditing & deduplication
-- -----------------------------------------------------------------------------

CREATE TABLE audit_logs (
    audit_log_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id      bigint,
    action_type  varchar(100) NOT NULL,
    entity_type  varchar(100) NOT NULL,
    entity_id    bigint,
    field_name   varchar(255),
    old_value    text,
    new_value    text,
    -- Actor identity snapshotted at INSERT time (trigger below) so it survives
    -- the actor's later deletion (user_id -> NULL). See migration
    -- 2026-06-17_audit_actor_snapshot.sql.
    actor_email  varchar(255),
    actor_name   varchar(255),
    -- Groups the rows written by ONE save into one version (#45). Timestamps
    -- can't: now() is transaction-start time, so a bulk CSV update (one
    -- transaction for the whole file) gives thousands of rows the same instant.
    -- NULL on rows written before the column existed. See migration
    -- 2026-08-17_audit_change_set_and_source.sql.
    change_set_id varchar(36),
    -- Write provenance: 'manual' | 'import' | 'survey' (#45). Hand edits and bulk
    -- CSV updates share one write path, so a later restore feature can't
    -- otherwise tell a spreadsheet correction from a typed one; 'survey' is a
    -- staff approval of an alum's own submission, which is neither. NULL where
    -- the writing path carries no provenance (logins, exports, disclosure reads).
    -- See migration 2026-08-17_audit_source_survey.sql.
    source       varchar(20),
    created_at   timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_audit_logs_user_id FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE SET NULL
);

-- "Every row of this change set" -- the read shape version history uses.
-- Partial, so rows that never carry a change set stay out of the index.
CREATE INDEX idx_audit_logs_change_set_id ON audit_logs (change_set_id)
    WHERE change_set_id IS NOT NULL;

-- Snapshot the acting user's email/name onto each audit row at write time, so a
-- later user deletion (user_id -> NULL) never erases who performed the action.
CREATE OR REPLACE FUNCTION audit_logs_snapshot_actor()
RETURNS trigger AS $$
BEGIN
    IF NEW.actor_email IS NULL AND NEW.user_id IS NOT NULL THEN
        SELECT u.email,
               NULLIF(TRIM(CONCAT_WS(' ', u.first_name, u.last_name)), '')
          INTO NEW.actor_email, NEW.actor_name
          FROM users u
         WHERE u.user_id = NEW.user_id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_audit_logs_snapshot_actor ON audit_logs;
CREATE TRIGGER trg_audit_logs_snapshot_actor
    BEFORE INSERT ON audit_logs
    FOR EACH ROW
    EXECUTE FUNCTION audit_logs_snapshot_actor();

-- engineer_action_log: append-only, tamper-resistant record of engineer-actor
-- actions (#199 / #200 forensic blind spot). Engineer audit_logs writes are
-- suppressed so they don't clutter the record-change trail; the before_flush guard
-- reroutes each into a row here instead of dropping it (see app/models/audit.py).
-- No delete/purge route exists and only super_admin can read it (GET
-- /admin/engineer-actions) -- the engineer cannot read, delete, or disable it.
-- actor_email is snapshotted at INSERT (trigger below) so a row survives the
-- actor's later deletion (actor_user_id -> NULL). See migration
-- 2026-07-07_engineer_action_log.sql.
CREATE TABLE engineer_action_log (
    engineer_action_log_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    actor_user_id bigint,
    actor_email   varchar(255),
    action_type   varchar(100) NOT NULL,
    entity_type   varchar(100) NOT NULL,
    entity_id     bigint,
    field_name    varchar(255),
    old_value     text,
    new_value     text,
    -- Mirrors audit_logs (#45): the reroute hook carries the per-save grouping
    -- key and the write's provenance across with the row.
    change_set_id varchar(36),
    source        varchar(20),
    occurred_at   timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_engineer_action_log_actor_user_id FOREIGN KEY (actor_user_id) REFERENCES users (user_id) ON DELETE SET NULL
);
CREATE INDEX idx_engineer_action_log_occurred_at ON engineer_action_log (occurred_at DESC);
CREATE INDEX idx_engineer_action_log_actor_user_id ON engineer_action_log (actor_user_id);

-- Snapshot the acting user's email onto each engineer_action_log row at write
-- time (mirrors audit_logs_snapshot_actor), so a later user deletion
-- (actor_user_id -> NULL) never erases who performed the action.
CREATE OR REPLACE FUNCTION engineer_action_log_snapshot_actor()
RETURNS trigger AS $$
BEGIN
    IF NEW.actor_email IS NULL AND NEW.actor_user_id IS NOT NULL THEN
        SELECT u.email
          INTO NEW.actor_email
          FROM users u
         WHERE u.user_id = NEW.actor_user_id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_engineer_action_log_snapshot_actor ON engineer_action_log;
CREATE TRIGGER trg_engineer_action_log_snapshot_actor
    BEFORE INSERT ON engineer_action_log
    FOR EACH ROW
    EXECUTE FUNCTION engineer_action_log_snapshot_actor();

CREATE TABLE duplicate_candidates (
    duplicate_candidate_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alumni_id_1            bigint NOT NULL,
    alumni_id_2            bigint NOT NULL,
    match_reason           text,
    confidence_score       double precision,
    duplicate_status       varchar(100),
    reviewed_by_user_id    bigint,
    reviewed_at            timestamptz,
    created_at             timestamptz NOT NULL DEFAULT now(),
    updated_at             timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_duplicate_candidates_alumni_id_1 FOREIGN KEY (alumni_id_1) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT fk_duplicate_candidates_alumni_id_2 FOREIGN KEY (alumni_id_2) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT fk_duplicate_candidates_user_id FOREIGN KEY (reviewed_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL,
    CONSTRAINT chk_duplicate_candidates_distinct CHECK (alumni_id_1 <> alumni_id_2),
    -- Ordered + unique pair guard (#175): a pair is stored once, low id first, so
    -- (a,b) and (b,a) cannot both exist. See
    -- migrations/2026-07-03_fleet_audit_constraints_indexes.sql.
    CONSTRAINT ck_duplicate_candidates_ordered CHECK (alumni_id_1 < alumni_id_2),
    CONSTRAINT uq_duplicate_candidates_pair UNIQUE (alumni_id_1, alumni_id_2)
);

-- -----------------------------------------------------------------------------
-- Program engagement (NetTrek, conferences, mentorship, donations, leadership)
-- Dropdown option lists for the free-text fields below live in dropdowns.md;
-- they are deliberately NOT enforced as DB enums/constraints.
-- -----------------------------------------------------------------------------

CREATE TABLE alumni_program_engagement (
    engagement_profile_id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alumni_id                       bigint NOT NULL,
    source_id                       bigint,
    nettrek_host_willing            boolean NOT NULL DEFAULT false,
    finance_conference_willing      boolean NOT NULL DEFAULT false,
    mentor_willing                  boolean NOT NULL DEFAULT false,
    company_event_sponsor_willing   boolean NOT NULL DEFAULT false,
    guest_speaker_willing           boolean NOT NULL DEFAULT false,
    help_at_event_willing           boolean NOT NULL DEFAULT false,
    case_competition_host_willing   boolean NOT NULL DEFAULT false,
    women_in_finance_mentor_willing boolean NOT NULL DEFAULT false,
    hired_finance_intern            boolean NOT NULL DEFAULT false,
    hired_finance_full_time         boolean NOT NULL DEFAULT false,
    piff_donor                      boolean NOT NULL DEFAULT false,
    cfp_designation                 varchar(100),
    cfa_designation                 varchar(100),
    cpa_designation                 varchar(100),
    engagement_notes                text,
    created_at                      timestamptz NOT NULL DEFAULT now(),
    updated_at                      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_alumni_program_engagement_alumni_id FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT fk_alumni_program_engagement_source_id FOREIGN KEY (source_id) REFERENCES data_sources (source_id) ON DELETE SET NULL,
    CONSTRAINT uq_alumni_program_engagement UNIQUE (alumni_id)
);

CREATE TABLE alumni_mentor_industries (
    mentor_industry_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alumni_id          bigint NOT NULL,
    industry           varchar(100) NOT NULL,
    created_at         timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_alumni_mentor_industries_alumni_id FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT uq_alumni_mentor_industries UNIQUE (alumni_id, industry)
);

CREATE TABLE nettrek_hosting (
    nettrek_hosting_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alumni_id          bigint NOT NULL,
    source_id          bigint,
    host_year          int,
    host_company       varchar(255),
    notes              text,
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_nettrek_hosting_alumni_id FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT fk_nettrek_hosting_source_id FOREIGN KEY (source_id) REFERENCES data_sources (source_id) ON DELETE SET NULL
);

CREATE TABLE conference_participation (
    conference_participation_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alumni_id          bigint NOT NULL,
    conference         varchar(100) NOT NULL,
    participation_year int,
    created_at         timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_conference_participation_alumni_id FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT uq_conference_participation UNIQUE (alumni_id, conference, participation_year)
);

CREATE TABLE finance_society_leadership (
    finance_society_leadership_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alumni_id       bigint NOT NULL,
    leadership_role varchar(100) NOT NULL,
    role_year       int,
    created_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_finance_society_leadership_alumni_id FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE
);

CREATE TABLE bbq_attendance (
    bbq_attendance_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alumni_id         bigint NOT NULL,
    attended_year     int NOT NULL,
    created_at        timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_bbq_attendance_alumni_id FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT uq_bbq_attendance UNIQUE (alumni_id, attended_year)
);

-- -----------------------------------------------------------------------------
-- Reference data & application config
-- -----------------------------------------------------------------------------

-- Alumni-submitted internship / job opportunity links (#441). Many links per
-- alum, each with its own structure, so this does NOT fit the survey's "one
-- question = one column" rule and gets its own table and its own write path.
-- Two sources with two landing states: source='survey' lands 'pending' (a
-- PUBLIC, token-gated write) and source='staff' lands 'approved' (a staff member
-- typing it in IS the review). Moderation is PER LINK — the survey response
-- queue is all-or-nothing per submission and cannot express it.
-- `url` is attacker-supplied and rendered as an href to a signed-in staff
-- member; the column widths here are the persistence cap on a public write.
-- See migrations/2026-08-17_opportunity_links.sql and
-- app/services/opportunity_links.py.
CREATE TABLE opportunity_links (
    opportunity_link_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alumni_id            bigint NOT NULL,
    -- True = display under the alum's own current_employment.current_employer,
    -- resolved at read time (company_name is then NULL).
    is_own_company       boolean NOT NULL DEFAULT false,
    company_name         varchar(255),
    url                  varchar(2048) NOT NULL,
    location_city        varchar(100),
    location_state       varchar(100),
    -- Nullable and NEVER backfilled to 'United States' (#441 follow-up): a row
    -- written before the field existed has a genuinely unknown country, and an
    -- invented one is indistinguishable from a stated one forever after.
    location_country     varchar(100),
    role_type            varchar(20) NOT NULL,
    -- Application-level rule, deliberately NOT a CHECK: a new deadline must not
    -- be in the past (today IS accepted), but an EXISTING row whose deadline has
    -- since passed stays editable. A `current_date` CHECK is not immutable and
    -- would freeze exactly those rows. See
    -- app/schemas/opportunity_link.validate_application_deadline.
    application_deadline date,
    details              text,
    status               varchar(20) NOT NULL DEFAULT 'pending',
    source               varchar(20) NOT NULL,
    submitted_at         timestamptz NOT NULL DEFAULT now(),
    updated_at           timestamptz NOT NULL DEFAULT now(),
    created_by_user_id   bigint,
    reviewed_by_user_id  bigint,
    reviewed_at          timestamptz,
    CONSTRAINT fk_opportunity_links_alumni FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT fk_opportunity_links_created_by FOREIGN KEY (created_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL,
    CONSTRAINT fk_opportunity_links_reviewer FOREIGN KEY (reviewed_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL,
    CONSTRAINT ck_opportunity_links_status CHECK (status IN ('pending', 'approved', 'rejected')),
    CONSTRAINT ck_opportunity_links_source CHECK (source IN ('survey', 'staff')),
    CONSTRAINT ck_opportunity_links_role_type CHECK (role_type IN ('internship', 'full_time', 'both')),
    CONSTRAINT ck_opportunity_links_company CHECK (
        (is_own_company AND company_name IS NULL)
        OR (NOT is_own_company AND company_name IS NOT NULL)
    ),
    CONSTRAINT ck_opportunity_links_details_length CHECK (details IS NULL OR char_length(details) <= 2000),
    CONSTRAINT ck_opportunity_links_url_length CHECK (char_length(url) BETWEEN 1 AND 2048)
);
CREATE INDEX IF NOT EXISTS idx_opportunity_links_status_submitted ON opportunity_links (status, submitted_at DESC);
CREATE INDEX IF NOT EXISTS idx_opportunity_links_role_type ON opportunity_links (role_type);
CREATE INDEX IF NOT EXISTS idx_opportunity_links_alumni_id ON opportunity_links (alumni_id);

-- The 6pm job-posting digest to staff (#567). Single-row config: the staff
-- recipients set from the engineer console (empty = no digest; the #771
-- per-posting alert fires instead) and the digest's watermark. The send log is
-- one row per digest e-mail handed to Resend, counted into the survey's send
-- budget by survey_email.get_send_usage (same Resend account, same UTC-day
-- quota). No addresses in the log. See
-- migrations/2026-09-23_opportunity_link_digest.sql.
CREATE TABLE opportunity_link_digest_config (
    id                  int PRIMARY KEY DEFAULT 1,
    recipients          text[] NOT NULL DEFAULT '{}',
    reported_through    timestamptz,
    last_digest_on      date,
    updated_by_user_id  bigint,
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_opportunity_link_digest_config_singleton CHECK (id = 1),
    CONSTRAINT ck_opportunity_link_digest_config_recipients_max CHECK (cardinality(recipients) <= 10),
    CONSTRAINT fk_opportunity_link_digest_config_updated_by FOREIGN KEY (updated_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL
);

CREATE TABLE opportunity_link_digest_send_log (
    digest_send_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sent_at         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_opportunity_link_digest_send_log_sent_at ON opportunity_link_digest_send_log (sent_at);

-- The new-people survey (api#661). ONE shared link the career directors email to
-- people who are not in the database yet, and the HOLDING table for what they
-- submit. Nothing here is counted as an alum: a reviewer approves each
-- submission into a new record (alum or friend) or onto an existing one, or
-- rejects it. `payload`/`comments` are PII while pending and purged once the
-- submission is decided. See migrations/2026-11-10_new_people_survey.sql.
CREATE TABLE new_people_survey_link (
    id                  int PRIMARY KEY DEFAULT 1,
    link_key            varchar(128) NOT NULL,
    enabled             boolean NOT NULL DEFAULT false,
    updated_by_user_id  bigint,
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_new_people_survey_link_singleton CHECK (id = 1),
    CONSTRAINT ck_new_people_survey_link_key_length CHECK (char_length(link_key) BETWEEN 32 AND 128),
    CONSTRAINT fk_new_people_survey_link_updated_by FOREIGN KEY (updated_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL
);

CREATE TABLE new_people_submissions (
    submission_id       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind                varchar(10) NOT NULL,
    payload             jsonb,
    comments            text,
    fill_seconds        int,
    submitted_at        timestamptz NOT NULL DEFAULT now(),
    status              varchar(20) NOT NULL DEFAULT 'pending',
    decided_by_user_id  bigint,
    decided_at          timestamptz,
    alumni_id           bigint,
    CONSTRAINT ck_new_people_submissions_kind CHECK (kind IN ('alum', 'friend')),
    CONSTRAINT ck_new_people_submissions_status CHECK (status IN ('pending', 'approved', 'rejected')),
    CONSTRAINT ck_new_people_submissions_fill_seconds CHECK (fill_seconds IS NULL OR fill_seconds >= 0),
    CONSTRAINT ck_new_people_submissions_payload_state CHECK ((status = 'pending') = (payload IS NOT NULL)),
    CONSTRAINT ck_new_people_submissions_comments_purged CHECK (status = 'pending' OR comments IS NULL),
    CONSTRAINT fk_new_people_submissions_decided_by FOREIGN KEY (decided_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL,
    CONSTRAINT fk_new_people_submissions_alumni FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_new_people_submissions_status_submitted ON new_people_submissions (status, submitted_at);

-- Ledger of new-people survey invites emailed from the New people tab (api#661).
-- One row per email Resend accepted. NO ADDRESS: `email_hash` is sha256 (hex) of
-- the trimmed, lower-cased address. Counted into the shared Resend usage and used
-- for the 30-day "recently invited" skip. See
-- migrations/2026-11-10_new_people_invites.sql.
CREATE TABLE new_people_invites (
    invite_id        bigserial PRIMARY KEY,
    email_hash       text NOT NULL,
    sent_by_user_id  bigint,
    sent_at          timestamptz NOT NULL DEFAULT now(),
    resend_email_id  text,
    CONSTRAINT ck_new_people_invites_email_hash CHECK (email_hash ~ '^[0-9a-f]{64}$'),
    CONSTRAINT fk_new_people_invites_sent_by FOREIGN KEY (sent_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_new_people_invites_hash_sent ON new_people_invites (email_hash, sent_at DESC);
CREATE INDEX IF NOT EXISTS idx_new_people_invites_sent_at ON new_people_invites (sent_at);

-- One-off survey sends from an alum's profile (api#669). Kept OUT of
-- survey_send_log so a one-off never reads as the class campaign's stage row.
-- Counted into the shared Resend usage. See
-- migrations/2026-11-11_survey_one_off_sends.sql.
CREATE TABLE survey_one_off (
    survey_one_off_id  bigserial PRIMARY KEY,
    alumni_id          bigint NOT NULL,
    graduation_year    integer,  -- NULL for a friend with no year (#696)
    sent_by_user_id    bigint,
    started_at         timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT fk_survey_one_off_alumni FOREIGN KEY (alumni_id) REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT fk_survey_one_off_sent_by FOREIGN KEY (sent_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_survey_one_off_alumni_started ON survey_one_off (alumni_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_survey_one_off_started ON survey_one_off (started_at);

CREATE TABLE survey_one_off_send_log (
    survey_one_off_send_log_id  bigserial PRIMARY KEY,
    survey_one_off_id           bigint NOT NULL,
    stage                       smallint NOT NULL,
    sent_at                     timestamptz NOT NULL DEFAULT now(),
    resend_email_id             varchar(100),
    sent_to                     varchar(320),
    CONSTRAINT fk_survey_one_off_send_log_one_off FOREIGN KEY (survey_one_off_id) REFERENCES survey_one_off (survey_one_off_id) ON DELETE CASCADE,
    CONSTRAINT ck_survey_one_off_send_log_stage CHECK (stage IN (0, 1, 2)),
    CONSTRAINT uq_survey_one_off_send_log_stage UNIQUE (survey_one_off_id, stage)
);
CREATE INDEX IF NOT EXISTS idx_survey_one_off_send_log_sent_at ON survey_one_off_send_log (sent_at);
CREATE INDEX IF NOT EXISTS idx_survey_one_off_send_log_resend_email_id ON survey_one_off_send_log (resend_email_id);

-- Past survey campaigns (api#714): one row per (graduation_year, cycle_seq).
-- LIVE while frozen_at IS NULL (numbers computed on read); FROZEN when the cycle
-- ends (new cycle / delete), numbers written in the same transaction. Numbers
-- only, no per-person data. See migrations/2026-12-02_survey_campaign_history.sql.
CREATE TABLE survey_campaigns (
    survey_campaign_id  bigserial PRIMARY KEY,
    graduation_year     integer NOT NULL,
    cycle_seq           integer NOT NULL,
    label               varchar(120),
    start_date          date,
    end_date            date,
    final_status        varchar(20),
    frozen_at           timestamptz,
    frozen_reason       varchar(20),
    frozen_by_user_id   bigint,
    sent                integer,
    opened              integer,
    filled_out          integer,
    bounced             integer,
    -- The rest of the Progress row, frozen with it (2026-12-02_survey_campaign_progress_columns.sql).
    -- NULL on campaigns frozen before that migration.
    confirmed           integer,
    no_reply_yet        integer,
    awaiting_review     integer,
    applied             integer,
    rejected            integer,
    needs_follow_up     integer,
    median_fill_seconds double precision,
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_survey_campaigns_year_cycle UNIQUE (graduation_year, cycle_seq),
    CONSTRAINT ck_survey_campaigns_cycle CHECK (cycle_seq >= 1),
    CONSTRAINT ck_survey_campaigns_frozen_reason CHECK (frozen_reason IS NULL OR frozen_reason IN ('new_cycle', 'deleted')),
    CONSTRAINT ck_survey_campaigns_frozen_numbers CHECK (frozen_at IS NULL OR (sent IS NOT NULL AND filled_out IS NOT NULL AND bounced IS NOT NULL)),
    CONSTRAINT ck_survey_campaigns_counts CHECK ((sent IS NULL OR sent >= 0) AND (opened IS NULL OR opened >= 0) AND (filled_out IS NULL OR filled_out >= 0) AND (bounced IS NULL OR bounced >= 0)),
    CONSTRAINT ck_survey_campaigns_progress_counts CHECK ((confirmed IS NULL OR confirmed >= 0) AND (no_reply_yet IS NULL OR no_reply_yet >= 0) AND (awaiting_review IS NULL OR awaiting_review >= 0) AND (applied IS NULL OR applied >= 0) AND (rejected IS NULL OR rejected >= 0) AND (needs_follow_up IS NULL OR needs_follow_up >= 0) AND (median_fill_seconds IS NULL OR median_fill_seconds >= 0)),
    CONSTRAINT fk_survey_campaigns_frozen_by FOREIGN KEY (frozen_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL
);

-- Engineer-made campaign groups for comparing trends (api#714). Engineer-only.
CREATE TABLE survey_campaign_groups (
    survey_campaign_group_id  bigserial PRIMARY KEY,
    name                      varchar(120) NOT NULL,
    created_by_user_id        bigint,
    created_at                timestamptz NOT NULL DEFAULT now(),
    updated_at                timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_survey_campaign_groups_name CHECK (btrim(name) <> ''),
    CONSTRAINT fk_survey_campaign_groups_created_by FOREIGN KEY (created_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_survey_campaign_groups_name_lower ON survey_campaign_groups (lower(name));

CREATE TABLE survey_campaign_group_members (
    survey_campaign_group_id  bigint NOT NULL,
    survey_campaign_id        bigint NOT NULL,
    added_at                  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (survey_campaign_group_id, survey_campaign_id),
    CONSTRAINT fk_survey_campaign_group_members_group FOREIGN KEY (survey_campaign_group_id) REFERENCES survey_campaign_groups (survey_campaign_group_id) ON DELETE CASCADE,
    CONSTRAINT fk_survey_campaign_group_members_campaign FOREIGN KEY (survey_campaign_id) REFERENCES survey_campaigns (survey_campaign_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_survey_campaign_group_members_campaign ON survey_campaign_group_members (survey_campaign_id);

-- City -> lat/lng crosswalk backing the map radius/proximity search and the
-- county rollups (#151). Non-sensitive public US Census reference data, seeded
-- from the frontend crosswalk. Keys are normalized: city_norm = lower(trim(city)),
-- state = upper 2-letter. See migrations/2026-06-25_city_geo_crosswalk.sql and
-- 2026-06-26_city_geo_county_fips.sql.
CREATE TABLE city_geo (
    city_norm   text NOT NULL,
    state       char(2) NOT NULL,
    lat         double precision NOT NULL,
    lng         double precision NOT NULL,
    -- 5-digit county FIPS, so /geography/counties can aggregate nationwide.
    county_fips char(5),
    PRIMARY KEY (city_norm, state)
);

-- Engineer / super-admin-curated dashboard quick-filter presets: a label plus a
-- relative in-app deep link into a pre-filtered list. No active flag — admins
-- add, reorder and remove rows directly. See
-- migrations/2026-06-26_dashboard_presets.sql.
CREATE TABLE dashboard_presets (
    dashboard_preset_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    label               varchar(200) NOT NULL,
    href                varchar(500) NOT NULL,
    sort_order          integer NOT NULL DEFAULT 0,
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now()
);

-- API failure alerting (#444). One row per INCIDENT — a contiguous period of
-- server errors — not one row per error. At most one row per environment may be
-- open (`resolved_at IS NULL`), enforced by the partial unique index below, and
-- that constraint is what makes "one email per incident" true across concurrent
-- serverless instances that share no memory. Holds route TEMPLATES and status
-- codes only: its contents are emailed off-platform, so no PII may land here.
-- See migrations/2026-08-18_service_incidents.sql.
CREATE TABLE service_incidents (
    incident_id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    environment      varchar(40)  NOT NULL,
    started_at       timestamptz  NOT NULL DEFAULT now(),
    last_failure_at  timestamptz  NOT NULL DEFAULT now(),
    failure_count    integer      NOT NULL DEFAULT 1,
    first_path       varchar(200),
    last_path        varchar(200),
    status_code      integer,
    error_kind       varchar(100),
    alert_sent_at    timestamptz,
    recovery_sent_at timestamptz,
    resolved_at      timestamptz,
    created_at       timestamptz  NOT NULL DEFAULT now(),
    updated_at       timestamptz  NOT NULL DEFAULT now(),
    CONSTRAINT ck_service_incidents_failure_count CHECK (failure_count >= 0),
    CONSTRAINT ck_service_incidents_resolved_after_start
        CHECK (resolved_at IS NULL OR resolved_at >= started_at)
);

-- Login brute-force / credential-guessing detection (#456). One row per CAMPAIGN
-- from one source IP -- not one row per attempt -- created only once a source
-- crosses a threshold, so a row here always means something happened. At most one
-- row per (environment, ip_address) may be open (`resolved_at IS NULL`), enforced
-- by the partial unique index below, and that constraint is what makes "one alert
-- per campaign" true across concurrent serverless instances that share no memory.
-- Holds counts and a coarse IP geolocation only: its contents are emailed and
-- posted to Slack, and the ATTEMPTED ADDRESSES are deliberately NOT stored here
-- (they are unverified input and some belong to real people; they stay in
-- login_failures). See migrations/2026-08-19_login_abuse_incidents.sql.
CREATE TABLE login_abuse_incidents (
    abuse_incident_id    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    environment          varchar(40)  NOT NULL,
    ip_address           varchar(64)  NOT NULL,
    started_at           timestamptz  NOT NULL DEFAULT now(),
    last_seen_at         timestamptz  NOT NULL DEFAULT now(),
    attempt_count        integer      NOT NULL DEFAULT 0,
    distinct_email_count integer      NOT NULL DEFAULT 0,
    window_seconds       integer      NOT NULL,
    city                 varchar(128),
    region               varchar(128),
    country              varchar(64),
    pattern              varchar(64),
    alert_sent_at        timestamptz,
    resolved_at          timestamptz,
    created_at           timestamptz  NOT NULL DEFAULT now(),
    updated_at           timestamptz  NOT NULL DEFAULT now(),
    CONSTRAINT ck_login_abuse_counts
        CHECK (attempt_count >= 0 AND distinct_email_count >= 0),
    CONSTRAINT ck_login_abuse_resolved_after_start
        CHECK (resolved_at IS NULL OR resolved_at >= started_at)
);

-- Automatic, self-expiring login blocks (#457). One row per BLOCKED SOURCE per
-- environment -- not one per attempt -- written only when a source crosses the
-- SAME threshold that opens a login_abuse_incidents row, so the block, the alert
-- and the console's attack table are one decision. At most one un-lifted row per
-- (environment, ip_address), enforced by the partial unique index below.
--
-- `blocked_until` is NOT NULL and every read carries `AND blocked_until > now()`:
-- a block lapses because time passed, not because a cleanup job ran, and there is
-- no way to spell a permanent block. `ck_login_ip_blocks_bounded` caps any single
-- block at 24 hours.
--
-- ⚠️ `ip_address` is CLIENT-SUPPLIED (copied from login_failures, which the
-- frontend fills from x-forwarded-for). The statement that writes this table
-- therefore refuses to block an address with a recent successful sign-in, or any
-- address an engineer has ever signed in from -- otherwise a forged header would
-- turn a failed attack into a lockout of the staff. See
-- app/services/login_block.py and migrations/2026-08-19_login_ip_blocks.sql.
CREATE TABLE login_ip_blocks (
    block_id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    environment          varchar(40)  NOT NULL,
    ip_address           varchar(64)  NOT NULL,
    blocked_at           timestamptz  NOT NULL DEFAULT now(),
    blocked_until        timestamptz  NOT NULL,
    attempt_count        integer      NOT NULL DEFAULT 0,
    distinct_email_count integer      NOT NULL DEFAULT 0,
    pattern              varchar(64),
    abuse_incident_id    bigint,
    lifted_at            timestamptz,
    lifted_by_user_id    bigint REFERENCES users(user_id) ON DELETE SET NULL,
    created_at           timestamptz  NOT NULL DEFAULT now(),
    updated_at           timestamptz  NOT NULL DEFAULT now(),
    CONSTRAINT ck_login_ip_blocks_counts
        CHECK (attempt_count >= 0 AND distinct_email_count >= 0),
    CONSTRAINT ck_login_ip_blocks_expiry_after_start
        CHECK (blocked_until > blocked_at),
    CONSTRAINT ck_login_ip_blocks_bounded
        CHECK (blocked_until <= blocked_at + interval '24 hours')
);

-- Owner-editable wording for the Slack alerts (2026-08-20). ONE ROW PER MESSAGE
-- KIND, and a row is an OVERRIDE: every kind also has a built-in default
-- compiled into app/services/alert_templates.py, so an empty table, an
-- unreadable one, or no table at all means the alerts say exactly what they said
-- before this feature existed. `body` is literal text plus named {placeholders}
-- substituted by an explicit scan in Python (never str.format / f-strings /
-- eval), and only the names a message kind declares can resolve.
--
-- ⚠️ NO PLACEHOLDER CAN REACH AN ATTEMPTED EMAIL ADDRESS, and none may ever be
-- added. `{addresses}` is the COUNT. Same rule as login_abuse_incidents and
-- login_ip_blocks: those addresses are unverified strings a stranger typed, some
-- belong to real people, and a list of them in a Slack channel is an enumeration
-- oracle. See migrations/2026-08-20_alert_templates.sql.
CREATE TABLE alert_message_templates (
    template_id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    template_key       varchar(64)  NOT NULL,
    body               text         NOT NULL,
    updated_by_user_id bigint REFERENCES users(user_id) ON DELETE SET NULL,
    created_at         timestamptz  NOT NULL DEFAULT now(),
    updated_at         timestamptz  NOT NULL DEFAULT now(),
    CONSTRAINT ck_alert_templates_length
        CHECK (char_length(body) BETWEEN 1 AND 500),
    CONSTRAINT ck_alert_templates_visible
        CHECK (body ~ '^[^[:cntrl:]]+$')
);

-- -----------------------------------------------------------------------------
-- Indexes on foreign keys / common lookups
-- -----------------------------------------------------------------------------

CREATE INDEX idx_user_roles_user_id              ON user_roles (user_id);
-- Retention purge on the rolling failed-login counter filters on this (#423);
-- see migrations/2026-08-07_schema_migrations_rls_and_login_retention.sql.
CREATE INDEX idx_login_attempts_last_failed_at   ON login_attempts (last_failed_at);
CREATE INDEX idx_user_roles_role_id              ON user_roles (role_id);
CREATE INDEX ix_role_capabilities_role_id        ON role_capabilities (role_id);
CREATE INDEX idx_import_batches_user_id          ON import_batches (imported_by_user_id);
CREATE INDEX idx_import_batches_source_id        ON import_batches (source_id);
CREATE INDEX idx_alumni_source_id                ON alumni (source_id);
CREATE INDEX idx_alumni_last_name                ON alumni (last_name);
CREATE INDEX idx_alumni_byu_id                   ON alumni (byu_id);
CREATE INDEX idx_alumni_net_id                   ON alumni (net_id);
-- Case-insensitive mst_id lookup (#172).
CREATE INDEX IF NOT EXISTS idx_alumni_mst_id_lower
    ON alumni (lower(trim(mst_id))) WHERE mst_id IS NOT NULL;
-- Graduation-year filter + (archived,is_alumni) hot-path predicate (#175).
CREATE INDEX IF NOT EXISTS idx_alumni_graduation_year   ON alumni (graduation_year);
CREATE INDEX IF NOT EXISTS idx_alumni_archived_is_alumni ON alumni (archived, is_alumni);
CREATE INDEX idx_alumni_contact_info_alumni_id   ON alumni_contact_info (alumni_id);
CREATE INDEX idx_alumni_contact_info_state        ON alumni_contact_info (state);
CREATE INDEX idx_alumni_contact_info_city_state   ON alumni_contact_info (city, state);
CREATE INDEX IF NOT EXISTS idx_alumni_contact_info_country ON alumni_contact_info (country);
-- Expression indexes matching the normalized geography GROUP BYs (#186).
CREATE INDEX IF NOT EXISTS idx_alumni_contact_info_state_norm      ON alumni_contact_info (upper(trim(state)));
CREATE INDEX IF NOT EXISTS idx_alumni_contact_info_city_state_norm ON alumni_contact_info (lower(trim(city)), upper(trim(state)));
CREATE INDEX idx_current_employment_alumni_id    ON current_employment (alumni_id);
CREATE INDEX idx_current_employment_employer      ON current_employment (current_employer);
CREATE INDEX idx_current_employment_industry      ON current_employment (current_industry);
CREATE INDEX IF NOT EXISTS idx_current_employment_state ON current_employment (current_state);
-- Work-location indexes (#287): current_employment is the location record the
-- geography map / geocoded search / dashboard by-state read, so it carries the
-- same query load alumni_contact_info's geography indexes above used to.
CREATE INDEX IF NOT EXISTS idx_current_employment_city_state   ON current_employment (current_city, current_state);
CREATE INDEX IF NOT EXISTS idx_current_employment_country      ON current_employment (current_country);
CREATE INDEX IF NOT EXISTS idx_current_employment_state_norm      ON current_employment (upper(trim(current_state)));
CREATE INDEX IF NOT EXISTS idx_current_employment_city_state_norm ON current_employment (lower(trim(current_city)), upper(trim(current_state)));
CREATE INDEX idx_education_history_alumni_id     ON education_history (alumni_id);
CREATE INDEX idx_employment_history_alumni_id    ON employment_history (alumni_id);
CREATE INDEX idx_verification_log_alumni_id      ON verification_log (alumni_id);
CREATE INDEX idx_alumni_engagement_alumni_id     ON alumni_engagement (alumni_id);
CREATE INDEX idx_research_tracking_alumni_id     ON research_tracking (alumni_id);
CREATE INDEX idx_alumni_tags_alumni_id           ON alumni_tags (alumni_id);
CREATE INDEX idx_alumni_tags_tag_id              ON alumni_tags (tag_id);
CREATE INDEX idx_alumni_status_labels_alumni_id  ON alumni_status_labels (alumni_id);
CREATE INDEX idx_interactions_alumni_id          ON interactions (alumni_id);
-- Dashboard last-contacted anti-joins filter on alumni_id + date (#186).
CREATE INDEX idx_interactions_alumni_id_date     ON interactions (alumni_id, interaction_date_time);
CREATE INDEX idx_follow_up_tasks_alumni_id       ON follow_up_tasks (alumni_id);
CREATE INDEX idx_event_attendance_event_id       ON event_attendance (event_id);
CREATE INDEX idx_event_attendance_alumni_id      ON event_attendance (alumni_id);
CREATE INDEX idx_surveys_alumni_id               ON surveys (alumni_id);
CREATE INDEX idx_attachments_alumni_id           ON attachments (alumni_id);
CREATE INDEX idx_audit_logs_entity              ON audit_logs (entity_type, entity_id);
CREATE INDEX idx_audit_logs_created_at          ON audit_logs (created_at DESC);
-- Per-record version history, newest first (#45). Supersedes idx_audit_logs_entity
-- (same leading columns); that one is kept until a deliberate drop.
CREATE INDEX idx_audit_logs_entity_created_at   ON audit_logs (entity_type, entity_id, created_at DESC);
CREATE INDEX idx_duplicate_candidates_alumni_1   ON duplicate_candidates (alumni_id_1);
CREATE INDEX idx_duplicate_candidates_alumni_2   ON duplicate_candidates (alumni_id_2);
CREATE INDEX idx_alumni_program_engagement_alumni_id  ON alumni_program_engagement (alumni_id);
CREATE INDEX idx_alumni_mentor_industries_alumni_id   ON alumni_mentor_industries (alumni_id);
CREATE INDEX idx_nettrek_hosting_alumni_id            ON nettrek_hosting (alumni_id);
CREATE INDEX idx_conference_participation_alumni_id   ON conference_participation (alumni_id);
CREATE INDEX idx_finance_society_leadership_alumni_id ON finance_society_leadership (alumni_id);
CREATE INDEX idx_bbq_attendance_alumni_id             ON bbq_attendance (alumni_id);
CREATE INDEX idx_notes_alumni_id                      ON notes (alumni_id);
CREATE INDEX idx_notes_interaction_id                 ON notes (interaction_id);
CREATE INDEX idx_notes_event_id                       ON notes (event_id);
CREATE INDEX idx_donations_alumni_id                  ON donations (alumni_id);
CREATE INDEX idx_donations_year                       ON donations (donation_year);

-- THE dedup constraint behind #444: at most one OPEN incident per environment,
-- so concurrent serverless instances observing the same outage can only ever
-- open one of them (the rest hit ON CONFLICT DO NOTHING) and only one email
-- goes out. Removing this index turns the feature into one email per instance.
CREATE UNIQUE INDEX uq_service_incidents_open
    ON service_incidents (environment) WHERE resolved_at IS NULL;
CREATE INDEX idx_service_incidents_started_at ON service_incidents (started_at DESC);
-- Login abuse detection (#456): one open incident per source per environment is
-- the dedup that makes 750 attempts produce one alert.
CREATE UNIQUE INDEX uq_login_abuse_open
    ON login_abuse_incidents (environment, ip_address) WHERE resolved_at IS NULL;
CREATE INDEX idx_login_abuse_started_at ON login_abuse_incidents (started_at DESC);
-- Automatic login blocking (#457): at most one un-lifted block per source per
-- environment, so concurrent serverless instances re-arm one row instead of
-- inserting twenty. This is the index the service's ON CONFLICT clause infers.
CREATE UNIQUE INDEX uq_login_ip_blocks_active
    ON login_ip_blocks (environment, ip_address) WHERE lifted_at IS NULL;
CREATE INDEX idx_login_ip_blocks_blocked_at ON login_ip_blocks (blocked_at DESC);
CREATE INDEX idx_login_ip_blocks_lifted
    ON login_ip_blocks (environment, ip_address, lifted_at DESC)
    WHERE lifted_at IS NOT NULL;
-- THE SHIELD'S INDEX (#457). "Has this address signed in successfully lately?"
-- is a NOT EXISTS over login_events evaluated inside the INSERT that creates a
-- block -- on an unauthenticated public route, under exactly the flood it
-- polices. Without it that is a sequential scan of the whole sign-in history.
CREATE INDEX idx_login_events_ip_occurred ON login_events (ip_address, occurred_at DESC);
-- One template row per message kind (2026-08-20). This is the index the
-- editor's `INSERT ... ON CONFLICT (template_key) DO UPDATE` infers, which is
-- what makes saving the same kind twice an update rather than a second row.
CREATE UNIQUE INDEX uq_alert_templates_key
    ON alert_message_templates (template_key);

-- city_geo lookups: by state for the map's per-state work, by county FIPS for
-- the county rollups.
CREATE INDEX idx_city_geo_state                       ON city_geo (state);
CREATE INDEX idx_city_geo_county                      ON city_geo (county_fips);

-- Conference-attendee matching (#612). Expression indexes matching the
-- normalized exact-equality legs the matcher emits; see
-- migrations/2026-08-04_attendee_match_indexes.sql for why they must match the
-- emitted SQL verbatim.
CREATE INDEX idx_alumni_last_name_norm                ON alumni (lower(trim(last_name)));
CREATE INDEX idx_alumni_birth_name_norm               ON alumni (lower(trim(birth_name)));
CREATE INDEX idx_alumni_first_name_norm               ON alumni (lower(trim(first_name)));
CREATE INDEX idx_alumni_preferred_first_name_norm     ON alumni (lower(trim(preferred_first_name)));
CREATE INDEX idx_alumni_contact_info_personal_email_norm ON alumni_contact_info (lower(trim(personal_email)));
CREATE INDEX idx_alumni_contact_info_work_email_norm     ON alumni_contact_info (lower(trim(work_email)));

-- Free-text alumni search (#620). ``alumni_search_norm`` is the canonical
-- normal form both sides of every comparison collapse to (accents folded, case
-- folded, every non-alphanumeric character deleted) and the GIN trigram indexes
-- are what make the exact / prefix / contains / similar legs index scans rather
-- than a sequential scan. See migrations/2026-08-05_fuzzy_alumni_search.sql --
-- the index expressions must match the emitted SQL verbatim.
CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA extensions;
CREATE EXTENSION IF NOT EXISTS unaccent WITH SCHEMA extensions;

CREATE OR REPLACE FUNCTION public.immutable_unaccent(text)
RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE STRICT AS $$
    SELECT extensions.unaccent('extensions.unaccent'::regdictionary, $1)
$$;

CREATE OR REPLACE FUNCTION public.alumni_search_norm(text)
RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT regexp_replace(
        lower(public.immutable_unaccent(coalesce($1, ''))),
        '[^a-z0-9]+', '', 'g'
    )
$$;

CREATE INDEX idx_alumni_first_name_trgm             ON alumni USING gin (public.alumni_search_norm(first_name) extensions.gin_trgm_ops);
CREATE INDEX idx_alumni_middle_name_trgm            ON alumni USING gin (public.alumni_search_norm(middle_name) extensions.gin_trgm_ops);
CREATE INDEX idx_alumni_last_name_trgm              ON alumni USING gin (public.alumni_search_norm(last_name) extensions.gin_trgm_ops);
CREATE INDEX idx_alumni_preferred_first_name_trgm   ON alumni USING gin (public.alumni_search_norm(preferred_first_name) extensions.gin_trgm_ops);
CREATE INDEX idx_alumni_birth_name_trgm             ON alumni USING gin (public.alumni_search_norm(birth_name) extensions.gin_trgm_ops);
CREATE INDEX idx_alumni_other_designations_trgm     ON alumni USING gin (public.alumni_search_norm(other_designations) extensions.gin_trgm_ops);
CREATE INDEX idx_alumni_byu_id_trgm                 ON alumni USING gin (public.alumni_search_norm(byu_id) extensions.gin_trgm_ops);
CREATE INDEX idx_alumni_net_id_trgm                 ON alumni USING gin (public.alumni_search_norm(net_id) extensions.gin_trgm_ops);
CREATE INDEX idx_current_employment_employer_trgm            ON current_employment USING gin (public.alumni_search_norm(current_employer) extensions.gin_trgm_ops);
CREATE INDEX idx_current_employment_title_trgm               ON current_employment USING gin (public.alumni_search_norm(current_title) extensions.gin_trgm_ops);
CREATE INDEX idx_current_employment_city_trgm                ON current_employment USING gin (public.alumni_search_norm(current_city) extensions.gin_trgm_ops);
CREATE INDEX idx_current_employment_state_trgm               ON current_employment USING gin (public.alumni_search_norm(current_state) extensions.gin_trgm_ops);
CREATE INDEX idx_current_employment_country_trgm             ON current_employment USING gin (public.alumni_search_norm(current_country) extensions.gin_trgm_ops);
CREATE INDEX idx_current_employment_industry_trgm            ON current_employment USING gin (public.alumni_search_norm(current_industry) extensions.gin_trgm_ops);
CREATE INDEX idx_current_employment_industry_secondary_trgm  ON current_employment USING gin (public.alumni_search_norm(current_industry_secondary) extensions.gin_trgm_ops);
CREATE INDEX idx_employment_history_employer_trgm            ON employment_history USING gin (public.alumni_search_norm(employer_name) extensions.gin_trgm_ops);

COMMIT;
