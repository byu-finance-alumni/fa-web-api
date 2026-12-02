-- =============================================================================
-- Migration: keep past survey campaigns + engineer campaign groups (api#714)
-- Date: 2026-12-02
-- -----------------------------------------------------------------------------
-- WHY. Every Progress count is scoped to a graduation year's CURRENT cycle, so
-- "Start new survey cycle" made the previous campaign's numbers unreportable.
--
-- `survey_campaigns`  one row per (graduation_year, cycle_seq).
--     LIVE   (frozen_at IS NULL): the year's running campaign. Numbers are NOT
--            stored; the API computes them on every read with the Progress
--            table's own rules, so a running campaign is never stale.
--     FROZEN (frozen_at set): the cycle ended. `start_new_cycle` and
--            `delete_schedule` write sent / filled_out / bounced in the SAME
--            transaction that advances / retires the cycle.
--     NUMBERS ONLY — no alumni ids or contact data. `opened` is NULL: opens
--     are not tracked anywhere today.
-- `survey_campaign_groups` / `survey_campaign_group_members`
--     engineer-made sets of campaigns compared as one. Engineer-only in the API.
--
-- BACKFILL. One LIVE row per existing `survey_schedule` (its current cycle).
-- Deliberately NOT frozen: those campaigns are still running, and a frozen copy
-- would be stale tomorrow. They freeze, with their final numbers, when their
-- cycle ends. (Earlier, already-advanced/deleted cycles are not backfilled:
-- their replies cannot be attributed to a cycle after the fact.)
-- The API also re-creates any missing live row on read, so this is idempotent
-- either way.
--
-- SECURITY: deny-all RLS (no policies), registered in database/rls_lockdown.sql.
-- PURELY ADDITIVE: three new tables + one INSERT into the first.
-- SAFE TO RE-RUN: IF NOT EXISTS everywhere; the backfill is ON CONFLICT DO NOTHING.
-- =============================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS survey_campaigns (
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
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_survey_campaigns_year_cycle UNIQUE (graduation_year, cycle_seq),
    CONSTRAINT ck_survey_campaigns_cycle CHECK (cycle_seq >= 1),
    CONSTRAINT ck_survey_campaigns_frozen_reason
        CHECK (frozen_reason IS NULL OR frozen_reason IN ('new_cycle', 'deleted')),
    -- A frozen campaign always carries its numbers.
    CONSTRAINT ck_survey_campaigns_frozen_numbers CHECK (
        frozen_at IS NULL
        OR (sent IS NOT NULL AND filled_out IS NOT NULL AND bounced IS NOT NULL)
    ),
    CONSTRAINT ck_survey_campaigns_counts CHECK (
        (sent IS NULL OR sent >= 0) AND (opened IS NULL OR opened >= 0)
        AND (filled_out IS NULL OR filled_out >= 0) AND (bounced IS NULL OR bounced >= 0)
    ),
    CONSTRAINT fk_survey_campaigns_frozen_by
        FOREIGN KEY (frozen_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS survey_campaign_groups (
    survey_campaign_group_id  bigserial PRIMARY KEY,
    name                      varchar(120) NOT NULL,
    created_by_user_id        bigint,
    created_at                timestamptz NOT NULL DEFAULT now(),
    updated_at                timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_survey_campaign_groups_name CHECK (btrim(name) <> ''),
    CONSTRAINT fk_survey_campaign_groups_created_by
        FOREIGN KEY (created_by_user_id) REFERENCES users (user_id) ON DELETE SET NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_survey_campaign_groups_name_lower
    ON survey_campaign_groups (lower(name));

CREATE TABLE IF NOT EXISTS survey_campaign_group_members (
    survey_campaign_group_id  bigint NOT NULL,
    survey_campaign_id        bigint NOT NULL,
    added_at                  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (survey_campaign_group_id, survey_campaign_id),
    CONSTRAINT fk_survey_campaign_group_members_group
        FOREIGN KEY (survey_campaign_group_id)
        REFERENCES survey_campaign_groups (survey_campaign_group_id) ON DELETE CASCADE,
    CONSTRAINT fk_survey_campaign_group_members_campaign
        FOREIGN KEY (survey_campaign_id)
        REFERENCES survey_campaigns (survey_campaign_id) ON DELETE CASCADE
);
-- "Which groups is this campaign in" (the PK covers the other direction).
CREATE INDEX IF NOT EXISTS idx_survey_campaign_group_members_campaign
    ON survey_campaign_group_members (survey_campaign_id);

ALTER TABLE survey_campaigns ENABLE ROW LEVEL SECURITY;
ALTER TABLE survey_campaign_groups ENABLE ROW LEVEL SECURITY;
ALTER TABLE survey_campaign_group_members ENABLE ROW LEVEL SECURITY;

-- Backfill: a LIVE row for every year's current campaign (see header).
INSERT INTO survey_campaigns (graduation_year, cycle_seq)
SELECT graduation_year, cycle_seq FROM survey_schedule
ON CONFLICT ON CONSTRAINT uq_survey_campaigns_year_cycle DO NOTHING;

COMMIT;

-- =============================================================================
-- ROLLBACK (by hand):
--   DROP TABLE IF EXISTS survey_campaign_group_members;
--   DROP TABLE IF EXISTS survey_campaign_groups;
--   DROP TABLE IF EXISTS survey_campaigns;
-- Frozen past-campaign numbers are lost with it; nothing else is affected.
-- =============================================================================

-- VERIFY:
-- SELECT graduation_year, cycle_seq, frozen_at IS NULL AS live FROM survey_campaigns
--  ORDER BY graduation_year DESC, cycle_seq DESC;
