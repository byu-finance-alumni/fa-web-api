"""Alumni CRUD routes.

Reads require view access (any role). Editing an EXISTING alumnus and their
nested records (employment, education, leadership, tags, status labels, tasks,
event attendance) requires edit access (``student`` and up, via
``RequireAlumniEdit``). Logging or amending an interaction is its OWN capability
(``RequireInteractionsCreate``, #379) held by every role.

The blanket ``RequireFullAccess`` guard is gone (#379); the write/egress
surfaces it used to cover each have their own capability, so an engineer can
hand out one without the rest:

  * ``RequireAlumniCreate``  — create an alumnus (and the pre-save hygiene check)
  * ``RequireAlumniArchive`` — archive / restore
  * ``RequireAlumniImport``  — the new-record and bulk-update importers
  * ``RequireAlumniExport``  — every file of alumni data leaving the system,
    including the single-profile export and the cohort download used to prepare
    a bulk update
  * ``RequireAlumniPhotos``  — headshot upload / replace / remove and bulk import

``DELETE`` on an alumnus is a soft-delete (archive), never a hard delete — audit
history depends on retained records.
"""

import asyncio
import contextlib
import datetime
import posixpath
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile, status
from fastapi.responses import JSONResponse, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies.auth import (
    PermissionConfig,
    RequireAlumniArchive,
    RequireAlumniCreate,
    RequireAlumniEdit,
    RequireAlumniExport,
    RequireAlumniImport,
    RequireAlumniPhotos,
    RequireViewAccess,
)
from app.api.params import IdPath
from app.core.capabilities import Capability, effective_capabilities
from app.core.database import get_session
from app.core.dropdowns import (
    COMMENT_FILTER_SURVEY,
    EMPLOYMENT_STATUSES,
    CommentFilter,
    parse_designation_tokens,
)
from app.core.errors import InvalidRequestError, NotFoundError, ServiceError
from app.core.friend_id import parse_friend_id
from app.core.rate_limit import (
    BrowseReadRateLimit,
    BulkHeadshotRateLimit,
    EmploymentWriteRateLimit,
    ExportReadRateLimit,
    HeadshotWriteRateLimit,
    InteractionWriteRateLimit,
    TaskWriteRateLimit,
    read_rate_limiter,
)
from app.core.security import AuthorizationError
from app.models.alumni import Alumni
from app.repositories.alumni import SURVEY_CADENCE
from app.schemas.alumni import (
    _YEAR_MAX as _GRAD_YEAR_MAX,
)
from app.schemas.alumni import (
    _YEAR_MIN as _GRAD_YEAR_MIN,
)
from app.schemas.alumni import (
    VIEW_ONLY_HIDDEN_FIELDS,
    AlumniCreateFull,
    AlumniListItem,
    AlumniLocation,
    AlumniPage,
    AlumniRead,
    AlumniUpdateFull,
    AlumniWriteResult,
    HeadshotUrls,
    minimize_alumni_read,
)
from app.schemas.alumni_export import (
    SEARCH_TEXT_MAX_LENGTH,
    AlumniExportFilters,
    AlumniExportRequest,
    ExportColumnCatalog,
)
from app.schemas.auth import UserContext
from app.schemas.filters import FilterOptions
from app.schemas.imports import (
    AlumniHygienePreview,
    AlumniImportPreview,
    AlumniImportResult,
    AlumniUpdatePreview,
    AlumniUpdateResult,
    HeadshotBulkConfirmRequest,
    HeadshotBulkItem,
    HeadshotBulkResult,
    HeadshotBulkUploadRequest,
    HeadshotBulkUploadTarget,
    HeadshotBulkUploadUrls,
)
from app.schemas.profile import (
    CustomEngagementCreate,
    CustomEngagementRead,
    EducationCreate,
    EducationRead,
    EducationUpdate,
    EmploymentHistoryCreate,
    EmploymentHistoryRead,
    EmploymentHistoryUpdate,
    EventAttendanceCreate,
    EventAttendedRead,
    InteractionCreate,
    InteractionRead,
    InteractionUpdate,
    LeadershipCreate,
    LeadershipRead,
    LeadershipUpdate,
    ProfileRead,
    StatusLabelCreate,
    TagCreate,
    TaskCompleteUpdate,
    TaskCreate,
    TaskRead,
)
from app.services import alumni as service
from app.services import (
    alumni_export,
    geo_search,
    headshot_index,
    hygiene,
    images,
    import_csv,
    secondary_industry_groups,
    supabase_storage,
)
from app.services import profile as profile_service

router = APIRouter(prefix="/alumni", tags=["alumni"])

SessionDep = Annotated[AsyncSession, Depends(get_session)]


def _has_full_access(user: UserContext) -> bool:
    """full_access-and-up (engineer / super_admin / full_access): the tier that
    may see archived rows and use the contact-PII filters."""
    return user.sees_archived


# The repeatable/CSV ``designations`` query param (#404) is normalized +
# validated by ``dropdowns.parse_designation_tokens`` (values: DESIGNATION_TOKENS
# = CFP / CFA / CPA) — the SAME parser the export body runs, so the list and the
# export can't disagree about what a designation filter means (#366).


