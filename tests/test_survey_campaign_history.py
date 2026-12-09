"""Past survey campaigns + engineer campaign groups (api#714).

Two things must hold, and both are tested here:

1. STARTING A NEW CYCLE NEVER LOSES THE PREVIOUS CYCLE'S NUMBERS. The Progress
   counts are cycle-scoped, so before this change the moment
   ``start_new_cycle`` advanced ``cycle_seq`` the old campaign's sent / replied
   figures were unreportable. The freeze runs inside the same transaction, so
   these tests run the real service against a real (in-memory SQLite) schema
   built from the models and check the frozen row afterwards — and that a
   later reply does not move it.
2. ONLY THE ENGINEER CAN USE THE GROUPING ENDPOINTS (and the label edit), while
   the history read is open to the read-only progress capability.
"""

from __future__ import annotations

import asyncio
import datetime
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import BigInteger, create_engine, select, text
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.dependencies.auth import get_current_db_user
from app.core import rate_limit
from app.core.database import Base, get_session
from app.core.errors import ConflictError, NotFoundError
from app.main import app
from app.models.audit import AuditLog
from app.models.survey_campaign import (
    SurveyCampaign,
    SurveyCampaignGroup,
    SurveyCampaignGroupMember,
)
from app.models.survey_email_event import SurveyEmailEvent
from app.models.survey_retirement import SurveyCampaignRetirement
from app.models.survey_schedule import SurveySchedule, SurveySendLog
from app.models.user import User
from app.schemas.auth import UserContext
from app.services import survey_campaign_history as history
from app.services import survey_schedule

_YEAR = 2023
_START = datetime.date(2026, 10, 22)


@compiles(BigInteger, "sqlite")
def _bigint_is_integer_on_sqlite(type_, compiler, **kw) -> str:
    return "INTEGER"


class _Session:
    """The async-session surface the services use, over a synchronous one."""

    def __init__(self, session: Session):
        self._s = session
        self.audit: list[AuditLog] = []

    async def execute(self, stmt):
        return self._s.execute(stmt)

    async def scalar(self, stmt):
        return self._s.scalar(stmt)

    async def get(self, model, pk):
        return self._s.get(model, pk)

    def add(self, obj):
        # `audit_logs` is not in this schema; record and keep out of the flush.
        if isinstance(obj, AuditLog):
            self.audit.append(obj)
        else:
            self._s.add(obj)

    async def delete(self, obj):
        self._s.delete(obj)

    async def flush(self):
        self._s.flush()

    async def commit(self):
        self._s.commit()

    async def rollback(self):
        self._s.rollback()


@pytest.fixture
def world():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as conn:
        Base.metadata.create_all(
            conn,
            tables=[
                # `get_schedule` resolves the creator's display name.
                User.__table__,
                SurveySchedule.__table__,
                SurveySendLog.__table__,
                SurveyCampaignRetirement.__table__,
                SurveyEmailEvent.__table__,
                SurveyCampaign.__table__,
                SurveyCampaignGroup.__table__,
                SurveyCampaignGroupMember.__table__,
            ],
        )
        conn.execute(
            text(
                "CREATE TABLE survey_responses ("
                " survey_response_id INTEGER PRIMARY KEY,"
                " alumni_id INTEGER NOT NULL,"
                " graduation_year INTEGER,"
                " payload TEXT NOT NULL DEFAULT '{}',"
                " status VARCHAR(20) NOT NULL,"
                " submitted_at TIMESTAMP NOT NULL)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE survey_reset_log ("
                " survey_reset_id INTEGER PRIMARY KEY,"
                " alumni_id INTEGER NOT NULL,"
                " reset_seq INTEGER NOT NULL,"
                " reset_at TIMESTAMP NOT NULL)"
            )
        )
    with Session(engine) as s:
        yield _World(s)


