"""Alumni profile aggregation.

Assembles the read-only ``ProfileRead`` payload for one alumni: the core record
plus every related collection the profile tabs render. One call per related
table; for a single alumni the row counts are tiny, so this stays well within
the dashboard/profile performance budget.
"""

from __future__ import annotations

import contextlib
import datetime
import logging
import re
from collections.abc import Iterable
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import data_rules
from app.core.audit_context import audit_source, new_change_set_id
from app.core.dropdowns import ENGAGEMENT_FLAG_TAGS, engagement_flag_for_tag
from app.core.errors import ConflictError, NotFoundError
from app.core.security import AuthorizationError
from app.models.alumni import Alumni
from app.models.audit import AuditLog
from app.models.contact import AlumniContactInfo
from app.models.crm import Attachment, FollowUpTask, Interaction, Survey
from app.models.custom_engagement import CustomEngagement
from app.models.donation import Donation
from app.models.employment import (
    CurrentEmployment,
    EducationHistory,
    EmploymentHistory,
)
from app.models.engagement import (
    AlumniEngagement,
    AlumniProgramEngagement,
    FinanceSocietyLeadership,
)
from app.models.event import Event, EventAttendance
from app.models.survey_reset import SurveyResetLog
from app.models.survey_response import COMMENTS_KEY, SurveyResponse, payload_field_count
from app.models.survey_schedule import SurveySchedule, SurveySendLog
from app.models.tags import AlumniStatusLabel, AlumniTag, StatusLabel, Tag
from app.models.user import User
from app.schemas.alumni import (
    VIEW_ONLY_HIDDEN_CONTACT_FIELDS,
    AlumniRead,
    minimize_alumni_read,
)
from app.schemas.profile import (
    AttachmentRead,
    AuditEntryRead,
    ConferenceAttendedRead,
    ContactRead,
    CurrentCareerRead,
    CustomEngagementCreate,
    CustomEngagementRead,
    EducationCreate,
    EducationRead,
    EducationUpdate,
    EmploymentHistoryCreate,
    EmploymentHistoryRead,
    EmploymentHistoryUpdate,
    EngagementHistoryItem,
    EngagementNoteRead,
    EventAttendanceCreate,
    EventAttendedRead,
    InteractionCreate,
    InteractionRead,
    InteractionUpdate,
    LeadershipCreate,
    LeadershipRead,
    LeadershipUpdate,
    PayItForwardSummary,
    ProfileRead,
    ProgramEngagementRead,
    StatusLabelCreate,
    SurveyRead,
    TagCreate,
    TaskCreate,
    TaskRead,
)
from app.services import survey_email, survey_one_off

log = logging.getLogger(__name__)


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _full_name(first: str | None, last: str | None) -> str | None:
    """"First Last", or None. Never falls back to an email address: staff emails
    must not leak onto a profile (interactions, tasks, attachments, the audit
    list) — see :func:`_staff_name` for the user-facing fallback."""
    name = " ".join(p for p in (first, last) if p).strip()
    return name or None


# Shown for a staff account that has no first/last name on file, in place of the
# email address the profile used to fall back to.
STAFF_NAME_FALLBACK = "Staff member"


def _staff_name(user: User) -> str:
    return _full_name(user.first_name, user.last_name) or STAFF_NAME_FALLBACK


# The program runs on Mountain time; an interaction logged at 8pm MT is that
# day, not the next UTC day, on the Engagement history hover.
_ENGAGEMENT_TZ = ZoneInfo("America/Denver")


def _event_chip_label(name: str, event_date: datetime.date | None) -> str:
    """Event chip text: "NetTrek NYC" + 2026 -> "NetTrek NYC 2026".

    The year is not appended when the name already carries it (imports often
    name events "... 2026"), nor when the event has no date."""
    name = name.strip()
    if event_date is None:
        return name
    year = str(event_date.year)
    if re.search(rf"\b{year}\b", name):
        return name
    return f"{name} {year}"


def is_conference_event(event_type: str | None, event_name: str | None) -> bool:
    """Is this event a conference? (api#741) Its type or name says so; the
    conference imports create their events with type "Conference"."""
    return any("conference" in (v or "").casefold() for v in (event_type, event_name))


def conference_list(
    event_rows: Iterable[
        tuple[int, str | None, str | None, datetime.date | None]
    ],
) -> list[ConferenceAttendedRead]:
    """The profile's "Conferences" list from ``(event_id, event_name,
    event_type, event_date)`` attendance rows: conferences only, one line per
    attendance (never de-duplicated), newest first with undated last."""
    items = [
        ConferenceAttendedRead(event_id=eid, event_name=name, event_date=day)
        for eid, name, etype, day in event_rows
        if name and is_conference_event(etype, name)
    ]
    items.sort(key=lambda c: c.event_date or datetime.date.min, reverse=True)
    return items


def build_engagement_history(
    interaction_rows: Iterable[tuple[str | None, datetime.datetime | None]],
    event_rows: Iterable[tuple[str | None, datetime.date | None]],
) -> list[EngagementHistoryItem]:
    """Derive the profile's "Engagement history" chips (api#715).

    ``interaction_rows`` are ``(interaction_type, interaction_date_time)`` for
    EVERY interaction on the alum; ``event_rows`` are ``(event_name,
    event_date)`` for every attendance. Interaction types collapse to one chip
    each, case-insensitively (the newest spelling wins the label); events
    collapse by their chip text. Each chip's ``dates`` are distinct and newest
    first. Interaction chips come first, then events, each group ordered by
    its newest date (undated last). Pure -- nothing is stored, so removing the
    source row removes the chip."""

    def _collapse(
        kind: str, rows: Iterable[tuple[str, datetime.date | None]]
    ) -> list[EngagementHistoryItem]:
        groups: dict[str, tuple[str, set[datetime.date]]] = {}
        order: list[str] = []
        for label, day in rows:
            key = label.casefold()
            if key not in groups:
                groups[key] = (label, set())
                order.append(key)
            if day is not None:
                groups[key][1].add(day)
        items = [
            EngagementHistoryItem(
                kind=kind,  # type: ignore[arg-type]
                label=groups[k][0],
                dates=sorted(groups[k][1], reverse=True),
            )
            for k in order
        ]
        # Stable sort: newest-dated chip first, undated chips keep input order
        # at the end.
        items.sort(
            key=lambda it: it.dates[0] if it.dates else datetime.date.min,
            reverse=True,
        )
        return items

    def _local_day(value: datetime.datetime | None) -> datetime.date | None:
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=datetime.UTC)
        return value.astimezone(_ENGAGEMENT_TZ).date()

    # Newest first so the newest spelling of a type becomes the label.
    interactions = sorted(
        (
            (t.strip(), _local_day(when))
            for t, when in interaction_rows
            if t and t.strip()
        ),
        key=lambda r: r[1] or datetime.date.min,
        reverse=True,
    )
    events = sorted(
        (
            (_event_chip_label(name, day), day)
            for name, day in event_rows
            if name and name.strip()
        ),
        key=lambda r: r[1] or datetime.date.min,
        reverse=True,
    )
    return _collapse("interaction", interactions) + _collapse("event", events)


async def _interaction_type_rows(
    session: AsyncSession, alumni_id: int
) -> list[tuple[str | None, datetime.datetime | None]]:
    """``(interaction_type, interaction_date_time)`` for every interaction on
    the alum, uncapped -- the Engagement history input (api#715)."""
    rows = (
        await session.execute(
            select(
                Interaction.interaction_type, Interaction.interaction_date_time
            ).where(Interaction.alumni_id == alumni_id)
        )
    ).all()
    return [(t, when) for t, when in rows]


async def engagement_history(
    session: AsyncSession, alumni_id: int
) -> list[EngagementHistoryItem]:
    """The Engagement history chips for one alum, read fresh from the
    interactions and event-attendance rows (two narrow queries).

    ``get_profile`` builds the same list from rows it already loaded; this
    stand-alone form exists so the derive-at-read contract can be exercised
    against real rows."""
    events = (
        await session.execute(
            select(Event.event_name, Event.event_date)
            .join(EventAttendance, EventAttendance.event_id == Event.event_id)
            .where(EventAttendance.alumni_id == alumni_id)
        )
    ).all()
    return build_engagement_history(
        await _interaction_type_rows(session, alumni_id),
        [(name, day) for name, day in events],
    )


# --- custom engagements (api#744) ---------------------------------------------


def _custom_engagement_order():
    """Newest first: year, then month, then most recently added."""
    return (
        CustomEngagement.year.desc(),
        CustomEngagement.month.desc(),
        CustomEngagement.custom_engagement_id.desc(),
    )


async def _custom_engagement_rows(
    session: AsyncSession, alumni_id: int
) -> list[CustomEngagement]:
    """Every custom engagement on the alum, newest first.

    Inside a SAVEPOINT so that, in the minutes between a code deploy and its
    migration (see database/migrations/README.md), a missing table costs the
    profile only these chips instead of the whole read."""
    stmt = (
        select(CustomEngagement)
        .where(CustomEngagement.alumni_id == alumni_id)
        .order_by(*_custom_engagement_order())
    )
    begin_nested = getattr(session, "begin_nested", None)
    if begin_nested is None:  # test doubles without savepoints
        return list((await session.scalars(stmt)).all())
    try:
        async with begin_nested():
            return list((await session.scalars(stmt)).all())
    except DBAPIError:
        log.warning("custom_engagements unreadable; profile shows none")
        return []


