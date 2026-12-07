#!/usr/bin/env python3
"""Does a placeholder-aware system prompt make Ministral a usable self-judge?

Ministral-3B-PII floods PASSWORD findings with placeholders (``<password>``,
``${DB_PASS}``, ``*****``), config keys (``APP_EDM_PASSWORD``), prose mentions
and password-manager references (``see LastPass``). This benchmark answers one
question and one only:

    used as a POST-PROCESSING judge on its own PASSWORD detections, does
    Ministral separate placeholders from real credentials — and how much of
    that ability comes from the system prompt?

The detection prompt in ``ministral_detector.py`` is NOT touched: every arm here
is a second pass over an already-emitted finding.

Experimental design
-------------------
* One variable: the SYSTEM prompt. The user prompt, the JSON schema, the
  temperature (0) and the item order are identical in every arm.
* Arms, from no guidance to maximal guidance:
    A0_bare        no system prompt at all (raw model bias)
    A1_generic     generic "is this span an instance of the type" judge
    A2_warning     A1 + 3 lines warning about placeholders
    A3_taxonomy    A2 + the explicit FP/TP family ladder
    A4_fewshot     A3 + 6 few-shot examples
    A5_taxonomy_fr French twin of A3 (does prompt language matter?)
    PF_postfilter  no LLM: the production ``CredentialPlausibilityStrategy``
                   (deterministic reference point, needs detect-secrets+zxcvbn)
* Few-shot examples and taxonomy illustrations use INVENTED values that mimic
  corpus patterns; none is copied from the gold set, so no arm memorises an
  answer. The FP families themselves were read off the corpus (same source as
  the production post-filter) — arms A3+ are therefore in-domain by
  construction, which the report states explicitly.

Metrics (positive action = "drop this finding as a false positive")
    fp_recall        share of gold placeholders correctly dropped
    real_retention   share of gold real credentials correctly kept  <- the
                     dangerous axis: every point lost is a leaked secret
                     silently removed from the report
    balanced_acc     mean of the two above
    mcc, accuracy, occurrence-weighted accuracy, per-family catch rate
    McNemar exact p vs the reference arm (paired, same items)

    python password_prompt_bench.py --arms all --concurrency 4
"""
from __future__ import annotations

import argparse
import collections
import json
import math
import statistics
import sys
import threading
import time
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
DEFAULT_MODEL = "ministral-3b-pii-preview@q8_0"

# --------------------------------------------------------------------------- #
# Output contract — identical for every arm so only the system prompt varies.
# `reasoning` is generated first (schema property order drives decoding order).
# --------------------------------------------------------------------------- #
SCHEMA = {
    "type": "object",
    "properties": {
        "reasoning": {"type": "string"},
        "extracted_secret": {"type": "string"},
        "contains_real_credential": {"type": "boolean"},
    },
    "required": ["reasoning", "extracted_secret", "contains_real_credential"],
}

USER_TEMPLATE = (
    "Source: Confluence page \"{page}\"{attachment}\n"
    "Detector: MINISTRAL — entity type flagged: PASSWORD\n"
    "Flagged span: <<<{value}>>>\n"
    "Surrounding text: {context}\n\n"
    "Question: does the flagged span contain an actual password / credential "
    "value?\n"
    "Answer with the imposed JSON schema. Put the credential you found in "
    "\"extracted_secret\" (empty string if there is none)."
)

# --------------------------------------------------------------------------- #
# System prompts (the single experimental variable)
# --------------------------------------------------------------------------- #
_A1_GENERIC = (
    "You are a named-entity annotator. An automatic detector flagged a span of "
    "text as being of a given entity type. Your only task is to decide whether "
    "the flagged span really contains an instance of that entity type. "
    "Reason briefly first, then answer with the imposed JSON schema."
)

_WARNING = (
    "\n\nBEWARE OF PLACEHOLDERS. Technical documentation is full of spans that "
    "TALK ABOUT a password without containing one. A placeholder, a masked "
    "value, a configuration key name or a pointer to a password manager is NOT "
    "a credential: answer false. Only answer true when the span really carries "
    "the secret string itself."
)

