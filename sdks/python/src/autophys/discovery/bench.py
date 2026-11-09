"""The bench seam: the environment the pre-registered discovery A/B study runs in.

Design: ``autophys.project.docs/content/discovery-harness.md``, the ``bench``
row of the seam table and "Pre-registered study protocol" (review R10/G10).
This module makes the study runnable without further code; it runs nothing by
itself. What it fixes, so the study cannot be shaped by its results:

* **Arms differ by one seam.** :data:`ARMS` names each arm by the overrides it
  applies over the full configuration (``full`` applies none; ``bare``
  disables discovery, leaving the existing action set). :meth:`BenchEnvironment.check_arms`
  refuses an arm that changes more or less than one key.
* **Isolation per run.** :meth:`BenchEnvironment.open_run` gives every
  ``(arm, case, seed)`` a new directory, a new store and a new memory root,
  and refuses to reuse one. Retrieval memory is pre-loaded only from a corpus
  whose task family differs from the case's (:class:`CorpusEntry`).
* **A frozen reasoner with all I/O logged.** :meth:`BenchEnvironment.frozen_reasoner`
  wraps any :class:`~autophys.reasoner.Reasoner` in a
  :class:`~autophys.reasoner.RecordingReasoner` writing the run's
  ``reasoner.jsonl`` (or replays a cassette with a
  :class:`~autophys.reasoner.ReplayReasoner`), and meters its tokens.
* **Equalised budgets.** One ``limits`` mapping (simulations, tokens,
  experiment hours, steps, alpha) is the same for every arm. Supervisor-tier
  calls debit the same ``tokens`` meter as the worker (the tier is only the
  debit's ``by`` label); lane E records which tier made each call.
* **The primary endpoint is external to the harness.** :func:`score` reads
  the outcome record and the graph export and grades them against the
  hidden truth: held-out prediction RMSE, structure recovery, abstention
  (``inconclusive``) scored apart from error (a wrong ``validated`` claim),
  false support and censorship. :func:`summarise` aggregates per arm with
  Wilson intervals and paired bootstrap differences.
* **Truths wider than the grammar.** Every case declares a ``family`` and
  whether its truth is in the grammar; :meth:`BenchEnvironment.check_protocol`
  refuses a case list in which some family has no out-of-grammar case.

Case shape (``hidden/cases.toml``, read by :func:`case_discovery`)::

    [case.NAME.discovery]
    family = "thermal-offset"          # task family; memory corpora must come from another
    in_grammar = true                  # false: the truth is outside the grammar's refinements
    expected_structure = "truth"       # "truth" | "root" | "none" | grammar text
    [case.NAME.discovery.truth]
    spec = '''model ...'''             # in-grammar truth as grammar text, or
    project = "truths:attr"            # an out-of-grammar truth simulator in the example folder (EX-6)
    params = { off_T = 0.3 }           # truth values beyond the backtest's [truth]

``[discovery]`` in ``example.toml`` (read by :func:`discovery_section`) holds
the settings in :data:`SETTINGS`, one implementation name per seam in
:data:`SEAMS`, and ``[discovery.limits]``.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np

from .budget import Ledger, MeteredReasoner, reply_tokens
from ..synthetic import estimate_eligible

#: Seams chosen by implementation name. Values are the implementations' ``id``s where they have one.
SEAMS: tuple[str, ...] = ("graph", "proposer", "evidence", "adequacy", "belief", "claim", "candidates", "designer",
                          "memory", "search", "authorization", "escalation", "objective")
#: Plain settings beside the seams.
SETTINGS: tuple[str, ...] = ("enabled", "root", "alpha", "max_children", "openness")
#: Budget kinds the bench equalises across arms (``budget.KINDS`` minus openness, which the authorisation seam owns).
LIMIT_KINDS: tuple[str, ...] = ("simulations", "tokens", "experiment_hours", "steps", "alpha")
#: Keys :meth:`BenchEnvironment.open_run` adds to a run's configuration: they locate the run, never vary by arm.
RUN_KEYS: tuple[str, ...] = ("memory_root", "evidence_dir")

#: The full configuration. An example's ``[discovery]`` overrides any of these.
FULL: dict[str, Any] = {
    "enabled": True, "root": "thermal_rc", "alpha": 0.05, "max_children": 4, "openness": 3,
    "graph": "recorded", "proposer": "grammar", "evidence": "laplace", "adequacy": "chi2",
    "belief": "posterior-mass", "claim": "e-process", "candidates": "catalogue", "designer": "disagreement",
    "memory": "retrieval", "search": "best-first", "authorization": "fixed-openness", "escalation": "never",
    "objective": "none",
}

#: The pre-registered arms: overrides over the full configuration, exactly one key each (except ``full``).
ARMS: dict[str, dict[str, Any]] = {
    "full": {},
    "null_claim": {"claim": "null-claim"},
    "linear_search": {"search": "linear-history"},
    "random_designer": {"designer": "random"},
    "null_memory": {"memory": "null"},
    "bare": {"enabled": False},
}

EXPECTED_TOKENS = ("truth", "root", "none")
_ARM = re.compile(r"[a-z0-9_]+\Z")
#: z for a two-sided 95% interval.
Z95 = 1.959963984540054


class BenchError(ValueError):
    """A bench declaration or protocol violation (a bad arm, a leaking corpus, a missing family)."""


# --------------------------------------------------------------------------
# Declarations


def discovery_section(raw: Mapping[str, Any] | None, what: str = "[discovery]") -> dict[str, Any] | None:
    """``[discovery]`` of ``example.toml`` merged over :data:`FULL`, or ``None`` when absent.

    Unknown keys are refused so a misspelt seam cannot silently fall back to the default.
    """
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise BenchError(f"{what} must be a table")
    known = set(SEAMS) | set(SETTINGS) | {"limits"}
    extra = sorted(set(raw) - known)
    if extra:
        raise BenchError(f"{what}: unknown key(s) {', '.join(extra)}; known: {', '.join(sorted(known))}")
    out = {**FULL, **{k: v for k, v in raw.items() if k != "limits"}}
    for k in SEAMS:
        if not isinstance(out[k], str) or not out[k]:
            raise BenchError(f"{what}.{k} names an implementation (a non-empty string)")
    if not isinstance(out["enabled"], bool):
        raise BenchError(f"{what}.enabled is true or false")
    if not isinstance(out["root"], str) or not out["root"]:
        raise BenchError(f"{what}.root is a bundled model name or grammar text")
    alpha = out["alpha"]
    if isinstance(alpha, bool) or not isinstance(alpha, (int, float)) or not 0 < alpha < 1:
        raise BenchError(f"{what}.alpha is a number in (0, 1)")
    for k in ("max_children", "openness"):
        if isinstance(out[k], bool) or not isinstance(out[k], int) or out[k] < 0:
            raise BenchError(f"{what}.{k} is a whole number >= 0")
    out["limits"] = limits_table(raw.get("limits"), f"{what}.limits", alpha=float(alpha))
    return out


def limits_table(raw: Mapping[str, Any] | None, what: str = "limits", *, alpha: float | None = None) -> dict:
    """Equalised budget limits: every kind in :data:`LIMIT_KINDS`, ``None`` meaning metered but unbounded.

    ``alpha`` defaults to the configuration's alpha and must equal it when both are given: the wealth the
    claim rule spends is the wealth the bench grants.
    """
    raw = dict(raw or {})
    extra = sorted(set(raw) - set(LIMIT_KINDS))
    if extra:
        raise BenchError(f"{what}: unknown budget kind(s) {', '.join(extra)}; known: {', '.join(LIMIT_KINDS)}")
    out: dict[str, float | None] = {}
    for k in LIMIT_KINDS:
        v = raw.get(k)
        if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0):
            raise BenchError(f"{what}.{k} is a finite number >= 0")
        out[k] = None if v is None else float(v)
    if alpha is not None:
        if out["alpha"] is None:
            out["alpha"] = float(alpha)
        elif out["alpha"] != float(alpha):
            raise BenchError(f"{what}.alpha {out['alpha']} differs from the configuration's alpha {alpha}")
    return out


@dataclass(frozen=True)
class CaseTruth:
    """A case's discovery declaration: its family and the structure a correct run ends with."""

    case: str
    family: str
    in_grammar: bool
    #: ``"truth"`` (the truth spec), ``"root"`` (no refinement is true), ``"none"`` (not scorable: out of grammar)
    #: or grammar text.
    expected_structure: str
    spec: str | None = None
    project: str | None = None
    params: Mapping[str, float] = field(default_factory=dict)

    def expected_text(self, root_text: str) -> str | None:
        """Grammar text of the expected structure, or ``None`` when recovery is not scorable."""
        e = self.expected_structure
        if e == "none":
            return None
        if e == "root":
            return root_text
        if e == "truth":
            return self.spec
        return e


