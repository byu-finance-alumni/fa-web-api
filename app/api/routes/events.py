"""Event routes.

Authorization here is capability-based (see ``app/core/capabilities.py``), and
after #378 it is deliberately not uniform:

* reads (list / options / detail / attendee roster) — ``view``
* **create one event** (``POST /events``) — ``events.create``
* **bulk upload** (``/events/import`` template, preview, commit) —
  ``events.import``
* edit / delete / attendee-roster writes / attendee export — ``alumni.full``

``events.create`` and ``events.import`` were split OUT of ``alumni.full`` so an
engineer can widen who may author events without also handing over alumni
create/archive/import. Both are seeded to exactly the roles that already held
``alumni.full`` (full_access + super_admin, plus the engineer hard-override), so
the split is behaviour-preserving until the permission matrix is edited.
"""

import csv
import datetime
import io
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile, status
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError
from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies.auth import (
    RequireAlumniCreate,
    RequireEventsCreate,
    RequireEventsImport,
    RequireEventsManage,
    RequireViewAccess,
)
from app.api.params import IdPath
from app.core.database import get_session
from app.core.dropdowns import SUPPRESSED_CONTACT_STATUS_LABELS
from app.core.errors import ConflictError, InvalidRequestError, NotFoundError
from app.core.friend_id import friend_id_for
from app.core.rate_limit import (
    AttendeeSheetCommitRateLimit,
    AttendeeSheetPreviewRateLimit,
    BrowseReadRateLimit,
    ExportReadRateLimit,
)
from app.models.alumni import Alumni
from app.models.audit import AuditLog
from app.models.contact import AlumniContactInfo
from app.models.event import Event, EventAttendance
from app.repositories.alumni import has_status_label_exists
from app.schemas.alumni import AlumniCreateFull
from app.schemas.attendee_match import (
    AttendeeApplyItem,
    AttendeeApplyResult,
    AttendeeApprovalRequest,
    AttendeeFriendItem,
    AttendeeFriendResult,
    AttendeeMatchPreview,
)
from app.schemas.attendee_sheet import (
    SheetCommitItem,
    SheetCommitRequest,
    SheetCommitResult,
    SheetPreview,
)
from app.schemas.event import AttendeeCreate, AttendeeRead, EventCreate, EventUpdate
from app.schemas.imports import EventImportPreview, EventImportResult
from app.services import alumni as alumni_service
from app.services import attendee_match, attendee_sheet, friend_identity, import_events

# Reuse the alumni export's formula-injection neutralizer (canonical source:
# alumni_export._FORMULA_LEAD) so attendee cells starting with = + - @ \t \r are
# tab-prefixed to plain text instead of executing as spreadsheet formulas (#169).
from app.services.alumni_export import _fmt
from app.utils.sql import escape_like

log = logging.getLogger(__name__)

router = APIRouter(prefix="/events", tags=["events"])

SessionDep = Annotated[AsyncSession, Depends(get_session)]


def _serialize(e: Event, attendance: int) -> dict:
    return {
        "event_id": e.event_id,
        "event_name": e.event_name,
        "event_type": e.event_type,
        "event_date": e.event_date.isoformat() if e.event_date else None,
        "event_location": e.event_location,
        "event_notes": e.event_notes,
        "keynote_speaker": e.keynote_speaker,
        "attendance_count": attendance,
    }


@router.get("")
async def list_events(
    _: RequireViewAccess,
    session: SessionDep,
    q: Annotated[
        str | None,
        Query(description="Substring match on event name or location (case-insensitive)."),
    ] = None,
    event_type: Annotated[
        str | None,
        Query(description="Event type (case-insensitive exact match)."),
    ] = None,
    date_from: Annotated[
        datetime.date | None,
        Query(description="Only events on or after this date (inclusive)."),
    ] = None,
    date_to: Annotated[
        datetime.date | None,
        Query(description="Only events on or before this date (inclusive)."),
    ] = None,
    sort: Annotated[
        str,
        Query(description="Sort order: date | upcoming | type."),
    ] = "date",
) -> list[dict]:
    count_sq = (
        select(
            EventAttendance.event_id,
            func.count().label("att"),
        )
        .group_by(EventAttendance.event_id)
        .subquery()
    )
    stmt = (
        select(Event, func.coalesce(count_sq.c.att, 0))
        .outerjoin(count_sq, Event.event_id == count_sq.c.event_id)
    )
    if q:
        term = q.strip()
        if term:
            pattern = f"%{escape_like(term)}%"
            stmt = stmt.where(
                Event.event_name.ilike(pattern, escape="\\")
                | Event.event_location.ilike(pattern, escape="\\")
            )
    if event_type:
        stmt = stmt.where(func.lower(Event.event_type) == event_type.strip().lower())
    if date_from is not None:
        stmt = stmt.where(Event.event_date >= date_from)
    if date_to is not None:
        stmt = stmt.where(Event.event_date <= date_to)
    if sort == "type":
        stmt = stmt.order_by(
            Event.event_type.asc().nullslast(),
            Event.event_date.desc().nullslast(),
        )
    elif sort == "upcoming":
        # Upcoming (today or later) first, soonest at the top; past events follow,
        # most recent first.
        today = datetime.date.today()
        is_past = case((Event.event_date >= today, 0), else_=1)
        within = case(
            (Event.event_date >= today, Event.event_date),
            else_=None,
        )
        stmt = stmt.order_by(
            is_past.asc(),
            within.asc().nullslast(),
            Event.event_date.desc().nullslast(),
        )
    else:  # "date" — newest first (default)
        stmt = stmt.order_by(Event.event_date.desc().nullslast())
    rows = (await session.execute(stmt)).all()
    return [_serialize(e, int(att)) for e, att in rows]


@router.get("/options")
async def event_options(_: RequireViewAccess, session: SessionDep) -> dict:
    """Distinct, sorted, non-null event types for the filter menu (view access)."""
    rows = (
        await session.execute(
            select(Event.event_type)
            .where(Event.event_type.isnot(None))
            .distinct()
            .order_by(Event.event_type)
        )
    ).all()
    return {"types": [r[0] for r in rows if r[0]]}


# --- Bulk CSV import (events.import capability) -------------------------------
#
# Declared BEFORE the ``/{event_id}`` routes so the literal ``/import/...`` paths
# win over the ``/{event_id}`` patterns (route matching is declaration-ordered).
#
# Gated on the editable ``events.import`` capability (#378) rather than the
# blanket ``alumni.full``. All three legs of the flow — template, dry-run
# preview, and commit — carry the SAME guard on purpose: the preview reads real
# alumni (it resolves Net IDs and reports who matched), so leaving it on a looser
# guard would leak roster data to a role that cannot import. Seeded to exactly
# the roles that held ``alumni.full``, so nothing changes until an engineer edits
# the matrix.


