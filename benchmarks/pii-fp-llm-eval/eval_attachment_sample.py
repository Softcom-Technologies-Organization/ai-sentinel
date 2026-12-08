"""Time-bounded, read-only scan audit. Compare the top 30, top 1500 and whole scan.

Run with --help. Counts are occurrence-weighted. Previously judged occurrences are
a census. New occurrences are sampled without replacement in each file, and in the
remaining pages and attachments. Exports contain event positions, pseudonymous input
hashes and model verdicts. Source values and contexts remain in memory.

Pass the same judge implementation as the global checkpoint with --judge-dir.
The GPU is shared through the evaluator's existing lock. The time limit includes
sampling and judging. If the deadline interrupts a judge, synthese.json reports the
unresolved weight and a range instead of silently treating missing votes as negatives.
"""

import argparse
import bisect
import collections
import json
import math
import os
import random
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path


def save(path, data):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def database(sql, container):
    command = [
        "docker",
        "exec",
        "-i",
        "-e",
        "PGCLIENTENCODING=UTF8",
        "-e",
        "PGOPTIONS=-c default_transaction_read_only=on",
        container,
        "psql",
        "-XAtq",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        "postgres",
        "-d",
        "ai-sentinel",
    ]
    p = subprocess.run(
        command, input=sql.encode(), capture_output=True, check=True, timeout=130
    )
    return [json.loads(row) for row in p.stdout.splitlines() if row]


def make_plan(args, judge):
    manifest = json.loads((args.baseline / "manifest.json").read_text(encoding="utf-8"))
    scan = manifest["config"]["scanId"]
    import uuid

    assert str(uuid.UUID(scan)) == scan
    assert manifest["config"]["sampleFindings"] == 0
    assert manifest["config"]["protocolSha256"] == judge.protocol_signature()
    events = database(
        f"""SELECT json_build_array(event_seq,space_key,page_id,attachment_name,event_type,n)
        FROM (SELECT event_seq,space_key,page_id,attachment_name,event_type,
        jsonb_array_length(payload->'detectedPIIs') n FROM scan_events
        WHERE scan_id='{scan}' AND event_type IN ('item','attachmentItem')) e WHERE n>0 ORDER BY event_seq""",
        args.db_container,
    )
    previous = {}
    with (args.baseline / "occurrences.jsonl").open(encoding="utf-8") as source:
        for line in source:
            row = json.loads(line)
            pos = row["eventSeq"], row["ordinal"]
            assert (
                row["scanId"] == scan
                and row["runId"] == manifest["runId"]
                and pos not in previous
            )
            previous[pos] = row["verdict"]
    assert len(previous) == manifest["occurrences"]
    cut = max(s for s, _ in previous)
    files = collections.Counter()
    for seq, space, page, attachment, kind, n in events:
        if kind == "attachmentItem":
            files[space, page, attachment] += n
    ordered = sorted(files, key=lambda key: (-files[key], *key))
    ranks = {key: i for i, key in enumerate(ordered, 1)}
    if len(ordered) < 1500:
        raise ValueError(
            "This audit requires at least 1500 attachments with detections."
        )
    groups = {}
    for seq, space, page, attachment, kind, n in events:
        rank = ranks[space, page, attachment] if kind == "attachmentItem" else 0
        k = rank if rank <= 1500 else 1501
        group = groups.setdefault(k, {"rank": k, "new": 0, "old": {}, "events": []})
        if seq <= cut:
            counts = collections.Counter(
                previous.pop((seq, i)) for i in range(1, n + 1)
            )
            for verdict, count in counts.items():
                group["old"][verdict] = group["old"].get(verdict, 0) + count
        else:
            group["new"] += n
            group["events"].append((seq, n))
    assert not previous
    tail = [g for k, g in groups.items() if 31 <= k <= 1500 and g["new"]]
    extra = min(args.tail_extra, sum(g["new"] - 1 for g in tail))
    allocation = {g["rank"]: 1 for g in tail}
    # Allocate the extra draws by population with one previously guaranteed per file.
    for _ in range(extra):
        g = max(
            (g for g in tail if allocation[g["rank"]] < g["new"]),
            key=lambda g: (g["new"] / allocation[g["rank"]], -g["rank"]),
        )
        allocation[g["rank"]] += 1
    plan = []
    for k, g in sorted(groups.items()):
        g["sample"] = []
        n = g["new"]
        if n:
            if 1 <= k <= 30:
                size = min(64, n)
                key = ordered[k - 1]
                rng = random.Random(
                    judge.digest(judge.encoded([args.seed, scan, *key, "tirage"]))
                )
                indices = list(range(n))
                rng.shuffle(indices)
                chosen = indices[:size]
            else:
                size = min(n, args.outside_draws if k in (0, 1501) else allocation[k])
                rng = random.Random(
                    judge.digest(
                        judge.encoded([args.seed, scan, "attachment-audit-v1", k])
                    )
                )
                chosen = rng.sample(range(n), size)
            ends = []
            for _, length in g["events"]:
                ends.append((ends[-1] if ends else 0) + length)
            for idx in chosen:
                j = bisect.bisect_right(ends, idx)
                g["sample"].append(
                    [g["events"][j][0], idx - (ends[j - 1] if j else 0) + 1]
                )
        del g["events"]
        plan.append(g)
    return {
        "scanId": scan,
        "protocol": judge.protocol_signature(),
        "threshold": judge.THRESHOLD,
        "seed": args.seed,
        "baselineCut": cut,
        "baselineCount": manifest["occurrences"],
        "total": sum(r[-1] for r in events),
        "strata": plan,
    }


