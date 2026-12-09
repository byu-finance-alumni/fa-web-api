"""Past survey campaigns and engineer campaign groups (api#714).

THE DESIGN IN ONE PARAGRAPH. Every (graduation year, cycle) gets ONE row in
``survey_campaigns``. While the cycle is the year's current one the row is LIVE:
it stores no numbers and every read computes them with the Progress table's own
definitions (:func:`_live_counts`), so a running campaign is never shown with
stale figures and never disagrees with the Progress tab. When the cycle ends —
:func:`survey_schedule.start_new_cycle` or :func:`survey_schedule.delete_schedule`
— :func:`freeze_current_cycle` writes the numbers onto the row INSIDE the same
transaction that advances / retires the cycle, so the advance cannot commit
without them. That is what "starting a new cycle never loses the previous
numbers" rests on.

The migration backfills a live row for every existing schedule, and
:func:`ensure_live_rows` re-does that idempotently, so a campaign created by any
path (schedule, bulk schedule, new cycle, manual send) gets a row — and an id to
group. It runs right after each of those writes (from their routes) and again
in :func:`run_upkeep`, which the daily survey cron calls together with
:func:`backfill_frozen_progress`. The reads (``list_history``,
``list_group_progress``, ``list_round_progress``) are pure reads: they never
insert, update or commit, and show whatever rows exist. Nothing here reads or
returns per-person data: only counts leave this module.
"""

from __future__ import annotations

import datetime
import logging

from sqlalchemy import case, delete, func, select, tuple_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from app.core.errors import ConflictError, NotFoundError
from app.models.audit import AuditLog
from app.models.survey_campaign import (
    FROZEN_DELETED,
    FROZEN_NEW_CYCLE,
    SurveyCampaign,
    SurveyCampaignGroup,
    SurveyCampaignGroupMember,
)
from app.models.survey_email_event import (
    BOUNCE_PERMANENT,
    EVENT_BOUNCED,
    SurveyEmailEvent,
)
from app.models.survey_schedule import SurveySchedule, SurveySendLog
from app.schemas.survey_campaign import (
    SurveyCampaignGroupItem,
    SurveyCampaignGroupProgress,
    SurveyCampaignGroupTotals,
    SurveyCampaignHistoryItem,
    SurveyCampaignProgressRow,
    SurveyCampaignProgressTotals,
    SurveyCampaignRoundProgress,
)
from app.services import survey_email

log = logging.getLogger(__name__)

__all__ = [
    "FROZEN_DELETED",
    "FROZEN_NEW_CYCLE",
    "add_to_group",
    "create_group",
    "default_label",
    "delete_group",
    "ensure_live_rows",
    "ensure_live_rows_quietly",
    "freeze_current_cycle",
    "list_group_progress",
    "list_groups",
    "list_history",
    "list_round_progress",
    "remove_from_group",
    "rename_group",
    "run_upkeep",
    "set_label",
]

_MONTHS = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)


def _today() -> datetime.date:
    return datetime.datetime.now(datetime.UTC).date()


def default_label(graduation_year: int, cycle_seq: int, start_date: datetime.date | None) -> str:
    """``Class of 2023, Dec 2026 re-send`` — or ``... survey`` for cycle 1."""
    kind = "survey" if cycle_seq <= 1 else "re-send"
    if start_date is None:
        return f"Class of {graduation_year}, campaign {cycle_seq}"
    return f"Class of {graduation_year}, {_MONTHS[start_date.month - 1]} {start_date.year} {kind}"


def _rate(filled: int, sent: int) -> float | None:
    return round(filled * 100.0 / sent, 1) if sent > 0 else None


# ------------------------------------------------------------- live numbers --


def _bounced_clause():
    """Correlated EXISTS: this send-log row's email permanently bounced."""
    return (
        select(SurveyEmailEvent.survey_email_event_id)
        .where(
            SurveyEmailEvent.resend_email_id == SurveySendLog.resend_email_id,
            SurveyEmailEvent.event_type == EVENT_BOUNCED,
            SurveyEmailEvent.bounce_type == BOUNCE_PERMANENT,
        )
        .exists()
    )


