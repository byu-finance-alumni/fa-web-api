"""Sign-in cooldown per source address, and what a password reset ends.

Both run the real routes and ORM statements against in-process SQLite. The one
thing SQLite does not have is Supabase's ``auth.sessions``, so the two helpers
that touch it are replaced by a small in-memory session store.
"""

import datetime
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.pool import StaticPool

from app.api.dependencies.auth import get_current_db_user, get_current_user
from app.api.routes import admin as admin_routes
from app.api.routes import auth as auth_routes
from app.core.database import Base, get_session
from app.core.errors import ServiceError
from app.main import app
from app.models.login_attempt import LoginAttempt
from app.models.login_failure import LoginFailure
from app.models.maintenance import MaintenanceMode
from app.models.user import Role, User, UserRole
from app.schemas.auth import AuthenticatedUser, UserContext
from app.services import auth_sessions, maintenance, supabase_admin
from app.services import login_lockout as ll

EMAIL = "worker@byu.edu"
AUTH_UUID = uuid.UUID("55555555-5555-5555-5555-555555555555")
OFFICE = "203.0.113.10"
ELSEWHERE = "198.51.100.7"


def _now():
    return datetime.datetime.now(datetime.UTC)


class _Nested:
    def __init__(self, session):
        self._ctx = session.begin_nested()

    async def __aenter__(self):
        return self._ctx.__enter__()

    async def __aexit__(self, *exc):
        return self._ctx.__exit__(*exc)


class _AsyncSession:
    """The async-session surface the routes use, over a sync ORM session."""

    _REAL = (User, LoginAttempt, LoginFailure)

    def __init__(self, session):
        self._s = session
        self.added = []

    async def execute(self, stmt, params=None):
        return self._s.execute(stmt, params)

    async def scalar(self, stmt, params=None):
        return self._s.scalar(stmt, params)

    async def get(self, model, pk):
        return self._s.get(model, pk)

    def add(self, obj):
        # Audit and login-event rows are captured, not persisted.
        if isinstance(obj, self._REAL):
            self._s.add(obj)
        else:
            self.added.append(obj)

    async def delete(self, obj):
        self._s.delete(obj)

    def begin_nested(self):
        return _Nested(self._s)

    async def commit(self):
        self._s.commit()

    async def rollback(self):
        self._s.rollback()


def _restore_utc(row, *_args):
    """SQLite drops the timezone Postgres would return."""
    for name in ("first_failed_at", "last_failed_at", "cooldown_until", "updated_at"):
        value = row.__dict__.get(name)
        if value is not None and value.tzinfo is None:
            set_committed_value(row, name, value.replace(tzinfo=datetime.UTC))


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(
        engine,
        tables=[
            m.__table__
            for m in (User, Role, UserRole, LoginAttempt, LoginFailure, MaintenanceMode)
        ],
    )
    # expire_on_commit matches the app's session factory.
    event.listen(LoginAttempt, "load", _restore_utc)
    with Session(engine, expire_on_commit=False) as session:
        session.add(
            User(
                user_id=7,
                auth_user_id=AUTH_UUID,
                email=EMAIL,
                active=True,
                must_change_password=False,
            )
        )
        session.commit()
        yield session
    event.remove(LoginAttempt, "load", _restore_utc)
    engine.dispose()


@pytest.fixture
def client(db, monkeypatch):
    shim = _AsyncSession(db)

    async def _session():
        yield shim

    # The block store and the abuse detector have their own tests and need
    # Postgres-only SQL.
    async def _none(*_args, **_kwargs):
        return None

    monkeypatch.setattr(auth_routes.login_block, "seconds_remaining", _none)
    monkeypatch.setattr(auth_routes.login_abuse, "observe_failure", _none)
    maintenance.reset_cache()
    app.dependency_overrides[get_session] = _session
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
    maintenance.reset_cache()


# --- cooldown per (email, source address) -------------------------------------


def _body(email, address):
    return {"email": email, "context": {"ip_address": address}} if address else {"email": email}


def _fail(client, email=EMAIL, address=None, times=ll.COOLDOWN_THRESHOLD):
    for _ in range(times):
        resp = client.post(
            "/auth/login/record", json={**_body(email, address), "success": False}
        )
        assert resp.status_code == 200
    return resp.json()


def _precheck(client, email=EMAIL, address=None):
    return client.post("/auth/login/precheck", json=_body(email, address)).json()


def test_a_cooldown_applies_only_to_the_address_that_caused_it(client):
    assert _fail(client, address=ELSEWHERE)["reason"] == "cooldown"
    assert _precheck(client, address=ELSEWHERE)["reason"] == "cooldown"
    assert _precheck(client, address=OFFICE)["reason"] == "ok"
    # The address-less counter is a key of its own.
    assert _precheck(client)["reason"] == "ok"


