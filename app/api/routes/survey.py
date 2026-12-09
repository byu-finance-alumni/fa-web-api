"""Survey campaign routes — sending the annual "confirm your info" emails.

`POST /survey/campaigns/{grad_year}/send` is full-access gated and defaults to a
**dry run** (builds + counts, sends nothing). Pass `?dry_run=false` to actually
send via Resend, `?limit=N` to override the per-call cap.

Sends and responses here are what the profile's Surveys tab reports on, via
`profile._derive_survey_history`. Nothing in this module should write to the
legacy `surveys` table — see `models.crm.Survey`.
"""

import contextlib
import datetime
import logging
from typing import Annotated, Literal

from fastapi import (
    APIRouter,
    Body,
    Depends,
    File,
    Form,
    Path,
    Query,
    Request,
    UploadFile,
)
from fastapi.responses import JSONResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies.auth import (
    RequireAlumniEdit,
    RequireEngineer,
    RequireSurveysManage,
    RequireSurveysProgress,
)
from app.api.routes.alumni import (
    _HEADSHOT_MAX_BYTES,
    _HEADSHOT_MIME_TYPES,
    _read_capped,
    _sniff_image_mime,
    _too_large_response,
)
from app.core.cron import verify_cron_secret
from app.core.database import get_session
from app.core.errors import InvalidRequestError, NotFoundError
from app.core.rate_limit import (
    OPPORTUNITY_LINK_SUBMIT_LIMITER,
    SURVEY_CONTACT_LIMITER,
    SURVEY_PHOTO_LIMITER,
    SURVEY_RESPOND_READ_LIMITER,
    SURVEY_SUBMIT_LIMITER,
    EngineerBrowseReadRateLimit,
    ExportReadRateLimit,
    SurveyOneOffSendRateLimit,
    SurveysBrowseReadRateLimit,
    SurveysProgressBrowseReadRateLimit,
)
from app.models.audit import AuditLog
from app.schemas.opportunity_link import (
    OpportunityLinkSubmitRequest,
    OpportunityLinkSubmitResult,
)
from app.schemas.survey import (
    SURVEY_SUBMIT_MAX_TOTAL_BYTES,
    GraduationYearCount,
    SurveyAlumniState,
    SurveyApplyRequest,
    SurveyApplyResult,
    SurveyBouncedPage,
    SurveyHeldOutPage,
    SurveyMessageRead,
    SurveyMessageUpdate,
    SurveyNewCyclePreview,
    SurveyNewCycleRequest,
    SurveyNonResponder,
    SurveyOneOffPreview,
    SurveyOneOffResult,
    SurveyOneOffSendRequest,
    SurveyRecipientBreakdown,
    SurveyResetResult,
    SurveyResponders,
    SurveyRespondInfo,
    SurveyResponseItem,
    SurveyScheduleBulkRequest,
    SurveyScheduleCancelAllResult,
    SurveyScheduleCreateRequest,
    SurveyScheduleDeleteResult,
    SurveyScheduleItem,
    SurveySchedulePauseAllResult,
    SurveyScheduleRunSummary,
    SurveySendConfigItem,
    SurveySendConfigUpdateRequest,
    SurveySendResult,
    SurveySubmitRequest,
    SurveySubmitResult,
    SurveySupportContact,
    SurveyUnreachableAlum,
    SurveyUsage,
)
from app.services import (
    opportunity_links,
    survey_bounces,
    survey_campaign_history,
    survey_email,
    survey_message,
    survey_one_off,
    survey_reset,
    survey_responses,
    survey_schedule,
)
from app.services.images import normalise_headshot

# The test cohort lives in grad year 1900 (below the normal 1950 floor), so allow
# it explicitly here.
_GRAD_YEAR_MIN = 1900
_GRAD_YEAR_MAX = 2100

SessionDep = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(prefix="/survey", tags=["survey"])

log = logging.getLogger(__name__)


async def _log_survey_read(
    session: AsyncSession,
    *,
    actor_user_id: int | None,
    action: str,
    entity_type: str,
    entity_id: int | None = None,
    scope: str | None = None,
) -> None:
    """Record a disclosure-audit row for an engineer-gated survey READ (#422).

    Both reads this backs name alumni and say something about them — who replied
    and when, what was emailed to whom — so each one is a FERPA-relevant
    disclosure and has to leave a trace. Neither did, which put them out of step
    with the rest of the codebase: ``GET /audit`` self-logs its own read (reading
    the log is itself audited), and ``services.alumni.log_search`` /
    ``log_preview`` exist for exactly this reason on the alumni side.

    ``scope`` records WHAT was asked for (graduation year, the reason filter,
    paging) — never a single value out of the response. The point of the row is
    that the read happened, by whom, over which slice; storing the names or reply
    dates it returned would copy the very PII the row exists to account for into
    a second table, which is what ``/audit``'s own self-log deliberately avoids.

    BEST EFFORT, like ``log_search``: the read has already succeeded by the time
    this runs, and failing the request because the bookkeeping write failed would
    turn an audit outage into an outage of the engineer's only view of who is
    being held out. A failure is swallowed and the session rolled back so the
    handler still returns cleanly. No-op when the actor is unknown.

    Where the row LANDS depends on the actor: these routes are ``RequireEngineer``
    and the ``engineer`` capability is non-assignable, so in practice the actor is
    always an engineer and the ``before_flush`` hook in ``app/models/audit.py``
    mirrors this AuditLog into ``engineer_action_log`` and drops the audit_logs
    row. That is the intended destination — engineer actions stay out of the
    record-change trail but land in the append-only log the engineer cannot purge.

    #591 extended it to the console's ``surveys.manage`` lists (pending
    responses, recipients, unreachable, non-responders, responders). Those are
    read by full_access / super_admin staff too, whose rows stay in
    ``audit_logs`` like any other disclosure.
    """
    if actor_user_id is None:
        return
    try:
        session.add(
            AuditLog(
                user_id=actor_user_id,
                action_type=action,
                entity_type=entity_type,
                entity_id=entity_id,
                new_value=scope[:1000] if scope else None,
            )
        )
        await session.commit()
    except Exception as exc:  # noqa: BLE001 - audit is best-effort
        # Not silent: a disclosure that leaves no trace must at least leave a
        # log line. Action, entity and actor id only -- never the scope or any
        # of the people the read returned.
        log.warning(
            "survey read-audit write failed: action=%s entity=%s:%s actor=%s (%s)",
            action,
            entity_type,
            entity_id,
            actor_user_id,
            type(exc).__name__,
        )
        with contextlib.suppress(Exception):
            await session.rollback()


@router.get(
    "/contact",
    response_model=SurveySupportContact | None,
    dependencies=[Depends(SURVEY_CONTACT_LIMITER)],
)
async def survey_contact(session: SessionDep) -> SurveySupportContact | None:
    """PUBLIC, and unlike everything else here NOT token-gated: the one support
    contact the survey may name, or ``null``.

    ⚠️ WHY THIS EXISTS AT ALL. The same two fields already ride on
    ``GET /respond/{token}``, and that is what the real survey screens read. This
    endpoint exists for the DEMO survey (``/survey/demo``), which renders sample
    data without a token and so can never call that one. Without it the demo
    silently omits a control the real survey shows, which is the sample-survey
    drift we keep having to fix: staff sign off on a survey the alum does not get.

    ⚠️ WHY IT IS ACCEPTABLE TO SERVE THIS WITHOUT A TOKEN. It is one row, two
    fields, and only for a row somebody deliberately labelled for the survey --
    never the seeded Engineer / Super Admin rows. The same address is already
    handed to every alumnus holding a survey link, and its whole purpose is to be
    written to. Jake made this call explicitly (2026-08-29) so the public demo
    matches what alumni see.

    ⚠️ WHAT IT MUST NEVER BECOME. Not a list, not any other contact, and not any
    other field. ``GET /support-contacts`` stays authenticated: this is a narrow,
    named exception, not the start of a public directory of staff addresses.

    Rate-limited by CLIENT IP, not by token -- there is no token here to key on,
    which is exactly what makes this route different from every other public one
    in this file.
    """
    return await survey_email.survey_support_contact(session)