async def _live_counts(
    session: AsyncSession, pairs: list[tuple[int, int]]
) -> dict[tuple[int, int], tuple[int, int, int, datetime.date | None]]:
    """``{(year, cycle): (sent, filled_out, bounced, first_send_date)}``.

    ``sent`` and ``filled_out`` are EXACTLY the Progress table's ``recipients``
    and ``replied`` (same send-log scope, same reset rule, same definition of a
    reply via ``survey_schedule._qualifying_reply``), only keyed by an explicit
    cycle instead of the schedule's current one — so the history row for a live
    campaign reads the same as its Progress row."""
    if not pairs:
        return {}
    from app.services.survey_schedule import _REPLIED_STATUSES, _qualifying_reply

    replied = _qualifying_reply(_REPLIED_STATUSES)
    bounced = _bounced_clause()
    stmt = (
        select(
            SurveySendLog.graduation_year,
            SurveySendLog.cycle_seq,
            func.count(func.distinct(SurveySendLog.alumni_id)),
            func.count(func.distinct(case((replied, SurveySendLog.alumni_id)))),
            func.count(func.distinct(case((bounced, SurveySendLog.alumni_id)))),
            func.min(SurveySendLog.sent_at),
        )
        .where(
            tuple_(SurveySendLog.graduation_year, SurveySendLog.cycle_seq).in_(pairs),
            survey_email.send_not_superseded(),
        )
        .group_by(SurveySendLog.graduation_year, SurveySendLog.cycle_seq)
    )
    out: dict[tuple[int, int], tuple[int, int, int, datetime.date | None]] = {}
    for year, cycle, sent, filled, bounced_n, first in (await session.execute(stmt)).all():
        first_date = first.date() if isinstance(first, datetime.datetime) else first
        if isinstance(first_date, str):  # SQLite hands back text
            first_date = datetime.date.fromisoformat(first_date[:10])
        out[(int(year), int(cycle))] = (
            int(sent or 0),
            int(filled or 0),
            int(bounced_n or 0),
            first_date,
        )
    return out


async def ensure_live_rows(session: AsyncSession) -> None:
    """Give every schedule's current cycle a ``survey_campaigns`` row.

    Idempotent; commits only when it inserted something. A concurrent caller
    inserting the same row trips the unique key — harmless, rolled back and
    ignored (the other caller's row is the same row). Never called from a read."""
    schedules = (
        await session.execute(select(SurveySchedule.graduation_year, SurveySchedule.cycle_seq))
    ).all()
    if not schedules:
        return
    existing = set(
        (
            await session.execute(select(SurveyCampaign.graduation_year, SurveyCampaign.cycle_seq))
        ).all()
    )
    missing = [(y, c) for y, c in schedules if (y, c) not in existing]
    if not missing:
        return
    for year, cycle in missing:
        session.add(SurveyCampaign(graduation_year=year, cycle_seq=cycle))
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()


async def _rollback_quietly(session: AsyncSession) -> None:
    try:
        await session.rollback()
    except Exception:  # noqa: BLE001 - best effort; the caller already logged
        log.debug("survey campaigns: rollback after a failed upkeep step failed", exc_info=True)


async def ensure_live_rows_quietly(session: AsyncSession) -> None:
    """:func:`ensure_live_rows` for callers whose own work is already done and
    must not fail because of it (the routes that create or advance a schedule,
    and the daily cron). Any error is rolled back and logged; the next run of
    the daily survey job adds the row instead."""
    try:
        await ensure_live_rows(session)
    except Exception:  # noqa: BLE001 - must never fail the caller
        log.exception("survey campaigns: adding live campaign rows failed; the daily job retries")
        await _rollback_quietly(session)


async def run_upkeep(session: AsyncSession) -> None:
    """Keep ``survey_campaigns`` up to date — called by the daily survey cron.

    Gives every schedule's current cycle its row (:func:`ensure_live_rows`) and
    fills the Progress columns of campaigns frozen before the full row was saved
    (:func:`backfill_frozen_progress`). Both are idempotent and only ever add or
    fill in; nothing is deleted or overwritten. Never raises: a failure is
    rolled back and logged so it can never stop the cron's survey send."""
    await ensure_live_rows_quietly(session)
    try:
        await backfill_frozen_progress(session)
    except Exception:  # noqa: BLE001 - must never fail the cron
        log.exception("survey campaigns: Progress backfill failed in the daily job")
        await _rollback_quietly(session)


