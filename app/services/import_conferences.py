"""Conference attendance imports (api#741, api#742).

Two uploads under Manage -> Import CSV, both built on the existing ``events`` /
``event_attendance`` tables (no new schema):

* **Conference (alumni)** — api#741. Exactly four columns: Net ID, First name,
  Last name, Conference. ``Conference`` is ONE column with the year inside the
  name ("2026 Real Estate Conference"); there is no date column.
* **Conference Friends** — api#742. Every friend-template column (the same
  curated set the Friends CSV import uses) plus ``Conference``. Rows carry no
  ID.

Shared rules
------------
* Rows with the same Conference value (trimmed, inner whitespace collapsed,
  case-insensitive) are ONE Event. An existing event with that exact name is
  REUSED (the oldest one if several share it); otherwise a new event is created
  with ``event_type = "Conference"`` and no date.
* Each matched person becomes an attendee of that event. One person may appear
  on several rows (several conferences) and every one imports. The schema keeps
  ONE attendance per (event, person) (``uq_event_attendance``), so a second row
  for the same person AND the same conference in one file is reported
  ``duplicate`` and a person already on that event's roster is reported
  ``already_attending`` — never an error, so re-posting a file is idempotent.
* Like the single-event attendee import (``import_events``), DNC / deceased
  people are recorded as attendees: attendance is history, and the outreach
  surfaces (attendee export, Outreach lists) already blank or drop them.

Alumni import (api#741)
-----------------------
Matched on Net ID only (active records). A Net ID that matches but whose name
clearly belongs to someone else (``import_csv.names_clearly_differ`` — the
alumni upload guard from api#734, with its nickname tolerance: matching last
names never flag) is ``name_mismatch`` and is SKIPPED on commit unless the
row's number is in ``apply_anyway_rows``. The flag is recomputed on the server
at commit time, so the client can only ask to override, never hide one. A Net
ID that matches nobody is ``unknown_net_id`` and skipped.

Friends import (api#742)
------------------------
Required per row: first name, last name, at least one contact method (personal
email, work email, phone or LinkedIn URL) and a Conference. A row is the SAME
friend as an existing one (``is_alumni = false``, not archived) when the full
name matches (first name may match the stored first OR preferred first name)
AND an email, the phone or the LinkedIn URL matches; otherwise a new friend is created through
the shared ``create_alumni`` path. A row whose email belongs to a real ALUMNUS
is never turned into a friend (``existing_alumnus``, the #538 guard). Two rows
in one file for the same new person create ONE friend.
"""

from __future__ import annotations

import csv
import io
import logging
import re
from collections.abc import Iterable

from pydantic import ValidationError
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError
from app.core.friend_id import friend_id_for
from app.models.alumni import Alumni
from app.models.audit import AuditLog
from app.models.contact import AlumniContactInfo
from app.models.event import Event, EventAttendance
from app.repositories.net_id import normalize_net_id
from app.schemas.alumni import AlumniCreateFull
from app.services import alumni as alumni_service
from app.services import import_csv
from app.services.attendee_match import _norm_col, _norm_email, _norm_name
from app.services.friend_identity import id_chunks, load_friend_ids_by_surname
from app.services.import_csv import unreadable_csv_message

log = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 4 * 1024 * 1024  # 4 MiB, below Vercel's ~4.5 MB body cap
MAX_ALUMNI_ROWS = 5000
# Friends go through create_alumni one by one, so the cap is the friends CSV
# import's own.
MAX_FRIEND_ROWS = import_csv.MAX_IMPORT_ROWS
_CONFERENCE_MAX = 255  # events.event_name is varchar(255)
_LOOKUP_LIMIT = 20000

CONFERENCE_EVENT_TYPE = "Conference"

COL_NET_ID = "Net ID"
COL_FIRST = "First name"
COL_LAST = "Last name"
COL_CONFERENCE = "Conference"

ALUMNI_HEADERS: list[str] = [COL_NET_ID, COL_FIRST, COL_LAST, COL_CONFERENCE]
ALUMNI_EXAMPLE_ROWS: list[list[str]] = [
    ["jdoe1", "Jane", "Doe", "2026 Real Estate Conference"],
    ["jdoe1", "Jane", "Doe", "2026 Women in Finance Conference"],
    ["msmith2", "Mark", "Smith", "2026 Real Estate Conference"],
]

# The friend template is the Friends CSV import's curated column set, then
# Conference. Its own spelling of the last-name header is "Last Name".
FRIEND_HEADERS: list[str] = [*import_csv.FRIEND_EXPECTED_HEADERS, COL_CONFERENCE]
_FRIEND_FIRST = "First name"
_FRIEND_LAST = "Last Name"
_FRIEND_REQUIRED_HEADERS: tuple[str, ...] = (_FRIEND_FIRST, _FRIEND_LAST, COL_CONFERENCE)
_FRIEND_MAPPING = import_csv._FRIEND_MAPPING
FRIEND_EXAMPLE_ROWS: list[dict[str, str]] = [
    {
        "First name": "Pat",
        "Last Name": "Example",
        "Personal Email": "pat.example@example.org",
        "Current employer": "Example Capital",
        "Current title": "Associate",
        COL_CONFERENCE: "2026 Real Estate Conference",
    },
    {
        "First name": "Robin",
        "Last Name": "Sample",
        "Phone #": "801-555-0100",
        "LinkedIn URL": "https://www.linkedin.com/in/robin-sample",
        COL_CONFERENCE: "2026 Real Estate Conference",
    },
]