@router.get(
    "/respond/{token}",
    response_model=SurveyRespondInfo,
    dependencies=[Depends(SURVEY_RESPOND_READ_LIMITER)],
)
async def survey_respond_info(
    token: str, session: SessionDep, response: Response
) -> SurveyRespondInfo:
    """PUBLIC (token-gated, no login): the alum's current on-file info for the
    confirm page. The signed token is the credential — an invalid or expired one
    404s with the same message either way.

    ``Cache-Control: no-store`` (#597): the body is the alum's on-file PII, and
    the URL carries the bearer token, so no browser, proxy or shared cache may
    keep a copy. Set here explicitly rather than relying only on the app-wide
    default in ``app.main`` — this is the one PUBLIC route that returns PII."""
    response.headers["Cache-Control"] = "no-store"
    info = await survey_email.get_respondent(session, token)
    if info is None:
        raise NotFoundError(survey_email.LINK_DEAD_MESSAGE)
    return info


# Size caps for the public submit payload (#426). `submit_response` stages the
# payload as JSON, so without these anyone holding a survey link can persist a
# multi-megabyte row.
#
# This body is FIELD TEXT ONLY — a new profile photo travels as a separate
# multipart POST to `/respond/{token}/photo`, and `has_photo` here is just a
# flag — so nothing legitimate in it is large. They are ABUSE GUARDS, not data
# rules: the per-field lengths that mirror the real column widths live with the
# field table in `services.survey_responses`.
#
# THE TOTAL is the guard that matters — it is what bounds how much an abuser can
# persist per submission, and it is the one tuned against abuse rather than
# against any column.
#
# THE PER-FIELD CAP EXISTS ONLY TO STOP ONE ANSWER EATING THE WHOLE BUDGET, so
# it must sit ABOVE the widest column, never below it. It was originally 4 KiB,
# chosen as eight times LinkedIn's varchar(500) — which silently made
# `other_designations` (max_length=10000, the one `text` column here) impossible
# to fill: the byte cap fired first and that field's own limit became dead code.
# 40 KiB is 10000 characters at UTF-8's four-bytes-per-character worst case, so
# the declared column limit is now always the thing an honest respondent meets.
# `test_survey_submit_limits` asserts that relationship against the real field
# table, so tightening this or widening a column cannot quietly re-break it.
#
# Both sit far under Vercel's ~4.5 MB edge body cap ON PURPOSE. A request above
# that ceiling never reaches this function — the platform rejects it and the
# browser reports it as a CORS error, which tells the alum nothing. Capping well
# underneath is what makes our own message the one they actually see.
_SUBMIT_MAX_FIELD_BYTES = 40 * 1024
_SUBMIT_MAX_TOTAL_BYTES = SURVEY_SUBMIT_MAX_TOTAL_BYTES


def _oversized_submission(fields: dict[str, str]) -> JSONResponse | None:
    """A 413 for an over-cap submission, or ``None`` when it is within both caps.

    Sized in UTF-8 bytes over keys AND values, because that is what gets stored;
    counting characters would let a payload of astral-plane text be four times
    the size it declares. Unknown keys count too — the whitelist is applied
    downstream, and ten thousand junk keys is the same abuse as one huge value.

    The message never echoes any part of the payload back (the keys are
    submitter-chosen strings), and refusing here means nothing is staged.
    """
    total = 0
    for key, value in fields.items():
        size = len(key.encode()) + len(value.encode())
        if size > _SUBMIT_MAX_FIELD_BYTES:
            return _submission_too_large_response(
                "One of your answers is too long to save. "
                "Please shorten it and submit again."
            )
        total += size
    if total > _SUBMIT_MAX_TOTAL_BYTES:
        return _submission_too_large_response(
            "Your submission is too large to save. "
            "Please shorten your answers and submit again."
        )
    return None


def _submission_too_large_response(message: str) -> JSONResponse:
    """413 in the project error envelope, matching the upload caps' shape."""
    return JSONResponse(
        status_code=413,  # Content Too Large
        content={"error": {"code": "payload_too_large", "message": message}},
    )


@router.post(
    "/respond/{token}",
    response_model=SurveySubmitResult,
    dependencies=[Depends(SURVEY_SUBMIT_LIMITER)],
)
async def survey_submit(
    token: str, body: SurveySubmitRequest, session: SessionDep
) -> SurveySubmitResult | JSONResponse:
    """PUBLIC (token-gated): stage the alum's submitted changes for admin review.
    Nothing is applied to the record here.

    An over-cap payload is a 413 and stages nothing — see `_oversized_submission`.

    ALSO records a "yes, everything is correct" confirmation (#755): post
    `{"fields": {}, "confirmed_only": true}` and the alum's reply goes on record
    with nothing to review. Deliberately the SAME endpoint rather than a sibling
    of `/links` and `/photo`: those two carry a different KIND of thing (rows in
    another table, bytes in a bucket), while a confirmation is the same survey
    reply with an empty payload — same token check, same limiter budget, same
    caps, no second public write path to keep in step with this one.
    """
    too_large = _oversized_submission(body.fields)
    if too_large is not None:
        return too_large
    return await survey_responses.submit_response(
        session,
        token,
        body.fields,
        body.has_photo,
        body.confirmed_only,
        body.fill_seconds,
        body.comments,
    )


@router.post(
    "/respond/{token}/links",
    response_model=OpportunityLinkSubmitResult,
    dependencies=[Depends(OPPORTUNITY_LINK_SUBMIT_LIMITER)],
)
async def survey_submit_opportunity_links(
    token: str, body: OpportunityLinkSubmitRequest, session: SessionDep
) -> OpportunityLinkSubmitResult:
    """PUBLIC (token-gated, no login): stage the alum's internship / job links
    for staff review (#441). Every link lands PENDING.

    A SEPARATE call from `POST /respond/{token}` on purpose, not an extra key in
    that body. The field submit is built on "one survey question maps to one
    database column" — its payload keys are literally `table.column` — and an
    opportunity has a url, a location, a role type, a deadline and a description
    of its own, several per alum. It gets its own table, its own write path, and
    its own moderation, and it does NOT enter the survey field whitelist or the
    response review queue.

    THE URL IS PUBLIC INPUT RENDERED AS AN HREF TO A SIGNED-IN STAFF MEMBER. It
    is validated on THIS path, server-side, by the same function the staff create
    route uses — see `app/schemas/opportunity_link.validate_opportunity_url` for
    what scheme gating does and does not defend, and why the later human approval
    is a governance control rather than a filter that catches phishing.

    A bad field is a 422 for the whole batch, not a silently dropped value: unlike
    the field whitelist there is no existing good value to protect here, and an
    alum at their keyboard can fix what they are told about.
    """
    try:
        return await opportunity_links.submit_links(session, token, body)
    except ValueError as exc:
        raise InvalidRequestError(str(exc)) from exc


