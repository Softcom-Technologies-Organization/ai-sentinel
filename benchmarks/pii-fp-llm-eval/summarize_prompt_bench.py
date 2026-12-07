#!/usr/bin/env python3
"""Aggregate the password-prompt benchmark runs into report-ready tables.

Reads every ``out/prompt-bench/<arm><tag>.jsonl`` produced by
``password_prompt_bench.py``, groups the replicates of one arm together
(``A4_fewshot.jsonl``, ``A4_fewshot-rep2.jsonl``, … are the same arm) and prints:

1. the main table, mean over replicates with the min-max spread — the spread is
   the honest resolution of the benchmark: llama.cpp at temperature 0 is not
   bit-reproducible under concurrent batching, so two runs of the same arm do
   differ by a few items;
2. the per-family catch rate;
3. the projection onto the whole PASSWORD population of the scan, weighted by
   how many times each labelled span actually occurs.

    python summarize_prompt_bench.py --corpus-total 850
"""
from __future__ import annotations

import argparse
import collections
import json
import math
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load_labels(path: Path) -> dict[int, dict]:
    return {json.loads(l)["idx"]: json.loads(l)
            for l in path.read_text(encoding="utf-8").splitlines() if l}


def rates(rows: list[dict], labels: dict[int, dict], weighted: bool = False,
          skip_ambiguous: bool = False) -> dict:
    tp = fn = fp = tn = 0
    for r in rows:
        lab = labels[r["idx"]]
        if skip_ambiguous and lab["ambiguous"]:
            continue
        if r.get("error"):
            continue
        w = lab["occurrences"] if weighted else 1
        pred_fp = not r["contains_real_credential"]
        if lab["gold"] == "fp":
            tp += w if pred_fp else 0
            fn += 0 if pred_fp else w
        else:
            fp += w if pred_fp else 0
            tn += 0 if pred_fp else w
    n = tp + fn + fp + tn
    fp_recall = tp / (tp + fn) if tp + fn else 0.0
    real_ret = tn / (tn + fp) if tn + fp else 0.0
    denom = math.sqrt((tp + fp) * (tp + fn) * (tn + fp) * (tn + fn)) or 1.0
    return {"fp_recall": fp_recall, "real_retention": real_ret,
            "balanced_acc": (fp_recall + real_ret) / 2,
            "accuracy": (tp + tn) / n if n else 0.0,
            "mcc": (tp * tn - fp * fn) / denom,
            "lost_real": fp, "kept_fp": fn, "n": n}


def prf(rows: list[dict], labels: dict[int, dict], weighted: bool = False) -> dict:
    """Precision / recall / F1 of the PASSWORD findings SURVIVING the judge.

    The population is what Ministral already emitted, so:
      * a gold `real` span is a true positive of the detector,
      * a gold `fp` span is a false positive of the detector,
      * the judge only ever REMOVES findings — recall is therefore relative to
        the detector's own true positives (it starts at 1.0 and can only fall),
        and precision is what we are trying to raise.
    Baseline = no judge = keep everything.
    """
    kept_tp = kept_fp = all_tp = 0
    for r in rows:
        lab = labels[r["idx"]]
        w = lab["occurrences"] if weighted else 1
        if lab["gold"] == "real":
            all_tp += w
        if r.get("error") or r["contains_real_credential"]:      # finding kept
            if lab["gold"] == "real":
                kept_tp += w
            else:
                kept_fp += w
    p = kept_tp / (kept_tp + kept_fp) if kept_tp + kept_fp else 0.0
    rec = kept_tp / all_tp if all_tp else 0.0
    return {"precision": p, "recall": rec,
            "f1": 2 * p * rec / (p + rec) if p + rec else 0.0,
            "kept": kept_tp + kept_fp, "kept_tp": kept_tp, "kept_fp": kept_fp,
            "lost_tp": all_tp - kept_tp}


def baseline_prf(labels: dict[int, dict], weighted: bool = False) -> dict:
    tp = sum((l["occurrences"] if weighted else 1)
             for l in labels.values() if l["gold"] == "real")
    fp = sum((l["occurrences"] if weighted else 1)
             for l in labels.values() if l["gold"] == "fp")
    p = tp / (tp + fp)
    return {"precision": p, "recall": 1.0, "f1": 2 * p / (p + 1),
            "kept": tp + fp, "kept_tp": tp, "kept_fp": fp, "lost_tp": 0}


