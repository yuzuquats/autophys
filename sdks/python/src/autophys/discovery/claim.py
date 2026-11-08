"""Claim rules: the only confidence that reaches ``supported`` (design rules 3-5, DH-5, DH-7, review R2/G3).

``EProcessRule`` gates support with an e-process on fresh data against a
registered null, with the alpha wealth split across branches before any
scoring, so the number of structures tried is in the arithmetic.

**The e-value (DH-7, agent choice).** A plug-in prequential likelihood ratio::

    e = L_node(fresh | theta_node) / L_null(fresh | theta_null)

where both parameter vectors come from ``Evidence.params``, fitted on data seen
*before* ``fresh`` (the rule refuses fresh observations that either fit used).
Under the null at ``theta_null``, ``E[e] = 1`` exactly, so ``e`` is an e-value
for that simple null and products over sequential fresh batches form a test
martingale (Ville: ``P(sup prod e >= 1/a) <= a``). Against the *composite*
null (the null structure at its true parameters) it is only approximately
valid: with ``m`` the true mean, ``a`` and ``b`` the two plug-in predictions,
``E[e] = exp((a - b) . (m - b) / sigma**2)`` per sample, which is close to 1
when ``theta_null`` is well estimated; the false-support simulation in
``tests/discovery/test_claim.py`` measures the actual rate.

**Alpha wealth (agent choice).** A root has no null and no test; its wealth is
``alpha`` and all of it is a pool for its children. A batch of ``k`` children
registered under a parent receives ``batch_fraction`` of the parent's
remaining pool, split equally, so later batches always have wealth left and
the sum over any number of batches never exceeds the pool. A non-root child
with wealth ``w`` tests itself at ``alpha_share = own_fraction * w`` and keeps
the rest as the pool for its own children. Every test therefore spends a
disjoint piece of ``alpha``: by the union bound the probability that *any*
node is falsely supported is at most ``alpha`` (given valid e-values).

**Support (G3, agent choice).** ``supported(node, rivals)`` requires the
cumulative e-value to reach ``1 / alpha_share``, the node to have passed an
adequacy check (rule 2) and not be ``underdetermined`` (rule 1), and no live
rival to hold a larger cumulative e-value against the shared null. G3 asked
for rejection of every live rival; that needs pairwise tests the rule cannot
run without the caller's fresh data, so ``pairwise_e`` is provided for the
caller to run them and this approximation is what ``supported`` checks.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence

from ..data import Observation
from ..simulator import BoundsError, SimulationError
from .evidence import gaussian_log_likelihood, observation_ids
from .types import Claim, DiscoveryError, Grammar, Node

#: exp() overflows near 709; e-values are stored as floats in JSON records.
MAX_LOG_E = 700.0
#: Statuses that can never be supported (rules 1 and 2; dead nodes).
UNSUPPORTABLE = ("refuted", "retired", "underdetermined", "inadequate")
DEAD = ("refuted", "retired")


def _e(log_e: float) -> float:
    return math.exp(max(min(log_e, MAX_LOG_E), -MAX_LOG_E)) if log_e != -math.inf else 0.0


@dataclass
class _Registration:
    null_id: str | None
    wealth: float
    alpha_share: float  # the node's own test level
    pool: float  # what is left for its children's batches
    batch_each: float = 0.0
    batch_k: int = 0
    batch_slots: int = 0


class EProcessRule:
    """E-process claims on fresh data; see the module docstring for the construction and its validity."""

    id = "e-process"

    def __init__(self, alpha: float = 0.05, version: str = "1", *, batch_fraction: float = 0.5,
                 own_fraction: float = 0.5, require_adequacy: bool = True) -> None:
        if not 0 < alpha < 1 or not 0 < batch_fraction <= 1 or not 0 < own_fraction <= 1:
            raise ValueError("need 0 < alpha < 1, 0 < batch_fraction <= 1 and 0 < own_fraction <= 1")
        self.alpha = alpha
        self.version = version
        self.batch_fraction = batch_fraction
        self.own_fraction = own_fraction
        self.require_adequacy = require_adequacy
        self._reg: dict[str, _Registration] = {}

    # --- registration (alpha wealth) -----------------------------------------
    def register(self, node_id: str, null_id: str | None, siblings: int) -> float:
        """Allot ``node_id`` its test level from its null's pool; idempotent per node.

        Children of one batch must be registered consecutively under the same
        null with the same ``siblings`` count; the batch's wealth is taken from
        the null's pool when its first member registers.
        """
        if node_id in self._reg:
            if self._reg[node_id].null_id != null_id:
                raise DiscoveryError(f"{node_id} is already registered against {self._reg[node_id].null_id!r}")
            return self._reg[node_id].alpha_share
        if siblings < 1:
            raise DiscoveryError("a batch has at least one sibling")
        if null_id is None:
            # a root: no null, no own test; all of alpha is its children's pool
            self._reg[node_id] = _Registration(None, self.alpha, self.alpha, self.alpha)
            return self.alpha
        parent = self._reg.get(null_id)
        if parent is None:
            raise DiscoveryError(f"register the null {null_id} before its children")
        if parent.batch_slots == 0:
            amount = parent.pool * self.batch_fraction
            parent.pool -= amount
            parent.batch_each, parent.batch_k, parent.batch_slots = amount / siblings, siblings, siblings
        elif parent.batch_k != siblings:
            raise DiscoveryError(f"{null_id} has an open batch of {parent.batch_k}; register its remaining "
                                 f"{parent.batch_slots} children before a batch of {siblings}")
        parent.batch_slots -= 1
        wealth = parent.batch_each
        share = wealth * self.own_fraction
        self._reg[node_id] = _Registration(null_id, wealth, share, wealth - share)
        return share

    def alpha_share(self, node: Node) -> float:
        if node.alpha_share > 0:
            return node.alpha_share
        reg = self._reg.get(node.id)
        return reg.alpha_share if reg is not None and reg.null_id is not None else 0.0

    def _null_id(self, node: Node) -> str | None:
        if node.null_id is not None:
            return node.null_id
        reg = self._reg.get(node.id)
        return reg.null_id if reg is not None else None

    def test_cost(self, node: Node) -> float:
        return 0.0 if any(c.rule_id == self.id for c in node.claims) else self.alpha_share(node)

    # --- testing -------------------------------------------------------------
    def _log_lr(self, a: Node, b: Node, grammar: Grammar, fresh: Sequence[Observation], *,
                b_is_null: bool) -> tuple[float, tuple[str, ...]]:
        if not fresh:
            raise DiscoveryError("a claim test needs fresh observations")
        for n in (a, b):
            if n.evidence is None or not n.evidence.params:
                raise DiscoveryError(f"{n.id}: test_claim needs a score on seen data first")
        ids = observation_ids(fresh)
        if len(set(ids)) != len(ids):
            raise DiscoveryError("a claim batch contains duplicate observation ids")
        seen = set(a.evidence.observation_ids) | set(b.evidence.observation_ids)
        if b_is_null:  # an e-process multiplies fresh batches; a batch already in a claim is not fresh
            for c in a.claims:
                if c.rule_id == self.id:
                    seen |= set(c.observation_ids)
        reused = sorted(seen.intersection(ids))
        if reused:
            raise DiscoveryError(f"{a.id}: observations {reused} are not fresh (seen by a fit or an earlier claim)")
        try:
            sim_b = grammar.compile(b.proposal.spec)
            ll_b = gaussian_log_likelihood(sim_b, b.evidence.params, fresh)
        except (SimulationError, BoundsError) as exc:
            what = "the null" if b_is_null else "the rival"
            raise DiscoveryError(f"{b.id}: {what} cannot predict the fresh data: {exc}") from exc
        try:
            sim_a = grammar.compile(a.proposal.spec)
            ll_a = gaussian_log_likelihood(sim_a, a.evidence.params, fresh)
        except BoundsError as exc:
            raise DiscoveryError(f"{a.id}: its evidence params do not fit its compiled model: {exc}") from exc
        except SimulationError:
            ll_a = -math.inf  # a model that cannot predict earns no evidence; e = 0 is conservative
        return ll_a - ll_b, ids

    def test(self, node: Node, null: Node | None, grammar: Grammar, fresh: Sequence[Observation], *,
             seed: int = 0) -> Claim:
        expected = self._null_id(node)
        if expected is None:
            raise DiscoveryError("a root hypothesis has no null; claims attach to refinements")
        if null is None or null.id != expected:
            raise DiscoveryError(f"{node.id} is registered against {expected}; pass that node as the null")
        log_e, ids = self._log_lr(node, null, grammar, fresh, b_is_null=True)
        return Claim(node.id, null.id, _e(log_e), self.test_cost(node), ids, self.id, self.version)

    def pairwise_e(self, node: Node, rival: Node, grammar: Grammar, fresh: Sequence[Observation]) -> float:
        """``L_node / L_rival`` on ``fresh`` at both nodes' seen-data params: the test G3 asks for.

        Not recorded and not part of ``supported``; the caller decides how to
        spend alpha on it.
        """
        return _e(self._log_lr(node, rival, grammar, fresh, b_is_null=False)[0])

    # --- support -------------------------------------------------------------
    def cumulative_log_e(self, node: Node) -> float:
        claims = [c for c in node.claims if c.rule_id == self.id and c.rule_version == self.version]
        seen: set[str] = set()
        total = 0.0
        for c in claims:
            if c.null_id != self._null_id(node):
                raise DiscoveryError(f"{node.id}: a claim against {c.null_id} is not against its null")
            if seen.intersection(c.observation_ids):
                raise DiscoveryError(f"{node.id}: two claims share observations; an e-process needs fresh batches")
            seen.update(c.observation_ids)
            if c.e_value <= 0:
                return -math.inf
            total += math.log(c.e_value)
        return total

    def cumulative_e(self, node: Node) -> float:
        """Product of the node's e-values over its sequential fresh batches."""
        return _e(self.cumulative_log_e(node))

    def combined_e(self, nodes: Sequence[Node]) -> float:
        """Arithmetic mean of cumulative e-values: an e-value under arbitrary dependence, for
        "is any refinement of this parent supported" (compare with ``1 / sum(alpha shares)``)."""
        if not nodes:
            raise DiscoveryError("combined_e needs at least one node")
        return sum(self.cumulative_e(n) for n in nodes) / len(nodes)

    def supported(self, node: Node, rivals: Sequence[Node]) -> bool:
        if node.status in UNSUPPORTABLE:
            return False
        if self.require_adequacy and (node.adequacy is None or not node.adequacy.passed):
            return False
        share = self.alpha_share(node)
        if share <= 0 or self._null_id(node) is None:
            return False
        log_e = self.cumulative_log_e(node)
        if log_e < math.log(1.0 / share):
            return False
        for r in rivals:
            if r.id == node.id or r.status in DEAD:
                continue
            if self.cumulative_log_e(r) > log_e:
                return False
        return True


class NullClaim:
    """Control member: never supports anything (the ``NullClaim`` bench arm)."""

    id = "null-claim"
    version = "1"

    def __init__(self, alpha: float = 0.05) -> None:
        self.alpha = alpha

    def register(self, node_id: str, null_id: str | None, siblings: int) -> float:
        return 0.0

    def test_cost(self, node: Node) -> float:
        return 0.0

    def test(self, node: Node, null: Node | None, grammar: Grammar, fresh: Sequence[Observation], *,
             seed: int = 0) -> Claim:
        return Claim(node.id, null.id if null is not None else None, 1.0, 0.0, observation_ids(fresh),
                     self.id, self.version)

    def cumulative_e(self, node: Node) -> float:
        return 1.0

    def supported(self, node: Node, rivals: Sequence[Node]) -> bool:
        return False
