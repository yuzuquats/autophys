"""The discovery harness's seams: Protocols and the typed values that cross them.

Design: ``autophys.project.docs/content/discovery-harness.md`` (rev 2). Every
seam is a Protocol with at least two implementations chosen by name in the
project's ``discovery`` config. Implementations live in sibling modules; this
module holds only contracts and plain data, so lanes can code against it
without importing each other.

Two confidences cross these seams and they are never one float: ``Belief``
steers search and designer weights (posterior mass over enumerated siblings,
uncalibrated under adaptation); ``Claim`` gates ``supported`` (an e-process on
fresh data against a registered null, alpha wealth split across branches).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Literal, Mapping, Protocol, Sequence, runtime_checkable

import numpy as np

from ..data import Observation
from ..simulator import Simulator
from ..store import canonical

Move = Literal["refit", "select", "structure", "measurement"]
MOVES: tuple[Move, ...] = ("refit", "select", "structure", "measurement")

NodeStatus = Literal["proposed", "scored", "adopted", "supported", "refuted", "retired", "underdetermined", "inadequate"]
NODE_STATUSES: tuple[NodeStatus, ...] = (
    "proposed", "scored", "adopted", "supported", "refuted", "retired", "underdetermined", "inadequate",
)

#: Events a ``hypothesis`` record may carry. They are immutable facts; status,
#: belief and support are projections (design rule 8).
HypothesisEvent = Literal[
    "proposed", "rejected", "registered", "exposed", "scored", "adequacy", "claim_tested", "adopted", "retired", "verdict", "spent", "diagnostic",
]
HYPOTHESIS_EVENTS: tuple[HypothesisEvent, ...] = (
    "proposed", "rejected", "registered", "exposed", "scored", "adequacy", "claim_tested", "adopted", "retired", "verdict", "spent", "diagnostic",
)
#: ``verdict``: a derived status with its reason and a hash of the evidence/claims it came from; replay
#: recomputes the hash (lane B).
#: ``rejected``: a proposer's raw output the grammar refused (hash + reason), so the censorship rate is measurable.

#: Legal status transitions (design rule 8, review G7). A replay that sees an
#: illegal transition fails verification in both SDKs.
TRANSITIONS: dict[str, tuple[str, ...]] = {
    "proposed": ("scored", "retired", "inadequate", "underdetermined"),
    "scored": ("adopted", "supported", "refuted", "retired", "inadequate", "underdetermined", "scored"),
    "adopted": ("supported", "refuted", "retired", "inadequate", "underdetermined", "scored"),
    "underdetermined": ("scored", "retired", "refuted"),
    "inadequate": ("scored", "retired", "refuted"),
    "supported": ("refuted", "retired"),
    "refuted": (),
    "retired": (),
}

#: Experimental record schema for ``hypothesis`` payloads (design rule 8).
HYPOTHESIS_SCHEMA = 0


# --------------------------------------------------------------------------
# Model structure (grammar seam)


@dataclass(frozen=True)
class ParamDecl:
    """A typed parameter declaration: unit, bounds and the prior the scorers use."""

    name: str
    unit: str
    lo: float
    hi: float
    prior: str = "log-uniform"  # "log-uniform" | "uniform"; scorers may refuse others


@dataclass(frozen=True)
class StateDecl:
    name: str
    unit: str
    initial: str  # a grammar expression over inputs and parameters (often a literal)


@dataclass(frozen=True)
class ObservableDecl:
    """Maps model quantities to a measured channel, with its noise and cost."""

    channel: str
    expression: str  # a grammar expression over states, inputs and parameters
    unit: str
    noise: str = "declared"  # "declared" = the dataset's sigma; or a literal sigma
    cost_hours: float = 0.0


@dataclass(frozen=True)
class ModelSpec:
    """A model structure in the grammar. ``Grammar.parse`` is the only constructor callers should use."""

    name: str
    params: tuple[ParamDecl, ...]
    states: tuple[StateDecl, ...]
    derivatives: Mapping[str, str]  # state name -> expression for d state / dt
    observables: tuple[ObservableDecl, ...]
    inputs: tuple[str, ...] = ()  # experiment settings the expressions may read
    #: The grammar text is authoritative: input units/defaults/aliases, ``let``s, tables and solver
    #: settings live only there, and every ``Grammar`` method re-parses it (cached) and refuses a spec
    #: whose fields disagree with it. An empty text is rebuilt from the fields (dimensionless inputs).
    text: str = ""
    production_cost: float = 0.0  # summed cost of the grammar productions used

    @property
    def param_names(self) -> list[str]:
        return [p.name for p in self.params]


@dataclass(frozen=True)
class MeasurementSpec:
    """A measurement outside the catalogue: an observable, a noise model, a cost, and the settings to run it with."""

    observable: ObservableDecl
    settings: Mapping[str, Any]
    description: str = ""


@runtime_checkable
class Grammar(Protocol):
    name: str
    version: str

    def parse(self, text: str) -> ModelSpec: ...
    def canonical(self, spec: ModelSpec) -> str:
        """A hash equal for mathematically equivalent specs (commutativity, constant folding, renamed states)."""
        ...
    def check_dimensions(self, spec: ModelSpec) -> list[str]:
        """Dimensional problems, empty when consistent."""
        ...
    def compile(self, spec: ModelSpec, catalogue: Mapping[str, Mapping[str, Any]] | None = None) -> Simulator: ...
    def refinements(self, spec: ModelSpec) -> list[tuple[ModelSpec, str, float]]:
        """One-step productions: (child, production name, production cost)."""
        ...


# --------------------------------------------------------------------------
# Graph seam


@dataclass(frozen=True)
class Proposal:
    parent_id: str | None
    move: Move
    spec: ModelSpec
    rationale: str
    proposer_id: str
    production: str = ""


@dataclass
class Node:
    id: str  # content-addressed: hash(canonical spec, parent_id, move, proposer_id)
    proposal: Proposal
    canonical: str
    status: NodeStatus = "proposed"
    #: ids of the proposals made in the same batch, frozen at proposal time
    #: (review G2): belief normalises over this set, never over "whoever got scored".
    sibling_set: tuple[str, ...] = ()
    null_id: str | None = None
    alpha_share: float = 0.0
    evidence: "Evidence | None" = None
    adequacy: "Adequacy | None" = None
    claims: list["Claim"] = field(default_factory=list)

    @property
    def parent_id(self) -> str | None:
        return self.proposal.parent_id


@runtime_checkable
class GraphSnapshot(Protocol):
    """A read-only view policies receive. Mutation goes through ``HypothesisGraph`` only."""

    def node(self, node_id: str) -> Node: ...
    def nodes(self) -> list[Node]: ...
    def children(self, node_id: str) -> list[Node]: ...
    def parent(self, node_id: str) -> Node | None: ...
    def live(self) -> list[Node]:
        """Nodes that are neither retired nor refuted."""
        ...
    def root_ids(self) -> list[str]: ...
    def adopted(self) -> str | None:
        """The incumbent node id (review G6); ``stop(structure=...)`` must name it."""
        ...


@runtime_checkable
class HypothesisGraph(GraphSnapshot, Protocol):
    def add(self, proposal: Proposal, canonical: str) -> str:
        """Add a node; returns the existing id when the canonical hash is already present (dedup)."""
        ...
    def add_batch(self, proposals: Sequence[tuple[Proposal, str]], *,
                  register: Callable[[str, str | None, int], float] | None = None) -> list[str]:
        """Add k sibling proposals at once; every node's ``sibling_set`` is the whole batch (review G2)."""
        ...
    def reject(self, parent_id: str | None, raw_hash: str, reason: str, proposer_id: str) -> None:
        """Record a proposer output the grammar refused (review G10: censorship is measurable)."""
        ...
    def register(self, node_id: str, null_id: str | None, alpha_share: float) -> None: ...
    def set_status(self, node_id: str, status: NodeStatus, reason: str = "") -> None: ...
    def attach_evidence(self, node_id: str, evidence: "Evidence") -> None: ...
    def attach_adequacy(self, node_id: str, adequacy: "Adequacy", *, evidence: "Evidence") -> None: ...
    def attach_claim(self, node_id: str, claim: "Claim", *, shared: bool = False,
                     support_reason: str | None = None) -> None: ...
    def adopt(self, node_id: str, params: Mapping[str, float] | None = None,
              bounds: Mapping[str, tuple[float, float]] | None = None) -> None:
        """The recorded incumbent handoff (DH-9): model, params and bounds swapped in one event."""
        ...
    def handoff(self) -> dict | None:
        """The incumbent's recorded params and bounds, if any."""
        ...
    def record_exposure(self, node_id: str, purpose: "Purpose", observation_ids: Iterable[str], *,
                        shared: bool = False) -> None: ...
    def snapshot(self) -> GraphSnapshot: ...
    def export(self) -> dict:
        """JSON-able export: nodes, edges, projections. Input to ``Memory.remember``."""
        ...


