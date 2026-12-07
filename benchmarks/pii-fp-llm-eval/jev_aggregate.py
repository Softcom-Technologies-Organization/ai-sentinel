#!/usr/bin/env python3
"""Fan jev_eval.py decisions out to all findings and write the review report.

Reads the decision journal (jev-run.jsonl: one label per distinct (piiType,value))
plus the decrypted corpus, re-reads scan_events emissions, maps each emission to
its decision, and produces:
  out/jev_report.md       - per-type / per-source FP table, review queue, top FP pages
  out/jev_finding_labels.csv - per-finding: finding_id (remediation identity), label,
                               confidence, needs_review — ready for a later --apply pass.

PII flag: label == PII. Everything else (INST/TEST/NOPE) is a false positive for
the "personal data of natural persons" product; the reason split is kept.
"""
from __future__ import annotations
import argparse, base64, csv, hashlib, json, os
from collections import Counter, defaultdict
from pathlib import Path
import jev_eval as J

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--journal", default="out/jev-run.jsonl")
    ap.add_argument("--corpus-in", default="out/corpus.jsonl")
    ap.add_argument("--scan-id", required=True)
    ap.add_argument("--review-margin", type=float, default=0.30)
    ap.add_argument("--out-md", default="out/jev_report.md")
    ap.add_argument("--out-csv", default="out/jev_finding_labels.csv")
    ap.add_argument("--psql-container", default="ai-sentinel-db-prod")
    args = ap.parse_args()

    lab = {}
    for line in Path(args.journal).read_text(encoding="utf-8").split("\n"):
        if not line.strip():
            continue
        r = json.loads(line)
        lab[(r["piiType"], r["value"])] = r

    # re-decrypt emissions and join decisions
    kek = base64.b64decode(open(os.path.expanduser(J.KEK_FILE)).read().strip())
    # re-read emissions raw (we need per-finding fan-out, not the deduped corpus)
    import subprocess
    sql = ("SELECT json_build_object('t',i->>'piiType','fp',i->>'valueFingerprint','sp',e.space_key,"
           "'pg',e.page_id,'at',e.attachment_name,'ti',e.page_title,'src',i->>'source','sv',i->>'sensitiveValue',"
           "'st',i->>'startPosition','en',i->>'endPosition')::text "
           "FROM scan_events e, jsonb_array_elements(e.payload->'detectedPIIs') i "
           f"WHERE e.event_type IN ('item','attachmentItem') AND e.scan_id='{args.scan_id}';")
    p = subprocess.run(["docker","exec",args.psql_container,"psql","-U","postgres","-d","ai-sentinel","-A","-t","-c",sql],
                       capture_output=True, text=True, encoding="utf-8")
    per_type = defaultdict(Counter); per_src = defaultdict(Counter)
    fp_pages = defaultdict(int); fp_spaces = defaultdict(int)
    findings = {}  # finding_id -> row
    undecided = Counter(); n_em = 0
    for line in p.stdout.split("\n"):
        line = line.strip("\r")
        if not line:
            continue
        o = json.loads(line)
        t = o["t"] or ""
        val = J.decrypt(o["sv"], kek, t, o["st"], o["en"])
        if not val:
            continue
        val = val.strip()
        d = lab.get((t, val))
        if d is None:
            undecided[t] += 1
            continue
        n_em += 1
        lbl = d["label"]
        per_type[t][lbl] += 1
        per_src[(o["src"] or "?", t)][lbl] += 1
        is_fp = lbl != "PII"
        fid = hashlib.sha256("\n".join([o["sp"] or "", o["pg"] or "", o["at"] or "", t, o["fp"] or ""]).encode()).hexdigest()
        f = findings.get(fid)
        if f is None:
            findings[fid] = {"finding_id": fid, "label": lbl, "confidence": d["confidence"],
                             "needs_review": d["confidence"] < args.review_margin,
                             "pii_type": t, "source": o["src"], "space_key": o["sp"], "page_id": o["pg"],
                             "page_title": o["ti"], "attachment": o["at"], "value": val, "occurrences": 1}
        else:
            f["occurrences"] += 1
        if is_fp:
            fp_pages[(o["pg"], (o["ti"] or "")[:60], t)] += 1
            fp_spaces[(o["sp"], t)] += 1

    tot = Counter()
    for c in per_type.values():
        tot.update(c)
    N = sum(tot.values())
    md = []
    md.append("# Jev-style PII evaluation — report\n")
    md.append(f"Decisions applied to {N} emissions ({len(findings)} distinct findings); "
              f"undecided emissions: {sum(undecided.values())}.\n")
    md.append(f"**Overall FP (label != PII): {100*(N-tot['PII'])/max(N,1):.1f}%** "
              f"(INST {100*tot['INST']/max(N,1):.1f}%, TEST {100*tot['TEST']/max(N,1):.1f}%, NOPE {100*tot['NOPE']/max(N,1):.1f}%)\n")
    md.append("\n| type | n emissions | PII | INST | TEST | NOPE | FP% | review-low-margin |")
    md.append("|---|---|---|---|---|---|---|---|")
    for t in sorted(per_type, key=lambda t: -sum(per_type[t].values())):
        c = per_type[t]; n = sum(c.values())
        rev = sum(1 for f in findings.values() if f["pii_type"] == t and f["needs_review"] and f["label"] != "PII")
        md.append(f"| {t} | {n} | {c['PII']} | {c['INST']} | {c['TEST']} | {c['NOPE']} | {100*(n-c['PII'])/max(n,1):.0f}% | {rev} |")
    md.append("\n## Types >= 90% FP (deactivation candidates)\n")
    for t in sorted(per_type, key=lambda t: -sum(per_type[t].values())):
        c = per_type[t]; n = sum(c.values())
        if n >= 10 and (n - c["PII"]) / n >= 0.90:
            md.append(f"- **{t}** — {n} emissions, {100*(n-c['PII'])/n:.0f}% FP, PII kept: {c['PII']}")
    md.append("\n## Top FP pages (type-level)\n")
    for (pg, ti, t), n in Counter(fp_pages).most_common(15):
        md.append(f"- `{pg}` {(ti)} [{t}] — {n} FP emissions")
    md.append("\n## Top FP spaces\n")
    for (sp, t), n in list(Counter(fp_spaces).most_common(12)):
        md.append(f"- {sp} [{t}] — {n} FP emissions")
    Path(args.out_md).write_text("\n".join(md), encoding="utf-8")

    with open(args.out_csv, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(next(iter(findings.values())).keys()))
        w.writeheader()
        for f in findings.values():
            w.writerow(f)
    print(f"emissions={N} findings={len(findings)} -> {args.out_md}, {args.out_csv}")
    print("totals:", dict(tot))
    if undecided:
        print("undecided types:", dict(undecided))

if __name__ == "__main__":
    main()
