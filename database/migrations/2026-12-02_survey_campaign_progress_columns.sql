-- =============================================================================
-- Migration: freeze the FULL Progress row onto a past survey campaign
-- Date: 2026-12-02
-- -----------------------------------------------------------------------------
-- WHY. The Survey tab's campaign-group boxes are copies of the Campaign Progress
-- table. api#714 froze only sent / filled_out / bounced when a cycle ended, so a
-- past campaign could not fill the other Progress columns. From now on the
-- freeze (start_new_cycle / delete_schedule) also stores:
--
--   confirmed            "Looks good"
--   no_reply_yet         "No reply yet"   (emailed - replied, as the table shows it)
--   awaiting_review      "To review"
--   applied              "Applied"
--   rejected             "Rejected"
--   needs_follow_up      "Needs follow-up" (the Progress non_responders count)
--   median_fill_seconds  "Median time to complete" (NULL = no usable fill time)
--
-- Status was already kept (final_status); Emailed = sent, Replied = filled_out.
--
-- NUMBERS ONLY, no per-person data. All columns are NULLABLE: campaigns frozen
-- before this migration have NULL here and the UI shows a dash for them.
--
-- PURELY ADDITIVE (new nullable columns + a widened CHECK). Old code keeps
-- working against the new schema; the new code needs these columns, so this
-- migration must reach a database BEFORE the code does.
-- SAFE TO RE-RUN: ADD COLUMN IF NOT EXISTS; the CHECK is dropped-if-exists and
-- re-added.
-- =============================================================================

BEGIN;

ALTER TABLE survey_campaigns ADD COLUMN IF NOT EXISTS confirmed integer;
ALTER TABLE survey_campaigns ADD COLUMN IF NOT EXISTS no_reply_yet integer;
ALTER TABLE survey_campaigns ADD COLUMN IF NOT EXISTS awaiting_review integer;
ALTER TABLE survey_campaigns ADD COLUMN IF NOT EXISTS applied integer;
ALTER TABLE survey_campaigns ADD COLUMN IF NOT EXISTS rejected integer;
ALTER TABLE survey_campaigns ADD COLUMN IF NOT EXISTS needs_follow_up integer;
ALTER TABLE survey_campaigns ADD COLUMN IF NOT EXISTS median_fill_seconds double precision;

ALTER TABLE survey_campaigns DROP CONSTRAINT IF EXISTS ck_survey_campaigns_progress_counts;
ALTER TABLE survey_campaigns ADD CONSTRAINT ck_survey_campaigns_progress_counts CHECK (
    (confirmed IS NULL OR confirmed >= 0)
    AND (no_reply_yet IS NULL OR no_reply_yet >= 0)
    AND (awaiting_review IS NULL OR awaiting_review >= 0)
    AND (applied IS NULL OR applied >= 0)
    AND (rejected IS NULL OR rejected >= 0)
    AND (needs_follow_up IS NULL OR needs_follow_up >= 0)
    AND (median_fill_seconds IS NULL OR median_fill_seconds >= 0)
);

COMMIT;

-- =============================================================================
-- ROLLBACK (by hand):
--   ALTER TABLE survey_campaigns DROP CONSTRAINT IF EXISTS ck_survey_campaigns_progress_counts;
--   ALTER TABLE survey_campaigns
--     DROP COLUMN IF EXISTS confirmed, DROP COLUMN IF EXISTS no_reply_yet,
--     DROP COLUMN IF EXISTS awaiting_review, DROP COLUMN IF EXISTS applied,
--     DROP COLUMN IF EXISTS rejected, DROP COLUMN IF EXISTS needs_follow_up,
--     DROP COLUMN IF EXISTS median_fill_seconds;
-- (Retire the code that reads them first.)
-- =============================================================================

-- VERIFY:
-- SELECT graduation_year, cycle_seq, frozen_at IS NULL AS live, sent, filled_out,
--        confirmed, no_reply_yet, awaiting_review, applied, rejected,
--        needs_follow_up, median_fill_seconds
--   FROM survey_campaigns ORDER BY graduation_year DESC, cycle_seq DESC;
