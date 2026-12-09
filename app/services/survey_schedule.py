"""Survey send-scheduler service (#542).

Auto-sends the annual "confirm your info" survey on a cadence, driven by a daily
Vercel cron (``POST /survey/cron/run`` → :func:`run_due_schedules`).

Each ``survey_schedule`` row is one graduation year's campaign: an initial send on
``start_date``, then a 1-week and a 2-week reminder to the non-responders. That
cadence is settled — 7 and 14 days, confirmed by Jake on 2026-08-03, with #151's
older "2 weeks then 3" text amended to match the code rather than the other way
round (#359). The days elapsed since ``start_date`` set a CEILING on which stage
may go out (0 / 1 / 2); WHICH stage actually goes out, and whether the campaign
is finished at all, comes from the delivery log. So the cron is idempotent — it
can run every day and only sends what is genuinely still owed.

After the last reminder the campaign is ``completed``, which says the SENDING is
done and nothing about whether it worked. #151's third step — flag the people who
never replied for manual follow-up — is
:func:`_cycle_non_responders`: they surface as ``non_responders`` on every
schedule item and on the completing cron run, with the names behind
:func:`list_non_responders`. That count is cycle-scoped for the same reason every
other read of the send log is (#357).

Only one send runs at a time. The cron takes ``survey_email.send_lock`` (a
Postgres advisory lock) for the whole run and a second, overlapping run returns
``skipped_locked=True`` rather than sending anything (#358).

Double-emailing is prevented by ``survey_send_log``: the sender CLAIMS each batch
there (and commits) before it calls Resend, and later runs exclude anyone already
logged for the (year, stage). Those same rows are what the profile's Surveys tab
reports as "sent, no reply yet" (``profile._derive_survey_history``) — so the
send log is a read source, not just a guard, and nothing here should ALSO write
the legacy ``surveys`` table (see ``models.crm.Survey``). It is also the usage
ledger the daily/monthly budget is measured against
(``survey_email.get_send_usage``).

Sending itself belongs entirely to :func:`survey_email.send_survey_stage`, shared
with the console's manual send — this module decides WHICH years and stages are
due, never how to send or how to record it. That split is deliberate: the manual
send used to call the raw sender directly without recording anything, which is
what produced the unscheduled second send of 2026-08-02.

The account-wide send cap (:func:`_run_allowance`) lives here because the config
row and the console's cap screen do, but it is ENFORCED down in
:func:`survey_email.send_survey_stage` (#417) — reading it only in the cron body,
as this module used to, left the manual send able to email a whole cohort past a
limit the console was showing beside the button.

A campaign is normally created from the console, but a MANUAL send to a year that
has none creates one too (:func:`create_campaign_for_send`, #405) — otherwise the
send delivers the initial email and the cron, which only iterates schedule rows,
never fires either reminder.

A campaign can be stopped two ways. ``cancel`` is terminal — it never resumes.
``pause`` is reversible: it drops the row out of the runnable set so the cron
skips it, and :func:`resume_schedule` shifts ``start_date`` forward by the paused
duration so the stage arithmetic picks up exactly where it stopped instead of
silently ageing past the reminder windows. See the "pause / resume" section.

The send is Resend-governed: on a 429 it stops, the claim for the throttled batch
is released, and the remainder is picked up on the next cron run. Every scheduled
send writes the same ``send_survey`` audit row the manual send writes — as the
TRAIL, not the ledger; usage is counted from ``survey_send_log``.
"""

from __future__ import annotations

import csv
import datetime
import io
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, not_, null, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import email_reach
from app.core.dropdowns import SUPPRESSED_CONTACT_STATUS_LABELS
from app.core.errors import ConflictError, ServiceError
from app.models.alumni import Alumni
from app.models.audit import AuditLog
from app.models.contact import AlumniContactInfo
from app.models.employment import CurrentEmployment
from app.models.survey_campaign import FROZEN_NEW_CYCLE, SurveyCampaign
from app.models.survey_response import SurveyResponse
from app.models.survey_retirement import SurveyCampaignRetirement
from app.models.survey_schedule import SurveySchedule, SurveySendLog
from app.models.survey_send_config import SurveySendConfig
from app.models.user import User
from app.repositories.alumni import has_status_label_exists
from app.schemas.survey import (
    SurveyNewCyclePreview,
    SurveyNonResponder,
    SurveyResponder,
    SurveyResponders,
    SurveyScheduleCancelAllResult,
    SurveyScheduleCreateRequest,
    SurveyScheduleDeleteResult,
    SurveyScheduleItem,
    SurveySchedulePauseAllResult,
    SurveyScheduleRunItem,
    SurveyScheduleRunSummary,
    SurveySendConfigItem,
)
from app.services import survey_email, survey_one_off

# The formula-injection-safe cell renderer every CSV export shares, imported
# rather than re-derived (same rule as `opportunity_links._cell`).
from app.services.alumni_export import _fmt as _csv_cell

# The canonical upper bound the public submit clamps `fill_seconds` to. Imported
# rather than re-declared so the reader (the median below) and the writer share
# ONE number — a mirrored magic constant is exactly the drift that keeps biting
# this codebase.
from app.services.survey_responses import _FILL_SECONDS_MAX

log = logging.getLogger(__name__)

# Campaign states (mirror the DB CHECK constraint).
STATUS_SCHEDULED = "scheduled"
STATUS_ACTIVE = "active"
STATUS_PAUSED = "paused"
# `completed` means every stage was sent to everyone owed it — NOT that everyone
# answered. Who never answered is `non_responders` (see the follow-up section).
STATUS_COMPLETED = "completed"
STATUS_CANCELLED = "cancelled"
# The ONLY statuses the cron acts on (`_load_schedules_due`). `paused` is
# deliberately absent — that single omission is what actually stops the sending,
# and it is why pause needs no change to the cron itself.
_RUNNABLE_STATUSES = (STATUS_SCHEDULED, STATUS_ACTIVE)

# Send stages and the day-since-start windows that select them. Defined in
# `survey_email` (they describe `survey_send_log`, which BOTH senders write) and
# re-exported here so this module's callers are unchanged.
STAGE_INITIAL = survey_email.STAGE_INITIAL
STAGE_REMINDER_1 = survey_email.STAGE_REMINDER_1
STAGE_REMINDER_2 = survey_email.STAGE_REMINDER_2
_STAGE_WINDOW_DAYS = survey_email._STAGE_WINDOW_DAYS
_stage_for = survey_email.stage_for


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _today() -> datetime.date:
    return _now().date()


# --------------------------------------------------------------- queries ------


async def _load_schedules_due(
    session: AsyncSession, today: datetime.date
) -> list[SurveySchedule]:
    """Schedules that are runnable (scheduled/active) and have started.

    Ordered earliest-scheduled first (then oldest cohort) so that, under the
    shared daily send budget, the campaign that started first drains before a
    later one gets any of the day's allowance."""
    stmt = (
        select(SurveySchedule)
        .where(SurveySchedule.status.in_(_RUNNABLE_STATUSES))
        .where(SurveySchedule.start_date <= today)
        .order_by(SurveySchedule.start_date, SurveySchedule.graduation_year)
    )
    return list((await session.execute(stmt)).scalars().all())


async def _sent_counts_by_stage(
    session: AsyncSession,
) -> dict[tuple[int, int], int]:
    """Delivered-email counts keyed by (graduation_year, stage), for the year's
    CURRENT cycle only (#357).

    Joined to ``survey_schedule`` on both the year and its ``cycle_seq`` so the
    console reports what THIS campaign has sent. Counting the log unscoped is
    what made a re-scheduled year display last year's totals as though they were
    this cycle's — the campaign looked like it had run when it had emailed
    nobody.

    A year with log rows but no schedule row (a manual send for an unscheduled
    year) has no current cycle to report against, so it is absent here and its
    counters read 0 — the same as before this change, since the console only
    renders rows that HAVE a schedule.

    DELIBERATELY not filtered by `send_not_superseded` (#395). This is a count of
    emails that left the building, not of people currently blocked: an alum who
    was reset and re-emailed really did receive two, and hiding the first would
    under-report what the campaign sent. The same reasoning keeps
    `survey_email.get_send_usage` — the Resend budget meter — unfiltered."""
    stmt = (
        select(
            SurveySendLog.graduation_year,
            SurveySendLog.stage,
            func.count(),
        )
        .join(
            SurveySchedule,
            (SurveySchedule.graduation_year == SurveySendLog.graduation_year)
            & (SurveySchedule.cycle_seq == SurveySendLog.cycle_seq),
        )
        .group_by(SurveySendLog.graduation_year, SurveySendLog.stage)
    )
    return {
        (year, stage): n for year, stage, n in (await session.execute(stmt)).all()
    }


# ------------------------------------------------- needs manual follow-up -----
#
# The third step of #151, which had no implementation at all until #359: after
# the last reminder, whoever still has not replied must be FLAGGED FOR MANUAL
# CHECK. Without it `completed` is indistinguishable from "everyone replied" —
# the campaign ends looking like a success whether it converted the whole cohort
# or none of it, and nobody can act on the difference.
#
# A non-responder is an alum who
#
#   1. received EVERY stage of their year's CURRENT campaign (all three log
#      rows), and
#   2. has not replied.
#
# (1) is why this is cycle-scoped. `survey_send_log` is append-only and spans
# every campaign a year has ever run, so counting it unscoped would fold last
# year's non-responders into this year's number and — worse — report a
# brand-new cycle that has emailed nobody yet as already having a backlog of
# people who "never responded to it". That is exactly the all-time-vs-this-
# campaign bug #357 existed to fix, and the join below is the same one
# `_sent_counts_by_stage` uses.
#
# (2) reuses the module's ONE definition of a reply — `RESPONDED_STATUSES`
# within the 365-day annual window — the same predicate that excludes repliers
# from a send (`eligible_alumni_query`) and drives the console's "N replied"
# tally. `rejected` is deliberately NOT a reply: staff threw that submission
# away, nothing reached the record, so the alum still needs following up. If
# those two definitions ever drift, an alum can be simultaneously "replied" and
# "never responded".

# All three stages must be present before someone counts as a non-responder —
# an alum still owed a reminder has not finished the campaign and is not yet a
# manual-follow-up case.
_ALL_STAGES = (STAGE_INITIAL, STAGE_REMINDER_1, STAGE_REMINDER_2)


def _cycle_non_responders(
    cycles: dict[int, int] | None = None, as_of: datetime.datetime | None = None
):
    """``(graduation_year, alumni_id, last_sent_at)`` for everyone who completed
    their year's CURRENT campaign without replying — the manual-follow-up set.

    ``cycles`` / ``as_of`` ask the same question of an explicit past cycle as it
    stood at a past moment (see :func:`_cycle_sends`).

    Everything is decided in SQL (a correlated NOT EXISTS + a HAVING over the
    send log), so it stays one query whatever the cohort size."""
    # A reply an engineer reset has superseded no longer counts as a reply
    # anywhere (#395) — `_qualifying_reply` applies that rule, so the call sheet
    # agrees with the send about who still owes us an answer.
    replied = _qualifying_reply(survey_email.RESPONDED_STATUSES, as_of)
    stmt = select(
        SurveySendLog.graduation_year,
        SurveySendLog.alumni_id,
        func.max(SurveySendLog.sent_at).label("last_sent_at"),
    )
    # The cycle scope (only log rows of the campaign in question — drop it and
    # the count becomes an all-time one) and the reset rule: pre-reset sends do
    # not count toward the three stages either (#395). Someone reset
    # mid-campaign is owed the whole campaign again, so they are not a
    # finished-and-silent follow-up case until it has run.
    return (
        _cycle_sends(stmt, cycles, as_of)
        .where(~replied)
        .group_by(SurveySendLog.graduation_year, SurveySendLog.alumni_id)
        .having(func.count(func.distinct(SurveySendLog.stage)) == len(_ALL_STAGES))
    )


# The status lists behind the `replied` and `confirmed` progress counts. Named
# because each is used twice — once for the count (`_cycle_progress`) and once
# for the names behind it (`list_responders`, #836) — and the two must never be
# handed different lists.
_REPLIED_STATUSES = survey_email.RESPONDED_STATUSES
_CONFIRMED_STATUSES = (survey_email.STATUS_CONFIRMED,)


def _current_cycle_sends(stmt):
    """Scope a select over ``survey_send_log`` to each year's CURRENT campaign."""
    return _cycle_sends(stmt)


def _cycle_sends(
    stmt, cycles: dict[int, int] | None = None, as_of: datetime.datetime | None = None
):
    """Scope a select over ``survey_send_log`` to one campaign per year.

    ``cycles=None`` is each year's CURRENT campaign (the schedule's
    ``cycle_seq``) — the Progress table. ``cycles={year: cycle_seq}`` is an
    explicit, possibly past, campaign per year, and ``as_of`` reads it as it
    stood at that moment (sends up to then; resets after it ignored) — how a
    campaign frozen without its full Progress row is reconstructed.

    The cycle join and the reset rule that every progress number shares — the
    counts in :func:`_cycle_progress` and the names behind two of them in
    :func:`_cycle_responders` (#836). Both are built on this so the list under a
    count cannot be scoped differently from the count itself.

    The join is the #357 cycle scope, shared with `_cycle_non_responders`:
    without it the counts become all-time and a year on its second campaign
    reports last year's replies as this year's. Pre-reset sends are dropped
    (#395): someone an engineer reset is owed the campaign again, so their old
    emails must not inflate the denominator."""
    if cycles is None:
        stmt = stmt.join(
            SurveySchedule,
            (SurveySchedule.graduation_year == SurveySendLog.graduation_year)
            & (SurveySchedule.cycle_seq == SurveySendLog.cycle_seq),
        )
    else:
        stmt = stmt.where(
            tuple_(SurveySendLog.graduation_year, SurveySendLog.cycle_seq).in_(
                list(cycles.items())
            )
        )
    if as_of is not None:
        stmt = stmt.where(SurveySendLog.sent_at <= as_of)
    return stmt.where(survey_email.send_not_superseded(as_of))