class PositionTransport:
    """Select the original judge's input fields for just the positions in this audit."""

    def __init__(self, positions, directory, container):
        self.positions, self.directory, self.container = positions, directory, container

    def __getattr__(self, name):
        return getattr(subprocess, name)

    def Popen(self, command, *args, **kwargs):
        if not (
            isinstance(command, list)
            and command[:2] == ["docker", "exec"]
            and command[-1].startswith("SELECT json_build_array(e.event_seq")
        ):
            return subprocess.Popen(command, *args, **kwargs)
        sql = command[-1]
        anchor = "FROM scan_events e CROSS JOIN LATERAL"
        assert sql.count(anchor) == 1 and sql.count("ORDER BY e.event_seq, d.n") == 1
        # Materialize metadata per event so large encrypted JSON documents are never
        # repeatedly decompressed once per detection. Keep the original decryption,
        # prompt construction, ordinality and input hashes.
        picks = json.dumps(self.positions, separators=(",", ":"))
        prefix = f"""WITH picks AS MATERIALIZED (SELECT (p->>0)::bigint seq,array_agg((p->>1)::bigint) ords
                   FROM jsonb_array_elements('{picks}'::jsonb) p GROUP BY 1),
                   scoped AS MATERIALIZED (SELECT e.event_seq,e.scan_id,e.event_type,e.space_key,e.attachment_name,
                   e.payload->>'pageId' page_id,e.payload->>'pageTitle' page_title,
                   e.payload->'detectedPIIs' detections,p.ords FROM picks p JOIN scan_events e ON e.event_seq=p.seq) """
        sql = sql.replace(anchor, "FROM scoped e CROSS JOIN LATERAL").replace(
            "e.payload->>'pageId'", "e.page_id"
        )
        sql = sql.replace("e.payload->>'pageTitle'", "e.page_title").replace(
            "e.payload->'detectedPIIs'", "e.detections"
        )
        sql = prefix + sql.replace(
            "ORDER BY e.event_seq, d.n", "AND d.n=ANY(e.ords) ORDER BY e.event_seq, d.n"
        )
        path = self.directory / "positions.sql"
        path.write_text(sql, encoding="utf-8")
        cmd = [
            "docker",
            "exec",
            "-i",
            "-e",
            "PGCLIENTENCODING=UTF8",
            "-e",
            "PGOPTIONS=-c default_transaction_read_only=on",
            self.container,
            "psql",
            "-XAtq",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "postgres",
            "-d",
            "ai-sentinel",
        ]
        with path.open("rb") as stream:
            return subprocess.Popen(cmd, *args, stdin=stream, **kwargs)


