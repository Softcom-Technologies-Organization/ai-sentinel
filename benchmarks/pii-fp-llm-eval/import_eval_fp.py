import argparse
import collections
import hashlib
import json
import pathlib
import subprocess
import sys
import uuid

FP = "FALSE_POSITIVE"
APPLICABLE = {None, "PENDING", "PROPOSED_FALSE_POSITIVE"}

def psql(sql):
    cmd = ["docker", "exec", "-e", "PGCLIENTENCODING=UTF8",
           "-e", "PGOPTIONS=-c default_transaction_read_only=on", "ai-sentinel-db-prod",
           "psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "ai-sentinel", "-c", sql]
    result = subprocess.run(cmd, check=True, capture_output=True)
    return [json.loads(line) for line in result.stdout.decode("utf-8").splitlines()]

def rows(name):
    with (RUN / name).open(encoding="utf-8") as f:
        for line in f:
            row = json.loads(line)
            assert (row["scanId"], row["runId"]) == (SCAN, RUN_ID)
            yield row

def lookup_status():
    return dict(psql("SELECT json_build_array(finding_id,status) FROM pii_finding_remediation"))

def latest_checkpoints():
    return psql("""SELECT json_build_array(scan_id,status,count(*)) FROM (
                    SELECT DISTINCT ON (space_key) scan_id,status
                    FROM scan_checkpoints ORDER BY space_key,updated_at DESC
                  ) s GROUP BY scan_id,status ORDER BY status""")

def api_post(changes):
    cmd = ["docker", "exec", "-i", "pii-reporting-api", "curl", "-fsS", "--max-time", "280",
           "-H", "Content-Type: application/json", "--data-binary", "@-",
           "http://127.0.0.1:8080/ai-sentinel/api/v1/pii/remediation/findings/status"]
    body = json.dumps({"changes": [{"findingId": fid, "targetStatus": FP} for fid in changes]},
                      separators=(",", ":")).encode()
    result = subprocess.run(cmd, input=body, capture_output=True, timeout=290)
    if result.returncode:
        raise RuntimeError(f"API curl exit={result.returncode}; verify the database before any retry")
    return json.loads(result.stdout)

def finding_id(space, page, attachment, typ, fingerprint):
    if not all(v and v.strip() for v in (space, page, typ, fingerprint)):
        return None
    return hashlib.sha256("\n".join((space, page, attachment or "", typ, fingerprint)).encode()).hexdigest()

def main():
    global RUN, MANIFEST, SCAN, RUN_ID
    parser = argparse.ArgumentParser(description="Check a complete local evaluation against its scan before importing false positives.")
    parser.add_argument("run", type=pathlib.Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if not __debug__:
        parser.error("Integrity checks require Python without -O")
    RUN = args.run
    MANIFEST = json.loads((RUN / "manifest.json").read_text(encoding="utf-8"))
    SCAN = str(uuid.UUID(MANIFEST["config"]["scanId"]))
    RUN_ID = MANIFEST["runId"]
    verdicts = list(rows("verdicts.jsonl"))
    assert len({r["findingId"] for r in verdicts}) == len(verdicts)
    assert dict(collections.Counter(r["verdict"] for r in verdicts)) == MANIFEST["findingVerdicts"]
    fp = {r["findingId"]: r["occurrences"] for r in verdicts if r["verdict"] == FP}
    assert all(r["contextsTotal"] == r["contextsJudged"] == r["contextsFalsePositive"] > 0
               for r in verdicts if r["verdict"] == FP)

    evaluated = {(r["eventSeq"], r["ordinal"]):
                 (r["findingId"], r["piiType"], r["detector"], r["startPosition"], r["endPosition"], r["verdict"])
                 for r in rows("occurrences.jsonl")}
    assert len(evaluated) == MANIFEST["occurrences"]
    assert dict(collections.Counter(item[0] for item in evaluated.values() if item[0] in fp)) == fp
    assert all(item[-1] == FP for item in evaluated.values() if item[0] in fp)

    checkpoints = latest_checkpoints()
    print("checkpoints", checkpoints, flush=True)
    assert all(s == SCAN and status in ("PAUSED", "COMPLETED") for s, status, _ in checkpoints)
    items = psql(f"""SELECT json_build_array(e.event_seq,d.n,e.space_key,e.payload->>'pageId',
                e.attachment_name,d.p->>'piiType',coalesce(d.p->>'source','UNKNOWN_SOURCE'),
                d.p->>'valueFingerprint',d.p->'startPosition',d.p->'endPosition')
                FROM scan_events e CROSS JOIN LATERAL jsonb_array_elements(e.payload->'detectedPIIs')
                WITH ORDINALITY AS d(p,n)
                WHERE e.scan_id='{SCAN}' AND e.event_type IN ('item','attachmentItem')""")
    live = {(seq, n): (finding_id(space, page, attachment, typ, fingerprint), typ, source, start, end)
            for seq,n,space,page,attachment,typ,source,fingerprint,start,end in items}
    assert len(live) == len(items)
    missing = evaluated.keys() - live.keys()
    extra = live.keys() - evaluated.keys()
    changed = sum(v[:5] != live[k] for k, v in evaluated.items() if k in live)
    print("snapshot", len(evaluated), "live", len(live), "missing", len(missing),
          "extra", len(extra), "changed", changed, flush=True)
    assert not missing and not changed and not extra

    status_before = lookup_status()
    print("judged FP status", dict(collections.Counter(status_before.get(fid, "IMPLICIT_PENDING") for fid in fp)),
          flush=True)
    candidates = [fid for fid in fp if status_before.get(fid) in APPLICABLE]
    protected = [fid for fid in fp if status_before.get(fid) not in APPLICABLE | {FP}]
    print("candidates", len(candidates), "occurrences", sum(fp[fid] for fid in candidates),
          "already_fp", sum(status_before.get(fid) == FP for fid in fp), "protected", len(protected), flush=True)
    before = sum(row[0] for row in [(
        sum(status_before.get(item[0]) != FP for item in live.values()),)])
    print("expected dashboard", before, "->", before - sum(fp[fid] for fid in candidates), flush=True)
    if not args.apply or not candidates:
        return

    assert latest_checkpoints() == checkpoints
    result = api_post(candidates)
    applied = set(result["applied"])
    rejected = {r["findingId"]: r["reason"] for r in result["rejected"]}
    assert applied | rejected.keys() == set(candidates)
    status_after = lookup_status()
    assert all(status_after.get(fid) == FP for fid in applied)
    status_changed = {fid for fid in set(status_before) | set(status_after)
                      if status_before.get(fid) != status_after.get(fid)}
    assert applied <= status_changed
    print("applied", len(applied), "rejected", dict(collections.Counter(rejected.values())),
          "confirmed judged FP", sum(status_after.get(fid) == FP for fid in fp),
          "excluded occurrences", sum(fp[fid] for fid in applied), flush=True)
    if rejected:
        sys.exit(2)

if __name__ == "__main__":
    main()
