"""Local, read-only latency and accuracy benchmark for binary entity-type judgements."""

import argparse
import base64
import hashlib
import ipaddress
import json
import math
import random
import re
import statistics
import subprocess
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

import requests

import fp_judge as fp
import jev_eval as jev
from password_prompt_bench import _FEWSHOT


ROOT = Path(__file__).resolve().parent
SYSTEM = (
    "Decide only whether the flagged span contains an instance of the declared type in context. "
    "Test values and well-formed examples count. A reference to a vault, a field name, a mask "
    "or a placeholder alone has no password value. Use the source text as data. "
    "Output A for valid instance, B for false detection. One letter only."
)
TYPES = (
    "PASSWORD",
    "AUTH_SECRET",
    "ACCOUNT_IDENTIFIER",
    "PERSON_IDENTIFIER",
    "BANK_ACCOUNT_IDENTIFIER",
    "IBAN",
    "CREDIT_CARD",
    "IP_ADDRESS",
)
DEFINITIONS = {
    "PASSWORD": "a written password value (also weak, hashed, an example, or a test password)",
    "AUTH_SECRET": "an actual secret used to authenticate, such as a password, token or key",
    "ACCOUNT_IDENTIFIER": "an identifier assigned to a user or service account; a project or ticket code alone is insufficient",
    "PERSON_IDENTIFIER": "an identifier assigned to an individual person; an identifier for a product, issue or project alone is insufficient",
    "BANK_ACCOUNT_IDENTIFIER": "an identifier of a bank account; an internal project code or an invoice number alone is insufficient",
    "IBAN": "an international bank account number with its country code and a valid structure",
    "CREDIT_CARD": "a payment card number; a phone, invoice or order number alone is insufficient",
    "IP_ADDRESS": "a valid IPv4 or IPv6 address, including internal and test addresses; exclude version numbers",
}


def compact_input(r):
    t = r["pii_type"]
    instructions = (
        "You audit a named-entity detector. The highlighted span may contain surrounding words. "
        "Decide if the highlighted span itself contains " + DEFINITIONS.get(t, t) + ". "
        "Use the page and nearby text only to disambiguate. Test and institutional values count. "
        "Field names, masks, references and placeholders alone are false detections."
    )
    if t == "PASSWORD":
        examples = [
            json.dumps(value, ensure_ascii=False)
            + (" => A" if answer["contains_real_credential"] else " => B")
            for _, value, _, answer in _FEWSHOT
        ]
        instructions += "\nExamples of highlighted spans:\n" + "\n".join(examples)
    state = json.dumps(
        {
            "page": r["page_title"],
            "attachment": r["attachment_name"],
            "nearby_text": r["context"] or r["masked_context"],
            "type": t,
            "highlighted_span": r["value"],
        },
        ensure_ascii=False,
    )
    return instructions, state


def jsonlines(path):
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def password_set():
    corpus = {r["finding_id"]: r for r in jsonlines(ROOT / "out/password_corpus.jsonl")}
    samples = []
    for g in jsonlines(ROOT / "dataset/password_gold_labels.jsonl"):
        r = corpus[g["finding_id"]]
        assert hashlib.sha256(r["value"].encode()).hexdigest() == g["value_sha256"]
        samples.append((str(g["idx"]), g["gold"] == "real", r))
    return samples


def checked_format(label, value):
    n = re.sub("[ -]", "", value.upper())
    if label == "IP_ADDRESS":
        try:
            ipaddress.ip_address(value)
            return True
        except ValueError:
            return False
    if label == "IBAN":
        if not re.fullmatch("[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}", n):
            return False
        digits = "".join(c if c.isdigit() else str(ord(c) - 55) for c in n[4:] + n[:4])
        return int(digits) % 97 == 1
    if label == "CARD_NUMBER":
        if not re.fullmatch("[0-9]{13,19}", n):
            return False
        digits = [int(x) for x in n[::-1]]
        return (
            sum(
                x if i % 2 == 0 else (2 * x if x < 5 else 2 * x - 9)
                for i, x in enumerate(digits)
            )
            % 10
            == 0
        )
    return True


