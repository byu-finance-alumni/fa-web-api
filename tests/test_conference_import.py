"""Conference imports (api#741 alumni, api#742 friends) + the profile's
Conferences list.

No DATABASE_URL: the batched lookups in ``services.import_conferences`` are
patched with in-memory answers, and the session is a recorder that keeps what
the commit adds. Every name here is fake.
"""

from __future__ import annotations

import csv
import datetime
import io
import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.api.dependencies.auth import get_current_db_user
from app.core.database import get_session
from app.main import app
from app.models.audit import AuditLog
from app.models.event import Event, EventAttendance
from app.schemas.auth import UserContext
from app.services import import_conferences as ic
from app.services import import_csv
from app.services.profile import conference_list, is_conference_event

# --- Fakes -------------------------------------------------------------------


class _Session:
    """Records adds; hands out event ids on flush; savepoints are no-ops."""

    def __init__(self):
        self.added: list = []
        self.committed = 0
        self.rolled_back = False
        self._next_event_id = 900

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        for obj in self.added:
            if isinstance(obj, Event) and getattr(obj, "event_id", None) is None:
                obj.event_id = self._next_event_id
                self._next_event_id += 1

    async def commit(self):
        self.committed += 1

    async def refresh(self, _obj):
        return None

    def begin_nested(self):
        session = self

        class _Savepoint:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

            async def rollback(self):
                session.rolled_back = True

        return _Savepoint()

    @property
    def events(self):
        return [o for o in self.added if isinstance(o, Event)]

    @property
    def attendance(self):
        return [o for o in self.added if isinstance(o, EventAttendance)]

    @property
    def audits(self):
        return [o for o in self.added if isinstance(o, AuditLog)]


def _alum(alumni_id, first, last, preferred=None):
    return {
        "alumni_id": alumni_id,
        "first_name": first,
        "preferred_first_name": preferred,
        "last_name": last,
    }


@pytest.fixture
def db(monkeypatch):
    """In-memory answers for every batched lookup. Tests fill the dicts."""
    state = SimpleNamespace(
        alumni={},  # net id -> _alum(...)
        events={},  # conference key -> (event_id, name)
        attending=set(),  # (event_id, alumni_id)
        friends=[],  # friend candidate dicts
        owners={},  # email -> alumnus id
        created=[],  # models passed to create_alumni
    )

    async def _alumni(_s, net_ids):
        keys = {n.strip().lower() for n in net_ids}
        return {k: v for k, v in state.alumni.items() if k in keys}

    async def _events(_s, keys):
        return {k: v for k, v in state.events.items() if k in set(keys)}

    async def _attendance(_s, _events_ids, _ids):
        return set(state.attending)

    async def _friends(_s, _last):
        return list(state.friends)

    async def _owners(_s, emails):
        return {e: a for e, a in state.owners.items() if e in set(emails)}

    async def _create(session, model, actor_user_id=None):
        new_id = 5000 + len(state.created)
        state.created.append(model)
        return SimpleNamespace(alumni_id=new_id)

    monkeypatch.setattr(ic, "load_alumni_by_net_id", _alumni)
    monkeypatch.setattr(ic, "load_events_by_name", _events)
    monkeypatch.setattr(ic, "load_attendance", _attendance)
    monkeypatch.setattr(ic, "load_friend_candidates", _friends)
    monkeypatch.setattr(ic, "load_alumni_email_owners", _owners)
    monkeypatch.setattr(ic.alumni_service, "create_alumni", _create)
    return state


def _b(text: str) -> bytes:
    return text.strip().encode("utf-8") + b"\n"


_HEAD = "Net ID,First name,Last name,Conference\n"
RE = "2026 Real Estate Conference"
WIF = "2026 Women in Finance Conference"


# --- Templates -----------------------------------------------------------------


def test_alumni_template_has_exactly_the_four_columns():
    rows = list(csv.reader(io.StringIO(ic.build_alumni_template_csv())))
    assert rows[0] == ["Net ID", "First name", "Last name", "Conference"]
    assert len(rows) > 1 and all(len(r) == 4 for r in rows)


