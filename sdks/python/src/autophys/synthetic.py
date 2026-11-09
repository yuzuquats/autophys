"""Synthetic cases: hidden parameters, noisy observations, and an evaluator.

The split of knowledge is the point of this module:

* :class:`CaseView` is everything the agent may see: the simulator, the
  initial dataset (train and validation splits), the experiment budget and a
  :class:`SyntheticRunner` that returns new noisy observations on request.
* :class:`Evaluator` holds the true parameters and the held-out test
  experiments. It is returned separately and never passed to an agent, a
  policy or a tool. The runner captures the truth in a closure and exposes
  only ``run``; this is a structural boundary inside one process, not a
  security boundary.

Observations are generated with :data:`TRUTH_OPTIONS`, a much finer solver
tolerance than fitting uses, so a fit never reproduces the generator's own
discretisation error (the "inverse crime").
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Mapping

import numpy as np

from .data import Dataset, Observation
from .simulator import TRUTH_OPTIONS, Simulator, aligned_prediction, describe_observation


@dataclass(frozen=True)
class NoiseModel:
    sigma: dict[str, float]
    bias: dict[str, float] = field(default_factory=dict)
    missing_fraction: float = 0.0


def observe(
    sim: Simulator,
    truth: Mapping[str, float],
    experiment: str | Mapping[str, Any],
    noise: NoiseModel,
    rng: np.random.Generator,
    *,
    split: str = "train",
    name: str | None = None,
) -> Observation:
    settings = sim.experiment(experiment)
    out = sim(truth, settings, options=TRUTH_OPTIONS, count=False)  # data generation is not a fit call
    y = {}
    for ch in [k for k in out if k != "t"]:
        v = out[ch] + rng.normal(0.0, noise.sigma[ch], size=out[ch].shape) + noise.bias.get(ch, 0.0)
        if noise.missing_fraction > 0:
            drop = rng.random(v.shape) < noise.missing_fraction
            drop[0] = False
            v = np.where(drop, np.nan, v)
        y[ch] = v
    return Observation(
        experiment=name or (experiment if isinstance(experiment, str) else settings["kind"]),
        settings=settings,
        t=out["t"],
        y=y,
        sigma=dict(noise.sigma),
        split=split,
        source="synthetic",
    )


class SyntheticRunner:
    """Runs catalog experiments on the hidden system. Exposes only ``run``."""

    def __init__(self, sim: Simulator, truth: Mapping[str, float], noise: NoiseModel, seed: int) -> None:
        rng = np.random.default_rng(seed)
        hidden = dict(truth)

        def _run(experiment: str | Mapping[str, Any]) -> Observation:
            return observe(sim, hidden, experiment, noise, rng)

        self._run: Callable[[Any], Observation] = _run
        self.kind = "synthetic"

    def run(self, experiment: str | Mapping[str, Any]) -> Observation:
        return self._run(experiment)


class RecordedRunner:
    """Replays recorded runs by experiment name; each run is returned once (a dataset backtest)."""

    kind = "recorded"

    def __init__(self, runs: Mapping[str, Observation]) -> None:
        self._runs = dict(runs)

    def run(self, experiment: str | Mapping[str, Any]) -> Observation:
        name = experiment if isinstance(experiment, str) else experiment.get("name", "")
        if name not in self._runs:
            raise KeyError(f"no recorded run {name!r} is left; recorded: {', '.join(self._runs)}")
        return self._runs.pop(name)


@dataclass
class CaseView:
    """What an agent may see."""

    name: str
    simulator: Simulator
    dataset: Dataset
    runner: SyntheticRunner
    max_experiments: int
    candidates: list[str] | None = None
    max_test_hours: float | None = None
    catalog: dict | None = None
    #: The example's ``[discovery]`` (a plain dict; ``autophys.discovery.bench``), when it has one.
    discovery: dict | None = None


@dataclass
class Evaluator:
    """Ground truth and held-out test data. Never handed to an agent."""

    case: str
    truth: dict[str, float]
    test: list[Observation]
    combos: dict[str, dict[str, float]]
    expected_non_identified: set[str]
    note: str = ""

    def combo_value(self, params: Mapping[str, float], combo: str) -> float:
        return float(np.prod([params[p] ** e for p, e in self.combos[combo].items()]))

    def relative_errors(self, estimate: Mapping[str, float]) -> dict[str, float]:
        """Relative error of each identifiable combination."""
        return {
            c: abs(self.combo_value(estimate, c) / self.combo_value(self.truth, c) - 1.0) for c in self.combos
        }

    def test_rmse(self, sim: Simulator, estimate: Mapping[str, float]) -> float:
        """RMSE against the noisy held-out test observations (≈ sigma for a perfect model)."""
        sq, n = 0.0, 0
        for i, obs in enumerate(self.test):
            pred = sim({k: estimate[k] for k in sim.params}, obs.settings, count=False)
            for ch, y in obs.y.items():
                m = np.isfinite(y)
                f = aligned_prediction(pred, obs, ch, describe_observation(obs, i, len(self.test)))
                sq += float(np.sum((y[m] - f[m]) ** 2))
                n += int(m.sum())
        return float(np.sqrt(sq / max(n, 1)))

    def diagnosis_correct(self, non_identified: set[str]) -> bool:
        return set(non_identified) == set(self.expected_non_identified)

    def reveal(self, investigation):
        """Harness-only publication, after outcome; never called by the agent.

        Delta method: g_j = exponent_j for log parameters, otherwise
        exponent_j * parameter_scale_j / estimate_j. With final sensitivity
        J=U diag(s) V^T, sigma_ratio=abs(estimate/truth)*sqrt(sum((V_i.g/s_i)^2)).
        A structural direction with |V_i.g| > 1e-8, missing/stale analysis,
        missing fit or nonfinite uncertainty yields null. Known measurement
        sigma (including the analysis noise scale), no residual rescaling.
        """
        out = investigation.outcome
        if out is None:
            raise ValueError("reveal requires an outcome")
        estimate = dict(out.estimate)
        quantities = []
        report = (investigation.sens if investigation.fit_model == investigation.model
                  and investigation._sensitivity_at_estimate() else None)
        for name, powers in self.combos.items():
            if not all(p in estimate for p in powers):
                continue
            truth = self.combo_value(self.truth, name)
            value = self.combo_value(estimate, name)
            ratio = value / truth
            sigma = None
            if report is not None and investigation.fit is not None:
                gradient = {}
                for p in report.params:
                    spec = investigation.sim.params[p]
                    exponent = powers.get(p, 0.0)
                    gradient[p] = (0.0 if exponent == 0 else exponent if spec.log else
                                   exponent * spec.scale / estimate[p] if estimate[p] else float("nan"))
                variance = 0.0
                for direction in report.directions:
                    projection = sum(gradient[p] * direction.vector[p] for p in report.params)
                    if (direction.kind == "structural" and abs(projection) > 1e-8
                            or direction.singular_value <= 0 and abs(projection) > 1e-8):
                        variance = float("nan")
                        break
                    if direction.singular_value > 0:
                        variance += (projection / direction.singular_value) ** 2
                candidate = abs(ratio) * float(np.sqrt(variance))
                if np.isfinite(candidate):
                    sigma = candidate
            quantities.append({"name": name, "truth": truth, "estimate": value,
                               "ratio": ratio, "sigma_ratio": sigma,
                               "within": abs(ratio - 1.0) <= 0.10,
                               "identifiable": name not in self.expected_non_identified})
        return investigation.store.append(investigation.id, "reveal", {
            "source": "synthetic", "tolerance": 0.10, "truth": dict(self.truth),
            "estimate": estimate, "quantities": quantities,
            "fit_id": investigation.fit_id if investigation.fit is not None else None})

    def save(self, path: str | Path) -> None:
        Path(path).write_text(
            json.dumps(
                {
                    "case": self.case,
                    "truth": self.truth,
                    "combos": self.combos,
                    "expected_non_identified": sorted(self.expected_non_identified),
                    "test": [o.to_dict() for o in self.test],
                    "note": self.note,
                }
            )
        )

    @classmethod
    def load(cls, path: str | Path) -> "Evaluator":
        d = json.loads(Path(path).read_text())
        return cls(
            case=d["case"],
            truth=d["truth"],
            test=[Observation.from_dict(o) for o in d["test"]],
            combos=d["combos"],
            expected_non_identified=set(d["expected_non_identified"]),
            note=d.get("note", ""),
        )


# --------------------------------------------------------------------------
# Case catalogue


OSC_TRUTH = {"m": 2.0, "c": 0.8, "k": 15.0}
THERMAL_TRUTH = {"C": 500.0, "R": 2.0}


def _build(
    name: str,
    sim: Simulator,
    truth: dict,
    noise: NoiseModel,
    seed: int,
    train: list,
    validation: list,
    test: list,
    max_experiments: int,
    combos: dict,
    expected: set,
    note: str,
    truth_sim: Simulator | None = None,
) -> tuple[CaseView, Evaluator]:
    """``truth_sim`` generates the data when the hidden system is not the model the view is told (a discovery
    case); by default the view's own simulator does."""
    gen = sim if truth_sim is None else truth_sim
    rng = np.random.default_rng([seed, 1])
    ds = Dataset()
    for e in train:
        ds.add(observe(gen, truth, e, noise, rng, split="train", name=e if isinstance(e, str) else None))
    for e in validation:
        ds.add(observe(gen, truth, e, noise, rng, split="validation", name=e if isinstance(e, str) else e["name"]))
    test_rng = np.random.default_rng([seed, 2])
    test_obs = [observe(gen, truth, e, NoiseModel(noise.sigma), test_rng, split="test", name=e["name"]) for e in test]
    runner = SyntheticRunner(gen, truth, noise, seed=seed * 7919 + 3)
    view = CaseView(name, sim, ds, runner, max_experiments)
    ev = Evaluator(name, dict(truth), test_obs, combos, expected, note)
    return view, ev