@router.post(
    "/respond/{token}/photo",
    status_code=204,
    dependencies=[Depends(SURVEY_PHOTO_LIMITER)],
)
async def survey_submit_photo(
    token: str,
    session: SessionDep,
    survey_response_id: Annotated[int, Form()],
    photo: Annotated[UploadFile, File()],
) -> Response:
    """PUBLIC (token-gated): attach a NEW profile photo to a just-staged response.

    That can be an existing pending row: a repeat submission merges into it and
    returns its id (#655), and the newest photo replaces the older staged one.

    A separate step from the JSON field-submit so the field submit is unaffected.
    The signed token gates it (no login).

    ⚠️ THIS IS THE ONLY GENUINELY UNTRUSTED UPLOADER IN THE SYSTEM — a stranger
    holding a mailed link, with no account and no staff review before the bytes
    land. So the image is NORMALISED here (decoded and re-encoded as our own
    JPEG) rather than merely inspected, and what reaches the bucket is our
    output. `apply_response` normalises again when it promotes the photo onto the
    real profile; that repetition is deliberate — see the comment there.

    The photo only becomes the alum's headshot if an admin applies the response."""
    content_type = (photo.content_type or "").split(";")[0].strip().lower()
    if content_type not in _HEADSHOT_MIME_TYPES:
        raise InvalidRequestError("Photo must be a JPEG, PNG, or WebP image.")
    # ⚠️ THE CAP MATTERS MORE NOW, NOT LESS. Everything past this line DECODES the
    # bytes, so this is what bounds how much attacker-chosen input a single
    # request can hand to Pillow. It must stay ahead of the normalise call.
    data = await _read_capped(photo, _HEADSHOT_MAX_BYTES)
    if data is None:
        return _too_large_response(_HEADSHOT_MAX_BYTES)
    # `normalise_headshot` would reject an empty body too, but "the uploaded image
    # is empty" tells a survey respondent which of their two problems they have —
    # a browser that submitted an empty file part is a different fix from a photo
    # we could not read.
    if not data:
        raise InvalidRequestError("The uploaded image is empty.")
    # A cheap magic-byte gate kept BEFORE the decode, for one reason only: it
    # bounds which Pillow decoder hostile bytes can reach to the three formats we
    # actually accept, instead of every plugin Pillow ships.
    #
    # What is deliberately GONE is the old declared-type-vs-sniffed-type
    # comparison. That check existed because we used to store the uploader's own
    # bytes under the uploader's own label, so the two had to agree. We now store
    # OUR JPEG under `image/jpeg` whatever arrived, so the comparison guards
    # nothing — while still refusing a real photo whose browser mislabelled it,
    # which is a live failure mode (iOS HEIC-to-JPEG conversion, a .png that is
    # really a JPEG). The decode below is a strictly stronger test than either
    # sniff: the prefix sniff PASSES a JPEG with an HTML payload appended, which
    # is the whole reason `services/images.py` exists.
    if _sniff_image_mime(data) is None:
        raise InvalidRequestError("File content is not a JPEG, PNG, or WebP image.")
    # Re-encode BEFORE staging so hostile bytes never reach the bucket at all,
    # rather than sitting in it until a reviewer approves them. `InvalidRequestError`
    # maps to 422 with a client-safe message (see `main.invalid_request_handler`),
    # and `images.py` is careful that the message never echoes the uploaded bytes.
    data = normalise_headshot(data)
    # ⚠️ The recorded type must be the type we actually WROTE. `normalise_headshot`
    # always emits JPEG, so passing the uploader's declared type here would label a
    # PNG upload `image/png` while the stored object is a JPEG — and that label is
    # what the bucket serves the preview and the promoted headshot with.
    await survey_responses.stage_photo(
        session, token, survey_response_id, data, "image/jpeg"
    )
    return Response(status_code=204)


@router.get(
    "/campaigns/{grad_year}/responses",
    response_model=list[SurveyResponseItem],
)
async def survey_pending_responses(
    grad_year: Annotated[int, Path(ge=_GRAD_YEAR_MIN, le=_GRAD_YEAR_MAX)],
    user: SurveysBrowseReadRateLimit,
    session: SessionDep,
) -> list[SurveyResponseItem]:
    """Admin review queue: pending responses for a grad year, each with a diff.
    Audit-logged (``read_survey_responses``, #591) — the diffs carry what each
    alum submitted."""
    items = await survey_responses.list_pending(session, grad_year)
    await _log_survey_read(
        session,
        actor_user_id=user.user_id,
        action="read_survey_responses",
        entity_type="survey_campaign",
        entity_id=grad_year,
        scope=f"graduation_year={grad_year}; rows={len(items)}",
    )
    return items


@router.get("/no-year/responses", response_model=list[SurveyResponseItem])
async def survey_pending_responses_without_year(
    user: SurveysBrowseReadRateLimit,
    session: SessionDep,
) -> list[SurveyResponseItem]:
    """Admin review queue for submissions with NO class year (api#696): friends
    of the program, who are sent the survey from their profile and usually have
    no graduation year, so no class queue would ever show their reply. Same
    gate, rows and audit as the per-year queue; approve/reject are the same
    ``/responses/{id}`` routes."""
    items = await survey_responses.list_pending_without_year(session)
    await _log_survey_read(
        session,
        actor_user_id=user.user_id,
        action="read_survey_responses",
        entity_type="survey_campaign",
        scope=f"graduation_year=none; rows={len(items)}",
    )
    return items


@router.post("/responses/{response_id}/apply", response_model=SurveyApplyResult)
async def survey_apply_response(
    response_id: int,
    user: RequireSurveysManage,
    session: SessionDep,
    # Optional (and the body itself optional) for one release so the old
    # frontend, which posts no body, keeps working during the deploy (#657).
    body: Annotated[SurveyApplyRequest | None, Body()] = None,
) -> SurveyApplyResult:
    """Apply a staged response to the alum's record.

    Returns any soft duplicate warnings the apply raised (#646). A survey can now
    change an alum's name, and a rename can collide with an existing record —
    the same fuzzy first + last + graduation-year check the staff rename path
    runs (#627). It NEVER blocks: the write has already happened by the time this
    returns, exactly as on that path.

    `photo_dropped` says a staged photo could not be decoded and was discarded
    while the field changes went through. The UI MUST show it: otherwise the
    reviewer approves a submission that plainly carried a photo and never learns
    the profile still has the old one.

    Was a bodyless 204 before #646.

    409 when `expected_submitted_at` is sent and the submission has changed since
    the reviewer loaded it (a repeat submission merged in, #655/#657). Nothing is
    applied; the reviewer reloads and looks again.
    """
    outcome = await survey_responses.apply_response(
        session,
        response_id,
        user.user_id,
        expected_submitted_at=body.expected_submitted_at if body else None,
    )
    return SurveyApplyResult(
        duplicate_warnings=outcome.duplicate_warnings,
        photo_dropped=outcome.photo_dropped,
    )


@router.post("/responses/{response_id}/reject", status_code=204)
async def survey_reject_response(
    response_id: int, user: RequireSurveysManage, session: SessionDep
) -> None:
    """Reject a staged response — nothing is written to the record."""
    await survey_responses.reject_response(session, response_id, user.user_id)


@router.get("/graduation-years", response_model=list[GraduationYearCount])
async def survey_graduation_years(
    user: RequireSurveysManage, session: SessionDep
) -> list[GraduationYearCount]:
    """Distinct graduation years present in the DB (eligible alumni) + counts,
    newest first — powers the console's year picker."""
    return await survey_email.list_graduation_years(session)


@router.get("/usage", response_model=SurveyUsage)
async def survey_send_usage(
    user: RequireSurveysManage, session: SessionDep
) -> SurveyUsage:
    """Real Resend send usage (emails actually sent today / this calendar month),
    for the console's daily/monthly tallies against the send caps."""
    return await survey_email.get_send_usage(session)


@router.get("/send-config", response_model=SurveySendConfigItem)
async def get_survey_send_config(
    user: RequireSurveysManage, session: SessionDep
) -> SurveySendConfigItem:
    """The account-wide send cap the scheduler paces against — the daily/monthly
    email budget and whether it's enforced."""
    return await survey_schedule.get_send_config(session)


@router.post("/send-config", response_model=SurveySendConfigItem)
async def update_survey_send_config(
    body: SurveySendConfigUpdateRequest,
    user: RequireSurveysManage,
    session: SessionDep,
) -> SurveySendConfigItem:
    """Update the send cap. ``enabled=false`` removes the internal cap (e.g. after
    upgrading the Resend plan) — sends are then limited only by Resend itself."""
    return await survey_schedule.update_send_config(
        session,
        enabled=body.enabled,
        daily_limit=body.daily_limit,
        monthly_limit=body.monthly_limit,
        actor_user_id=user.user_id,
    )


# ----------------------------------------------- the survey email's copy -----
#
# The wording the alumni survey email is built from (#524). Before this, the
# "Edit email message" box on the Needs Surveying page wrote to the browser's
# localStorage and the send used constants in `services/survey_email.py`, so an
# edit was per-browser, per-machine, invisible to the other Career Director and
# reached NO alum. These three routes are the whole of the fix on this side:
# they are what the editor now reads and writes, and `send_survey_stage` reads
# the same row at send time.
#
# Gated with `RequireSurveysManage`, the same capability as every other Needs
# Surveying control (the year picker, the send config, "Send now"). That is
# deliberate on the GET as well as the writes: this is console copy for an
# outbound campaign, not public content, and a view-only user has no business
# either reading or rewriting what alumni are about to be emailed.


@router.get("/message", response_model=SurveyMessageRead)
async def get_survey_message(
    user: RequireSurveysManage, session: SessionDep
) -> SurveyMessageRead:
    """The survey email's current copy — subject, intro, closing, and which
    "here's what we have on file" rows it shows.

    Never blank: a missing row or an empty column resolves to the built-in
    default field by field, so what comes back is always exactly what the next
    send would use. `is_customized` compares the resolved copy against those
    defaults rather than asking whether a row exists, which is what lets the
    editor decide whether "Reset to default" would do anything.

    Read UNCACHED, like the alert-template console read: staff must see what is
    stored right now, or an edit appears not to have taken.
    """
    return await survey_message.get_message(session)