def fmt_spread(values: list[float]) -> str:
    if len(values) == 1:
        return f"{values[0]:.1%}"
    return f"{sum(values) / len(values):.1%} ({min(values):.1%}–{max(values):.1%})"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--runs", default=str(HERE / "out" / "prompt-bench"))
    ap.add_argument("--labels", default=str(HERE / "dataset" / "password_gold_labels.jsonl"))
    ap.add_argument("--corpus-total", type=int, default=850,
                    help="distinct PASSWORD findings in the scan, for the projection")
    ap.add_argument("--project-arm", default="A4_fewshot")
    args = ap.parse_args()

    labels = load_labels(Path(args.labels))
    by_arm: dict[str, list[tuple[str, list[dict]]]] = collections.defaultdict(list)
    for path in sorted(Path(args.runs).glob("*.jsonl")):
        arm = re.sub(r"-(rep\d+|ablation|q4)$", "", path.stem)
        tag = path.stem[len(arm):] or "-run1"
        rows = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l]
        by_arm[arm].append((tag, rows))

    order = sorted(by_arm, key=lambda a: (a.startswith("PF"), a))

    # --- What the product cares about: P / R / F1 of the surviving findings ---
    for weighted in (False, True):
        unit = "occurrence-weighted" if weighted else "per distinct span"
        base = baseline_prf(labels, weighted)
        print(f"\nPASSWORD findings after the judge — {unit}")
        print(f"{'arm':20s} {'P':>8s} {'R':>8s} {'F1':>8s} {'dF1':>7s} "
              f"{'kept':>6s} {'of which FP':>12s} {'real lost':>10s}")
        print("-" * 84)
        print(f"{'(no judge)':20s} {base['precision']:>7.1%} {base['recall']:>8.1%} "
              f"{base['f1']:>8.1%} {'—':>7s} {base['kept']:>6d} "
              f"{base['kept_fp']:>12d} {base['lost_tp']:>10d}")
        for arm in order:
            runs = [r for tag, r in by_arm[arm] if not tag.endswith("q4")]
            if not runs:
                continue
            sc = [prf(r, labels, weighted) for r in runs]
            avg = {k: sum(s[k] for s in sc) / len(sc) for k in sc[0]}
            print(f"{arm:20s} {avg['precision']:>7.1%} {avg['recall']:>8.1%} "
                  f"{avg['f1']:>8.1%} {avg['f1'] - base['f1']:>+7.1%} "
                  f"{avg['kept']:>6.0f} {avg['kept_fp']:>12.0f} {avg['lost_tp']:>10.1f}")

    print(f"\n{'arm':20s} {'runs':>4s} {'FP caught':>16s} {'real kept':>16s} "
          f"{'bal.acc':>16s} {'MCC':>12s}")
    print("-" * 92)
    for arm in order:
        runs = [r for tag, r in by_arm[arm] if not tag.endswith("q4")]
        if not runs:
            continue
        sc = [rates(r, labels) for r in runs]
        print(f"{arm:20s} {len(runs):>4d} "
              f"{fmt_spread([s['fp_recall'] for s in sc]):>16s} "
              f"{fmt_spread([s['real_retention'] for s in sc]):>16s} "
              f"{fmt_spread([s['balanced_acc'] for s in sc]):>16s} "
              f"{sum(s['mcc'] for s in sc) / len(sc):>12.2f}")

    print("\nUnambiguous items only (11 borderline calls removed)")
    print(f"{'arm':20s} {'FP caught':>16s} {'real kept':>16s} {'bal.acc':>16s}")
    print("-" * 72)
    for arm in order:
        runs = [r for tag, r in by_arm[arm] if not tag.endswith("q4")]
        sc = [rates(r, labels, skip_ambiguous=True) for r in runs]
        if not sc:
            continue
        print(f"{arm:20s} {fmt_spread([s['fp_recall'] for s in sc]):>16s} "
              f"{fmt_spread([s['real_retention'] for s in sc]):>16s} "
              f"{fmt_spread([s['balanced_acc'] for s in sc]):>16s}")

    q4 = [(a, r) for a in by_arm for tag, r in by_arm[a] if tag.endswith("q4")]
    if q4:
        print("\nq4_k_m quantisation (same arms, same items)")
        for arm, rows in q4:
            s = rates(rows, labels)
            print(f"{arm:20s} FP caught {s['fp_recall']:.1%}  "
                  f"real kept {s['real_retention']:.1%}  bal.acc {s['balanced_acc']:.1%}")

    # Per-family catch rate, first replicate of each arm.
    fams = sorted({f"{l['gold']}:{l['gold_class']}" for l in labels.values()})
    print(f"\n{'family':24s}" + "".join(f"{a[:10]:>11s}" for a in order))
    for fam in fams:
        cells = ""
        for arm in order:
            rows = by_arm[arm][0][1]
            ok = tot = 0
            for r in rows:
                lab = labels[r["idx"]]
                if f"{lab['gold']}:{lab['gold_class']}" != fam:
                    continue
                tot += 1
                ok += int((not r["contains_real_credential"]) == (lab["gold"] == "fp"))
            cells += f"{ok / tot:>10.0%} " if tot else f"{'-':>10s} "
        n = sum(1 for l in labels.values() if f"{l['gold']}:{l['gold_class']}" == fam)
        print(f"{fam + ' (' + str(n) + ')':24s}" + cells)

    # Projection onto the full PASSWORD population.
    arm = args.project_arm
    if arm in by_arm:
        runs = [r for tag, r in by_arm[arm] if not tag.endswith("q4")]
        w = [rates(r, labels, weighted=True) for r in runs]
        fp_rec = sum(s["fp_recall"] for s in w) / len(w)
        real_ret = sum(s["real_retention"] for s in w) / len(w)
        covered = sum(l["occurrences"] for l in labels.values())
        fp_share = sum(l["occurrences"] for l in labels.values() if l["gold"] == "fp") / covered
        total = args.corpus_total
        fp_pop, real_pop = total * fp_share, total * (1 - fp_share)
        print(f"\nProjection of {arm} onto the {total} distinct PASSWORD findings "
              f"(occurrence-weighted rates: FP caught {fp_rec:.1%}, real kept {real_ret:.1%};"
              f" labelled sample covers {covered} occurrences)")
        print(f"  noise removed        ~{fp_pop * fp_rec:.0f} of ~{fp_pop:.0f} false positives")
        print(f"  noise left behind    ~{fp_pop * (1 - fp_rec):.0f}")
        print(f"  real secrets lost    ~{real_pop * (1 - real_ret):.0f} of ~{real_pop:.0f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