# --- Shared helpers ----------------------------------------------------------


def clean_conference(raw: str | None) -> str:
    """Trim and collapse inner whitespace: the stored event name."""
    return " ".join((raw or "").split())


def conference_key(name: str) -> str:
    """Grouping key: the cleaned name, case-insensitive."""
    return clean_conference(name).lower()


def _decode(file_bytes: bytes) -> str | None:
    try:
        return file_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None


_UNREADABLE = (
    "The file could not be read. Re-save it as CSV UTF-8 from Excel "
    "(Save As → 'CSV UTF-8 (Comma delimited)') and re-upload."
)


def _read_header(
    file_bytes: bytes, expected: list[str], required: Iterable[str]
) -> tuple[csv.reader | None, list[str], list[str], list[str]]:
    """Open the CSV and judge its header row.

    Returns ``(reader, headers, header_errors, ignored_columns)``. Headers that
    differ from a template column only by case / spacing / dash style are folded
    onto it. Unknown columns are IGNORED and reported; a missing REQUIRED column
    or a duplicated column is an error."""
    text = _decode(file_bytes)
    if text is None:
        return None, [], [_UNREADABLE], []
    reader = csv.reader(io.StringIO(text))
    try:
        header_row = next(reader)
    except StopIteration:
        return None, [], ["The file is empty."], []
    except csv.Error:
        return None, [], [unreadable_csv_message(reader.line_num)], []
    headers = [
        import_csv._match_known_header(h.strip(), expected) for h in header_row
    ]
    errors: list[str] = []
    for dup in sorted({h for h in headers if h and headers.count(h) > 1}):
        errors.append(f"Duplicate column: {dup!r}.")
    for need in required:
        if need not in headers:
            errors.append(f"Missing required column: {need!r}.")
    if len(headers) == 1 and (
        headers[0].count(";") >= 2 or headers[0].count("\t") >= 2
    ):
        errors.append(
            "This looks like a semicolon- or tab-delimited file. Re-save it as "
            "a comma-delimited CSV and try again."
        )
    known = set(expected)
    ignored = [h for h in headers if h and h not in known]
    return reader, headers, errors, ignored


def _iter_rows(reader, max_rows: int) -> tuple[list[tuple[int, list[str]]], list[str]]:
    out: list[tuple[int, list[str]]] = []
    try:
        for offset, raw in enumerate(reader, start=2):
            if not any(cell.strip() for cell in raw):
                continue
            if len(out) >= max_rows:
                return [], [
                    f"File exceeds the {max_rows:,}-row import limit. Split into "
                    "smaller batches."
                ]
            out.append((offset, raw))
    except csv.Error:
        return [], [unreadable_csv_message(reader.line_num)]
    return out, []


def _cell(headers: list[str], raw: list[str], header: str) -> str:
    try:
        col = headers.index(header)
    except ValueError:
        return ""
    if col >= len(raw):
        return ""
    return (raw[col] or "").strip()


def _conference_error(conference: str) -> str | None:
    if not conference:
        return f"{COL_CONFERENCE}: required."
    if len(conference) > _CONFERENCE_MAX:
        return f"{COL_CONFERENCE}: at most {_CONFERENCE_MAX} characters."
    return None