@router.put("/message", response_model=SurveyMessageRead)
async def update_survey_message(
    body: SurveyMessageUpdate,
    user: RequireSurveysManage,
    session: SessionDep,
) -> SurveyMessageRead:
    """Rewrite the survey email's copy. A whole-message save, not a patch.

    422 with a message staff can act on if a field is empty after trimming, is
    over its length cap, carries a control or invisible character (the subject
    additionally may not contain a line break — that is header injection, not
    formatting), or if `on_file_fields` names a row the email cannot build.

    ⚠️ WHAT THIS CANNOT DO. It cannot add an on-file field: the selection is
    validated against, and stored in the order of, `survey_message.ON_FILE_FIELDS`
    and intersected with it again at render time, so it can only ever HIDE rows
    the email already knew how to fill. It also cannot inject markup — the copy
    is HTML-escaped before the paragraph breaks are added, exactly like the
    on-file values beside it.

    Audited (`update_survey_message`). The audit row records THAT the outbound
    copy changed and by whom, not the prose: the wording itself is one SELECT
    away, and an audit row is not the place to keep a copy of an email body. A
    staff actor's row lands in `audit_logs`; an engineer's is rerouted into
    `engineer_action_log` by the `before_flush` guard (#199), which is the
    correct destination for either.
    """
    await survey_message.set_message(
        session,
        subject=body.subject,
        intro=body.intro,
        closing=body.closing,
        reminder_note=body.reminder_note,
        on_file_fields=body.on_file_fields,
        actor_user_id=user.user_id,
    )
    session.add(
        AuditLog(
            user_id=user.user_id,
            action_type="update_survey_message",
            entity_type="survey_message",
            new_value=f"fields={len(body.on_file_fields)}",
        )
    )
    # ONE commit for the copy and the record of who wrote it, so they land
    # together or not at all — `set_message` deliberately does not commit.
    await session.commit()
    return await survey_message.get_message(session)


@router.post("/message/reset", response_model=SurveyMessageRead)
async def reset_survey_message(
    user: RequireSurveysManage, session: SessionDep
) -> SurveyMessageRead:
    """Put the survey email's copy back to the Career Directors' original text.

    Deletes the override row, after which the email says exactly what it said
    before anybody edited it.

    Answers a reset of already-default copy with a clean 200, not a 404: this is
    the recovery path from wording that reads badly, and a second click landing
    as an error is the same lockout-shaped mistake as rate-limiting the
    maintenance-mode *disable* route. The audit row records whether anything was
    actually cleared, so the trail still distinguishes the two.
    """
    cleared = await survey_message.reset_message(session)
    session.add(
        AuditLog(
            user_id=user.user_id,
            action_type="reset_survey_message",
            entity_type="survey_message",
            new_value="default" if cleared else "already_default",
        )
    )
    await session.commit()
    return await survey_message.get_message(session)


@router.post("/campaigns/{grad_year}/send", response_model=SurveySendResult)
async def send_survey_campaign(
    grad_year: Annotated[int, Path(ge=_GRAD_YEAR_MIN, le=_GRAD_YEAR_MAX)],
    user: RequireSurveysManage,
    session: SessionDep,
    dry_run: Annotated[bool, Query()] = True,
    limit: Annotated[int | None, Query(ge=1, le=1000)] = None,
) -> SurveySendResult:
    """Send the survey to a graduation year now (dry run by default).

    A REAL send to a year that has NO campaign CREATES one (#405), anchored to
    the day the initial email actually went out, and says so via
    `campaign_created`. The campaign is what the daily cron runs the day-0/+7/+14
    cadence from — without it the manual send delivered the initial and the two
    reminders silently never fired, with nothing in the UI saying so. It cannot
    re-send the initial: the campaign opens on the very cycle this send claimed
    under, so those send-log rows are already its stage 0.

    A dry run creates nothing (it claims nothing, and the creation is driven by
    what is in `survey_send_log`). An existing campaign is never replaced —
    changing a campaign's start date is `POST /schedules`, and re-running the
    year is `POST /schedules/{year}/new-cycle`."""
    result = await survey_email.send_campaign(
        session,
        graduation_year=grad_year,
        actor_user_id=user.user_id,
        dry_run=dry_run,
        limit=limit,
    )
    if not dry_run:
        await survey_campaign_history.ensure_live_rows_quietly(session)
    return result


@router.get(
    "/campaigns/{grad_year}/recipients",
    response_model=SurveyRecipientBreakdown,
)
async def survey_recipient_breakdown(
    grad_year: Annotated[int, Path(ge=_GRAD_YEAR_MIN, le=_GRAD_YEAR_MAX)],
    user: SurveysBrowseReadRateLimit,
    session: SessionDep,
) -> SurveyRecipientBreakdown:
    """Who this year's survey would reach, and who it would not (#392).

    The console's send confirmation reads THIS rather than doing its own
    arithmetic on the year picker's totals. That arithmetic
    (``total_alumni - responded``) ignored suppression, unreachable alumni and
    the shared-address dedupe, so the button promised a number the send could not
    deliver — the parity bug this codebase keeps re-growing.

    The same function backs `SurveySendResult.breakdown`, so the figure shown
    before a send and the figure explaining it afterwards cannot disagree.

    Read-only, sends nothing, takes no send lock — safe to poll while the daily
    cron is mid-run. Gated like the rest of the console. Audit-logged
    (``read_survey_recipients``, #591).
    """
    breakdown = await survey_email.recipient_breakdown(session, grad_year)
    await _log_survey_read(
        session,
        actor_user_id=user.user_id,
        action="read_survey_recipients",
        entity_type="survey_campaign",
        entity_id=grad_year,
        scope=f"graduation_year={grad_year}",
    )
    return breakdown


@router.get(
    "/campaigns/{grad_year}/unreachable",
    response_model=list[SurveyUnreachableAlum],
)
async def list_survey_unreachable(
    grad_year: Annotated[int, Path(ge=_GRAD_YEAR_MIN, le=_GRAD_YEAR_MAX)],
    user: SurveysBrowseReadRateLimit,
    session: SessionDep,
) -> list[SurveyUnreachableAlum]:
    """The alumni this year's survey CANNOT email, by name (#392).

    ``SurveyRecipientBreakdown.unreachable`` is this set as a count; this is the
    worklist behind it, so "we can't reach 20 of them" becomes something staff
    can act on. Each row says WHY and shows whatever is in the two email columns,
    because a typo'd work address is fixable on sight while a wholly missing one
    has to be chased.

    Campaign-scoped, NOT schedule-scoped: a year with no schedule still has a
    contact-data gap worth seeing, so this never 404s — an empty list means
    everyone is reachable.

    Contains no suppressed alumni. Deceased / Do Not Contact are excluded from
    the campaign by decision, not by a gap, and must never be presented as people
    to chase for an address.

    Read-only and gated like the rest of the console (it returns alumni contact
    details). Audit-logged (``read_survey_unreachable``, #591).
    """
    items = await survey_email.list_unreachable(session, grad_year)
    await _log_survey_read(
        session,
        actor_user_id=user.user_id,
        action="read_survey_unreachable",
        entity_type="survey_campaign",
        entity_id=grad_year,
        scope=f"graduation_year={grad_year}; rows={len(items)}",
    )
    return items


