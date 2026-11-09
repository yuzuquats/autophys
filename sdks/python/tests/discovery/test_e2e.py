"""End to end: a fake reasoner drives ``Investigation`` through the discovery actions.

Thermal RC with a hidden 1 K sensor offset: the root structure (no offset) is
inadequate, the grammar proposes refinements, the offset refinement is scored,
adopted, tested on a fresh requested experiment and supported, and the stop with
``structure`` stands. The twin without an offset runs the same script: the
offset refinement is never supported, so rule 9 demotes the stop to
inconclusive. Both run on a MemoryStore and a WorkbookStore, and resuming from
the records reproduces the discovery facts.
"""

from __future__ import annotations

import re

import numpy as np
import pytest

from autophys.agent import Decision, Investigation, ReasonLanePolicy
from autophys.data import Dataset
from autophys.discovery.config import DiscoveryConfig
from autophys.models import thermal_rc
from autophys.project import Budgets, Project
from autophys.reasoner import FakeReasoner
from autophys.store import MemoryStore
from autophys.synthetic import NoiseModel, SyntheticRunner, observe
from autophys.workbook import WorkbookStore

TRUTH = {"C": 500.0, "R": 2.0}
#: k = 3 takes change_exponent, add_offset and add_term: the fourth production (add_state) can drive the
#: solver stiff during its fit (tens of seconds per score), which the 60 s test budget cannot afford.
SIGMA = 0.05

_NODE = re.compile(r"^  node (\w+) (\S+) status=(\w+) .* chi2/N=(\S+) children=", re.M)
_INCUMBENT = re.compile(r"^INCUMBENT: (\w+) ", re.M)


def case(offset: float, seed: int = 3):
    noise = NoiseModel({"T": SIGMA}, bias={"T": offset} if offset else {})
    rng = np.random.default_rng([seed, 1])
    ds = Dataset()
    ds.add(observe(thermal_rc, TRUTH, "step_long", noise, rng, split="train", name="step_long"))
    ds.add(observe(thermal_rc, TRUTH, "sine_slow", noise, rng, split="validation", name="sine_slow"))
    runner = SyntheticRunner(thermal_rc, TRUTH, noise, seed=seed * 7919 + 3)
    project = Project(name="thermal discovery", simulator=thermal_rc, initial={"C": 300.0, "R": 1.0},
                      budgets=Budgets(max_experiments=2, max_steps=20),
                      discovery=DiscoveryConfig(graph="recorded", score_starts=1, max_children=4))
    return project, ds, runner


def _nodes(text: str) -> list[tuple[str, str, str, float]]:
    out = []
    for nid, name, status, chi2 in _NODE.findall(text):
        out.append((nid, name, status, float(chi2) if chi2 not in ("n/a", "None", "-") else float("inf")))
    return out


def decision(action: str, args: dict, why: str = "script") -> dict:
    return {"hypothesis": why, "evidence": [], "action": action, "arguments": args, "expected_information": why}


class Script:
    """The fake reasoner's replies: a fixed plan whose node ids are read from the rendered facts."""

    def __init__(self) -> None:
        self.n = 0

    def __call__(self, messages: list[dict]) -> dict:
        text = messages[-1]["content"]
        incumbent = _INCUMBENT.search(text).group(1)
        self.n += 1
        plan = [
            lambda: decision("score_hypotheses", {}),
            lambda: decision("propose_model", {"k": 3}),  # see K below
            lambda: decision("score_hypotheses", {}),
            lambda: decision("adopt", {"node_id": self.best_child(text, incumbent)}),
            lambda: decision("optimize_parameters", {}),
            lambda: decision("request_experiment", {"experiment": "pulse"}),
            lambda: decision("test_claim", {"node_id": incumbent}),
            lambda: decision("optimize_parameters", {}),
            lambda: decision("validate_predictions", {}),
            lambda: decision("stop", {"status": "validated", "structure": incumbent, "summary": "done"}),
        ]
        return plan[min(self.n, len(plan)) - 1]()

    @staticmethod
    def best_child(text: str, incumbent: str) -> str:
        scored = [n for n in _nodes(text) if n[0] != incumbent and n[2] in ("scored", "underdetermined")]
        return min(scored, key=lambda n: n[3])[0]


def policy() -> ReasonLanePolicy:
    return ReasonLanePolicy(FakeReasoner(Script()))


def actions(store, inv) -> list[str]:
    return [r.payload["decision"]["action"] for r in store.records(inv, "step")]


@pytest.fixture(params=["memory", "workbook"])
def store(request, tmp_path):
    if request.param == "memory":
        yield MemoryStore()
    else:
        with WorkbookStore(tmp_path / "wb.sqlite") as wb:
            yield wb


def comparable(facts: dict) -> dict:
    """What resume must reproduce: the discovery section, the model, the budget and measurements."""
    return {k: facts[k] for k in ("discovery", "model", "budget", "measurements")}


