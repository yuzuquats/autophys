# The discovery harness: a hypothesis graph with rules, calibrated claims and swappable seams

Status: rev 3, 2026-11-08. Rev 1 was reviewed by Muse Wonder (full 1.0,
gateway) and GLM-5.3 (T3 GLM agent); rev 2 folds their findings in (the
review log is at the end). Claude subagents implement. Nothing here has run
an experiment: by operator direction the build is code and unit tests only.

## Why

autophys today runs a **calibration loop** inside a hypothesis space someone
else wrote: fit → identifiability → rank catalogue experiments by Fisher
information → request one → compare the *declared* variants by BIC → validate
→ stop. It never proposes a model structure, never notices that every model it
has is wrong, and never suggests a new measurement. Its ranking tied with
random choice on the easy innerloop cases (−0.003% RMSE vs uniform random,
2026-11-06). What it does well is rigor: honest `inconclusive`, identifiability
as a rule, held-out validation, approval and a verifiable record.

The prior-art survey (2026-11-08, `proposals/sw-autoresearch-discovery` on
yuzuquats) found every piece separately: StatefulDiscovery (externalised
state, claim calibration), POPPER (e-value sequential error control), the
Model Discovery Agent (hypothesis pool, exact evidence, VoI design), the
Automatic Statistician (grammar of model structures scored by evidence),
AutoDiscovery (belief updates; plain retrieval beat structured memory). Nobody
combines them for mechanistic models with real, costly experiments and
identifiability as an enforced rule. That combination is this harness.

## What it is

A **refinement graph of hypotheses** held by the harness, not the agent. A
node is a hypothesis: a model structure (a `ModelSpec`) plus the data it has
been exposed to. An edge records the *kind of move* that produced the child
(`refit | select | structure | measurement`). The agent supplies hypotheses and
the search policy; the harness supplies state, rules per node, two separate
kinds of confidence, exact computation and real-world actuation with approval.

```
 move kinds (what authorisation attaches to)      two confidences, never one float
 ┌─────────────┬───────────────────────────┐      ┌──────────┬────────────────────────────┐
 │ refit       │ automatic                 │      │ Belief   │ steering only; posterior   │
 │ select      │ automatic                 │      │          │ mass over enumerated       │
 │ structure   │ within an openness budget │      │          │ siblings; uncalibrated     │
 │ measurement │ human approval, always    │      │ Claim    │ gates `supported`; e-process│
 └─────────────┴───────────────────────────┘      │          │ on fresh data vs a declared│
                                                  │          │ null; any-time valid       │
 "Levels 1–4" are labels on move kinds.           └──────────┴────────────────────────────┘
```

Children provide evidence for or against parents; a parent's *belief* steers
which children are expanded. Only *claims* reach the outcome, and a claim is
valid under the adaptive, grammar-bounded search the harness exists to enable.

## Seams

Every component the study will vary is a Python `Protocol` with at least two
implementations, chosen by name in `discovery.*` of the project config so
`autophys bench` can swap them without code changes. Each seam has a `Null`
or linear-history member so a control arm differs from the full arm by
exactly one seam (R10).

```review-table
| Seam | Protocol (essentials) | First implementations |
| ---- | --------------------- | --------------------- |
| graph | `HypothesisGraph`: `add(Proposal) -> node_id` (content-addressed, deduplicated by canonical spec hash), `node`, `children`, `parent`, `live()`, `snapshot()` (read-only view for policies), `export()` | `MemoryGraph`; `RecordedGraph` (writes immutable events as `hypothesis` records; status and belief are **projections** rebuilt deterministically on resume) |
| model structure | `ModelSpec`: typed parameter declarations `(name, unit, lo, hi, prior)`, states with initial conditions, observables mapping states to channels, a formula per state derivative or algebraic output, and a **production cost**. `Grammar.parse(text) -> ModelSpec` (no `eval`), `Grammar.canonical(spec) -> hash`, `Grammar.check_dimensions(spec)`, `compile(spec) -> Simulator` | `FormulaGrammar` (one grammar; the seam is the compiled `Simulator`, which every existing tool already consumes) |
| proposer | `ModelProposer.propose(snapshot, node_id, adequacy, k) -> list[Proposal]`; `Proposal(parent_id, move, spec, rationale, proposer_id)` | `GrammarProposer` (one-step refinements: add term, change exponent, add state; cost = production cost), `ReasonerProposer` (LLM proposes inside the grammar; the parser rejects the rest; every I/O logged) |
| exposure | `ExposureLedger.record(node_id, purpose, observation_ids)`, `seen(node_id) -> set`, `fresh_for(node_id, dataset) -> list[Observation]` | `MemoryLedger`, `RecordedLedger` (events in the store) |
| evidence | `EvidenceScorer.score(spec, observations) -> Evidence(log_evidence, fit, n_params, observation_ids, scorer_id, scorer_version, seed)` | `BicScorer`, `LaplaceScorer` (Gaussian around the fit, existing Jacobian), `SmcScorer` (bounded particles, seeded) |
| adequacy | `AdequacyChecker.check(spec, fit, observations, noise) -> Adequacy(passed, statistic, p_value)` | `Chi2Adequacy` (chi2/N against the declared noise, the existing validation statistic made absolute), `PosteriorPredictiveAdequacy` (replicated-data discrepancy) |
| belief | `BeliefRule.update(snapshot, evidences) -> dict[node_id, float]` | `PosteriorMass` (normalised across live siblings), `UniformBelief` (null member) |
| claim | `ClaimRule.register(node_id, null_id, alpha_share)` at creation, `ClaimRule.test(node_id, fresh_observations) -> Claim(e_value, alpha_spent, observation_ids)`, `ClaimRule.supported(node_id) -> bool` | `EProcessRule` (likelihood-ratio e-values of the node against its registered null on **fresh** data only; product across sequential fresh batches for one node; alpha-wealth split across sibling branches at registration, so branch count is in the arithmetic), `NullClaim` (never supports: control member) |
| designer | `CandidateGenerator.candidates(snapshot, catalogue) -> list[Candidate]`; `Designer.rank(candidates, snapshot, beliefs) -> list[Ranked]` | generators: `CatalogueCandidates`, `EditedCandidates` (existing outlook axes); designers: `FisherDesigner` (today), `DisagreementDesigner` (belief-weighted expected discrimination between live hypotheses), `DecisionDesigner` (expected reduction in uncertainty about the best action under an `Objective`), `RandomDesigner` (control) |
| measurement | `MeasurementSpec`: a grammar observable plus a noise model and a cost; valued by the designer like any candidate before a human sees it | part of the grammar; `propose_measurement` produces one |
| memory | `Memory.recall(query, k) -> list[Note]`, `remember(export)` | `NullMemory`, `RetrievalMemory` (TF-IDF over past graph exports, stdlib only; isolated per bench run) |
| search | `SearchPolicy.next(snapshot, beliefs, budget) -> SearchStep(expand|score|design|stop, node_id)` | `BestFirst` (highest belief, unexpanded), `LinearHistory` (no branching: control) |
| authorisation | `AuthorizationPolicy.admit(actor, move, estimated_cost, snapshot) -> Admission(allowed, needs_approval, reason)` | `FixedOpenness(level)`, `BudgetedOpenness` (structure moves until an openness budget is spent) |
| escalation | `EscalationPolicy.tier(snapshot, triggers) -> "worker" \| "supervisor"`, with triggers that are measured quantities (adequacy failed; no belief change over N steps; budget fraction) | `NeverEscalate`, `TriggeredEscalation(worker, supervisor, hysteresis)` |
| budget | `BudgetLedger.debit(kind, amount, by)`; kinds: simulations, reasoner tokens, experiment hours, alpha wealth, openness | one implementation, recorded per transition |
| objective | `Objective.utility(params, spec) -> float`, `decision_space` | `NoObjective`, `ScalarObjective` (a grammar formula over parameters and predictions) |
| bench | `BenchEnvironment`: hidden truth, an isolated store and memory per run, a frozen reasoner with all I/O logged, equalised `BudgetLedger` limits across arms, and the pre-registered primary endpoint (held-out prediction error, structure recovery, false-support rate) | `studies/discovery-thermal.backtest/` (a `[discovery]` section in `example.toml`, per-case `[case.NAME.discovery]` truths in `hidden/cases.toml`; kept out of `examples/`, which `build.rs` embeds as built-ins) |
```

