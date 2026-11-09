"""The investigation loop: a policy picks one structured decision per step.

A step is: build *facts* (a compact, array-free summary of the state) →
``policy.decide(facts)`` returns a decision ``{hypothesis, evidence[],
action, arguments, expected_information}`` → the code validates it against
the action catalog → runs the tool → records the step. Policies never run
code and never see raw arrays, the evaluator or the test split.

Terminal states:

* ``validated``: the policy stopped, the latest fit converged, the
  validation split passed at the latest fit, and the identifiability rule
  identifies every parameter.
* ``inconclusive``: the policy stopped without all of that (the reasons are
  listed in the outcome).
* ``budget_exhausted``: steps or simulations ran out.
* ``awaiting_data``: a real (proposal) runner turned ``request_experiment``
  into a proposal; :meth:`Investigation.approve` and
  :meth:`Investigation.attach_data` then :meth:`Investigation.run` resume.
* ``failed``: the policy produced three unusable decisions in a row.

Guardrail: the outcome's ``identified`` list is the policy's claim
intersected with the identifiability rule at the final estimate; any claim
the rule rejects is listed in ``guardrail_overrides`` and never reported as
identified.
"""

from __future__ import annotations

import hashlib
import re
import time
import uuid
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

import numpy as np

from .data import Dataset, Observation, check_settings
from .design import Candidate, outlook, rank_experiments
from .fit import FitResult, fit
from .reasoner import BudgetError, Reasoner, ReasonerError, parse_json_content
from .playbook import Playbook, load_playbook
from .usage import normalize_usage, price_for, usage_total
from .sensitivity import SensitivityReport, identification, jacobian, report_from_jacobian
from .project import Project, policy_from_config
from .simulator import (BoundsError, CallBudget, SimulationBudgetExceeded, SimulationError, Simulator,
                        aligned_prediction, describe_observation)
from .store import MemoryStore, Store, StoreError
from .discovery.types import BudgetExhausted

LOSSES = ("linear", "soft_l1", "huber", "cauchy", "arctan")

ACTIONS: dict[str, dict] = {
    "inspect_data": {"doc": "summarise observations: splits, sample counts, missing samples, ranges, sigma", "args": {}},
    "optimize_parameters": {
        "doc": "weighted least-squares fit on the train split (multistart within bounds)",
        "args": {"n_starts": "integer 1..16, optional", "loss": f"one of {list(LOSSES)}, optional (robust losses resist outliers)"},
    },
    "analyze_sensitivity": {"doc": "log-parameter Jacobian SVD at the current fit; names non-identifiable combinations", "args": {}},
    "rank_experiments": {
        "doc": "score catalog experiments by Fisher information added at the current fit",
        "args": {"criterion": "min_eig (default) or d_opt, optional"},
    },
    "request_experiment": {"doc": "run (or propose) one catalog experiment; its data joins the train split", "args": {"experiment": "catalog name, required"}},
    "compare_models": {
        "doc": "fit every model variant (e.g. with a constant sensor bias) and compare by BIC",
        "args": {"adopt": "boolean, optional, default true: switch to the best variant"},
    },
    "validate_predictions": {"doc": "chi2/N of the current fit on the validation split", "args": {}},
    "stop": {
        "doc": "finish; the code checks the claim against validation and the identifiability rule",
        "args": {"status": "validated or inconclusive, required", "identified": "list of parameter names you claim are uniquely identified, optional", "summary": "string, optional",
                 "structure": "node id of the adopted structure you claim, optional (discovery only)"},
    },
    # Discovery actions (design: discovery-harness.md, "New actions"); refused unless the project enables discovery.
    "propose_model": {"doc": "refine the node the search policy picks: up to k grammar structures, each registered with its alpha share",
                      "args": {"k": "integer 1..8, required"}},
    "score_hypotheses": {"doc": "evidence, adequacy and identifiability of every live structure on the train split; beliefs update", "args": {}},
    "test_claim": {"doc": "claim test of a structure against its parent on fresh train data only", "args": {"node_id": "structure id, required"}},
    "rank_discriminating": {"doc": "rank catalog experiments by how well they separate the live structures", "args": {}},
    "adopt": {"doc": "make a scored structure the working model (recorded handoff)", "args": {"node_id": "structure id, required"}},
    "propose_measurement": {
        "doc": "propose a new observable outside the catalog; always waits for human approval and data",
        "args": {"channel": "new channel name, required", "expression": "grammar expression over the model, required",
                 "unit": "unit of the channel, required", "settings": "experiment settings object, required",
                 "description": "string, optional"},
    },
    "recall": {"doc": "look up notes from earlier investigations; they appear in the facts", "args": {"query": "string, required"}},
    "escalate": {"doc": "ask for the supervisor tier; the escalation policy decides from measured triggers", "args": {"reason": "string, required"}},
}

#: The actions that need a discovery configuration. One prompt, one schema and one playbook list
#: every action (operator decision OQ-4, 2026-11-08); a project without discovery refuses these
#: with a tool error, which the reasoner sees as ERROR in its next diagnostics.
DISCOVERY_ACTIONS: tuple[str, ...] = ("propose_model", "score_hypotheses", "test_claim", "rank_discriminating",
                                      "adopt", "propose_measurement", "recall", "escalate")
assert set(DISCOVERY_ACTIONS) <= set(ACTIONS)


def _decision_schema(actions) -> dict:
    return {
        "type": "object",
        "required": ["hypothesis", "evidence", "action", "arguments", "expected_information"],
        "additionalProperties": False,
        "properties": {
            "hypothesis": {"type": "string"},
            "evidence": {"type": "array", "items": {"type": "string"}},
            "action": {"type": "string", "enum": list(actions)},
            "arguments": {"type": "object"},
            "expected_information": {"type": "string"},
        },
    }


DECISION_SCHEMA = _decision_schema(ACTIONS)
_IDENT = re.compile(r"[A-Za-z][A-Za-z0-9_]*\Z")


class DecisionError(ValueError):
    pass


class ToolError(RuntimeError):
    pass


@dataclass
class Decision:
    hypothesis: str
    evidence: list[str]
    action: str
    arguments: dict
    expected_information: str

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def parse(cls, d: Any, *, param_names: list[str], catalog: list[str]) -> "Decision":
        if not isinstance(d, dict):
            raise DecisionError("decision must be an object")
        missing = [k for k in DECISION_SCHEMA["required"] if k not in d]
        extra = [k for k in d if k not in DECISION_SCHEMA["properties"]]
        if missing or extra:
            raise DecisionError(f"decision keys: missing {missing}, unexpected {extra}")
        if not isinstance(d["hypothesis"], str) or not isinstance(d["expected_information"], str):
            raise DecisionError("hypothesis and expected_information must be strings")
        if not isinstance(d["evidence"], list) or not all(isinstance(e, str) for e in d["evidence"]):
            raise DecisionError("evidence must be a list of strings")
        action, args = d["action"], d["arguments"]
        if action not in ACTIONS:
            raise DecisionError(f"unknown action {action!r}; choose one of {list(ACTIONS)}")
        if not isinstance(args, dict):
            raise DecisionError("arguments must be an object")
        allowed = ACTIONS[action]["args"]
        bad = [k for k in args if k not in allowed]
        if bad:
            raise DecisionError(f"{action}: unexpected arguments {bad}; allowed {list(allowed)}")
        if action == "optimize_parameters":
            if "n_starts" in args and not (isinstance(args["n_starts"], int) and 1 <= args["n_starts"] <= 16):
                raise DecisionError("n_starts must be an integer in 1..16")
            if "loss" in args and args["loss"] not in LOSSES:
                raise DecisionError(f"loss must be one of {list(LOSSES)}")
        if action == "rank_experiments" and args.get("criterion", "min_eig") not in ("min_eig", "d_opt"):
            raise DecisionError("criterion must be min_eig or d_opt")
        if action == "request_experiment" and args.get("experiment") not in catalog:
            raise DecisionError(f"experiment must be one of {catalog}")
        if action == "compare_models" and not isinstance(args.get("adopt", True), bool):
            raise DecisionError("adopt must be a boolean")
        if action == "stop":
            if args.get("status") not in ("validated", "inconclusive"):
                raise DecisionError("stop.status must be validated or inconclusive")
            ids = args.get("identified", [])
            if not isinstance(ids, list) or any(p not in param_names for p in ids):
                raise DecisionError(f"stop.identified must list parameters from {param_names}")
            if "structure" in args and not (isinstance(args["structure"], str) and args["structure"]):
                raise DecisionError("stop.structure must be a structure id")
        if action in DISCOVERY_ACTIONS:
            _parse_discovery_args(action, args)
        return cls(d["hypothesis"], list(d["evidence"]), action, dict(args), d["expected_information"])


def _parse_discovery_args(action: str, args: dict) -> None:
    required = {"propose_model": ("k",), "test_claim": ("node_id",), "adopt": ("node_id",), "recall": ("query",),
                "escalate": ("reason",), "propose_measurement": ("channel", "expression", "unit", "settings")}
    missing = [k for k in required.get(action, ()) if k not in args]
    if missing:
        raise DecisionError(f"{action}: missing arguments {missing}")
    if action == "propose_model" and (isinstance(args["k"], bool) or not isinstance(args["k"], int)
                                      or not 1 <= args["k"] <= 8):
        raise DecisionError("propose_model.k must be an integer in 1..8")
    for key in ("node_id", "query", "reason", "expression", "unit", "description"):
        if key in args and not isinstance(args[key], str):
            raise DecisionError(f"{action}.{key} must be a string")
    for key in ("node_id", "query", "expression", "unit"):
        if key in args and not args[key].strip():
            raise DecisionError(f"{action}.{key} must not be empty")
    if action == "propose_measurement":
        if not (isinstance(args["channel"], str) and _IDENT.match(args["channel"])):
            raise DecisionError("propose_measurement.channel must be an identifier")
        if not isinstance(args["settings"], dict):
            raise DecisionError("propose_measurement.settings must be an object")


