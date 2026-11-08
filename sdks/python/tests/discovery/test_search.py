"""Search policies over fake snapshots: one test per rule."""

from __future__ import annotations

import pytest

from autophys.discovery.search import BestFirst, LinearHistory
from autophys.discovery.types import Adequacy, Belief, SearchPolicy

from ._fakes_lane_d import FakeBudget, FakeSnapshot, node

P = {"C": 1.0}


def ok(node_id: str) -> Adequacy:
    return Adequacy(node_id, True, 1.0, 0.5, "fake", ())


def beliefs(**mass: float) -> dict[str, Belief]:
    return {k: Belief(k, v) for k, v in mass.items()}


def test_protocol():
    assert isinstance(BestFirst(), SearchPolicy) and isinstance(LinearHistory(), SearchPolicy)


def test_stop_when_budget_spent_or_nothing_live():
    snap = FakeSnapshot([node("r", status="scored", params=P)])
    assert BestFirst().next(snap, {}, FakeBudget(1.0)).kind == "stop"
    dead = FakeSnapshot([node("r", status="retired", params=P)])
    step = BestFirst().next(dead, {}, FakeBudget())
    assert step.kind == "stop" and "live" in step.reason


def test_score_unscored_first_by_belief():
    snap = FakeSnapshot([node("r", status="scored", params=P), node("a", parent="r"), node("b", parent="r")])
    step = BestFirst().next(snap, beliefs(a=0.2, b=0.8), FakeBudget())
    assert (step.kind, step.node_id) == ("score", "b")
    # ties by id
    assert BestFirst().next(snap, {}, FakeBudget()).node_id == "a"


def test_beliefs_must_be_belief_values():
    snap = FakeSnapshot([node("r", status="scored", params=P)])
    with pytest.raises(TypeError):
        BestFirst().next(snap, {"r": 1.0}, FakeBudget())


def test_claim_only_with_a_fresh_data_hook():
    snap = FakeSnapshot([node("r", status="scored", params=P, adequacy=ok("r"))])
    assert BestFirst().next(snap, {}, FakeBudget()).kind == "expand"
    step = BestFirst(has_fresh=lambda nid: nid == "r").next(snap, {}, FakeBudget())
    assert (step.kind, step.node_id) == ("claim", "r")
    under = FakeSnapshot([node("r", status="underdetermined", params=P, adequacy=ok("r"))])
    assert BestFirst(has_fresh=lambda nid: True).next(under, {}, FakeBudget()).kind == "design"


def test_expand_highest_belief_including_inadequate():
    snap = FakeSnapshot([node("r", status="scored", params=P),
                         node("a", parent="r", status="inadequate", params=P),
                         node("b", parent="r", status="scored", params=P),
                         node("u", parent="r", status="underdetermined", params=P)])
    step = BestFirst(max_children=5).next(snap, beliefs(r=0.1, a=0.6, b=0.3, u=0.9), FakeBudget())
    assert (step.kind, step.node_id) == ("expand", "a")


def test_no_expand_past_max_children_or_with_unscored_children():
    full = FakeSnapshot([node("r", status="scored", params=P),
                         node("a", parent="r", status="scored", params=P),
                         node("b", parent="r", status="retired")])
    step = BestFirst(max_children=2).next(full, beliefs(r=0.9, a=0.1), FakeBudget())
    assert (step.kind, step.node_id) == ("expand", "a")  # r has 2 children: full


def test_design_when_everything_is_expanded_then_stop_without_change():
    snap = FakeSnapshot([node("r", status="scored", params=P),
                         node("a", parent="r", status="scored", params=P)])
    policy = BestFirst(max_children=1)
    assert policy.next(snap, {}, FakeBudget()).node_id == "a"  # a has no child yet
    snap.node("a").status = "supported"  # supported nodes are not expanded
    assert policy.next(snap, {}, FakeBudget()).kind == "design"
    step = policy.next(snap, {}, FakeBudget())
    assert step.kind == "stop" and "nothing changed" in step.reason


def test_expand_that_yields_nothing_moves_on():
    snap = FakeSnapshot([node("r", status="scored", params=P), node("s", status="scored", params=P)])
    policy = BestFirst()
    b = beliefs(r=0.7, s=0.3)
    assert policy.next(snap, b, FakeBudget()).node_id == "r"
    # the proposer produced no new child (graph unchanged): r is skipped, s is next
    assert policy.next(snap, b, FakeBudget()).node_id == "s"
    assert policy.next(snap, b, FakeBudget()).kind == "design"
    assert policy.next(snap, b, FakeBudget()).kind == "stop"
    # a change in the graph resets the memory
    snap._nodes["c"] = node("c", parent="r")
    assert policy.next(snap, b, FakeBudget()).kind == "score"


def test_linear_history_only_works_the_tip_and_never_branches():
    snap = FakeSnapshot([node("r", status="scored", params=P),
                         node("a", parent="r", status="scored", params=P),
                         node("b", parent="r", status="scored", params=P),
                         node("x", parent="b")])
    policy = LinearHistory()
    b = beliefs(r=0.1, a=0.2, b=0.7)
    assert [n.id for n in policy.lineage(snap, b)] == ["r", "b", "x"]
    step = policy.next(snap, b, FakeBudget())
    assert (step.kind, step.node_id) == ("score", "x")
    snap.node("x").evidence = node("x", params=P).evidence
    snap.node("x").status = "scored"
    step = policy.next(snap, b, FakeBudget())
    assert (step.kind, step.node_id) == ("expand", "x")
    # BestFirst on the same graph may branch elsewhere (r is under its max_children)
    assert BestFirst().next(snap, beliefs(r=0.9), FakeBudget()).node_id == "r"


def test_linear_history_designs_when_the_tip_has_a_retired_child():
    snap = FakeSnapshot([node("r", status="scored", params=P), node("a", parent="r", status="retired")])
    policy = LinearHistory()
    assert policy.next(snap, {}, FakeBudget()).kind == "design"
    assert policy.next(snap, {}, FakeBudget()).kind == "stop"