def _qualifying_reply(
    status_filter: tuple[str, ...], as_of: datetime.datetime | None = None
):
    """Correlated EXISTS: this send-log row's alumnus has replied.

    ``as_of``: replied BY that moment — the 365-day window ends there, later
    submissions do not count and later resets do not supersede.

    The SAME definition of "replied" the sender and the follow-up list use — a
    reply inside the re-survey window, in a status that counts, not superseded by
    a later reset (#395). Sharing it is the point: a progress table built on a
    looser rule would show a cohort as answered while the sender still considers
    them owed an email.

    ``status_filter`` narrows WHICH submissions satisfy it; everything else —
    the 365-day window and the reset rule — is fixed, so every count derived from
    this function is scoped identically and the numbers are comparable. Passing
    :data:`survey_email.RESPONDED_STATUSES` is the "have they replied?" question.
    Passing a single status (``applied``, ``rejected``, ``confirmed``) asks a
    NARROWER one — what KIND of reply it was — and in the ``rejected`` case that
    is not a reply at all. Widening ``RESPONDED_STATUSES`` to reach the rejected
    ones would be the drift this shared helper exists to prevent.
    """
    stmt = select(SurveyResponse.survey_response_id).where(
        SurveyResponse.alumni_id == SurveySendLog.alumni_id,
        SurveyResponse.submitted_at >= survey_email._resurvey_cutoff(as_of),
        SurveyResponse.status.in_(status_filter),
        survey_email.response_not_superseded(as_of),
    )
    if as_of is not None:
        stmt = stmt.where(SurveyResponse.submitted_at <= as_of)
    return stmt.exists()


def _cycle_progress(
    cycles: dict[int, int] | None = None, as_of: datetime.datetime | None = None
):
    """``(graduation_year, recipients, replied, awaiting_review, applied,
    rejected, confirmed)`` per year, for the campaign each year is on RIGHT NOW.

    This is the "how is it actually going" question, which the existing counts
    could not answer between the first email and the last. ``sent_initial`` and
    friends say what LEFT; ``non_responders`` only counts people who have had all
    three emails, so mid-campaign it is legitimately zero no matter how many have
    replied. Neither tells you the response rate while the campaign is running,
    which is the whole of #543.

    Counted over the send log rather than over responses, so every number shares
    one denominator: you cannot reply to a survey you were never sent, and a
    stray response from someone outside this cycle cannot push the rate above
    100%.

    ``awaiting_review`` is the actionable one — replies sitting in the queue
    waiting for someone to apply or reject them.

    ``applied`` and ``rejected`` (#497) break the review outcome down: how much
    of what came back was actually USABLE. With ``awaiting_review`` (= `pending`)
    and ``confirmed`` they cover all four ``survey_responses.status`` values, but
    they are NOT a partition. Every column here counts DISTINCT ALUMNI — the only
    way any of them is comparable with ``recipients`` — and one alum can have
    submitted twice and had one applied and the other rejected, so they appear
    under both. These are counts of people, and they do not have to sum to
    ``replied``.

    ``confirmed`` (#755) is the alumni who answered "yes, everything is correct":
    a REPLY (it is inside ``replied``, unlike ``rejected``) that changed nothing,
    so it never enters the review queue and never becomes an applied change. It
    is reported for one reason — before it existed, adding this column's people
    to ``replied`` and to none of the outcome columns would have looked like an
    arithmetic bug in the console rather than the best outcome a campaign can
    have: an alum whose record was already correct.

    ``rejected`` IS NOT A REPLY, and adding it to ``replied`` would be a bug, not
    a rounding difference. Staff discarded that submission, nothing reached the
    record, and the sender, the follow-up list and ``replied`` above all agree
    the alum still owes us an answer (:data:`survey_email.RESPONDED_STATUSES`).
    It is reported so staff can see the review workload and the junk rate — the
    same alum legitimately appears under ``rejected`` and under
    ``non_responders``.
    """
    replied = _qualifying_reply(_REPLIED_STATUSES, as_of)
    pending = _qualifying_reply((survey_email.STATUS_PENDING,), as_of)
    applied = _qualifying_reply((survey_email.STATUS_APPLIED,), as_of)
    rejected = _qualifying_reply((survey_email.STATUS_REJECTED,), as_of)
    confirmed = _qualifying_reply(_CONFIRMED_STATUSES, as_of)
    counts = (
        select(
            SurveySendLog.graduation_year,
            func.count(func.distinct(SurveySendLog.alumni_id)).label("recipients"),
            func.count(func.distinct(case((replied, SurveySendLog.alumni_id)))).label(
                "replied"
            ),
            func.count(func.distinct(case((pending, SurveySendLog.alumni_id)))).label(
                "awaiting_review"
            ),
            func.count(func.distinct(case((applied, SurveySendLog.alumni_id)))).label(
                "applied"
            ),
            func.count(func.distinct(case((rejected, SurveySendLog.alumni_id)))).label(
                "rejected"
            ),
            func.count(func.distinct(case((confirmed, SurveySendLog.alumni_id)))).label(
                "confirmed"
            ),
        )
        .group_by(SurveySendLog.graduation_year)
    )
    return _cycle_sends(counts, cycles, as_of)


async def _progress_counts(
    session: AsyncSession,
    cycles: dict[int, int] | None = None,
    as_of: datetime.datetime | None = None,
) -> dict[int, tuple[int, int, int, int, int, int]]:
    """``{year: (recipients, replied, awaiting_review, applied, rejected,
    confirmed)}`` in ONE query, so the console's table costs a fixed number of
    round trips however many years exist."""
    rows = (await session.execute(_cycle_progress(cycles, as_of))).all()
    return {
        year: (
            int(recipients or 0),
            int(replied or 0),
            int(awaiting or 0),
            int(applied or 0),
            int(rejected or 0),
            int(confirmed or 0),
        )
        for year, recipients, replied, awaiting, applied, rejected, confirmed in rows
    }


def _cycle_fill_times(
    cycles: dict[int, int] | None = None, as_of: datetime.datetime | None = None
):
    """``(graduation_year, median_fill_seconds)`` per year, over the CURRENT
    cycle's replies that carry a usable active fill time (#543 follow-on).

    The median time an alum actually spent filling the survey —
    ``percentile_cont(0.5)`` over ``survey_responses.fill_seconds``.

    Scoped to match the progress counts as closely as the grain allows: the
    counts are over the send log (you cannot reply to a survey you were not
    sent), but a fill time is a property of the RESPONSE, so this reads the
    response rows directly and pins them to the year's current campaign by their
    stamped ``cycle_seq`` (:data:`SurveyResponse.cycle_seq`), joined to
    ``survey_schedule.cycle_seq`` exactly as :func:`_current_cycle_sends` pins
    the send rows. A NULL ``cycle_seq`` (history, unmatched send) drops out of
    the join, so a pre-stamp response can never leak into a current-cycle median.

    The population is the same "replied" definition every other count uses — a
    reply in :data:`survey_email.RESPONDED_STATUSES`, inside the re-survey
    window, not superseded by a reset (#395) — so the median describes the very
    people the console reports as having answered. Only rows with a non-null,
    in-range ``fill_seconds`` are counted: a confirmation carries no timer (NULL),
    every row predating the column is NULL, and the writer already clamps the
    public value, so the range guard here is a belt-and-braces floor that also
    drops a genuine 0 (an "instant" submission is not a fill time worth
    averaging)."""
    stmt = select(
        SurveyResponse.graduation_year,
        func.percentile_cont(0.5)
        .within_group(SurveyResponse.fill_seconds.asc())
        .label("median_fill_seconds"),
    )
    if cycles is None:
        stmt = stmt.join(
            SurveySchedule,
            (SurveySchedule.graduation_year == SurveyResponse.graduation_year)
            & (SurveySchedule.cycle_seq == SurveyResponse.cycle_seq),
        )
    else:
        stmt = stmt.where(
            tuple_(SurveyResponse.graduation_year, SurveyResponse.cycle_seq).in_(
                list(cycles.items())
            )
        )
    if as_of is not None:
        stmt = stmt.where(SurveyResponse.submitted_at <= as_of)
    return stmt.where(
        SurveyResponse.fill_seconds.is_not(None),
        SurveyResponse.fill_seconds > 0,
        SurveyResponse.fill_seconds <= _FILL_SECONDS_MAX,
        SurveyResponse.status.in_(_REPLIED_STATUSES),
        SurveyResponse.submitted_at >= survey_email._resurvey_cutoff(as_of),
        survey_email.response_not_superseded(as_of),
    ).group_by(SurveyResponse.graduation_year)


def _is_postgres(session: AsyncSession) -> bool:
    """Whether this session talks to PostgreSQL.

    ``percentile_cont(...) WITHIN GROUP`` is a Postgres ordered-set aggregate, and
    the ``fill_seconds`` column it reads does not exist in the lightweight SQLite
    tables the service tests build. Both real environments — dev and prod — are
    Supabase/Postgres, so the median is computed there and simply skipped
    anywhere else. A skipped median is a real, handled answer: the item reports
    ``None`` and the console renders a dash, exactly as for a cycle nobody has
    replied to yet. Detection never raises — a list of campaigns must not fail
    because the bind could not be inspected."""
    try:
        get_bind = getattr(session, "get_bind", None)
        bind = get_bind() if callable(get_bind) else getattr(session, "bind", None)
    except Exception:  # noqa: BLE001 - detection is best-effort; unknown => not pg
        return False
    return getattr(getattr(bind, "dialect", None), "name", None) == "postgresql"


async def _median_fill_times(
    session: AsyncSession,
    cycles: dict[int, int] | None = None,
    as_of: datetime.datetime | None = None,
) -> dict[int, float]:
    """``{year: median_fill_seconds}`` for every year with a usable fill time,
    in ONE query — a year with none is simply absent, and its schedule item
    reports ``None``. Resolved for all years at once, like the other aggregates,
    so listing the console stays a fixed number of round trips.

    Postgres-only (see :func:`_is_postgres`): elsewhere it returns ``{}`` and
    every item's ``median_fill_seconds`` is ``None``."""
    if not _is_postgres(session):
        return {}
    rows = (await session.execute(_cycle_fill_times(cycles, as_of))).all()
    return {year: float(median) for year, median in rows if median is not None}


async def _non_responder_counts(
    session: AsyncSession,
    cycles: dict[int, int] | None = None,
    as_of: datetime.datetime | None = None,
) -> dict[int, int]:
    """How many alumni need manual follow-up, keyed by graduation year.

    Resolved for EVERY year in one query, like ``_sent_counts_by_stage``, so
    listing the console's schedule table stays a fixed number of round trips."""
    sub = _cycle_non_responders(cycles, as_of).subquery()
    stmt = select(sub.c.graduation_year, func.count()).group_by(
        sub.c.graduation_year
    )
    return {year: n for year, n in (await session.execute(stmt)).all()}


@dataclass(frozen=True)
class CycleProgress:
    """One graduation year's Campaign Progress row, for its CURRENT cycle.

    Exactly the numbers ``GET /survey/schedules`` puts on that year's item
    (``recipients`` ... ``median_fill_seconds``), from the same three
    aggregates :func:`list_schedules` uses. The campaign-group boxes (live
    campaigns) and the freeze that ends a cycle read this, so neither can drift
    from the Progress table."""

    recipients: int
    replied: int
    awaiting_review: int
    applied: int
    rejected: int
    confirmed: int
    non_responders: int
    median_fill_seconds: float | None

    @property
    def no_reply_yet(self) -> int:
        """The table's "No reply yet": emailed minus replied, never negative."""
        return max(0, self.recipients - self.replied)


async def current_cycle_progress(session: AsyncSession) -> dict[int, CycleProgress]:
    """``{year: CycleProgress}`` for every scheduled year, in a fixed number of
    queries. A year with no sends yet reads as zeros, as on the Progress table."""
    years = (await session.execute(select(SurveySchedule.graduation_year))).scalars().all()
    return await _cycle_progress_rows(session, list(years), None, None)


async def cycle_progress(
    session: AsyncSession, cycles: dict[int, int], *, as_of: datetime.datetime
) -> dict[int, CycleProgress]:
    """``{year: CycleProgress}`` for an explicit cycle per year, AS OF a moment.

    The Progress table's row for a campaign as it stood at ``as_of`` — the same
    aggregates and rules as :func:`current_cycle_progress`, scoped to
    ``cycles`` (``{graduation_year: cycle_seq}``) instead of each year's current
    cycle: that cycle's send-log rows sent by ``as_of``, replies submitted by
    ``as_of`` (365-day window ending there), resets after ``as_of`` ignored.
    Used to fill in campaigns frozen before the full row was saved."""
    if as_of.tzinfo is None:  # SQLite hands timestamptz back naive
        as_of = as_of.replace(tzinfo=datetime.UTC)
    return await _cycle_progress_rows(session, list(cycles), cycles, as_of)


async def _cycle_progress_rows(
    session: AsyncSession,
    years: list[int],
    cycles: dict[int, int] | None,
    as_of: datetime.datetime | None,
) -> dict[int, CycleProgress]:
    progress = await _progress_counts(session, cycles, as_of)
    non_responders = await _non_responder_counts(session, cycles, as_of)
    fill_medians = await _median_fill_times(session, cycles, as_of)
    out: dict[int, CycleProgress] = {}
    for year in years:
        recipients, replied, awaiting, applied, rejected, confirmed = progress.get(
            year, (0, 0, 0, 0, 0, 0)
        )
        out[year] = CycleProgress(
            recipients=recipients,
            replied=replied,
            awaiting_review=awaiting,
            applied=applied,
            rejected=rejected,
            confirmed=confirmed,
            non_responders=int(non_responders.get(year, 0)),
            median_fill_seconds=fill_medians.get(year),
        )
    return out


async def _non_responder_count(
    session: AsyncSession, graduation_year: int
) -> int:
    """The manual-follow-up count for ONE year's current cycle."""
    sub = (
        _cycle_non_responders()
        .where(SurveySendLog.graduation_year == graduation_year)
        .subquery()
    )
    total = (
        await session.execute(select(func.count()).select_from(sub))
    ).scalar()
    return int(total or 0)


