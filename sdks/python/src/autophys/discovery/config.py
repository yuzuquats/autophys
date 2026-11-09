"""The ``discovery`` section of a project: which implementation fills each seam, chosen by name.

``Project.discovery`` holds a :class:`DiscoveryConfig`; ``None`` keeps the
calibration loop and the project's config hash byte-identical (the section
enters ``Project.config()`` only when set). :func:`build` resolves the names to
objects and returns the :class:`~autophys.discovery.harness.DiscoveryHarness`
an investigation owns. A study swaps one seam by changing one string (R10).

Dict / TOML shape (every key optional except as noted; defaults shown)::

    [discovery]
    enabled = true
    graph = "recorded"          # memory | recorded
    grammar = "formula"         # formula
    proposer = "grammar"        # grammar | reasoner
    evidence = "laplace"        # bic | laplace | smc
    adequacy = "chi2"           # chi2 | ppc
    belief = "posterior"        # posterior | uniform
    claim = "eprocess"          # eprocess | null
    designer = "disagreement"   # fisher | disagreement | decision | random
    generator = "catalogue"     # catalogue | edited
    memory = "null"             # null | retrieval
    search = "best_first"       # best_first | linear
    authorization = "budgeted"  # fixed | fixed:<level 0..4> | budgeted | budgeted:<openness>
    escalation = "triggered"    # never | triggered
    alpha = 0.05
    max_children = 4
    openness_level = 3          # used by "fixed"
    structure_budget = 12.0     # used by "budgeted" and as the openness meter's limit
    score_starts = 2            # multistart count of each evidence fit
    simulation_timeout_s = 20.0 # wall-clock limit of one simulation of a hypothesis (finite, > 0; always on)
    score_timeout_s = 120.0     # wall-clock budget of one score_hypotheses call across structures (finite, > 0; always on)
    root = "model ...\\n..."      # grammar text or a bundled model name; absent = the project's simulator
    objective = "R*C"           # a ScalarObjective expression (designer "decision"); "none" = absent
    decision_space = { power = [1.0, 20.0] }
    limits = { steps = 40, simulations = 4000 }   # budget-meter limits (steps simulations tokens
                                                  # experiment_hours alpha openness); absent = project budgets
    memory_root = "/path"       # where "retrieval" memory persists (run location: not in to_dict)
    evidence_dir = "/path"      # bench evidence directory (run location: not in to_dict)

``from_dict`` also accepts the implementations' ``id`` strings (``posterior-mass``,
``e-process``, ``null-claim``, ``best-first``, ``linear-history``,
``fixed-openness``, ``budgeted-openness``, ``posterior-predictive``) and the
bench's key names ``candidates`` (= ``generator``) and ``openness``
(= ``openness_level``), so ``autophys.discovery.bench`` configurations load as is.
The bench's ``[discovery]`` section carries neither ``simulation_timeout_s`` nor
``score_timeout_s``: bench runs use the defaults.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Callable, Mapping

from .types import DiscoveryError

#: Implementation ``id`` -> configuration name, per seam (``from_dict`` accepts either).
ID_ALIASES: dict[str, dict[str, str]] = {
    "adequacy": {"posterior-predictive": "ppc"},
    "belief": {"posterior-mass": "posterior"},
    "claim": {"e-process": "eprocess", "null-claim": "null"},
    "search": {"best-first": "best_first", "linear-history": "linear"},
    "authorization": {"fixed-openness": "fixed", "budgeted-openness": "budgeted"},
}
#: Bench key -> configuration key.
KEY_ALIASES: dict[str, str] = {"candidates": "generator", "openness": "openness_level"}
#: Keys that locate a run rather than configure it: accepted, never part of ``to_dict`` (the config hash).
RUN_KEYS: tuple[str, ...] = ("memory_root", "evidence_dir")
#: Wall-clock seconds one simulation of a hypothesis may take (improvement #19; ``to_dict`` omits the default).
DEFAULT_SIMULATION_TIMEOUT_S = 20.0
DEFAULT_SCORE_TIMEOUT_S = 120.0
LIMIT_KINDS: tuple[str, ...] = ("steps", "simulations", "tokens", "experiment_hours", "alpha", "openness")

#: Implementation names per seam (the first is the default unless the dataclass says otherwise).
CHOICES: dict[str, tuple[str, ...]] = {
    "graph": ("memory", "recorded"),
    "grammar": ("formula",),
    "proposer": ("grammar", "reasoner"),
    "evidence": ("bic", "laplace", "smc"),
    "adequacy": ("chi2", "ppc"),
    "belief": ("posterior", "uniform"),
    "claim": ("eprocess", "null"),
    "designer": ("fisher", "disagreement", "decision", "random"),
    "generator": ("catalogue", "edited"),
    "memory": ("null", "retrieval"),
    "search": ("best_first", "linear"),
    "escalation": ("never", "triggered"),
}


def _authorization(text: str, level: int, structure_budget: float) -> tuple[str, float]:
    """``(kind, value)`` from ``fixed``/``fixed:<level>``/``budgeted``/``budgeted:<n>``."""
    if not isinstance(text, str):
        raise DiscoveryError("discovery.authorization must be a string")
    kind, sep, value = text.partition(":")
    if kind not in ("fixed", "budgeted"):
        raise DiscoveryError(f"discovery.authorization {text!r}: expected fixed[:<level>] or budgeted[:<openness>]")
    if not sep:
        return kind, float(level if kind == "fixed" else structure_budget)
    try:
        number = float(value)
    except ValueError:
        raise DiscoveryError(f"discovery.authorization {text!r}: {value!r} is not a number") from None
    if kind == "fixed" and (number != int(number) or not 0 <= number <= 4):
        raise DiscoveryError(f"discovery.authorization {text!r}: the level must be an integer 0..4")
    if kind == "budgeted" and not number >= 0:
        raise DiscoveryError(f"discovery.authorization {text!r}: the openness budget must be >= 0")
    return kind, number


@dataclass(frozen=True)
class DiscoveryConfig:
    """Seam choices and harness constants; see the module docstring for the dict/TOML shape."""

    enabled: bool = True
    graph: str = "recorded"
    grammar: str = "formula"
    proposer: str = "grammar"
    evidence: str = "laplace"
    adequacy: str = "chi2"
    belief: str = "posterior"
    claim: str = "eprocess"
    designer: str = "disagreement"
    generator: str = "catalogue"
    memory: str = "null"
    search: str = "best_first"
    authorization: str = "budgeted"
    escalation: str = "triggered"
    alpha: float = 0.05
    max_children: int = 4
    openness_level: int = 3
    structure_budget: float = 12.0
    score_starts: int = 2
    simulation_timeout_s: float = DEFAULT_SIMULATION_TIMEOUT_S
    score_timeout_s: float = DEFAULT_SCORE_TIMEOUT_S
    root: str | None = None
    objective: str | None = None
    decision_space: Mapping[str, tuple[float, float]] | None = field(default=None)
    limits: Mapping[str, float | None] | None = None
    memory_root: str | None = None
    evidence_dir: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise DiscoveryError("discovery.enabled must be a boolean")
        for seam, names in CHOICES.items():
            value = getattr(self, seam)
            if value not in names:
                raise DiscoveryError(f"discovery.{seam} {value!r} is not an implementation; choose one of "
                                     f"{', '.join(names)}")
        if not 0 < float(self.alpha) < 1:
            raise DiscoveryError("discovery.alpha must be in (0, 1)")
        if isinstance(self.max_children, bool) or not isinstance(self.max_children, int) or self.max_children < 1:
            raise DiscoveryError("discovery.max_children must be an integer >= 1")
        if self.openness_level not in (0, 1, 2, 3, 4):
            raise DiscoveryError("discovery.openness_level must be 0..4")
        if not float(self.structure_budget) >= 0:
            raise DiscoveryError("discovery.structure_budget must be >= 0")
        if isinstance(self.score_starts, bool) or not isinstance(self.score_starts, int) or self.score_starts < 1:
            raise DiscoveryError("discovery.score_starts must be an integer >= 1")
        t = self.simulation_timeout_s
        if isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t) or not t > 0:
            raise DiscoveryError("discovery.simulation_timeout_s must be a finite number of seconds > 0 "
                                 "(there is always a limit)")
        object.__setattr__(self, "simulation_timeout_s", float(t))
        t = self.score_timeout_s
        if isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t) or not t > 0:
            raise DiscoveryError("discovery.score_timeout_s must be a finite number of seconds > 0 "
                                 "(one score_hypotheses call always has a wall-clock budget)")
        object.__setattr__(self, "score_timeout_s", float(t))
        _authorization(self.authorization, self.openness_level, self.structure_budget)
        if self.root is not None and not isinstance(self.root, str):
            raise DiscoveryError("discovery.root must be grammar text")
        if self.decision_space is not None:
            space = {}
            for k, v in dict(self.decision_space).items():
                if not (isinstance(v, (list, tuple)) and len(v) == 2):
                    raise DiscoveryError(f"discovery.decision_space[{k!r}] must be [lo, hi]")
                space[str(k)] = (float(v[0]), float(v[1]))
            object.__setattr__(self, "decision_space", space)
        if self.limits is not None:
            lim = {}
            for k, v in dict(self.limits).items():
                if k not in LIMIT_KINDS:
                    raise DiscoveryError(f"discovery.limits: unknown kind {k!r}; known: {', '.join(LIMIT_KINDS)}")
                if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or not v >= 0):
                    raise DiscoveryError(f"discovery.limits.{k} must be a number >= 0 or absent")
                lim[k] = None if v is None else float(v)
            object.__setattr__(self, "limits", lim)
        for k in RUN_KEYS:
            if getattr(self, k) is not None and not isinstance(getattr(self, k), str):
                raise DiscoveryError(f"discovery.{k} must be a path string")
        if self.designer == "decision" and self.objective is None:
            raise DiscoveryError("discovery.designer 'decision' needs discovery.objective")

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "DiscoveryConfig":
        known = {f.name for f in fields(cls)}
        out: dict[str, Any] = {}
        for k, v in dict(d).items():
            key = KEY_ALIASES.get(k, k)
            if key in out:
                raise DiscoveryError(f"discovery key {k!r} repeats {key!r}")
            out[key] = v
        unknown = sorted(set(out) - known)
        if unknown:
            raise DiscoveryError(f"unknown discovery keys {unknown}; known: {sorted(known)}")
        for seam, aliases in ID_ALIASES.items():
            if isinstance(out.get(seam), str):
                out[seam] = aliases.get(out[seam], out[seam])
        if out.get("objective") == "none":
            out["objective"] = None
        return cls(**out)

    def to_dict(self) -> dict:
        """The canonical JSON-able form recorded in ``Project.config()``."""
        out = asdict(self)
        for k in RUN_KEYS:
            out.pop(k)
        if self.limits is None:
            out.pop("limits")
        if self.simulation_timeout_s == DEFAULT_SIMULATION_TIMEOUT_S:
            out.pop("simulation_timeout_s")  # configs recorded before the guard existed keep their hash
        if self.score_timeout_s == DEFAULT_SCORE_TIMEOUT_S:
            out.pop("score_timeout_s")  # likewise for the per-score budget (OQ-7)
        if self.decision_space is not None:
            out["decision_space"] = {k: [lo, hi] for k, (lo, hi) in sorted(self.decision_space.items())}
        return out


# --------------------------------------------------------------------------
# Name -> implementation


def _scorer(name: str, starts: int):
    from .evidence import BicScorer, LaplaceScorer, SmcScorer

    return {"bic": BicScorer, "laplace": LaplaceScorer, "smc": SmcScorer}[name](n_starts=starts)


def _adequacy(name: str, alpha: float):
    from .adequacy import Chi2Adequacy, PosteriorPredictiveAdequacy

    return Chi2Adequacy(alpha) if name == "chi2" else PosteriorPredictiveAdequacy(alpha=alpha)


def _belief(name: str):
    from .belief import PosteriorMass, UniformBelief

    return PosteriorMass() if name == "posterior" else UniformBelief()


def _claim(name: str, alpha: float):
    from .claim import EProcessRule, NullClaim

    return EProcessRule(alpha) if name == "eprocess" else NullClaim(alpha)


def _designer_factory(cfg: DiscoveryConfig, seed: int) -> Callable[[list], Any]:
    """Designers take the observations in hand at construction; the harness builds one per ranking."""
    from .designer import DecisionDesigner, DisagreementDesigner, FisherDesigner, RandomDesigner
    from .objective import ScalarObjective

    if cfg.designer == "fisher":
        return lambda obs: FisherDesigner(obs)
    if cfg.designer == "disagreement":
        return lambda obs: DisagreementDesigner(obs)
    if cfg.designer == "random":
        return lambda obs: RandomDesigner(seed)
    objective = ScalarObjective(cfg.objective or "0", cfg.decision_space)
    return lambda obs: DecisionDesigner(objective, obs)


def _generator(name: str, experiments: Mapping[str, dict]):
    from .designer import CatalogueCandidates, EditedCandidates

    return CatalogueCandidates(experiments) if name == "catalogue" else EditedCandidates(experiments=experiments)


def _memory(name: str, root: str | None = None):
    from .memory import NullMemory, RetrievalMemory

    return NullMemory() if name == "null" else RetrievalMemory(root)


def _search(name: str, max_children: int):
    from .search import BestFirst, LinearHistory

    return BestFirst(max_children=max_children) if name == "best_first" else LinearHistory()


def _authorizer(cfg: DiscoveryConfig):
    from .policy import BudgetedOpenness, FixedOpenness

    kind, value = _authorization(cfg.authorization, cfg.openness_level, cfg.structure_budget)
    return FixedOpenness(int(value)) if kind == "fixed" else BudgetedOpenness(value)


def _escalation(name: str):
    from .policy import NeverEscalate, TriggeredEscalation

    return NeverEscalate() if name == "never" else TriggeredEscalation()


def _proposer(name: str, reasoner: Any):
    from .proposer import GrammarProposer, ReasonerProposer

    return GrammarProposer() if name == "grammar" else ReasonerProposer(reasoner)


def resolve(cfg: DiscoveryConfig, *, experiments: Mapping[str, dict] | None = None, seed: int = 0,
            reasoner: Any = None) -> dict[str, Any]:
    """Every seam object except the graph (which needs the store): ``{seam: object}``."""
    from .grammar import FormulaGrammar

    return {
        "grammar": FormulaGrammar(),
        "proposer": _proposer(cfg.proposer, reasoner),
        "scorer": _scorer(cfg.evidence, cfg.score_starts),
        "adequacy": _adequacy(cfg.adequacy, cfg.alpha),
        "belief": _belief(cfg.belief),
        "claim": _claim(cfg.claim, cfg.alpha),
        "designer": _designer_factory(cfg, seed),
        "generator": _generator(cfg.generator, experiments or {}),
        "memory": _memory(cfg.memory, cfg.memory_root),
        "search": _search(cfg.search, cfg.max_children),
        "authorization": _authorizer(cfg),
        "escalation": _escalation(cfg.escalation),
    }


def root_text(cfg: DiscoveryConfig, simulator_name: str) -> str:
    """The root hypothesis: ``cfg.root`` (grammar text or a bundled model name), else the project's simulator."""
    from .grammar import BUNDLED_SPECS

    if cfg.root is not None:
        return BUNDLED_SPECS.get(cfg.root.strip(), cfg.root) if "\n" not in cfg.root.strip() else cfg.root

    if simulator_name not in BUNDLED_SPECS:
        raise DiscoveryError(f"discovery needs a root structure: {simulator_name!r} is not a bundled model "
                             f"({', '.join(sorted(BUNDLED_SPECS))}); set discovery.root to its grammar text")
    return BUNDLED_SPECS[simulator_name]


def build(config: DiscoveryConfig, project: Any, dataset: Any, store: Any, investigation_id: str, seed: int = 0,
          *, reasoner: Any = None, resume: bool = False, call_budget: Any = None, limits: Mapping | None = None,
          fixed: Mapping[str, float] | None = None):
    """The harness for one investigation. ``resume`` rebuilds it from the store's records (no new root)."""
    from .harness import DiscoveryHarness

    return DiscoveryHarness(config, project, dataset, store, investigation_id, seed=seed, reasoner=reasoner,
                            resume=resume, call_budget=call_budget, limits=limits, fixed=fixed)


__all__ = ["CHOICES", "DiscoveryConfig", "build", "resolve", "root_text"]