class _World:
    def __init__(self, s: Session):
        self.s = s
        self.session = _Session(s)
        self._log = 0
        self._resp = 0

    def schedule(self, year=_YEAR, *, cycle=1, status="active", start=_START):
        self.s.execute(
            SurveySchedule.__table__.insert(),
            [
                {
                    "survey_schedule_id": year * 10 + cycle,
                    "graduation_year": year,
                    "start_date": start,
                    "status": status,
                    "cycle_seq": cycle,
                }
            ],
        )
        self.s.commit()

    def sent(self, alumni_id, *, year=_YEAR, cycle=1, stages=(0,), email_id=None):
        for stage in stages:
            self._log += 1
            self.s.execute(
                SurveySendLog.__table__.insert(),
                [
                    {
                        "survey_send_log_id": self._log,
                        "graduation_year": year,
                        "alumni_id": alumni_id,
                        "stage": stage,
                        "cycle_seq": cycle,
                        "reset_seq": 0,
                        "sent_at": datetime.datetime(2026, 10, 22, 18, tzinfo=datetime.UTC),
                        "resend_email_id": email_id if stage == 0 else None,
                    }
                ],
            )
        self.s.commit()

    def replied(self, alumni_id, *, status="pending", year=_YEAR, at=None):
        self._resp += 1
        self.s.execute(
            text(
                "INSERT INTO survey_responses (survey_response_id, alumni_id,"
                " graduation_year, status, submitted_at) VALUES (:i, :a, :y, :s, :t)"
            ),
            {
                "i": self._resp,
                "a": alumni_id,
                "y": year,
                "s": status,
                "t": at or datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=1),
            },
        )
        self.s.commit()

    def bounced(self, email_id, alumni_id):
        self.s.execute(
            SurveyEmailEvent.__table__.insert(),
            [
                {
                    "survey_email_event_id": alumni_id,
                    "resend_email_id": email_id,
                    "alumni_id": alumni_id,
                    "graduation_year": _YEAR,
                    "event_type": "email.bounced",
                    "bounce_type": "permanent",
                    "svix_id": f"svix-{email_id}",
                }
            ],
        )
        self.s.commit()

    def run(self, coro):
        return asyncio.run(coro)

    def upkeep(self):
        """What the daily survey cron does for the campaign history."""
        return self.run(history.run_upkeep(self.session))

    def read_history(self):
        """The GET alone — a pure read."""
        return self.run(history.list_history(self.session))

    def history(self):
        """The history as a reader sees it once the daily job has run."""
        self.upkeep()
        return self.read_history()

    def new_cycle(self, start=datetime.date(2026, 12, 4), year=_YEAR, force=False):
        """What ``POST /schedules/{year}/new-cycle`` does: advance, then add the
        new cycle's live row."""
        item = self.run(
            survey_schedule.start_new_cycle(
                self.session,
                graduation_year=year,
                start_date=start,
                actor_user_id=7,
                force=force,
            )
        )
        self.run(history.ensure_live_rows_quietly(self.session))
        return item


def _seed_campaign(w: _World):
    """4 emailed, 2 replied (one 'rejected' does not count), 1 bounced."""
    w.schedule()
    w.sent(1, email_id="e1")
    w.sent(2, email_id="e2")
    w.sent(3, email_id="e3")
    w.sent(4, email_id="e4", stages=(0, 1))
    w.replied(1, status="applied")
    w.replied(2, status="confirmed")
    w.replied(3, status="rejected")
    w.bounced("e4", 4)


# ------------------------------------------------------- live campaigns -----


def test_a_live_campaign_is_listed_and_computed_on_the_fly(world):
    _seed_campaign(world)
    [item] = world.history()
    assert item.live is True
    assert item.graduation_year == _YEAR and item.cycle_seq == 1
    assert item.label == "Class of 2023, Oct 2026 survey"
    assert item.label_is_custom is False
    assert (item.sent, item.filled_out, item.bounced) == (4, 2, 1)
    assert item.opened is None  # not tracked — never a fake 0
    assert item.response_rate == 50.0
    assert item.status == "active"
    assert item.end_date is None
    # Nothing was stored for a live campaign: numbers stay NULL in the row.
    row = world.s.scalars(select(SurveyCampaign)).one()
    assert row.frozen_at is None and row.sent is None

    # ...so a new reply shows up on the next read.
    world.replied(4, status="pending")
    [item] = world.history()
    assert item.filled_out == 3


def test_live_numbers_match_the_progress_table(world):
    _seed_campaign(world)
    [progress] = world.run(survey_schedule.list_schedules(world.session))
    [item] = world.history()
    assert item.sent == progress.recipients
    assert item.filled_out == progress.replied


def test_reading_twice_creates_one_row(world):
    _seed_campaign(world)
    world.history()
    world.history()
    assert len(world.s.scalars(select(SurveyCampaign)).all()) == 1


# ------------------------------------------- the never-lose-numbers rule ----


def test_starting_a_new_cycle_never_loses_the_previous_numbers(world):
    _seed_campaign(world)
    world.history()  # the live row exists, as after the migration backfill

    world.new_cycle()

    rows = world.history()
    assert [(r.cycle_seq, r.live) for r in rows] == [(2, True), (1, False)]
    new, old = rows
    # The previous campaign, frozen with exactly what it had.
    assert (old.sent, old.filled_out, old.bounced) == (4, 2, 1)
    assert old.response_rate == 50.0
    assert old.start_date == _START
    assert old.end_date is not None
    assert old.status == "active"
    assert old.label == "Class of 2023, Oct 2026 survey"
    # The new one starts empty and is labelled as a re-send.
    assert (new.sent, new.filled_out) == (0, 0)
    assert new.label == "Class of 2023, Dec 2026 re-send"

    # Frozen means frozen: a later reply does not move the old campaign.
    world.replied(4, status="applied")
    old_again = [r for r in world.history() if r.cycle_seq == 1][0]
    assert old_again.filled_out == 2


