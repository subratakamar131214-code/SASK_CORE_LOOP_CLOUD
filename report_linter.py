"""Deterministic output linter and anti-over-scrubbing guard for SASK.

The linter strips solved items, green gates, and clock/shift-only notes from
reports while keeping caveats, boundary statuses, and real anomalies. If a
candidate line still carries a protected keyword it is quarantined instead of
removed so genuine warnings are never silently scrubbed.

No file is written or deleted here. Pure deterministic text processing.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

LINTER_RULES: Dict[str, Any] = {"revision": 1, "strip_solved": True, "strip_green": True, "strip_clock_noise": True, "protect_caveats": True}

# Real caveats, boundaries, and anomalies that must never be scrubbed.
PROTECTED_KEYWORDS = (
    "caveat",
    "warning",
    "boundary",
    "physical_validation_required",
    "not proven",
    "unverified",
    "abstain",
    "abstention",
    "bounded",
    "risk",
    "drift",
    "mismatch",
    "fail",
    "error",
    "defect",
    "anomaly",
    "regression",
    "blocker",
    "requires_real_human_task",
    "unsolved",
    "limitation",
    "ceiling",
)

FORBIDDEN_CLOSURE_TAGS = (
    "100%_proved",
    "kernel_proved",
    "physically_proven_without_testing",
    "100% proved",
    "100% proven",
    "achieved_absolute",
    "achieved absolute",
    "absolute achieved",
    "ineffable_solved",
    "ineffable_achieved",
)
WITNESS_TYPES = (
    "counterexample",
    "equivalence_bridge",
    "constraint_check",
    "unit_consistency",
    "diff_invariant",
    "simulation_trace",
)
BOUNDARY_OPEN_STATUSES = ("unrepresentable", "out_of_scope")
_BOUNDARY_KINDS = (
    "unrepresentable",
    "out_of_scope",
    "unrepresentable_boundary",
    "out_of_scope_boundary",
)
_BOUNDARY_CLOSURE_WORDS = (
    "cleared",
    "closed",
    "resolved",
    "completed",
    "proof complete",
)
_VERIFIED_EVIDENCE_WORDS = (
    "verified_solver_evidence",
    "translation_verified",
    "verified solver evidence",
    "verified translation evidence",
)

_ISO_TS = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?")
_CLOCK_WORDS = (
    "shift window",
    "clock now",
    "wall_clock",
    "remaining_minutes",
    "elapsed_minutes",
    "current time",
    "local time",
)
_SOLVED_MARKERS = (
    "already solved",
    "solved in earlier",
    "solved item",
    "solved:",
    "all solved",
    "fixed in previous",
    "already fixed",
    "already resolved",
)
_GREEN_MARKERS = (
    "exit 0",
    "exit code 0",
    "all gates pass",
    "all gates passed",
    "gate passed",
    "gates green",
    "ci passed",
    "run passed",
    "passes cleanly",
    "green gate",
)


def _norm(line: str) -> str:
    return re.sub(r"\s+", " ", str(line or "").strip().lower())


def contains_protected(text: str) -> bool:
    low = _norm(text)
    return any(keyword in low for keyword in PROTECTED_KEYWORDS)


def assert_no_false_closure(text: str) -> List[str]:
    """Return forbidden false-closure tags found in ``text``."""
    low = str(text or "").lower()
    return [tag for tag in FORBIDDEN_CLOSURE_TAGS if tag.lower() in low]


def boundary_closure_decision(
    item: Mapping[str, Any],
    evidence: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Reject clearing unrepresentable/out_of_scope without verified evidence."""
    status = str(item.get("boundary_status") or item.get("status") or "").strip().lower()
    kind = str(item.get("kind") or "").strip().lower()
    requires_evidence = bool(
        status in BOUNDARY_OPEN_STATUSES or kind in _BOUNDARY_KINDS
    )
    if not requires_evidence:
        return {
            "required": False,
            "allowed": True,
            "reason": "not_boundary_limited",
            "evidence_required": False,
        }
    ev = dict(evidence) if isinstance(evidence, Mapping) else {}
    if not ev:
        return {
            "required": True,
            "allowed": False,
            "reason": "unverified_boundary_closure_rejected",
            "evidence_required": True,
        }
    verified = bool(
        ev.get("verified_solver_evidence") is True
        or ev.get("translation_verified") is True
        or ev.get("verified") is True
    )
    mismatch = bool(
        ev.get("translation_semantic_mismatch") is True
        or ev.get("constraint_retention_ok") is False
        or ev.get("dropped_constraints")
        or ev.get("spec_drift") is True
    )
    abstained = bool(ev.get("abstained") is True)
    if not verified or mismatch or abstained:
        return {
            "required": True,
            "allowed": False,
            "reason": (
                "abstained_boundary_cannot_close"
                if abstained
                else "unverified_boundary_closure_rejected"
            ),
            "evidence_required": True,
        }
    return {
        "required": True,
        "allowed": True,
        "reason": "verified_solver_or_translation_evidence",
        "evidence_required": True,
    }