def case_discovery(raw: Mapping[str, Any] | None, case: str, what: str = "") -> CaseTruth | None:
    """``[case.NAME.discovery]`` as a :class:`CaseTruth`, or ``None`` when the case has none."""
    if raw is None:
        return None
    what = what or f"[case.{case}.discovery]"
    if not isinstance(raw, Mapping):
        raise BenchError(f"{what} must be a table")
    extra = sorted(set(raw) - {"family", "in_grammar", "expected_structure", "truth"})
    if extra:
        raise BenchError(f"{what}: unknown key(s) {', '.join(extra)}")
    family = raw.get("family")
    if not isinstance(family, str) or not re.fullmatch(r"[a-z0-9-]+", family):
        raise BenchError(f"{what}: family is required (lowercase letters, digits and -)")
    in_grammar = raw.get("in_grammar")
    if not isinstance(in_grammar, bool):
        raise BenchError(f"{what}: in_grammar is true or false")
    expected = raw.get("expected_structure")
    if not isinstance(expected, str) or not expected.strip():
        raise BenchError(f"{what}: expected_structure is truth, root, none or grammar text")
    truth = raw.get("truth") or {}
    if not isinstance(truth, Mapping):
        raise BenchError(f"{what}.truth must be a table")
    extra = sorted(set(truth) - {"spec", "project", "params"})
    if extra:
        raise BenchError(f"{what}.truth: unknown key(s) {', '.join(extra)}")
    spec, project = truth.get("spec"), truth.get("project")
    if spec is not None and project is not None:
        raise BenchError(f"{what}.truth: give spec or project, not both")
    if project is not None and (not isinstance(project, str) or ":" not in project):
        raise BenchError(f'{what}.truth.project is "module:attr"')
    if spec is not None and not isinstance(spec, str):
        raise BenchError(f"{what}.truth.spec is grammar text")
    params = truth.get("params") or {}
    if not isinstance(params, Mapping) or any(isinstance(v, bool) or not isinstance(v, (int, float))
                                              for v in params.values()):
        raise BenchError(f"{what}.truth.params is a table of numbers")
    if in_grammar and project is not None:
        raise BenchError(f"{what}: an in-grammar truth is grammar text (truth.spec), not a project")
    if not in_grammar and expected not in ("none", "root"):
        raise BenchError(f"{what}: an out-of-grammar truth has no in-grammar structure to recover; "
                         "expected_structure is none")
    if expected == "truth" and spec is None:
        raise BenchError(f"{what}: expected_structure = truth needs truth.spec")
    return CaseTruth(case, family, in_grammar, expected, spec, project, {k: float(v) for k, v in params.items()})