def test_failures_without_an_address_do_not_affect_one_that_has_it(client):
    assert _fail(client)["reason"] == "cooldown"
    assert _precheck(client)["reason"] == "cooldown"
    assert _precheck(client, address=OFFICE)["reason"] == "ok"


def test_failures_from_two_addresses_are_not_added_together(client, db):
    half = ll.COOLDOWN_THRESHOLD - 1
    assert _fail(client, address=OFFICE, times=half)["reason"] == "ok"
    assert _fail(client, address=ELSEWHERE, times=half)["reason"] == "ok"
    rows = db.scalars(select(LoginAttempt)).all()
    assert {(r.ip_address, r.failed_count) for r in rows} == {
        (OFFICE, half),
        (ELSEWHERE, half),
    }


def test_responses_are_identical_for_a_real_and_an_unknown_email(client):
    for address in (OFFICE, None, "not-an-address"):
        real = [_fail(client, EMAIL, address, 1) for _ in range(12)]
        unknown = [_fail(client, "nobody@example.com", address, 1) for _ in range(12)]
        # retry_after is a ceiling of the same 5 minutes, so it matches too.
        assert real == unknown


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, ""),
        ("", ""),
        ("   ", ""),
        ("  203.0.113.10 ", "203.0.113.10"),
        ("::ffff:203.0.113.10", "203.0.113.10"),
        ("2001:DB8:0:0::1", "2001:db8::1"),
        ("203.0.113.10, 198.51.100.7", ""),
        ("203.0.113.999", ""),
        ("203.0.113.10\x00", ""),
        ("203.0.113\n.10", ""),
        ("fe80::1%eth0", ""),
        ("fe80::1%a\x00b", ""),
        ("' OR 1=1 --", ""),
        ("1" * 65, ""),
    ],
)
def test_normalize_source(raw, expected):
    assert ll.normalize_source(raw) == expected


def test_an_unusable_address_is_stored_as_the_empty_key(client, db):
    _fail(client, address="fe80::1%a\x00b", times=1)
    assert db.scalars(select(LoginAttempt.ip_address)).all() == [""]


# --- everything that clears attempts clears every address ---------------------


def _seed_attempts(db):
    for email in (EMAIL, "other@byu.edu"):
        for address in ("", OFFICE, ELSEWHERE):
            db.add(
                LoginAttempt(
                    email_lc=email,
                    ip_address=address,
                    failed_count=10,
                    last_failed_at=_now(),
                    cooldown_until=_now() + datetime.timedelta(minutes=5),
                    updated_at=_now(),
                )
            )
    db.commit()


def _emails_left(db):
    return sorted(db.scalars(select(LoginAttempt.email_lc)).all())


def _as_admin():
    app.dependency_overrides[get_current_db_user] = lambda: UserContext(
        user_id=1,
        auth_user_id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        roles=["super_admin"],
    )


def _as_token(session_id):
    app.dependency_overrides.pop(get_current_db_user, None)
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        auth_user_id=str(AUTH_UUID), email=EMAIL, session_id=session_id
    )


class _Supabase:
    """In-memory ``auth.sessions`` for one user, plus the password it holds."""

    def __init__(self):
        self.sessions: dict[str, datetime.datetime] = {}
        self.password = "original"
        self.delete_fails = False


@pytest.fixture
def supabase(monkeypatch):
    fake = _Supabase()

    async def _set(auth_user_id, password):
        assert auth_user_id == AUTH_UUID
        fake.password = password

    async def _matches(_session, _auth_user_id, candidate):
        return candidate == fake.password

    async def _live(_session, session_id):
        return fake.sessions.get(session_id)

    async def _delete(_session, auth_user_id):
        assert auth_user_id == AUTH_UUID
        if fake.delete_fails:
            raise ServiceError("The sessions could not be revoked.")
        count = len(fake.sessions)
        fake.sessions.clear()
        return count

    async def _delete_auth_user(_auth_user_id):
        return None

    monkeypatch.setattr(admin_routes, "set_user_password", _set)
    monkeypatch.setattr(admin_routes, "delete_auth_user", _delete_auth_user)
    monkeypatch.setattr(supabase_admin, "set_user_password", _set)
    monkeypatch.setattr(supabase_admin, "password_matches_current", _matches)
    monkeypatch.setattr(auth_sessions, "live_session_created_at", _live)
    monkeypatch.setattr(auth_sessions, "delete_supabase_sessions_for_user", _delete)
    return fake