def _custom_engagement_read(
    row: CustomEngagement, *, actor_user_id: int | None, can_delete_others: bool
) -> CustomEngagementRead:
    own = actor_user_id is not None and row.created_by_user_id == actor_user_id
    return CustomEngagementRead.model_validate(row).model_copy(
        update={"can_delete": bool(can_delete_others or own)}
    )


def _custom_engagement_snapshot(row: CustomEngagement) -> str:
    """Audit value for an add/delete: what the chip said and when."""
    return f"label={row.label!r}; month={row.month}; year={row.year}"


async def list_custom_engagements(
    session: AsyncSession,
    alumni_id: int,
    *,
    actor_user_id: int | None,
    can_delete_others: bool,
) -> list[CustomEngagementRead]:
    """The alum's custom engagements, newest first. Archived alumni 404, like
    the profile read."""
    alumnus = await _require_alumni(session, alumni_id)
    if alumnus.archived:
        raise NotFoundError(f"Alumni {alumni_id} not found.")
    rows = (
        await session.scalars(
            select(CustomEngagement)
            .where(CustomEngagement.alumni_id == alumni_id)
            .order_by(*_custom_engagement_order())
        )
    ).all()
    return [
        _custom_engagement_read(
            r, actor_user_id=actor_user_id, can_delete_others=can_delete_others
        )
        for r in rows
    ]


async def add_custom_engagement(
    session: AsyncSession,
    alumni_id: int,
    payload: CustomEngagementCreate,
    actor_user_id: int | None,
) -> CustomEngagementRead:
    """Add a custom engagement (label + month/year) to the alum. Audited like
    ``add_interaction``, with the row's content in the audit value."""
    alumnus = await _require_alumni(session, alumni_id)
    if alumnus.archived:
        raise NotFoundError(f"Alumni {alumni_id} not found.")
    row = CustomEngagement(
        alumni_id=alumni_id,
        label=payload.label,
        month=payload.month,
        year=payload.year,
        created_by_user_id=actor_user_id,
    )
    session.add(row)
    await session.flush()
    _audit_alumni(
        session,
        actor_user_id,
        "add_custom_engagement",
        alumni_id,
        field_name=_row_field("custom_engagement", row.custom_engagement_id),
        new_value=_custom_engagement_snapshot(row),
    )
    await session.commit()
    await session.refresh(row)
    # The author may always remove what they just added.
    return _custom_engagement_read(
        row, actor_user_id=actor_user_id, can_delete_others=False
    ).model_copy(update={"can_delete": True})


async def delete_custom_engagement(
    session: AsyncSession,
    alumni_id: int,
    custom_engagement_id: int,
    actor_user_id: int | None,
    can_delete_others: bool = False,
) -> None:
    """Delete a custom engagement. 404 if missing or on another alum; 403 when
    it was added by someone else and the actor lacks ``alumni.edit`` (the
    interaction rule). The content is snapshotted into the audit row first."""
    row = await session.get(CustomEngagement, custom_engagement_id)
    if row is None or row.alumni_id != alumni_id:
        raise NotFoundError(f"Engagement {custom_engagement_id} not found.")
    if not can_delete_others and (
        actor_user_id is None or row.created_by_user_id != actor_user_id
    ):
        raise AuthorizationError("You can only delete engagements you added.")
    snapshot = _custom_engagement_snapshot(row)
    await session.delete(row)
    _audit_alumni(
        session,
        actor_user_id,
        "delete_custom_engagement",
        alumni_id,
        field_name=_row_field("custom_engagement", custom_engagement_id),
        old_value=snapshot,
    )
    await session.commit()


async def _pay_it_forward_summary(
    session: AsyncSession, alumni_id: int, *, show_amounts: bool
) -> PayItForwardSummary:
    """Roll up an alumnus's Pay It Forward giving from the donations ledger (#403).

    Returns last-gift amount/date, lifetime total, and gift count. DOLLAR amounts
    are gated to amount-viewers (full_access+): when ``show_amounts`` is False the
    amount fields are ``None`` while the count and last-gift DATE remain — mirrors
    exactly how the donations endpoints null amounts for non-privileged callers.
    ``last_donation_date`` is month-level (day always 1; month defaults to January
    when only a year is recorded), matching the ledger's year + optional-month
    precision. A non-donor comes back as ``donation_count == 0`` with null fields."""
    rows = (
        await session.scalars(
            select(Donation)
            .where(Donation.alumni_id == alumni_id)
            .order_by(
                Donation.donation_year.desc(),
                Donation.donation_month.desc().nullslast(),
                Donation.donation_id.desc(),
            )
        )
    ).all()
    if not rows:
        return PayItForwardSummary(donation_count=0)

    latest = rows[0]
    last_date = datetime.date(latest.donation_year, latest.donation_month or 1, 1)
    lifetime = sum((d.amount for d in rows), Decimal(0))
    return PayItForwardSummary(
        last_donation_amount=float(latest.amount) if show_amounts else None,
        last_donation_date=last_date,
        total_lifetime_amount=float(lifetime) if show_amounts else None,
        donation_count=len(rows),
    )


async def _require_alumni(session: AsyncSession, alumni_id: int) -> Alumni:
    alumnus = await session.get(Alumni, alumni_id)
    if alumnus is None:
        raise NotFoundError(f"Alumni {alumni_id} not found.")
    return alumnus


async def _actor_name(session: AsyncSession, user_id: int | None) -> str | None:
    if user_id is None:
        return None
    user = await session.get(User, user_id)
    return _staff_name(user) if user else None


def _require_interaction_ownership(
    interaction: Interaction, actor_user_id: int | None, can_edit_others: bool
) -> None:
    """Gate edit/delete of an interaction by ownership for non-edit-tier actors.

    Edit-tier roles (``can_edit_others=True``) may mutate any interaction. A
    view_only "Professor" (``can_edit_others=False``) may mutate only the
    interactions they logged themselves; anything else raises
    ``AuthorizationError`` (403). A row with no ``user_id`` (e.g. a legacy /
    system row) has no owner, so a non-edit-tier actor can never claim it."""
    if can_edit_others:
        return
    if actor_user_id is None or interaction.user_id != actor_user_id:
        raise AuthorizationError(
            "You can only edit or delete interactions you logged."
        )


# Synthetic `survey_id`s for derived history rows (#40). The rows aren't stored,
# but `SurveyRead.survey_id` is the list key, so each needs a stable, unique
# value. Real `surveys.survey_id`s are IDENTITY-generated and therefore >= 1, so
# 0 and negatives can never collide with a legacy row.
_OPEN_CYCLE_SURVEY_ID = 0
# Days from a campaign's start_date to the end of its 2-week reminder window,
# after which `survey_schedule.send_due` marks the campaign complete. Mirrors
# STAGE_REMINDER_2 * _STAGE_WINDOW_DAYS + _STAGE_WINDOW_DAYS in
# app/services/survey_schedule.py — the alum's effective deadline to reply.
_CAMPAIGN_WINDOW_DAYS = 21

_RESPONSE_STATUS_LABELS = {
    "applied": "Completed",
    "pending": "Completed - awaiting review",
    "rejected": "Completed - not applied",
    # #755 — "yes, everything is correct". A real reply with nothing to review,
    # so it must not read as "awaiting review" (nobody is waiting on anything)
    # nor as a bare "Completed", which would suggest staff applied changes.
    "confirmed": "Completed - confirmed, no changes",
}

def _as_utc(value: datetime.datetime) -> datetime.datetime:
    """Aware-UTC view of a timestamp, so a naive one from the DB driver cannot
    make a comparison raise instead of answering."""
    return value.replace(tzinfo=datetime.UTC) if value.tzinfo is None else value


_SEND_STAGE_LABELS = {
    0: "Survey sent",
    1: "1-week reminder sent",
    2: "2-week reminder sent",
}

# One-off sends from the profile (api#669) say so, so staff can tell them from
# the class campaign's emails.
_ONE_OFF_STAGE_LABELS = {
    0: "Survey sent (one-off)",
    1: "1-week reminder sent (one-off)",
    2: "2-week reminder sent (one-off)",
}


