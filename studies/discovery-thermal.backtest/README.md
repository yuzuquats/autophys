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

## Running the study (later)

```python
from autophys.backtest import Backtest
from autophys.discovery.bench import BenchEnvironment, summarise

b = Backtest.load_dir("studies/discovery-thermal.backtest")
BenchEnvironment.check_backtest(b)
env = BenchEnvironment(b.discovery, root="<evidence dir outside the checkout>")
rows = [env.run(b.reference(c), arm, seed, policy="reason", reasoner_replay=None)
        for arm in env.arms for c in b.cases for seed in range(10)]
print(summarise(rows))
```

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
