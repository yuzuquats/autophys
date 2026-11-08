"""A bench meter that runs out inside the reasoner ends the investigation ``budget_exhausted`` (improvements #24)."""

from __future__ import annotations

import numpy as np

from autophys.agent import Investigation, ReasonLanePolicy
from autophys.data import Dataset
from autophys.discovery.bench import MeteredReasoner
from autophys.discovery.budget import Ledger
from autophys.discovery.config import DiscoveryConfig
from autophys.models import thermal_rc
from autophys.project import Budgets, Project
from autophys.reasoner import FakeReasoner
from autophys.store import MemoryStore
from autophys.synthetic import NoiseModel, SyntheticRunner, observe

TRUTH = {"C": 500.0, "R": 2.0}


def _case():
    noise = NoiseModel({"T": 0.05})
    rng = np.random.default_rng([3, 1])
    ds = Dataset()
    ds.add(observe(thermal_rc, TRUTH, "step_long", noise, rng, split="train", name="step_long"))
    runner = SyntheticRunner(thermal_rc, TRUTH, noise, seed=11)
    project = Project(name="thermal", simulator=thermal_rc, initial={"C": 300.0, "R": 1.0},
                      budgets=Budgets(max_experiments=1, max_steps=8),
                      discovery=DiscoveryConfig(graph="recorded", score_starts=1, max_children=4))
    return project, ds, runner


def _decision(action: str) -> str:
    return ('{"hypothesis": "h", "evidence": [], "action": "%s", "arguments": {}, "expected_information": "x"}'
            % action)


def test_token_meter_exhaustion_finishes_budget_exhausted():
    project, ds, runner = _case()
    ledger = Ledger({"tokens": 50.0})  # the fake meters len(prompt) // 4 tokens: the first call already exceeds this
    reasoner = MeteredReasoner(FakeReasoner(lambda messages: _decision("optimize_parameters")), ledger)
    store = MemoryStore()
    inv = Investigation(project, ds, runner, policy=ReasonLanePolicy(reasoner), store=store, seed=0)
    out = inv.run()
    assert out.status == "budget_exhausted"
    assert any("tokens" in r for r in out.reasons), out.reasons
    steps = store.records(out.investigation, "step")
    assert len(steps) == 1 and steps[0].payload["valid"] is False
    assert steps[0].payload["error"].startswith("BudgetExhausted")
    assert store.records(out.investigation, "outcome")[-1].payload["status"] == "budget_exhausted"


def test_policy_tokens_survive_interruption_before_the_step(monkeypatch):
    import pytest

    from autophys.store import StoreError

    project, ds, runner = _case()
    reasoner = FakeReasoner(lambda _: _decision("optimize_parameters"))
    store = MemoryStore()
    policy = ReasonLanePolicy(reasoner)
    inv = Investigation(project, ds, runner, policy=policy, store=store, seed=0)
    append = store.append

    def interrupt(inv_id, kind, *args, **kwargs):
        if kind == "step":
            raise StoreError("step write interrupted")
        return append(inv_id, kind, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(store, "append", interrupt)
        with pytest.raises(StoreError, match="interrupted"):
            inv.run()
    again = Investigation.resume(project, store, inv.id, policy=policy)
    assert len(reasoner.calls) == 1
    expected = sum(len(str(m["content"])) // 4 for m in reasoner.calls[0]["messages"])
    assert again.discovery.budget.spent("tokens") == expected > 0