def _declared(example: str, case: str, seed: int, **overrides):
    """A declared built-in case (``examples/<example>.backtest``) with the helpers' changes."""
    from .backtest import Backtest

    b = Backtest.builtin(example)
    return b.build(b.case(case), seed, **overrides)


def oscillator_case(seed: int = 0, *, max_experiments: int = 2, bias: float = 0.0, missing: float = 0.0):
    """Free-response oscillator; the forced experiments must be requested.

    ``examples/oscillator.backtest``: ``free-only`` when ``max_experiments`` is 0, else ``full``.
    """
    return _declared("oscillator", "free-only" if max_experiments == 0 else "full", seed,
                     max_experiments=max_experiments, bias={"x": bias} if bias else None, missing=missing)


def thermal_case(seed: int = 0, *, max_experiments: int = 2, bias: float = 0.0, missing: float = 0.0):
    """A short heating step pins down C but barely R; a longer experiment fixes R.

    ``examples/thermal.backtest``: ``short-only`` when ``max_experiments`` is 0, else ``full``.
    """
    return _declared("thermal", "short-only" if max_experiments == 0 else "full", seed,
                     max_experiments=max_experiments, bias={"T": bias} if bias else None, missing=missing)


BATTERY_TRUTH = {"R0": 0.025, "R1": 0.045, "C1": 1600.0}


