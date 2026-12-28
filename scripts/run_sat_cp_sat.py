#!/usr/bin/env python3
"""Demand-triggered SAT / CP-SAT execution CLI for InstaBox."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Sequence

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import sat_cp_sat  # noqa: E402


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run SAT / CP-SAT task family")
    parser.add_argument("--repo-root", default=str(ROOT))
    parser.add_argument("--cycle", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)
    summary = sat_cp_sat.run_tasks(
        Path(args.repo_root), cycle=args.cycle, dry_run=args.dry_run
    )
    print(json.dumps(summary, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