@router.get("", response_model=AlumniPage)
async def list_alumni(
    user: BrowseReadRateLimit,
    session: SessionDep,
    q: Annotated[
        str | None,
        Query(
            max_length=SEARCH_TEXT_MAX_LENGTH,
            description=(
                "Free-text search over names, external ids, designations, "
                "current employer / title / city / state / country / industry "
                "and past employers. Tolerant of case, accents, punctuation, "
                "spacing ('newyork' finds New York) and misspellings "
                "('goldman schs' finds Goldman Sachs). Filler words are ignored; "
                "'at <x>' narrows to employers and 'in <x>' to places/industries."
            )
        ),
    ] = None,
    net_id: Annotated[
        str | None,
        Query(
            max_length=SEARCH_TEXT_MAX_LENGTH,
            description="Net ID — case-insensitive partial match.",
        ),
    ] = None,
    first_name: Annotated[
        str | None,
        Query(
            max_length=SEARCH_TEXT_MAX_LENGTH,
            description="First name — case-insensitive partial match.",
        ),
    ] = None,
    last_name: Annotated[
        str | None,
        Query(
            max_length=SEARCH_TEXT_MAX_LENGTH,
            description="Last name — case-insensitive partial match.",
        ),
    ] = None,
    preferred_name: Annotated[
        str | None,
        Query(
            max_length=SEARCH_TEXT_MAX_LENGTH,
            description="Preferred first name — case-insensitive partial match.",
        ),
    ] = None,
    email: Annotated[
        str | None,
        Query(
            max_length=SEARCH_TEXT_MAX_LENGTH,
            description="Email (personal or work) — case-insensitive partial match.",
        ),
    ] = None,
    graduation_year: int | None = None,
    grad_year_min: int | None = None,
    grad_year_max: int | None = None,
    # "Class of" range (fa-web-app#959): the Marriott class year, inclusive.
    graduation_class_min: Annotated[
        int | None,
        Query(
            ge=_GRAD_YEAR_MIN,
            le=_GRAD_YEAR_MAX,
            description="'Class of' year, from (inclusive).",
        ),
    ] = None,
    graduation_class_max: Annotated[
        int | None,
        Query(
            ge=_GRAD_YEAR_MIN,
            le=_GRAD_YEAR_MAX,
            description="'Class of' year, to (inclusive).",
        ),
    ] = None,
    deceased: Annotated[bool | None, Query(description="Filter by deceased flag.")] = None,
    gender: Annotated[
        Literal["M", "F"] | None,
        Query(
            description=(
                "Gender facet (#360): 'M' or 'F'. Combinable with the industry "
                "filter (and every other filter). Matches on the first letter of "
                "the stored gender value, so 'Male'/'M' and 'Female'/'F' both match."
            )
        ),
    ] = None,
    industry_group: Annotated[
        Literal["unknown", "other"] | None,
        Query(
            description=(
                "Industry-bucket facet (#351/#352) for the dashboard drill-downs: "
                "'unknown' — alumni with a blank/missing primary industry; 'other' "
                "— alumni whose primary industry is NOT one of the canonical "
                "finance industries (the 'Other' bucket). Distinct from the exact "
                "'industry' facet, which matches a specific industry name."
            )
        ),
    ] = None,
    employer: Annotated[
        list[str] | None,
        Query(description="Current employer(s) — repeatable (OR), exact match."),
    ] = None,
    past_employer: Annotated[
        list[str] | None,
        Query(description="Prior employer(s) from employment history — repeatable."),
    ] = None,
    industry: Annotated[
        list[str] | None,
        Query(
            description=(
                "PRIMARY industry / work area — repeatable (OR), exact match. "
                "Narrowed to the primary column (#584): it no longer also matches "
                "the secondary industry — use 'secondary_industry' for that."
            )
        ),
    ] = None,
    secondary_industry: Annotated[
        list[str] | None,
        Query(
            description=(
                "SECONDARY industry / work area (#584) — repeatable (OR), exact "
                "match. Combined with 'industry' it AND-s: primary is X AND "
                "secondary is Y."
            )
        ),
    ] = None,
    secondary_industry_group: Annotated[
        list[str] | None,
        Query(
            description=(
                "SECONDARY industry GROUP (fa-web-app#936) — repeatable (OR). "
                "Matches every stored spelling that folds into the named group: "
                "case and spacing are ignored, detail after ' - ', ':', ',' or "
                "'(' is dropped, a known name followed by more words folds into "
                "it, and anything starting with 'Healthcare' is Healthcare. The "
                "same grouping the dashboard's Other table counts with."
            )
        ),
    ] = None,
    no_secondary_industry: Annotated[
        bool,
        Query(
            description=(
                "Only alumni with NO current secondary industry (blank or "
                "unset) — the 'No secondary industry' row of the dashboard's "
                "Other table (fa-web-app#936). OR-ed with "
                "'secondary_industry_group' when both are given."
            )
        ),
    ] = False,
    title: Annotated[
        list[str] | None,
        Query(description="Current job title(s) — repeatable, exact match."),
    ] = None,
    seniority: Annotated[
        list[str] | None,
        Query(description="Seniority level(s) — repeatable, exact match."),
    ] = None,
    employment_status: Annotated[
        list[str] | None,
        Query(
            description=(
                "Employment status(es) (#584) — repeatable (OR), exact match. "
                "Canonical values: " + ", ".join(EMPLOYMENT_STATUSES) + ". The "
                "column is free text and also holds off-list legacy values, so "
                "anything on file is accepted; "
                "'filter-options.employment_statuses' lists what actually exists "
                "in the data."
            )
        ),
    ] = None,
    city: Annotated[
        list[str] | None,
        Query(description="Current city/cities — repeatable, exact match."),
    ] = None,
    state: Annotated[
        list[str] | None,
        Query(description="Current state(s) — repeatable, exact match."),
    ] = None,
    country: Annotated[
        list[str] | None,
        Query(description="Current work country/countries — repeatable, exact match."),
    ] = None,
    region: Annotated[
        list[str] | None,
        Query(
            description=(
                "US region(s) derived from the work state (#283) — repeatable, "
                "exact match. Same stored value the geography map shades by."
            )
        ),
    ] = None,
    past_title: Annotated[
        list[str] | None,
        Query(
            description="Prior job title(s) from employment history — repeatable."
        ),
    ] = None,
    university: Annotated[
        list[str] | None,
        Query(description="University/universities from education history — repeatable."),
    ] = None,
    degree: Annotated[
        list[str] | None,
        Query(
            description=(
                "Degree(s) from education history — repeatable, exact match. "
                "Distinct from 'graduate_degree', which only asks whether the "
                "alumnus holds one at all."
            )
        ),
    ] = None,
    major: Annotated[
        list[str] | None,
        Query(description="Major(s) from education history — repeatable, exact match."),
    ] = None,
    worked_in_year: Annotated[
        int | None,
        Query(
            ge=1900,
            le=2200,
            description=(
                "Held any role covering this calendar year. A history row with "
                "no end year counts as still running."
            ),
        ),
    ] = None,
    tag: Annotated[
        list[str] | None,
        Query(description="Engagement tag(s) — repeatable, exact match."),
    ] = None,
    status_label: Annotated[
        list[str] | None,
        Query(description="Status label(s) — repeatable, exact match."),
    ] = None,
    leadership_role: Annotated[
        list[str] | None,
        Query(description="Finance Society leadership role(s) — repeatable."),
    ] = None,
    survey_status: Annotated[
        list[str] | None,
        Query(description="Survey status value(s) — repeatable, exact match."),
    ] = None,
    needs_survey: Annotated[
        bool,
        Query(
            description=(
                "'Needs surveying' view (admin tier and up only): alumni DUE for "
                "the biennial survey — never completed one, or whose most-recent "
                "completion is older than 2 years. The 2-year threshold is "
                "computed server-side. Forbidden for student / view_only roles "
                "(403)."
            )
        ),
    ] = False,
    contacted_after: Annotated[
        datetime.date | None,
        Query(description="Only alumni with an interaction on/after this date."),
    ] = None,
    contacted_before: Annotated[
        datetime.date | None,
        Query(description="Only alumni NOT contacted since this date (stale)."),
    ] = None,
    never_contacted: Annotated[
        bool, Query(description="Only alumni with no logged interactions.")
    ] = False,
    attended_event: Annotated[
        bool, Query(description="Only alumni who attended at least one event.")
    ] = False,
    spoke_after: Annotated[
        datetime.date | None,
        Query(
            description=(
                "Only alumni who served as a guest speaker at an event held "
                "on/after this date (matches the dashboard 'Guest speakers this "
                "month' KPI)."
            )
        ),
    ] = None,
    spoke_before: Annotated[
        datetime.date | None,
        Query(
            description=(
                "Only alumni who served as a guest speaker at an event held "
                "on/before this date."
            )
        ),
    ] = None,
    donor: Annotated[bool, Query(description="Only PIFF donors.")] = False,
    mentor_willing: Annotated[bool, Query(description="Only alumni willing to mentor.")] = False,
    guest_speaker_willing: Annotated[
        bool, Query(description="Only alumni willing to guest speak.")
    ] = False,
    cfp: Annotated[
        bool, Query(description="Only alumni holding the CFP designation.")
    ] = False,
    cfa: Annotated[
        bool, Query(description="Only alumni holding the CFA designation.")
    ] = False,
    cpa: Annotated[
        bool, Query(description="Only alumni holding the CPA designation.")
    ] = False,
    designations: Annotated[
        list[str] | None,
        Query(
            description=(
                "Professional-designation filter (#404): repeatable or "
                "comma-separated, values among CFP, CFA, CPA (case-insensitive). "
                "Returns alumni holding ANY of the requested designations (OR). "
                "An unknown value is a 422."
            )
        ),
    ] = None,
    graduate_degree: Annotated[
        bool, Query(description="Only alumni with a graduate degree recorded.")
    ] = False,
    missing_email: Annotated[
        bool,
        Query(description="Only alumni with no contact-info email on file."),
    ] = False,
    missing_employer: Annotated[
        bool,
        Query(description="Only alumni with no current employer on file."),
    ] = False,
    missing_phone: Annotated[
        bool,
        Query(description="Only alumni with no phone number on file."),
    ] = False,
    missing_linkedin: Annotated[
        bool,
        Query(
            description=(
                "Only alumni with no LinkedIn URL on file (#775). A blank or "
                "whitespace-only value counts as missing."
            )
        ),
    ] = False,
    missing_photo: Annotated[
        bool,
        Query(
            description=(
                "Only alumni with no headshot stored (#775). A headshot is an "
                "object in the private 'headshots' bucket keyed by the "
                "alumnus's net ID, so this is answered from ONE cached bucket "
                "listing (up to 5 minutes stale), never a per-row storage "
                "check. NOTE: alumni with NO net ID are INCLUDED - there is "
                "no key to store a photo under, so they cannot have one. "
                "Staged survey "
                "photos awaiting review do not count as a headshot."
            )
        ),
    ] = False,
    duplicate: Annotated[
        bool,
        Query(description="Only alumni flagged as duplicate candidates."),
    ] = False,
    include_archived: bool = False,
    kind: Annotated[
        Literal["alumni", "friend", "all"],
        Query(
            description=(
                "Which records to return (#218): 'alumni' (default) — only "
                "graduates (is_alumni=true); 'friend' — only friends of the "
                "program (is_alumni=false); 'all' — both. Defaults to 'alumni' so "
                "the Alumni page is unchanged."
            )
        ),
    ] = "alumni",
    near: Annotated[
        str | None,
        Query(
            max_length=SEARCH_TEXT_MAX_LENGTH,
            description=(
                "Natural-language location search (#358): a place phrase such as "
                "'near Los Angeles, CA', 'within 50 miles of Provo', or a region "
                "alias like 'Bay Area'. Resolved to a set of nearby cities via the "
                "geocoding module; results are restricted to alumni located there. "
                "An unresolvable phrase falls back to the normal (non-location) "
                "search and the response's 'location.resolved' is false."
            )
        ),
    ] = None,
    radius: Annotated[
        float | None,
        Query(
            ge=1,
            le=3000,
            description=(
                "Optional radius override (miles) for the 'near' location search. "
                "When provided it overrides the radius inferred from the phrase."
            ),
        ),
    ] = None,
    sort: Annotated[
        Literal[
            "relevance",
            "name",
            "grad_desc",
            "grad_asc",
            "industry",
            "city",
            "state",
            "employer",
            "gender",
            "updated",
        ]
        | None,
        Query(
            description=(
                "Sort order: relevance | name | grad_desc | grad_asc | industry | "
                "city | state | employer | gender | updated. Omitted means "
                "relevance when a free-text 'q' is given (best match first) and "
                "name otherwise."
            )
        ),
    ] = None,
    comment_filter: Annotated[
        CommentFilter | None,
        Query(
            description=(
                "Only alumni who left a comment: 'survey_comment' (an approved "
                "survey response with a comment) or 'any_note' (any note on the "
                "profile, including staff notes). 'survey_comment' is ignored for "
                "a caller who can't edit alumni."
            )
        ),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AlumniPage:
    # Archived rows are full_access-and-up only: a view_only / student caller
    # passing ``include_archived=true`` must NOT receive soft-deleted records.
    has_full_access = _has_full_access(user)
    effective_include_archived = include_archived and has_full_access
    # The exact-email filter is a contact-PII enumeration oracle: a low-privilege
    # (view_only / student) caller could confirm an email belongs to a specific
    # alumnus even though no response body exposes that email to them. Gate it to
    # full_access-and-up; below that it's silently ignored (AND'd away like
    # include_archived) rather than 422'd, so a stray param can't leak.
    email = email if has_full_access else None
    # Same rule for the fields a non-editor gets NULLED (VIEW_ONLY_HIDDEN_FIELDS:
    # net_id, gender, byu_id via ``q``): a response that hides the value but a
    # filter / sort / total that still reacts to it recovers the value anyway
    # (``net_id=a`` -> 3 hits, ``net_id=ab`` -> 1 ...). Gated on
    # ``can_edit_alumni`` — the same test ``minimize_alumni_read`` uses to null
    # them — and silently ignored like ``email``. A friend id typed in the Net ID
    # box (#538) is kept: it names a primary key, which every caller can see.
    can_see_hidden = user.can_edit_alumni
    if not can_see_hidden:
        net_id = net_id if parse_friend_id(net_id) is not None else None
        gender = None
        sort = None if sort in VIEW_ONLY_HIDDEN_FIELDS else sort
        # fa-web-app#923, the same oracle rule. `survey_comment` reads survey_responses,
        # and a non-editor's profile has its survey text stripped; a match that
        # survives the note's deletion would tell them something they can't read.
        # `any_note` stays: every view-access role reads profile notes.
        if comment_filter == COMMENT_FILTER_SURVEY:
            comment_filter = None
    # "Needs surveying" is an admin-tier view (engineer / super_admin /
    # full_access = "admin"). student and view_only ("professor") are denied
    # server-side — a 403, not a silent ignore, so the access decision is
    # explicit and audit-visible rather than relying on the UI to hide the tile.
    survey_due_before: datetime.datetime | None = None
    if needs_survey:
        if not has_full_access:
            raise AuthorizationError(
                "The 'needs surveying' view is restricted to admin users."
            )
        survey_due_before = datetime.datetime.now(datetime.UTC) - SURVEY_CADENCE
    # Map the friends/alumni split (#218) to the repository's tri-state filter:
    # alumni-only (True), friends-only (False), or both (None).
    is_alumni_filter = {"alumni": True, "friend": False, "all": None}[kind]
    # Designation facet (#404): validate + normalize CFP/CFA/CPA tokens (422 on
    # an unknown value) before they reach the query builder.
    designation_filter = parse_designation_tokens(designations)
    # Natural-language location search (#358): resolve the ``near`` phrase (+ any
    # ``radius`` override) to a set of nearby cities and AND the resulting match
    # predicate into the list filters. An unresolvable phrase yields no predicate
    # and ``resolved=False`` in the envelope, so the normal search still runs and
    # the UI can show a "couldn't pinpoint" note.
    #
    # ``geo_search.resolve_near`` is the SHARED resolution path — the export
    # (POST /alumni/export) calls the very same function, so a "near Provo" list
    # and an export launched from it can't disagree about which cities that means
    # (#366).
    location_filter, location_envelope = await geo_search.resolve_near(
        session, near, radius
    )
    # "No photo" (#775): a headshot lives in object storage, not in a column, so
    # the predicate is resolved from ONE cached listing of the bucket here and
    # handed to the query builder — the same shape as ``near`` above, and the
    # same shared resolver the export calls, so a list and the CSV taken from it
    # cannot describe different populations. Storage being unreachable raises
    # (502) rather than dropping the predicate: a "no photo" list that quietly
    # returned every alumnus is the export/list-parity failure this repo keeps
    # re-learning.
    photo_filter = await headshot_index.resolve_missing_photo(missing_photo)
    # Secondary-industry group (fa-web-app#936): resolved from the stored values
    # through the SAME shared function the export and the dashboard's Other
    # table use, so a row's count, its list and its CSV are one population.
    secondary_group_filter = await secondary_industry_groups.resolve_group_filter(
        session, secondary_industry_group, no_secondary_industry
    )
    items, total = await service.list_alumni(
        session,
        limit=limit,
        offset=offset,
        q=q,
        net_id=net_id,
        first_name=first_name,
        last_name=last_name,
        preferred_name=preferred_name,
        email=email,
        graduation_year=graduation_year,
        grad_year_min=grad_year_min,
        grad_year_max=grad_year_max,
        graduation_class_min=graduation_class_min,
        graduation_class_max=graduation_class_max,
        deceased=deceased,
        gender=gender,
        industry_group=industry_group,
        location_filter=location_filter,
        employer=employer,
        past_employer=past_employer,
        industry=industry,
        secondary_industry=secondary_industry,
        title=title,
        seniority=seniority,
        employment_status=employment_status,
        city=city,
        state=state,
        country=country,
        region=region,
        past_title=past_title,
        university=university,
        degree=degree,
        major=major,
        worked_in_year=worked_in_year,
        tag=tag,
        status_label=status_label,
        leadership_role=leadership_role,
        survey_status=survey_status,
        needs_survey=needs_survey,
        survey_due_before=survey_due_before,
        contacted_after=contacted_after,
        contacted_before=contacted_before,
        never_contacted=never_contacted,
        attended_event=attended_event,
        spoke_after=spoke_after,
        spoke_before=spoke_before,
        donor=donor,
        mentor_willing=mentor_willing,
        guest_speaker_willing=guest_speaker_willing,
        cfp=cfp,
        cfa=cfa,
        cpa=cpa,
        designations=designation_filter,
        graduate_degree=graduate_degree,
        missing_email=missing_email,
        missing_employer=missing_employer,
        missing_phone=missing_phone,
        missing_linkedin=missing_linkedin,
        photo_filter=photo_filter,
        secondary_group_filter=secondary_group_filter,
        duplicate=duplicate,
        comment_filter=comment_filter,
        is_alumni=is_alumni_filter,
        include_archived=effective_include_archived,
        match_ids=can_see_hidden,
        sort=sort,
    )
    # Search/disclosure audit: record the actor + a short filter summary (never
    # the result payload). One lightweight row per search.
    await service.log_search(
        session,
        actor_user_id=user.user_id,
        filters={
            "q": q,
            "net_id": net_id,
            "first_name": first_name,
            "last_name": last_name,
            "preferred_name": preferred_name,
            "email": email,
            "graduation_year": graduation_year,
            "grad_year_min": grad_year_min,
            "grad_year_max": grad_year_max,
            "graduation_class_min": graduation_class_min,
            "graduation_class_max": graduation_class_max,
            "gender": gender,
            "industry_group": industry_group,
            # Record the interpreted location phrase (never the resolved city set).
            "near": (location_envelope.get("label") if location_envelope else None),
            "employer": "|".join(employer) if employer else None,
            "past_employer": "|".join(past_employer) if past_employer else None,
            "industry": "|".join(industry) if industry else None,
            "secondary_industry": (
                "|".join(secondary_industry) if secondary_industry else None
            ),
            "secondary_industry_group": (
                "|".join(secondary_industry_group) if secondary_industry_group else None
            ),
            "no_secondary_industry": no_secondary_industry or None,
            "title": "|".join(title) if title else None,
            "seniority": "|".join(seniority) if seniority else None,
            "employment_status": (
                "|".join(employment_status) if employment_status else None
            ),
            "city": "|".join(city) if city else None,
            "state": "|".join(state) if state else None,
            "country": "|".join(country) if country else None,
            "region": "|".join(region) if region else None,
            "past_title": "|".join(past_title) if past_title else None,
            "university": "|".join(university) if university else None,
            "degree": "|".join(degree) if degree else None,
            "major": "|".join(major) if major else None,
            "worked_in_year": worked_in_year,
            "tag": "|".join(tag) if tag else None,
            "status_label": "|".join(status_label) if status_label else None,
            "leadership_role": "|".join(leadership_role) if leadership_role else None,
            "survey_status": "|".join(survey_status) if survey_status else None,
            "needs_survey": needs_survey or None,
            "contacted_after": contacted_after.isoformat() if contacted_after else None,
            "contacted_before": (contacted_before.isoformat() if contacted_before else None),
            "never_contacted": never_contacted or None,
            "cfp": cfp or None,
            "cfa": cfa or None,
            "cpa": cpa or None,
            "designations": "|".join(designation_filter) if designation_filter else None,
            "graduate_degree": graduate_degree or None,
            "comment_filter": comment_filter,
            "spoke_after": spoke_after.isoformat() if spoke_after else None,
            "spoke_before": spoke_before.isoformat() if spoke_before else None,
            # Only record the friends/alumni split when it deviates from the
            # default alumni-only view (keeps the audit summary terse).
            "kind": kind if kind != "alumni" else None,
            "limit": limit,
            "offset": offset,
            "sort": sort,
        },
    )
    rows = [
        minimize_alumni_read(AlumniListItem.model_validate(item), can_edit=user.can_edit_alumni)
        for item in items
    ]
    location = (
        AlumniLocation.model_validate(location_envelope) if location_envelope else None
    )
    return AlumniPage(
        items=rows, total=total, limit=limit, offset=offset, location=location
    )


@router.get("/filter-options", response_model=FilterOptions)
async def alumni_filter_options(_: RequireViewAccess, session: SessionDep) -> FilterOptions:
    """Distinct option lists for the advanced-filter panel's multi-selects.

    Declared before the ``/{alumni_id}`` routes so the literal path always wins
    (``alumni_id`` is int-typed, so a non-numeric segment can't match it anyway).
    """
    return FilterOptions.model_validate(await service.filter_options(session))


# --- Bulk CSV import (full_access) -------------------------------------------
#
# Declared BEFORE the ``/{alumni_id}`` routes so the literal ``/import/...``
# paths win over the ``/{alumni_id}`` / ``/{alumni_id}/preview`` patterns (route
# matching is declaration-ordered).


async def _read_capped(file: UploadFile, cap: int = import_csv.MAX_UPLOAD_BYTES) -> bytes | None:
    """Read an upload, capped at ``cap`` bytes (default ``MAX_UPLOAD_BYTES``).

    Reads one byte past the cap so we can tell "exactly at the limit" from "over".
    Returns the bytes, or ``None`` if the file exceeds the cap (the caller turns
    that into a 413 response). Bounds memory before any parsing happens (DoS).
    """
    data = await file.read(cap + 1)
    if len(data) > cap:
        return None
    return data


def _too_large_response(cap: int = import_csv.MAX_UPLOAD_BYTES) -> JSONResponse:
    mib = cap // (1024 * 1024)
    return JSONResponse(
        status_code=413,  # Content Too Large
        content={
            "error": {
                "code": "payload_too_large",
                "message": (f"File exceeds the {mib} MB upload limit. Split into smaller batches."),
            }
        },
    )


# --- Headshots ---------------------------------------------------------------

_HEADSHOT_BUCKET = "headshots"
# We gate the type here too (the bucket enforces the same allow-list) so a bad
# type never reaches storage.
_HEADSHOT_MIME_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})
# Headshots get a larger cap than CSV imports — high-res phone photos are easily
# several MB. Independent of ``MAX_UPLOAD_BYTES`` so it doesn't loosen imports.
#
# ⚠️ This value MUST NOT drift above the ``headshots`` bucket's own
# ``file_size_limit`` (verified 20,971,520 bytes on dev, 2026-08-08). On the
# direct-upload path it is what bounds the object BEFORE the single confirm
# downloads it into the function's memory — see ``_normalise_stored_headshot``.
_HEADSHOT_MAX_BYTES = 20 * 1024 * 1024  # 20 MiB
# ``normalise_headshot`` always emits a JPEG, whatever went in, so the object we
# write back must be LABELLED one. Storage keeps whatever Content-Type the write
# declared, and ``_sniffed_head_error`` rejects bytes that contradict their
# label — so re-uploading JPEG bytes under a stale ``image/png`` would make the
# NEXT confirm purge a headshot we produced ourselves.
_HEADSHOT_NORMALISED_MIME = "image/jpeg"