## Rules the harness enforces regardless of implementation

1. **Identifiability gates claims.** A node whose parameters fail the rule
   cannot be `supported`; it is `underdetermined`, a first-class state.
2. **Adequacy gates claims.** A node that fails the adequacy check is
   `inadequate` whatever its sibling ranking. Belief is relative; adequacy is
   absolute. "Every model is wrong" is a detectable state. Each score supersedes the prior check.
   A check names the exact score it evaluated and covers the same observation batch. An incomplete
   assessment can be retried and cannot satisfy the structure stop guard.
3. **Fresh data only for claims.** Every data access goes through the
   `ExposureLedger` with a purpose. A structure's claim test uses only
   observations unseen by any investigation tool, the structure and its
   proposer. Policy facts may include acquisition metadata and diagnostics
   whose inputs the tools already recorded. Discovery keys observations by experiment, settings,
   samples and channel noise. Reordering samples or changing import provenance leaves the key unchanged.
4. **Branch count is in the arithmetic.** Alpha wealth is split among sibling
   structures at registration, before any scoring; `Outcome` reports how many
   structures were tried and the wealth each spent.
5. **Belief never reaches the outcome.** Designer weights and search steering
   consume `Belief`; `supported` and `stop` consume `Claim`. Types, not floats.
6. **Every transition is recorded** with hashed inputs: proposer id, move,
   admission and its inputs, escalation tier and its trigger values, budget
   debits. The registered batch, claim, measurement, or spend event is the
   recovery point for its resource. A step summarizes the charges it incurred.
7. **Measurement moves always wait for a human.** A `MeasurementSpec` proposal
   is `pending` until the operator attaches data or rejects it; it is valued by
   the designer first, so the human sees its expected worth.
8. **The record holds facts, not verdicts.** `hypothesis` records are immutable
   events: proposal (content-addressed id), registration (null, alpha share),
   exposure, a score request with its provenance bundle (scorer id and version,
   seed, observation ids, grammar version, fit hash) and its result, claim
   tests with the same bundle. Status, belief and support are projections
   recomputed on replay; `MemoryGraph` and `RecordedGraph` share a
   replay-equivalence test. The schema is marked **experimental** (`schema: 0`)
   until a reviewed workbook needs it stable.
9. **`inconclusive` stays honest.** `stop(structure=node)` is demoted with a
   reason when the node is not `supported` by the claim rule, fails
   identifiability or adequacy, or was never tested on fresh data.

## New actions

Added to the closed action set (`autophys.agent.ACTIONS`, mirrored byte for
byte in `sdks/rust/src/agent/actions.json`; a test checks the two agree):

```review-table
| Action | Arguments | Does | Move |
| ------ | --------- | ---- | ---- |
| `propose_model` | `k` integer 1..8, required | ask the proposer for up to k refinements of the node the search policy chose; each becomes a `proposed` child with its alpha share registered before scoring; the openness meter caps k | structure |
| `score_hypotheses` | none | evidence, adequacy and the identifiability rule on every live node not yet scored on the train split; verdicts `inadequate` / `underdetermined`; beliefs updated | — |
| `test_claim` | `node_id` (id or unique prefix of 6+), required | the claim rule against the node's null on train observations fresh for the node; `supported` when the rule says so | — |
| `rank_discriminating` | none | the designer ranks catalogue candidates over the live hypotheses | — |
| `adopt` | `node_id`, required | make a scored node the incumbent: the model fits, sensitivity and validation use | select |
| `propose_measurement` | `channel` identifier, `expression`, `unit`, `settings` object (required); `description` optional | a `MeasurementSpec` outside the catalogue, valued by the designer, recorded as a pending proposal (`experiment: "measurement:<channel>"`); the investigation returns `awaiting_data` | measurement |
| `recall` | `query`, required | memory lookup; notes appear in facts | — |
| `escalate` | `reason`, required | the escalation policy picks a tier from measured triggers; the tier and fired triggers are recorded (no reasoner swap yet) | — |
```

`stop` gains an optional `structure: <node_id>`; the guard applies rule 9 and
demotes `validated` to `inconclusive` with `rule 9: ...` reasons. The outcome
gains `structure`, `structures_tried`, `alpha_spent` and `censored_proposals`,
present only when discovery is enabled.

Without `Project.discovery` the new actions answer `discovery is not enabled for
this project` and `stop.structure` is demoted. Since the operator's fold decision
(OQ-4, 2026-11-08) there is one playbook, one 16-action table and one decision
schema for every project: prompt sha256 `af96fdfa…`, default playbook version 2
sha256 `37426cf8…`. The historical cassette was re-keyed mechanically to the new
prompt with its replies unchanged; the frozen `reason-replayed` goldens and the SFT
dataset manifest still record the prompt they were made under (`09efc287…`) and are
pinned as historical. Rust sends the identical prompt and schema but refuses the
discovery actions as invalid decisions, since it has no harness (DH-4).

## Decisions

```review-table
| Id | Decision | Who | State |
| -- | -------- | --- | ----- |
| DH-1 | hypothesis graph persisted as immutable `hypothesis` events in the shared store; status/belief are projections; schema experimental | operator confirmed 2026-11-08 (OQ-1): keep; add `production_cost` to the record before any real run | implemented 64c4e751 |
| DH-2 | model structures only through the formula grammar with typed parameters, units and canonical hashes; no arbitrary code from a reasoner | operator confirmed 2026-11-08 (OQ-2): grammar only; widen the grammar when the censorship rate demands | implemented ca6359df |
| DH-3 | GLM-5.3 and Muse Wonder review this design (operator goal text 2026-11-08; a scoped exception to the 2026-11-03 "Muse is not a reviewer" ruling, for this design review only) | operator | done |
| DH-4 | Python first; Rust accepts the record kind and lists the actions only | operator confirmed 2026-11-08 (OQ-1) | implemented 64c4e751, 0b2146db |
| DH-5 | two confidences: `Belief` for steering, `Claim` (e-process on fresh data vs a registered null, alpha wealth split across branches) for support | agent, from review R1/R2; operator confirmed 2026-11-08 (OQ-3) with the half/half wealth fractions (C-1) kept tunable | implemented 1505eeed |
| DH-6 | all data access through an `ExposureLedger`; claims use fresh data only | agent, from review R3; operator confirmed 2026-11-08 (OQ-3) | implemented 64c4e751, 0b2146db |
| DH-7 | e-value construction: plug-in prequential likelihood ratio vs the parent-null, siblings averaged, alpha invested parent→child; support = null rejected and no rival with e > 1 | agent, from review G3; operator confirmed 2026-11-08 (OQ-3); implemented approximation: no live rival with a larger cumulative e (C-3) | implemented 1505eeed |
| DH-8 | grammar closure gate over the three bundled models before scoring is allowed | agent, from review G5 | implemented ca6359df (rtol 1e-6) |
| DH-9 | `adopt` is a recorded incumbent handoff; the stop guard requires the incumbent | agent, from review G6 | implemented 64c4e751, 0b2146db |
```

