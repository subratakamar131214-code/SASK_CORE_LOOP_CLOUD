"""CLI entrypoint for the local-only crypto audit.

Usage::

    python -m crypto_audit.cli --mode [static|toy|formal|kernel|all] \
        --output reports/crypto_audit_latest.json

    python -m crypto_audit.cli --decide <alert-id> approve|reject|defer

Any pending operator item is printed at the top of the log before the run.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from . import emergency_inbox, formal_verifier, kernel_bench, static_scanner, toy_benchmarks

DEFAULT_SCAN_TARGETS = ("crypto_audit", "research_vaults")
DEFAULT_OUTPUT = Path("reports") / "crypto_audit_latest.json"


def _project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _resolve_targets(root: Path, paths: Optional[Sequence[str]]) -> List[Path]:
    candidates = list(paths or DEFAULT_SCAN_TARGETS)
    resolved: List[Path] = []
    for raw in candidates:
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = root / candidate
        if candidate.exists():
            resolved.append(candidate)
    return resolved


def _run_static(root: Path, paths: Optional[Sequence[str]]) -> Dict[str, Any]:
    targets = _resolve_targets(root, paths)
    report = static_scanner.scan(targets, use_bandit=True)
    inbox = emergency_inbox.EmergencyInbox(root)
    routed = emergency_inbox.route_high_findings(root, report.get("findings") or [])
    high = (report.get("counts") or {}).get(static_scanner.HIGH, 0)
    return {
        "engine": "static",
        "targets": [str(target) for target in targets],
        "report": report,
        "high_findings": high,
        "operator_alerts": routed,
        "inbox": inbox.status(),
        "ok": high == 0,
    }


def _run_toy() -> Dict[str, Any]:
    return {"engine": "toy", "result": toy_benchmarks.run_all()}


def _run_kernel() -> Dict[str, Any]:
    return {"engine": "kernel", "result": kernel_bench.run_all()}


def _run_formal() -> Dict[str, Any]:
    states = ("idle", "handshake", "established", "closed")
    transitions = [
        ("idle", "connect", "handshake"),
        ("handshake", "accept", "established"),
        ("established", "close", "closed"),
        ("handshake", "reject", "idle"),
    ]
    result = formal_verifier.verify_all(
        states,
        transitions,
        initial="idle",
        terminal=("closed",),
        bits=8,
    )
    return {"engine": "formal", "result": result}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="crypto_audit.cli",
        description="Local-only defensive crypto audit (no network, no real keys).",
    )
    parser.add_argument(
        "--mode",
        choices=("static", "toy", "formal", "kernel", "all"),
        default="all",
        help="which audit suite to run (default: all)",
    )
    parser.add_argument(
        "--output",
        default=str(DEFAULT_OUTPUT),
        help="JSON report path (default: reports/crypto_audit_latest.json)",
    )
    parser.add_argument(
        "--path",
        action="append",
        dest="paths",
        help="local path to scan (repeatable); defaults to crypto_audit/ and research_vaults/",
    )
    parser.add_argument(
        "--decide",
        nargs=2,
        metavar=("ID", "DECISION"),
        help="resolve a queued operator item: approve|reject|defer",
    )
    parser.add_argument(
        "--root",
        default=None,
        help="project root holding emergency_inbox/ (default: project root)",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    root = Path(args.root).resolve() if args.root else _project_root()

    inbox = emergency_inbox.EmergencyInbox(root)

    # Surface pending operator review items before anything else.
    header = inbox.cycle_header()
    if header:
        print(header)
        print(inbox.format_status(limit=5))
    else:
        print(inbox.format_status(limit=5))

    if args.decide:
        identifier, decision = args.decide
        try:
            outcome = inbox.resolve(identifier, decision)
        except emergency_inbox.InboxError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(outcome, indent=2, sort_keys=True))
        return 0 if outcome.get("resolved") else 1

    payload: Dict[str, Any] = {
        "engine": "crypto_audit",
        "mode": args.mode,
        "root": str(root),
        "pending_operator_review": inbox.status()["pending"],
    }

    if args.mode in ("static", "all"):
        payload["static"] = _run_static(root, args.paths)
    if args.mode in ("toy", "all"):
        payload["toy"] = _run_toy()
    if args.mode in ("formal", "all"):
        payload["formal"] = _run_formal()
    if args.mode in ("kernel", "all"):
        payload["kernel"] = _run_kernel()

    def _section_ok(section: Any) -> bool:
        if not isinstance(section, dict):
            return True
        if "ok" in section:
            return bool(section["ok"])
        result = section.get("result")
        if isinstance(result, dict) and "ok" in result:
            return bool(result["ok"])
        return True

    payload["ok"] = all(
        _section_ok(payload[key])
        for key in ("static", "toy", "formal", "kernel")
        if key in payload
    )

    output_path = Path(args.output)
    if not output_path.is_absolute():
        output_path = root / output_path
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True, default=str), encoding="utf-8"
    )

    if "static" in payload:
        print(
            static_scanner.format_report(payload["static"]["report"], limit=10)
        )
    for key in ("toy", "formal", "kernel"):
        if key in payload:
            result = payload[key].get("result") or {}
            print(f"{key}: ok={bool(result.get('ok', result.get('valid', True)))}")

    print(f"report: {output_path}")
    print(f"overall: ok={payload['ok']}")
    return 0 if payload["ok"] else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