# Bulk headshot import (#401, reworked in #595). Extension -> MIME: a bulk file
# name is all we get before the bytes land, so the extension picks the MIME we
# scope the signed upload URL to. It is only ever a LABEL — the real bytes are
# sniffed at confirm time. Keys are the canonical allow-list; anything else is
# reported ``invalid``.
_HEADSHOT_EXT_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}
# Per-REQUEST batch cap for the two bulk endpoints. Image bytes go browser ->
# Supabase directly, so the only server cost is one storage round-trip + one
# audit row per file; this bounds a single function invocation's fan-out (and
# therefore its duration). Larger imports are chunked by the client into
# successive requests, so this is NOT a ceiling on how many photos can be
# imported — only on how many ride in one call.
_HEADSHOT_BULK_MAX_PER_REQUEST = 100
# How many storage round-trips (mint / probe) we run at once within a request.
# Bounded so a full batch can't open 100 simultaneous connections to Supabase.
_HEADSHOT_BULK_CONCURRENCY = 8
# Per-REQUEST cap on the batch signed-URL read (``GET /alumni/headshots/urls``).
# The roster asks for one page (25 rows); this bounds how much storage fan-out a
# single invocation can be asked to do.
_HEADSHOT_BATCH_MAX = 100

# --- Headshots for non-editors: served THROUGH the site, never signed ---------
#
# A headshot's object key IS the alumnus's net ID, and a Supabase signed URL
# carries that key twice (in the path and inside the token's payload). Net ID is
# a VIEW_ONLY_HIDDEN_FIELD — nulled on every read for a caller without
# ``can_edit_alumni`` — so handing such a caller a signed URL leaked the very
# field the rest of the API hides (2026-10-02 breach test). For them the two URL
# routes below return an APP-RELATIVE proxy path instead; the app's route handler
# at that path calls :func:`get_headshot_image` with the viewer's own token and
# streams the bytes back. Editors keep direct signed URLs: they can read the net
# ID anyway, and a direct URL costs no function invocation or egress through us.
#
# The path is the app's route (fa-web-app ``src/app/api/headshot/[id]``), not an
# API route, so the browser only ever talks to the app's own origin ('self' in
# its CSP) and never sees the API host, the bucket or a token.
_HEADSHOT_PROXY_PATH = "/api/headshot/{alumni_id}"
# Mirrors the app's HEADSHOT_CACHE_SECONDS (the 10-minute signed-URL cache), so a
# browser holds a proxied photo exactly as long as it would a signed URL. PRIVATE:
# the response is per-viewer authenticated content and must never sit in a
# shared cache (CDN / proxy).
_HEADSHOT_IMAGE_CACHE_CONTROL = "private, max-age=600"
# Vercel caps a function RESPONSE body at ~4.5 MB, the same as a request body
# (see the bulk-import note below). Stored headshots are normally our own
# ~1024px re-encode (well under 1 MB), but a bulk import lands the raw upload and
# the nightly sweep only shrinks it later — so anything over this is re-encoded
# on the fly (NOT written back; the sweep owns that) rather than failing at the
# platform edge.
_HEADSHOT_IMAGE_MAX_PASSTHROUGH_BYTES = 4 * 1024 * 1024
# Its own read budget rather than the browse one: a roster page renders 25
# photos, so counting each against ``read:browse`` (240/min, 2,400/h, sized for
# ~2 hits per page) would 429 an ordinary non-editor paging the roster — and a
# browse 429 pages the security channel. Sized the same way that budget was:
# clicking through roster pages as fast as they render (~40/min x 25 photos) is
# ~1,000/min, a physical ceiling; 600/min and 6,000/h (the whole ~1,800-row
# roster three times an hour) clear any real session while still braking a
# loop. Same per-user, per-instance, alert-on-trip semantics as every read
# limiter (``read_rate_limiter``).
_HEADSHOT_IMAGE_WINDOWS: tuple[tuple[int, float], ...] = ((600, 60.0), (6000, 3600.0))
HeadshotImageReadRateLimit = Annotated[
    UserContext,
    Depends(read_rate_limiter("read:headshot-image", windows=_HEADSHOT_IMAGE_WINDOWS)),
]


def _headshot_proxy_path(alumni_id: int) -> str:
    """The app-relative URL a non-editor is given in place of a signed URL."""
    return _HEADSHOT_PROXY_PATH.format(alumni_id=int(alumni_id))


def _net_id_from_filename(name: str) -> str:
    """Derive the net_id from an image file name: basename minus extension.

    Tolerates both POSIX and Windows separators (zip entries can carry either)
    and trims surrounding whitespace. ``"jdoe12.jpg"`` -> ``"jdoe12"``;
    ``"photos/jdoe12.PNG"`` -> ``"jdoe12"``."""
    base = posixpath.basename(name.replace("\\", "/"))
    stem = posixpath.splitext(base)[0]
    return stem.strip()


def _headshot_mime_for_ext(name: str) -> str | None:
    """Return the allow-listed MIME for an image file name by extension, or None
    when the extension isn't an accepted image type."""
    ext = posixpath.splitext(name.replace("\\", "/"))[1].lower()
    return _HEADSHOT_EXT_MIME.get(ext)


