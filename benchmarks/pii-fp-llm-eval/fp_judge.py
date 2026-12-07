#!/usr/bin/env python3
"""LLM-as-judge false-positive filtering for AI Sentinel PII findings.

Reads findings from the scan-event store (``scan_events`` JSONB payloads),
decrypts each detected value + context with the same AES-256-GCM / HKDF scheme
as the Java pipeline, then asks a local LLM (via the LM Studio / vLLM
OpenAI-compatible endpoint) ONE question per finding:

    « La valeur XXX est-elle une INSTANCE du type d'entité YYY ? »

Single axis — pure named-entity correctness:

* Sensitivity is NOT judged. A private IP and a public IP are both instances of
  IP_ADDRESS; whether an IP matters is a product decision made downstream.
* Realness is NOT judged. A documentation/example value that is well formed
  (``AKIAIOSFODNN7EXAMPLE``, the canonical IBAN ``CH93 0076 2011 6238 5295 7``)
  IS an instance of its type, hence a TRUE positive.

A finding is a FALSE POSITIVE only when the span is not an instance of the type
at all: the bare keyword (``password``), a configuration key
(``spring.datasource.password``), a template/placeholder (``<PASSWORD>``,
``${db.pwd}``), a natural-language mention, something of another type entirely
(``92`` flagged as SSN, a version number flagged as an IP), or a structurally
invalid identifier (IBAN failing mod-97, card failing Luhn).

The verdict (constrained JSON, reasoning-before-verdict) is written to a JSONL
journal for human review. With ``--apply`` the false positives are upserted into
``pii_finding_remediation`` as ``FALSE_POSITIVE`` — the exact equivalent of the
in-app manual marking (same ``finding_id`` identity, same table).

Crypto / identity are ported 1:1 from:
  * AesGcmEncryptionAdapter.java   (ENC:v1:<salt>:<iv>:<ct+tag>, HKDF info "pii-encryption-dek", AAD "piiType|start|end")
  * FindingReference.java          (finding_id = SHA256("\\n".join(space,page,attachment|"",type,fingerprint)))

Dry run (no DB writes, journal only), 4 concurrent requests:
    python fp_judge.py --model "qwen3.6-35b-a3b-instruct-pure@q8_0" --out out\\run.jsonl

Apply verdicts to the app's remediation table:
    python fp_judge.py --apply --min-confidence 0.7 --resume --out out\\run.jsonl
"""
from __future__ import annotations

import argparse
import base64
import collections
import hashlib
import hmac
import json
import os
import random
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import psycopg
import requests
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# --- Dev fallback key (already committed in .run/server.run.xml). Override with
#     --key / PII_DATABASE_ENCRYPTION_KEY for any non-dev database. ------------
_ENC_PREFIX = "ENC:v1:"
_HKDF_INFO_DEK = b"pii-encryption-dek"
HERE = Path(__file__).resolve().parent
OUT_DIR = HERE / "out"


# --------------------------------------------------------------------------- #
# Crypto (mirrors AesGcmEncryptionAdapter + FindingReference)
# --------------------------------------------------------------------------- #
def _hkdf_dek(kek: bytes, salt: bytes, info: bytes = _HKDF_INFO_DEK) -> bytes:
    prk = hmac.new(salt, kek, hashlib.sha256).digest()          # extract
    return hmac.new(prk, info + b"\x01", hashlib.sha256).digest()[:32]  # expand (1 block)


def decrypt(token: str, kek: bytes, pii_type: str, start: int, end: int) -> str:
    """Decrypt an ENC:v1 token; pass through anything that is not encrypted."""
    if not isinstance(token, str) or not token.startswith(_ENC_PREFIX):
        return token
    _, _, rest = token.partition(_ENC_PREFIX)
    salt_b64, iv_b64, ct_b64 = rest.split(":", 2)
    salt = base64.b64decode(salt_b64)
    iv = base64.b64decode(iv_b64)
    ct = base64.b64decode(ct_b64)
    dek = _hkdf_dek(kek, salt)
    aad = f"{pii_type or ''}|{start if start is not None else 0}|{end if end is not None else 0}".encode()
    return AESGCM(dek).decrypt(iv, ct, aad).decode("utf-8")