async def list_non_responders(
    session: AsyncSession, graduation_year: int
) -> list[SurveyNonResponder] | None:
    """WHO needs manual follow-up for this year — the count made actionable.

    A number alone cannot be worked: staff need the names and addresses to pick
    up the phone. Returns ``None`` when the year has no schedule (the route
    404s), which is distinct from a scheduled year with nobody left to chase
    (an empty list).

    Ordered by name so the list reads like a call sheet and is stable between
    refreshes. Alumni whose record has since been archived drop out — the join
    to ``alumni`` is the current record, and chasing an archived one is not a
    follow-up anyone should be handed."""
    sched = await _load_schedule_row(session, graduation_year)
    if sched is None:
        return None
    sub = (
        _cycle_non_responders()
        .where(SurveySendLog.graduation_year == graduation_year)
        .subquery()
    )
    stmt = (
        select(
            Alumni.alumni_id,
            Alumni.preferred_first_name,
            Alumni.first_name,
            Alumni.last_name,
            AlumniContactInfo.personal_email,
            AlumniContactInfo.work_email,
            sub.c.last_sent_at,
        )
        .join(sub, sub.c.alumni_id == Alumni.alumni_id)
        .outerjoin(
            AlumniContactInfo,
            AlumniContactInfo.alumni_id == Alumni.alumni_id,
        )
        .where(Alumni.archived.is_(False))
        .order_by(Alumni.last_name, Alumni.first_name, Alumni.alumni_id)
    )
    rows = (await session.execute(stmt)).all()
    items: list[SurveyNonResponder] = []
    for alumni_id, preferred, first, last, personal, work, last_sent_at in rows:
        # The address the survey went to — personal preferred, work as the
        # fallback (#392). Showing the personal column unconditionally left this
        # call sheet blank for exactly the alumni the work-email fallback newly
        # reaches. Display preference, not the send gate: whatever is on file is
        # shown, so staff can see (and fix) an address rather than a blank.
        email = email_reach.preferred_display_email(personal, work)
        items.append(
            SurveyNonResponder(
                alumni_id=alumni_id,
                name=_display_name(alumni_id, preferred, first, last),
                email=email,
                last_sent_at=last_sent_at,
            )
        )
    return items


def _cycle_responders(status_filter: tuple[str, ...]):
    """``(graduation_year, alumni_id)`` for each alum in a year's CURRENT
    campaign with a qualifying reply — the people a progress count counts.

    Built from exactly the pieces :func:`_cycle_progress` counts with: the same
    current-cycle send rows (:func:`_current_cycle_sends`) and the same reply
    predicate (:func:`_qualifying_reply`). ``count(distinct case(reply, id))``
    over those rows and ``distinct id where reply`` over them are the same set,
    so the list and the number cannot drift apart without one of the shared
    helpers changing for both."""
    return _current_cycle_sends(
        select(SurveySendLog.graduation_year, SurveySendLog.alumni_id)
        .where(_qualifying_reply(status_filter))
        .distinct()
    )


def _display_name(
    alumni_id: int, preferred: str | None, first: str | None, last: str | None
) -> str:
    """How the console names an alum: preferred (else legal) first name + last,
    falling back to the id when the record has neither."""
    name = " ".join(p for p in (preferred or first, last) if p).strip()
    return name or f"Alum #{alumni_id}"


def _representative_fill_seconds(graduation_year: int):
    """Correlated scalar subquery: the fill time to SHOW for ONE alum in the
    "Median time to complete" hover (#543 follow-on), or NULL when they have no
    usable recorded time for this cycle.

    The population is :func:`_cycle_fill_times`'s exactly — the very rows the
    median aggregates: a reply in :data:`survey_email.RESPONDED_STATUSES`, inside
    the re-survey window, not superseded by a reset (#395), stamped to the year's
    current ``cycle_seq`` (joined to ``survey_schedule`` the same way the median
    is), with a non-null, in-range ``fill_seconds``. So every value this can
    surface is itself one of the values behind the median.

    An alum can have several qualifying timed responses and the median counts
    them all; the hover shows ONE row per person, so the representative is picked
    deterministically as the MOST RECENT of them (``max(submitted_at)``). NULL
    (dropped from the hover) means the alum has no usable timed response at all
    for this cycle — only confirmations (no timer) or history predating the
    column. Correlated to :class:`Alumni` so it evaluates per responder row.

    Postgres-only: it reads ``survey_responses.fill_seconds`` /
    ``cycle_seq``, columns the lightweight SQLite test tables do not have, so
    :func:`_responder_names` selects it only when :func:`_is_postgres`."""
    return (
        select(SurveyResponse.fill_seconds)
        .join(
            SurveySchedule,
            (SurveySchedule.graduation_year == SurveyResponse.graduation_year)
            & (SurveySchedule.cycle_seq == SurveyResponse.cycle_seq),
        )
        .where(
            SurveyResponse.alumni_id == Alumni.alumni_id,
            SurveyResponse.graduation_year == graduation_year,
            SurveyResponse.fill_seconds.is_not(None),
            SurveyResponse.fill_seconds > 0,
            SurveyResponse.fill_seconds <= _FILL_SECONDS_MAX,
            SurveyResponse.status.in_(_REPLIED_STATUSES),
            SurveyResponse.submitted_at >= survey_email._resurvey_cutoff(),
            survey_email.response_not_superseded(),
        )
        .order_by(SurveyResponse.submitted_at.desc())
        .limit(1)
        .correlate(Alumni)
        .scalar_subquery()
    )


async def _responder_names(
    session: AsyncSession, graduation_year: int, status_filter: tuple[str, ...]
) -> list[SurveyResponder]:
    # The per-person fill time behind the median hover rides on this same query
    # so the year's names and their times come back in ONE round trip. It is a
    # property of the response, not the send, and its column only exists on
    # Postgres (see `_representative_fill_seconds`), so elsewhere — the SQLite
    # service tests — every responder carries a NULL time, exactly as the median
    # itself is skipped off Postgres.
    fill_seconds_col = (
        _representative_fill_seconds(graduation_year)
        if _is_postgres(session)
        else null()
    ).label("fill_seconds")
    sub = (
        _cycle_responders(status_filter)
        .where(SurveySendLog.graduation_year == graduation_year)
        .subquery()
    )
    stmt = (
        select(
            Alumni.alumni_id,
            Alumni.preferred_first_name,
            Alumni.first_name,
            Alumni.last_name,
            fill_seconds_col,
        )
        .join(sub, sub.c.alumni_id == Alumni.alumni_id)
        # Archived alumni are NOT dropped, unlike the follow-up call sheet: the
        # count above this list includes them, and a hover that listed fewer
        # names than the number it hangs off would read as a bug.
        .order_by(Alumni.last_name, Alumni.first_name, Alumni.alumni_id)
    )
    rows = (await session.execute(stmt)).all()
    return [
        SurveyResponder(
            alumni_id=alumni_id,
            name=_display_name(alumni_id, preferred, first, last),
            fill_seconds=int(fill_seconds) if fill_seconds is not None else None,
        )
        for alumni_id, preferred, first, last, fill_seconds in rows
    ]


async def list_responders(
    session: AsyncSession, graduation_year: int
) -> SurveyResponders | None:
    """WHO is behind this year's ``replied`` and ``confirmed`` counts (#836),
    and how long each took (the median hover, #543 follow-on).

    The Progress tab shows the counts; hovering one shows these names. Same
    population as the counts by construction (see :func:`_cycle_responders`).
    Each ``replied`` responder also carries ``fill_seconds`` — the representative
    time behind the "Median time to complete" hover, or ``None`` when they have
    no usable recorded time (see :func:`_representative_fill_seconds`). Returns
    ``None`` when the year has no schedule (the route 404s), distinct from a
    campaign nobody has answered yet (two empty lists).

    Ordered by name — last, then first, then id — so a hover list is stable
    between refreshes and reads the way the follow-up call sheet does."""
    sched = await _load_schedule_row(session, graduation_year)
    if sched is None:
        return None
    return SurveyResponders(
        replied=await _responder_names(session, graduation_year, _REPLIED_STATUSES),
        confirmed=await _responder_names(
            session, graduation_year, _CONFIRMED_STATUSES
        ),
    )


# ------------------------------------------- no-reply / replied exports ------
#
# "No reply yet" in the Progress tab (#836) is `recipients - replied`: emailed in
# the year's current cycle and without a qualifying reply. "Replied" is the
# `replied` column itself. The two exports below are those columns' people,
# built on the same current-cycle rows and the same reply predicate as the
# counts — one is the complement of the other over the same send rows — minus
# archived alumni (Jake, #836): the files leave them out exactly as the
# follow-up call sheet does, while the columns still count them — so a file can
# have FEWER rows than its column shows, by the number of archived alumni in
# it, and never more. "No reply yet" is deliberately NOT `_cycle_non_responders`
# (the follow-up set): that one also requires all three emails, so mid-campaign
# it is a strict subset. That subset is the third file, "Needs follow-up"
# (#889), which reads `_cycle_non_responders` as-is so it matches its column.
#
# All three files are built by ONE function (:func:`_export_cycle_csv`) so the
# shared columns, the archived rule, the formula guard and the audit row cannot
# drift between them; they differ only in which population they read and in
# the replied file's extra mailing-address columns.


def _cycle_send_summary(reply_clause):
    """``(graduation_year, alumni_id, emails_sent, last_sent_at)`` for each alum
    emailed in their year's CURRENT campaign whose send rows satisfy
    ``reply_clause`` — one side or the other of the shared reply predicate.

    Grouped by ``(year, alumni_id)``, so each alum appears once per year: the
    same distinct set ``count(distinct case(reply, id))`` counts in
    :func:`_cycle_progress`, with the send details a caller working the list
    wants alongside it."""
    return _current_cycle_sends(
        select(
            SurveySendLog.graduation_year,
            SurveySendLog.alumni_id,
            # Distinct stages, not rows — "how many of the three emails has this
            # person had", which is what a caller working the list wants to know.
            func.count(func.distinct(SurveySendLog.stage)).label("emails_sent"),
            func.max(SurveySendLog.sent_at).label("last_sent_at"),
        )
        .where(reply_clause)
        .group_by(SurveySendLog.graduation_year, SurveySendLog.alumni_id)
    )


def _cycle_no_reply():
    """The "No reply yet" people: emailed this cycle, no qualifying reply.

    ``~_qualifying_reply(_REPLIED_STATUSES)`` is the complement of the ``replied``
    count's predicate over the same rows, so this set's size per year is
    ``recipients - replied``. A ``rejected``-only alum is IN it: a discarded
    submission is not a reply, exactly as the sender and the count treat it."""
    return _cycle_send_summary(~_qualifying_reply(_REPLIED_STATUSES))


def _cycle_replied():
    """The "Replied" people: emailed this cycle, with a qualifying reply.

    Exactly the set :func:`_cycle_responders` returns for
    ``_REPLIED_STATUSES`` — the names behind the ``replied`` count and its
    hover — read with the SAME current-cycle rows (:func:`_current_cycle_sends`)
    and the SAME predicate (:func:`_qualifying_reply`), plus the per-person send
    details. So its size per year is the ``replied`` count, before archived
    alumni are dropped."""
    return _cycle_send_summary(_qualifying_reply(_REPLIED_STATUSES))


def _cycle_needs_follow_up():
    """The "Needs follow-up" people (#889): every email of the current cycle,
    no reply — :func:`_cycle_non_responders` itself, the SAME select the
    ``non_responders`` count and the call sheet read, not a re-derivation.

    The only addition is the ``emails_sent`` column the shared CSV body reads.
    The HAVING already pins it to all three stages, so it is always 3; it is
    computed rather than hard-coded so the cell cannot claim more than the log
    holds. So its size per year is the ``non_responders`` count, before
    archived alumni are dropped."""
    return _cycle_non_responders().add_columns(
        func.count(func.distinct(SurveySendLog.stage)).label("emails_sent")
    )


# The profile details both survey exports append after their cycle columns —
# who the alum is and where they work, so the file can be worked (or cleaned up)
# without opening every profile. Work location is the EMPLOYER's
# (`current_employment.current_*`, #287), not the mailing address.
_PROFILE_EXPORT_COLUMNS = (
    "NetID",
    "Employer",
    "Title",
    "Industry",
    "Work City",
    "Work State",
    "Work Country",
    "LinkedIn",
    "Last Updated",
    "Profile Link",
)

NO_REPLY_EXPORT_COLUMNS = (
    "Name",
    "Graduation year",
    "Email",
    "Phone",
    "Emails sent this cycle",
    "Last email sent",
    *_PROFILE_EXPORT_COLUMNS,
)

# The replied file is the no-reply file's columns plus the mailing address
# (`alumni_contact_info`): a reply is the moment the record is most current, and
# that is the list a mailing gets built from.
_MAILING_EXPORT_COLUMNS = (
    "Mailing Address 1",
    "Mailing Address 2",
    "Mailing City",
    "Mailing State",
    "Mailing Zip",
    "Mailing Country",
)

REPLIED_EXPORT_COLUMNS = (*NO_REPLY_EXPORT_COLUMNS, *_MAILING_EXPORT_COLUMNS)


def _profile_link_base() -> str | None:
    """The frontend origin a "Profile Link" cell hangs off, or None when
    ``SURVEY_APP_BASE_URL`` is unset (the cell is then left empty rather than
    holding a relative path a spreadsheet cannot open). Same setting and same
    normalisation as the staff digest's Links-tab button."""
    base = (survey_email.get_settings().survey_app_base_url or "").strip()
    return base.rstrip("/") or None


def _as_date(value: object) -> datetime.date | None:
    """A timestamp cell rendered as its date — the files carry days, not times."""
    if isinstance(value, datetime.datetime):
        return value.date()
    return value if isinstance(value, datetime.date) else None


def _do_not_contact_exclusions() -> list:
    """Deceased flag + Deceased / Do Not Contact labels, as in NetTreks."""
    return [
        Alumni.deceased.is_(False),
        not_(has_status_label_exists(SUPPRESSED_CONTACT_STATUS_LABELS)),
    ]


