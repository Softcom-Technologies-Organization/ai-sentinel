"""Evaluate one AI Sentinel scan with Flash 1.3 and serial Speedy fallback (read-only)."""

import argparse
import base64
import hashlib
import inspect
import json
import os
import sqlite3
import subprocess
import sys
import sysconfig
import time
import uuid
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

import bench_typed_decisions as bench
import requests
from bench_native_decisions import choice_request
from cryptography.exceptions import InvalidTag
from filelock import FileLock, Timeout
from fp_judge import decrypt, finding_id

HERE = Path(__file__).resolve().parent
FLASH = "perplexity-ai/pplx-decider-flash-v1.3"
REVISION = "3df8d577c17facbdc995536bfb65785f1582a1e6"
SPEEDY = SimpleNamespace(
    base="http://127.0.0.1:8095",
    model="qwen3.8-flash-next-sc117-iq3_xxs",
    mode="chat",
    profile="original",
)
THRESHOLD = 0.80
LEGACY_PROTOCOL = "4e8da0ff2c2495578c3b692c9f20a32ae99e404ea0e695d89953c0434e0ad141"
COMPATIBLE_PROTOCOL = "7d45a0257a742cd8d98b9a2212d26c5d9b1b7e035d2060ee30684f7cc90cee5a"
TP, FP, REVIEW = "TRUE_POSITIVE", "FALSE_POSITIVE", "REVIEW"


