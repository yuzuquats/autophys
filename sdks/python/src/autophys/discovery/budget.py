"""The budget ledger: one meter per resource kind, debited at every transition (review R7).

Limits are fixed when the ledger is made (the bench equalises them across
arms). A debit that would cross a limit raises
:class:`~autophys.discovery.types.BudgetExhausted` and is **not** recorded, so
the caller can retry a smaller reservation or stop. Usage that has already
occurred is recorded before reporting an overrun. A limit of ``None``
is unbounded but still metered.
"""

from __future__ import annotations

import math
from contextlib import contextmanager
from typing import Mapping, get_args

from .types import BudgetExhausted, BudgetKind, DiscoveryError

KINDS: tuple[str, ...] = get_args(BudgetKind)

__all__ = ["BudgetExhausted", "KINDS", "Ledger"]


def _kind(kind: str) -> str:
    if kind not in KINDS:
        raise DiscoveryError(f"unknown budget kind {kind!r}; known: {', '.join(KINDS)}")
    return kind


class Ledger:
    """Implements ``types.BudgetLedger``."""

    def __init__(self, limits: Mapping[str, float | None] | None = None) -> None:
        self._limits: dict[str, float | None] = {}
        for kind, limit in (limits or {}).items():
            _kind(kind)
            if limit is not None and not (math.isfinite(limit) and limit >= 0):
                raise DiscoveryError(f"budget limit for {kind} must be a finite number >= 0 or None, got {limit!r}")
            self._limits[kind] = None if limit is None else float(limit)
        self._spent: dict[str, float] = {k: 0.0 for k in KINDS}
        self._entries: list[tuple[str, float, str]] = []

    def limit(self, kind: BudgetKind) -> float | None:
        return self._limits.get(_kind(kind))

    def spent(self, kind: BudgetKind) -> float:
        return self._spent[_kind(kind)]

    def left(self, kind: BudgetKind) -> float | None:
        limit = self.limit(kind)
        return None if limit is None else limit - self._spent[kind]

    def fraction_used(self) -> float:
        """Max over bounded kinds of spent / limit; 0 when nothing is bounded. A zero limit counts as used up."""
        fractions = [self._spent[k] / v if v > 0 else 1.0 for k, v in self._limits.items() if v is not None]
        return max(fractions, default=0.0)

    def check(self, kind: BudgetKind, amount: float, by: str) -> None:
        _kind(kind)
        if not (isinstance(amount, (int, float)) and math.isfinite(amount) and amount >= 0):
            raise DiscoveryError(f"a {kind} debit must be a finite number >= 0, got {amount!r}")
        limit = self._limits.get(kind)
        after = self._spent[kind] + float(amount)
        # a relative tolerance so a limit met by summed fractions (alpha shares) is not refused by rounding
        if limit is not None and after > limit + 1e-12 * max(1.0, abs(limit)):
            raise BudgetExhausted(f"{by}: {kind} debit of {amount:g} would spend {after:g} of {limit:g}")
    def _record(self, kind: BudgetKind, amount: float, by: str) -> None:
        self._spent[kind] += float(amount)
        self._entries.append((kind, float(amount), by))

    def debit(self, kind: BudgetKind, amount: float, by: str) -> None:
        self.check(kind, amount, by)
        self._record(kind, amount, by)

    def record_actual(self, kind: BudgetKind, amount: float, by: str, *, replay: bool = False) -> None:
        """Retain already-incurred usage even if it crosses the limit."""
        try:
            self.check(kind, amount, by)
        except BudgetExhausted:
            self._record(kind, amount, by)
            if not replay:
                raise
        else:
            self._record(kind, amount, by)

    @contextmanager
    def reserve(self, kind: BudgetKind, amount: float, by: str):
        """Debit before writing a record. A failed write restores the debit."""
        if amount == 0:
            yield
            return
        entry = len(self._entries)
        self.debit(kind, amount, by)
        try:
            yield
        except BaseException:
            self._spent[kind] -= amount
            self._entries.pop(entry)
            raise

    def entries(self) -> list[tuple[BudgetKind, float, str]]:
        return list(self._entries)


class MeteredReasoner:
    """Records a completed reply's usage before reporting a budget overrun."""

    def __init__(self, inner, ledger: Ledger, tier: str = "worker", *, record=None) -> None:
        self.inner, self.ledger, self.tier = inner, ledger, tier
        self.record = record or ledger.record_actual
        self.route = getattr(inner, "route", None)
        self.model = getattr(inner, "model", None)

    def __repr__(self) -> str:
        return f"MeteredReasoner({self.inner!r}, tier={self.tier!r})"

    def complete(self, messages, **kw):
        from ..usage import normalize_usage

        by = f"reasoner:{self.tier}"
        # The size of a reply is unknown before calling. Refuse new work once
        # its meter is already spent.
        self.ledger.check("tokens", 1, by)
        upstream_error = None
        try:
            reply = self.inner.complete(messages, **kw)
        except BudgetExhausted as exc:
            if not hasattr(exc, "reply"):
                raise
            upstream_error, reply = exc, exc.reply
        try:
            self.record("tokens", reply_tokens(reply), by)
        except BudgetExhausted as exc:
            exc.reply = reply
            exc.trace = {"usage": normalize_usage(reply)}
            raise
        if upstream_error is not None:
            raise upstream_error
        return reply


def reply_tokens(reply) -> int:
    """Input plus output tokens of a reply's usage, normalised or raw provider keys."""
    from ..usage import normalize_usage

    usage = normalize_usage(reply)
    return int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
