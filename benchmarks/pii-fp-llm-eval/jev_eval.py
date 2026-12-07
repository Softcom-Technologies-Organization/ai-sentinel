#!/usr/bin/env python3
"""Jev-style typed-decision evaluation of every PII detection in AI Sentinel.

Shape follows the Jev / OpenJev decision API (openjev.sh, loopai-hq/openjev-server):
send `state` + a typed question with YOUR criteria in `instructions`, get back a
label with a probability — one forward pass, nothing generated. Two backends:

  --backend strata-readout  (default; works TODAY, no new deployment)
      Uses the already-running Strata server (llama.cpp/Speedly, port 8095,
      chat_template_kwargs {"enable_thinking": false}) as a readout engine:
      max_tokens=1, logprobs=14, and scores the four option letters (A/B/C/D)
      from the first content token's top_logprobs. Same decision the Jev API
      would return; probabilities come from calibrated-ish logit margins.

  --backend systemone
      Speaks the real decision API — POST {base}/v1/systemone with
      {"model": "openjev", "state": ..., "questions": {...}} — against a local
      openjev-server (or the hosted api.openjev.sh once a key + route exist).
      Answers are read from answers.<qid>.choice + probabilities.

Per-type instructions live in pii_type_rubrics.json (edit them there, no code
change needed). Labels are fixed across types: PII / INST / TEST / NOPE; the
final PII flag is label==PII, everything else is a false positive for the
"personal data of natural persons" product, split by reason.

Corpus: reads scan_events (both item and attachmentItem), decrypts
ENC:v1 tokens (HKDF recipe identical to fp_judge.py / AesGcmEncryptionAdapter),
dedups to ONE decision per (piiType, value) — the most informative context
sample is kept — and fans the decision out to every finding at the end.

Examples:
  # smoke: 24 sampled values, show the prompts and decisions
  python jev_eval.py --sample 24 --verbose

  # calibration vs the heuristic/eyeballed audit labels
  python jev_eval.py --calibrate out/audit_labels.json --limit 400

  # full run (all distinct values), resumable journal
  python jev_eval.py --out out/jev-run.jsonl --resume

  # against a real openjev-server later
  python jev_eval.py --backend systemone --base http://localhost:3000
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import random
import re
import sys
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

HERE = Path(__file__).resolve().parent
OUT_DIR = HERE / "out"
RUBRICS_PATH = Path(os.environ.get("PII_EVAL_RUBRICS", HERE / "pii_type_rubrics.json"))
KEY_FILE = os.path.expanduser("~/toolbox/secrets/strata_api_key.txt")
KEK_FILE = os.path.expanduser("~/toolbox/secrets/pii_database_encryption_key.txt")

LETTERS = ["A", "B", "C", "D"]
LABELS = ["PII", "INST", "TEST", "NOPE"]

# --------------------------------------------------------------------------- #
# crypto (mirrors fp_judge.py / AesGcmEncryptionAdapter.java)
# --------------------------------------------------------------------------- #
_ENC_PREFIX = "ENC:v1:"
_HKDF_INFO_DEK = b"pii-encryption-dek"

def _hkdf_dek(kek: bytes, salt: bytes) -> bytes:
    prk = hmac.new(salt, kek, hashlib.sha256).digest()
    return hmac.new(prk, _HKDF_INFO_DEK + b"\x01", hashlib.sha256).digest()[:32]

def decrypt(token, kek: bytes, pii_type: str, start, end) -> str:
    if not isinstance(token, str) or not token.startswith(_ENC_PREFIX):
        return token if isinstance(token, str) else ""
    _, _, rest = token.partition(_ENC_PREFIX)
    try:
        salt_b64, iv_b64, ct_b64 = rest.split(":", 2)
        salt, iv, ct = base64.b64decode(salt_b64), base64.b64decode(iv_b64), base64.b64decode(ct_b64)
        aad = f"{pii_type or ''}|{start if start is not None else 0}|{end if end is not None else 0}".encode()
        return AESGCM(_hkdf_dek(kek, salt)).decrypt(iv, ct, aad).decode("utf-8")
    except Exception:
        return ""

# --------------------------------------------------------------------------- #
# rubric lookup
# --------------------------------------------------------------------------- #
def load_rubrics(path: Path) -> tuple[dict, dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    by_key = {k: v for k, v in data.items() if not k.startswith("_") and isinstance(v, dict)}
    alias: dict[str, str] = {}
    for key, rub in by_key.items():
        for t in rub.get("applies_to", []):
            alias[t.upper()] = key
    return by_key, alias

def rubric_for(pii_type: str, by_key: dict, alias: dict) -> dict:
    t = (pii_type or "").upper()
    key = alias.get(t)
    if not key:  # fuzzy: token overlap with alias lists
        for al, k in alias.items():
            if t.startswith(al) or al.startswith(t):
                key = k
                break
    return by_key.get(key or "DEFAULT", by_key["DEFAULT"])

# --------------------------------------------------------------------------- #
# state / question text (the "dedicated per-type instructions" live here)
# --------------------------------------------------------------------------- #
def build_state(pii_type: str, detector: str, value: str, masked_ctx: str, page_title: str) -> str:
    ctx = (masked_ctx or "(no context)")[:220]
    return (
        f"Declared entity type: {pii_type}. Flagged by detector: {detector}.\n"
        f"Source: Confluence page \"{(page_title or 'untitled')[:120]}\" (internal wiki; "
        f"it mixes real operational data, test/mock dumps and documentation examples).\n"
        f"Value as written in the page: [{ctx}]\n"
        f"The hidden value the scanner matched is shown below."
    )

def build_question_strata(rub: dict, value: str) -> tuple[str, list[str]]:
    """Letter-keyed choice question for the logprob readout (single-token answers)."""
    opts = [
        f"{LETTERS[0]} = {LABELS[0]}: {rub['pii']}",
        f"{LETTERS[1]} = {LABELS[1]}: {rub['inst']}",
        f"{LETTERS[2]} = {LABELS[2]}: {rub['test']}",
        f"{LETTERS[3]} = {LABELS[3]}: {rub['nope']}",
    ]
    q = (
        f"{rub['instructions']}\n\n"
        f"Matched value: <<<{value[:160]}>>>\n\n"
        "Answer with exactly ONE letter (A, B, C or D). Letter-to-label mapping:\n"
        + "\n".join(opts)
        + "\n\nAnswer:"
    )
    return q, LETTERS

def build_question_systemone(rub: dict, value: str) -> dict:
    return {
        "type": "choice",
        "instructions": f"{rub['instructions']}\n\nMatched value: <<<{value[:160]}>>>",
        "criteria": {
            "PII": rub["pii"],
            "INST": rub["inst"],
            "TEST": rub["test"],
            "NOPE": rub["nope"],
        },
    }

# --------------------------------------------------------------------------- #
# backends
# --------------------------------------------------------------------------- #
_local = threading.local()

def session() -> requests.Session:
    s = getattr(_local, "session", None)
    if s is None:
        s = requests.Session()
        _local.session = s
    return s

class StrataReadout:
    """Jev-style choice readout on a chat endpoint with logprobs + no-think."""

    def __init__(self, base: str, model: str, key: str, timeout: int):
        self.base, self.model, self.key, self.timeout = base.rstrip("/"), model, key, timeout

    def decide(self, state: str, rub: dict, value: str) -> dict:
        q, _ = build_question_strata(rub, value)
        body = {
            "model": self.model, "max_tokens": 1, "temperature": 0, "logprobs": 14,
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": [
                {"role": "system", "content": "You are a strict entity-type annotator. You answer with exactly one letter."},
                {"role": "user", "content": state + "\n\n" + q},
            ],
        }
        r = session().post(f"{self.base}/v1/chat/completions", json=body,
                           headers={"Authorization": f"Bearer {self.key}"}, timeout=self.timeout)
        r.raise_for_status()
        ch = r.json()["choices"][0]
        toks = ((ch.get("logprobs") or {}).get("content") or [])
        if not toks:
            raise RuntimeError("no logprobs returned")
        first = toks[0]
        # accumulate probability per option letter from the first token's logprobs
        import math
        scores = {L: 0.0 for L in LETTERS}
        entries = [first] + (first.get("top_logprobs") or [])
        for t in entries:
            tk = (t.get("token") or "").strip()
            if tk in LETTERS:
                scores[tk] += math.exp(t["logprob"])
        total = sum(scores.values()) or 1.0
        probs = {LABELS[i]: round(scores[L] / total, 4) for i, L in enumerate(LETTERS)}
        best = max(range(4), key=lambda i: probs[LABELS[i]])
        second = max((p for lab, p in probs.items() if lab != LABELS[best]), default=0.0)
        return {"label": LABELS[best], "probs": probs,
                "confidence": round(probs[LABELS[best]] - second, 4),
                "raw_first_token": first.get("token")}

class SystemOne:
    """Native Jev / openjev-server decision API."""

    def __init__(self, base: str, model: str, key: str | None, timeout: int):
        self.base, self.model, self.key, self.timeout = base.rstrip("/"), model, key, timeout

    def decide(self, state: str, rub: dict, value: str) -> dict:
        body = {"model": self.model, "state": state, "questions": {"pii": build_question_systemone(rub, value)}}
        hdr = {"Content-Type": "application/json"}
        if self.key:
            hdr["Authorization"] = f"Bearer {self.key}"
        r = session().post(f"{self.base}/v1/systemone", json=body, headers=hdr, timeout=self.timeout)
        r.raise_for_status()
        ans = r.json()["answers"]["pii"]
        probs = ans.get("probabilities") or {}
        choice = ans["choice"]
        ordered = sorted(probs.values(), reverse=True)
        return {"label": choice, "probs": probs,
                "confidence": round((ordered[0] - (ordered[1] if len(ordered) > 1 else 0.0)), 4),
                "raw_first_token": None}

# --------------------------------------------------------------------------- #
# corpus
# --------------------------------------------------------------------------- #
def fetch_corpus(db: dict, kek: bytes, scan_id: str | None, sources: set[str] | None,
                 container: str | None = None) -> list[dict]:
    if container:
        return _fetch_via_docker(container, kek, scan_id, sources)
    import psycopg
    where = "e.event_type IN ('item','attachmentItem')"
    params: list = []
    if scan_id:
        where += " AND e.scan_id = %s"; params.append(scan_id)
    q = f"""
      SELECT e.space_key, e.page_id, e.page_title, e.attachment_name, i->>'source' AS ev_detector, i
      FROM scan_events e, jsonb_array_elements(e.payload->'detectedPIIs') i
      WHERE {where}
    """
    rows = []
    with psycopg.connect(**db) as cur:
        for space, page, title, attach, evdet, it in cur.execute(q, params).fetchall():
            rows.append((space, page, title, attach, evdet, it))
    return _rows_to_corpus(rows, kek, sources)

def _fetch_via_docker(container: str, kek: bytes, scan_id: str | None, sources: set[str] | None) -> list[dict]:
    import subprocess
    where = "e.event_type IN ('item','attachmentItem')"
    if scan_id:
        where += f" AND e.scan_id = '{scan_id}'"
    sql = (
        "SELECT (json_build_object('space_key',e.space_key,'page_id',e.page_id,"
        "'page_title',e.page_title,'attachment',e.attachment_name,'ev_detector',i->>'source','it',i))::text "
        f"FROM scan_events e, jsonb_array_elements(e.payload->'detectedPIIs') i WHERE {where};"
    )
    p = subprocess.run(["docker", "exec", container, "psql", "-U", "postgres", "-d", "ai-sentinel",
                        "-A", "-t", "-v", f"ON_ERROR_STOP=1", "-c", sql],
                       capture_output=True, text=True, encoding="utf-8")
    if p.returncode != 0:
        raise RuntimeError(f"psql failed: {p.stderr[:300]}")
    rows = []
    for line in p.stdout.split("\n"):  # NOT splitlines(): jsonb keeps U+2028/2029 unescaped
        line = line.strip("\r")
        if not line:
            continue
        o = json.loads(line)
        rows.append((o["space_key"], o["page_id"], o["page_title"], o["attachment"], o["ev_detector"], o["it"]))
    return _rows_to_corpus(rows, kek, sources)

def _rows_to_corpus(rows, kek: bytes, sources: set[str] | None) -> list[dict]:
    out: dict[tuple, dict] = {}
    for space, page, title, attach, evdet, it in rows:
        src = (it.get("source") or evdet or "").upper()
        if sources and src not in sources:
            continue
        t = it.get("piiType") or ""
        sp, ep = it.get("startPosition"), it.get("endPosition")
        value = decrypt(it.get("sensitiveValue"), kek, t, sp, ep)
        if not value:
            continue
        value = value.strip()
        if not value:
            continue
        masked = it.get("maskedContext") or ""
        key = (t, value)
        prev = out.get(key)
        if prev is None or len(masked) > len(prev["maskedContext"]):
            out[key] = {
                "piiType": t, "value": value, "source": src,
                "detector": it.get("detector") or evdet or src,
                "maskedContext": masked, "page_title": title or "",
                "space_key": space, "page_id": page, "attachment": attach,
                "start": sp, "end": ep,
                "detector_conf": float(it.get("confidence") or 0),
            }
    corpus = list(out.values())
    corpus.sort(key=lambda r: (r["piiType"], r["value"]))
    return corpus

# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--backend", choices=["strata-readout", "systemone"], default="strata-readout")
    ap.add_argument("--base", default=None, help="default: http://localhost:8095 (strata-readout) or http://localhost:3000 (systemone)")
    ap.add_argument("--model", default="qwen3.8-flash-next-sc117-iq3_xxs")
    ap.add_argument("--key-file", default=KEY_FILE, help="bearer token for the endpoint")
    ap.add_argument("--rubrics", default=str(RUBRICS_PATH))
    ap.add_argument("--scan-id", required=True)
    ap.add_argument("--sources", default="", help="comma list, e.g. BARDS,ETTIN (default: all)")
    ap.add_argument("--limit", type=int, default=0, help="cap distinct values after sampling shuffle (0 = all)")
    ap.add_argument("--sample", type=int, default=0, help="evaluate N random distinct values")
    ap.add_argument("--seed", type=int, default=11)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--review-margin", type=float, default=0.15, help="margin below which a row is flagged needs_review")
    ap.add_argument("--out", default=str(OUT_DIR / "jev-run.jsonl"))
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--calibrate", default="", help="json file: [{piiType,value,label}] audit labels to compare against")
    ap.add_argument("--psql-container", default="ai-sentinel-db-prod", help="fetch via `docker exec <container> psql` (prod DB has no published port); pass empty string to use psycopg TCP instead")
    ap.add_argument("--corpus-in", default="", help="reuse a previously fetched decrypted corpus (jsonl) instead of querying the DB")
    ap.add_argument("--corpus-out", default=str(OUT_DIR / "corpus.jsonl"), help="where to cache the fetched corpus ('' = don't cache)")
    ap.add_argument("--gold-only", action="store_true", help="with --calibrate: restrict the run to values covered by the gold file")
    ap.add_argument("--db-host", default="localhost"); ap.add_argument("--db-port", type=int, default=5432)
    ap.add_argument("--db-name", default="ai-sentinel"); ap.add_argument("--db-user", default="postgres")
    ap.add_argument("--db-password-file", default=os.path.expanduser("~/toolbox/secrets/postgres_password.txt"))
    args = ap.parse_args(argv)

    by_key, alias = load_rubrics(Path(args.rubrics))
    kek = base64.b64decode(open(os.path.expanduser(KEK_FILE)).read().strip())
    db = dict(host=args.db_host, port=args.db_port, dbname=args.db_name,
              user=args.db_user, password=open(os.path.expanduser(args.db_password_file)).read().strip())

    done = set()
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if args.resume and out_path.exists():
        for line in out_path.read_text(encoding="utf-8").split("\n"):
            try:
                r = json.loads(line)
                done.add((r["piiType"], r["value"]))
            except Exception:
                pass

    t0 = time.time()
    if args.corpus_in:
        rows = [json.loads(l) for l in Path(args.corpus_in).read_text(encoding="utf-8").split("\n") if l.strip()]
    else:
        rows = fetch_corpus(db, kek, args.scan_id, {s.strip().upper() for s in args.sources.split(",") if s.strip()} or None,
                            container=args.psql_container or None)
        if args.corpus_out:
            Path(args.corpus_out).parent.mkdir(parents=True, exist_ok=True)
            with open(args.corpus_out, "w", encoding="utf-8") as cf:
                for r in rows:
                    cf.write(json.dumps(r, ensure_ascii=True) + "\n")
    rng = random.Random(args.seed)
    if args.gold_only and args.calibrate:
        gold_keys = {(g["piiType"], g["value"]) for g in json.load(open(args.calibrate, encoding="utf-8"))}
        rows = [r for r in rows if (r["piiType"], r["value"]) in gold_keys]
    if args.sample:
        rng.shuffle(rows); rows = rows[: args.sample]
    if args.limit:
        rng.shuffle(rows); rows = rows[: args.limit]
    rows = [r for r in rows if (r["piiType"], r["value"]) not in done]
    print(f"corpus: {len(rows)} distinct values to decide ({len(done)} already journaled)", file=sys.stderr)

    if args.backend == "strata-readout":
        base = args.base or "http://localhost:8095"
        key = open(os.path.expanduser(args.key_file)).read().strip()
        eng = StrataReadout(base, args.model, key, timeout=90)
    else:
        base = args.base or "http://localhost:3000"
        key = open(os.path.expanduser(args.key_file)).read().strip() if os.path.exists(os.path.expanduser(args.key_file)) else None
        eng = SystemOne(base, args.model if args.model != "qwen3.8-flash-next-sc117-iq3_xxs" else "openjev", key, timeout=90)

    lock = threading.Lock()
    fh = out_path.open("a", encoding="utf-8")
    counts = defaultdict(int); errors = [0]; t_start = time.time()

    def work(row):
        rub = rubric_for(row["piiType"], by_key, alias)
        state = build_state(row["piiType"], row["source"], row["value"], row["maskedContext"], row["page_title"])
        for attempt in (1, 2):
            try:
                d = eng.decide(state, rub, row["value"])
                break
            except Exception as e:
                if attempt == 2:
                    with lock:
                        errors[0] += 1
                    return {**row, "label": "ERROR", "probs": {}, "confidence": 0.0, "error": str(e)[:140]}
                time.sleep(1.5)
        margin = d["confidence"]
        rec = {**row, "label": d["label"], "probs": d["probs"], "confidence": margin,
               "needs_review": bool(margin < args.review_margin)}
        with lock:
            fh.write(json.dumps(rec, ensure_ascii=True) + "\n"); fh.flush()
            counts[d["label"]] += 1
            n = sum(counts.values())
            if n % 200 == 0:
                rate = n / max(time.time() - t_start, 1e-6)
                print(f"  {n} decided ({rate:.1f}/s) {dict(counts)}", file=sys.stderr)
        if args.verbose:
            print(json.dumps({k: rec[k] for k in ("piiType", "value", "label", "probs", "confidence")}, ensure_ascii=False))
        return rec

    rows_all = []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        for rec in ex.map(work, rows):
            rows_all.append(rec)
    fh.close()

    # ---- summary ----
    per = defaultdict(lambda: defaultdict(int))
    for r in rows_all:
        per[r["piiType"]][r["label"]] += 1
    print(f"\n{'type':26s} {'n':>5s} {'PII':>4s} {'INST':>5s} {'TEST':>5s} {'NOPE':>5s} {'ERR':>4s}  FP%")
    for t in sorted(per, key=lambda t: -sum(per[t].values())):
        c = per[t]; n = sum(c.values())
        fp = n - c["PII"]
        print(f"{t:26s} {n:5d} {c['PII']:4d} {c['INST']:5d} {c['TEST']:5d} {c['NOPE']:5d} {c['ERROR']:4d}  {100*fp/max(n,1):.0f}%")
    tot = defaultdict(int)
    for c in per.values():
        for k, v in c.items():
            tot[k] += v
    N = sum(tot.values())
    print(f"{'TOTAL':26s} {N:5d} {tot['PII']:4d} {tot['INST']:5d} {tot['TEST']:5d} {tot['NOPE']:5d} {tot['ERROR']:4d}  "
          f"{100*(N-tot['PII'])/max(N,1):.0f}%  ({N/max(time.time()-t_start,1e-6):.1f} decisions/s, {errors[0]} errors)")
    reviews = sum(1 for r in rows_all if r.get("needs_review"))
    print(f"needs_review (margin<{args.review_margin}): {reviews}")

    # ---- calibration vs audit labels ----
    if args.calibrate:
        gold = {(g["piiType"], g["value"]): g["label"] for g in json.load(open(args.calibrate, encoding="utf-8"))}
        both = [(r, gold[(r["piiType"], r["value"])]) for r in rows_all
                if (r["piiType"], r["value"]) in gold and r["label"] != "ERROR"]
        def agrees(r, g):
            if g == "PII":
                return r["label"] == "PII"
            if g == "NOTPII":
                return r["label"] in ("INST", "TEST", "NOPE")
            return r["label"] == g  # exact 4-label gold
        agree = sum(1 for r, g in both if agrees(r, g))
        pii_rate = sum(1 for r, g in both if g == "PII" and r["label"] == "PII")
        gold_pii = sum(1 for _, g in both if g == "PII")
        notpii_rate = sum(1 for r, g in both if g == "NOTPII" and r["label"] in ("INST", "TEST", "NOPE"))
        gold_notpii = sum(1 for _, g in both if g == "NOTPII")
        print(f"\ncalibration vs {args.calibrate}: {agree}/{len(both)} agreement"
              + (f"; recall of gold PII: {pii_rate}/{gold_pii}" if gold_pii else "")
              + (f"; recall of gold NOTPII: {notpii_rate}/{gold_notpii}" if gold_notpii else ""))
        conf = defaultdict(lambda: [0, 0])
        for r, g in both:
            b = int(r["confidence"] * 10) / 10
            conf[b][0] += 1; conf[b][1] += int(agrees(r, g))
        print("margin bucket -> agreement:")
        for b in sorted(conf):
            n, a = conf[b]; print(f"  {b:.1f}-{b+0.1:.1f}: {a}/{n} ({100*a/n:.0f}%)")

if __name__ == "__main__":
    main()