def _sniff_image_mime(data: bytes) -> str | None:
    """Return the image MIME implied by the leading magic bytes of ``data``
    (JPEG / PNG / WebP), or None when the bytes are not a recognised image.

    This NEVER trusts a caller-supplied file extension or ``Content-Type``: those
    are attacker-controlled labels, so a ``.jpg`` name or an ``image/jpeg`` header
    means nothing until the actual bytes are checked here."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _image_content_error(data: bytes, expected_mime: str) -> str | None:
    """Validate that ``data`` really is a JPEG/PNG/WebP image whose true type
    matches ``expected_mime`` (the type claimed by the extension / Content-Type).
    Return an error message when the content is not an image or contradicts its
    claimed type, or None when it checks out."""
    sniffed = _sniff_image_mime(data)
    if sniffed is None:
        return "File content is not a JPEG, PNG, or WebP image."
    if sniffed != expected_mime:
        return "File content does not match its declared image type."
    return None


def _sniffed_head_error(head: bytes, content_type: str | None) -> str | None:
    """Judge the leading bytes of an object that landed via a DIRECT PUT, given
    whatever ``Content-Type`` storage reports for it. Returns an error message, or
    None when the bytes check out.

    Shared by BOTH direct-upload confirm paths — the single
    :func:`confirm_headshot_upload` and the bulk :func:`_verify_landed_headshot` —
    because they had already drifted apart once (#419): the bulk path sniffed and
    the single path trusted the declared type, which is the uploader's own label.
    One function means a future change to what "a real image" means cannot land on
    only one of them.

    A missing content type is not itself a rejection: storage occasionally reports
    none, and the bytes alone still answer the question that matters — is this a
    JPEG/PNG/WebP at all."""
    if content_type is not None:
        return _image_content_error(head, content_type)
    if _sniff_image_mime(head) is None:
        return "File content is not a JPEG, PNG, or WebP image."
    return None


async def _purge_rejected_headshot(
    session: AsyncSession,
    actor_user_id: int | None,
    alumni_id: int,
    key: str,
    rejected_field: str,
    value: object,
) -> None:
    """Delete a non-conforming object from the headshots bucket and audit the
    rejection, committing that audit row.

    The delete is what stops a rejected upload from continuing to serve as the
    alumnus's headshot, and the ``upload_headshot_rejected`` row is the terminal
    half of the trail opened by ``upload_headshot_started`` at mint time — so the
    "started" row can never be mistaken for a completed, conforming upload. A
    storage failure on the delete must not swallow the audit: a stuck object is a
    storage problem, not a reason to record the upload as accepted (the bulk path
    reasons the same way)."""
    with contextlib.suppress(ServiceError):
        await supabase_storage.delete_object(_HEADSHOT_BUCKET, key)
    headshot_index.reset_cache()  # membership changed — see upload_headshot (#775)
    service._audit(
        session,
        actor_user_id,
        "upload_headshot_rejected",
        alumni_id,
        field_name=rejected_field,
        new_value=value,
    )
    await session.commit()


async def _normalise_stored_headshot(
    session: AsyncSession,
    actor_user_id: int | None,
    alumni_id: int,
    key: str,
) -> None:
    """Replace the object at *key* with OUR re-encode of it, or delete it.

    This is what turns the client-side cropper from something we HOPE ran into
    something enforced. The browser PUTs straight to storage, so until this runs
    the bytes at an alumnus's live key are entirely the uploader's: a JPEG-
    prefixed polyglot passes the 16-byte sniff, and a phone photo arrives with
    its EXIF — including the GPS coordinates of wherever it was taken — intact.
    ``images.normalise_headshot`` decodes and re-encodes, so the object we keep
    is built from a pixel buffer rather than copied.

    MEMORY — WHY THIS IS SAFE HERE AND NOT ON THE BULK PATH
    ------------------------------------------------------
    Unlike the browser's request, this download is server -> Supabase, so the
    ~4.5 MB Vercel edge body cap does not apply. What bounds it instead:

      * the bucket's ``file_size_limit`` (20,971,520 bytes) refuses a larger PUT,
        and the caller re-checks ``size > _HEADSHOT_MAX_BYTES`` from the probe
        BEFORE calling this — so at most ~20 MiB of compressed bytes are read;
      * the DECODED buffer, which is the real cost, is capped by
        ``images._MAX_PIXELS`` (25 Mpx) at ~75 MB, and that check runs off the
        header while the pixels are still unread (a JPEG is decoded through
        ``draft()`` at a reduced scale, so a real phone photo costs far less).

    ~105 MB peak for one object against the function's 2 GB, shared across
    concurrent invocations. One at a time is comfortable. ⚠️ ONE — this is
    deliberately NOT called from ``/alumni/headshots/bulk/confirm``, which
    verifies up to 100 objects with ``_HEADSHOT_BULK_CONCURRENCY`` (8) in
    flight: 8 x ~105 MB is a large slice of the instance, and the batch shares
    it with every co-tenant request. Bulk normalisation belongs to a background sweep.

    ON FAILURE THE OBJECT IS DELETED
    --------------------------------
    By the time we get here the upload is already DURABLE at the alumnus's live
    key — the browser wrote it, not us — so "reject" cannot just mean "return an
    error". An object we could not read, could not decode, or could not replace
    is an object we cannot vouch for, and leaving it would defeat the whole
    change: it would go on serving as that alumnus's headshot with none of the
    above done to it. So it is purged and audited ``upload_headshot_rejected``,
    and the caller never writes the ``upload_headshot`` row.

    The cost of that is a staff member occasionally re-picking a file they still
    have on disk. It is NOT the loss of a previous good photo: the signed upload
    URL is upsert-scoped to this exact key, so whatever was there was already
    overwritten by the PUT this confirm is about.
    """
    try:
        raw = await supabase_storage.download_object(_HEADSHOT_BUCKET, key)
    except ServiceError as exc:
        # ⚠️ THE PROBE ABOVE FAILS OPEN; THIS MUST NOT. The probe is
        # defense-in-depth over the bucket's own allow-list, so a hiccup reading
        # 16 bytes is better absorbed than turned into a false upload failure.
        # This read is the control ITSELF — failing open here would bless
        # un-normalised bytes as a verified headshot, which is the exact thing
        # the sniff could not do and this exists to do. Nothing an uploader
        # controls can steer us into this branch (it is our own link to
        # Supabase), so fail-closed costs a retry, not a bypass.
        await _purge_rejected_headshot(
            session, actor_user_id, alumni_id, key, "unverified", key
        )
        raise ServiceError(
            "The uploaded image could not be read back to be checked, so it was "
            "removed. Please try uploading it again."
        ) from exc

    try:
        normalised = images.normalise_headshot(raw)
    except InvalidRequestError:
        # Undecodable, a polyglot whose payload is all that follows the magic
        # number, or past the megapixel guard. ``field_name="content"`` matches
        # what the byte sniff records for the same verdict, so the audit trail
        # reads the same whichever check caught it.
        await _purge_rejected_headshot(
            session, actor_user_id, alumni_id, key, "content", key
        )
        raise

    try:
        await supabase_storage.upload_object(
            _HEADSHOT_BUCKET, key, normalised, _HEADSHOT_NORMALISED_MIME
        )
    except ServiceError as exc:
        # Same disposition as a failed download, for the same reason: the
        # ORIGINAL bytes are still sitting at the live key, and we have just
        # established we cannot replace them.
        await _purge_rejected_headshot(
            session, actor_user_id, alumni_id, key, "unverified", key
        )
        raise ServiceError(
            "The checked image could not be saved, so the upload was removed. "
            "Please try uploading it again."
        ) from exc


async def _alumnus_net_id(session: AsyncSession, alumni_id: int) -> str:
    """Return the alumnus's net_id (the headshot object key), or raise 404/400."""
    alumnus = await session.scalar(select(Alumni).where(Alumni.alumni_id == alumni_id))
    if alumnus is None:
        raise NotFoundError(f"Alumni {alumni_id} not found.")
    net_id = (alumnus.net_id or "").strip()
    if not net_id:
        raise InvalidRequestError(
            "This alumnus has no net ID; a headshot is stored under the net ID."
        )
    return net_id


@router.put("/{alumni_id}/headshot", status_code=204)
async def upload_headshot(
    alumni_id: IdPath,
    user: RequireAlumniPhotos,
    session: SessionDep,
    file: Annotated[UploadFile, File()],
) -> Response:
    """Upload or replace an alumnus's headshot (full_access and up).

    Stored PRIVATELY in the ``headshots`` bucket, keyed by the alumnus's net ID,
    overwriting any existing image. Only JPEG/PNG/WebP within the upload cap are
    accepted; the image is only ever served back via a short-lived signed URL.
    """
    content_type = (file.content_type or "").split(";")[0].strip().lower()
    if content_type not in _HEADSHOT_MIME_TYPES:
        raise InvalidRequestError("Headshot must be a JPEG, PNG, or WebP image.")
    data = await _read_capped(file, _HEADSHOT_MAX_BYTES)
    if data is None:
        return _too_large_response(_HEADSHOT_MAX_BYTES)
    if not data:
        raise InvalidRequestError("The uploaded image is empty.")
    # The Content-Type above is just a client-supplied label; verify the actual
    # bytes really are the image type they claim before anything reaches storage.
    content_error = _image_content_error(data, content_type)
    if content_error is not None:
        raise InvalidRequestError(content_error)
    net_id = await _alumnus_net_id(session, alumni_id)
    await supabase_storage.upload_object(_HEADSHOT_BUCKET, net_id, data, content_type)
    # The "who has no photo" report (#775) answers from a cached listing of this
    # bucket; a write just changed the answer. Best-effort by nature — it clears
    # THIS serverless instance only, so the report's real staleness bound stays
    # the index's TTL. Every membership-changing headshot path does this.
    headshot_index.reset_cache()
    service._audit(session, user.user_id, "upload_headshot", alumni_id, new_value=net_id)
    await session.commit()
    return Response(status_code=204)


@router.post("/{alumni_id}/headshot/upload-url")
async def create_headshot_upload_url(
    alumni_id: IdPath,
    user: HeadshotWriteRateLimit,
    session: SessionDep,
) -> dict:
    """Mint a short-lived signed URL the browser PUTs the image to DIRECTLY
    (full_access and up). This bypasses the ~4.5 MB request-body cap on our
    serverless functions, so headshots up to the bucket limit (20 MB) work.

    The token is scoped to exactly this alumnus's object key (their net ID), so
    the browser can only write that one path and never sees the service key.
    Supabase enforces the bucket's size + JPEG/PNG/WebP allow-list on the PUT.

    We log an ``upload_headshot_started`` audit HERE: minting is the necessary
    precondition for any image change and is fully attributable, so the FERPA
    trail can't be lost if the browser never reaches confirm (dropped connection
    / closed tab). Confirm writes the terminal ``upload_headshot`` (success) or
    ``upload_headshot_rejected`` once the object is validated, so this "started"
    row never masquerades as a completed, conforming upload.
    """
    net_id = await _alumnus_net_id(session, alumni_id)
    upload_url = await supabase_storage.create_signed_upload_url(_HEADSHOT_BUCKET, net_id)
    service._audit(
        session, user.user_id, "upload_headshot_started", alumni_id, new_value=net_id
    )
    await session.commit()
    return {"upload_url": upload_url, "object_key": net_id}


@router.post("/{alumni_id}/headshot/confirm", status_code=204)
async def confirm_headshot_upload(
    alumni_id: IdPath,
    user: HeadshotWriteRateLimit,
    session: SessionDep,
) -> Response:
    """Validate + record the outcome of a direct-to-storage headshot upload
    (full_access and up). Writes the terminal audit so the trail reflects reality:
    ``upload_headshot`` when a conforming object is present, or
    ``upload_headshot_rejected`` when the uploaded object violates the contract
    (the attribution for the attempt is already on the mint's
    ``upload_headshot_started`` row).

    THE OBJECT IS RE-ENCODED, NOT JUST INSPECTED. The cheap checks below (type,
    size, magic bytes) run first because they refuse an obviously wrong object
    without pulling up to 20 MiB across the wire; what actually decides the
    outcome is :func:`_normalise_stored_headshot`, which downloads the whole
    object, decodes it, and writes OUR JPEG back over the same key. A 16-byte
    check is a check on a PREFIX: a JPEG magic number followed by an HTML payload
    passes it, and every byte of EXIF — GPS included — survives it. Re-encoding
    is the only thing that removes what the prefix check cannot see, and it is
    what makes the client-side cropper enforced rather than merely hoped for.

    ⚠️ KNOWN WINDOW, stated rather than hidden: the browser PUTs to the
    alumnus's LIVE object key, so between that PUT landing and the re-upload
    here, the raw uploaded bytes ARE the alumnus's headshot and any view-role
    user loading the profile would be served them. If the browser never reaches
    confirm (closed tab, dropped connection) they stay that way — the same gap
    the ``upload_headshot_started`` audit exists to make visible. Closing it
    needs a staging key the confirm promotes from, which changes the mint
    contract and the frontend; it is not this change.

    Defense-in-depth: the bucket's own allow-list/size-limit is the primary guard
    on the direct PUT, but we re-check the object's type + size here AND sniff its
    real leading bytes, deleting anything outside the contract, so a bucket
    misconfig can't silently let a bad file through. The PROBE fails open — a
    hiccup reading 16 bytes falls back to a plain existence check rather than
    rejecting a legitimate upload — but the normalisation read that follows does
    NOT, because that one is the control and not a redundant re-check.

    The byte sniff was the load-bearing half (#419). Nothing about the object here
    was chosen by us: the browser PUT it straight to storage and picked its own
    ``Content-Type``, exactly like the multipart header on the single-request
    upload above. This path used to check only that declared type, so anyone with
    the photo capability could mint a legitimate signed URL, skip the cropper, PUT
    arbitrary bytes labelled ``image/jpeg`` and have them audited
    ``upload_headshot`` and served back as a verified headshot. The bulk-import
    sibling (:func:`_verify_landed_headshot`) always sniffed; this one had drifted,
    and the two still share :func:`_sniffed_head_error` so they cannot drift again.
    Bulk deliberately stops at the sniff — see ``_normalise_stored_headshot`` for
    why 100 objects cannot be re-encoded in one invocation."""
    net_id = await _alumnus_net_id(session, alumni_id)
    content_type, size, head = await supabase_storage.probe_object_head(
        _HEADSHOT_BUCKET, net_id
    )
    if content_type is None and size is None and head is None:
        # Couldn't read the object at all — confirm it at least exists so a
        # never-uploaded key can't be "confirmed". We then fall THROUGH to the
        # normalisation rather than recording completion here: the probe is
        # skippable, the re-encode is not, and a failed probe is no evidence at
        # all about the bytes. (Before the re-encode existed this branch WAS the
        # end of the road, which is exactly how un-inspected bytes could be
        # audited as a verified headshot.)
        if await supabase_storage.create_signed_url(_HEADSHOT_BUCKET, net_id) is None:
            raise InvalidRequestError("No uploaded image was found to confirm.")
    elif content_type is not None and content_type not in _HEADSHOT_MIME_TYPES:
        await _purge_rejected_headshot(
            session, user.user_id, alumni_id, net_id, "content_type", content_type
        )
        raise InvalidRequestError("Headshot must be a JPEG, PNG, or WebP image.")
    elif size is not None and size > _HEADSHOT_MAX_BYTES:
        await _purge_rejected_headshot(
            session, user.user_id, alumni_id, net_id, "size", size
        )
        return _too_large_response(_HEADSHOT_MAX_BYTES)
    # `head is not None`, NOT truthiness: an empty object reads back as `b""`,
    # which is a real answer and must be REJECTED (nothing is a valid JPEG/PNG/
    # WebP). Only `None` means the probe failed, which is the documented
    # fail-open case. Testing truthiness let a 0-byte upload skip this check
    # entirely and be audited as a successful headshot.
    elif head is not None and (
        content_error := _sniffed_head_error(head, content_type)
    ) is not None:
        # Real bytes contradict the label (or aren't an image at all): the object
        # is gone before this returns, so a rejected upload never survives as the
        # alumnus's headshot. ``field_name="content"`` matches the bulk path's
        # rejected_field so both show up the same way in the audit trail.
        await _purge_rejected_headshot(
            session, user.user_id, alumni_id, net_id, "content", content_type or net_id
        )
        raise InvalidRequestError(content_error)
    # Everything above only narrowed what we are willing to DOWNLOAD. This is the
    # check: the stored object is replaced by our own re-encode of it, or it is
    # deleted and we never reach the success audit below.
    await _normalise_stored_headshot(session, user.user_id, alumni_id, net_id)
    headshot_index.reset_cache()  # membership changed — see upload_headshot (#775)
    service._audit(session, user.user_id, "upload_headshot", alumni_id, new_value=net_id)
    await session.commit()
    return Response(status_code=204)


@router.get("/headshots/urls", response_model=HeadshotUrls)
async def get_headshot_urls(
    user: BrowseReadRateLimit,
    session: SessionDep,
    alumni_ids: Annotated[list[int], Query()],
) -> HeadshotUrls:
    """Signed headshot URLs for a BATCH of alumni, keyed by ``alumni_id``.

    The roster used to call ``GET /alumni/{id}/headshot`` once per visible row —
    25 function invocations and 25 single-row ``SELECT``s to render one page (a
    textbook N+1). This does the same work in one request: one query for all the
    net IDs, then storage round-trips only for the alumni that actually have one.
    Ids are deduplicated first, so the same alumnus is never signed twice in a
    single call.

    Same read gate as the single-headshot route (any view role). An id that
    doesn't exist, an alumnus with no net ID, or one with no image on file all
    come back ``null`` — the list falls back to the initials avatar — because a
    roster must not fail because one row has no photo."""
    unique_ids = list(dict.fromkeys(alumni_ids))
    if not unique_ids:
        raise InvalidRequestError("At least one alumni id is required.")
    if len(unique_ids) > _HEADSHOT_BATCH_MAX:
        raise InvalidRequestError(
            f"At most {_HEADSHOT_BATCH_MAX} alumni ids may be requested at once."
        )

    stmt = select(Alumni).where(Alumni.alumni_id.in_(unique_ids))
    # Archived rows are full_access-and-up only, exactly as on GET /alumni
    # (``include_archived`` is honored only for that tier) and the profile/core
    # reads (404). Below that tier an archived id resolves to null like an
    # unknown one, so this batch can't be used to probe removed records.
    if not _has_full_access(user):
        stmt = stmt.where(Alumni.archived.is_(False))
    rows = (await session.scalars(stmt)).all()
    # Only alumni with a net ID have an object key at all; the rest resolve to
    # null WITHOUT a storage round-trip.
    targets: list[tuple[int, str]] = []
    for alumnus in rows:
        net_id = (alumnus.net_id or "").strip()
        if net_id:
            targets.append((alumnus.alumni_id, net_id))

    urls: dict[int, str | None] = dict.fromkeys(unique_ids)
    if targets:
        semaphore = asyncio.Semaphore(_HEADSHOT_BULK_CONCURRENCY)

        async def _sign(net_id: str) -> str | None:
            async with semaphore:
                try:
                    return await supabase_storage.create_signed_url(
                        _HEADSHOT_BUCKET, net_id
                    )
                except ServiceError:
                    # One unavailable signature costs that row its photo only —
                    # it must never fail the whole page.
                    return None

        signed = await asyncio.gather(*(_sign(net_id) for _, net_id in targets))
        # A non-editor must never receive the signed URL — its path and token
        # both carry the net ID (see ``_HEADSHOT_PROXY_PATH``). The signing call
        # still runs for them: it is the existence check, so a row with no image
        # stays ``null`` (initials) instead of a proxy path that would 404.
        can_see_key = user.can_edit_alumni
        for (alumni_id, _), url in zip(targets, signed, strict=True):
            if url is not None and not can_see_key:
                url = _headshot_proxy_path(alumni_id)
            urls[alumni_id] = url
    # ONE audit row per call, not one per alumnus (#591): this runs on every
    # roster page, and a row per face would bury the trail in noise. The detail
    # records how many photos were requested and issued — never which ids.
    await service.log_read(
        session,
        actor_user_id=user.user_id,
        action="view_headshots",
        detail=(
            f"requested={len(unique_ids)}; "
            f"issued={sum(1 for u in urls.values() if u is not None)}"
        ),
    )
    return HeadshotUrls(urls=urls)


@router.get("/{alumni_id}/headshot")
async def get_headshot(
    alumni_id: IdPath,
    user: BrowseReadRateLimit,
    session: SessionDep,
) -> dict:
    """Return a short-lived signed URL for the alumnus's headshot, or
    ``{"url": null}`` when none is set. Any authenticated view role may fetch it
    (the headshot shows on the profile); the bucket is private so the signed URL
    is the only way to view the image and it expires within the hour.

    A caller without ``can_edit_alumni`` gets the app-relative proxy path
    (``/api/headshot/<id>``) instead of the signed URL, which would disclose the
    net ID — see ``_HEADSHOT_PROXY_PATH``."""
    alumnus = await _readable_headshot_alumnus(session, user, alumni_id)
    net_id = (alumnus.net_id or "").strip()
    if not net_id:
        return {"url": None}
    signed = await supabase_storage.create_signed_url(_HEADSHOT_BUCKET, net_id)
    if signed is not None:
        # Audited only when a photo is actually handed out (#591). The image
        # proxy below is NOT separately audited: it serves the bytes behind a
        # URL this route or the batch route already logged, and auditing every
        # <img> fetch would write a row per face per roster page.
        await service.log_read(
            session,
            actor_user_id=user.user_id,
            action="view_headshot",
            entity_id=alumni_id,
        )
    if signed is not None and not user.can_edit_alumni:
        return {"url": _headshot_proxy_path(alumni_id)}
    return {"url": signed}


async def _readable_headshot_alumnus(
    session: AsyncSession, user: UserContext, alumni_id: int
) -> Alumni:
    """The alumnus whose headshot ``user`` may read, or 404.

    An archived alumnus 404s below full_access, like the profile/core reads and
    the batch route above — one rule shared by the URL read and the image read so
    the proxy can't become a way round it."""
    alumnus = await session.scalar(select(Alumni).where(Alumni.alumni_id == alumni_id))
    if alumnus is None or (alumnus.archived and not _has_full_access(user)):
        raise NotFoundError(f"Alumni {alumni_id} not found.")
    return alumnus


@router.get(
    "/{alumni_id}/headshot/image",
    response_class=Response,
    responses={
        200: {
            "content": {"image/jpeg": {}, "image/png": {}, "image/webp": {}},
            "description": "The headshot image bytes.",
        },
        404: {"description": "No such (readable) alumnus, or no headshot on file."},
    },
)
async def get_headshot_image(
    alumni_id: IdPath,
    user: HeadshotImageReadRateLimit,
    session: SessionDep,
) -> Response:
    """Stream the alumnus's headshot IMAGE itself (any view role).

    The backing read for the app's ``/api/headshot/<id>`` route handler, which
    is what a non-editor's ``<img src>`` points at (see ``_HEADSHOT_PROXY_PATH``).
    Same gate and archived rule as ``GET /alumni/{id}/headshot``. Every "nothing
    to show" case — no net ID, nothing stored, bytes that are not a JPEG/PNG/WebP
    — is a plain 404 so the avatar falls back to initials, and nothing in the
    response (body, headers, error message) names the net ID or the bucket.

    The bytes are SNIFFED, never trusted: the served ``Content-Type`` comes from
    the magic bytes, and anything else is refused rather than sent with a label
    a browser might act on. ``nosniff`` pins that."""
    alumnus = await _readable_headshot_alumnus(session, user, alumni_id)
    net_id = (alumnus.net_id or "").strip()
    not_found = NotFoundError("No headshot is on file for this alumnus.")
    if not net_id:
        raise not_found
    data = await supabase_storage.download_object_or_none(_HEADSHOT_BUCKET, net_id)
    if not data:
        raise not_found
    mime = _sniff_image_mime(data)
    if mime is None:
        raise not_found
    if len(data) > _HEADSHOT_IMAGE_MAX_PASSTHROUGH_BYTES:
        # An un-swept raw bulk upload: too big to pass through the platform's
        # response cap, so serve our standard re-encode instead (Pillow work is
        # CPU-bound — off the event loop). Unreadable -> initials, like missing.
        try:
            data = await asyncio.to_thread(images.normalise_headshot, data)
        except InvalidRequestError:
            raise not_found from None
        mime = _HEADSHOT_NORMALISED_MIME
    return Response(
        content=data,
        media_type=mime,
        headers={
            "Cache-Control": _HEADSHOT_IMAGE_CACHE_CONTROL,
            "X-Content-Type-Options": "nosniff",
            # Deliberately no filename: the object key is the net ID.
            "Content-Disposition": "inline",
        },
    )


@router.delete("/{alumni_id}/headshot", status_code=204)
async def delete_headshot(
    alumni_id: IdPath,
    user: RequireAlumniPhotos,
    session: SessionDep,
) -> Response:
    """Remove an alumnus's headshot (full_access and up). A missing image is a
    no-op (still 204)."""
    net_id = await _alumnus_net_id(session, alumni_id)
    await supabase_storage.delete_object(_HEADSHOT_BUCKET, net_id)
    headshot_index.reset_cache()  # membership changed — see upload_headshot (#775)
    service._audit(session, user.user_id, "delete_headshot", alumni_id, old_value=net_id)
    await session.commit()
    return Response(status_code=204)


# --- Bulk headshot import: direct-to-storage (#401, reworked in #595) ---------
#
# The original route took the whole batch as ONE multipart body. Vercel rejects
# any request over ~4.5 MB at the edge — before our function runs — and that
# platform error carries no CORS headers, so the browser reported a bogus CORS
# failure for every batch bigger than a couple of photos. Bytes must therefore
# never traverse the function.
#
# The flow is now the same one the single headshot already uses:
#   1. POST /alumni/headshots/bulk/upload-urls — filenames ONLY. The server
#      derives each net ID, resolves the alumnus, and mints a signed upload URL
#      scoped to THAT alumnus's object key. Unmatched / non-image names are
#      reported and get no URL, so they can never be uploaded.
#   2. The browser PUTs each image straight to Supabase Storage.
#   3. POST /alumni/headshots/bulk/confirm — filenames + per-file outcome. The
#      server re-derives every net ID, re-resolves every alumnus, sniffs the
#      landed object's real bytes, deletes anything non-conforming, writes the
#      audit trail, and returns the authoritative per-file report.
#
# Both requests are pure JSON metadata, so a request stays a few KB no matter
# how large the photos are. Batches over _HEADSHOT_BULK_MAX_PER_REQUEST are
# chunked by the client into successive calls.


def _bulk_too_many_response() -> JSONResponse:
    return JSONResponse(
        status_code=413,
        content={
            "error": {
                "code": "payload_too_large",
                "message": (
                    f"Too many files in one request (limit "
                    f"{_HEADSHOT_BULK_MAX_PER_REQUEST}). Send them in smaller batches."
                ),
            }
        },
    )


def _clean_client_detail(message: str | None) -> str | None:
    """Sanitize a browser-supplied failure detail before it is echoed back in the
    per-file report: printable characters only, hard length cap. The value never
    reaches the DB or the logs, but it IS reflected to the operator, so it gets
    the same treatment as any other untrusted string."""
    if not message:
        return None
    cleaned = "".join(ch for ch in message if ch.isprintable()).strip()
    if not cleaned:
        return None
    return cleaned[:120]


class _BulkPhoto:
    """One filename in a bulk photo import, resolved SERVER-SIDE.

    ``error`` is set when the name itself is unusable (no net ID, or not a
    JPEG/PNG/WebP by extension); ``alumnus`` is None when no alumnus owns the net
    ID. Both verdicts — and the storage key — are decided here, never by the
    browser. ``upload_url`` is filled in by the minting route."""

    __slots__ = ("filename", "net_id", "content_type", "alumnus", "error", "upload_url")

    def __init__(
        self,
        filename: str,
        *,
        net_id: str | None = None,
        content_type: str | None = None,
        alumnus: Alumni | None = None,
        error: str | None = None,
    ) -> None:
        self.filename = filename
        self.net_id = net_id
        self.content_type = content_type
        self.alumnus = alumnus
        self.error = error
        self.upload_url: str | None = None

    @property
    def object_key(self) -> str:
        """The alumnus's STORED net ID — the object key we scope uploads to.

        Deliberately not the net ID parsed out of the file name: only a value
        that came back from the database may address an object, so a crafted
        file name can never point the upload at another key."""
        return (self.alumnus.net_id or "").strip() if self.alumnus else ""


async def _resolve_bulk_photos(
    session: AsyncSession, filenames: list[str]
) -> list[_BulkPhoto]:
    """Map each file name to its net ID, image type, and alumnus (one query, no
    N+1). Case-insensitive on the net ID, matching the single-headshot path."""
    photos: list[_BulkPhoto] = []
    for raw in filenames:
        filename = (raw or "").strip() or "(unnamed)"
        net_id = _net_id_from_filename(filename)
        content_type = _headshot_mime_for_ext(filename)
        if content_type is None:
            photos.append(
                _BulkPhoto(
                    filename,
                    net_id=net_id or None,
                    error="File must be a JPEG, PNG, or WebP image.",
                )
            )
            continue
        if not net_id:
            photos.append(
                _BulkPhoto(
                    filename,
                    error="Could not derive a net ID from the file name.",
                )
            )
            continue
        photos.append(_BulkPhoto(filename, net_id=net_id, content_type=content_type))

    wanted = {p.net_id.lower() for p in photos if p.error is None and p.net_id}
    matches: dict[str, Alumni] = {}
    if wanted:
        rows = (
            await session.scalars(
                select(Alumni).where(func.lower(Alumni.net_id).in_(wanted))
            )
        ).all()
        for alumnus in rows:
            key = (alumnus.net_id or "").strip().lower()
            if key:
                matches[key] = alumnus
    for photo in photos:
        if photo.error is None and photo.net_id:
            photo.alumnus = matches.get(photo.net_id.lower())
    return photos


@router.post("/headshots/bulk/upload-urls", response_model=HeadshotBulkUploadUrls)
async def create_bulk_headshot_upload_urls(
    user: BulkHeadshotRateLimit,
    session: SessionDep,
    payload: HeadshotBulkUploadRequest,
) -> HeadshotBulkUploadUrls | JSONResponse:
    """Mint per-file signed upload URLs for a bulk photo import (full_access+).

    Takes FILE NAMES ONLY — no image bytes — so the request stays a few KB no
    matter how big the batch is. Each name's net ID is its basename minus the
    extension, matched to an alumnus case-insensitively; a name that matches
    nobody, or isn't a JPEG/PNG/WebP, comes back reported and WITHOUT a URL, so
    it can never be uploaded. Every minted URL is scoped by the server to that
    alumnus's own object key, so the browser never chooses where bytes land and
    never sees the service key.

    Like the single-headshot route, minting writes an ``upload_headshot_started``
    audit row: it is the attributable precondition for an image change, so the
    FERPA trail survives a browser that never reaches confirm. Confirm writes the
    terminal ``upload_headshot`` / ``upload_headshot_rejected``."""
    if not payload.filenames:
        raise InvalidRequestError("No file names were provided.")
    if len(payload.filenames) > _HEADSHOT_BULK_MAX_PER_REQUEST:
        return _bulk_too_many_response()

    photos = await _resolve_bulk_photos(session, payload.filenames)
    ready = [
        p for p in photos if p.error is None and p.alumnus is not None and p.object_key
    ]

    semaphore = asyncio.Semaphore(_HEADSHOT_BULK_CONCURRENCY)

    async def _mint(photo: _BulkPhoto) -> str | None:
        async with semaphore:
            try:
                return await supabase_storage.create_signed_upload_url(
                    _HEADSHOT_BUCKET, photo.object_key
                )
            except ServiceError:
                # One unavailable mint is reported for that file only — it must
                # not fail the whole batch.
                return None

    if ready:
        for photo, url in zip(
            ready, await asyncio.gather(*(_mint(p) for p in ready)), strict=True
        ):
            photo.upload_url = url

    targets: list[HeadshotBulkUploadTarget] = []
    minted = 0
    for photo in photos:
        if photo.error is not None:
            targets.append(
                HeadshotBulkUploadTarget(
                    filename=photo.filename,
                    net_id=photo.net_id,
                    status="invalid",
                    message=photo.error,
                )
            )
            continue
        if photo.alumnus is None or not photo.object_key:
            targets.append(
                HeadshotBulkUploadTarget(
                    filename=photo.filename,
                    net_id=photo.net_id,
                    status="no_match",
                    message="No alumnus has this net ID.",
                )
            )
            continue
        if photo.upload_url is None:
            targets.append(
                HeadshotBulkUploadTarget(
                    filename=photo.filename,
                    net_id=photo.net_id,
                    status="error",
                    message="The file storage service is unavailable — try again.",
                )
            )
            continue
        service._audit(
            session,
            user.user_id,
            "upload_headshot_started",
            photo.alumnus.alumni_id,
            new_value=photo.object_key,
        )
        minted += 1
        targets.append(
            HeadshotBulkUploadTarget(
                filename=photo.filename,
                net_id=photo.net_id,
                status="ready",
                message="Ready to upload.",
                upload_url=photo.upload_url,
            )
        )

    if minted:
        await session.commit()
    return HeadshotBulkUploadUrls(targets=targets)


async def _verify_landed_headshot(key: str) -> tuple[str, str, str | None]:
    """Validate one object that landed via a direct PUT.

    Returns ``(status, message, rejected_field)``; ``rejected_field`` is set only
    when the object must be deleted. Defense in depth: the bucket's own MIME
    allow-list and size limit are the primary guard, but we re-check the type and
    size here AND sniff the real leading bytes — a browser-supplied Content-Type
    on a direct PUT is only a label, so the magic bytes are the sole trustworthy
    signal that the object really is a JPEG/PNG/WebP. FAILS OPEN if the object
    can't be probed at all (falling back to an existence check), so a storage
    hiccup never rejects a legitimate upload."""
    content_type, size, head = await supabase_storage.probe_object_head(
        _HEADSHOT_BUCKET, key
    )
    if content_type is None and size is None and head is None:
        try:
            exists = (
                await supabase_storage.create_signed_url(_HEADSHOT_BUCKET, key)
                is not None
            )
        except ServiceError:
            exists = False
        if not exists:
            return ("error", "No uploaded image was found in storage.", None)
        return ("matched", "Headshot uploaded.", None)
    if content_type is not None and content_type not in _HEADSHOT_MIME_TYPES:
        return (
            "invalid",
            "Headshot must be a JPEG, PNG, or WebP image.",
            "content_type",
        )
    if size is not None and size > _HEADSHOT_MAX_BYTES:
        mib = _HEADSHOT_MAX_BYTES // (1024 * 1024)
        return ("invalid", f"Image exceeds the {mib} MB per-file size limit.", "size")
    if head is not None:
        # Same judgement as the single confirm path, from the same function, so
        # the two can't drift apart again (#419).
        #
        # `is not None`, NOT truthiness — an empty object reads back as `b""`
        # and must be rejected; only `None` (a failed probe) fails open. The
        # truthy form skipped the check for a 0-byte upload on BOTH paths.
        content_error = _sniffed_head_error(head, content_type)
        if content_error is not None:
            return ("invalid", content_error, "content")
    return ("matched", "Headshot uploaded.", None)


@router.post("/headshots/bulk/confirm", response_model=HeadshotBulkResult)
async def confirm_bulk_headshot_upload(
    user: BulkHeadshotRateLimit,
    session: SessionDep,
    payload: HeadshotBulkConfirmRequest,
) -> HeadshotBulkResult | JSONResponse:
    """Validate + audit the objects a bulk photo import landed (full_access+).

    Takes every file in the batch with the browser's per-file upload outcome and
    returns the authoritative report the wizard renders (``matched`` /
    ``no_match`` / ``invalid`` / ``error`` plus tallies). Nothing the browser
    sends is trusted: net IDs are re-derived, alumni re-resolved, and each landed
    object re-validated (type, size, sniffed magic bytes). A non-conforming
    object is DELETED and audited ``upload_headshot_rejected``; a conforming one
    is audited ``upload_headshot``, exactly like the single-headshot path.

    The per-file ``uploaded`` flag decides only what we REPORT, never whether we
    look. Every matched alumnus's object is probed either way, so a client that
    PUTs a bad image and then claims the upload failed can't skip validation and
    leave that object sitting in the bucket. Conversely, a file the client says
    failed is never audited ``upload_headshot`` even if a conforming object is
    present — that object may be the alumnus's PREVIOUS headshot, and a failed
    upload must not be recorded as a successful one."""
    if not payload.files:
        raise InvalidRequestError("No files were provided.")
    if len(payload.files) > _HEADSHOT_BULK_MAX_PER_REQUEST:
        return _bulk_too_many_response()

    claims = list(payload.files)
    photos = await _resolve_bulk_photos(session, [f.filename for f in claims])

    # Validate each landed object ONCE PER STORAGE KEY. Two files can map to the
    # same net ID (jdoe.jpg + jdoe.png) and the second PUT overwrites the first,
    # so probing per file would judge the surviving object twice — and could
    # delete a good image on the strength of its overwritten twin.
    pending: dict[str, Alumni] = {}
    for photo in photos:
        if photo.error is None and photo.alumnus is not None and photo.object_key:
            pending.setdefault(photo.object_key, photo.alumnus)

    semaphore = asyncio.Semaphore(_HEADSHOT_BULK_CONCURRENCY)

    async def _verify(key: str) -> tuple[str, str, str | None]:
        async with semaphore:
            return await _verify_landed_headshot(key)

    keys = list(pending)
    verdicts: dict[str, tuple[str, str, str | None]] = {}
    if keys:
        for key, verdict in zip(
            keys, await asyncio.gather(*(_verify(k) for k in keys)), strict=True
        ):
            verdicts[key] = verdict

    audited = 0
    # Purge + audit every object that failed validation, once per key.
    for key, (verdict_status, _message, rejected_field) in verdicts.items():
        if verdict_status != "invalid" or rejected_field is None:
            continue
        try:
            await supabase_storage.delete_object(_HEADSHOT_BUCKET, key)
        except ServiceError:
            # The audit below still records the rejection; a stuck object is a
            # storage problem, not a reason to report the file as accepted.
            pass
        service._audit(
            session,
            user.user_id,
            "upload_headshot_rejected",
            pending[key].alumni_id,
            field_name=rejected_field,
            new_value=key,
        )
        audited += 1

    # The browser PUT every accepted object STRAIGHT to storage, and the loop
    # above deleted the rejected ones, so the bucket changed in both directions
    # without any single-upload path running. Drop the cached listing behind the
    # "no photo" report (#775) — a bulk import is exactly when that report is
    # most likely to be read and most likely to be wrong. Placed after the purges
    # so a rejected object can't be re-cached as present.
    headshot_index.reset_cache()

    items: list[HeadshotBulkItem] = []
    for photo, claim in zip(photos, claims, strict=True):
        if photo.error is not None:
            items.append(
                HeadshotBulkItem(
                    filename=photo.filename,
                    net_id=photo.net_id,
                    status="invalid",
                    message=photo.error,
                )
            )
            continue
        if photo.alumnus is None or not photo.object_key:
            items.append(
                HeadshotBulkItem(
                    filename=photo.filename,
                    net_id=photo.net_id,
                    status="no_match",
                    message="No alumnus has this net ID.",
                )
            )
            continue
        verdict_status, message, _rejected_field = verdicts[photo.object_key]
        # A rejected object was purged above; report that regardless of what the
        # browser claimed, so lying about the outcome can't hide it.
        if verdict_status != "invalid" and not claim.uploaded:
            detail = _clean_client_detail(claim.message)
            items.append(
                HeadshotBulkItem(
                    filename=photo.filename,
                    net_id=photo.net_id,
                    status="error",
                    message=detail or "The photo could not be uploaded — try again.",
                )
            )
            continue
        if verdict_status == "matched":
            service._audit(
                session,
                user.user_id,
                "upload_headshot",
                photo.alumnus.alumni_id,
                new_value=photo.object_key,
            )
            audited += 1
        items.append(
            HeadshotBulkItem(
                filename=photo.filename,
                net_id=photo.net_id,
                status=verdict_status,
                message=message,
            )
        )

    if audited:
        await session.commit()

    return HeadshotBulkResult(
        total=len(items),
        matched=sum(1 for i in items if i.status == "matched"),
        no_match=sum(1 for i in items if i.status == "no_match"),
        invalid=sum(1 for i in items if i.status == "invalid"),
        errors=sum(1 for i in items if i.status == "error"),
        items=items,
    )

@router.get("/import/template")
async def alumni_import_template(
    _: RequireAlumniImport,
    kind: Annotated[Literal["alumni", "friend"], Query()] = "alumni",
) -> Response:
    """Download the bulk-import CSV template (full_access). ``kind=alumni`` (the
    default) returns the full Alumni columns; ``kind=friend`` returns the curated
    friend (non-alumni contact) column set (#294). Same column source as the xlsx
    intake template."""
    friend = kind == "friend"
    filename = "friend_import_template.csv" if friend else "alumni_import_template.csv"
    return Response(
        content=import_csv.build_template_csv(friend=friend),
        media_type="text/csv",
        headers={"Content-Disposition": (f'attachment; filename="{filename}"')},
    )


@router.post("/import/preview", response_model=AlumniImportPreview)
async def preview_import_alumni(
    _: RequireAlumniImport,
    session: SessionDep,
    file: Annotated[UploadFile, File()],
    kind: Annotated[Literal["alumni", "friend"], Query()] = "alumni",
) -> dict | JSONResponse:
    """Dry-run a bulk CSV import (full_access, NO writes).

    Parses + maps the uploaded CSV against the template columns for ``kind``
    (``alumni`` default, or ``friend`` for non-alumni contacts, #294), then
    evaluates every row (clean + duplicate-detect against the DB and earlier
    rows in the file + completeness warnings). Returns the full preview report;
    a bad header set surfaces as ``columns_ok: false`` with ``header_errors``."""
    file_bytes = await _read_capped(file)
    if file_bytes is None:
        return _too_large_response()
    rows, header_errors = import_csv.parse_and_map(
        file_bytes, max_rows=import_csv.MAX_IMPORT_ROWS, friend=kind == "friend"
    )
    if header_errors:
        return {
            "columns_ok": False,
            "header_errors": header_errors,
            "summary": {
                "total": 0,
                "importable": 0,
                "rejected": 0,
                "with_warnings": 0,
                "cleaned": 0,
            },
            "rows": [],
        }
    return await import_csv.evaluate(session, rows)


@router.post("/import", response_model=AlumniImportResult)
async def import_alumni(
    user: RequireAlumniImport,
    session: SessionDep,
    file: Annotated[UploadFile, File()],
    kind: Annotated[Literal["alumni", "friend"], Query()] = "alumni",
) -> dict | JSONResponse:
    """Commit a bulk CSV import (full_access). ``kind=friend`` imports non-alumni
    contacts (``is_alumni=false``, #294); ``kind=alumni`` (default) imports
    alumni. Re-evaluates and inserts every importable row in one transaction
    (audit logging fires per row); rejected rows are skipped and reported. A bad
    header set imports nothing."""
    file_bytes = await _read_capped(file)
    if file_bytes is None:
        return _too_large_response()
    rows, header_errors = import_csv.parse_and_map(
        file_bytes, max_rows=import_csv.MAX_IMPORT_ROWS, friend=kind == "friend"
    )
    if header_errors:
        return {
            "imported": 0,
            "skipped": 0,
            "created_ids": [],
            "rejects": [{"row": 0, "name": "(header)", "reason": msg} for msg in header_errors],
        }
    return await import_csv.commit_import(session, rows, actor_user_id=user.user_id)


# --- Bulk UPDATE ("round-trip" edit, full_access) ----------------------------
#
# Staff export a cohort to CSV (the SAME 64-column intake template as the create
# import — ``GET /alumni/import/template``), edit cells, and upload it back to
# mass-UPDATE the existing profiles. Distinct from the CREATE-ONLY import above:
# rows are matched to existing alumni (BYU ID, then Net ID; active only), blank
# cells are left unchanged, and unmatched rows are reported, never created.
#
# The round-trip template is the easy path, not the only one (app #610): these
# two endpoints parse PARTIALLY (``parse_and_map_partial``), so staff can also
# drop in an arbitrary CSV — a Net ID column plus whichever columns they happen
# to have. Columns we don't recognize are ignored and reported back in
# ``ignored_columns``; columns the file omits are simply left untouched. The
# preview -> confirm -> apply sequence is unchanged and still mandatory.


@router.post("/import/update/preview", response_model=AlumniUpdatePreview)
async def preview_update_import_alumni(
    _: RequireAlumniImport,
    session: SessionDep,
    file: Annotated[UploadFile, File()],
) -> dict | JSONResponse:
    """Dry-run a bulk UPDATE from an uploaded CSV (full_access, NO writes).

    Maps whichever of the alumni template columns the file carries (a Net ID or
    BYU ID column is required; unrecognized columns are ignored and echoed in
    ``ignored_columns``), then for each row resolves the match (BYU ID -> Net ID,
    active only) and computes a per-field diff against the CURRENT stored values.
    Returns the structured preview; an unusable header row surfaces as
    ``columns_ok: false``."""
    file_bytes = await _read_capped(file)
    if file_bytes is None:
        return _too_large_response()
    rows, header_errors, ignored_columns = import_csv.parse_and_map_partial(
        file_bytes, max_rows=import_csv.MAX_IMPORT_ROWS
    )
    if header_errors:
        return {
            "columns_ok": False,
            "header_errors": header_errors,
            "ignored_columns": ignored_columns,
            "summary": {
                "total": 0,
                "matched": 0,
                "unmatched": 0,
                "with_changes": 0,
                "errors": 0,
            },
            "rows": [],
        }
    preview = await import_csv.evaluate_update(session, rows)
    preview["ignored_columns"] = ignored_columns
    return preview


@router.post("/import/update", response_model=AlumniUpdateResult)
async def update_import_alumni(
    user: RequireAlumniImport,
    config: PermissionConfig,
    session: SessionDep,
    file: Annotated[UploadFile, File()],
    apply_anyway_rows: Annotated[str | None, Form()] = None,
) -> dict | JSONResponse:
    """Commit a bulk UPDATE from an uploaded CSV (full_access).

    Re-evaluates and applies every matched, changed row in one transaction, each
    through the single-record edit path (so cleaning + provenance + per-field
    audit fire). Parses with the same partial header rules as the preview, so the
    two agree on which columns count. Blank cells are left unchanged, columns the
    file omits are left unchanged, unrecognized columns are ignored; unmatched
    rows are reported, never created; rows with no effective change are reported
    ``unchanged``. An unusable header row updates nothing.

    Name guard (api#734): a row whose BYU ID / Net ID matches but whose name
    clearly belongs to someone else is SKIPPED (``skipped_name_mismatch``)
    unless its 1-based row number is listed in ``apply_anyway_rows``
    (comma-separated) — the preview's "Apply anyway" tick. The mismatch itself
    is recomputed server-side; the field can only override, never suppress."""
    file_bytes = await _read_capped(file)
    if file_bytes is None:
        return _too_large_response()
    rows, header_errors, _ignored_columns = import_csv.parse_and_map_partial(
        file_bytes, max_rows=import_csv.MAX_IMPORT_ROWS
    )
    if header_errors:
        return {
            "updated": 0,
            "unchanged": 0,
            "unmatched": 0,
            "errors": len(header_errors),
            "updated_ids": [],
            "results": [
                {
                    "row": 0,
                    "name": "(header)",
                    "alumni_id": None,
                    "status": "error",
                    "message": msg,
                }
                for msg in header_errors
            ],
        }
    # Identity fields (is_alumni / deceased / net_id / byu_id) need
    # ``alumni.archive`` here too (#593) — ``alumni.import`` is assignable on its
    # own. A row that would change one without it fails as a per-row error.
    can_change_identity = Capability.ALUMNI_ARCHIVE in effective_capabilities(
        config, user.roles
    )
    return await import_csv.commit_update(
        session,
        rows,
        actor_user_id=user.user_id,
        can_change_identity=can_change_identity,
        apply_anyway_rows=import_csv.parse_row_numbers(apply_anyway_rows),
    )


@router.get("/import/update/export", response_model=None)
async def export_cohort_update_template(
    user: ExportReadRateLimit,
    session: SessionDep,
    grad_year: Annotated[int | None, Query(ge=_GRAD_YEAR_MIN, le=_GRAD_YEAR_MAX)] = None,
    class_year: Annotated[
        int | None, Query(ge=_GRAD_YEAR_MIN, le=_GRAD_YEAR_MAX)
    ] = None,
) -> Response | JSONResponse:
    """Download an ACTIVE cohort as a FILLED intake-template CSV (full_access).

    Pick the cohort by EITHER ``grad_year`` (the BYU graduation year) OR
    ``class_year`` (the Marriott "Class of" year) — provide exactly one. Powers
    the round-trip: download the cohort in the EXACT import-template column
    format, edit cells offline, then re-upload through ``POST
    /alumni/import/update`` (which matches by BYU ID / Net ID and applies only
    the changed cells). Both years are validated to the alumni-schema bounds. A
    cohort larger than the export cap is a 413 asking the caller to narrow it
    down. Audit-logged (``export_alumni``) like the other exports.

    A non-editor holding ``alumni.export`` gets the file WITHOUT the columns
    their reads null (Net ID, BYU ID, birthday, residence, ...) — it can't be
    re-uploaded by them anyway (that needs ``alumni.import``)."""
    if (grad_year is None) == (class_year is None):
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "invalid_request",
                    "message": "Provide exactly one of grad_year or class_year.",
                }
            },
        )
    try:
        csv_text = await import_csv.build_cohort_update_csv(
            session,
            graduation_year=grad_year,
            graduation_class=class_year,
            actor_user_id=user.user_id,
            can_edit=user.can_edit_alumni,
        )
    except import_csv.CohortTooLargeError as exc:
        return JSONResponse(
            status_code=413,
            content={"error": {"code": "payload_too_large", "message": str(exc)}},
        )
    fname = (
        f"alumni_cohort_gradyear_{grad_year}.csv"
        if grad_year is not None
        else f"alumni_cohort_classof_{class_year}.csv"
    )
    return Response(
        content=csv_text,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


# --- Customizable CSV export (full_access) -----------------------------------
#
# Declared BEFORE the ``/{alumni_id}`` routes so the literal ``/export/...`` paths
# win over the ``/{alumni_id}`` pattern (route matching is declaration-ordered).


@router.get("/export/columns", response_model=ExportColumnCatalog)
async def alumni_export_columns(user: RequireAlumniExport) -> ExportColumnCatalog:
    """The catalog of exportable columns + the default-checked selection, for the
    export column picker (full_access). A non-editor holding ``alumni.export`` is
    not offered the columns their reads null (see
    ``alumni_export.visible_columns``)."""
    return alumni_export.build_catalog(can_edit=user.can_edit_alumni)


@router.post("/export", response_model=None)
async def export_alumni(
    payload: AlumniExportRequest,
    user: ExportReadRateLimit,
    session: SessionDep,
) -> Response | JSONResponse:
    """Export the filtered alumni list as CSV with the chosen columns
    (full_access). Hits the SAME population the list view shows: the body
    mirrors every ``GET /alumni`` filter and runs the same
    ``build_alumni_query`` predicates, with ``near``/``radius`` re-resolved
    through the same geocoding path (#366).

    An unknown column key is a 422; so is an unknown designation token or a
    ``near`` phrase that can't be pinpointed — both fail closed rather than
    dropping the predicate and handing back a wider population than the list
    showed. A result set larger than the export cap is a 413 asking the caller to
    narrow filters. Audit-logged (``export_alumni``).

    A non-editor holding ``alumni.export`` gets the columns their reads null
    STRIPPED from the selection (not a 403 — the rest of the export still
    works); a selection with nothing left after that is a 422."""
    try:
        columns = alumni_export.validate_columns(payload.columns)
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={"error": {"code": "validation_error", "message": str(exc)}},
        )
    columns = alumni_export.visible_columns(columns, can_edit=user.can_edit_alumni)
    if not columns:
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "validation_error",
                    "message": "None of the selected columns can be exported.",
                }
            },
        )
    # Filter-oracle gate, as on GET /alumni: the export route is full_access by
    # default, but the capability is assignable, so a non-editor who is granted
    # it must not be able to filter on a field their reads null. The hidden keys
    # are DROPPED from the body (re-validated with only the fields the caller
    # set) rather than overwritten with ``None`` — ``_filters_dict`` dumps with
    # ``exclude_unset``, where an explicit ``None`` counts as SET and would
    # override a builder default. A friend id in the Net ID box survives, as on
    # the list.
    filters = payload.filters
    can_see_hidden = user.can_edit_alumni
    dropped: set[str] = set()
    if not can_see_hidden:
        dropped |= set(VIEW_ONLY_HIDDEN_FIELDS)
        if parse_friend_id(filters.net_id) is not None:
            dropped.discard("net_id")
        # fa-web-app#923: as on GET /alumni, `any_note` stays.
        if filters.comment_filter == COMMENT_FILTER_SURVEY:
            dropped.add("comment_filter")
    # Same tier rule as GET /alumni (#594): archived rows and the exact-email
    # contact-PII filter are full_access-and-up. ``alumni.export`` is assignable,
    # so without this a lower role granted it could export what its list view
    # refuses to show. Dropped silently, exactly as the list ignores them.
    if not _has_full_access(user):
        dropped |= {"include_archived", "email"}
    if dropped:
        filters = AlumniExportFilters.model_validate(
            filters.model_dump(exclude_unset=True, exclude=dropped)
        )
    total = await alumni_export.count_matching(
        session, filters, match_ids=can_see_hidden
    )
    if total > alumni_export.MAX_EXPORT_ROWS:
        return JSONResponse(
            status_code=413,
            content={
                "error": {
                    "code": "payload_too_large",
                    "message": (
                        f"This export matches {total:,} alumni, over the "
                        f"{alumni_export.MAX_EXPORT_ROWS:,}-row limit. Narrow the "
                        "filters and try again."
                    ),
                }
            },
        )
    csv_text = await alumni_export.export_csv(
        session,
        columns=columns,
        filters=filters,
        actor_user_id=user.user_id,
        match_ids=can_see_hidden,
    )
    return Response(
        content=csv_text,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="alumni_export.csv"'},
    )