def finding_id(space_key: str, page_id: str, attachment: str | None,
               pii_type: str, fingerprint: str) -> str:
    canonical = "\n".join([space_key, page_id, attachment or "", pii_type, fingerprint])
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# Per-category criteria — all phrased on the SINGLE axis "is this span an
# instance of the type?". Never mention sensitivity, exposure, or realness.
# --------------------------------------------------------------------------- #
_CRED = (
    "EST une instance: toute chaîne qui a la forme d'un secret/mot de passe/clé/jeton, "
    "y compris un exemple de documentation ou une valeur de test bien formée "
    "(AKIAIOSFODNN7EXAMPLE, sk_live_..., un JWT eyJ..., 'SAMPLE-07').\n"
    "N'EST PAS une instance: le mot-clé seul (password, mot de passe, mdp, secret, key, token, "
    "Passwort); une clé de configuration (spring.datasource.password, DB_PASS sans valeur); "
    "un gabarit ou une valeur masquée (${...}, {{...}}, <PASSWORD>, *****, xxxxx, ZZZZ); "
    "une phrase en langage naturel qui PARLE de mot de passe sans en contenir un."
)
_IP = (
    "EST une instance: TOUTE adresse IP syntaxiquement valide, sans aucune exception — "
    "privée (10.x, 172.16-31.x, 192.168.x), loopback (127.x), plage de documentation "
    "(192.0.2.x, 198.51.100.x, 203.0.113.x, 2001:db8::) ou publique. "
    "Le caractère interne, public, d'exemple ou de test NE COMPTE PAS: c'est une IP. "
    "Une IP accompagnée d'une étiquette ou d'un fournisseur ('Bern: 46.14.56.70 (Swisscom)') "
    "reste un VRAI positif — extrais l'IP.\n"
    "N'EST PAS une instance: un numéro de version (v1.2.3.4, 'version 10.0.1.5'), une date, "
    "un numéro de téléphone, un identifiant à points, "
    "ou 4 nombres dont un dépasse 255."
)
_CARD = (
    "EST une instance: une suite de chiffres valide selon Luhn et de longueur plausible "
    "(13-19), y compris les numéros de test connus (4111 1111 1111 1111).\n"
    "N'EST PAS une instance: une suite qui échoue au test de Luhn, une longueur invalide, "
    "un numéro de téléphone/commande/facture, ou un identifiant d'un autre type."
)
_ID = (
    "EST une instance: un identifiant structurellement valide pour ce type "
    "(IBAN: mod-97 correct; AVS suisse 756.xxxx.xxxx.xx: clé EAN13 correcte; format "
    "national respecté), y compris les exemples canoniques de documentation.\n"
    "N'EST PAS une instance: un format invalide, une somme de contrôle fausse, "
    "ou une suite de chiffres sans rapport (ex. '92', '7293' annoncés comme SSN)."
)
_ATTR = (
    "EST une instance: une mention explicite de l'attribut pour une personne "
    "(une religion nommée, une origine ethnique/nationalité nommée, un montant de salaire).\n"
    "N'EST PAS une instance: un nom de lieu, d'entreprise, de langue ou de produit capté par "
    "erreur, un simple adjectif hors contexte personnel, ou du texte générique."
)
PII_HINTS: dict[str, str] = {
    "PASSWORD": _CRED, "PASSPHRASE": _CRED, "SECRET": _CRED, "API_KEY": _CRED,
    "CLIENT_SECRET": _CRED, "ACCESS_TOKEN": _CRED, "SOFTWARE_LICENSE": _CRED,
    "IP_ADDRESS": _IP, "IPV4": _IP, "IPV6": _IP,
    "CREDIT_CARD": _CARD, "CREDIT_DEBIT_CARD": _CARD,
    "IBAN": _ID, "SSN": _ID, "SOCIAL_SECURITY_NUMBER": _ID, "AVS_NUMBER": _ID,
    "NATIONAL_ID": _ID, "TAX_ID": _ID, "ACCOUNT_NUMBER": _ID, "BANK_ROUTING_NUMBER": _ID,
    "PASSPORT_NUMBER": _ID, "DRIVER_LICENSE_NUMBER": _ID, "UNIQUE_ID": _ID,
    "RELIGION": _ATTR, "ETHNICITY": _ATTR, "RACE": _ATTR, "SALARY": _ATTR,
}
_GENERIC = (
    "EST une instance: une valeur qui appartient réellement à ce type d'entité, "
    "même s'il s'agit d'un exemple de documentation ou d'une valeur de test bien formée.\n"
    "N'EST PAS une instance: le nom du type lui-même, un libellé de champ, un gabarit/"
    "placeholder, une phrase qui mentionne le type sans le contenir, ou une valeur qui "
    "relève manifestement d'un autre type."
)

