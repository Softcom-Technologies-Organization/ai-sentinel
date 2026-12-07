#!/usr/bin/env python3
"""Freeze the hand-labelled gold set for the password-placeholder benchmark.

The sample is drawn deterministically from the decrypted PASSWORD corpus
(``out/password_corpus.jsonl``, produced by ``extract_password_corpus.py``):
the 30 most frequent distinct values plus 120 drawn at random (seed 1234) from
the tail — i.e. both the head of the duplication distribution (what a scan
report is actually flooded with) and its long tail.

Each distinct value is labelled ONCE, on its first occurrence sorted by
``finding_id``; the label is keyed by that occurrence's ``finding_id`` **and**
by ``sha256(value)`` so it survives a re-extraction.

Labelling axis (identical to ``fp_judge.py``, do not drift):
  real -> the flagged span CONTAINS an actual credential value, even weak
          (``123456``), even hashed/encrypted (``$1$SAMPLE-06$...``), even a
          well-formed documentation example (``SAMPLE-05``), even when the
          detector over-captured surrounding text (``Password: SAMPLE-04``).
  fp   -> the span contains NO credential value at all.

``ambiguous`` marks the calls a second human annotator could reasonably flip
(the context window alone does not settle it). Headline metrics are reported on
the full set; a secondary run excludes these 12 items.

The emitted labels file carries NO plaintext value and NO context — only the
finding id, the value digest, a shape descriptor, the label and a note. It is
therefore safe to commit; the values stay in git-ignored ``out/``.

    python make_gold_labels.py            # -> dataset/password_gold_labels.jsonl
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import random
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent

TOP_N = 30
TAIL_N = 120
SEED = 1234


def select_sample(corpus: list[dict], pii_type: str = "PASSWORD") -> list[tuple[str, list[dict]]]:
    """Reproduce the worksheet order the manual labels were assigned against."""
    rows = [r for r in corpus if r["pii_type"] == pii_type]
    by_value: dict[str, list[dict]] = collections.OrderedDict()
    for r in sorted(rows, key=lambda r: r["finding_id"]):
        by_value.setdefault(r["value"], []).append(r)
    items = sorted(by_value.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    head, tail = items[:TOP_N], items[TOP_N:]
    picked = random.Random(SEED).sample(tail, TAIL_N)
    return head + sorted(picked, key=lambda kv: kv[0])


def shape(value: str) -> str:
    """Non-reversible descriptor: length + character classes + token count."""
    cls = "".join(sorted({
        "a" if re.search(r"[a-z]", value) else "",
        "A" if re.search(r"[A-Z]", value) else "",
        "9" if re.search(r"\d", value) else "",
        "_" if re.search(r"[^0-9A-Za-z\s]", value) else "",
        " " if re.search(r"\s", value) else "",
    } - {""}))
    return f"len={len(value)} charset=[{cls}] tokens={len(value.split())}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--corpus", default=str(HERE / "out" / "password_corpus.jsonl"))
    ap.add_argument("--out", default=str(HERE / "dataset" / "password_gold_labels.jsonl"))
    ap.add_argument("--labels", type=Path, required=True, help="Local JSON mapping worksheet index to [verdict, class, ambiguous, note]")
    args = ap.parse_args()
    labels = {int(i): value for i, value in json.loads(args.labels.read_text(encoding="utf-8")).items()}

    corpus = [json.loads(l) for l in Path(args.corpus).read_text(encoding="utf-8").splitlines() if l]
    sample = select_sample(corpus)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    n = collections.Counter()
    with out_path.open("w", encoding="utf-8") as fh:
        for idx, (value, rows) in enumerate(sample):
            if idx not in labels:
                continue
            gold, cls, ambiguous, note = labels[idx]
            n[gold] += 1
            n[f"{gold}:{cls}"] += 1
            fh.write(json.dumps({
                "idx": idx,
                "finding_id": rows[0]["finding_id"],
                "value_sha256": hashlib.sha256(value.encode("utf-8")).hexdigest(),
                "value_shape": shape(value),
                "occurrences": len(rows),
                "gold": gold,
                "gold_class": cls,
                "ambiguous": ambiguous,
                "note": note,
            }, ensure_ascii=False) + "\n")
    print(f"[done] {sum(v for k, v in n.items() if ':' not in k)} labels -> {out_path}")
    for k in sorted(n):
        print(f"   {k:28s} {n[k]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