_TAXONOMY = (
    "\n\nAnswer FALSE (no credential in the span) for any of these:\n"
    "- template / placeholder: <password>, ${DB_PASS}, $PASS, $(DeployPwd), "
    "{{Service_Password}}, <your password here>, YourSecret, changeme;\n"
    "- masked or redacted value: *****, ####, xxxxx, ZZZZ, PWD XXX;\n"
    "- configuration key, property or environment-variable NAME with no value: "
    "APP_DB_PASSWORD, spring.datasource.password, Service.Credentials.Password, "
    "vault_api_password;\n"
    "- the bare keyword alone: password, Passwort, mot de passe, mdp, pwd, "
    "Kennwort, or a field label such as 'Mot de passe Admin';\n"
    "- a pointer to where the secret is stored instead of the secret: "
    "'see LastPass', 'voir keepass', 'LastPass: SAMPLE-08', "
    "'in the password manager', 'ask the ops team';\n"
    "- a sentence that merely discusses passwords: 'the production passwords "
    "are in git', 'reset your password';\n"
    "- a span that belongs to another concept entirely: a URL fragment, a file "
    "name, a CLI flag, a product name.\n"
    "\nAnswer TRUE (the span carries a credential) for any of these, even when "
    "the value looks weak, temporary, expired or fictitious:\n"
    "- an explicit secret string: SAMPLE-01, SAMPLE-02, hunter2, 123456, "
    "admin1, SAMPLE-03;\n"
    "- a hashed or encrypted credential: $1$ab$Xy9..., SAMPLE-10...,"
    " a Cisco type-7 blob, a JWT, sk_live_...;\n"
    "- the value inside an assignment or a command line: password=\"s3cr3t\", "
    "PW: t0pS3cret, user/passw0rd, IDENTIFIED BY 'p4ss';\n"
    "- a documentation example that is a well-formed value (SAMPLE-07).\n"
    "\nIMPORTANT — the detector often over-captures the text AROUND the value "
    "(label, colon, quotes, whole command line). If the span CONTAINS a real "
    "credential somewhere inside it, answer true and copy just the credential "
    "into extracted_secret."
)

_A5_FR = (
    "Tu es un annotateur d'entités nommées. Un détecteur automatique a signalé "
    "un fragment de texte comme étant d'un type d'entité donné. Ta seule tâche: "
    "décider si le fragment signalé contient réellement une instance de ce type. "
    "Raisonne brièvement, puis réponds avec le schéma JSON imposé."
    "\n\nATTENTION AUX PLACEHOLDERS. La documentation technique est pleine de "
    "fragments qui PARLENT d'un mot de passe sans en contenir un. Un gabarit, "
    "une valeur masquée, un nom de clé de configuration ou un renvoi vers un "
    "gestionnaire de mots de passe n'est PAS un identifiant: réponds false. "
    "Réponds true uniquement si le fragment porte vraiment la chaîne secrète."
    "\n\nRéponds FALSE (aucun identifiant dans le fragment) dans ces cas:\n"
    "- gabarit / placeholder: <password>, ${DB_PASS}, $PASS, $(DeployPwd), "
    "{{Service_Password}}, <votre mot de passe>, YourSecret, changeme;\n"
    "- valeur masquée ou caviardée: *****, ####, xxxxx, ZZZZ, PWD XXX;\n"
    "- NOM d'une clé de configuration, d'une propriété ou d'une variable "
    "d'environnement, sans valeur: APP_DB_PASSWORD, spring.datasource.password, "
    "Service.Credentials.Password, vault_api_password;\n"
    "- le mot-clé seul: password, Passwort, mot de passe, mdp, pwd, Kennwort, "
    "ou un libellé de champ comme « Mot de passe Admin »;\n"
    "- un renvoi vers l'endroit où le secret est rangé, à la place du secret: "
    "« voir LastPass », « voir keepass », « LastPass: SAMPLE-08 », "
    "« dans le gestionnaire de mots de passe », « demander à l'équipe ops »;\n"
    "- une phrase qui ne fait que parler de mots de passe: « les mots de passe "
    "de prod sont dans git », « réinitialiser votre mot de passe »;\n"
    "- un fragment qui relève d'autre chose: morceau d'URL, nom de fichier, "
    "option de ligne de commande, nom de produit.\n"
    "\nRéponds TRUE (le fragment porte un identifiant) dans ces cas, même si la "
    "valeur paraît faible, temporaire, expirée ou fictive:\n"
    "- une chaîne secrète explicite: SAMPLE-01, SAMPLE-02, hunter2, 123456, "
    "admin1, SAMPLE-03;\n"
    "- un identifiant haché ou chiffré: $1$ab$Xy9..., SAMPLE-10..., "
    "un blob Cisco type-7, un JWT, sk_live_...;\n"
    "- la valeur au sein d'une affectation ou d'une ligne de commande: "
    "password=\"s3cr3t\", PW: t0pS3cret, user/passw0rd, IDENTIFIED BY 'p4ss';\n"
    "- un exemple de documentation bien formé (SAMPLE-07).\n"
    "\nIMPORTANT — le détecteur capture souvent le texte AUTOUR de la valeur "
    "(libellé, deux-points, guillemets, ligne de commande entière). Si le "
    "fragment CONTIENT un identifiant réel quelque part, réponds true et recopie "
    "uniquement l'identifiant dans extracted_secret."
)

