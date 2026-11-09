"""Run the pre-registered discovery study (or a slice of it) with one policy.

Usage:
  python run_study.py --out DIR [--policy discovery-scripted|discovery-fake-reasoner|reason]
                      [--arms a,b] [--cases n1,n2] [--seeds 0,1,2]
                      [--route baseten|meta|muse --model NAME [--effort E] [--max-tokens N]
                       [--tokens-limit N] [--system-role developer|system]]
                      [--memory-corpus PASS_DIR [PASS_DIR ...]]

Supersedes ``smoke.py`` (kept as the record of the seed-0 smoke pass). Every run is
``BenchEnvironment.run`` on a case of ``example.toml`` under one arm and seed, and writes into DIR, never the
checkout:

* ``runs/<arm>/<case>/seed-N/``: each run's workbook, config, endpoint and, for a policy with a reasoner,
  ``reasoner.jsonl`` (every reply, recorded below the token meter);
* ``rows.jsonl``: one ``EndpointRow`` per finished run, written as it finishes;
* ``timing.csv``: seed, case, arm, wall seconds, simulations, steps, tokens, status (failed runs included);
* ``errors.jsonl``: one record per run that raised (the pass continues);
* ``summary.json``: ``summarise(rows)`` plus a ``pass`` block (policy, route, model, seeds, runs, errors,
  wall seconds, total tokens, corpus size);
* ``corpus.json`` (with ``--memory-corpus``): the seed corpus manifest, ``build_corpus.py``'s output.

``--memory-corpus`` (OQ-10, 2026-11-08) seeds every memory-on run's retrieval memory with the notes of
finished passes (``build_corpus.py``); before each run the entries of the case's own family are dropped,
so a run never recalls its own task, and the bench still refuses a same-family entry as the guard. The
corpus is fixed for the pass, so runs stay independent. Arms with memory off (``null_memory``, ``bare``)
ignore it.

Policies: ``discovery-scripted`` is the fixed no-LLM plan; ``discovery-fake-reasoner`` is the same plan
driven through the reason lane from the rendered text only (no network); ``reason`` asks a live model and
refuses to start unless ``AUTOPHYS_ALLOW_LIVE_REASON=1``. The driver never reads key files or prints the
environment: the SDK reads ``AUTOPHYS_REASON_URL``, ``BASETEN_API_KEY`` or ``MODEL_API_KEY`` itself.
Progress goes to stdout (one line per run start and finish); keeping a log is the caller's job.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import sys
import time
import traceback
from dataclasses import asdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
POLICIES = ("discovery-scripted", "discovery-fake-reasoner", "reason")
LIVE_GATE = "AUTOPHYS_ALLOW_LIVE_REASON"


def _clean(v):
    """JSON-safe: non-finite floats become null (rows hold NaN RMSE for runs without an estimate)."""
    if isinstance(v, float) and not math.isfinite(v):
        return None
    if isinstance(v, dict):
        return {k: _clean(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_clean(x) for x in v]
    return v


def _append(path: Path, record: dict) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(_clean(record), sort_keys=True) + "\n")


def _names(text: str | None) -> list[str] | None:
    return None if text is None else [x.strip() for x in text.split(",") if x.strip()]


def _seeds(text: str) -> list[int]:
    try:
        seeds = [int(x) for x in _names(text) or []]
    except ValueError:
        raise argparse.ArgumentTypeError(f"seeds must be integers: {text!r}") from None
    if not seeds or any(s < 0 for s in seeds):
        raise argparse.ArgumentTypeError("give at least one seed >= 0")
    return seeds


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="run_study.py", description=__doc__.strip().splitlines()[0])
    p.add_argument("--out", required=True, help="evidence directory (must not already contain runs/)")
    p.add_argument("--policy", choices=POLICIES, default="discovery-scripted")
    p.add_argument("--arms", help="comma-separated arms (default: every arm of BenchEnvironment.arms)")
    p.add_argument("--cases", help="comma-separated case names (default: every case of example.toml)")
    p.add_argument("--seeds", type=_seeds, default=[0], help="comma-separated seeds (default 0)")
    live = p.add_argument_group("reason policy (live model)")
    live.add_argument("--route", choices=("baseten", "meta", "muse"), default="baseten")
    live.add_argument("--model", help="model name (required for --policy reason)")
    live.add_argument("--effort", help="reasoning effort sent to the model")
    live.add_argument("--max-tokens", type=int, help="completion budget per decision")
    live.add_argument("--tokens-limit", type=int,
                      help="token meter limit per run, every arm (overrides [discovery.limits] tokens)")
    live.add_argument("--system-role", choices=("developer", "system"),
                      help="role the system prompt is sent as (GLM needs system)")
    p.add_argument("--memory-corpus", nargs="+", metavar="PASS_DIR",
                   help="finished pass directories whose run notes seed every memory-on run (OQ-10)")
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.policy == "reason":
        if os.environ.get(LIVE_GATE) != "1":
            print(f"--policy reason calls a live model and spends money; set {LIVE_GATE}=1 to allow it",
                  file=sys.stderr)
            return 2
        if not args.model:
            print("--policy reason requires --model", file=sys.stderr)
            return 2
    elif any(v is not None for v in (args.model, args.effort, args.max_tokens, args.system_role)):
        print("--model, --effort, --max-tokens and --system-role apply to --policy reason only", file=sys.stderr)
        return 2
    if args.tokens_limit is not None and args.tokens_limit < 0:
        print("--tokens-limit must be >= 0", file=sys.stderr)
        return 2

    out = Path(args.out).expanduser().resolve()
    if (out / "runs").exists():
        print(f"{out / 'runs'} exists: a pass writes a fresh evidence directory", file=sys.stderr)
        return 2

    from autophys.backtest import Backtest
    from autophys.discovery.bench import BenchEnvironment, summarise

    b = Backtest.load_dir(HERE)
    BenchEnvironment.check_backtest(b)
    limits = dict(b.discovery.get("limits") or {})
    if args.tokens_limit is not None:
        limits["tokens"] = args.tokens_limit
    env = BenchEnvironment(b.discovery, out / "runs", limits=limits or None)
    corpus: list = []
    if args.memory_corpus:
        from build_corpus import corpus_entries, manifest

        families = {c.name: c.discovery.family for c in b.cases if c.discovery is not None}
        corpus = corpus_entries(args.memory_corpus, families=families)
        if not corpus:
            print("--memory-corpus: no run notes found under the given pass directories", file=sys.stderr)
            return 2
    arms = _names(args.arms) or list(env.arms)
    cases = _names(args.cases) or [c.name for c in b.cases]
    unknown = [a for a in arms if a not in env.arms] + [c for c in cases if c not in {x.name for x in b.cases}]
    if unknown:
        print(f"unknown arm or case: {', '.join(unknown)} (arms: {', '.join(env.arms)}; "
              f"cases: {', '.join(c.name for c in b.cases)})", file=sys.stderr)
        return 2

    options: dict = {}
    if args.policy == "reason":
        from autophys.reasoner import ModelSpec

        if args.system_role is not None:  # read by ChatReasoner (reason_policy builds it from the spec)
            os.environ["AUTOPHYS_REASON_SYSTEM_ROLE"] = args.system_role
        options["model_spec"] = ModelSpec("policy", args.route, args.model, args.effort, args.max_tokens)

    out.mkdir(parents=True, exist_ok=True)
    if corpus:
        (out / "corpus.json").write_text(json.dumps(manifest(corpus), indent=1, sort_keys=True) + "\n")
    rows_path, errors_path, timing_path = out / "rows.jsonl", out / "errors.jsonl", out / "timing.csv"
    label = f"{args.policy}" + (f" {args.route}/{args.model}" if args.policy == "reason" else "")
    print(f"[{time.strftime('%H:%M:%S')}] pass {label}: {len(args.seeds)} seed(s) x {len(cases)} case(s) x "
          f"{len(arms)} arm(s) into {out}", flush=True)
    rows, errors = [], 0
    t_pass = time.perf_counter()
    with timing_path.open("w", newline="", encoding="utf-8") as tf:
        timing = csv.writer(tf)
        timing.writerow(["seed", "case", "arm", "wall_s", "simulations", "steps", "tokens", "status"])
        tf.flush()
        for seed in args.seeds:
            for name in cases:
                ref = b.reference(b.case(name))
                fam = b.case(name).discovery.family
                env.memory_corpus = tuple(e for e in corpus if e.family != fam)  # never the case's own family
                for arm in arms:
                    print(f"[{time.strftime('%H:%M:%S')}] start {name} / {arm} seed {seed}", flush=True)
                    t0 = time.perf_counter()
                    try:
                        row = env.run(ref, arm, seed, policy=args.policy, **options)
                    except Exception as e:  # one failed run must not stop the pass
                        wall = time.perf_counter() - t0
                        errors += 1
                        _append(errors_path, {"case": name, "arm": arm, "seed": seed, "wall_s": wall,
                                              "error": f"{type(e).__name__}: {e}",
                                              "traceback": traceback.format_exc()})
                        timing.writerow([seed, name, arm, f"{wall:.3f}", "", "", "", "error"])
                        tf.flush()
                        print(f"[{time.strftime('%H:%M:%S')}] ERROR {name} / {arm} seed {seed} after {wall:.1f}s: "
                              f"{type(e).__name__}: {e}", flush=True)
                        continue
                    wall = time.perf_counter() - t0
                    rows.append(row)
                    _append(rows_path, asdict(row))
                    timing.writerow([seed, name, arm, f"{wall:.3f}", row.spent.get("simulations"),
                                     row.spent.get("steps"), row.spent.get("tokens"), row.status])
                    tf.flush()
                    print(f"[{time.strftime('%H:%M:%S')}] done {name} / {arm} seed {seed}: {row.status} "
                          f"recovered={row.recovered} wrong={row.wrong_claim} false_support={row.false_support} "
                          f"rmse={row.test_rmse:.4g} tokens={row.spent.get('tokens')} {wall:.1f}s", flush=True)
    summary = summarise(rows) if rows else {"arms": {}, "differences": {}}
    summary["pass"] = {"policy": args.policy, "route": args.route if args.policy == "reason" else None,
                       "model": args.model, "seeds": args.seeds, "arms": arms, "cases": cases,
                       "runs": len(rows), "errors": errors, "wall_s": time.perf_counter() - t_pass,
                       "tokens": sum(float(r.spent.get("tokens") or 0) for r in rows),
                       "tokens_limit": env.limits.get("tokens"),
                       "memory_corpus": {"passes": args.memory_corpus or [], "entries": len(corpus)}}
    (out / "summary.json").write_text(json.dumps(_clean(summary), sort_keys=True, indent=1) + "\n")
    print(f"[{time.strftime('%H:%M:%S')}] pass finished: {len(rows)} runs, {errors} errors, "
          f"{summary['pass']['wall_s']:.0f}s, {summary['pass']['tokens']:.0f} tokens", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