def test_the_freeze_works_even_without_a_live_row(world):
    # A campaign created after the migration and never read still gets saved.
    _seed_campaign(world)
    world.new_cycle()
    frozen = world.s.scalars(select(SurveyCampaign).where(SurveyCampaign.cycle_seq == 1)).one()
    assert frozen.frozen_reason == "new_cycle"
    assert (frozen.sent, frozen.filled_out, frozen.bounced) == (4, 2, 1)
    assert frozen.frozen_by_user_id == 7


def test_two_advances_keep_both_past_campaigns(world):
    _seed_campaign(world)
    world.new_cycle()
    world.sent(5, cycle=2)
    world.sent(6, cycle=2)
    # A second start within 14 days needs force (api#736).
    world.new_cycle(start=datetime.date(2027, 3, 1), force=True)
    rows = world.history()
    assert [(r.cycle_seq, r.live, r.sent) for r in rows] == [
        (3, True, 0),
        (2, False, 2),
        (1, False, 4),
    ]


def test_a_cycle_that_emailed_nobody_is_not_kept(world):
    world.schedule(status="scheduled")
    world.history()
    world.new_cycle()
    rows = world.history()
    assert [(r.cycle_seq, r.live) for r in rows] == [(2, True)]


def test_deleting_a_campaign_keeps_its_numbers(world):
    _seed_campaign(world)
    world.run(survey_schedule.delete_schedule(world.session, _YEAR, actor_user_id=7))
    [item] = world.history()
    assert item.live is False
    assert (item.sent, item.filled_out) == (4, 2)
    row = world.s.scalars(select(SurveyCampaign)).one()
    assert row.frozen_reason == "deleted"


def test_history_is_newest_year_then_newest_cycle_first(world):
    world.schedule(2021)
    world.schedule(2024)
    world.schedule(2022, cycle=3)
    assert [(r.graduation_year, r.cycle_seq) for r in world.history()] == [
        (2024, 1),
        (2022, 3),
        (2021, 1),
    ]


def test_no_per_person_data_leaves_the_history():
    fields = set(history.SurveyCampaignHistoryItem.model_fields)
    for banned in ("alumni_id", "email", "name", "alumni", "sent_to"):
        assert not any(banned in f for f in fields), banned


# ---------------------------------------------------------------- labels ----


def test_label_edit_and_reset(world):
    _seed_campaign(world)
    [item] = world.history()
    cid = item.survey_campaign_id
    out = world.run(
        history.set_label(world.session, cid, "Fall 2026 class survey", actor_user_id=7)
    )
    assert out.label == "Fall 2026 class survey" and out.label_is_custom
    # The custom label survives the freeze.
    world.new_cycle()
    old = [r for r in world.history() if r.cycle_seq == 1][0]
    assert old.label == "Fall 2026 class survey" and old.label_is_custom
    back = world.run(history.set_label(world.session, cid, None, actor_user_id=7))
    assert back.label == "Class of 2023, Oct 2026 survey" and not back.label_is_custom
    assert any(a.action_type == "survey_campaign_label" for a in world.session.audit)


def test_label_on_a_missing_campaign_is_404(world):
    with pytest.raises(NotFoundError):
        world.run(history.set_label(world.session, 999, "x", actor_user_id=7))


# ---------------------------------------------------------------- groups ----


def test_groups_create_add_totals_remove_rename_delete(world):
    _seed_campaign(world)
    world.schedule(2024)
    world.sent(10, year=2024)
    world.sent(11, year=2024)
    world.replied(10, year=2024)
    ids = {r.graduation_year: r.survey_campaign_id for r in world.history()}

    g = world.run(history.create_group(world.session, "Dec 2026 re-sends", actor_user_id=7))
    gid = g.survey_campaign_group_id
    assert g.campaigns == [] and g.totals.sent == 0 and g.totals.response_rate is None

    world.run(history.add_to_group(world.session, gid, ids[2023], actor_user_id=7))
    g = world.run(history.add_to_group(world.session, gid, ids[2024], actor_user_id=7))
    # Adding twice is a no-op.
    g = world.run(history.add_to_group(world.session, gid, ids[2024], actor_user_id=7))
    assert len(g.campaigns) == 2
    # Totals are sums, and the rate is recomputed from them (3/6), not averaged
    # from 50% and 50%... which here happen to agree, so check the counts too.
    assert (g.totals.sent, g.totals.filled_out, g.totals.bounced) == (6, 3, 1)
    assert g.totals.response_rate == 50.0
    assert g.totals.opened is None

    g = world.run(history.remove_from_group(world.session, gid, ids[2023], actor_user_id=7))
    assert [c.graduation_year for c in g.campaigns] == [2024]
    assert g.totals.response_rate == 50.0

    g = world.run(history.rename_group(world.session, gid, "Spring", actor_user_id=7))
    assert g.name == "Spring"

    world.run(history.delete_group(world.session, gid, actor_user_id=7))
    assert world.run(history.list_groups(world.session)) == []
    # Deleting a group never deletes the campaigns.
    assert len(world.history()) == 2
    actions = [a.action_type for a in world.session.audit]
    for a in (
        "survey_campaign_group_create",
        "survey_campaign_group_add",
        "survey_campaign_group_remove",
        "survey_campaign_group_rename",
        "survey_campaign_group_delete",
    ):
        assert a in actions