class Policy(Protocol):
    name: str

    def decide(self, facts: dict) -> tuple[Any, dict]:
        """Return (decision object or dict, trace with evidence_text / raw_output)."""


class ProposalRunner:
    """Real-use runner: ``request_experiment`` becomes a proposal awaiting approval and data."""

    kind = "proposal"


@dataclass
class Outcome:
    status: str
    reasons: list[str]
    estimate: dict[str, float]
    units: dict[str, str]
    fixed: list[str]
    identified: list[str]
    non_identified: list[str]
    non_identifiable_combinations: list[str]
    guardrail_overrides: list[str]
    model: str
    fit: dict | None
    validation: dict | None
    steps: int
    simulations: int
    experiments: int
    wall_s: float
    investigation: str
    proposal_id: str | None = None
    summary: str = ""
    usage_total: dict = field(default_factory=dict)
    #: Discovery only (design rules 4 and 9); absent from ``to_dict`` when the project has no discovery,
    #: so calibration outcomes and their goldens are unchanged.
    structure: str | None = None
    structures_tried: int | None = None
    alpha_spent: float | None = None
    censored_proposals: int | None = None
    #: The structure (graph node id) the ``estimate`` was fitted to, and whether that is the working model
    #: at the stop (OQ-8): an ``adopt`` without a refit leaves the previous structure's fit in ``estimate``.
    estimate_structure: str | None = None
    estimate_current: bool | None = None

    def to_dict(self) -> dict:
        d = asdict(self)
        if self.structures_tried is None:
            for key in DISCOVERY_OUTCOME_FIELDS:
                d.pop(key)
        return d


DISCOVERY_OUTCOME_FIELDS = ("structure", "structures_tried", "alpha_spent", "censored_proposals",
                            "estimate_structure", "estimate_current")


def _fmt(v: float) -> str:
    if v is None:
        return "n/a"
    if not np.isfinite(v):
        return "inf"
    return f"{v:.4g}"


# --------------------------------------------------------------------------