def battery_case(seed: int = 0, *, max_experiments: int = 2, bias: float = 0.0):
    """A short pulse measures the ohmic drop and initial polarization slope.

    ``bias`` adds a constant voltage-sensor offset (V) to every measurement.
    ``examples/battery.backtest``: ``short-only`` when ``max_experiments`` is 0,
    else ``biased`` with a bias, else ``full``.
    """
    case = "short-only" if max_experiments == 0 else "biased" if bias else "full"
    return _declared("battery", case, seed, max_experiments=max_experiments, bias={"v": bias} if bias else None)


def _factory(case_id: str, drawn: bool = False):
    def make(seed: int):
        from .backtest import resolve_case

        b, name = resolve_case(case_id)
        return b.build(b.case(name), seed, drawn=drawn)
    return make


def _catalogue():
    from .backtest import planted, suite

    return {c: _factory(c) for c in suite()}, {c: _factory(c) for c in planted()}


# The benchmark suite (``examples/*.backtest`` cases in the default suite), and
# the planted cases with a known strategy fix, used to check that the research
# loop finds it (``battery-biased``: the voltage sensor reads 10 mV high).
CASES, PLANTED_CASES = _catalogue()


def case(name: str):
    """A case factory by stable id (``battery``) or reference (``battery#full``, ``./x.backtest#c``)."""
    if name in CASES:
        return CASES[name]
    if name in PLANTED_CASES:
        return PLANTED_CASES[name]
    from .backtest import resolve_case

    try:
        resolve_case(name)
    except (KeyError, ValueError, OSError) as e:
        raise KeyError(f"unknown case {name!r}: {e}") from None
    return _factory(name)