def test_group_names_are_unique_case_insensitively(world):
    world.run(history.create_group(world.session, "Trend A", actor_user_id=7))
    with pytest.raises(ConflictError):
        world.run(history.create_group(world.session, "trend a", actor_user_id=7))
    g = world.run(history.create_group(world.session, "Trend B", actor_user_id=7))
    with pytest.raises(ConflictError):
        world.run(
            history.rename_group(
                world.session, g.survey_campaign_group_id, "TREND A", actor_user_id=7
            )
        )


def test_a_grouped_campaign_survives_its_freeze(world):
    _seed_campaign(world)
    [item] = world.history()
    g = world.run(history.create_group(world.session, "G", actor_user_id=7))
    world.run(
        history.add_to_group(
            world.session, g.survey_campaign_group_id, item.survey_campaign_id, actor_user_id=7
        )
    )
    world.new_cycle()
    [g] = world.run(history.list_groups(world.session))
    [member] = g.campaigns
    assert member.live is False and member.sent == 4


def test_adding_a_missing_campaign_or_to_a_missing_group_is_404(world):
    g = world.run(history.create_group(world.session, "G", actor_user_id=7))
    with pytest.raises(NotFoundError):
        world.run(
            history.add_to_group(world.session, g.survey_campaign_group_id, 999, actor_user_id=7)
        )
    with pytest.raises(NotFoundError):
        world.run(history.add_to_group(world.session, 999, 1, actor_user_id=7))


# --------------------------------------- full Progress row in the freeze ----


def _seed_full_campaign(w: _World):
    """_seed_campaign plus someone who had all three emails and never replied,
    so "Needs follow-up" is non-zero, and a pending reply for "To review"."""
    _seed_campaign(w)
    w.sent(5, stages=(0, 1, 2))
    w.sent(6)
    w.replied(6, status="pending")


_PROGRESS_FIELDS = (
    "recipients",
    "replied",
    "confirmed",
    "awaiting_review",
    "applied",
    "rejected",
    "non_responders",
    "median_fill_seconds",
)


def test_a_new_cycle_freeze_stores_the_full_progress_row(world, monkeypatch):
    _seed_full_campaign(world)
    # SQLite cannot compute the median; stand one in for BOTH the table and the
    # freeze (they read the same aggregate), so the stored median is checked too.
    async def _medians(*_args):
        return {_YEAR: 321.5}

    monkeypatch.setattr(survey_schedule, "_median_fill_times", _medians)

    # What the Progress table shows just before the cycle ends.
    [before] = world.run(survey_schedule.list_schedules(world.session))
    assert before.non_responders >= 1 and before.awaiting_review >= 1  # non-trivial

    world.new_cycle()

    row = world.s.scalars(select(SurveyCampaign).where(SurveyCampaign.cycle_seq == 1)).one()
    assert row.frozen_at is not None
    assert row.sent == before.recipients
    assert row.filled_out == before.replied
    assert row.confirmed == before.confirmed
    assert row.awaiting_review == before.awaiting_review
    assert row.applied == before.applied
    assert row.rejected == before.rejected
    assert row.needs_follow_up == before.non_responders
    assert row.no_reply_yet == max(0, before.recipients - before.replied)
    assert row.median_fill_seconds == before.median_fill_seconds == 321.5
    assert row.final_status == before.status
    # Every new column was written — none left NULL.
    for col in (
        "confirmed",
        "no_reply_yet",
        "awaiting_review",
        "applied",
        "rejected",
        "needs_follow_up",
        "median_fill_seconds",
    ):
        assert getattr(row, col) is not None, col


def test_a_delete_freeze_stores_the_full_progress_row(world):
    _seed_full_campaign(world)
    [before] = world.run(survey_schedule.list_schedules(world.session))
    world.run(survey_schedule.delete_schedule(world.session, _YEAR, actor_user_id=7))
    row = world.s.scalars(select(SurveyCampaign)).one()
    assert (row.sent, row.filled_out, row.confirmed, row.needs_follow_up) == (
        before.recipients,
        before.replied,
        before.confirmed,
        before.non_responders,
    )


# ------------------------------------------ group boxes (Survey tab read) ----


def _group_with(w: _World, name: str, *campaign_ids: int) -> int:
    g = w.run(history.create_group(w.session, name, actor_user_id=7))
    for cid in campaign_ids:
        w.run(history.add_to_group(w.session, g.survey_campaign_group_id, cid, actor_user_id=7))
    return g.survey_campaign_group_id


