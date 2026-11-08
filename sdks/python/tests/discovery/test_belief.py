"""Belief rules: masses within frozen sibling sets, order independence, no rich-get-richer."""

import dataclasses
import math

import pytest

from autophys.discovery.belief import PosteriorMass, UniformBelief
from autophys.discovery.types import BeliefRule, Evidence, ModelSpec, Node, Proposal

OBS = ("a:1", "b:2")


class Snapshot:
    """A minimal GraphSnapshot over a dict of nodes (the graph lane's classes are not imported)."""

    def __init__(self, nodes):
        self._nodes = {n.id: n for n in nodes}

    def node(self, node_id):
        return self._nodes[node_id]

    def nodes(self):
        return list(self._nodes.values())

    def children(self, node_id):
        return [n for n in self._nodes.values() if n.parent_id == node_id]

    def parent(self, node_id):
        p = self._nodes[node_id].parent_id
        return None if p is None else self._nodes[p]

    def live(self):
        return [n for n in self._nodes.values() if n.status not in ("retired", "refuted")]

    def root_ids(self):
        return [n.id for n in self._nodes.values() if n.parent_id is None]


def node(node_id, parent=None, siblings=(), cost=0.0):
    spec = ModelSpec(node_id, (), (), {}, (), production_cost=cost)
    return Node(node_id, Proposal(parent, "structure", spec, "", "test"), node_id, sibling_set=tuple(siblings))


def evidence(node_id, log_evidence, obs=OBS):
    return Evidence(node_id, log_evidence, log_evidence, 1.0, 2, 10, {}, obs, "bic", "1")


def family(k=4):
    ids = tuple(f"c{i}" for i in range(k))
    return node("root"), [node(i, "root", ids) for i in ids]


def test_rules_satisfy_the_protocol():
    assert isinstance(PosteriorMass(), BeliefRule) and isinstance(UniformBelief(), BeliefRule)


def test_root_has_mass_one_and_unscored_siblings_are_uniform():
    root, kids = family()
    for rule in (PosteriorMass(), UniformBelief()):
        b = rule.update(Snapshot([root, *kids]))
        assert b["root"].mass == 1.0
        assert [b[k.id].mass for k in kids] == [0.25] * 4


def test_the_first_scored_child_does_not_take_all_the_mass():
    root, kids = family()
    kids[2].evidence = evidence("c2", 50.0)
    b = PosteriorMass().update(Snapshot([root, *kids]))
    assert b["c2"].mass == pytest.approx(math.e / (math.e + 3))  # placeholder = min(scored) - 1
    assert b["c2"].mass < 0.5
    assert sum(b[k.id].mass for k in kids) == pytest.approx(1.0)
    assert all(b[k.id].mass < b["c2"].mass for k in kids if k.id != "c2")


def test_masses_do_not_depend_on_scoring_order():
    scores = {"c0": 10.0, "c1": 12.5, "c2": 9.0, "c3": 12.0}
    finals = []
    for order in (["c0", "c1", "c2", "c3"], ["c3", "c2", "c1", "c0"], ["c2", "c0", "c3", "c1"]):
        root, kids = family()
        by = {k.id: k for k in kids}
        for i in order:
            by[i].evidence = evidence(i, scores[i])
            PosteriorMass().update(Snapshot([root, *kids]))  # intermediate updates leave no state
        finals.append({i: b.mass for i, b in PosteriorMass().update(Snapshot([root, *kids])).items()})
    assert finals[0] == finals[1] == finals[2]
    z = sum(math.exp(v) for v in scores.values())
    for i, v in scores.items():
        assert finals[0][i] == pytest.approx(math.exp(v) / z)


def test_production_cost_dead_siblings_and_separate_batches():
    root, kids = family()
    kids[0] = node("c0", "root", kids[0].sibling_set, cost=2.0)
    for k, v in zip(kids, (5.0, 5.0, 5.0, 5.0)):
        k.evidence = evidence(k.id, v)
    kids[3].status = "retired"
    later = node("d0", "root", ("d0", "d1"))
    later2 = node("d1", "root", ("d0", "d1"))
    later.evidence = evidence("d0", -100.0)
    b = PosteriorMass().update(Snapshot([root, *kids, later, later2]))
    assert b["c3"].mass == 0.0
    w = [math.exp(-2.0), 1.0, 1.0]
    assert b["c0"].mass == pytest.approx(w[0] / sum(w))
    assert b["c1"].mass == pytest.approx(1.0 / sum(w))
    # the second batch is normalised on its own, whatever the first batch scored
    assert b["d0"].mass + b["d1"].mass == pytest.approx(1.0)
    assert b["d0"].mass == pytest.approx(math.e / (math.e + 1))


def test_evidence_on_different_observations_is_not_compared():
    root, kids = family(2)
    kids[0].evidence = evidence("c0", 100.0, obs=("a:1",))  # stale: scored before b:2 arrived
    kids[1].evidence = evidence("c1", 3.0)
    b = PosteriorMass().update(Snapshot([root, *kids]))
    assert b["c1"].mass == pytest.approx(math.e / (math.e + 1))  # c0 counts as unscored
    rescored = dataclasses.replace(kids[0].evidence, observation_ids=OBS, log_evidence=1.0)
    kids[0].evidence = rescored
    b = PosteriorMass().update(Snapshot([root, *kids]))
    assert b["c1"].mass == pytest.approx(math.exp(3) / (math.exp(3) + math.exp(1)))


def test_uniform_belief_ignores_evidence():
    root, kids = family(3)
    kids[0].evidence = evidence("c0", 1e3)
    kids[2].status = "refuted"
    b = UniformBelief().update(Snapshot([root, *kids]))
    assert b["c0"].mass == b["c1"].mass == 0.5 and b["c2"].mass == 0.0