_case_factory = case  # run_case's argument is named ``case``


# --------------------------------------------------------------------------
# Running a case (formerly autophys.bench; the CLI's `autophys bench` is Rust)

DEFAULT_POLICIES = ("scripted", "fake-reasoner")


def reason_policy(*, model_spec=None, playbook=None, replay=None, record=None):
    import os
    from .agent import ReasonLanePolicy
    from .reasoner import ReasonerError, reasoner_for
    if not (replay or os.environ.get("AUTOPHYS_REASON_REPLAY")) and os.environ.get("AUTOPHYS_ALLOW_LIVE_REASON") != "1":
        raise ReasonerError("reason benchmark requires --replay for offline use; live calls spend money and require AUTOPHYS_ALLOW_LIVE_REASON=1")
    if model_spec is None:
        raise ReasonerError("reason benchmark requires --model")
    policy = ReasonLanePolicy(reasoner_for(model_spec, replay=replay, record=record),
                              model_spec=model_spec, playbook=playbook)
    policy.name = "reason"
    return policy


def _scripted():
    from .agent import ScriptedPolicy
    return ScriptedPolicy()


def _fake_reasoner():
    from .agent import ReasonLanePolicy
    from .heuristic import heuristic_responder
    from .reasoner import FakeReasoner
    return ReasonLanePolicy(FakeReasoner(heuristic_responder))