async def _derive_survey_history(
    session: AsyncSession,
    alumni_id: int,
    graduation_year: int | None,
) -> list[SurveyRead]:
    """The alum's real survey history, derived from what actually happened.

    The `surveys` table this tab was built against has NO writer anywhere in the
    codebase — nothing has ever inserted a row — so the Surveys tab rendered
    empty for every alumnus. The truth now lives in the scheduler's tables, so
    read it from there rather than adding a second write path that could drift:

      * ``survey_responses`` — one row per cycle they actually answered.
      * ``survey_send_log``  — what we emailed them, and when (stage 0/1/2).
      * ``survey_schedule``  — their cohort's campaign, for the due date.

    Returns rows in the SAME ``SurveyRead`` shape the legacy table produced, so
    the profile tab renders them with no change.

    An engineer reset (#395) deletes none of this — it only stops those rows
    counting toward eligibility — so everything still renders. Responses that
    predate the alum's latest reset are labelled as belonging to a previous
    survey cycle, because "you answered this in a cycle we have since re-opened"
    is a real difference to whoever is reading the tab, and an unlabelled second
    answer to "the same" survey looks like a duplicate.
    """
    responses = list(
        (
            await session.scalars(
                select(SurveyResponse)
                .where(SurveyResponse.alumni_id == alumni_id)
                .order_by(SurveyResponse.submitted_at.desc())
            )
        ).all()
    )
    sends = list(
        (
            await session.scalars(
                select(SurveySendLog)
                .where(SurveySendLog.alumni_id == alumni_id)
                .order_by(SurveySendLog.sent_at)
            )
        ).all()
    )
    # One-off sends from the profile (api#669) live in their own log so they
    # never read as the class campaign's stage rows; they are still sends, so
    # they count toward the open "sent, no reply yet" row below.
    one_off_sends = await survey_one_off.sends_for_alum(session, alumni_id)
    if not responses and not sends and not one_off_sends:
        return []

    # The alum's latest engineer reset, if any (#395). Everything submitted at or
    # before it belongs to a superseded cycle.
    last_reset_at = await session.scalar(
        select(func.max(SurveyResetLog.reset_at)).where(
            SurveyResetLog.alumni_id == alumni_id
        )
    )

    # The cohort campaign's deadline, when there is one to tie rows to.
    campaign_start: datetime.date | None = None
    if graduation_year is not None:
        campaign_start = await session.scalar(
            select(SurveySchedule.start_date).where(
                SurveySchedule.graduation_year == graduation_year
            )
        )
    campaign_due = (
        campaign_start + datetime.timedelta(days=_CAMPAIGN_WINDOW_DAYS) if campaign_start else None
    )

    rows: list[SurveyRead] = []
    for r in responses:
        submitted = r.submitted_at
        # Only claim the campaign's due date for a response that actually
        # answered it — an older response predating the campaign gets none
        # rather than borrowing a deadline it was never measured against.
        answered_campaign = campaign_start is not None and submitted.date() >= campaign_start
        # The comment (#890) is not a field — counted apart, below.
        field_count = payload_field_count(r.payload)
        if r.status == survey_email.STATUS_CONFIRMED:
            # #755 — a confirmation carries an empty payload BY DEFINITION, so
            # the field count is a true statement that reads as a failed
            # submission ("0 fields submitted"). Say what actually happened.
            notes = "Confirmed their details were correct - no changes"
        else:
            notes = f"{field_count} field{'' if field_count == 1 else 's'} submitted"
        if r.staged_photo_path:
            notes += " + photo"
        if (r.payload or {}).get(COMMENTS_KEY):
            notes += " + comment"
        if last_reset_at is not None and _as_utc(last_reset_at) >= _as_utc(submitted):
            # Kept and shown — it IS something they submitted — but named as the
            # earlier cycle so it does not read as a stale duplicate of the
            # answer to the campaign now running.
            notes += " (previous survey cycle)"
        rows.append(
            SurveyRead(
                survey_id=-r.survey_response_id,
                survey_year=submitted.year,
                survey_due_date=campaign_due if answered_campaign else None,
                completed=True,
                completed_at=submitted,
                # `completed` stays True for every response, including rejected:
                # the alum DID answer, and the badge shouldn't imply otherwise.
                # Whether staff applied it is carried in the label instead.
                survey_status=_RESPONSE_STATUS_LABELS.get(r.status, "Completed"),
                survey_notes=notes,
            )
        )

    # An open cycle: we emailed them and nothing has come back since. One row at
    # most.
    #
    # Every email we sent them, class and one-off (api#669), as
    # (sent_at, stage, label), oldest first. Compared as aware UTC so a naive
    # driver value cannot reorder them. "Answered" is measured from the LATEST
    # initial ask (stage 0, of either kind): a one-off re-sent after an earlier
    # reply is a new, still-open ask.
    sent_events = sorted(
        [
            (
                _as_utc(s.sent_at),
                s.stage,
                False,
                _SEND_STAGE_LABELS.get(s.stage, "Survey sent"),
            )
            for s in sends
        ]
        + [
            (_as_utc(at), stage, True, _ONE_OFF_STAGE_LABELS.get(stage, "Survey sent"))
            for at, stage in one_off_sends
        ],
        key=lambda e: e[0],
    )
    if sent_events:
        initials = [(at, one_off) for at, stage, one_off, _l in sent_events if stage == 0]
        asked_at, asked_one_off = initials[-1] if initials else (sent_events[0][0], False)
        last_at, _last_stage, _last_one_off, last_label = sent_events[-1]
        answered = any(_as_utc(r.submitted_at) >= asked_at for r in responses)
        # A one-off has its own day 0, so its deadline is measured from it rather
        # than from the class campaign's start.
        open_year = (
            asked_at.year if asked_one_off else (campaign_start or asked_at.date()).year
        )
        open_due = (
            asked_at.date() + datetime.timedelta(days=_CAMPAIGN_WINDOW_DAYS)
            if asked_one_off
            else campaign_due
        )
        if not answered:
            rows.append(
                SurveyRead(
                    survey_id=_OPEN_CYCLE_SURVEY_ID,
                    survey_year=open_year,
                    survey_due_date=open_due,
                    completed=False,
                    completed_at=None,
                    # Left None on purpose: the UI derives "Overdue" vs
                    # "Pending" from the due date, so the badge stays right as
                    # the deadline passes without anything re-deriving here.
                    survey_status=None,
                    survey_notes=(
                        f"{last_label} {last_at.date().isoformat()} - no reply yet"
                    ),
                )
            )
    return rows


async def survey_box_dates(
    session: AsyncSession, alumni_id: int
) -> tuple[datetime.datetime | None, datetime.datetime | None]:
    """``(last_submitted_at, last_sent_at)`` for the profile's survey box
    (fa-web-app #957).

    * last submitted: their newest reply staff have not rejected (pending,
      applied or confirmed) -- a rejected one changed nothing on the record;
    * last sent: the last survey email of any kind, class campaign or one-off.

    Never raises and never poisons the profile read's transaction (SAVEPOINT):
    two dates in a summary box are not worth a profile that fails to load.
    """
    try:
        async with session.begin_nested():
            submitted = await session.scalar(
                select(func.max(SurveyResponse.submitted_at)).where(
                    SurveyResponse.alumni_id == alumni_id,
                    SurveyResponse.status.in_(survey_email.RESPONDED_STATUSES),
                )
            )
            sent = await survey_one_off.last_sent_at(session, alumni_id)
    except Exception:  # noqa: BLE001 - see above
        log.warning("profile: could not read the survey box dates")
        return None, None
    return submitted, sent


