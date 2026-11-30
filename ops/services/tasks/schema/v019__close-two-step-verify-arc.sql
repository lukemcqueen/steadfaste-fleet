-- ============================================================================
-- tasks schema v019 — close the two-step verify arc (report → reject → self-approve)
--
-- THE HOLE THIS CLOSES (reported by Titus Pi 2026-10-26, re-verified live 2026-11-30
-- on the deployed store at v018): v014 gates `review → completed` on
-- verify_capable_for, but the arc is walkable in two steps. Measured on a throwaway
-- row (933018c3, now cancelled) through the sanctioned MCP surface:
--
--   report (in_progress → review)   ✅  (report_done, own work)
--   review → in_progress            ✅  (the reject/stale arc — v014 deliberately open)
--   in_progress → completed         ✅  ("a worker finishing its own work")
--
-- All three edges are legal individually, so the COMPOSITION completes a reported
-- slice without any verification — self-graded work wearing the same status as
-- verified work, which is the one thing `review` exists to prevent. v017/v018 kept
-- the individual edges open for their legitimate reasons (reject/stale re-queue,
-- direct completion of never-reported work) but never addressed the composition,
-- and task-mcp.py:477's "nothing completes it for you" overclaimed.
--
-- WHAT THIS DOES — a report marker, then a gate on the second step
--   1. `reported_at` is recorded when the row ENTERS review. It lives in the
--      BEFORE UPDATE trigger (check_transition), not in report_done, so EVERY path
--      into review — report_done, task_upsert, a raw UPDATE — sets it. The trigger
--      is the single choke point every write path funnels through (v005 already
--      declares it authoritative), which is exactly the FINDINGS' raw-SQL concern.
--   2. `in_progress → completed` on a row whose reported_at IS NOT NULL now
--      requires verify_capable_for — the SAME predicate v018 uses for the direct
--      arc. A reported slice can only complete through verification (orchestrator,
--      designated verifier of non-own work, or a recorded per-slice grant); the
--      reject/stale arc (review → in_progress) stays open, and a rejected slice
--      must re-report and be re-verified rather than silently complete.
--
-- WHAT THIS DOES NOT CHANGE (measured, not assumed)
--   * in_progress → completed on a NEVER-REPORTED row (reported_at IS NULL) is
--     untouched — the "worker finishing its own work before reporting" path keeps
--     its existing meaning. The marker is the discriminator.
--   * review → in_progress (the reject/stale arc; the 24h stale sweep re-queues
--     through it) stays open — it asserts nothing about verification.
--   * review → completed is unchanged (v014 gate verbatim).
--   * Story auto-complete is untouched: stories never enter review (they complete
--     from pending/in_progress through the v015 precondition early return), so
--     reported_at stays NULL for them.
--   * verify_slice's own reject path (review → in_progress) does NOT clear
--     reported_at — a rejected slice keeps its marker, so the worker cannot walk
--     the second step after a rejection either.
--
-- WHY A NEW FILE AND NOT AN EDIT TO v014/v018
-- v014–v018 are applied on live hosts; the version-gated runner SKIPS a version it
-- has already run. Never edit an applied migration.
--
-- RED / GREEN
--   tests/test-tasks-schema.sh AC-L1-29: the two-step walk is refused (rc != 0,
--   status stays in_progress); the never-reported direct completion still works;
--   the reject arc still works; the recorded-grant self-closure still works.
--
-- Docs: docs/design/task-model-v3.md §3.
-- ============================================================================

BEGIN;

-- ── 1. The report marker ────────────────────────────────────────────────────
-- NULL default: a row that was never reported for review has no marker. Additive;
-- existing rows stay NULL (their in_progress → completed path is unaffected).
ALTER TABLE tasks.tasks ADD COLUMN IF NOT EXISTS reported_at TIMESTAMPTZ;

