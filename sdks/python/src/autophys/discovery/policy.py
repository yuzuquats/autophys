"""Authorisation and escalation: two separate policies with measured inputs (review R8).

Authorisation attaches to the *kind of move* (design: "levels 1-4 are labels
on move kinds"): ``refit`` 1, ``select`` 2, ``structure`` 3, ``measurement`` 4.
A measurement move always needs a human (design rule 7), whatever the level
or budget: ``needs_approval`` is true on every measurement admission.

Escalation decides which reasoner tier acts next from :class:`Triggers` only
(measured quantities, no free text), with hysteresis so the tier does not flap.
"""

from __future__ import annotations

from typing import Mapping

from .types import MOVES, Admission, BudgetView, DiscoveryError, GraphSnapshot, Move, Tier, Triggers

#: The openness level each move kind needs.
MOVE_LEVEL: dict[str, int] = {"refit": 1, "select": 2, "structure": 3, "measurement": 4}


def _check_move(move: str) -> None:
    if move not in MOVES:
        raise DiscoveryError(f"unknown move {move!r}; expected one of {MOVES}")


class FixedOpenness:
    """Allow every move kind up to ``level`` (1 fit, 2 select, 3 structure, 4 measurement)."""

    id = "fixed-openness"

    def __init__(self, level: int) -> None:
        if level not in (0, 1, 2, 3, 4):
            raise DiscoveryError("openness level must be 0..4")
        self.level = level

    def admit(self, actor: str, move: Move, estimated_cost: Mapping[str, float], snapshot: GraphSnapshot,
              budget: BudgetView) -> Admission:
        _check_move(move)
        need = MOVE_LEVEL[move]
        approval = move == "measurement"
        if need > self.level:
            return Admission(False, approval, f"{move} needs level {need}, openness is {self.level}")
        return Admission(True, approval, f"{move} within level {self.level}" + ("; human approval" if approval else ""))


class BudgetedOpenness:
    """``refit``/``select`` always; ``structure`` while the openness budget lasts; ``measurement`` with approval.

    A structure move is allowed while
    ``budget.spent("openness") + estimated_cost.get("openness", 1) <= structure_budget``.
    The policy only admits; the runner debits the ledger after the move.
    """

    id = "budgeted-openness"

    def __init__(self, structure_budget: float) -> None:
        if not structure_budget >= 0:
            raise DiscoveryError("structure_budget must be non-negative")
        self.structure_budget = float(structure_budget)

    def admit(self, actor: str, move: Move, estimated_cost: Mapping[str, float], snapshot: GraphSnapshot,
              budget: BudgetView) -> Admission:
        _check_move(move)
        if move in ("refit", "select"):
            return Admission(True, False, f"{move} is automatic")
        if move == "measurement":
            return Admission(True, True, "measurement always waits for a human")
        cost = float(estimated_cost.get("openness", 1.0))
        spent = float(budget.spent("openness"))
        if spent + cost <= self.structure_budget:
            return Admission(True, False, f"structure: openness {spent:g}+{cost:g} <= {self.structure_budget:g}")
        return Admission(False, False, f"structure: openness {spent:g}+{cost:g} > {self.structure_budget:g}")


class NeverEscalate:
    """Always the worker tier (the control member)."""

    id = "never"

    def tier(self, triggers: Triggers, previous: Tier) -> Tier:
        return "worker"


class TriggeredEscalation:
    """Supervisor when a measured trigger fires; held there for at least ``hysteresis_steps`` calls.

    Triggers: ``adequacy_failed``; ``steps_without_belief_change >= hysteresis_steps``;
    ``budget_fraction_used >= budget_fraction``. The call that escalates counts
    as the first supervisor call; while a trigger keeps firing the hold restarts.
    After the hold, the tier returns to worker on the first call with no trigger.
    ``previous`` is advisory: the hold is tracked internally, so a caller that
    resumes with ``previous="supervisor"`` and a fresh policy simply gets the
    tier the triggers call for.
    """

    id = "triggered"

    def __init__(self, hysteresis_steps: int = 3, budget_fraction: float = 0.8) -> None:
        if hysteresis_steps < 1:
            raise DiscoveryError("hysteresis_steps must be >= 1")
        self.hysteresis_steps = hysteresis_steps
        self.budget_fraction = budget_fraction
        self._hold = 0  # further calls that must stay supervisor

    def fired(self, triggers: Triggers) -> list[str]:
        """The names of the triggers that fire (recorded with the tier, design rule 6)."""
        out = []
        if triggers.adequacy_failed:
            out.append("adequacy_failed")
        if triggers.steps_without_belief_change >= self.hysteresis_steps:
            out.append("steps_without_belief_change")
        if triggers.budget_fraction_used >= self.budget_fraction:
            out.append("budget_fraction_used")
        return out

    def tier(self, triggers: Triggers, previous: Tier) -> Tier:
        if self.fired(triggers):
            self._hold = self.hysteresis_steps - 1
            return "supervisor"
        if self._hold > 0:
            self._hold -= 1
            return "supervisor"
        return "worker"