async def get_profile(
    session: AsyncSession,
    alumni_id: int,
    *,
    include_tasks: bool = True,
    include_archived: bool = False,
    can_edit: bool = True,
    show_pay_it_forward_amounts: bool = True,
    actor_user_id: int | None = None,
    can_delete_any_custom_engagement: bool = False,
) -> ProfileRead:
    """Assemble the full profile aggregate for one alumnus.

    FERPA scoping:
      * Archived records 404 on direct read unless ``include_archived`` (a
        full_access edit flow). They were removed from the directory and must
        not resurface via this read.
      * ``can_edit=False`` (view_only "Professor") gets a MINIMIZED aggregate:
        sensitive PII/notes are nulled on the core record, free-text interaction
        / survey / engagement notes are stripped, and the embedded audit trail
        is omitted. Implemented in ``_minimize_profile_for_view_only``.
      * When ``actor_user_id`` is known, a single ``view_profile`` audit row is
        written for the disclosure (the profile aggregate is the sensitive read;
        the lightweight single-record GET is left unlogged to avoid noise).
    """
    alumnus = await session.get(Alumni, alumni_id)
    if alumnus is None:
        raise NotFoundError(f"Alumni {alumni_id} not found.")
    if alumnus.archived and not include_archived:
        raise NotFoundError(f"Alumni {alumni_id} not found.")

    # Resolve the linked spouse's current display name (for the profile link
    # label). Prefer the preferred first name when present.
    spouse_alumni_name: str | None = None
    if alumnus.spouse_alumni_id is not None:
        spouse = await session.get(Alumni, alumnus.spouse_alumni_id)
        if spouse is not None:
            spouse_alumni_name = _full_name(
                spouse.preferred_first_name or spouse.first_name,
                spouse.last_name,
            )

    # Resolve the display name of the user who last manually updated this profile
    # ("Profile updated by ...") for the hover label. None when unset/unknown.
    profile_updated_by_name = await _actor_name(
        session, alumnus.profile_updated_by_user_id
    )

    contact = await session.scalar(
        select(AlumniContactInfo)
        .where(AlumniContactInfo.alumni_id == alumni_id)
        .order_by(AlumniContactInfo.contact_info_id)
        .limit(1)
    )
    career = await session.scalar(
        select(CurrentEmployment)
        .where(CurrentEmployment.alumni_id == alumni_id)
        .order_by(CurrentEmployment.current_employment_id.desc())
        .limit(1)
    )
    employment = (
        await session.scalars(
            select(EmploymentHistory)
            .where(EmploymentHistory.alumni_id == alumni_id)
            .order_by(
                EmploymentHistory.is_current.desc(),
                EmploymentHistory.end_year.desc().nullsfirst(),
                EmploymentHistory.start_year.desc().nullslast(),
            )
        )
    ).all()
    education = (
        await session.scalars(
            select(EducationHistory)
            .where(EducationHistory.alumni_id == alumni_id)
            .order_by(EducationHistory.degree_year.desc().nullslast())
        )
    ).all()
    leadership = (
        await session.scalars(
            select(FinanceSocietyLeadership)
            .where(FinanceSocietyLeadership.alumni_id == alumni_id)
            .order_by(FinanceSocietyLeadership.role_year.desc().nullslast())
        )
    ).all()
    program = await session.scalar(
        select(AlumniProgramEngagement).where(
            AlumniProgramEngagement.alumni_id == alumni_id
        )
    )
    engagement_notes = (
        await session.scalars(
            select(AlumniEngagement)
            .where(AlumniEngagement.alumni_id == alumni_id)
            .order_by(AlumniEngagement.engagement_id)
        )
    ).all()
    # Both tag stores, merged (#629) — ordinary `alumni_tags` rows plus the nine
    # "ways to get involved" derived from `program` above. Rendered in the
    # profile header, which every role sees, so answering "willing to mentor"
    # now shows up somewhere instead of nowhere.
    tags = sorted(
        {
            name
            for name in (
                await session.scalars(
                    select(Tag.tag_name)
                    .join(AlumniTag, AlumniTag.tag_id == Tag.tag_id)
                    .where(AlumniTag.alumni_id == alumni_id)
                )
            ).all()
            if engagement_flag_for_tag(name) is None
        }
        | set(_engagement_tag_names(program))
    )
    status_labels = (
        await session.scalars(
            select(StatusLabel.status_label_name)
            .join(
                AlumniStatusLabel,
                AlumniStatusLabel.status_label_id == StatusLabel.status_label_id,
            )
            .where(AlumniStatusLabel.alumni_id == alumni_id)
            .order_by(StatusLabel.status_label_name)
        )
    ).all()
    # Survey history (#40) = the LEGACY `surveys` rows plus rows derived from
    # what actually happened to this alum. See `_derive_survey_history`: the
    # legacy table has no writer anywhere in the codebase, so on its own the
    # Surveys tab was empty for everyone.
    legacy_surveys = (
        await session.scalars(
            select(Survey)
            .where(Survey.alumni_id == alumni_id)
            .order_by(Survey.survey_year.desc().nullslast())
        )
    ).all()
    surveys = [SurveyRead.model_validate(s) for s in legacy_surveys]
    surveys.extend(
        await _derive_survey_history(session, alumni_id, alumnus.graduation_year)
    )
    surveys.sort(
        key=lambda s: (
            s.survey_year or 0,
            s.completed_at.date() if s.completed_at else datetime.date.min,
        ),
        reverse=True,
    )
    # Cap the returned list to the 50 most recent; expose the true total
    # separately so the UI can show an accurate count without a huge payload.
    interaction_count = await session.scalar(
        select(func.count())
        .select_from(Interaction)
        .where(Interaction.alumni_id == alumni_id)
    )
    interactions = (
        await session.scalars(
            select(Interaction)
            .where(Interaction.alumni_id == alumni_id)
            .order_by(Interaction.interaction_date_time.desc().nullslast())
            .limit(50)
        )
    ).all()
    # Engagement history (api#715) needs EVERY interaction's type + date, not
    # just the 50 above -- one narrow column query, grouped in Python.
    interaction_type_rows = await _interaction_type_rows(session, alumni_id)
    # Tasks are admin-only: skip the query entirely for view_only callers so the
    # data never leaves the API (the profile page also hides the panel for them).
    tasks = (
        (
            await session.scalars(
                select(FollowUpTask)
                .where(FollowUpTask.alumni_id == alumni_id)
                .order_by(
                    FollowUpTask.completed.asc(),
                    FollowUpTask.due_date.asc().nullslast(),
                )
            )
        ).all()
        if include_tasks
        else []
    )
    attachments = (
        await session.scalars(
            select(Attachment)
            .where(Attachment.alumni_id == alumni_id)
            .order_by(Attachment.uploaded_at.desc())
        )
    ).all()
    event_rows = (
        await session.execute(
            select(Event, EventAttendance.attendance_status)
            .join(EventAttendance, EventAttendance.event_id == Event.event_id)
            .where(EventAttendance.alumni_id == alumni_id)
            .order_by(Event.event_date.desc().nullslast())
        )
    ).all()
    audit = (
        await session.scalars(
            select(AuditLog)
            .where(AuditLog.entity_type == "alumni", AuditLog.entity_id == alumni_id)
            .order_by(AuditLog.created_at.desc())
            .limit(50)
        )
    ).all()

    # Resolve user display names for interactions/tasks/attachments in one
    # lookup (batched — no N+1). Audit rows carry their own ``actor_name`` /
    # ``actor_email`` snapshot (set by a DB trigger at insert time, so it
    # survives the actor's later deletion), so they need no join here.
    user_ids = (
        {i.user_id for i in interactions if i.user_id}
        | {t.assigned_to_user_id for t in tasks if t.assigned_to_user_id}
        | {a.uploaded_by_user_id for a in attachments if a.uploaded_by_user_id}
        # Legacy audit rows (pre-snapshot-trigger) have no actor_name/email; their
        # user_id is included so the fallback name lookup below can resolve them.
        | {a.user_id for a in audit if a.user_id}
    )
    names: dict[int, str | None] = {}
    # First names only, for the view_only redaction below. Intentionally NO email
    # fallback: a nameless account must surface as "—" to a view_only caller, not
    # leak an email address.
    first_names: dict[int, str | None] = {}
    if user_ids:
        for u in (
            await session.scalars(select(User).where(User.user_id.in_(user_ids)))
        ).all():
            names[u.user_id] = _staff_name(u)
            first_names[u.user_id] = u.first_name or None

    pay_it_forward = await _pay_it_forward_summary(
        session, alumni_id, show_amounts=show_pay_it_forward_amounts
    )

    # Next scheduled survey send for this alum's graduation year (#364): the
    # initial send if it hasn't started yet, else the next reminder (+7 / +14
    # days) still in the future. Only a runnable schedule (scheduled/active)
    # counts; None once it's completed/cancelled or past its last reminder.
    next_survey_date: datetime.date | None = None
    if alumnus.graduation_year is not None:
        start_date = await session.scalar(
            select(SurveySchedule.start_date).where(
                SurveySchedule.graduation_year == alumnus.graduation_year,
                SurveySchedule.status.in_(("scheduled", "active")),
            )
        )
        if isinstance(start_date, datetime.date):
            today = datetime.datetime.now(datetime.UTC).date()
            if start_date >= today:
                next_survey_date = start_date
            else:
                for offset in (7, 14):
                    reminder = start_date + datetime.timedelta(days=offset)
                    if reminder >= today:
                        next_survey_date = reminder
                        break

    survey_last_submitted_at, survey_last_sent_at = await survey_box_dates(
        session, alumni_id
    )

    # Last read on purpose: it is the one that may hit a not-yet-migrated
    # table, and its savepoint keeps that from touching anything loaded above.
    custom_engagements = await _custom_engagement_rows(session, alumni_id)

    profile = ProfileRead(
        alumni=AlumniRead.model_validate(alumnus).model_copy(
            update={"profile_updated_by_name": profile_updated_by_name}
        ),
        spouse_alumni_name=spouse_alumni_name,
        contact=ContactRead.model_validate(contact) if contact else None,
        current_career=CurrentCareerRead.model_validate(career) if career else None,
        employment_history=[EmploymentHistoryRead.model_validate(e) for e in employment],
        education=[EducationRead.model_validate(e) for e in education],
        leadership=[LeadershipRead.model_validate(le) for le in leadership],
        program_engagement=(
            ProgramEngagementRead.model_validate(program) if program else None
        ),
        engagement_notes=[
            EngagementNoteRead.model_validate(en) for en in engagement_notes
        ],
        tags=list(tags),
        status_labels=list(status_labels),
        surveys=surveys,
        next_survey_date=next_survey_date,
        survey_last_submitted_at=survey_last_submitted_at,
        survey_last_sent_at=survey_last_sent_at,
        interactions=[
            InteractionRead.model_validate(i).model_copy(
                # full_access/student see the logger's full name; view_only sees
                # the first name only (recomputed from source, no email fallback).
                update={
                    "logged_by": (
                        (names if can_edit else first_names).get(i.user_id)
                        if i.user_id
                        else None
                    )
                }
            )
            for i in interactions
        ],
        interaction_count=int(interaction_count or 0),
        tasks=[
            TaskRead.model_validate(t).model_copy(
                update={
                    "assigned_to": (
                        names.get(t.assigned_to_user_id)
                        if t.assigned_to_user_id
                        else None
                    )
                }
            )
            for t in tasks
        ],
        attachments=[
            AttachmentRead.model_validate(a).model_copy(
                update={
                    "uploaded_by": (
                        names.get(a.uploaded_by_user_id)
                        if a.uploaded_by_user_id
                        else None
                    )
                }
            )
            for a in attachments
        ],
        events=[
            EventAttendedRead.model_validate(ev).model_copy(
                update={"attendance_status": status}
            )
            for ev, status in event_rows
        ],
        conferences=conference_list(
            [(ev.event_id, ev.event_name, ev.event_type, ev.event_date) for ev, _s in event_rows]
        ),
        # Same caller, same data as `interactions` + `events` above (type, date,
        # event name): visible to every role that can read the profile, and
        # untouched by the view_only minimization because it holds no notes.
        engagement_history=build_engagement_history(
            interaction_type_rows,
            [(ev.event_name, ev.event_date) for ev, _status in event_rows],
        ),
        # Staff-typed engagements (api#744). Same audience as the derived chips
        # above: a short label + month/year, no notes and no author.
        custom_engagements=[
            _custom_engagement_read(
                row,
                actor_user_id=actor_user_id,
                can_delete_others=can_delete_any_custom_engagement,
            )
            for row in custom_engagements
        ],
        audit=[
            AuditEntryRead.model_validate(a).model_copy(
                # Prefer the snapshotted actor NAME (survives the actor's
                # deletion); fall back to a live name lookup for legacy rows
                # written before the snapshot trigger existed. Never the
                # snapshotted email: a nameless actor reads "Staff member".
                update={
                    "performed_by": (
                        a.actor_name
                        or (names.get(a.user_id) if a.user_id else None)
                        or (
                            STAFF_NAME_FALLBACK
                            if a.user_id or a.actor_email
                            else None
                        )
                    )
                }
            )
            for a in audit
        ],
        pay_it_forward=pay_it_forward,
    )

    if not can_edit:
        profile = _minimize_profile_for_view_only(profile)

    # Disclosure logging: a single audit row records that the actor viewed this
    # alumnus's full profile. The payload itself is never stored — only the
    # action + actor + entity. No-op when the actor is unknown.
    if actor_user_id is not None:
        # Best-effort: disclosure logging must never break the read itself.
        try:
            _audit_alumni(session, actor_user_id, "view_profile", alumni_id)
            await session.commit()
        except Exception:  # noqa: BLE001 - audit is best-effort
            with contextlib.suppress(Exception):
                await session.rollback()

    return profile