async def freeze_current_cycle(
    session: AsyncSession,
    sched: SurveySchedule,
    *,
    reason: str,
    actor_user_id: int | None,
) -> SurveyCampaign | None:
    """Save the numbers of ``sched``'s CURRENT cycle — WITHOUT committing.

    Call BEFORE the schedule row is changed or deleted, and let the caller's
    commit carry both, so the cycle cannot advance without its snapshot.

    A cycle that emailed nobody was never a campaign: its live row (if any) is
    dropped rather than frozen at zeros, so a mistyped schedule that was then
    re-cycled does not clutter the history. Returns the frozen row, or None."""
    from app.services.survey_schedule import current_cycle_progress

    year = sched.graduation_year
    cycle = sched.cycle_seq
    counts = await _live_counts(session, [(year, cycle)])
    # The year's Progress row as the table shows it right now — ``sched`` is
    # still on this cycle (callers freeze BEFORE advancing / deleting it).
    progress = (await current_cycle_progress(session)).get(year)
    row = (
        await session.execute(
            select(SurveyCampaign).where(
                SurveyCampaign.graduation_year == year,
                SurveyCampaign.cycle_seq == cycle,
            )
        )
    ).scalar_one_or_none()
    if row is not None and row.frozen_at is not None:
        return row  # already frozen; never overwrite a saved campaign
    sent, filled, bounced, _first = counts.get((year, cycle), (0, 0, 0, None))
    if progress is not None:
        # Same definitions; take the Progress table's own figures so the frozen
        # row is exactly what it showed.
        sent, filled = progress.recipients, progress.replied
    if sent == 0:
        if row is not None:
            await session.delete(row)
        return None
    if row is None:
        row = SurveyCampaign(graduation_year=year, cycle_seq=cycle)
        session.add(row)
    row.start_date = sched.start_date
    row.label = row.label or default_label(year, cycle, sched.start_date)
    row.end_date = _today()
    row.final_status = sched.status
    row.frozen_at = datetime.datetime.now(datetime.UTC)
    row.frozen_reason = reason
    row.frozen_by_user_id = actor_user_id
    row.sent = sent
    row.opened = None
    row.filled_out = filled
    row.bounced = bounced
    if progress is not None:
        # The rest of the Progress row, so a past campaign can fill every column.
        row.confirmed = progress.confirmed
        row.no_reply_yet = progress.no_reply_yet
        row.awaiting_review = progress.awaiting_review
        row.applied = progress.applied
        row.rejected = progress.rejected
        row.needs_follow_up = progress.non_responders
        row.median_fill_seconds = progress.median_fill_seconds
    return row


# ------------------------------------------------------------------ reads ----


async def _items(
    session: AsyncSession, rows: list[SurveyCampaign]
) -> list[SurveyCampaignHistoryItem]:
    schedules = {
        s.graduation_year: s
        for s in (await session.execute(select(SurveySchedule))).scalars().all()
    }
    live_pairs = [(r.graduation_year, r.cycle_seq) for r in rows if r.frozen_at is None]
    live = await _live_counts(session, live_pairs)
    items: list[SurveyCampaignHistoryItem] = []
    for r in rows:
        if r.frozen_at is not None:
            sent = r.sent or 0
            filled = r.filled_out or 0
            items.append(
                SurveyCampaignHistoryItem(
                    survey_campaign_id=r.survey_campaign_id,
                    graduation_year=r.graduation_year,
                    cycle_seq=r.cycle_seq,
                    label=r.label or default_label(r.graduation_year, r.cycle_seq, r.start_date),
                    label_is_custom=r.label is not None
                    and r.label != default_label(r.graduation_year, r.cycle_seq, r.start_date),
                    start_date=r.start_date,
                    end_date=r.end_date,
                    live=False,
                    status=r.final_status,
                    sent=sent,
                    opened=r.opened,
                    filled_out=filled,
                    bounced=r.bounced or 0,
                    response_rate=_rate(filled, sent),
                    frozen_at=r.frozen_at,
                )
            )
            continue
        sched = schedules.get(r.graduation_year)
        current = sched is not None and sched.cycle_seq == r.cycle_seq
        sent, filled, bounced, first = live.get((r.graduation_year, r.cycle_seq), (0, 0, 0, None))
        start = sched.start_date if current else first
        items.append(
            SurveyCampaignHistoryItem(
                survey_campaign_id=r.survey_campaign_id,
                graduation_year=r.graduation_year,
                cycle_seq=r.cycle_seq,
                label=r.label or default_label(r.graduation_year, r.cycle_seq, start),
                label_is_custom=r.label is not None,
                start_date=start,
                end_date=None,
                live=True,
                # A live row whose cycle is no longer the schedule's was left
                # behind by an advance that predates this feature: still
                # computed, but it is not running.
                status=sched.status if current else "ended",
                sent=sent,
                opened=None,
                filled_out=filled,
                bounced=bounced,
                response_rate=_rate(filled, sent),
                frozen_at=None,
            )
        )
    return items