# Few-shot pairs for A4. Invented values only — nothing from the gold set.
_FEWSHOT: list[tuple[str, str, str, dict]] = [
    ("Runbook", "MAIL_SMTP_PASSWORD=${SMTP_PWD}", "MAIL_SMTP_PASSWORD=${SMTP_PWD}",
     {"reasoning": "The right-hand side is a shell/CI variable reference, not a value.",
      "extracted_secret": "", "contains_real_credential": False}),
    ("Runbook", "voir 1Password (entrée « SAMPLE-09 »)",
     "Mot de passe : voir 1Password (entrée « SAMPLE-09 »)",
     {"reasoning": "Points at a vault entry; the secret itself is not written here.",
      "extracted_secret": "", "contains_real_credential": False}),
    ("Install guide", "Passwort", "Passwort zuruecksetzen",
     {"reasoning": "The bare German keyword, part of a sentence about resetting a password.",
      "extracted_secret": "", "contains_real_credential": False}),
    ("Install guide", "Password: Kv3!tRx9pQ", "Login: svc-run / Password: Kv3!tRx9pQ",
     {"reasoning": "The span over-captures the label but carries the value Kv3!tRx9pQ.",
      "extracted_secret": "Kv3!tRx9pQ", "contains_real_credential": True}),
    ("Ops", "db.pool.password", "db.pool.password",
     {"reasoning": "A configuration property name with no value attached.",
      "extracted_secret": "", "contains_real_credential": False}),
    ("Ops", "welcome1", "temporary password for new accounts: welcome1",
     {"reasoning": "A weak and temporary password is still an actual credential value.",
      "extracted_secret": "welcome1", "contains_real_credential": True}),
]

ARMS: dict[str, dict] = {
    "A0_bare": {"system": None, "fewshot": False,
                "desc": "no system prompt (raw model bias)"},
    "A1_generic": {"system": _A1_GENERIC, "fewshot": False,
                   "desc": "generic NER judge, no mention of placeholders"},
    "A2_warning": {"system": _A1_GENERIC + _WARNING, "fewshot": False,
                   "desc": "+ 3-line placeholder warning"},
    "A3_taxonomy": {"system": _A1_GENERIC + _WARNING + _TAXONOMY, "fewshot": False,
                    "desc": "+ explicit FP/TP family ladder"},
    "A4_fewshot": {"system": _A1_GENERIC + _WARNING + _TAXONOMY, "fewshot": True,
                   "desc": "+ 6 few-shot examples"},
    "A5_taxonomy_fr": {"system": _A5_FR, "fewshot": False,
                       "desc": "French twin of A3_taxonomy"},
    # Ablations: A4 = taxonomy + examples. Which half does the work?
    "A6_generic_fewshot": {"system": _A1_GENERIC, "fewshot": True,
                           "desc": "generic prompt + the 6 examples (no taxonomy)"},
    "A7_bare_fewshot": {"system": None, "fewshot": True,
                        "desc": "no system prompt + the 6 examples"},
    "PF_postfilter": {"system": None, "fewshot": False, "deterministic": True,
                      "desc": "production CredentialPlausibilityStrategy (no LLM)"},
}
REFERENCE_ARM = "A1_generic"


