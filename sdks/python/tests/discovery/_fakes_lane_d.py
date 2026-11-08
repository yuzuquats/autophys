"""In-test fakes for lane D's tests: a dict-backed GraphSnapshot, a stub grammar and a budget view.

Deliberately independent of the real graph and grammar (lanes A and B) so these
tests pin only the ``types`` contract.
"""

from __future__ import annotations

from typing import Mapping

from autophys.discovery.types import Evidence, ModelSpec, Node, Proposal
from autophys.simulator import Simulator


def spec(name: str) -> ModelSpec:
    return ModelSpec(name=name, params=(), states=(), derivatives={}, observables=())


def node(node_id: str, *, parent: str | None = None, status: str = "proposed",
         params: Mapping[str, float] | None = None, model: str = "m", n_obs: int = 1, adequacy=None) -> Node:
    ev = None
    if params is not None:
        ev = Evidence(node_id=node_id, log_evidence=0.0, log_likelihood=0.0, chi2_per_n=1.0, n_params=len(params),
                      n_obs=n_obs, params=dict(params), observation_ids=tuple(f"o{i}" for i in range(n_obs)),
                      scorer_id="fake", scorer_version="0")
    return Node(id=node_id, proposal=Proposal(parent, "structure", spec(model), "test", "fake"), canonical=node_id,
                status=status, evidence=ev, adequacy=adequacy)


class FakeSnapshot:
    def __init__(self, nodes: list[Node]):
        self._nodes = {n.id: n for n in nodes}

    def node(self, node_id: str) -> Node:
        return self._nodes[node_id]

    def nodes(self) -> list[Node]:
        return list(self._nodes.values())

    def children(self, node_id: str) -> list[Node]:
        return [n for n in self._nodes.values() if n.parent_id == node_id]

    def parent(self, node_id: str) -> Node | None:
        p = self._nodes[node_id].parent_id
        return self._nodes[p] if p else None

    def live(self) -> list[Node]:
        return [n for n in self._nodes.values() if n.status not in ("retired", "refuted")]

    def root_ids(self) -> list[str]:
        return [n.id for n in self._nodes.values() if n.parent_id is None]


class StubGrammar:
    """``compile(spec)`` returns a bundled simulator chosen by ``spec.name``; counts compiles."""

    name, version = "stub", "0"

    def __init__(self, sims: Mapping[str, Simulator], extend=None):
        self.sims = dict(sims)
        self.extend = extend  # optional (spec, sim) -> sim for specs carrying extra observables
        self.compiles = 0

    def compile(self, spec: ModelSpec, catalogue=None) -> Simulator:
        self.compiles += 1
        sim = self.sims[spec.name]
        if spec.observables and self.extend is not None:
            sim = self.extend(spec, sim)
        return sim


class FakeBudget:
    def __init__(self, fraction: float = 0.0, spent: Mapping[str, float] | None = None):
        self._fraction = fraction
        self._spent = dict(spent or {})

    def limit(self, kind):
        return None

    def spent(self, kind) -> float:
        return self._spent.get(kind, 0.0)

    def left(self, kind):
        return None

    def fraction_used(self) -> float:
        return self._fraction
