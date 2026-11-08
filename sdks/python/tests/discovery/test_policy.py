"""Authorisation and escalation policies."""

from __future__ import annotations

import pytest

from autophys.discovery.policy import BudgetedOpenness, FixedOpenness, NeverEscalate, TriggeredEscalation
from autophys.discovery.types import AuthorizationPolicy, DiscoveryError, EscalationPolicy, Triggers

from ._fakes_lane_d import FakeBudget, FakeSnapshot

SNAP = FakeSnapshot([])


def quiet(**kw) -> Triggers:
    base = dict(adequacy_failed=False, steps_without_belief_change=0, budget_fraction_used=0.0, live_structures=1)
    return Triggers(**{**base, **kw})


@pytest.mark.parametrize("level, allowed", [
    (1, {"refit"}), (2, {"refit", "select"}), (3, {"refit", "select", "structure"}),
    (4, {"refit", "select", "structure", "measurement"}),
])
def test_fixed_openness_levels(level, allowed):
    policy = FixedOpenness(level)
    assert isinstance(policy, AuthorizationPolicy)
    for move in ("refit", "select", "structure", "measurement"):
        a = policy.admit("worker", move, {}, SNAP, FakeBudget())
        assert a.allowed == (move in allowed), (level, move)
        assert a.needs_approval == (move == "measurement")  # rule 7: always a human
        assert a.reason


def test_unknown_move_and_level_rejected():
    with pytest.raises(DiscoveryError):
        FixedOpenness(3).admit("worker", "teleport", {}, SNAP, FakeBudget())
    with pytest.raises(DiscoveryError):
        FixedOpenness(7)


def test_budgeted_openness():
    policy = BudgetedOpenness(structure_budget=3.0)
    assert isinstance(policy, AuthorizationPolicy)
    assert policy.admit("w", "refit", {}, SNAP, FakeBudget(spent={"openness": 99})).allowed
    assert policy.admit("w", "select", {}, SNAP, FakeBudget(spent={"openness": 99})).allowed
    assert policy.admit("w", "structure", {}, SNAP, FakeBudget(spent={"openness": 2.0})).allowed  # 2 + 1 <= 3
    a = policy.admit("w", "structure", {"openness": 1.5}, SNAP, FakeBudget(spent={"openness": 2.0}))
    assert not a.allowed and ">" in a.reason
    m = policy.admit("w", "measurement", {}, SNAP, FakeBudget())
    assert m.allowed and m.needs_approval


def test_never_escalate():
    p = NeverEscalate()
    assert isinstance(p, EscalationPolicy)
    assert p.tier(quiet(adequacy_failed=True, budget_fraction_used=1.0), "supervisor") == "worker"


@pytest.mark.parametrize("trigger", [dict(adequacy_failed=True), dict(steps_without_belief_change=3),
                                     dict(budget_fraction_used=0.8)])
def test_each_trigger_escalates(trigger):
    p = TriggeredEscalation(hysteresis_steps=3)
    assert isinstance(p, EscalationPolicy)
    assert p.tier(quiet(), "worker") == "worker"
    assert p.tier(quiet(**trigger), "worker") == "supervisor"
    assert p.fired(quiet(**trigger))


def test_below_threshold_does_not_escalate():
    p = TriggeredEscalation(hysteresis_steps=3)
    assert p.tier(quiet(steps_without_belief_change=2, budget_fraction_used=0.79), "worker") == "worker"


def test_hysteresis_holds_supervisor_for_n_calls():
    p = TriggeredEscalation(hysteresis_steps=3)
    tiers = [p.tier(quiet(adequacy_failed=True), "worker")]
    for _ in range(4):
        tiers.append(p.tier(quiet(), tiers[-1]))
    assert tiers == ["supervisor", "supervisor", "supervisor", "worker", "worker"]


def test_a_trigger_during_the_hold_restarts_it():
    p = TriggeredEscalation(hysteresis_steps=2)
    seq = [quiet(adequacy_failed=True), quiet(), quiet(budget_fraction_used=0.9), quiet(), quiet()]
    tiers, prev = [], "worker"
    for t in seq:
        prev = p.tier(t, prev)
        tiers.append(prev)
    assert tiers == ["supervisor", "supervisor", "supervisor", "supervisor", "worker"]