def test_group_progress_live_rows_equal_the_progress_table(world):
    _seed_full_campaign(world)
    world.schedule(2024)
    world.sent(10, year=2024)
    world.sent(11, year=2024)
    world.replied(10, year=2024, status="confirmed")
    ids = {r.graduation_year: r.survey_campaign_id for r in world.history()}
    _group_with(world, "Both", ids[2023], ids[2024])

    table = {
        i.graduation_year: i
        for i in world.run(survey_schedule.list_schedules(world.session))
    }
    [box] = world.run(history.list_group_progress(world.session))
    assert box.name == "Both"
    assert [r.graduation_year for r in box.rows] == [2024, 2023]  # newest first
    for r in box.rows:
        t = table[r.graduation_year]
        assert r.live is True and r.status == t.status
        for f in _PROGRESS_FIELDS:
            assert getattr(r, f) == getattr(t, f), f
        assert r.no_reply_yet == max(0, t.recipients - t.replied)
    # Totals: each column summed down the group.
    assert box.totals.recipients == sum(t.recipients for t in table.values())
    assert box.totals.replied == sum(t.replied for t in table.values())
    assert box.totals.non_responders == sum(t.non_responders for t in table.values())
    assert box.totals.confirmed == sum(t.confirmed for t in table.values())


def test_group_progress_frozen_rows_read_as_saved_and_old_freezes_are_filled(world):
    _seed_full_campaign(world)
    world.schedule(2024)
    world.sent(10, year=2024)
    ids = {r.graduation_year: r.survey_campaign_id for r in world.history()}
    world.new_cycle()  # 2023 cycle 1 frozen with the full row
    # 2024 frozen the old way (as on prod before this change): three numbers only.
    old = world.s.get(SurveyCampaign, ids[2024])
    old.frozen_at = datetime.datetime(2026, 12, 2, tzinfo=datetime.UTC)
    old.frozen_reason = "deleted"
    old.final_status = "active"
    old.sent, old.filled_out, old.bounced = 9, 3, 0
    world.s.commit()
    _group_with(world, "Mixed", ids[2023], ids[2024])

    world.upkeep()
    [box] = world.run(history.list_group_progress(world.session))
    by_year = {r.graduation_year: r for r in box.rows}
    full, legacy = by_year[2023], by_year[2024]
    assert full.live is False and full.non_responders is not None
    assert full.recipients == 6 and full.confirmed == 1
    # Saved figures win; the missing columns are backfilled as of the freeze.
    assert (legacy.recipients, legacy.replied) == (9, 3)
    assert (legacy.confirmed, legacy.no_reply_yet, legacy.non_responders) == (0, 6, 0)
    assert box.totals.recipients == 15 and box.totals.replied == full.replied + 3
    assert box.totals.confirmed == full.confirmed

    # Frozen means frozen here too.
    world.replied(5, status="applied")
    [box] = world.run(history.list_group_progress(world.session))
    assert {r.graduation_year: r for r in box.rows}[2023].replied == full.replied


def test_group_progress_newest_group_first_and_empty(world):
    assert world.run(history.list_group_progress(world.session)) == []
    _group_with(world, "First")
    _group_with(world, "Second")
    boxes = world.run(history.list_group_progress(world.session))
    assert [b.name for b in boxes] == ["Second", "First"]
    assert boxes[0].rows == [] and boxes[0].totals.recipients == 0
    assert boxes[0].totals.confirmed == 0  # an empty group sums to zero


def test_no_per_person_data_leaves_the_group_progress():
    from app.schemas import survey_campaign as sc

    for model in (sc.SurveyCampaignProgressRow, sc.SurveyCampaignGroupProgress):
        for banned in ("alumni_id", "email", "name_", "alumni", "sent_to", "first_name"):
            assert not any(banned in f for f in model.model_fields), banned


# ------------------------- previous rounds "pushed down" + the backfill ----

_FULL_COLUMNS = (
    "confirmed",
    "no_reply_yet",
    "awaiting_review",
    "applied",
    "rejected",
    "needs_follow_up",
    "median_fill_seconds",
)


def _strip_to_old_freeze(w: _World, campaign: SurveyCampaign) -> None:
    """Make a frozen row look like a prod freeze from before the full row was
    saved: sent / filled_out / bounced only."""
    for col in _FULL_COLUMNS:
        setattr(campaign, col, None)
    w.s.commit()


def _rounds(w: _World):
    return w.run(history.list_round_progress(w.session))


