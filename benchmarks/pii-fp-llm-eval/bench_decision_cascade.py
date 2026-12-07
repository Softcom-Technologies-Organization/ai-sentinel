"""Run Decider 4B and Gemma E2B in two GPU batches, then arbitrate disagreements on Speedy."""

import argparse
import json
import os
import random
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import requests

import bench_typed_decisions as bench


MODELS = [
    (
        "decider4",
        "Mapika--decider-4b-GGUF",
        "d3a78581751d518bbfa9e871a6d84059554d53c5",
        "decider-4b-v3-Q4_K_M.gguf",
        "decider",
        2.098,
    ),
    (
        "gemma",
        "unsloth--gemma-4-E2B-it-GGUF",
        "0314792d7f1f7e229411f620751375812bb9faf2",
        "gemma-4-E2B-it-IQ4_XS.gguf",
        "chat",
        1.0,
    ),
]


@contextmanager
def local_model(spec):
    name, repo, revision, filename, mode, temperature = spec
    cache = Path.home() / ".cache"
    weights = (
        cache
        / "huggingface/hub"
        / ("models--" + repo)
        / "snapshots"
        / revision
        / filename
    )
    if not weights.is_file():
        raise FileNotFoundError(weights)
    back = cache / "lm-studio/extensions/backends"
    exe = back / "llama.cpp-win-x86_64-nvidia-cuda12-avx2-2.73.0/llama-server.exe"
    env = os.environ.copy()
    env["PATH"] = (
        str(back / "vendor/win-llama-cuda12-vendor-v2") + os.pathsep + env["PATH"]
    )
    base = "http://127.0.0.1:18437"
    cmd = [
        str(exe),
        "-m",
        str(weights),
        "--alias",
        name,
        "--host",
        "127.0.0.1",
        "--port",
        "18437",
        "-ngl",
        "99",
        "-c",
        "4096",
        "-np",
        "1",
        "-b",
        "512",
        "-ub",
        "256",
        "--cache-ram",
        "0",
        "--no-warmup",
    ]
    proc = subprocess.Popen(
        cmd,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    session = requests.Session()
    session.trust_env = False
    try:
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"{name} exited during startup")
            try:
                response = session.get(base + "/v1/models", timeout=1)
                if response.ok and any(
                    m["id"] == name for m in response.json()["data"]
                ):
                    break
            except requests.ConnectionError:
                pass
            time.sleep(0.25)
        else:
            raise TimeoutError(name)
        yield (
            session,
            SimpleNamespace(
                model=name,
                base=base,
                mode=mode,
                temperature=temperature,
                profile="compact",
            ),
        )
    finally:
        session.close()
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=20)


def timed_vote(session, cfg, r):
    start = time.perf_counter()
    try:
        answer, _ = bench.decide(session, cfg, r)
    except (requests.RequestException, ValueError, KeyError, IndexError):
        answer = None
    return answer, time.perf_counter() - start


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--set",
        choices=["password", "production", "challenge", "production-random"],
        required=True,
    )
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--scan", required=True)
    args = p.parse_args()
    start = time.perf_counter()
    samples = {
        "password": bench.password_set,
        "challenge": bench.challenge_set,
        "production-random": lambda: bench.production_set(args.scan, uniform_size=192),
        "production": lambda: bench.production_set(args.scan),
    }[args.set]()
    random.Random(29).shuffle(samples)
    ready = time.perf_counter()
    votes = {sid: [] for sid, _, _ in samples}
    records = []
    args.out.parent.mkdir(exist_ok=True, parents=True)
    with args.out.open("x", encoding="utf8") as out:
        for spec in MODELS:
            with local_model(spec) as (session, cfg):
                for sid, _, r in samples:
                    votes[sid].append(timed_vote(session, cfg, r))
        with requests.Session() as session:
            session.trust_env = False
            session.headers["Authorization"] = (
                "Bearer " + Path(bench.jev.KEY_FILE).read_text().strip()
            )
            cfg = SimpleNamespace(
                model="qwen3.8-flash-next-sc117-iq3_xxs",
                base="http://127.0.0.1:8095",
                mode="chat",
                profile="original",
            )
            for sid, gold, r in samples:
                (a, ta), (b, tb) = votes[sid]
                fallback = a is None or a != b
                answer, tc = timed_vote(session, cfg, r) if fallback else (a, 0)
                rec = dict(
                    id=sid,
                    group=args.set,
                    entity=r["pii_type"],
                    gold=gold,
                    decider=a,
                    gemma=b,
                    answer=answer,
                    fallback=fallback,
                    seconds=ta + tb + tc,
                )
                out.write(json.dumps(rec) + "\n")
                records.append(rec)
        stop = time.perf_counter()
        summary = dict(
            count=len(samples),
            fallback=sum(r["fallback"] for r in records),
            invalid=sum(r["answer"] is None for r in records),
            input_seconds=ready - start,
            inference_wall_seconds=stop - ready,
            total_wall_seconds=stop - start,
        )
        print(json.dumps(summary), flush=True)
    args.out.with_suffix(".summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf8"
    )


if __name__ == "__main__":
    main()