_SYSTEM = (
    "Tu es un annotateur d'entités nommées (NER). Un détecteur automatique a signalé des "
    "valeurs comme appartenant à un type d'entité (PII ou secret). Ta seule et unique tâche: "
    "décider si la valeur signalée EST une instance du type annoncé.\n"
    "\n"
    "RÈGLES ABSOLUES:\n"
    "1. Ne juge JAMAIS la sensibilité, le risque, la confidentialité ou l'exposition. "
    "Une adresse IP privée, interne ou de test est une adresse IP: c'est un VRAI positif.\n"
    "2. Ne juge JAMAIS si la valeur est réelle, active ou fictive. Un exemple de "
    "documentation bien formé est une instance du type: c'est un VRAI positif.\n"
    "3. BORNES IMPRÉCISES — le détecteur capture souvent du texte AUTOUR de l'entité "
    "(étiquette, deux-points, parenthèses, nom de fournisseur). Si le texte signalé "
    "CONTIENT une instance valide du type, c'est un VRAI positif, même noyé dans du texte. "
    "Exemple: 'Fribourg Principal: 85.90.11.162 (Net+)' contient l'IP valide 85.90.11.162 "
    "→ VRAI positif. Recopie l'entité exacte trouvée dans le champ entite_extraite.\n"
    "4. Un FAUX positif, c'est uniquement quand AUCUNE instance du type n'est présente dans "
    "le texte signalé: seulement le mot-clé du type, un libellé ou une clé de configuration, "
    "un gabarit/placeholder, une phrase qui en parle sans en contenir, une valeur relevant "
    "d'un autre type, ou un identifiant structurellement invalide.\n"
    "\n"
    "Raisonne d'abord, puis conclus. Réponds uniquement via le schéma JSON imposé, en français.\n"
    "\n"
    "CHOIX DE motif_rejet — obligatoire et sans exception:\n"
    "- est_instance_du_type=true  → motif_rejet DOIT valoir exactement "
    "'valeur_valide_du_type' (et rien d'autre).\n"
    "- est_instance_du_type=false → motif_rejet DOIT valoir l'une des raisons de rejet: "
    "'mot_cle_du_type', 'cle_config', 'placeholder', 'mention_texte', 'autre_type' "
    "(la valeur relève d'un autre type, ex. '92' annoncé comme SSN), "
    "'structurellement_invalide' (bon type mais format/somme de contrôle invalide), "
    "ou 'autre_raison' en dernier recours. N'utilise JAMAIS 'valeur_valide_du_type' ici."
)

# "valeur_valide_du_type" is the positive case. It must NOT be named "aucun":
# models read that as "none of the listed reasons fits" and pair it with a
# negative verdict, producing incoherent output.
_MOTIF_OK = "valeur_valide_du_type"
_MOTIFS = [_MOTIF_OK, "mot_cle_du_type", "cle_config", "placeholder", "mention_texte",
           "autre_type", "structurellement_invalide", "autre_raison"]

_SCHEMA = {
    "type": "object",
    "properties": {
        "raisonnement": {"type": "string"},
        # Forces the model to locate the entity inside an over-wide span, and
        # gives remediation the precise value to redact later.
        "entite_extraite": {"type": "string"},
        "est_instance_du_type": {"type": "boolean"},
        "motif_rejet": {"type": "string", "enum": _MOTIFS},
        "confiance": {"type": "number"},
    },
    "required": ["raisonnement", "entite_extraite", "est_instance_du_type",
                 "motif_rejet", "confiance"],
}