class DiscoveryScriptedPolicy:
    """No-LLM discovery baseline: a fixed plan over the discovery actions, read from the facts.

    With ``facts["discovery"]`` present: inspect_data -> optimize_parameters -> score_hypotheses, then

    * **data first**, when the root is not cleanly ``scored`` (underdetermined or inadequate) and two
      experiments remain: rank_discriminating -> request_experiment -> optimize_parameters ->
      score_hypotheses, so structures are judged on more than the case's opening run;
    * the root passed its adequacy check: :class:`~autophys.agent.ScriptedPolicy`'s calibration sequence
      from there (sensitivity -> rank -> request -> refit -> validate -> stop), claiming no structure;
    * otherwise: recall (one query naming the root and its misfit; OQ-10, so the memory seam is exercised:
      ``null_memory`` answers with no notes, a seeded retrieval memory with up to three) ->
      propose_model(k=4) -> score_hypotheses -> adopt the highest-belief ``scored`` child ->
      optimize_parameters -> rank_discriminating -> request_experiment (fresh data for the claim) ->
      test_claim(adopted) -> optimize_parameters -> validate_predictions -> stop(validated, structure=adopted).
      When no child is adoptable and the data-first block has not run, it runs then and adoption is retried.

    k = 4 takes every production (change_exponent, add_offset, add_term, add_state). test_claim precedes the
    refit on purpose: fitting records the train split as exposure for the working structure (harness rule
    3), which would leave no fresh observation to test on. Requests take the designer's top candidate, else
    the first unused catalogue entry. Every step is attempted once whatever its result (a refused action is
    not retried); a plan that cannot reach its claim stops ``inconclusive``, as does any decision with one
    step left, so the run never loops into ``budget_exhausted``. Rule 9 still judges the claim: under
    ``null_claim`` the adopted node is never supported and the validated stop is demoted, as expected.

    Without ``facts["discovery"]`` (the ``bare`` arm, or any project with discovery disabled) every decision
    is ``ScriptedPolicy``'s. The switch reads the facts, never the configuration, so the policy is the same
    object in every arm. One instance serves one investigation.
    """

    name = "discovery-scripted"
    #: Refinements requested from the proposer: every production of the formula grammar.
    k = 4

    def __init__(self) -> None:
        from .agent import ScriptedPolicy

        self.calibration = ScriptedPolicy()
        self.done: list[str] = []
        self.branch: str | None = None  # "adequate" | "discover", fixed once the root's scores are final
        self.adopted: str | None = None

    def decide(self, f: dict):
        from .agent import render_facts

        return self._choose(f), {"evidence_text": render_facts(f), "raw_output": None}

    # --- plan ---------------------------------------------------------------
    def _choose(self, f: dict):
        from .agent import Decision

        d = f.get("discovery")
        if not d:
            return self.calibration._choose(f)

        def dec(label: str, action: str, args: dict, why: str):
            self.done.append(label)
            return Decision(why, [f"plan step {label}"], action, args, why)

        def stop(status: str, why: str, structure: str | None = None):
            args = {"status": status, "summary": f"discovery-scripted: {why}"}
            if structure is not None:
                args["structure"] = structure
            self.done.append("stop")
            return Decision(why, [f"plan step stop ({status})"], "stop", args, "none")

        def can_request(n: int = 1) -> bool:
            return bool(f["catalog"]) and f["budget"]["experiments_left"] >= n

        def data_block():
            """rank -> request -> refit -> rescore, each once; ``None`` when the block is done or skipped."""
            if "data" not in self.done:
                if not can_request(2):
                    return None
                self.done.append("data")
            for label, action, why in (("rank_a", "rank_discriminating", "which experiment informs the structures"),
                                       ("request_a", "request_experiment", "more data before judging structures"),
                                       ("fit_a", "optimize_parameters", "refit on the new train data"),
                                       ("score_a", "score_hypotheses", "rescore the live structures")):
                if label not in self.done:
                    if label == "request_a":
                        return dec(label, action, {"experiment": self.experiment(f, d)}, why)
                    return dec(label, action, {}, why)
            return None

        if f["budget"]["steps_left"] <= 1:
            return stop("inconclusive", "one step left before the plan finished")
        for label, action, why in (("inspect", "inspect_data", "look at the data before fitting"),
                                   ("fit0", "optimize_parameters", "calibrate the root structure"),
                                   ("score0", "score_hypotheses", "evidence and adequacy of the root")):
            if label not in self.done:
                return dec(label, action, {}, why)
        if self.branch is None:
            if self._incumbent_status(d) != "scored":
                step = data_block()
                if step is not None:
                    return step
            self.branch = "adequate" if self._incumbent_adequate(d) else "discover"
        if self.branch == "adequate":
            return self.calibration._choose(f)
        if "recall" not in self.done:
            return dec("recall", "recall", {"query": f"{d['incumbent']['name']} inadequate misfit refinement "
                                                      "offset lag term exponent supported"},
                       "notes from earlier investigations before refining")
        if "propose" not in self.done:
            return dec("propose", "propose_model", {"k": self.k}, "the root failed adequacy: refine it")
        if "score1" not in self.done:
            return dec("score1", "score_hypotheses", {}, "score the refinements")
        if "adopt" not in self.done:
            if "data" in self.done and "score_a" not in self.done:  # finish a started block before choosing
                step = data_block()
                if step is not None:
                    return step
            child = self.best_child(d)
            if child is None:  # nothing adoptable: the data-first block if it has not run, then look again
                step = data_block()
                return step if step is not None else stop("inconclusive", "no scored refinement to adopt")
            self.adopted = child
            return dec("adopt", "adopt", {"node_id": child}, "adopt the highest-belief scored refinement")
        if not d["incumbent"]["adopted"]:
            return stop("inconclusive", f"adopting {self.adopted} was refused")
        incumbent = d["incumbent"]["id"]
        if "fit1" not in self.done:
            return dec("fit1", "optimize_parameters", {}, "calibrate the adopted structure")
        if "rank_b" not in self.done and can_request():
            return dec("rank_b", "rank_discriminating", {}, "find the experiment that separates the structures")
        if "request_b" not in self.done and can_request():
            return dec("request_b", "request_experiment", {"experiment": self.experiment(f, d)},
                       "fresh data for the claim test")
        if "test" not in self.done:
            return dec("test", "test_claim", {"node_id": incumbent}, "test the adopted structure on fresh data")
        if "fit2" not in self.done:
            return dec("fit2", "optimize_parameters", {}, "refit on all train data after the claim test")
        if "validate" not in self.done:
            return dec("validate", "validate_predictions", {}, "the adopted structure predicts the validation split")
        return stop("validated", "claim the adopted structure", structure=incumbent)

    # --- reading the facts --------------------------------------------------
    @staticmethod
    def _incumbent_status(d: dict) -> str | None:
        inc = d["incumbent"]["id"]
        return next((n["status"] for n in d["nodes"] if n["id"] == inc), None)

    @staticmethod
    def _incumbent_adequate(d: dict) -> bool:
        """The working structure's adequacy verdict; no verdict (scoring or adequacy failed) is not a pass."""
        inc = d["incumbent"]["id"]
        node = next((n for n in d["nodes"] if n["id"] == inc), None)
        return bool(node is not None and node.get("adequacy_passed") is True)

    @staticmethod
    def best_child(d: dict) -> str | None:
        """The live ``scored`` refinement with the highest belief (ties: lower chi2/N, then id).

        Only ``scored`` nodes can be adopted (``types.TRANSITIONS``); inadequate and underdetermined
        refinements are skipped rather than refused.
        """
        rows = [n for n in d["nodes"] if n.get("parent") is not None and n["status"] == "scored"]
        if not rows:
            return None

        def key(n):
            chi2 = n.get("chi2_per_n")
            return (-float(n.get("belief") or 0.0), float("inf") if chi2 is None else float(chi2), n["id"])

        return min(rows, key=key)["id"]

    @staticmethod
    def experiment(f: dict, d: dict) -> str:
        """The designer's top candidate when it is still in the catalogue, else the first unused entry.

        The catalogue in the facts carries no costs; with equal (absent) costs the cheapest unused entry
        is the first one in catalogue order that no observation was named after.
        """
        catalog = list(f["catalog"])
        for row in d.get("design") or []:
            if row.get("candidate") in catalog:
                return row["candidate"]
        used = {o["experiment"] for o in f["measurements"]["observations"]}
        unused = [c for c in catalog if c not in used]
        return (unused or catalog)[0]