def test_friend_template_is_every_friend_column_plus_conference():
    rows = list(csv.reader(io.StringIO(ic.build_friend_template_csv())))
    assert rows[0] == [*import_csv.FRIEND_EXPECTED_HEADERS, "Conference"]
    for header in ("First name", "Last Name", "Personal Email", "Phone #", "LinkedIn URL"):
        assert header in rows[0]
    # The example rows parse cleanly through the importer itself.
    parsed, errors, _ = ic.parse_friends(ic.build_friend_template_csv().encode())
    assert errors == []
    assert all(r["error"] is None for r in parsed)


# --- Alumni: parse -------------------------------------------------------------


def test_alumni_parse_requires_the_four_columns():
    rows, errors, _ = ic.parse_alumni(_b("Net ID,First name,Last name\nab1,A,B"))
    assert rows == []
    assert any("Conference" in e for e in errors)


def test_alumni_parse_folds_header_spelling_and_ignores_extra_columns():
    rows, errors, ignored = ic.parse_alumni(
        _b(
            "net id,FIRST NAME,last name,conference,Shirt size\n"
            "ab1,Ann,Bee, 2026  Real Estate Conference ,M"
        )
    )
    assert errors == []
    assert ignored == ["Shirt size"]
    assert rows[0]["conference"] == RE  # whitespace collapsed
    assert rows[0]["conference_key"] == RE.lower()


def test_alumni_parse_flags_missing_net_id_and_conference():
    rows, _, _ = ic.parse_alumni(_b(_HEAD + ",Ann,Bee,X Conference\nab1,Ann,Bee,"))
    assert "Net ID" in rows[0]["error"]
    assert "Conference" in rows[1]["error"]


# --- Alumni: evaluate -----------------------------------------------------------


@pytest.mark.anyio
async def test_rows_with_the_same_conference_group_into_one_event(db):
    db.alumni = {"ab1": _alum(1, "Ann", "Bee"), "cd2": _alum(2, "Cal", "Dee")}
    rows, _, _ = ic.parse_alumni(
        _b(_HEAD + f"ab1,Ann,Bee,{RE}\ncd2,Cal,Dee,{RE.upper()}\nab1,Ann,Bee,{WIF}")
    )
    report = await ic.evaluate_alumni(_Session(), rows)
    assert [g["conference"] for g in report["conferences"]] == [RE, WIF]
    assert [g["attendees"] for g in report["conferences"]] == [2, 1]
    assert all(g["event_exists"] is False for g in report["conferences"])
    assert report["summary"]["ready"] == 3
    assert report["summary"]["new_conferences"] == 2


@pytest.mark.anyio
async def test_an_existing_event_with_that_name_is_reused(db):
    db.alumni = {"ab1": _alum(1, "Ann", "Bee")}
    db.events = {RE.lower(): (77, RE)}
    rows, _, _ = ic.parse_alumni(_b(_HEAD + f"ab1,Ann,Bee,{RE}"))
    report = await ic.evaluate_alumni(_Session(), rows)
    assert report["conferences"][0]["event_id"] == 77
    assert report["conferences"][0]["event_exists"] is True


@pytest.mark.anyio
async def test_unknown_net_id_is_skipped_and_listed(db):
    rows, _, _ = ic.parse_alumni(_b(_HEAD + f"zz9,Nobody,Here,{RE}"))
    report = await ic.evaluate_alumni(_Session(), rows)
    assert report["rows"][0]["status"] == "unknown_net_id"
    assert "zz9" in report["rows"][0]["message"]
    assert report["summary"]["unknown_net_ids"] == 1


@pytest.mark.anyio
async def test_name_mismatch_is_flagged_but_nicknames_are_not(db):
    db.alumni = {
        "ab1": _alum(1, "Ann", "Bee"),
        "cd2": _alum(2, "Oliver", "Dee"),
        "ef3": _alum(3, "Robert", "Eff", preferred="Rob"),
    }
    rows, _, _ = ic.parse_alumni(
        _b(
            _HEAD
            + f"ab1,Zed,Wye,{RE}\n"  # someone else entirely
            + f"cd2,Ollie,Dee,{RE}\n"  # same last name -> nickname tolerated
            + f"ef3,Rob,Effington,{RE}\n"  # last differs, preferred first matches
        )
    )
    report = await ic.evaluate_alumni(_Session(), rows)
    statuses = [r["status"] for r in report["rows"]]
    assert statuses == ["name_mismatch", "ready", "ready"]
    flagged = report["rows"][0]
    assert flagged["file_name"] == "Zed Wye"
    assert flagged["database_name"] == "Ann Bee"


