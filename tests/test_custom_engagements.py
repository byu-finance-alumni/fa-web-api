"""Custom engagements on the alum profile (api#744).

"Add engagement" lets staff record an engagement in their own words with a
month and year. These tests lock:

  1. create / list / delete through the real routes over real rows
     (in-memory SQLite), each write audited;
  2. the permission rule is the interaction rule: ``interactions.create`` to
     add (every role by default, professors included), and deleting somebody
     else's row also needs ``alumni.edit``;
  3. validation of label / month / year;
  4. the profile payload carries them, with ``can_delete`` resolved per caller;
  5. the migration is idempotent, transactional, and the table is locked down.
"""

import datetime
import re
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import BigInteger, create_engine, select
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  (register every mapper before create_all)
from app.api.dependencies.auth import get_current_db_user, get_permission_config
from app.core.capabilities import DEFAULT_GRANTS, Capability
from app.core.database import Base, get_session
from app.main import app
from app.models.alumni import Alumni
from app.models.audit import AuditLog
from app.models.custom_engagement import CustomEngagement
from app.schemas.auth import UserContext

REPO = Path(__file__).resolve().parents[1]
_TABLES = ("alumni", "custom_engagements", "audit_logs")


@compiles(BigInteger, "sqlite")
def _bigint_is_integer_on_sqlite(type_, compiler, **kw) -> str:
    """SQLite only autoincrements ``INTEGER PRIMARY KEY``."""
    return "INTEGER"


class _AsyncSession:
    """The async-session surface the routes use, over a sync SQLite one."""

    def __init__(self, session: Session) -> None:
        self._s = session

    async def execute(self, stmt, *a, **kw):
        return self._s.execute(stmt, *a, **kw)

    async def scalar(self, stmt, *a, **kw):
        return self._s.scalar(stmt, *a, **kw)

    async def scalars(self, stmt, *a, **kw):
        return self._s.scalars(stmt, *a, **kw)

    async def get(self, entity, ident):
        return self._s.get(entity, ident)

    def add(self, obj):
        self._s.add(obj)

    async def delete(self, obj):
        self._s.delete(obj)

    async def flush(self):
        self._s.flush()

    async def commit(self):
        self._s.commit()

    async def rollback(self):
        self._s.rollback()

    async def refresh(self, obj):
        self._s.refresh(obj)


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(
        engine, tables=[Base.metadata.tables[name] for name in _TABLES]
    )
    with Session(engine) as raw:
        raw.add(Alumni(alumni_id=1, first_name="Test", last_name="Person"))
        raw.add(Alumni(alumni_id=2, first_name="Other", last_name="Person"))
        raw.add(Alumni(alumni_id=3, first_name="Gone", last_name="Person", archived=True))
        raw.commit()
        yield raw


@pytest.fixture
def as_user(db):
    """Return a TestClient acting as ``(role, user_id)``; optional config."""
    clients = []

    def _make(role: str, user_id: int = 7, config=None):
        session = _AsyncSession(db)

        async def _override():
            yield session

        app.dependency_overrides[get_session] = _override
        app.dependency_overrides[get_current_db_user] = lambda: UserContext(
            user_id=user_id,
            auth_user_id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
            roles=[role],
        )
        if config is not None:
            app.dependency_overrides[get_permission_config] = lambda: config
        client = TestClient(app)
        clients.append(client)
        return client

    yield _make
    app.dependency_overrides.pop(get_session, None)
    app.dependency_overrides.pop(get_current_db_user, None)


def _add(client, alumni_id=1, **body):
    payload = {"label": "Case competition host", "month": 3, "year": 2026}
    payload.update(body)
    return client.post(f"/alumni/{alumni_id}/custom-engagements", json=payload)


# --- 1. create / list / delete --------------------------------------------------


