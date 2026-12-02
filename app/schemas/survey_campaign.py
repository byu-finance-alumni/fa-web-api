"""Past survey campaigns + engineer campaign groups (api#714). Numbers only."""

from __future__ import annotations

import datetime

from pydantic import BaseModel, Field, field_validator


class SurveyCampaignHistoryItem(BaseModel):
    """One campaign (graduation year + cycle), live or frozen.

    ``live`` campaigns are the one each year is running right now: their numbers
    are computed on this read with the Progress table's own rules. Frozen ones
    were saved when the cycle ended and never change."""

    survey_campaign_id: int
    graduation_year: int
    cycle_seq: int
    label: str
    # True when an engineer named it; False = the default label.
    label_is_custom: bool
    start_date: datetime.date | None = None
    # The day the cycle ended — the numbers are as of this day. None while live.
    end_date: datetime.date | None = None
    live: bool
    # The schedule status (live) or the status when it ended (frozen).
    status: str | None = None
    # Distinct alumni emailed in this campaign.
    sent: int
    # Not tracked (no open tracking is recorded), so always None today.
    opened: int | None = None
    # Distinct alumni emailed who replied (the Progress table's "Replied").
    filled_out: int
    # Distinct alumni with a permanent bounce on one of this campaign's emails.
    bounced: int
    # filled_out / sent as a percentage (one decimal), None when sent == 0.
    response_rate: float | None = None
    frozen_at: datetime.datetime | None = None


class SurveyCampaignLabelUpdate(BaseModel):
    """``PATCH /survey/campaign-history/{id}``. Empty / null = default label."""

    label: str | None = Field(default=None, max_length=120)

    @field_validator("label")
    @classmethod
    def _strip(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = " ".join(v.split())
        return v or None


class SurveyCampaignGroupNameRequest(BaseModel):
    """Create / rename a group."""

    name: str = Field(min_length=1, max_length=120)

    @field_validator("name")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = " ".join(v.split())
        if not v:
            raise ValueError("Name cannot be blank.")
        return v


class SurveyCampaignGroupAddRequest(BaseModel):
    survey_campaign_id: int = Field(ge=1)


class SurveyCampaignGroupTotals(BaseModel):
    campaigns: int
    sent: int
    # None when no member has an opened count (which is all of them today).
    opened: int | None = None
    filled_out: int
    bounced: int
    # Recomputed from the summed counts, never an average of member rates.
    response_rate: float | None = None


class SurveyCampaignGroupItem(BaseModel):
    survey_campaign_group_id: int
    name: str
    created_at: datetime.datetime | None = None
    campaigns: list[SurveyCampaignHistoryItem]
    totals: SurveyCampaignGroupTotals


# ------------------------------------------- group boxes on the Survey tab ----
#
# ``GET /survey/campaign-groups/progress``: every group as a copy of the
# Campaign Progress table. Field names match ``SurveyScheduleItem`` where the
# column is the same, so the UI maps both through one set of rules.


class SurveyCampaignProgressRow(BaseModel):
    """One campaign in a group, as a Campaign Progress row.

    LIVE rows are computed on this read with the Progress table's own code.
    FROZEN rows were saved when the cycle ended. ``None`` means "not known"
    (rendered as a dash): campaigns frozen before the full row was saved have
    only ``recipients`` and ``replied``."""

    survey_campaign_id: int
    graduation_year: int
    cycle_seq: int
    label: str
    live: bool
    status: str | None = None
    start_date: datetime.date | None = None
    end_date: datetime.date | None = None
    # "Emailed" and "Replied" — always known.
    recipients: int
    replied: int
    # "Looks good", "No reply yet", "To review", "Applied", "Rejected",
    # "Needs follow-up", "Median time to complete".
    confirmed: int | None = None
    no_reply_yet: int | None = None
    awaiting_review: int | None = None
    applied: int | None = None
    rejected: int | None = None
    non_responders: int | None = None
    median_fill_seconds: float | None = None


class SurveyCampaignProgressTotals(BaseModel):
    """The "All years" row: each column summed down the group, exactly as the
    Progress table totals. ``None`` when any campaign in the group lacks that
    column, so a total never silently leaves a campaign out. No median: a
    median of medians is true of no population (the table shows a dash)."""

    recipients: int
    replied: int
    confirmed: int | None = None
    no_reply_yet: int | None = None
    awaiting_review: int | None = None
    applied: int | None = None
    rejected: int | None = None
    non_responders: int | None = None


class SurveyCampaignGroupProgress(BaseModel):
    survey_campaign_group_id: int
    name: str
    created_at: datetime.datetime | None = None
    rows: list[SurveyCampaignProgressRow]
    totals: SurveyCampaignProgressTotals


class SurveyCampaignRoundProgress(BaseModel):
    """One previous round on the Survey tab: every campaign whose cycle ended on
    ``ended_on`` (e.g. one "Start new cycle for all years" press), as a copy of
    the Campaign Progress table. Numbers only."""

    ended_on: datetime.date
    rows: list[SurveyCampaignProgressRow]
    totals: SurveyCampaignProgressTotals
