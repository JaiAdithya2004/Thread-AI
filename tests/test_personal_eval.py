from evals import personal_eval as pe


def _facts(*summaries):
    return [{"summary": s} for s in summaries]


def test_first_hit_rank_matches_any_phrase_case_insensitively():
    facts = _facts("Lunch menu", "Pricing decision: Pro plan is $49", "Other")
    assert pe.first_hit_rank(facts, ["PRICING"]) == 2
    assert pe.first_hit_rank(facts, ["nothing here"]) is None
    assert pe.first_hit_rank(facts, ["", "  "]) is None


def test_score_counts_hits_skips_unanswerable_and_unlabelled():
    entries = [
        {"question": "q1", "expect_any": ["alpha"]},
        {"question": "q2", "expect_any": ["beta"]},
        {"question": "q3", "answerable": False},
        {"question": "q4"},                      # no expectation: cannot be scored
    ]
    data = {"q1": _facts("alpha fact"), "q2": _facts("x", "y", "z")}
    res = pe.score(entries, lambda q: data[q], k=5)
    assert res["scored"] == 2 and res["skipped"] == 2
    assert res["hit_at_k"]["k"] == 1 and res["hit_at_k"]["n"] == 2
    assert res["mrr"] == 0.5
    assert [r["hit"] for r in res["rows"]] == [True, False]


def test_only_the_top_k_facts_count():
    facts = _facts("a", "b", "c", "d", "e", "target")
    res = pe.score([{"question": "q", "expect_any": ["target"]}], lambda q: facts, k=5)
    assert res["hit_at_k"]["k"] == 0