def unverified_boundary_closure_lines(text: str) -> List[Dict[str, str]]:
    """Flag report lines that clear a boundary without verified evidence."""
    issues: List[Dict[str, str]] = []
    for line in str(text or "").splitlines():
        low = _norm(line)
        if not any(status in low for status in BOUNDARY_OPEN_STATUSES):
            continue
        if not any(word in low for word in _BOUNDARY_CLOSURE_WORDS):
            continue
        if any(word in low for word in _VERIFIED_EVIDENCE_WORDS):
            continue
        issues.append(
            {
                "line": line,
                "reason": "unverified_boundary_closure_rejected",
            }
        )
    return issues


def post_hoc_witness_decision(candidate: Mapping[str, Any]) -> Dict[str, Any]:
    """Fail-closed post-hoc witness gate for pre-verbal discoveries."""
    data = dict(candidate or {})
    missing: List[str] = []
    if str(data.get("discovery_stage") or "") != "pre_verbal_candidate":
        missing.append("discovery_stage")
    explanation = str(data.get("post_hoc_explanation") or "").strip()
    if not explanation:
        missing.append("post_hoc_explanation")
    witness_type = str(data.get("witness_type") or "").strip().lower()
    if witness_type not in WITNESS_TYPES:
        missing.append("witness_type")
    payload = data.get("witness_payload")
    payload_valid = False
    if isinstance(payload, Mapping):
        payload_valid = bool(payload)
    elif isinstance(payload, (list, tuple, str)):
        payload_valid = bool(payload if not isinstance(payload, str) else payload.strip())
    if not payload_valid:
        missing.append("witness_payload")
    if data.get("constraint_retention_ok") is not True:
        missing.append("constraint_retention_ok")
    if data.get("translation_semantic_mismatch") is not False:
        missing.append("translation_semantic_mismatch")
    tags = assert_no_false_closure(json.dumps(data, sort_keys=True, default=str))
    if tags:
        return {
            "allowed": False,
            "promotable": False,
            "decision": "blocked_forbidden_closure_tag",
            "blocked_reason": "forbidden_closure_tag",
            "reason": "forbidden_closure_tag",
            "forbidden_tags": tags,
            "missing_fields": [],
            "witness_type": witness_type or None,
            "formal_proof_claimed": False,
        }
    if missing:
        return {
            "allowed": False,
            "promotable": False,
            "decision": "blocked_missing_post_hoc_witness",
            "blocked_reason": "missing_post_hoc_witness",
            "reason": "missing_post_hoc_witness",
            "missing_fields": missing,
            "witness_type": witness_type or None,
            "formal_proof_claimed": False,
        }
    return {
        "allowed": True,
        "promotable": True,
        "decision": "promoted_discovery",
        "blocked_reason": None,
        "reason": "verified_post_hoc_witness",
        "missing_fields": [],
        "witness_type": witness_type,
        "formal_proof_claimed": False,
    }


def _is_clock_noise(line: str) -> bool:
    text = _norm(line)
    if not text:
        return False
    if any(word in text for word in _CLOCK_WORDS):
        stripped = _ISO_TS.sub("", line or "")
        tokens = re.findall(r"[A-Za-z_]{3,}", stripped)
        clock_only = {"shift", "window", "clock", "now", "cycle", "at", "utc", "time", "minutes", "minute", "seconds", "remaining", "elapsed"}
        if all(token.lower() in clock_only for token in tokens):
            return True
    # A line that is only a timestamp (with optional cycle label) is clock noise.
    stripped = _ISO_TS.sub(" ", line or "")
    tokens = re.findall(r"[A-Za-z_]{3,}", stripped)
    if not tokens and re.search(r"\d{1,2}:\d{2}", line or ""):
        return True
    if tokens and all(token.lower() in {"at", "utc", "ts", "cycle", "shift", "clock"} for token in tokens):
        return True
    return False


def _is_solved(line: str) -> bool:
    text = _norm(line)
    if any(marker in text for marker in _SOLVED_MARKERS):
        return True
    if re.match(r"^[\-\*]?\s*(solved|fixed|resolved)\b", text):
        return True
    return bool(re.search(r"\b(no longer (?:failing|broken|open))\b", text))


def _is_green_gate(line: str) -> bool:
    text = _norm(line)
    if any(marker in text for marker in _GREEN_MARKERS):
        return True
    return bool(re.match(r"^[\-\*]?\s*(pass|passed|ok|success|verified|green)\b", text))


def classify_line(line: str) -> str:
    """Classify one report line into a deterministic category."""
    if not str(line or "").strip():
        return "blank"
    if contains_protected(line):
        return "caveat_or_anomaly"
    if _is_clock_noise(line):
        return "clock_shift_noise"
    if _is_solved(line):
        return "solved_item"
    if _is_green_gate(line):
        return "green_gate"
    return "body"