async def export_profile(
    session: AsyncSession,
    alumni_id: int,
    *,
    actor_user_id: int | None,
    can_edit: bool = True,
    show_pay_it_forward_amounts: bool = True,
) -> dict:
    """Server-side, audited export of one alumnus's profile (full_access).

    Returns the full profile aggregate as a MINIMIZED JSON-able dict:
      * the embedded ``audit`` trail is excluded entirely, and
      * internal user PKs are never present (``InteractionRead`` /
        ``TaskRead`` no longer carry ``user_id`` / ``assigned_to_user_id``).
    Writes an ``export_profile`` audit row BEFORE returning so every export is
    attributable. Archived records 404.

    This is the contract the frontend calls instead of doing a client-side
    export: ``GET /alumni/{id}/export`` -> JSON body of the minimized profile.
    """
    # Build the aggregate with the SAME scoping the profile read applies to this
    # caller: an editor gets it whole (we do our own minimization below); a
    # non-editor holding the assignable ``alumni.export`` gets the view_only
    # minimized aggregate and no tasks, exactly as ``GET /{id}/profile`` gives
    # them — an export must not reveal more than the read. No view audit here —
    # the export audit row is the disclosure record.
    profile = await get_profile(
        session,
        alumni_id,
        include_tasks=can_edit,
        can_edit=can_edit,
        show_pay_it_forward_amounts=show_pay_it_forward_amounts,
    )
    # Drop the audit trail; internal user PKs are already absent from the read
    # schemas. exclude is belt-and-suspenders for the PK fields.
    data = profile.model_dump(
        mode="json",
        exclude={
            "audit": True,
            "interactions": {"__all__": {"user_id"}},
            "tasks": {"__all__": {"assigned_to_user_id"}},
        },
    )

    if actor_user_id is not None:
        try:
            _audit_alumni(session, actor_user_id, "export_profile", alumni_id)
            await session.commit()
        except Exception:  # noqa: BLE001 - audit is best-effort
            with contextlib.suppress(Exception):
                await session.rollback()
    return data


def _minimize_profile_for_view_only(profile: ProfileRead) -> ProfileRead:
    """Strip the FERPA-sensitive parts of a profile for a ``view_only`` caller.

    Nulls the sensitive core PII (via ``minimize_alumni_read``), redacts the
    whole RESIDENCE (street lines + ZIP + city/state/country), strips all
    free-text notes (interaction / survey / engagement / program-engagement
    notes), and omits the embedded audit trail entirely. Returns a new
    ``ProfileRead``; the input is left untouched.

    Residence scope (#440): city/state/country used to be kept here as
    "directory-style location". That call was made when ``contact.*`` held the
    EMPLOYER's address (pre-#287). It no longer does — the survey asks alumni
    for "Residence city / state / country" and writes those answers straight
    into these three columns, and the intake sheet has Residence city/state
    columns feeding them too. Keeping them visible would hand view_only the
    alum's HOME city and state, which nobody decided to grant. So they are
    redacted with the rest of the residence.

    ``region`` is deliberately KEPT. Despite living on the contact row it is not
    a residence value: per #283 it is derived from ``career.current_state``, the
    state the alum WORKS in (see app/services/state_regions.py), and the survey
    never writes it. It is a catchment label, so it stays.

    The WORK location is untouched — ``current_career.current_city/state/
    country/zip`` and the employment history rows stay fully visible, because
    that is what the outreach use-case runs on (#166).

    Contact reachability (#166 — INTENTIONAL PRODUCT DECISION): personal/work
    email and phone are DELIBERATELY exposed to view_only so a "Professor" can
    reach out to alumni for the outreach use-case. This reverses the earlier
    full-redaction audit (which hid email/phone too); only the physical home
    address (street + ZIP) stays protected here.

    Note: ``logged_by`` is already reduced to the logger's FIRST NAME upstream in
    ``get_profile`` (full name only for editors), so it is intentionally left
    untouched here — a view_only caller sees who made contact by first name.
    """
    # Redact the whole residence for view_only: street lines, ZIP, and (since
    # #440) city/state/country, which the survey now fills with a genuine HOME
    # address. ``region`` is kept — it is derived from the WORK state (#283),
    # not from any of these. Email and phone are INTENTIONALLY left visible
    # (#166) so view_only can contact alumni for outreach — do NOT re-add
    # personal_email/work_email/phone here. The employer's location on
    # ``current_career`` is likewise untouched; outreach depends on it.
    #
    # The field list is VIEW_ONLY_HIDDEN_CONTACT_FIELDS (shared with the exports).
    # It also nulls best_contact: a raw phone-or-email value straight off the
    # intake sheet — which may be a HOME number the address redaction is meant
    # to withhold. The frontend never renders it at all (it only round-trips
    # through the edit form and CSV export), so nulling it here costs view_only
    # nothing and keeps the unreviewed free text out of the payload.
    contact = (
        profile.contact.model_copy(
            update={field: None for field in VIEW_ONLY_HIDDEN_CONTACT_FIELDS}
        )
        if profile.contact is not None
        else None
    )
    # Drop interaction notes only; logged_by is already first-name for view_only.
    interactions = [
        i.model_copy(update={"interaction_notes": None})
        for i in profile.interactions
    ]
    surveys = [s.model_copy(update={"survey_notes": None}) for s in profile.surveys]
    engagement_notes = [
        en.model_copy(update={"engagement_notes": None})
        for en in profile.engagement_notes
    ]
    program_engagement = (
        profile.program_engagement.model_copy(update={"engagement_notes": None})
        if profile.program_engagement is not None
        else None
    )
    return profile.model_copy(
        update={
            "alumni": minimize_alumni_read(profile.alumni, can_edit=False),
            # Resolved name of the linked spouse's own record — spouse PII, so
            # redact it for view_only (the raw spouse_first/last are already
            # nulled via VIEW_ONLY_HIDDEN_FIELDS + spouse_alumni_id).
            "spouse_alumni_name": None,
            "contact": contact,
            "interactions": interactions,
            "surveys": surveys,
            "engagement_notes": engagement_notes,
            "program_engagement": program_engagement,
            # Drop the audit trail entirely for view_only (old/new values can
            # echo sensitive prior data).
            "audit": [],
        }
    )