async def _read_capped(file: UploadFile) -> bytes | None:
    """Read an upload capped at ``MAX_UPLOAD_BYTES`` (one byte past to detect
    overage). Returns ``None`` if over the cap so the caller can 413. Bounds
    memory before any parsing (DoS)."""
    data = await file.read(import_events.MAX_UPLOAD_BYTES + 1)
    if len(data) > import_events.MAX_UPLOAD_BYTES:
        return None
    return data


def _too_large_response() -> JSONResponse:
    mib = import_events.MAX_UPLOAD_BYTES // (1024 * 1024)
    return JSONResponse(
        status_code=413,
        content={
            "error": {
                "code": "payload_too_large",
                "message": (
                    f"File exceeds the {mib} MB upload limit. Split into "
                    "smaller batches."
                ),
            }
        },
    )


@router.get("/import/template")
async def events_import_template(_: RequireEventsImport) -> Response:
    """Download the events bulk-import CSV template (``events.import``): the exact
    columns plus a few example rows (two attendees share one event to show how
    rows group into a single event)."""
    return Response(
        content=import_events.build_template_csv(),
        media_type="text/csv",
        headers={
            "Content-Disposition": 'attachment; filename="events_import_template.csv"'
        },
    )


@router.get("/attendees/match/template")
async def attendee_match_template(_: RequireEventsManage) -> Response:
    """Download a STARTING-POINT conference-attendee CSV (#612, full_access).

    Only a starting point: unlike every other importer here, the attendee
    matcher does not require these columns. It aliases the header spellings a
    conference registration export actually uses (Email / E-mail Address /
    Company / Employer / Organization / Job Title ...) and IGNORES anything it
    doesn't recognise, so a raw registration export can be uploaded untouched.

    Declared before the ``/{event_id}`` routes so the literal path wins."""
    return Response(
        content=attendee_match.build_template_csv(),
        media_type="text/csv",
        headers={
            "Content-Disposition": (
                'attachment; filename="conference_attendees_template.csv"'
            )
        },
    )


@router.get("/attendees/sheet/template")
async def attendee_sheet_template(_: RequireEventsManage) -> Response:
    """Download the attendee SPREADSHEET template (api#693): Fname, Lname,
    Company, Role, Email, Focus, UG, UG YR, LinkedIn, Grad, GradYR, Net ID, with
    one Finance alum and one friend as examples. Net ID may be left blank and
    extra columns are ignored. Declared before ``/{event_id}`` so the literal
    path wins."""
    return Response(
        content=attendee_sheet.build_template_csv(),
        media_type="text/csv",
        headers={
            "Content-Disposition": 'attachment; filename="event_attendee_sheet_template.csv"'
        },
    )


# The event's identity is entered in the wizard and posted alongside the file as
# multipart form fields (the CSV is only the attendee roster — #149).
EventNameForm = Annotated[str, Form()]
EventDateForm = Annotated[str | None, Form()]
EventTypeForm = Annotated[str | None, Form()]
EventLocationForm = Annotated[str | None, Form()]
EventNotesForm = Annotated[str | None, Form()]


def _headers_bad_preview(header_errors: list[str], meta: dict) -> dict:
    return {
        "columns_ok": False,
        "header_errors": header_errors,
        "event": {
            "event_name": meta["event_name"],
            "event_date": meta["event_date"],
            "event_type": meta["event_type"],
            "event_location": meta["event_location"],
            "event_notes": meta["event_notes"],
        },
        "importable": False,
        "event_errors": [],
        "summary": {
            "total_rows": 0,
            "attendees_matched": 0,
            "attendees_unmatched": 0,
        },
        "attendees": [],
        "warnings": [],
    }


@router.post("/import/preview", response_model=EventImportPreview)
async def preview_import_events(
    _: RequireEventsImport,
    session: SessionDep,
    file: Annotated[UploadFile, File()],
    event_name: EventNameForm,
    event_date: EventDateForm = None,
    event_type: EventTypeForm = None,
    event_location: EventLocationForm = None,
    event_notes: EventNotesForm = None,
) -> dict | JSONResponse:
    """Dry-run a single-event attendee CSV import (``events.import``, NO writes).

    The event's identity (title/date/type/…) comes from the wizard as form
    fields; the CSV is the attendee roster. Resolves attendees by Net ID and
    flags unmatched/duplicate attendees, a bad date, and a pre-existing event. A
    bad header set surfaces as ``columns_ok: false`` with ``header_errors``."""
    meta = import_events.normalize_event_meta(
        event_name, event_date, event_type, event_location, event_notes
    )
    file_bytes = await _read_capped(file)
    if file_bytes is None:
        return _too_large_response()
    rows, header_errors = import_events.parse_and_map(file_bytes)
    if header_errors:
        return _headers_bad_preview(header_errors, meta)
    return await import_events.evaluate(session, rows, meta)


@router.post("/import", response_model=EventImportResult)
async def import_events_commit(
    user: RequireEventsImport,
    session: SessionDep,
    file: Annotated[UploadFile, File()],
    event_name: EventNameForm,
    event_date: EventDateForm = None,
    event_type: EventTypeForm = None,
    event_location: EventLocationForm = None,
    event_notes: EventNotesForm = None,
) -> dict | JSONResponse:
    """Commit a single-event attendee CSV import (``events.import``). Re-evaluates and,
    if the event identity is valid and new, inserts the event + its matched
    attendees in one transaction (audit logging fires for the event and each
    attendee); unmatched attendees are skipped and reported. A bad header set
    imports nothing."""
    meta = import_events.normalize_event_meta(
        event_name, event_date, event_type, event_location, event_notes
    )
    file_bytes = await _read_capped(file)
    if file_bytes is None:
        return _too_large_response()
    rows, header_errors = import_events.parse_and_map(file_bytes)
    if header_errors:
        return {
            "imported": False,
            "event_id": None,
            "imported_attendees": 0,
            "unmatched": [],
            "event_error": header_errors[0],
        }
    return await import_events.commit_import(
        session, rows, meta, actor_user_id=user.user_id
    )


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_event(
    payload: EventCreate, user: RequireEventsCreate, session: SessionDep
) -> dict:
    """Create an event (``events.create``). Stamps the acting user and audits the
    write (entity_type "event", action "create").

    Gated on the editable ``events.create`` capability (#378), seeded to the same
    roles that previously held ``alumni.full``. Note that PATCH/DELETE and the
    attendee-roster routes below deliberately stay on ``alumni.full`` — this
    issue scoped the new toggles to authoring (create + bulk upload), and
    silently widening who can edit or delete existing events would be a
    different, unreviewed permission change."""
    event = Event(
        event_name=payload.event_name,
        event_type=payload.event_type,
        event_date=payload.event_date,
        event_location=payload.event_location,
        event_notes=payload.event_notes,
        keynote_speaker=payload.keynote_speaker,
        logged_by_user_id=user.user_id,
    )
    session.add(event)
    await session.flush()
    session.add(
        AuditLog(
            user_id=user.user_id,
            action_type="create",
            entity_type="event",
            entity_id=event.event_id,
        )
    )
    await session.commit()
    await session.refresh(event)
    return _serialize(event, 0)