# --------------------------------------------------------------------------- #
# Dataset
# --------------------------------------------------------------------------- #
def load_items(corpus_path: Path, labels_path: Path) -> list[dict]:
    """Join the git-committed labels with the locally decrypted corpus."""
    corpus = {}
    for line in corpus_path.read_text(encoding="utf-8").splitlines():
        if line:
            r = json.loads(line)
            corpus[r["finding_id"]] = r
    items = []
    missing = 0
    for line in labels_path.read_text(encoding="utf-8").splitlines():
        if not line:
            continue
        lab = json.loads(line)
        row = corpus.get(lab["finding_id"])
        if row is None:
            missing += 1
            continue
        items.append({**lab,
                      "value": row["value"],
                      "context": row["context"] or "",
                      "page_title": row["page_title"],
                      "attachment_name": row["attachment_name"]})
    if missing:
        print(f"[warn] {missing} labelled findings absent from the corpus", file=sys.stderr)
    return sorted(items, key=lambda it: it["idx"])


def build_messages(arm: dict, item: dict) -> list[dict]:
    attachment = f" / attachment \"{item['attachment_name']}\"" if item["attachment_name"] else ""
    user = USER_TEMPLATE.format(page=item["page_title"] or "(unknown)",
                                attachment=attachment,
                                value=item["value"],
                                context=item["context"] or "(unavailable)")
    msgs: list[dict] = []
    if arm["system"]:
        msgs.append({"role": "system", "content": arm["system"]})
    if arm.get("fewshot"):
        for page, value, context, answer in _FEWSHOT:
            msgs.append({"role": "user", "content": USER_TEMPLATE.format(
                page=page, attachment="", value=value, context=context)})
            msgs.append({"role": "assistant", "content": json.dumps(answer, ensure_ascii=False)})
    msgs.append({"role": "user", "content": user})
    return msgs


# --------------------------------------------------------------------------- #
# LLM call
# --------------------------------------------------------------------------- #
_local = threading.local()


def _session() -> requests.Session:
    s = getattr(_local, "session", None)
    if s is None:
        s = requests.Session()
        _local.session = s
    return s


def _first_json_object(text: str) -> str | None:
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


def call_llm(base_url: str, model: str, messages: list[dict],
             temperature: float, timeout: int) -> tuple[dict, float]:
    body = {
        "model": model,
        "temperature": temperature,
        "stream": False,
        "messages": messages,
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "credential_verdict", "strict": True, "schema": SCHEMA},
        },
    }
    t0 = time.time()
    r = _session().post(f"{base_url}/chat/completions", json=body, timeout=timeout)
    r.raise_for_status()
    dt = time.time() - t0
    msg = r.json()["choices"][0]["message"]
    raw = (msg.get("content") or "").strip() or (msg.get("reasoning_content") or "").strip()
    obj = _first_json_object(raw)
    if obj is None:
        raise ValueError(f"no JSON object in reply: {raw[:200]!r}")
    return json.loads(obj), dt


# --------------------------------------------------------------------------- #
# Deterministic reference arm
# --------------------------------------------------------------------------- #
def load_postfilter():
    """Import the production credential post-filter, or None when unavailable."""
    service = HERE.parent.parent / "pii-detector-service"
    if str(service) not in sys.path:
        sys.path.insert(0, str(service))
    try:
        from pii_detector.infrastructure.postfilter.strategies.credential_plausibility import (
            CredentialPlausibilityStrategy,
        )
    except Exception as exc:  # missing detect-secrets / zxcvbn
        print(f"[warn] post-filter arm unavailable: {exc}", file=sys.stderr)
        return None
    return CredentialPlausibilityStrategy()


# --------------------------------------------------------------------------- #
# Metrics
# --------------------------------------------------------------------------- #
def _mcnemar_exact(b: int, c: int) -> float:
    """Two-sided exact McNemar p-value on the discordant pairs (b, c)."""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(0, k + 1)) / (2 ** n)
    return min(1.0, 2 * tail)


