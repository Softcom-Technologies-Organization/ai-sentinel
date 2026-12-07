#!/usr/bin/env python3
"""Extract the PASSWORD (and sibling credential) findings of a scan, in clear.

Feeds the password-placeholder prompt benchmark: dumps every credential finding
of the scan with its decrypted value AND its decrypted context window, so a
human can label the gold set (real credential vs placeholder/mention).

The output contains REAL SECRETS in clear text — it is written under ``out/``,
which is git-ignored. Never commit it, never paste it anywhere.

    python extract_password_corpus.py --out out/password_corpus.jsonl
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from pathlib import Path

import psycopg

from fp_judge import FETCH_SQL, decrypt, finding_id, latest_scan_id

HERE = Path(__file__).resolve().parent
DEFAULT_TYPES = "PASSWORD,PASSPHRASE,SECRET,API_KEY,CLIENT_SECRET,ACCESS_TOKEN"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dsn", default=os.environ.get(
        "AI_SENTINEL_DSN", "postgresql://postgres:postgres@localhost:5433/ai-sentinel"))
    ap.add_argument("--key", default=os.environ.get("PII_DATABASE_ENCRYPTION_KEY"), required=not os.environ.get("PII_DATABASE_ENCRYPTION_KEY"))
    ap.add_argument("--scan-id", default=None)
    ap.add_argument("--types", default=DEFAULT_TYPES)
    ap.add_argument("--detector", default="MINISTRAL",
                    help="keep only this detector's findings (ALL to disable)")
    ap.add_argument("--out", default=str(HERE / "out" / "password_corpus.jsonl"))
    args = ap.parse_args()

    kek = base64.b64decode(args.key)
    if len(kek) != 32:
        print(f"[fatal] KEK must be 32 bytes base64, got {len(kek)}", file=sys.stderr)
        return 2
    wanted = {t.strip().upper() for t in args.types.split(",") if t.strip()}
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    seen: set[str] = set()
    n_rows = n_kept = n_err = 0
    with psycopg.connect(args.dsn) as conn, out_path.open("w", encoding="utf-8") as fh:
        scan_id = args.scan_id or latest_scan_id(conn)
        rows = conn.execute(FETCH_SQL, {"scan_id": scan_id, "space": None}).fetchall()
        for (scan, space, attachment, page_id, page_title, page_url, _sev, piis) in rows:
            n_rows += 1
            for e in piis:
                pii_type = (e.get("piiType") or "").upper()
                fp = e.get("valueFingerprint")
                if not pii_type or not fp or pii_type not in wanted:
                    continue
                if args.detector != "ALL" and (e.get("source") or "") != args.detector:
                    continue
                fid = finding_id(space, page_id, attachment, pii_type, fp)
                if fid in seen:
                    continue
                seen.add(fid)
                start, end = e.get("startPosition"), e.get("endPosition")
                try:
                    value = decrypt(e.get("sensitiveValue", ""), kek, pii_type, start, end)
                    context = decrypt(e.get("sensitiveContext", ""), kek, pii_type, start, end)
                except Exception as ex:
                    n_err += 1
                    print(f"[decrypt-err] {pii_type} {fid[:12]}… {ex}", file=sys.stderr)
                    continue
                fh.write(json.dumps({
                    "finding_id": fid, "scan_id": scan, "space_key": space,
                    "page_id": page_id, "page_title": page_title, "page_url": page_url,
                    "attachment_name": attachment, "pii_type": pii_type,
                    "pii_label": e.get("piiTypeLabel", ""), "detector": e.get("source"),
                    "value": value, "context": context,
                    "masked_context": e.get("maskedContext"),
                }, ensure_ascii=False) + "\n")
                n_kept += 1
    print(f"[done] scan={scan_id} events={n_rows} kept={n_kept} decrypt_err={n_err} -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