@pytest.mark.anyio
async def test_repeat_row_and_already_attending(db):
    db.alumni = {"ab1": _alum(1, "Ann", "Bee"), "cd2": _alum(2, "Cal", "Dee")}
    db.events = {RE.lower(): (77, RE)}
    db.attending = {(77, 2)}
    rows, _, _ = ic.parse_alumni(
        _b(_HEAD + f"ab1,Ann,Bee,{RE}\nab1,Ann,Bee,{RE}\ncd2,Cal,Dee,{RE}")
    )
    report = await ic.evaluate_alumni(_Session(), rows)
    assert [r["status"] for r in report["rows"]] == ["ready", "duplicate", "already_attending"]


# --- Alumni: commit -------------------------------------------------------------


@pytest.mark.anyio
async def test_commit_creates_each_conference_once_and_adds_every_row(db):
    db.alumni = {"ab1": _alum(1, "Ann", "Bee"), "cd2": _alum(2, "Cal", "Dee")}
    rows, _, _ = ic.parse_alumni(
        _b(_HEAD + f"ab1,Ann,Bee,{RE}\ncd2,Cal,Dee,{RE}\nab1,Ann,Bee,{WIF}")
    )
    session = _Session()
    result = await ic.commit_alumni(session, rows, actor_user_id=9)
    assert result["added"] == 3
    assert result["events_created"] == 2
    assert sorted(e.event_name for e in session.events) == sorted([RE, WIF])
    assert all(e.event_type == "Conference" and e.event_date is None for e in session.events)
    pairs = sorted((a.event_id, a.alumni_id) for a in session.attendance)
    re_id = next(e.event_id for e in session.events if e.event_name == RE)
    wif_id = next(e.event_id for e in session.events if e.event_name == WIF)
    assert pairs == sorted([(re_id, 1), (re_id, 2), (wif_id, 1)])
    actions = [a.action_type for a in session.audits]
    assert actions.count("create") == 2 and actions.count("add_attendee") == 3
    assert session.committed == 1


@pytest.mark.anyio
async def test_commit_reuses_an_existing_event(db):
    db.alumni = {"ab1": _alum(1, "Ann", "Bee")}
    db.events = {RE.lower(): (77, RE)}
    rows, _, _ = ic.parse_alumni(_b(_HEAD + f"ab1,Ann,Bee,{RE}"))
    session = _Session()
    result = await ic.commit_alumni(session, rows)
    assert session.events == []
    assert [(a.event_id, a.alumni_id) for a in session.attendance] == [(77, 1)]
    assert result["events"] == [
        {"event_id": 77, "event_name": RE, "created": False, "attendees_added": 1}
    ]


@pytest.mark.anyio
async def test_commit_skips_a_name_mismatch_unless_applied_anyway(db):
    db.alumni = {"ab1": _alum(1, "Ann", "Bee")}
    rows, _, _ = ic.parse_alumni(_b(_HEAD + f"ab1,Zed,Wye,{RE}"))

    skipped = _Session()
    result = await ic.commit_alumni(skipped, rows)
    assert result["skipped_name_mismatch"] == 1
    assert result["added"] == 0
    assert skipped.attendance == [] and skipped.events == []
    assert result["items"][0]["status"] == "skipped_name_mismatch"

    applied = _Session()
    result = await ic.commit_alumni(applied, rows, apply_anyway_rows={2})
    assert result["added"] == 1 and result["added_anyway"] == 1
    assert [a.alumni_id for a in applied.attendance] == [1]
    assert "applied anyway" in applied.audits[-1].new_value


@pytest.mark.anyio
async def test_apply_anyway_cannot_add_a_row_the_server_did_not_flag(db):
    rows, _, _ = ic.parse_alumni(_b(_HEAD + f"zz9,Nobody,Here,{RE}"))
    session = _Session()
    result = await ic.commit_alumni(session, rows, apply_anyway_rows={2})
    assert result["added"] == 0
    assert result["unknown_net_ids"] == 1
    assert session.attendance == []


# --- Alumni: routes -------------------------------------------------------------


def _ctx(*roles: str) -> UserContext:
    return UserContext(
        user_id=1,
        auth_user_id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        roles=list(roles),
    )


