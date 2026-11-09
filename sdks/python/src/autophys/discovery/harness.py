"""The discovery harness: the seams an investigation owns, glued to its data, store and budgets.

:class:`DiscoveryHarness` is what ``autophys.agent.Investigation`` delegates
every discovery action to, so the agent loop grows by a few dispatch lines.
It owns the grammar, the hypothesis graph and its exposure ledger, the scorer,
adequacy checker, belief and claim rules, the candidate generator and
designer, memory, the search, authorisation and escalation policies, and a
budget ledger. Design: ``autophys.project.docs/content/discovery-harness.md``.

What the harness enforces (design rules):

1. Identifiability: every scored node gets the project's identifiability
   rule on its fit; a node it does not identify is ``underdetermined``.
2. Adequacy: a node whose fit fails the adequacy check is ``inadequate``.
3. Fresh data: a claim test uses only train observations the ledger says are
   fresh for the node (never exposed to it, nor to its ancestors before it was
   proposed) or by another tool in the investigation, and not used by its
   null's fit. Policy facts use acquisition metadata and diagnostics already
   recorded by the tools that computed them.
4. Branch count: every child is registered with the claim rule (alpha wealth
   split across its batch) before any scoring.
5. Belief steers only: beliefs feed the search, the designer and ``facts``;
   ``supported`` comes from the claim rule.
6. Every transition is recorded: the graph's events are the store's
   ``hypothesis`` records; admissions, the escalation tier with its triggers
   and every budget debit travel in the step record (:meth:`step_trace`).
7. Measurement waits for a human: :meth:`value_measurement` values the
   proposal and the investigation turns it into a pending proposal.
9. The stop guard: :meth:`stop_reasons`.

The working model (``working_id``) is the adopted node, or the root before
anything is adopted: the graph's legal transitions (``types.TRANSITIONS``)
forbid adopting a node that has not been scored, so the root is not adopted at
construction. Rule 9 still requires an explicit adoption.
"""

from __future__ import annotations

import dataclasses
import math
import time
from collections import Counter
from copy import deepcopy
from typing import Any, Mapping, Sequence

from ..data import Observation, check_settings
from ..sensitivity import jacobian, report_from_jacobian
from ..simulator import BoundsError, SimulationBudgetExceeded, SimulationError, SimulationTimeout, Simulator
from .budget import Ledger, MeteredReasoner
from .exposure import MemoryLedger, RecordedLedger, observation_id
from .graph import MemoryGraph, RecordedGraph, node_id as make_node_id
from .types import (TRANSITIONS, BudgetExhausted, Candidate, DiscoveryError, MeasurementSpec, Node,
                    ObservableDecl, Proposal, Purpose, Triggers)

ROOT_PROPOSER = "root"
ROOT_MOVE = "select"
#: Shortest node-id prefix an action may use.
MIN_PREFIX = 6


class Refused(DiscoveryError):
    """A move the authorisation policy, the search policy or a rule refused; the reason is for the agent."""


class _MeteredGrammar:
    """The grammar every seam sees: compiled simulators charge the investigation's simulation budget.

    It also compiles a spec whose observables were extended without its text
    (``designer.compile_for`` does ``dataclasses.replace(spec, observables=...)``,
    which ``FormulaGrammar`` refuses because the text is authoritative): the
    extra observables are appended to the text as ``observe`` lines and re-parsed.
    Compiled simulators use the investigation's fixed parameters and wall-clock limit (``timeout_s``).
    """

    def __init__(self, grammar: Any, budget: Any = None, timeout_s: float | None = None, *,
                 fixed: Mapping[str, float] | None = None) -> None:
        self.inner = grammar
        self.budget = budget
        self.timeout_s = timeout_s
        self.fixed = dict(fixed or {})
        self.name = grammar.name
        self.version = grammar.version

    def parse(self, text: str):
        return self.inner.parse(text)

    def canonical(self, spec):
        return self.inner.canonical(spec)

    def check_dimensions(self, spec):
        return self.inner.check_dimensions(spec)

    def refinements(self, spec):
        return self.inner.refinements(spec)

    def compile(self, spec, catalogue=None) -> Simulator:
        guard = {} if self.timeout_s is None else {"timeout_s": self.timeout_s}
        try:
            sim = self.inner.compile(spec, catalogue, **guard)
        except DiscoveryError:
            if not spec.text:
                raise
            base = self.inner.parse(spec.text)
            have = {o.channel for o in base.observables}
            extra = [o for o in spec.observables if o.channel not in have]
            if not extra or len(base.observables) + len(extra) != len(spec.observables):
                raise
            sim = self.inner.compile(self.inner.parse(spec.text.rstrip("\n") + "\n" + observe_line(*extra)),
                                     catalogue, **guard)
        fixed = {k: v for k, v in self.fixed.items() if k in sim.params}
        if fixed:
            timeout_guard = sim.timeout_guard
            sim = sim.with_fixed(**fixed)
            sim.timeout_guard = timeout_guard
        sim.budget = self.budget
        return sim