@router.get(
    "/campaigns/{grad_year}/bounced",
    response_model=SurveyBouncedPage,
)
async def list_survey_bounced(
    grad_year: Annotated[int, Path(ge=_GRAD_YEAR_MIN, le=_GRAD_YEAR_MAX)],
    user: RequireSurveysManage,
    session: SessionDep,
    limit: Annotated[
        int, Query(ge=1, le=survey_bounces.BOUNCED_PAGE_MAX)
    ] = survey_bounces.BOUNCED_PAGE_DEFAULT,
) -> SurveyBouncedPage:
    """The alumni whose survey email for this year PERMANENTLY bounced (#858).

    Fed by Resend's ``email.bounced`` webhook (``POST /webhooks/resend``). The
    companion to ``/unreachable``: that one lists people with no usable address
    on file; this one lists people whose address LOOKED usable and was refused
    by the receiving server, so staff can correct it on the profile.

    Permanent ("hard") bounces only -- a temporary one is stored but not listed
    (owner decision). Read-only: listing someone changes nothing about them.
    Emails sent before message ids were recorded cannot be matched, so a year
    surveyed only before this shipped lists nobody.

    Gated like ``/unreachable`` (``surveys.manage``) and AUDITED like the other
    survey name lists (#422): the row records who asked for which year, never
    who was returned.
    """
    page = await survey_bounces.list_bounced(session, grad_year, limit=limit)
    await _log_survey_read(
        session,
        actor_user_id=user.user_id,
        action="read_survey_bounced",
        entity_type="survey_campaign",
        entity_id=grad_year,
        scope=f"graduation_year={grad_year}; limit={limit}",
    )
    return page