def test_an_old_three_column_freeze_is_filled_with_what_the_table_showed(world, monkeypatch):
    _seed_full_campaign(world)

    async def _medians(_session, cycles=None, as_of=None):
        return {_YEAR: 321.5}

    monkeypatch.setattr(survey_schedule, "_median_fill_times", _medians)
    # What the Progress table showed just before the new cycle started.
    [before] = world.run(survey_schedule.list_schedules(world.session))
    assert before.non_responders >= 1 and before.awaiting_review >= 1

    world.new_cycle()
    row = world.s.scalars(select(SurveyCampaign).where(SurveyCampaign.cycle_seq == 1)).one()
    _strip_to_old_freeze(world, row)
    saved = (row.sent, row.filled_out, row.bounced)

    # Things that happen AFTER the freeze must not leak into the old campaign:
    # a late reply, a reset that would supersede an old reply, and the new
    # cycle's own sends.
    later = datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)
    world.replied(5, status="applied", at=later)
    world.s.execute(
        text(
            "INSERT INTO survey_reset_log (survey_reset_id, alumni_id, reset_seq, reset_at)"
            " VALUES (1, 1, 1, :t)"
        ),
        {"t": later},
    )
    world.s.commit()
    world.sent(7, cycle=2)

    world.upkeep()
    [rnd] = _rounds(world)
    [r] = rnd.rows
    assert r.cycle_seq == 1 and r.live is False
    assert r.recipients == before.recipients and r.replied == before.replied
    assert r.confirmed == before.confirmed
    assert r.awaiting_review == before.awaiting_review
    assert r.applied == before.applied
    assert r.rejected == before.rejected
    assert r.non_responders == before.non_responders
    assert r.no_reply_yet == max(0, before.recipients - before.replied)
    assert r.median_fill_seconds == before.median_fill_seconds == 321.5

    # Stored, and the three saved columns untouched.
    world.s.expire_all()
    row = world.s.get(SurveyCampaign, row.survey_campaign_id)
    assert (row.sent, row.filled_out, row.bounced) == saved
    assert row.needs_follow_up == before.non_responders
    for col in _FULL_COLUMNS:
        assert getattr(row, col) is not None, col

    # At most once: a filled row is never recomputed.
    async def _boom(*_a, **_k):
        raise AssertionError("recomputed a filled row")

    monkeypatch.setattr(survey_schedule, "cycle_progress", _boom)
    world.upkeep()
    [again] = _rounds(world)
    assert again.rows[0].confirmed == before.confirmed


def test_the_backfill_keeps_saved_figures_that_disagree(world):
    _seed_full_campaign(world)
    world.new_cycle()
    row = world.s.scalars(select(SurveyCampaign).where(SurveyCampaign.cycle_seq == 1)).one()
    _strip_to_old_freeze(world, row)
    row.sent, row.filled_out, row.bounced = 99, 50, 3
    world.s.commit()

    world.upkeep()
    [rnd] = _rounds(world)
    [r] = rnd.rows
    assert (r.recipients, r.replied) == (99, 50)  # saved wins
    assert r.no_reply_yet == 49  # consistent with the saved figures
    assert r.confirmed == 1  # the rest recomputed
    world.s.expire_all()
    assert world.s.get(SurveyCampaign, row.survey_campaign_id).bounced == 3


def test_a_failing_backfill_does_not_break_the_daily_job_or_the_read(world, monkeypatch):
    _seed_full_campaign(world)
    world.new_cycle()
    row = world.s.scalars(select(SurveyCampaign).where(SurveyCampaign.cycle_seq == 1)).one()
    _strip_to_old_freeze(world, row)

    async def _boom(*_a, **_k):
        raise RuntimeError("db hiccup")

    monkeypatch.setattr(survey_schedule, "cycle_progress", _boom)
    world.upkeep()  # does not raise
    [rnd] = _rounds(world)
    assert rnd.rows[0].recipients == 6 and rnd.rows[0].confirmed is None


# ------------------------------------------- the GETs are pure reads -------


def _forbid_writes(w: _World) -> list[str]:
    """Record any commit / flush / add / delete the session sees."""
    calls: list[str] = []

    async def _commit():
        calls.append("commit")

    async def _flush():
        calls.append("flush")

    async def _delete(_obj):
        calls.append("delete")

    def _add(_obj):
        calls.append("add")

    w.session.commit = _commit
    w.session.flush = _flush
    w.session.delete = _delete
    w.session.add = _add
    return calls


def test_the_history_read_writes_nothing_and_lists_what_exists(world):
    _seed_campaign(world)  # a schedule with no campaign row yet
    calls = _forbid_writes(world)
    assert world.read_history() == []
    assert calls == []
    assert world.s.scalars(select(SurveyCampaign)).all() == []
    assert not world.s.new and not world.s.dirty


def test_the_daily_job_adds_the_missing_live_row(world):
    _seed_campaign(world)
    assert world.read_history() == []
    world.upkeep()
    [item] = world.read_history()
    assert item.live is True and item.sent == 4
    world.upkeep()  # idempotent
    assert len(world.s.scalars(select(SurveyCampaign)).all()) == 1


def test_a_new_cycle_is_listed_without_waiting_for_the_daily_job(world):
    _seed_campaign(world)
    world.upkeep()
    world.new_cycle()  # the route adds the new cycle's row
    rows = world.read_history()
    assert [(r.cycle_seq, r.live) for r in rows] == [(2, True), (1, False)]