@router.get("/{alumni_id}", response_model=AlumniRead)
async def get_alumni(
    alumni_id: IdPath, user: BrowseReadRateLimit, session: SessionDep
) -> AlumniRead:
    """Single lightweight alumni core record.

    Archived records 404 (they were removed from the directory). view_only
    ("Professor") callers receive a FERPA-minimized record — sensitive PII,
    notes, and import provenance are nulled. Audit-logged as ``view_alumni``
    (#591): for an editor this record carries byu_id, birth date and notes, so
    it is as much a disclosure as the profile aggregate."""
    alumnus = await service.get_alumni(session, alumni_id)
    # Serialized BEFORE the audit commit, which would expire the loaded row.
    result = minimize_alumni_read(
        AlumniRead.model_validate(alumnus), can_edit=user.can_edit_alumni
    )
    await service.log_read(
        session, actor_user_id=user.user_id, action="view_alumni", entity_id=alumni_id
    )
    return result


@router.get("/{alumni_id}/profile", response_model=ProfileRead)
async def get_alumni_profile(
    alumni_id: IdPath,
    user: BrowseReadRateLimit,
    config: PermissionConfig,
    session: SessionDep,
) -> ProfileRead:
    """Full profile aggregate (core + contact, career, employment, leadership,
    engagement, surveys, interactions, tasks, attachments, Pay It Forward, audit)
    for the tabs.

    Archived records 404. Follow-up tasks are edit-only: view_only ("Professor")
    users get an empty ``tasks`` list AND a FERPA-minimized aggregate (sensitive
    PII nulled, free-text notes and audit trail stripped) — enforced here, not
    just hidden in the UI. Anyone with edit access — engineer / super_admin /
    full_access / student — sees all. The disclosure is audit-logged
    (``view_profile``).

    The ``pay_it_forward`` roll-up (#403) always includes the donation count and
    last-gift date, but its dollar amounts are gated to amount-viewers
    (``donations.view``, #379 — seeded to exactly the roles that previously held
    ``alumni.full``), mirroring the donations endpoints."""
    include_tasks = user.can_edit_alumni
    show_amounts = Capability.DONATIONS_VIEW in effective_capabilities(
        config, user.roles
    )
    return await profile_service.get_profile(
        session,
        alumni_id,
        include_tasks=include_tasks,
        can_edit=user.can_edit_alumni,
        show_pay_it_forward_amounts=show_amounts,
        actor_user_id=user.user_id,
        # Which custom engagements (api#744) the caller may remove: the same
        # rule as deleting an interaction.
        can_delete_any_custom_engagement=_can_edit_any_interaction(config, user),
    )


