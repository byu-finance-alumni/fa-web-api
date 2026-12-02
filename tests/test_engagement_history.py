"""Profile "Engagement history" row (api#715).

A chip row under Tags, DERIVED at read time from the alum's interactions and
event attendance -- nothing is stored. These tests lock the four things the
issue asks for:

  1. a repeated interaction type collapses to ONE chip (its dates on hover);
  2. an attended event reads "<event name> <year>";
  3. deleting the interaction / attendance removes the chip (real rows, via
     in-memory SQLite, so it is the writes that are exercised, not a fake);
  4. it reaches exactly the roles that already see interactions + events.
"""

import asyncio
import datetime
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import BigInteger, create_engine, select
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  (register every mapper before create_all)
from app.api.dependencies.auth import get_current_db_user
from app.core.database import Base, get_session
from app.main import app
from app.models.alumni import Alumni
from app.models.event import Event, EventAttendance
from app.schemas.auth import UserContext
from app.schemas.profile import InteractionCreate
from app.services import profile as service
from app.services.profile import build_engagement_history

UTC = datetime.UTC


def _dt(y, m, d, h=18):
    return datetime.datetime(y, m, d, h, tzinfo=UTC)


# --- 1. repeated type collapses ---------------------------------------------


def test_repeated_interaction_type_is_one_chip_with_every_date():
    items = build_engagement_history(
        [
            ("Coffee chat", _dt(2026, 3, 1)),
            ("Phone call", _dt(2026, 4, 2)),
            ("Coffee chat", _dt(2026, 5, 3)),
            ("Coffee chat", _dt(2026, 5, 3)),  # same day twice -> one date
        ],
        [],
    )
    labels = [(i.kind, i.label) for i in items]
    assert labels == [("interaction", "Coffee chat"), ("interaction", "Phone call")]
    coffee = items[0]
    assert coffee.dates == [datetime.date(2026, 5, 3), datetime.date(2026, 3, 1)]


def test_type_matching_ignores_case_and_spacing_newest_spelling_wins():
    items = build_engagement_history(
        [
            ("coffee chat", _dt(2025, 1, 1)),
            ("  Coffee Chat ", _dt(2026, 1, 1)),
        ],
        [],
    )
    assert len(items) == 1
    assert items[0].label == "Coffee Chat"
    assert len(items[0].dates) == 2


def test_undated_interaction_still_gets_a_chip_and_blank_type_none():
    items = build_engagement_history(
        [("Email", None), (None, _dt(2026, 1, 1)), ("   ", _dt(2026, 1, 1))], []
    )
    assert [(i.label, i.dates) for i in items] == [("Email", [])]


def test_interaction_date_is_the_mountain_time_day():
    # 02:00 UTC on Mar 2 is still the evening of Mar 1 in Provo.
    items = build_engagement_history(
        [("Coffee chat", datetime.datetime(2026, 3, 2, 2, tzinfo=UTC))], []
    )
    assert items[0].dates == [datetime.date(2026, 3, 1)]


def test_no_sources_means_no_chips():
    assert build_engagement_history([], []) == []


# --- 2. event chip text -------------------------------------------------------


def test_event_chip_is_name_plus_year():
    items = build_engagement_history(
        [], [("NetTrek NYC", datetime.date(2026, 3, 12))]
    )
    assert [(i.kind, i.label) for i in items] == [("event", "NetTrek NYC 2026")]
    assert items[0].dates == [datetime.date(2026, 3, 12)]


def test_event_year_not_doubled_and_undated_event_is_just_the_name():
    items = build_engagement_history(
        [],
        [
            ("Finance Conference 2025", datetime.date(2025, 10, 1)),
            ("Alumni Mixer", None),
        ],
    )
    assert [i.label for i in items] == ["Finance Conference 2025", "Alumni Mixer"]


def test_interactions_come_before_events():
    items = build_engagement_history(
        [("Coffee chat", _dt(2020, 1, 1))],
        [("NetTrek NYC", datetime.date(2026, 3, 12))],
    )
    assert [i.kind for i in items] == ["interaction", "event"]


# --- 3. deleting the source removes the chip (real rows) ----------------------

_TABLES = ("alumni", "interactions", "events", "event_attendance", "audit_logs")


@compiles(BigInteger, "sqlite")
def _bigint_is_integer_on_sqlite(type_, compiler, **kw) -> str:
    """SQLite only autoincrements ``INTEGER PRIMARY KEY``; see
    test_involvement_tags for the same shim."""
    return "INTEGER"