def test_create_list_delete_round_trip_and_every_write_is_audited(db, as_user):
    c = as_user("full_access")
    r = _add(c, label="  Case   competition host ", month=3, year=2026)
    assert r.status_code == 201, r.text
    created = r.json()
    assert set(created) == {
        "custom_engagement_id",
        "label",
        "month",
        "year",
        "created_at",
        "can_delete",
    }
    assert created["label"] == "Case competition host"  # whitespace collapsed
    assert (created["month"], created["year"], created["can_delete"]) == (3, 2026, True)

    _add(c, label="Panel judge", month=11, year=2025)
    _add(c, label="Case competition host", month=1, year=2027)

    listed = c.get("/alumni/1/custom-engagements")
    assert listed.status_code == 200
    # Newest first.
    assert [(e["label"], e["year"], e["month"]) for e in listed.json()] == [
        ("Case competition host", 2027, 1),
        ("Case competition host", 2026, 3),
        ("Panel judge", 2025, 11),
    ]
    # Nothing leaks onto a different alum.
    assert c.get("/alumni/2/custom-engagements").json() == []

    gone = c.delete(f"/alumni/1/custom-engagements/{created['custom_engagement_id']}")
    assert gone.status_code == 204
    assert len(c.get("/alumni/1/custom-engagements").json()) == 2

    audit = db.scalars(select(AuditLog).order_by(AuditLog.audit_log_id)).all()
    adds = [a for a in audit if a.action_type == "add_custom_engagement"]
    dels = [a for a in audit if a.action_type == "delete_custom_engagement"]
    assert len(adds) == 3 and len(dels) == 1
    assert all(a.entity_type == "alumni" and a.entity_id == 1 for a in adds + dels)
    assert all(a.user_id == 7 for a in adds + dels)
    assert dels[0].field_name == f"custom_engagement[{created['custom_engagement_id']}]"
    assert dels[0].old_value == "label='Case competition host'; month=3; year=2026"


def test_delete_on_the_wrong_alum_or_missing_row_is_404(db, as_user):
    c = as_user("full_access")
    eid = _add(c).json()["custom_engagement_id"]
    assert c.delete(f"/alumni/2/custom-engagements/{eid}").status_code == 404
    assert c.delete("/alumni/1/custom-engagements/99999").status_code == 404
    assert db.get(CustomEngagement, eid) is not None


def test_unknown_or_archived_alum_is_404(as_user):
    c = as_user("full_access")
    assert _add(c, alumni_id=999).status_code == 404
    assert _add(c, alumni_id=3).status_code == 404
    assert c.get("/alumni/3/custom-engagements").status_code == 404


# --- 2. permissions ----------------------------------------------------------


@pytest.mark.parametrize(
    "role", ["engineer", "super_admin", "full_access", "student", "view_only"]
)
def test_every_role_holding_interactions_create_can_add(as_user, role):
    # Student and view_only ("Professor") both hold `interactions.create` by
    # default, exactly as they may log an interaction.
    assert Capability.INTERACTIONS_CREATE in DEFAULT_GRANTS[role] or role == "engineer"
    assert _add(as_user(role)).status_code == 201


def test_a_role_without_interactions_create_cannot_add_or_delete(db, as_user):
    owner = as_user("full_access", user_id=7)
    eid = _add(owner).json()["custom_engagement_id"]

    revoked = dict(DEFAULT_GRANTS)
    revoked["student"] = DEFAULT_GRANTS["student"] - {Capability.INTERACTIONS_CREATE}
    c = as_user("student", user_id=7, config=revoked)
    assert _add(c).status_code == 403
    # Not even their own row once the capability is gone.
    assert c.delete(f"/alumni/1/custom-engagements/{eid}").status_code == 403
    assert db.get(CustomEngagement, eid) is not None


def test_unauthenticated_is_rejected():
    with TestClient(app) as c:
        assert _add(c).status_code in (401, 403)
        assert c.get("/alumni/1/custom-engagements").status_code in (401, 403)


def test_professor_deletes_only_their_own(db, as_user):
    staff = as_user("full_access", user_id=7)
    theirs = _add(staff, label="Panel judge").json()["custom_engagement_id"]

    prof = as_user("view_only", user_id=8)
    mine = _add(prof, label="Guest lecture").json()["custom_engagement_id"]

    listed = {e["custom_engagement_id"]: e["can_delete"] for e in prof.get(
        "/alumni/1/custom-engagements"
    ).json()}
    assert listed == {theirs: False, mine: True}

    assert prof.delete(f"/alumni/1/custom-engagements/{theirs}").status_code == 403
    assert db.get(CustomEngagement, theirs) is not None
    assert prof.delete(f"/alumni/1/custom-engagements/{mine}").status_code == 204