@router.get(
    "/{alumni_id}/export",
    response_model=ProfileRead,
    # The exported body is the full profile aggregate MINUS the embedded audit
    # trail (the service drops it). Exclude it here too so the declared model
    # matches the actual output exactly and the ``audit`` key is never re-added.
    response_model_exclude={"audit"},
)
async def export_alumni_profile(
    alumni_id: IdPath,
    user: ExportReadRateLimit,
    config: PermissionConfig,
    session: SessionDep,
) -> dict:
    """Server-side, audited profile export (full_access).

    Returns the full profile aggregate as a MINIMIZED JSON body: the embedded
    ``audit`` trail is excluded and internal user PKs (interaction ``user_id``,
    task ``assigned_to_user_id``) are never present. Writes an ``export_profile``
    audit row before returning. Archived records 404. The frontend calls this
    instead of doing a client-side export.

    Scoped exactly like ``GET /{alumni_id}/profile``: a non-editor holding
    ``alumni.export`` gets the same view_only-minimized aggregate (no tasks,
    sensitive PII / residence / notes nulled), and the Pay It Forward dollar
    amounts only with ``donations.view``."""
    show_amounts = Capability.DONATIONS_VIEW in effective_capabilities(
        config, user.roles
    )
    return await profile_service.export_profile(
        session,
        alumni_id,
        actor_user_id=user.user_id,
        can_edit=user.can_edit_alumni,
        show_pay_it_forward_amounts=show_amounts,
    )