# --------------------------------------------------------------------------
# Exposure seam (design rule 3)

Purpose = Literal["propose", "fit", "score", "adequacy", "claim", "design", "facts"]


@runtime_checkable
class ExposureLedger(Protocol):
    def record(self, node_id: str, purpose: Purpose, observation_ids: Iterable[str], *,
               shared: bool = False) -> None: ...
    def seen(self, node_id: str) -> set[str]: ...
    def fresh_for(self, node_id: str, observations: Sequence[Observation]) -> list[Observation]:
        """Observations never exposed to ``node_id`` for any purpose, nor to its proposer's inputs."""
        ...
    def exposures(self, node_id: str) -> list[tuple[Purpose, tuple[str, ...]]]: ...


def observation_id(obs: Observation) -> str:
    """Identify the measurement used by discovery, independent of its import or split."""
    body = obs.to_dict()
    channels = sorted(body["y"])
    # Sort whole rows, so order is irrelevant without losing the channel/time pairing.
    samples = sorted(zip(body["t"], *(body["y"][ch] for ch in channels)), key=canonical)
    measurement = {"experiment": obs.experiment, "settings": body["settings"], "samples": samples,
                   "sigma": {ch: body["sigma"][ch] for ch in channels}}
    return f"{obs.experiment}:{hashlib.sha256(canonical(measurement).encode()).hexdigest()}"