def test_an_editor_may_delete_anyones(db, as_user):
    prof = as_user("view_only", user_id=8)
    eid = _add(prof).json()["custom_engagement_id"]
    editor = as_user("student", user_id=9)
    assert editor.get("/alumni/1/custom-engagements").json()[0]["can_delete"] is True
    assert editor.delete(f"/alumni/1/custom-engagements/{eid}").status_code == 204


# --- 3. validation -------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"label": ""},
        {"label": "    "},
        {"label": "x" * 101},
        {"label": "Host‮"},  # bidi override
        {"label": "Host\x00"},
        {"month": 0},
        {"month": 13},
        {"month": "March"},
        {"year": 1899},
        {"year": datetime.date.today().year + 2},
        {"label": None},
        {"extra": "field"},
    ],
)
def test_invalid_bodies_are_422(as_user, body):
    assert _add(as_user("full_access"), **body).status_code == 422


@pytest.mark.parametrize("field", ["label", "month", "year"])
def test_every_field_is_required(as_user, field):
    payload = {"label": "Panel judge", "month": 3, "year": 2026}
    del payload[field]
    r = as_user("full_access").post("/alumni/1/custom-engagements", json=payload)
    assert r.status_code == 422


def test_boundaries_are_accepted(as_user):
    c = as_user("full_access")
    assert _add(c, label="x" * 100, month=1, year=1900).status_code == 201
    assert _add(c, month=12, year=datetime.date.today().year + 1).status_code == 201


# --- 4. on the profile -----------------------------------------------------------


def test_profile_service_carries_them_with_can_delete_per_caller(db):
    import asyncio

    from app.services import profile as service

    for label, month, year, author in (
        ("Panel judge", 2, 2025, 7),
        ("Guest lecture", 9, 2026, 8),
    ):
        db.add(
            CustomEngagement(
                alumni_id=1, label=label, month=month, year=year, created_by_user_id=author
            )
        )
    db.commit()

    rows = asyncio.run(service._custom_engagement_rows(_AsyncSession(db), 1))
    reads = [
        service._custom_engagement_read(r, actor_user_id=8, can_delete_others=False)
        for r in rows
    ]
    assert [(r.label, r.can_delete) for r in reads] == [
        ("Guest lecture", True),
        ("Panel judge", False),
    ]
    reads = [
        service._custom_engagement_read(r, actor_user_id=8, can_delete_others=True)
        for r in rows
    ]
    assert all(r.can_delete for r in reads)


def test_profile_schema_keeps_them_out_of_engagement_history():
    from app.schemas.profile import EngagementHistoryItem, ProfileRead

    # Additive: the existing chip list is untouched (an older frontend never
    # sees an unfamiliar `kind`), and the new list defaults to empty.
    assert "custom_engagements" in ProfileRead.model_fields
    kinds = EngagementHistoryItem.model_fields["kind"].annotation.__args__
    assert set(kinds) == {"interaction", "event"}


# --- 5. migration / schema -------------------------------------------------------


def test_migration_is_transactional_idempotent_and_locked_down():
    sql = (REPO / "database" / "migrations" / "2026-12-10_custom_engagements.sql").read_text()
    body = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
    assert re.search(r"^BEGIN;", body, re.M) and re.search(r"^COMMIT;", body, re.M)
    assert "CREATE TABLE IF NOT EXISTS custom_engagements" in body
    assert "CREATE INDEX IF NOT EXISTS" in body
    assert "ALTER TABLE custom_engagements ENABLE ROW LEVEL SECURITY;" in body
    for check in ("month BETWEEN 1 AND 12", "year BETWEEN 1900 AND 2100", "btrim(label)"):
        assert check in body
    assert "REFERENCES alumni (alumni_id) ON DELETE CASCADE" in body


def test_table_is_in_schema_and_the_rls_lockdown_list():
    schema = (REPO / "database" / "schema.sql").read_text()
    rls = (REPO / "database" / "rls_lockdown.sql").read_text()
    assert "CREATE TABLE custom_engagements (" in schema
    assert "ALTER TABLE custom_engagements ENABLE ROW LEVEL SECURITY;" in rls