@router.post(
    "/{alumni_id}/interactions",
    response_model=InteractionRead,
    status_code=status.HTTP_201_CREATED,
)
async def add_interaction(
    alumni_id: IdPath,
    payload: InteractionCreate,
    user: InteractionWriteRateLimit,
    session: SessionDep,
) -> InteractionRead:
    """Log an interaction on an alumni's timeline.

    Gated on the ``interactions.create`` capability (#379), which is seeded to
    EVERY role — including view_only ("Professor"): adding an interaction is the
    one timeline write a professor may perform (#129), and it is now its own
    grantable capability rather than a special case buried in the view guard.
    The row is stamped with the actor's user id so ownership gates edit / delete
    for users without ``alumni.edit``."""
    return await profile_service.add_interaction(
        session, alumni_id, payload, actor_user_id=user.user_id
    )


def _can_edit_any_interaction(
    config: dict[str, frozenset[str]], user: UserContext
) -> bool:
    """May this user amend an interaction somebody ELSE logged?

    Reads ``alumni.edit`` off the live permission config instead of the frozen
    role list on ``UserContext.can_edit_alumni``, so the ownership rule follows
    what the engineer configured in the permission editor. Seeded grants make
    this identical to the old role check (engineer / super_admin / full_access /
    student) on day one."""
    return Capability.ALUMNI_EDIT in effective_capabilities(config, user.roles)


@router.patch(
    "/{alumni_id}/interactions/{interaction_id}",
    response_model=InteractionRead,
)
async def update_interaction(
    alumni_id: IdPath,
    interaction_id: IdPath,
    payload: InteractionUpdate,
    user: InteractionWriteRateLimit,
    config: PermissionConfig,
    session: SessionDep,
) -> InteractionRead:
    """Edit an interaction on an alumni's timeline. 404 if the row is missing or
    belongs to another alumnus.

    Requires ``interactions.create`` (#379, held by every role by default).
    Holders who ALSO hold ``alumni.edit`` may amend ANY interaction; a holder
    without it — a professor, by default — may amend only the interactions they
    logged themselves, and gets 403 on someone else's (#129).

    ``can_edit_others`` is resolved from the LIVE permission config rather than
    from a hardcoded role list, so an engineer who grants ``alumni.edit`` to a
    role in the permission editor actually widens this too."""
    return await profile_service.update_interaction(
        session,
        alumni_id,
        interaction_id,
        payload,
        actor_user_id=user.user_id,
        can_edit_others=_can_edit_any_interaction(config, user),
    )


@router.delete(
    "/{alumni_id}/interactions/{interaction_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_interaction(
    alumni_id: IdPath,
    interaction_id: IdPath,
    user: InteractionWriteRateLimit,
    config: PermissionConfig,
    session: SessionDep,
) -> None:
    """Delete an interaction from an alumni's timeline. 404 if the row is missing
    or belongs to another alumnus.

    Same gate as the edit route: ``interactions.create`` to reach it at all, plus
    ``alumni.edit`` to remove an interaction somebody else logged (#129/#379)."""
    await profile_service.delete_interaction(
        session,
        alumni_id,
        interaction_id,
        actor_user_id=user.user_id,
        can_edit_others=_can_edit_any_interaction(config, user),
    )


@router.get(
    "/{alumni_id}/custom-engagements",
    response_model=list[CustomEngagementRead],
)
async def list_custom_engagements(
    alumni_id: IdPath,
    user: BrowseReadRateLimit,
    config: PermissionConfig,
    session: SessionDep,
) -> list[CustomEngagementRead]:
    """The alum's custom engagements (api#744), newest first. Any role that
    can read the profile; the profile payload carries the same list as
    ``custom_engagements``. ``can_delete`` is resolved for the caller."""
    return await profile_service.list_custom_engagements(
        session,
        alumni_id,
        actor_user_id=user.user_id,
        can_delete_others=_can_edit_any_interaction(config, user),
    )


@router.post(
    "/{alumni_id}/custom-engagements",
    response_model=CustomEngagementRead,
    status_code=status.HTTP_201_CREATED,
)
async def add_custom_engagement(
    alumni_id: IdPath,
    payload: CustomEngagementCreate,
    user: InteractionWriteRateLimit,
    session: SessionDep,
) -> CustomEngagementRead:
    """Add a custom engagement -- a free-text label plus month and year -- to
    the alum's Engagement history (api#744).

    Same gate (and the same write throttle) as logging an interaction:
    ``interactions.create``, held by every role by default, professors
    included. Audited as ``add_custom_engagement``."""
    return await profile_service.add_custom_engagement(
        session, alumni_id, payload, actor_user_id=user.user_id
    )


@router.delete(
    "/{alumni_id}/custom-engagements/{custom_engagement_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_custom_engagement(
    alumni_id: IdPath,
    custom_engagement_id: IdPath,
    user: InteractionWriteRateLimit,
    config: PermissionConfig,
    session: SessionDep,
) -> None:
    """Remove a custom engagement (api#744). 404 if missing or on another alum.

    Same rule as deleting an interaction: ``interactions.create`` to reach it,
    plus ``alumni.edit`` to remove one somebody else added. Audited as
    ``delete_custom_engagement`` with what the chip said."""
    await profile_service.delete_custom_engagement(
        session,
        alumni_id,
        custom_engagement_id,
        actor_user_id=user.user_id,
        can_delete_others=_can_edit_any_interaction(config, user),
    )