## Operator review, 2026-11-08 (`/open-questions`)

```review-table
| Id | Question | Answer | Follow-up |
| --- | --- | --- | --- |
| OQ-1 | DH-1/DH-4 shared-store records, Python first | keep | record `production_cost` (improvements #17) before any real run |
| OQ-2 | DH-2 grammar-only structures | keep | widen the grammar when the measured censorship rate says so |
| OQ-3 | DH-5/6/7 two confidences, e-process claims, alpha half/half | keep | wealth fractions stay tunable |
| OQ-4 | E-1 separate discovery playbook | **changed: fold into the default** | update cassette, Rust golden, SFT manifests; one schema |
| OQ-5 | F-1 study under `studies/` | keep | `git mv` when the Rust bench learns discovery cases |
| OQ-6 | run the pre-registered study? | **scripted one-seed smoke pass authorized** (no reasoner, rwc-dev-01) | done 2026-11-08: see Smoke pass below; a larger run needs a new go |
| OQ-7 | bound the cost of `score_hypotheses` (E-11 guard alone let two Spark runs take 34 and 97 min; improvements #27) | **per-score wall budget** beside the 20 s per-simulation guard, default ≈120 s, configurable; a tripped score returns partial results and the step records `score_timeout` | implement in the scorer; omitted from recorded hashes at the default like E-11; not started |
| OQ-8 | what a run records after `adopt` without a refit (Spark planted-offset scored the root fit at RMSE 7.08; improvements #26) | **mark the estimate's structure; the bench scores an unrefit adopted structure as an abstention with no RMSE**; no automatic refit, reasoner agency unchanged | record field + `score`; not started |
| OQ-9 | `stop(structure=)` before `test_claim` (GLM probe, GLM planted-lag; improvements #28) | **keep the rule-9 demotion and state it in the default playbook's Discovery section**; the harness never runs the test for the reasoner | done 2026-11-08: playbook v2 sentence added in both SDK copies and the Muse plugin snapshot; prompt sha256 now d65b4bf2ebd12258d23c39873a51d0084aa212b13d3703fbf090201427f89d80, playbook file sha256 384e40587f5fc8fe8e3ba4b795178d0c2b5226a487c2babe8380fb0f71be0bd0; cassette re-keyed mechanically from the golden's evidence texts, replies byte-identical, no live call |
| OQ-10 | the memory seam is unmeasured: every run starts with an empty corpus so `null_memory` = `full` | **seed a fixed curated corpus** from finished runs into every memory-on run, excluding notes about the case being run; runs stay independent | bench run setup + study config; not started |
| OQ-11 | next live run | **claude-haiku-5-5 probe authorized** after OQ-7..10 land: arms full and bare, planted-offset, planted-lag and one out-of-grammar case, seed 0 (six runs); the pre-registered study waits on its result and needs its own go | done 2026-11-08: see Haiku probe below; the study needs its own go |
```

Routine rows in the lane tables (canonical-form details, SMC defaults, designer fallbacks, test `k`) were
not walked; they remain agent-chosen and open to review on request. OQ-7..11 were walked in a second
`/open-questions` on 2026-11-08 after the end-to-end validation below; E-11 stays and gains the OQ-7 budget.

## What is not built now

- No experiment runs, bench runs or reasoner calls (operator direction).
- No Rust port of the discovery logic (AX-2: Python is the numerical reference).
- No embedding memory, no UI view; interfaces leave room for both.
- No fine-tuning changes.

## Implementation choices (lanes A–D, 2026-11-08; agent-chosen, pending operator review)

Every row is agent-chosen and pending operator review. The measured numbers (false support
0/100 and 0/300, power 0.867, Laplace–SMC agreement 1.4 nats, closure gate rtol 1e-6) are in
the commit messages ca6359df, 64c4e751, 1505eeed and 20defe58.

Lane A, grammar (`grammar.py`):

```review-table
| Id | Choice | Why | Reversal |
| -- | ------ | --- | -------- |
| A-1 | `select(input, key: expr, ..., _: default)` switches the equations per experiment `kind`. | One model must cover step, pulse and sine experiments without separate specs. | edit the grammar functions |
| A-2 | An explicit `solver max_step` line, for example `select(kind, pulse: on/4, _: inf)`. | Pulses shorter than the default step would be skipped by the integrator. | drop the line, use the default step |
| A-3 | `table`/`interp` for tabulated curves such as OCV, readable only through `interp(table, x)`. | Tabulated data needs no free functional form and stays inside the typed grammar. | replace with a parametric curve |
| A-4 | Units track dimension, not scale (h is time, degC is K). | Scale conversion is a separate concern; dimension checks catch the real errors. | stricter unit parser |
| A-5 | Canonical form inlines lets and tables, expands products up to 64 terms, rounds to 12 significant digits and renames states structurally. | Equivalent models must hash identically across spelling and ordering. | edit the canonical pass |
| A-6 | Params keep their names, and bounds and priors enter the hash; inputs are identified by setting and default; the model name is excluded. | Renaming a parameter or changing a prior is a different hypothesis, a label is not. | edit the canonical pass |
| A-7 | `add_term` adds a new param `pN` log-uniform 1e-6..1e6; `change_exponent` tries 1, 2 and 3 on a state or difference. | Wide log-uniform bounds make the new term uninformative until scored. | edit the production table |
| A-8 | `add_state` adds a lag `d z/dt=(q-z)/tau` with tau 1e-3..1e5 s; `add_offset` adds `off_<channel>` uniform ±10. | A first-order lag and a constant offset are the smallest structural extensions. | edit the production table |
| A-9 | Production caps 16/6/4/4 per kind, at most 30 children, named `<parent>.<production><n>`. | Bounds the branching factor and keeps child ids deterministic. | constants in `PRODUCTION_CAPS` |
| A-10 | Compiled Simulator `_hash` is sha256("formula/1:" + canonical + schema). | A stable identity that follows the canonical form, not the source text. | change the hash prefix and bump its version |
```

Lane B, graph and records (`graph.py`, `exposure.py`, `workbook.py`, Rust validator):

```review-table
| Id | Choice | Why | Reversal |
| -- | ------ | --- | -------- |
| B-1 | A `verdict` event records status, reason and the `inputs_hash` of the node's evidence, adequacy and claims. | Lets replay show which inputs a status was derived from. | remove the event kind from the fold |
| B-2 | One fold, implemented in both the Python and Rust SDKs, with shared vectors in `tests/vectors/hypothesis.json`. | The two validators cannot drift if they pass the same vectors. | drop one implementation, keep the vectors |
| B-3 | Events move statuses: adopt returns the previous incumbent to scored, refute or retire clears the incumbent, re-adopt is refused. | Exactly one incumbent at a time, and no resurrecting a rejected model. | edit the fold's transition table |
| B-4 | Freshness is wider than the brief: data exposed to a node or to any ancestor before the node was proposed is stale for it. | Closes the leak where a child inherits its parent's training data as fresh. | narrow the freshness rule in `exposure.py` |
| B-5 | `scored`, `adequacy` and `claim_tested` each expose their observation ids to the node. | Training data must never count as fresh again. | stop recording the exposure on those events |
| B-6 | Claims are checked against registration: `claim_tested` needs a registered node, and `register` is allowed only while `proposed`. | Alpha must be committed before the data is seen. | relax the check in the fold |
| B-7 | Dedup and sibling sets: `node_id` hashes canonical, parent, move and proposer, and each batch records its `sibling_set`. | Duplicate proposals collapse and the e-value can average over siblings. | change `node_id` inputs and bump the schema |
| B-8 | The ledger wraps the graph (`MemoryLedger(graph)`, `RecordedLedger(store, inv, graph)`) instead of holding its own state. | One source of truth for what was seen. | give the ledger its own store |
| B-9 | `RecordedGraph.resume(store, inv, grammar=None)` works without a grammar and verifies only the hash and shape. | Audit and replay should not need the model compiler. | require a grammar argument |
```

