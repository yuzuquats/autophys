"""The graph seam: a refinement graph of hypotheses held by the harness, not the agent.

Design: ``autophys.project.docs/content/discovery-harness.md`` (rules 3, 6, 8;
reviews R6, G2, G6, G7, G10; decisions DH-1, DH-9).

Every mutation is expressed as one or more immutable ``hypothesis`` event
payloads and applied through one fold (``MemoryGraph.apply``). ``MemoryGraph``
applies them directly; ``RecordedGraph`` appends them to a store first and
applies each **only by replaying the stored record**, so live, resumed and
in-memory graphs go through exactly the same code. Status, the incumbent and
exposure are projections of the events (``workbook.HypothesisFold`` owns the
rules both SDK validators share); evidence, adequacy and claims are the facts
attached by the events.

Every payload has ``schema: 0`` and ``event``. Node events name a ``node_id``. ``workbook.hypothesis_shape`` is the field-level schema
of each event. A ``verdict`` event (status, reason, ``inputs_hash``) persists
why the harness judged a node: the hash covers the evidence, adequacy and
claims the verdict rests on and is recomputed on replay.

A ``proposed`` event carries the spec's ``production_cost`` (finite, >= 0).
The spec text does not determine it (it is the summed cost of the grammar
productions along the path), and ``PosteriorMass`` subtracts it from the log
evidence, so the fold restores it onto the replayed spec and a resumed graph
believes exactly what the live one did (improvements #17). The field became
required in schema 0 without a migration: the schema is experimental and no
real records exist.
"""

from __future__ import annotations

import hashlib
import math
from copy import deepcopy
from dataclasses import asdict, replace
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping, Sequence

from ..store import Store, canonical
from ..workbook import (HYPOTHESIS_SCHEMA, VERDICT_STATUSES, HypothesisFold, WorkbookError, canonical_payload,
                        hypothesis_node_id, hypothesis_score_hash, hypothesis_shape)
from .types import (Adequacy, Claim, DiscoveryError, Evidence, Grammar, GraphSnapshot, ModelSpec, Node,
                    NodeStatus, ParamDecl, Proposal)

KIND = "hypothesis"
_DEAD = ("retired", "refuted")


def node_id(canonical_hash: str, parent_id: str | None, move: str, proposer_id: str) -> str:
    """``sha256(canonical + "\\n" + (parent_id or "") + "\\n" + move + "\\n" + proposer_id)[:32]`` (review R6)."""
    return hypothesis_node_id(canonical_hash, parent_id, move, proposer_id)


def _event(event: str, node: str | None = None, **fields: Any) -> dict:
    out: dict[str, Any] = {"schema": HYPOTHESIS_SCHEMA, "event": event}
    if node is not None:
        out["node_id"] = node
    out.update(fields)
    return out


def _inputs_hash(node: Node) -> str:
    evidence = asdict(node.evidence) if node.evidence else None
    if evidence is not None and "detail" in evidence:
        evidence["detail"] = {}  # scorer diagnostics are not part of the recorded evidence
    body = {"evidence": evidence, "adequacy": asdict(node.adequacy) if node.adequacy else None,
            "claims": [asdict(c) for c in node.claims]}
    return hashlib.sha256(canonical(body).encode()).hexdigest()


def _stub_spec(spec: Mapping[str, Any]) -> ModelSpec:
    """A spec rebuilt from the record alone, when no grammar was given to re-parse its text.

    It carries the name, text and parameter names; bounds are unknown (NaN),
    so it cannot be compiled and ``adopt`` needs explicit bounds for it.
    """
    params = tuple(ParamDecl(n, "", math.nan, math.nan) for n in spec["param_names"])
    return ModelSpec(name=spec["name"], params=params, states=(), derivatives={}, observables=(), text=spec["text"])