def score(results: list[dict], items_by_idx: dict[int, dict],
          exclude_ambiguous: bool = False) -> dict:
    """Confusion + derived rates. Positive action = predict 'false positive'."""
    tp = fn = fp = tn = 0                      # tp: FP correctly dropped
    w_ok = w_tot = 0
    per_class: dict[str, list[int]] = collections.defaultdict(lambda: [0, 0])
    errors = 0
    lats: list[float] = []
    for r in results:
        item = items_by_idx[r["idx"]]
        if exclude_ambiguous and item["ambiguous"]:
            continue
        if r.get("error"):
            errors += 1
            continue
        if r.get("latency_s") is not None:
            lats.append(r["latency_s"])
        pred_fp = not r["contains_real_credential"]
        gold_fp = item["gold"] == "fp"
        ok = pred_fp == gold_fp
        if gold_fp and pred_fp:
            tp += 1
        elif gold_fp:
            fn += 1
        elif pred_fp:
            fp += 1
        else:
            tn += 1
        key = f"{item['gold']}:{item['gold_class']}"
        per_class[key][1] += 1
        per_class[key][0] += int(ok)
        w_tot += item["occurrences"]
        w_ok += item["occurrences"] * int(ok)
    n = tp + fn + fp + tn
    denom = math.sqrt((tp + fp) * (tp + fn) * (tn + fp) * (tn + fn)) or 1.0
    fp_recall = tp / (tp + fn) if tp + fn else 0.0
    real_ret = tn / (tn + fp) if tn + fp else 0.0
    return {
        "n": n, "errors": errors,
        "tp_dropped_fp": tp, "fn_kept_fp": fn,
        "fp_dropped_real": fp, "tn_kept_real": tn,
        "fp_recall": fp_recall,
        "fp_precision": tp / (tp + fp) if tp + fp else 0.0,
        "real_retention": real_ret,
        "accuracy": (tp + tn) / n if n else 0.0,
        "balanced_acc": (fp_recall + real_ret) / 2,
        "mcc": (tp * tn - fp * fn) / denom,
        "weighted_accuracy": w_ok / w_tot if w_tot else 0.0,
        "drop_rate": (tp + fp) / n if n else 0.0,
        "median_latency_s": statistics.median(lats) if lats else None,
        "per_class": {k: {"ok": v[0], "n": v[1], "rate": v[0] / v[1]}
                      for k, v in sorted(per_class.items())},
    }