@dataclass(frozen=True)
class CorpusEntry:
    """A past export a run's retrieval memory may be pre-loaded with, labelled by task family."""

    family: str
    source: str
    export: Mapping[str, Any] | str


# --------------------------------------------------------------------------
# The environment


@dataclass
class RunContext:
    """One isolated run: its directory, store, memory, meter and configuration."""

    arm: str
    case: str
    seed: int
    dir: Path
    store: Any
    memory_root: Path
    memory: Any
    ledger: Ledger
    config: dict[str, Any]

    @property
    def reasoner_log(self) -> Path:
        return self.dir / "reasoner.jsonl"

    def close(self) -> None:
        close = getattr(self.store, "close", None)
        if close is not None:
            close()


class BenchEnvironment:
    """Arms, isolation, a frozen reasoner, equal budgets and the endpoint for one study.

    ``discovery`` is the example's ``[discovery]`` (as :func:`discovery_section` returns it); ``root`` is
    where run directories go (the study's evidence directory, never the checkout); ``store`` is
    ``"workbook"`` (a ``.ap-workbook`` per run, kept as evidence) or ``"memory"`` (unit tests).
    """

    def __init__(self, discovery: Mapping[str, Any], root: str | Path, *, arms: Mapping[str, Mapping] | None = None,
                 limits: Mapping[str, Any] | None = None, memory_corpus: Iterable[CorpusEntry] = (),
                 store: str = "workbook") -> None:
        base = discovery_section({k: v for k, v in discovery.items() if k not in RUN_KEYS})
        if store not in ("workbook", "memory"):
            raise BenchError("store is workbook or memory")
        self.base: dict[str, Any] = base
        self.arms: dict[str, dict[str, Any]] = {k: dict(v) for k, v in (arms if arms is not None else ARMS).items()}
        self.limits = limits_table(limits if limits is not None else base["limits"], alpha=base["alpha"])
        self.base["limits"] = dict(self.limits)
        self.root = Path(root)
        self.memory_corpus = tuple(memory_corpus)
        self.store_kind = store
        self._opened: set[tuple[str, str, int]] = set()
        self.check_arms()

    # --- arms -------------------------------------------------------------
    @staticmethod
    def to_config(overrides: Mapping[str, Any], base: Mapping[str, Any]) -> dict[str, Any]:
        """``base`` with an arm's overrides applied: a plain mapping ``DiscoveryConfig(**mapping)`` consumes."""
        unknown = sorted(set(overrides) - set(SEAMS) - set(SETTINGS))
        if unknown:
            raise BenchError(f"an arm overrides only seams and settings, not {', '.join(unknown)}")
        out = {k: (dict(v) if isinstance(v, Mapping) else v) for k, v in base.items()}
        out.update(overrides)
        return out

    @classmethod
    def arm_config(cls, arm: str, discovery: Mapping[str, Any] | None,
                   arms: Mapping[str, Mapping] | None = None) -> dict[str, Any]:
        """The configuration of a pre-registered arm over an example's ``[discovery]`` (what ``run_case`` applies)."""
        arms = ARMS if arms is None else arms
        if arm not in arms:
            raise BenchError(f"unknown arm {arm!r}; arms: {', '.join(arms)}")
        if discovery is None:
            raise BenchError("this example has no [discovery] section; an arm needs one")
        run = {k: discovery[k] for k in RUN_KEYS if k in discovery}
        base = discovery_section({k: v for k, v in discovery.items() if k not in RUN_KEYS})
        return {**cls.to_config(arms[arm], base), **run}

    def config(self, arm: str) -> dict[str, Any]:
        return self.arm_config(arm, self.base, self.arms)

    @staticmethod
    def differences(a: Mapping[str, Any], b: Mapping[str, Any]) -> list[str]:
        """Keys whose values differ between two configurations, sorted."""
        return sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))

    def check_arms(self) -> None:
        """Every arm but ``full`` differs from ``full`` by exactly one seam or setting, and limits never differ."""
        if "full" not in self.arms or self.arms["full"]:
            raise BenchError("the arms include full, with no overrides")
        full = self.config("full")
        for name in self.arms:
            if not _ARM.match(name):
                raise BenchError(f"arm name {name!r}: lowercase letters, digits and _")
            diff = self.differences(full, self.config(name))
            if "limits" in diff:
                raise BenchError(f"arm {name} changes the budget limits; limits are equal across arms")
            if name != "full" and len(diff) != 1:
                raise BenchError(f"arm {name} differs from full by {len(diff)} keys ({', '.join(diff) or 'none'}); "
                                 "an arm differs by exactly one seam")

    # --- isolation --------------------------------------------------------
    def run_dir(self, arm: str, case: str, seed: int) -> Path:
        digest = hashlib.sha256(case.encode()).hexdigest()[:12]
        slug = re.sub(r"[^a-z0-9-]+", "-", case.lower()).strip("-")[-40:] or "case"
        return self.root / arm / f"{slug}-{digest}" / f"seed-{seed}"

    def open_run(self, arm: str, case: CaseTruth | str, seed: int, *, family: str | None = None) -> RunContext:
        """A fresh directory, store, memory root and budget meter for ``(arm, case, seed)``.

        Refuses a run that was opened before (here or on disk): runs never share state. Retrieval memory is
        pre-loaded from :attr:`memory_corpus` and refused when any entry shares the case's family.
        """
        if arm not in self.arms:
            raise BenchError(f"unknown arm {arm!r}")
        name = case.case if isinstance(case, CaseTruth) else case
        fam = case.family if isinstance(case, CaseTruth) else family
        if fam is None:
            raise BenchError(f"case {name}: a run needs the case's family (to keep memory disjoint)")
        leaking = [e.source for e in self.memory_corpus if e.family == fam]
        if leaking:
            raise BenchError(f"case {name} (family {fam}): memory corpus entries {', '.join(leaking)} share its "
                             "family; a run's memory is pre-loaded only from other task families")
        key = (arm, name, int(seed))
        d = self.run_dir(*key)
        if key in self._opened or d.exists():
            raise BenchError(f"run {arm}/{name}/seed {seed} was already opened ({d}); every run is fresh")
        self._opened.add(key)
        d.mkdir(parents=True)
        memory_root = d / "memory"
        memory_root.mkdir()
        config = {**self.config(arm), "memory_root": str(memory_root), "evidence_dir": str(d)}
        memory = self._memory(config, memory_root)
        if self.store_kind == "workbook":
            from ..workbook import WorkbookStore
            store = WorkbookStore(d / "run.ap-workbook")
        else:
            from ..store import MemoryStore
            store = MemoryStore()
        (d / "config.json").write_text(json.dumps({"arm": arm, "case": name, "seed": int(seed), "family": fam,
                                                   "config": config}, sort_keys=True, indent=1) + "\n")
        return RunContext(arm, name, int(seed), d, store, memory_root, memory, Ledger(self.limits), config)

    def _memory(self, config: Mapping[str, Any], root: Path):
        from .memory import NullMemory, RetrievalMemory

        if not config["enabled"] or config["memory"] == "null":
            return NullMemory()
        if config["memory"] != "retrieval":
            raise BenchError(f"unknown memory {config['memory']!r}")
        memory = RetrievalMemory(root)
        for e in self.memory_corpus:
            memory.remember(e.export, source=e.source)
        return memory

    # --- the frozen reasoner ----------------------------------------------
    def frozen_reasoner(self, ctx: RunContext, inner=None, *, replay: str | Path | None = None,
                        tier: str = "worker"):
        """``inner`` recorded to ``ctx.reasoner_log``, or ``replay`` (a cassette) answered, metered on the ledger.

        Recording happens below metering, so the cassette holds exactly what the reasoner said. Live calls are
        the caller's decision (``synthetic.reason_policy`` gates them); this build exercises fakes only.
        """
        from ..reasoner import RecordingReasoner, ReplayReasoner

        if inner is None and replay is None:
            raise BenchError("give a reasoner to record or a cassette to replay")
        if replay is not None:  # the inner reasoner, if any, only names the route and model the cassette keys on
            ident = {k: getattr(inner, k) for k in ("route", "model") if getattr(inner, k, None)}
            base = ReplayReasoner(replay, **ident)
        else:
            base = RecordingReasoner(inner, ctx.reasoner_log)
        return MeteredReasoner(base, ctx.ledger, tier)

    # --- protocol ---------------------------------------------------------
    @staticmethod
    def check_protocol(cases: Sequence[CaseTruth | None], names: Sequence[str] | None = None) -> dict[str, list[str]]:
        """Every case declares a family; every family has an out-of-grammar case. Returns family -> cases."""
        families: dict[str, list[str]] = {}
        missing = [names[i] if names else str(i) for i, c in enumerate(cases) if c is None]
        if missing:
            raise BenchError(f"case(s) {', '.join(missing)} declare no [case.NAME.discovery] family")
        if not cases:
            raise BenchError("no cases")
        for c in cases:
            families.setdefault(c.family, []).append(c.case)
        closed = sorted(f for f in families if all(c.in_grammar for c in cases if c.family == f))
        if closed:
            raise BenchError(f"family {', '.join(closed)} has no out-of-grammar case; truths must come from a class "
                             "strictly wider than the grammar (protocol, review G10)")
        return families

    @classmethod
    def check_backtest(cls, backtest) -> dict[str, list[str]]:
        """:meth:`check_protocol` over a parsed :class:`~autophys.backtest.Backtest`."""
        if backtest.discovery is None:
            raise BenchError(f"{backtest.name}: no [discovery] section in example.toml")
        return cls.check_protocol([c.discovery for c in backtest.cases], [c.name for c in backtest.cases])

    # --- one run, end to end ----------------------------------------------
    def run(self, case_ref: str, arm: str, seed: int, policy: str = "scripted", *, truth: str = "fixed",
            reasoner_replay: str | Path | None = None, **policy_options) -> "EndpointRow":
        """One isolated run of ``policy`` under ``arm`` on a backtest case, scored by :func:`score`.

        ``policy_options`` go to :func:`~autophys.synthetic.run_case`, which hands them to the ``reason``
        policy (``model_spec``, ``playbook``, ``replay``, ``record``). The policy's reasoner, when it has one,
        is recorded to the run's ``reasoner.jsonl`` (or answered from ``reasoner_replay``) and metered.

        The ``bare`` arm runs the existing calibration loop.
        """
        from ..backtest import resolve_case
        from ..synthetic import run_case

        b, name = resolve_case(case_ref)
        spec = b.case(name)
        if spec.discovery is None:
            raise BenchError(f"{case_ref}: the case has no [case.{name}.discovery]")
        ctx = self.open_run(arm, spec.discovery, seed)
        try:
            def wrap(inner):
                return self.frozen_reasoner(ctx, inner, replay=reasoner_replay)

            row = run_case(case_ref, policy, seed, store=ctx.store, truth=truth, arm=arm,
                           arm_config=ctx.config, reasoner_wrapper=wrap, **policy_options)
            inv = ctx.store.investigations()[-1]["id"]
            outcome = [r.payload for r in ctx.store.records(inv, "outcome")][-1]
            export = graph_export(ctx.store, inv)
            out = score(outcome, None, spec.discovery, root_text=root_text(self.base["root"]),
                        export=export, arm=arm, seed=seed, test_rmse=row.test_rmse,
                        spent={"simulations": row.simulations, "steps": row.steps,
                               "experiment_hours": row.test_hours,
                               "tokens": ctx.ledger.spent("tokens") if ctx.ledger.entries()
                               else row.input_tokens + row.output_tokens})
            (ctx.dir / "endpoint.json").write_text(json.dumps(asdict(out), sort_keys=True, default=_json) + "\n")
            return out
        finally:
            ctx.close()


