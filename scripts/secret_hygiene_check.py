#!/usr/bin/env python3
"""Guardrail: no tracked file or telemetry log may hold raw token prefixes.

The check looks for raw ``ibk_``, ``ghp_``, and ``github_pat_`` token prefixes.
It reports only the file path, line number, and prefix - never the full value.
It scans every tracked file, the telemetry log, and every root ``.sask_*.json``
snapshot (tracked or not). Test fixtures under ``tests/`` and ``tests_v2/`` are
skipped because they use deliberately fake token strings to test redaction.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

TOKEN_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_])(ibk_[A-Za-z0-9_\-]{8,}|ghp_[A-Za-z0-9_]{8,}|github_pat_[A-Za-z0-9_]{8,})"
)
SKIP_DIR_PREFIXES = ("tests/", "tests_v2/", ".git/")
TELEMETRY_LOGS = ("cycle_telemetry.jsonl",)
SNAPSHOT_PATTERNS = (".sask_*.json",)
REPO_ROOT = Path(__file__).resolve().parent.parent


def _prefix(token: str) -> str:
    for marker in ("github_pat_", "ibk_", "ghp_"):
        if token.startswith(marker):
            return marker
    return "token_"


def scan_text(text: str) -> List[Tuple[int, str]]:
    findings: List[Tuple[int, str]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        for match in TOKEN_PATTERN.finditer(line):
            findings.append((line_no, _prefix(match.group(1))))
    return findings


def scan_file(path: Path) -> List[Tuple[int, str]]:
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    if b"\x00" in raw[:4096]:
        return []
    try:
        text = raw.decode("utf-8", errors="replace")
    except Exception:
        return []
    return scan_text(text)


def _is_skipped(relative: str, include_tests: bool) -> bool:
    normalized = relative.replace("\\", "/")
    if include_tests:
        return normalized.startswith(".git/")
    return normalized.startswith(SKIP_DIR_PREFIXES)


def tracked_files(root: Path) -> List[str]:
    try:
        top = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        is_repo_root = False
        if top.returncode == 0 and top.stdout.strip():
            try:
                is_repo_root = Path(top.stdout.strip()).resolve() == Path(root).resolve()
            except OSError:
                is_repo_root = False
        if is_repo_root:
            completed = subprocess.run(
                ["git", "-C", str(root), "ls-files", "-z"],
                capture_output=True,
                timeout=60,
            )
            if completed.returncode == 0:
                items = completed.stdout.decode("utf-8", errors="replace").split("\x00")
                return [item for item in items if item]
    except (OSError, subprocess.SubprocessError):
        pass
    files: List[str] = []
    for base, dirs, names in os.walk(root):
        dirs[:] = [name for name in dirs if name != ".git"]
        for name in names:
            path = Path(base) / name
            try:
                files.append(path.relative_to(root).as_posix())
            except ValueError:
                continue
    return sorted(files)


def collect_targets(
    root: Path,
    *,
    include_tests: bool = False,
    extra: Sequence[str] = (),
    paths: Optional[Sequence[str]] = None,
) -> List[str]:
    root = Path(root)
    if paths is not None:
        candidates = [str(item).replace("\\", "/") for item in paths]
    else:
        candidates = list(tracked_files(root))
        for log_name in TELEMETRY_LOGS:
            if log_name not in candidates and (root / log_name).is_file():
                candidates.append(log_name)
        for pattern in SNAPSHOT_PATTERNS:
            for snapshot in sorted(root.glob(pattern)):
                if not snapshot.is_file():
                    continue
                try:
                    relative = snapshot.relative_to(root).as_posix()
                except ValueError:
                    continue
                if relative not in candidates:
                    candidates.append(relative)
        for item in extra:
            normalized = str(item).replace("\\", "/")
            if normalized not in candidates:
                candidates.append(normalized)
    targets: List[str] = []
    seen = set()
    for relative in candidates:
        if relative in seen:
            continue
        seen.add(relative)
        if paths is None and _is_skipped(relative, include_tests):
            continue
        if not (root / relative).is_file():
            continue
        targets.append(relative)
    return targets


def scan_repository(
    root: Optional[Path | str] = None,
    *,
    include_tests: bool = False,
    extra: Sequence[str] = (),
    paths: Optional[Sequence[str]] = None,
) -> List[dict]:
    base = Path(root) if root is not None else REPO_ROOT
    findings: List[dict] = []
    for relative in collect_targets(
        base, include_tests=include_tests, extra=extra, paths=paths
    ):
        for line_no, prefix in scan_file(base / relative):
            findings.append(
                {
                    "path": relative,
                    "line": line_no,
                    "prefix": prefix,
                }
            )
    return findings


def format_findings(findings: Iterable[dict]) -> str:
    lines = []
    for item in findings:
        lines.append(
            f"{item['path']}:{item['line']}: raw token prefix {item['prefix']}*** found"
        )
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="SASK public-repo secret hygiene check")
    parser.add_argument("--root", default=str(REPO_ROOT))
    parser.add_argument("--include-tests", action="store_true")
    parser.add_argument(
        "--extra",
        action="append",
        default=[],
        help="extra file (relative to root) to scan, e.g. an untracked telemetry log",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    findings = scan_repository(
        args.root, include_tests=args.include_tests, extra=args.extra
    )
    if findings:
        print("Secret hygiene check failed:", file=sys.stderr)
        print(format_findings(findings), file=sys.stderr)
        return 1
    print("Secret hygiene check passed: no raw token prefixes found.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