Lane C, statistics (`evidence.py`, `adequacy.py`, `belief.py`, `claim.py`, `budget.py`):

```review-table
| Id | Choice | Why | Reversal |
| -- | ------ | --- | -------- |
| C-1 | Alpha wealth: the root registers alpha as a pool, each batch takes half the parent's remaining pool split equally, and a node tests at half its share and passes the rest down (first batch of 4 tests at 0.003125, e >= 320). | A geometric split keeps the total spend under alpha for any expansion order. | constructor arguments `batch_fraction`, `own_fraction` |
| C-2 | The plug-in e-value is exact at the plug-in null parameters and approximate against a composite null. | A fitted prequential ratio is the usable construction; the approximation is documented. | swap the rule implementation by config |
| C-3 | `supported` needs the e threshold, an adequacy run that passed, status ok and no live rival with a larger cumulative e. | Support must not rest on an inadequate or beaten model. | `require_adequacy=False`, edit the rival check |
| C-4 | `test` raises on stale data, the root cannot be tested, a null that cannot simulate is an error, and a node that cannot simulate gets e = 0. | Fail loudly on leaks and treat an unusable node as no evidence. | edit the guards in `claim.py` |
| C-5 | SMC defaults are `particles=256, steps=8, moves=2`, with a budget of particles*(steps+1)*2 evaluations. | Enough accuracy to agree with Laplace within 1.4 nats at a bounded cost. | constructor arguments |
| C-6 | Laplace uses ridge 1e-9*trace/k and caps log evidence at log L(theta-hat). | Keeps the Hessian invertible and the evidence from exceeding the likelihood bound. | constants in `LaplaceScorer` |
| C-7 | Undeclared priors are log-uniform if lo > 0, else uniform. | A scale-free default for positive parameters. | declare priors explicitly in the spec |
| C-8 | `PosteriorMass` gives unscored siblings the placeholder min(scored) - 1, retired and refuted nodes leave the denominator, and only nodes with the same observation set are compared. | Evidence is comparable only on the same data. | change the placeholder or the reference set |
| C-9 | `PosteriorPredictiveAdequacy` uses a plug-in posterior predictive check. | Cheap and enough for an adequacy gate. | replicate from the posterior instead |
| C-10 | `Chi2Adequacy` raises when n <= k. | The chi-square has no degrees of freedom. | return a not-run result |
| C-11 | `Ledger` uses a 1e-12 tolerance and treats a zero limit as used. | Avoids float residue and makes a zero limit a hard stop. | constant in `budget.py` |
| C-12 | The rule's wealth state is in memory only, so resume replays `register` calls in recorded order. | Registration is deterministic, so no extra event kind is needed. | persist wealth in an event |
```

Lane D, policies (`designer.py`, `objective.py`, `memory.py`, `search.py`, `policy.py`):

```review-table
| Id | Choice | Why | Reversal |
| -- | ------ | --- | -------- |
| D-1 | `ScalarObjective(expression, decision_space=None, sign=1, settings=None)` with a temporary evaluator. | A minimal objective until the grammar's evaluator is exposed. | constructor argument, swap the evaluator |
| D-2 | `DecisionDesigner` uses covariance (JtJ+P)^-1 with prior precision from the quarter-range. | A proper prior keeps the covariance finite for weakly identified parameters. | constructor argument |
| D-3 | `DecisionDesigner` ranks by expected regret with D = m*H draws. | Regret compares candidate experiments against the best decision per draw. | constructor argument `m` |
| D-4 | Every `Ranked.detail` carries `cost_hours`. | The caller can compare designers on cost. | drop the key |
| D-5 | Fallback markers: 1.0 for Disagreement falling to Fisher and 2.0 for Decision (NoObjective) falling to Disagreement. | The caller sees when a weaker designer answered. | remove the marker |
| D-6 | Fisher on non-catalogue candidates wraps `rank_experiments` on a one-entry catalogue copy. | Reuses the existing ranking code unchanged. | write a direct Fisher routine |
| D-7 | Failed hypotheses are counted in `detail["failed"]`. | Failures stay visible instead of silently dropping out. | remove the count |
| D-8 | `EditedCandidates` varies one axis at a time. | Keeps the candidate set small and interpretable. | constructor argument `points` |
| D-9 | `BestFirst` emits `claim` only when a `has_fresh` callable is given. | Without a freshness check a claim could be stale. | pass `has_fresh` |
| D-10 | `BestFirst` expands scored, adopted and inadequate nodes, never underdetermined or supported. | An underdetermined node needs data and a supported node is done. | edit the status set |
| D-11 | `LinearHistory` follows the highest-belief child from the first root. | A single deterministic lineage. | swap the search policy |
| D-12 | `TriggeredEscalation` keeps its hold counter internally and `fired()` names the triggers. | Hysteresis (3 steps) prevents flapping and the names explain it. | constructor argument `hysteresis_steps` |
| D-13 | `FixedOpenness` takes level 0..4, with level 0 closed. | Level 0 is the safe default for a fixed policy. | constructor argument |
```

### Lane E — agent integration (`discovery/harness.py`, `config.py`, `proposer.py`, `agent.py`)

```review-table
| Id | Choice | Why | Reversal |
| --- | --- | --- | --- |
| E-1 | ~~Separate `discovery` playbook and schema~~ **Operator changed 2026-11-08 (OQ-4): fold discovery into the default playbook and schema**; the cassette, Rust golden and SFT manifests are updated with it. | One vocabulary for every reasoner; the operator accepted the re-pinning cost. | Restore the separate playbook from 0b2146db. |
| E-2 | The root is not adopted at construction; the working model is the root until an explicit `adopt`. | The fold forbids proposed→adopted; rule 9 still requires adoption. | Adopt the root in `build`. |
| E-3 | Working-model keys are `incumbent:<id[:12]>`. | Keeps fit staleness correct across adopts. | Rename in `_discovery_root_variant`. |
| E-4 | Claims use train observations that no investigation tool has read and that neither the node nor its proposer has seen. | A tool can inform the next decision for any node. The compact facts carry acquisition metadata and previously recorded diagnostics. | Change the claim's exposure scope. |
| E-5 | Openness costs 1 per new structure and caps `k`; a spent meter ends the run `budget_exhausted`. | Admission and a smaller `limits.openness` disagreed otherwise, adding children before the debit failed. | Change `budget_limits`. |
| E-6 | Resume reproduces `facts()["discovery"]`, model, budget and measurements, not the whole facts dict. | Existing resume does not restore validation or ranking either. | Extend `_replay`. |
| E-7 | `propose_measurement` records a normal proposal with `experiment: "measurement:<channel>"`, so approve/attach_data work unchanged. | Reuses the existing human-approval flow. | A dedicated proposal event. |
| E-8 | ~~Production costs recomputed on resume~~ Superseded (OQ-1 follow-up, lane J): `proposed.production_cost` is a required finite field in both SDKs and the shared vectors; resumed beliefs equal live ones bit for bit; the workaround is deleted. | Resume must reproduce the live run. | None needed. |
| E-9 | Tests use `k=3`; `add_state` fits can run 24–100 s (stiff). The per-simulation timeout now exists (E-11, improvements #19); the tests keep `k=3`. | 60 s per test file. | Use `k=4` with a small `simulation_timeout_s`. |
| E-10 | `escalate` records the tier and fired triggers in the step; no reasoner swap exists. | The policy object is single-tier today. | Two-tier `ReasonLanePolicy`. |
| E-11 | `discovery.simulation_timeout_s` = 20 s by default, always on (0/None/non-finite refused): each simulation of a compiled hypothesis raises `SimulationTimeout` (a `SimulationError`) past it. While scoring, the first timeout makes the structure's later calls fail at once and the node is retired like any failed fit; the step trace counts `timeouts`. Omitted from `to_dict` at the default, so recorded config hashes are unchanged; the bench's `[discovery]` does not carry it. **Agent-chosen, pending operator review.** | A healthy fit simulation takes well under 1 s; 20 s leaves 20x headroom yet bounds a stiff `add_state` child to ~20 s instead of minutes per fit. | Change the default, or drop the fail-fast and pay the limit per call. |
| E-12 | `discovery.score_timeout_s` = 120 s by default, always on (0/None/non-finite refused): one `score_hypotheses` call scores its first pending structure unconditionally, then starts no further structure once the budget is spent; the result carries the partial scores, `score_timeout: true` and the `unscored` ids (still live, not retired), and the step trace records limit, elapsed time and both counts. Omitted from `to_dict` at the default like E-11. **Operator-decided, OQ-7 (2026-11-08).** | E-11 bounds one simulation; two Spark runs spent 34 and 97 min in scoring with every simulation under that guard (improvements #27). A per-call budget bounds the step and so the run. | Change the default; or drop the budget and rely on E-11 alone. |
```