async def list_history(session: AsyncSession) -> list[SurveyCampaignHistoryItem]:
    """Every campaign, newest graduation year first, newest cycle first.

    A pure read. A schedule whose current cycle has no row yet (the daily job or
    the write that created it adds one) is simply not listed until it has one:
    every item needs a real ``survey_campaign_id`` to be renamed or grouped, and
    that schedule's numbers are on the Progress table meanwhile."""
    rows = list(
        (
            await session.execute(
                select(SurveyCampaign).order_by(
                    SurveyCampaign.graduation_year.desc(),
                    SurveyCampaign.cycle_seq.desc(),
                )
            )
        )
        .scalars()
        .all()
    )
    return await _items(session, rows)


async def _campaign_or_404(session: AsyncSession, campaign_id: int) -> SurveyCampaign:
    row = await session.get(SurveyCampaign, campaign_id)
    if row is None:
        raise NotFoundError("No such campaign.")
    return row


async def set_label(
    session: AsyncSession,
    campaign_id: int,
    label: str | None,
    *,
    actor_user_id: int | None,
) -> SurveyCampaignHistoryItem:
    """Rename a campaign. ``None`` puts the default label back."""
    row = await _campaign_or_404(session, campaign_id)
    old = row.label
    if label is None and row.frozen_at is not None:
        # A frozen row stores its effective label; "default" means re-derive it.
        label = default_label(row.graduation_year, row.cycle_seq, row.start_date)
    row.label = label
    session.add(
        AuditLog(
            user_id=actor_user_id,
            action_type="survey_campaign_label",
            entity_type="survey_campaign",
            entity_id=row.survey_campaign_id,
            old_value=(old or "(default)")[:500],
            new_value=(label or "(default)")[:500],
        )
    )
    await session.commit()
    row = await _campaign_or_404(session, campaign_id)
    return (await _items(session, [row]))[0]


# ----------------------------------------------------------------- groups ----


def _totals(items: list[SurveyCampaignHistoryItem]) -> SurveyCampaignGroupTotals:
    sent = sum(i.sent for i in items)
    filled = sum(i.filled_out for i in items)
    opened_vals = [i.opened for i in items if i.opened is not None]
    return SurveyCampaignGroupTotals(
        campaigns=len(items),
        sent=sent,
        opened=sum(opened_vals) if opened_vals else None,
        filled_out=filled,
        bounced=sum(i.bounced for i in items),
        response_rate=_rate(filled, sent),
    )


async def list_groups(session: AsyncSession) -> list[SurveyCampaignGroupItem]:
    """Every group (alphabetical) with its campaigns (newest first) + totals."""
    groups = list(
        (
            await session.execute(
                select(SurveyCampaignGroup).order_by(
                    func.lower(SurveyCampaignGroup.name),
                    SurveyCampaignGroup.survey_campaign_group_id,
                )
            )
        )
        .scalars()
        .all()
    )
    if not groups:
        return []
    members = (
        await session.execute(
            select(
                SurveyCampaignGroupMember.survey_campaign_group_id,
                SurveyCampaignGroupMember.survey_campaign_id,
            )
        )
    ).all()
    campaign_ids = {cid for _g, cid in members}
    rows = (
        list(
            (
                await session.execute(
                    select(SurveyCampaign).where(
                        SurveyCampaign.survey_campaign_id.in_(campaign_ids)
                    )
                )
            )
            .scalars()
            .all()
        )
        if campaign_ids
        else []
    )
    by_id = {i.survey_campaign_id: i for i in await _items(session, rows)}
    out: list[SurveyCampaignGroupItem] = []
    for g in groups:
        items = [
            by_id[cid] for gid, cid in members if gid == g.survey_campaign_group_id and cid in by_id
        ]
        items.sort(
            key=lambda i: (
                i.start_date or datetime.date.min,
                i.graduation_year,
                i.cycle_seq,
            ),
            reverse=True,
        )
        out.append(
            SurveyCampaignGroupItem(
                survey_campaign_group_id=g.survey_campaign_group_id,
                name=g.name,
                created_at=g.created_at,
                campaigns=items,
                totals=_totals(items),
            )
        )
    return out


