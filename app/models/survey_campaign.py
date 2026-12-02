"""Past survey campaigns and the engineer's campaign groups (api#714).

``survey_campaigns`` — one row per (graduation year, cycle): a CAMPAIGN.
--------------------------------------------------------------------------
Every number on the Progress tab is scoped to a year's CURRENT cycle, so the
moment "Start new survey cycle" advances ``survey_schedule.cycle_seq`` the old
campaign's sent / replied counts stop being reportable. This table is where they
go first.

A row has two states, told apart by ``frozen_at``:

* LIVE (``frozen_at IS NULL``) — the campaign a year is running right now. Its
  numbers are NOT stored: they are computed on every read with the same rules
  the Progress table uses, so the two can never disagree. The row exists so the
  campaign has a stable id (to group it) and an editable label from day one.
* FROZEN — the cycle has ended (a new cycle started, or the campaign was
  deleted). ``sent`` / ``filled_out`` / ``bounced`` — and, since
  2026-12-02_survey_campaign_progress_columns.sql, the rest of the Progress
  row — were written in the SAME
  transaction that advanced the cycle, so the advance cannot commit without
  them. From then on the row is read as stored and never recomputed.

NUMBERS ONLY. No alumni ids, names or addresses — the per-person history already
lives in ``survey_send_log`` / ``survey_responses``; this is a report.

``opened`` is nullable and currently always NULL: opens are not tracked (Resend
open tracking is not recorded anywhere), and a 0 would claim nobody opened it.

``label`` NULL means "use the default" (``Class of 2023, Dec 2026 re-send``),
which is derived from the start date so it stays right if the date is corrected
before the campaign runs. An engineer can set it; freezing stores the effective
label so a frozen campaign's name never shifts.

See ``database/migrations/2026-12-02_survey_campaign_history.sql``.
"""

import datetime

from sqlalchemy import (
    BigInteger,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.mixins import TimestampMixin

FROZEN_NEW_CYCLE = "new_cycle"
FROZEN_DELETED = "deleted"


class SurveyCampaign(TimestampMixin, Base):
    __tablename__ = "survey_campaigns"
    __table_args__ = (
        UniqueConstraint("graduation_year", "cycle_seq", name="uq_survey_campaigns_year_cycle"),
    )

    survey_campaign_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    graduation_year: Mapped[int] = mapped_column(Integer, nullable=False)
    cycle_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    # NULL = the default label (see module docstring).
    label: Mapped[str | None] = mapped_column(String(120))
    # Stored at freeze. While live, the start date is the schedule's.
    start_date: Mapped[datetime.date | None] = mapped_column(Date)
    # The day the cycle ended (the numbers are as of this day). NULL while live.
    end_date: Mapped[datetime.date | None] = mapped_column(Date)
    # The schedule status when the cycle ended (completed / cancelled / ...).
    final_status: Mapped[str | None] = mapped_column(String(20))
    frozen_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    frozen_reason: Mapped[str | None] = mapped_column(String(20))
    frozen_by_user_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.user_id", ondelete="SET NULL")
    )
    sent: Mapped[int | None] = mapped_column(Integer)
    opened: Mapped[int | None] = mapped_column(Integer)
    filled_out: Mapped[int | None] = mapped_column(Integer)
    bounced: Mapped[int | None] = mapped_column(Integer)
    # The rest of the Progress row, frozen with it (columns "Looks good", "No
    # reply yet", "To review", "Applied", "Rejected", "Needs follow-up",
    # "Median time to complete"). NULL while live, and NULL on campaigns frozen
    # before 2026-12-02_survey_campaign_progress_columns.sql — shown as a dash.
    confirmed: Mapped[int | None] = mapped_column(Integer)
    no_reply_yet: Mapped[int | None] = mapped_column(Integer)
    awaiting_review: Mapped[int | None] = mapped_column(Integer)
    applied: Mapped[int | None] = mapped_column(Integer)
    rejected: Mapped[int | None] = mapped_column(Integer)
    needs_follow_up: Mapped[int | None] = mapped_column(Integer)
    median_fill_seconds: Mapped[float | None] = mapped_column(Float)


class SurveyCampaignGroup(TimestampMixin, Base):
    """An engineer-named set of campaigns, compared as one (api#714)."""

    __tablename__ = "survey_campaign_groups"

    survey_campaign_group_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # Unique case-insensitively in Postgres (index on lower(name)); the service
    # checks it too so the error is a clean 409.
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    created_by_user_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.user_id", ondelete="SET NULL")
    )


class SurveyCampaignGroupMember(Base):
    __tablename__ = "survey_campaign_group_members"

    survey_campaign_group_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("survey_campaign_groups.survey_campaign_group_id", ondelete="CASCADE"),
        primary_key=True,
    )
    survey_campaign_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("survey_campaigns.survey_campaign_id", ondelete="CASCADE"),
        primary_key=True,
    )
    added_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