class GraphView:
    """An immutable, read-only snapshot for policies (``types.GraphSnapshot``).

    Read methods return detached nodes. The snapshot itself has no mutation methods.
    """

    __slots__ = ("_nodes", "_children", "_incumbent")

    def __init__(self, nodes: Mapping[str, Node], children: Mapping[str | None, Sequence[str]],
                 incumbent: str | None) -> None:
        copied = deepcopy(dict(nodes))
        object.__setattr__(self, "_nodes", MappingProxyType(copied))
        object.__setattr__(self, "_children", MappingProxyType({k: tuple(v) for k, v in children.items()}))
        object.__setattr__(self, "_incumbent", incumbent)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("a graph snapshot is read-only")

    def node(self, node_id: str) -> Node:
        try:
            return deepcopy(self._nodes[node_id])
        except KeyError:
            raise DiscoveryError(f"unknown node {node_id}") from None

    def nodes(self) -> list[Node]:
        return deepcopy(list(self._nodes.values()))

    def children(self, node_id: str) -> list[Node]:
        self.node(node_id)
        return [self.node(c) for c in self._children.get(node_id, ())]

    def parent(self, node_id: str) -> Node | None:
        pid = self.node(node_id).parent_id
        return None if pid is None else self.node(pid)

    def live(self) -> list[Node]:
        return [n for n in self.nodes() if n.status not in _DEAD]

    def root_ids(self) -> list[str]:
        return [n.id for n in self._nodes.values() if n.parent_id is None]

    def adopted(self) -> str | None:
        return self._incumbent