@pytest.fixture
def client_for():
    def _make(session, role="full_access"):
        async def _dep():
            yield session

        app.dependency_overrides[get_session] = _dep
        app.dependency_overrides[get_current_db_user] = lambda: _ctx(role)
        return TestClient(app)

    yield _make
    app.dependency_overrides.clear()


def test_route_enforces_the_name_guard_server_side(db, client_for):
    db.alumni = {"ab1": _alum(1, "Ann", "Bee")}
    body = _b(_HEAD + f"ab1,Zed,Wye,{RE}")
    session = _Session()
    with client_for(session) as client:
        preview = client.post(
            "/conference-import/alumni/preview", files={"file": ("c.csv", body)}
        )
        assert preview.status_code == 200
        assert preview.json()["rows"][0]["status"] == "name_mismatch"
        assert session.added == []  # the preview writes nothing

        plain = client.post("/conference-import/alumni", files={"file": ("c.csv", body)})
        assert plain.json()["skipped_name_mismatch"] == 1
        assert session.attendance == []

        anyway = client.post(
            "/conference-import/alumni",
            files={"file": ("c.csv", body)},
            data={"apply_anyway_rows": "2"},
        )
        assert anyway.json()["added_anyway"] == 1
    assert [a.alumni_id for a in session.attendance] == [1]


def test_route_reports_bad_headers(db, client_for):
    with client_for(_Session()) as client:
        r = client.post(
            "/conference-import/alumni/preview", files={"file": ("c.csv", b"a,b\n1,2\n")}
        )
    assert r.status_code == 200
    assert r.json()["columns_ok"] is False


@pytest.mark.parametrize("role", ["view_only", "student"])
def test_routes_refuse_roles_without_events_import(db, client_for, role):
    with client_for(_Session(), role) as client:
        assert client.get("/conference-import/alumni/template").status_code == 403
        assert (
            client.post(
                "/conference-import/friends", files={"file": ("c.csv", b"x\n")}
            ).status_code
            == 403
        )


def test_templates_download(db, client_for):
    with client_for(_Session()) as client:
        a = client.get("/conference-import/alumni/template")
        f = client.get("/conference-import/friends/template")
    assert a.status_code == 200 and a.text.startswith("Net ID,First name,Last name,Conference")
    assert f.status_code == 200 and f.text.splitlines()[0].endswith(",Conference")


# --- Friends: parse -------------------------------------------------------------


_FHEAD = "First name,Last Name,Personal Email,Phone #,LinkedIn URL,Current employer,Conference\n"


def test_friend_rows_need_name_and_a_contact_method():
    rows, errors, _ = ic.parse_friends(
        _b(
            _FHEAD
            + f",Bee,ann@example.org,,,,{RE}\n"  # no first name
            + f"Ann,Bee,,,,Acme,{RE}\n"  # no contact method
            + f"Ann,Bee,,,https://www.linkedin.com/in/ann-bee,,{RE}\n"  # LinkedIn only: ok
            + f"Ann,Bee,,801-555-0100,,,{RE}\n"  # phone only: ok
            + "Ann,Bee,ann@example.org,,,,\n"  # no conference
        )
    )
    assert errors == []
    assert "First name and last name" in rows[0]["error"]
    assert "contact method" in rows[1]["error"]
    assert rows[2]["error"] is None
    assert rows[3]["error"] is None
    assert "Conference" in rows[4]["error"]


def test_friend_parse_requires_name_and_conference_columns_only():
    _, errors, _ = ic.parse_friends(_b("First name,Personal Email\nAnn,a@example.org"))
    assert any("Last Name" in e for e in errors)
    assert any("Conference" in e for e in errors)
    rows, errors, _ = ic.parse_friends(
        _b(f"First name,Last name,Personal Email,Conference\nAnn,Bee,a@example.org,{RE}")
    )
    assert errors == []
    assert rows[0]["error"] is None
    assert rows[0]["payload"]["is_alumni"] is False


# --- Friends: evaluate + commit ---------------------------------------------------


def _friend(alumni_id, first, last, emails=(), phone="", linkedin=""):
    return {
        "linkedin_key": ic._linkedin_key(linkedin),
        "alumni_id": alumni_id,
        "first_name": first,
        "preferred_first_name": None,
        "last_name": last,
        "emails": set(emails),
        "phone_key": import_csv._phone_key(phone),
    }


