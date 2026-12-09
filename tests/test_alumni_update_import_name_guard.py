"""Offline tests for the update-import wrong-ID name guard (api#734), no database.

A spreadsheet row with the wrong Net ID silently overwrote a different alum's
record with another person's name and details, because update mode matches on
BYU ID / Net ID alone. Jake's call (2026-12-09): the preview flags a matched row
whose name clearly belongs to someone else, and the commit SKIPS it unless the
operator ticks "Apply anyway" for that row (sent as ``apply_anyway_rows``).

The rule itself lives in ``import_csv.names_clearly_differ``; these cover the
rule, the preview flag and count, the server-enforced skip, the override, and
that create-mode (insert) rows are untouched.
"""

import asyncio
import uuid

import pytest

from app.models.alumni import Alumni
from app.services import import_csv
from tests.test_alumni_import import FakeSession, _csv_bytes, _row_values
from tests.test_alumni_update_import import FakeUpdateSession


def _run(coro):
    return asyncio.run(coro)


def _session(first="Jane", last="Doe", byu_id="123456789"):
    alumnus = Alumni(
        alumni_id=1,
        byu_id=byu_id,
        first_name=first,
        last_name=last,
        graduation_year=2018,
        archived=False,
    )
    index = [(1, byu_id, None, first, last, 2018, False)]
    return FakeUpdateSession(index_rows=index, alumni={1: alumnus}), alumnus


def _rows(*row_values):
    rows, errors = import_csv.parse_and_map(_csv_bytes(*row_values))
    assert errors == []
    return rows


# --- The rule ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("file_first", "file_last", "db_first", "db_last", "flagged"),
    [
        # Same person, spelled the same or differently only in noise.
        ("Jane", "Doe", "Jane", "Doe", False),
        ("  JANE ", "doe", "Jane", "Doe", False),
        ("José", "Núñez-O'Brien", "Jose", "nunez obrien", False),
        # Nickname / preferred name: last names match.
        ("Bill", "Smith", "William", "Smith", False),
        # Married-name change: first names match.
        ("Jane", "Smith", "Jane", "Doe", False),
        # No name in the file at all, or no last name: nothing to compare.
        (None, None, "Jane", "Doe", False),
        ("Bob", None, "Jane", "Doe", False),
        # Both differ -> someone else.
        ("Bob", "Jones", "Jane", "Doe", True),
        # Last differs and the file has no first name -> flagged.
        (None, "Jones", "Jane", "Doe", True),
        # Stored last name blank: differs from a filled one; first decides.
        ("Bob", "Jones", "Jane", None, True),
        ("Jane", "Jones", "Jane", None, False),
    ],
)
def test_names_clearly_differ_rule(file_first, file_last, db_first, db_last, flagged):
    assert (
        import_csv.names_clearly_differ(file_first, file_last, db_first, db_last)
        is flagged
    )


def test_parse_row_numbers_ignores_junk():
    assert import_csv.parse_row_numbers("2, 5,x,,-3\n7") == {2, 5, 7}
    assert import_csv.parse_row_numbers(None) == set()
    assert import_csv.parse_row_numbers("") == set()


# --- Preview -----------------------------------------------------------------


def test_preview_flags_a_name_mismatch_with_both_names():
    session, _ = _session()
    rows = _rows(_row_values(byu_id="123456789", first_name="Bob", last_name="Jones"))

    preview = _run(import_csv.evaluate_update(session, rows))

    row = preview["rows"][0]
    assert row["status"] == "update"
    assert row["name_mismatch"] == {
        "file_name": "Bob Jones",
        "database_name": "Jane Doe",
    }
    assert preview["summary"]["name_mismatches"] == 1


def test_preview_does_not_flag_matching_or_nickname_rows():
    session, _ = _session(first="William", last="Smith")
    rows = _rows(
        # Exact match, different case.
        _row_values(byu_id="123456789", first_name="william", last_name="SMITH"),
        # Nickname.
        _row_values(byu_id="123456789", first_name="Bill", last_name="Smith"),
        # No name in the file at all.
        _row_values(byu_id="123456789", current_employer="New Co"),
    )

    preview = _run(import_csv.evaluate_update(session, rows))

    assert [r["name_mismatch"] for r in preview["rows"]] == [None, None, None]
    assert preview["summary"]["name_mismatches"] == 0


def test_unmatched_row_is_never_name_flagged():
    session, _ = _session()
    rows = _rows(_row_values(byu_id="999999999", first_name="Bob", last_name="Jones"))

    preview = _run(import_csv.evaluate_update(session, rows))

    assert preview["rows"][0]["status"] == "unmatched"
    assert preview["rows"][0]["name_mismatch"] is None


# --- Commit: skipped unless overridden ----------------------------------------