def test_sign_in_clears_every_address(client, db, supabase):
    _seed_attempts(db)
    supabase.sessions["s1"] = _now()
    _as_token("s1")
    assert client.post("/auth/login").status_code == 200
    assert _emails_left(db) == ["other@byu.edu"] * 3


def test_password_reset_clears_every_address(client, db, supabase):
    _seed_attempts(db)
    _as_admin()
    assert client.post("/admin/users/7/reset-password").status_code == 200
    assert _emails_left(db) == ["other@byu.edu"] * 3


def test_account_deletion_clears_every_address(client, db, supabase):
    _seed_attempts(db)
    _as_admin()
    assert client.delete("/admin/users/7").status_code == 200
    assert _emails_left(db) == ["other@byu.edu"] * 3


# --- a password reset ends the old session ------------------------------------


def _signed_in(db, supabase, session_id="old"):
    """An account already signed in, a minute before anything else happens."""
    created = _now() - datetime.timedelta(minutes=1)
    supabase.sessions[session_id] = created
    user = db.get(User, 7)
    user.active_session_id = session_id
    user.active_session_at = created
    db.commit()


def _reset(client):
    _as_admin()
    resp = client.post("/admin/users/7/reset-password")
    assert resp.status_code == 200, resp.text
    return resp.json()["temp_password"]


def _change(client, session_id, password="chosen-by-the-user"):
    _as_token(session_id)
    return client.post("/auth/password/change", json={"new_password": password})


def _claim(client, session_id):
    _as_token(session_id)
    assert client.post("/auth/login").status_code == 200


def _assert_refused(resp):
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "session_superseded"


@pytest.mark.parametrize("delete_fails", [False, True])
def test_reset_ends_the_old_session_and_the_temp_password_still_works(
    client, db, supabase, delete_fails
):
    """The whole sequence, including when the Supabase session delete fails: the
    caller still gets the temp password and the old token is still refused."""
    _signed_in(db, supabase)
    supabase.delete_fails = delete_fails

    temp = _reset(client)
    assert supabase.password == temp
    user = db.get(User, 7)
    assert user.must_change_password is True
    assert user.active_session_id.startswith(auth_sessions.SESSION_SENTINEL_PREFIX)
    assert ("old" in supabase.sessions) is delete_fails

    # The old token cannot choose the password, nor claim the account first.
    _assert_refused(_change(client, "old"))
    _claim(client, "old")
    _assert_refused(_change(client, "old"))
    assert supabase.password == temp

    # Signing in with the temp password claims the session, and the change works.
    supabase.sessions["new"] = _now()
    _claim(client, "new")
    assert db.get(User, 7).active_session_id == "new"
    resp = _change(client, "new")
    assert resp.status_code == 200, resp.text
    assert supabase.password == "chosen-by-the-user"
    assert db.get(User, 7).must_change_password is False

    # The old one stays out afterwards too.
    _claim(client, "old")
    assert db.get(User, 7).active_session_id == "new"


def test_sign_in_right_after_a_reset_tolerates_a_slower_supabase_clock(
    client, db, supabase
):
    _signed_in(db, supabase)
    _reset(client)
    supabase.sessions["new"] = _now() - datetime.timedelta(seconds=20)
    _claim(client, "new")
    assert db.get(User, 7).active_session_id == "new"
    assert _change(client, "new").status_code == 200


def test_no_clock_allowance_when_old_sessions_survive_the_reset(client, db, supabase):
    """With the delete failed, even a session opened seconds before the reset
    must stay unable to claim the account."""
    _signed_in(db, supabase)
    supabase.sessions["recent"] = _now() - datetime.timedelta(seconds=5)
    supabase.delete_fails = True
    _reset(client)
    _claim(client, "recent")
    _assert_refused(_change(client, "recent"))


def test_a_failed_supabase_reset_leaves_the_session_alone(
    client, db, supabase, monkeypatch
):
    async def _fail(_auth_user_id, _password):
        raise ServiceError("The authentication service rejected the password reset.")

    monkeypatch.setattr(admin_routes, "set_user_password", _fail)
    _signed_in(db, supabase)
    _as_admin()
    assert client.post("/admin/users/7/reset-password").status_code == 502
    assert db.get(User, 7).active_session_id == "old"
    assert "old" in supabase.sessions


def test_resetting_your_own_password_keeps_your_session(client, db, supabase):
    """The temp password is shown once, on the page the reset was pressed on."""
    _signed_in(db, supabase)
    app.dependency_overrides[get_current_db_user] = lambda: UserContext(
        user_id=7, auth_user_id=AUTH_UUID, roles=["super_admin"]
    )
    assert client.post("/admin/users/7/reset-password").status_code == 200
    assert db.get(User, 7).active_session_id == "old"
    assert "old" in supabase.sessions
    assert _change(client, "old").status_code == 200
