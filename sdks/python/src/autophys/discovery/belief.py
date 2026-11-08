"""Belief rules: steering weights over sibling hypotheses (design rule 5, review G1/G2).

A ``Belief`` steers the search and weights the designer. It is *never* read by
``supported`` or ``stop``: those consume ``Claim`` (``claim.py``). Belief is
uncalibrated under adaptive search and makes no error-rate promise.

Masses are conditional: each node's mass is normalised within its own
``Node.sibling_set``, the batch frozen when the proposals were made (G2), so a
node's mass never depends on which of its siblings happened to be scored
first. A root (no parent, no siblings) has mass 1.
"""

from __future__ import annotations

import math
from typing import Sequence

from .types import Belief, GraphSnapshot, Node

DEAD = ("refuted", "retired")


def _members(snapshot: GraphSnapshot, node: Node) -> list[Node]:
    ids = node.sibling_set or (node.id,)
    out = []
    for i in ids:
        try:
            out.append(snapshot.node(i))
        except (KeyError, ValueError, LookupError):
            continue  # a sibling the snapshot does not hold contributes nothing
    if node.id not in {m.id for m in out}:
        out.append(node)
    return out


class UniformBelief:
    """Null member: equal mass across the live members of each sibling set."""

    id = "uniform"

    def update(self, snapshot: GraphSnapshot) -> dict[str, Belief]:
        out = {}
        for node in snapshot.nodes():
            if node.status in DEAD:
                out[node.id] = Belief(node.id, 0.0)
                continue
            live = [m for m in _members(snapshot, node) if m.status not in DEAD]
            out[node.id] = Belief(node.id, 1.0 / len(live))
        return out


class PosteriorMass:
    """Softmax of ``log_evidence - production_cost`` within each frozen sibling set.

    Rules, so the mass is a function of the batch and its evidence only:

    * Refuted and retired siblings get mass 0 and leave the denominator.
    * Log-evidences are comparable only on the same observations. Among the
      scored live siblings the reference is the observation-id set with the
      most observations (ties broken by the sorted ids); a sibling scored on
      any other set is treated as unscored.
    * An unscored live sibling stays in the denominator with the placeholder
      score ``min(scored) - 1``, so one scored child cannot read as mass 1
      while its siblings wait (G2's rich-get-richer) and an unscored child
      still ranks below every scored one. With nothing scored the set is uniform.

    Order independence follows: once every sibling is scored on the same
    observations, the masses do not depend on the order they were scored in.
    """

    id = "posterior-mass"

    def update(self, snapshot: GraphSnapshot) -> dict[str, Belief]:
        out: dict[str, Belief] = {}
        cache: dict[tuple[str, ...], dict[str, float]] = {}
        for node in snapshot.nodes():
            if node.status in DEAD:
                out[node.id] = Belief(node.id, 0.0)
                continue
            key = tuple(node.sibling_set) or (node.id,)
            if key not in cache:
                cache[key] = self._masses([m for m in _members(snapshot, node) if m.status not in DEAD])
            out[node.id] = Belief(node.id, cache[key].get(node.id, 0.0))
        return out

    @staticmethod
    def _masses(live: Sequence[Node]) -> dict[str, float]:
        scored = [m for m in live if m.evidence is not None and math.isfinite(m.evidence.log_evidence)]
        if not scored:
            return {m.id: 1.0 / len(live) for m in live}
        sets = {frozenset(m.evidence.observation_ids) for m in scored}
        reference = max(sets, key=lambda s: (len(s), tuple(sorted(s))))
        score = {m.id: m.evidence.log_evidence - m.proposal.spec.production_cost
                 for m in scored if frozenset(m.evidence.observation_ids) == reference}
        placeholder = min(score.values()) - 1.0
        logits = {m.id: score.get(m.id, placeholder) for m in live}
        top = max(logits.values())
        w = {i: math.exp(v - top) for i, v in logits.items()}
        total = sum(w.values())
        return {i: v / total for i, v in w.items()}
