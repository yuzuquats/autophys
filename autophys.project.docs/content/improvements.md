# Improvements: a running list

Status: started 2026-11-04 by autophys/py. Any session may add an item.

Each item is something found while working that should get better but has
not been scheduled. It belongs here, not in a task board or a chat thread.
- **Adding one:** append a row with the next number, where it was found
  (a commit, page or evidence path), its owner, and a state.
- **Finishing one:** set the state to `done` with the commit that fixed it.
  Leave the row in place; never renumber.
- **Not here:** decisions belong in [decisions.md](decisions.md), and
  scheduled work belongs in its own plan page.

States: `open`, `in progress`, `done`, `won't do` (with a reason).

## Measured-data ingest

Found in the first real-data run, Onori M50T HPPC
([sdk.md](sdk.md), "First real-data investigation").

```review-table
| # | Improvement | Found in | Owner | State |
| - | ----------- | -------- | ----- | ----- |
| 1 | Accept measured time stamps: today a CSV must start at t = 0 and equal `time_grid(settings)` to 1e-9, so each real measurement must become its own catalog experiment carrying its times | 717980d | autophys/py | open |
| 2 | Import measured inputs (for example current) from the CSV for user projects; `read_csv` maps only `t` and the outputs | 717980d | autophys/py | open |
| 3 | A battery model for real cells: an OCV table, capacity and a measured current profile from settings, instead of `battery_ecm`'s fixed values and three waveforms | 717980d | autophys/py | open |
| 4 | Don't require `kind` on a measured window that has no generator | 717980d | autophys/py | open |
| 5 | Import long logs: CSVs are capped at 1 MiB and 10,000 rows, so a 55,257-row HPPC log has to be windowed by hand | 717980d | autophys/py | open |
| 6 | Vendor formats and conventions: a reader for Arbin `.xlsx` (stdlib only), and a declared current sign convention | 717980d | autophys/py | open |
| 7 | Store display manifests in local workbooks, not only through `HttpStore`, so local projects get labels and units in the UI (`display: null` today) | 717980d | autophys/py + autophys/rs | open |
```

## Muse and the MCP plugin

```review-table
| # | Improvement | Found in | Owner | State |
| - | ----------- | -------- | ----- | ----- |
| 8 | `plugins/muse-autophys/build.py` emits `["sh", "mcp-stdio.sh"]`, which Muse can't start, because it launches stdio servers in the workspace directory; `["./mcp-stdio.sh"]` works | a285c85; `~/.local/state/autophys/evidence/muse-smoke-20261104/` | MCP integration owner | open |
| 9 | Verify whether Muse Spark and Wonder accept images; until then `images=True` is an unverified assertion | d9946f9 | autophys/py | open |
| 10 | The laptop's Muse login is in a Keychain that is locked over SSH, so live runs go through rwc-dev-01's Muse instead | a285c85 | operator | open |
```

## Cross-SDK consistency

```review-table
| # | Improvement | Found in | Owner | State |
| - | ----------- | -------- | ----- | ----- |
| 11 | A step's `error` text differs: Python prefixes the exception class (`ReasonerError: `), Rust writes the bare message. It is free text and not validated | d9946f9 | autophys/py + autophys/rs | open |
```

## Tests and tooling

