-- =============================================================================
-- Migration: custom engagements on the alum profile (api#744)
-- Date: 2026-12-10
-- -----------------------------------------------------------------------------
-- WHY. The profile's "Engagement history" chip row (api#715) is derived from
-- interactions and event attendance. Staff also want to record things that are
-- neither, in their own words ("Case competition host") with a month and year.
-- One row here = one such engagement. The profile shows them as chips in the
-- same row; the same label on several rows collapses into one chip whose hover
-- lists every month/year.
--
-- WHO. Same capability as adding an interaction (`interactions.create`, held
-- by every role by default, professors included). Deleting someone else's row
-- additionally needs `alumni.edit`, exactly like interactions. Enforced in the
-- API; this table carries no policy of its own.
--
-- SECURITY: deny-all RLS (no policies), registered in database/rls_lockdown.sql
-- like every other table. The app connects as the table owner and bypasses RLS.
--
-- PURELY ADDITIVE: one new table, nothing existing touched, nothing backfilled.
-- Old code never reads it.
--
-- SAFE TO RE-RUN: CREATE ... IF NOT EXISTS; the RLS enable is idempotent.
--
-- NOT RUN by this agent against any DB (dev or prod). Apply via the normal
-- migration path.
-- =============================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS custom_engagements (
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
    CONSTRAINT fk_custom_engagements_alumni_id
        FOREIGN KEY (alumni_id)
        REFERENCES alumni (alumni_id) ON DELETE CASCADE,
    CONSTRAINT fk_custom_engagements_created_by
        FOREIGN KEY (created_by_user_id)
        REFERENCES users (user_id) ON DELETE SET NULL
);

-- Every read is "this alum's engagements".
CREATE INDEX IF NOT EXISTS idx_custom_engagements_alumni_id
    ON custom_engagements (alumni_id);

ALTER TABLE custom_engagements ENABLE ROW LEVEL SECURITY;

COMMIT;

-- =============================================================================
-- ROLLBACK (run by hand if this must be undone):
--   DROP TABLE IF EXISTS custom_engagements;
-- Every custom engagement chip disappears from every profile.
-- =============================================================================

-- =============================================================================
-- VERIFY (run after committing):
-- =============================================================================
-- SELECT tablename, rowsecurity FROM pg_tables
--  WHERE schemaname = 'public' AND tablename = 'custom_engagements';
-- SELECT count(*) FROM custom_engagements;