async def _export_cycle_csv(
    session: AsyncSession,
    graduation_year: int | None,
    *,
    population,
    with_mailing: bool,
    action_type: str,
    actor_user_id: int | None,
    can_edit: bool,
) -> str | None:
    """The shared body of the survey Progress exports (#836, #605).

    EVERY file leaves out archived alumni, deceased alumni and anyone carrying a
    Deceased / Do Not Contact status label — the same rule as the NetTrek lists
    (Jake, 2026-11-03). It lives here, not in a per-file flag, so no future
    export can forget it. Downloads only: the Progress counts, the hover lists
    and the call sheet (:func:`list_non_responders`) are unchanged.

    ``can_edit`` is the caller's ``can_edit_alumni``. A non-editor gets the NetID
    and mailing-address cells BLANKED (columns kept, so the header never moves):
    those are fields their reads null, and the main export strips them for the
    same callers (``alumni_export.visible_columns``). No default role holds
    ``alumni.export`` without ``alumni.edit`` today; this keeps the file honest
    if the permission editor ever grants one.

    ``population`` is a :func:`_cycle_send_summary` select — which side of the
    reply predicate the file reads — or :func:`_cycle_needs_follow_up`; any
    select with ``graduation_year``, ``alumni_id``, ``emails_sent`` and
    ``last_sent_at`` columns. Everything else is identical for every file:
    the 404 rule, the exclusions above, the column order, the formula guard and
    the audit row. ``with_mailing`` appends the mailing-address columns (the
    replied file only).

    ``current_employment`` and ``alumni_contact_info`` are both OUTER-joined and
    both are one-row-per-alum (unique ``alumni_id`` indexes), so neither can fan
    a person out into several rows nor drop someone who has no job or no contact
    row on file."""
    if graduation_year is not None:
        if await _load_schedule_row(session, graduation_year) is None:
            return None
        population = population.where(
            SurveySendLog.graduation_year == graduation_year
        )
    sub = population.subquery()
    columns = [
        Alumni.alumni_id,
        Alumni.preferred_first_name,
        Alumni.first_name,
        Alumni.last_name,
        sub.c.graduation_year,
        AlumniContactInfo.personal_email,
        AlumniContactInfo.work_email,
        AlumniContactInfo.phone,
        sub.c.emails_sent,
        sub.c.last_sent_at,
        Alumni.net_id,
        CurrentEmployment.current_employer,
        CurrentEmployment.current_title,
        CurrentEmployment.current_industry,
        CurrentEmployment.current_city,
        CurrentEmployment.current_state,
        CurrentEmployment.current_country,
        Alumni.linkedin_url,
        Alumni.updated_at,
    ]
    if with_mailing:
        columns += [
            AlumniContactInfo.address_line_1,
            AlumniContactInfo.address_line_2,
            AlumniContactInfo.city,
            AlumniContactInfo.state,
            AlumniContactInfo.zip,
            AlumniContactInfo.country,
        ]
    stmt = (
        select(*columns)
        .join(sub, sub.c.alumni_id == Alumni.alumni_id)
        .outerjoin(AlumniContactInfo, AlumniContactInfo.alumni_id == Alumni.alumni_id)
        .outerjoin(CurrentEmployment, CurrentEmployment.alumni_id == Alumni.alumni_id)
        # Same archived exclusion as `list_non_responders`.
        .where(Alumni.archived.is_(False))
        # Deceased / Do Not Contact: every download, never the counts.
        .where(*_do_not_contact_exclusions())
        # Newest cohort first, like the Progress table; then by name.
        .order_by(
            sub.c.graduation_year.desc(),
            Alumni.last_name,
            Alumni.first_name,
            Alumni.alumni_id,
        )
    )
    rows = (await session.execute(stmt)).all()
    link_base = _profile_link_base()

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        list(REPLIED_EXPORT_COLUMNS if with_mailing else NO_REPLY_EXPORT_COLUMNS)
    )
    for row in rows:
        (
            alumni_id,
            preferred,
            first,
            last,
            year,
            personal,
            work,
            phone,
            emails_sent,
            last_sent_at,
            net_id,
            employer,
            title,
            industry,
            work_city,
            work_state,
            work_country,
            linkedin,
            updated_at,
        ) = row[:19]
        cells = [
            _csv_cell(_display_name(alumni_id, preferred, first, last), "str"),
            _csv_cell(year, "int"),
            _csv_cell(email_reach.preferred_display_email(personal, work), "str"),
            _csv_cell(phone, "str"),
            _csv_cell(emails_sent, "int"),
            _csv_cell(_as_date(last_sent_at), "date"),
            _csv_cell(net_id if can_edit else None, "str"),
            _csv_cell(employer, "str"),
            _csv_cell(title, "str"),
            _csv_cell(industry, "str"),
            _csv_cell(work_city, "str"),
            _csv_cell(work_state, "str"),
            _csv_cell(work_country, "str"),
            _csv_cell(linkedin, "str"),
            _csv_cell(_as_date(updated_at), "date"),
            # Built from the configured origin and the integer id only — never
            # from a stored value — but still sent through the guard so every
            # cell in the file takes the same path.
            _csv_cell(
                f"{link_base}/alumni/{alumni_id}" if link_base else None, "str"
            ),
        ]
        if with_mailing:
            cells += [
                _csv_cell(value if can_edit else None, "str")
                for value in row[19:25]
            ]
        writer.writerow(cells)

    if actor_user_id is None:
        log.warning(
            "%s audit skipped: no actor (rows=%s)", action_type, len(rows)
        )
    else:
        session.add(
            AuditLog(
                user_id=actor_user_id,
                action_type=action_type,
                entity_type="survey_campaign",
                entity_id=graduation_year,
                new_value=(
                    f"rows={len(rows)}; graduation_year="
                    f"{graduation_year if graduation_year is not None else 'all'}"
                ),
            )
        )
        await session.commit()
    return buffer.getvalue()


async def export_no_reply_csv(
    session: AsyncSession,
    graduation_year: int | None,
    *,
    actor_user_id: int | None,
    can_edit: bool,
) -> str | None:
    """The "No reply yet" column as a CSV (#836) — one year, or every year.

    Returns ``None`` when a single year was asked for and it has no schedule
    (the route 404s). ``graduation_year=None`` is the all-years export and never
    ``None`` — no campaigns at all is just a header row.

    Archived alumni are LEFT OUT, the same way and with the same filter as the
    follow-up call sheet (:func:`list_non_responders`) — Jake's call (#836): an
    archived record is not someone to chase. Deceased alumni and anyone with a
    Deceased / Do Not Contact status label are left out too (Jake, 2026-11-03).
    The "No reply yet" count and the hover lists still include them, so the row
    count is that column minus its archived, deceased and Do Not Contact
    alumni. Every cell goes through the shared formula-injection guard.
    The email shown is the one the survey would have used (personal, else work —
    same display rule as the call sheet). Columns:
    :data:`NO_REPLY_EXPORT_COLUMNS`.

    Audit-logged as ``export_survey_no_reply`` with the row count and the year
    — what left the system and under which selection, never the rows."""
    return await _export_cycle_csv(
        session,
        graduation_year,
        population=_cycle_no_reply(),
        with_mailing=False,
        action_type="export_survey_no_reply",
        actor_user_id=actor_user_id,
        can_edit=can_edit,
    )


async def export_replied_csv(
    session: AsyncSession,
    graduation_year: int | None,
    *,
    actor_user_id: int | None,
    can_edit: bool,
) -> str | None:
    """The "Replied" column as a CSV (#605) — one year, or every year.

    The people behind the Progress table's ``replied`` count and its hover
    (:func:`list_responders`): emailed in the year's current cycle with a
    pending, applied or confirmed reply inside the re-survey window that a reset
    has not superseded. A ``rejected``-only alum is NOT in it — a discarded
    submission is not a reply, and that alum is in the no-reply file instead.

    Archived, deceased and Deceased / Do Not Contact-labelled alumni are left
    out exactly as in :func:`export_no_reply_csv`, so the row count is the
    ``replied`` column minus its archived, deceased and Do Not Contact alumni.
    (The hover list keeps them, because its count does; a file of people to contact
    or mail does not.) Columns: :data:`REPLIED_EXPORT_COLUMNS` — the no-reply
    columns plus the mailing address. ``None`` for a single year with no
    schedule. Audit-logged as ``export_survey_replied``."""
    return await _export_cycle_csv(
        session,
        graduation_year,
        population=_cycle_replied(),
        with_mailing=True,
        action_type="export_survey_replied",
        actor_user_id=actor_user_id,
        can_edit=can_edit,
    )


async def export_needs_follow_up_csv(
    session: AsyncSession,
    graduation_year: int | None,
    *,
    actor_user_id: int | None,
    can_edit: bool,
) -> str | None:
    """The "Needs follow-up" column as a CSV (#889) — one year, or every year.

    The people behind ``SurveyScheduleItem.non_responders``: received all three
    of the year's current-cycle emails and never replied — the same set, and the
    same archived exclusion, as the call sheet (:func:`list_non_responders`), and
    — like every Progress file — it ALSO leaves off deceased and Deceased / Do
    Not Contact-labelled alumni (Jake, 2026-11-03), which the call sheet keeps.
    So the row count is the column minus its archived, deceased and Do Not
    Contact alumni. Same columns as the no-reply file
    (:data:`NO_REPLY_EXPORT_COLUMNS`); "Emails sent this cycle" is always 3 here.
    ``None`` for a single year with no schedule. Audit-logged as
    ``export_survey_needs_follow_up``."""
    return await _export_cycle_csv(
        session,
        graduation_year,
        population=_cycle_needs_follow_up(),
        with_mailing=False,
        action_type="export_survey_needs_follow_up",
        actor_user_id=actor_user_id,
        can_edit=can_edit,
    )


async def _creator_names(
    session: AsyncSession, schedules: Sequence[SurveySchedule]
) -> dict[int, str]:
    """Display names of the users who started these campaigns, keyed by user_id.

    Resolved for the WHOLE list in one query — the console lists every graduation
    year, so a per-row lookup would be an N+1. Name formatting mirrors
    ``profile._full_name`` (first + last, falling back to the email); it is
    duplicated rather than imported so this service keeps no dependency on the
    profile service. Only the resolved name is ever surfaced — the raw
    ``created_by_user_id`` stays internal (FERPA, see ``SurveyScheduleItem``)."""
    ids = {
        s.created_by_user_id
        for s in schedules
        if getattr(s, "created_by_user_id", None) is not None
    }
    if not ids:
        return {}
    rows = (
        await session.execute(
            select(
                User.user_id, User.first_name, User.last_name, User.email
            ).where(User.user_id.in_(ids))
        )
    ).all()
    names: dict[int, str] = {}
    for user_id, first, last, email in rows:
        full = " ".join(p for p in (first, last) if p).strip()
        names[user_id] = full or email
    return names


async def _last_sent_at(session: AsyncSession) -> dict[int, datetime.datetime]:
    """When each graduation year's most recent survey email went out, any cycle.

    What the console's "Last auto-send" shows. It used to show the schedule's
    ``last_run_at``, but the daily cron stamps that on EVERY run — including the
    runs where nothing was owed and nothing was sent — so the console said
    "today" on a day no email left. ``last_run_at`` keeps that job (it paces
    :func:`_next_cron_date`); this is the record of an email actually sent."""
    stmt = select(SurveySendLog.graduation_year, func.max(SurveySendLog.sent_at)).group_by(
        SurveySendLog.graduation_year
    )
    return {
        year: at for year, at in (await session.execute(stmt)).all() if at is not None
    }


async def _all_time_send_counts(session: AsyncSession) -> dict[int, int]:
    """Emails ever sent for each graduation year, ACROSS EVERY CYCLE (#398).

    Distinct from :func:`_sent_counts_by_stage`, which is current-cycle only.
    This is the number the delete confirmation states out loud: "the record of
    the N emails this year has been sent is kept". It no longer decides WHETHER a
    campaign may be deleted — any campaign may (see :func:`delete_schedule`) —
    but it is exactly the figure a person needs to see before pressing a button
    labelled "delete", because that word reads like those emails go with it.
    Superseded rows are counted too: neither a reset nor a retirement un-sends an
    email."""
    stmt = select(SurveySendLog.graduation_year, func.count()).group_by(
        SurveySendLog.graduation_year
    )
    return {year: int(n) for year, n in (await session.execute(stmt)).all()}


def _to_item(
    sched: SurveySchedule,
    counts: dict[tuple[int, int], int],
    creators: dict[int, str],
    non_responders: dict[int, int] | None = None,
    all_time_sent: dict[int, int] | None = None,
    progress: dict[int, tuple[int, int, int, int, int, int]] | None = None,
    fill_medians: dict[int, float] | None = None,
    next_sends: dict[int, tuple[int | None, datetime.date | None, int | None]]
    | None = None,
    last_sent: dict[int, datetime.datetime] | None = None,
) -> SurveyScheduleItem:
    year = sched.graduation_year
    next_stage, next_send_date, next_send_count = (next_sends or {}).get(
        year, (None, None, None)
    )
    created_by_id = getattr(sched, "created_by_user_id", None)
    (
        recipients,
        replied,
        awaiting_review,
        applied,
        rejected,
        confirmed,
    ) = (progress or {}).get(year, (0, 0, 0, 0, 0, 0))
    return SurveyScheduleItem(
        survey_schedule_id=sched.survey_schedule_id,
        graduation_year=year,
        start_date=sched.start_date,
        status=sched.status,
        cycle_seq=getattr(sched, "cycle_seq", 1),
        last_run_at=sched.last_run_at,
        last_sent_at=(last_sent or {}).get(year),
        created_at=getattr(sched, "created_at", None),
        created_by=creators.get(created_by_id) if created_by_id else None,
        paused_at=getattr(sched, "paused_at", None),
        next_stage=next_stage,
        next_send_date=next_send_date,
        next_send_count=next_send_count,
        sent_initial=counts.get((year, STAGE_INITIAL), 0),
        sent_reminder_1=counts.get((year, STAGE_REMINDER_1), 0),
        sent_reminder_2=counts.get((year, STAGE_REMINDER_2), 0),
        non_responders=(non_responders or {}).get(year, 0),
        emails_sent_all_time=(all_time_sent or {}).get(year, 0),
        recipients=recipients,
        replied=replied,
        awaiting_review=awaiting_review,
        applied=applied,
        rejected=rejected,
        confirmed=confirmed,
        # None when this cycle has no usable fill time yet — the console renders
        # a dash, never 0.
        median_fill_seconds=(fill_medians or {}).get(year),
    )