# ------------------------------------------- group boxes (Survey tab) ------

_PROGRESS_TOTAL_FIELDS = (
    "confirmed",
    "no_reply_yet",
    "awaiting_review",
    "applied",
    "rejected",
    "non_responders",
)


def _progress_totals(rows: list[SurveyCampaignProgressRow]) -> SurveyCampaignProgressTotals:
    """Sum each column down the group, as the Progress table's "All years" row
    does. A column any campaign lacks (frozen before the full row was saved)
    totals ``None`` rather than a sum that silently skips that campaign."""
    optional: dict[str, int | None] = {}
    for field in _PROGRESS_TOTAL_FIELDS:
        vals = [getattr(r, field) for r in rows]
        optional[field] = None if any(v is None for v in vals) else sum(vals)
    return SurveyCampaignProgressTotals(
        recipients=sum(r.recipients for r in rows),
        replied=sum(r.replied for r in rows),
        **optional,
    )


def _frozen_progress_row(c: SurveyCampaign) -> SurveyCampaignProgressRow:
    """A frozen campaign as a Progress row, exactly as saved."""
    year, cycle = c.graduation_year, c.cycle_seq
    return SurveyCampaignProgressRow(
        survey_campaign_id=c.survey_campaign_id,
        graduation_year=year,
        cycle_seq=cycle,
        label=c.label or default_label(year, cycle, c.start_date),
        live=False,
        status=c.final_status,
        start_date=c.start_date,
        end_date=c.end_date,
        recipients=c.sent or 0,
        replied=c.filled_out or 0,
        confirmed=c.confirmed,
        no_reply_yet=c.no_reply_yet,
        awaiting_review=c.awaiting_review,
        applied=c.applied,
        rejected=c.rejected,
        non_responders=c.needs_follow_up,
        median_fill_seconds=c.median_fill_seconds,
    )


# Columns a pre-full-freeze row is missing, and their CycleProgress source.
_BACKFILL_COLUMNS = (
    ("confirmed", "confirmed"),
    ("awaiting_review", "awaiting_review"),
    ("applied", "applied"),
    ("rejected", "rejected"),
    ("needs_follow_up", "non_responders"),
    ("median_fill_seconds", "median_fill_seconds"),
)


