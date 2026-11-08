# discovery-thermal.backtest

The thermal family of the discovery harness's pre-registered A/B study
(`autophys.project.docs/content/discovery-harness.md`, "Pre-registered study
protocol"). Nothing here has been run: by operator direction the build is code
and unit tests only.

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

Discovery arms other than `bare` need lane E's `DiscoveryConfig`
(`autophys.discovery.config`) and investigation wiring; until then they raise
`ToolError("discovery config not available yet")`.

## Why it is not under `examples/`

`build.rs` embeds every file under `examples/` (tracked or untracked) into the
`autophys` binary as a built-in example, and the Rust reader ignores
`[case.NAME.discovery]`, so `autophys bench` would generate every case's data
from plain `thermal_rc` and score a different study. It also changes the
built-in example list a Rust test pins. Move it to `examples/` once the Rust
reader honours per-case truths.
