"""Measure the selective second pass on the same samples previously scored by Flash 1.3."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import requests

import bench_typed_decisions as bench


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--flash", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--threshold", type=float, default=0.8)
    p.add_argument("--workers", type=int, choices=[1, 2], default=2)
    p.add_argument("--scan-id", required=True)
    args = p.parse_args()
    candidates = {
        (r["group"], r["id"]): r
        for r in bench.jsonlines(args.flash)
        if r["batch_size"] == 8
    }
    groups = {
        "password": bench.password_set(),
        "challenge": bench.challenge_set(),
        "production-random": bench.production_set(
            args.scan_id, uniform_size=192
        ),
    }
    auth = Path(bench.jev.KEY_FILE).read_text().strip()
    cfg = SimpleNamespace(
        base="http://127.0.0.1:8095",
        model="qwen3.8-flash-next-sc117-iq3_xxs",
        profile="original",
        mode="chat",
    )
    local = threading.local()

    def verify(row):
        sid, gold, r = row
        if not hasattr(local, "session"):
            local.session = requests.Session()
            local.session.trust_env = False
            local.session.headers["Authorization"] = "Bearer " + auth
        ans, _ = bench.decide(local.session, cfg, r)
        return sid, ans

    summaries = {}
    with (
        args.out.open("x", encoding="utf8") as output,
        ThreadPoolExecutor(max_workers=args.workers) as pool,
    ):
        for g, rows in groups.items():
            if any((g, r[0]) not in candidates for r in rows):
                raise ValueError(f"Sample changed since first pass: {g}")
            queued = [
                row
                for row in rows
                if candidates[g, row[0]]["confidence"] < args.threshold
            ]
            start = time.perf_counter()
            decisions = dict(pool.map(verify, queued))
            second = time.perf_counter() - start
            first = sum(candidates[g, row[0]]["seconds"] for row in rows)
            for sid, gold, r in rows:
                initial = candidates[g, sid]
                record = dict(
                    group=g,
                    id=sid,
                    entity=r["pii_type"],
                    gold=gold,
                    answer=decisions.get(sid, initial["answer"]),
                    flash=initial["answer"],
                    fallback=sid in decisions,
                    confidence=initial["confidence"],
                )
                output.write(json.dumps(record) + "\n")
            output.flush()
            summaries[g] = dict(
                count=len(rows),
                fallback=len(queued),
                first_seconds=first,
                second_seconds=second,
                two_pass_seconds=first + second,
                threshold=args.threshold,
                workers=args.workers,
            )
            print(g, summaries[g], flush=True)
    args.out.with_suffix(".timing.json").write_text(
        json.dumps(summaries, indent=2) + "\n"
    )


if __name__ == "__main__":
    main()
