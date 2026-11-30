"""Approve refuses a submission that changed after the reviewer loaded it (#657).

A repeat submission merges into the pending row and moves its ``submitted_at``
(#655). The review queue sends back the ``submitted_at`` it showed; a mismatch
is a 409 with nothing applied. Omitting it still applies, for one release, so
the old frontend keeps working while the backend deploys first.

No DB and no network.
"""

import asyncio
import datetime
import types
import uuid

import pytest

from app.core.errors import ConflictError
from app.services import supabase_storage
from app.services import survey_responses as sr

UTC = datetime.UTC
LOADED = datetime.datetime(2026, 11, 20, 15, 4, 5, 123456, tzinfo=UTC)
LINKEDIN = "https://www.linkedin.com/in/jdoe"


class _Scalar:
    def __init__(self, obj):
        self._obj = obj

    def scalar_one_or_none(self):
        return self._obj


class _Session:
    def __init__(self, alum):
        self.alum = alum
        self.added = []
        self.committed = 0

    async def execute(self, _stmt):
        return _Scalar(self.alum)

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        pass

    async def commit(self):
        self.committed += 1


@pytest.fixture
def setup(monkeypatch):
    resp = types.SimpleNamespace(
        survey_response_id=1,
        alumni_id=5,
        payload={"profile.linkedin_url": LINKEDIN},
        status="pending",
        staged_photo_path="survey-pending/1",
        submitted_at=LOADED,
        reviewed_by_user_id=None,
        reviewed_at=None,
    )
    alum = types.SimpleNamespace(alumni_id=5, net_id="jdoe5", linkedin_url=None)

    async def get_pending(_s, _rid):
        return resp

    async def side_rows(_s, _ids):
        return ({}, {}, {})

    storage = []

    async def touch(*a, **_k):
        storage.append(a)
        return b""

    monkeypatch.setattr(sr, "_get_pending", get_pending)
    monkeypatch.setattr(sr, "_load_side_rows", side_rows)
    monkeypatch.setattr(sr, "normalise_headshot", lambda data: data)
    monkeypatch.setattr(sr.headshot_index, "reset_cache", lambda: None)
    for name in ("download_object", "upload_object", "delete_object"):
        monkeypatch.setattr(supabase_storage, name, touch)
    return types.SimpleNamespace(resp=resp, alum=alum, storage=storage)


def _apply(setup, expected):
    session = _Session(setup.alum)
    asyncio.run(sr.apply_response(session, 1, 9, expected_submitted_at=expected))
    return session


def test_a_mismatch_is_refused_and_nothing_is_applied(setup):
    session = _Session(setup.alum)
    merged_later = LOADED + datetime.timedelta(minutes=3)
    setup.resp.submitted_at = merged_later

    with pytest.raises(ConflictError) as err:
        asyncio.run(sr.apply_response(session, 1, 9, expected_submitted_at=LOADED))

    assert err.value.message == sr.STALE_REVIEW_MESSAGE
    assert setup.resp.status == "pending"
    assert setup.resp.staged_photo_path == "survey-pending/1"
    assert setup.alum.linkedin_url is None
    assert setup.storage == []  # the photo was not promoted or deleted
    assert session.added == []
    assert session.committed == 0


def test_a_microsecond_difference_is_a_mismatch(setup):
    with pytest.raises(ConflictError):
        _apply(setup, LOADED + datetime.timedelta(microseconds=1))
    assert setup.resp.status == "pending"


def test_a_match_applies(setup):
    session = _apply(setup, LOADED)
    assert setup.resp.status == "applied"
    assert setup.alum.linkedin_url == LINKEDIN
    assert session.committed == 1


def test_the_same_instant_in_another_timezone_matches(setup):
    mountain = datetime.timezone(datetime.timedelta(hours=-7))
    _apply(setup, LOADED.astimezone(mountain))
    assert setup.resp.status == "applied"


def test_omitted_still_applies_for_back_compat(setup):
    setup.resp.submitted_at = LOADED + datetime.timedelta(minutes=3)
    session = _apply(setup, None)
    assert setup.resp.status == "applied"
    assert session.committed == 1


# ------------------------------------------------------------- routes --------


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    from app.api.dependencies.auth import get_current_db_user
    from app.core.database import get_session
    from app.main import app
    from app.schemas.auth import UserContext

    async def _no_db():
        yield None

    app.dependency_overrides[get_session] = _no_db
    app.dependency_overrides[get_current_db_user] = lambda: UserContext(
        user_id=1,
        auth_user_id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        roles=["super_admin"],
    )
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture
def seen(monkeypatch):
    calls = []

    async def fake_apply(_session, _rid, _actor, expected_submitted_at=None):
        calls.append(expected_submitted_at)
        if expected_submitted_at is not None and expected_submitted_at != LOADED:
            raise ConflictError(sr.STALE_REVIEW_MESSAGE)
        return sr.ApplyOutcome(duplicate_warnings=[], photo_dropped=False)

    monkeypatch.setattr(sr, "apply_response", fake_apply)
    return calls


def test_route_passes_the_loaded_stamp_through(client, seen):
    # Exactly what the review queue hands the frontend: `isoformat()`.
    resp = client.post(
        "/survey/responses/5/apply",
        json={"expected_submitted_at": LOADED.isoformat()},
    )
    assert resp.status_code == 200
    assert seen == [LOADED]


def test_route_mismatch_is_409_with_the_reload_message(client, seen):
    resp = client.post(
        "/survey/responses/5/apply",
        json={"expected_submitted_at": "2026-11-20T15:00:00+00:00"},
    )
    assert resp.status_code == 409
    assert resp.json() == {
        "error": {"code": "conflict", "message": sr.STALE_REVIEW_MESSAGE}
    }


@pytest.mark.parametrize("kwargs", [{}, {"json": {}}])
def test_route_without_the_stamp_still_applies(client, seen, kwargs):
    resp = client.post("/survey/responses/5/apply", **kwargs)
    assert resp.status_code == 200
    assert seen == [None]


def test_route_refuses_a_naive_stamp(client, seen):
    resp = client.post(
        "/survey/responses/5/apply",
        json={"expected_submitted_at": "2026-11-20T15:04:05.123456"},
    )
    assert resp.status_code == 422
    assert seen == []