```review-table
| # | Improvement | Found in | Owner | State |
| - | ----------- | -------- | ----- | ----- |
| 12 | Find and fix the suspected flaky Python test (operator request). Not reproduced in 42 runs (serial, cross-writer, 4x parallel, shuffled order); no fix without a failure. Reopen with a failing run | `~/.local/state/autophys/evidence/flaky-20261104/`, [sdk.md](sdk.md) | autophys/py | done |
| 13 | The opt-in cross-writer tests rely on wall-clock windows (`2.9 <= elapsed < 4`) and a fixed 0.3 s sleep before a waiter subscribes | `sdks/python/tests/test_cross_writer.py:123,182` | autophys/py | open |
| 14 | Headless UI checks on rwc-dev-01 (ARM64): the cached `chrome-headless-shell` is x86-64, so only Playwright's Chromium with `--no-sandbox` runs | 717980d | autophys/ui | open |
| 15 | Agents can't confirm views in the live UI since `/app` requires an email and password sign-in | 717980d | operator + autophys/ui | open |
| 16 | `test_backtest.py::test_a_dataset_case_replays_recorded_runs` and `::test_urls_are_fetched_once_into_the_data_directory` fail on rwc-dev-01 with numpy 2.x: the test fixture writes `np.float64(0.0)` into a CSV cell (`str()` of a numpy scalar), which `read_csv` refuses at `backtest.py:455`. Cast to `float` in the fixture writer | discovery-harness baseline run, 2026-11-08 | autophys/py | open |
| 17 | `proposed` hypothesis record lacks `production_cost`; resume recomputes it from `PRODUCTION_COSTS` (`harness._restore_production_costs`); add the field to the payload in both SDKs and the vectors. Fixed (operator OQ-1): `proposed.production_cost` is a required finite number >= 0 in schema 0 (no migration: experimental, no real records); both folds refuse a `proposed` without it; resume reads it back, beliefs equal the live run bit for bit; workaround deleted | discovery lane E, 2026-11-08 | autophys | done (lane J) |
| 18 | `designer.compile_for` uses `dataclasses.replace(spec, observables=...)`, refused by `FormulaGrammar` (worked around in `_MeteredGrammar`); `Designer.rank` lacks the declared `observations=` kwarg | discovery lane E, 2026-11-08 | autophys | open |
| 19 | compiled simulators have no per-simulation timeout; `add_state` refinements can take 24–100 s per fit. Fixed: `FormulaGrammar.compile(..., timeout_s=)` raises `SimulationTimeout` (a `SimulationError`) from the RHS past the limit; `discovery.simulation_timeout_s` (default 20 s, always on) reaches every harness compile; a fit that times out retires the node (discovery-harness E-11) | discovery lane E, 2026-11-08 | autophys | done (lane L) |
| 20 | data attached for a new measurement channel is not an output of the incumbent, so its fit fails; `approve(settings)` goes through `sim.experiment` | discovery lane E, 2026-11-08 | autophys | open |
| 21 | supported claims reach e ≈ 1e304 (the finite cap) in the smoke pass; cap cumulative e lower (e.g. 1e30) or store log e so the record stays meaningful | smoke seed 0 v2, 2026-11-08 | autophys | open |
| 22 | `add_state` child is inadequate (p=0) after the disagreement designer's `pulse` but scored (p=0.32) after `sine_fast`; inspect the lag fit's initial state / solver max_step and whether the designer should weigh adequacy risk | smoke seed 0 v2, 2026-11-08 | autophys | open |
| 23 | `add_term` refinements sometimes fail to score (NaN in the fit) and are retired; bound the new parameter or guard the fit | smoke seed 0 v2, 2026-11-08 | autophys | open |
| 24 | the bench token meter (`MeteredReasoner` on the run's `Ledger`) raises `BudgetExhausted` inside `policy.decide`, which `Investigation.run` does not catch (only `ReasonerError`/`DecisionError`), so a `reason` run that reaches `[discovery.limits] tokens` crashes with no outcome record instead of finishing `budget_exhausted`; `run_study.py` records it as an error | discovery lane K, 2026-11-08 | autophys | done (orchestrator, 2026-11-08: `Investigation.run` catches `BudgetExhausted` from `policy.decide`, records the step and finishes `budget_exhausted`) |
| 25 | `ReplayReasoner` keys on `developer`-role bodies, so a cassette recorded with `ChatReasoner(system_role="system")` misses on replay; give the replay the same role mapping | discovery lane K, 2026-11-08 | autophys | open |
| 26 | an inconclusive outcome after `adopt` without a refit reports the previous structure's `estimate` (Spark planted-offset: root fit, held-out RMSE 7.08 against the adopted structure); mark the estimate's structure or refit on adopt | live pass spark-seed0, 2026-11-08 | autophys | done (OQ-8, F-7: `estimate_structure`/`estimate_current`, `stale_estimate`; the cited Spark run was a misread: its adopts were refused, 2026-11-08) |
| 27 | `score_hypotheses` with k = 4 costs 1000–1800 simulations when the `add_state` child is stiff but each simulation stays under the 20 s guard (34 and 97 min for two Spark runs); add a per-score wall budget or make the guard adaptive | live pass spark-seed0, 2026-11-08 | autophys | done (OQ-7, E-12: `discovery.score_timeout_s`, 2026-11-08) |
| 28 | live reasoners stop `validated` without `test_claim` (GLM probe, GLM planted-lag) and rule 9 demotes the stop; the run's budget is spent for an abstention the playbook could have prevented: say in the Discovery section that `stop(structure=)` before `test_claim` always demotes | live passes 2026-11-08 | autophys | done (OQ-9: the Discovery section says an untested stop(structure=) always demotes; prompt re-pinned, 2026-11-08) |
| 29 | the OQ-7 per-score budget (E-12) starts no structure after 120 s but cannot cut a running fit: one stiff `add_state` fit took ~450 s with every simulation under the 20 s guard (fake-memory-seed0); pass a deadline into the scorer's fit so a structure is abandoned at the budget | OQ-10 verification, 2026-11-08 | autophys | open |
| 30 | after the OQ-9 playbook sentence, claude-haiku-5-5 stopped `validated` with no structure claimed and never called `test_claim` (six runs), so false support is unmeasurable on a model that never claims; consider scoring an adopted-and-validated structure as a claim, or a playbook nudge to test an adopted structure before stopping | haiku-seed0, 2026-11-08 | autophys | open |
```