class _Mutations:
    """The ``HypothesisGraph`` mutation API, as event payloads handed to ``_write``.

    Subclasses provide ``_view`` (the ``MemoryGraph`` whose state the payloads
    are built from) and ``_write(payloads)``.
    """

    _view: "MemoryGraph"

    def _write(self, payloads: list[dict]) -> None:  # pragma: no cover - abstract
        raise NotImplementedError

    def add(self, proposal: Proposal, canonical: str) -> str:
        """Add one node (its own sibling set); the existing id when ``canonical`` is already present."""
        return self.add_batch([(proposal, canonical)])[0]

    def add_batch(self, proposals: Sequence[tuple[Proposal, str]], *,
                  register: Callable[[str, str | None, int], float] | None = None) -> list[str]:
        """Add k sibling proposals in one write. Returns one id per input, aligned with it.

        Proposals whose canonical hash is already in the graph (or earlier in
        the batch) are deduplicated to that node and get no record; the
        ``sibling_set`` of every new node is the ids of the batch's new nodes
        (review G2), frozen here.
        """
        view = self._view
        ids: list[str] = []
        fresh: list[tuple[str, Proposal, str]] = []
        known = dict(view._fold.canonical)
        for proposal, canon in proposals:
            if not isinstance(canon, str) or not canon:
                raise DiscoveryError("canonical hash must be a non-empty string")
            if canon in known:
                ids.append(known[canon])
                continue
            nid = node_id(canon, proposal.parent_id, proposal.move, proposal.proposer_id)
            known[canon] = nid
            ids.append(nid)
            fresh.append((nid, proposal, canon))
        sibs = [nid for nid, _p, _c in fresh]
        payloads = []
        for nid, p, canon in fresh:
            view._specs.setdefault(canon, deepcopy(p.spec))
            payloads.append(_event(
                "proposed", nid, parent_id=p.parent_id, move=p.move,
                spec={"text": p.spec.text, "canonical": canon, "name": p.spec.name,
                      "param_names": list(p.spec.param_names)},
                sibling_set=sibs, proposer_id=p.proposer_id, rationale=p.rationale, production=p.production,
                production_cost=float(p.spec.production_cost)))
        if register is not None:
            payloads.extend(_event("registered", nid, null_id=p.parent_id,
                                   alpha_share=register(nid, p.parent_id, len(fresh)))
                            for nid, p, _canon in fresh)
        if payloads:
            self._write(payloads)
        return ids

    def reject(self, parent_id: str | None, raw_hash: str, reason: str, proposer_id: str) -> None:
        self._write([_event("rejected", parent_id=parent_id, raw_hash=raw_hash, reason=reason,
                            proposer_id=proposer_id)])

    def register(self, node_id: str, null_id: str | None, alpha_share: float) -> None:
        self._write([_event("registered", node_id, null_id=null_id, alpha_share=float(alpha_share))])

    def set_status(self, node_id: str, status: NodeStatus, reason: str = "") -> None:
        """``adopted`` → ``adopt``; ``retired`` → a ``retired`` event; any other judged status → a
        ``verdict`` event recording the reason and a hash of the evidence, adequacy and claims it rests on.
        """
        if status == "adopted":
            self.adopt(node_id)
        elif status == "retired":
            self._write([_event("retired", node_id, reason=reason)])
        elif status in VERDICT_STATUSES:
            self._write([_event("verdict", node_id, status=status, reason=reason,
                                inputs_hash=self._view.inputs_hash(node_id))])
        else:
            raise DiscoveryError(f"status {status!r} cannot be set (nothing returns to proposed)")

    def adopt(self, node_id: str, params: Mapping[str, float] | None = None,
              bounds: Mapping[str, tuple[float, float]] | None = None) -> None:
        """The incumbent handoff (review G6): model, parameters and bounds; the previous incumbent,
        if still ``adopted``, returns to ``scored``. Defaults: the node's fitted parameters and its
        declared parameter bounds.
        """
        node = self._view.node(node_id)
        if params is None:
            params = dict(node.evidence.params) if node.evidence is not None else {}
        if bounds is None:
            bounds = {p.name: (p.lo, p.hi) for p in node.proposal.spec.params}
        self._write([_event("adopted", node_id, params={k: float(v) for k, v in params.items()},
                            bounds={k: [float(lo), float(hi)] for k, (lo, hi) in bounds.items()},
                            previous=self._view.adopted())])

    def attach_evidence(self, node_id: str, evidence: Evidence) -> None:
        self._write([self._evidence_event(node_id, evidence)])

    @staticmethod
    def _evidence_event(node_id: str, evidence: Evidence) -> dict:
        if evidence.node_id != node_id:
            raise DiscoveryError(f"evidence is for node {evidence.node_id}, not {node_id}")
        return _event(
            "scored", node_id, log_evidence=float(evidence.log_evidence),
            log_likelihood=float(evidence.log_likelihood), chi2_per_n=float(evidence.chi2_per_n),
            n_params=int(evidence.n_params), n_obs=int(evidence.n_obs),
            params={k: float(v) for k, v in evidence.params.items()}, provenance=evidence.provenance())

    def attach_adequacy(self, node_id: str, adequacy: Adequacy, *, evidence: Evidence) -> None:
        self._write([self._adequacy_event(node_id, adequacy, self._evidence_event(node_id, evidence))])

    @staticmethod
    def _adequacy_event(node_id: str, adequacy: Adequacy, score: dict) -> dict:
        if adequacy.node_id != node_id:
            raise DiscoveryError(f"adequacy is for node {adequacy.node_id}, not {node_id}")
        return _event("adequacy", node_id, checker_id=adequacy.checker_id, passed=bool(adequacy.passed),
                      statistic=float(adequacy.statistic), p_value=float(adequacy.p_value),
                      observation_ids=list(adequacy.observation_ids), score_hash=hypothesis_score_hash(score))

    def attach_assessment(self, node_id: str, evidence: Evidence, adequacy: Adequacy | None,
                          verdict: tuple[str, str] | None) -> None:
        events = [self._evidence_event(node_id, evidence)]
        node = self.node(node_id)
        if adequacy is not None:
            events.append(self._adequacy_event(node_id, adequacy, events[0]))
        if verdict is not None:
            status, reason = verdict
            after = replace(node, evidence=evidence, adequacy=adequacy)
            events.append(_event("verdict", node_id, status=status, reason=reason, inputs_hash=_inputs_hash(after)))
        self._write(events)

    def attach_claim(self, node_id: str, claim: Claim, *, shared: bool = False,
                     support_reason: str | None = None) -> None:
        """Record one claim test. Its observations must be fresh for the node (rule 3) and become
        exposed to it by this event; do not record a separate ``claim`` exposure first.
        """
        if claim.node_id != node_id:
            raise DiscoveryError(f"claim is for node {claim.node_id}, not {node_id}")
        events = [_event("claim_tested", node_id, rule_id=claim.rule_id, rule_version=claim.rule_version,
                            null_id=claim.null_id, e_value=float(claim.e_value),
                            alpha_spent=float(claim.alpha_spent), observation_ids=list(claim.observation_ids),
                            **({"shared": True} if shared else {}))]
        if support_reason is not None:
            node = self.node(node_id)
            after = replace(node, claims=[*node.claims, claim])
            events.append(_event("verdict", node_id, status="supported", reason=support_reason,
                                 inputs_hash=_inputs_hash(after)))
        self._write(events)

    def record_exposure(self, node_id: str, purpose: str, observation_ids: Iterable[str], *,
                        shared: bool = False) -> None:
        """The ``exposed`` event (rule 3, review G9). Ledgers call this; it is the kind's one writer."""
        self._write([_event("exposed", node_id, purpose=purpose, observation_ids=list(observation_ids),
                            **({"shared": True} if shared else {}))])

    def record_diagnostic(self, name: str, dataset_version: int, value: dict) -> None:
        self._write([_event("diagnostic", name=name, dataset_version=dataset_version, value=value)])

    def record_spend(self, resource: str, amount: int, by: str) -> None:
        self._write([_event("spent", resource=resource, amount=amount, by=by)])


