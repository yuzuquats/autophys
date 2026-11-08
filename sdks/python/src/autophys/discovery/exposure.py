"""The exposure seam (design rule 3, review R3/G9, decision DH-6): every data access has a purpose.

A ledger records which observations each hypothesis node has been exposed
to, for which purpose, and answers ``fresh_for``: the observations a claim
test may use. Both ledgers keep their facts in a hypothesis graph, the one
writer of ``hypothesis`` records: ``MemoryLedger`` over a ``MemoryGraph``,
``RecordedLedger`` over a ``RecordedGraph`` (each exposure is an ``exposed``
event in the store, so freshness survives a resume).

Freshness. An observation is fresh for node N when it was never exposed to N
(for any purpose) and is not one of N's *proposer inputs*: the observations
exposed, for any purpose, to any ancestor of N before N was proposed. The
proposer that made N saw its ancestors' data and fits, so that data shaped
N's structure; data acquired after N was proposed is fresh for N even if its
parent later sees it. Scoring, adequacy and claim events expose their own
observations to the node automatically (see ``workbook.HypothesisFold``), so a
batch used for scoring or for an earlier claim is never fresh again. Whoever
shows data to a proposer must record a ``propose`` exposure on the node being
expanded.
"""

from __future__ import annotations

from typing import Iterable, Sequence

from ..data import Observation
from ..store import Store
from .graph import MemoryGraph, RecordedGraph
from .types import DiscoveryError, Purpose, observation_id


class _GraphLedger:
    """``types.ExposureLedger`` over a graph's exposure projection."""

    def __init__(self, graph: MemoryGraph | RecordedGraph) -> None:
        self._graph = graph

    def record(self, node_id: str, purpose: Purpose, observation_ids: Iterable[str], *,
               shared: bool = False) -> None:
        """Record one exposure; repeated ids collapse and an empty exposure writes nothing."""
        ids = list(dict.fromkeys(observation_ids))
        if ids:
            self._graph.record_exposure(node_id, purpose, ids, shared=shared)

    def record_observations(self, node_id: str, purpose: Purpose, observations: Iterable[Observation], *,
                            shared: bool = False) -> None:
        self.record(node_id, purpose, (observation_id(o) for o in observations), shared=shared)

    def seen(self, node_id: str) -> set[str]:
        return self._graph.seen(node_id)

    def proposer_inputs(self, node_id: str) -> set[str]:
        return self._graph.proposer_inputs(node_id)

    def fresh_for(self, node_id: str, observations: Sequence[Observation]) -> list[Observation]:
        blocked = self._graph.seen(node_id) | self._graph.proposer_inputs(node_id)
        return [o for o in observations if observation_id(o) not in blocked]

    def exposures(self, node_id: str) -> list[tuple[Purpose, tuple[str, ...]]]:
        return self._graph.exposures(node_id)  # type: ignore[return-value]


class MemoryLedger(_GraphLedger):
    """An exposure ledger over an in-memory graph (no store)."""

    def __init__(self, graph: MemoryGraph) -> None:
        if not isinstance(graph, MemoryGraph):
            raise DiscoveryError("MemoryLedger needs a MemoryGraph; use RecordedLedger for a RecordedGraph")
        super().__init__(graph)


class RecordedLedger(_GraphLedger):
    """An exposure ledger whose exposures are ``exposed`` hypothesis events written through ``graph``."""

    def __init__(self, store: Store, investigation_id: str, graph: RecordedGraph) -> None:
        same = isinstance(graph, RecordedGraph) and graph.store is store and graph.investigation_id == investigation_id
        if not same:
            raise DiscoveryError("RecordedLedger needs the RecordedGraph of the same store and investigation")
        super().__init__(graph)