def _discovery_scripted():
    return DiscoveryScriptedPolicy()


def _discovery_fake_reasoner():
    """``discovery-scripted``'s plan through the reason lane: a FakeReasoner reading only the rendered text."""
    from .agent import ReasonLanePolicy
    from .heuristic import DiscoveryHeuristicResponder
    from .reasoner import FakeReasoner
    policy = ReasonLanePolicy(FakeReasoner(DiscoveryHeuristicResponder()))
    policy.name = "discovery-fake-reasoner"
    return policy


POLICIES: dict[str, Callable[..., object]] = {
    "reason": reason_policy,
    "scripted": _scripted,
    "fake-reasoner": _fake_reasoner,
    "discovery-scripted": _discovery_scripted,
    "discovery-fake-reasoner": _discovery_fake_reasoner,
}


def case_project(view):
    """The project a benchmark investigation of ``view`` runs under."""
    from .project import Budgets, Project
    return Project(name=view.name, simulator=view.simulator, catalog=view.catalog,
                   budgets=Budgets(max_experiments=view.max_experiments, max_test_hours=view.max_test_hours))


@dataclass
class BenchRow:
    case: str
    policy: str
    seed: int
    status: str
    max_rel_error: float
    rel_errors: dict
    test_rmse: float
    simulations: int
    wall_s: float
    experiments: int
    steps: int
    non_identified: list
    diagnosis_correct: bool
    requested: list
    test_hours: float = 0.0
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None
    #: The case's canonical reference (``builtin:battery#full``).
    example: str | None = None


def estimate_eligible(*, estimate_current: bool | None = None, stale_estimate: bool = False) -> bool:
    """Whether an estimate belongs to the selected structure (OQ-8)."""
    return estimate_current is not False and not stale_estimate


def _reference_of(case_id: str) -> str | None:
    from .backtest import reference_of

    return reference_of(case_id)


def apply_arm(project, view, arm: str, arm_settings=None, arms=None, *, config=None) -> dict:
    """Set ``project.discovery`` from the resolved run configuration or the case's ``[discovery]``.

    ``bare`` (discovery disabled) leaves the existing action set: ``project.discovery`` is ``None``. Any
    other arm needs lane E's ``DiscoveryConfig``; until it exists this raises ``ToolError``.
    """
    from .agent import ToolError
    from .discovery.bench import BenchEnvironment

    if config is None:
        config = BenchEnvironment.arm_config(arm, {**(view.discovery or {}), **dict(arm_settings or {})}
                                             if view.discovery is not None else None, arms)
    if not config["enabled"]:
        project.discovery = None
        return config
    try:
        from .discovery.config import DiscoveryConfig
    except ImportError:
        raise ToolError("discovery config not available yet") from None
    project.discovery = DiscoveryConfig.from_dict(config)  # accepts the bench's key names and implementation ids
    return config