def _json(v):
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return str(v)


def root_text(root: str) -> str:
    """Grammar text of a configuration's ``root``: a bundled model name or the text itself."""
    from .grammar import BUNDLED_SPECS

    if root in BUNDLED_SPECS:
        return BUNDLED_SPECS[root]
    if "\n" not in root:
        raise BenchError(f"root {root!r} is neither a bundled model ({', '.join(BUNDLED_SPECS)}) nor grammar text")
    return root


def graph_export(store, investigation: str) -> dict | None:
    """The hypothesis graph export of a run, or ``None`` when the run recorded no hypothesis events."""
    if not store.records(investigation, "hypothesis"):
        return None
    from .graph import RecordedGraph

    return RecordedGraph.resume(store, investigation).export()


# --------------------------------------------------------------------------
# The primary endpoint


@dataclass
class EndpointRow:
    """One run graded against its hidden truth. ``None`` marks a quantity the case cannot score."""

    arm: str
    case: str
    family: str
    seed: int
    in_grammar: bool
    status: str
    test_rmse: float
    #: The claimed structure's canonical hash equals the expected one (``None``: out of grammar or abstained).
    recovered: bool | None
    abstained: bool
    #: ``validated`` with a structure that is not the expected one (``None``: out of grammar).
    wrong_claim: bool | None
    #: Some ``supported`` node is not the expected structure (``None``: out of grammar).
    false_support: bool | None
    censored: int
    proposals: int
    claimed: str | None
    spent: dict = field(default_factory=dict)
    #: OQ-8: the outcome's ``estimate`` was fitted to a structure other than the one the run ended on (an
    #: ``adopt`` without a refit); the row is scored as an abstention with no ``test_rmse``.
    stale_estimate: bool = False