@router.post(
    "/{alumni_id}/tasks",
    response_model=TaskRead,
    status_code=status.HTTP_201_CREATED,
)
async def add_task(
    alumni_id: IdPath,
    payload: TaskCreate,
    user: TaskWriteRateLimit,
    session: SessionDep,
) -> TaskRead:
    """Create a follow-up task for an alumni (full_access)."""
    return await profile_service.add_task(session, alumni_id, payload, actor_user_id=user.user_id)


@router.patch("/{alumni_id}/tasks/{task_id}", response_model=TaskRead)
async def update_task_completion(
    alumni_id: IdPath,
    task_id: IdPath,
    payload: TaskCompleteUpdate,
    user: TaskWriteRateLimit,
    session: SessionDep,
) -> TaskRead:
    """Toggle a follow-up task's completion state (full_access)."""
    return await profile_service.set_task_completed(
        session, alumni_id, task_id, payload.completed, actor_user_id=user.user_id
    )


@router.post(
    "/{alumni_id}/employment",
    response_model=EmploymentHistoryRead,
    status_code=status.HTTP_201_CREATED,
)
async def add_employment(
    alumni_id: IdPath,
    payload: EmploymentHistoryCreate,
    user: EmploymentWriteRateLimit,
    session: SessionDep,
) -> EmploymentHistoryRead:
    """Add a prior role to an alumni's employment history (full_access)."""
    return await profile_service.add_employment(
        session, alumni_id, payload, actor_user_id=user.user_id
    )


@router.patch(
    "/{alumni_id}/employment/{employment_history_id}",
    response_model=EmploymentHistoryRead,
)
async def update_employment(
    alumni_id: IdPath,
    employment_history_id: IdPath,
    payload: EmploymentHistoryUpdate,
    user: EmploymentWriteRateLimit,
    session: SessionDep,
) -> EmploymentHistoryRead:
    """Edit a prior role on an alumni's employment history (full_access). 404 if
    the row is missing or belongs to another alumnus."""
    return await profile_service.update_employment(
        session,
        alumni_id,
        employment_history_id,
        payload,
        actor_user_id=user.user_id,
    )


@router.delete(
    "/{alumni_id}/employment/{employment_history_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_employment(
    alumni_id: IdPath,
    employment_history_id: IdPath,
    user: EmploymentWriteRateLimit,
    session: SessionDep,
) -> None:
    """Delete a prior role from an alumni's employment history (full_access). 404
    if the row is missing or belongs to another alumnus."""
    await profile_service.delete_employment(
        session, alumni_id, employment_history_id, actor_user_id=user.user_id
    )


@router.post(
    "/{alumni_id}/education",
    response_model=EducationRead,
    status_code=status.HTTP_201_CREATED,
)
async def add_education(
    alumni_id: IdPath,
    payload: EducationCreate,
    user: RequireAlumniEdit,
    session: SessionDep,
) -> EducationRead:
    """Add an education entry to an alumni's record (full_access)."""
    return await profile_service.add_education(
        session, alumni_id, payload, actor_user_id=user.user_id
    )


@router.patch(
    "/{alumni_id}/education/{education_id}",
    response_model=EducationRead,
)
async def update_education(
    alumni_id: IdPath,
    education_id: IdPath,
    payload: EducationUpdate,
    user: RequireAlumniEdit,
    session: SessionDep,
) -> EducationRead:
    """Edit an education entry on an alumni's record (full_access). 404 if the
    row is missing or belongs to another alumnus."""
    return await profile_service.update_education(
        session, alumni_id, education_id, payload, actor_user_id=user.user_id
    )


@router.delete(
    "/{alumni_id}/education/{education_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_education(
    alumni_id: IdPath,
    education_id: IdPath,
    user: RequireAlumniEdit,
    session: SessionDep,
) -> None:
    """Delete an education entry from an alumni's record (full_access). 404 if the
    row is missing or belongs to another alumnus."""
    await profile_service.delete_education(
        session, alumni_id, education_id, actor_user_id=user.user_id
    )


@router.post(
    "/{alumni_id}/leadership",
    response_model=LeadershipRead,
    status_code=status.HTTP_201_CREATED,
)
async def add_leadership(
    alumni_id: IdPath,
    payload: LeadershipCreate,
    user: RequireAlumniEdit,
    session: SessionDep,
) -> LeadershipRead:
    """Add a Finance Society leadership entry to an alumni (full_access)."""
    return await profile_service.add_leadership(
        session, alumni_id, payload, actor_user_id=user.user_id
    )


@router.patch(
    "/{alumni_id}/leadership/{finance_society_leadership_id}",
    response_model=LeadershipRead,
)
async def update_leadership(
    alumni_id: IdPath,
    finance_society_leadership_id: IdPath,
    payload: LeadershipUpdate,
    user: RequireAlumniEdit,
    session: SessionDep,
) -> LeadershipRead:
    """Edit a Finance Society leadership entry (full_access). 404 if the row is
    missing or belongs to another alumnus."""
    return await profile_service.update_leadership(
        session,
        alumni_id,
        finance_society_leadership_id,
        payload,
        actor_user_id=user.user_id,
    )


@router.delete(
    "/{alumni_id}/leadership/{finance_society_leadership_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_leadership(
    alumni_id: IdPath,
    finance_society_leadership_id: IdPath,
    user: RequireAlumniEdit,
    session: SessionDep,
) -> None:
    """Delete a Finance Society leadership entry (full_access). 404 if the row is
    missing or belongs to another alumnus."""
    await profile_service.delete_leadership(
        session,
        alumni_id,
        finance_society_leadership_id,
        actor_user_id=user.user_id,
    )


@router.post(
    "/{alumni_id}/tags",
    response_model=list[str],
    status_code=status.HTTP_201_CREATED,
)
async def add_tag(
    alumni_id: IdPath,
    payload: TagCreate,
    user: RequireAlumniEdit,
    session: SessionDep,
) -> list[str]:
    """Attach a canonical engagement tag to an alumni (full_access). Returns the
    resulting tag list. Idempotent."""
    return await profile_service.add_tag(session, alumni_id, payload, actor_user_id=user.user_id)


@router.delete("/{alumni_id}/tags/{tag:path}", response_model=list[str])
async def remove_tag(
    alumni_id: IdPath,
    tag: str,
    user: RequireAlumniEdit,
    session: SessionDep,
) -> list[str]:
    """Detach a tag from an alumni (full_access). Returns the resulting tag list.
    404 if the alumni doesn't have that tag."""
    return await profile_service.remove_tag(session, alumni_id, tag, actor_user_id=user.user_id)


@router.post(
    "/{alumni_id}/status-labels",
    response_model=list[str],
    status_code=status.HTTP_201_CREATED,
)
async def add_status_label(
    alumni_id: IdPath,
    payload: StatusLabelCreate,
    user: RequireAlumniEdit,
    session: SessionDep,
) -> list[str]:
    """Attach a canonical status label to an alumni (full_access). Returns the
    resulting label list. Idempotent."""
    return await profile_service.add_status_label(
        session, alumni_id, payload, actor_user_id=user.user_id
    )


@router.delete("/{alumni_id}/status-labels/{label:path}", response_model=list[str])
async def remove_status_label(
    alumni_id: IdPath,
    label: str,
    user: RequireAlumniEdit,
    session: SessionDep,
) -> list[str]:
    """Detach a status label from an alumni (full_access). Returns the resulting
    label list. 404 if the alumni doesn't have that label."""
    return await profile_service.remove_status_label(
        session, alumni_id, label, actor_user_id=user.user_id
    )


@router.post(
    "/{alumni_id}/events",
    response_model=EventAttendedRead,
    status_code=status.HTTP_201_CREATED,
)
async def add_event_attendance(
    alumni_id: IdPath,
    payload: EventAttendanceCreate,
    user: RequireAlumniEdit,
    session: SessionDep,
) -> EventAttendedRead:
    """Mark an alumni as an attendee of an existing event (full_access). 404 if
    the event/alumni is unknown; 409 if attendance already exists."""
    return await profile_service.add_event_attendance(
        session, alumni_id, payload, actor_user_id=user.user_id
    )


def _drop_manual_updated_date(payload: AlumniCreateFull | AlumniUpdateFull):
    """Strip the hand-typed ``profile_updated_date`` from a CLIENT write (#285).

    "Last updated" is now driven by ``updated_at`` (auto-bumped) + the actor FK,
    so the manual date must not be settable from the app — two dates that can
    disagree is the bug. The column and its existing data are KEPT: they are the
    provenance record of what the intake spreadsheet claimed, and the CSV importer
    (which writes through the service, not this route) still populates them.

    Discarding the key from ``__pydantic_fields_set__`` rather than nulling the
    value is deliberate: the write path dumps with ``exclude_unset=True``, so an
    explicit ``None`` would CLEAR the stored spreadsheet date on every save, while
    an unset field is simply never written.
    """
    payload.__pydantic_fields_set__.discard("profile_updated_date")
    return payload


@router.post("/preview", response_model=AlumniHygienePreview)
async def preview_create_alumni(
    payload: AlumniCreateFull, user: RequireAlumniCreate, session: SessionDep
) -> dict:
    """Dry-run data-hygiene preview for a NEW alumni (full_access, no writes).

    Returns ``{cleaned, changes, warnings, blockers}`` — the cleaned (normalized)
    payload, the per-field changes cleaning would make, soft warnings (completeness
    + fuzzy possible-duplicates), and exact-duplicate blockers (a non-empty list
    means the real POST would 409). The preview reads stored data, so it is
    audit-logged (``preview``)."""
    result = await hygiene.build_preview(session, _drop_manual_updated_date(payload))
    await service.log_preview(session, actor_user_id=user.user_id)
    return result


@router.post("/{alumni_id}/preview", response_model=AlumniHygienePreview)
async def preview_update_alumni(
    alumni_id: IdPath,
    payload: AlumniUpdateFull,
    user: RequireAlumniEdit,
    session: SessionDep,
) -> dict:
    """Dry-run data-hygiene preview for an EDIT (full_access, no writes).

    Loads the current record (404 if missing/archived) and computes the preview
    against the EFFECTIVE record (the cleaned partial overlaid on the stored
    values) so duplicate + completeness checks reflect the resulting state. The
    preview reads stored data, so it is audit-logged (``preview``)."""
    existing = await service.get_alumni(session, alumni_id, include_archived=True)
    if existing.archived:
        raise NotFoundError(f"Alumni {alumni_id} not found.")
    result = await hygiene.build_preview(
        session,
        _drop_manual_updated_date(payload),
        existing=existing,
        exclude_alumni_id=alumni_id,
    )
    await service.log_preview(session, actor_user_id=user.user_id, alumni_id=alumni_id)
    return result


@router.post("", response_model=AlumniWriteResult, status_code=status.HTTP_201_CREATED)
async def create_alumni(
    payload: AlumniCreateFull, user: RequireAlumniCreate, session: SessionDep
) -> AlumniWriteResult:
    """Create an alumnus. Returns the saved record plus any soft duplicate
    warnings (``duplicate_warnings``) the write raised — see #627. Exact
    ``byu_id`` / ``net_id`` collisions still 409 instead."""
    return await service.create_alumni(
        session, _drop_manual_updated_date(payload), actor_user_id=user.user_id
    )


@router.patch("/{alumni_id}", response_model=AlumniWriteResult)
async def update_alumni(
    alumni_id: IdPath,
    payload: AlumniUpdateFull,
    user: RequireAlumniEdit,
    config: PermissionConfig,
    session: SessionDep,
) -> AlumniWriteResult:
    """Update an alumnus. Returns the saved record plus any soft duplicate
    warnings (``duplicate_warnings``) — the rename case in #627: the checks run
    against the stored row with this patch overlaid, so a partial edit that only
    sends the name fields is still measured against the record's real graduation
    year. Warnings never block; exact ID collisions still 409.

    CHANGING ``is_alumni`` / ``deceased`` / ``net_id`` / ``byu_id`` additionally
    needs ``alumni.archive`` (#593): flipping ``is_alumni`` off archives the
    record out of the directory in all but name, so ``alumni.edit`` alone
    (student) must not be able to do it. Re-sending the stored value is fine; a
    real change without the capability is a 403 and nothing is written."""
    can_change_identity = Capability.ALUMNI_ARCHIVE in effective_capabilities(
        config, user.roles
    )
    return await service.update_alumni(
        session,
        alumni_id,
        _drop_manual_updated_date(payload),
        actor_user_id=user.user_id,
        can_change_identity=can_change_identity,
    )


@router.post("/{alumni_id}/confirm-current", response_model=AlumniWriteResult)
async def confirm_alumni_current(
    alumni_id: IdPath, user: RequireAlumniEdit, session: SessionDep
) -> AlumniWriteResult:
    """"Info confirmed" (#605): mark the profile as checked today, changing no
    data.

    Bumps the record's "Last updated" to now and attributes it to the caller
    (the same provenance a real edit stamps), and stamps the current role's
    `last_verified_at` when there is one. Gated like `PATCH /alumni/{id}`
    (`alumni.edit`). 404 for an unknown or archived record. Audit-logged as
    `confirm_current`. Returns the same `AlumniWriteResult` as the edit, with
    an empty `duplicate_warnings`."""
    return await service.confirm_current(
        session, alumni_id, actor_user_id=user.user_id
    )


@router.delete("/{alumni_id}", response_model=AlumniRead)
async def archive_alumni(
    alumni_id: IdPath, user: RequireAlumniArchive, session: SessionDep
) -> AlumniRead:
    """Soft-delete (archive) an alumni record."""
    return await service.archive_alumni(session, alumni_id, actor_user_id=user.user_id)


@router.post("/{alumni_id}/restore", response_model=AlumniRead)
async def restore_alumni(
    alumni_id: IdPath, user: RequireAlumniArchive, session: SessionDep
) -> AlumniRead:
    """Restore (unarchive) a previously archived alumni record."""
    return await service.restore_alumni(session, alumni_id, actor_user_id=user.user_id)