@pytest.mark.anyio
async def test_friend_matches_on_full_name_plus_email_or_phone(db):
    db.friends = [
        _friend(41, "Ann", "Bee", emails={"ann@example.org"}),
        _friend(42, "Cal", "Dee", phone="(801) 555-0100"),
        _friend(43, "Eve", "Eff", emails={"eve@example.org"}),
    ]
    rows, _, _ = ic.parse_friends(
        _b(
            _FHEAD
            + f"Ann,Bee,ANN@example.org,,,,{RE}\n"  # name + email -> match
            + f"Cal,Dee,,+1 801 555 0100,,,{RE}\n"  # name + phone -> match
            + f"Eve,Eff,other@example.org,,,,{RE}\n"  # name only -> new
            + f"Zed,Eff,eve@example.org,,,,{RE}\n"  # email only -> new
        )
    )
    report = await ic.evaluate_friends(_Session(), rows)
    out = report["rows"]
    assert [r["status"] for r in out] == [
        "existing_friend",
        "existing_friend",
        "new_friend",
        "new_friend",
    ]
    assert out[0]["friend_id"] == "FRIEND-00041"
    assert out[1]["friend_alumni_id"] == 42


@pytest.mark.anyio
async def test_friend_matches_on_full_name_plus_linkedin(db):
    """A LinkedIn-only friend must match on re-import, not be created twice."""
    db.friends = [
        _friend(44, "Lin", "Kay", linkedin="https://www.linkedin.com/in/lin-kay/"),
    ]
    head = "First name,Last name,LinkedIn URL,Conference\n"
    rows, _, _ = ic.parse_friends(
        _b(
            head
            + f"Lin,Kay,http://linkedin.com/in/Lin-Kay?trk=x,{RE}\n"  # name + LinkedIn -> match
            + f"Lin,Kay,https://www.linkedin.com/in/someone-else,{RE}\n"  # other URL -> new
            + f"Ned,Kay,https://www.linkedin.com/in/lin-kay,{RE}\n"  # URL only -> new
        )
    )
    report = await ic.evaluate_friends(_Session(), rows)
    assert [r["status"] for r in report["rows"]] == [
        "existing_friend",
        "new_friend",
        "new_friend",
    ]
    assert report["rows"][0]["friend_alumni_id"] == 44


@pytest.mark.anyio
async def test_friend_commit_creates_new_links_existing_and_tags_the_event(db):
    db.friends = [_friend(41, "Ann", "Bee", emails={"ann@example.org"})]
    rows, _, _ = ic.parse_friends(
        _b(
            _FHEAD
            + f"Ann,Bee,ann@example.org,,,,{RE}\n"
            + f"Pat,Example,pat@example.org,,,,{RE}\n"
            + f"Pat,Example,pat@example.org,,,,{WIF}\n"  # same new person, 2nd conference
            + f"Pat,Example,pat@example.org,,,,{RE}\n"  # repeat
            + f"Bad,Row,,,,,{RE}\n"  # no contact method
        )
    )
    session = _Session()
    result = await ic.commit_friends(session, rows, actor_user_id=9)
    assert result["created"] == 1  # Pat created ONCE
    assert result["linked"] == 2  # Ann (existing) + Pat's second conference
    assert result["duplicates"] == 1
    assert result["rejected"] == 1
    assert result["events_created"] == 2
    assert len(db.created) == 1 and db.created[0].is_alumni is False
    re_id = next(e.event_id for e in session.events if e.event_name == RE)
    wif_id = next(e.event_id for e in session.events if e.event_name == WIF)
    assert sorted((a.event_id, a.alumni_id) for a in session.attendance) == sorted(
        [(re_id, 41), (re_id, 5000), (wif_id, 5000)]
    )
    created = next(i for i in result["items"] if i["status"] == "created")
    assert created["friend_id"] == "FRIEND-05000"


@pytest.mark.anyio
async def test_friend_whose_email_belongs_to_an_alumnus_is_not_created(db):
    db.owners = {"ann@example.org": 7}
    rows, _, _ = ic.parse_friends(_b(_FHEAD + f"Ann,Bee,ann@example.org,,,,{RE}"))
    session = _Session()
    result = await ic.commit_friends(session, rows)
    assert result["existing_alumni"] == 1
    assert db.created == [] and session.attendance == [] and session.events == []