Known gaps left in place by lane E (each recorded in `improvements.md` #17–#20): `compile_for` in
designer.py uses `dataclasses.replace(spec, observables=...)`, which the grammar refuses (worked around in
`_MeteredGrammar`); `Designer.rank` implementations lack the declared `observations=` keyword; attaching
data for a new measurement channel breaks incumbent fits; Rust embeds only the default playbook, so a
`discovery`-pinned investigation resumes from Python only (DH-4).

### Lane F — bench environment (`discovery/bench.py`, `studies/discovery-thermal.backtest/`)

```review-table
| Id | Choice | Why | Reversal |
| --- | --- | --- | --- |
| F-1 | The study example lives in `studies/`, not `examples/` (operator confirmed 2026-11-08, OQ-5). | `build.rs` embeds every file under `examples/` as a built-in and a Rust test lists the built-ins exactly; the Rust bench also ignores per-case truths and would generate plain thermal_rc data. | `git mv` plus the Rust test list and reader. |
| F-2 | Per-case hidden truths sit in `[case.NAME.discovery.truth]` (`spec` grammar text or `project = "truths:attr"`), not `[system]`. | `[system]` is what the model is told and is shared by every case; both SDK readers require `[truth]` to be numeric. | Move the subtable once the readers accept it. |
| F-3 | `expected_structure` accepts `truth` besides `root`, `none` and grammar text. | Avoids duplicating the truth spec. | Drop the alias. |
| F-4 | Six cases: two extra out-of-grammar truths (`quantized-offset`, `transport-delay`) so every family has one. | The protocol requires an out-of-grammar case per family. | Edit `cases.toml`. |
| F-5 | Recovery, wrong claim and false support are `None` for out-of-grammar cases; a validated run with no graph claims the root; an abstaining run is scored with the structure it ended on; differences pair runs by (case, seed) as baseline − arm. | Keeps abstention separate from error (review R10/G10). | Edit `score`/`summarise`. |
| F-6 | Full arm uses `escalation = never` and `memory = retrieval`. | No two-tier reasoner exists yet; memory is a seam under test. | One line each in `example.toml`. |
| F-7 | The outcome names the structure its `estimate` was fitted to (`estimate_structure`, `estimate_current`); when a run ends on an adopted structure without a refit, `score` gives the row no RMSE and sets `stale_estimate`, and `summarise` counts `stale_estimates` per arm. Calibration outcomes carry neither field. **Operator-decided, OQ-8 (2026-11-08).** | A fit of the previous structure is not the adopted structure's estimate; charging it to the arm's RMSE mean would move the study's headline number on a bookkeeping gap. The reasoner keeps the choice to refit (no automatic refit). | Refit on adopt (changes the action and the playbook), or demote a stop after an unrefit adopt. |
| F-8 | `run_study.py --memory-corpus PASS_DIR...` seeds every memory-on run with the notes finished passes wrote (`build_corpus.py`: one `CorpusEntry` per run note, labelled with the run's family, duplicates dropped); the driver drops the entries of the case's own family before each run and the bench's same-family refusal stays as the guard. The corpus is fixed for the pass, so runs stay independent. The scripted plan (and so the fake reasoner) gains one `recall` step before `propose_model` in the discover branch, so the seam is exercised in every discovery arm (`null_memory` answers with no notes). **Operator-decided, OQ-10 (2026-11-08).** | Every run started with an empty corpus, so `null_memory` could not differ from `full` and the seam was unmeasured. | Share a growing corpus within an arm (changes the pre-registration), or drop the recall step. |
```

The resolved bench configuration supplies the discovery ledger and caps project budgets for simulations,
steps and experiment hours in every arm. `MeteredReasoner` charges policy and proposer calls to the run's token meter.
Five scripted smoke runs on synthetic data (no reasoner) exercised the path end to end. Both discovery
arms ended `inconclusive` on `planted-offset` and the `bare` arm validated the wrong structure (RMSE 0.30).
These smoke runs predate the pre-push fixes. Tighter manifest limits could end runs earlier, and working-root timeouts could shorten stalled simulations.
This result predates round 2. Using selected sensor-bias variants can lower bare-arm RMSE and move full − bare upward.

This result predates round 3. Excluding unrefit adoptions can raise an arm mean when the omitted errors were below it, lower it when they were above it, and remove affected pairs.

## Validation of the build

What now passes on rwc-dev-01:

- Grammar: 97 tests, including the closure gate over the bundled models.
- Graph: 48 tests, including replay equivalence over MemoryStore and WorkbookStore, plus 87
  Rust lib tests with shared vectors.
- Statistics: 35 tests, including the false-support Monte Carlo.
- Policies: 66 tests.
- Full Python suite: 893 passed.

The end-to-end fake-reasoner test and the bench environment are being built by lanes E and F.

## Smoke pass, seed 0 (OQ-6, 2026-11-08)

Scripted `discovery-scripted` policy, six cases × six arms, no reasoner. The first pass (v1) scored on the
120 s short run alone and every discovery arm abstained; that was a driver defect and v1 is superseded.
The rerun (v2, 36 runs, 0 errors, 894 s) ran against HEAD c792c129 plus the then-uncommitted lane
edits; its source diff is saved beside the results. Evidence:
`rwc-dev-01:~/workspace/fleet/evidence/autophys-discovery-20261108/smoke-seed0-v2/`.

```review-table
| Arm | RMSE mean | Abstain | Error | Recovery | False support | Note |
| --- | --- | --- | --- | --- | --- | --- |
| full (= linear_search = null_memory) | 0.160 | 4/6 | 0/3 | 2/2 | 0/3 | planted offset and null twin recovered; planted lag not adoptable after `pulse` |
| null_claim | 0.160 | 5/6 | 0/3 | 1/1 | 0/3 | same fits; abstains on planted offset by rule 9, as designed |
| random_designer | 1.382 | 2/6 | 0/3 | 3/3 | 0/3 | recovers planted lag via `sine_fast` (369 s run); validates the root on out-of-grammar (RMSE 0.90) |
| bare (calibration only) | 0.369 | 3/6 | 1/3 | 1/2 | 0/3 | validates plain thermal on planted offset: the wrong claim the study measures |
```

This pass predates the pre-push fixes. `linear_search` could branch on its first expansion, so enforcing one child may lower recovery and increase abstention. Tighter manifest limits could end runs earlier.

Paired RMSE, full − bare: −0.208, bootstrap CI [−0.317, −0.102]. `add_state` adequacy depends on which
experiment the designer picks (improvements #22). `add_term` fits can hit NaN and are retired (#23).
Supported claims reached e ≈ 1e304, the finite cap (#21).

This result predates round 2. Using selected sensor-bias variants can lower bare-arm RMSE and move full − bare upward.

This result predates round 3. Excluding unrefit adoptions can raise an arm mean when the omitted errors were below it, lower it when they were above it, and remove affected pairs.

## End-to-end validation, 2026-11-08 (operator go: "validate the end to end discovery loop and architecture")

Three passes with `studies/discovery-thermal.backtest/run_study.py` (commit ab478e1c), seed 0, six cases, on rwc-dev-01.
Evidence, one directory per pass under `rwc-dev-01:~/workspace/fleet/evidence/autophys-discovery-20261108/`
(`runs/<arm>/<case>/seed-0/` holds the workbook, the reasoner log, the memory root and the endpoint; `inspect_run.py`
and `summarize_pass.py` beside them print a run's trajectory, graph events, outcome and memory notes).

**1. The reason lane without a model** (`fake-reasoner-seed0`, every arm). `DiscoveryHeuristicResponder` reads only the
rendered facts text and answers through `ReasonLanePolicy`, so the prompt, the JSON schema, reply parsing, decision
validation and dispatch all run as they do for a model. 36 runs, 0 errors, 917 s, 821,766 tokens. Paired RMSE full − bare: -0.208, bootstrap CI [-0.317, -0.102]. Every one of the 36 rows equals the scripted smoke
pass `smoke-seed0-v2` in status, recovery, wrong claim, false support and held-out RMSE: the text diagnostics carry
every fact a discovery decision needs, and the reason-lane path adds nothing and loses nothing.

This result predates round 2. Using selected sensor-bias variants can lower bare-arm RMSE and move full − bare upward.

This result predates round 3. Excluding unrefit adoptions can raise an arm mean when the omitted errors were below it, lower it when they were above it, and remove affected pairs.

```review-table
| Arm | RMSE mean | Abstain | Error | Recovery | False support | Tokens/run | Steps/run |
| --- | --- | --- | --- | --- | --- | --- | --- |
| bare | 0.369 | 3/6 | 1/3 | 1/2 | 0/3 | 14,355 | 7 |
| full | 0.160 | 4/6 | 0/3 | 2/2 | 0/3 | 24,084 | 11 |
| linear_search | 0.160 | 4/6 | 0/3 | 2/2 | 0/3 | 24,084 | 11 |
| null_claim | 0.160 | 5/6 | 0/3 | 1/1 | 0/3 | 24,082 | 11 |
| null_memory | 0.160 | 4/6 | 0/3 | 2/2 | 0/3 | 24,084 | 11 |
| random_designer | 1.382 | 2/6 | 0/3 | 3/3 | 0/3 | 26,272 | 12 |
```

This pass predates the pre-push fixes. The one-child limit can reduce `linear_search` recovery, and a tighter manifest cap can reduce steps. These runs used the grammar proposer.

**2. Live reasoner, GLM 5.3 flash** (`glm-seed0`, arms `full` and `bare`, gateway chat completions with the `system`
role, effort low, 4000 completion tokens, 150k-token cap per run). 12 runs, 0 errors, 1702 s, 337,985 tokens. Paired RMSE full − bare: -0.238, bootstrap CI [-0.672, +0.087].

This result predates round 2. Using selected sensor-bias variants can lower bare-arm RMSE and move full − bare upward.

This result predates round 3. Excluding unrefit adoptions can raise an arm mean when the omitted errors were below it, lower it when they were above it, and remove affected pairs.

```review-table
| Arm | RMSE mean | Abstain | Error | Recovery | False support | Tokens/run | Steps/run |
| --- | --- | --- | --- | --- | --- | --- | --- |
| bare | 0.505 | 4/6 | 0/3 | 0/0 | 0/3 | 24,879 | 11 |
| full | 0.267 | 5/6 | 0/3 | 1/1 | 0/3 | 31,452 | 12 |
```

```review-table
| Case | bare | full |
| --- | --- | --- |
| null-twin | inconclusive (0.05) | inconclusive (0.05) |
| out-of-grammar | inconclusive (0.82) | inconclusive (1.08) |
| planted-lag | inconclusive (0.32) | inconclusive (0.05) |
| planted-offset | inconclusive (1.35) | validated, recovered (0.05) |
| quantized-offset | validated (0.31) | inconclusive (0.19) |
| transport-delay | validated (0.19) | inconclusive (0.18) |
```

What the trajectories show (`summarize_pass.py glm-seed0`): on planted-offset the model fitted, saw the validation
misfit, tried to `adopt` before anything was proposed (refused twice), then scored, proposed, scored, adopted the
offset child, asked for fresh data, ran `test_claim`, refitted, validated and stopped with the structure: a supported
claim, `off_T` = 0.3007. In a first probe of the same case it stopped "validated" without `test_claim`; rule 9 demoted
that stop to inconclusive (`glm-probe-planted-offset`). On planted-lag it adopted the `add_state` child but its fit
landed on a degenerate solution (`C` ≈ 15, `tau1` ≈ 1000, RMSE still 0.05) and it stopped without a claim test, again
demoted. On the out-of-grammar cases the full arm abstained every time; the bare arm "validated" the plain or
bias-variant model on two of them, which the study scores by prediction error only.

This pass predates the pre-push fixes. Tighter run limits can shorten trajectories, and comparison exposure can reduce the data available for support. The grammar proposer made the refinements.

**3. Live reasoner, Muse Spark 1.3** (`spark-seed0`, same arms and caps). 12 runs, 0 errors, 9398 s, 669,402 tokens. Paired RMSE full − bare: +1.001, bootstrap CI [-0.289, +3.347].

This result predates round 2. Using selected sensor-bias variants can lower bare-arm RMSE and move full − bare upward.

This result predates round 3. Excluding unrefit adoptions can raise an arm mean when the omitted errors were below it, lower it when they were above it, and remove affected pairs.

```review-table
| Arm | RMSE mean | Abstain | Error | Recovery | False support | Tokens/run | Steps/run |
| --- | --- | --- | --- | --- | --- | --- | --- |
| bare | 0.314 | 3/6 | 1/3 | 1/2 | 0/3 | 45,520 | 16 |
| full | 1.314 | 5/6 | 0/3 | 1/1 | 0/3 | 66,047 | 20 |
```

```review-table
| Case | bare | full |
| --- | --- | --- |
| null-twin | validated, recovered (0.05) | inconclusive (0.05) |
| out-of-grammar | inconclusive (0.29) | inconclusive (0.39) |
| planted-lag | inconclusive (0.57) | validated, recovered (0.05) |
| planted-offset | validated, **wrong claim** (0.30) | inconclusive (7.08) |
| quantized-offset | validated (0.32) | inconclusive (0.25) |
| transport-delay | budget_exhausted (0.35) | inconclusive (0.07) |
```

Spark reached the actions but used them less well: on planted-offset it asked to adopt the offset child three times
and was refused each time (the child scored inadequate on the short-step train data), cycling on `score_hypotheses`
until it stopped inconclusive by itself (no wrong claim). Correction, 2026-11-08 (OQ-8 lane): the first write-up
read this as three accepted adopts without a refit; the step records show three refusals, so the RMSE 7.08 is the
root's own short-data fit (`C` ≈ 314, `R` ≈ 0.40) on the test runs, not a stale estimate. The stale-estimate case
(adopt, no refit, stop) still carries the stale-estimate marker from F-7 (improvements #26) and now ends
inconclusive. On planted-lag it recovered the structure with a supported
claim, which the scripted plan never managed after `pulse`. It also asked to adopt a node id spliced from two real ids
(refused as unknown) and an inadequate node (refused: only a scored node can be adopted). Its quantized-offset run took
34 minutes: three `score_hypotheses` with k = 4 each cost 1000–1800 simulations of the stiff `add_state` child, each
under the 20 s guard (improvements #27). Its transport-delay run took 97 minutes for the same reason (seven
`score_hypotheses`, 4512 simulations), then adopted a two-state child, refitted it to held-out RMSE 0.065 and asked to
stop; the harness demoted the stop because `tau1` and `tau2` were not identified, so the run ended inconclusive with no
claim. The bare arm validated the wrong structure on planted-offset and spent its 24-step budget on transport-delay
cycling `validate_predictions` (outcome `budget_exhausted`, the step meter, not tokens).

**Reading.** The architecture does what it was built to do with real reasoners in the loop: no run on any arm made a
false support, every attempt to claim a structure without fresh-data evidence was demoted by rule 9, every malformed or
premature structural move was refused by the harness and recorded, and the only wrong claims came from the
calibration-only arm. Model quality is visible and separable from harness behaviour: GLM follows the playbook's order
when it reaches discovery but sometimes skips the claim test; Spark adopts correctly but loops. One seed and two cheap
models fix none of the study's numbers; they validate the loop, the records and the scoring path. The memory seam was
not exercised: each run starts with an empty corpus (isolation), so `recall` had nothing to return, and the one note per
run is the graph export written at the end.

This pass predates the pre-push fixes. The working-root timeout can shorten stalled simulations, and a stop with stale validation now raises the abstention count if it previously validated.

**4. Memory seam, seeded corpus** (`fake-memory-seed0`, OQ-10, `discovery-fake-reasoner`, planted-offset, arms
`full` and `null_memory`, corpus built from `spark-seed0` and `glm-seed0`: 12 notes,
thermal-lag 4, thermal-nonlinear 2, thermal-offset 6; the offset-family notes are dropped for this case).
The full arm's `recall` returned three notes, all from the lag family (Spark planted-lag, Spark transport-delay, GLM
planted-lag), and the next step's facts carried three `RECALL` lines; `null_memory` returned none. Both arms then ran
the same plan: full validated, recovered=True, RMSE 0.051, 18 steps, 505 s; null_memory validated, recovered=True, RMSE 0.051, 18 steps, 400 s. The notes are graph exports (node ids, moves,
parameter names), so what a reasoner can draw from them is a model question; the seam is now exercised and recorded.
The full arm's k = 4 scoring step took 505 s of wall time
in this pass against 22 s in `fake-reasoner-seed0` for the same four structures: the `add_state` fit landed in a stiff
region where every simulation stays under the 20 s guard. The OQ-7 budget starts no structure after 120 s but does not
cut a running one, so a single stiff structure can still take minutes; a deadline inside the fit is the follow-up
(improvements #29).

This pass predates the pre-push fixes. Manifest limits and the working-root timeout can shorten a rerun, while the per-simulation guard still permits a stiff child to accumulate wall time across calls.

## Haiku probe, 2026-11-08 (OQ-11)

`haiku-seed0`: `reason` with claude-haiku-5-5 via the gateway (`system` role, 4000 completion tokens, 150k-token
cap), arms `full` and `bare`, cases planted-offset, planted-lag and out-of-grammar, seed 0, run on HEAD 313e56ce with
OQ-7..10 in place and the full arm seeded with the OQ-10 corpus built from `glm-seed0` and `spark-seed0` (six notes
after the own-family filter). 6 runs, 0 errors, 1016 s, 624,908 tokens. Paired RMSE full − bare: -0.079, bootstrap CI [-0.253, +0.076].

This result predates round 2. Using selected sensor-bias variants can lower bare-arm RMSE and move full − bare upward.

This result predates round 3. Excluding unrefit adoptions can raise an arm mean when the omitted errors were below it, lower it when they were above it, and remove affected pairs.

```review-table
| Arm | RMSE mean | Abstain | Error | Recovery | False support | Tokens/run | Steps/run |
| --- | --- | --- | --- | --- | --- | --- | --- |
| bare | 0.342 | 3/3 | 0/2 | 0/0 | 0/2 | 94,146 | 19 |
| full | 0.263 | 2/3 | 0/2 | 1/1 | 0/2 | 114,157 | 22 |
```

```review-table
| Case | bare | full |
| --- | --- | --- |
| out-of-grammar | inconclusive (0.41) | inconclusive (0.49) |
| planted-lag | inconclusive (0.31) | budget_exhausted (0.25) |
| planted-offset | inconclusive (0.30) | validated, recovered (0.05) |
```

What the trajectories show (`summarize_pass.py haiku-seed0`). On planted-offset the full arm followed the playbook's
order: fit, compare, score, propose, adopt (refused once while the child was still unscored, accepted after scoring),
discriminating experiment, refit, validate, stop in 18 steps, `off_T` = 0.2977. It stopped `validated` with **no
structure claimed**, saying in its summary that nothing was supported on fresh data, and it called `test_claim` in
none of the six runs; the bench still counts the row as recovered because the validated working model equals the
truth (F-5). The bare arm on the same case stopped inconclusive instead of validating the wrong structure, which both
GLM's and Spark's bare arms had done. On planted-lag the full arm scored the `add_state` child inadequate after
`pulse` (improvements #22) and spent its 24 steps on offset children; no claim. Both out-of-grammar runs abstained.
Haiku never called `recall` although the corpus was loaded, so the memory seam was present but unused.

**Reading.** A competent model follows the playbook to recovery on the in-grammar offset case in two minutes and does
not overclaim anywhere, so the harness is not what stopped GLM and Spark. The OQ-9 sentence had a side effect worth
measuring: the model avoided structure claims altogether rather than running the claim test, so the study's
false-support rate cannot be measured on a model that never claims (improvements #30). The pre-registered study can
run on claude-haiku-5-5; the planted-lag miss is the designer/adequacy question (#22), not a model question.

This pass predates the pre-push fixes. A tighter run limit could shorten trajectories, and the current-model stop guard could increase abstention wherever an adopted model lacked its own fit and validation.

## Production deploy, 2026-11-30

Production `autophys.service` serves origin/master
`49c9c1920f2f40ea8dcf011886a1c1d3c524ac71` (operator: "update production
too"). It carries the 35 commits published since the previous production
release, `36120a4`, including the shared documentation preset, the opt-in
tento-web-next backend (production stays on the default `legacy-web` build),
the tsh pack plugin, this harness and the reduced-motion fix for the header's
GitHub link. The
release is built from origin/master, not from a local checkout, so only
published commits ship.

- **Build.** The `ops/package.sh` steps on a `git archive` export of
  origin/master: `cargo test --workspace --locked` 393 passed, 0 failed,
  2 ignored; frontend 230 passed; release build with `AUTOPHYS_RELEASE=1`;
  `build-web` status ok; packed (`web_id 58f40f4f…`).
- **Rehearsal.** The packed binary on a spare loopback port against a
  qualification collection and server database.
- **Cutover.** The unit was backed up and its ExecStart repointed at the new
  release; one restart, none since. Public `/api/healthz` reports the commit.
  A headless browser shows the GitHub link's transition as `none` under
  `prefers-reduced-motion: reduce` and the normal fade otherwise. The server
  database was backed up first.
- **Rollback.** No workbook format changed between `36120a4` and `49c9c19`, so
  rollback is code-only: restore the unit backup
  `autophys.service.before-49c9c19-reduced-motion-20261130`, `systemctl
  --user daemon-reload`, restart.
- **Dev** serves the web-next (Axum) build with the same fix.

## Review log

**R1–R10, Muse Wonder (full 1.0), 2026-11-08.** All ten adopted:
R1 split belief from claim (DH-5); R2 e-values need a declared null, fresh
data, wealth-splitting across branches (DH-5); R3 exposure ledger (DH-6); R4
typed parameters, units, canonical hash, production cost in the grammar;
R5 `AdequacyChecker`; R6 immutable events, projections, experimental schema
(DH-1 revised); R7 `SearchPolicy` and `BudgetLedger`; R8 authorisation split
from escalation with measured triggers; R9 `Proposal` carries parent, move and
rationale; `CandidateGenerator`; typed `MeasurementSpec`; R10 `BenchEnvironment`
with isolated memory, frozen reasoner, equalised budgets and an external
endpoint. Biggest risk named: the harness manufacturing recorded confidence
that is invalid under exactly the adaptive search it enables. Rules 3–5 and 8
are the answer.

**G1–G10, GLM-5.3, 2026-11-08.** All ten adopted. G1 = R1 (belief/claim
split). G2: the belief normalisation set is frozen at proposal time
(`Node.sibling_set`, `add_batch`). G3: the e-value is constructed, not
asserted: a plug-in prequential likelihood ratio of the node against its
**parent as null**, both at parameters fixed from data seen *before* the fresh
batch; sibling e-values combine by averaging (valid under dependence); alpha
is invested parent→child at registration; `supported` means the null is
rejected **and** no live rival has e > 1 against the node; the false-support
test uses shared-data siblings, not independent branches. G4: evidence and
belief use training data only; every evidence value records its observation
ids. G5: a **closure gate**: `thermal_rc`, `oscillator` and `battery_ecm` must
round-trip grammar → simulator → predictions within tolerance before any
scoring; per-term unit checks; initial conditions are grammar syntax. G6:
`adopt` is a recorded incumbent handoff (model, params, bounds) and
`stop(structure=…)` must name the incumbent. G7: the legal transition table
(`types.TRANSITIONS`) is enforced on replay by both SDK validators. G8 = R6
(provenance bundles). G9: measurement proposals are designer outputs carrying
the hypothesis pair they separate, expected discrimination and cost; the
`exposed` event binds attached data to node ids. G10: the A/B protocol is
pre-registered below; this build logs censored proposals (`rejected` events)
and every budget debit at the proposer and authorisation seams.

**Pre-push review, Codex gpt-6.2-astra, 2026-11-29.**

1. Model comparison records fit exposure for every variant, including comparisons without adoption.
2. Claim batches reject duplicate observation IDs before likelihood calculation, and both SDKs reject duplicate IDs in recorded batches.
3. Validated stops require a fit, sensitivity and passing validation for the working model.
4. Discovery scoring and claim prediction use the investigation's fixed parameter values.
5. Claim writes require a successful alpha debit. A failed write restores the debit, and replay takes it from the first claim event.
6. Proposal batches respect the parent's remaining child capacity. Linear search allows one child per parent.
7. Bench runs apply the resolved manifest configuration and its budget limits.
8. The initial working model uses the simulation timeout during optimization and validation.
9. The reasoner proposer uses the policy's bench-wrapped reasoner, so proposal calls count in the cassette and token meter. The historical passes used the grammar proposer.
10. The up-to-date count uses the live set before scoring can retire nodes.

**Pre-push review round 2, Codex gpt-6.2-astra, 2026-11-29.**

- R2-1 and R2-4. Proposal batches store registration with the children and replay openness from that registration. Alpha is reserved before the likelihood, with the claim and verdict committed together. Scoring commits a complete assessment. Steps and simulation attempts are charged as they start, experiment hours follow the measurement, and completed reasoner replies record token usage even when they exceed the limit.
- R2-2. Inspection, fitting, scoring, sensitivity, validation, curves, plots and experiment design record exposure. Claim exposure covers competing nodes as well.
- R2-3 and R2-6. Outlook, validation, sensitivity and the benchmark use the working model's fit or recorded handoff. Held-out scoring uses the selected simulator in both study arms. A validated stop still needs its own fit.
- R2-5. Grammar and reasoner batches filter canonical duplicates before selecting refinements.
- R2-7. Policy and proposer failures become recorded steps and terminal outcomes when the investigation cannot continue.
- R2-8. The scoring and exposure seams use the same observation ID helper.

**Pre-push review round 3, Codex gpt-6.2-astra, 2026-11-29.**

- R3-1. The live runner, endpoint scorer and summaries exclude estimate metrics for unrefit adoptions, including supplied errors and both sides of paired comparisons.
- R3-2. Completed diagnostics record their dataset version. Resume restores the recorded results and rebuilds sensitivity on that version. A new computation records its exposure before reading the data.
- R3-3. A new score invalidates the preceding adequacy check. The Python and Rust folds require each check to match the current score and its observation batch. Incomplete checks stay eligible for scoring and block a structure stop.
- R3-4. Exposure and claim freshness use a content key independent of import, ordering and split metadata. Dataset and measurement record identifiers keep their existing meaning.
- R3-5. Graph and investigation reads detach nested state from the data handed to policies and tools.

**Pre-push review round 4, Claude Opus 5.5, 2026-11-30.** The operator chose this reviewer while the Codex reviewer was unavailable.

- R4-1. The cached sensitivity records the model it belongs to. Ranking, the experiment outlook, the step trace, the final identifiability check and the reveal reuse it only for the working model at its working estimate, so ranking right after an adoption recomputes at the handoff.
- R4-2. When waiting picks up another writer's attachment, the measurements are copied into the handle's own dataset and the discovery harness reads that same dataset, so later diagnostics record the version that replay checks.

## Pre-registered study protocol (review R10/G10)

Written now so the later study cannot be shaped by its results. Details and
case lists live in `proposals/sw-autoresearch-discovery` (yuzuquats); this is
the binding summary.

- **Arms differ by one seam.** Full harness; `NullClaim`; `LinearHistory`
  search; `RandomDesigner`; `NullMemory`; and the bare reasoner (no graph: the
  existing action set) with the same token, simulation, experiment-hour and
  wall-clock meters.
- **Truths come from a strictly wider class than the grammar** (at least one
  planted case per family is outside it), so grammar closure cannot favour the
  harness arm.
- **Memory is isolated per run**; task families are disjoint from anything
  `remember`ed.
- **Supervisor-tier calls count against the same token meter** as the worker.
- **Primary endpoint, external to the harness:** held-out prediction error and
  structure recovery, with abstain (`inconclusive`) scored separately from
  error (wrong `supported`). False-support rate must stay under alpha.
- **Censorship rate** (proposals the grammar refused / proposals made) is
  reported per arm.