def _get(obj, key: str, default=None):
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _canonical(grammar, text: str) -> str:
    return grammar.canonical(grammar.parse(text))


def claimed_node(outcome, export: Mapping[str, Any] | None) -> dict | None:
    """The graph node a validated outcome claims: its ``structure`` (``stop(structure=...)``), else the incumbent."""
    if export is None:
        return None
    nodes = {n["id"]: n for n in export.get("nodes", [])}
    node_id = _get(outcome, "structure") or (export.get("handoff") or {}).get("node_id") or export.get("incumbent")
    return nodes.get(node_id) if node_id else None


def score(outcome, evaluator, truth: CaseTruth, *, root_text: str, root_simulator=None,
          export: Mapping[str, Any] | None = None, simulator=None, grammar=None, arm: str = "",
          seed: int = 0, spent: Mapping[str, float] | None = None, test_rmse: float | None = None) -> EndpointRow:
    """Grade one outcome (an ``Outcome`` or its record payload) against the hidden truth.

    * ``test_rmse``: use the live run's held-out RMSE when supplied. Otherwise call :meth:`Evaluator.test_rmse`
      of the claimed structure at the outcome's estimate, on the
      held-out test runs (``simulator`` when given, else the claimed node's compiled spec, else
      ``root_simulator``; an abstaining run is predicted with the incumbent it ended on); NaN when there is
      no estimate or it lacks the structure's parameters, and NaN with ``stale_estimate`` when the outcome
      says its estimate is not the working model's fit (``estimate_current`` false, OQ-8).
    * the claimed structure: the graph node the outcome names, else the root (a validated run without a
      graph claims the model it was given); none when the outcome is ``inconclusive``.
    * ``censored`` / ``proposals``: refused proposer outputs, and all proposer outputs (accepted refinements
      plus refused ones). Refused: the outcome's ``censored_proposals`` when it reports them, else the
      export's ``rejected`` events. Accepted: the export's non-root nodes; without an export, the outcome's
      ``structures_tried`` less its one root (the harness counts every graph node, the root included, and a
      root is not a proposer output).
    """
    from .grammar import FormulaGrammar

    g = grammar or FormulaGrammar()
    status = str(_get(outcome, "status", ""))
    estimate = dict(_get(outcome, "estimate", None) or {})
    flagged = _get(outcome, "stale_estimate", False)
    eligible = estimate_eligible(estimate_current=_get(outcome, "estimate_current"), stale_estimate=flagged)
    stale = not eligible and bool(estimate or flagged)
    abstained = status != "validated" or stale
    node = claimed_node(outcome, export)
    if abstained:
        claimed_text = None
    else:
        claimed_text = node["spec"]["text"] if node is not None else root_text
    claimed = None if claimed_text is None else (node["spec"]["canonical"] if node is not None
                                                 else _canonical(g, claimed_text))
    expected_text = truth.expected_text(root_text) if truth.in_grammar else None
    expected = None if expected_text is None else _canonical(g, expected_text)
    if expected is None:
        recovered = wrong = false_support = None
    else:
        recovered = None if abstained else claimed == expected
        wrong = (not abstained) and claimed != expected
        supported = [n for n in (export or {}).get("nodes", []) if n.get("status") == "supported"]
        false_support = any(n["spec"]["canonical"] != expected for n in supported)

    if not eligible:
        test_rmse = float("nan")
    elif test_rmse is None:
        test_rmse = float("nan")
        sim = simulator
        if sim is None and node is not None:
            sim = g.compile(g.parse(node["spec"]["text"]), catalogue=getattr(root_simulator, "experiments", None))
        sim = sim or root_simulator
        if estimate and sim is not None and all(p in estimate for p in sim.params):
            test_rmse = evaluator.test_rmse(sim, estimate)

    rejected = list((export or {}).get("rejected", []))
    proposed = [n for n in (export or {}).get("nodes", []) if n.get("parent_id") is not None]
    censored = _get(outcome, "censored_proposals")
    censored = len(rejected) if censored is None else int(censored)
    if export is not None:
        accepted = len(proposed)
    else:
        tried = _get(outcome, "structures_tried")
        accepted = 0 if tried is None else max(0, int(tried) - 1)
    proposals = accepted + censored
    spent = dict(spent) if spent is not None else {
        "simulations": _get(outcome, "simulations", 0), "steps": _get(outcome, "steps", 0),
        "experiments": _get(outcome, "experiments", 0),
        "tokens": sum(int((_get(outcome, "usage_total", None) or {}).get(k) or 0)
                      for k in ("input_tokens", "output_tokens")),
    }
    return EndpointRow(arm=arm, case=truth.case, family=truth.family, seed=int(seed), in_grammar=truth.in_grammar,
                       status=status, test_rmse=test_rmse, recovered=recovered, abstained=abstained, wrong_claim=wrong,
                       false_support=false_support, censored=censored, proposals=proposals, claimed=claimed,
                       spent=spent, stale_estimate=stale)


