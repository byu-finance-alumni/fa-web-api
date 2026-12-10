"""Aggregate alumni-profile read schemas.

``ProfileRead`` is the payload behind ``GET /alumni/{id}/profile`` — the alumni
core plus every related collection the profile tabs render (Contact, Career,
Employment, Leadership, Engagement, Survey, Interactions, Tasks, Attachments).
Read-only; per-tab write endpoints are separate. All sections are optional so a
sparse record (most fields awaiting data) serializes cleanly.
"""

from __future__ import annotations

import datetime
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    computed_field,
    field_validator,
    model_validator,
)

from app.core.dropdowns import (
    validate_industry,
    validate_status_label,
    validate_tag,
)
from app.schemas.alumni import AlumniRead, _has_control_chars
from app.services.employment_display import employer_display


class _Orm(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class EmploymentHistoryCreate(BaseModel):
    """Add a prior role to an alumnus's employment history (Employment panel)."""

    model_config = ConfigDict(extra="forbid")

    employer_name: str = Field(min_length=1, max_length=255)
    employment_title: str | None = Field(default=None, max_length=255)
    employment_industry: str | None = Field(default=None, max_length=255)
    city: str | None = Field(default=None, max_length=100)
    state: str | None = Field(default=None, max_length=100)
    start_year: int | None = Field(default=None, ge=1900, le=2100)
    end_year: int | None = Field(default=None, ge=1900, le=2100)
    is_current: bool = False

    @model_validator(mode="after")
    def _check_year_order(self) -> EmploymentHistoryCreate:
        if (
            self.start_year is not None
            and self.end_year is not None
            and self.end_year < self.start_year
        ):
            raise ValueError("end_year must be greater than or equal to start_year.")
        return self

    @field_validator("employment_industry", mode="before")
    @classmethod
    def _check_industry(cls, value: str | None) -> str | None:
        return validate_industry(value)

    @field_validator("employer_name", mode="before")
    @classmethod
    def _employer_trim(cls, value: str) -> str:
        return value.strip() if isinstance(value, str) else value

    @field_validator("employment_title", "city", "state", mode="before")
    @classmethod
    def _blank_to_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class EmploymentHistoryUpdate(BaseModel):
    """Edit fields on an existing employment-history row (all optional)."""

    model_config = ConfigDict(extra="forbid")

    employer_name: str | None = Field(default=None, min_length=1, max_length=255)
    employment_title: str | None = Field(default=None, max_length=255)
    employment_industry: str | None = Field(default=None, max_length=255)
    city: str | None = Field(default=None, max_length=100)
    state: str | None = Field(default=None, max_length=100)
    start_year: int | None = Field(default=None, ge=1900, le=2100)
    end_year: int | None = Field(default=None, ge=1900, le=2100)
    is_current: bool | None = None

    @model_validator(mode="after")
    def _check_year_order(self) -> EmploymentHistoryUpdate:
        # Only cross-validates when BOTH years are present in this PATCH payload;
        # a partial update touching one year can't be checked against the stored
        # counterpart at the schema layer.
        if (
            self.start_year is not None
            and self.end_year is not None
            and self.end_year < self.start_year
        ):
            raise ValueError("end_year must be greater than or equal to start_year.")
        return self

    @field_validator("employment_industry", mode="before")
    @classmethod
    def _check_industry(cls, value: str | None) -> str | None:
        return validate_industry(value)

    @field_validator("employer_name", mode="before")
    @classmethod
    def _employer_trim(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @field_validator("employment_title", "city", "state", mode="before")
    @classmethod
    def _blank_to_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class EducationCreate(BaseModel):
    """Add an education entry to an alumnus's record (Education panel)."""

    model_config = ConfigDict(extra="forbid")

    university: str | None = Field(default=None, max_length=255)
    college: str | None = Field(default=None, max_length=255)
    department: str | None = Field(default=None, max_length=255)
    degree: str | None = Field(default=None, max_length=255)
    major: str | None = Field(default=None, max_length=255)
    degree_status: str | None = Field(default=None, max_length=100)
    degree_year: int | None = Field(default=None, ge=1900, le=2100)

    @field_validator(
        "university",
        "college",
        "department",
        "degree",
        "major",
        "degree_status",
        mode="before",
    )
    @classmethod
    def _blank_to_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class EducationUpdate(EducationCreate):
    """Edit fields on an existing education entry (all optional, same shape)."""


class LeadershipCreate(BaseModel):
    """Add a Finance Society leadership entry to an alumnus's record."""

    model_config = ConfigDict(extra="forbid")

    leadership_role: str = Field(min_length=1, max_length=100)
    role_year: int | None = Field(default=None, ge=1900, le=2100)

    @field_validator("leadership_role", mode="before")
    @classmethod
    def _role_trim(cls, value: str) -> str:
        return value.strip() if isinstance(value, str) else value


class LeadershipUpdate(BaseModel):
    """Edit fields on an existing leadership entry (all optional)."""

    model_config = ConfigDict(extra="forbid")

    leadership_role: str | None = Field(default=None, min_length=1, max_length=100)
    role_year: int | None = Field(default=None, ge=1900, le=2100)

    @field_validator("leadership_role", mode="before")
    @classmethod
    def _role_trim(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class TagCreate(BaseModel):
    """Attach a canonical engagement tag to an alumnus."""

    model_config = ConfigDict(extra="forbid")

    tag: str

    @field_validator("tag", mode="before")
    @classmethod
    def _check_tag(cls, value: str) -> str:
        return validate_tag(value)


class StatusLabelCreate(BaseModel):
    """Attach a canonical status label to an alumnus."""

    model_config = ConfigDict(extra="forbid")

    label: str

    @field_validator("label", mode="before")
    @classmethod
    def _check_label(cls, value: str) -> str:
        return validate_status_label(value)


class EventAttendanceCreate(BaseModel):
    """Mark an alumnus as an attendee of an existing event."""

    model_config = ConfigDict(extra="forbid")

    event_id: int
    attendance_status: str | None = Field(default=None, max_length=100)

    @field_validator("attendance_status", mode="before")
    @classmethod
    def _blank_to_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


def _reject_future_datetime(
    value: datetime.datetime | None,
) -> datetime.datetime | None:
    """Reject an interaction timestamp later than 'now' (H2).

    An interaction records something that has ALREADY happened, so a future
    date/time is invalid. Comparison is timezone-aware: a naive input is treated
    as UTC (matching how the service stamps timestamps) so a client in any zone
    is compared consistently against the server clock. A small skew tolerance
    absorbs client/server clock drift so a legitimately-"now" entry isn't
    rejected over a few seconds.
    """
    if value is None:
        return None
    now = datetime.datetime.now(datetime.UTC)
    compare = value if value.tzinfo is not None else value.replace(tzinfo=datetime.UTC)
    if compare > now + datetime.timedelta(minutes=5):
        raise ValueError("interaction_date_time cannot be in the future.")
    return value


class InteractionCreate(BaseModel):
    """Log an interaction against an alumni (Interactions tab).

    ``interaction_type`` and ``interaction_date_time`` are both REQUIRED (H1) —
    an empty payload is a 422, never a silently-defaulted record. The date/time
    must not be in the future (H2)."""

    model_config = ConfigDict(extra="forbid")

    interaction_type: str = Field(min_length=1, max_length=100)
    interaction_date_time: datetime.datetime
    interaction_notes: str | None = None

    @field_validator("interaction_type", mode="before")
    @classmethod
    def _type_trim(cls, value: str) -> str:
        # Trim and reject whitespace-only (min_length=1 alone lets "   " through).
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                raise ValueError("Interaction type cannot be blank.")
            return stripped
        return value

    @field_validator("interaction_date_time")
    @classmethod
    def _not_future(
        cls, value: datetime.datetime
    ) -> datetime.datetime:
        return _reject_future_datetime(value)

    @field_validator("interaction_notes", mode="before")
    @classmethod
    def _notes_blank_to_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class InteractionUpdate(BaseModel):
    """Edit fields on an existing interaction (all optional)."""

    model_config = ConfigDict(extra="forbid")

    interaction_type: str | None = Field(default=None, min_length=1, max_length=100)
    interaction_date_time: datetime.datetime | None = None
    interaction_notes: str | None = None

    @field_validator("interaction_type", mode="before")
    @classmethod
    def _type_trim(cls, value: str | None) -> str:
        # Only runs when the field is PRESENT in the payload (omitted → default,
        # not validated). So an explicit null or blank is a real attempt to clear
        # the type, which isn't allowed — reject it rather than nulling the row.
        if value is None or (isinstance(value, str) and not value.strip()):
            raise ValueError("Interaction type cannot be blank.")
        return value.strip() if isinstance(value, str) else value

    @field_validator("interaction_date_time")
    @classmethod
    def _not_future(
        cls, value: datetime.datetime | None
    ) -> datetime.datetime | None:
        # An explicit null is a legitimate "clear the date" request (FA-6); only
        # a provided timestamp is checked, and it must not be in the future (H2).
        return _reject_future_datetime(value)

    @field_validator("interaction_notes", mode="before")
    @classmethod
    def _notes_blank_to_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class TaskCreate(BaseModel):
    """Create a follow-up task (Tasks tab)."""

    model_config = ConfigDict(extra="forbid")

    task_title: str = Field(min_length=1, max_length=255)
    due_date: datetime.date | None = None
    task_notes: str | None = None


class TaskCompleteUpdate(BaseModel):
    """Toggle a task's completion state."""

    model_config = ConfigDict(extra="forbid")

    completed: bool


class ContactRead(_Orm):
    contact_info_id: int
    personal_email: str | None = None
    work_email: str | None = None
    phone: str | None = None
    address_line_1: str | None = None
    address_line_2: str | None = None
    city: str | None = None
    state: str | None = None
    zip: str | None = None
    country: str | None = None
    region: str | None = None
    preferred_contact_method: str | None = None
    # The literal best phone/email VALUE from the intake sheet (free text) —
    # distinct from preferred_contact_method, which only names a method. Exposed
    # so it round-trips onto the profile + edit form.
    best_contact: str | None = None


class CurrentCareerRead(_Orm):
    current_employment_id: int
    current_employer: str | None = None
    current_title: str | None = None
    current_industry: str | None = None
    current_industry_secondary: str | None = None
    # `company_address` was retired from the read surface (#287) — never fed by the
    # intake sheet, empty for every alum. Column retained pending a drop migration.
    current_city: str | None = None
    current_state: str | None = None
    current_country: str | None = None
    current_zip: str | None = None
    seniority_level: str | None = None
    last_verified_at: datetime.datetime | None = None


class EmploymentHistoryRead(_Orm):
    employment_history_id: int
    employer_name: str | None = None
    employment_title: str | None = None
    employment_industry: str | None = None
    city: str | None = None
    state: str | None = None
    start_year: int | None = None
    end_year: int | None = None
    is_current: bool


class EducationRead(_Orm):
    education_id: int
    university: str | None = None
    college: str | None = None
    department: str | None = None
    degree: str | None = None
    major: str | None = None
    degree_status: str | None = None
    degree_year: int | None = None


class LeadershipRead(_Orm):
    finance_society_leadership_id: int
    leadership_role: str
    role_year: int | None = None


class ProgramEngagementRead(_Orm):
    engagement_profile_id: int
    nettrek_host_willing: bool
    finance_conference_willing: bool
    mentor_willing: bool
    company_event_sponsor_willing: bool
    guest_speaker_willing: bool
    help_at_event_willing: bool
    case_competition_host_willing: bool
    women_in_finance_mentor_willing: bool
    hired_finance_intern: bool
    hired_finance_full_time: bool
    piff_donor: bool
    cfp_designation: str | None = None
    cfa_designation: str | None = None
    cpa_designation: str | None = None
    engagement_notes: str | None = None


class EngagementNoteRead(_Orm):
    engagement_id: int
    engagement_interest_type: str | None = None
    engagement_notes: str | None = None


class SurveyRead(_Orm):
    """One row of the profile's Surveys tab.

    Mostly NOT a stored row: `profile._derive_survey_history` builds these from
    `survey_responses` / `survey_send_log` / `survey_schedule`, plus any legacy
    `surveys` rows. Derived rows carry a synthetic `survey_id` (0 or negative) —
    it is a list key only, never a handle to fetch or mutate. See
    `models.crm.Survey` before adding a write path.
    """

    survey_id: int
    survey_year: int | None = None
    survey_due_date: datetime.date | None = None
    completed: bool
    completed_at: datetime.datetime | None = None
    survey_status: str | None = None
    survey_notes: str | None = None


class InteractionRead(_Orm):
    interaction_id: int
    interaction_type: str | None = None
    interaction_date_time: datetime.datetime | None = None
    interaction_notes: str | None = None
    # Internal user PK is never disclosed; only the resolved display name
    # ``logged_by`` leaves the API (FERPA — minimize internal identifiers).
    logged_by: str | None = None


class TaskRead(_Orm):
    follow_up_task_id: int
    task_title: str | None = None
    due_date: datetime.date | None = None
    completed: bool
    completed_at: datetime.datetime | None = None
    task_notes: str | None = None
    # Internal assignee PK is never disclosed; only the resolved display name
    # ``assigned_to`` leaves the API.
    assigned_to: str | None = None


class AdminTaskItem(_Orm):
    """A single follow-up task in the cross-alumni admin task list.

    Reuses the ``TaskRead`` task fields, plus the owning alumnus's id and display
    name so the row can deep-link to the profile. ``assigned_to`` is the
    resolved assignee display name (None when unassigned)."""

    follow_up_task_id: int
    alumni_id: int
    alumni_name: str | None = None
    task_title: str | None = None
    due_date: datetime.date | None = None
    completed: bool
    completed_at: datetime.datetime | None = None
    task_notes: str | None = None
    assigned_to_user_id: int | None = None
    assigned_to: str | None = None


class AdminTaskPage(BaseModel):
    """A page of cross-alumni follow-up tasks plus the pagination envelope."""

    items: list[AdminTaskItem]
    total: int
    limit: int
    offset: int


class AttachmentRead(_Orm):
    attachment_id: int
    file_name: str
    file_type: str | None = None
    attachment_notes: str | None = None
    uploaded_at: datetime.datetime
    # Internal uploader PK is never disclosed; only the resolved display name
    # ``uploaded_by`` leaves the API (FERPA — minimize internal identifiers),
    # matching how ``InteractionRead``/``TaskRead`` hide their user PKs.
    uploaded_by: str | None = None


class EventAttendedRead(_Orm):
    event_id: int
    event_name: str
    event_type: str | None = None
    event_date: datetime.date | None = None
    event_location: str | None = None
    attendance_status: str | None = None


class ConferenceAttendedRead(BaseModel):
    """One line of the profile's "Conferences" list (api#741 / api#742).

    One entry per conference ATTENDANCE row, never collapsed: two different
    conference events that share a name and date are two lines. A conference
    is an attended event whose type or name contains "conference" (the
    conference imports create their events with type "Conference")."""

    event_id: int
    event_name: str
    event_date: datetime.date | None = None


class EngagementHistoryItem(BaseModel):
    """One chip in the profile's "Engagement history" row (api#715).

    DERIVED at read time, never stored: one item per distinct interaction type
    (``kind == "interaction"``, label = the type, e.g. "Coffee chat") and one per
    event attended (``kind == "event"``, label = event name + year, e.g.
    "NetTrek NYC 2026"). Deleting the interaction or the attendance row removes
    the chip on the next read. ``dates`` (newest first) are what the chip's
    hover shows; an interaction logged without a date contributes none.

    Carries nothing beyond what ``interactions`` / ``events`` already disclose to
    the same caller (type, date, event name) -- no notes, no logger."""

    kind: Literal["interaction", "event"]
    label: str
    dates: list[datetime.date] = []


# A custom engagement's label is the chip text, so it gets the interaction-type
# length (varchar(100)) and the same blank / invisible-character rules as a name.
CUSTOM_ENGAGEMENT_LABEL_MAX = 100
CUSTOM_ENGAGEMENT_YEAR_MIN = 1900


def _custom_engagement_year_max() -> int:
    """Next year at the latest: an engagement can be logged for an upcoming
    month, but not for one years away (a typo for this year)."""
    return datetime.date.today().year + 1


class CustomEngagementCreate(BaseModel):
    """Add a custom engagement to an alum's Engagement history (api#744).

    A free-text ``label`` (e.g. "Case competition host") plus the ``month``
    (1-12) and ``year`` it happened. All three are required."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=CUSTOM_ENGAGEMENT_LABEL_MAX)
    month: int = Field(ge=1, le=12)
    year: int = Field(ge=CUSTOM_ENGAGEMENT_YEAR_MIN)

    @field_validator("label", mode="before")
    @classmethod
    def _label_clean(cls, value: object) -> object:
        if isinstance(value, str):
            # Collapse inner runs of whitespace so "Case  competition" and
            # "Case competition" become one chip, then reject blank.
            stripped = " ".join(value.split())
            if not stripped:
                raise ValueError("Engagement label cannot be blank.")
            if _has_control_chars(stripped):
                raise ValueError("Engagement label contains invalid characters.")
            return stripped
        return value

    @field_validator("year")
    @classmethod
    def _year_not_far_future(cls, value: int) -> int:
        limit = _custom_engagement_year_max()
        if value > limit:
            raise ValueError(f"Year must be {limit} or earlier.")
        return value


class CustomEngagementRead(_Orm):
    """One custom engagement (api#744). The profile collapses rows with the
    same label (case-insensitive) into one chip whose hover lists every
    month/year.

    ``can_delete`` is resolved for the CALLER: their own rows always, anyone's
    with ``alumni.edit`` -- the same rule as deleting an interaction. The
    author is never disclosed (no user id, no name)."""

    custom_engagement_id: int
    label: str
    month: int
    year: int
    created_at: datetime.datetime
    can_delete: bool = False


class AuditEntryRead(_Orm):
    audit_log_id: int
    action_type: str
    field_name: str | None = None
    old_value: str | None = None
    new_value: str | None = None
    created_at: datetime.datetime
    # Internal actor PK is never disclosed; only the resolved display name
    # ``performed_by`` leaves the API (FERPA — minimize internal identifiers),
    # matching how ``InteractionRead``/``TaskRead`` hide their user PKs.
    performed_by: str | None = None


class PayItForwardSummary(BaseModel):
    """Per-alumnus Pay It Forward Fund roll-up shown on the profile (#403).

    Aggregated from the donations ledger. ``last_donation_amount`` and
    ``total_lifetime_amount`` are DOLLAR amounts, gated to amount-viewers
    (full_access+) exactly like the donations endpoints — they are ``null`` for a
    caller without that capability, while ``donation_count`` and
    ``last_donation_date`` stay visible. ``last_donation_date`` is month-level:
    the ledger records a year + optional month (no day), so the day is always the
    1st and the month defaults to January when only a year is on file. A
    non-donor has ``donation_count == 0`` and every other field ``null``."""

    last_donation_amount: float | None = None
    last_donation_date: datetime.date | None = None
    total_lifetime_amount: float | None = None
    donation_count: int = 0


class ProfileRead(BaseModel):
    """The full profile aggregate for one alumni."""

    alumni: AlumniRead
    # When alumni.spouse_alumni_id is set, the linked alumnus's current display
    # name — so the profile can render a deep-link with an up-to-date label even
    # if the stored spouse_first_name/last_name drift. None when not linked.
    spouse_alumni_name: str | None = None
    contact: ContactRead | None = None
    current_career: CurrentCareerRead | None = None
    employment_history: list[EmploymentHistoryRead] = []
    education: list[EducationRead] = []
    leadership: list[LeadershipRead] = []
    program_engagement: ProgramEngagementRead | None = None
    engagement_notes: list[EngagementNoteRead] = []
    tags: list[str] = []
    status_labels: list[str] = []
    surveys: list[SurveyRead] = []
    # Next scheduled survey send for this alum's graduation year, from the survey
    # send-scheduler (#364/#542). None when the class has no runnable schedule.
    next_survey_date: datetime.date | None = None
    # The profile's survey box (fa-web-app #957). `survey_last_submitted_at`:
    # their newest survey reply that staff have not rejected (pending, applied
    # or confirmed) -- the box then reads "Last updated <date> by <them>".
    # `survey_last_sent_at`: the last survey email of any kind (class campaign
    # or one-off from the profile). None when there is none.
    survey_last_submitted_at: datetime.datetime | None = None
    survey_last_sent_at: datetime.datetime | None = None
    interactions: list[InteractionRead] = []
    interaction_count: int = 0
    tasks: list[TaskRead] = []
    attachments: list[AttachmentRead] = []
    events: list[EventAttendedRead] = []
    # "Conferences" list (api#741): the conference subset of ``events``, one
    # line per attendance, repeats kept.
    conferences: list[ConferenceAttendedRead] = []
    # "Engagement history" chips (api#715), derived from ALL of the alum's
    # interactions (not just the 50 returned above) and event attendance.
    engagement_history: list[EngagementHistoryItem] = []
    # Staff-typed engagements (api#744), newest first. Shown in the same
    # Engagement history row; the frontend merges same-label rows into one
    # chip. Kept OUT of ``engagement_history`` so a client that predates them
    # is unaffected.
    custom_engagements: list[CustomEngagementRead] = []
    # Pay It Forward Fund roll-up (#403). Always present; a non-donor reads as
    # ``donation_count == 0`` with null amounts/date. Amounts are gated to
    # amount-viewers (full_access+) in the profile service.
    pay_it_forward: PayItForwardSummary = Field(default_factory=PayItForwardSummary)
    audit: list[AuditEntryRead] = []

    @computed_field  # type: ignore[prop-decorator]
    @property
    def employer_display(self) -> str | None:
        """What the profile SHOWS as the employer (#536): ``current_career
        .current_employer`` when set, else ``alumni.employment_status`` for the
        non-employed statuses, else null. Lives on the aggregate rather than on
        ``CurrentCareerRead`` because the fallback must still fire when there
        is NO career row at all. Same function as the alumni list and the CSV
        export; the stored fields are untouched."""
        company = self.current_career.current_employer if self.current_career else None
        return employer_display(company, self.alumni.employment_status)
