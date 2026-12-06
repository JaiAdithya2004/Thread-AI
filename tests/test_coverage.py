"""Coverage status: one honest word per app."""
import pytest
from brain.core.db_pg import coverage_status, record_coverage, get_coverage


@pytest.mark.parametrize("row,expected", [
    ({"stored": 31, "exhausted": True, "pending": 0}, "complete"),
    ({"stored": 31, "exhausted": True, "pending": 5}, "processing"),
    ({"stored": 100, "exhausted": False, "pending": 0}, "partial"),     # stopped by the page cap
    ({"stored": 10, "exhausted": True, "errors": "boom"}, "partial"),
    ({"stored": 0, "errors": "boom"}, "failed"),
    ({"stored": 12, "exhausted": None, "pending": 0}, "unverified"),    # app gives no end signal
    ({}, "unverified"),
])
def test_status_words(row, expected):
    assert coverage_status(row) == expected


def test_a_failed_page_is_never_reported_complete():
    assert coverage_status({"stored": 25, "exhausted": True, "errors": "x"}) != "complete"


def test_record_and_read_back_roundtrip():
    from brain.core import db
    conn = db.connect()
    db.migrate(conn)
    ws, user = "ws_covtest", "user_covtest"
    try:
        record_coverage(conn, ws, user, "gmail",
                        {"fetched": 31, "kept": 31, "pages": 2, "exhausted": True}, new_items=31)
        row = next(r for r in get_coverage(conn, ws, user) if r["app"] == "gmail")
        assert (row["fetched"], row["pages"], row["exhausted"]) == (31, 2, True)
    finally:
        cur = conn.cursor()
        cur.execute("DELETE FROM sync_coverage WHERE workspace_id=%s", (ws,))
        conn.commit()
        conn.close()