def test_the_progress_reads_write_nothing_and_leave_old_freezes_for_the_job(world):
    _seed_full_campaign(world)
    world.new_cycle()
    row = world.s.scalars(select(SurveyCampaign).where(SurveyCampaign.cycle_seq == 1)).one()
    _strip_to_old_freeze(world, row)
    _group_with(world, "Old", row.survey_campaign_id)
    _group_with(world, "Empty")
    world.s.expire_all()

    calls = _forbid_writes(world)
    [_empty, box] = world.run(history.list_group_progress(world.session))  # newest first
    assert [r.confirmed for r in box.rows] == [None]  # shown as saved
    assert _rounds(world) == []  # its only campaign is grouped
    world.s.execute(SurveyCampaignGroupMember.__table__.delete())
    world.s.commit()
    [rnd] = _rounds(world)
    assert rnd.rows[0].recipients == 6 and rnd.rows[0].confirmed is None
    assert calls == []
    world.s.expire_all()
    assert world.s.get(SurveyCampaign, row.survey_campaign_id).confirmed is None


def test_upkeep_never_raises_and_still_backfills_when_adding_rows_fails(world, monkeypatch):
    _seed_full_campaign(world)
    world.new_cycle()
    row = world.s.scalars(select(SurveyCampaign).where(SurveyCampaign.cycle_seq == 1)).one()
    _strip_to_old_freeze(world, row)

    async def _boom(_session):
        raise RuntimeError("db hiccup")

    monkeypatch.setattr(history, "ensure_live_rows", _boom)
    world.upkeep()  # does not raise
    world.s.expire_all()
    assert world.s.get(SurveyCampaign, row.survey_campaign_id).confirmed is not None


def test_upkeep_never_raises_without_a_database():
    asyncio.run(history.run_upkeep(None))


def test_rounds_group_by_end_day_newest_first_with_totals(world):
    assert _rounds(world) == []  # nothing ended yet: no box at all
    _seed_full_campaign(world)
    world.schedule(2024)
    world.sent(10, year=2024)
    world.sent(11, year=2024)
    world.replied(10, year=2024, status="confirmed")
    world.schedule(2025)
    world.sent(20, year=2025)
    assert _rounds(world) == []  # live campaigns are not rounds

    world.new_cycle(year=2023)
    world.new_cycle(year=2024)
    world.new_cycle(year=2025)
    # Pretend 2025's earlier campaign ended on an earlier day.
    old = world.s.scalars(select(SurveyCampaign).where(SurveyCampaign.graduation_year == 2025)
                          .where(SurveyCampaign.frozen_at.is_not(None))).one()
    old.end_date = datetime.date(2026, 6, 1)
    world.s.commit()

    rounds = _rounds(world)
    assert [r.ended_on for r in rounds][1] == datetime.date(2026, 6, 1)
    newest, oldest = rounds
    assert newest.ended_on > oldest.ended_on
    assert [r.graduation_year for r in newest.rows] == [2024, 2023]
    assert [r.graduation_year for r in oldest.rows] == [2025]
    assert newest.totals.recipients == 6 + 2
    assert newest.totals.replied == sum(r.replied for r in newest.rows)
    assert newest.totals.confirmed == sum(r.confirmed for r in newest.rows)
    assert newest.totals.non_responders == sum(r.non_responders for r in newest.rows)


def test_a_grouped_campaign_leaves_the_rounds_and_shows_only_in_its_group(world):
    # Jake, 2026-12-02: the same campaigns showed in "Previous campaign" AND in
    # his "Fall 2026" group. Grouped ones show only in the group box.
    _seed_full_campaign(world)
    world.schedule(2024)
    world.sent(10, year=2024)
    world.new_cycle(year=2023)
    world.new_cycle(year=2024)
    [rnd] = _rounds(world)
    assert sorted(r.graduation_year for r in rnd.rows) == [2023, 2024]

    frozen23 = world.s.scalars(
        select(SurveyCampaign).where(
            SurveyCampaign.graduation_year == 2023, SurveyCampaign.frozen_at.is_not(None)
        )
    ).one()
    g = world.run(history.create_group(world.session, "Fall 2026", actor_user_id=None))
    world.run(
        history.add_to_group(
            world.session, g.survey_campaign_group_id, frozen23.survey_campaign_id,
            actor_user_id=None,
        )
    )
    [rnd] = _rounds(world)
    assert [r.graduation_year for r in rnd.rows] == [2024]
    assert rnd.totals.recipients == rnd.rows[0].recipients  # totals follow the rows

    frozen24 = world.s.scalars(
        select(SurveyCampaign).where(
            SurveyCampaign.graduation_year == 2024, SurveyCampaign.frozen_at.is_not(None)
        )
    ).one()
    world.run(
        history.add_to_group(
            world.session, g.survey_campaign_group_id, frozen24.survey_campaign_id,
            actor_user_id=None,
        )
    )
    assert _rounds(world) == []  # every campaign grouped: no automatic box
    [grp] = world.run(history.list_group_progress(world.session))
    assert sorted(r.graduation_year for r in grp.rows) == [2023, 2024]


def test_no_per_person_data_leaves_the_rounds():
    from app.schemas import survey_campaign as sc

    for banned in ("alumni_id", "email", "name", "alumni", "sent_to", "first_name"):
        assert not any(banned in f for f in sc.SurveyCampaignRoundProgress.model_fields), banned


