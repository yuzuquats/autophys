# discovery-thermal.backtest

The thermal family of the discovery harness's pre-registered A/B study
(`autophys.project.docs/content/discovery-harness.md`, "Pre-registered study
protocol"). The study itself has not been run; only the scripted smoke passes
below have, by operator authorisation.

The model is told `thermal_rc` (`[system]` and `[discovery] root`). Each case's
hidden truth is either in the grammar (grammar text, scored for structure
recovery) or outside it (a simulator in `truths.py`, scored for held-out
prediction only):

| Case | Family | Truth | In grammar | Correct end |
| ---- | ------ | ----- | ---------- | ----------- |
| `planted-offset` | thermal-offset | thermal_rc + 0.3 K sensor offset (`add_offset`) | yes | that structure supported |
| `null-twin` | thermal-offset | plain thermal_rc | yes | no refinement supported (`root`) |
| `quantized-offset` | thermal-offset | 0.3 K offset through a 0.2 K converter | no | none (prediction only) |
| `planted-lag` | thermal-lag | 30 s first-order sensor lag (`add_state`) | yes | that structure supported |
| `transport-delay` | thermal-lag | 20 s pure sensor delay | no | none (prediction only) |
| `out-of-grammar` | thermal-nonlinear | `R(T) = R0 (1 + 0.02 (T - Ta))` | no | none (prediction only) |

Every family has an out-of-grammar case, so grammar closure cannot favour the
harness arm (`BenchEnvironment.check_backtest` refuses a case list that breaks
this).

## Running: `run_study.py`

```sh
python run_study.py --out EVIDENCE_DIR [--policy discovery-scripted|discovery-fake-reasoner|reason] \
    [--arms full,bare] [--cases planted-offset,null-twin] [--seeds 0,1,2]
# live model (spends money):
AUTOPHYS_ALLOW_LIVE_REASON=1 python run_study.py --out EVIDENCE_DIR --policy reason \
    --route baseten --model MODEL [--effort low] [--max-tokens N] [--tokens-limit N] [--system-role system]
```

It runs every selected (seed, case, arm) through `BenchEnvironment.run` and
writes `runs/<arm>/<case>/seed-N/` (workbook, config, endpoint and, for a
policy with a reasoner, `reasoner.jsonl`), `rows.jsonl`, `timing.csv`,
`errors.jsonl` and `summary.json` (`summarise(rows)` plus a `pass` block with
the policy, route, model, seeds, runs, errors, wall time and total tokens) into
EVIDENCE_DIR, never the checkout. A failed run is recorded and the pass
continues; EVIDENCE_DIR must not already hold `runs/`. Defaults: every arm,
every case, seed 0. Keep stdout as the log. It supersedes `smoke.py`, which
stays as the record of the seed-0 smoke passes.

What each policy proves:

* `discovery-scripted`: the plumbing. A fixed plan read from the facts dict,
  no reasoner (`synthetic.DiscoveryScriptedPolicy`).
* `discovery-fake-reasoner`: the reason lane end to end without a model. The
  same plan, driven by `heuristic.DiscoveryHeuristicResponder` through
  `ReasonLanePolicy` and a `FakeReasoner`, reading only the rendered
  diagnostics; its replies are recorded and metered like a live model's.
  `tests/discovery/test_fake_discovery.py` checks it takes the scripted plan's
  decisions, so a difference here means the text lost a fact.
* `reason`: a live model behind the same lane. It refuses to start unless
  `AUTOPHYS_ALLOW_LIVE_REASON=1` (exit 2). The driver never reads key files or
  prints the environment; the SDK reads `AUTOPHYS_REASON_URL`,
  `BASETEN_API_KEY` or `MODEL_API_KEY` itself. `--tokens-limit` replaces
  `[discovery.limits] tokens` for every arm, and `--system-role system` is for
  GLM models behind the OpenAI-compatible gateway, which reject the
  `developer` role.

Every arm runs: `synthetic.apply_arm` turns an arm's configuration into a
`DiscoveryConfig` (`autophys.discovery.config`) on the project, and `bare`
leaves discovery disabled (the calibration action set).

## Why it is not under `examples/`

`build.rs` embeds every file under `examples/` (tracked or untracked) into the
`autophys` binary as a built-in example, and the Rust reader ignores
`[case.NAME.discovery]`, so `autophys bench` would generate every case's data
from plain `thermal_rc` and score a different study. It also changes the
built-in example list a Rust test pins. Move it to `examples/` once the Rust
reader honours per-case truths.

## Smoke pass: `smoke.py`

`python smoke.py EVIDENCE_DIR [SEED]` runs every case under every arm once with
the `discovery-scripted` policy (`autophys.synthetic.DiscoveryScriptedPolicy`:
no reasoner, CPU only) and writes `runs/`, `rows.jsonl`, `timing.csv`,
`errors.jsonl` and `summary.json` into EVIDENCE_DIR, never into the checkout or
the working directory. It checks the plumbing, not the harness's quality: the
policy is a fixed plan, so the five discovery arms differ only where that plan
reaches the seam an arm swaps.

Seed 0, 2026-11-08, rwc-dev-01, operator-authorised (evidence under
`~/workspace/fleet/evidence/autophys-discovery-20261108/`):

* `smoke-seed0/` (first plan, superseded): 36 runs, 0 errors, 198 s. The plan
  scored refinements on the 120 s `step_short` run alone, where `R` is not
  identified and nothing was adoptable, so every discovery run abstained.
* `smoke-seed0-v2/` (data first, k = 4): 36 runs, 0 errors, 894 s. `full`
  recovers planted-offset and null-twin (2/2 validated in-grammar runs), abstains
  on the other four, makes no wrong claim and supports nothing false; held-out
  RMSE mean 0.160 against `bare`'s 0.369. `null_claim` is demoted by rule 9 on
  planted-offset as designed. planted-lag is recovered only under
  `random_designer` (its `sine_fast` request; after the disagreement designer's
  `pulse`, the `add_state1` fit stays inadequate), in 369 s. `linear_search` and
  `null_memory` equal `full`: one expansion and no recall never reach those seams.

## End-to-end passes, 2026-11-08

Seed 0, operator-authorised, evidence under `~/workspace/fleet/evidence/autophys-discovery-20261108/` on rwc-dev-01:

* `fake-reasoner-seed0/`: `discovery-fake-reasoner`, every arm; 36 runs, 0 errors, 917 s, 821,766 tokens; equals `smoke-seed0-v2` row for row.
* `glm-seed0/`: `reason` with glm-5.3-flash, arms full and bare; 12 runs, 0 errors, 1702 s, 337,985 tokens.
* `spark-seed0/`: `reason` with muse-spark-1.3, arms full and bare; 12 runs, 0 errors, 9398 s, 669,402 tokens.

Results and reading: `autophys.project.docs/content/discovery-harness.md`, "End-to-end validation, 2026-11-08".

## Seeded memory (OQ-10, 2026-11-08)

`build_corpus.py PASS_DIR...` turns the run notes of finished passes into a memory corpus (one entry per
note, labelled with the run's family); `run_study.py --memory-corpus PASS_DIR...` seeds every memory-on
run with it, dropping the case's own family first, and writes the manifest to `corpus.json`. The scripted
plan recalls once before proposing, so every discovery arm exercises the seam.

* `fake-memory-seed0/`: `discovery-fake-reasoner`, planted-offset, arms full and null_memory, corpus from
  `spark-seed0` + `glm-seed0` (12 notes); full recalled three lag-family notes, null_memory none;
  2 runs, 0 errors, 905 s.
* `haiku-seed0/`: `reason` with claude-haiku-5-5, arms full and bare, three cases, OQ-10 corpus; 6 runs, 0 errors, 1016 s, 624,908 tokens (OQ-11 probe).