async def backfill_frozen_progress(session: AsyncSession) -> int:
    """Fill in the Progress columns of campaigns frozen before the full row was
    saved (they kept only sent / filled_out / bounced). Returns rows filled.

    Each is recomputed with :func:`survey_schedule.cycle_progress` — the Progress
    table's own aggregates — for its year + cycle AS OF its ``frozen_at``, i.e.
    what the table showed just before the cycle ended. Idempotent and safe:

    * only rows with ``confirmed IS NULL`` are touched, so once filled a row is
      never recomputed; the UPDATE repeats that guard, so a concurrent reader
      cannot write twice;
    * only NULL columns are written. Saved ``sent`` / ``filled_out`` /
      ``bounced`` are never overwritten — if the recomputed Emailed / Replied
      differ, the saved figures stay (and are logged), and "No reply yet" is
      derived from the saved figures so the row stays self-consistent;
    * any failure is rolled back and logged; the reads keep showing dashes for
      the missing columns and the next daily run tries again.

    Run by the daily survey cron (:func:`run_upkeep`), never by a read.
    """
    from app.services.survey_schedule import cycle_progress

    try:
        rows = list(
            (
                await session.execute(
                    select(SurveyCampaign).where(
                        SurveyCampaign.frozen_at.is_not(None),
                        SurveyCampaign.confirmed.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            return 0
        for c in rows:
            year, cycle = c.graduation_year, c.cycle_seq
            p = (await cycle_progress(session, {year: cycle}, as_of=c.frozen_at)).get(year)
            if p is None:
                continue
            values: dict[str, object] = {}
            sent, filled = c.sent, c.filled_out
            if sent is None:
                values["sent"] = sent = p.recipients
            if filled is None:
                values["filled_out"] = filled = p.replied
            if (sent, filled) != (p.recipients, p.replied):
                log.warning(
                    "survey campaign %s (year %s cycle %s): saved emailed/replied %s/%s "
                    "differ from recomputed %s/%s; keeping the saved figures",
                    c.survey_campaign_id,
                    year,
                    cycle,
                    sent,
                    filled,
                    p.recipients,
                    p.replied,
                )
            if c.no_reply_yet is None:
                values["no_reply_yet"] = max(0, sent - filled)
            for column, source in _BACKFILL_COLUMNS:
                if getattr(c, column) is None:
                    values[column] = getattr(p, source)
            await session.execute(
                update(SurveyCampaign)
                .where(
                    SurveyCampaign.survey_campaign_id == c.survey_campaign_id,
                    SurveyCampaign.confirmed.is_(None),
                )
                .values(**values)
                .execution_options(synchronize_session=False)
            )
            # Mirror onto the loaded object WITHOUT dirtying it (the guarded
            # UPDATE above is the only write).
            for column, value in values.items():
                set_committed_value(c, column, value)
        await session.commit()
        log.info("survey campaigns: filled the Progress columns of %d frozen row(s)", len(rows))
        return len(rows)
    except Exception:  # noqa: BLE001 - a backfill must never break the daily job
        log.exception("survey campaigns: Progress backfill failed; showing saved columns")
        await session.rollback()
        return 0


async def list_round_progress(session: AsyncSession) -> list[SurveyCampaignRoundProgress]:
    """Previous campaigns "pushed down" under the Progress table: every frozen
    campaign NOT in an engineer group (grouped ones show in their group's box),
    grouped by the day its cycle ended (one "Start new cycle" press =
    one round), newest round first, each as a copy of the Progress table —
    newest cohort first, plus the "All years" total.

    One query, and a pure read. A row frozen before the full row was saved
    shows only the columns it has (the rest ``None``) until the daily job's
    :func:`backfill_frozen_progress` fills them. Numbers only; nothing per
    person."""
    frozen = (
        (
            await session.execute(
                select(SurveyCampaign)
                .where(
                    SurveyCampaign.frozen_at.is_not(None),
                    # A campaign the engineer put in a named group shows in that
                    # group's box instead, never twice (Jake, 2026-12-02). A
                    # round whose campaigns are all grouped disappears.
                    ~select(SurveyCampaignGroupMember.survey_campaign_id)
                    .where(
                        SurveyCampaignGroupMember.survey_campaign_id
                        == SurveyCampaign.survey_campaign_id
                    )
                    .exists(),
                )
                .order_by(
                    SurveyCampaign.graduation_year.desc(),
                    SurveyCampaign.cycle_seq.desc(),
                )
            )
        )
        .scalars()
        .all()
    )
    by_day: dict[datetime.date, list[SurveyCampaignProgressRow]] = {}
    for c in frozen:
        ended = c.end_date or c.frozen_at.date()
        by_day.setdefault(ended, []).append(_frozen_progress_row(c))
    return [
        SurveyCampaignRoundProgress(ended_on=day, rows=rows, totals=_progress_totals(rows))
        for day, rows in sorted(by_day.items(), key=lambda kv: kv[0], reverse=True)
    ]


async def list_group_progress(session: AsyncSession) -> list[SurveyCampaignGroupProgress]:
    """Every group, newest first, as a copy of the Campaign Progress table.

    A fixed number of queries however many groups there are: groups, members,
    their campaigns, the schedules, and the Progress aggregates once.

    * LIVE campaign on its year's current cycle: the year's Progress row,
      computed by :func:`survey_schedule.current_cycle_progress` — the same
      aggregates the Progress table is built from, so the two always agree.
    * FROZEN campaign: the numbers saved when its cycle ended. One frozen before
      the full row was saved has only Emailed / Replied; the rest is ``None``
      until the daily job's :func:`backfill_frozen_progress` fills it in.
    * A live row left behind on a cycle that is no longer current (an advance
      that predates api#714): Emailed / Replied for its own cycle, rest ``None``.

    A pure read. Numbers only; nothing per person."""
    from app.services.survey_schedule import current_cycle_progress

    groups = list(
        (
            await session.execute(
                select(SurveyCampaignGroup).order_by(
                    SurveyCampaignGroup.created_at.desc(),
                    SurveyCampaignGroup.survey_campaign_group_id.desc(),
                )
            )
        )
        .scalars()
        .all()
    )
    if not groups:
        return []
    members = (
        await session.execute(
            select(
                SurveyCampaignGroupMember.survey_campaign_group_id,
                SurveyCampaignGroupMember.survey_campaign_id,
            )
        )
    ).all()
    campaign_ids = {cid for _g, cid in members}
    campaigns: dict[int, SurveyCampaign] = {}
    if campaign_ids:
        campaigns = {
            c.survey_campaign_id: c
            for c in (
                await session.execute(
                    select(SurveyCampaign).where(
                        SurveyCampaign.survey_campaign_id.in_(campaign_ids)
                    )
                )
            )
            .scalars()
            .all()
        }
    schedules = {
        s.graduation_year: s
        for s in (await session.execute(select(SurveySchedule))).scalars().all()
    }
    live = [c for c in campaigns.values() if c.frozen_at is None]
    current = await current_cycle_progress(session) if live else {}
    stale_pairs = [
        (c.graduation_year, c.cycle_seq)
        for c in live
        if (sched := schedules.get(c.graduation_year)) is None
        or sched.cycle_seq != c.cycle_seq
    ]
    stale = await _live_counts(session, stale_pairs)

    rows_by_id: dict[int, SurveyCampaignProgressRow] = {}
    for c in campaigns.values():
        year, cycle = c.graduation_year, c.cycle_seq
        if c.frozen_at is not None:
            rows_by_id[c.survey_campaign_id] = _frozen_progress_row(c)
            continue
        sched = schedules.get(year)
        if sched is not None and sched.cycle_seq == cycle:
            p = current.get(year)
            rows_by_id[c.survey_campaign_id] = SurveyCampaignProgressRow(
                survey_campaign_id=c.survey_campaign_id,
                graduation_year=year,
                cycle_seq=cycle,
                label=c.label or default_label(year, cycle, sched.start_date),
                live=True,
                status=sched.status,
                start_date=sched.start_date,
                recipients=p.recipients if p else 0,
                replied=p.replied if p else 0,
                confirmed=p.confirmed if p else 0,
                no_reply_yet=p.no_reply_yet if p else 0,
                awaiting_review=p.awaiting_review if p else 0,
                applied=p.applied if p else 0,
                rejected=p.rejected if p else 0,
                non_responders=p.non_responders if p else 0,
                median_fill_seconds=p.median_fill_seconds if p else None,
            )
            continue
        sent, filled, _bounced, first = stale.get((year, cycle), (0, 0, 0, None))
        rows_by_id[c.survey_campaign_id] = SurveyCampaignProgressRow(
            survey_campaign_id=c.survey_campaign_id,
            graduation_year=year,
            cycle_seq=cycle,
            label=c.label or default_label(year, cycle, first),
            live=True,
            status="ended",
            start_date=first,
            recipients=sent,
            replied=filled,
        )

    out: list[SurveyCampaignGroupProgress] = []
    for g in groups:
        rows = [
            rows_by_id[cid]
            for gid, cid in members
            if gid == g.survey_campaign_group_id and cid in rows_by_id
        ]
        # Newest cohort first, like the Progress table; newest cycle first within a year.
        rows.sort(key=lambda r: (r.graduation_year, r.cycle_seq), reverse=True)
        out.append(
            SurveyCampaignGroupProgress(
                survey_campaign_group_id=g.survey_campaign_group_id,
                name=g.name,
                created_at=g.created_at,
                rows=rows,
                totals=_progress_totals(rows),
            )
        )
    return out


async def _group_item(session: AsyncSession, group_id: int) -> SurveyCampaignGroupItem:
    for g in await list_groups(session):
        if g.survey_campaign_group_id == group_id:
            return g
    raise NotFoundError("No such group.")


async def _group_or_404(session: AsyncSession, group_id: int) -> SurveyCampaignGroup:
    g = await session.get(SurveyCampaignGroup, group_id)
    if g is None:
        raise NotFoundError("No such group.")
    return g


async def _name_taken(session: AsyncSession, name: str, *, except_id: int | None = None) -> bool:
    stmt = select(SurveyCampaignGroup.survey_campaign_group_id).where(
        func.lower(SurveyCampaignGroup.name) == name.lower()
    )
    if except_id is not None:
        stmt = stmt.where(SurveyCampaignGroup.survey_campaign_group_id != except_id)
    return (await session.execute(stmt)).first() is not None


def _audit(actor: int | None, action: str, group_id: int, old=None, new=None) -> AuditLog:
    return AuditLog(
        user_id=actor,
        action_type=action,
        entity_type="survey_campaign_group",
        entity_id=group_id,
        old_value=old[:500] if old else None,
        new_value=new[:500] if new else None,
    )


async def create_group(
    session: AsyncSession, name: str, *, actor_user_id: int | None
) -> SurveyCampaignGroupItem:
    if await _name_taken(session, name):
        raise ConflictError("A group with that name already exists.")
    g = SurveyCampaignGroup(name=name, created_by_user_id=actor_user_id)
    session.add(g)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError("A group with that name already exists.") from exc
    session.add(
        _audit(actor_user_id, "survey_campaign_group_create", g.survey_campaign_group_id, new=name)
    )
    await session.commit()
    return await _group_item(session, g.survey_campaign_group_id)


async def rename_group(
    session: AsyncSession, group_id: int, name: str, *, actor_user_id: int | None
) -> SurveyCampaignGroupItem:
    g = await _group_or_404(session, group_id)
    if await _name_taken(session, name, except_id=group_id):
        raise ConflictError("A group with that name already exists.")
    old = g.name
    g.name = name
    session.add(_audit(actor_user_id, "survey_campaign_group_rename", group_id, old, name))
    await session.commit()
    return await _group_item(session, group_id)


async def delete_group(session: AsyncSession, group_id: int, *, actor_user_id: int | None) -> None:
    """Delete the group only — the campaigns in it are untouched."""
    g = await _group_or_404(session, group_id)
    name = g.name
    await session.execute(
        delete(SurveyCampaignGroupMember).where(
            SurveyCampaignGroupMember.survey_campaign_group_id == group_id
        )
    )
    await session.delete(g)
    session.add(_audit(actor_user_id, "survey_campaign_group_delete", group_id, old=name))
    await session.commit()


async def add_to_group(
    session: AsyncSession,
    group_id: int,
    campaign_id: int,
    *,
    actor_user_id: int | None,
) -> SurveyCampaignGroupItem:
    """Add a campaign to a group. Adding one already there is a no-op."""
    await _group_or_404(session, group_id)
    await _campaign_or_404(session, campaign_id)
    already = (
        await session.execute(
            select(SurveyCampaignGroupMember.survey_campaign_id).where(
                SurveyCampaignGroupMember.survey_campaign_group_id == group_id,
                SurveyCampaignGroupMember.survey_campaign_id == campaign_id,
            )
        )
    ).first()
    if already is None:
        session.add(
            SurveyCampaignGroupMember(
                survey_campaign_group_id=group_id, survey_campaign_id=campaign_id
            )
        )
        session.add(
            _audit(
                actor_user_id,
                "survey_campaign_group_add",
                group_id,
                new=f"campaign={campaign_id}",
            )
        )
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
    return await _group_item(session, group_id)


async def remove_from_group(
    session: AsyncSession,
    group_id: int,
    campaign_id: int,
    *,
    actor_user_id: int | None,
) -> SurveyCampaignGroupItem:
    """Take a campaign out of a group. Removing one not in it is a no-op."""
    await _group_or_404(session, group_id)
    result = await session.execute(
        delete(SurveyCampaignGroupMember).where(
            SurveyCampaignGroupMember.survey_campaign_group_id == group_id,
            SurveyCampaignGroupMember.survey_campaign_id == campaign_id,
        )
    )
    if (result.rowcount or 0) > 0:
        session.add(
            _audit(
                actor_user_id,
                "survey_campaign_group_remove",
                group_id,
                old=f"campaign={campaign_id}",
            )
        )
    await session.commit()
    return await _group_item(session, group_id)
