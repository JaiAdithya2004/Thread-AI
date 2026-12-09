"""Which fact is current depends on when the source was written, not when it was synced."""
import datetime
from unittest import mock

from brain.core import reconcile

UTC = datetime.timezone.utc


def _day(d):
    return datetime.datetime(2026, 11, d, 12, 0, tzinfo=UTC)


def _cand(cid, event_at, episode_id="ep-old"):
    return {"id": cid, "subject": "s", "summary": f"fact {cid}", "similarity": 0.9,
            "episode_id": episode_id, "event_at": event_at}


def _run(cands, verdicts, event_at):
    with mock.patch.object(reconcile, "find_related", return_value=cands), \
         mock.patch.object(reconcile, "judge", return_value=verdicts):
        return reconcile.reconcile(mock.MagicMock(), "ws", {"summary": "x"}, [1.0], "t",
                                   episode_id="ep-new", event_at=event_at)


def test_a_newer_source_replaces_an_older_fact():
    d = _run([_cand("old", _day(3))], {"old": "supersedes"}, _day(9))
    assert d.supersedes == ["old"] and not d.superseded_by


def test_a_late_synced_older_source_does_not_retire_the_newer_fact():
    d = _run([_cand("newer", _day(9))], {"newer": "supersedes"}, _day(3))
    assert not d.supersedes                       # the newer fact stays current
    assert d.superseded_by == [("newer", _day(9))]  # the new fact is stored as history


def test_mixed_neighbours_split_by_date():
    d = _run([_cand("older", _day(2)), _cand("newer", _day(9))],
             {"older": "supersedes", "newer": "supersedes"}, _day(5))
    assert d.supersedes == ["older"]
    assert [i for i, _ in d.superseded_by] == ["newer"]


def test_missing_dates_keep_the_old_behaviour():
    assert _run([_cand("a", None)], {"a": "supersedes"}, _day(5)).supersedes == ["a"]
    assert _run([_cand("a", _day(9))], {"a": "supersedes"}, None).supersedes == ["a"]


def test_same_instant_counts_as_an_update():
    assert _run([_cand("a", _day(5))], {"a": "supersedes"}, _day(5)).supersedes == ["a"]


def test_dates_given_as_strings_and_naive_datetimes_compare_correctly():
    older_str = "2026-11-03T12:00:00Z"
    d = _run([_cand("newer", "2026-11-09T12:00:00+00:00")], {"newer": "supersedes"}, older_str)
    assert d.superseded_by and not d.supersedes
    naive = datetime.datetime(2026, 11, 9, 12, 0)             # treated as UTC
    assert _run([_cand("old", _day(3))], {"old": "supersedes"}, naive).supersedes == ["old"]


def test_duplicates_and_conflicts_ignore_direction():
    d = _run([_cand("a", _day(9)), _cand("b", _day(9))], {"a": "duplicate", "b": "contradicts"}, _day(3))
    assert d.duplicate_of == "a" and d.in_tension == ["b"] and not d.superseded_by


def test_apply_retires_the_new_fact_as_of_the_newer_source():
    dec = reconcile.Decision(superseded_by=[("newer", _day(9))])
    with mock.patch.object(reconcile.db, "invalidate_fact") as inv, \
         mock.patch.object(reconcile.db, "add_edge") as edge:
        reconcile.apply(mock.MagicMock(), "ws", "new-fact", dec, "NOW")
    inv.assert_called_once()
    assert inv.call_args.args[2] == "new-fact"                       # the NEW fact is retired
    assert inv.call_args.args[3] == _day(9).isoformat()              # as of the newer source
    edge.assert_called_once_with(mock.ANY, "ws", "newer", "new-fact", "supersedes")


def test_judge_is_shown_source_dates_and_not_told_the_new_fact_is_latest():
    seen = {}

    def fake_chat(system, prompt, **kw):
        seen["prompt"] = prompt
        return {"verdicts": [{"id": "a", "relation": "supersedes"}]}

    with mock.patch.object(reconcile.llm, "chat_json", side_effect=fake_chat):
        reconcile.judge("new", [_cand("a", _day(9))], new_at=_day(3))
    p = seen["prompt"]
    assert "2026-11-03" in p and "2026-11-09" in p
    assert "most recent statement" not in p


def test_manual_facts_keep_the_original_prompt():
    seen = {}
    with mock.patch.object(reconcile.llm, "chat_json",
                           side_effect=lambda s, p, **k: seen.update(prompt=p) or {"verdicts": []}):
        reconcile.judge("new", [_cand("a", None)])
    assert "most recent statement" in seen["prompt"]


# ── the "model hinted a replacement" fallback must respect dates too ─────────

def _supersede_with(existing_at, new_at):
    from brain.core import extract
    conn = mock.MagicMock()
    conn.cursor.return_value.fetchone.return_value = {"id": "existing", "event_at": existing_at}
    with mock.patch.object(extract.db, "invalidate_fact") as inv, \
         mock.patch.object(extract.db, "add_edge") as edge:
        extract._supersede(conn, "ws", "subject", "new-fact", new_at)
    return inv, edge


def test_hinted_replacement_by_a_newer_source_retires_the_old_fact():
    inv, edge = _supersede_with(_day(3), _day(9))
    assert inv.call_args.args[2] == "existing"
    edge.assert_called_once_with(mock.ANY, "ws", "new-fact", "existing", "supersedes")


def test_hinted_replacement_by_an_older_source_retires_the_new_fact_instead():
    inv, edge = _supersede_with(_day(9), _day(3))
    assert inv.call_args.args[2] == "new-fact"
    assert inv.call_args.args[3] == _day(9).isoformat()
    edge.assert_called_once_with(mock.ANY, "ws", "existing", "new-fact", "supersedes")


def test_hinted_replacement_without_dates_behaves_as_before():
    inv, edge = _supersede_with(None, None)
    assert inv.call_args.args[2] == "existing"