@router.get(
    "/campaigns/{grad_year}/held-out",
    response_model=SurveyHeldOutPage,
)
async def list_survey_held_out(
    grad_year: Annotated[int, Path(ge=_GRAD_YEAR_MIN, le=_GRAD_YEAR_MAX)],
    user: EngineerBrowseReadRateLimit,
    session: SessionDep,
    reason: Annotated[
        Literal["suppressed", "already_responded", "unreachable"] | None, Query()
    ] = None,
    limit: Annotated[
        int, Query(ge=1, le=survey_email.HELD_OUT_PAGE_MAX)
    ] = survey_email.HELD_OUT_PAGE_DEFAULT,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> SurveyHeldOutPage:
    """WHO this year's send is holding out, and why (#658).

    `SurveyRecipientBreakdown` gives the three exclusions as counts; this expands
    them into people. It was written for one specific dead end: a campaign was
    deleted and re-sent, the console said "1 already replied within the last
    year", and there was no way to find out who. The behaviour was right —
    retiring a cycle deliberately does not clear the 365-day annual window for
    alumni who actually ANSWERED — but a "1" nobody can expand is not something
    an operator can act on, so the cohort was searched by name until she turned
    up.

    `already_responded` rows carry `last_reply_at`, which is the fact the
    decision turns on: a reply from three months ago is a reason to leave someone
    alone; one that predates a retired campaign may not be. The way to act on it
    is `GET /survey/alumni/{alumni_id}/state` and then, if warranted, `POST
    /survey/alumni/{alumni_id}/reset` — this endpoint changes nothing itself.

    `reason` narrows to one bucket; omit it for all three. `total` is always the
    size of the FULL filtered set, so it can be checked against the matching
    breakdown count — both come from the same predicates and are supposed to be
    identical. Paged (default 200, max 1000) because the responded bucket grows
    for the life of a campaign.

    ENGINEER-GATED (`RequireEngineer`), matching the state/reset pair it exists to
    inform rather than the console's assignable `surveys.manage`. It names alumni
    who replied and when — and it is read as the first half of a decision about
    who receives a real email, exactly like `GET /survey/alumni/{id}/state`, whose
    gate is narrowed for that same reason.

    AUDITED (#422): naming alumni and dating their replies is a disclosure, so
    the read writes a `read_survey_held_out` row recording who asked and for which
    year/bucket/page — never any of the people it returned.
    """
    page = await survey_email.list_held_out(
        session, grad_year, reason=reason, limit=limit, offset=offset
    )
    # Logged AFTER the read so the row only ever records a disclosure that
    # actually happened; a request that raised disclosed nothing to account for.
    await _log_survey_read(
        session,
        actor_user_id=user.user_id,
        action="read_survey_held_out",
        entity_type="survey_campaign",
        entity_id=grad_year,
        scope=(
            f"graduation_year={grad_year}; reason={reason or 'all'}; "
            f"limit={limit}; offset={offset}"
        ),
    )
    return page


# --------------------------------------------------------------- scheduler ----


@router.get("/schedules", response_model=list[SurveyScheduleItem])
async def list_survey_schedules(
    user: RequireSurveysProgress, session: SessionDep
) -> list[SurveyScheduleItem]:
    """All auto-send schedules (newest cohort first) + per-stage sent counts.

    Gated on the read-only progress view (`surveys.progress`, #605) — or
    `surveys.manage`, which includes it — because this is the list the
    Progress tab is drawn from. It carries counts and campaign state only, no
    alumni; the one person it names is the staff member who started each
    campaign (`created_by`, a display name).

    Also backs the engineer Surveys console (which needs who started each
    campaign and when) — the console reads this rather than a second endpoint,
    since it wants exactly this list. The engineer holds every capability, so
    the gate already admits them.

    Carries each running campaign's next send (#562) — the only schedule read
    that does."""
    return await survey_schedule.list_schedules(session, with_next_send=True)


@router.post("/schedules", response_model=SurveyScheduleItem)
async def create_survey_schedule(
    body: SurveyScheduleCreateRequest,
    user: RequireSurveysManage,
    session: SessionDep,
) -> SurveyScheduleItem:
    """Create — or replace — the auto-send schedule for a graduation year."""
    if not _GRAD_YEAR_MIN <= body.graduation_year <= _GRAD_YEAR_MAX:
        raise InvalidRequestError("Graduation year is out of range.")
    item = await survey_schedule.create_schedule(
        session,
        graduation_year=body.graduation_year,
        start_date=body.start_date,
        actor_user_id=user.user_id,
    )
    await survey_campaign_history.ensure_live_rows_quietly(session)
    return item


@router.get(
    "/schedules/{grad_year}/new-cycle/preview",
    response_model=SurveyNewCyclePreview,
)
async def preview_survey_new_cycle(
    grad_year: Annotated[int, Path(ge=_GRAD_YEAR_MIN, le=_GRAD_YEAR_MAX)],
    user: RequireSurveysManage,
    session: SessionDep,
) -> SurveyNewCyclePreview:
    """What starting a new survey cycle for this year would do (#357).

    Read-only: nothing is scheduled and nothing is sent. Backs the confirmation
    shown before the irreversible `new-cycle` call, so staff see how many alumni
    would be emailed — and how many of those already received the current
    cycle — before committing to it."""
    preview = await survey_schedule.preview_new_cycle(session, grad_year)
    if preview is None:
        raise NotFoundError("No schedule exists for that graduation year.")
    return preview


@router.post("/schedules/{grad_year}/new-cycle", response_model=SurveyScheduleItem)
async def start_survey_new_cycle(
    grad_year: Annotated[int, Path(ge=_GRAD_YEAR_MIN, le=_GRAD_YEAR_MAX)],
    body: SurveyNewCycleRequest,
    user: RequireSurveysManage,
    session: SessionDep,
) -> SurveyScheduleItem:
    """Start the NEXT survey campaign for a graduation year (#357).

    Advances the year's cycle, making the whole eligible cohort emailable again
    while every previous cycle's send log stays intact as history. Nothing is
    deleted.

    Deliberately separate from `POST /schedules`, which REPLACES a year's
    schedule without advancing the cycle (Jake, 2026-08-03). That one is the
    "I mistyped the start date" correction and must never re-email anyone; this
    one is the annual re-run and always will. Confirm with the user against
    `new-cycle/preview` first — the send it sets up cannot be recalled.

    409 when the year's current cycle was itself started less than 14 days ago
    (api#736: a second press would abandon its reminders and re-send the first
    survey), unless the body sets `force: true`."""
    item = await survey_schedule.start_new_cycle(
        session,
        graduation_year=grad_year,
        start_date=body.start_date,
        actor_user_id=user.user_id,
        force=body.force,
    )
    if item is None:
        raise NotFoundError("No schedule exists for that graduation year.")
    # The new cycle's campaign row (the old one was frozen inside the advance).
    await survey_campaign_history.ensure_live_rows_quietly(session)
    return item


@router.post("/schedules/bulk", response_model=list[SurveyScheduleItem])
async def create_survey_schedules_bulk(
    body: SurveyScheduleBulkRequest,
    user: RequireSurveysManage,
    session: SessionDep,
) -> list[SurveyScheduleItem]:
    """Create — or replace — the auto-send schedule for many graduation years in
    one call. A duplicate year in the payload resolves to a single row (last one
    wins). Returns the full, refreshed schedule list."""
    for item in body.schedules:
        if not _GRAD_YEAR_MIN <= item.graduation_year <= _GRAD_YEAR_MAX:
            raise InvalidRequestError("Graduation year is out of range.")
    items = await survey_schedule.create_schedules_bulk(
        session,
        items=body.schedules,
        actor_user_id=user.user_id,
    )
    await survey_campaign_history.ensure_live_rows_quietly(session)
    return items


@router.get(
    "/schedules/{grad_year}/non-responders",
    response_model=list[SurveyNonResponder],
)
async def list_survey_non_responders(
    grad_year: Annotated[int, Path(ge=_GRAD_YEAR_MIN, le=_GRAD_YEAR_MAX)],
    user: SurveysBrowseReadRateLimit,
    session: SessionDep,
) -> list[SurveyNonResponder]:
    """Who needs MANUAL follow-up for this year's current campaign (#359).

    The alumni who received all three of this cycle's emails and never replied —
    #151's third step. `SurveyScheduleItem.non_responders` is the same set as a
    count; this is the call sheet behind it, so "N never responded" is something
    staff can act on rather than just read.

    Read-only, and gated like the rest of the console (full access) because it
    returns alumni contact details. Empty list = nobody left to chase; 404 = the
    year has no campaign at all. Cycle-scoped: a previous campaign's
    non-responders are not in here. Audit-logged
    (``read_survey_non_responders``, #591)."""
    items = await survey_schedule.list_non_responders(session, grad_year)
    if items is None:
        raise NotFoundError("No schedule exists for that graduation year.")
    await _log_survey_read(
        session,
        actor_user_id=user.user_id,
        action="read_survey_non_responders",
        entity_type="survey_campaign",
        entity_id=grad_year,
        scope=f"graduation_year={grad_year}; rows={len(items)}",
    )
    return items


def _survey_csv_response(csv_text: str, kind: str, scope: str) -> Response:
    # The filename carries only a fixed kind, the year (a validated int) or
    # "all", and a generated date — never caller free text, which in a
    # Content-Disposition header would be header injection. Same rule as the
    # other exports.
    filename = f"survey_{kind}_{scope}_{datetime.date.today().isoformat()}.csv"
    return Response(
        content=csv_text,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# The literal `no-reply` / `replied` / `needs-follow-up` segments cannot be taken for a graduation
# year: no GET under `/schedules/{grad_year}` has the two-segment `.../export`
# shape. Keep it that way — FastAPI matches in declaration order and would 422
# on the int. The static all-years route of each pair is declared FIRST.
@router.get("/schedules/no-reply/export", response_model=None)
async def export_survey_no_reply_all(
    user: ExportReadRateLimit, session: SessionDep
) -> Response:
    """Every year's "No reply yet" people as one CSV (#836).

    The all-years twin of `GET /schedules/{grad_year}/no-reply/export` — the
    Progress table's totals-row Export. Its row count is the footer's "No reply
    yet" total minus archived alumni, which the file leaves out. Same gate,
    same columns, same audit trail."""
    csv_text = await survey_schedule.export_no_reply_csv(
        session, None, actor_user_id=user.user_id,
        can_edit=user.can_edit_alumni,
    )
    if csv_text is None:  # unreachable: only a single missing year yields None
        raise NotFoundError("No schedule exists for that graduation year.")
    return _survey_csv_response(csv_text, "no_reply", "all")


@router.get("/schedules/{grad_year}/no-reply/export", response_model=None)
async def export_survey_no_reply(
    grad_year: Annotated[int, Path(ge=_GRAD_YEAR_MIN, le=_GRAD_YEAR_MAX)],
    user: ExportReadRateLimit,
    session: SessionDep,
) -> Response:
    """This year's "No reply yet" people as a CSV download (#836).

    The Progress table's "No reply yet" column (`recipients - replied`
    on `SurveyScheduleItem`): emailed in the year's current cycle, with no
    pending, applied or confirmed reply inside the re-survey window that a
    reset has not superseded. A `rejected`-only alum IS in it — a discarded
    submission is not a reply. Built from the same shared predicate as the
    counts, except that archived alumni are left out, as in the follow-up call
    sheet — so the row count is the column minus its archived alumni.

    Not to be confused with `GET /schedules/{grad_year}/non-responders`, the
    manual follow-up call sheet, which also requires all three emails and so is
    a subset of this until the campaign ends.

    Columns: Name, Graduation year, Email, Phone, Emails sent this cycle, Last
    email sent (date), NetID, Employer, Title, Industry, Work City, Work State,
    Work Country (the employer's location), LinkedIn, Last Updated (date the
    record last changed), Profile Link (the app's profile URL; empty when the
    frontend URL is not configured). Formula-injection-safe. Gated by
    `RequireAlumniExport`, not the surveys guard: bulk contact details leave the
    system here, and every file of alumni data does so under that one capability
    (as the event attendee export does). Audit-logged as
    `export_survey_no_reply`. 404 = no campaign for the year. Returns `text/csv`
    as `survey_no_reply_<year>_<YYYY-MM-DD>.csv`."""
    csv_text = await survey_schedule.export_no_reply_csv(
        session, grad_year, actor_user_id=user.user_id,
        can_edit=user.can_edit_alumni,
    )
    if csv_text is None:
        raise NotFoundError("No schedule exists for that graduation year.")
    return _survey_csv_response(csv_text, "no_reply", str(grad_year))


@router.get("/schedules/replied/export", response_model=None)
async def export_survey_replied_all(
    user: ExportReadRateLimit, session: SessionDep
) -> Response:
    """Every year's "Replied" people as one CSV (#605).

    The all-years twin of `GET /schedules/{grad_year}/replied/export`. Its row
    count is the summed `replied` column minus archived alumni, which the file
    leaves out. Same gate, same columns, same audit trail."""
    csv_text = await survey_schedule.export_replied_csv(
        session, None, actor_user_id=user.user_id,
        can_edit=user.can_edit_alumni,
    )
    if csv_text is None:  # unreachable: only a single missing year yields None
        raise NotFoundError("No schedule exists for that graduation year.")
    return _survey_csv_response(csv_text, "replied", "all")


@router.get("/schedules/{grad_year}/replied/export", response_model=None)
async def export_survey_replied(
    grad_year: Annotated[int, Path(ge=_GRAD_YEAR_MIN, le=_GRAD_YEAR_MAX)],
    user: ExportReadRateLimit,
    session: SessionDep,
) -> Response:
    """This year's "Replied" people as a CSV download (#605).

    The Progress table's `replied` column — the same people the
    `GET /schedules/{grad_year}/responders` "replied" hover lists: emailed in
    the year's current cycle with a pending, applied or confirmed reply inside
    the re-survey window that a reset has not superseded. A `rejected`-only alum
    is NOT in it (they are in the no-reply file). Archived alumni are left out,
    as in the no-reply file, so the row count is the column minus its archived
    alumni.

    Columns: every no-reply column (Name, Graduation year, Email, Phone, Emails
    sent this cycle, Last email sent, NetID, Employer, Title, Industry, Work
    City, Work State, Work Country, LinkedIn, Last Updated, Profile Link), then
    Mailing Address 1, Mailing Address 2, Mailing City, Mailing State, Mailing
    Zip, Mailing Country. Formula-injection-safe. Gated by `RequireAlumniExport`
    (via the shared export rate limit) for the same reason as the no-reply file.
    Audit-logged as `export_survey_replied`. 404 = no campaign for the year.
    Returns `text/csv` as `survey_replied_<year>_<YYYY-MM-DD>.csv`."""
    csv_text = await survey_schedule.export_replied_csv(
        session, grad_year, actor_user_id=user.user_id,
        can_edit=user.can_edit_alumni,
    )
    if csv_text is None:
        raise NotFoundError("No schedule exists for that graduation year.")
    return _survey_csv_response(csv_text, "replied", str(grad_year))


@router.get("/schedules/needs-follow-up/export", response_model=None)
async def export_survey_needs_follow_up_all(
    user: ExportReadRateLimit, session: SessionDep
) -> Response:
    """Every year's "Needs follow-up" people as one CSV (#889).

    The all-years twin of `GET /schedules/{grad_year}/needs-follow-up/export`.
    Its row count is the summed `non_responders` column minus archived alumni,
    which the file leaves out. Same gate, same columns, same audit trail."""
    csv_text = await survey_schedule.export_needs_follow_up_csv(
        session, None, actor_user_id=user.user_id,
        can_edit=user.can_edit_alumni,
    )
    if csv_text is None:  # unreachable: only a single missing year yields None
        raise NotFoundError("No schedule exists for that graduation year.")
    return _survey_csv_response(csv_text, "needs_follow_up", "all")


@router.get("/schedules/{grad_year}/needs-follow-up/export", response_model=None)
async def export_survey_needs_follow_up(
    grad_year: Annotated[int, Path(ge=_GRAD_YEAR_MIN, le=_GRAD_YEAR_MAX)],
    user: ExportReadRateLimit,
    session: SessionDep,
) -> Response:
    """This year's "Needs follow-up" people as a CSV download (#889).

    The Progress table's "Needs follow-up" column (`non_responders` on
    `SurveyScheduleItem`): received all three of the year's current-cycle
    emails and never replied — the same people as the call sheet
    `GET /schedules/{grad_year}/non-responders`, built from the same select as
    the count. Archived alumni are left out, as on the call sheet, so the row
    count is the column minus its archived alumni.

    Columns: the no-reply file's (Name, Graduation year, Email, Phone, Emails
    sent this cycle, Last email sent, NetID, Employer, Title, Industry, Work
    City, Work State, Work Country, LinkedIn, Last Updated, Profile Link).
    Formula-injection-safe. Gated by `RequireAlumniExport` (via the shared
    export rate limit) for the same reason as the no-reply file. Audit-logged
    as `export_survey_needs_follow_up`. 404 = no campaign for the year. Returns
    `text/csv` as `survey_needs_follow_up_<year>_<YYYY-MM-DD>.csv`."""
    csv_text = await survey_schedule.export_needs_follow_up_csv(
        session, grad_year, actor_user_id=user.user_id,
        can_edit=user.can_edit_alumni,
    )
    if csv_text is None:
        raise NotFoundError("No schedule exists for that graduation year.")
    return _survey_csv_response(csv_text, "needs_follow_up", str(grad_year))


@router.get(
    "/schedules/{grad_year}/responders",
    response_model=SurveyResponders,
)
async def list_survey_responders(
    grad_year: Annotated[int, Path(ge=_GRAD_YEAR_MIN, le=_GRAD_YEAR_MAX)],
    user: SurveysProgressBrowseReadRateLimit,
    session: SessionDep,
) -> SurveyResponders:
    """Who is behind this year's `replied` and `confirmed` counts (#836).

    The Progress tab shows those two counts per year; hovering one lists the
    names. Same population as the counts on `SurveyScheduleItem` — current
    cycle, re-survey window, not superseded by a reset, distinct alumni — so
    each list is exactly as long as the number it hangs off.

    Gated like `GET /schedules` (the counts it expands): the read-only
    `surveys.progress` view, or `surveys.manage` (#605). Returns only an id, a
    display name and a fill time per alum — no contact details, which is why it
    can sit on the read-only gate while the non-responders call sheet cannot. 404 = the year
    has no campaign at all; two empty lists = nobody has answered yet.
    Audit-logged (``read_survey_responders``, #591)."""
    result = await survey_schedule.list_responders(session, grad_year)
    if result is None:
        raise NotFoundError("No schedule exists for that graduation year.")
    await _log_survey_read(
        session,
        actor_user_id=user.user_id,
        action="read_survey_responders",
        entity_type="survey_campaign",
        entity_id=grad_year,
        scope=f"graduation_year={grad_year}",
    )
    return result


@router.post("/schedules/{grad_year}/pause", response_model=SurveyScheduleItem)
async def pause_survey_schedule(
    grad_year: Annotated[int, Path(ge=_GRAD_YEAR_MIN, le=_GRAD_YEAR_MAX)],
    user: RequireSurveysManage,
    session: SessionDep,
) -> SurveyScheduleItem:
    """Pause a graduation year's schedule — sending stops until it is resumed.

    The reversible stop, alongside the terminal `cancel`; same full-access gate,
    since a routine "hold this cohort for a few days" is less drastic than the
    cancel already available here. Pausing an already-paused campaign succeeds
    unchanged; pausing a completed or cancelled one is a 409."""
    item = await survey_schedule.pause_schedule(
        session, grad_year, actor_user_id=user.user_id
    )
    if item is None:
        raise NotFoundError("No schedule exists for that graduation year.")
    return item


@router.post("/schedules/{grad_year}/resume", response_model=SurveyScheduleItem)
async def resume_survey_schedule(
    grad_year: Annotated[int, Path(ge=_GRAD_YEAR_MIN, le=_GRAD_YEAR_MAX)],
    user: RequireSurveysManage,
    session: SessionDep,
) -> SurveyScheduleItem:
    """Resume a paused schedule where its cadence left off.

    `start_date` is shifted forward by however long it was paused, so the stage
    the cron sends next is the one that was due when it stopped — a pause never
    silently ages a campaign past its reminder windows. Resuming a campaign that
    is already running succeeds unchanged; resuming a completed or cancelled one
    is a 409 (cancel stays terminal)."""
    item = await survey_schedule.resume_schedule(
        session, grad_year, actor_user_id=user.user_id
    )
    if item is None:
        raise NotFoundError("No schedule exists for that graduation year.")
    return item


@router.post("/schedules/pause-all", response_model=SurveySchedulePauseAllResult)
async def pause_all_survey_schedules(
    user: RequireEngineer, session: SessionDep
) -> SurveySchedulePauseAllResult:
    """Pause EVERY running survey campaign at once — the reversible kill switch.

    Sits beside `cancel-all` in the engineer console and is gated the same way
    (RequireEngineer): a blanket stop of every cohort is a maintenance action
    whatever its reversibility. Each paused year can be resumed individually and
    picks its cadence up where it stopped. Returns the count + the years paused
    so the console can report exactly what it stopped; calling it with nothing
    running succeeds and reports 0."""
    return await survey_schedule.pause_all_schedules(
        session, actor_user_id=user.user_id
    )


@router.post("/schedules/{grad_year}/cancel", response_model=SurveyScheduleItem)
async def cancel_survey_schedule(
    grad_year: Annotated[int, Path(ge=_GRAD_YEAR_MIN, le=_GRAD_YEAR_MAX)],
    user: RequireSurveysManage,
    session: SessionDep,
) -> SurveyScheduleItem:
    """Cancel a graduation year's schedule — no further sends.

    Terminal, and non-destructive: the row stays with its `cycle_seq`, next to
    the send log it explains. This is what a campaign that has already emailed
    people gets instead of `DELETE` below (#398). Audited."""
    item = await survey_schedule.cancel_schedule(
        session, grad_year, actor_user_id=user.user_id
    )
    if item is None:
        raise NotFoundError("No schedule exists for that graduation year.")
    return item


@router.delete("/schedules/{grad_year}", response_model=SurveyScheduleDeleteResult)
async def delete_survey_schedule(
    grad_year: Annotated[int, Path(ge=_GRAD_YEAR_MIN, le=_GRAD_YEAR_MAX)],
    user: RequireEngineer,
    session: SessionDep,
) -> SurveyScheduleDeleteResult:
    """Remove a survey campaign — ANY campaign, whatever its status (#398).

    For the campaign scheduled against the wrong year, or created by mistake:
    pausing hid it, but the row stayed forever. This removes it, and with it any
    future send (the cron only ever selects rows that exist). No status is
    exempt — `scheduled`, `active`, `paused`, `completed` and `cancelled` all
    delete. The first cut refused any campaign that had ever emailed anyone,
    which in practice meant every real one.

    DELETES NO HISTORY. `survey_send_log` and `survey_responses` are not touched
    here or anywhere in this path — a "delete campaign" that took the alumni's
    submitted answers with it is precisely what Jake ruled out on #395 the same
    day. The response says how many of each were kept.

    What it does instead of refusing: RETIRES the campaign's cycle. The deleted
    row's `cycle_seq` is recorded in `survey_campaign_retirement`, and the next
    campaign for that year starts above it — so the alumni this one emailed are
    eligible again, and the send log's unique key cannot refuse their new rows.
    Without that, deleting the row would leave the send-log rows looking like the
    current cycle's and the next campaign would find everyone already emailed and
    send to nobody (#357). Alumni who ANSWERED stay held out by the 365-day
    annual window, exactly as after a new cycle.

    `POST /schedules/{year}/cancel` is still here and still distinct: it stops a
    live campaign and KEEPS it listed with its counts.

    Engineer-gated like the other maintenance controls (pause-all / cancel-all /
    per-alumnus reset) rather than `surveys.manage`, which is assignable."""
    result = await survey_schedule.delete_schedule(
        session, grad_year, actor_user_id=user.user_id
    )
    if result is None:
        raise NotFoundError("No schedule exists for that graduation year.")
    return result


@router.post("/schedules/cancel-all", response_model=SurveyScheduleCancelAllResult)
async def cancel_all_survey_schedules(
    user: RequireEngineer, session: SessionDep
) -> SurveyScheduleCancelAllResult:
    """Stop EVERY running survey campaign at once — the engineer kill switch.

    Cancels all scheduled/active schedules in one statement, which is what stops
    the daily cron sending (it only picks up those two statuses). Deliberately
    narrower than the full-access per-year cancel: a blanket stop of every cohort
    is a maintenance action, so it is engineer-gated (RequireEngineer) like the
    rest of the engineer console. Returns the count + the years cancelled so the
    console can report exactly what it stopped; calling it with nothing running
    succeeds and reports 0."""
    return await survey_schedule.cancel_all_schedules(
        session, actor_user_id=user.user_id
    )


# ------------------------------------------- per-alumnus campaign reset -------


@router.get(
    "/alumni/{alumni_id}/state",
    response_model=SurveyAlumniState,
)
async def survey_alumnus_state(
    alumni_id: int,
    user: RequireEngineer,
    session: SessionDep,
) -> SurveyAlumniState:
    """One alumnus's survey state: what was emailed, what came back, and what is
    holding them out of the next send (#395).

    Read-only, and the REQUIRED first half of the reset below — the engineer has
    to be able to see that someone looks "blocked" only because they legitimately
    replied three months ago, in which case re-asking them may not be wanted.
    `blocked_reasons` says so in plain words; empty means a reset would change
    nothing at all.

    Engineer-gated (`RequireEngineer` = the non-assignable `engineer`
    capability), matching its twin below: the read exists to inform that one
    decision, so widening it would only invite the reset to be run blind.

    AUDITED (#422): this is a named alumnus's survey history, so the read writes a
    `read_survey_alumni_state` row saying who looked at whose record — the reset
    below was already audited, and the read that justifies it now is too. The row
    carries the alumni_id and nothing the response returned.
    """
    state = await survey_reset.get_state(session, alumni_id)
    # After the read: a 404 for an alumnus who does not exist disclosed nothing.
    await _log_survey_read(
        session,
        actor_user_id=user.user_id,
        action="read_survey_alumni_state",
        entity_type="alumni",
        entity_id=alumni_id,
    )
    return state


@router.post("/alumni/{alumni_id}/reset", response_model=SurveyResetResult)
async def survey_reset_alumnus(
    alumni_id: int,
    user: RequireEngineer,
    session: SessionDep,
) -> SurveyResetResult:
    """Make ONE alumnus surveyable again (#395) — the UI replacement for
    hand-running DELETE statements, which now deletes nothing itself.

    DESTROYS NOTHING (Jake, 2026-08-05). It records a reset in
    `survey_reset_log`; their submitted answers, the record of the emails sent to
    them, and any staged survey photo all stay in the database and on their
    profile. A `pending` answer stays pending and stays in the review queue.
    Eligibility queries stop counting what predates the reset — that is the
    entire effect. Callers must show `GET /survey/alumni/{alumni_id}/state`
    first, because a reset that unblocks nothing is simply noise.

    Gated on `RequireEngineer` — the `engineer` capability, which is the one
    capability the permission editor cannot grant to another role. Deliberately
    NOT `surveys.manage`: that capability IS assignable, and this button decides
    who receives a real email, so it stays with the maintenance controls
    (pause-all / cancel-all) rather than with response review.

    Scoped to exactly one alumnus. There is no bulk or cohort variant; the annual
    cohort re-run is `POST /schedules/{grad_year}/new-cycle`.
    """
    return await survey_reset.reset_alumnus(
        session, alumni_id, actor_user_id=user.user_id
    )


# ------------------------------------------- one-off send (api#669) ----------


@router.get(
    "/alumni/{alumni_id}/one-off",
    response_model=SurveyOneOffPreview,
)
async def survey_one_off_preview(
    alumni_id: Annotated[int, Path(ge=1, le=2**63 - 1)],
    user: RequireAlumniEdit,
    session: SessionDep,
) -> SurveyOneOffPreview:
    """What the profile's "Send survey" button would do for this alum.

    Who it goes to (name + the ONE address: personal, then work), when they were
    last sent a survey of any kind, and -- when it can't be sent -- why
    (deceased / Do Not Contact, no usable email, no graduation year, their
    class's campaign paused or stopped). Sends nothing.

    Gated like the profile's Edit button (`alumni.edit`)."""
    return await survey_one_off.get_preview(session, alumni_id)


@router.post(
    "/alumni/{alumni_id}/one-off",
    response_model=SurveyOneOffResult,
)
async def survey_one_off_send(
    alumni_id: Annotated[int, Path(ge=1, le=2**63 - 1)],
    user: SurveyOneOffSendRateLimit,
    session: SessionDep,
    body: Annotated[SurveyOneOffSendRequest | None, Body()] = None,
) -> SurveyOneOffResult | JSONResponse:
    """Send the survey to this ONE alum now (a REAL send -- there is no dry run;
    `GET` this same path is the preview).

    Same email, copy and 7-day link as the class send, and the same day-7 and
    day-14 reminders if they don't reply. It is NOT the class campaign: it is
    logged apart from `survey_send_log`, so it never uses up, completes or
    blocks their class's one-time send, and the class send still emails them.

    Counts toward the daily/monthly send cap, takes the send lock, and is
    refused (409, nothing sent) when they can't be sent to, the cap is spent,
    another send is running, or their class's campaign is paused or stopped.
    Re-sending to the same person is allowed, but within 24 hours of their last
    survey email (class or one-off) only with `{"confirm_resend": true}`;
    without it the answer is 409 with `error.code` = `resend_confirm_required`
    and `error.last_sent_at` (ISO 8601), and nothing is sent. A fourth one-off to
    the same person within 24 hours is refused (409) even with it. Audited on the
    alum's record.

    Gated like the profile's Edit button (`alumni.edit`), and braked to 10 sends
    per editor per 10 minutes (429)."""
    try:
        return await survey_one_off.send_one_off(
            session,
            alumni_id,
            actor_user_id=user.user_id,
            confirm_resend=bool(body and body.confirm_resend),
        )
    except survey_one_off.ResendNeedsConfirm as exc:
        return JSONResponse(
            status_code=409,
            content={
                "error": {
                    "code": survey_one_off.REASON_RESEND_CONFIRM,
                    "message": exc.message,
                    "last_sent_at": exc.last_sent_at.isoformat(),
                }
            },
        )


async def _run_cron(request: Request, session: AsyncSession) -> SurveyScheduleRunSummary:
    """Send scheduler cron core — NOT login-gated (Vercel Cron can't log in).

    Authorized only by a shared secret: the request must carry
    ``Authorization: Bearer <CRON_SECRET>``. Vercel Cron sends exactly this header
    automatically when ``CRON_SECRET`` is set as a project env var. Any other (or
    absent) credential → 401. When ``CRON_SECRET`` is unset the endpoint rejects
    everything, so it is never open by default.
    """
    verify_cron_secret(request)
    try:
        return await survey_schedule.run_due_schedules(session)
    finally:
        # Campaign-history upkeep runs on every cron call, after the send and
        # whatever its outcome. It never raises, so it cannot change the
        # send's result.
        await survey_campaign_history.run_upkeep(session)


@router.post("/cron/run", response_model=SurveyScheduleRunSummary)
async def survey_cron_run(
    request: Request, session: SessionDep
) -> SurveyScheduleRunSummary:
    """Run the survey send scheduler (POST). See :func:`_run_cron`."""
    return await _run_cron(request, session)


@router.get(
    "/cron/run", response_model=SurveyScheduleRunSummary, include_in_schema=False
)
async def survey_cron_run_get(
    request: Request, session: SessionDep
) -> SurveyScheduleRunSummary:
    """GET variant — Vercel Cron invokes the path with a GET."""
    return await _run_cron(request, session)
