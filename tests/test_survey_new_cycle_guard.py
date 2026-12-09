"""Double-start guard on "Start new survey cycle" (api#736).

"Start new cycle for all years" loops one ``new-cycle`` call per year, so a
second press restarted every year again: the in-flight +7 / +14 reminders were
abandoned and the whole cohort got the FIRST survey a second time. A year whose
current cycle was started less than 14 days ago is now refused with a 409 unless
the request sets ``force``; the preview reports it so the bulk plan can skip it.

Runs the real service against the in-memory SQLite world from
``test_survey_campaign_history``.
"""

from __future__ import annotations

import datetime

import pytest
from sqlalchemy import select

from app.api.dependencies.auth import get_current_db_user
from app.core.errors import ConflictError
from app.main import app
from app.models.survey_campaign import SurveyCampaign
from app.models.survey_schedule import SurveySchedule
from app.services import survey_email, survey_schedule
from tests import test_survey_campaign_history as _h
from tests.test_survey_campaign_history import _YEAR, _ctx, _seed_campaign

# Reuse that file's in-memory SQLite world and no-DB TestClient fixtures.
world = _h.world
client = _h.client


def _cycle(w) -> int:
    return w.s.scalars(
        select(SurveySchedule.cycle_seq).where(SurveySchedule.graduation_year == _YEAR)
    ).one()


def _age_last_restart(w, days: int) -> None:
    """Pretend the last new-cycle press happened ``days`` ago."""
    row = w.s.scalars(
        select(SurveyCampaign)
        .where(SurveyCampaign.frozen_at.is_not(None))
        .order_by(SurveyCampaign.cycle_seq.desc())
    ).first()
    row.frozen_at = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=days)
    w.s.commit()


@pytest.fixture
def no_recipients(monkeypatch):
    # The preview's eligibility read needs the alumni tables; the guard does not.
    async def _none(session, graduation_year):
        return []

    monkeypatch.setattr(survey_email, "_load_recipients", _none)


def _preview(w):
    return w.run(survey_schedule.preview_new_cycle(w.session, _YEAR))


def test_the_cooldown_is_fourteen_days():
    assert survey_schedule.NEW_CYCLE_COOLDOWN_DAYS == 14


def test_a_second_start_within_14_days_is_refused(world):
    _seed_campaign(world)
    world.new_cycle()
    assert _cycle(world) == 2

    with pytest.raises(ConflictError) as exc:
        world.new_cycle()
    assert str(exc.value).startswith(f"Class of {_YEAR} already started a new cycle on ")
    # Nothing moved: same cycle, and the cycle-1 snapshot is still the only one.
    assert _cycle(world) == 2
    frozen = world.s.scalars(
        select(SurveyCampaign).where(SurveyCampaign.frozen_at.is_not(None))
    ).all()
    assert [r.cycle_seq for r in frozen] == [1]


def test_a_refused_start_is_refused_again_even_after_an_empty_forced_cycle(world):
    # A forced restart whose cycle emailed nobody freezes nothing; the guard
    # still finds the earlier press.
    _seed_campaign(world)
    world.new_cycle()
    world.new_cycle(force=True)
    assert _cycle(world) == 3
    with pytest.raises(ConflictError):
        world.new_cycle()


def test_force_starts_it_anyway_and_is_audited(world):
    _seed_campaign(world)
    world.new_cycle()
    item = world.new_cycle(force=True)
    assert item.cycle_seq == 3
    assert world.session.audit[-1].new_value.endswith(" forced=true")
    # An unforced start writes no marker.
    assert "forced" not in world.session.audit[0].new_value


def test_after_14_days_it_starts_without_force(world):
    _seed_campaign(world)
    world.new_cycle()
    _age_last_restart(world, 15)
    item = world.new_cycle()
    assert item.cycle_seq == 3


def test_a_year_never_recycled_starts_without_force(world):
    _seed_campaign(world)
    assert world.new_cycle().cycle_seq == 2


def test_the_start_locks_the_schedule_row(world, monkeypatch):
    seen = []
    real = world.session.execute

    async def spy(stmt):
        seen.append(stmt)
        return await real(stmt)

    monkeypatch.setattr(world.session, "execute", spy)
    _seed_campaign(world)
    world.new_cycle()
    locked = [
        s for s in seen
        if getattr(s, "_for_update_arg", None) is not None
        and SurveySchedule.__table__ in s.get_final_froms()
    ]
    assert locked, "start_new_cycle must SELECT the schedule FOR UPDATE"


def test_preview_reports_already_restarted(world, no_recipients):
    _seed_campaign(world)
    before = _preview(world)
    assert before.already_restarted is False and before.restarted_on is None

    world.new_cycle()
    after = _preview(world)
    assert after.already_restarted is True
    # Today in Provo (the press just happened).
    today = datetime.datetime.now(survey_schedule._RESTART_TZ).date()
    assert after.restarted_on == today

    _age_last_restart(world, 15)
    later = _preview(world)
    assert later.already_restarted is False and later.restarted_on is None


def test_a_deleted_and_recreated_year_is_not_already_restarted(world, no_recipients):
    _seed_campaign(world)
    world.new_cycle()
    world.sent(9, cycle=2)
    world.run(survey_schedule.delete_schedule(world.session, _YEAR, actor_user_id=7))
    world.run(
        survey_schedule.create_schedule(
            world.session,
            graduation_year=_YEAR,
            start_date=datetime.date(2026, 12, 20),
            actor_user_id=7,
        )
    )
    assert _preview(world).already_restarted is False
    world.new_cycle()  # no 409


# ------------------------------------------------------------- the route ----


def test_the_route_passes_force_through(client, monkeypatch):
    got = {}

    async def fake(session, **kw):
        got.update(kw)
        return None  # -> 404, fine: we only check what was passed

    monkeypatch.setattr(survey_schedule, "start_new_cycle", fake)
    app.dependency_overrides[get_current_db_user] = lambda: _ctx("engineer")
    client.post(
        f"/survey/schedules/{_YEAR}/new-cycle",
        json={"start_date": "2026-12-10", "force": True},
    )
    assert got["force"] is True
    client.post(f"/survey/schedules/{_YEAR}/new-cycle", json={"start_date": "2026-12-10"})
    assert got["force"] is False


def test_the_route_turns_the_refusal_into_a_409(client, monkeypatch):
    async def refuse(session, **kw):
        raise ConflictError("Class of 2023 already started a new cycle on Dec 2, 2026.")

    monkeypatch.setattr(survey_schedule, "start_new_cycle", refuse)
    app.dependency_overrides[get_current_db_user] = lambda: _ctx("engineer")
    r = client.post(f"/survey/schedules/{_YEAR}/new-cycle", json={"start_date": "2026-12-10"})
    assert r.status_code == 409
    assert "already started a new cycle on Dec 2, 2026" in r.text