def encoded(obj):
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def digest(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def span_key(o):
    start, end = o["startPosition"], o["endPosition"]
    if isinstance(start, int) and isinstance(end, int) and 0 <= start < end:
        return o["eventSeq"], start, end
    return None


def extract(scan, sample):
    key = base64.b64decode(Path(bench.jev.KEK_FILE).read_text().strip(), validate=True)
    if len(key) != 32:
        raise ValueError("Invalid scan decryption key")
    # One SELECT takes one PostgreSQL snapshot. Ordinality distinguishes repeated emissions.
    sql = f"""SELECT json_build_array(e.event_seq, d.n, e.space_key, e.payload->>'pageId',
               e.attachment_name, e.payload->>'pageTitle', d.p->>'piiType', d.p->>'source',
               d.p->>'valueFingerprint', d.p->>'piiTypeLabel', d.p->'startPosition',
               d.p->'endPosition', d.p->>'sensitiveValue', d.p->>'sensitiveContext', d.p->>'maskedContext')
        FROM scan_events e CROSS JOIN LATERAL jsonb_array_elements(e.payload->'detectedPIIs')
             WITH ORDINALITY AS d(p,n)
        WHERE e.scan_id='{uuid.UUID(scan)}' AND e.event_type IN ('item','attachmentItem')
        ORDER BY e.event_seq, d.n"""
    cmd = [
        "docker",
        "exec",
        "-e",
        "PGCLIENTENCODING=UTF8",
        "-e",
        "PGOPTIONS=-c default_transaction_read_only=on",
        "ai-sentinel-db-prod",
        "psql",
        "-XAt",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        "postgres",
        "-d",
        "ai-sentinel",
        "-c",
        sql,
    ]
    inputs, occurrences = {}, []
    with subprocess.Popen(cmd, stdout=subprocess.PIPE) as proc:
        try:
            for line in proc.stdout:
                (
                    seq,
                    n,
                    space,
                    page,
                    attachment,
                    title,
                    typ,
                    source,
                    fingerprint,
                    label,
                    start,
                    end,
                    sv,
                    sc,
                    masked,
                ) = json.loads(line)
                detector = source or "UNKNOWN_SOURCE"
                fid = None
                if all(v and v.strip() for v in (space, page, typ, fingerprint, detector)) and (
                    attachment is None or attachment.strip()
                ):
                    fid = finding_id(space, page, attachment, typ, fingerprint)
                error = None
                try:
                    value = decrypt(sv, key, typ, start, end)
                    context = decrypt(sc, key, typ, start, end)
                    if not typ or not value or not value.strip() or not (context or masked):
                        error = "MISSING_INPUT"
                except (InvalidTag, ValueError):
                    error = "DECRYPT_ERROR"
                if error:
                    uid = None
                else:
                    row = {
                        "pii_type": typ,
                        "pii_label": label or "",
                        "value": value,
                        "context": context,
                        "masked_context": masked,
                        "page_title": title,
                        "attachment_name": attachment,
                    }
                    uid = digest(encoded(row))
                    inputs.setdefault(uid, row)
                occurrences.append(
                    {
                        "eventSeq": seq,
                        "ordinal": n,
                        "startPosition": start,
                        "endPosition": end,
                        "findingId": fid,
                        "detector": detector,
                        "piiType": typ,
                        "inputId": uid,
                        "inputError": error,
                    }
                )
        finally:
            proc.stdout.close()
        if proc.wait():
            raise RuntimeError("PostgreSQL extraction failed")
    if not occurrences or not inputs:
        raise RuntimeError("The scan has no usable judge inputs. Check the scan ID and decryption key.")
    # Count spatial peers across the whole scan, including types outside a smoke sample.
    span_sources = defaultdict(set)
    for o in occurrences:
        if (span := span_key(o)) is not None:
            span_sources[span].add(o["detector"])
    if sample:
        chosen = set(sorted({o["findingId"] for o in occurrences if o["findingId"]})[:sample])
        occurrences = [o for o in occurrences if o["findingId"] in chosen]
        inputs = {o["inputId"]: inputs[o["inputId"]] for o in occurrences if o["inputId"]}
    for o in occurrences:
        span = span_key(o)
        o["sameSpanOtherDetectors"] = sorted(span_sources[span] - {o["detector"]}) if span else None
    return occurrences, inputs


def initialize(db, config):
    db.execute("CREATE TABLE IF NOT EXISTS run (manifest TEXT NOT NULL)")
    db.execute("""CREATE TABLE IF NOT EXISTS votes (
        stage TEXT, input TEXT, answer INTEGER, confidence REAL, error TEXT, PRIMARY KEY(stage,input))""")
    previous = db.execute("SELECT manifest FROM run").fetchone()
    if previous:
        manifest = json.loads(previous[0])
        prior = manifest["config"]
        if prior["protocolSha256"] == LEGACY_PROTOCOL and config["protocolSha256"] == COMPATIBLE_PROTOCOL:
            # Only this verified pair uses the same prompts, models and existing successful votes.
            # Keep the original manifest and votes in SQLite. Record the continuation in the export.
            prior = {**prior, "protocolSha256": COMPATIBLE_PROTOCOL}
            manifest = {**manifest, "config": prior, "startedWithProtocolSha256": LEGACY_PROTOCOL}
        if prior != config:
            raise RuntimeError(
                "Scan snapshot or judging protocol changed. Choose a new --out directory."
            )
    else:
        manifest = {"runId": str(uuid.uuid4()), "config": config}
        with db:
            db.execute("INSERT INTO run VALUES (?)", (encoded(manifest),))
    return manifest


def votes_for(db, stage):
    return {
        uid: (ans, conf, error)
        for uid, ans, conf, error in db.execute(
            "SELECT input, answer, confidence, error FROM votes WHERE stage=?", (stage,)
        )
    }


def lifecycle(session, action):
    response = session.post(f"{SPEEDY.base}/v1/{action}", json={"model": SPEEDY.model}, timeout=180)
    response.raise_for_status()
    if response.json().get("loaded") is not (action == "load"):
        raise RuntimeError(f"Speedy did not confirm {action}")


@contextmanager
def flash_worker(session):
    hub = Path.home() / ".cache/huggingface/hub"
    checkpoint = hub / ("models--" + FLASH.replace("/", "--")) / "snapshots" / REVISION
    packages = Path(os.environ["LOCALAPPDATA"]) / "ai-sentinel/flash-python-packages/5.17.0"
    python = Path("C:/comfyui/venv/Scripts/python.exe")
    for path in (
        python,
        packages / "transformers",
        packages / "huggingface_hub",
        checkpoint / "source/src",
        checkpoint / "readout.safetensors",
    ):
        if not path.exists():
            raise FileNotFoundError(path)
    env = dict(
        os.environ,
        PYTHONPATH=os.pathsep.join(map(str, [packages, checkpoint / "source/src"])),
        HF_HUB_OFFLINE="1",
        PYTHONIOENCODING="utf-8",
        HF_HUB_DISABLE_PROGRESS_BARS="1",
    )
    print("Flash: unloading Speedy weights from the GPU.", flush=True)
    try:
        lifecycle(session, "unload")
        with subprocess.Popen(
            [
                str(python),
                "-X",
                "utf8",
                str(HERE / "flash_eval_worker.py"),
                str(checkpoint),
                sysconfig.get_path("purelib"),
            ],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        ) as proc:
            try:
                if proc.stdout.readline().strip() != "READY":
                    raise RuntimeError("Flash worker failed to load")
                yield proc
            finally:
                proc.stdin.close()
                try:
                    proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
    finally:
        print("Flash: restoring Speedy on the GPU.", flush=True)
        lifecycle(session, "load")


def progress(stage, n, total, start):
    if n % 128 == 0 or n == total:
        elapsed = time.monotonic() - start
        print(f"{stage}: {n}/{total}, {n / max(elapsed, 0.01):.1f} inputs/s", flush=True)


def flash_pass(db, session, inputs, batch_size):
    done = votes_for(db, "flash")
    pending = [uid for uid in inputs if uid not in done]
    # Similar-length sequences in a batch reduce GPU padding.
    pending.sort(
        key=lambda uid: (
            len(inputs[uid]["value"])
            + len(inputs[uid]["context"] or inputs[uid]["masked_context"] or "")
        )
    )
    print(f"Flash: {len(pending)} pending, {len(done)} checkpointed.", flush=True)
    if not pending:
        return
    with flash_worker(session) as proc:
        start = time.monotonic()
        for i in range(0, len(pending), batch_size):
            batch = pending[i : i + batch_size]
            requests_ = [choice_request(*bench.compact_input(inputs[uid])) for uid in batch]
            proc.stdin.write(encoded(requests_) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            if not line:
                raise RuntimeError("Flash worker exited during inference. Rerun to resume.")
            answers = json.loads(line)
            with db:
                db.executemany(
                    "INSERT INTO votes VALUES ('flash',?,?,?,?)",
                    [(uid, *answer) for uid, answer in zip(batch, answers, strict=True)],
                )
            if batch_size == 1:
                print(f"Flash: {i+1}/{len(pending)} saved, {len(done)+i+1} total", flush=True)
            else:
                progress("Flash", i + len(batch), len(pending), start)


def speedy_vote(session, row):
    for attempt in range(3):
        try:
            answer, confidence = bench.decide(session, SPEEDY, row)
            return answer, confidence, None
        except requests.HTTPError as exc:
            status = exc.response.status_code
            if status == 400:
                return None, None, "SPEEDY_INPUT_REJECTED"
            if status != 429 and status < 500:
                raise
            if attempt == 2:
                raise
        except (requests.ConnectionError, requests.Timeout):
            if attempt == 2:
                raise
        except (ValueError, KeyError, IndexError):
            if attempt == 2:
                return None, None, "SPEEDY_INVALID_ANSWER"
        time.sleep(2**attempt)


def needs_speedy(confidence, error):
    if error:
        return error in {"FLASH_GPU_MEMORY", "FLASH_CONTEXT_LIMIT"}
    return confidence < THRESHOLD


def speedy_pass(db, session, inputs, flash):
    done = votes_for(db, "speedy")
    pending = [
        uid
        for uid, (_, conf, error) in flash.items()
        if needs_speedy(conf, error) and uid not in done
    ]
    print(f"Speedy: {len(pending)} pending, {len(done)} checkpointed.", flush=True)
    if pending:
        response = session.get(SPEEDY.base + "/v1/models", timeout=15)
        response.raise_for_status()
        if SPEEDY.model not in [model["id"] for model in response.json()["data"]]:
            raise RuntimeError("The configured Speedy model is unavailable")
    start = time.monotonic()
    for n, uid in enumerate(pending, 1):
        vote = speedy_vote(session, inputs[uid])
        with db:
            db.execute("INSERT INTO votes VALUES ('speedy',?,?,?,?)", (uid, *vote))
        progress("Speedy", n, len(pending), start)


def verdict(answer):
    if answer is None:
        return REVIEW
    return TP if answer else FP


def occurrence_vote(o, flash, speedy):
    uid = o["inputId"]
    if not uid:
        return {"verdict": REVIEW, "reasonCode": o["inputError"], "judge": None}
    ans, conf, error = flash[uid]
    detail = {"flashVerdict": verdict(ans), "flashConfidence": conf}
    stage = "flash"
    if needs_speedy(conf, error):
        if error:
            detail["flashReasonCode"] = error
        ans, _, error = speedy[uid]
        stage = "speedy"
    return dict(**detail, verdict=verdict(ans), judge=stage, reasonCode=error)


def export(output, manifest, occurrences, flash, speedy):
    header = {"schemaVersion": 1, "runId": manifest["runId"], "scanId": manifest["config"]["scanId"]}
    finding_groups = defaultdict(list)
    stats = defaultdict(Counter)
    judged = [occurrence_vote(o, flash, speedy) for o in occurrences]
    true_span_sources = defaultdict(set)
    for o, vote in zip(occurrences, judged, strict=True):
        if vote["verdict"] == TP and (span := span_key(o)) is not None:
            true_span_sources[span].add(o["detector"])

    def summary(detector, typ):
        return (
            (stats[detector, None], stats[detector, typ])
            if typ is not None
            else (stats[detector, None],)
        )

    with (output / "occurrences.jsonl.tmp").open("w", encoding="utf-8") as f:
        for o, v in zip(occurrences, judged, strict=True):
            span = span_key(o)
            other_tp = sorted(true_span_sources[span] - {o["detector"]}) if span else None
            record = {k: val for k, val in o.items() if k != "inputError"}
            record["sameSpanOtherTruePositiveDetectors"] = other_tp
            f.write(encoded({**header, **record, **v}) + "\n")
            if o["findingId"]:
                finding_groups[o["findingId"]].append((o, v["verdict"]))
            for counts in summary(o["detector"], o["piiType"]):
                counts["occurrences"] += 1
                counts[v["verdict"]] += 1
                if v["verdict"] == TP and o["sameSpanOtherDetectors"] == []:
                    counts["tpOccurrencesWithoutOtherDetectorAtSameSpan"] += 1
                if v["verdict"] == TP and other_tp:
                    counts["tpOccurrencesAlsoValidForAnotherDetectorAtSameSpan"] += 1
                if not o["findingId"]:
                    counts["unlinkedOccurrences"] += 1

    finding_verdicts = Counter()
    with (output / "verdicts.jsonl.tmp").open("w", encoding="utf-8") as f:
        for fid, group in sorted(finding_groups.items()):
            detectors = Counter(o["detector"] for o, _ in group)
            contexts = {(o["inputId"] or (o["eventSeq"], o["ordinal"])): v for o, v in group}
            votes = Counter(contexts.values())
            final = next(iter(votes)) if len(votes) == 1 else REVIEW
            if REVIEW in votes:
                reason = "INCOMPLETE_JUDGMENT"
            elif final == REVIEW:
                reason = "MIXED_CONTEXTS"
            else:
                reason = "ALL_CONTEXTS_" + final
            typ = group[0][0]["piiType"]
            links = [{"detector": d, "occurrences": n} for d, n in sorted(detectors.items())]
            row = dict(
                **header,
                findingId=fid,
                piiType=typ,
                detectors=links,
                occurrences=len(group),
                contextsTotal=len(contexts),
                contextsJudged=len(contexts) - votes[REVIEW],
                contextsFalsePositive=votes[FP],
                verdict=final,
                reasonCode=reason,
            )
            f.write(encoded(row) + "\n")
            finding_verdicts[final] += 1
            for detector in detectors:
                for counts in summary(detector, typ):
                    counts["distinctFindings"] += 1
                    if final == TP:
                        counts["truePositiveFindings"] += 1
                        if len(detectors) == 1:
                            counts["exclusiveTruePositiveFindings"] += 1

    metrics = (
        "occurrences",
        TP,
        FP,
        REVIEW,
        "distinctFindings",
        "truePositiveFindings",
        "exclusiveTruePositiveFindings",
        "tpOccurrencesWithoutOtherDetectorAtSameSpan",
        "tpOccurrencesAlsoValidForAnotherDetectorAtSameSpan",
        "unlinkedOccurrences",
    )
    with (output / "detectors.jsonl.tmp").open("w", encoding="utf-8") as f:
        for (detector, typ), counts in sorted(stats.items(), key=lambda kv: (kv[0][0], kv[0][1] or "")):
            decided = counts[TP] + counts[FP]
            row = dict(
                **header,
                detector=detector,
                piiType=typ,
                **{key: counts[key] for key in metrics},
                estimatedPrecision=counts[TP] / decided if decided else None,
            )
            f.write(encoded(row) + "\n")

    totals = {
        "occurrences": len(occurrences),
        "findings": len(finding_groups),
        "flashInputs": len(flash),
        "speedyInputs": len(speedy),
        "findingVerdicts": dict(finding_verdicts),
    }
    for name in ("occurrences.jsonl", "verdicts.jsonl", "detectors.jsonl"):
        (output / (name + ".tmp")).replace(output / name)
    path = output / "manifest.json.tmp"
    path.write_text(json.dumps({**manifest, **totals}, indent=2) + "\n", encoding="utf-8")
    path.replace(output / "manifest.json")
    print(f"Complete: {totals}\n{output}", flush=True)


def protocol_signature():
    signature = hashlib.sha256()
    for filename in (
        "flash_eval_worker.py", "bench_native_decisions.py", "bench_typed_decisions.py",
        "fp_judge.py", "password_prompt_bench.py",
    ):
        signature.update((HERE / filename).read_bytes())
    for function in (extract, needs_speedy, speedy_vote, occurrence_vote):
        signature.update(inspect.getsource(function).encode("utf-8"))
    return signature.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scan-id", type=uuid.UUID, required=True)
    parser.add_argument(
        "--sample-findings", type=int, default=0, help="Test N complete findings (0 = full scan)"
    )
    parser.add_argument("--out", type=Path, help="Output and checkpoint directory")
    parser.add_argument("--flash-batch-size", type=int, choices=(1, 2, 4, 8), default=8)
    args = parser.parse_args()
    if args.sample_findings < 0:
        parser.error("Sample size must be non-negative")
    scan = str(args.scan_id)
    suffix = f"-sample-{args.sample_findings}" if args.sample_findings else ""
    output = args.out or HERE / "out" / f"flash-speedy-{scan}{suffix}"
    output.mkdir(parents=True, exist_ok=True)
    with FileLock(output / "run.lock", timeout=0):
        print(f"Reading scan {scan} from ai-sentinel-db-prod...", flush=True)
        occurrences, inputs = extract(scan, args.sample_findings)
        print(f"{len(occurrences)} occurrences, {len(inputs)} distinct judge inputs.", flush=True)
        config = {
            "scanId": scan,
            "sampleFindings": args.sample_findings,
            "flash": FLASH,
            "flashRevision": REVISION,
            "threshold": THRESHOLD,
            "speedy": SPEEDY.model,
            "protocolSha256": protocol_signature(),
            "snapshotSha256": digest(encoded(occurrences)),
        }
        with closing(sqlite3.connect(output / "checkpoint.sqlite")) as db, requests.Session() as session:
            manifest = initialize(db, config)
            session.trust_env = False
            session.headers["Authorization"] = "Bearer " + Path(bench.jev.KEY_FILE).read_text().strip()
            gpu_lock = Path(os.environ["LOCALAPPDATA"]) / "ai-sentinel/flash-speedy-gpu.lock"
            with FileLock(gpu_lock, timeout=0):
                flash_pass(db, session, inputs, args.flash_batch_size)
                flash = votes_for(db, "flash")
                speedy_pass(db, session, inputs, flash)
            export(output, manifest, occurrences, flash, votes_for(db, "speedy"))


if __name__ == "__main__":
    try:
        main()
    except Timeout:
        sys.exit("Another evaluation is already using the output directory or the GPU.")