def test_offset_is_discovered_supported_and_claimed(store):
    project, ds, runner = case(offset=1.0)
    inv = Investigation(project, ds, runner, policy=policy(), store=store, seed=0)
    out = inv.run()
    assert actions(store, out.investigation) == [
        "score_hypotheses", "propose_model", "score_hypotheses", "adopt", "optimize_parameters",
        "request_experiment", "test_claim", "optimize_parameters", "validate_predictions", "stop"]
    facts = inv.facts()["discovery"]
    adopted = facts["incumbent"]
    assert adopted["adopted"] and any(p.startswith("off") for p in inv.sim.param_names)
    assert out.status == "validated", out.reasons
    assert out.structure == adopted["id"]
    assert not [r for r in out.reasons if r.startswith("rule 9")]
    assert out.structures_tried == facts["structures"] == 4
    assert out.alpha_spent and 0 < out.alpha_spent <= project.discovery.alpha
    assert out.censored_proposals == 0
    d = out.to_dict()
    assert {"structure", "structures_tried", "alpha_spent", "censored_proposals", "estimate_structure",
            "estimate_current"} <= set(d)
    assert out.estimate_structure == adopted["id"] and out.estimate_current is True  # refit after adopt
    offset = next(v for k, v in out.estimate.items() if k.startswith("off"))
    assert abs(offset - 1.0) < 0.1
    node = next(n for n in facts["nodes"] if n["id"] == adopted["id"])
    assert node["status"] == "supported" and node["adequacy_passed"]
    # every step carries the harness trace; the steps and simulations meters add up
    steps = store.records(out.investigation, "step")
    assert all("discovery" in s.payload for s in steps)
    assert facts["budget"]["steps"]["spent"] == len(steps)
    assert facts["budget"]["simulations"]["spent"] == sum(s.payload.get("simulations", 0) for s in steps)
    # resume rebuilds the graph, the claim registrations and the incumbent
    again = Investigation.resume(project, store, out.investigation, policy=policy())
    assert comparable(again.facts()) == comparable(inv.facts())
    assert again.model == inv.model
    assert again.outcome is not None and again.outcome.structure == out.structure


def test_no_offset_twin_is_inconclusive_by_rule_9(store):
    project, ds, runner = case(offset=0.0)
    inv = Investigation(project, ds, runner, policy=policy(), store=store, seed=0)
    out = inv.run()
    assert out.status == "inconclusive"
    assert out.structure is None
    rule9 = [r for r in out.reasons if r.startswith("rule 9")]
    assert rule9 and any("not supported" in r for r in rule9), out.reasons
    again = Investigation.resume(project, store, out.investigation, policy=policy())
    assert comparable(again.facts()) == comparable(inv.facts())


def test_discovery_actions_refused_without_discovery():
    project, ds, runner = case(offset=0.0)
    project.discovery = None
    replies = iter([decision("score_hypotheses", {}),
                    decision("stop", {"status": "validated", "structure": "abcdef"})])
    inv = Investigation(project, ds, runner, policy=ReasonLanePolicy(FakeReasoner(lambda m: next(replies))),
                        store=MemoryStore())
    out = inv.run()
    step = inv.store.records(out.investigation, "step")[0].payload
    assert step["result"] == {"error": "discovery is not enabled for this project"}
    assert "discovery" not in step
    assert out.status == "inconclusive"
    assert "rule 9: structure: discovery is not enabled for this project" in out.reasons
    assert "structures_tried" not in out.to_dict()


def test_measurement_proposal_returns_awaiting_data(store):
    project, ds, runner = case(offset=1.0)
    replies = iter([decision("propose_measurement", {
        "channel": "Tcase", "expression": "0.5*T", "unit": "degC", "description": "case thermocouple",
        "settings": {"kind": "step", "power": 10.0, "duration": 600.0, "rate": 0.2}})])
    inv = Investigation(project, ds, runner, policy=ReasonLanePolicy(FakeReasoner(lambda m: next(replies))),
                        store=store)
    out = inv.run()
    assert out.status == "awaiting_data" and inv.pending_experiment == "measurement:Tcase"
    assert store.proposal_status(out.investigation, inv.pending)["status"] == "proposed"
    again = Investigation.resume(project, store, out.investigation, policy=policy())
    assert again.pending == inv.pending



def test_validated_stop_requires_fit_of_current_model(store):
    project, ds, runner = case(offset=0)
    inv = Investigation(project, ds, runner, policy=policy(), store=store)
    h = inv.discovery
    inv._dispatch(Decision("h", [], "score_hypotheses", {}, "i"))
    kids = inv._dispatch(Decision("h", [], "propose_model", {"k": 3}, "i"))["proposed"]
    inv._dispatch(Decision("h", [], "score_hypotheses", {}, "i"))
    offset = next(k["id"] for k in kids if k["production"] == "add_offset")
    replies = iter([decision("adopt", {"node_id": offset}), decision("optimize_parameters", {}),
                    decision("analyze_sensitivity", {}), decision("validate_predictions", {}),
                    decision("adopt", {"node_id": h.root_id}), decision("stop", {"status": "validated"})])
    inv.policy = ReasonLanePolicy(FakeReasoner(lambda _: next(replies)))
    out = inv.run()
    steps = store.records(inv.id, "step")
    assert steps[3].payload["result"]["passed"] is True
    assert steps[4].payload["result"]["adopted"] == h.root_id
    assert out.status == "inconclusive" and out.estimate_current is False
    assert out.reasons and not out.identified


def test_alpha_exhaustion_persists_no_claim_live_or_on_resume(store):
    project, ds, runner = case(offset=1)
    project.discovery = DiscoveryConfig(score_starts=1, limits={"alpha": 0.00001})
    inv = Investigation(project, ds, runner, policy=policy(), store=store)
    out = inv.run()
    assert out.status == "budget_exhausted" and out.alpha_spent == 0
    assert not [r for r in store.records(inv.id, "hypothesis") if r.payload["event"] == "claim_tested"]
    again = Investigation.resume(project, store, inv.id, policy=policy())
    for h in (inv.discovery, again.discovery):
        node = h.graph.node(h.working_id())
        assert not node.claims and not h.claim.supported(node, ())
        assert h.budget.spent("alpha") == 0
