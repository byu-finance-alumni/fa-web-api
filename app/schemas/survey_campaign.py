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