def test_commit_skips_a_mismatched_row_and_leaves_the_record_alone():
    session, alumnus = _session()
    rows = _rows(
        _row_values(
            byu_id="123456789",
            first_name="Bob",
            last_name="Jones",
            personal_email="bob@dev.example",
        )
    )

    result = _run(import_csv.commit_update(session, rows))

    assert result["updated"] == 0
    assert result["skipped_name_mismatch"] == 1
    assert result["updated_ids"] == []
    assert result["results"][0]["status"] == "skipped_name_mismatch"
    assert "Bob Jones" in result["results"][0]["message"]
    assert "Jane Doe" in result["results"][0]["message"]
    assert alumnus.first_name == "Jane"
    assert alumnus.last_name == "Doe"
    assert session.committed == 0


def test_override_applies_only_the_ticked_row():
    # Two alumni, both rows mismatched; only row 2 is ticked "Apply anyway".
    one = Alumni(alumni_id=1, byu_id="111111111", first_name="Jane", last_name="Doe",
                 archived=False)
    two = Alumni(alumni_id=2, byu_id="222222222", first_name="John", last_name="Roe",
                 archived=False)
    session = FakeUpdateSession(
        index_rows=[
            (1, "111111111", None, "Jane", "Doe", 2018, False),
            (2, "222222222", None, "John", "Roe", 2019, False),
        ],
        alumni={1: one, 2: two},
    )
    rows = _rows(
        _row_values(byu_id="111111111", first_name="Bob", last_name="Jones"),
        _row_values(byu_id="222222222", first_name="Sam", last_name="Lee"),
    )

    result = _run(import_csv.commit_update(session, rows, apply_anyway_rows={2}))

    assert result["updated"] == 1
    assert result["updated_ids"] == [1]
    assert result["skipped_name_mismatch"] == 1
    assert {r["row"]: r["status"] for r in result["results"]} == {
        2: "updated",
        3: "skipped_name_mismatch",
    }
    assert (one.first_name, one.last_name) == ("Bob", "Jones")
    assert (two.first_name, two.last_name) == ("John", "Roe")


def test_matching_name_row_is_applied_without_an_override():
    session, alumnus = _session(first="William", last="Smith")
    rows = _rows(
        _row_values(
            byu_id="123456789",
            first_name="Bill",
            last_name="Smith",
            personal_email="bill@dev.example",
        )
    )

    result = _run(import_csv.commit_update(session, rows))

    assert result["updated"] == 1
    assert result["skipped_name_mismatch"] == 0
    assert alumnus.first_name == "Bill"


# --- Insert (create-mode) rows are unaffected ----------------------------------


def test_create_import_rows_are_unaffected():
    rows = _rows(
        _row_values(
            byu_id="123456789",
            first_name="Jane",
            last_name="Doe",
            graduation_year="2018",
        )
    )
    report = _run(import_csv.evaluate(FakeSession(), rows))
    assert report["rows"][0]["status"] == "importable"
    assert "name_mismatch" not in report["rows"][0]

    result = _run(import_csv.commit_import(FakeSession(), rows))
    assert result["imported"] == 1
    assert "skipped_name_mismatch" not in result


# --- Route: the response model carries the fields; the form field overrides ---


def _client_call(session, path, csv, data=None):
    from fastapi.testclient import TestClient

    from app.api.dependencies.auth import get_current_db_user
    from app.core.database import get_session
    from app.main import app
    from app.schemas.auth import UserContext

    async def _override():
        yield session

    app.dependency_overrides[get_session] = _override
    app.dependency_overrides[get_current_db_user] = lambda: UserContext(
        user_id=1,
        auth_user_id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        roles=["full_access"],
    )
    try:
        with TestClient(app, raise_server_exceptions=False) as c:
            return c.post(
                path, files={"file": ("cohort.csv", csv, "text/csv")}, data=data
            )
    finally:
        # Pop only what this helper set: conftest installs a permission-config
        # override that later route calls still need.
        app.dependency_overrides.pop(get_session, None)
        app.dependency_overrides.pop(get_current_db_user, None)


def test_route_preview_exposes_name_mismatch():
    session, _ = _session()
    csv = _csv_bytes(_row_values(byu_id="123456789", first_name="Bob", last_name="Jones"))

    resp = _client_call(session, "/alumni/import/update/preview", csv)

    assert resp.status_code == 200
    body = resp.json()
    assert body["summary"]["name_mismatches"] == 1
    assert body["rows"][0]["name_mismatch"] == {
        "file_name": "Bob Jones",
        "database_name": "Jane Doe",
    }


def test_route_commit_skips_without_override_and_applies_with_it():
    csv = _csv_bytes(_row_values(byu_id="123456789", first_name="Bob", last_name="Jones"))

    session, alumnus = _session()
    resp = _client_call(session, "/alumni/import/update", csv)
    assert resp.status_code == 200
    assert resp.json()["skipped_name_mismatch"] == 1
    assert resp.json()["updated"] == 0
    assert alumnus.last_name == "Doe"

    session, alumnus = _session()
    resp = _client_call(
        session, "/alumni/import/update", csv, data={"apply_anyway_rows": "2"}
    )
    assert resp.status_code == 200
    assert resp.json()["updated"] == 1
    assert resp.json()["skipped_name_mismatch"] == 0
    assert alumnus.last_name == "Jones"
