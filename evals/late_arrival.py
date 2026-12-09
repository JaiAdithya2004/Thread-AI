"""Late-arrival benchmark: does the memory keep the right fact current when data
is synced out of order?

Every chain in evals/corpus.yaml is a sequence of versions of one fact ("the Pro
plan costs $20", then "$29", then "$35"). Each version is given a source date,
one per fortnight, so the true latest version is known. The versions are then fed
through the real save path (embedding, candidate search, LLM judge, apply) in
three arrival orders:

    in_order    oldest first            (the easy case, what a live feed looks like)
    reversed    newest first            (worst case: a backfill delivers history last)
    shuffled    fixed random order      (a mix, seeded so runs are comparable)

and in two arms with the same judge and the same data:

    ignore_dates   the source date is not given to reconciliation, so every
                   arriving fact is taken to be the latest (the previous behaviour)
    use_dates      the source date is given (the current behaviour)

A chain is correct when its latest version ends up valid and every earlier
version ends up replaced. The headline failure is "latest retired": the newest
fact thrown away because an older one arrived after it.

Local database only (it deletes and recreates ws_bench_late_* workspaces).

    DATABASE_URL=postgresql://postgres:local@localhost:5433/thread \
        python -m evals.late_arrival [--runs 1]
"""
import argparse
import datetime
import hashlib
import json
import os
import random
import sys
from pathlib import Path
from urllib.parse import urlparse

import yaml

from evals import bench

ORDERS = ("in_order", "reversed", "shuffled")
ARMS = ("ignore_dates", "use_dates")
BASE = datetime.datetime(2026, 3, 1, 12, 0, tzinfo=datetime.timezone.utc)


def source_date(chain_idx: int, version_idx: int) -> datetime.datetime:
    # a fortnight apart within a chain, offset per chain so dates are not all equal
    return BASE + datetime.timedelta(days=14 * version_idx, hours=chain_idx)


def arrival(n: int, order: str, rng: random.Random) -> list:
    idx = list(range(n))
    if order == "reversed":
        idx.reverse()
    elif order == "shuffled":
        rng.shuffle(idx)
        if idx == sorted(idx) and n > 1:          # a shuffle that did nothing tests nothing
            idx.reverse()
    return idx


def reset(conn, ws):
    cur = conn.cursor()
    for table in ("fact_edges", "facts", "episodes"):
        cur.execute(f"DELETE FROM {table} WHERE workspace_id=%s", (ws,))
    conn.commit()
    cur.close()


def run_one(conn, corpus, base_embs, chain_embs, order: str, arm: str, seed: int) -> dict:
    from brain.core import db, extract
    ws = f"ws_bench_late_{order}_{arm}"
    reset(conn, ws)
    clock = bench.Clock()
    for f, e in zip(corpus["facts"], base_embs):
        bench.put_fact(conn, ws, f["key"], f["subject"], f["summary"], e, clock)

    rng = random.Random(seed)
    for ci, c in enumerate(corpus["chains"]):
        for vi in arrival(len(c["versions"]), order, rng):
            v = c["versions"][vi]
            when = source_date(ci, vi)
            ep_id = db.save_episode(conn, ws, {
                "source": "bench", "external_id": f"{c['id']}.{vi}", "title": c["id"],
                "body": v["text"], "occurred_at": when.isoformat(), "team_id": bench.TEAM,
                "acl": "everyone", "extracted": 1,
            }, content_hash=hashlib.sha256(f"{ws}:{v['text']}".encode()).hexdigest())
            ep = {"id": ep_id, "team_id": bench.TEAM, "acl": "everyone", "source": "bench"}
            if arm == "use_dates":
                ep["occurred_at"] = when
            fact = {"subject": v["subject"], "predicate": "states", "object": v["value"],
                    "summary": v["text"], "confidence": 0.9, "source_kind": "llm"}
            if extract._reconcile_into(conn, ws, fact, chain_embs[v["text"]], ep):
                extract._save(conn, ws, fact, ep, chain_embs[v["text"]])

    cur = conn.cursor()
    cur.execute("SELECT summary, invalidated_at FROM facts WHERE workspace_id=%s", (ws,))
    by_sum = {r["summary"]: r for r in cur.fetchall()}
    cur.close()

    chains_ok = latest_ok = latest_retired = stale_current = ver_ok = ver_n = stored = 0
    wrong = []
    for c in corpus["chains"]:
        vs = c["versions"]
        rows = [by_sum.get(v["text"]) for v in vs]
        stored += sum(r is not None for r in rows)
        good_all = True
        for i, r in enumerate(rows):
            want_valid = i == len(vs) - 1
            ver_n += 1
            good = r is not None and (r["invalidated_at"] is None) == want_valid
            ver_ok += good
            good_all &= good
        last = rows[-1]
        latest_ok += last is not None and last["invalidated_at"] is None
        latest_retired += last is not None and last["invalidated_at"] is not None
        stale_current += any(r is not None and r["invalidated_at"] is None for r in rows[:-1])
        chains_ok += good_all
        if not good_all:
            wrong.append(c["id"])
    base_hit = sum(1 for f in corpus["facts"]
                   if by_sum.get(f["summary"], {}).get("invalidated_at") is not None)
    n_ch, n_ver = len(corpus["chains"]), sum(len(c["versions"]) for c in corpus["chains"])
    return {
        "chains_fully_correct": bench.prop(chains_ok, n_ch),
        "latest_version_current": bench.prop(latest_ok, n_ch),
        "latest_version_retired": bench.prop(latest_retired, n_ch),
        "chains_with_a_stale_version_still_current": bench.prop(stale_current, n_ch),
        "version_status_correct": bench.prop(ver_ok, ver_n),
        "versions_stored": bench.prop(stored, n_ver),
        "base_facts_wrongly_invalidated": base_hit,
        "wrong_chains": wrong,
    }