@router.get("/{event_id}")
async def get_event(
    event_id: IdPath, _: RequireViewAccess, session: SessionDep
) -> dict:
    event = await session.get(Event, event_id)
    if event is None:
        raise NotFoundError(f"Event {event_id} not found.")
    att = await session.scalar(
        select(func.count())
        .select_from(EventAttendance)
        .where(EventAttendance.event_id == event_id)
    )
    return _serialize(event, int(att or 0))


def _audit_value(value) -> str | None:
    """Normalise a field value for the audit log's text columns."""
    if value is None:
        return None
    if isinstance(value, datetime.date):
        return value.isoformat()
    return str(value)


@router.patch("/{event_id}")
async def update_event(
    event_id: IdPath,
    payload: EventUpdate,
    user: RequireEventsManage,
    session: SessionDep,
) -> dict:
    """Partially update an event (full_access). Only the fields present in the
    request body are applied; each changed field is audited with its old/new
    value (entity_type "event", action "update"). 404 if the event is unknown."""
    event = await session.get(Event, event_id)
    if event is None:
        raise NotFoundError(f"Event {event_id} not found.")

    changes = payload.model_dump(exclude_unset=True)
    applied: dict[str, tuple[object, object]] = {}
    for field, value in changes.items():
        old = getattr(event, field)
        if old != value:
            applied[field] = (old, value)
            setattr(event, field, value)

    if applied:
        for field, (old, new) in applied.items():
            session.add(
                AuditLog(
                    user_id=user.user_id,
                    action_type="update",
                    entity_type="event",
                    entity_id=event_id,
                    field_name=field,
                    old_value=_audit_value(old),
                    new_value=_audit_value(new),
                )
            )
        await session.commit()
        await session.refresh(event)

    att = await session.scalar(
        select(func.count())
        .select_from(EventAttendance)
        .where(EventAttendance.event_id == event_id)
    )
    return _serialize(event, int(att or 0))


@router.delete("/{event_id}")
async def delete_event(
    event_id: IdPath, user: RequireEventsManage, session: SessionDep
) -> dict:
    """Delete an event (full_access). Cascades to its attendance rows (and any
    attached notes) via the FK ``ON DELETE CASCADE``. 404 if the event is
    unknown. Audits the write (entity_type "event", action "delete")."""
    event = await session.get(Event, event_id)
    if event is None:
        raise NotFoundError(f"Event {event_id} not found.")
    name = event.event_name
    await session.delete(event)
    session.add(
        AuditLog(
            user_id=user.user_id,
            action_type="delete",
            entity_type="event",
            entity_id=event_id,
            old_value=name,
        )
    )
    await session.commit()
    return {"event_id": event_id, "deleted": True}


def _attendee_name(a: Alumni) -> str:
    name = " ".join(
        p for p in (a.preferred_first_name or a.first_name, a.last_name) if p
    ).strip()
    return name or f"Alumni #{a.alumni_id}"


@router.get("/{event_id}/attendees", response_model=list[AttendeeRead])
async def list_event_attendees(
    event_id: IdPath, user: BrowseReadRateLimit, session: SessionDep
) -> list[AttendeeRead]:
    """Alumni who attended an event (view-access read). 404 if the event is
    unknown so callers can distinguish "no attendees" from "no such event".

    ``notes`` echoes the per-attendance ``attendance_notes`` (#181) so the notes
    the bulk importer writes are actually readable on the roster.

    ARCHIVED attendees are left off below full_access (#591), as on the alumni
    list — the roster must not be a way to read records removed from the
    directory. full_access and up still see them."""
    event = await session.get(Event, event_id)
    if event is None:
        raise NotFoundError(f"Event {event_id} not found.")
    stmt = (
        select(
            Alumni,
            EventAttendance.attendance_status,
            EventAttendance.attendance_notes,
        )
        .join(EventAttendance, EventAttendance.alumni_id == Alumni.alumni_id)
        .where(EventAttendance.event_id == event_id)
        .order_by(Alumni.last_name, Alumni.first_name)
    )
    if not user.sees_archived:
        stmt = stmt.where(Alumni.archived.is_(False))
    rows = (await session.execute(stmt)).all()
    return [
        AttendeeRead(
            alumni_id=a.alumni_id,
            name=_attendee_name(a),
            graduation_year=a.graduation_year,
            attendance_status=status,
            notes=notes,
        )
        for a, status, notes in rows
    ]