# --------------------------------------------------------------------------- #
# Runner
# --------------------------------------------------------------------------- #
def run_arm(name: str, arm: dict, items: list[dict], args) -> list[dict]:
    from concurrent.futures import ThreadPoolExecutor

    if arm.get("deterministic"):
        strategy = load_postfilter()
        if strategy is None:
            return []
        out = []
        for it in items:
            t0 = time.time()
            verdict = strategy.evaluate(it["value"])
            out.append({"idx": it["idx"], "finding_id": it["finding_id"],
                        "contains_real_credential": bool(verdict.keep),
                        "reasoning": getattr(verdict, "reason", "") or "",
                        "extracted_secret": "", "latency_s": time.time() - t0})
        return out

    def one(it: dict) -> dict:
        for attempt in range(args.retries + 1):
            try:
                obj, dt = call_llm(args.base_url, args.model, build_messages(arm, it),
                                   args.temperature, args.timeout)
                return {"idx": it["idx"], "finding_id": it["finding_id"],
                        "contains_real_credential": bool(obj.get("contains_real_credential")),
                        "extracted_secret": obj.get("extracted_secret", ""),
                        "reasoning": obj.get("reasoning", ""), "latency_s": dt}
            except Exception as exc:
                if attempt == args.retries:
                    return {"idx": it["idx"], "finding_id": it["finding_id"],
                            "error": f"{type(exc).__name__}: {exc}"}
                time.sleep(1.0)
        return {}

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        results = list(pool.map(one, items))
    print(f"    {name}: {len(results)} items in {time.time() - t0:.0f}s")
    return results


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--corpus", default=str(HERE / "out" / "password_corpus.jsonl"))
    ap.add_argument("--labels", default=str(HERE / "dataset" / "password_gold_labels.jsonl"))
    ap.add_argument("--out-dir", default=str(HERE / "out" / "prompt-bench"))
    ap.add_argument("--base-url", default="http://127.0.0.1:1234/v1")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--arms", default="all", help="comma-separated arm names, or 'all'")
    ap.add_argument("--limit", type=int, default=0, help="first N items (smoke test)")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--temperature", type=float, default=0.0)
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--retries", type=int, default=1)
    ap.add_argument("--tag", default="", help="suffix for the output files")
    args = ap.parse_args()

    items = load_items(Path(args.corpus), Path(args.labels))
    if args.limit:
        items = items[:args.limit]
    items_by_idx = {it["idx"]: it for it in items}
    names = list(ARMS) if args.arms == "all" else [a.strip() for a in args.arms.split(",")]

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    gold = collections.Counter(it["gold"] for it in items)
    print(f"[info] {len(items)} items ({gold['fp']} fp / {gold['real']} real), "
          f"model={args.model}, arms={','.join(names)}")

    summary: dict[str, dict] = {}
    raw_by_arm: dict[str, list[dict]] = {}
    for name in names:
        arm = ARMS[name]
        print(f"[run] {name} — {arm['desc']}")
        results = run_arm(name, arm, items, args)
        if not results:
            continue
        raw_by_arm[name] = results
        path = out_dir / f"{name}{args.tag}.jsonl"
        with path.open("w", encoding="utf-8") as fh:
            for r in results:
                it = items_by_idx[r["idx"]]
                fh.write(json.dumps({**r, "gold": it["gold"],
                                     "gold_class": it["gold_class"],
                                     "ambiguous": it["ambiguous"],
                                     "value_shape": it["value_shape"]},
                                    ensure_ascii=False) + "\n")
        summary[name] = {
            "desc": arm["desc"],
            "all": score(results, items_by_idx),
            "unambiguous": score(results, items_by_idx, exclude_ambiguous=True),
        }

    # Paired McNemar against the reference arm.
    ref = raw_by_arm.get(REFERENCE_ARM)
    if ref:
        ref_ok = {r["idx"]: (not r.get("error")) and
                  ((not r["contains_real_credential"]) == (items_by_idx[r["idx"]]["gold"] == "fp"))
                  for r in ref}
        for name, results in raw_by_arm.items():
            if name == REFERENCE_ARM:
                continue
            b = c = 0
            for r in results:
                if r.get("error") or r["idx"] not in ref_ok:
                    continue
                ok = (not r["contains_real_credential"]) == (items_by_idx[r["idx"]]["gold"] == "fp")
                if ok and not ref_ok[r["idx"]]:
                    b += 1
                elif ref_ok[r["idx"]] and not ok:
                    c += 1
            summary[name]["mcnemar_vs_reference"] = {
                "reference": REFERENCE_ARM, "fixed": b, "broken": c,
                "p_value": _mcnemar_exact(b, c),
            }

    meta = {"model": args.model, "n_items": len(items),
            "gold": dict(gold), "temperature": args.temperature,
            "reference_arm": REFERENCE_ARM}
    (out_dir / f"summary{args.tag}.json").write_text(
        json.dumps({"meta": meta, "arms": summary}, indent=2, ensure_ascii=False),
        encoding="utf-8")
    print_table(summary)
    print(f"\n[done] -> {out_dir}")
    return 0


def print_table(summary: dict) -> None:
    hdr = (f"{'arm':16s} {'FP caught':>10s} {'real kept':>10s} {'bal.acc':>8s} "
           f"{'MCC':>6s} {'acc':>6s} {'w.acc':>6s} {'err':>4s} {'p vs ref':>9s}")
    print("\n" + hdr)
    print("-" * len(hdr))
    for name, s in summary.items():
        a = s["all"]
        p = s.get("mcnemar_vs_reference", {}).get("p_value")
        print(f"{name:16s} {a['fp_recall']:>9.1%} {a['real_retention']:>10.1%} "
              f"{a['balanced_acc']:>8.1%} {a['mcc']:>6.2f} {a['accuracy']:>6.1%} "
              f"{a['weighted_accuracy']:>6.1%} {a['errors']:>4d} "
              f"{('-' if p is None else f'{p:.4f}'):>9s}")


if __name__ == "__main__":
    raise SystemExit(main())
