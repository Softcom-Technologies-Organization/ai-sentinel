"""Benchmark native Perplexity and JevStyle decision runtimes on the same local samples."""

import argparse
import json
import os
from pathlib import Path
import random
import statistics
import sys
import time


def choice_request(instructions, state):
    return {
        "state": state,
        "questions": {
            "entity": {
                "type": "choice",
                "instructions": instructions,
                "criteria": {
                    "valid": "The highlighted span contains an instance of the declared type.",
                    "false_detection": "The highlighted span lacks an instance of the declared type.",
                },
            }
        },
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--checkpoint", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument(
        "--jevstyle-bin",
        type=Path,
        help="Use the official JevStyle GGUF scorer executable",
    )
    p.add_argument(
        "--dependencies",
        type=Path,
        help="Extra site-packages directory for fp_judge dependencies",
    )
    p.add_argument(
        "--transformers",
        type=Path,
        help="Directory containing the pinned Transformers package",
    )
    p.add_argument("--scan-id", required=True)
    args = p.parse_args()
    if args.transformers:
        sys.path.insert(0, str(args.transformers))
    if args.dependencies:
        sys.path.append(str(args.dependencies))
    sys.path.insert(0, str(args.checkpoint / "source/src"))
    os.environ["HF_HUB_OFFLINE"] = "1"
    import torch
    import bench_typed_decisions as bench

    samples = {
        "password": bench.password_set(),
        "production": bench.production_set(args.scan_id),
        "challenge": bench.challenge_set(),
    }
    if not args.jevstyle_bin:
        samples["production-random"] = bench.production_set(
            args.scan_id, uniform_size=192
        )

    for group, rows in samples.items():
        random.Random(29).shuffle(rows)
        samples[group] = [
            (sid, gold, r["pii_type"], choice_request(*bench.compact_input(r))) for sid, gold, r in rows
        ]
    t = time.perf_counter()
    if args.jevstyle_bin:
        sys.path.insert(0, str(args.checkpoint))
        import jev_style_decision_gguf as js

        js.LLAMA_N_CTX = 4096
        model = js.JevStyleDecisionGGUF(
            model_dir=args.checkpoint,
            quant="Q4_K_M",
            max_len=2048,
            binary=str(args.jevstyle_bin),
            n_gpu_layers=99,
        )

        def evaluate(rows):
            results = []
            for row in rows:
                q = row["questions"]["entity"]
                verdict = model.decide(
                    row["state"],
                    {"t": "choice", "ins": q["instructions"], "crit": q["criteria"]},
                )
                results.append(
                    {
                        "answers": {
                            "entity": {
                                "choice": verdict["answer"],
                                "probabilities": verdict["probabilities"],
                            }
                        }
                    }
                )
            return results
    else:
        from pplx_decider import Decider

        model = Decider.from_pretrained(args.checkpoint, device="cuda", fast=False)
        evaluate = model.decide
    print(
        "native checkpoint loaded in",
        round(time.perf_counter() - t, 1),
        "s",
        flush=True,
    )
    with torch.inference_mode(), args.out.open("x", encoding="utf8") as f:
        evaluate([samples["production"][0][3]])
        for group, rows in samples.items():
            for size in (
                [1] if args.jevstyle_bin else ([1, 8] if group == "production" else [8])
            ):
                latencies = []
                for i in range(0, len(rows), size):
                    batch = rows[i : i + size]
                    torch.cuda.synchronize()
                    start = time.perf_counter()
                    try:
                        result = evaluate([row[3] for row in batch])
                    except torch.OutOfMemoryError:
                        if len(batch) == 1:
                            raise
                        result = None
                    if result is None:
                        torch.cuda.empty_cache()
                        result = [evaluate([row[3]])[0] for row in batch]
                    torch.cuda.synchronize()
                    elapsed = time.perf_counter() - start
                    if len(result) != len(batch):
                        raise RuntimeError("Response count mismatch")
                    latencies.append(elapsed)
                    for (sid, gold, t, _), resp in zip(batch, result):
                        a = resp["answers"]["entity"]
                        assert a["choice"] in ("valid", "false_detection")
                        rec = dict(
                            group=group,
                            id=sid,
                            gold=gold,
                            entity=t,
                            answer=a["choice"] == "valid",
                            confidence=a["probabilities"][a["choice"]],
                            seconds=elapsed / len(batch),
                            batch_size=size,
                            batch_seconds=elapsed,
                            model=args.checkpoint.parent.parent.name,
                        )
                        f.write(json.dumps(rec) + "\n")
                    f.flush()
                print(
                    group,
                    size,
                    len(rows),
                    "total",
                    round(sum(latencies), 2),
                    "median batch",
                    round(statistics.median(latencies), 3),
                    flush=True,
                )
    if args.jevstyle_bin:
        model.close()


if __name__ == "__main__":
    main()