class MemoryGraph(_Mutations):
    """The in-memory ``HypothesisGraph``. ``apply(payload)`` is the one fold every graph replays through.

    ``grammar`` (optional) re-parses a spec's text when a record names a
    canonical hash this graph has no ``ModelSpec`` for (a resume); without it
    such nodes carry a stub spec (name, text, parameter names).
    """

    def __init__(self, *, grammar: Grammar | None = None) -> None:
        self._fold = HypothesisFold()
        self._nodes: dict[str, Node] = {}
        self._children: dict[str | None, list[str]] = {}
        self._spec_json: dict[str, dict] = {}
        self._rejected: list[dict] = []
        self._exposures: dict[str, list[tuple[str, tuple[str, ...]]]] = {}
        self._history: dict[str, list[dict]] = {}
        self._handoff: dict | None = None
        self._specs: dict[str, ModelSpec] = {}
        self._grammar = grammar

    @property
    def _view(self) -> "MemoryGraph":
        return self

    def _write(self, payloads: list[dict]) -> None:
        clean = [canonical_payload(p)[0] for p in payloads]
        if len(clean) == 1:
            self.apply(clean[0])
            return
        trial = deepcopy(self)
        for p in clean:
            trial.apply(p)
        self.__dict__.update(trial.__dict__)

    # --- the fold ---------------------------------------------------------
    def check_all(self, payloads: Sequence[dict]) -> None:
        """Refuse ``payloads`` (applied in order) without changing the graph."""
        if len(payloads) == 1 and payloads[0]["event"] in ("spent", "diagnostic"):
            self._check(payloads[0], self._fold)
            return
        if len(payloads) > 1 and any(p["event"] == "verdict" for p in payloads):
            # A verdict may refer to evidence or a claim from this batch.
            trial_graph = deepcopy(self)
            for p in payloads:
                trial_graph.apply(p)
            return
        trial = self._fold.copy()
        for p in payloads:
            self._check(p, trial)
            trial.apply(p)

    def _check(self, p: dict, fold: HypothesisFold) -> None:
        try:
            hypothesis_shape(p)
            fold.check(p)
        except WorkbookError as e:
            raise DiscoveryError(f"illegal hypothesis event {p.get('event')!r}: {e}") from e
        if p["event"] == "verdict" and p["node_id"] in self._nodes:
            want = self.inputs_hash(p["node_id"])
            if p["inputs_hash"] != want:
                raise DiscoveryError(f"verdict inputs_hash {p['inputs_hash']} does not match the node's "
                                     f"evidence, adequacy and claims ({want})")

    def apply(self, payload: Mapping[str, Any]) -> None:
        """Fold one ``hypothesis`` payload (as stored) into the graph; ``DiscoveryError`` when illegal."""
        p = canonical_payload(dict(payload))[0]
        self._check(p, self._fold)
        ev = p["event"]
        prev_incumbent = self._fold.incumbent
        self._fold.apply(p)
        if ev in ("spent", "diagnostic"):
            return
        if ev == "rejected":
            self._rejected.append({k: p.get(k) for k in ("parent_id", "raw_hash", "reason", "proposer_id")})
            return
        nid = p["node_id"]
        if ev == "proposed":
            spec = self._resolve(p["spec"])
            cost = float(p["production_cost"])
            if spec.production_cost != cost:  # a re-parsed or stub spec reads 0; the record is authoritative
                spec = replace(spec, production_cost=cost)
            proposal = Proposal(parent_id=p.get("parent_id"), move=p["move"], spec=spec, rationale=p["rationale"],
                                proposer_id=p["proposer_id"], production=p["production"])
            self._nodes[nid] = Node(id=nid, proposal=proposal, canonical=p["spec"]["canonical"],
                                    sibling_set=tuple(p["sibling_set"]))
            self._spec_json[nid] = p["spec"]
            self._children.setdefault(p.get("parent_id"), []).append(nid)
            self._exposures[nid] = []
            self._history[nid] = []
        node = self._nodes[nid]
        if ev == "registered":
            node.null_id, node.alpha_share = p.get("null_id"), float(p["alpha_share"])
        elif ev == "exposed":
            self._exposures[nid].append((p["purpose"], tuple(p["observation_ids"])))
        elif ev == "scored":
            prov = p["provenance"]
            node.adequacy = None  # each score supersedes its predecessor and its check together
            node.evidence = Evidence(
                node_id=nid, log_evidence=p["log_evidence"], log_likelihood=p["log_likelihood"],
                chi2_per_n=p["chi2_per_n"], n_params=p["n_params"], n_obs=p["n_obs"], params=dict(p["params"]),
                observation_ids=tuple(prov["observation_ids"]), scorer_id=prov["scorer_id"],
                scorer_version=prov["scorer_version"], seed=prov.get("seed"), fit_hash=prov["fit_hash"])
            self._exposures[nid].append(("score", node.evidence.observation_ids))
        elif ev == "adequacy":
            node.adequacy = Adequacy(node_id=nid, passed=p["passed"], statistic=p["statistic"],
                                     p_value=p["p_value"], checker_id=p["checker_id"],
                                     observation_ids=tuple(p["observation_ids"]))
            self._exposures[nid].append(("adequacy", node.adequacy.observation_ids))
        elif ev == "claim_tested":
            claim = Claim(node_id=nid, null_id=p.get("null_id"), e_value=p["e_value"], alpha_spent=p["alpha_spent"],
                          observation_ids=tuple(p["observation_ids"]), rule_id=p["rule_id"],
                          rule_version=p["rule_version"])
            node.claims.append(claim)
            self._exposures[nid].append(("claim", claim.observation_ids))
        elif ev == "adopted":
            self._handoff = {"node_id": nid, "params": p["params"], "bounds": p["bounds"],
                             "previous": p.get("previous")}
            self._history[nid].append({"event": "adopted", "status": "adopted", "reason": ""})
        elif ev == "retired":
            self._history[nid].append({"event": "retired", "status": "retired", "reason": p["reason"]})
        elif ev == "verdict":
            self._history[nid].append({"event": "verdict", "status": p["status"], "reason": p["reason"],
                                       "inputs_hash": p["inputs_hash"]})
        for touched in {nid, prev_incumbent} - {None}:
            self._nodes[touched].status = self._fold.status[touched]  # type: ignore[assignment]
        if self._fold.incumbent is None and self._handoff and self._handoff["node_id"] == nid:
            self._handoff = None

    def _resolve(self, spec: Mapping[str, Any]) -> ModelSpec:
        canon, text = spec["canonical"], spec["text"]
        cached = self._specs.get(canon)
        if cached is not None and cached.text == text:
            return cached
        if self._grammar is not None:
            try:
                parsed = self._grammar.parse(text)
            except Exception as e:  # the grammar's own error type; the record is what is wrong
                raise DiscoveryError(f"recorded spec {canon} no longer parses: {e}") from e
            if self._grammar.canonical(parsed) != canon:
                raise DiscoveryError(f"recorded spec text does not hash to its canonical {canon}")
            self._specs[canon] = deepcopy(parsed)
            return self._specs[canon]
        stub = _stub_spec(spec)
        self._specs[canon] = stub
        return stub

    # --- reads ------------------------------------------------------------
    def node(self, node_id: str) -> Node:
        try:
            return deepcopy(self._nodes[node_id])
        except KeyError:
            raise DiscoveryError(f"unknown node {node_id}") from None

    def nodes(self) -> list[Node]:
        return deepcopy(list(self._nodes.values()))

    def children(self, node_id: str) -> list[Node]:
        self.node(node_id)
        return [self.node(c) for c in self._children.get(node_id, ())]

    def parent(self, node_id: str) -> Node | None:
        pid = self.node(node_id).parent_id
        return None if pid is None else self.node(pid)

    def live(self) -> list[Node]:
        return [n for n in self.nodes() if n.status not in _DEAD]

    def root_ids(self) -> list[str]:
        return [n.id for n in self._nodes.values() if n.parent_id is None]

    def adopted(self) -> str | None:
        return self._fold.incumbent

    def handoff(self) -> dict | None:
        """The current incumbent's handoff ``{node_id, params, bounds, previous}`` (review G6)."""
        return deepcopy(self._handoff)

    def rejected(self) -> list[dict]:
        return [dict(r) for r in self._rejected]

    def registered(self, node_id: str) -> bool:
        return node_id in self._fold.null

    def seen(self, node_id: str) -> set[str]:
        self.node(node_id)
        return self._fold.seen(node_id)

    def proposer_inputs(self, node_id: str) -> set[str]:
        """Observations exposed to any ancestor before ``node_id`` was proposed (rule 3)."""
        self.node(node_id)
        return self._fold.inputs(node_id)

    def exposures(self, node_id: str) -> list[tuple[str, tuple[str, ...]]]:
        self.node(node_id)
        return list(self._exposures[node_id])

    def inputs_hash(self, node_id: str) -> str:
        """sha256 of the canonical evidence, adequacy and claims a verdict on ``node_id`` rests on."""
        return _inputs_hash(self.node(node_id))

    def snapshot(self) -> GraphSnapshot:
        return GraphView(self._nodes, self._children, self._fold.incumbent)

    def export(self) -> dict:
        """JSON-able export (schema 0): nodes with spec, status, provenance and claims; edges; rejections."""
        nodes = []
        for n in self._nodes.values():
            p = n.proposal
            nodes.append({
                "id": n.id, "parent_id": p.parent_id, "move": p.move, "proposer_id": p.proposer_id,
                "rationale": p.rationale, "production": p.production,
                "production_cost": p.spec.production_cost, "spec": self._spec_json[n.id],
                "sibling_set": list(n.sibling_set), "status": n.status, "registered": n.id in self._fold.null,
                "null_id": n.null_id, "alpha_share": n.alpha_share,
                "evidence": (None if n.evidence is None
                             else {**asdict(n.evidence), "provenance": n.evidence.provenance()}),
                "adequacy": None if n.adequacy is None else asdict(n.adequacy),
                "claims": [asdict(c) for c in n.claims],
                "exposures": [{"purpose": pu, "observation_ids": list(ids)} for pu, ids in self._exposures[n.id]],
                "history": self._history[n.id],
            })
        edges = [{"parent": n.parent_id, "child": n.id, "move": n.proposal.move}
                 for n in self._nodes.values() if n.parent_id is not None]
        out = {"schema": HYPOTHESIS_SCHEMA, "nodes": nodes, "edges": edges, "rejected": self._rejected,
               "incumbent": self._fold.incumbent, "handoff": self._handoff}
        return canonical_payload(out)[0]