def _audit_alumni(
    session: AsyncSession,
    actor_user_id: int | None,
    action: str,
    alumni_id: int,
    *,
    field_name: str | None = None,
    old_value: str | None = None,
    new_value: str | None = None,
    change_set_id: str | None = None,
) -> None:
    """Record a profile-activity audit event against the alumni entity, so it
    surfaces in the profile Audit tab. No-op when the actor is unknown.

    The optional field/old/new args capture WHAT changed (used by interaction
    edit/delete so the FERPA trail can reconstruct altered/removed relationship
    notes, not just that a change happened).

    ``change_set_id`` groups the rows written by one save into one version;
    ``source`` is read from the request-scoped provenance contextvar so no
    callsite has to thread it through (#45)."""
    if actor_user_id is not None:
        session.add(
            AuditLog(
                user_id=actor_user_id,
                action_type=action,
                entity_type="alumni",
                entity_id=alumni_id,
                field_name=field_name,
                old_value=old_value,
                new_value=new_value,
                change_set_id=change_set_id,
                source=audit_source(),
            )
        )


def _audit_str(value: object) -> str | None:
    """Stringify a value for an audit old/new column (None stays None)."""
    return None if value is None else str(value)


# The per-row employment / education tables are LISTS: an alumnus can hold
# several prior roles and several degrees, so "employment_title changed" is
# ambiguous without saying WHICH row. The audit schema has no row-id column, so
# the row id rides in ``field_name``: ``employment[12].employment_title``,
# ``education[7].degree``. An add/delete names the row alone (``employment[12]``)
# and carries a snapshot of the whole row in new_value/old_value — mirroring how
# delete_interaction already preserves a removed note's content, since a hard
# delete otherwise loses it irrecoverably.
def _row_field(kind: str, row_id: object, field: str | None = None) -> str:
    return f"{kind}[{row_id}]" + (f".{field}" if field else "")


def _row_snapshot(row: object, fields: tuple[str, ...]) -> str:
    """Human-readable one-line snapshot of *row*, for an add/delete audit value.

    Same shape as ``delete_interaction``'s snapshot: ``name=value`` pairs with
    ``repr`` values, so an empty string is distinguishable from NULL.
    """
    return "; ".join(f"{field}={getattr(row, field, None)!r}" for field in fields)


# Snapshot field lists — the meaningful columns of each per-row table (the
# surrogate id and alumni_id are already on the audit row).
_EMPLOYMENT_FIELDS = (
    "employer_name",
    "employment_title",
    "employment_industry",
    "city",
    "state",
    "start_year",
    "end_year",
    "is_current",
)
_EDUCATION_FIELDS = (
    "university",
    "college",
    "department",
    "degree",
    "major",
    "degree_status",
    "degree_year",
)


async def add_interaction(
    session: AsyncSession,
    alumni_id: int,
    payload: InteractionCreate,
    actor_user_id: int | None,
) -> InteractionRead:
    await _require_alumni(session, alumni_id)
    interaction = Interaction(
        alumni_id=alumni_id,
        user_id=actor_user_id,
        interaction_type=payload.interaction_type,
        interaction_date_time=payload.interaction_date_time or _now(),
        interaction_notes=payload.interaction_notes,
    )
    session.add(interaction)
    _audit_alumni(session, actor_user_id, "add_interaction", alumni_id)
    await session.commit()
    await session.refresh(interaction)
    return InteractionRead.model_validate(interaction).model_copy(
        update={"logged_by": await _actor_name(session, interaction.user_id)}
    )


async def update_interaction(
    session: AsyncSession,
    alumni_id: int,
    interaction_id: int,
    payload: InteractionUpdate,
    actor_user_id: int | None,
    can_edit_others: bool = True,
) -> InteractionRead:
    """Edit an interaction on an alumni's timeline.

    404 if the row is missing or belongs to a different alumnus.

    ``can_edit_others`` is the actor's edit-tier flag (engineer / super_admin /
    full_access / student). When False (a view_only "Professor"), the actor may
    edit only an interaction they logged themselves; editing another user's row
    raises ``AuthorizationError`` (403). The ownership check runs AFTER the
    existence/parent check so it never reveals whether some other alumnus's
    interaction exists."""
    row = await session.get(Interaction, interaction_id)
    if row is None or row.alumni_id != alumni_id:
        raise NotFoundError(f"Interaction {interaction_id} not found.")
    _require_interaction_ownership(row, actor_user_id, can_edit_others)
    data = payload.model_dump(exclude_unset=True)
    # Audit each field that actually changes with its old + new value, so a later
    # FERPA review can see exactly what a note edit altered — not just that an
    # edit occurred. A true no-op writes no audit row.
    change_set_id = new_change_set_id()
    for field, value in data.items():
        old = getattr(row, field)
        if old == value:
            continue
        setattr(row, field, value)
        _audit_alumni(
            session,
            actor_user_id,
            "update_interaction",
            alumni_id,
            # Left as the bare field name on purpose: rows already in the
            # database use it, and re-keying them mid-stream would split one
            # field's history across two naming schemes.
            field_name=field,
            old_value=_audit_str(old),
            new_value=_audit_str(value),
            change_set_id=change_set_id,
        )
    await session.commit()
    await session.refresh(row)
    return InteractionRead.model_validate(row).model_copy(
        update={"logged_by": await _actor_name(session, row.user_id)}
    )


async def delete_interaction(
    session: AsyncSession,
    alumni_id: int,
    interaction_id: int,
    actor_user_id: int | None,
    can_edit_others: bool = True,
) -> None:
    """Delete an interaction from an alumni's timeline.

    404 if the row is missing or belongs to a different alumnus.

    ``can_edit_others`` is the actor's edit-tier flag (engineer / super_admin /
    full_access / student). When False (a view_only "Professor"), the actor may
    delete only an interaction they logged themselves; deleting another user's
    row raises ``AuthorizationError`` (403). The ownership check runs AFTER the
    existence/parent check so it never reveals whether some other alumnus's
    interaction exists."""
    row = await session.get(Interaction, interaction_id)
    if row is None or row.alumni_id != alumni_id:
        raise NotFoundError(f"Interaction {interaction_id} not found.")
    _require_interaction_ownership(row, actor_user_id, can_edit_others)
    # Snapshot the content BEFORE deleting so the FERPA trail retains what was
    # removed (a hard delete otherwise loses the note text irrecoverably).
    snapshot = (
        f"type={row.interaction_type!r}; "
        f"when={row.interaction_date_time}; "
        f"notes={row.interaction_notes!r}"
    )
    await session.delete(row)
    _audit_alumni(
        session,
        actor_user_id,
        "delete_interaction",
        alumni_id,
        field_name="interaction",
        old_value=snapshot,
    )
    await session.commit()


async def add_task(
    session: AsyncSession,
    alumni_id: int,
    payload: TaskCreate,
    actor_user_id: int | None,
) -> TaskRead:
    await _require_alumni(session, alumni_id)
    task = FollowUpTask(
        alumni_id=alumni_id,
        assigned_to_user_id=actor_user_id,
        task_title=payload.task_title,
        due_date=payload.due_date,
        task_notes=payload.task_notes,
    )
    session.add(task)
    _audit_alumni(session, actor_user_id, "add_task", alumni_id)
    await session.commit()
    await session.refresh(task)
    return TaskRead.model_validate(task).model_copy(
        update={"assigned_to": await _actor_name(session, task.assigned_to_user_id)}
    )


async def set_task_completed(
    session: AsyncSession,
    alumni_id: int,
    task_id: int,
    completed: bool,
    actor_user_id: int | None,
) -> TaskRead:
    task = await session.get(FollowUpTask, task_id)
    if task is None or task.alumni_id != alumni_id:
        raise NotFoundError(f"Task {task_id} not found.")
    if task.completed != completed:
        task.completed = completed
        task.completed_at = _now() if completed else None
        _audit_alumni(
            session,
            actor_user_id,
            "complete_task" if completed else "reopen_task",
            alumni_id,
        )
        await session.commit()
        await session.refresh(task)
    return TaskRead.model_validate(task).model_copy(
        update={"assigned_to": await _actor_name(session, task.assigned_to_user_id)}
    )


async def add_employment(
    session: AsyncSession,
    alumni_id: int,
    payload: EmploymentHistoryCreate,
    actor_user_id: int | None,
) -> EmploymentHistoryRead:
    """Insert a prior role into an alumnus's employment history (full_access)."""
    await _require_alumni(session, alumni_id)
    # api#671/#672/#673: spelling fixes + the company-forces-industry rule.
    values = data_rules.apply_job_rules(
        {
            "employer_name": payload.employer_name,
            "employment_title": payload.employment_title,
            "employment_industry": payload.employment_industry,
            "city": payload.city,
            "state": payload.state,
        },
        data_rules.HISTORY_JOB,
    )
    row = EmploymentHistory(
        alumni_id=alumni_id,
        start_year=payload.start_year,
        end_year=payload.end_year,
        is_current=payload.is_current,
        **values,
    )
    session.add(row)
    # Flush to obtain the surrogate id BEFORE auditing, so the trail names the row
    # it created. Nothing about what gets written changes — the commit below
    # already flushed this INSERT; it just happens a moment earlier.
    await session.flush()
    _audit_alumni(
        session,
        actor_user_id,
        "add_employment",
        alumni_id,
        field_name=_row_field("employment", row.employment_history_id),
        new_value=_row_snapshot(row, _EMPLOYMENT_FIELDS),
    )
    await session.commit()
    await session.refresh(row)
    return EmploymentHistoryRead.model_validate(row)


