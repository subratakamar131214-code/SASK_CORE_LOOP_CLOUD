#!/usr/bin/env python3
"""Offline RLVR dataset export with holdout isolation.

Usage:
    python scripts/export_rlvr_dataset.py [--repo-root DIR] [--out FILE] [--max-records N]

Reads only deduplicated harvested shards under ``data/harvested/``. Any holdout
suite file or record referencing a holdout is excluded. No network, no training.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Sequence

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from training_pipeline import export_rlvr  # noqa: E402


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Export RLVR dataset (holdout-excluded)")
    parser.add_argument("--repo-root", default=str(ROOT))
    parser.add_argument("--out", default=None)
    parser.add_argument("--max-records", type=int, default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)
    summary = export_rlvr(
        args.repo_root,
        out_path=args.out,
        max_records=args.max_records,
    )
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