# --------------------------------------------------------------------------
# Evidence, adequacy, belief, claim


@dataclass(frozen=True)
class Evidence:
    node_id: str
    log_evidence: float
    #: maximised log-likelihood of the fit on ``observation_ids`` (the claim rule's
    #: plug-in parameters come from here; review G3)
    log_likelihood: float
    chi2_per_n: float
    n_params: int
    n_obs: int
    params: Mapping[str, float]
    observation_ids: tuple[str, ...]
    scorer_id: str
    scorer_version: str
    seed: int | None = None
    fit_hash: str = ""
    #: scorer diagnostics (SMC evaluations and stages, Laplace ridge, caps); never consumed by rules
    detail: Mapping[str, float] = field(default_factory=dict)

    def provenance(self) -> dict:
        return {"scorer_id": self.scorer_id, "scorer_version": self.scorer_version, "seed": self.seed,
                "observation_ids": list(self.observation_ids), "fit_hash": self.fit_hash}


@runtime_checkable
class EvidenceScorer(Protocol):
    id: str
    version: str

    def score(self, spec: ModelSpec, sim: Simulator, observations: Sequence[Observation], *, seed: int = 0,
              node_id: str = "", initial: Mapping[str, float] | None = None) -> Evidence: ...


@dataclass(frozen=True)
class Adequacy:
    node_id: str
    passed: bool
    statistic: float
    p_value: float
    checker_id: str
    observation_ids: tuple[str, ...]


@runtime_checkable
class AdequacyChecker(Protocol):
    id: str

    def check(self, spec: ModelSpec, sim: Simulator, params: Mapping[str, float], observations: Sequence[Observation],
              *, seed: int = 0, node_id: str = "") -> Adequacy: ...


@dataclass(frozen=True)
class Belief:
    """Steering weight only. Never consumed by ``supported`` or ``stop`` (design rule 5)."""

    node_id: str
    mass: float


@runtime_checkable
class BeliefRule(Protocol):
    id: str

    def update(self, snapshot: GraphSnapshot) -> dict[str, Belief]: ...


@dataclass(frozen=True)
class Claim:
    """One claim test on fresh data. ``e_value`` multiplies across sequential fresh batches for the same node."""

    node_id: str
    null_id: str | None
    e_value: float
    alpha_spent: float
    observation_ids: tuple[str, ...]
    rule_id: str
    rule_version: str


@runtime_checkable
class ClaimRule(Protocol):
    id: str
    version: str
    alpha: float

    def register(self, node_id: str, null_id: str | None, siblings: int) -> float:
        """Register a node against its null; returns the alpha share allotted (wealth split across siblings)."""
        ...
    def test_cost(self, node: Node) -> float: ...

    def test(self, node: Node, null: Node | None, grammar: Grammar, fresh: Sequence[Observation], *, seed: int = 0) -> Claim:
        """A plug-in prequential e-value: the predictive likelihood ratio of ``node`` against ``null`` on
        ``fresh`` observations, both evaluated at parameters fixed from data seen *before* ``fresh``
        (review G3). Valid under the null at those parameters; the design records this as an agent choice.
        """
        ...
    def cumulative_e(self, node: Node) -> float: ...
    def supported(self, node: Node, rivals: Sequence[Node]) -> bool:
        """True when the cumulative e-value against the null exceeds 1 / alpha_share, adequacy passed, and no
        live rival holds a larger cumulative e against the shared null (the implemented approximation of
        review G3's "rejection of every live rival"; ``pairwise_e`` exists for the exact pairwise test).
        """
        ...


