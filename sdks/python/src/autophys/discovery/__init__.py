"""The discovery harness (design: autophys.project.docs/content/discovery-harness.md).

The integration surface is re-exported lazily so ``autophys.project`` can import
``DiscoveryConfig`` without loading the graph, store and numerical seams.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any

_EXPORTS = {
    "DiscoveryConfig": "config", "CHOICES": "config", "build": "config", "resolve": "config", "root_text": "config",
    "DiscoveryHarness": "harness", "Refused": "harness", "budget_limits": "harness",
    "GrammarProposer": "proposer", "ReasonerProposer": "proposer",
}

__all__ = sorted(_EXPORTS)


def __getattr__(name: str) -> Any:
    if name in _EXPORTS:
        return getattr(import_module(f".{_EXPORTS[name]}", __name__), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