def build_user_prompt(pii_type: str, label: str, value: str, context: str,
                      masked: str, page_title: str | None = None,
                      attachment: str | None = None) -> str:
    hint = PII_HINTS.get((pii_type or "").upper(), _GENERIC)
    # Provenance is given only to disambiguate the *nature* of the span (code
    # sample, config file, prose...), never to judge whether it matters.
    origin = f"Page Confluence: {page_title or '(inconnu)'}"
    if attachment:
        origin += f"\nPièce jointe: {attachment}"
    return (
        f"{origin}\n"
        f"Type d'entité annoncé: {pii_type} ({label})\n"
        f"Critères pour ce type:\n{hint}\n\n"
        f"Valeur signalée: <<<{value}>>>\n"
        f"Contexte (valeur en clair): {context or '(indisponible)'}\n"
        f"Contexte masqué: {masked or '(indisponible)'}\n\n"
        f"La valeur <<<{value}>>> est-elle une instance du type {pii_type} ?"
    )


# --------------------------------------------------------------------------- #
# LLM client (OpenAI-compatible; works with LM Studio and vLLM)
# --------------------------------------------------------------------------- #
_local = threading.local()


def _session() -> requests.Session:
    """One requests.Session per worker thread (Session is not thread-safe)."""
    s = getattr(_local, "session", None)
    if s is None:
        s = requests.Session()
        _local.session = s
    return s


def pick_model(base_url: str, override: str | None) -> str:
    if override:
        return override
    ids = [m["id"] for m in requests.get(f"{base_url}/models", timeout=10).json()["data"]]
    for want in ("instruct-pure", "instruct", "qwen3.6-35b", "qwen"):
        for mid in ids:
            if want in mid.lower() and "embed" not in mid.lower():
                return mid
    return next(m for m in ids if "embed" not in m.lower())


def _first_json_object(text: str) -> str | None:
    """Return the first balanced top-level {...} object in text (string-aware)."""
    start = text.find("{")
    if start < 0:
        return None
    depth, in_str, esc = 0, False, False
    for i in range(start, len(text)):
        c = text[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return None


def judge(base_url: str, model: str, pii_type: str, label: str, value: str,
          context: str, masked: str, temperature: float, timeout: int,
          page_title: str | None = None, attachment: str | None = None) -> dict:
    body = {
        "model": model,
        "temperature": temperature,
        "stream": False,
        # Qwen3.x hybrid models: keep the schema-constrained answer in `content`.
        "chat_template_kwargs": {"enable_thinking": False},
        "messages": [
            {"role": "system", "content": _SYSTEM + " /no_think"},
            {"role": "user", "content": build_user_prompt(
                pii_type, label, value, context, masked, page_title, attachment)},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "pii_ner_verdict", "strict": True, "schema": _SCHEMA},
        },
    }
    r = _session().post(f"{base_url}/chat/completions", json=body, timeout=timeout)
    r.raise_for_status()
    msg = r.json()["choices"][0]["message"]
    # Thinking models may route the constrained JSON into reasoning_content.
    raw = (msg.get("content") or "").strip() or (msg.get("reasoning_content") or "").strip()
    obj = _first_json_object(raw)
    if obj is None:
        raise ValueError(f"no JSON object in model reply: {raw[:200]!r}")
    return json.loads(obj)


