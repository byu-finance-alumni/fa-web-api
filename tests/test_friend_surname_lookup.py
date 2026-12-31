"""The friend lookups behind the two "does this friend already exist?" rules
(Conference Friends import, attendee wizard's friends leg), run for REAL.

``test_conference_import`` patches the lookup out, which hid a bug: surnames
were compared as raw SQL text against normalised keys, so a stored "O'Brien"
was never found and re-importing the same row created a second person. Here the
actual statements run against a small in-memory SQLite database. Every name is
invented.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text

from app.models.event import Event
from app.services import attendee_match, friend_identity
from app.services import import_conferences as ic

CONF = "2026 Real Estate Conference"
HEAD = "First name,Last Name,Personal Email,Phone #,LinkedIn URL,Conference\n"

SURNAMES = ["O'Brien", "Smith-Jones", "Nuñez", "St. John", "Smith Jr."]

# Only the columns the lookups read.
_TABLES = (
    "CREATE TABLE alumni (alumni_id INTEGER PRIMARY KEY, first_name TEXT, "
    "preferred_first_name TEXT, last_name TEXT, linkedin_url TEXT, "
    "archived BOOLEAN NOT NULL, is_alumni BOOLEAN NOT NULL)",
    "CREATE TABLE alumni_contact_info (alumni_id INTEGER, personal_email TEXT, "
    "work_email TEXT, phone TEXT)",
    "CREATE TABLE current_employment (alumni_id INTEGER, current_employer TEXT)",
    "CREATE TABLE events (event_id INTEGER PRIMARY KEY, event_name TEXT)",
    "CREATE TABLE event_attendance (event_id INTEGER, alumni_id INTEGER)",
)


class _DbSession:
    """Runs reads against SQLite; ``add`` only hands out event ids."""

    def __init__(self, conn):
        self.conn = conn
        self.added: list = []

    async def execute(self, stmt):
        return self.conn.execute(stmt)

    def friend(
        self, last, *, first="Pat", email=None, phone=None, linkedin=None,
        employer=None, archived=False, is_alumni=False,
    ) -> int:
        pk = self.conn.execute(
            text(
                "INSERT INTO alumni (first_name, last_name, linkedin_url, archived, is_alumni) "
                "VALUES (:f, :l, :u, :a, :i)"
            ),
            {"f": first, "l": last, "u": linkedin, "a": archived, "i": is_alumni},
        ).lastrowid
        self.conn.execute(
            text("INSERT INTO alumni_contact_info VALUES (:p, :e, NULL, :t)"),
            {"p": pk, "e": email, "t": phone},
        )
        self.conn.execute(
            text("INSERT INTO current_employment VALUES (:p, :c)"), {"p": pk, "c": employer}
        )
        return pk

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        for obj in self.added:
            if isinstance(obj, Event) and obj.event_id is None:
                obj.event_id = 900

    async def commit(self):
        return None

    async def refresh(self, _obj):
        return None

    def begin_nested(self):
        class _Savepoint:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

            async def rollback(self):
                return None

        return _Savepoint()


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    with engine.connect() as conn:
        for ddl in _TABLES:
            conn.execute(text(ddl))
        yield _DbSession(conn)
    engine.dispose()


@pytest.fixture
def created(session, monkeypatch):
    """``create_alumni`` stores the friend, so a second import can find it."""
    made: list[int] = []

    async def _create(_session, model, actor_user_id=None):
        contact = model.contact
        pk = session.friend(
            model.last_name,
            first=model.first_name,
            email=contact.personal_email if contact else None,
            phone=contact.phone if contact else None,
            linkedin=model.linkedin_url,
        )
        made.append(pk)
        return SimpleNamespace(alumni_id=pk)

    monkeypatch.setattr(ic.alumni_service, "create_alumni", _create)
    return made


def _rows(*lines: str) -> list[dict]:
    rows, errors, _ = ic.parse_friends((HEAD + "\n".join(lines)).encode("utf-8"))
    assert errors == [] and [r["error"] for r in rows] == [None] * len(rows)
    return rows


async def _statuses(session, *lines: str) -> list[str]:
    report = await ic.evaluate_friends(session, _rows(*lines))
    return [r["status"] for r in report["rows"]]


# --- The plain filter ----------------------------------------------------------


@pytest.mark.parametrize("surname", SURNAMES)
def test_a_surname_finds_itself(surname):
    stored = [(1, "Other"), (2, surname), (3, None)]
    assert friend_identity.ids_sharing_a_surname(stored, [surname]) == [2]


@pytest.mark.parametrize("surname", ["O", "Md"])
def test_a_surname_with_no_match_key_still_finds_itself(surname):
    assert attendee_match.surname_keys(surname) == set()
    assert friend_identity.ids_sharing_a_surname([(1, "Other"), (2, surname)], [surname]) == [2]


def test_blank_surnames_match_nobody():
    assert friend_identity.ids_sharing_a_surname([(1, None), (2, "")], [None, " "]) == []


# --- Conference Friends import ---------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("surname", SURNAMES)
@pytest.mark.parametrize(
    "contact",
    ["pat@example.org,,", ",801-555-0100,", ",,https://www.linkedin.com/in/pat-example"],
)
async def test_reimporting_the_same_row_creates_nobody(session, created, surname, contact):
    line = f"Pat,{surname},{contact},{CONF}"
    first = await ic.commit_friends(session, _rows(line))
    assert (first["created"], first["linked"]) == (1, 0)
    again = await ic.commit_friends(session, _rows(line))
    assert (again["created"], again["linked"]) == (0, 1)
    assert again["items"][0]["alumni_id"] == created[0]
    assert len(created) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("stored", "typed"),
    [
        ("Nuñez", "Nunez"),
        ("Nunez", "Nuñez"),
        ("O'Brien", "O’Brien"),
        ("O'Brien", "OBrien"),
        ("OBRIEN", "O'Brien"),
        ("Smith-Jones", "Smith Jones"),
        ("St. John", "St John"),
        ("Smith Jr.", "Smith JR"),
    ],
)
async def test_spelling_variants_are_the_same_person(session, stored, typed):
    session.friend(stored, email="pat@example.org")
    assert await _statuses(session, f"Pat,{typed},pat@example.org,,,{CONF}") == ["existing_friend"]


@pytest.mark.anyio
@pytest.mark.parametrize("surname", SURNAMES)
async def test_same_surname_different_person_does_not_match(session, surname):
    session.friend(surname, email="pat@example.org", phone="801-555-0100")
    assert await _statuses(
        session,
        f"Pat,{surname},other@example.org,801-555-0199,,{CONF}",  # name only
        f"Robin,{surname},pat@example.org,801-555-0100,,{CONF}",  # surname + contact only
    ) == ["new_friend", "new_friend"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("stored", "typed"), [("Smith-Jones", "Smith"), ("Smith Jr.", "Smith"), ("Smith", "Smith Jr.")]
)
async def test_a_partly_shared_surname_is_fetched_but_is_not_a_match(session, stored, typed):
    """The fetch is wide; the identity rule still needs the FULL name."""
    pk = session.friend(stored, phone="801-555-0100")
    assert [c["alumni_id"] for c in await ic.load_friend_candidates(session, [typed])] == [pk]
    assert await _statuses(session, f"Pat,{typed},,801-555-0100,,{CONF}") == ["new_friend"]


@pytest.mark.anyio
@pytest.mark.parametrize("surname", SURNAMES)
async def test_archived_friends_and_alumni_are_never_candidates(session, surname):
    session.friend(surname, phone="801-555-0100", archived=True)
    session.friend(surname, phone="801-555-0100", is_alumni=True)
    assert await ic.load_friend_candidates(session, [surname]) == []
    assert await _statuses(session, f"Pat,{surname},,801-555-0100,,{CONF}") == ["new_friend"]


@pytest.mark.anyio
async def test_spelling_variants_in_one_file_create_one_friend(session, created):
    result = await ic.commit_friends(
        session,
        _rows(
            f"Pat,Nuñez,pat@example.org,,,{CONF}",
            f"Pat,Nunez,pat@example.org,,,{CONF}",
            f"Robin,O'Brien,,801-555-0100,,{CONF}",
            f"Robin,OBrien,,801-555-0100,,{CONF}",
        ),
    )
    assert (result["created"], result["duplicates"]) == (2, 2)
    assert len(created) == 2


@pytest.mark.anyio
async def test_no_match_is_lost_across_id_chunks(session, monkeypatch):
    monkeypatch.setattr(friend_identity, "_ID_CHUNK", 2)
    ids = [session.friend("O'Brien", email=f"p{i}@example.org") for i in range(5)]
    found = await ic.load_friend_candidates(session, ["O'Brien"])
    assert [c["alumni_id"] for c in found] == ids


# --- Attendee wizard's friends leg (name + employer, no email) -------------------


def _wizard_row(surname, company="Example Capital"):
    return {"first_name": "Pat", "last_name": surname, "company": company, "emails": []}


@pytest.mark.anyio
@pytest.mark.parametrize("surname", SURNAMES)
async def test_wizard_reuses_the_friend_with_that_name_and_employer(session, surname):
    pk = session.friend(surname, employer="Example Capital")
    rows = [_wizard_row(surname), _wizard_row(surname, "Another Firm")]
    index = await friend_identity.build_friend_index(session, 7, rows)
    same, other = (index.decide(r) for r in rows)
    assert (same.kind, same.alumni_id) == ("reuse", pk)
    assert other.kind == "create"


@pytest.mark.anyio
@pytest.mark.parametrize("surname", SURNAMES)
async def test_wizard_never_reuses_an_archived_friend(session, surname):
    session.friend(surname, employer="Example Capital", archived=True)
    index = await friend_identity.build_friend_index(session, 7, [_wizard_row(surname)])
    assert index.decide(_wizard_row(surname)).kind == "create"
