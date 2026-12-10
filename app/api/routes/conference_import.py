"""Conference imports under Manage -> Import CSV (api#741, api#742).

* ``/conference-import/alumni/*`` — Net ID, First name, Last name, Conference.
  Gated on ``events.import``, the capability the bulk events import uses: like
  it, this upload creates events and records their attendees.
* ``/conference-import/friends/*`` — every friend column plus Conference. The
  preview and template need ``events.import``; the commit also creates friend
  records, so it ALSO needs ``alumni.create`` (the guard the attendee friends
  leg uses).

Both previews are dry runs. Both commits re-parse the re-posted file and
re-evaluate it server-side rather than trusting the preview. The alumni
commit's "Apply anyway" list (``apply_anyway_rows``) can only override a name
mismatch the server itself recomputes; it can never add a row the server did
not flag.

Lives on its own prefix (not ``/events/...``) so it never collides with the
``/events/{event_id}`` routes.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, UploadFile
from fastapi.responses import JSONResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies.auth import RequireAlumniCreate, RequireEventsImport
from app.core.database import get_session
from app.schemas.conference_import import (
    ConferenceAlumniPreview,
    ConferenceAlumniResult,
    ConferenceFriendPreview,
    ConferenceFriendResult,
)
from app.services import import_conferences, import_csv

router = APIRouter(prefix="/conference-import", tags=["conference-import"])

SessionDep = Annotated[AsyncSession, Depends(get_session)]
FileDep = Annotated[UploadFile, File()]


async def _read_capped(file: UploadFile) -> bytes | None:
    data = await file.read(import_conferences.MAX_UPLOAD_BYTES + 1)
    if len(data) > import_conferences.MAX_UPLOAD_BYTES:
        return None
    return data


def _too_large() -> JSONResponse:
    mib = import_conferences.MAX_UPLOAD_BYTES // (1024 * 1024)
    return JSONResponse(
        status_code=413,
        content={
            "error": {
                "code": "payload_too_large",
                "message": f"File exceeds the {mib} MB upload limit. Split into smaller batches.",
            }
        },
    )


def _csv(content: str, filename: str) -> Response:
    return Response(
        content=content,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# --- Alumni (api#741) ----------------------------------------------------------


@router.get("/alumni/template")
async def conference_alumni_template(_: RequireEventsImport) -> Response:
    """The Conference template: exactly Net ID, First name, Last name,
    Conference (the year goes inside the conference name)."""
    return _csv(import_conferences.build_alumni_template_csv(), "conference_import_template.csv")


def _bad_alumni_preview(errors: list[str], ignored: list[str]) -> dict:
    return {
        "columns_ok": False,
        "header_errors": errors,
        "ignored_columns": ignored,
        "summary": {
            "total_rows": 0,
            "ready": 0,
            "name_mismatches": 0,
            "unknown_net_ids": 0,
            "already_attending": 0,
            "duplicates": 0,
            "errors": 0,
            "conferences": 0,
            "new_conferences": 0,
        },
        "conferences": [],
        "rows": [],
    }


@router.post("/alumni/preview", response_model=ConferenceAlumniPreview)
async def preview_conference_alumni(
    _: RequireEventsImport, session: SessionDep, file: FileDep
) -> dict | JSONResponse:
    """Dry run (NO writes): groups rows by Conference, matches each Net ID, and
    flags name mismatches, unknown Net IDs, people already attending and
    repeated rows."""
    data = await _read_capped(file)
    if data is None:
        return _too_large()
    rows, errors, ignored = import_conferences.parse_alumni(data)
    if errors:
        return _bad_alumni_preview(errors, ignored)
    report = await import_conferences.evaluate_alumni(session, rows)
    report["ignored_columns"] = ignored
    return report


@router.post("/alumni", response_model=ConferenceAlumniResult)
async def commit_conference_alumni(
    user: RequireEventsImport,
    session: SessionDep,
    file: FileDep,
    apply_anyway_rows: Annotated[str | None, Form()] = None,
) -> dict | JSONResponse:
    """Write the import: creates each missing conference event and adds every
    ``ready`` row as an attendee. A ``name_mismatch`` row is SKIPPED
    (``skipped_name_mismatch``) unless its 1-based row number is listed in
    ``apply_anyway_rows`` (comma-separated) — the preview's "Apply anyway"
    tick. The mismatch is recomputed here; the field can only override."""
    data = await _read_capped(file)
    if data is None:
        return _too_large()
    rows, errors, _ignored = import_conferences.parse_alumni(data)
    if errors:
        result = import_conferences._alumni_failure(errors[0])
        result["header_errors"] = errors
        return result
    return await import_conferences.commit_alumni(
        session,
        rows,
        actor_user_id=user.user_id,
        apply_anyway_rows=import_csv.parse_row_numbers(apply_anyway_rows),
    )


# --- Friends (api#742) ---------------------------------------------------------


@router.get("/friends/template")
async def conference_friends_template(_: RequireEventsImport) -> Response:
    """Every friend column plus Conference. Required per row: first name, last
    name, one of email / phone / LinkedIn, and Conference."""
    return _csv(
        import_conferences.build_friend_template_csv(), "conference_friends_template.csv"
    )


def _bad_friend_preview(errors: list[str], ignored: list[str]) -> dict:
    return {
        "columns_ok": False,
        "header_errors": errors,
        "ignored_columns": ignored,
        "summary": {
            "total_rows": 0,
            "new_friends": 0,
            "existing_friends": 0,
            "already_attending": 0,
            "duplicates": 0,
            "existing_alumni": 0,
            "rejected": 0,
            "conferences": 0,
            "new_conferences": 0,
        },
        "conferences": [],
        "rows": [],
    }


@router.post("/friends/preview", response_model=ConferenceFriendPreview)
async def preview_conference_friends(
    _: RequireEventsImport, session: SessionDep, file: FileDep
) -> dict | JSONResponse:
    """Dry run (NO writes): rejects rows missing a name, a contact method or a
    Conference; matches existing friends on full name + email or phone."""
    data = await _read_capped(file)
    if data is None:
        return _too_large()
    rows, errors, ignored = import_conferences.parse_friends(data)
    if errors:
        return _bad_friend_preview(errors, ignored)
    report = await import_conferences.evaluate_friends(session, rows)
    report["ignored_columns"] = ignored
    return report


@router.post("/friends", response_model=ConferenceFriendResult)
async def commit_conference_friends(
    # alumni.create first: it is the narrower gate for this write.
    _creator: RequireAlumniCreate,
    user: RequireEventsImport,
    session: SessionDep,
    file: FileDep,
) -> dict | JSONResponse:
    """Create or match each friend and add them to their conference event
    (created if missing). Rejected rows are reported, never written."""
    data = await _read_capped(file)
    if data is None:
        return _too_large()
    rows, errors, _ignored = import_conferences.parse_friends(data)
    if errors:
        return {
            "created": 0,
            "linked": 0,
            "already_attending": 0,
            "duplicates": 0,
            "existing_alumni": 0,
            "rejected": 0,
            "events_created": 0,
            "events": [],
            "items": [],
            "header_errors": errors,
        }
    return await import_conferences.commit_friends(session, rows, actor_user_id=user.user_id)