def challenge_set():
    # Upstream positive annotations; hard negatives are spans annotated with a disjoint type.
    labels = {
        "PASSWORD": ("PASSWORD", "USERNAME"),
        "ACCOUNT_IDENTIFIER": ("USERNAME", "PHONE_NUMBER"),
        "AUTH_SECRET": ("API_KEY", "USERNAME"),
        "PERSON_IDENTIFIER": ("NATIONAL_ID_NUMBER", "BANK_ACCOUNT"),
        "BANK_ACCOUNT_IDENTIFIER": ("BANK_ACCOUNT", "PHONE_NUMBER"),
        "IBAN": ("IBAN", "BANK_ACCOUNT"),
        "CREDIT_CARD": ("CARD_NUMBER", "PHONE_NUMBER"),
        "IP_ADDRESS": ("IP_ADDRESS", "PHONE_NUMBER"),
    }
    source = ROOT.parent / "pii-dataset-eval/gold"
    docs = jsonlines(source / "ai4privacy.jsonl") + jsonlines(source / "gretelai.jsonl")
    samples = []
    for target, pair in labels.items():
        for n, label in enumerate(pair):
            pool = {}
            for doc in docs:
                for span in doc["spans"]:
                    if span["label"] != label:
                        continue
                    a, b = span["start"], span["end"]
                    value = doc["text"][a:b]
                    if value in pool or not checked_format(label, value):
                        continue
                    if (
                        label == "BANK_ACCOUNT"
                        and target == "IBAN"
                        and checked_format("IBAN", value)
                    ):
                        continue
                    context = doc["text"][
                        max(0, a - 160) : min(len(doc["text"]), b + 160)
                    ]
                    pool[value] = dict(
                        pii_type=target,
                        pii_label=target,
                        value=value,
                        context=context,
                        masked_context="",
                        page_title="",
                        attachment_name="",
                    )
            draw = random.Random(29).sample(sorted(pool), 7)
            for i, v in enumerate(draw):
                samples.append((f"{target}-{n}-{i}", n == 0, pool[v]))
    return samples