# --------------------------------------------------------------------------
# Design seam


@dataclass(frozen=True)
class Candidate:
    """Something the runner could do next: a catalogue experiment, an edited one, or a measurement proposal."""

    name: str
    settings: Mapping[str, Any]
    cost_hours: float = 0.0
    measurement: MeasurementSpec | None = None


@dataclass(frozen=True)
class Ranked:
    candidate: Candidate
    score: float
    detail: Mapping[str, float] = field(default_factory=dict)
    #: for discriminating designs: the pair of live hypotheses this candidate separates best (review G9)
    discriminates: tuple[str, str] | None = None


@runtime_checkable
class CandidateGenerator(Protocol):
    id: str

    def candidates(self, snapshot: GraphSnapshot, catalogue: Mapping[str, dict], limits: Mapping[str, int | None]) -> list[Candidate]: ...


@runtime_checkable
class Designer(Protocol):
    id: str

    def rank(self, candidates: Sequence[Candidate], snapshot: GraphSnapshot, beliefs: Mapping[str, Belief],
             grammar: Grammar, noise: Mapping[str, float], *, seed: int = 0,
             observations: Sequence[Observation] = ()) -> list[Ranked]: ...


@runtime_checkable
class Objective(Protocol):
    id: str

    def utility(self, params: Mapping[str, float], spec: ModelSpec, sim: Simulator,
                decision: Mapping[str, float] | None = None) -> float:
        """Utility of ``decision`` (a point in ``decision_space``; None = each axis midpoint)."""
        ...
    @property
    def decision_space(self) -> Mapping[str, tuple[float, float]]: ...


# --------------------------------------------------------------------------
# Memory, search, authorisation, escalation, budget


@dataclass(frozen=True)
class Note:
    source: str
    text: str
    score: float


@runtime_checkable
class Memory(Protocol):
    id: str

    def recall(self, query: str, k: int = 5) -> list[Note]: ...
    def remember(self, export: Mapping[str, Any], *, source: str) -> None: ...


StepKind = Literal["expand", "score", "claim", "design", "stop"]


@dataclass(frozen=True)
class SearchStep:
    kind: StepKind
    node_id: str | None = None
    reason: str = ""


@runtime_checkable
class SearchPolicy(Protocol):
    id: str

    def next(self, snapshot: GraphSnapshot, beliefs: Mapping[str, Belief], budget: "BudgetView") -> SearchStep: ...
    def remaining_children(self, snapshot: GraphSnapshot, node_id: str) -> int: ...


@dataclass(frozen=True)
class Admission:
    allowed: bool
    needs_approval: bool
    reason: str


@runtime_checkable
class AuthorizationPolicy(Protocol):
    id: str

    def admit(self, actor: str, move: Move, estimated_cost: Mapping[str, float], snapshot: GraphSnapshot, budget: "BudgetView") -> Admission: ...


Tier = Literal["worker", "supervisor"]


@dataclass(frozen=True)
class Triggers:
    """Measured quantities an escalation policy may read. No free text."""

    adequacy_failed: bool
    steps_without_belief_change: int
    budget_fraction_used: float
    live_structures: int


@runtime_checkable
class EscalationPolicy(Protocol):
    id: str

    def tier(self, triggers: Triggers, previous: Tier) -> Tier: ...


BudgetKind = Literal["simulations", "tokens", "experiment_hours", "alpha", "openness", "steps"]


@runtime_checkable
class BudgetView(Protocol):
    def limit(self, kind: BudgetKind) -> float | None: ...
    def spent(self, kind: BudgetKind) -> float: ...
    def left(self, kind: BudgetKind) -> float | None: ...
    def fraction_used(self) -> float:
        """Max over bounded kinds of spent/limit."""
        ...


@runtime_checkable
class BudgetLedger(BudgetView, Protocol):
    def debit(self, kind: BudgetKind, amount: float, by: str) -> None:
        """Raises ``BudgetExhausted`` when the debit would cross the limit."""
        ...
    def entries(self) -> list[tuple[BudgetKind, float, str]]: ...


class BudgetExhausted(RuntimeError):
    pass


class DiscoveryError(ValueError):
    """A contract violation at a seam (bad grammar text, unknown node, unregistered claim)."""