@pytest.mark.anyio
async def test_existing_friend_already_on_the_conference_is_not_added_twice(db):
    db.friends = [_friend(41, "Ann", "Bee", emails={"ann@example.org"})]
    db.events = {RE.lower(): (77, RE)}
    db.attending = {(77, 41)}
    rows, _, _ = ic.parse_friends(_b(_FHEAD + f"Ann,Bee,ann@example.org,,,,{RE}"))
    session = _Session()
    result = await ic.commit_friends(session, rows)
    assert result["already_attending"] == 1
    assert session.attendance == []


def test_friend_commit_route_needs_alumni_create_too(db, client_for):
    body = _b(_FHEAD + f"Pat,Example,pat@example.org,,,,{RE}")
    session = _Session()
    with client_for(session) as client:
        preview = client.post("/conference-import/friends/preview", files={"file": ("f.csv", body)})
        assert preview.status_code == 200
        assert preview.json()["rows"][0]["status"] == "new_friend"
        assert session.added == []
        result = client.post("/conference-import/friends", files={"file": ("f.csv", body)})
    assert result.status_code == 200
    assert result.json()["created"] == 1


# --- Profile Conferences list -----------------------------------------------------


def test_conference_list_keeps_repeats_and_only_conferences():
    day = datetime.date(2026, 3, 1)
    rows = [
        (1, RE, "Conference", day),
        (2, RE, None, day),  # a second event with the same name + date
        (3, "Spring NetTrek", "Net Trek", day),
        (4, "Finance Society Banquet", None, None),
        (5, "Undated Conference", None, None),
    ]
    out = conference_list(rows)
    assert [c.event_id for c in out] == [1, 2, 5]
    assert is_conference_event("Conference", "Anything")
    assert not is_conference_event("Net Trek", "Spring NetTrek")


# --- The real lookups' SQL ------------------------------------------------------------


class _SqlSession:
    def __init__(self):
        self.sql: list[str] = []

    async def execute(self, stmt):
        sql = str(stmt)
        self.sql.append(sql)
        # The friend lookup's first pass needs a hit for its second to run.
        first_pass = "is_alumni IS false" in sql and "first_name" not in sql
        return SimpleNamespace(all=lambda: [(1, "Bee")] if first_pass else [])


@pytest.mark.anyio
async def test_lookups_skip_archived_records_and_scope_friends_and_alumni():
    real = ic  # no ``db`` fixture here, so these are the real lookups
    s = _SqlSession()
    await real.load_alumni_by_net_id(s, ["AB1"])
    await real.load_friend_candidates(s, ["Bee"])
    await real.load_alumni_email_owners(s, ["a@example.org"])
    await real.load_events_by_name(s, [RE.lower()])
    await real.load_attendance(s, [1], [2])
    net_sql, surname_sql, friend_sql, owner_sql, event_sql, att_sql = s.sql
    assert "archived IS false" in net_sql
    for sql in (surname_sql, friend_sql):
        assert "archived IS false" in sql and "is_alumni IS false" in sql
        # Never filtered on the raw surname, never cut off by a limit.
        assert "lower(trim(alumni.last_name))" not in sql
        assert "LIMIT" not in sql
    assert "archived IS false" in owner_sql and "is_alumni IS true" in owner_sql
    assert "lower(trim(events.event_name))" in event_sql
    assert "event_attendance" in att_sql
    # Nothing to look up -> no query at all.
    s2 = _SqlSession()
    assert await real.load_alumni_by_net_id(s2, ["  "]) == {}
    assert s2.sql == []


@pytest.mark.anyio
async def test_a_failed_friend_does_not_strand_the_event_it_created(db, monkeypatch):
    calls = {"n": 0}

    async def _create(session, model, actor_user_id=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("boom")
        return SimpleNamespace(alumni_id=6000)

    monkeypatch.setattr(ic.alumni_service, "create_alumni", _create)
    rows, _, _ = ic.parse_friends(
        _b(_FHEAD + f"Pat,Example,pat@example.org,,,,{RE}\nRobin,Sample,r@example.org,,,,{RE}")
    )
    session = _Session()
    result = await ic.commit_friends(session, rows)
    assert result["rejected"] == 1 and result["created"] == 1
    # The first row's savepoint (and its event) rolled back, so the second row
    # created the event again rather than pointing at a vanished id.
    assert len(session.events) == 2
    assert session.attendance[-1].event_id == session.events[-1].event_id
    assert result["events_created"] == 1