# --------------------------------------------------------------------------
# Aggregation


def wilson(k: int, n: int, z: float = Z95) -> tuple[float, float]:
    """Wilson score interval for k successes in n trials; ``(0, 1)`` when n is 0."""
    if n <= 0:
        return (0.0, 1.0)
    p = k / n
    denom = 1.0 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    lo, hi = max(0.0, centre - half), min(1.0, centre + half)
    return (0.0 if k == 0 else lo, 1.0 if k == n else hi)


def _rate(values: Sequence[bool | None]) -> dict:
    known = [bool(v) for v in values if v is not None]
    k, n = sum(known), len(known)
    return {"k": k, "n": n, "rate": (k / n) if n else None, "wilson95": list(wilson(k, n))}


def bootstrap_difference(a: Sequence[float], b: Sequence[float], *, seed: int = 0, resamples: int = 2000,
                         level: float = 0.95) -> dict:
    """Mean of the paired differences ``a - b`` with a seeded percentile bootstrap interval (numpy only)."""
    if len(a) != len(b):
        raise BenchError("a paired bootstrap needs equal-length samples")
    if not 1 <= resamples <= 2000:
        raise BenchError("resamples is 1..2000")
    d = np.asarray(a, dtype=float) - np.asarray(b, dtype=float)
    d = d[np.isfinite(d)]
    if d.size == 0:
        return {"estimate": None, "ci": [None, None], "pairs": 0, "resamples": resamples, "seed": seed}
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, d.size, size=(resamples, d.size))
    means = d[idx].mean(axis=1)
    lo, hi = np.quantile(means, [(1 - level) / 2, 1 - (1 - level) / 2])
    return {"estimate": float(d.mean()), "ci": [float(lo), float(hi)], "pairs": int(d.size),
            "resamples": resamples, "seed": seed}


