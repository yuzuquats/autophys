"""Build a retrieval-memory seed corpus from finished bench passes (OQ-10, 2026-11-08).

    python build_corpus.py PASS_DIR [PASS_DIR ...] [--json OUT]

A pass directory is ``run_study.py --out`` output: ``runs/<arm>/<case-slug>/seed-N/`` with ``config.json``
(carrying the case's ``family``) and ``memory/memory.jsonl``, the notes the run's retrieval memory wrote
(one per line, ``{"source", "text"}``; the end-of-run graph export). Arms with memory off write none.

Every note becomes a :class:`~autophys.discovery.bench.CorpusEntry` labelled with its run's family, so the
bench can keep a run's memory disjoint from its own task family; ``run_study.py --memory-corpus`` filters
the corpus per case (entries of the case's family are dropped) and the bench's refusal of a same-family
entry stays as the guard. Identical texts are kept once (first source wins). The corpus is fixed and the
same for every memory-on run of a pass: runs stay independent.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Iterable, Mapping


def corpus_entries(pass_dirs: Iterable[str | Path], *, families: Mapping[str, str] | None = None) -> list:
    """``CorpusEntry`` items from every run note under the given pass directories.

    ``families`` (case name -> family) cross-checks each run's recorded family against the study's cases
    when given; a mismatch is an error, an unknown case is accepted with its recorded family.
    """
    from autophys.discovery.bench import BenchError, CorpusEntry

    entries: list = []
    seen: dict[str, str] = {}
    for pd in pass_dirs:
        pd = Path(pd).expanduser().resolve()
        runs = pd / "runs"
        if not runs.is_dir():
            raise BenchError(f"{pd}: not a pass directory (no runs/)")
        for cfg_path in sorted(runs.glob("*/*/seed-*/config.json")):
            run = cfg_path.parent
            notes = run / "memory" / "memory.jsonl"
            if not notes.is_file():
                continue
            cfg = json.loads(cfg_path.read_text())
            case, fam = cfg.get("case"), cfg.get("family")
            if not isinstance(fam, str) or not fam:
                raise BenchError(f"{run}: config.json records no family")
            if families and case in families and families[case] != fam:
                raise BenchError(f"{run}: recorded family {fam!r} differs from the study's {families[case]!r} for {case}")
            label = f"{pd.name}/{run.relative_to(runs)}"
            for i, line in enumerate(notes.read_text().splitlines()):
                if not line.strip():
                    continue
                rec = json.loads(line)
                text = str(rec.get("text", ""))
                if not text:
                    continue
                if text in seen:
                    continue
                source = f"{label}:{rec.get('source', i)}"
                seen[text] = source
                entries.append(CorpusEntry(family=fam, source=source, export=text))
    return entries


def manifest(entries) -> dict:
    fams: dict[str, int] = {}
    for e in entries:
        fams[e.family] = fams.get(e.family, 0) + 1
    return {"entries": len(entries), "families": dict(sorted(fams.items())),
            "sources": [e.source for e in entries]}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="build_corpus.py", description=__doc__.strip().splitlines()[0])
    p.add_argument("passes", nargs="+", help="finished pass directories (run_study.py --out)")
    p.add_argument("--json", help="write the manifest here instead of stdout")
    args = p.parse_args(argv)
    entries = corpus_entries(args.passes)
    text = json.dumps(manifest(entries), indent=1, sort_keys=True) + "\n"
    if args.json:
        Path(args.json).write_text(text)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
