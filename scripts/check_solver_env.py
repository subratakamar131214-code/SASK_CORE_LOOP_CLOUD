#!/usr/bin/env python3
"""Read-only PEP 668 solver-environment drift check.

Emits ``ok`` | ``version_drift`` | ``missing_package`` and never reinstalls.
Also prints disk/inode/log-size/quota probes with ``--storage``.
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

import ops_headroom  # noqa: E402


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Check InstaBox solver environment drift")
    parser.add_argument("--repo-root", default=str(ROOT))
    parser.add_argument("--manifest", default=None)
    parser.add_argument("--storage", action="store_true", help="also include storage/quota probes")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)
    drift = ops_headroom.check_solver_drift(args.repo_root, manifest_path=args.manifest)
    payload = dict(drift)
    if args.storage:
        payload["storage"] = ops_headroom.storage_and_quota_probes(args.repo_root)
    if args.json or True:
        print(json.dumps(payload, indent=2, sort_keys=True))
    return 0 if drift["status"] == "ok" else 2


if __name__ == "__main__":
    raise SystemExit(main())