def observe_line(*observables: ObservableDecl) -> str:
    out = []
    for o in observables:
        extra = f" noise {o.noise}" if o.noise != "declared" else ""
        extra += f" cost {o.cost_hours:g}" if o.cost_hours else ""
        out.append(f"observe {o.channel} [{o.unit}] = {o.expression}{extra}")
    return "\n".join(out) + "\n"


def _start(sim: Simulator, *sources: Mapping[str, float] | None) -> dict[str, float]:
    """A full, in-bounds start: the first source naming each parameter, else 0 or the box midpoint."""
    out = {}
    for name, ps in sim.params.items():
        value = next((float(s[name]) for s in sources if s and name in s and math.isfinite(float(s[name]))), None)
        if value is None:
            value = 0.0 if ps.lo < 0 < ps.hi else (math.sqrt(ps.lo * ps.hi) if ps.lo > 0 else 0.5 * (ps.lo + ps.hi))
        out[name] = min(max(value, ps.lo), ps.hi)
    return out


class DiscoveryHarness:
    """See the module docstring. Built by :func:`autophys.discovery.config.build`."""

    def __init__(self, config: Any, project: Any, dataset: Any, store: Any, investigation_id: str, *,
                 seed: int = 0, reasoner: Any = None, resume: bool = False, call_budget: Any = None,
                 limits: Mapping[str, float | None] | None = None,
                 fixed: Mapping[str, float] | None = None) -> None:
        from .config import DEFAULT_SCORE_TIMEOUT_S, DEFAULT_SIMULATION_TIMEOUT_S, resolve, root_text

        self.budget = Ledger(limits or {})
        seams = resolve(config, experiments=project.simulator.experiments, seed=seed,
                        reasoner=self.meter_reasoner(reasoner) if reasoner is not None else None)
        self.config, self.project, self.dataset, self.store = config, project, dataset, store
        self.investigation_id, self.seed = investigation_id, seed
        self.raw_grammar = seams["grammar"]
        self.timeout_s = float(getattr(config, "simulation_timeout_s", DEFAULT_SIMULATION_TIMEOUT_S))
        self.score_timeout_s = float(getattr(config, "score_timeout_s", DEFAULT_SCORE_TIMEOUT_S))
        self.grammar = _MeteredGrammar(self.raw_grammar, call_budget, self.timeout_s, fixed=fixed)
        for key in ("proposer", "scorer", "adequacy", "belief", "claim", "generator", "memory", "search",
                    "authorization", "escalation"):
            setattr(self, key, seams[key])
        self._designer = seams["designer"]
        if config.graph == "recorded":
            self.graph = RecordedGraph(store, investigation_id, grammar=self.raw_grammar)
            self.ledger = RecordedLedger(store, investigation_id, self.graph)
        else:
            if resume:
                raise DiscoveryError("discovery.graph 'memory' keeps no records and cannot be resumed; use 'recorded'")
            self.graph = MemoryGraph(grammar=self.raw_grammar)
            self.ledger = MemoryLedger(self.graph)
        self.tier = "worker"
        self.last_rejected = 0
        self.notes: list[dict] = []
        self.design: list[dict] = []
        self._debits: list[list] = []
        self._usage: dict[tuple[str, str], int] = {}
        self._trace: dict[str, Any] = {}
        self._belief_fp: tuple | None = None
        self.steps_without_belief_change = 0
        self._compiled: dict[str, Simulator] = {}
        self._calls = 0

        self.root_spec = self.raw_grammar.parse(root_text(config, project.simulator.name))
        problems = self.raw_grammar.check_dimensions(self.root_spec)
        if problems:
            raise DiscoveryError("the root structure is dimensionally inconsistent: " + "; ".join(problems))
        canon = self.raw_grammar.canonical(self.root_spec)
        self.root_id = make_node_id(canon, None, ROOT_MOVE, ROOT_PROPOSER)
        if resume:
            self._replay_hypotheses()
        elif not any(n.id == self.root_id for n in self.graph.nodes()):
            root = Proposal(None, ROOT_MOVE, self.root_spec, "root hypothesis", ROOT_PROPOSER, "root")
            self.graph.add_batch([(root, canon)], register=self.claim.register)

    # --- resume -----------------------------------------------------------
    def _replay_hypotheses(self) -> None:
        """Restore registrations and each e-process's alpha debit from the hypothesis events."""
        tested: set[tuple[str, str]] = set()
        for rec in self.store.records(self.investigation_id, "hypothesis"):
            p = rec.payload
            if p.get("event") == "registered":
                node = self.graph.node(p["node_id"])
                self.claim.register(node.id, p.get("null_id"), max(1, len(node.sibling_set)))
                if node.proposal.move == "structure" and node.parent_id is not None:
                    self.budget.record_actual("openness", 1, node.proposal.proposer_id, replay=True)
            elif p.get("event") == "claim_tested":
                key = (p["node_id"], p["rule_id"])
                if key not in tested and p["alpha_spent"] > 0:
                    self.budget.record_actual("alpha", p["alpha_spent"], "test_claim", replay=True)
                tested.add(key)
        if self.root_id not in {n.id for n in self.graph.nodes()}:
            raise DiscoveryError("the recorded hypothesis graph has no node for this project's root structure")

    def record_diagnostic(self, name: str, value: dict) -> None:
        self.graph.record_diagnostic(name, self.dataset.version, value)
        self.restore_diagnostic(name, value)

    def restore_diagnostic(self, name: str, value: dict) -> None:
        if name == "design":
            self.design = deepcopy(value["top"])
        elif name == "recall":
            self.notes = deepcopy(value["notes"])
        elif name == "proposal_count":
            self.last_rejected = value["rejected"]
        elif name == "escalation":
            self.tier = value["tier"]

    def replay_step(self, step: Mapping[str, Any]) -> None:
        """Restore the accounting and belief trace from one step record."""
        trace = step.get("discovery") or {}
        for kind, amount, by in trace.get("debits", []):
            if not trace.get("accounted") and kind not in ("alpha", "openness", "experiment_hours"):
                self.budget.record_actual(kind, float(amount), by, replay=True)
        if "belief_fp" in trace:
            self._belief_fp = tuple(tuple(x) for x in trace["belief_fp"])
            self.steps_without_belief_change = int(trace.get("still", 0))

    # --- identity and the working model ------------------------------------
    def resolve(self, node_id: Any) -> Node:
        if not isinstance(node_id, str) or not node_id:
            raise DiscoveryError("node_id must be a non-empty string")
        ids = [n.id for n in self.graph.nodes()]
        if node_id in ids:
            return self.graph.node(node_id)
        hits = [i for i in ids if i.startswith(node_id)] if len(node_id) >= MIN_PREFIX else []
        if len(hits) != 1:
            raise DiscoveryError(f"unknown node {node_id!r}" if not hits else f"node prefix {node_id!r} is ambiguous")
        return self.graph.node(hits[0])

    def working_id(self) -> str:
        return self.graph.adopted() or self.root_id

    @staticmethod
    def model_key(node_id: str) -> str:
        """The investigation's model-variant name for a node (``run`` records carry it)."""
        return "incumbent:" + node_id[:12]

    def node_for_key(self, key: str) -> Node:
        if not key.startswith("incumbent:"):
            raise DiscoveryError(f"{key!r} is not a discovery model key")
        return self.resolve(key.split(":", 1)[1])

    def simulator(self, node_id: str) -> Simulator:
        """The cached simulator of a node with the project's catalogue."""
        if node_id not in self._compiled:
            spec = self.graph.node(node_id).proposal.spec
            self._compiled[node_id] = self.grammar.compile(spec, catalogue=self.project.simulator.experiments)
        return self._compiled[node_id]

    def incumbent_simulator(self) -> Simulator:
        return self.simulator(self.working_id())

    def initial_params(self, sim: Simulator, node_id: str) -> dict[str, float] | None:
        """Starting values for fitting ``node_id``: the recorded handoff, else its evidence, else the project's."""
        handoff = self.graph.handoff()
        node = self.graph.node(node_id)
        sources = []
        if handoff and handoff["node_id"] == node_id:
            sources.append(handoff["params"])
        if node.evidence is not None:
            sources.append(node.evidence.params)
        if not sources:
            return None
        return _start(sim, *sources, self.project.initial)

    # --- budget and the step trace ------------------------------------------
    def debit(self, kind: str, amount: float, by: str) -> None:
        if amount <= 0:
            return
        self.budget.debit(kind, float(amount), by)
        self._debits.append([kind, float(amount), by])

    def meter_reasoner(self, reasoner: Any) -> MeteredReasoner:
        return MeteredReasoner(reasoner, self.budget, tier=getattr(reasoner, "tier", "worker"),
                               record=self.record_usage)

    def record_usage(self, resource: str, amount: int, by: str) -> None:
        """Write the charge independently of the step, which may never reach its result."""
        if not amount:
            return
        self.graph.record_spend(resource, amount, by)
        key = (resource, by)
        self._usage[key] = self._usage.get(key, 0) + amount
        self.budget.record_actual(resource, amount, by)

    def note(self, **fields: Any) -> None:
        self._trace.update(fields)

    def step_trace(self) -> dict:
        """What this step must record (rule 6): debits, admissions, the tier, belief progress. Resets."""
        usage = [[resource, amount, by] for (resource, by), amount in self._usage.items()]
        out = {**self._trace, "debits": self._debits + usage, "accounted": True, "tier": self.tier,
               "belief_fp": [list(x) for x in (self._belief_fp or ())], "still": self.steps_without_belief_change}
        self._debits, self._usage, self._trace = [], {}, {}
        return out

    def observe_step(self) -> None:
        """After every step: count steps without a belief change (an escalation trigger)."""
        beliefs = self.belief.update(self.graph.snapshot())
        fp = tuple(sorted((k, round(b.mass, 9)) for k, b in beliefs.items()))
        self.steps_without_belief_change = self.steps_without_belief_change + 1 if fp == self._belief_fp else 0
        self._belief_fp = fp

    def _admit(self, actor: str, move: str, cost: Mapping[str, float]):
        adm = self.authorization.admit(actor, move, cost, self.graph.snapshot(), self.budget)
        self.note(admission={"move": move, "allowed": adm.allowed, "needs_approval": adm.needs_approval,
                             "reason": adm.reason, "cost": dict(cost), "policy": self.authorization.id})
        if not adm.allowed:
            raise Refused(f"{move} move refused: {adm.reason}")
        return adm

    def expose(self, purpose: Purpose, observations: Sequence[Observation]) -> None:
        """Record analyst access before reading data, including access that ends in a tool failure."""
        self.ledger.record_observations(self.working_id(), purpose, observations, shared=True)

    # --- actions ----------------------------------------------------------
    def score(self, train: Sequence[Observation], seed: int) -> dict:
        """Evidence, adequacy and identifiability on every live node not yet scored on ``train``.

        One call has a wall-clock budget, ``discovery.score_timeout_s`` (OQ-7): the first structure is
        always scored; once the budget is spent no further structure is started, the result carries the
        partial scores with ``score_timeout: true`` and the ids left ``unscored`` (still live, not retired),
        and the step trace records the budget, the elapsed time and both counts.
        """
        if not train:
            raise Refused("no train observations to score on")
        ids = Counter(observation_id(o) for o in train)
        live = [node for node in self.graph.live() if self.graph.registered(node.id)]
        pending = [node for node in sorted(live, key=lambda n: (n.parent_id is not None, n.id))
                   if node.evidence is None or node.adequacy is None or Counter(node.evidence.observation_ids) != ids]
        if pending:
            self.expose("score", train)
        rows: list[dict] = []
        unscored: list[str] = []
        started = time.monotonic()
        for i, node in enumerate(pending):
            if rows and time.monotonic() - started > self.score_timeout_s:
                unscored = [n.id for n in pending[i:]]
                break
            rows.append(self._score_one(node, train, seed + len(rows)))
        beliefs = self.belief.update(self.graph.snapshot())
        for row in rows:
            row["belief"] = beliefs[row["id"]].mass if row["id"] in beliefs else 0.0
        out = {"scored": rows, "up_to_date": len(live) - len(pending), "scorer": self.scorer.id,
               "adequacy": self.adequacy.id}
        if unscored:
            out.update({"score_timeout": True, "unscored": unscored})
            self.note(score_timeout={"limit_s": self.score_timeout_s, "elapsed_s": time.monotonic() - started,
                                     "scored": len(rows), "unscored": len(unscored)})
        return out

    def _score_one(self, node: Node, train: Sequence[Observation], seed: int) -> dict:
        spec = node.proposal.spec
        row: dict[str, Any] = {"id": node.id, "name": spec.name}
        guard = None
        try:
            sim = self.grammar.compile(spec)
            # A fit swallows a failed trial point, so a stiff structure would pay the limit on every call:
            # after its first timeout, every later call of this scoring fails at once and the fit fails.
            guard = getattr(sim, "timeout_guard", None)
            if guard is not None:
                guard.sticky = True
            parent = self.graph.parent(node.id)
            initial = _start(sim, node.evidence.params if node.evidence else None,
                             parent.evidence.params if parent is not None and parent.evidence else None,
                             self.project.initial)
            ev = self.scorer.score(spec, sim, train, seed=seed, node_id=node.id, initial=initial)
            if guard is not None and guard.timeouts:
                raise SimulationTimeout(f"{spec.name}: a simulation exceeded the {guard.limit:g} s wall-clock "
                                        "limit during the fit")
        except SimulationBudgetExceeded:
            raise
        except (SimulationError, BoundsError, DiscoveryError, ValueError) as e:
            if guard is not None and guard.timeouts:
                row["timeouts"] = guard.timeouts
                self.note(timeouts=int(self._trace.get("timeouts", 0)) + guard.timeouts)
            row["error"] = f"scoring failed: {e}"[:300]
            if node.id != self.root_id and node.id != self.graph.adopted():
                self.graph.set_status(node.id, "retired", row["error"])
                row["status"] = "retired"
            return row
        try:
            adequacy = self.adequacy.check(spec, sim, ev.params, train, seed=seed, node_id=node.id)
        except (DiscoveryError, SimulationError) as e:
            # The score is usable as a starting point, but supersedes every
            # verdict on the old parameters. With no check it must be retried.
            self.graph.attach_evidence(node.id, ev)
            return {**row, "adequacy_error": str(e)[:300]}
        try:
            report = report_from_jacobian(sim.param_names, jacobian(sim, ev.params, train), self.project.stop.rule,
                                          ev.params)
            non_identified = list(report.non_identified)
        except SimulationError as e:
            self.graph.attach_evidence(node.id, ev)
            return {**row, "identifiability_error": str(e)[:300]}
        status = node.status
        scored_status = status if status in ("adopted", "supported") else "scored"
        verdict = None
        if not adequacy.passed:
            verdict = ("inadequate", f"{adequacy.checker_id} p={adequacy.p_value:.3g}")
        elif non_identified:
            verdict = ("underdetermined", "not identified: " + ", ".join(non_identified))
        self.graph.attach_assessment(node.id, ev, adequacy,
                                     verdict if verdict and verdict[0] in TRANSITIONS[scored_status] else None)
        row.update({"status": self.graph.node(node.id).status, "previous_status": status,
                    "log_evidence": ev.log_evidence, "chi2_per_n": ev.chi2_per_n, "n_params": ev.n_params,
                    "adequacy_passed": adequacy.passed, "adequacy_p": adequacy.p_value,
                    "non_identified": non_identified})
        return row

    def propose(self, k: int, actor: str) -> dict:
        """``propose_model``: the search policy picks the node, the proposer refines it (move ``structure``)."""
        from .proposer import proposals_needed, unique_refinements

        k = proposals_needed(k)
        left = self.budget.left("openness")
        if left is not None:  # the openness meter caps the batch; nothing left ends the run (budget_exhausted)
            if left < 1:
                spent = self.budget.spent("openness")
                raise BudgetExhausted(f"propose_model: the openness budget is spent ({spent:g})")
            k = min(k, int(left))
        snapshot = self.graph.snapshot()
        step = self.search.next(snapshot, self.belief.update(snapshot), self.budget)
        self.note(search={"kind": step.kind, "node_id": step.node_id, "reason": step.reason})
        if step.kind != "expand" or step.node_id is None:
            hint = {"score": "call score_hypotheses first", "claim": "test_claim first",
                    "design": "every live node is expanded: rank_discriminating or request data",
                    "stop": "stop"}.get(step.kind, "")
            target = f" {step.node_id}" if step.node_id else ""
            raise Refused(f"the search policy chose {step.kind}{target} ({step.reason}); {hint}")
        k = min(k, self.search.remaining_children(snapshot, step.node_id))
        adm = self._admit(actor, "structure", {"openness": float(k)})
        node = self.graph.node(step.node_id)
        saw = node.evidence.observation_ids if node.evidence is not None else ()
        self.ledger.record(node.id, "propose", saw)
        context = {}
        if node.evidence is not None:
            context = {"chi2_per_n": f"{node.evidence.chi2_per_n:.6g}",
                       "fitted": ", ".join(f"{k}={v:.6g}" for k, v in sorted(node.evidence.params.items()))}
        proposals, rejected, trace = self.proposer.propose(snapshot, node.id, node.adequacy, k,
                                                           grammar=self.raw_grammar, context=context)
        for raw, reason in rejected:
            self.graph.reject(node.id, raw, reason, self.proposer.id)
        novel = unique_refinements(snapshot, self.raw_grammar)
        unique = [p for p in proposals if novel(p.spec)]
        batch = unique[:k]
        # Prepare claim wealth on a copy. Publish it only once the graph has both the children and their shares.
        claim = deepcopy(self.claim)
        new = self.graph.add_batch([(p, self.raw_grammar.canonical(p.spec)) for p in batch],
                                   register=claim.register)
        self.claim = claim
        self.debit("openness", float(len(new)), actor)
        self.record_diagnostic("proposal_count", {"rejected": len(rejected)})
        self.note(proposer={"id": self.proposer.id, **{k: v for k, v in trace.items() if k != "messages"}})
        return {"expanded": node.id, "expanded_name": node.proposal.spec.name, "admission": adm.reason,
                "proposed": [{"id": i, "name": self.graph.node(i).proposal.spec.name,
                              "production": self.graph.node(i).proposal.production,
                              "alpha_share": self.graph.node(i).alpha_share} for i in new],
                "duplicates": trace.get("duplicates", 0) + len(proposals) - len(unique), "rejected": len(rejected)}

    def adopt(self, node_id: Any, actor: str) -> dict:
        """``adopt``: the recorded incumbent handoff (move ``select``, DH-9)."""
        node = self.resolve(node_id)
        adm = self._admit(actor, "select", {})
        if node.evidence is None:
            raise Refused(f"{node.id} has no score yet: call score_hypotheses first")
        if node.adequacy is None:
            raise Refused(f"{node.id} needs a completed check: call score_hypotheses first")
        if "adopted" not in TRANSITIONS[node.status] or node.id == self.graph.adopted():
            raise Refused(f"{node.id} is {node.status}" + (" and already the incumbent"
                                                          if node.id == self.graph.adopted() else
                                                          "; only a scored node can be adopted"))
        previous = self.graph.adopted()
        self.graph.adopt(node.id)
        handoff = self.graph.handoff() or {}
        return {"adopted": node.id, "name": node.proposal.spec.name, "previous": previous,
                "params": handoff.get("params", {}), "admission": adm.reason}

    def test_claim(self, node_id: Any, train: Sequence[Observation], seed: int) -> dict:
        """``test_claim``: the claim rule on fresh train observations; ``supported`` when the rule says so."""
        node = self.resolve(node_id)
        if node.null_id is None:
            raise Refused(f"{node.id} is a root: it has no null to test against; test a refinement")
        null = self.graph.node(node.null_id)
        if node.evidence is None or null.evidence is None:
            raise Refused("both the node and its null need a score first: call score_hypotheses")
        if node.adequacy is None or null.adequacy is None:
            raise Refused("both the node and its null need completed checks: call score_hypotheses")
        blocked = set(null.evidence.observation_ids)
        fresh = [o for o in self.ledger.fresh_for(node.id, train) if observation_id(o) not in blocked]
        if not fresh:
            raise Refused(f"no observation is fresh for {node.id}: request an experiment and test before rescoring")
        alpha = self.claim.test_cost(node)
        with self.budget.reserve("alpha", alpha, "test_claim"):
            claim = self.claim.test(node, null, self.grammar, fresh, seed=seed)
            tested = dataclasses.replace(node, claims=[*node.claims, claim])
            rivals = [self.graph.node(s) for s in node.sibling_set if s != node.id]
            supported = self.claim.supported(tested, rivals)
            reason = None
            if supported and "supported" in TRANSITIONS[node.status]:
                reason = f"cumulative e {self.claim.cumulative_e(tested):.6g} >= 1/{node.alpha_share:.6g} on fresh data"
            self.graph.attach_claim(node.id, claim, shared=True, support_reason=reason)
        if alpha > 0:
            self._debits.append(["alpha", alpha, "test_claim"])
        node = self.graph.node(node.id)
        return {"node_id": node.id, "null_id": null.id, "e_value": claim.e_value,
                "cumulative_e": self.claim.cumulative_e(node), "alpha_share": node.alpha_share,
                "threshold": (1.0 / node.alpha_share) if node.alpha_share > 0 else None,
                "fresh": [observation_id(o) for o in fresh], "supported": supported,
                "status": self.graph.node(node.id).status, "rule": self.claim.id}

    def rank(self, train: Sequence[Observation], noise: Mapping[str, float],
             limits: Mapping[str, int | None], seed: int) -> dict:
        """``rank_discriminating``: candidates from the catalogue, ranked by the designer over live hypotheses."""
        snapshot = self.graph.snapshot()
        cands = self.generator.candidates(snapshot, self.project.catalog, limits)
        if not cands:
            raise Refused("no catalogue experiment has runs left")
        self.expose("design", train)
        designer = self._designer(list(train))
        ranked = designer.rank(cands, self.graph.snapshot(), self.belief.update(snapshot), self.grammar,
                               dict(noise), seed=seed)
        rows = [{"candidate": r.candidate.name, "score": float(r.score),
                 "discriminates": list(r.discriminates) if r.discriminates else None,
                 "cost_hours": float(r.candidate.cost_hours)} for r in ranked]
        self.record_diagnostic("design", {"top": rows[:3]})
        return {"designer": designer.id, "top": rows[:3], "ranking": rows[:10]}

    def value_measurement(self, channel: str, expression: str, unit: str, settings: Mapping[str, Any],
                          description: str, train: Sequence[Observation], noise: Mapping[str, float],
                          actor: str, seed: int) -> tuple[MeasurementSpec, dict]:
        """``propose_measurement``: a typed spec, checked by the grammar, valued by the designer (rule 7)."""
        check_settings(f"measurement:{channel}", settings)
        obs = ObservableDecl(channel=channel, expression=expression, unit=unit)
        working = self.graph.node(self.working_id()).proposal.spec
        if channel in {o.channel for o in working.observables}:
            raise Refused(f"channel {channel!r} is already observed; a measurement adds a new observable")
        extended = self.raw_grammar.parse(working.text.rstrip("\n") + "\n" + observe_line(obs))
        problems = self.raw_grammar.check_dimensions(extended)
        if problems:
            raise Refused("the measurement's observable is inconsistent: " + "; ".join(problems))
        spec = MeasurementSpec(obs, dict(settings), description)
        adm = self._admit(actor, "measurement", {"experiment_hours": float(obs.cost_hours)})
        value: dict[str, Any] = {"needs_approval": True, "admission": adm.reason}
        cand = Candidate(f"measurement:{channel}", dict(settings), float(obs.cost_hours), spec)
        self.expose("design", train)
        try:
            (ranked,) = self._designer(list(train)).rank([cand], self.graph.snapshot(),
                                                          self.belief.update(self.graph.snapshot()),
                                                          self.grammar, dict(noise), seed=seed)
            value.update(score=float(ranked.score),
                         discriminates=list(ranked.discriminates) if ranked.discriminates else None)
        except (DiscoveryError, SimulationError, BoundsError, ValueError, KeyError) as e:
            value.update(score=None, valuation_error=str(e)[:300])
        return spec, value

    def recall(self, query: str) -> dict:
        notes = self.memory.recall(query, 3)
        rows = [{"source": n.source, "text": n.text[:300], "score": float(n.score)} for n in notes]
        self.record_diagnostic("recall", {"notes": rows})
        return {"memory": self.memory.id, "notes": rows}

    def escalate(self, reason: str) -> dict:
        """Ask the escalation policy for a tier from measured triggers; the tier is recorded, not acted on."""
        working = self.graph.node(self.working_id())
        triggers = Triggers(adequacy_failed=working.adequacy is not None and not working.adequacy.passed,
                            steps_without_belief_change=self.steps_without_belief_change,
                            budget_fraction_used=float(self.budget.fraction_used()),
                            live_structures=len(self.graph.live()))
        previous = self.tier
        tier = self.escalation.tier(triggers, previous)
        fired = self.escalation.fired(triggers) if hasattr(self.escalation, "fired") else []
        out = {"tier": tier, "previous": previous, "triggers": dataclasses.asdict(triggers), "fired": fired,
               "reason": reason, "policy": self.escalation.id}
        self.record_diagnostic("escalation", out)
        self.note(escalation=deepcopy(out))
        return out

    # --- facts, stop and outcome --------------------------------------------
    def facts(self) -> dict:
        snapshot = self.graph.snapshot()
        beliefs = self.belief.update(snapshot)
        working = snapshot.node(self.working_id())

        def cumulative(n: Node) -> float | None:
            try:
                return float(self.claim.cumulative_e(n)) if n.claims else None
            except DiscoveryError:
                return None

        nodes = [{"id": n.id, "name": n.proposal.spec.name, "parent": n.parent_id, "status": n.status,
                  "belief": round(beliefs[n.id].mass, 6) if n.id in beliefs else 0.0,
                  "cumulative_e": cumulative(n),
                  "adequacy_passed": None if n.adequacy is None else n.adequacy.passed,
                  "chi2_per_n": None if n.evidence is None else n.evidence.chi2_per_n,
                  "n_children": len(snapshot.children(n.id))}
                 for n in sorted(snapshot.live(), key=lambda n: (n.parent_id is not None, n.proposal.spec.name))]
        return deepcopy({
            "incumbent": {"id": working.id, "name": working.proposal.spec.name,
                          "adopted": snapshot.adopted() == working.id},
            "nodes": nodes,
            "structures": len(snapshot.nodes()),
            "last_rejected": self.last_rejected,
            "censored": len(self.graph.rejected()),
            "budget": {k: {"spent": self.budget.spent(k), "limit": self.budget.limit(k)}
                       for k in ("steps", "simulations", "alpha", "openness", "experiment_hours")},
            "tier": self.tier,
            "recall": self.notes[:3],
            "design": self.design[:3],
        })

    def stop_reasons(self, structure: str, identified_ok: bool) -> list[str]:
        """Rule 9: the reasons ``stop(structure=...)`` cannot stand (empty when it can)."""
        try:
            node = self.resolve(structure)
        except DiscoveryError as e:
            return [f"structure: {e}"]
        reasons = []
        if node.id != self.graph.adopted():
            reasons.append(f"structure {node.id} is not the adopted incumbent ({self.graph.adopted() or 'none'})")
        if not any(c.rule_id == self.claim.id for c in node.claims):
            reasons.append(f"structure {node.id} was never tested on fresh data")
        rivals = [self.graph.node(s) for s in node.sibling_set if s != node.id]
        try:
            supported = self.claim.supported(node, rivals)
        except DiscoveryError as e:
            supported = False
            reasons.append(f"claim rule: {e}")
        if not supported:
            reasons.append(f"structure {node.id} is not supported by the claim rule ({self.claim.id})")
        if node.adequacy is None or not node.adequacy.passed:
            reasons.append(f"structure {node.id} has not passed the adequacy check")
        if not identified_ok:
            reasons.append(f"structure {node.id}: the incumbent fit is not identified by the rule")
        return reasons

    def outcome_fields(self) -> dict:
        return {"structures_tried": len(self.graph.nodes()), "alpha_spent": float(self.budget.spent("alpha")),
                "censored_proposals": len(self.graph.rejected())}

    def remember(self) -> None:
        self.memory.remember(self.graph.export(), source=self.investigation_id)


def budget_limits(project: Any, config: Any) -> dict[str, float | None]:
    """The ledger's limits from the project budgets and the discovery config."""
    b = project.budgets
    out = {"steps": float(b.max_steps), "simulations": float(b.max_simulations),
           "experiment_hours": None if b.max_test_hours is None else float(b.max_test_hours),
           "alpha": float(config.alpha), "openness": float(config.structure_budget), "tokens": None}
    out.update(getattr(config, "limits", None) or {})  # an explicit discovery.limits wins (bench equalisation)
    return out


__all__ = ["BudgetExhausted", "DiscoveryHarness", "Refused", "budget_limits", "observe_line"]
