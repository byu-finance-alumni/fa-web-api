"""Response schemas for the conference imports (api#741, api#742).

Mirror the dicts ``app/services/import_conferences.py`` returns so every route
carries a concrete ``response_model`` (the frontend types are generated from
OpenAPI). Internal keys the service carries alongside (``conference_key``,
``_events``) are dropped by these models.
"""

from __future__ import annotations

from pydantic import BaseModel


class ConferenceGroup(BaseModel):
    """One distinct Conference value in the file. ``event_id`` is the existing
    event it will be added to (``event_exists``), or null when the import will
    create it. ``attendees`` counts the rows that will be ADDED to it as the
    file stands (for the alumni import, name-mismatch rows are NOT counted:
    they only go in when "Apply anyway" is ticked)."""

    conference: str
    event_id: int | None = None
    event_exists: bool
    attendees: int


class ConferenceEventResult(BaseModel):
    """An event the commit wrote attendees to."""

    event_id: int
    event_name: str
    created: bool
    attendees_added: int


# --- Alumni (api#741) ----------------------------------------------------------


class ConferenceAlumniRow(BaseModel):
    """One file row. ``status``: ``ready``, ``name_mismatch`` (Net ID matched,
    name clearly differs: skipped unless "Apply anyway" is ticked for this row),
    ``unknown_net_id`` (skipped), ``already_attending``, ``duplicate`` (same
    person + same conference earlier in the file) or ``error``.
    ``file_name`` is the name as the file spells it; ``database_name`` the
    stored name of the matched record."""

    row: int
    net_id: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    conference: str
    status: str
    alumni_id: int | None = None
    file_name: str | None = None
    database_name: str | None = None
    message: str | None = None


class ConferenceAlumniSummary(BaseModel):
    total_rows: int
    ready: int
    name_mismatches: int
    unknown_net_ids: int
    already_attending: int
    duplicates: int
    errors: int
    conferences: int
    new_conferences: int


class ConferenceAlumniPreview(BaseModel):
    """``POST /conference-import/alumni/preview`` — a DRY RUN, nothing written."""

    columns_ok: bool
    header_errors: list[str] = []
    ignored_columns: list[str] = []
    summary: ConferenceAlumniSummary
    conferences: list[ConferenceGroup] = []
    rows: list[ConferenceAlumniRow] = []


class ConferenceAlumniItem(BaseModel):
    """Per-row outcome. ``status``: ``added``, ``added_anyway`` (a name
    mismatch the operator ticked), ``skipped_name_mismatch``,
    ``unknown_net_id``, ``already_attending``, ``duplicate`` or ``error``."""

    row: int
    net_id: str | None = None
    name: str | None = None
    conference: str
    status: str
    alumni_id: int | None = None
    event_id: int | None = None
    message: str | None = None


class ConferenceAlumniResult(BaseModel):
    """``POST /conference-import/alumni`` result. ``added`` includes
    ``added_anyway``. ``imported`` is false (with ``error``) only when the
    whole write failed and nothing was saved."""

    imported: bool
    error: str | None = None
    added: int
    added_anyway: int
    skipped_name_mismatch: int
    unknown_net_ids: int
    already_attending: int
    duplicates: int
    errors: int
    events_created: int
    events: list[ConferenceEventResult] = []
    items: list[ConferenceAlumniItem] = []
    header_errors: list[str] = []


# --- Friends (api#742) ---------------------------------------------------------


class ConferenceFriendRow(BaseModel):
    """One file row. ``status``: ``new_friend`` (``same_as_row`` set when an
    earlier row creates the same person), ``existing_friend`` (matched on full
    name + email or phone; ``friend_alumni_id`` / ``friend_id`` name it),
    ``already_attending``, ``duplicate``, ``existing_alumnus`` (the email
    belongs to an alumni record — no friend is created) or ``error`` (missing
    name / contact method / conference, or an invalid value)."""

    row: int
    name: str
    first_name: str | None = None
    last_name: str | None = None
    email: str | None = None
    phone: str | None = None
    linkedin_url: str | None = None
    conference: str
    status: str
    friend_alumni_id: int | None = None
    friend_id: str | None = None
    same_as_row: int | None = None
    message: str | None = None


class ConferenceFriendSummary(BaseModel):
    total_rows: int
    new_friends: int
    existing_friends: int
    already_attending: int
    duplicates: int
    existing_alumni: int
    rejected: int
    conferences: int
    new_conferences: int


class ConferenceFriendPreview(BaseModel):
    """``POST /conference-import/friends/preview`` — a DRY RUN, nothing written."""

    columns_ok: bool
    header_errors: list[str] = []
    ignored_columns: list[str] = []
    summary: ConferenceFriendSummary
    conferences: list[ConferenceGroup] = []
    rows: list[ConferenceFriendRow] = []


class ConferenceFriendItem(BaseModel):
    """Per-row outcome. ``status``: ``created``, ``linked`` (an existing friend,
    or the friend an earlier row created), ``already_attending``,
    ``duplicate``, ``existing_alumnus`` or ``rejected``."""

    row: int
    name: str
    conference: str
    status: str
    alumni_id: int | None = None
    friend_id: str | None = None
    event_id: int | None = None
    message: str | None = None


class ConferenceFriendResult(BaseModel):
    """``POST /conference-import/friends`` result."""

    created: int
    linked: int
    already_attending: int
    duplicates: int
    existing_alumni: int
    rejected: int
    events_created: int
    events: list[ConferenceEventResult] = []
    items: list[ConferenceFriendItem] = []
    header_errors: list[str] = []