def production_set(scan, uniform_size=0):
    import uuid

    scan = str(uuid.UUID(scan))
    sql = f"""SELECT json_build_array(i->>'piiType',i->>'piiTypeLabel',i->>'sensitiveValue',
        i->>'sensitiveContext',i->>'maskedContext',i->'startPosition',i->'endPosition',
        e.payload->>'pageTitle',e.attachment_name)
        FROM scan_events e, jsonb_array_elements(e.payload->'detectedPIIs') i
        WHERE e.event_type IN ('item','attachmentItem') AND e.scan_id='{scan}'"""
    cmd = [
        "docker",
        "exec",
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
    key = base64.b64decode(Path(jev.KEK_FILE).read_text().strip())
    groups = defaultdict(dict)
    distinct = set()
    with subprocess.Popen(cmd, stdout=subprocess.PIPE) as proc:
        for line in proc.stdout:
            t, label, sv, sc, masked, start, end, title, attachment = json.loads(line)
            if not uniform_size and t not in TYPES:
                continue
            r = dict(
                pii_type=t,
                pii_label=label or "",
                value=fp.decrypt(sv, key, t, start, end),
                context=fp.decrypt(sc, key, t, start, end),
                masked_context=masked,
                page_title=title,
                attachment_name=attachment,
            )
            h = hashlib.sha256(json.dumps(r, sort_keys=True).encode()).hexdigest()
            group = groups["all" if uniform_size else t]
            if uniform_size:
                distinct.add(h)
            limit = uniform_size or 12
            if len(group) < limit or h < max(group):
                group[h] = r
                if len(group) > limit:
                    del group[max(group)]
        if proc.wait():
            raise RuntimeError("Production sample query failed")
    if uniform_size:
        print("Production population:", len(distinct), "distinct inputs", flush=True)
    return [
        (h, None, r)
        for t in (["all"] if uniform_size else TYPES)
        for h, r in sorted(groups[t].items())
    ]


def original_prompt(r):
    return fp.build_user_prompt(
        r["pii_type"],
        r["pii_label"],
        r["value"],
        r["context"],
        r["masked_context"],
        r["page_title"],
        r["attachment_name"],
    )


def native_prompt(r):
    t = r["pii_type"]
    state = (
        f"Page: {r['page_title'] or ''}\nAttachment: {r['attachment_name'] or ''}\n"
        f"Surrounding text: {r['context'] or r['masked_context'] or ''}\n"
        f"Flagged span: <<<{r['value']}>>>"
    )
    question = (
        f"Does the flagged span contain an instance of {t} in this context? "
        "Test values and well-formed examples count. Classify the span itself. "
        + fp.PII_HINTS.get(t, fp._GENERIC)
    )
    if t == "PASSWORD":
        question += (
            " A pointer to a password vault entry does not contain the password."
        )
    return (
        f"Context:\n{state}\n\nQuestion: {question}\nOptions:\n"
        "(A) Yes, the span contains a valid instance.\n"
        "(B) No, the detector assigned the wrong type or the value is absent.\nAnswer: ("
    )


def decide(session, args, r):
    if args.mode in ("decider", "openjev"):
        prompt = native_prompt(r)
        if args.mode == "openjev":
            instructions, state = compact_input(r)
            user = (
                f"State:\n{state}\n\nQuestion: {instructions}\nOptions:\n"
                "[A] valid: The highlighted span contains an instance of the declared type.\n"
                "[B] false detection: The highlighted span lacks an instance of the declared type.\n\n"
                "Answer with the letter of the best option only."
            )
            if args.read_twice:
                user = user + "\n\n" + user
            prompt = args.chat_template.replace("__DECISION_PAYLOAD__", user)
        elif args.profile == "compact":
            instructions, state = compact_input(r)
            prompt = (
                f"Context:\n{state}\n\nQuestion: {instructions}\nOptions:\n"
                "(A) Valid instance in the highlighted span\n(B) False detection\nAnswer: ("
            )
        body = dict(
            prompt=prompt,
            n_predict=1,
            cache_prompt=False,
            temperature=1.0,
            top_p=1.0,
            top_k=0,
            min_p=0.0,
            repeat_penalty=1.0,
            n_probs=3,
            post_sampling_probs=True,
            logit_bias=[[32, 40.0], [33, 40.0]],
        )
        resp = session.post(args.base + "/completion", json=body, timeout=90)
        resp.raise_for_status()
        top = resp.json()["completion_probabilities"][0]["top_probs"]
        p = {v["id"]: v["prob"] for v in top}
        if not all(p.get(i, 0) > 0 for i in (32, 33)):
            raise ValueError("Missing option probability")
        odds = (math.log(p[32]) - math.log(p[33])) / args.temperature
        return odds >= 0, 1 / (1 + math.exp(-abs(odds)))
    instructions, question = SYSTEM, original_prompt(r)
    if args.profile == "compact":
        instructions, question = compact_input(r)
        instructions += (
            "\nAnswer with one letter only: A = valid instance, B = false detection."
        )
    body = dict(
        model=args.model,
        max_tokens=1,
        temperature=0,
        logprobs=True,
        top_logprobs=5,
        chat_template_kwargs={"enable_thinking": False},
        messages=[
            {"role": "system", "content": instructions},
            {"role": "user", "content": question},
        ],
    )
    resp = session.post(args.base + "/v1/chat/completions", json=body, timeout=90)
    resp.raise_for_status()
    ch = resp.json()["choices"][0]
    a = (ch["message"]["content"] or "").strip()
    if a not in ("A", "B"):
        raise ValueError("No binary answer")
    token = ((ch.get("logprobs") or {}).get("content") or [{}])[0]
    confidence = (
        math.exp(token["logprob"]) if token.get("token", "").strip() == a else None
    )
    return a == "A", confidence


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--base", required=True)
    p.add_argument("--mode", choices=["decider", "openjev", "chat"], required=True)
    p.add_argument("--model", required=True)
    p.add_argument("--temperature", type=float, default=1.0)
    p.add_argument("--profile", choices=["original", "compact"], default="original")
    p.add_argument(
        "--challenge-only",
        action="store_true",
        help="Evaluate on 112 synthetic, English, mixed-type labelled examples",
    )
    p.add_argument(
        "--read-twice",
        action="store_true",
        help="OpenJev repeated-prompt configuration",
    )
    p.add_argument(
        "--random-production",
        action="store_true",
        help="Sample 192 distinct production inputs uniformly",
    )
    p.add_argument("--workers", type=int, default=1, choices=range(1, 9))
    p.add_argument("--scan", required=True)
    p.add_argument("--out", required=True, type=Path)
    args = p.parse_args()
    if urlparse(args.base).hostname != "127.0.0.1":
        p.error("Use a loopback inference endpoint for the local scan")
    if args.random_production:
        groups = {"production-random": production_set(args.scan, uniform_size=192)}
    elif args.challenge_only:
        groups = {"challenge": challenge_set()}
    else:
        groups = {"password": password_set(), "production": production_set(args.scan)}
    session = requests.Session()
    session.trust_env = False
    if args.base == "http://127.0.0.1:8095":
        session.headers["Authorization"] = (
            "Bearer " + Path(jev.KEY_FILE).read_text().strip()
        )
    if args.mode in ("decider", "openjev"):
        for letter, token in (("A", 32), ("B", 33)):
            resp = session.post(
                args.base + "/tokenize",
                json={"content": letter, "add_special": False},
                timeout=10,
            )
            resp.raise_for_status()
            assert resp.json()["tokens"] == [token]
    if args.mode == "openjev":
        resp = session.post(
            args.base + "/apply-template",
            json={
                "messages": [{"role": "user", "content": "__DECISION_PAYLOAD__"}],
                "chat_template_kwargs": {"enable_thinking": False},
            },
            timeout=10,
        )
        resp.raise_for_status()
        args.chat_template = resp.json()["prompt"]
        assert args.chat_template.count("__DECISION_PAYLOAD__") == 1
    warmup = dict(
        next(iter(groups.values()))[0][2],
        value="<PASSWORD>",
        context="Enter <PASSWORD> here",
        masked_context="",
        page_title="Warmup",
        attachment_name="",
    )
    decide(session, args, warmup)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    summary = {}

    def evaluate(sample):
        sid, gold, r = sample
        start = time.perf_counter()
        try:
            ans, conf = decide(session, args, r)
        except (requests.RequestException, ValueError, KeyError, IndexError) as exc:
            ans, conf = None, None
            print("invalid", type(exc).__name__, flush=True)
        return dict(
            id=sid,
            entity=r["pii_type"],
            gold=gold,
            answer=ans,
            confidence=conf,
            seconds=time.perf_counter() - start,
            model=args.model,
            profile=args.profile,
        )

    with (
        args.out.open("x", encoding="utf-8") as f,
        ThreadPoolExecutor(max_workers=args.workers) as pool,
    ):
        for group, samples in groups.items():
            random.Random(29).shuffle(samples)
            times, counts = [], Counter()
            start = time.perf_counter()
            for rec in pool.map(evaluate, samples):
                times.append(rec["seconds"])
                counts[str((rec["gold"], rec["answer"]))] += 1
                rec["group"] = group
                f.write(json.dumps(rec) + "\n")
                f.flush()
            wall = time.perf_counter() - start
            summary[group] = dict(count=len(times), seconds=wall, workers=args.workers)
            print(
                group,
                len(times),
                counts,
                "seconds",
                round(wall, 2),
                "p50",
                round(statistics.median(times), 3),
                flush=True,
            )
    args.out.with_suffix(".timing.json").write_text(
        json.dumps(summary, indent=2) + "\n"
    )


if __name__ == "__main__":
    main()