# --------------------------------------------------------------------------- #
# Data access
# --------------------------------------------------------------------------- #
# Findings live in BOTH page items and attachment items (the attachment ones are
# ~1/3 of the corpus). `payload->'detectedPIIs'` is a JSON null on lifecycle
# events, hence the jsonb_typeof guard before jsonb_array_length.
FETCH_SQL = """
SELECT scan_id, space_key, attachment_name,
       payload->>'pageId'         AS page_id,
       payload->>'pageTitle'      AS page_title,
       payload->>'pageUrl'        AS page_url,
       payload->>'severity'       AS event_severity,
       payload->'detectedPIIs'    AS piis
FROM scan_events
WHERE event_type IN ('item', 'attachmentItem')
  AND jsonb_typeof(payload->'detectedPIIs') = 'array'
  AND jsonb_array_length(payload->'detectedPIIs') > 0
  AND (%(scan_id)s::text IS NULL OR scan_id = %(scan_id)s::text)
  AND (%(space)s::text   IS NULL OR space_key = %(space)s::text)
ORDER BY occurred_at
"""

# severity is NOT NULL in pii_finding_remediation and is not carried on the
# individual detection, so resolve it the way the app does: per (piiType, detector).
SEVERITY_SQL = "SELECT pii_type, detector, severity FROM pii_type_config"

UPSERT_SQL = """
INSERT INTO pii_finding_remediation
  (finding_id, scan_id, space_key, page_id, attachment_name, pii_type, severity,
   detector, status, status_reason, actor, occurred_at)
VALUES
  (%(finding_id)s, %(scan_id)s, %(space_key)s, %(page_id)s, %(attachment_name)s,
   %(pii_type)s, %(severity)s, %(detector)s, 'FALSE_POSITIVE', %(reason)s,
   %(actor)s, %(occurred_at)s)
ON CONFLICT (finding_id) DO UPDATE
   SET status = 'FALSE_POSITIVE',
       status_reason = EXCLUDED.status_reason,
       actor = EXCLUDED.actor,
       occurred_at = EXCLUDED.occurred_at
   WHERE pii_finding_remediation.status NOT IN ('REDACTED', 'MANUALLY_HANDLED')
"""


def latest_scan_id(conn) -> str | None:
    row = conn.execute(
        "SELECT scan_id FROM scan_events GROUP BY scan_id ORDER BY max(occurred_at) DESC LIMIT 1"
    ).fetchone()
    return row[0] if row else None


def stratified_sample(work: list[dict], n: int, seed: int) -> list[dict]:
    """Deterministic sample, every pii_type represented, then proportional fill.

    Determinism matters: comparing two models (or two prompts) requires both runs
    to judge the exact same findings, and the two runs happen hours apart.
    """
    rnd = random.Random(seed)
    ordered = sorted(work, key=lambda x: x["finding_id"])  # stable regardless of DB order
    by_type: dict[str, list[dict]] = collections.defaultdict(list)
    for it in ordered:
        by_type[it["pii_type"]].append(it)

    chosen: dict[str, dict] = {}
    for t in sorted(by_type):                       # floor: cover every type
        for it in rnd.sample(by_type[t], min(2, len(by_type[t]))):
            chosen[it["finding_id"]] = it
    if len(chosen) > n:                             # more types than budget
        keep = rnd.sample(sorted(chosen), n)
        return [chosen[k] for k in keep]
    pool = [it for it in ordered if it["finding_id"] not in chosen]
    rnd.shuffle(pool)                               # proportional by construction
    for it in pool:
        if len(chosen) >= n:
            break
        chosen[it["finding_id"]] = it
    return list(chosen.values())