def score(args, judge, plan):
    import requests
    from filelock import FileLock

    positions = [p for g in plan["strata"] for p in g["sample"]]
    judge.subprocess = PositionTransport(positions, args.out, args.db_container)
    occ, inputs = judge.extract(plan["scanId"], 0)
    assert {(o["eventSeq"], o["ordinal"]) for o in occ} == set(
        map(tuple, positions)
    ) and len(occ) == len(positions)
    safe = [
        [o["eventSeq"], o["ordinal"], o["inputId"], o["inputError"], o["piiType"]]
        for o in occ
    ]
    save(args.out / "positions.json", safe)
    with (
        closing(sqlite3.connect(args.out / "checkpoint.sqlite")) as db,
        closing(
            sqlite3.connect(args.checkpoint.as_uri() + "?mode=ro", uri=True, timeout=20)
        ) as full,
    ):
        config = json.loads(full.execute("SELECT manifest FROM run").fetchone()[0])[
            "config"
        ]
        assert (
            config["protocolSha256"] == plan["protocol"]
            and config["scanId"] == plan["scanId"]
        )
        assert (
            config["flashRevision"] == judge.REVISION
            and config["speedy"] == judge.SPEEDY.model
            and config["threshold"] == judge.THRESHOLD
        )
        judge.initialize(
            db,
            {
                **config,
                "sampleFindings": None,
                "auditPositionHash": judge.digest(judge.encoded(positions)),
            },
        )
        with db:
            for stage in ("flash", "speedy"):
                for row in full.execute(
                    "SELECT stage,input,answer,confidence,error FROM votes WHERE stage=? AND error IS NULL",
                    (stage,),
                ):
                    if row[1] in inputs:
                        db.execute("INSERT OR IGNORE INTO votes VALUES(?,?,?,?,?)", row)

        def lifecycle(session, action):
            while True:
                response = session.post(
                    judge.SPEEDY.base + "/v1/" + action,
                    json={"model": judge.SPEEDY.model},
                    timeout=(8, 600),
                )
                if response.status_code == 409:
                    time.sleep(3)
                    continue
                response.raise_for_status()
                if response.json().get("loaded") is not (action == "load"):
                    raise ValueError("Model lifecycle mismatch")
                return

        judge.lifecycle = lifecycle
        with (
            FileLock(
                Path(os.environ["LOCALAPPDATA"]) / "ai-sentinel/flash-speedy-gpu.lock",
                timeout=90,
            ),
            requests.Session() as session,
        ):
            session.trust_env = False
            session.headers["Authorization"] = (
                "Bearer " + Path(judge.bench.jev.KEY_FILE).read_text().strip()
            )
            judge.flash_pass(db, session, inputs, 8)
            judge.speedy_pass(db, session, inputs, judge.votes_for(db, "flash"))


