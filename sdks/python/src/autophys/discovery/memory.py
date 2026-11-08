"""Memory: what earlier investigations found, recalled by plain retrieval.

The prior-art survey found plain retrieval beat structured memory
(AutoDiscovery), so the full member is stdlib TF-IDF over past graph exports
and the null member remembers nothing. A bench run gives every arm its own
``root`` (or none), so memory never leaks across runs (review R10).

A remembered export is any JSON-able mapping (lane B's ``HypothesisGraph.export``)
or plain text. A mapping is flattened to its keys and string values in a
stable order; numbers are dropped (they carry no retrievable words and would
swamp the vocabulary).
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .types import Note

SNIPPET_CHARS = 500
_WORD = re.compile(r"[a-z0-9_]+")
STOPWORDS = frozenset(
    "a an and are as at be but by for from has have in is it its of on or that the this to was were with not no "
    "into than then there these those which who will would can could should".split()
)


def tokens(text: str) -> list[str]:
    """Lowercase ``[a-z0-9_]+`` words minus :data:`STOPWORDS`."""
    return [w for w in _WORD.findall(text.lower()) if w not in STOPWORDS]


def flatten(export: Mapping[str, Any] | str) -> str:
    """The document text of an export: keys and string values, depth first, in sorted key order."""
    if isinstance(export, str):
        return export
    parts: list[str] = []

    def walk(v: Any) -> None:
        if isinstance(v, str):
            parts.append(v)
        elif isinstance(v, Mapping):
            for k in sorted(v, key=str):
                parts.append(str(k))
                walk(v[k])
        elif isinstance(v, (list, tuple)):
            for x in v:
                walk(x)

    walk(export)
    return " ".join(parts)


class NullMemory:
    """Remembers nothing; recalls nothing (the control member)."""

    id = "null"

    def recall(self, query: str, k: int = 5) -> list[Note]:
        return []

    def remember(self, export: Mapping[str, Any] | str, *, source: str) -> None:
        return None


@dataclass
class _Doc:
    source: str
    text: str
    tf: Counter = field(default_factory=Counter)


class RetrievalMemory:
    """TF-IDF (``tf * (log((1 + N) / (1 + df)) + 1)``) with cosine similarity, stdlib only.

    With ``root`` the documents persist as ``root/memory.jsonl`` (one
    ``{"source", "text"}`` object per line, appended on ``remember`` and loaded
    on construction); without it memory lives only in this object.
    """

    id = "retrieval"

    def __init__(self, root: Path | str | None = None) -> None:
        self.root = Path(root) if root is not None else None
        self._docs: list[_Doc] = []
        if self.root is not None and self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    rec = json.loads(line)
                    self._add(str(rec["source"]), str(rec["text"]))

    @property
    def path(self) -> Path:
        if self.root is None:
            raise ValueError("in-memory RetrievalMemory has no path")
        return self.root / "memory.jsonl"

    def __len__(self) -> int:
        return len(self._docs)

    def _add(self, source: str, text: str) -> None:
        self._docs.append(_Doc(source, text, Counter(tokens(text))))

    def remember(self, export: Mapping[str, Any] | str, *, source: str) -> None:
        text = flatten(export)
        self._add(source, text)
        if self.root is not None:
            self.root.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"source": source, "text": text}, sort_keys=True) + "\n")

    def _idf(self) -> dict[str, float]:
        n = len(self._docs)
        df: Counter = Counter()
        for d in self._docs:
            df.update(d.tf.keys())
        return {w: math.log((1 + n) / (1 + c)) + 1.0 for w, c in df.items()}

    @staticmethod
    def _vector(tf: Mapping[str, int], idf: Mapping[str, float]) -> dict[str, float]:
        return {w: c * idf.get(w, 0.0) for w, c in tf.items() if idf.get(w, 0.0) > 0}

    @staticmethod
    def _snippet(text: str, terms: set[str]) -> str:
        """Up to :data:`SNIPPET_CHARS` characters, starting shortly before the first query term."""
        start = 0
        for m in _WORD.finditer(text.lower()):
            if m.group(0) in terms:
                start = max(0, m.start() - 80)
                break
        return text[start:start + SNIPPET_CHARS]

    def recall(self, query: str, k: int = 5) -> list[Note]:
        q = Counter(tokens(query))
        if not q or not self._docs or k <= 0:
            return []
        idf = self._idf()
        qv = self._vector(q, idf)
        qn = math.sqrt(sum(v * v for v in qv.values()))
        if qn == 0:
            return []
        scored = []
        for i, d in enumerate(self._docs):
            dv = self._vector(d.tf, idf)
            dn = math.sqrt(sum(v * v for v in dv.values()))
            if dn == 0:
                continue
            dot = sum(v * dv.get(w, 0.0) for w, v in qv.items())
            if dot > 0:
                scored.append((dot / (qn * dn), i, d))
        scored.sort(key=lambda s: (-s[0], s[1]))
        return [Note(d.source, self._snippet(d.text, set(q)), float(s)) for s, _, d in scored[:k]]