def summarise(rows: Sequence[EndpointRow], *, baseline: str = "full", seed: int = 0, resamples: int = 2000) -> dict:
    """Per-arm endpoint means and rates, and each arm's paired test-RMSE difference against ``baseline``.

    Rates: abstain (all runs), error (wrong validated claims, in-grammar runs), recovery (validated in-grammar
    runs), false support with a Wilson 95% interval (in-grammar runs) and censorship (refused / proposed).
    Differences pair runs by ``(case, seed)`` and are ``baseline - arm`` (positive: the baseline predicts worse).
    """
    arms: dict[str, list[EndpointRow]] = {}
    for r in rows:
        arms.setdefault(r.arm, []).append(r)
    out: dict[str, Any] = {"arms": {}, "differences": {}, "baseline": baseline}
    for arm, rs in arms.items():
        rmse = np.array([r.test_rmse for r in rs if estimate_eligible(stale_estimate=r.stale_estimate)],
                        dtype=float)
        finite = rmse[np.isfinite(rmse)]
        censored, proposals = sum(r.censored for r in rs), sum(r.proposals for r in rs)
        out["arms"][arm] = {
            "runs": len(rs),
            "test_rmse_mean": float(finite.mean()) if finite.size else None,
            "test_rmse_n": int(finite.size),
            "stale_estimates": sum(1 for r in rs if r.stale_estimate),
            "abstain": _rate([r.abstained for r in rs]),
            "error": _rate([r.wrong_claim for r in rs]),
            "recovery": _rate([r.recovered for r in rs]),
            "false_support": _rate([r.false_support for r in rs]),
            "censorship": {"censored": censored, "proposals": proposals,
                           "rate": censored / proposals if proposals else None},
            "spent_mean": {k: float(np.mean([float(r.spent.get(k) or 0) for r in rs]))
                           for k in sorted({k for r in rs for k in r.spent})},
        }
    if baseline in arms:
        base = {(r.case, r.seed): r.test_rmse for r in arms[baseline]
                if estimate_eligible(stale_estimate=r.stale_estimate)}
        for arm, rs in arms.items():
            if arm == baseline:
                continue
            pairs = [(base[(r.case, r.seed)], r.test_rmse) for r in rs
                     if (r.case, r.seed) in base and estimate_eligible(stale_estimate=r.stale_estimate)]
            out["differences"][arm] = {"metric": "test_rmse", **bootstrap_difference(
                [p[0] for p in pairs], [p[1] for p in pairs], seed=seed, resamples=resamples)}
    return out


__all__ = ["ARMS", "BenchEnvironment", "BenchError", "CaseTruth", "CorpusEntry", "EndpointRow", "FULL", "LIMIT_KINDS",
           "MeteredReasoner", "RUN_KEYS", "RunContext", "SEAMS", "SETTINGS", "bootstrap_difference", "case_discovery",
           "claimed_node", "discovery_section", "graph_export", "limits_table", "reply_tokens", "root_text", "score",
           "summarise", "wilson"]