class RecordedGraph(_Mutations):
    """A ``HypothesisGraph`` whose every mutation is one or more ``hypothesis`` records in ``store``.

    Each write is checked against the current fold first (an illegal event is
    never stored), appended as one batch, then applied to the inner
    ``MemoryGraph`` from the stored records only. Constructing it replays the
    investigation's existing records, so ``RecordedGraph(store, inv)`` and
    ``RecordedGraph.resume(store, inv)`` are the same; a log holding an illegal
    sequence raises ``DiscoveryError``. One writer per investigation is assumed.
    """

    def __init__(self, store: Store, investigation_id: str, *, grammar: Grammar | None = None) -> None:
        self.store = store
        self.investigation_id = investigation_id
        self._inner = MemoryGraph(grammar=grammar)
        for rec in store.records(investigation_id, KIND):
            self._inner.apply(rec.payload)

    @classmethod
    def resume(cls, store: Store, investigation_id: str, *, grammar: Grammar | None = None) -> "RecordedGraph":
        return cls(store, investigation_id, grammar=grammar)

    @property
    def _view(self) -> MemoryGraph:
        return self._inner

    def _write(self, payloads: list[dict]) -> None:
        clean = [canonical_payload(p)[0] for p in payloads]
        self._inner.check_all(clean)
        try:
            records = self.store.append_batch(self.investigation_id, [(KIND, p) for p in clean])
            for rec in records:
                self._inner.apply(rec.payload)
        except BaseException:
            # An interruption can happen after the store commits, during
            # projection or while returning the append response.
            recovered = MemoryGraph(grammar=self._inner._grammar)
            recovered._specs = dict(self._inner._specs)
            for rec in self.store.records(self.investigation_id, KIND):
                recovered.apply(rec.payload)
            self._inner = recovered
            raise

    def verify(self) -> bool:
        """The chain verifies, its hypothesis events fold legally, and the fold equals this graph."""
        return verify_log(self.store, self.investigation_id, expect=self.export())

    # --- reads delegate to the replayed state -----------------------------
    def node(self, node_id: str) -> Node:
        return self._inner.node(node_id)

    def nodes(self) -> list[Node]:
        return self._inner.nodes()

    def children(self, node_id: str) -> list[Node]:
        return self._inner.children(node_id)

    def parent(self, node_id: str) -> Node | None:
        return self._inner.parent(node_id)

    def live(self) -> list[Node]:
        return self._inner.live()

    def root_ids(self) -> list[str]:
        return self._inner.root_ids()

    def adopted(self) -> str | None:
        return self._inner.adopted()

    def handoff(self) -> dict | None:
        return self._inner.handoff()

    def rejected(self) -> list[dict]:
        return self._inner.rejected()

    def registered(self, node_id: str) -> bool:
        return self._inner.registered(node_id)

    def seen(self, node_id: str) -> set[str]:
        return self._inner.seen(node_id)

    def proposer_inputs(self, node_id: str) -> set[str]:
        return self._inner.proposer_inputs(node_id)

    def exposures(self, node_id: str) -> list[tuple[str, tuple[str, ...]]]:
        return self._inner.exposures(node_id)

    def inputs_hash(self, node_id: str) -> str:
        return self._inner.inputs_hash(node_id)

    def snapshot(self) -> GraphSnapshot:
        return self._inner.snapshot()

    def export(self) -> dict:
        return self._inner.export()


def verify_log(store: Store, investigation_id: str, *, expect: Mapping[str, Any] | None = None) -> bool:
    """True when the investigation's chain verifies and its ``hypothesis`` events replay legally
    (and, given ``expect``, the replayed export equals it)."""
    if not store.verify(investigation_id):
        return False
    graph = MemoryGraph()
    try:
        for rec in store.records(investigation_id, KIND):
            graph.apply(rec.payload)
    except DiscoveryError:
        return False
    return expect is None or graph.export() == canonical_payload(dict(expect))[0]
