-- =============================================================================
-- Migration: count failed sign-ins per email AND source address
-- Date: 2026-12-31
-- -----------------------------------------------------------------------------
-- WHY. `login_attempts` held one rolling counter per email, so a cooldown
-- applied to that email from everywhere. The counter is now kept per
-- (email, source address), so a cooldown applies only to sign-ins from the
-- address its failures were reported for (app/services/login_lockout.py).
--
--   ip_address   the source address the app forwards, normalised by the API.
--                '' = no usable address was forwarded. NOT NULL because it is
--                part of the primary key.
--
-- APPLY THIS BEFORE THE CODE THAT USES IT. The previous code keeps working
-- against the new schema: it inserts without `ip_address` (so the row gets '')
-- and selects/updates/deletes by `email_lc`, which still matches at most the one
-- '' row it wrote itself. The new code needs the column.
--
-- Existing rows keep their counts under ''. They are at most an hour old (the
-- rolling window) and are removed by the normal purge.
--
-- LOCKING: brief ACCESS EXCLUSIVE lock on a very small table.
-- SAFE TO RE-RUN: ADD COLUMN IF NOT EXISTS, and the primary key is replaced only
-- when it is not already (email_lc, ip_address). RLS is unchanged (deny-all).
-- =============================================================================

BEGIN;

ALTER TABLE login_attempts
    ADD COLUMN IF NOT EXISTS ip_address text NOT NULL DEFAULT '';

DO $$
DECLARE
    pk_name    text;
    pk_columns text[];
BEGIN
    SELECT c.conname::text, array_agg(a.attname::text ORDER BY k.ord)
      INTO pk_name, pk_columns
      FROM pg_constraint c
      CROSS JOIN LATERAL unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord)
      JOIN pg_attribute a
        ON a.attrelid = c.conrelid AND a.attnum = k.attnum
     WHERE c.conrelid = 'login_attempts'::regclass
       AND c.contype = 'p'
     GROUP BY c.conname;

    IF pk_columns IS DISTINCT FROM ARRAY['email_lc', 'ip_address']::text[] THEN
        IF pk_name IS NOT NULL THEN
            EXECUTE format('ALTER TABLE login_attempts DROP CONSTRAINT %I', pk_name);
        END IF;
        ALTER TABLE login_attempts
            ADD CONSTRAINT login_attempts_pkey PRIMARY KEY (email_lc, ip_address);
    END IF;
END $$;

COMMIT;

-- =============================================================================
-- ROLLBACK (run by hand if this must be undone). Rolling back the CODE only
-- needs the DELETE: the previous code expects at most one row per email.
--   BEGIN;
--   DELETE FROM login_attempts WHERE ip_address <> '';
--   ALTER TABLE login_attempts DROP CONSTRAINT login_attempts_pkey;
--   ALTER TABLE login_attempts ADD CONSTRAINT login_attempts_pkey PRIMARY KEY (email_lc);
--   ALTER TABLE login_attempts DROP COLUMN ip_address;
--   COMMIT;
-- =============================================================================

-- VERIFY:
-- SELECT pg_get_constraintdef(oid) FROM pg_constraint
--  WHERE conrelid = 'login_attempts'::regclass AND contype = 'p';
-- -- expected: PRIMARY KEY (email_lc, ip_address)
