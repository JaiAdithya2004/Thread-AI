"""Score retrieval on YOUR OWN connected data, from questions you write yourself.

The other tools in evals/ cannot touch a person's private connector data (it is
never exported for labelling), and the synthetic benchmark says little about a real
inbox. This one runs on your machine, against your own workspace, as you:

    1. Open the app, press F12, and run  fetch('/api/me',{headers:{Authorization:
       'Bearer '+(await Clerk.session.getToken())}}).then(r=>r.json()).then(console.log)
       to read your `user_id` and `workspace_id`.
    2. Copy evals/personal_questions.example.yaml to evals/personal_questions.yaml
       (git-ignored) and write 30-50 questions you KNOW the answer to.
       For each, list `expect_any`: words or phrases that appear in the right fact.
    3. python -m evals.personal_eval --ws WORKSPACE --user USER_ID

It makes no model calls beyond embedding each question, so it costs almost nothing.
Nothing is written to the database and nothing leaves your machine except those
embeddings. Output can include fact text, so do not paste it publicly.
"""
import argparse
import json
import sys
from pathlib import Path

import yaml

from evals.bench import K, prop

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

DEFAULT_QUESTIONS = Path(__file__).parent / "personal_questions.yaml"


def fact_text(f: dict) -> str:
    return " ".join(str(f.get(k) or "") for k in ("summary", "body", "claim", "subject")).lower()


def first_hit_rank(facts: list, expect_any: list):
    """1-based rank of the first fact containing any expected phrase, else None."""
    needles = [str(e).lower() for e in expect_any if str(e).strip()]
    for i, f in enumerate(facts, 1):
        t = fact_text(f)
        if any(n in t for n in needles):
            return i
    return None


def score(entries: list, retrieve_fn, k: int = K) -> dict:
    rows, hits, rr, skipped = [], 0, [], 0
    for e in entries:
        if not e.get("answerable", True):
            skipped += 1          # abstention needs an answer model; not scored here
            continue
        expect = e.get("expect_any") or []
        if not expect:
            skipped += 1
            continue
        facts = retrieve_fn(e["question"])
        rank = first_hit_rank(facts[:k], expect)
        hits += rank is not None
        rr.append(1.0 / rank if rank else 0.0)
        rows.append({
            "question": e["question"],
            "hit": rank is not None,
            "rank": rank,
            "top": [(f.get("summary") or "")[:110] for f in facts[:3]],
        })
    n = len(rows)
    return {
        "k": k,
        "scored": n,
        "skipped": skipped,
        "hit_at_k": prop(hits, n),
        "mrr": round(sum(rr) / n, 4) if n else None,
        "rows": rows,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ws", required=True, help="your workspace_id (from /api/me)")
    ap.add_argument("--user", required=True, help="your user_id (from /api/me)")
    ap.add_argument("--questions", default=str(DEFAULT_QUESTIONS))
    ap.add_argument("--k", type=int, default=K)
    ap.add_argument("--out", help="write full results as JSON")
    a = ap.parse_args(argv)

    path = Path(a.questions)
    if not path.exists():
        print(f"No questions file at {path}. Copy personal_questions.example.yaml first.", file=sys.stderr)
        return 2
    entries = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("questions", [])

    from evals.real_eval import _connect
    from brain.core import retrieve
    conn = _connect(a.ws)

    def retrieve_fn(question):
        return retrieve.run(conn, a.ws, question, [a.user, "everyone"], a.user, "eval",
                            cross_team=True, top=max(a.k, 8))

    res = score(entries, retrieve_fn, a.k)
    print(f"\nScored {res['scored']} questions (skipped {res['skipped']}).")
    hit = res["hit_at_k"]
    if hit["n"]:
        lo, hi = hit["ci95"]
        print(f"Hit@{a.k}: {hit['k']}/{hit['n']} = {hit['value']:.0%}  (95% interval {lo:.0%}-{hi:.0%})   MRR {res['mrr']}")
    misses = [r for r in res["rows"] if not r["hit"]]
    if misses:
        print(f"\nMissed ({len(misses)}):")
        for r in misses:
            print(f"  - {r['question']}")
            for t in r["top"]:
                print(f"       got: {t}")
    if a.out:
        Path(a.out).write_text(json.dumps(res, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"\nFull results: {a.out}")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