async def update_employment(
    session: AsyncSession,
    alumni_id: int,
    employment_history_id: int,
    payload: EmploymentHistoryUpdate,
    actor_user_id: int | None,
) -> EmploymentHistoryRead:
    """Edit a prior role on an alumnus's employment history (full_access).

    404 if the row is missing or belongs to a different alumnus."""
    row = await session.get(EmploymentHistory, employment_history_id)
    if row is None or row.alumni_id != alumni_id:
        raise NotFoundError(
            f"Employment history {employment_history_id} not found."
        )
    # api#671/#672/#673: judged against the effective employer (sent, else
    # stored), so editing only the industry of an Unknown-company row still
    # lands on Unknown.
    data = data_rules.apply_job_rules(
        payload.model_dump(exclude_unset=True),
        data_rules.HISTORY_JOB,
        stored_employer=row.employer_name,
    )
    # Audit each field that actually changes with its old + new value (#45),
    # mirroring update_interaction — until now this path recorded only that an
    # edit happened, so a corrected employer or title was unrecoverable. One
    # change set groups the whole save; a true no-op writes no audit row.
    change_set_id = new_change_set_id()
    for field, value in data.items():
        old = getattr(row, field)
        if old == value:
            continue
        setattr(row, field, value)
        _audit_alumni(
            session,
            actor_user_id,
            "update_employment",
            alumni_id,
            field_name=_row_field("employment", employment_history_id, field),
            old_value=_audit_str(old),
            new_value=_audit_str(value),
            change_set_id=change_set_id,
        )
    await session.commit()
    await session.refresh(row)
    return EmploymentHistoryRead.model_validate(row)


async def delete_employment(
    session: AsyncSession,
    alumni_id: int,
    employment_history_id: int,
    actor_user_id: int | None,
) -> None:
    """Delete a prior role from an alumnus's employment history (full_access).

    404 if the row is missing or belongs to a different alumnus."""
    row = await session.get(EmploymentHistory, employment_history_id)
    if row is None or row.alumni_id != alumni_id:
        raise NotFoundError(
            f"Employment history {employment_history_id} not found."
        )
    # Snapshot the row BEFORE deleting so the trail retains what was removed — a
    # hard delete otherwise loses the whole role irrecoverably (#45).
    snapshot = _row_snapshot(row, _EMPLOYMENT_FIELDS)
    await session.delete(row)
    _audit_alumni(
        session,
        actor_user_id,
        "delete_employment",
        alumni_id,
        field_name=_row_field("employment", employment_history_id),
        old_value=snapshot,
    )
    await session.commit()


async def add_education(
    session: AsyncSession,
    alumni_id: int,
    payload: EducationCreate,
    actor_user_id: int | None,
) -> EducationRead:
    """Add an education entry to an alumnus's record (full_access)."""
    await _require_alumni(session, alumni_id)
    # api#672: any spelling of unknown is stored as "Unknown".
    values = data_rules.normalize_values(
        "education_history",
        {
            "university": payload.university,
            "college": payload.college,
            "department": payload.department,
            "degree": payload.degree,
            "major": payload.major,
            "degree_status": payload.degree_status,
        },
    )
    row = EducationHistory(
        alumni_id=alumni_id,
        degree_year=payload.degree_year,
        **values,
    )
    session.add(row)
    # Flush for the surrogate id before auditing (see add_employment).
    await session.flush()
    _audit_alumni(
        session,
        actor_user_id,
        "add_education",
        alumni_id,
        field_name=_row_field("education", row.education_id),
        new_value=_row_snapshot(row, _EDUCATION_FIELDS),
    )
    await session.commit()
    await session.refresh(row)
    return EducationRead.model_validate(row)


async def update_education(
    session: AsyncSession,
    alumni_id: int,
    education_id: int,
    payload: EducationUpdate,
    actor_user_id: int | None,
) -> EducationRead:
    """Edit an education entry on an alumnus's record (full_access).

    404 if the row is missing or belongs to a different alumnus."""
    row = await session.get(EducationHistory, education_id)
    if row is None or row.alumni_id != alumni_id:
        raise NotFoundError(f"Education {education_id} not found.")
    data = data_rules.normalize_values(
        "education_history", payload.model_dump(exclude_unset=True)
    )
    # Per-field old/new capture, as in update_employment (#45).
    change_set_id = new_change_set_id()
    for field, value in data.items():
        old = getattr(row, field)
        if old == value:
            continue
        setattr(row, field, value)
        _audit_alumni(
            session,
            actor_user_id,
            "update_education",
            alumni_id,
            field_name=_row_field("education", education_id, field),
            old_value=_audit_str(old),
            new_value=_audit_str(value),
            change_set_id=change_set_id,
        )
    await session.commit()
    await session.refresh(row)
    return EducationRead.model_validate(row)


async def delete_education(
    session: AsyncSession,
    alumni_id: int,
    education_id: int,
    actor_user_id: int | None,
) -> None:
    """Delete an education entry from an alumnus's record (full_access).

    404 if the row is missing or belongs to a different alumnus."""
    row = await session.get(EducationHistory, education_id)
    if row is None or row.alumni_id != alumni_id:
        raise NotFoundError(f"Education {education_id} not found.")
    # Snapshot before the hard delete, as in delete_employment (#45).
    snapshot = _row_snapshot(row, _EDUCATION_FIELDS)
    await session.delete(row)
    _audit_alumni(
        session,
        actor_user_id,
        "delete_education",
        alumni_id,
        field_name=_row_field("education", education_id),
        old_value=snapshot,
    )
    await session.commit()


async def add_leadership(
    session: AsyncSession,
    alumni_id: int,
    payload: LeadershipCreate,
    actor_user_id: int | None,
) -> LeadershipRead:
    """Add a Finance Society leadership entry to an alumnus (full_access)."""
    await _require_alumni(session, alumni_id)
    row = FinanceSocietyLeadership(
        alumni_id=alumni_id,
        leadership_role=payload.leadership_role,
        role_year=payload.role_year,
    )
    session.add(row)
    _audit_alumni(session, actor_user_id, "add_leadership", alumni_id)
    await session.commit()
    await session.refresh(row)
    return LeadershipRead.model_validate(row)


async def update_leadership(
    session: AsyncSession,
    alumni_id: int,
    finance_society_leadership_id: int,
    payload: LeadershipUpdate,
    actor_user_id: int | None,
) -> LeadershipRead:
    """Edit a Finance Society leadership entry (full_access).

    404 if the row is missing or belongs to a different alumnus."""
    row = await session.get(
        FinanceSocietyLeadership, finance_society_leadership_id
    )
    if row is None or row.alumni_id != alumni_id:
        raise NotFoundError(
            f"Leadership {finance_society_leadership_id} not found."
        )
    data = payload.model_dump(exclude_unset=True)
    for field, value in data.items():
        setattr(row, field, value)
    _audit_alumni(session, actor_user_id, "update_leadership", alumni_id)
    await session.commit()
    await session.refresh(row)
    return LeadershipRead.model_validate(row)


async def delete_leadership(
    session: AsyncSession,
    alumni_id: int,
    finance_society_leadership_id: int,
    actor_user_id: int | None,
) -> None:
    """Delete a Finance Society leadership entry (full_access).

    404 if the row is missing or belongs to a different alumnus."""
    row = await session.get(
        FinanceSocietyLeadership, finance_society_leadership_id
    )
    if row is None or row.alumni_id != alumni_id:
        raise NotFoundError(
            f"Leadership {finance_society_leadership_id} not found."
        )
    await session.delete(row)
    _audit_alumni(session, actor_user_id, "delete_leadership", alumni_id)
    await session.commit()


async def _tag_names(session: AsyncSession, alumni_id: int) -> list[str]:
    """Every tag on an alumnus, from BOTH stores, as one sorted list (#629).

    The nine "ways to get involved" are read off their
    ``alumni_program_engagement`` boolean; every other tag is read from
    ``alumni_tags``. This is the single definition of "what tags does this
    person have" — the profile read, the add/remove responses and anything
    else all go through it, so a chip can never appear that the `tag=` filter
    would not also match.

    A leftover ``alumni_tags`` row for one of the nine (a hand-applied "Mentor"
    predating #629) is deliberately IGNORED here rather than shown, because the
    `tag=` filter ignores it too. Showing it would put a chip on a profile that
    search cannot find, and would keep an alumnus who answered NO looking like
    a mentor forever. The backfill migration turns those rows into flags first,
    so nobody loses a tag by this.
    """
    rows = (
        await session.scalars(
            select(Tag.tag_name)
            .join(AlumniTag, AlumniTag.tag_id == Tag.tag_id)
            .where(AlumniTag.alumni_id == alumni_id)
            .order_by(Tag.tag_name)
        )
    ).all()
    names = {name for name in rows if engagement_flag_for_tag(name) is None}
    program = await session.scalar(
        select(AlumniProgramEngagement).where(
            AlumniProgramEngagement.alumni_id == alumni_id
        )
    )
    names.update(_engagement_tag_names(program))
    return sorted(names)