class _Session:
    """The async-session surface the profile service uses, over a sync one."""

    def __init__(self, session: Session) -> None:
        self._session = session

    async def execute(self, stmt):
        return self._session.execute(stmt)

    async def scalar(self, stmt):
        return self._session.scalar(stmt)

    async def scalars(self, stmt):
        return self._session.scalars(stmt)

    async def get(self, entity, ident):
        return self._session.get(entity, ident)

    def add(self, obj):
        self._session.add(obj)

    async def delete(self, obj):
        self._session.delete(obj)

    async def flush(self):
        self._session.flush()

    async def commit(self):
        self._session.commit()

    async def refresh(self, obj):
        self._session.refresh(obj)


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(
        engine, tables=[Base.metadata.tables[name] for name in _TABLES]
    )
    with Session(engine) as raw:
        raw.add(Alumni(alumni_id=1, first_name="Jane", last_name="Doe"))
        raw.add(Event(event_id=10, event_name="NetTrek NYC", event_date=datetime.date(2026, 3, 12)))
        raw.add(EventAttendance(alumni_id=1, event_id=10))
        raw.commit()
        yield raw


def _history(raw):
    return asyncio.run(service.engagement_history(_Session(raw), 1))


def _log(raw, kind, when):
    return asyncio.run(
        service.add_interaction(
            _Session(raw),
            1,
            InteractionCreate(interaction_type=kind, interaction_date_time=when),
            None,
        )
    )


def test_chip_goes_away_when_its_interactions_and_attendance_are_deleted(db):
    first = _log(db, "Coffee chat", _dt(2026, 1, 5))
    second = _log(db, "Coffee chat", _dt(2026, 2, 6))
    labels = [i.label for i in _history(db)]
    assert labels == ["Coffee chat", "NetTrek NYC 2026"]

    # One of two coffee chats gone -> chip stays, with one date fewer.
    asyncio.run(
        service.delete_interaction(_Session(db), 1, first.interaction_id, None)
    )
    coffee = _history(db)[0]
    assert (coffee.label, coffee.dates) == ("Coffee chat", [datetime.date(2026, 2, 6)])

    # Last one gone -> chip gone.
    asyncio.run(
        service.delete_interaction(_Session(db), 1, second.interaction_id, None)
    )
    assert [i.label for i in _history(db)] == ["NetTrek NYC 2026"]

    # Attendance removed (what DELETE /events/{id}/attendees/{alumni} does).
    db.delete(db.scalar(select(EventAttendance)))
    db.commit()
    assert _history(db) == []


# --- 4. role visibility ---------------------------------------------------------


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return list(self._rows)

    def scalars(self):
        return self


class _FakeProfileSession:
    """Empty aggregate except the two Engagement history inputs: the uncapped
    interaction type/date query and the event-attendance query."""

    def __init__(self):
        self.alumnus = Alumni(
            alumni_id=1,
            first_name="Jane",
            last_name="Doe",
            archived=False,
            deceased=False,
            is_alumni=True,
            created_at=_dt(2026, 1, 1),
            updated_at=_dt(2026, 1, 1),
        )
        self.event = Event(
            event_id=10, event_name="NetTrek NYC", event_date=datetime.date(2026, 3, 12)
        )

    async def get(self, model, pk):
        return self.alumnus if model is Alumni and pk == 1 else None

    async def scalar(self, stmt):
        return 0

    async def scalars(self, stmt):
        return _Rows([])

    async def execute(self, stmt):
        cols = stmt.column_descriptions
        if [c["name"] for c in cols] == ["interaction_type", "interaction_date_time"]:
            return _Rows(
                [("Coffee chat", _dt(2026, 1, 5)), ("Coffee chat", _dt(2026, 2, 6))]
            )
        if cols[0]["entity"] is Event and cols[0]["name"] == "Event":
            return _Rows([(self.event, "Attended")])
        return _Rows([])

    def add(self, obj):
        pass

    async def commit(self):
        pass

    async def rollback(self):
        pass


def _profile_as(role):
    session = _FakeProfileSession()

    async def _override():
        yield session

    app.dependency_overrides[get_session] = _override
    app.dependency_overrides[get_current_db_user] = lambda: UserContext(
        user_id=7,
        auth_user_id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        roles=[role],
    )
    try:
        with TestClient(app) as c:
            resp = c.get("/alumni/1/profile")
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.parametrize(
    "role", ["engineer", "super_admin", "full_access", "student", "view_only"]
)
def test_every_role_that_sees_events_sees_the_engagement_history(role):
    body = _profile_as(role)
    # The sources are on the same payload for this role...
    assert [e["event_name"] for e in body["events"]] == ["NetTrek NYC"]
    # ...and so is the derived row, identically for every role.
    assert body["engagement_history"] == [
        {
            "kind": "interaction",
            "label": "Coffee chat",
            "dates": ["2026-02-06", "2026-01-05"],
        },
        {"kind": "event", "label": "NetTrek NYC 2026", "dates": ["2026-03-12"]},
    ]


def test_engagement_history_requires_login():
    with TestClient(app) as c:
        resp = c.get("/alumni/1/profile")
    assert resp.status_code in (401, 403)