def lint_report(text: str) -> Dict[str, Any]:
    """Strip solved/green/clock-only lines while preserving caveats."""
    lines = str(text or "").splitlines()
    kept: List[str] = []
    removed: List[Dict[str, str]] = []
    quarantined: List[Dict[str, str]] = []
    caveats: List[str] = []
    categories: Dict[str, int] = {}
    for line in lines:
        category = classify_line(line)
        categories[category] = categories.get(category, 0) + 1
        strip = category in ("solved_item", "green_gate", "clock_shift_noise")
        if strip and contains_protected(line):
            # Anti over-scrub guard: quarantine instead of silently deleting.
            quarantined.append({"line": line, "category": category, "reason": "protected_keyword_present"})
            kept.append(line)
            caveats.append(line)
            continue
        if category == "caveat_or_anomaly" and (
            _is_solved(line) or _is_green_gate(line) or _is_clock_noise(line)
        ):
            # A genuine caveat that also reads like a solved/green/clock line is
            # quarantined in place, never scrubbed.
            quarantined.append(
                {"line": line, "category": category, "reason": "caveat_overlaps_scrub_pattern"}
            )
            kept.append(line)
            caveats.append(line)
            continue
        if strip:
            removed.append({"line": line, "category": category})
            continue
        kept.append(line)
        if category == "caveat_or_anomaly":
            caveats.append(line)
    cleaned = "\n".join(kept)
    if text.endswith("\n") and not cleaned.endswith("\n"):
        cleaned += "\n"
    return {
        "cleaned_text": cleaned,
        "removed": removed,
        "removed_count": len(removed),
        "kept_count": len(kept),
        "quarantined": quarantined,
        "quarantined_count": len(quarantined),
        "caveats_preserved": caveats,
        "categories": categories,
        "false_closure_tags": assert_no_false_closure(text),
        "boundary_closure_violations": unverified_boundary_closure_lines(text),
    }


def filter_open_items(items: Sequence[Any]) -> Dict[str, Any]:
    """Filter open feedback/watch/blocker lists.

    Solved items, green gates, and clock-only notes are stripped. Any item that
    carries a protected keyword is kept and recorded under ``quarantined``.
    """
    kept: List[Any] = []
    removed: List[Any] = []
    quarantined: List[Any] = []
    for item in items:
        if isinstance(item, Mapping):
            text = json.dumps(dict(item), sort_keys=True, default=str)
        else:
            text = str(item)
        category = classify_line(text)
        protected = contains_protected(text)
        if category in ("solved_item", "green_gate", "clock_shift_noise"):
            if protected:
                kept.append(item)
                quarantined.append(item)
            else:
                removed.append(item)
            continue
        if protected:
            kept.append(item)
            quarantined.append(item)
            continue
        kept.append(item)
    return {
        "kept": kept,
        "removed": removed,
        "quarantined": quarantined,
        "kept_count": len(kept),
        "removed_count": len(removed),
        "quarantined_count": len(quarantined),
    }


def quarantine_parity_violations(
    text: str,
    *,
    lint_result: Optional[Mapping[str, Any]] = None,
    router_quarantine: Optional[Sequence[Any]] = None,
    router_open: Optional[Sequence[Any]] = None,
) -> List[Dict[str, Any]]:
    """Flag protected caveats/anomalies dropped from output AND quarantine/open."""
    lint = dict(lint_result) if isinstance(lint_result, Mapping) else lint_report(text)
    cleaned = str(lint.get("cleaned_text") or "")
    lint_quarantined = lint.get("quarantined") or []
    quarantined_lines = {
        str(item.get("line") or "")
        for item in lint_quarantined
        if isinstance(item, Mapping)
    }
    router_blob = json.dumps(
        {
            "quarantine": list(router_quarantine or []),
            "open": list(router_open or []),
        },
        sort_keys=True,
        default=str,
    ).lower()
    generic = {
        "warning",
        "caveat",
        "backend",
        "missing",
        "unverified",
        "bounded",
        "anomaly",
        "preserved",
    }
    violations: List[Dict[str, Any]] = []
    for line in str(text or "").splitlines():
        if not contains_protected(line):
            continue
        in_output = line in cleaned
        in_lint_quarantine = line in quarantined_lines
        tokens = [
            token
            for token in re.findall(r"[a-z_]{4,}", line.lower())
            if token not in generic and len(token) >= 5
        ]
        in_router = bool(router_blob.strip() and any(token in router_blob for token in tokens))
        if not in_output and not in_lint_quarantine and not in_router:
            violations.append(
                {
                    "line": line,
                    "reason": "caveat_dropped_from_output_quarantine_and_open",
                }
            )
    return violations


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="SASK report linter and anti-scrub guard")
    parser.add_argument("--file", default=None, help="Report file to lint (default: stdin)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.file:
        text = Path(args.file).read_text(encoding="utf-8")
    else:
        text = sys.stdin.read()
    result = lint_report(text)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True, default=str))
    else:
        print(result["cleaned_text"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
