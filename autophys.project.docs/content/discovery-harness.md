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
| bench | `BenchEnvironment`: hidden truth, an isolated store and memory per run, a frozen reasoner with all I/O logged, equalised `BudgetLedger` limits across arms, and the pre-registered primary endpoint (held-out prediction error, structure recovery, false-support rate) | the existing backtest cases plus a `discovery` section in `hidden/cases.toml` |
```

## Rules the harness enforces regardless of implementation

1. **Identifiability gates claims.** A node whose parameters fail the rule
   cannot be `supported`; it is `underdetermined`, a first-class state.
2. **Adequacy gates claims.** A node that fails the adequacy check is
   `inadequate` whatever its sibling ranking. Belief is relative; adequacy is
   absolute. "Every model is wrong" is a detectable state.
3. **Fresh data only for claims.** Every data access goes through the
   `ExposureLedger` with a purpose. A structure's claim test uses only
   observations acquired after the structure was registered, or never exposed
   to it or to the proposer that made it. No reserved split is carved from
   already-seen data.
4. **Branch count is in the arithmetic.** Alpha wealth is split among sibling
   structures at registration, before any scoring; `Outcome` reports how many
   structures were tried and the wealth each spent.
5. **Belief never reaches the outcome.** Designer weights and search steering
   consume `Belief`; `supported` and `stop` consume `Claim`. Types, not floats.
6. **Every transition is recorded** with hashed inputs: proposer id, move,
   admission and its inputs, escalation tier and its trigger values, budget
   debits.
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

Added to the closed action set (and mirrored in
`sdks/rust/src/agent/actions.json`):

```review-table
| Action | Does | Move |
| ------ | ---- | ---- |
| `propose_model(k)` | ask the proposer for up to k refinements of the node the search policy chose; each becomes a `proposed` child with its alpha share registered | structure |
| `score_hypotheses()` | evidence + adequacy on every live node; belief updated | — |
| `test_claim(node_id)` | run the claim rule on fresh observations for that node | — |
| `rank_discriminating()` | the designer over live hypotheses | — |
| `adopt(node_id)` | make a node the working model | select |
| `propose_measurement(spec)` | a `MeasurementSpec` outside the catalogue; always pending | measurement |
| `recall(query)` | memory lookup; result appears in facts | — |
| `escalate(reason)` | ask the supervisor tier through the escalation policy | — |
```

`stop` gains `structure: <node_id>`; the guard applies rule 9.

## Decisions

```review-table
| Id | Decision | Who | State |
| -- | -------- | --- | ----- |
| DH-1 | hypothesis graph persisted as immutable `hypothesis` events in the shared store; status/belief are projections; schema experimental | agent, pending operator review | planned |
| DH-2 | model structures only through the formula grammar with typed parameters, units and canonical hashes; no arbitrary code from a reasoner | agent, pending operator review | planned |
| DH-3 | GLM-5.3 and Muse Wonder review this design (operator goal text 2026-11-08; a scoped exception to the 2026-11-03 "Muse is not a reviewer" ruling, for this design review only) | operator | done |
| DH-4 | Python first; Rust accepts the record kind and lists the actions only | agent, pending operator review | planned |
| DH-5 | two confidences: `Belief` for steering, `Claim` (e-process on fresh data vs a registered null, alpha wealth split across branches) for support | agent, from review R1/R2 | planned |
| DH-6 | all data access through an `ExposureLedger`; claims use fresh data only | agent, from review R3 | planned |
| DH-7 | e-value construction: plug-in prequential likelihood ratio vs the parent-null, siblings averaged, alpha invested parent→child; support = null rejected and no rival with e > 1 | agent, from review G3 | planned |
| DH-8 | grammar closure gate over the three bundled models before scoring is allowed | agent, from review G5 | planned |
| DH-9 | `adopt` is a recorded incumbent handoff; the stop guard requires the incumbent | agent, from review G6 | planned |

## What is not built now

- No experiment runs, bench runs or reasoner calls (operator direction).
- No Rust port of the discovery logic (AX-2: Python is the numerical reference).
- No embedding memory, no UI view; interfaces leave room for both.
- No fine-tuning changes.

## Validation of the build

Unit tests per seam with at least two implementations each. A fake-reasoner
end-to-end test that proposes inside the grammar, scores, tests a claim on
fresh synthetic data, adopts and stops with a `structure` claim. A simulation
test that `EProcessRule` keeps the false-support rate under alpha across many
random branches with adaptive expansion (the one test that matters most). A
replay-equivalence test between `MemoryGraph` and `RecordedGraph`. Conformance
goldens unchanged for existing kinds; `cargo test` for the validator change.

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