-- ── 2. check_transition — record the marker; gate the second step ──────────
CREATE OR REPLACE FUNCTION tasks.check_transition()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    v_reason TEXT;
BEGIN
    IF OLD.status IS NOT DISTINCT FROM NEW.status THEN
        RETURN NEW;
    END IF;
    v_reason := NULLIF(current_setting('tasks.transition_reason', true), '');
    -- v015: story → completed from an OPEN state is admitted only when the story
    -- has no active slice — the same precondition the auto-complete path satisfies
    -- by construction. The reason string is NOT consulted: it is caller-settable,
    -- so it can label an event but never authorise a transition. Placed above the
    -- transition matrix because the matrix (v012) admits pending → in_progress/
    -- cancelled/blocked/waiting only, and a never-started story whose slices all
    -- finished legitimately completes from `pending`.
    IF NEW.kind = 'story' AND NEW.status = 'completed'
       AND OLD.status IN ('pending', 'in_progress')
       AND NOT EXISTS (
           SELECT 1 FROM tasks.tasks s
           WHERE s.parent_id = NEW.id
             AND s.status NOT IN ('completed', 'cancelled')
       ) THEN
        RETURN NEW;
    END IF;
    -- v019: record the report when the row ENTERS review. Every write path into
    -- review passes through this trigger, so the marker cannot be skipped by a
    -- raw UPDATE — the FINDINGS' raw-SQL concern is covered here, not in
    -- report_done.
    IF OLD.status = 'in_progress' AND NEW.status = 'review' THEN
        NEW.reported_at := now();
        RETURN NEW;
    END IF;
    -- v014 (v017/v018 verification predicate): the direct verification arc is
    -- closed on every write path unless verify_capable_for admits the caller for
    -- THIS slice. session_user (never current_user) is the authenticated caller.
    IF OLD.status = 'review' AND NEW.status = 'completed'
       AND NOT tasks.verify_capable_for(session_user, OLD.id) THEN
        RAISE EXCEPTION
            'review -> completed requires orchestrator verification (caller %): '
            'the generic update path may not approve a slice — verification '
            'needs a moses/esther orchestrator, a designated verifier for work '
            'they did not create, or a recorded per-slice grant',
            tasks.profile_of(session_user);
    END IF;
    -- v019: the SECOND step of the walk is closed. A row that was reported
    -- (reported_at IS NOT NULL) can only leave in_progress for completed through
    -- the SAME verification predicate — otherwise report → reject-arc →
    -- self-complete would self-approve without any verifier. Never-reported rows
    -- keep the untouched "worker finishing own work" path.
    IF OLD.status = 'in_progress' AND NEW.status = 'completed'
       AND OLD.reported_at IS NOT NULL
       AND NOT tasks.verify_capable_for(session_user, OLD.id) THEN
        RAISE EXCEPTION
            'in_progress -> completed on a REPORTED slice requires verification '
            '(caller %): the slice was reported (reported_at %s) — complete it '
            'through verify_slice, not by pulling it back through the reject arc',
            tasks.profile_of(session_user), OLD.reported_at;
    END IF;
    -- COALESCE(..., false): transition_allowed must never leak NULL into
    -- the gate (three-valued logic would silently permit the transition).
    IF NOT COALESCE(tasks.transition_allowed(OLD.status, NEW.status, v_reason), false) THEN
        RAISE EXCEPTION 'illegal task transition: % -> % (reason: %)',
            OLD.status, NEW.status, COALESCE(v_reason, 'none');
    END IF;
    IF NEW.kind = 'story' AND NEW.status = 'completed' AND EXISTS (
        SELECT 1 FROM tasks.tasks s
        WHERE s.parent_id = NEW.id
          AND s.status NOT IN ('completed', 'cancelled')
    ) THEN
        RAISE EXCEPTION 'story % has active slices; cannot complete', NEW.id;
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION tasks.check_transition() FROM PUBLIC;

COMMIT;
