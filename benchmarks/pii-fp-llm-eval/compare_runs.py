#!/usr/bin/env python3
"""Compare two fp_judge journals over the findings they share.

Intended use: judge one deterministic sample twice — once per model/quant — and
decide whether the cheaper configuration can replace the expensive one.

    python compare_runs.py out\\sample-q8.jsonl out\\sample-q4.jsonl

Reports overall agreement, a 2x2 confusion table, per-type disagreement, the
incoherence rate of each run, and the concrete disagreeing findings so they can
be adjudicated by hand.
"""
from __future__ import annotations

import argparse
import collections
import json
from pathlib import Path


def load(path: Path) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        out[r["finding_id"]] = r          # last verdict wins on re-judge
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Compare two fp_judge journals")
    ap.add_argument("run_a")
    ap.add_argument("run_b")
    ap.add_argument("--show", type=int, default=15, help="max disagreements to list")
    args = ap.parse_args()

    a, b = load(Path(args.run_a)), load(Path(args.run_b))
    shared = sorted(set(a) & set(b))
    print(f"A = {args.run_a}  ({len(a)} verdicts)")
    print(f"B = {args.run_b}  ({len(b)} verdicts)")
    print(f"communs : {len(shared)}"
          f"   [A seul: {len(set(a) - set(b))}, B seul: {len(set(b) - set(a))}]")
    if not shared:
        print("\nAucun finding commun — les deux passes n'ont pas jugé le même échantillon.")
        return 1

    agree = [k for k in shared if a[k]["is_false_positive"] == b[k]["is_false_positive"]]
    print(f"\nAccord binaire FP/TP : {len(agree)}/{len(shared)} "
          f"({len(agree) / len(shared):.1%})")

    cm = collections.Counter(
        (a[k]["is_false_positive"], b[k]["is_false_positive"]) for k in shared)
    lbl = {True: "FP", False: "TP"}
    print("\n            B=FP   B=TP")
    for av in (True, False):
        print(f"   A={lbl[av]}    {cm[(av, True)]:5d}  {cm[(av, False)]:5d}")

    # A run that contradicts itself is not trustworthy regardless of agreement.
    for name, run in (("A", a), ("B", b)):
        inc = sum(1 for k in shared if run[k].get("incoherent"))
        print(f"   incohérents {name} : {inc}/{len(shared)} ({inc / len(shared):.1%})")

    motif_agree = sum(1 for k in shared
                      if a[k].get("motif_rejet") == b[k].get("motif_rejet"))
    print(f"   accord sur le motif : {motif_agree}/{len(shared)} "
          f"({motif_agree / len(shared):.1%})")

    dis = [k for k in shared if a[k]["is_false_positive"] != b[k]["is_false_positive"]]
    if dis:
        print(f"\nDésaccords par type :")
        for t, n in collections.Counter(a[k]["pii_type"] for k in dis).most_common():
            tot = sum(1 for k in shared if a[k]["pii_type"] == t)
            print(f"   {t:<22} {n:3d}/{tot:<4d} ({n / tot:5.1%})")

        print(f"\nDétail (max {args.show}) — à arbitrer à la main :")
        for k in dis[:args.show]:
            ra, rb = a[k], b[k]
            print(f"\n   [{ra['pii_type']}] {ra['value'][:60]!r}")
            print(f"      page={str(ra.get('page_title'))[:40]!r}")
            print(f"      A: {lbl[ra['is_false_positive']]:<3} {ra.get('motif_rejet')}")
            print(f"      B: {lbl[rb['is_false_positive']]:<3} {rb.get('motif_rejet')}")
    else:
        print("\nAucun désaccord binaire.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