@router.get("/{event_id}/attendees/export")
async def export_event_attendees(
    event_id: IdPath, user: ExportReadRateLimit, session: SessionDep
) -> Response:
    """Download an event's attendee list as CSV — columns **Name, Alumni/Friend,
    Email, Net ID** (#219; the Alumni/Friend column and alumni-then-friends
    order are api#694). Gated at ``full_access`` (a rung above the view-only attendee list)
    because bulk contact details — alumni PII — leave the system here, and audited
    as a disclosure (action ``export_event_attendees``, row count only, never the
    data itself). 404 if the event is unknown.

    Email is the alumnus's personal email, falling back to the work email. It is
    left BLANK for anyone deceased or marked Do Not Contact (the Outreach lists'
    rule); they stay on the list because they did attend. Rows
    list every alumnus first, then every friend, each group ordered by name.

    A non-editor holding the assignable ``alumni.export`` gets **Name,
    Alumni/Friend, Email** only: Net ID is nulled on every read they make
    (VIEW_ONLY_HIDDEN_FIELDS), so
    the column is dropped rather than the export refused.

    Archived attendees are left out below full_access, matching the on-screen
    roster (#591)."""
    event = await session.get(Event, event_id)
    if event is None:
        raise NotFoundError(f"Event {event_id} not found.")
    stmt = (
        select(
            Alumni,
            AlumniContactInfo.personal_email,
            AlumniContactInfo.work_email,
            # Deceased / Do Not Contact: listed, but with no email.
            or_(
                Alumni.deceased.is_(True),
                has_status_label_exists(SUPPRESSED_CONTACT_STATUS_LABELS),
            ).label("suppressed"),
        )
        .join(EventAttendance, EventAttendance.alumni_id == Alumni.alumni_id)
        .outerjoin(
            AlumniContactInfo, AlumniContactInfo.alumni_id == Alumni.alumni_id
        )
        .where(EventAttendance.event_id == event_id)
        # Alumni first, then friends (api#694), each by name.
        .order_by(Alumni.is_alumni.desc(), Alumni.last_name, Alumni.first_name)
    )
    if not user.sees_archived:
        stmt = stmt.where(Alumni.archived.is_(False))
    rows = (await session.execute(stmt)).all()

    include_net_id = user.can_edit_alumni
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        ["Name", "Alumni/Friend", "Email", "Net ID"]
        if include_net_id
        else ["Name", "Alumni/Friend", "Email"]
    )
    for alumni, personal_email, work_email, suppressed in rows:
        # Neutralize every free-text cell (#169) — a name/email/net_id starting
        # with a formula lead char would otherwise export as an executable cell.
        cells = [
            _fmt(_attendee_name(alumni), "str"),
            "Alumni" if alumni.is_alumni else "Friend",
            _fmt("" if suppressed else (personal_email or work_email or ""), "str"),
        ]
        if include_net_id:
            cells.append(_fmt(alumni.net_id or "", "str"))
        writer.writerow(cells)

    # Disclosure record: WHAT left the system (row count + the fixed column set)
    # and WHICH event — never the data itself. Mirrors the alumni export's
    # self-contained audit summary so the trail stays reconstructable if the
    # column set ever changes.
    session.add(
        AuditLog(
            user_id=user.user_id,
            action_type="export_event_attendees",
            entity_type="event",
            entity_id=event_id,
            new_value=(
                f"rows={len(rows)}; "
                f"columns={'name,type,email,net_id' if include_net_id else 'name,type,email'}; "
                f"event={event.event_name!r}"
            ),
        )
    )
    await session.commit()

    # event_id is a path int (FastAPI-validated), so this header value is always
    # a safe decimal string. Do NOT extend this filename with free-text DB fields
    # (e.g. event name) without RFC 5987 encoding — that would open header
    # injection into Content-Disposition.
    filename = f"event_{event_id}_attendees.csv"
    return Response(
        content=buffer.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/{event_id}/attendees", status_code=status.HTTP_201_CREATED)
async def add_event_attendee(
    event_id: IdPath,
    payload: AttendeeCreate,
    user: RequireEventsManage,
    session: SessionDep,
) -> dict:
    """Add an alumni to an event's attendance (full_access). 404 if the event or
    alumni is unknown; 409 if the (event, alumni) pair already exists. Audits the
    write (entity_type "event", action "add_attendee", entity_id event_id,
    new_value the alumni id/name).

    Note: this is the event-roster management surface and stays on
    ``events.manage`` on purpose. Recording attendance from an alumnus's PROFILE
    (``POST /alumni/{id}/events``) is profile data-entry and is intentionally
    open to ``student`` via ``RequireAlumniEdit`` — a deliberate split, not an
    oversight. Students manage attendance per-alumnus, not from the event roster."""
    event = await session.get(Event, event_id)
    if event is None:
        raise NotFoundError(f"Event {event_id} not found.")
    alumni = await session.get(Alumni, payload.alumni_id)
    # Archived alumni are not valid attendees. The bulk importer already matches
    # active-only (repositories/net_id.match_net_ids), so reject them here too and
    # surface it as a 404 — an archived record is "not found" for this purpose,
    # keeping manual add and import consistent (#181).
    if alumni is None or alumni.archived:
        raise NotFoundError(f"Alumni {payload.alumni_id} not found.")

    existing = await session.scalar(
        select(EventAttendance.event_attendance_id).where(
            EventAttendance.event_id == event_id,
            EventAttendance.alumni_id == payload.alumni_id,
        )
    )
    if existing is not None:
        raise ConflictError(
            f"Alumni {payload.alumni_id} is already an attendee of event {event_id}."
        )

    attendance = EventAttendance(
        event_id=event_id,
        alumni_id=payload.alumni_id,
        attendance_status=payload.attendance_status,
        attendance_notes=payload.notes,
    )
    session.add(attendance)
    name = _attendee_name(alumni)
    session.add(
        AuditLog(
            user_id=user.user_id,
            action_type="add_attendee",
            entity_type="event",
            entity_id=event_id,
            new_value=f"{payload.alumni_id}: {name}",
        )
    )
    await session.commit()
    return {
        "alumni_id": alumni.alumni_id,
        "name": name,
        "graduation_year": alumni.graduation_year,
        "attendance_status": payload.attendance_status,
        "notes": payload.notes,
    }


@router.delete("/{event_id}/attendees/{alumni_id}")
async def remove_event_attendee(
    event_id: IdPath,
    alumni_id: IdPath,
    user: RequireEventsManage,
    session: SessionDep,
) -> dict:
    """Remove an alumni from an event's attendance (full_access). 404 if no such
    attendance row exists. Audits the write (entity_type "event", action
    "remove_attendee", entity_id event_id, old_value the alumni id)."""
    attendance = await session.scalar(
        select(EventAttendance).where(
            EventAttendance.event_id == event_id,
            EventAttendance.alumni_id == alumni_id,
        )
    )
    if attendance is None:
        raise NotFoundError(
            f"Alumni {alumni_id} is not an attendee of event {event_id}."
        )

    await session.delete(attendance)
    session.add(
        AuditLog(
            user_id=user.user_id,
            action_type="remove_attendee",
            entity_type="event",
            entity_id=event_id,
            old_value=str(alumni_id),
        )
    )
    await session.commit()
    return {"event_id": event_id, "alumni_id": alumni_id, "removed": True}


# --- Conference-attendee matching (#612) -------------------------------------
#
# Conference registrations originally did not collect Net IDs, so no existing
# bulk path could get an attendee list into this database. This flow uploads a
# list of names/companies/emails (and, since #537, Net IDs) scoped to ONE
# event, PROPOSES matches, and writes attendance only for the matches a human
# ticked -- plus exact Net ID hits, which the preview reports ``auto_confirmed``
# and the client applies through the SAME /approve call (Jake, 2026-09-15: "if
# the Net ID matches then no need to approve; if emails match but no Net ID
# then ask for approval").
#
# Everything here is gated at ``full_access``, the same rung as the attendee
# roster and the attendee CSV export: /preview reads real alumni PII (names,
# grad years, employers, emails) in order to be reviewable at all, so it must
# not sit on a looser guard than the export that already discloses the same
# columns. Every leg carries the SAME guard on purpose.
#
# THE INVARIANT: /preview writes no attendance and the apply routes act only on
# ids / row numbers the client explicitly sends -- an explicit human approval,
# or an auto_confirmed Net ID row carrying its net_id, which /approve
# re-verifies against the record before writing. There is no
# confidence-threshold parameter anywhere in this surface, by design: the Net
# ID is an exact identifier, not a score.


async def _read_capped_attendees(file: UploadFile) -> bytes | None:
    data = await file.read(attendee_match.MAX_UPLOAD_BYTES + 1)
    if len(data) > attendee_match.MAX_UPLOAD_BYTES:
        return None
    return data


def _attendee_too_large_response() -> JSONResponse:
    mib = attendee_match.MAX_UPLOAD_BYTES // (1024 * 1024)
    return JSONResponse(
        status_code=413,
        content={
            "error": {
                "code": "payload_too_large",
                "message": (
                    f"File exceeds the {mib} MB upload limit. Split into "
                    "smaller batches."
                ),
            }
        },
    )


def _empty_match_preview(header_errors: list[str], ignored: list[str]) -> dict:
    return {
        "columns_ok": False,
        "header_errors": header_errors,
        "ignored_columns": ignored,
        "event": None,
        "summary": {
            "total_rows": 0,
            "matched": 0,
            "auto_confirmed": 0,
            "ambiguous": 0,
            "no_match": 0,
            "not_reviewed": 0,
            "already_attending": 0,
        },
        "rows": [],
        "warnings": [],
    }


@router.post(
    "/{event_id}/attendees/match/preview", response_model=AttendeeMatchPreview
)
async def preview_attendee_match(
    event_id: IdPath,
    user: RequireEventsManage,
    session: SessionDep,
    file: Annotated[UploadFile, File()],
) -> dict | JSONResponse:
    """Propose matches for a conference attendee list (full_access, NO writes).

    Matching precedence, per row:
      0. **Net ID** (#537), when the file gives one - exact after strip +
         lower-case. A lone, uncontradicted hit is ``auto_confirmed``: apply it
         through ``/approve`` with its ``net_id`` and no human click. If the
         email or name instead points at a DIFFERENT record the row is
         ``ambiguous`` with both listed. A Net ID we do not know falls through
         to the tiers below as a PROPOSAL, with the reason on the row.
      1. **Email**, when the file gives one - an exact, case-insensitive hit on
         the alumnus's personal OR work email. Treated as high confidence, and
         when an email hit exists the name-only candidates for that row are
         dropped (Jake, 2026-08-04).
      2. **Name**, otherwise - surname against ``last_name`` AND ``birth_name``
         (the maiden-name column), given name against ``first_name`` /
         ``preferred_first_name`` / ``middle_name`` through a nickname table.
      3. **Given name + employer**, as the safety net for an alumna whose
         married surname this database has never seen.

    Company corroborates (raising confidence) and never keys or rejects.
    Rows with several plausible records come back ``ambiguous`` with EVERY
    candidate listed - the top-scoring one is never silently chosen. 404 if the
    event is unknown.

    Audited as a disclosure preview: row counts only, never the data."""
    event = await session.get(Event, event_id)
    if event is None:
        raise NotFoundError(f"Event {event_id} not found.")
    file_bytes = await _read_capped_attendees(file)
    if file_bytes is None:
        return _attendee_too_large_response()
    rows, header_errors, ignored = attendee_match.parse_and_map(file_bytes)
    if header_errors:
        return _empty_match_preview(header_errors, ignored)
    report = await attendee_match.propose(session, event, rows)
    report["ignored_columns"] = ignored
    # Disclosure record. Names the alumni whose details were actually surfaced
    # as candidates -- not just the row counts -- so the trail can answer "whose
    # data left the system", the way the per-profile ``view_profile`` audit does.
    # An ambiguous row legitimately returns near-misses who have nothing to do
    # with the conference, so this is the only place that fact is recorded.
    # Bounded by attendee_match.MAX_CANDIDATES_TOTAL.
    disclosed: list[int] = report.pop("_disclosed_alumni_ids", [])
    session.add(
        AuditLog(
            user_id=user.user_id,
            action_type="attendee_match_preview",
            entity_type="event",
            entity_id=event_id,
            new_value=(
                f"rows={report['summary']['total_rows']}; "
                f"matched={report['summary']['matched']}; "
                f"auto_confirmed={report['summary']['auto_confirmed']}; "
                f"ambiguous={report['summary']['ambiguous']}; "
                f"no_match={report['summary']['no_match']}; "
                f"not_reviewed={report['summary']['not_reviewed']}; "
                f"disclosed={len(disclosed)}; "
                f"alumni_ids={','.join(str(i) for i in disclosed)}"
            ),
        )
    )
    await session.commit()
    return report


@router.post(
    "/{event_id}/attendees/match/approve", response_model=AttendeeApplyResult
)
async def approve_attendee_matches(
    event_id: IdPath,
    payload: AttendeeApprovalRequest,
    user: RequireEventsManage,
    session: SessionDep,
) -> AttendeeApplyResult:
    """Record attendance for approved matches (full_access).

    Approving a match marks that person as attending THIS event and changes
    nothing else on the alumnus (Jake, 2026-08-04). Every ``alumni_id`` is
    re-validated server-side (must exist and not be archived) - the client's
    proposal is never trusted.

    An ``auto_confirmed`` Net ID row from the preview (#537) is applied through
    this same call with its ``net_id`` set: the server re-verifies that the
    record's Net ID equals it before writing (``net_id_mismatch`` otherwise,
    nothing written) and the audit entry records a Net ID match rather than a
    human approval. There is still no confidence threshold here.

    **Idempotent per (event, alumni):** an alumnus already on the roster is
    reported ``already_attending`` and skipped, so re-running the same file
    never double-adds. 404 if the event is unknown."""
    event = await session.get(Event, event_id)
    if event is None:
        raise NotFoundError(f"Event {event_id} not found.")

    existing: set[int] = set(
        (
            await session.execute(
                select(EventAttendance.alumni_id).where(
                    EventAttendance.event_id == event_id
                )
            )
        )
        .scalars()
        .all()
    )

    items: list[AttendeeApplyItem] = []
    added = already = missing = mismatched = 0
    # De-duplicate within the request as well: the same alumnus approved twice
    # in one batch must still produce exactly one attendance row.
    seen: set[int] = set()

    for approval in payload.approvals:
        if approval.alumni_id in seen:
            continue
        seen.add(approval.alumni_id)
        alumni = await session.get(Alumni, approval.alumni_id)
        if alumni is None or alumni.archived:
            missing += 1
            items.append(
                AttendeeApplyItem(
                    alumni_id=approval.alumni_id,
                    row=approval.row,
                    status="not_found",
                    message=f"Alumni {approval.alumni_id} not found.",
                )
            )
            continue
        name = _attendee_name(alumni)
        if approval.net_id is not None:
            stored = (alumni.net_id or "").strip().lower()
            if stored != approval.net_id:
                # The client claimed a Net ID confirmation the record does not
                # bear. Refuse rather than quietly downgrade to an "approved
                # match": nothing here was approved by a human.
                mismatched += 1
                # Refusals at this trust boundary are recorded too: a run of
                # them from one account is the shape a tampered approval
                # payload takes, and the response body is not kept anywhere.
                # The claimed value is deliberately not written down.
                session.add(
                    AuditLog(
                        user_id=user.user_id,
                        action_type="attendee_net_id_mismatch",
                        entity_type="event",
                        entity_id=event_id,
                        new_value=(
                            f"{approval.alumni_id}: {name} (claimed Net ID does "
                            "not match the record; nothing written)"
                        ),
                    )
                )
                items.append(
                    AttendeeApplyItem(
                        alumni_id=approval.alumni_id,
                        row=approval.row,
                        status="net_id_mismatch",
                        name=name,
                        message=(
                            f"Net ID '{approval.net_id}' does not match this "
                            "record; re-run the preview."
                        ),
                    )
                )
                continue
            how = f"Net ID match {approval.net_id}, confirmed without approval"
        else:
            how = "approved match"
        if approval.alumni_id in existing:
            already += 1
            items.append(
                AttendeeApplyItem(
                    alumni_id=approval.alumni_id,
                    row=approval.row,
                    status="already_attending",
                    name=name,
                    message="Already on this event's roster; nothing changed.",
                )
            )
            continue
        session.add(
            EventAttendance(
                event_id=event_id,
                alumni_id=approval.alumni_id,
                attendance_status=approval.attendance_status,
                attendance_notes=approval.notes,
            )
        )
        session.add(
            AuditLog(
                user_id=user.user_id,
                action_type="add_attendee",
                entity_type="event",
                entity_id=event_id,
                new_value=f"{approval.alumni_id}: {name} ({how})",
            )
        )
        existing.add(approval.alumni_id)
        added += 1
        items.append(
            AttendeeApplyItem(
                alumni_id=approval.alumni_id,
                row=approval.row,
                status="added",
                name=name,
            )
        )

    await session.commit()
    return AttendeeApplyResult(
        event_id=event_id,
        added=added,
        already_attending=already,
        not_found=missing,
        net_id_mismatch=mismatched,
        items=items,
    )


RowsForm = Annotated[str, Form()]


@router.post(
    "/{event_id}/attendees/match/friends", response_model=AttendeeFriendResult
)
async def create_attendee_friends(
    event_id: IdPath,
    user: RequireAlumniCreate,
    session: SessionDep,
    file: Annotated[UploadFile, File()],
    rows: RowsForm,
) -> AttendeeFriendResult | JSONResponse:
    """Create "friend of the program" records for chosen no-match rows
    (full_access) and attach each to this event.

    ``rows`` is a comma-separated list of the 1-based spreadsheet row numbers the
    reviewer chose. The SAME file is re-posted and re-parsed server-side rather
    than trusting a client-built payload - the same defence-in-depth stance the
    alumni importer takes.

    Each friend carries **everything in the file that maps to an existing DB
    column** (Jake, 2026-08-04): the row is mapped through the alumni importer's
    own column mapping with ``is_alumni = false`` and written through the shared
    ``create_alumni`` path, so cleaning, duplicate detection and audit logging
    fire exactly as for a manual create. Columns that map to nothing are
    ignored, never an error. 404 if the event is unknown.

    Identity (#538, ``services.friend_identity``): before a row is created it
    is resolved against EVERY friend in the table -- by email when the row has
    one, by name + employer otherwise -- and an existing friend is attached to
    this event as ``reused`` rather than duplicated. A row whose email belongs
    to a real alumnus is refused as ``existing_alumnus`` (match it instead).
    Every created / reused item carries the visible ``friend_id``."""
    event = await session.get(Event, event_id)
    if event is None:
        raise NotFoundError(f"Event {event_id} not found.")
    file_bytes = await _read_capped_attendees(file)
    if file_bytes is None:
        return _attendee_too_large_response()

    wanted: set[int] = set()
    for token in rows.replace("\n", ",").split(","):
        token = token.strip()
        if token.isdigit():
            wanted.add(int(token))
    if len(wanted) > attendee_match.MAX_FRIENDS_PER_REQUEST:
        return AttendeeFriendResult(
            event_id=event_id,
            created=0,
            attached=0,
            rejected=0,
            items=[],
            header_errors=[
                f"At most {attendee_match.MAX_FRIENDS_PER_REQUEST} friends can "
                "be created per request."
            ],
        )

    parsed, header_errors, _ignored = attendee_match.parse_and_map(file_bytes)
    if header_errors:
        return AttendeeFriendResult(
            event_id=event_id,
            created=0,
            attached=0,
            rejected=0,
            items=[],
            header_errors=header_errors,
        )

    chosen = [row for row in parsed if row["row"] in wanted]

    # Identity + idempotency for the friends leg (#538). A friend record carries
    # no Net ID or BYU ID, so create_alumni's exact-id duplicate blocker cannot
    # see one. The index resolves every chosen row in at most three batched
    # queries: this event's roster (re-posting the same file after a partial
    # success must not create a SECOND Jane Doe), the owners of every email in
    # the file (a friend anywhere is reused; an alumnus is refused), and the
    # name + employer twins of the rows that carry no email.
    index = await friend_identity.build_friend_index(session, event_id, chosen)

    items: list[AttendeeFriendItem] = []
    created = attached = rejected = skipped = reused = existing_alumni = 0

    # Batch the whole set into ONE transaction: create_alumni commits
    # internally, so its commit/refresh are temporarily neutralized (the pattern
    # import_csv.commit_import uses) and one real commit runs at the end.
    real_commit = session.commit
    real_refresh = getattr(session, "refresh", None)

    async def _noop_commit() -> None:
        await session.flush()

    async def _noop_refresh(_obj: object) -> None:
        return None

    for row in chosen:
        decision = index.decide(row)
        if decision.kind == "existing_alumnus":
            existing_alumni += 1
            # Telling the reviewer "this email belongs to alumnus N" is a
            # disclosure like the preview's candidates, so it gets the same
            # kind of record (the preview logs its own; this is the friends
            # leg's). Row counts and the id only -- never the email.
            session.add(
                AuditLog(
                    user_id=user.user_id,
                    action_type="attendee_friend_existing_alumnus",
                    entity_type="event",
                    entity_id=event_id,
                    new_value=(
                        f"row {row['row']}: email belongs to alumni "
                        f"{decision.alumni_id}; no friend created"
                    ),
                )
            )
            items.append(
                AttendeeFriendItem(
                    row=row["row"],
                    name=row["display_name"],
                    status="existing_alumnus",
                    alumni_id=decision.alumni_id,
                    is_existing_alumnus=True,
                    message=(
                        "This email belongs to an alumni record, so no friend "
                        "was created. Match the row to that alumnus instead."
                    ),
                )
            )
            continue
        if decision.kind == "on_roster" or (
            decision.kind == "reuse" and decision.alumni_id in index.attending_ids
        ):
            skipped += 1
            friend_pk = decision.alumni_id
            visible = friend_id_for(friend_pk, False)
            items.append(
                AttendeeFriendItem(
                    row=row["row"],
                    name=row["display_name"],
                    status="skipped",
                    alumni_id=friend_pk,
                    friend_id=visible,
                    message=(
                        f"{visible} is already on this event's roster; nothing "
                        "was created."
                        if visible
                        else "Someone with this name and employer is already on "
                        "this event's roster; nothing was created."
                    ),
                )
            )
            continue
        if decision.kind == "reuse" and decision.alumni_id is not None:
            friend_pk = decision.alumni_id
            visible = friend_id_for(friend_pk, False)
            session.add(
                EventAttendance(
                    event_id=event_id,
                    alumni_id=friend_pk,
                    attendance_notes=row.get("note"),
                )
            )
            session.add(
                AuditLog(
                    user_id=user.user_id,
                    action_type="add_attendee",
                    entity_type="event",
                    entity_id=event_id,
                    new_value=(
                        f"{friend_pk}: {row['display_name']} (existing friend "
                        f"{visible} linked from attendee list, matched on "
                        f"{decision.matched_on})"
                    ),
                )
            )
            index.remember(row, friend_pk)
            reused += 1
            attached += 1
            items.append(
                AttendeeFriendItem(
                    row=row["row"],
                    name=row["display_name"],
                    status="reused",
                    alumni_id=friend_pk,
                    friend_id=visible,
                    message=(
                        f"Linked existing friend {visible} (matched on "
                        f"{decision.matched_on}); nothing new was created."
                    ),
                )
            )
            continue
        async with session.begin_nested() as savepoint:
            try:
                model = AlumniCreateFull(**row["payload"])
                session.commit = _noop_commit  # type: ignore[method-assign]
                if real_refresh is not None:
                    session.refresh = _noop_refresh  # type: ignore[method-assign]
                try:
                    friend = await alumni_service.create_alumni(
                        session, model, actor_user_id=user.user_id
                    )
                finally:
                    session.commit = real_commit  # type: ignore[method-assign]
                    if real_refresh is not None:
                        session.refresh = real_refresh  # type: ignore[method-assign]
                session.add(
                    EventAttendance(
                        event_id=event_id,
                        alumni_id=friend.alumni_id,
                        attendance_notes=row.get("note"),
                    )
                )
                session.add(
                    AuditLog(
                        user_id=user.user_id,
                        action_type="add_attendee",
                        entity_type="event",
                        entity_id=event_id,
                        new_value=(
                            f"{friend.alumni_id}: {row['display_name']} "
                            "(friend created from attendee list)"
                        ),
                    )
                )
                index.remember(row, friend.alumni_id)
                created += 1
                attached += 1
                items.append(
                    AttendeeFriendItem(
                        row=row["row"],
                        name=row["display_name"],
                        status="created",
                        alumni_id=friend.alumni_id,
                        friend_id=friend_id_for(friend.alumni_id, False),
                    )
                )
            except Exception as exc:  # noqa: BLE001 - record + continue per row
                await savepoint.rollback()
                rejected += 1
                items.append(
                    AttendeeFriendItem(
                        row=row["row"],
                        name=row["display_name"],
                        status="rejected",
                        message=_friend_reject_reason(exc, row["row"]),
                    )
                )

    if attached or existing_alumni:
        await session.commit()
    return AttendeeFriendResult(
        event_id=event_id,
        created=created,
        attached=attached,
        rejected=rejected,
        skipped=skipped,
        reused=reused,
        existing_alumni=existing_alumni,
        items=items,
        header_errors=[],
    )


# --- Attendee spreadsheet import (api#693) -----------------------------------
#
# A sign-up sheet for ONE event (Fname, Lname, Company, Role, Email, Focus, UG,
# UG YR, LinkedIn, Grad, GradYR, Net ID). /preview reports every row as matched
# / ambiguous / new alum / new friend and WRITES NOTHING but its disclosure
# audit row; the confirm screen then posts every row back, edited, to /commit.
#
# Guards: /preview reads real alumni (names, years, employer) so it sits on
# events.manage, the same rung as the conference matcher's preview. /commit
# both records attendance (events.manage) and may create alumni / friend records
# (alumni.create, the friends leg's guard) so it requires BOTH.


def _empty_sheet_preview(header_errors: list[str], ignored: list[str]) -> dict:
    return {
        "columns_ok": False,
        "header_errors": header_errors,
        "ignored_columns": ignored,
        "summary": {
            "total_rows": 0,
            "matched": 0,
            "ambiguous": 0,
            "new_alumni": 0,
            "new_friend": 0,
            "already_attending": 0,
            "invalid": 0,
        },
        "rows": [],
        "warnings": [],
    }


@router.post("/{event_id}/attendees/sheet/preview", response_model=SheetPreview)
async def preview_attendee_sheet(
    event_id: IdPath,
    user: AttendeeSheetPreviewRateLimit,
    session: SessionDep,
    file: Annotated[UploadFile, File()],
) -> dict | JSONResponse:
    """Confirm-screen report for an attendee spreadsheet (NO alumni or
    attendance writes). Same 4 MB / 2,000-row limits as the conference matcher.
    Audited as a disclosure: row counts plus the ids of every record surfaced
    as a candidate, never the file's contents. 404 if the event is unknown.
    10 calls per user per 10 minutes (``ATTENDEE_SHEET_PREVIEW_LIMITER``)."""
    event = await session.get(Event, event_id)
    if event is None:
        raise NotFoundError(f"Event {event_id} not found.")
    file_bytes = await _read_capped_attendees(file)
    if file_bytes is None:
        return _attendee_too_large_response()
    rows, header_errors, ignored = attendee_sheet.parse_sheet(file_bytes)
    if header_errors:
        return _empty_sheet_preview(header_errors, ignored)
    report = await attendee_sheet.preview(session, event_id, rows)
    report["ignored_columns"] = ignored
    disclosed: list[int] = report.pop("_disclosed_alumni_ids", [])
    summary = report["summary"]
    session.add(
        AuditLog(
            user_id=user.user_id,
            action_type="attendee_sheet_preview",
            entity_type="event",
            entity_id=event_id,
            new_value=(
                f"rows={summary['total_rows']}; matched={summary['matched']}; "
                f"ambiguous={summary['ambiguous']}; "
                f"new_alumni={summary['new_alumni']}; "
                f"new_friend={summary['new_friend']}; "
                f"already_attending={summary['already_attending']}; "
                f"disclosed={len(disclosed)}; "
                f"alumni_ids={','.join(str(i) for i in disclosed)}"
            ),
        )
    )
    await session.commit()
    return report


def _sheet_person_key(row) -> tuple:
    return (
        attendee_match._norm_name(row.first_name),
        attendee_match._norm_name(row.last_name),
        row.ug_year,
        row.grad_year,
    )


def _sheet_create_model(row, is_alumni: bool) -> tuple[AlumniCreateFull, str | None]:
    """Validate a new record. A LinkedIn link the alumni schema refuses (not a
    linkedin.com URL) is dropped with a note rather than failing the row."""
    payload = attendee_sheet.new_record_payload(row, is_alumni=is_alumni)
    try:
        return AlumniCreateFull(**payload), None
    except ValidationError as exc:
        bad = {str(loc) for err in exc.errors() for loc in err.get("loc", ())}
        if "linkedin_url" not in bad:
            raise
    payload.pop("linkedin_url", None)
    return AlumniCreateFull(**payload), "LinkedIn was not a linkedin.com link and was left blank."


@router.post(
    "/{event_id}/attendees/sheet/commit", response_model=SheetCommitResult
)
async def commit_attendee_sheet(
    event_id: IdPath,
    payload: SheetCommitRequest,
    # alumni.create first, so a caller refused there never spends the budget.
    _creator: RequireAlumniCreate,
    user: AttendeeSheetCommitRateLimit,
    session: SessionDep,
) -> SheetCommitResult:
    """Save the confirmed spreadsheet rows (api#693).

    Each row carries the reviewer's choice:

    * ``match`` + ``alumni_id`` — record attendance for that record (re-checked:
      must exist and not be archived; ``not_found`` otherwise).
    * ``new_alumni`` / ``new_friend`` — create the record from the row's name,
      Net ID, LinkedIn, years, email, company and role through the shared
      ``create_alumni`` path (cleaning, duplicate blocking and audit logging
      fire exactly as for a manual create), then record attendance.
    * ``skip`` — nothing.

    Idempotent per (event, record): someone already on the roster is reported
    ``already_attending``. One transaction, with a savepoint per new record so
    a refused row never takes the rest down. At most
    ``MAX_NEW_RECORDS_PER_COMMIT`` new records per call, and 10 calls per user
    per 10 minutes (``ATTENDEE_SHEET_COMMIT_LIMITER``). 404 if the event is
    unknown."""
    event = await session.get(Event, event_id)
    if event is None:
        raise NotFoundError(f"Event {event_id} not found.")

    rows = payload.rows
    new_rows = [r for r in rows if r.action in ("new_alumni", "new_friend")]
    if len(new_rows) > attendee_sheet.MAX_NEW_RECORDS_PER_COMMIT:
        raise InvalidRequestError(
            f"At most {attendee_sheet.MAX_NEW_RECORDS_PER_COMMIT} new people can be "
            "created at once. Split the file."
        )

    roster: set[int] = set(
        (
            await session.execute(
                select(EventAttendance.alumni_id).where(
                    EventAttendance.event_id == event_id
                )
            )
        )
        .scalars()
        .all()
    )
    match_ids = sorted({r.alumni_id for r in rows if r.action == "match" and r.alumni_id})
    records: dict[int, Alumni] = {}
    if match_ids:
        found = (
            await session.execute(select(Alumni).where(Alumni.alumni_id.in_(match_ids)))
        ).scalars().all()
        records = {a.alumni_id: a for a in found}

    items: list[SheetCommitItem] = []
    counts = dict.fromkeys(
        (
            "added",
            "created_alumni",
            "created_friends",
            "already_attending",
            "skipped",
            "not_found",
            "rejected",
        ),
        0,
    )
    created_people: dict[tuple, int] = {}
    wrote = False

    real_commit = session.commit
    real_refresh = getattr(session, "refresh", None)

    async def _noop_commit() -> None:
        await session.flush()

    async def _noop_refresh(_obj: object) -> None:
        return None

    def _attend(alumni_id: int, name: str, how: str) -> None:
        session.add(EventAttendance(event_id=event_id, alumni_id=alumni_id))
        session.add(
            AuditLog(
                user_id=user.user_id,
                action_type="add_attendee",
                entity_type="event",
                entity_id=event_id,
                new_value=f"{alumni_id}: {name} ({how})",
            )
        )
        roster.add(alumni_id)

    for row in rows:
        if row.action == "skip":
            counts["skipped"] += 1
            items.append(SheetCommitItem(row=row.row, status="skipped"))
            continue

        if row.action == "match":
            alumni = records.get(row.alumni_id)  # type: ignore[arg-type]
            if alumni is None or alumni.archived:
                counts["not_found"] += 1
                items.append(
                    SheetCommitItem(
                        row=row.row,
                        status="not_found",
                        alumni_id=row.alumni_id,
                        message="That record no longer exists. Re-run the preview.",
                    )
                )
                continue
            name = _attendee_name(alumni)
            visible = friend_id_for(alumni.alumni_id, alumni.is_alumni)
            if alumni.alumni_id in roster:
                counts["already_attending"] += 1
                items.append(
                    SheetCommitItem(
                        row=row.row,
                        status="already_attending",
                        alumni_id=alumni.alumni_id,
                        friend_id=visible,
                        name=name,
                        message="Already on this event's roster.",
                    )
                )
                continue
            _attend(alumni.alumni_id, name, "spreadsheet match")
            wrote = True
            counts["added"] += 1
            items.append(
                SheetCommitItem(
                    row=row.row,
                    status="added",
                    alumni_id=alumni.alumni_id,
                    friend_id=visible,
                    name=name,
                )
            )
            continue

        # new_alumni / new_friend
        is_alumni = row.action == "new_alumni"
        display = f"{row.first_name} {row.last_name}"
        key = _sheet_person_key(row)
        if key in created_people:
            counts["already_attending"] += 1
            items.append(
                SheetCommitItem(
                    row=row.row,
                    status="already_attending",
                    alumni_id=created_people[key],
                    name=display,
                    message="Same person as an earlier row; saved once.",
                )
            )
            continue
        async with session.begin_nested() as savepoint:
            try:
                model, note = _sheet_create_model(row, is_alumni)
                session.commit = _noop_commit  # type: ignore[method-assign]
                if real_refresh is not None:
                    session.refresh = _noop_refresh  # type: ignore[method-assign]
                try:
                    record = await alumni_service.create_alumni(
                        session, model, actor_user_id=user.user_id
                    )
                finally:
                    session.commit = real_commit  # type: ignore[method-assign]
                    if real_refresh is not None:
                        session.refresh = real_refresh  # type: ignore[method-assign]
                _attend(
                    record.alumni_id,
                    display,
                    f"{'alum' if is_alumni else 'friend'} created from attendee spreadsheet",
                )
                wrote = True
                created_people[key] = record.alumni_id
                counts["created_alumni" if is_alumni else "created_friends"] += 1
                items.append(
                    SheetCommitItem(
                        row=row.row,
                        status="created_alumni" if is_alumni else "created_friend",
                        alumni_id=record.alumni_id,
                        friend_id=friend_id_for(record.alumni_id, is_alumni),
                        name=display,
                        message=note,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - record + continue per row
                await savepoint.rollback()
                counts["rejected"] += 1
                items.append(
                    SheetCommitItem(
                        row=row.row,
                        status="rejected",
                        name=display,
                        message=_friend_reject_reason(exc, row.row),
                    )
                )

    if wrote:
        await session.commit()
    return SheetCommitResult(event_id=event_id, items=items, **counts)


def _friend_reject_reason(exc: Exception, row_num: int) -> str:
    """A SAFE reject reason for a failed friend create.

    Domain errors carry client-safe messages; anything else may leak internal /
    SQL detail, so it is logged server-side and reported class-only. Mirrors
    ``import_csv._classify_reject``."""
    if isinstance(exc, (ConflictError, NotFoundError)):
        return str(exc) or exc.__class__.__name__
    if isinstance(exc, ValidationError):
        return "The row could not be validated."
    log.exception("Unexpected error creating friend from row %s", row_num)
    return f"Unexpected error ({exc.__class__.__name__})"