def collect_work(conn, args, type_filter: set[str] | None,
                 kek: bytes) -> tuple[list[dict], int, int]:
    """Build the de-duplicated work list, decrypting value + context up front.

    `done` is intentionally NOT applied here: sampling must draw from the whole
    corpus so that --resume cannot change which findings the sample contains.
    """
    rows = conn.execute(FETCH_SQL, {"scan_id": args.scan_id, "space": args.space}).fetchall()
    work: list[dict] = []
    seen: set[str] = set()
    n_dup = n_decrypt_err = 0
    for (scan, space, attachment, page_id, page_title, page_url,
         event_severity, piis) in rows:
        for e in piis:
            pii_type = e.get("piiType")
            fp = e.get("valueFingerprint")
            if not pii_type or not fp:
                continue
            if type_filter and pii_type.upper() not in type_filter:
                continue
            fid = finding_id(space, page_id, attachment, pii_type, fp)
            if fid in seen:
                # Same value+type on the same page/attachment: one finding
                # identity, so judge it once (the app dedups the same way).
                n_dup += 1
                continue
            seen.add(fid)
            start, end = e.get("startPosition"), e.get("endPosition")
            try:
                value = decrypt(e.get("sensitiveValue", ""), kek, pii_type, start, end)
                context = decrypt(e.get("sensitiveContext", ""), kek, pii_type, start, end)
            except Exception as ex:
                n_decrypt_err += 1
                print(f"[decrypt-err] {pii_type} {fid[:12]}… {ex}", file=sys.stderr)
                continue
            work.append({
                "finding_id": fid, "scan_id": scan, "space_key": space,
                "page_id": page_id, "page_title": page_title, "page_url": page_url,
                "attachment_name": attachment, "pii_type": pii_type,
                "pii_label": e.get("piiTypeLabel", ""), "detector": e.get("source"),
                "event_severity": event_severity, "value": value, "context": context,
                "masked_context": e.get("maskedContext"),
            })
    return work, n_dup, n_decrypt_err


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description="LLM named-entity judge for PII findings")
    ap.add_argument("--dsn", default=os.environ.get(
        "AI_SENTINEL_DSN", "postgresql://postgres:postgres@localhost:5433/ai-sentinel"))
    ap.add_argument("--key", default=os.environ.get("PII_DATABASE_ENCRYPTION_KEY"), required=not os.environ.get("PII_DATABASE_ENCRYPTION_KEY"))
    ap.add_argument("--base-url", default="http://127.0.0.1:1234/v1")
    ap.add_argument("--model", default=None, help="model id (auto-detected if omitted)")
    ap.add_argument("--scan-id", default=None, help="scan to judge (default: most recent)")
    ap.add_argument("--space", default=None, help="restrict to one space key")
    ap.add_argument("--type", dest="types", default=None,
                    help="comma-separated piiType filter, e.g. PASSWORD,API_KEY")
    ap.add_argument("--limit", type=int, default=0,
                    help="max findings, in scan order (0 = all); biased — prefer --sample")
    ap.add_argument("--sample", type=int, default=0,
                    help="judge a deterministic stratified sample of N findings")
    ap.add_argument("--seed", type=int, default=1234,
                    help="sample seed; identical seed+N = identical sample across runs")
    ap.add_argument("--concurrency", type=int, default=4,
                    help="parallel LLM requests (match the server's PARALLEL setting)")
    ap.add_argument("--temperature", type=float, default=0.0)
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--min-confidence", type=float, default=0.7,
                    help="min confiance to APPLY (note: models emit near-constant values)")
    ap.add_argument("--apply", action="store_true",
                    help="write FALSE_POSITIVE into pii_finding_remediation (default: journal only)")
    ap.add_argument("--out", default=str(OUT_DIR / "verdicts.jsonl"))
    ap.add_argument("--resume", action="store_true", help="skip finding_ids already in the journal")
    args = ap.parse_args()

    kek = base64.b64decode(args.key)
    if len(kek) != 32:
        print(f"[fatal] KEK must be 32 bytes base64, got {len(kek)}", file=sys.stderr)
        return 2
    type_filter = {t.strip().upper() for t in args.types.split(",")} if args.types else None

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    done: set[str] = set()
    if args.resume and out_path.exists():
        for line in out_path.read_text(encoding="utf-8").splitlines():
            try:
                done.add(json.loads(line)["finding_id"])
            except Exception:
                pass

    n_judged = n_fp = n_applied = n_err = n_incoherent = 0
    t0 = time.time()

    with psycopg.connect(args.dsn, autocommit=False) as conn:
        args.scan_id = args.scan_id or latest_scan_id(conn)
        model = pick_model(args.base_url, args.model)
        severity_by_type = {(t, d): s for t, d, s in conn.execute(SEVERITY_SQL).fetchall()}
        work, n_dup, n_err = collect_work(conn, args, type_filter, kek)
        n_corpus = len(work)
        if args.sample:
            work = stratified_sample(work, args.sample, args.seed)
        elif args.limit:
            work = work[:args.limit]
        n_selected = len(work)
        work = [it for it in work if it["finding_id"] not in done]  # --resume
        print(f"[info] scan={args.scan_id}  model={model}  apply={args.apply}  "
              f"concurrency={args.concurrency}  base={args.base_url}")
        if args.sample:
            print(f"[info] échantillon stratifié n={n_selected} seed={args.seed} "
                  f"(corpus {n_corpus})")
        print(f"[info] {len(work)} findings à juger "
              f"({n_dup} doublons ignorés, {n_selected - len(work)} déjà faits)")

        def run_one(item: dict) -> tuple[dict, dict | None, str | None]:
            try:
                v = judge(args.base_url, model, item["pii_type"], item["pii_label"],
                          item["value"], item["context"], item["masked_context"] or "",
                          args.temperature, args.timeout,
                          item["page_title"], item["attachment_name"])
                return item, v, None
            except Exception as ex:
                return item, None, f"{type(ex).__name__}: {ex}"

        total = len(work)
        with out_path.open("a", encoding="utf-8") as journal, \
                ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
            for fut in as_completed([pool.submit(run_one, it) for it in work]):
                item, v, err = fut.result()
                if err:
                    n_err += 1
                    print(f"[llm-err] {item['pii_type']} {item['finding_id'][:12]}… {err}",
                          file=sys.stderr)
                    continue

                n_judged += 1
                is_instance = bool(v.get("est_instance_du_type", True))
                is_fp = not is_instance
                motif = v.get("motif_rejet", _MOTIF_OK)
                # json_schema min/max is NOT enforced by the server: models do
                # return 95 or 100 for a 0..1 field. Normalise, then clamp.
                conf = float(v.get("confiance", 0.0))
                if conf > 1.0:
                    conf = conf / 100.0
                conf = min(max(conf, 0.0), 1.0)
                # The two verdict fields must agree; when they don't the model
                # hedged, so the finding is never auto-applied — it goes to review.
                incoherent = is_instance != (motif == _MOTIF_OK)
                if is_fp:
                    n_fp += 1
                if incoherent:
                    n_incoherent += 1

                journal.write(json.dumps({
                    **{k: item[k] for k in (
                        "finding_id", "scan_id", "space_key", "page_id", "page_title",
                        "page_url", "attachment_name", "pii_type", "detector", "value",
                        "masked_context")},
                    "verdict": v, "is_false_positive": is_fp, "motif_rejet": motif,
                    "confidence": conf, "incoherent": incoherent,
                }, ensure_ascii=False) + "\n")
                journal.flush()

                mark = "??" if incoherent else ("FP" if is_fp else "TP")
                print(f"  [{n_judged}/{total}] {mark} {item['pii_type']:<16} "
                      f"{motif:<24} :: {item['value'][:44]!r}")

                if args.apply and is_fp and not incoherent and conf >= args.min_confidence:
                    detector = item["detector"] or "UNKNOWN"
                    severity = (severity_by_type.get((item["pii_type"], detector))
                                or (item["event_severity"] or "").upper() or "MEDIUM")
                    # status_reason must never contain a PII value (app contract).
                    reason = f"LLM {model}: {motif} (conf {conf:.2f})"[:500]
                    conn.execute(UPSERT_SQL, {
                        "finding_id": item["finding_id"], "scan_id": item["scan_id"],
                        "space_key": item["space_key"], "page_id": item["page_id"],
                        "attachment_name": item["attachment_name"],
                        "pii_type": item["pii_type"], "severity": severity,
                        "detector": detector, "reason": reason,
                        "actor": f"llm-fp-judge/{model}",
                        "occurred_at": datetime.now(timezone.utc),
                    })
                    n_applied += 1
        if args.apply:
            conn.commit()

    dt = time.time() - t0
    print(f"\n[done] judged={n_judged} fp={n_fp} tp={n_judged - n_fp} applied={n_applied} "
          f"incoherent={n_incoherent} duplicates_skipped={n_dup} errors={n_err} "
          f"in {dt:.0f}s ({(n_judged / dt if dt else 0):.2f}/s)  journal={out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