def summarize(args, judge, plan, finished, elapsed):
    flash, speedy, mapping = {}, {}, {}
    if (args.out / "positions.json").exists():
        mapping = {
            (s, n): (u, e, t)
            for s, n, u, e, t in json.loads(
                (args.out / "positions.json").read_text(encoding="utf-8")
            )
        }
    if (args.out / "checkpoint.sqlite").exists():
        with closing(
            sqlite3.connect(
                (args.out / "checkpoint.sqlite").as_uri() + "?mode=ro",
                uri=True,
                timeout=10,
            )
        ) as db:
            flash, speedy = judge.votes_for(db, "flash"), judge.votes_for(db, "speedy")
    results = []
    strata = []
    verdict_counts = collections.Counter()

    def make_row(label, chosen, period):
        count = fp = unresolved = review = variance = 0
        draws = 0
        known = 0
        for g, counts in chosen:
            if period != "after":
                old = sum(g["old"].values())
                known += old
                count += old
                fp += g["old"].get(judge.FP, 0)
                review += g["old"].get(judge.REVIEW, 0)
            if period == "before" or not g["new"]:
                continue
            n = len(g["sample"])
            N = g["new"]
            count += N
            draws += n
            hits = counts[judge.FP]
            fp += N * hits / n
            unresolved += N * counts["PENDING"] / n
            review += N * counts[judge.REVIEW] / n
            if n < N:
                # A conservative variance bound for each binary stratum, also valid
                # with one draw. Normal-design intervals are approximate, not exact.
                variance += N * N * (1 - n / N) * 0.25 * (N / (N - 1)) / n
        rate = fp / count
        margin = 1.96 * math.sqrt(variance) / count
        return {
            "scope": label,
            "period": period,
            "occurrences": count,
            "baselineCensus": known,
            "randomDraws": draws,
            "estimatedFp": fp,
            "rate": rate if unresolved == 0 else None,
            "undecidedReviewWeight": review,
            "pendingWeight": unresolved,
            "rateBoundsWithPending": [
                max(0, rate - margin),
                min(1, (fp + unresolved) / count + margin),
            ],
            "approx95SamplingMargin": margin,
        }

    with (args.out / "verdicts-echantillon.jsonl").open("w", encoding="utf-8") as f:
        for g in plan["strata"]:
            counts = collections.Counter()
            for s, n in g["sample"]:
                uid, error, typ = mapping.get((s, n), (None, None, None))
                v = "PENDING"
                stage = None
                if error:
                    v = judge.REVIEW
                elif uid in flash:
                    _, conf, err = flash[uid]
                    if not judge.needs_speedy(conf, err) or uid in speedy:
                        data = judge.occurrence_vote(
                            {"inputId": uid, "inputError": error}, flash, speedy
                        )
                        v = data["verdict"]
                        stage = data["judge"]
                counts[v] += 1
                verdict_counts[v] += 1
                f.write(
                    json.dumps(
                        {
                            "scanId": plan["scanId"],
                            "stratum": g["rank"],
                            "eventSeq": s,
                            "ordinal": n,
                            "piiType": typ,
                            "inputId": uid,
                            "verdict": v,
                            "judge": stage,
                        }
                    )
                    + "\n"
                )
            strata.append((g, counts))
    for label, cond in [
        ("Top 30", lambda r: 1 <= r <= 30),
        ("Rangs 31 à 1500", lambda r: 31 <= r <= 1500),
        ("Top 1500", lambda r: 1 <= r <= 1500),
        ("Autres pièces jointes", lambda r: r == 1501),
        ("Pages", lambda r: r == 0),
        ("Scan complet", lambda r: True),
    ]:
        chosen = [(g, c) for g, c in strata if cond(g["rank"])]
        for period in ("all", "after"):
            if any(
                (g["new"] if period == "after" else g["new"] + sum(g["old"].values()))
                for g, _ in chosen
            ):
                results.append(make_row(label, chosen, period))
    results.append(make_row("Premier export", strata, "before"))
    assert (
        next(
            x["occurrences"]
            for x in results
            if x["scope"] == "Scan complet" and x["period"] == "all"
        )
        == plan["total"]
    )
    report = {
        "scanId": plan["scanId"],
        "elapsedSeconds": round(elapsed),
        "workerCompleted": finished,
        "sampleVerdicts": dict(verdict_counts),
        "protocol": plan["protocol"],
        "threshold": judge.THRESHOLD,
        "models": [judge.FLASH, judge.SPEEDY.model],
        "results": results,
    }
    save(args.out / "synthese.json", report)
    print(json.dumps(report["sampleVerdicts"]), round(elapsed), "seconds", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--baseline",
        required=True,
        type=Path,
        help="Complete original export for this same scan",
    )
    parser.add_argument(
        "--checkpoint",
        required=True,
        type=Path,
        help="Global evaluation checkpoint with compatible model votes",
    )
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument(
        "--judge-dir", type=Path, default=Path(__file__).resolve().parent
    )
    parser.add_argument("--db-container", default="ai-sentinel-db-prod")
    parser.add_argument("--minutes", type=float, default=26)
    parser.add_argument("--seed", type=int, default=20261208)
    parser.add_argument("--tail-extra", type=int, default=520)
    parser.add_argument("--outside-draws", type=int, default=192)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if (
        not __debug__
        or args.minutes <= 0
        or args.tail_extra < 0
        or args.outside_draws < 1
    ):
        parser.error("Invalid audit settings")
    args.out = args.out.resolve()
    args.checkpoint = args.checkpoint.resolve()
    args.out.mkdir(exist_ok=True, parents=True)
    sys.path.insert(0, str(args.judge_dir.resolve()))
    import run_detector_eval as judge

    if args.worker:
        score(
            args,
            judge,
            json.loads((args.out / "plan.json").read_text(encoding="utf-8")),
        )
        return
    from filelock import FileLock

    with FileLock(args.out / "audit.lock", timeout=0):
        start = time.monotonic()
        plan = make_plan(args, judge)
        old = args.out / "plan.json"
        if old.exists() and json.loads(old.read_text(encoding="utf-8")) != plan:
            raise ValueError("Different sample; choose a new output directory")
        save(old, plan)
        print(
            sum(len(g["sample"]) for g in plan["strata"]),
            "draws from",
            len(plan["strata"]),
            "strata; starting judges",
            flush=True,
        )
        child = subprocess.Popen(
            [
                sys.executable,
                "-X",
                "utf8",
                "-u",
                str(Path(__file__).resolve()),
                *sys.argv[1:],
                "--worker",
            ]
        )
        try:
            child.wait(
                timeout=max(1, args.minutes * 60 - (time.monotonic() - start) - 10)
            )
        except subprocess.TimeoutExpired:
            child.terminate()
            child.wait(timeout=10)
        except BaseException:
            child.terminate()
            child.wait(timeout=10)
            raise
        summarize(args, judge, plan, child.returncode == 0, time.monotonic() - start)


if __name__ == "__main__":
    main()
