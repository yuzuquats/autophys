"""The budget ledger: limits, refused debits, ordering and the fraction used."""

import math

import pytest

from autophys.discovery.budget import KINDS, BudgetExhausted, Ledger
from autophys.discovery.types import BudgetExhausted as TypesBudgetExhausted, BudgetLedger, DiscoveryError


def test_is_a_budget_ledger_and_reexports_the_contract_exception():
    assert isinstance(Ledger({}), BudgetLedger)
    assert BudgetExhausted is TypesBudgetExhausted
    assert set(KINDS) == {"simulations", "tokens", "experiment_hours", "alpha", "openness", "steps"}


def test_debits_accumulate_in_order_and_unbounded_kinds_are_metered():
    ledger = Ledger({"simulations": 100, "tokens": None})
    ledger.debit("simulations", 40, "scorer")
    ledger.debit("tokens", 1234, "proposer")
    ledger.debit("simulations", 60, "designer")  # exactly at the limit is allowed
    assert ledger.spent("simulations") == 100 and ledger.left("simulations") == 0
    assert ledger.spent("tokens") == 1234 and ledger.left("tokens") is None and ledger.limit("tokens") is None
    assert ledger.limit("steps") is None and ledger.spent("steps") == 0
    assert ledger.entries() == [("simulations", 40.0, "scorer"), ("tokens", 1234.0, "proposer"),
                                ("simulations", 60.0, "designer")]


def test_a_debit_crossing_the_limit_raises_and_is_not_recorded():
    ledger = Ledger({"experiment_hours": 2.0})
    ledger.debit("experiment_hours", 1.5, "runner")
    with pytest.raises(BudgetExhausted, match="experiment_hours"):
        ledger.debit("experiment_hours", 0.6, "runner")
    assert ledger.spent("experiment_hours") == 1.5
    assert len(ledger.entries()) == 1
    ledger.debit("experiment_hours", 0.5, "runner")  # a smaller retry still fits
    assert ledger.left("experiment_hours") == 0


def test_summed_fractions_meet_a_limit_despite_rounding():
    ledger = Ledger({"alpha": 0.3})
    for _ in range(3):
        ledger.debit("alpha", 0.1, "claim")
    assert math.isclose(ledger.spent("alpha"), 0.3)


def test_fraction_used_is_the_max_over_bounded_kinds():
    assert Ledger({}).fraction_used() == 0.0
    assert Ledger({"tokens": None}).fraction_used() == 0.0
    ledger = Ledger({"simulations": 100, "steps": 10, "tokens": None})
    ledger.debit("simulations", 25, "a")
    ledger.debit("steps", 5, "a")
    ledger.debit("tokens", 10**6, "a")
    assert ledger.fraction_used() == 0.5
    assert Ledger({"openness": 0}).fraction_used() == 1.0


def test_bad_kinds_amounts_and_limits_are_refused():
    with pytest.raises(DiscoveryError, match="unknown budget kind"):
        Ledger({"dollars": 5})
    with pytest.raises(DiscoveryError):
        Ledger({"steps": -1})
    with pytest.raises(DiscoveryError):
        Ledger({"steps": float("inf")})
    ledger = Ledger({"steps": 3})
    for bad in (-1, float("nan"), float("inf")):
        with pytest.raises(DiscoveryError):
            ledger.debit("steps", bad, "x")
    with pytest.raises(DiscoveryError):
        ledger.debit("dollars", 1, "x")
    with pytest.raises(DiscoveryError):
        ledger.spent("dollars")
    assert ledger.entries() == []
