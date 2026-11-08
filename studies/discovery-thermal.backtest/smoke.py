"""One-seed smoke pass of the pre-registered discovery study, with the scripted discovery policy.

Usage: python smoke.py EVIDENCE_DIR [SEED]

Runs every case of ``hidden/cases.toml`` under every arm of ``BenchEnvironment.arms`` with policy
``discovery-scripted`` (no reasoner, no LLM, CPU only) and writes into EVIDENCE_DIR, never the checkout:

* ``runs/<arm>/<case>/seed-N/``: each run's workbook, config and endpoint (``BenchEnvironment.open_run``);
* ``rows.jsonl``: one ``EndpointRow`` per finished run, written as it finishes;
* ``timing.csv``: case, arm, wall seconds, simulations, steps, status (failed runs included);
* ``errors.jsonl``: one record per run that raised (the pass continues);
* ``summary.json``: ``summarise(rows)`` once every run has finished.

EVIDENCE_DIR must not contain an earlier pass's ``runs/`` (every run is fresh).
"""

from __future__ import annotations

import csv
import json
import math
import sys
import time
import traceback
from dataclasses import asdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
POLICY = "discovery-scripted"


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


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3):
        print(__doc__.strip().splitlines()[2], file=sys.stderr)
        return 2
    out = Path(argv[1]).expanduser().resolve()
    seed = int(argv[2]) if len(argv) == 3 else 0
    from autophys.backtest import Backtest
    from autophys.discovery.bench import BenchEnvironment, summarise

    out.mkdir(parents=True, exist_ok=True)
    if (out / "runs").exists():
        print(f"{out / 'runs'} exists: a smoke pass writes a fresh evidence directory", file=sys.stderr)
        return 2
    b = Backtest.load_dir(HERE)
    BenchEnvironment.check_backtest(b)
    env = BenchEnvironment(b.discovery, out / "runs")
    rows_path, errors_path, timing_path = out / "rows.jsonl", out / "errors.jsonl", out / "timing.csv"
    rows = []
    t_pass = time.perf_counter()
    with timing_path.open("w", newline="", encoding="utf-8") as tf:
        timing = csv.writer(tf)
        timing.writerow(["case", "arm", "wall_s", "simulations", "steps", "status"])
        tf.flush()
        for case in b.cases:
            ref = b.reference(case)
            for arm in env.arms:
                print(f"[{time.strftime('%H:%M:%S')}] start {case.name} / {arm} seed {seed}", flush=True)
                t0 = time.perf_counter()
                try:
                    row = env.run(ref, arm, seed, policy=POLICY)
                except Exception as e:  # one failed run must not stop the pass
                    wall = time.perf_counter() - t0
                    _append(errors_path, {"case": case.name, "arm": arm, "seed": seed, "wall_s": wall,
                                          "error": f"{type(e).__name__}: {e}", "traceback": traceback.format_exc()})
                    timing.writerow([case.name, arm, f"{wall:.3f}", "", "", "error"])
                    tf.flush()
                    print(f"[{time.strftime('%H:%M:%S')}] ERROR {case.name} / {arm} after {wall:.1f}s: "
                          f"{type(e).__name__}: {e}", flush=True)
                    continue
                wall = time.perf_counter() - t0
                rows.append(row)
                _append(rows_path, asdict(row))
                timing.writerow([case.name, arm, f"{wall:.3f}", row.spent.get("simulations"),
                                 row.spent.get("steps"), row.status])
                tf.flush()
                print(f"[{time.strftime('%H:%M:%S')}] done {case.name} / {arm}: {row.status} "
                      f"recovered={row.recovered} wrong={row.wrong_claim} false_support={row.false_support} "
                      f"rmse={row.test_rmse:.4g} {wall:.1f}s", flush=True)
    summary = summarise(rows) if rows else {"arms": {}, "differences": {}}
    summary["pass"] = {"policy": POLICY, "seed": seed, "runs": len(rows),
                       "errors": len(b.cases) * len(env.arms) - len(rows),
                       "wall_s": time.perf_counter() - t_pass}
    (out / "summary.json").write_text(json.dumps(_clean(summary), sort_keys=True, indent=1) + "\n")
    print(f"[{time.strftime('%H:%M:%S')}] pass finished: {len(rows)} runs, "
          f"{summary['pass']['errors']} errors, {summary['pass']['wall_s']:.0f}s", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