# ------------------------------------------------------------ next send ------
#
# "Which email goes out next, and when?" (#562) — answered for the console from
# the same rules the cron sends by, so the two cannot disagree.

# The daily survey cron (`vercel.json`: "0 20 * * 0,2-6" = 1pm MST / 2pm MDT;
# moved from 18:00 UTC at Jake's request 2026-12-02). Vercel Hobby fires a
# cron at any minute inside its hour, so only the DATE of the next run is promised.
# It does NOT run on Mondays (#611, Jake 2026-10-14): whatever is due on a Monday
# goes out on Tuesday instead. Nothing is lost — the cron sends whatever is still
# owed, and a campaign only completes once every stage has drained.
_CRON_HOUR_UTC = 20
_CRON_SKIPPED_WEEKDAY = 0  # date.weekday(): Monday


def _skip_cron_rest_day(day: datetime.date) -> datetime.date:
    """``day``, or the next day the cron actually runs if it lands on Monday."""
    if day.weekday() == _CRON_SKIPPED_WEEKDAY:
        return day + datetime.timedelta(days=1)
    return day


def _next_cron_date(
    now: datetime.datetime, last_run_at: datetime.datetime | None
) -> datetime.date:
    """The date of the next daily cron run that has not happened yet.

    Before 20:00 UTC that is today; from 21:00 it is tomorrow. Inside the 20:00
    hour the cron may or may not have fired — a ``last_run_at`` stamped since
    20:00 today says it has. Mondays are skipped (:data:`_CRON_SKIPPED_WEEKDAY`)."""
    today = now.date()
    tomorrow = _skip_cron_rest_day(today + datetime.timedelta(days=1))
    if today.weekday() == _CRON_SKIPPED_WEEKDAY:
        return tomorrow
    if now.hour < _CRON_HOUR_UTC:
        return today
    if now.hour > _CRON_HOUR_UTC:
        return tomorrow
    cron_window_opened = now.replace(
        hour=_CRON_HOUR_UTC, minute=0, second=0, microsecond=0
    )
    if last_run_at is not None:
        if last_run_at.tzinfo is None:
            last_run_at = last_run_at.replace(tzinfo=datetime.UTC)
        if last_run_at >= cron_window_opened:
            return tomorrow
    return today


async def _next_send(
    session: AsyncSession, sched: SurveySchedule
) -> tuple[int | None, datetime.date | None, int | None]:
    """``(stage, date, approx count)`` of a campaign's next email, or all None.

    Only a RUNNABLE campaign has one: paused, cancelled and completed campaigns
    are skipped by the cron, and saying they have a next send is worse than
    saying nothing.

    The stage is :func:`survey_email.select_stage_targets` asked with NO
    calendar ceiling — the lowest stage that still has anyone owed it. The cron
    sends exactly that stage on its first run on or after the stage's window
    opens (``start_date + 7 * stage``), so the date is the later of that and
    the next cron run. Reading the stage from the calendar instead (today's
    window, or ``last stage + 1``) is wrong for any stage that could not drain
    inside its own week — the cron finishes it before moving on.

    The recipients are the cron's own (`_load_recipients` + the shared-address
    dedupe), so the count is who the cron would email if it ran now: replies
    before then shrink it, and the daily cap may spread it over several days.

    Costs the recipient load plus at most three indexed send-log reads, and is
    only ever run for runnable campaigns — of which there are a handful at once.
    """
    if sched.status not in _RUNNABLE_STATUSES:
        return None, None, None
    year = sched.graduation_year
    recipients = await survey_email._load_recipients(session, year)
    eligible, _dupes = survey_email.dedupe_by_email(recipients)
    stage, targets = await survey_email.select_stage_targets(
        session,
        graduation_year=year,
        recipients=eligible,
        max_stage=STAGE_REMINDER_2,
        cycle_seq=getattr(sched, "cycle_seq", survey_email.FIRST_CYCLE),
    )
    if stage is None or not targets:
        # Every stage delivered to everyone owed it: the next cron run marks
        # the campaign completed and sends nothing.
        return None, None, None
    window_opens = sched.start_date + datetime.timedelta(
        days=stage * _STAGE_WINDOW_DAYS
    )
    run_date = _next_cron_date(_now(), sched.last_run_at)
    return stage, _skip_cron_rest_day(max(run_date, window_opens)), len(targets)


async def _next_sends(
    session: AsyncSession, schedules: list[SurveySchedule]
) -> dict[int, tuple[int | None, datetime.date | None, int | None]]:
    """:func:`_next_send` for each RUNNABLE schedule, keyed by year. Rows that
    cannot send are not queried at all."""
    out: dict[int, tuple[int | None, datetime.date | None, int | None]] = {}
    for sched in schedules:
        if sched.status in _RUNNABLE_STATUSES:
            out[sched.graduation_year] = await _next_send(session, sched)
    return out


# ----------------------------------------------------------- management --------


async def list_schedules(
    session: AsyncSession, *, with_next_send: bool = False
) -> list[SurveyScheduleItem]:
    """Every schedule (newest cohort first) with its per-stage delivered counts
    and its manual-follow-up count.

    ``with_next_send`` also fills the ``next_*`` fields (#562). It is the one
    read that is NOT a fixed number of queries — it loads each RUNNABLE
    campaign's recipients — so only the console's list read asks for it. The
    write endpoints that echo a schedule back leave those fields None; the
    console re-reads this list after every write anyway."""
    schedules = list(
        (
            await session.execute(
                select(SurveySchedule).order_by(SurveySchedule.graduation_year.desc())
            )
        )
        .scalars()
        .all()
    )
    counts = await _sent_counts_by_stage(session)
    non_responders = await _non_responder_counts(session)
    all_time = await _all_time_send_counts(session)
    progress = await _progress_counts(session)
    fill_medians = await _median_fill_times(session)
    last_sent = await _last_sent_at(session)
    creators = await _creator_names(session, schedules)
    next_sends = await _next_sends(session, schedules) if with_next_send else None
    return [
        _to_item(
            s,
            counts,
            creators,
            non_responders,
            all_time,
            progress,
            fill_medians,
            next_sends,
            last_sent,
        )
        for s in schedules
    ]


async def get_schedule(
    session: AsyncSession, graduation_year: int
) -> SurveyScheduleItem | None:
    """One schedule + counts, re-queried fresh (safe to call after a commit)."""
    sched = (
        await session.execute(
            select(SurveySchedule).where(
                SurveySchedule.graduation_year == graduation_year
            )
        )
    ).scalar_one_or_none()
    if sched is None:
        return None
    counts = await _sent_counts_by_stage(session)
    non_responders = await _non_responder_counts(session)
    all_time = await _all_time_send_counts(session)
    progress = await _progress_counts(session)
    fill_medians = await _median_fill_times(session)
    last_sent = await _last_sent_at(session)
    creators = await _creator_names(session, [sched])
    return _to_item(
        sched,
        counts,
        creators,
        non_responders,
        all_time,
        progress,
        fill_medians,
        last_sent=last_sent,
    )