PACE_S = float(os.getenv("LATE_PACE_S", "6.5"))   # keeps a free-tier model under its per-minute cap


def guarded_judge(real):
    """Wrap the LLM judge so a run is only ever scored on real verdicts.

    Calls are spaced out to stay under the provider's rate limit. If the judge
    returns nothing (rate limited, circuit open), wait out the window and retry;
    after three failures the run aborts, because scoring "no verdict" as
    "unrelated" would produce confident-looking nonsense."""
    import time
    state = {"t": 0.0, "calls": 0, "retries": 0}

    def judge(*a, **k):
        for attempt in range(4):
            wait = PACE_S - (time.time() - state["t"])
            if wait > 0:
                time.sleep(wait)
            out = real(*a, **k)
            state["t"] = time.time()
            if out is not None:
                state["calls"] += 1
                return out
            state["retries"] += 1
            print(f"  judge returned nothing (attempt {attempt + 1}/4); waiting 70s", flush=True)
            time.sleep(70)
        raise RuntimeError("LLM judge unavailable after retries; run is INVALID, not scored")
    return judge, state


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--out", default=str(Path(__file__).with_name("late_arrival_results.json")))
    args = ap.parse_args()

    from dotenv import load_dotenv
    load_dotenv()
    host = urlparse(os.getenv("DATABASE_URL", "")).hostname or ""
    if host not in ("localhost", "127.0.0.1", "::1"):
        print(f"Refusing to run: DATABASE_URL host is {host!r}; use a local database.", file=sys.stderr)
        return 1

    from brain import config
    from brain.core import db, embed
    corpus = yaml.safe_load(bench.CORPUS_PATH.read_text(encoding="utf-8"))
    conn = db.connect()
    db.migrate(conn)

    res = {"meta": {"date": datetime.datetime.utcnow().strftime("%Y-%m-%d"), "git": bench.git_rev(),
                    "judge_model": config.EXTRACT_MODEL, "embed_model": config.EMBED_MODEL,
                    "chains": len(corpus["chains"]),
                    "versions": sum(len(c["versions"]) for c in corpus["chains"]),
                    "base_facts": len(corpus["facts"]), "runs": args.runs},
           "runs": []}
    from unittest import mock
    from brain.core import reconcile
    judge, jstate = guarded_judge(reconcile.judge)
    with bench.embedding_guard(), mock.patch.object(reconcile, "judge", side_effect=judge):
        base_embs = embed.embed_batch([f["summary"] for f in corpus["facts"]])
        texts = [v["text"] for c in corpus["chains"] for v in c["versions"]]
        chain_embs = dict(zip(texts, embed.embed_batch(texts)))
        for r in range(args.runs):
            one = {}
            for order in ORDERS:
                for arm in ARMS:
                    one[f"{order}/{arm}"] = run_one(conn, corpus, base_embs, chain_embs, order, arm, 7 + r)
                    m = one[f"{order}/{arm}"]
                    print(f"run {r + 1} {order:9s} {arm:12s} chains correct "
                          f"{m['chains_fully_correct']['k']}/{m['chains_fully_correct']['n']}  "
                          f"latest retired {m['latest_version_retired']['k']}  "
                          f"stale left current {m['chains_with_a_stale_version_still_current']['k']}",
                          flush=True)
            res["runs"].append(one)
    res["meta"]["judge_calls"] = jstate["calls"]
    res["meta"]["judge_retries"] = jstate["retries"]
    Path(args.out).write_text(json.dumps(res, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\njudge calls {jstate['calls']}, retries {jstate['retries']}\nwrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
