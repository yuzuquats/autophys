"""Search policies: which node the harness works on next (review R7).

A policy reads the graph snapshot, the steering beliefs and the budget, and
returns one :class:`~autophys.discovery.types.SearchStep`. Beliefs order the
work only (design rule 5); no rule here reads a ``Claim``, and ``stop`` is
about budget and progress, never about confidence; whether a stop names a
*supported* structure is the stop guard's business (rule 9).

``BestFirst`` rule table, first match wins:

====  ===========================================================  ==========
 #    condition                                                    step
====  ===========================================================  ==========
 1    ``budget.fraction_used() >= 1``                              stop
 2    no live node                                                 stop
 3    a live node without evidence (``proposed``)                  score it
 4    ``has_fresh`` given, and a live scored node that passed      claim it
      adequacy, is not ``underdetermined``/``supported``, and
      ``has_fresh(node_id)`` is true
 5    a live expandable node (status ``scored | adopted |          expand it
      inadequate``) with fewer than ``max_children`` children,
      every live child scored
 6    otherwise                                                    design
 7    the step rules 3-6 would return was already returned with    skip it /
      no change to the graph since (no new child, status,          stop after
      evidence or claim): skip that node; a repeated ``design``    design
      means nothing changes, so stop
====  ===========================================================  ==========

Within a rule nodes are taken by highest belief, ties by id. ``inadequate``
nodes are expanded like any scored node: every model is wrong, and an
inadequate one is exactly what a refinement should repair.
``underdetermined`` nodes are not expanded (more structure cannot fix missing
information; ``design`` can), nor ``supported`` ones.

Fresh data for a claim is known only to the exposure ledger, so rule 4 runs
only when the caller supplies ``has_fresh``; otherwise claims are caller-driven.

``LinearHistory`` (control arm) applies the same rules to a single lineage:
from the first root, follow the highest-belief live child to the tip; it only
ever scores, claims or expands the tip, and expands a node only when it has no
child, so the history never branches.
"""

from __future__ import annotations

from typing import Callable, Mapping

from .types import Belief, BudgetView, GraphSnapshot, Node, SearchStep

EXPANDABLE = ("scored", "adopted", "inadequate")


def _mass(beliefs: Mapping[str, Belief], node_id: str) -> float:
    b = beliefs.get(node_id)
    if b is None:
        return 0.0
    if not isinstance(b, Belief):
        raise TypeError(f"beliefs[{node_id!r}] must be a Belief, got {type(b).__name__} (design rule 5)")
    return float(b.mass)


def _order(nodes: list[Node], beliefs: Mapping[str, Belief]) -> list[Node]:
    return sorted(nodes, key=lambda n: (-_mass(beliefs, n.id), n.id))


def fingerprint(snapshot: GraphSnapshot) -> tuple:
    """What counts as a change of the graph: node set, statuses, evidence data and claims."""
    return tuple(sorted(
        (n.id, n.status, -1 if n.evidence is None else len(n.evidence.observation_ids), len(n.claims),
         n.adequacy is not None)
        for n in snapshot.nodes()))


def _live_children(snapshot: GraphSnapshot, node: Node) -> list[Node]:
    return [c for c in snapshot.children(node.id) if c.status not in ("retired", "refuted")]


class _Progress:
    """Rule 7: remembers steps returned without the graph changing since."""

    def __init__(self) -> None:
        self._fp: tuple | None = None
        self._tried: set[tuple[str, str | None]] = set()

    def observe(self, snapshot: GraphSnapshot) -> None:
        fp = fingerprint(snapshot)
        if fp != self._fp:
            self._fp, self._tried = fp, set()

    def fresh(self, kind: str, node_id: str | None) -> bool:
        return (kind, node_id) not in self._tried

    def emit(self, step: SearchStep) -> SearchStep:
        self._tried.add((step.kind, step.node_id))
        return step


class BestFirst:
    """Best-first over the refinement graph; see the module rule table."""

    id = "best-first"

    def __init__(self, max_children: int = 3, has_fresh: Callable[[str], bool] | None = None) -> None:
        self.max_children = max_children
        self.has_fresh = has_fresh
        self._progress = _Progress()

    def _pool(self, snapshot: GraphSnapshot) -> list[Node]:
        return list(snapshot.live())

    def remaining_children(self, snapshot: GraphSnapshot, node_id: str) -> int:
        return max(0, self.max_children - len(snapshot.children(node_id)))

    def _may_expand(self, snapshot: GraphSnapshot, node: Node) -> bool:
        if node.status not in EXPANDABLE:
            return False
        kids = _live_children(snapshot, node)
        return self.remaining_children(snapshot, node.id) > 0 and all(c.evidence is not None for c in kids)

    def next(self, snapshot: GraphSnapshot, beliefs: Mapping[str, Belief], budget: BudgetView) -> SearchStep:
        if budget.fraction_used() >= 1.0:
            return SearchStep("stop", None, "budget spent")
        if not snapshot.live():
            return SearchStep("stop", None, "no live hypothesis")
        self._progress.observe(snapshot)
        pool = _order(self._pool(snapshot), beliefs)
        ok = self._progress.fresh
        for n in pool:
            if n.evidence is None and ok("score", n.id):
                return self._progress.emit(SearchStep("score", n.id, "unscored live node"))
        if self.has_fresh is not None:
            for n in pool:
                if (n.evidence is not None and n.adequacy is not None and n.adequacy.passed
                        and n.status not in ("underdetermined", "supported") and ok("claim", n.id)
                        and self.has_fresh(n.id)):
                    return self._progress.emit(SearchStep("claim", n.id, "fresh data for an adequate node"))
        for n in pool:
            if n.evidence is not None and self._may_expand(snapshot, n) and ok("expand", n.id):
                return self._progress.emit(SearchStep("expand", n.id, f"highest-belief expandable ({n.status})"))
        if ok("design", None):
            return self._progress.emit(SearchStep("design", None, "every live node scored and expanded"))
        return SearchStep("stop", None, "nothing changed since the last design")


class LinearHistory(BestFirst):
    """One lineage, never branching: the control arm (see the module docstring)."""

    id = "linear-history"

    def __init__(self, has_fresh: Callable[[str], bool] | None = None) -> None:
        super().__init__(max_children=1, has_fresh=has_fresh)
        self._beliefs: Mapping[str, Belief] = {}

    def lineage(self, snapshot: GraphSnapshot, beliefs: Mapping[str, Belief]) -> list[Node]:
        roots = [snapshot.node(r) for r in snapshot.root_ids()]
        live_roots = [r for r in roots if r.status not in ("retired", "refuted")]
        if not live_roots:
            return []
        path = [live_roots[0]]
        while True:
            kids = _order(_live_children(snapshot, path[-1]), beliefs)
            if not kids:
                return path
            path.append(kids[0])

    def _pool(self, snapshot: GraphSnapshot) -> list[Node]:
        path = self.lineage(snapshot, self._beliefs)
        return path[-1:]

    def next(self, snapshot: GraphSnapshot, beliefs: Mapping[str, Belief], budget: BudgetView) -> SearchStep:
        self._beliefs = beliefs
        return super().next(snapshot, beliefs, budget)