async def _upsert_schedule(
    session: AsyncSession,
    *,
    graduation_year: int,
    start_date: datetime.date,
    actor_user_id: int | None,
) -> None:
    """Create or replace one year's schedule row — WITHOUT committing.

    Replacing resets the campaign to ``scheduled`` with the new start date; the
    delivery log is left intact so an already-sent stage is never re-sent. The
    caller owns the commit, so the single- and bulk-create paths share this
    upsert while controlling their own transaction boundary.

    ``cycle_seq`` is deliberately NOT advanced for an EXISTING row (#357). That
    path is the "I typed the wrong start date" correction, and it must stay
    non-destructive: advancing the cycle would make every already-emailed alum a
    target again, so fixing a typo would blast the cohort a second time. Starting
    the next annual campaign is the separate, explicit :func:`start_new_cycle`.

    A row being created FRESH is a different question, and it is where deleting a
    campaign is made safe (#398): the year may have retired cycles whose send-log
    rows are still in the table, so the new campaign starts at
    :func:`survey_email.current_cycle_seq` — one above the highest retired cycle
    — rather than at 1. Defaulting to 1 there is the #357 failure: the retired
    rows would read as this campaign's, everyone would look already-emailed, and
    it would complete having sent to nobody. For a year that has never had a
    campaign this is 1, exactly as before."""
    existing = (
        await session.execute(
            select(SurveySchedule).where(
                SurveySchedule.graduation_year == graduation_year
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        existing.start_date = start_date
        existing.status = STATUS_SCHEDULED
        existing.created_by_user_id = actor_user_id
    else:
        session.add(
            SurveySchedule(
                graduation_year=graduation_year,
                start_date=start_date,
                status=STATUS_SCHEDULED,
                created_by_user_id=actor_user_id,
                cycle_seq=await survey_email.next_cycle_seq(
                    session, graduation_year
                ),
            )
        )


async def create_schedule(
    session: AsyncSession,
    *,
    graduation_year: int,
    start_date: datetime.date,
    actor_user_id: int | None,
) -> SurveyScheduleItem:
    """Create — or replace — the schedule for a graduation year (unique per year).

    Replacing resets the campaign to ``scheduled`` with the new start date; the
    delivery log is left intact so an already-sent stage is never re-sent."""
    await _upsert_schedule(
        session,
        graduation_year=graduation_year,
        start_date=start_date,
        actor_user_id=actor_user_id,
    )
    await session.commit()
    item = await get_schedule(session, graduation_year)
    assert item is not None  # just upserted
    return item


# ------------------------------------ double-start guard (api#736) -----------
#
# "Start new cycle for all years" loops one `new-cycle` call per year. A second
# press (or a double-click) restarted every year AGAIN: the in-flight +7 / +14
# reminders of the cycle just started were abandoned and the whole cohort got the
# FIRST survey a second time. So a year whose current cycle was started by
# `start_new_cycle` within this many days is refused with a 409 unless the
# caller sends ``force=true`` (the single-year button, after an explicit
# confirm). 14 days = the full initial / +7 / +14 cadence: inside it, the cycle
# just started has not finished sending yet.
NEW_CYCLE_COOLDOWN_DAYS = 14

# The date staff see ("already started a new cycle on Dec 2, 2026") is the
# Provo calendar day, not the UTC one — an evening press would read as tomorrow.
_RESTART_TZ = ZoneInfo("America/Denver")


async def cycle_restarted_at(
    session: AsyncSession, sched: SurveySchedule
) -> datetime.datetime | None:
    """When ``sched``'s current cycle was started by :func:`start_new_cycle`.

    There is no "cycle started at" column on the schedule; the moment a new cycle
    starts is the moment the previous one is FROZEN (same transaction, reason
    ``new_cycle``), so that row's ``frozen_at`` is the start time. Read the
    year's most recent frozen campaign (highest cycle):

    * reason ``new_cycle`` -> the current cycle (or one started straight after
      it that emailed nobody, which freezes nothing) began then;
    * reason ``deleted`` -> the schedule was deleted and re-created since, so
      the current cycle was NOT started by a new-cycle press -> None.

    None as well for a year never re-cycled. Not the audit log: an engineer's
    audit rows are rerouted to ``engineer_action_log``."""
    row = (
        await session.execute(
            select(SurveyCampaign)
            .where(
                SurveyCampaign.graduation_year == sched.graduation_year,
                SurveyCampaign.frozen_at.is_not(None),
                SurveyCampaign.cycle_seq < sched.cycle_seq,
            )
            .order_by(SurveyCampaign.cycle_seq.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None or row.frozen_reason != FROZEN_NEW_CYCLE:
        return None
    at = row.frozen_at
    if at.tzinfo is None:  # SQLite hands back naive datetimes; they are UTC.
        at = at.replace(tzinfo=datetime.UTC)
    return at


def _recent_restart_date(at: datetime.datetime | None) -> datetime.date | None:
    """The local day of a restart still inside the cooldown, else None."""
    if at is None or _now() - at >= datetime.timedelta(days=NEW_CYCLE_COOLDOWN_DAYS):
        return None
    return at.astimezone(_RESTART_TZ).date()


def _format_day(d: datetime.date) -> str:
    return f"{d:%b} {d.day}, {d.year}"


async def preview_new_cycle(
    session: AsyncSession, graduation_year: int
) -> SurveyNewCyclePreview | None:
    """What starting a new cycle for this year WOULD do — for the confirmation.

    Returns ``None`` when the year has no schedule (nothing to start a new cycle
    of). Nothing is mutated and nothing is sent.

    The counts exist because "Start new survey cycle" is irreversible: staff see
    how many alumni would be emailed, and how many of those already received the
    previous cycle, BEFORE committing. ``previously_emailed`` is the number this
    cycle would reach who are in the CURRENT cycle's send log — i.e. the people
    who would get a second email — which is the number that makes the blast size
    real rather than abstract.

    ``previously_emailed`` counts EVERY send-log row in the current cycle,
    including ones an engineer reset has superseded (#395): the question it
    answers is "who has already had an email from us this cycle", and a reset
    person had one. Only `eligible` is a blocking question, and it comes from
    `_load_recipients`, which applies the reset rules."""
    sched = (
        await session.execute(
            select(SurveySchedule).where(
                SurveySchedule.graduation_year == graduation_year
            )
        )
    ).scalar_one_or_none()
    if sched is None:
        return None
    restarted_on = _recent_restart_date(await cycle_restarted_at(session, sched))
    # Same eligibility the send itself uses, so the preview cannot promise a
    # different population than the campaign would actually reach.
    recipients = await survey_email._load_recipients(session, graduation_year)
    eligible, _duplicates = survey_email.dedupe_by_email(recipients)
    eligible_ids = {r.alumni_id for r in eligible}
    already = set(
        (
            await session.execute(
                select(SurveySendLog.alumni_id).where(
                    SurveySendLog.graduation_year == graduation_year,
                    SurveySendLog.cycle_seq == sched.cycle_seq,
                )
            )
        )
        .scalars()
        .all()
    )
    return SurveyNewCyclePreview(
        graduation_year=graduation_year,
        current_cycle=sched.cycle_seq,
        next_cycle=sched.cycle_seq + 1,
        current_status=sched.status,
        would_email=len(eligible_ids),
        previously_emailed=len(eligible_ids & already),
        already_restarted=restarted_on is not None,
        restarted_on=restarted_on,
    )


async def start_new_cycle(
    session: AsyncSession,
    *,
    graduation_year: int,
    start_date: datetime.date,
    actor_user_id: int | None,
    force: bool = False,
) -> SurveyScheduleItem | None:
    """Begin the NEXT campaign for a graduation year (#357) — the annual re-run.

    Advances ``cycle_seq``, which is what makes the whole cohort eligible again:
    the send log is scoped by cycle, so a new cycle starts with an empty
    "already emailed" set while every previous cycle's rows stay intact as
    history. Nothing is deleted.

    Deliberately SEPARATE from :func:`create_schedule` (Jake, 2026-08-03). The
    two intents — "fix the start date I mistyped" and "run this year's survey
    again" — are indistinguishable at the data layer but have opposite
    consequences, one of them an irreversible second email to the whole cohort.
    Splitting them means the destructive one is never reachable by accident from
    the corrective one.

    Returns ``None`` when the year has no schedule to advance; the caller turns
    that into a 404. Callers MUST confirm with the user first — see
    :func:`preview_new_cycle` for the counts that confirmation shows.

    api#736: the schedule row is locked (``FOR UPDATE``) so two concurrent
    calls for the same year cannot both read cycle N and both advance; the
    second waits, then sees the first's new cycle. A year whose current cycle
    was started less than :data:`NEW_CYCLE_COOLDOWN_DAYS` ago raises
    :class:`ConflictError` (409) unless ``force`` is set."""
    sched = (
        await session.execute(
            select(SurveySchedule)
            .where(SurveySchedule.graduation_year == graduation_year)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if sched is None:
        return None

    restarted_on = _recent_restart_date(await cycle_restarted_at(session, sched))
    if restarted_on is not None and not force:
        # Release the row lock; nothing was changed.
        await session.rollback()
        raise ConflictError(
            f"Class of {graduation_year} already started a new cycle on "
            f"{_format_day(restarted_on)}."
        )

    # api#714: save the ending cycle's numbers FIRST, in this same transaction,
    # so the advance below cannot commit without them — the Progress counts are
    # cycle-scoped and would otherwise be gone the moment the cycle moves.
    from app.services import survey_campaign_history

    await survey_campaign_history.freeze_current_cycle(
        session,
        sched,
        reason=survey_campaign_history.FROZEN_NEW_CYCLE,
        actor_user_id=actor_user_id,
    )

    previous_cycle = sched.cycle_seq
    sched.cycle_seq = previous_cycle + 1
    sched.start_date = start_date
    sched.status = STATUS_SCHEDULED
    sched.created_by_user_id = actor_user_id
    # A new cycle is not a resumption of the old one: clear the pause state so a
    # campaign paused in cycle N does not resume-shift cycle N+1's start_date.
    sched.paused_at = None
    sched.paused_from_status = None
    sched.last_run_at = None
    session.add(
        AuditLog(
            user_id=actor_user_id,
            action_type="survey_cycle_started",
            entity_type="survey_campaign",
            entity_id=graduation_year,
            new_value=(
                f"grad_year={graduation_year} "
                f"cycle={previous_cycle}->{sched.cycle_seq} "
                f"start_date={start_date.isoformat()}"
                + (" forced=true" if restarted_on is not None else "")
            ),
        )
    )
    await session.commit()
    return await get_schedule(session, graduation_year)


# --------------------------------------- campaign left behind by a send (#405) -
#
# Jake, 2026-08-05: he cleared every campaign, then sent to a graduation year from
# the console. Resend confirms the emails; the Surveys console showed no campaign
# for that year.
#
# That was correct as built — `POST /survey/campaigns/{year}/send` writes
# `survey_send_log` rows and nothing else — and the consequence was not. The
# SCHEDULE ROW is what the cron iterates, and the cadence (day 0 / +7 / +14) is
# derived from its `start_date`. With no row there is nothing for the cron to
# pick up, so a manual send delivers the initial email and THE TWO REMINDERS
# NEVER FIRE. Nothing says so: the send reports success, the console lists no
# campaign, and the silence looks like "no campaign was scheduled" rather than
# "two thirds of a campaign was silently dropped".
#
# AUTOMATIC, NOT A REFUSAL. The alternative was to refuse the send until a
# campaign exists, which is more predictable. Chosen against, for four reasons:
#
#   1. There is nothing left for the operator to decide. The cohort is the year
#      they picked, the cadence is fixed, and the start date is "when the initial
#      went out" — which the send log already knows exactly. A refusal makes them
#      re-enter facts the system holds, and the one field they could get wrong
#      (the start date) is precisely the one that silently mis-times reminders.
#   2. The failure it prevents is invisible; the state it creates is not. A
#      spurious campaign is listed in the console and deletable (#398, the same
#      day). A missing one shows nowhere and drops two emails.
#   3. Refusing leaves the ALREADY-BROKEN cohorts unfixable from the console —
#      Jake's cohort has send-log rows and no campaign right now, and pressing
#      Send again is how it gets one (nothing is re-emailed; see below).
#   4. Silently sending with no campaign is the one option that is definitely
#      wrong, and a refusal is not obviously better than the ask in the issue.
#
# THE CREATION IS DRIVEN BY THE SEND LOG, NOT BY THIS CALL'S OUTCOME. The
# campaign exists if and only if an email for (year, current cycle, stage 0) is
# on record, and its `start_date` is the EARLIEST such row. Three things fall out
# of that one rule, rather than needing three rules:
#
#   * a DRY RUN claims nothing, so there is nothing to find and nothing is
#     created — the guard is structural, not a second `if dry_run`;
#   * a send that emailed nobody because nobody was eligible creates no empty
#     campaign;
#   * a REPEAT send for a year that was emailed before this fix (sent=0, every
#     recipient already claimed) still leaves the campaign behind, BACKDATED to
#     the day those emails really went out — which is the repair path for the
#     cohorts already in this state. Using `today` there would shift the whole
#     cadence by however many days had passed.
#
# A PARTIAL SEND (the `limit` query param, or Resend throttling the run) creates a
# campaign that claims nothing about the people it did not reach. Every count the
# console shows comes from `survey_send_log`, so `sent_initial` is the real,
# partial number; and `select_stage_targets` scans stage 0 first, so the next cron
# run finishes the initial for the remainder BEFORE any reminder goes out,
# whatever the calendar says. The start date is the first delivered email either
# way, so the reminders are timed off a real event.


async def create_campaign_for_send(
    session: AsyncSession,
    *,
    graduation_year: int,
    cycle_seq: int,
    actor_user_id: int | None,
) -> bool:
    """Leave a campaign behind for a manual send to an unscheduled year (#405).

    Returns True when a ``survey_schedule`` row was created. Callers must only
    reach here having established that the year has NO schedule; this never
    replaces or edits an existing campaign (that is :func:`create_schedule` and
    :func:`start_new_cycle`, which mean different things).

    ``cycle_seq`` is PASSED IN — the cycle the send itself claimed under — and is
    never re-resolved here. That is the whole safety argument of this function.
    A manual send with no schedule resolves its cycle through
    :func:`survey_email.current_cycle_seq`, which for such a year returns
    ``next_cycle_seq`` — exactly what ``_upsert_schedule`` would have chosen for a
    fresh row. So the two agree today by construction, and threading the value
    through means they cannot be made to disagree by a later edit to either. The
    campaign therefore opens on the cycle the just-written send-log rows are in,
    which is what makes those rows read as ITS stage 0: the cycle-scoped
    double-send guard (``survey_email.logged_alumni_ids``) sees them, finds every
    recipient already logged for stage 0, and the campaign picks up at the
    reminders instead of re-emailing the cohort.

    Created ``active``, not ``scheduled``: the initial has already gone out. Both
    are runnable so the cron behaves identically either way, but ``scheduled``
    would tell an operator this campaign has not sent anything yet.
    """
    start_date = await _first_send_date(
        session, graduation_year=graduation_year, cycle_seq=cycle_seq
    )
    if start_date is None:
        # Nothing was emailed for this cycle — a dry run, or a send with no
        # eligible recipients. There is no campaign to leave behind.
        return False

    session.add(
        SurveySchedule(
            graduation_year=graduation_year,
            start_date=start_date,
            status=STATUS_ACTIVE,
            cycle_seq=cycle_seq,
            created_by_user_id=actor_user_id,
            last_run_at=_now(),
        )
    )
    session.add(
        AuditLog(
            user_id=actor_user_id,
            action_type="create_survey_schedule",
            entity_type="survey_campaign",
            entity_id=graduation_year,
            new_value=(
                f"created by a manual send; grad_year={graduation_year} "
                f"cycle={cycle_seq} start_date={start_date.isoformat()} "
                f"status={STATUS_ACTIVE}"
            ),
        )
    )
    await session.commit()
    return True


async def _first_send_date(
    session: AsyncSession, *, graduation_year: int, cycle_seq: int
) -> datetime.date | None:
    """The day this cycle's INITIAL email actually went out, or None if it hasn't.

    The reminder cadence is measured from ``start_date``, so a campaign created
    after the fact has to be anchored to a real event rather than to the clock at
    the moment somebody pressed a button. ``min(sent_at)`` over the cycle's stage-0
    rows is that event, recorded by the claim itself.

    Stage 0 specifically: a later stage is only reachable when a schedule already
    exists, so it cannot be the start of a campaign there is none of.

    Superseded rows (#395) are deliberately NOT filtered out. The question is
    "when did we first email this cohort", and a reset does not un-send an email;
    excluding them could only move the start date later, which is the direction
    that mis-times reminders.

    UTC, matching ``_today()`` — the clock ``_load_schedules_due`` compares
    ``start_date`` against.
    """
    first = await session.scalar(
        select(func.min(SurveySendLog.sent_at)).where(
            SurveySendLog.graduation_year == graduation_year,
            SurveySendLog.cycle_seq == cycle_seq,
            SurveySendLog.stage == STAGE_INITIAL,
        )
    )
    if first is None:
        return None
    if first.tzinfo is not None:
        first = first.astimezone(datetime.UTC)
    return first.date()


async def create_schedules_bulk(
    session: AsyncSession,
    *,
    items: list[SurveyScheduleCreateRequest],
    actor_user_id: int | None,
) -> list[SurveyScheduleItem]:
    """Create/replace schedules for many graduation years in one transaction.

    Each item is upserted with the same logic as :func:`create_schedule`. A
    duplicate ``graduation_year`` in the payload collapses to a single row —
    last one wins — so the result never has two schedules for the same year.
    Everything is committed once and the full, refreshed schedule list is
    returned (mirroring what :func:`list_schedules` would serve). An empty list
    is a no-op that just returns the current schedules.

    Start-date validation intentionally mirrors :func:`create_schedule`, which
    does not reject past dates — so none is added here."""
    # Dedupe by graduation_year, last occurrence wins (dict preserves order).
    deduped: dict[int, datetime.date] = {
        item.graduation_year: item.start_date for item in items
    }
    for graduation_year, start_date in deduped.items():
        await _upsert_schedule(
            session,
            graduation_year=graduation_year,
            start_date=start_date,
            actor_user_id=actor_user_id,
        )
    await session.commit()
    return await list_schedules(session)


# ------------------------------------------------------------ pause / resume ---
#
# PAUSE is the REVERSIBLE stop; `cancel` is the terminal one. Pausing only flips
# the status out of `_RUNNABLE_STATUSES`, which is by itself enough to stop the
# daily cron — `_load_schedules_due` never selects a `paused` row.
#
# Resume is the hard part. The stage a campaign sends is derived purely from
# `today - start_date` (`_stage_for`), so a naive pause silently EATS the rest of
# the campaign: pause on day 3, resume three weeks later, and `elapsed` is 24 —
# past the 2-week window — so the very next cron run marks the campaign
# `completed` and the two reminders never go out. Nothing would look broken; the
# cohort would just never be reminded.
#
# So resume restores the campaign to where it was in its CADENCE, not where the
# calendar has drifted to, by pushing `start_date` forward by the paused
# duration. `paused_at` is therefore load-bearing state, not an audit stamp.
#
# What resume does NOT need to reconstruct: partially-sent stages. Who has been
# emailed lives in `survey_send_log` (see `_logged_alumni_ids`), never in dates,
# and pause/resume never touch it. A half-finished initial therefore resumes on
# its own — `run_due_schedules` sends STAGE_INITIAL to anyone missing a stage-0
# log row before it will look at any reminder, whatever `elapsed` says.


def _resumed_start_date(
    *,
    start_date: datetime.date,
    paused_on: datetime.date | None,
    resumed_on: datetime.date,
) -> datetime.date:
    """The ``start_date`` a resuming campaign should carry.

    Two cases, because "shift by the paused duration" is only right for a
    campaign that was actually IN FLIGHT:

    * **In flight** (``paused_on > start_date``): shift forward by exactly the
      paused duration, so ``today - start_date`` — and therefore the stage — is
      the same number it was the day it was paused. The cadence continues rather
      than restarting: a campaign paused on day 3 resumes on day 3.

    * **Never started** (``paused_on <= start_date``): nothing had elapsed, so
      there is no cadence to preserve and shifting would be wrong — it would push
      a future start further into the future for no reason. It keeps its original
      start date... unless that date PASSED during the pause, in which case it
      starts today. That last clamp matters: honouring a start date 10 days gone
      would land the campaign at `elapsed=10`, and because the initial-first rule
      sends stage 0 anyway, it would fire the initial today and the 1-week
      reminder TOMORROW. Starting from today gives it the full, correct cadence,
      which is what "it never started" should mean.

    The two branches agree on the boundary (``paused_on == start_date`` yields
    ``resumed_on`` either way), so which side of the comparison it falls on is
    not load-bearing.

    ``paused_on`` is None only for a `paused` row that predates / bypassed the
    pause service (a hand-edited DB row): there is no duration to shift by, so
    the start date is left exactly as found rather than invented.
    """
    if paused_on is None:
        return start_date
    if paused_on <= start_date:
        return max(start_date, resumed_on)
    return start_date + (resumed_on - paused_on)


async def _load_schedule_row(
    session: AsyncSession, graduation_year: int
) -> SurveySchedule | None:
    stmt = select(SurveySchedule).where(
        SurveySchedule.graduation_year == graduation_year
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def pause_schedule(
    session: AsyncSession, graduation_year: int, *, actor_user_id: int | None
) -> SurveyScheduleItem | None:
    """Pause one year's campaign — a stop it can come back from.

    Returns None if there is no schedule for the year (the route 404s). Pausing
    an already-paused campaign is a no-op success: the caller asked for a state
    it is already in, and two admins hitting the button together must not fight
    over `paused_at`. Anything else (`completed`/`cancelled`) is a 409 rather
    than a silent no-op — it means the caller believes a campaign is running that
    isn't, and quietly succeeding would confirm that misconception."""
    sched = await _load_schedule_row(session, graduation_year)
    if sched is None:
        return None
    if sched.status == STATUS_PAUSED:
        return await get_schedule(session, graduation_year)
    if sched.status not in _RUNNABLE_STATUSES:
        raise ConflictError(
            f"Only a scheduled or active campaign can be paused — the "
            f"{graduation_year} campaign is {sched.status}."
        )
    # Remember what to come back to. Deriving it on resume is not reliable:
    # `last_run_at` (and the send log) survive a re-schedule — `_upsert_schedule`
    # resets status to `scheduled` but leaves both — so a re-scheduled year would
    # resume as `active` having never started.
    sched.paused_from_status = sched.status
    sched.paused_at = _now()
    sched.status = STATUS_PAUSED
    session.add(
        AuditLog(
            user_id=actor_user_id,
            action_type="pause_survey_schedule",
            entity_type="survey_campaign",
            entity_id=graduation_year,
            old_value=sched.paused_from_status,
            new_value=f"paused grad_year={graduation_year}",
        )
    )
    await session.commit()
    return await get_schedule(session, graduation_year)


async def resume_schedule(
    session: AsyncSession, graduation_year: int, *, actor_user_id: int | None
) -> SurveyScheduleItem | None:
    """Resume a paused campaign where its cadence left off (see the notes above).

    Returns None if there is no schedule for the year. Resuming a campaign that
    is already running is a no-op success (it is already in the requested state);
    resuming a `completed` or `cancelled` one is a 409 — cancel is terminal by
    design and resume must not become a back door around that."""
    sched = await _load_schedule_row(session, graduation_year)
    if sched is None:
        return None
    if sched.status in _RUNNABLE_STATUSES:
        return await get_schedule(session, graduation_year)
    if sched.status != STATUS_PAUSED:
        raise ConflictError(
            f"Only a paused campaign can be resumed — the {graduation_year} "
            f"campaign is {sched.status}. Re-schedule it instead."
        )
    resumed_on = _today()
    paused_at = sched.paused_at
    # `paused_at` is stored as timestamptz (UTC); `_today()` is the UTC date the
    # scheduler itself compares `start_date` against, so both sides of the shift
    # are measured on the same clock.
    paused_on = (
        paused_at.astimezone(datetime.UTC).date() if paused_at is not None else None
    )
    previous_start = sched.start_date
    sched.start_date = _resumed_start_date(
        start_date=previous_start, paused_on=paused_on, resumed_on=resumed_on
    )
    # Restore the status it held when paused; fall back to `scheduled` only for a
    # row that was never paused through this service (nothing recorded).
    sched.status = sched.paused_from_status or STATUS_SCHEDULED
    sched.paused_at = None
    sched.paused_from_status = None
    session.add(
        AuditLog(
            user_id=actor_user_id,
            action_type="resume_survey_schedule",
            entity_type="survey_campaign",
            entity_id=graduation_year,
            old_value=f"paused start_date={previous_start.isoformat()}",
            new_value=(
                f"resumed grad_year={graduation_year} status={sched.status} "
                f"start_date={sched.start_date.isoformat()}"
            ),
        )
    )
    await session.commit()
    return await get_schedule(session, graduation_year)


async def pause_all_schedules(
    session: AsyncSession, *, actor_user_id: int | None
) -> SurveySchedulePauseAllResult:
    """Pause EVERY runnable (scheduled/active) campaign at once — the reversible
    twin of :func:`cancel_all_schedules`.

    Same shape for the same reasons: one ``UPDATE ... RETURNING`` rather than a
    read-then-write loop, so the stop is atomic and the daily cron cannot pick up
    a year this call has already decided to stop; only ``_RUNNABLE_STATUSES``
    rows are touched, so paused/completed/cancelled campaigns keep their state;
    and it always writes ONE audit row, even for a no-op, because reaching for a
    blanket stop is itself an intervention worth tracing.

    Idempotent: a second press finds nothing runnable and reports 0, leaving the
    first press's ``paused_at`` stamps untouched — so "resume" still shifts by
    the real paused duration.

    ``paused_from_status`` is set from the row's CURRENT ``status`` in the same
    statement. Postgres evaluates every SET expression against the pre-UPDATE
    row, so it captures `scheduled`/`active` and not the `paused` being written.
    """
    result = await session.execute(
        update(SurveySchedule)
        .where(SurveySchedule.status.in_(_RUNNABLE_STATUSES))
        .values(
            paused_from_status=SurveySchedule.status,
            status=STATUS_PAUSED,
            paused_at=_now(),
        )
        .returning(SurveySchedule.graduation_year)
        .execution_options(synchronize_session=False)
    )
    years = sorted(result.scalars().all())
    session.add(
        AuditLog(
            user_id=actor_user_id,
            action_type="pause_all_survey_schedules",
            entity_type="survey_campaign",
            # No single entity — the years paused are named in new_value.
            entity_id=None,
            new_value=(
                f"paused={len(years)} "
                f"grad_years={','.join(str(y) for y in years) or 'none'}"
            ),
        )
    )
    await session.commit()
    return SurveySchedulePauseAllResult(paused=len(years), graduation_years=years)


async def cancel_schedule(
    session: AsyncSession, graduation_year: int, *, actor_user_id: int | None = None
) -> SurveyScheduleItem | None:
    """Cancel a schedule (no further sends). Returns None if there is none.

    Terminal and non-destructive: the row stays, keeping its ``cycle_seq`` and
    its place beside the send log, so the year's history still reads as "cycle N
    ran, and here is what it sent".

    NOT a weaker :func:`delete_schedule`, and not superseded by it (#398): delete
    now works on any campaign, but "stop this cohort's emails and leave the
    campaign listed" is a different intent from "get this campaign off my
    screen", and an operator wants both. Cancel is the one that keeps the year on
    the console with its counts attached.

    Audited, matching pause/resume and the two blanket switches — stopping a
    cohort's campaign is an intervention someone will later want explained."""
    existing = (
        await session.execute(
            select(SurveySchedule).where(
                SurveySchedule.graduation_year == graduation_year
            )
        )
    ).scalar_one_or_none()
    if existing is None:
        return None
    previous = existing.status
    existing.status = STATUS_CANCELLED
    session.add(
        AuditLog(
            user_id=actor_user_id,
            action_type="cancel_survey_schedule",
            entity_type="survey_campaign",
            entity_id=graduation_year,
            field_name="status",
            old_value=previous,
            new_value=STATUS_CANCELLED,
        )
    )
    await session.commit()
    return await get_schedule(session, graduation_year)


# ------------------------------------------------------ delete a campaign ------
#
# #398, Jake 2026-08-05: "make it so in the surveys you can delete the survey
# campaigns next to the resume button." A campaign scheduled for the wrong year
# or created by mistake was stuck there forever — pausing hid it, the row stayed.
#
# ANY CAMPAIGN, ANY STATUS (revised the same day). The first cut could only
# delete a campaign that had never emailed anyone; everything else was offered
# `cancel`, and an already-cancelled campaign got no control at all. Jake: "it
# still won't let me delete a campaign in the engineer dashboard" — his campaigns
# have all either sent or are already cancelled. Told why and offered the
# options, he chose: delete any campaign, KEEP the emails.
#
# DELETING A CAMPAIGN TAKES THE SCHEDULE ROW AND NOTHING ELSE. `survey_send_log`
# (what we emailed) and `survey_responses` (what alumni told us) are never
# touched, here or anywhere else — the same rule the per-alumnus reset was
# rewritten around on the same day.
#
# THE CONSTRAINT THAT MADE THE REFUSAL REAL, AND HOW IT IS ANSWERED
# -----------------------------------------------------------------
# `survey_schedule` is the ONLY holder of a year's `cycle_seq`, and the send log
# is scoped by it. Drop the row for a year with send-log rows in cycle 2 and the
# next campaign for that year starts at cycle 1 again: every alum reads as
# already emailed, `select_stage_targets` returns nothing at every stage, and the
# campaign "completes" having sent to nobody. That is #357 verbatim — a bug this
# codebase has already paid for once, and it fails SILENTLY.
#
# So the cycle number is the one thing that must outlive the row, and RETIRING
# the cycle is what this function does. It writes a `survey_campaign_retirement`
# row carrying the deleted campaign's `cycle_seq`, and
# `survey_email.current_cycle_seq` resolves a year with no schedule to one ABOVE
# the highest retired cycle. The retired campaign's send-log rows keep their own
# cycle number and simply stop being current:
#
#   * the cycle-scoped double-send guard (`logged_alumni_ids`) no longer sees
#     them, so the alumni that campaign emailed are eligible again;
#   * the send log's UNIQUE (year, alumni, stage, cycle, reset) cannot collide
#     with them, so the next campaign's claims are really inserted rather than
#     swallowed by `_claim_batch`'s ON CONFLICT DO NOTHING — which is the half of
#     this that would otherwise fail silently, exactly as it would have for the
#     per-alumnus reset without `reset_seq` (#395).
#
# That is deliberately the SAME mechanism as the reset, one level up: an
# append-only event that supersedes, never a rewrite of the rows superseded. A
# reset retires one alumnus's sends by `reset_seq`; this retires one campaign's
# sends by `cycle_seq`.
#
# WHAT A NEW CAMPAIGN FOR THAT YEAR THEN DOES. It emails everyone eligible,
# INCLUDING the people the deleted campaign emailed. Alumni who ANSWERED are
# still held out by the 365-day annual re-survey window — unchanged, and the same
# as after `start_new_cycle`. Deleting a campaign is not a way to re-ask someone
# who already replied; the per-alumnus reset is.
#
# CANCEL SURVIVES, and is not a lesser delete. Stopping a live campaign while
# keeping it listed is its own thing an operator wants, so both are offered:
# cancel for a campaign that is still running, delete for any campaign at all.


async def delete_schedule(
    session: AsyncSession, graduation_year: int, *, actor_user_id: int | None
) -> SurveyScheduleDeleteResult | None:
    """Delete a graduation year's campaign — whatever its status (#398).

    Returns ``None`` when the year has no schedule (the route 404s). Never
    refuses otherwise: `scheduled`, `active`, `paused`, `completed` and
    `cancelled` all delete, because a campaign nobody can remove is the complaint
    this is fixing.

    Removes the ``survey_schedule`` row and writes ONE
    ``survey_campaign_retirement`` row in its place, retiring the cycle it was on
    (see the section notes above). Nothing else changes: every ``survey_send_log``
    row and every ``survey_responses`` row stays exactly as it is, still on the
    alumni's profiles, still counted by the Resend usage meter — the emails
    really were sent. The counts are reported back and audited so the console can
    say what was retired rather than imply it was destroyed.
    """
    sched = (
        await session.execute(
            select(SurveySchedule).where(
                SurveySchedule.graduation_year == graduation_year
            )
        )
    ).scalar_one_or_none()
    if sched is None:
        return None

    previous_status = sched.status
    start_date = sched.start_date
    cycle_seq = getattr(sched, "cycle_seq", survey_email.FIRST_CYCLE)

    # api#714: a deleted campaign's numbers are kept like an advanced one's —
    # frozen in this transaction, before the schedule row goes.
    from app.services import survey_campaign_history

    await survey_campaign_history.freeze_current_cycle(
        session,
        sched,
        reason=survey_campaign_history.FROZEN_DELETED,
        actor_user_id=actor_user_id,
    )

    # This campaign's own emails — the rows the retirement moves out of the way.
    # Scoped to the cycle, because an earlier cycle's rows were retired by
    # whatever retired THEM and are not this action's doing.
    emails_retired = int(
        await session.scalar(
            select(func.count())
            .select_from(SurveySendLog)
            .where(
                SurveySendLog.graduation_year == graduation_year,
                SurveySendLog.cycle_seq == cycle_seq,
            )
        )
        or 0
    )
    responses_kept = int(
        await session.scalar(
            select(func.count())
            .select_from(SurveyResponse)
            .where(SurveyResponse.graduation_year == graduation_year)
        )
        or 0
    )

    session.add(
        SurveyCampaignRetirement(
            graduation_year=graduation_year,
            cycle_seq=cycle_seq,
            # Stamped here rather than left to the column default, so the event
            # carries the moment the operator acted (and so the row is complete
            # before it is flushed) — the same choice `reset_alumnus` makes.
            retired_at=_now(),
            retired_by_user_id=actor_user_id,
            previous_status=previous_status,
            start_date=start_date,
            sends_retired=emails_retired,
            responses_kept=responses_kept,
        )
    )
    await session.delete(sched)
    session.add(
        AuditLog(
            user_id=actor_user_id,
            action_type="delete_survey_schedule",
            entity_type="survey_campaign",
            entity_id=graduation_year,
            old_value=(
                f"status={previous_status} cycle={cycle_seq} "
                f"start_date={start_date.isoformat()}"
            ),
            # Spelled out because the obvious reading of "deleted a campaign" is
            # that the emails and answers went with it. They did not — they were
            # RETIRED, which is a statement about what the next campaign can see,
            # not about what is in the database.
            new_value=(
                f"deleted; retired cycle={cycle_seq} "
                f"(emails_retired={emails_retired} kept, "
                f"responses_kept={responses_kept}); "
                f"next campaign for {graduation_year} starts at "
                f"cycle={cycle_seq + 1}"
            ),
        )
    )
    await session.commit()
    return SurveyScheduleDeleteResult(
        graduation_year=graduation_year,
        previous_status=previous_status,
        retired_cycle=cycle_seq,
        next_cycle=cycle_seq + 1,
        emails_retired=emails_retired,
        responses_kept=responses_kept,
    )


async def cancel_all_schedules(
    session: AsyncSession, *, actor_user_id: int | None
) -> SurveyScheduleCancelAllResult:
    """Kill switch: cancel EVERY runnable (scheduled/active) campaign at once.

    A single ``UPDATE ... RETURNING`` rather than a read-then-write loop, so the
    stop is atomic — the daily cron can't pick up a year that this call has
    already decided to stop. Only ``scheduled``/``active`` rows are touched
    (``_RUNNABLE_STATUSES`` — the exact set ``_load_schedules_due`` picks up), so
    completed and already-cancelled campaigns keep their history. Idempotent:
    with nothing running it cancels nothing and reports 0.

    Always writes ONE audit row, even for a no-op — reaching for the kill switch
    is itself an intervention worth tracing, and the row records which years were
    stopped. For an engineer actor that row is rerouted into
    ``engineer_action_log`` by the audit hook (#199), which is where this action's
    trail actually lands since the endpoint is engineer-only.
    """
    result = await session.execute(
        update(SurveySchedule)
        .where(SurveySchedule.status.in_(_RUNNABLE_STATUSES))
        .values(status=STATUS_CANCELLED)
        .returning(SurveySchedule.graduation_year)
        .execution_options(synchronize_session=False)
    )
    years = sorted(result.scalars().all())
    session.add(
        AuditLog(
            user_id=actor_user_id,
            action_type="cancel_all_survey_schedules",
            entity_type="survey_campaign",
            # No single entity — the years cancelled are named in new_value.
            entity_id=None,
            new_value=(
                f"cancelled={len(years)} "
                f"grad_years={','.join(str(y) for y in years) or 'none'}"
            ),
        )
    )
    await session.commit()
    return SurveyScheduleCancelAllResult(
        cancelled=len(years), graduation_years=years
    )


# --------------------------------------------------------------- send cap ------

# Fallback if the seeded config row is ever missing (Resend Free tier).
_DEFAULT_DAILY_LIMIT = 100
_DEFAULT_MONTHLY_LIMIT = 3000


async def get_send_config(session: AsyncSession) -> SurveySendConfigItem:
    """The single-row send cap (id=1). Falls back to enabled Free-tier defaults
    if the row is somehow missing (the migration seeds it)."""
    row = (
        await session.execute(
            select(SurveySendConfig).where(SurveySendConfig.id == 1)
        )
    ).scalar_one_or_none()
    if row is None:
        return SurveySendConfigItem(
            enabled=True,
            daily_limit=_DEFAULT_DAILY_LIMIT,
            monthly_limit=_DEFAULT_MONTHLY_LIMIT,
        )
    return SurveySendConfigItem(
        enabled=row.enabled,
        daily_limit=row.daily_limit,
        monthly_limit=row.monthly_limit,
    )


async def update_send_config(
    session: AsyncSession,
    *,
    enabled: bool,
    daily_limit: int,
    monthly_limit: int,
    actor_user_id: int | None,
) -> SurveySendConfigItem:
    """Set the send cap (in-console admin control). Upserts the single row."""
    row = (
        await session.execute(
            select(SurveySendConfig).where(SurveySendConfig.id == 1)
        )
    ).scalar_one_or_none()
    if row is None:
        row = SurveySendConfig(id=1)
        session.add(row)
    row.enabled = enabled
    row.daily_limit = daily_limit
    row.monthly_limit = monthly_limit
    row.updated_by_user_id = actor_user_id
    await session.commit()
    return await get_send_config(session)


async def _run_allowance(session: AsyncSession) -> int | None:
    """How many emails may still be sent under the configured cap, or ``None``
    for unlimited (cap disabled).

    The cap is account-wide: the daily and monthly budgets minus what Resend has
    already sent today / this month (the same usage tally the console shows). A
    send may go up to whichever budget is tighter.

    NOT the cron's private number, despite living here (#417). It is read by the
    cron once per run to pace ALL years against one budget, and again inside
    :func:`survey_email.send_survey_stage`, which is where it is actually
    ENFORCED — so the console's manual send is bounded by it too. It used to be
    called from `_run_due_schedules_locked` alone, which is exactly why "Send
    now" could email an entire cohort straight past a limit the console was
    displaying beside the button. Reached through this module's attribute rather
    than copied, so the meter, the pacing and the gate stay one number."""
    config = await get_send_config(session)
    if not config.enabled:
        return None
    usage = await survey_email.get_send_usage(session)
    daily_remaining = max(0, config.daily_limit - usage.sent_today)
    monthly_remaining = max(0, config.monthly_limit - usage.sent_this_month)
    return min(daily_remaining, monthly_remaining)


# --------------------------------------------------------------- cron core -----


async def run_due_schedules(
    session: AsyncSession, actor_user_id: int | None = None
) -> SurveyScheduleRunSummary:
    """Send whatever is due across all runnable schedules (the cron core).

    Schedules are processed earliest-scheduled first. For each, the elapsed days
    give a CEILING on which stage may go out (:func:`survey_email.ceiling_stage_for`)
    and the send log decides the rest: the run sends the LOWEST stage at or below
    that ceiling which still has recipients with no log row. So the initial always
    finishes before any reminder, and — new — a reminder that could not drain
    inside its own week is finished later instead of being abandoned.

    A campaign is COMPLETED only when every stage has been offered (the ceiling
    has reached the 2-week reminder) AND none of them has a single unsent
    recipient left. Completion used to be decided from the calendar alone, before
    the recipients were even loaded: schedule twenty years at once against the
    default 100/day budget and the later cohorts flipped to `completed` on day 21
    having sent ZERO emails — terminally, with a summary that read like a clean
    finish. Elapsed days now cap what may be sent; they never declare it done.

    Sends are paced by a shared, account-wide budget (:func:`_run_allowance`): at
    most ``daily_limit``/day and ``monthly_limit``/month across ALL years, so a
    cohort trickles out over several days. When the cap is disabled the budget is
    unlimited and everything eligible is attempted (Resend's own 429 is then the
    only brake). Delivery is claimed and committed per batch inside
    :func:`survey_email.send_survey_stage`, so a re-run — or a resume after a 429
    or a spent budget — never re-emails anyone. On a 429, or once the budget is
    spent, we stop the whole run and the next daily cron resumes. Returns a
    per-year summary.

    ONE RUN AT A TIME (#358). The whole thing happens under
    :func:`survey_email.send_lock`; a second run — another cron delivery, or an
    admin's manual send — that cannot take the lock returns immediately with
    ``skipped_locked=True`` and an empty ``ran``. It does not wait and does not
    error: nothing is lost by skipping, since whatever was due is still due on
    the next run, and the alternative (two runs each reading the full daily
    budget before either has claimed anything) spends it twice.

    COMPLETION IS NOT SUCCESS (#359). A completed campaign reports
    ``non_responders`` — the alumni who received all three emails and never
    replied. They are the ones #151's third step wanted flagged for manual
    follow-up, and without the number a campaign that converted nobody looks
    exactly like one that converted everybody.
    """
    # Fail fast on misconfiguration rather than reporting an empty, clean run.
    # `send_survey_stage` checks these too; this only moves the error earlier.
    # Deliberately BEFORE the lock: a misconfigured deployment should say so on
    # every attempt, not depend on winning a race first.
    settings = survey_email.get_settings()
    if not settings.survey_app_base_url:
        raise ServiceError("SURVEY_APP_BASE_URL is not configured.")
    if not settings.survey_from_email:
        raise ServiceError("SURVEY_FROM_EMAIL is not configured.")

    async with survey_email.send_lock() as acquired:
        if not acquired:
            log.warning(
                "Survey cron skipped: another send already holds the lock."
            )
            return SurveyScheduleRunSummary(ran=[], skipped_locked=True)
        return await _run_due_schedules_locked(session, actor_user_id)


async def _run_due_schedules_locked(
    session: AsyncSession, actor_user_id: int | None
) -> SurveyScheduleRunSummary:
    """The cron body, run with the send lock held. See :func:`run_due_schedules`."""
    today = _today()
    schedules = await _load_schedules_due(session, today)
    # Snapshot the values we need up front: committing a batch mid-loop expires
    # the ORM instances, and re-reading an expired attribute in async context
    # would fail. Attribute *writes* (status/last_run_at) below are still fine.
    due = [(s, s.graduation_year, s.start_date) for s in schedules]

    # Shared daily/monthly send budget for this whole run (None = cap disabled).
    allowance = await _run_allowance(session)

    # ONE-OFF REMINDERS FIRST (api#669): the day-7 / day-14 follow-ups for
    # surveys sent to one alum from their profile. A handful at most, each one
    # a promise made to a specific person on a specific day, so they are not
    # left behind a large cohort draining the day's budget. They spend from the
    # same allowance and stop the run on a 429 like any class send. They never
    # touch `survey_send_log`, so no class campaign below sees them.
    one_off = await survey_one_off.send_due_reminders(session, limit=allowance)
    if allowance is not None:
        allowance -= one_off.sent
    if one_off.retry_after is not None:
        await session.commit()
        return SurveyScheduleRunSummary(
            ran=[], one_off_reminders_sent=one_off.sent
        )

    ran: list[SurveyScheduleRunItem] = []
    for sched, year, start_date in due:
        elapsed = (today - start_date).days
        max_stage = survey_email.ceiling_stage_for(elapsed)

        recipients = await survey_email._load_recipients(session, year)
        eligible, _dupes = survey_email.dedupe_by_email(recipients)
        # Asked here purely to decide COMPLETION — which has to happen before the
        # budget check, so a year the budget starves is never mistaken for a
        # finished one. `send_survey_stage` asks again and owns the answer it
        # sends on; nothing changes in between, and it is a pair of indexed
        # lookups on `survey_send_log`. `eligible` is passed through so the
        # cohort query itself is not repeated.
        # Scoped to the campaign's CURRENT cycle (#357). Read from the schedule
        # row we already hold rather than re-querying, so this completion check
        # and the send that follows it agree on which cycle they are in.
        cycle_seq = getattr(sched, "cycle_seq", survey_email.FIRST_CYCLE)
        _stage, targets = await survey_email.select_stage_targets(
            session,
            graduation_year=year,
            recipients=eligible,
            max_stage=max_stage,
            cycle_seq=cycle_seq,
        )

        if not targets:
            # Nothing is owed at any stage the calendar permits.
            sched.last_run_at = _now()
            if max_stage >= STAGE_REMINDER_2:
                # Every stage has been offered AND drained — genuinely finished.
                # Finished is not the same as answered: report how many of this
                # cycle's recipients never replied, so `completed` carries the
                # manual-follow-up backlog with it instead of hiding it (#359).
                # One extra query, and only on the run that completes a campaign.
                sched.status = STATUS_COMPLETED
                needs_followup = await _non_responder_count(session, year)
                if needs_followup:
                    log.info(
                        "Survey campaign %s (cycle %s) completed with %s "
                        "alumni who never responded — manual follow-up needed.",
                        year,
                        cycle_seq,
                        needs_followup,
                    )
                ran.append(
                    SurveyScheduleRunItem(
                        graduation_year=year,
                        stage=None,
                        sent=0,
                        remaining=0,
                        non_responders=needs_followup,
                    )
                )
            else:
                # Still inside the cadence — the later stages are simply not due
                # yet. Emphatically NOT complete.
                sched.status = STATUS_ACTIVE
                ran.append(
                    SurveyScheduleRunItem(
                        graduation_year=year, stage=None, sent=0, remaining=0
                    )
                )
            continue

        # Apply the shared budget: send at most `allowance` of this year's
        # targets this run, then stop — the rest resumes on the next cron. This
        # comes AFTER the completion decision on purpose: a year starved of
        # budget still owes emails and must never be completed.
        #
        # `send_survey_stage` now re-reads the same budget and clamps to the
        # tighter of the two (#417), which does NOT double-count: every delivered
        # email is claimed and committed before the next year is considered, so
        # the re-read has already absorbed exactly what was subtracted from
        # `allowance` here. This local running total stays because it is what
        # PACES one run across several years — the earliest campaign drains
        # first — and because it is the one figure that stays correct after a 429
        # releases a claim (the re-read would then read looser; `min` keeps this).
        if allowance is not None and allowance <= 0:
            break

        outcome = await survey_email.send_survey_stage(
            session,
            graduation_year=year,
            max_stage=max_stage,
            actor_user_id=actor_user_id,
            limit=allowance,
            recipients=eligible,
            scheduled=True,
            # The SAME cycle the completion check above used (#357) — passed,
            # not re-read, so the two cannot disagree mid-run.
            cycle_seq=cycle_seq,
        )
        sent = outcome.sent
        retry_after = outcome.retry_after
        if allowance is not None:
            allowance -= sent

        sched.status = STATUS_ACTIVE
        sched.last_run_at = _now()
        ran.append(
            SurveyScheduleRunItem(
                graduation_year=year,
                stage=outcome.stage,
                sent=sent,
                remaining=len(outcome.targets) - sent,
                retry_after_seconds=retry_after,
            )
        )
        if retry_after is not None:
            # Resend's limit is account-wide — stop; the next cron run resumes.
            break
        if allowance is not None and allowance <= 0:
            # Budget spent for this run — the rest resumes on the next cron.
            break

    await session.commit()
    return SurveyScheduleRunSummary(ran=ran, one_off_reminders_sent=one_off.sent)