# ------------------------------------------------------------- authz --------

_ENGINEER_ROUTES = [
    ("get", "/survey/campaign-groups", {}),
    ("post", "/survey/campaign-groups", {"json": {"name": "x"}}),
    ("patch", "/survey/campaign-groups/1", {"json": {"name": "x"}}),
    ("delete", "/survey/campaign-groups/1", {}),
    ("post", "/survey/campaign-groups/1/campaigns", {"json": {"survey_campaign_id": 1}}),
    ("delete", "/survey/campaign-groups/1/campaigns/1", {}),
    ("patch", "/survey/campaign-history/1", {"json": {"label": "x"}}),
]
_ENGINEER_IDS = [f"{m}:{p}" for m, p, _ in _ENGINEER_ROUTES]


def _ctx(role: str) -> UserContext:
    return UserContext(
        user_id=1,
        auth_user_id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        roles=[role],
    )


async def _no_db_session():
    yield None


@pytest.fixture
def client():
    app.dependency_overrides[get_session] = _no_db_session
    rate_limit.reset()
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c
    app.dependency_overrides.clear()
    rate_limit.reset()


@pytest.mark.parametrize("role", ["super_admin", "full_access", "student", "view_only"])
@pytest.mark.parametrize(("method", "path", "kw"), _ENGINEER_ROUTES, ids=_ENGINEER_IDS)
def test_grouping_and_renaming_are_engineer_only(client, role, method, path, kw):
    app.dependency_overrides[get_current_db_user] = lambda: _ctx(role)
    assert getattr(client, method)(path, **kw).status_code == 403


@pytest.mark.parametrize(("method", "path", "kw"), _ENGINEER_ROUTES, ids=_ENGINEER_IDS)
def test_the_engineer_gets_past_the_guard(client, method, path, kw):
    app.dependency_overrides[get_current_db_user] = lambda: _ctx("engineer")
    # No database behind it, so the handler fails — anything but 401/403 proves
    # the guard admitted the engineer.
    assert getattr(client, method)(path, **kw).status_code not in (401, 403)


def test_grouping_needs_a_login(client):
    assert client.get("/survey/campaign-groups").status_code in (401, 403)


@pytest.mark.parametrize("role", ["student", "full_access", "super_admin", "engineer"])
def test_history_read_is_open_to_progress_viewers(client, role):
    app.dependency_overrides[get_current_db_user] = lambda: _ctx(role)
    assert client.get("/survey/campaign-history").status_code not in (401, 403)


@pytest.mark.parametrize("role", ["student", "full_access", "super_admin", "engineer"])
def test_group_progress_read_is_open_to_progress_viewers(client, role):
    app.dependency_overrides[get_current_db_user] = lambda: _ctx(role)
    assert client.get("/survey/campaign-groups/progress").status_code not in (401, 403)


@pytest.mark.parametrize("role", ["student", "full_access", "super_admin", "engineer"])
def test_round_progress_read_is_open_to_progress_viewers(client, role):
    app.dependency_overrides[get_current_db_user] = lambda: _ctx(role)
    assert client.get("/survey/campaign-rounds/progress").status_code not in (401, 403)


def test_round_progress_read_is_closed_to_view_only_and_needs_a_login(client):
    assert client.get("/survey/campaign-rounds/progress").status_code in (401, 403)
    app.dependency_overrides[get_current_db_user] = lambda: _ctx("view_only")
    assert client.get("/survey/campaign-rounds/progress").status_code == 403


def test_group_progress_read_is_closed_to_view_only(client):
    app.dependency_overrides[get_current_db_user] = lambda: _ctx("view_only")
    assert client.get("/survey/campaign-groups/progress").status_code == 403


def test_group_progress_read_needs_a_login(client):
    assert client.get("/survey/campaign-groups/progress").status_code in (401, 403)


def test_the_group_list_and_every_group_write_stay_engineer_only_for_students(client):
    # The new read must not have widened anything else: a student still gets
    # 403 from the engineer's own list and from every write.
    app.dependency_overrides[get_current_db_user] = lambda: _ctx("student")
    for method, path, kw in _ENGINEER_ROUTES:
        assert getattr(client, method)(path, **kw).status_code == 403, (method, path)


def test_history_read_is_closed_to_view_only(client):
    app.dependency_overrides[get_current_db_user] = lambda: _ctx("view_only")
    assert client.get("/survey/campaign-history").status_code == 403


def test_the_new_tables_are_in_the_rls_lockdown_sweep():
    from pathlib import Path

    repo = Path(__file__).resolve().parents[1]
    rls = (repo / "database" / "rls_lockdown.sql").read_text(encoding="utf-8")
    mig = (repo / "database" / "migrations" / "2026-12-02_survey_campaign_history.sql").read_text(
        encoding="utf-8"
    )
    for t in ("survey_campaigns", "survey_campaign_groups", "survey_campaign_group_members"):
        assert f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY;" in rls
        assert f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY;" in mig