def run_case(case: str, policy: str, seed: int, store=None, *, arm: str | None = None, arm_settings=None,
             reasoner_wrapper=None, discovery_arms=None, arm_config=None, **reason_options) -> BenchRow:
    """One benchmark run: ``policy`` on synthetic ``case`` with ``seed``, scored by its evaluator.

    The ``autophys bench`` command runs the same investigation in Rust; ``autophys
    train eval`` (``train/sft/eval_heldout.py``) calls this function.

    Bench hooks (``autophys.discovery.bench``): ``arm`` applies that arm's configuration to the project
    (:func:`apply_arm`). The bench supplies the resolved ``arm_config``. Direct callers can supply
    ``arm_settings`` and ``discovery_arms`` to resolve an arm over the case. ``reasoner_wrapper`` wraps
    the policy's reasoner so the bench can record and meter it.
    """
    import time
    from .agent import Investigation, ReasonLanePolicy
    from .heuristic import heuristic_responder
    from .reasoner import FakeReasoner
    from .store import MemoryStore
    from .usage import usage_total
    workbook_path = reason_options.pop("workbook_path", None)
    if workbook_path:
        from .workbook import WorkbookStore
        with WorkbookStore(workbook_path) as workbook:
            return run_case(case, policy, seed, store=workbook, arm=arm, arm_settings=arm_settings,
                            reasoner_wrapper=reasoner_wrapper, discovery_arms=discovery_arms,
                            arm_config=arm_config, **reason_options)
    render_images = reason_options.pop("render_images", False)
    truth = reason_options.pop("truth", "fixed")
    if truth not in ("fixed", "drawn"):
        raise ValueError("truth is fixed or drawn")
    _case_factory(case)  # an unknown case raises KeyError here
    view, evaluator = _factory(case, drawn=truth == "drawn")(seed)
    initial_train = sum(1 for o in view.dataset if o.split == "train")
    project = case_project(view)
    if arm is not None:
        config = apply_arm(project, view, arm, arm_settings, discovery_arms, config=arm_config)
        budgets = project.budgets
        limits = config["limits"]
        steps, simulations, hours = (limits[k] for k in ("steps", "simulations", "experiment_hours"))
        project.budgets = replace(
            budgets,
            max_steps=budgets.max_steps if steps is None else min(budgets.max_steps, int(steps)),
            max_simulations=budgets.max_simulations if simulations is None else min(budgets.max_simulations, int(simulations)),
            max_test_hours=budgets.max_test_hours if hours is None else (
                hours if budgets.max_test_hours is None else min(budgets.max_test_hours, hours)),
        )
    if policy == "reason":
        selected_policy = POLICIES[policy](**reason_options)
    elif policy == "fake-reasoner" and reason_options.get("playbook"):
        selected_policy = ReasonLanePolicy(FakeReasoner(heuristic_responder), playbook=reason_options["playbook"])
    else:
        selected_policy = POLICIES[policy]()
    selected_policy.render_images = render_images
    if reasoner_wrapper is not None and getattr(selected_policy, "reasoner", None) is not None:
        selected_policy.reasoner = reasoner_wrapper(selected_policy.reasoner)
    inv = Investigation(project, view.dataset, view.runner, policy=selected_policy, store=store or MemoryStore(), seed=seed,
                        title=f"bench {case} seed {seed}")
    t0 = time.perf_counter()
    out = inv.run()
    wall = time.perf_counter() - t0
    if evaluator.truth:
        evaluator.reveal(inv)
    eligible = estimate_eligible(estimate_current=out.estimate_current)
    est = out.estimate if eligible else {}
    predictions_at = inv.working_estimate() if eligible else None
    rel = evaluator.relative_errors(est) if est else {}
    physical = set(view.simulator.param_names)
    non_ids = sorted(set(out.non_identified) & physical)
    requested = [o.experiment for o in view.dataset if o.split == "train"][initial_train:]
    usage = usage_total(r.payload for r in inv.store.records(inv.id, "step"))
    return BenchRow(
        case=case, policy=policy, seed=seed, status=out.status, test_hours=inv.test_hours_used,
        max_rel_error=max(rel.values()) if rel else float("nan"), rel_errors=rel,
        test_rmse=evaluator.test_rmse(inv.sim, predictions_at) if predictions_at is not None else float("nan"),
        simulations=out.simulations, wall_s=wall, experiments=out.experiments, steps=out.steps,
        non_identified=non_ids, diagnosis_correct=evaluator.diagnosis_correct(set(non_ids)), requested=requested,
        **{**usage, "cost_usd": usage["cost_usd"] if usage["calls"] else None},
        example=_reference_of(case),
    )