def _engagement_tag_names(
    program: AlumniProgramEngagement | None,
) -> list[str]:
    """The subset of the nine involvement tags whose flag is set on *program*."""
    if program is None:
        return []
    return [
        tag_name
        for tag_name, column in ENGAGEMENT_FLAG_TAGS.items()
        if getattr(program, column, False)
    ]


async def _get_or_create_program_engagement(
    session: AsyncSession, alumni_id: int
) -> AlumniProgramEngagement:
    """The alumnus's engagement row, created empty if they have none yet.

    An alumnus who has never been surveyed and never been edited has no
    ``alumni_program_engagement`` row at all, so applying an involvement tag by
    hand has to be able to make one. Every column is NOT NULL with a false
    server default, so an empty row is a valid "no to everything"."""
    program = await session.scalar(
        select(AlumniProgramEngagement).where(
            AlumniProgramEngagement.alumni_id == alumni_id
        )
    )
    if program is None:
        program = AlumniProgramEngagement(alumni_id=alumni_id)
        session.add(program)
        await session.flush()
    return program


async def _get_or_create_tag(session: AsyncSession, name: str) -> Tag:
    tag = await session.scalar(select(Tag).where(Tag.tag_name == name))
    if tag is None:
        tag = Tag(tag_name=name)
        session.add(tag)
        await session.flush()
    return tag


async def add_tag(
    session: AsyncSession,
    alumni_id: int,
    payload: TagCreate,
    actor_user_id: int | None,
) -> list[str]:
    """Attach a canonical tag to an alumnus; return the resulting tag list.

    Idempotent: re-adding an existing tag is a no-op (existence-checked against
    the unique constraint), never a 500.

    One of the nine involvement tags (#629) SETS ITS ENGAGEMENT FLAG rather than
    inserting an ``alumni_tags`` row, because the flag is that tag's only store.
    That is what makes hand-applying "Mentor" and answering "willing to mentor
    students" on the survey land in the same place, and therefore find the same
    people when someone filters for mentors."""
    await _require_alumni(session, alumni_id)
    column = engagement_flag_for_tag(payload.tag)
    if column is not None:
        program = await _get_or_create_program_engagement(session, alumni_id)
        if not getattr(program, column):
            setattr(program, column, True)
            _audit_alumni(session, actor_user_id, "add_tag", alumni_id)
            await session.commit()
        return await _tag_names(session, alumni_id)
    tag = await _get_or_create_tag(session, payload.tag)
    existing = await session.scalar(
        select(AlumniTag.alumni_tag_id).where(
            AlumniTag.alumni_id == alumni_id, AlumniTag.tag_id == tag.tag_id
        )
    )
    if existing is None:
        session.add(AlumniTag(alumni_id=alumni_id, tag_id=tag.tag_id))
        _audit_alumni(session, actor_user_id, "add_tag", alumni_id)
        await session.commit()
    return await _tag_names(session, alumni_id)


async def remove_tag(
    session: AsyncSession,
    alumni_id: int,
    tag_name: str,
    actor_user_id: int | None,
) -> list[str]:
    """Detach a tag from an alumnus; return the resulting tag list. 404 if the
    alumnus doesn't have that tag.

    For one of the nine involvement tags (#629) this CLEARS THE ENGAGEMENT FLAG,
    and also deletes any leftover pre-#629 ``alumni_tags`` row of the same name
    so "remove this tag" cannot leave a half of it behind. This is the same
    operation an alum performs by answering NO on next year's survey, which is
    the point: withdrawal has one implementation, not two."""
    await _require_alumni(session, alumni_id)
    column = engagement_flag_for_tag(tag_name)
    if column is not None:
        program = await session.scalar(
            select(AlumniProgramEngagement).where(
                AlumniProgramEngagement.alumni_id == alumni_id
            )
        )
        if program is None or not getattr(program, column):
            raise NotFoundError(f"Tag '{tag_name}' is not set on alumni {alumni_id}.")
        setattr(program, column, False)
        stale = await session.scalar(
            select(AlumniTag)
            .join(Tag, Tag.tag_id == AlumniTag.tag_id)
            .where(AlumniTag.alumni_id == alumni_id, Tag.tag_name == tag_name)
        )
        if stale is not None:
            await session.delete(stale)
        _audit_alumni(session, actor_user_id, "remove_tag", alumni_id)
        await session.commit()
        return await _tag_names(session, alumni_id)
    assoc = await session.scalar(
        select(AlumniTag)
        .join(Tag, Tag.tag_id == AlumniTag.tag_id)
        .where(AlumniTag.alumni_id == alumni_id, Tag.tag_name == tag_name)
    )
    if assoc is None:
        raise NotFoundError(f"Tag '{tag_name}' is not set on alumni {alumni_id}.")
    await session.delete(assoc)
    _audit_alumni(session, actor_user_id, "remove_tag", alumni_id)
    await session.commit()
    return await _tag_names(session, alumni_id)


async def _status_label_names(session: AsyncSession, alumni_id: int) -> list[str]:
    return list(
        (
            await session.scalars(
                select(StatusLabel.status_label_name)
                .join(
                    AlumniStatusLabel,
                    AlumniStatusLabel.status_label_id == StatusLabel.status_label_id,
                )
                .where(AlumniStatusLabel.alumni_id == alumni_id)
                .order_by(StatusLabel.status_label_name)
            )
        ).all()
    )


async def _get_or_create_status_label(
    session: AsyncSession, name: str
) -> StatusLabel:
    label = await session.scalar(
        select(StatusLabel).where(StatusLabel.status_label_name == name)
    )
    if label is None:
        label = StatusLabel(status_label_name=name)
        session.add(label)
        await session.flush()
    return label


async def add_status_label(
    session: AsyncSession,
    alumni_id: int,
    payload: StatusLabelCreate,
    actor_user_id: int | None,
) -> list[str]:
    """Attach a canonical status label to an alumnus; return the resulting list.
    Idempotent (existence-checked)."""
    await _require_alumni(session, alumni_id)
    label = await _get_or_create_status_label(session, payload.label)
    existing = await session.scalar(
        select(AlumniStatusLabel.alumni_status_label_id).where(
            AlumniStatusLabel.alumni_id == alumni_id,
            AlumniStatusLabel.status_label_id == label.status_label_id,
        )
    )
    if existing is None:
        session.add(
            AlumniStatusLabel(
                alumni_id=alumni_id, status_label_id=label.status_label_id
            )
        )
        _audit_alumni(session, actor_user_id, "add_status_label", alumni_id)
        await session.commit()
    return await _status_label_names(session, alumni_id)


async def remove_status_label(
    session: AsyncSession,
    alumni_id: int,
    label_name: str,
    actor_user_id: int | None,
) -> list[str]:
    """Detach a status label from an alumnus; return the resulting list. 404 if
    the alumnus doesn't have that label."""
    await _require_alumni(session, alumni_id)
    assoc = await session.scalar(
        select(AlumniStatusLabel)
        .join(
            StatusLabel,
            StatusLabel.status_label_id == AlumniStatusLabel.status_label_id,
        )
        .where(
            AlumniStatusLabel.alumni_id == alumni_id,
            StatusLabel.status_label_name == label_name,
        )
    )
    if assoc is None:
        raise NotFoundError(
            f"Status label '{label_name}' is not set on alumni {alumni_id}."
        )
    await session.delete(assoc)
    _audit_alumni(session, actor_user_id, "remove_status_label", alumni_id)
    await session.commit()
    return await _status_label_names(session, alumni_id)


async def add_event_attendance(
    session: AsyncSession,
    alumni_id: int,
    payload: EventAttendanceCreate,
    actor_user_id: int | None,
) -> EventAttendedRead:
    """Mark an alumnus as an attendee of an existing event (full_access).

    404 if the event or alumnus is unknown. Respects the unique
    (event_id, alumni_id) constraint: a duplicate raises ConflictError (409),
    never a 500."""
    await _require_alumni(session, alumni_id)
    event = await session.get(Event, payload.event_id)
    if event is None:
        raise NotFoundError(f"Event {payload.event_id} not found.")

    existing = await session.scalar(
        select(EventAttendance).where(
            EventAttendance.event_id == payload.event_id,
            EventAttendance.alumni_id == alumni_id,
        )
    )
    if existing is not None:
        raise ConflictError(
            f"Alumni {alumni_id} is already an attendee of event "
            f"{payload.event_id}."
        )

    session.add(
        EventAttendance(
            event_id=payload.event_id,
            alumni_id=alumni_id,
            attendance_status=payload.attendance_status,
        )
    )
    _audit_alumni(session, actor_user_id, "add_event_attendance", alumni_id)
    await session.commit()
    return EventAttendedRead.model_validate(event).model_copy(
        update={"attendance_status": payload.attendance_status}
    )