def _template(headers: list[str], rows: list[list[str]]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(headers)
    for row in rows:
        writer.writerow(row)
    return buffer.getvalue()


def build_alumni_template_csv() -> str:
    """The 4-column Conference template (api#741) with example rows: one
    person on two conferences, and two people on one."""
    return _template(ALUMNI_HEADERS, ALUMNI_EXAMPLE_ROWS)


def build_friend_template_csv() -> str:
    """Every friend column plus Conference (api#742), with two example rows."""
    rows = [[example.get(h, "") for h in FRIEND_HEADERS] for example in FRIEND_EXAMPLE_ROWS]
    return _template(FRIEND_HEADERS, rows)


# --- DB lookups (batched; patched out in the unit tests) ---------------------


async def load_events_by_name(
    session: AsyncSession, keys: Iterable[str]
) -> dict[str, tuple[int, str]]:
    """conference key -> (event_id, event_name) for existing events with that
    exact name (case-insensitive, trimmed). The OLDEST event wins."""
    wanted = sorted({k for k in keys if k})
    if not wanted:
        return {}
    rows = (
        await session.execute(
            select(Event.event_id, Event.event_name)
            .where(_norm_col(Event.event_name).in_(wanted))
            .order_by(Event.event_id.asc())
            .limit(_LOOKUP_LIMIT)
        )
    ).all()
    found: dict[str, tuple[int, str]] = {}
    for event_id, name in rows:
        found.setdefault(conference_key(name or ""), (event_id, name))
    return found


async def load_attendance(
    session: AsyncSession, event_ids: Iterable[int], alumni_ids: Iterable[int]
) -> set[tuple[int, int]]:
    """Existing ``(event_id, alumni_id)`` attendance pairs among the given ids."""
    events = sorted(set(event_ids))
    people = sorted(set(alumni_ids))
    if not events or not people:
        return set()
    rows = (
        await session.execute(
            select(EventAttendance.event_id, EventAttendance.alumni_id).where(
                EventAttendance.event_id.in_(events),
                EventAttendance.alumni_id.in_(people),
            )
        )
    ).all()
    return {(e, a) for e, a in rows}


async def load_alumni_by_net_id(
    session: AsyncSession, net_ids: Iterable[str]
) -> dict[str, dict]:
    """normalized Net ID -> {alumni_id, first_name, preferred_first_name,
    last_name} for ACTIVE records (archived ones never match)."""
    keys = sorted({normalize_net_id(n) for n in net_ids} - {""})
    if not keys:
        return {}
    rows = (
        await session.execute(
            select(
                Alumni.alumni_id,
                Alumni.net_id,
                Alumni.first_name,
                Alumni.preferred_first_name,
                Alumni.last_name,
            ).where(
                Alumni.archived.is_(False),
                Alumni.net_id.isnot(None),
                _norm_col(Alumni.net_id).in_(keys),
            )
        )
    ).all()
    found: dict[str, dict] = {}
    for alumni_id, net_id, first, preferred, last in rows:
        found.setdefault(
            normalize_net_id(net_id),
            {
                "alumni_id": alumni_id,
                "first_name": first,
                "preferred_first_name": preferred,
                "last_name": last,
            },
        )
    return found


async def load_friend_candidates(
    session: AsyncSession, last_names: Iterable[str]
) -> list[dict]:
    """Live FRIEND records (``is_alumni = false``) whose surname matches one of
    the file's, with the contact fields the identity rule compares.

    Surnames are compared in Python, normalised the same way on both sides
    (``friend_identity.load_friend_ids_by_surname``): raw SQL equality never
    finds a stored "O'Brien" or "Nuñez", and a missed friend is created twice.
    No row limit, for the same reason."""
    friend_ids = await load_friend_ids_by_surname(session, last_names)
    rows: list = []
    for ids in id_chunks(friend_ids):
        rows.extend(
            (
                await session.execute(
                    select(
                        Alumni.alumni_id,
                        Alumni.first_name,
                        Alumni.preferred_first_name,
                        Alumni.last_name,
                        AlumniContactInfo.personal_email,
                        AlumniContactInfo.work_email,
                        AlumniContactInfo.phone,
                        Alumni.linkedin_url,
                    )
                    .outerjoin(
                        AlumniContactInfo, AlumniContactInfo.alumni_id == Alumni.alumni_id
                    )
                    .where(
                        Alumni.archived.is_(False),
                        Alumni.is_alumni.is_(False),
                        Alumni.alumni_id.in_(ids),
                    )
                    .order_by(Alumni.alumni_id.asc())
                )
            ).all()
        )
    return [
        {
            "alumni_id": alumni_id,
            "first_name": first,
            "preferred_first_name": preferred,
            "last_name": last,
            "emails": {e for e in (_norm_email(personal), _norm_email(work)) if e},
            "phone_key": import_csv._phone_key(phone or ""),
            "linkedin_key": _linkedin_key(linkedin),
        }
        for alumni_id, first, preferred, last, personal, work, phone, linkedin in rows
    ]


async def load_alumni_email_owners(
    session: AsyncSession, emails: Iterable[str]
) -> dict[str, int]:
    """normalized email -> the live ALUMNUS (``is_alumni = true``) carrying it."""
    wanted = sorted({e for e in emails if e})
    if not wanted:
        return {}
    rows = (
        await session.execute(
            select(
                Alumni.alumni_id,
                AlumniContactInfo.personal_email,
                AlumniContactInfo.work_email,
            )
            .join(AlumniContactInfo, AlumniContactInfo.alumni_id == Alumni.alumni_id)
            .where(
                Alumni.archived.is_(False),
                Alumni.is_alumni.is_(True),
                or_(
                    _norm_col(AlumniContactInfo.personal_email).in_(wanted),
                    _norm_col(AlumniContactInfo.work_email).in_(wanted),
                ),
            )
            .order_by(Alumni.alumni_id.asc())
            .limit(_LOOKUP_LIMIT)
        )
    ).all()
    owners: dict[str, int] = {}
    for alumni_id, personal, work in rows:
        for raw in (personal, work):
            email = _norm_email(raw)
            if email and email in wanted:
                owners.setdefault(email, alumni_id)
    return owners


# --- Conference groups (preview + result) ------------------------------------


def _conference_groups(
    rows: list[dict], events: dict[str, tuple[int, str]], writable: set[str]
) -> list[dict]:
    """One entry per distinct conference in the file, in first-seen order.
    ``attendees`` counts the rows that will be ADDED to it."""
    order: list[str] = []
    names: dict[str, str] = {}
    counts: dict[str, int] = {}
    for r in rows:
        key = r.get("conference_key")
        if not key:
            continue
        if key not in names:
            order.append(key)
            names[key] = r["conference"]
            counts[key] = 0
        if r.get("status") in writable:
            counts[key] += 1
    groups = []
    for key in order:
        existing = events.get(key)
        groups.append(
            {
                "conference": existing[1] if existing else names[key],
                "event_id": existing[0] if existing else None,
                "event_exists": existing is not None,
                "attendees": counts[key],
            }
        )
    return groups


async def _create_event(
    session: AsyncSession, name: str, actor_user_id: int | None
) -> int:
    event = Event(
        event_name=name,
        event_type=CONFERENCE_EVENT_TYPE,
        logged_by_user_id=actor_user_id,
    )
    session.add(event)
    await session.flush()
    session.add(
        AuditLog(
            user_id=actor_user_id,
            action_type="create",
            entity_type="event",
            entity_id=event.event_id,
            new_value="conference_import",
        )
    )
    return event.event_id


# --- Alumni import (api#741) -------------------------------------------------


def parse_alumni(
    file_bytes: bytes, max_rows: int = MAX_ALUMNI_ROWS
) -> tuple[list[dict], list[str], list[str]]:
    """Parse the 4-column Conference CSV. Returns ``(rows, header_errors,
    ignored_columns)``; each row is ``{"row", "net_id", "first_name",
    "last_name", "conference", "conference_key", "error"}``."""
    reader, headers, errors, ignored = _read_header(
        file_bytes, ALUMNI_HEADERS, ALUMNI_HEADERS
    )
    if errors or reader is None:
        return [], errors, ignored
    raw_rows, errors = _iter_rows(reader, max_rows)
    if errors:
        return [], errors, ignored
    rows: list[dict] = []
    for offset, raw in raw_rows:
        net_id = _cell(headers, raw, COL_NET_ID)
        conference = clean_conference(_cell(headers, raw, COL_CONFERENCE))
        problems = []
        if not net_id:
            problems.append(f"{COL_NET_ID}: required.")
        conf_error = _conference_error(conference)
        if conf_error:
            problems.append(conf_error)
        rows.append(
            {
                "row": offset,
                "net_id": net_id,
                "first_name": _cell(headers, raw, COL_FIRST) or None,
                "last_name": _cell(headers, raw, COL_LAST) or None,
                "conference": conference,
                "conference_key": conference_key(conference) if not conf_error else "",
                "error": " ".join(problems) or None,
            }
        )
    return rows, [], ignored


def _names_mismatch(row: dict, alumnus: dict) -> bool:
    """The api#734 rule, also tolerating the stored PREFERRED first name."""
    first, last = row.get("first_name"), row.get("last_name")
    if not import_csv.names_clearly_differ(
        first, last, alumnus["first_name"], alumnus["last_name"]
    ):
        return False
    preferred = alumnus.get("preferred_first_name")
    if preferred and not import_csv.names_clearly_differ(
        first, last, preferred, alumnus["last_name"]
    ):
        return False
    return True


def _display(first: object, last: object) -> str:
    return import_csv._full_name(first, last)


async def evaluate_alumni(session: AsyncSession, rows: list[dict]) -> dict:
    """Dry-run report for the Conference import. NO writes.

    Row ``status``: ``ready`` (will be added), ``name_mismatch`` (Net ID found,
    name differs — skipped unless "Apply anyway"), ``unknown_net_id``,
    ``already_attending`` (on that event's roster already), ``duplicate``
    (same person + same conference earlier in this file) or ``error``."""
    alumni = await load_alumni_by_net_id(
        session, [r["net_id"] for r in rows if not r["error"]]
    )
    events = await load_events_by_name(
        session, [r["conference_key"] for r in rows if not r["error"]]
    )
    attending = await load_attendance(
        session,
        [e for e, _ in events.values()],
        [a["alumni_id"] for a in alumni.values()],
    )

    report_rows: list[dict] = []
    seen: set[tuple[str, int]] = set()
    for r in rows:
        out = {
            "row": r["row"],
            "net_id": r["net_id"] or None,
            "first_name": r["first_name"],
            "last_name": r["last_name"],
            "conference": r["conference"],
            "conference_key": r["conference_key"],
            "status": "ready",
            "alumni_id": None,
            "file_name": _display(r["first_name"], r["last_name"]) or None,
            "database_name": None,
            "message": None,
        }
        report_rows.append(out)
        if r["error"]:
            out.update(status="error", message=r["error"])
            continue
        alumnus = alumni.get(normalize_net_id(r["net_id"]))
        if alumnus is None:
            out.update(
                status="unknown_net_id",
                message=f"No active alumni record has Net ID {r['net_id']!r}; skipped.",
            )
            continue
        alumni_id = alumnus["alumni_id"]
        out["alumni_id"] = alumni_id
        out["database_name"] = (
            _display(alumnus["first_name"], alumnus["last_name"]) or "(no name on file)"
        )
        key = (r["conference_key"], alumni_id)
        if key in seen:
            out.update(
                status="duplicate",
                message="This person is already listed for this conference earlier in the file.",
            )
            continue
        seen.add(key)
        event = events.get(r["conference_key"])
        if event is not None and (event[0], alumni_id) in attending:
            out.update(
                status="already_attending",
                message="Already an attendee of this conference.",
            )
            continue
        if _names_mismatch(r, alumnus):
            out.update(
                status="name_mismatch",
                message=(
                    f"Name doesn't match: file says {out['file_name'] or '(blank)'}, "
                    f"database has {out['database_name']}."
                ),
            )

    counts = {
        s: sum(1 for o in report_rows if o["status"] == s)
        for s in (
            "ready", "name_mismatch", "unknown_net_id", "already_attending", "duplicate", "error"
        )
    }
    groups = _conference_groups(report_rows, events, {"ready"})
    return {
        "columns_ok": True,
        "header_errors": [],
        "ignored_columns": [],
        "summary": {
            "total_rows": len(rows),
            "ready": counts["ready"],
            "name_mismatches": counts["name_mismatch"],
            "unknown_net_ids": counts["unknown_net_id"],
            "already_attending": counts["already_attending"],
            "duplicates": counts["duplicate"],
            "errors": counts["error"],
            "conferences": len(groups),
            "new_conferences": sum(1 for g in groups if not g["event_exists"]),
        },
        "conferences": groups,
        "rows": report_rows,
        "_events": events,
    }


async def commit_alumni(
    session: AsyncSession,
    rows: list[dict],
    actor_user_id: int | None = None,
    *,
    apply_anyway_rows: set[int] | frozenset[int] = frozenset(),
) -> dict:
    """Re-evaluate (never trust the client's preview) and write every ``ready``
    row — plus each ``name_mismatch`` row whose number is in
    *apply_anyway_rows* — in ONE transaction under a SAVEPOINT. Conference
    events are created on first use. Audits each new event
    (``event``/``create``, ``conference_import``) and each attendee
    (``event``/``add_attendee``), like the single-event import."""
    report = await evaluate_alumni(session, rows)
    events: dict[str, tuple[int, str]] = dict(report["_events"])
    created_events: dict[str, int] = {}
    items: list[dict] = []
    added = added_anyway = 0
    skipped = dict.fromkeys(
        ("name_mismatch", "unknown_net_id", "already_attending", "duplicate", "error"), 0
    )

    to_write: list[dict] = []
    for r in report["rows"]:
        status = r["status"]
        if status == "ready" or (status == "name_mismatch" and r["row"] in apply_anyway_rows):
            to_write.append(r)
            continue
        skipped[status] += 1
        out_status = "skipped_name_mismatch" if status == "name_mismatch" else status
        message = r["message"]
        if status == "name_mismatch":
            message = f"Skipped: {r['message']} Tick \"Apply anyway\" to add it."
        items.append(_alumni_item(r, out_status, None, message))

    if to_write:
        async with session.begin_nested() as savepoint:
            try:
                for r in to_write:
                    key = r["conference_key"]
                    if key not in events:
                        event_id = await _create_event(session, r["conference"], actor_user_id)
                        events[key] = (event_id, r["conference"])
                        created_events[key] = event_id
                    event_id = events[key][0]
                    anyway = r["status"] == "name_mismatch"
                    session.add(EventAttendance(event_id=event_id, alumni_id=r["alumni_id"]))
                    session.add(
                        AuditLog(
                            user_id=actor_user_id,
                            action_type="add_attendee",
                            entity_type="event",
                            entity_id=event_id,
                            new_value=(
                                f"{r['alumni_id']}: {r['database_name']} (conference import"
                                + (
                                    f"; name mismatch applied anyway, file said {r['file_name']}"
                                    if anyway
                                    else ""
                                )
                                + ")"
                            ),
                        )
                    )
                    if anyway:
                        added_anyway += 1
                    else:
                        added += 1
                    items.append(
                        _alumni_item(r, "added_anyway" if anyway else "added", event_id, None)
                    )
                await session.flush()
            except Exception as exc:  # noqa: BLE001 - report, write nothing
                await savepoint.rollback()
                log.exception("Conference import failed")
                return _alumni_failure(f"Unexpected error ({exc.__class__.__name__}).")
        await session.commit()

    items.sort(key=lambda i: i["row"])
    return {
        "imported": True,
        "error": None,
        "added": added + added_anyway,
        "added_anyway": added_anyway,
        "skipped_name_mismatch": skipped["name_mismatch"],
        "unknown_net_ids": skipped["unknown_net_id"],
        "already_attending": skipped["already_attending"],
        "duplicates": skipped["duplicate"],
        "errors": skipped["error"],
        "events_created": len(created_events),
        "events": _result_events(events, created_events, to_write),
        "items": items,
        "header_errors": [],
    }


def _alumni_item(r: dict, status: str, event_id: int | None, message: str | None) -> dict:
    return {
        "row": r["row"],
        "net_id": r["net_id"],
        "name": r["database_name"] or r["file_name"],
        "conference": r["conference"],
        "status": status,
        "alumni_id": r["alumni_id"],
        "event_id": event_id,
        "message": message,
    }


def _result_events(
    events: dict[str, tuple[int, str]], created: dict[str, int], written: list[dict]
) -> list[dict]:
    counts: dict[str, int] = {}
    for r in written:
        counts[r["conference_key"]] = counts.get(r["conference_key"], 0) + 1
    return [
        {
            "event_id": events[key][0],
            "event_name": events[key][1],
            "created": key in created,
            "attendees_added": count,
        }
        for key, count in counts.items()
        if key in events
    ]


def _alumni_failure(error: str) -> dict:
    return {
        "imported": False,
        "error": error,
        "added": 0,
        "added_anyway": 0,
        "skipped_name_mismatch": 0,
        "unknown_net_ids": 0,
        "already_attending": 0,
        "duplicates": 0,
        "errors": 0,
        "events_created": 0,
        "events": [],
        "items": [],
        "header_errors": [],
    }


# --- Friends import (api#742) ------------------------------------------------


_CONTACT_FIELDS = ("personal_email", "work_email", "phone")


def parse_friends(
    file_bytes: bytes, max_rows: int = MAX_FRIEND_ROWS
) -> tuple[list[dict], list[str], list[str]]:
    """Parse the Conference Friends CSV. Template columns that are absent are
    simply blank; unknown columns are ignored and reported. Each row is
    ``{"row", "name", "first_name", "last_name", "email", "phone",
    "linkedin_url", "emails", "phone_key", "conference", "conference_key",
    "payload", "error"}``."""
    reader, headers, errors, ignored = _read_header(
        file_bytes, FRIEND_HEADERS, _FRIEND_REQUIRED_HEADERS
    )
    if errors or reader is None:
        return [], errors, ignored
    raw_rows, errors = _iter_rows(reader, max_rows)
    if errors:
        return [], errors, ignored
    rows: list[dict] = []
    for offset, raw in raw_rows:
        mapped = import_csv._map_row(offset, headers, raw, _FRIEND_MAPPING, friend=True)
        payload = mapped["payload"]
        contact = payload.get("contact") or {}
        first = (payload.get("first_name") or "").strip()
        last = (payload.get("last_name") or "").strip()
        conference = clean_conference(_cell(headers, raw, COL_CONFERENCE))
        problems: list[str] = []
        if mapped["error"]:
            problems.append(mapped["error"])
        if not first or not last:
            problems.append("First name and last name are required.")
        has_contact = any(contact.get(f) for f in _CONTACT_FIELDS) or bool(
            payload.get("linkedin_url")
        )
        if not has_contact:
            problems.append(
                "At least one contact method is required: email, phone or LinkedIn."
            )
        conf_error = _conference_error(conference)
        if conf_error:
            problems.append(conf_error)
        if not problems:
            try:
                AlumniCreateFull(**payload)
            except ValidationError as exc:
                problems.append(import_csv._format_validation_error(exc))
        emails = [
            e
            for e in (
                _norm_email(contact.get("personal_email")),
                _norm_email(contact.get("work_email")),
            )
            if e
        ]
        rows.append(
            {
                "row": offset,
                "name": _display(first, last) or "(unnamed)",
                "first_name": first or None,
                "last_name": last or None,
                "email": contact.get("personal_email") or contact.get("work_email"),
                "phone": contact.get("phone"),
                "linkedin_url": payload.get("linkedin_url"),
                "emails": emails,
                "phone_key": import_csv._phone_key(str(contact.get("phone") or "")),
                "linkedin_key": _linkedin_key(payload.get("linkedin_url")),
                "conference": conference,
                "conference_key": conference_key(conference) if not conf_error else "",
                "payload": payload,
                "error": " ".join(problems) or None,
            }
        )
    return rows, [], ignored


def _linkedin_key(url: object) -> str:
    """A LinkedIn URL reduced to compare equal across http/https, www, case,
    query strings and a trailing slash. Empty when there is no URL."""
    text = str(url or "").strip().lower()
    if not text:
        return ""
    text = re.sub(r"^[a-z]+://", "", text)
    text = re.sub(r"^www\.", "", text)
    text = re.split(r"[?#]", text, maxsplit=1)[0]
    return text.rstrip("/")


def _surname_form(value: object) -> str:
    """The whole surname, folded for the identity rule: accents, case,
    punctuation and spacing ignored ("O'Brien" = "OBrien"). Suffixes are KEPT:
    a father and son can share a phone, and "Smith Jr." is not "Smith"."""
    return _norm_name(value).replace(" ", "")


def _same_person(
    row: dict,
    first_keys: set[str],
    last_key: str,
    emails: set[str],
    phone_key: str,
    linkedin_key: str = "",
) -> bool:
    """Full name + (a shared email OR the same phone OR the same LinkedIn)."""
    if _surname_form(row["last_name"]) != last_key:
        return False
    if _norm_name(row["first_name"]) not in first_keys:
        return False
    if emails & set(row["emails"]):
        return True
    if row.get("linkedin_key") and row["linkedin_key"] == linkedin_key:
        return True
    return bool(row["phone_key"]) and row["phone_key"] == phone_key


FRIEND_WRITABLE = frozenset({"new_friend", "existing_friend"})


async def evaluate_friends(session: AsyncSession, rows: list[dict]) -> dict:
    """Dry-run report for the Conference Friends import. NO writes.

    Row ``status``: ``new_friend`` (will be created; ``same_as_row`` is set
    when an earlier row of this file creates the same person), ``existing_friend``
    (matched on full name + email/phone; ``friend_alumni_id``/``friend_id``
    name it), ``already_attending``, ``duplicate``, ``existing_alumnus`` (the
    email belongs to an alumnus — no friend is created) or ``error``."""
    valid = [r for r in rows if not r["error"]]
    candidates = await load_friend_candidates(session, [r["last_name"] for r in valid])
    owners = await load_alumni_email_owners(session, [e for r in valid for e in r["emails"]])
    events = await load_events_by_name(session, [r["conference_key"] for r in valid])
    attending = await load_attendance(
        session, [e for e, _ in events.values()], [c["alumni_id"] for c in candidates]
    )

    report_rows: list[dict] = []
    new_people: list[dict] = []  # earlier rows of this file that create a friend
    seen: set[tuple[str, tuple]] = set()
    for r in rows:
        out = {
            "row": r["row"],
            "name": r["name"],
            "first_name": r["first_name"],
            "last_name": r["last_name"],
            "email": r["email"],
            "phone": r["phone"],
            "linkedin_url": r["linkedin_url"],
            "conference": r["conference"],
            "conference_key": r["conference_key"],
            "status": "new_friend",
            "friend_alumni_id": None,
            "friend_id": None,
            "same_as_row": None,
            "message": None,
        }
        report_rows.append(out)
        if r["error"]:
            out.update(status="error", message=r["error"])
            continue
        owner = next((owners[e] for e in r["emails"] if e in owners), None)
        if owner is not None:
            out.update(
                status="existing_alumnus",
                message=(
                    "This email belongs to an alumni record, so no friend is created. "
                    "Add them with the Conference (alumni) import by Net ID instead."
                ),
            )
            continue
        match = next(
            (
                c
                for c in candidates
                if _same_person(
                    r,
                    {_norm_name(c["first_name"]), _norm_name(c["preferred_first_name"])} - {""},
                    _surname_form(c["last_name"]),
                    c["emails"],
                    c["phone_key"],
                    c["linkedin_key"],
                )
            ),
            None,
        )
        if match is not None:
            person: tuple = ("friend", match["alumni_id"])
            out.update(
                status="existing_friend",
                friend_alumni_id=match["alumni_id"],
                friend_id=friend_id_for(match["alumni_id"], False),
            )
        else:
            twin = next(
                (
                    p
                    for p in new_people
                    if _same_person(
                        r,
                        {_norm_name(p["first_name"])},
                        _surname_form(p["last_name"]),
                        set(p["emails"]),
                        p["phone_key"],
                        p["linkedin_key"],
                    )
                ),
                None,
            )
            if twin is not None:
                person = ("row", twin["row"])
                out["same_as_row"] = twin["row"]
            else:
                person = ("row", r["row"])
                new_people.append(r)
        key = (r["conference_key"], person)
        if key in seen:
            out.update(
                status="duplicate",
                message="This person is already listed for this conference earlier in the file.",
            )
            continue
        seen.add(key)
        event = events.get(r["conference_key"])
        if (
            match is not None
            and event is not None
            and (event[0], match["alumni_id"]) in attending
        ):
            out.update(
                status="already_attending",
                message=f"{out['friend_id']} is already an attendee of this conference.",
            )
            continue
        if match is not None:
            out["message"] = f"Matches existing friend {out['friend_id']}."
        elif out["same_as_row"] is not None:
            out["message"] = f"Same person as row {out['same_as_row']}; created once."

    counts = {
        s: sum(1 for o in report_rows if o["status"] == s)
        for s in (
            "new_friend",
            "existing_friend",
            "already_attending",
            "duplicate",
            "existing_alumnus",
            "error",
        )
    }
    groups = _conference_groups(report_rows, events, set(FRIEND_WRITABLE))
    return {
        "columns_ok": True,
        "header_errors": [],
        "ignored_columns": [],
        "summary": {
            "total_rows": len(rows),
            "new_friends": sum(
                1 for o in report_rows if o["status"] == "new_friend" and o["same_as_row"] is None
            ),
            "existing_friends": counts["existing_friend"],
            "already_attending": counts["already_attending"],
            "duplicates": counts["duplicate"],
            "existing_alumni": counts["existing_alumnus"],
            "rejected": counts["error"],
            "conferences": len(groups),
            "new_conferences": sum(1 for g in groups if not g["event_exists"]),
        },
        "conferences": groups,
        "rows": report_rows,
        "_events": events,
    }


async def commit_friends(
    session: AsyncSession,
    rows: list[dict],
    actor_user_id: int | None = None,
) -> dict:
    """Re-evaluate, then create / match each friend and record attendance, in
    ONE transaction (each new friend in its own SAVEPOINT so one bad row rolls
    back alone). Friends are created through ``alumni_service.create_alumni``
    (cleaning, duplicate checks and audit logging as for a manual create) with
    its internal commit neutralised, the pattern the attendee friends leg and
    the CSV importers use."""
    report = await evaluate_friends(session, rows)
    events: dict[str, tuple[int, str]] = dict(report["_events"])
    created_events: dict[str, int] = {}
    parsed = {r["row"]: r for r in rows}
    made: dict[int, int] = {}  # file row that creates a friend -> its alumni_id
    failed_rows: set[int] = set()
    items: list[dict] = []
    written: list[dict] = []
    counters = {
        "created": 0,
        "linked": 0,
        "already_attending": 0,
        "duplicate": 0,
        "existing_alumnus": 0,
        "rejected": 0,
    }

    real_commit = session.commit
    real_refresh = getattr(session, "refresh", None)

    async def _noop_commit() -> None:
        await session.flush()

    async def _noop_refresh(_obj: object) -> None:
        return None

    async def _event_for(r: dict) -> int:
        key = r["conference_key"]
        if key not in events:
            event_id = await _create_event(session, r["conference"], actor_user_id)
            events[key] = (event_id, r["conference"])
            created_events[key] = event_id
        return events[key][0]

    for r in report["rows"]:
        status = r["status"]
        if status not in FRIEND_WRITABLE:
            out_status = "rejected" if status == "error" else status
            counters["rejected" if status == "error" else status] += 1
            items.append(_friend_item(r, out_status, r["friend_alumni_id"], None, r["message"]))
            continue
        source_row = r["same_as_row"]
        if source_row is not None and source_row in failed_rows:
            counters["rejected"] += 1
            failed_rows.add(r["row"])
            items.append(
                _friend_item(
                    r, "rejected", None, None,
                    f"Not added: the friend from row {source_row} could not be created.",
                )
            )
            continue
        events_before = set(events)
        async with session.begin_nested() as savepoint:
            try:
                event_id = await _event_for(r)
                if status == "existing_friend":
                    friend_pk = r["friend_alumni_id"]
                    how = f"existing friend {r['friend_id']} matched on name + email/phone/LinkedIn"
                    out_status = "linked"
                elif source_row is not None:
                    friend_pk = made[source_row]
                    how = f"friend created from row {source_row}"
                    out_status = "linked"
                else:
                    model = AlumniCreateFull(**parsed[r["row"]]["payload"])
                    session.commit = _noop_commit  # type: ignore[method-assign]
                    if real_refresh is not None:
                        session.refresh = _noop_refresh  # type: ignore[method-assign]
                    try:
                        friend = await alumni_service.create_alumni(
                            session, model, actor_user_id=actor_user_id
                        )
                    finally:
                        session.commit = real_commit  # type: ignore[method-assign]
                        if real_refresh is not None:
                            session.refresh = real_refresh  # type: ignore[method-assign]
                    friend_pk = friend.alumni_id
                    made[r["row"]] = friend_pk
                    how = "friend created from conference list"
                    out_status = "created"
                session.add(EventAttendance(event_id=event_id, alumni_id=friend_pk))
                session.add(
                    AuditLog(
                        user_id=actor_user_id,
                        action_type="add_attendee",
                        entity_type="event",
                        entity_id=event_id,
                        new_value=f"{friend_pk}: {r['name']} ({how}; conference friends import)",
                    )
                )
                await session.flush()
            except Exception as exc:  # noqa: BLE001 - record + continue per row
                await savepoint.rollback()
                # An event created inside this savepoint was rolled back with
                # it: forget it so the next row creates it afresh.
                key = r["conference_key"]
                if key in created_events and key not in events_before:
                    created_events.pop(key)
                    events.pop(key, None)
                failed_rows.add(r["row"])
                counters["rejected"] += 1
                items.append(
                    _friend_item(r, "rejected", None, None, _friend_reject_reason(exc))
                )
                continue
        counters[out_status] += 1
        written.append(r)
        items.append(
            _friend_item(
                r,
                out_status,
                friend_pk,
                event_id,
                r["message"] if out_status == "linked" else None,
            )
        )

    if written or created_events:
        await session.commit()
    items.sort(key=lambda i: i["row"])
    return {
        "created": counters["created"],
        "linked": counters["linked"],
        "already_attending": counters["already_attending"],
        "duplicates": counters["duplicate"],
        "existing_alumni": counters["existing_alumnus"],
        "rejected": counters["rejected"],
        "events_created": len(created_events),
        "events": _result_events(events, created_events, written),
        "items": items,
        "header_errors": [],
    }


def _friend_item(
    r: dict, status: str, alumni_id: int | None, event_id: int | None, message: str | None
) -> dict:
    linkable = status != "existing_alumnus"
    return {
        "row": r["row"],
        "name": r["name"],
        "conference": r["conference"],
        "status": status,
        "alumni_id": alumni_id if linkable else None,
        "friend_id": friend_id_for(alumni_id, False) if alumni_id and linkable else None,
        "event_id": event_id,
        "message": message,
    }


def _friend_reject_reason(exc: Exception) -> str:
    if isinstance(exc, (ConflictError, NotFoundError)):
        return str(exc.args[0]) if exc.args else "Rejected."
    if isinstance(exc, ValidationError):
        return import_csv._format_validation_error(exc)
    return f"Unexpected error ({exc.__class__.__name__})."