class Investigation:
    """One investigation of a :class:`~autophys.project.Project`, pinned to its config version.

    ``free`` (optional) overrides which parameters are free; the rest are held
    at the project's ``initial`` values. It is the only per-investigation
    override and is recorded on the investigation.
    """

    def __init__(
        self,
        project: Project,
        dataset: Dataset,
        runner: Any,
        *,
        policy: Policy | None = None,
        reasoner: Reasoner | None = None,
        free: list[str] | None = None,
        store: Store | None = None,
        seed: int = 0,
        title: str = "",
    ) -> None:
        self._setup(project, dataset, runner, policy=policy, reasoner=reasoner, free=free, store=store, seed=seed)
        self.project_id = self.store.ensure_project(project.name)
        from .http import HttpStore
        if isinstance(self.store, HttpStore):
            self.store = self.store.for_project(self.project_id, project.name)
        self.config_version = self.store.put_config_version(self.project_id, project.config_version, project.config())
        self.store.register_display(self.project_id, project)
        meta = {
            "project_id": self.project_id,
            "config_version": self.config_version,
            "title": title,
            "overrides": {"free": self.free, "fixed": self.fixed},
            "policy": getattr(self.policy, "name", type(self.policy).__name__),
            "seed": seed,
            "variants": {k: v.source_hash for k, v in self.variants.items()},
        }
        meta.update(getattr(self.policy, "meta", lambda: {})())
        playbook = getattr(self.policy, "playbook", None)
        if playbook is not None and hasattr(self.store, "put_blob"):
            self.store.put_blob(playbook.data, "text/markdown")
        self.id = self.store.create_investigation(meta)
        for obs in dataset:
            self._record_measurement(obs)
        if self._discovery_cfg is not None:
            self._build_discovery(resume=False)

    def _setup(self, project: Project, dataset: Dataset, runner: Any, *, policy: Policy | None,
               reasoner: Reasoner | None, free: list[str] | None, store: Store | None, seed: int) -> None:
        """State shared by a new and a resumed investigation; writes nothing."""
        project.__post_init__()
        for obs in dataset:
            obs.validate()
        train = dataset.split("train")
        if train and not sum(o.n_samples for o in train):
            raise ValueError("investigation needs finite training observations")
        self.project = project
        self._pinned_config = project.config_version
        self.dataset = dataset
        self.runner = runner
        cfg = getattr(project, "discovery", None)
        self._discovery_cfg = cfg if cfg is not None and cfg.enabled else None
        self.discovery = None  # the DiscoveryHarness, built once the investigation id exists
        self.policy = policy or policy_from_config(project.policy, reasoner)
        self._reasoner = reasoner if reasoner is not None else getattr(self.policy, "reasoner", None)
        self.budgets = project.budgets
        self.store = store if store is not None else MemoryStore()
        self.rule = project.stop.rule
        self.n_starts = project.n_starts
        self.validation_threshold = project.stop.validation_threshold
        self.misfit_threshold = project.stop.misfit_threshold
        self.noise_cfg = project.noise
        self.seed = seed
        self.free, self.fixed = project.resolve_free(free)
        self.call_budget = CallBudget(self.budgets.max_simulations)
        if self._discovery_cfg is not None:
            self.variants = self._discovery_root_variant()
        else:
            base = project.simulator.with_fixed(**self.fixed) if self.fixed else project.simulator
            self.variants = self._variants(base, project.noise.bias)
        self.model = next(iter(self.variants))
        self.limits = {n: lim.get("max_runs") for n, lim in project.catalog.items()}
        self.runs_per_experiment: dict[str, int] = {}
        self.fit: FitResult | None = None
        self.fit_id = 0
        self.fit_model = None
        self.plot_images = []
        self.plot_refs = []
        self._step_images = []
        self.sens: SensitivityReport | None = None
        self.sens_fit = -1
        self.sens_model: str | None = None
        self.sens_version = -1
        self.jac: np.ndarray | None = None
        self.ranking: list | None = None
        self.ranking_fit = -1
        self.ranking_version = -1
        self.ranking_criterion = "min_eig"
        self.validation: dict | None = None
        self.validation_fit = -1
        self.validation_version = -1
        self.compared = False
        self.experiments_used = 0
        self.steps = 0
        self.history: list[str] = []
        self.last_error = ""
        self.pending: str | None = None
        self.pending_experiment: str | None = None
        self.wall = 0.0
        self.outcome: Outcome | None = None

    # --- resuming from records ----------------------------------------------
    @classmethod
    def resume(cls, project: Project, store: Store, investigation_id: str, runner: Any = None, *,
               policy: Policy | None = None, reasoner: Reasoner | None = None) -> "Investigation":
        """Rebuild an investigation from its records, in any process.

        The project must be the one the investigation is pinned to (same config
        version, so the same simulator source). Restored: the measurements, the
        step, simulation and experiment counts, the adopted model variant, the
        pending proposal, the last fit (including its warm start) and the last
        outcome. Discovery diagnostics are restored from their recorded data version.
        ``runner`` defaults to a :class:`ProposalRunner`.
        """
        recs = store.records(investigation_id)
        if not recs or recs[0].kind != "investigation":
            raise StoreError(f"unknown investigation {investigation_id}")
        if any(r.kind == "reveal" for r in recs):
            raise StoreError("cannot resume an investigation after ground truth reveal")
        head = recs[0].payload
        if head.get("config_version") != project.config_version:
            raise StoreError(f"{investigation_id} is pinned to config version {head.get('config_version')}; "
                             f"this project is {project.config_version}")
        i = 1
        while i < len(recs) and recs[i].kind == "measurement":
            i += 1
        initial = Dataset(Observation.from_dict(r.payload["observation"]) for r in recs[1:i])
        self = cls.__new__(cls)
        overrides = head.get("overrides") or {}
        self._setup(project, initial, runner if runner is not None else ProposalRunner(), policy=policy,
                    reasoner=reasoner, free=overrides.get("free"), store=store, seed=int(head.get("seed", 0)))
        pinned_playbook = head.get("playbook") or {}
        playbook = getattr(self.policy, "playbook", None)
        if playbook is not None and pinned_playbook.get("sha256") not in (None, playbook.sha256):
            raise StoreError("cannot resume: policy playbook sha256 differs from the pinned playbook")
        self.id = investigation_id
        self.project_id = head["project_id"]
        self.config_version = head["config_version"]
        from .http import HttpStore
        if isinstance(self.store, HttpStore):
            self.store = self.store.for_project(self.project_id, project.name)
        if self._discovery_cfg is not None:
            self._build_discovery(resume=True)
        self._replay(recs[i:])
        if self.discovery is not None:
            self._sync_experiment_hours()
        if getattr(self.policy, "images_enabled", False) or getattr(self.policy, "render_images", False):
            import base64
            if self.discovery is None:
                self.plot_refs = next((r.payload["images"] for r in reversed(recs)
                                       if r.kind == "step" and r.payload.get("images")), [])
            self.plot_images = [{"media_type": ref["media_type"],
                                 "data": base64.b64encode(self.store.get_blob(ref["sha256"])[0]).decode("ascii")}
                                for ref in self.plot_refs]
            self.policy.plot_refs, self.policy.plot_images = deepcopy((self.plot_refs, self.plot_images))
        return self

    def _replay(self, recs: list) -> None:
        proposals: dict[str, dict] = {}
        unclaimed: list[str] = []  # a measurement not yet tied to a proposal

        def count(name: str) -> None:
            self.experiments_used += 1
            self.runs_per_experiment[name] = self.runs_per_experiment.get(name, 0) + 1

        def settle() -> None:
            while unclaimed:
                count(unclaimed.pop())  # a runner's direct measurement

        # The fit whose identifiability check was paid for on the data it saw: every adopted
        # fit when the project checks at every fit (unless its step says it was skipped),
        # else one an analyze_sensitivity step checked.
        paid = None
        sensitivity_source = None
        simulation_journal = False

        for r in recs:
            if r.kind == "reveal":
                continue
            p = r.payload
            if self.discovery is not None and r.kind == "hypothesis" and p["event"] == "diagnostic":
                if p["dataset_version"] != self.dataset.version:
                    raise StoreError(f"diagnostic {p['name']} does not match recorded dataset version")
                if p["name"] == "sensitivity":
                    sensitivity_source = p
                else:
                    self._restore_diagnostic(p)
                continue
            if self.discovery is not None and r.kind == "hypothesis" and p.get("event") == "spent":
                kind, amount = p["resource"], p["amount"]
                self.discovery.budget.record_actual(kind, amount, p["by"], replay=True)
                if kind == "steps":
                    self.steps += amount
                elif kind == "simulations":
                    self.call_budget.used += amount
                    simulation_journal = True
                continue
            if r.kind == "measurement":
                settle()
                paid = None
                obs = Observation.from_dict(p["observation"])
                self.dataset.add(obs)
                unclaimed.append(p.get("catalog_experiment") or obs.experiment)
                continue
            if r.kind == "proposal" and p.get("event") == "data_attached":
                unclaimed.clear()
                count(proposals.get(p["proposal_id"], {}).get("experiment") or "")
                self.outcome = None  # as attach_data does
            else:
                settle()
            if r.kind == "proposal":
                st = proposals.setdefault(p["proposal_id"], {})
                st["status"] = p["event"]
                if p["event"] == "proposed":
                    st["experiment"] = p.get("experiment")
                    if self.discovery is None:
                        self.ranking_criterion = p.get("criterion") or self.ranking_criterion
            elif r.kind == "run":
                self.fit_id = int(p["fit_id"])
                self.fit_model = p["model"]
                if self.discovery is not None:
                    self._discovery_variant(self.discovery.node_for_key(p["model"]).id)
                self.model = self.fit_model
                self.fit = FitResult.from_dict({k: v for k, v in p.items() if k not in ("fit_id", "model", "simulator")})
                if self.project.analysis.identify_every_fit:
                    paid = self.fit_id
            elif r.kind == "step":
                self.outcome = None  # a later run superseded the last outcome
                if not (p.get("discovery") or {}).get("accounted"):
                    self.steps += 1
                    self.call_budget.used += int(p.get("simulations", 0))
                d = p.get("decision") or {}
                res = p.get("result") or {}
                if d.get("action") == "compare_models":
                    self.compared = True
                    if res.get("adopted") and res.get("best") in self.variants:
                        self.model = res["best"]
                ident = res if d.get("action") == "analyze_sensitivity" else res.get("identification")
                if isinstance(ident, dict):
                    paid = self.fit_id if "identified" in ident else None if "skipped" in ident else paid
                if d.get("action"):
                    self.history.append(f"{d['action']}: " + (f"error {res['error']}" if "error" in res else "ok"))
                if self.discovery is not None:
                    self.discovery.replay_step(p)
            elif r.kind == "outcome":
                self.outcome = Outcome(**p)
                # Outcomes include simulations spent by _finish outside a step.
                if not simulation_journal:
                    self.call_budget.used = int(p["simulations"])
                if self.discovery is None and not any(
                    "no simulations left to check" in reason for reason in p.get("reasons", [])
                ):
                    self._rebuild_calibration_sensitivity()  # paid for by _finish
                self.wall = float(p.get("wall_s", 0.0))
        settle()
        if self.discovery is not None:
            self._sync_incumbent()
            for kind, actual in (("steps", self.steps), ("simulations", self.simulations)):
                extra = actual - self.discovery.budget.spent(kind)
                if extra > 0:
                    self.discovery.budget.record_actual(kind, extra, "legacy replay", replay=True)
        if sensitivity_source is not None:
            self._restore_diagnostic(sensitivity_source)
        if self.discovery is None and paid == self.fit_id:
            self._rebuild_calibration_sensitivity()
        for pid, st in proposals.items():
            if st.get("status") in ("proposed", "approved", "edited"):
                self.pending, self.pending_experiment = pid, st.get("experiment")

    def _rebuild_calibration_sensitivity(self) -> None:
        """Recompute, off budget, the current fit's sensitivity that the records already paid for."""
        if self.fit is None or self.fit_model != self.model or self._sensitivity_at_estimate():
            return
        budget = self.sim.budget
        try:
            self.sim.budget = None
            params = self._prediction_params()
            self._set_sensitivity(self.sim, params, jacobian(self.sim, params, self.dataset.split("train")) /
                                  self.noise_scale(), self.fit_id, self.dataset.version, self.model)
        finally:
            self.sim.budget = budget

    def _record_diagnostic(self, name: str, value: dict) -> None:
        if self.discovery is not None:
            self.discovery.record_diagnostic(name, value)

    def _restore_diagnostic(self, payload: dict) -> None:
        name, value, version = payload["name"], payload["value"], payload["dataset_version"]
        if name == "sensitivity":
            sim = self.discovery.simulator(self.discovery.node_for_key(value["model"]).id)
            train = [o for o in list(self.dataset)[:version] if o.split == "train"]
            budget = sim.budget
            try:
                sim.budget = None
                J = jacobian(sim, value["params"], train) / value["noise_scale"]
            except (SimulationError, BoundsError):
                # A historical simulation can time out during replay. Leave
                # the cache empty so its next use goes through the live tool.
                return
            finally:
                sim.budget = budget
            self._set_sensitivity(sim, value["params"], J, value["fit_id"], version, value["model"])
        elif name == "ranking":
            self.ranking = [Candidate(**c) for c in value["candidates"]]
            self.ranking_fit, self.ranking_version = value["fit_id"], version
            self.ranking_criterion = value["criterion"]
        elif name == "validation":
            self.validation = deepcopy(value["result"])
            self.validation_fit, self.validation_version = value["fit_id"], version
        elif name == "comparison":
            self.compared = True
        elif name == "plots":
            self.plot_refs = deepcopy(value["refs"])
        else:
            self.discovery.restore_diagnostic(name, value)

    def records(self, kind: str | None = None) -> list:
        """This investigation's records, in order (optionally one kind)."""
        return deepcopy(self.store.records(self.id, kind))

    def proposal(self, proposal_id: str) -> dict:
        """A proposal's folded state: ``status``, ``experiment``, ``settings``, ``events``."""
        return deepcopy(self.store.proposal_status(self.id, proposal_id))

    # --- setup ------------------------------------------------------------
    def _variants(self, sim: Simulator, bias: str) -> dict[str, Simulator]:
        biased = {}
        chans = sorted({ch for o in self.dataset for ch in o.y})
        for ch in chans:
            vals = np.concatenate([o.y[ch][np.isfinite(o.y[ch])] for o in self.dataset if ch in o.y])
            span = max(float(np.ptp(vals)) if vals.size else 1.0, 1e-9)
            biased[f"sensor_bias_{ch}"] = sim.with_bias(ch, -span, span)
        if bias == "off" or not biased:
            return {"base": sim}
        if bias == "fit":
            # every channel offset fitted from the start
            out = sim
            for ch in chans:
                vals = np.concatenate([o.y[ch][np.isfinite(o.y[ch])] for o in self.dataset if ch in o.y])
                span = max(float(np.ptp(vals)) if vals.size else 1.0, 1e-9)
                out = out.with_bias(ch, -span, span)
            return {"sensor_bias": out}
        return {"base": sim, **biased}

    # --- discovery (design: discovery-harness.md) ---------------------------
    def _discovery_root_variant(self) -> dict[str, Simulator]:
        """The root structure as the working model, compiled before the harness (and its records) exist."""
        from .discovery.config import root_text
        from .discovery.grammar import FormulaGrammar
        from .discovery.graph import node_id
        from .discovery.harness import ROOT_MOVE, ROOT_PROPOSER, DiscoveryHarness, _MeteredGrammar

        g = FormulaGrammar()
        spec = g.parse(root_text(self._discovery_cfg, self.project.simulator.name))
        nid = node_id(g.canonical(spec), None, ROOT_MOVE, ROOT_PROPOSER)
        grammar = _MeteredGrammar(g, self.call_budget, self._discovery_cfg.simulation_timeout_s, fixed=self.fixed)
        sim = grammar.compile(spec, catalogue=self.project.simulator.experiments)
        return {DiscoveryHarness.model_key(nid): sim}

    def _build_discovery(self, *, resume: bool) -> None:
        from .discovery.config import build
        from .discovery.harness import budget_limits

        self.discovery = build(self._discovery_cfg, self.project, self.dataset, self.store, self.id, self.seed,
                               reasoner=self._reasoner, resume=resume, call_budget=self.call_budget,
                               limits=budget_limits(self.project, self._discovery_cfg), fixed=self.fixed)
        limit = self.discovery.budget.limit("simulations")
        if limit is not None:
            self.call_budget.limit = min(self.call_budget.limit, int(limit))
        self.call_budget.on_charge = lambda: self.discovery.record_usage("simulations", 1, "simulation")
        self._sync_incumbent()
        if not resume:
            self._sync_experiment_hours()

    def _discovery_variant(self, node: str) -> str:
        """Make sure the variants hold the simulator of ``node``; returns its model key."""
        key = self.discovery.model_key(node)
        if key not in self.variants:
            sim = self.discovery.simulator(node)
            sim.budget = self.call_budget
            self.variants[key] = sim
        return key

    def _sync_incumbent(self) -> None:
        """The working model follows the graph: the adopted structure, else the root."""
        key = self._discovery_variant(self.discovery.working_id())
        self.variants = {key: self.variants[key]}
        self.model = key

    def _remaining_runs(self) -> dict[str, int | None]:
        available = set(self.available_experiments())
        return {n: (0 if n not in available else None if lim is None else lim - self.runs_per_experiment.get(n, 0))
                for n, lim in self.limits.items()}

    def noise_scale(self) -> float:
        """sqrt(chi2/N) of the latest fit when the project estimates the noise scale, else 1."""
        if (self.noise_cfg.estimate and self.fit is not None and self.fit_model == self.model
                and self.fit.chi2_per_n > 0):
            return float(np.sqrt(self.fit.chi2_per_n))
        return 1.0

    def declared_noise(self) -> dict[str, float]:
        noise = self.dataset.noise()
        noise.update(self.noise_cfg.sigma or {})
        return noise

    @property
    def test_hours_used(self) -> float:
        """Recomputed from measured data, including data restored on resume."""
        if not any("cost_hours" in lim for lim in self.project.catalog.values()):
            return 0.0
        # Attached observations may have a lab-specific name. Resolve those
        # from the proposal/measurement-version linkage. Both SDKs record the
        # measurement record's hash as measurement_version (RR1-b); Python
        # before RR1-b recorded the dataset position, so look both up.
        proposals, attached = {}, {}
        for record in self.records("proposal"):
            p = record.payload
            if p.get("event") == "proposed":
                proposals[p["proposal_id"]] = p["experiment"]
            elif p.get("event") == "data_attached":
                attached[p["measurement_version"]] = proposals.get(p["proposal_id"])
        measurements = self.records("measurement")
        def name(version, o):
            record = measurements[version - 1] if version <= len(measurements) else None
            return (attached.get(version) or (attached.get(record.hash) or record.payload.get("catalog_experiment")
                                              if record is not None else None) or o.experiment)
        return sum(float(self.project.catalog.get(name(version, o), {}).get("cost_hours", 0.0))
                   for version, o in enumerate(self.dataset, 1))

    def _sync_experiment_hours(self) -> None:
        """The measurement and its proposal linkage are the durable hours charge."""
        meter = self.discovery.budget
        extra = self.test_hours_used - meter.spent("experiment_hours")
        if extra > 0:
            meter.record_actual("experiment_hours", extra, "measurement", replay=True)

    def _test_hour_limit(self) -> float | None:
        limit = self.budgets.max_test_hours
        if self.discovery is not None:
            discovery_limit = self.discovery.budget.limit("experiment_hours")
            if discovery_limit is not None:
                limit = min(limit, discovery_limit) if limit is not None else discovery_limit
        return limit

    def _affordable(self, name: str) -> bool:
        limit = self._test_hour_limit()
        cost = float(self.project.catalog.get(name, {}).get("cost_hours", 0.0))
        return limit is None or self.test_hours_used + cost <= limit + 1e-12

    def available_experiments(self) -> list[str]:
        return [n for n, lim in self.limits.items()
                if (lim is None or self.runs_per_experiment.get(n, 0) < lim) and self._affordable(n)]

    @property
    def sim(self) -> Simulator:
        return self.variants[self.model]

    @property
    def simulations(self) -> int:
        return self.call_budget.used

    def _record(self, kind: str, payload: dict):
        return self.store.append(self.id, kind, payload)

    def _measurement_payload(self, obs: Observation) -> dict:
        return {"version": self.dataset.version, "digest": self.dataset.digest(), "observation": obs.to_dict()}

    def _record_measurement(self, obs: Observation) -> None:
        self._record("measurement", self._measurement_payload(obs))

    # --- facts ------------------------------------------------------------
    def facts(self) -> dict:
        sim = self.sim
        f: dict[str, Any] = {
            "model": {
                "name": sim.name,
                "variant": self.model,
                "variants": list(self.variants),
                "params": [{"name": p.name, "unit": p.unit, "lo": p.lo, "hi": p.hi} for p in sim.params.values()],
            },
            "measurements": {
                "version": self.dataset.version,
                "observations": [
                    {"experiment": o.experiment, "split": o.split, "n": o.n_samples,
                     "missing": int(sum((~np.isfinite(v)).sum() for v in o.y.values())), "sigma": o.sigma}
                    for o in self.dataset
                ],
            },
            "budget": {
                "steps_left": self.budgets.max_steps - self.steps,
                "simulations_left": self.budgets.max_simulations - self.simulations,
                "experiments_left": self.budgets.max_experiments - self.experiments_used,
                "experiments_requested": self.experiments_used,
            },
            "catalog": self.available_experiments(),
            "fixed": self.fixed,
            "noise_scale": self.noise_scale(),
            "compared": self.compared,
            "rule": self.rule.describe(),
            "history": self.history[-6:],
            "last_error": self.last_error,
            "fit": None,
            "sensitivity": None,
            "ranking": None,
            "validation": None,
        }
        if any("cost_hours" in lim for lim in self.project.catalog.values()):
            f["budget"]["test_hours_used"] = self.test_hours_used
            if self.budgets.max_test_hours is not None:
                f["budget"]["test_hours_left"] = self.budgets.max_test_hours - self.test_hours_used
        fit_matches_model = self.fit_model == self.model
        if self.fit is not None:
            current = self.fit.dataset_version == self.dataset.version and fit_matches_model
            f["fit"] = {
                "current": current,
                "params": {k: v for k, v in self.fit.params.items()},
                "chi2_per_n": self.fit.chi2_per_n,
                "converged": self.fit.success,
                "nfev": self.fit.nfev,
                "at_bounds": self.fit.at_bounds,
                "loss": self.fit.loss_kind,
            }
        if self.sens is not None:
            f["sensitivity"] = {
                "current": (fit_matches_model and self._sensitivity_at_estimate()
                            and (self.discovery is None or self.sens_version == self.dataset.version)),
                "condition_number": self.sens.condition_number,
                "identified": self.sens.identified,
                "non_identified": self.sens.non_identified,
                "directions": [{"kind": d.kind, "log_std": d.log_std, "combination": d.combination} for d in self.sens.directions],
            }
        if self.ranking is not None:
            f["ranking"] = {
                "current": (fit_matches_model and self.ranking_fit == self.fit_id
                            and (self.discovery is None or self.ranking_version == self.dataset.version)),
                "top": [{"experiment": c.experiment, "min_eig": c.min_eig, "d_opt": c.d_opt, "min_eig_gain": c.min_eig_gain} for c in self.ranking[:5]],
            }
        if self.validation is not None:
            f["validation"] = {
                **self.validation,
                "current": (fit_matches_model and self.validation_fit == self.fit_id
                            and (self.discovery is None or self.validation_version == self.dataset.version)),
            }
        if self.discovery is not None:
            f["discovery"] = self.discovery.facts()  # summaries only: not an exposure (harness docstring)
        return deepcopy(f)

    # --- tools ------------------------------------------------------------
    def _expose(self, purpose, observations) -> None:
        if self.discovery is not None:
            self.discovery.expose(purpose, observations)

    def tool_inspect_data(self) -> dict:
        self._expose("facts", list(self.dataset))
        obs = []
        for o in self.dataset:
            chans = {}
            for ch, y in o.y.items():
                m = np.isfinite(y)
                chans[ch] = {"min": float(np.min(y[m])) if m.any() else None, "max": float(np.max(y[m])) if m.any() else None,
                             "missing": int((~m).sum()), "sigma": o.sigma[ch]}
            obs.append({"experiment": o.experiment, "split": o.split, "n": len(o.t), "duration": float(o.t[-1] - o.t[0]), "channels": chans})
        return {"version": self.dataset.version, "observations": obs}

    def tool_optimize_parameters(self, n_starts: int | None = None, loss: str = "linear") -> dict:
        train = self.dataset.split("train")
        if not train:
            raise ToolError("no train observations")
        initial = self.fit.params if (self.fit is not None and self.fit_model == self.model) else None
        if self.discovery is not None:
            if initial is None:
                initial = self.discovery.initial_params(self.sim, self.discovery.working_id())
        elif initial is None and all(k in self.project.initial for k in self.free):
            initial = {k: self.project.initial[k] for k in self.free}
            initial.update({k: 0.0 for k in self.sim.params if k not in initial})  # bias offsets start at zero
        if n_starts is None:
            n_starts = self.n_starts if initial is None else max(1, self.n_starts // 2)
        seed = self.seed * 1000 + self.fit_id
        self._expose("fit", train)
        r = fit(self.sim, train, initial=initial, n_starts=n_starts, loss=loss, seed=seed, dataset_version=self.dataset.version)
        self._adopt_fit(r, self.model)
        out = {"params": r.params, "chi2_per_n": r.chi2_per_n, "converged": r.success, "nfev": r.nfev, "at_bounds": r.at_bounds}
        if (ident := self._identify_fit()) is not None:
            out["identification"] = ident
        return deepcopy(out)

    def _estimate_provenance(self) -> dict:
        """OQ-8: which structure the latest fit (the outcome's ``estimate``) belongs to, and whether it is
        the working model. No fit: no structure, not current."""
        if self.fit is None:
            return {"estimate_structure": None, "estimate_current": False}
        key = self.fit_model
        try:
            structure = self.discovery.node_for_key(key).id
        except Exception:  # a calibration variant name (never for a discovery run; kept for safety)
            structure = key
        return {"estimate_structure": structure, "estimate_current": key == self.model}

    def _adopt_fit(self, r: FitResult, model: str) -> None:
        self.fit, self.fit_model = r, model
        self.fit_id += 1
        from .curves import run_payload
        payload = {"fit_id": self.fit_id, "model": model, "simulator": self.variants[model].name, **r.to_dict()}
        measurements = self.records("measurement")
        self._expose("fit", [o for o in self.dataset if o.split in ("train", "validation")])
        payload = run_payload(self.variants[model], r, measurements, payload)
        self._record("run", payload)
        if getattr(self.policy, "images_enabled", False) or getattr(self.policy, "render_images", False):
            import base64
            from .plots import render_plots
            refs, images = [], []
            for caption, data in render_plots(measurements, payload["curves"]):
                key = self.store.put_blob(data, "image/png")
                refs.append({"sha256": key, "media_type": "image/png", "caption": caption})
                images.append({"media_type": "image/png", "data": base64.b64encode(data).decode("ascii")})
            self._record_diagnostic("plots", {"refs": refs})
            self.plot_refs, self.plot_images = refs, images
            self._step_images.extend(refs)
            if getattr(self.policy, "images_enabled", False):
                self.policy.plot_images, self.policy.plot_refs = deepcopy((images, refs))

    def working_estimate(self) -> dict[str, float] | None:
        """The working model's fit or the estimate recorded when it was adopted."""
        if self.fit is not None and self.fit_model == self.model:
            return dict(self.fit.params)
        if self.discovery is not None and (handoff := self.discovery.graph.handoff()) is not None:
            return dict(handoff["params"])
        return None

    def _prediction_params(self) -> dict[str, float]:
        params = self.working_estimate()
        if params is None:
            raise ToolError("no fit for the current model: call optimize_parameters first")
        return params

    def tool_analyze_sensitivity(self) -> dict:
        params = self._prediction_params()
        train = self.dataset.split("train")
        self._expose("fit", train)
        scale = self.noise_scale()
        fit_id = self._estimate_fit_id()
        J = jacobian(self.sim, params, train) / scale
        report = report_from_jacobian(self.sim.param_names, J, self.rule, params)
        self._record_diagnostic("sensitivity", {"model": self.model, "fit_id": fit_id,
                                                "params": params, "noise_scale": scale})
        self.sens, self.jac = report, J
        self.sens_fit, self.sens_model, self.sens_version = fit_id, self.model, self.dataset.version
        return deepcopy(identification(report))

    def _set_sensitivity(self, sim, params, jac, fit_id: int, version: int, model: str) -> None:
        self.sens = report_from_jacobian(sim.param_names, jac, self.rule, params)
        self.jac = jac
        self.sens_fit, self.sens_model, self.sens_version = fit_id, model, version

    def _estimate_fit_id(self) -> int:
        """The fit the working estimate comes from: the latest fit when it is of this model, else -1 (a handoff)."""
        return self.fit_id if self.fit_model == self.model else -1

    def _sensitivity_at_estimate(self) -> bool:
        """The cached sensitivity (report and Jacobian) is of the working model at its working estimate.

        Every reuse of ``sens``/``jac`` goes through this check: the model is part of
        the cache key, because adopting a structure changes the model (and the
        parameter count) without a new fit.
        """
        return self.sens is not None and self.sens_model == self.model and self.sens_fit == self._estimate_fit_id()

    def _identify_fit(self) -> dict | None:
        """The just-adopted fit's identification, when the project checks it at every fit."""
        if not self.project.analysis.identify_every_fit:
            return None
        try:
            return self.tool_analyze_sensitivity()
        except SimulationBudgetExceeded:
            return {"skipped": "simulation budget exhausted"}
        except SimulationError as e:
            return {"skipped": f"identifiability check failed: {e}"}

    def tool_rank_experiments(self, criterion: str = "min_eig") -> dict:
        params = self._prediction_params()
        if not (self._sensitivity_at_estimate() and self.sens_version == self.dataset.version):
            self.tool_analyze_sensitivity()
        cands = self.available_experiments()
        if not cands:
            raise ToolError("every catalog experiment is at its run limit")
        scale = self.noise_scale()
        noise = {ch: s * scale for ch, s in self.declared_noise().items()}
        ranking = rank_experiments(self.sim, params, self.dataset.split("train"), noise,
                                        candidates=cands, criterion=criterion, J0=self.jac)
        for c in ranking:
            c.after = {n: s for n, s in c.after.items() if n in self.sens.non_identified}
            c.cost_hours = (float(self.project.catalog[c.experiment].get("cost_hours", 0.0))
                            if any("cost_hours" in lim for lim in self.project.catalog.values()) else None)
        self._record_diagnostic("ranking", {"fit_id": self.sens_fit, "criterion": criterion,
                                            "candidates": [c.to_dict() for c in ranking]})
        self.ranking = ranking
        self.ranking_fit, self.ranking_version = self.sens_fit, self.dataset.version
        self.ranking_criterion = criterion
        result = {"criterion": criterion, "ranking": [(c.experiment, c.min_eig, c.d_opt, c.after) for c in self.ranking]}
        if any("cost_hours" in lim for lim in self.project.catalog.values()):
            result["ranking"] = [c.to_dict() for c in self.ranking]
        return deepcopy(result)

    def proposal_outlook(self, experiment: str, settings: dict) -> tuple[dict, float, int]:
        """E-1: the outlook grid of a proposed experiment, at the latest fit.

        Returns ``(outlook, score, simulations)``. The score uses the latest
        ranking's criterion (``min_eig`` unless the policy ranked by
        ``d_opt``). Before any fit the estimate is the project's initial
        values (bounds midpoints in fitting coordinates otherwise). The grid's
        simulations are not charged to the investigation's simulation budget:
        they inform the reviewer, not the investigation; their count is
        returned and recorded on the step.
        """
        sim = self.sim
        train = self.dataset.split("train")
        scale = self.noise_scale()
        noise = {ch: s * scale for ch, s in self.declared_noise().items()}
        params = self.working_estimate()
        J0 = None
        if params is not None:
            at = "fit" if self.fit_model == self.model else "handoff"
            if at == "fit" and self._sensitivity_at_estimate() and self.sens_version == self.dataset.version:
                J0 = self.jac
        else:
            at = "initial"
            lo, hi = sim.x_bounds()
            mid = sim.from_x((lo + hi) / 2)
            params = {k: (self.project.initial_value(k) if k in self.project.simulator.params else mid[k]) for k in sim.param_names}
        if J0 is None:
            self._expose("design", train)
        edit = (self.project.catalog.get(experiment) or {}).get("edit") or {}
        saved = {n: v.budget for n, v in self.variants.items()}
        calls0 = sim.calls
        for v in self.variants.values():
            v.budget = None
        try:
            grid, score, _ = outlook(sim, params, train, noise, settings, edit,
                                     criterion=self.ranking_criterion, J0=J0,
                                     max_simulations=self.budgets.max_outlook_simulations,
                                     at=at, jacobian_scale=scale)
        except (ValueError, SimulationError) as e:
            raise ToolError(f"cannot compute the outlook for {experiment}: {e}") from None
        finally:
            for n, v in self.variants.items():
                v.budget = saved[n]
        return grid, score, sim.calls - calls0

    def tool_request_experiment(self, experiment: str, decision: Decision | None = None) -> dict:
        if self.experiments_used >= self.budgets.max_experiments:
            raise ToolError(f"experiment budget of {self.budgets.max_experiments} is spent")
        if experiment in self.limits and not self._affordable(experiment):
            raise ToolError(f"{experiment} exceeds the test-hour budget of {self._test_hour_limit()}")
        if experiment not in self.available_experiments():
            raise ToolError(f"{experiment} is not in the catalog or is at its run limit")
        settings = self.sim.experiment(experiment)
        if getattr(self.runner, "kind", "") == "proposal":
            pid = "prop_" + uuid.uuid4().hex[:12]
            grid, score, outlook_sims = self.proposal_outlook(experiment, settings)
            self._record("proposal", {
                "proposal_id": pid, "event": "proposed", "experiment": experiment, "settings": settings,
                "rationale": decision.hypothesis if decision else "",
                "expected_information": decision.expected_information if decision else "",
                "criterion": self.ranking_criterion, "score": score, "outlook": grid,
            })
            self.pending = pid
            self.pending_experiment = experiment
            return {"proposal_id": pid, "status": "proposed", "outlook_simulations": outlook_sims,
                    "outlook_points": {a["name"]: len(a["values"]) for a in grid["axes"]}}

        obs = self.runner.run(experiment)
        obs.split = "train"
        pending = Dataset([*self.dataset, obs])
        measurement = {"version": pending.version, "digest": pending.digest(), "observation": obs.to_dict()}
        if self.discovery is not None and obs.experiment != experiment:
            measurement["catalog_experiment"] = experiment
        self._record("measurement", measurement)
        self.dataset.add(obs)
        if self.discovery is not None:
            self._sync_experiment_hours()
        self.experiments_used += 1
        self.runs_per_experiment[experiment] = self.runs_per_experiment.get(experiment, 0) + 1
        return {"experiment": experiment, "n": obs.n_samples, "measurement_version": self.dataset.version}

    def tool_compare_models(self, adopt: bool = True) -> dict:
        train = self.dataset.split("train")
        n = sum(o.n_samples for o in train)
        table = []
        fits = {}
        self._expose("fit", train)
        for name, sim in self.variants.items():
            init = self.fit.params if self.fit is not None and self.fit_model == name else None
            if init is None and self.discovery is not None and name == self.model:
                init = self.working_estimate()
            r = fit(sim, train, initial=init, n_starts=self.n_starts, seed=self.seed * 1000 + 500 + len(table), dataset_version=self.dataset.version)
            k = len(sim.params)
            fits[name] = r
            table.append({"variant": name, "k": k, "chi2": r.loss, "chi2_per_n": r.chi2_per_n,
                          "aic": r.loss + 2 * k, "bic": r.loss + k * np.log(max(n, 1)), "converged": r.success})
        best = min(table, key=lambda row: row["bic"])["variant"]
        self._record_diagnostic("comparison", {})
        self.compared = True
        out = {"table": table, "best": best, "adopted": adopt}
        if adopt:
            self.model = best
            self._adopt_fit(fits[best], best)
            if (ident := self._identify_fit()) is not None:
                out["identification"] = ident
        return out

    def tool_validate_predictions(self) -> dict:
        params = self._prediction_params()
        val = self.dataset.split("validation")
        self._expose("fit", val)
        for obs in val:
            obs.validate()
        if not val or not sum(o.n_samples for o in val):
            validation = {"available": False, "passed": False}
        else:
            chi2, sq, cnt = 0.0, 0.0, 0
            for i, o in enumerate(val):
                if o.n_samples == 0:
                    continue
                pred = self.sim(params, o.settings)
                for ch, y in o.y.items():
                    m = np.isfinite(y)
                    d = y[m] - aligned_prediction(pred, o, ch, describe_observation(o, i, len(val)))[m]
                    chi2 += float(np.sum((d / o.sigma[ch]) ** 2))
                    sq += float(np.sum(d**2))
                    cnt += int(m.sum())
            chi = chi2 / max(cnt, 1) / self.noise_scale() ** 2
            validation = {"available": True, "chi2_per_n": chi, "rmse": float(np.sqrt(sq / max(cnt, 1))),
                               "n": cnt, "threshold": self.validation_threshold, "passed": chi <= self.validation_threshold}
        fit_id = self.fit_id if self.fit_model == self.model else -1
        self._record_diagnostic("validation", {"fit_id": fit_id, "result": validation})
        self.validation = validation
        self.validation_fit, self.validation_version = fit_id, self.dataset.version
        return deepcopy(validation)

    def tool_propose_measurement(self, decision: Decision) -> dict:
        """A measurement outside the catalogue: valued by the designer, then always a pending proposal (rule 7).

        The proposal reuses the experiment-proposal flow (approve / edit / reject /
        attach_data): ``experiment`` is ``measurement:<channel>`` and ``settings``
        holds the :class:`~autophys.discovery.types.MeasurementSpec`
        (``observable``, the run ``settings`` and ``description``).
        """
        a = decision.arguments
        if self.experiments_used >= self.budgets.max_experiments:
            raise ToolError(f"experiment budget of {self.budgets.max_experiments} is spent")
        spec, value = self.discovery.value_measurement(
            a["channel"], a["expression"], a["unit"], a["settings"], a.get("description", ""),
            self.dataset.split("train"), self.declared_noise(), self._actor(), self.seed * 1000 + 900 + self.steps)
        pid = "prop_" + uuid.uuid4().hex[:12]
        payload = {"proposal_id": pid, "event": "proposed", "experiment": f"measurement:{spec.observable.channel}",
                   "settings": {"observable": asdict(spec.observable), "settings": dict(spec.settings),
                                "description": spec.description},
                   "rationale": decision.hypothesis, "expected_information": decision.expected_information,
                   "criterion": f"discovery:{self._discovery_cfg.designer}"}
        if value.get("score") is not None:
            payload["score"] = value["score"]
        self._record("proposal", payload)
        self.pending, self.pending_experiment = pid, payload["experiment"]
        return {"proposal_id": pid, "status": "proposed", **value}

    def _actor(self) -> str:
        return getattr(self.policy, "name", type(self.policy).__name__)

    # --- proposals --------------------------------------------------------
    def approve(self, proposal_id: str, *, by: str = "user", settings: dict | None = None) -> None:
        self._check_unrevealed()
        self._require_pending(proposal_id)
        ev = "edited" if settings is not None else "approved"
        payload = {"proposal_id": proposal_id, "event": ev, **self._decision_actor(by)}
        if settings is not None:
            # Recorded as given: the JSON-value check (G7-VAL) runs here, as
            # it does wherever settings reach a record.
            payload["settings"] = self.sim.experiment(settings)
            check_settings("<edited>", payload["settings"])
        self._record("proposal", payload)

    def reject(self, proposal_id: str, *, by: str = "user", reason: str = "") -> None:
        self._require_pending(proposal_id)
        self._record("proposal", {"proposal_id": proposal_id, "event": "rejected", **self._decision_actor(by), "reason": reason})
        self.pending = self.pending_experiment = None
        self.history.append(f"proposal {proposal_id} rejected: {reason}")

    def _decision_actor(self, by: str) -> dict:
        actor = {"by": by, "via": "sdk"}
        key_id = getattr(self.store, "key_id", None)
        if key_id is not None:
            actor["key_id"] = key_id
        return actor

    def withdraw(self, proposal_id: str, *, by: str = "user", reason: str = "") -> None:
        """Withdraw the pending, still-proposed experiment before approval."""
        self._require_pending(proposal_id)
        self._record("proposal", {"proposal_id": proposal_id, "event": "withdrawn",
                                  **self._decision_actor(by), "reason": reason})
        self.pending = self.pending_experiment = None
        self.history.append(f"proposal {proposal_id} withdrawn: {reason}")

    def attach_data(self, proposal_id: str, observation: Observation) -> None:
        self._check_unrevealed()
        self._require_pending(proposal_id)
        observation.validate()
        status = self.store.proposal_status(self.id, proposal_id)["status"]
        observation.split = "train"
        if status == "data_attached":
            event = next(r.payload for r in reversed(self.records("proposal"))
                         if r.payload.get("proposal_id") == proposal_id and r.payload.get("event") == "data_attached")
            if event.get("digest") == observation.digest():
                # The last POST may have committed before its response was lost.
                self._apply_wait_state({"status": status})
                return
        if status not in ("approved", "edited"):
            raise ToolError(f"proposal {proposal_id} is {status}; approve it before attaching data")
        pending_dataset = Dataset([*self.dataset, observation])
        measurement = {"version": pending_dataset.version, "digest": pending_dataset.digest(),
                       "observation": observation.to_dict()}
        # measurement_version is the measurement record's hash, filled by the
        # store from the batch's first record (RR1-b, as Rust's attach_data).
        attached = {"proposal_id": proposal_id, "event": "data_attached", "digest": observation.digest()}
        items = [("measurement", measurement), ("proposal", attached, None, {"measurement_version": 0})]
        from .http import HttpStore
        if isinstance(self.store, HttpStore):
            self.store.attach_data(self.id, proposal_id, measurement, attached)
        else:
            self.store.append_batch(self.id, items)
        self.dataset.add(observation)
        if self.discovery is not None:
            self._sync_experiment_hours()
        self.experiments_used += 1
        name = self.pending_experiment
        self.pending_experiment = None
        if name:
            self.runs_per_experiment[name] = self.runs_per_experiment.get(name, 0) + 1
        self.pending = None
        self.outcome = None
        self.history.append(f"data attached for {proposal_id} ({observation.experiment})")

    def wait_for_approval(self, *, timeout: float = 3600, interval: float = 5, sleep=time.sleep, clock=time.monotonic) -> dict:
        """Block until the pending proposal is approved, edited or rejected (e.g. on the dashboard).

        A store with its own ``wait_for_approval`` (``HttpStore``: the
        daemon's record stream, polling as a fallback) serves the wait;
        otherwise the store's records are polled every ``interval`` seconds.
        """
        if not self.pending:
            raise ToolError("no pending proposal")
        waiter = getattr(self.store, "wait_for_approval", None)
        if waiter is not None:
            st = waiter(self.id, self.pending, timeout=timeout, interval=interval, sleep=sleep, clock=clock)
            self._apply_wait_state(st)
            return st
        deadline = clock() + timeout
        while True:
            st = self.store.proposal_status(self.id, self.pending)

            if st["status"] != "proposed":
                self._apply_wait_state(st)
                return st
            if clock() >= deadline:
                raise TimeoutError(f"proposal {self.pending} still awaiting approval")
            sleep(interval)

    def _apply_wait_state(self, state):
        if state["status"] == "data_attached":
            # Another writer may have both approved and attached during wait.
            # Replay into a fresh handle, preserving this handle's dataset.
            restored = type(self).resume(self.project, self.store, self.id, self.runner, policy=self.policy)
            restored._move_dataset_into(self.dataset)
            self.__dict__.update(restored.__dict__)
        elif state["status"] in ("rejected", "withdrawn"):
            self.pending = self.pending_experiment = None

    def _move_dataset_into(self, dataset: Dataset) -> None:
        """Copy this handle's measurements into ``dataset`` and make it the one Dataset every holder reads.

        The investigation and its discovery harness must share one Dataset: the
        harness records each diagnostic at that dataset's version, and replay
        checks the version against the measurements.
        """
        dataset._obs[:] = list(self.dataset)
        dataset.version = self.dataset.version
        self.dataset = dataset
        if self.discovery is not None:
            self.discovery.dataset = dataset

    def _require_pending(self, proposal_id: str) -> None:
        if self.pending != proposal_id:
            raise ToolError(f"{proposal_id} is not the pending proposal")

    def _check_unrevealed(self) -> None:
        if self.project.config_version != self._pinned_config:
            raise StoreError("investigation is pinned to a different config version; configuration changed")
        self.project.__post_init__()
        for obs in self.dataset:
            obs.validate()
        if self.records("reveal"):
            raise StoreError("cannot continue an investigation after ground truth reveal")

    # --- loop -------------------------------------------------------------
    def run(self) -> Outcome:
        self._check_unrevealed()
        if self.pending:
            raise ToolError(f"awaiting data for proposal {self.pending}")
        for sim in self.variants.values():
            sim.budget = self.call_budget
        t0 = time.perf_counter()
        failures = 0
        h = self.discovery
        max_steps = self.budgets.max_steps
        if h is not None and (limit := h.budget.limit("steps")) is not None:
            max_steps = min(max_steps, int(limit))
        try:
            while True:
                if self.steps >= max_steps:
                    return self._finish("budget_exhausted", [f"step budget of {max_steps} spent"], t0)
                facts = self.facts()
                if h is not None:
                    h.record_usage("steps", 1, "step")
                self.steps += 1
                step: dict[str, Any] = {"index": self.steps, "policy": getattr(self.policy, "name", "?"), "fit_id": self.fit_id}
                try:
                    if h is not None and isinstance(self.policy, ReasonLanePolicy):
                        raw, trace = self.policy.decide(facts, reasoner=h.meter_reasoner(self.policy.reasoner))
                    else:
                        raw, trace = self.policy.decide(facts)
                    step.update(trace)
                    decision = raw if isinstance(raw, Decision) else Decision.parse(
                        raw, param_names=self.sim.param_names, catalog=list(self.limits))
                except (BudgetExhausted, ReasonerError, DecisionError) as e:
                    failures += 1
                    self.last_error = f"{type(e).__name__}: {e}"
                    step.update(getattr(e, "trace", {}))
                    step.update({"valid": False, "error": self.last_error})
                    self._write_step(step)
                    if isinstance(e, BudgetExhausted):
                        return self._finish("budget_exhausted", [str(e)], t0)
                    if isinstance(e, BudgetError):
                        return self._finish("failed", ["billing: provider refused the call (HTTP 402)"], t0)
                    if failures >= 3:
                        return self._finish("failed", ["three unusable decisions in a row"], t0)
                    continue
                failures = 0
                step["decision"] = decision.to_dict()
                step["valid"] = True
                if decision.action == "stop":
                    self._write_step(step)
                    a = decision.arguments
                    return self._finish(a["status"], [], t0, claimed=a.get("identified"), summary=a.get("summary", ""),
                                        structure=a.get("structure"))
                self._step_images = []
                sims0 = self.simulations
                try:
                    result = self._dispatch(decision)
                    self.last_error = ""
                    self.history.append(f"{decision.action}: ok")
                except (ToolError, SimulationError, BoundsError) as e:
                    # A tool's failure, including a grid mismatch (the data's fault), is
                    # this step's result and the policy reacts, as in the Rust loop
                    # (G8-LOOP, LOOP-PARITY).
                    result = {"error": str(e)}
                    self.last_error = f"{decision.action}: {e}"
                    self.history.append(f"{decision.action}: error {e}")
                except (SimulationBudgetExceeded, BudgetExhausted, ReasonerError) as e:
                    failure = {"error": str(e)}
                    failure.update(getattr(e, "trace", {}))
                    step.update({"result": failure, "simulations": self.simulations - sims0})
                    self._write_step(step)
                    status = "failed" if isinstance(e, ReasonerError) else "budget_exhausted"
                    return self._finish(status, [str(e)], t0)
                if self._step_images:
                    step["images"] = self._step_images
                step.update({"result": result, "simulations": self.simulations - sims0})
                self._write_step(step)
                if self.pending:
                    return self._finish("awaiting_data", [f"proposal {self.pending} awaits approval and data"], t0)
        finally:
            for sim in self.variants.values():
                sim.budget = None

    def _dispatch(self, d: Decision) -> dict:
        a = d.arguments
        if d.action == "inspect_data":
            return self.tool_inspect_data()
        if d.action == "optimize_parameters":
            return self.tool_optimize_parameters(a.get("n_starts"), a.get("loss", "linear"))
        if d.action == "analyze_sensitivity":
            return self.tool_analyze_sensitivity()
        if d.action == "rank_experiments":
            return self.tool_rank_experiments(a.get("criterion", "min_eig"))
        if d.action == "request_experiment":
            return self.tool_request_experiment(a["experiment"], d)
        if d.action == "compare_models":
            return self.tool_compare_models(a.get("adopt", True))
        if d.action == "validate_predictions":
            return self.tool_validate_predictions()
        if d.action in DISCOVERY_ACTIONS:
            return self._dispatch_discovery(d)
        raise ToolError(f"no tool for {d.action}")

    def _dispatch_discovery(self, d: Decision) -> dict:
        from .discovery.types import DiscoveryError

        h = self.discovery
        if h is None:
            raise ToolError("discovery is not enabled for this project")
        a = d.arguments
        train = self.dataset.split("train")
        seed = self.seed * 1000 + 700 + self.steps
        try:
            if d.action == "score_hypotheses":
                return h.score(train, seed)
            if d.action == "propose_model":
                return h.propose(a["k"], self._actor())
            if d.action == "adopt":
                out = h.adopt(a["node_id"], self._actor())
                self._sync_incumbent()
                return out
            if d.action == "test_claim":
                return h.test_claim(a["node_id"], train, seed)
            if d.action == "rank_discriminating":
                return h.rank(train, self.declared_noise(), self._remaining_runs(), seed)
            if d.action == "propose_measurement":
                return self.tool_propose_measurement(d)
            if d.action == "recall":
                return h.recall(a["query"])
            if d.action == "escalate":
                return h.escalate(a["reason"])
        except DiscoveryError as e:
            raise ToolError(str(e)) from None
        except ValueError as e:  # settings that are not JSON values
            raise ToolError(str(e)) from None
        raise ToolError(f"no tool for {d.action}")

    def _write_step(self, step: dict) -> None:
        if self.discovery is not None:
            self.discovery.observe_step()
            step["discovery"] = self.discovery.step_trace()
        self._record("step", step)

    def _finish(self, status: str, reasons: list[str], t0: float, *, claimed: list[str] | None = None, summary: str = "",
                structure: str | None = None) -> Outcome:
        self.wall += time.perf_counter() - t0
        reasons = list(reasons)
        fit_matches_model = self.fit is not None and self.fit_model == self.model
        sens = self.sens if fit_matches_model and self._sensitivity_at_estimate() else None
        validation_passed = (fit_matches_model and self.validation is not None
                             and self.validation_fit == self.fit_id and self.validation.get("passed"))
        unchecked = False  # the closing check was attempted and could not run
        if fit_matches_model and sens is None:
            try:
                self.tool_analyze_sensitivity()
                sens = self.sens
            except SimulationBudgetExceeded:
                unchecked = True
                reasons.append("no simulations left to check identifiability at the final estimate")
            except (SimulationError, BoundsError) as e:
                # G8-FINISH: still end with an outcome; it cannot claim identification.
                unchecked = True
                reasons.append(f"identifiability could not be checked at the final estimate: {e}")
        rule_ids = list(sens.identified) if sens else []
        names = self.sim.param_names
        non_ids = [p for p in names if p not in rule_ids]
        if claimed is None:
            claimed = rule_ids
        overrides = [p for p in claimed if p not in rule_ids]
        identified = [p for p in claimed if p in rule_ids]
        if status == "validated":
            if not fit_matches_model:
                reasons.append("no fit for the current model" if self.fit is not None else "no fit")
            elif not self.fit.success:
                reasons.append("latest fit did not converge")
            if not validation_passed:
                reasons.append("validation split not passed at the latest fit")
            if non_ids and not unchecked:
                reasons.append("not identified by the rule: " + ", ".join(non_ids))
            if reasons:
                status = "inconclusive"
        elif status == "inconclusive" and not reasons:
            if non_ids:
                reasons.append("not identified by the rule: " + ", ".join(non_ids))
            if not validation_passed:
                reasons.append("validation split not passed at the latest fit")
        if overrides:
            # FINISH-WORDING: an unchecked rule has no verdict to disagree with.
            why = "identifiability was not checked" if unchecked else "the rule disagrees"
            reasons.append(f"guardrail: claimed identified but {why}: " + ", ".join(overrides))
        claimed_structure = None
        if structure is not None:
            # Rule 9: a structure claim stands only for the adopted, supported, adequate, identified incumbent.
            current_fit = fit_matches_model and sens is not None
            if self.discovery is None:
                rule9 = ["structure: discovery is not enabled for this project"]
            else:
                rule9 = self.discovery.stop_reasons(structure, current_fit and not non_ids)
                if not current_fit:
                    rule9.append("structure: no identifiability check of a fit of the incumbent")
            if rule9:
                reasons.extend("rule 9: " + r for r in rule9)
                if status == "validated":
                    status = "inconclusive"
            elif status == "validated":
                claimed_structure = self.discovery.resolve(structure).id
        extra = {}
        if self.discovery is not None:
            extra = {"structure": claimed_structure, **self.discovery.outcome_fields(),
                     **self._estimate_provenance()}
        out = Outcome(
            status=status,
            reasons=reasons,
            estimate={**self.fixed, **(dict(self.fit.params) if self.fit else {})},
            units={**{k: self.project.simulator.params[k].unit for k in self.fixed}, **{p.name: p.unit for p in self.sim.params.values()}},
            fixed=sorted(self.fixed),
            identified=identified,
            non_identified=[p for p in names if p not in identified],
            non_identifiable_combinations=[d.combination for d in sens.non_identifiable_directions] if sens else [],
            guardrail_overrides=overrides,
            model=self.model,
            fit={"chi2_per_n": self.fit.chi2_per_n, "converged": self.fit.success, "nfev": self.fit.nfev} if self.fit else None,
            validation=dict(self.validation) if self.validation else None,
            steps=self.steps,
            simulations=self.simulations,
            experiments=self.experiments_used,
            wall_s=self.wall,
            investigation=self.id,
            proposal_id=self.pending,
            summary=summary,
            usage_total=usage_total(r.payload for r in self.store.records(self.id, "step")),
            **extra,
        )
        self._record("outcome", out.to_dict())
        self.outcome = deepcopy(out)
        if self.discovery is not None and status not in ("awaiting_data",):
            self.discovery.remember()
        return out


# --------------------------------------------------------------------------
# Rendering facts as compact text (shared by every policy's evidence record)


def render_facts(f: dict) -> str:
    m = f["model"]
    lines = [
        "MODEL: {} variant={} variants={}".format(m["name"], m["variant"], ",".join(m["variants"])),
        "PARAMS: " + "; ".join(f"{p['name']} [{p['unit']}] in [{_fmt(p['lo'])}, {_fmt(p['hi'])}]" for p in m["params"]),
        "MEASUREMENTS: version={} ".format(f["measurements"]["version"]) + "; ".join(
            f"{o['split']} {o['experiment']} n={o['n']} missing={o['missing']} sigma=" + ",".join(f"{k}={_fmt(v)}" for k, v in o["sigma"].items())
            for o in f["measurements"]["observations"]),
        "BUDGET: " + " ".join(f"{k}={v}" for k, v in f["budget"].items()),
        "FIXED: " + (", ".join(f"{k}={_fmt(v)}" for k, v in f["fixed"].items()) or "none"),
        "NOISE_SCALE: " + _fmt(f["noise_scale"]),
        "CATALOG: " + (", ".join(f["catalog"]) or "none (every experiment at its run limit)"),
        "COMPARED: " + ("yes" if f["compared"] else "no"),
    ]
    fit = f["fit"]
    if fit is None:
        lines.append("FIT: none")
    else:
        lines.append("FIT: {} chi2/N={} converged={} nfev={} at_bounds={} params ".format(
            "current" if fit["current"] else "stale", _fmt(fit["chi2_per_n"]), "yes" if fit["converged"] else "no",
            fit["nfev"], ",".join(fit["at_bounds"]) or "none") + ", ".join(f"{k}={_fmt(v)}" for k, v in fit["params"].items()))
    s = f["sensitivity"]
    if s is None:
        lines.append("SENSITIVITY: none")
    else:
        lines.append("SENSITIVITY: {} cond={} identified={} non_identified={}".format(
            "current" if s["current"] else "stale", _fmt(s["condition_number"]),
            ",".join(s["identified"]) or "none", ",".join(s["non_identified"]) or "none"))
        for d in s["directions"]:
            lines.append(f"  direction {d['kind']} log_std={_fmt(d['log_std'])}: {d['combination']}")
    r = f["ranking"]
    if r is None:
        lines.append("RANKING: none")
    else:
        lines.append("RANKING: {} top={} ".format("current" if r["current"] else "stale", r["top"][0]["experiment"] if r["top"] else "none")
                     + "; ".join(f"{c['experiment']} min_eig={_fmt(c['min_eig'])} gain={_fmt(c['min_eig_gain'])} d_opt={_fmt(c['d_opt'])}" for c in r["top"]))
    v = f["validation"]
    if v is None:
        lines.append("VALIDATION: none")
    elif not v.get("available", True):
        lines.append("VALIDATION: {} available=no passed=no".format("current" if v["current"] else "stale"))
    else:
        lines.append("VALIDATION: {} passed={} chi2/N={} rmse={} threshold={}".format(
            "current" if v["current"] else "stale", "yes" if v["passed"] else "no", _fmt(v["chi2_per_n"]), _fmt(v["rmse"]), _fmt(v["threshold"])))
    lines.append("RULE: " + f["rule"])
    if f.get("discovery"):
        lines.extend(_render_discovery(f["discovery"]))
    if f["history"]:
        lines.append("HISTORY: " + " | ".join(f["history"]))
    if f["last_error"]:
        lines.append("ERROR: " + f["last_error"])
    return "\n".join(lines)


def _render_discovery(d: dict) -> list[str]:
    inc = d["incumbent"]
    lines = ["INCUMBENT: {} {} adopted={}".format(inc["id"], inc["name"], "yes" if inc["adopted"] else "no"),
             "STRUCTURES: tried={} censored={} last_rejected={} tier={}".format(
                 d["structures"], d["censored"], d["last_rejected"], d["tier"])]
    for n in d["nodes"]:
        lines.append("  node {} {} status={} belief={} e={} adequate={} chi2/N={} children={}".format(
            n["id"], n["name"], n["status"], _fmt(n["belief"]), _fmt(n["cumulative_e"]),
            {True: "yes", False: "no", None: "n/a"}[n["adequacy_passed"]], _fmt(n["chi2_per_n"]), n["n_children"]))
    lines.append("DISCOVERY_BUDGET: " + " ".join(
        f"{k}={_fmt(v['spent'])}/{_fmt(v['limit'])}" for k, v in d["budget"].items()))
    if d["design"]:
        lines.append("DESIGN: " + "; ".join(
            f"{r['candidate']} score={_fmt(r['score'])}" + (f" separates {'|'.join(r['discriminates'])}"
                                                           if r["discriminates"] else "") for r in d["design"]))
    for note in d["recall"]:
        lines.append(f"RECALL {note['source']} ({_fmt(note['score'])}): {note['text'][:200]}")
    return lines


# --------------------------------------------------------------------------
# Policies


class ScriptedPolicy:
    """No-LLM baseline: fit -> sensitivity -> rank -> request best -> refit -> validate -> stop.

    Repeats rank/request while the rule names a non-identified parameter and
    experiments remain; compares model variants once when the fit misfits
    (chi2/N above ``misfit``).
    """

    name = "scripted"

    def __init__(self, misfit: float = 2.0) -> None:
        self.misfit = misfit

    def decide(self, f: dict) -> tuple[Decision, dict]:
        d = self._choose(f)
        return d, {"evidence_text": render_facts(f), "raw_output": None}

    def _choose(self, f: dict) -> Decision:
        def dec(action, args, hyp, ev, info):
            return Decision(hyp, ev, action, args, info)

        fit, sens, rank, val, bud = f["fit"], f["sensitivity"], f["ranking"], f["validation"], f["budget"]
        if fit is None or not fit["current"]:
            return dec("optimize_parameters", {}, "the model can be calibrated to the current train data",
                       [f"measurement version {f['measurements']['version']}", "no current fit"], "best-fit parameters and chi2/N")
        if fit["chi2_per_n"] > self.misfit and not f["compared"] and len(f["model"]["variants"]) > 1:
            return dec("compare_models", {"adopt": True}, "the misfit comes from a model error such as a sensor offset",
                       [f"chi2/N={_fmt(fit['chi2_per_n'])} > {self.misfit}"], "which variant the data supports (BIC)")
        if sens is None or not sens["current"]:
            return dec("analyze_sensitivity", {}, "some parameter combinations may be undetermined by this data",
                       [f"fit chi2/N={_fmt(fit['chi2_per_n'])}"], "identified parameters and non-identifiable directions")
        need_more = bool(sens["non_identified"]) or bud["experiments_requested"] == 0
        if need_more and bud["experiments_left"] > 0 and f["catalog"]:
            if rank is None or not rank["current"]:
                return dec("rank_experiments", {"criterion": "min_eig"}, "a catalog experiment can resolve the weakest direction",
                           [f"non_identified={','.join(sens['non_identified']) or 'none'}"], "Fisher-information score per experiment")
            best = rank["top"][0]["experiment"]
            return dec("request_experiment", {"experiment": best}, f"{best} adds the most information on the weakest direction",
                       [f"{best} min_eig={_fmt(rank['top'][0]['min_eig'])}"], "data that tightens the worst-determined direction")
        if val is None or not val["current"]:
            return dec("validate_predictions", {}, "the calibrated model predicts the validation split",
                       [f"fit chi2/N={_fmt(fit['chi2_per_n'])}"], "validation chi2/N")
        ok = val.get("passed") and not sens["non_identified"]
        return dec("stop", {"status": "validated" if ok else "inconclusive", "identified": list(sens["identified"]),
                            "summary": "scripted baseline finished"},
                   "the investigation has answered what this budget allows",
                   [f"validation passed={val.get('passed')}", f"non_identified={','.join(sens['non_identified']) or 'none'}"], "none")


CONTRACT = """You direct a model-calibration investigation for an engineer.
Each turn you see compact diagnostics (no raw data) and choose exactly ONE action.
Reply with a JSON object only: {"hypothesis": str, "evidence": [str], "action": str, "arguments": {}, "expected_information": str}.
Ground every evidence item in a line of the diagnostics. Never claim a parameter is identified unless the
SENSITIVITY line lists it as identified; the code will override such claims.
Actions:
"""
# Backwards-compatible name for the immutable contract.
SYSTEM_PROMPT = CONTRACT


def system_prompt(playbook=None) -> str:
    """The contract, every action with its arguments, and the playbook. The same for every project:
    discovery actions are listed even when the project refuses them (Rust ``agent/system-prompt.txt``
    holds the same bytes up to ``Strategy:``)."""
    playbook = playbook if isinstance(playbook, Playbook) else load_playbook(playbook or "default")
    return CONTRACT + "\n".join(
        f"- {k}: {v['doc']}; arguments: " + (", ".join(f"{a} ({d})" for a, d in v["args"].items()) or "none")
        for k, v in ACTIONS.items()) + "\n\nStrategy:\n" + playbook.text


class ReasonLanePolicy:
    """Asks a :class:`~autophys.reasoner.Reasoner` for each decision, from text diagnostics only."""

    name = "reason-lane"

    def __init__(self, reasoner: Reasoner, *, playbook=None, model_spec=None, effort: str | None = "low",
                 max_tokens: int = 2400) -> None:
        self.reasoner = reasoner
        self.schema = DECISION_SCHEMA
        self.model_spec = model_spec
        from .reasoner import images_enabled
        self.images_enabled = images_enabled(model_spec) and getattr(reasoner, "route", None) != "lane"
        self.plot_images, self.plot_refs = [], []
        self.playbook = playbook if isinstance(playbook, Playbook) else load_playbook(playbook or "default")
        self.effort = model_spec.effort if model_spec is not None else effort
        self.max_tokens = model_spec.max_tokens if model_spec is not None else max_tokens
        self._system = system_prompt(self.playbook)

    def meta(self) -> dict:
        meta = {"system_prompt_sha256": hashlib.sha256(self._system.encode()).hexdigest(),
                "reasoner": repr(self.reasoner),
                "playbook": {"name": self.playbook.name, "version": self.playbook.version, "sha256": self.playbook.sha256}}
        if self.model_spec is not None:
            meta["model"] = asdict(self.model_spec)
            if not self.model_spec.images:
                meta["model"].pop("images")
            price = price_for(self.model_spec.model)
            if price:
                meta["price"] = price
        return meta

    def decide(self, f: dict, *, reasoner: Reasoner | None = None) -> tuple[dict, dict]:
        text = render_facts(f)
        messages = [{"role": "developer", "content": self._system}, {"role": "user", "content": text}]
        trace: dict[str, Any] = {"evidence_text": text}
        options = {}
        if self.images_enabled and self.plot_images:
            options["images"] = self.plot_images
            trace["images"] = self.plot_refs
        reasoner = self.reasoner if reasoner is None else reasoner
        try:
            reply = reasoner.complete(messages, response_schema=self.schema, effort=self.effort,
                                      max_tokens=self.max_tokens, **options)
        except (ReasonerError, BudgetExhausted) as e:
            e.trace = {**trace, **getattr(e, "trace", {})}
            raise
        trace.update({"raw_output": reply.content, "model": reply.model, "usage": normalize_usage(reply), "elapsed_ms": reply.elapsed_ms})
        if reply.replayed:
            trace["replayed"] = True
        try:
            decision = parse_json_content(reply.content)
        except (ReasonerError, ValueError) as error:
            failure = ReasonerError(str(error))
            failure.trace = trace
            raise failure from None
        return decision, trace
