"""Real-progress health metrics computed strictly from cycle_telemetry.jsonl.

The helper replaces vanity counters with three concrete signals:

* ``artifacts_accepted_24h`` - non-trivial artifacts that passed verification
  in the last 24 hours (trivial/toy proofs and dry-run records are excluded).
* ``toy_pass_rate`` - minimal toy proofs passed / (passed + failed).
* ``repeat_failure_signature`` - short hash of the most common repeated error.

No secrets are read or printed. Missing or malformed telemetry lines are
skipped safely.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

DEFAULT_TELEMETRY_PATH = Path(__file__).resolve().parent.parent / "cycle_telemetry.jsonl"
DEFAULT_WINDOW_HOURS = 24
ACCEPTED_ACTIONS = frozenset({"created", "updated_in_place", "updated", "accepted"})
FAILED_STATUSES = frozenset(
    {"fail", "failed", "error", "blocked", "timeout", "timed_out", "unsat", "unknown", "toy_failed"}
)
VERIFIED_RECORD_TYPES = frozenset(
    {"verification_verdict", "artifact_verification", "verification_result", "verify_result"}
)
TRIVIAL_MARKERS = ("impossible_toy", "minimal_toy", "toy_", "_toy", "trivial", "noop", "no_op", "dry_run")
# Expected physical-boundary walls that are logged on successful cycles too.
# They are informational, not failures, and must not become the dominant
# repeat_failure_signature (for example ``energy_conservation`` hashed to
# ``790c5162a753`` and masked real failures across 2209 cycles).
INFORMATIONAL_WALLS = frozenset({"energy_conservation"})


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _resolve_now(now: Optional[Any]) -> datetime:
    if now is None:
        return _utc_now()
    if isinstance(now, datetime):
        return now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    if isinstance(now, (int, float)):
        return datetime.fromtimestamp(float(now), tz=timezone.utc)
    if isinstance(now, str):
        parsed = _parse_ts(now)
        if parsed is not None:
            return parsed
    raise TypeError("now must be a datetime, epoch number, ISO string, or None")


def load_records(path: Optional[Path | str] = None) -> List[Dict[str, Any]]:
    """Read JSON object records from a JSONL ledger, skipping bad lines."""
    target = Path(path) if path is not None else DEFAULT_TELEMETRY_PATH
    records: List[Dict[str, Any]] = []
    try:
        with target.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                try:
                    item = json.loads(text)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    records.append(item)
    except OSError:
        return []
    return records


def _is_trivial_record(record: Mapping[str, Any]) -> bool:
    if record.get("toy") is True or record.get("is_toy") is True:
        return True
    if record.get("trivial") is True or record.get("noop") is True or record.get("no_op") is True:
        return True
    for key in ("record_type", "event_type", "stage", "label"):
        value = str(record.get(key) or "").lower()
        if any(marker in value for marker in TRIVIAL_MARKERS):
            return True
    return False


def _truthy_pass(record: Mapping[str, Any]) -> bool:
    for key in ("passed", "ok", "verify_passed", "verified"):
        if key in record:
            return bool(record.get(key))
    status = str(record.get("status") or "").strip().lower()
    return status in {"pass", "passed", "ok", "success", "verified", "accepted"}


def _is_accepted_artifact(record: Mapping[str, Any]) -> bool:
    """True for a non-trivial artifact acceptance/verification-pass record."""
    if record.get("dry_run") is True:
        return False
    if _is_trivial_record(record):
        return False
    record_type = str(record.get("record_type") or "").strip().lower()
    if record_type in VERIFIED_RECORD_TYPES:
        return _truthy_pass(record)
    if record_type in {"artifact_accepted", "artifact_verified"}:
        return _truthy_pass(record)
    if record_type == "artifact_synthesis":
        action = str(record.get("action") or "").strip().lower()
        status = str(record.get("status") or "").strip().lower()
        if action not in ACCEPTED_ACTIONS:
            return False
        if status in FAILED_STATUSES:
            return False
        if record.get("toy_ok") is False:
            return False
        if record.get("toy_ok") is True or record.get("verified") is True:
            return True
        return status in {"success", "accepted", "verified", "pass", "passed"}
    return record.get("verified") is True or record.get("verify_passed") is True


def _accepted_key(record: Mapping[str, Any], index: int) -> Any:
    artifact_id = record.get("artifact_id")
    if artifact_id:
        return ("artifact", str(artifact_id), str(record.get("version") or ""))
    cache_key = record.get("cache_key")
    if cache_key:
        return ("cache", str(cache_key))
    return ("record", index)


def _toy_counts(record: Mapping[str, Any]) -> Tuple[int, int, int]:
    """Return (passed, failed, attempted) for one telemetry record."""
    protocol = record.get("build_protocol")
    if isinstance(protocol, Mapping):
        toy = protocol.get("impossible_toy")
        if isinstance(toy, Mapping):
            passed = int(toy.get("passed", 0) or 0)
            failed = int(toy.get("failed", 0) or 0)
            attempted = max(int(toy.get("attempted", 0) or 0), passed + failed)
            if attempted or passed or failed:
                return passed, failed, attempted
    metrics = record.get("metrics")
    if isinstance(metrics, Mapping):
        if any(key in metrics for key in ("protocol_toy_passed", "protocol_toy_failed", "protocol_toy_attempted")):
            passed = int(metrics.get("protocol_toy_passed", 0) or 0)
            failed = int(metrics.get("protocol_toy_failed", 0) or 0)
            attempted = max(int(metrics.get("protocol_toy_attempted", 0) or 0), passed + failed)
            if attempted or passed or failed:
                return passed, failed, attempted
    record_type = str(record.get("record_type") or "").lower()
    if "toy" in record_type:
        passed_ok = _truthy_pass(record)
        return (1, 0, 1) if passed_ok else (0, 1, 1)
    return 0, 0, 0


def _record_is_failure(record: Mapping[str, Any]) -> bool:
    status = str(record.get("status") or "").strip().lower()
    if status in FAILED_STATUSES:
        return True
    if record.get("ok") is False or record.get("passed") is False:
        return True
    metrics = record.get("metrics")
    if isinstance(metrics, Mapping):
        try:
            attempted = int(metrics.get("engineer_attempted", 0) or 0)
            succeeded = int(metrics.get("engineer_succeeded", 0) or 0)
        except (TypeError, ValueError):
            attempted, succeeded = 0, 0
        if attempted > succeeded:
            return True
    return False


def _failure_reasons(record: Mapping[str, Any]) -> List[str]:
    reasons: List[str] = []
    is_failure = _record_is_failure(record)
    # Wall hits are only failure evidence when the record itself failed, and
    # informational physical-boundary walls are always excluded.
    if is_failure:
        for key in ("wall_hit_reasons", "walls"):
            value = record.get(key)
            if isinstance(value, list):
                for item in value:
                    text = str(item or "").strip()
                    if text and _normalize_failure(text) not in INFORMATIONAL_WALLS:
                        reasons.append(text)
    status = str(record.get("status") or "").strip().lower()
    ok = record.get("ok")
    passed = record.get("passed")
    if is_failure:
        for key in ("reason", "error", "reason_code", "message"):
            value = record.get(key)
            if isinstance(value, str) and value.strip():
                reasons.append(value.strip())
                break
    if record.get("error") and not isinstance(record.get("error"), str):
        reasons.append(str(record.get("error")))
    provenance = record.get("provenance")
    if isinstance(provenance, Mapping):
        fallbacks = provenance.get("silent_fallbacks")
        if isinstance(fallbacks, list):
            for item in fallbacks:
                text = str(item or "").strip()
                if text:
                    reasons.append(f"silent_fallback:{text}")
    metrics = record.get("metrics")
    if isinstance(metrics, Mapping):
        try:
            attempted = int(metrics.get("engineer_attempted", 0) or 0)
            succeeded = int(metrics.get("engineer_succeeded", 0) or 0)
        except (TypeError, ValueError):
            attempted, succeeded = 0, 0
        if attempted > succeeded:
            reasons.append("engineer_attempt_failed")
    return reasons


def _normalize_failure(text: str) -> str:
    lowered = re.sub(r"\s+", " ", str(text or "").strip().lower())
    lowered = re.sub(r"\b[0-9a-f]{8,}\b", "<hex>", lowered)
    lowered = re.sub(r"\d+", "<n>", lowered)
    return lowered[:240]


def failure_signature(text: str) -> str:
    """Stable short key for a normalized failure reason."""
    normalized = _normalize_failure(text)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]


def compute_health_metrics(
    telemetry_path: Optional[Path | str] = None,
    *,
    now: Optional[Any] = None,
    window_hours: float = DEFAULT_WINDOW_HOURS,
    records: Optional[Iterable[Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Compute real-progress metrics strictly from the telemetry ledger."""
    moment = _resolve_now(now)
    window_start = moment - timedelta(hours=float(window_hours))
    items = list(records) if records is not None else load_records(telemetry_path)

    accepted_keys = set()
    accepted_artifacts = 0
    toy_passed_total = 0
    toy_failed_total = 0
    toy_attempted_total = 0
    failure_counts: Counter = Counter()
    failure_reasons: Dict[str, str] = {}

    for index, record in enumerate(items):
        if not isinstance(record, Mapping):
            continue
        if _is_accepted_artifact(record):
            stamp = _parse_ts(record.get("ts"))
            if stamp is not None and window_start <= stamp <= moment:
                key = _accepted_key(record, index)
                if key not in accepted_keys:
                    accepted_keys.add(key)
                    accepted_artifacts += 1
        passed, failed, attempted = _toy_counts(record)
        toy_passed_total += passed
        toy_failed_total += failed
        toy_attempted_total += attempted
        for reason in _failure_reasons(record):
            normalized = _normalize_failure(reason)
            if not normalized:
                continue
            signature = failure_signature(reason)
            failure_counts[signature] += 1
            failure_reasons.setdefault(signature, reason)

    toy_denominator = toy_passed_total + toy_failed_total
    toy_pass_rate = round(toy_passed_total / toy_denominator, 6) if toy_denominator else 0.0

    repeat_signature: Optional[str] = None
    repeat_reason: Optional[str] = None
    repeat_count = 0
    if failure_counts:
        repeat_signature, repeat_count = sorted(
            failure_counts.items(), key=lambda pair: (-pair[1], pair[0])
        )[0]
        repeat_reason = failure_reasons.get(repeat_signature)

    return {
        "generated_at": moment.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "telemetry_path": str(Path(telemetry_path) if telemetry_path is not None else DEFAULT_TELEMETRY_PATH),
        "records_scanned": len(items),
        "window_hours": float(window_hours),
        "artifacts_accepted_24h": int(accepted_artifacts),
        "toy_pass_rate": float(toy_pass_rate),
        "toy_proofs_passed": int(toy_passed_total),
        "toy_proofs_failed": int(toy_failed_total),
        "toy_proofs_attempted": int(toy_attempted_total),
        "repeat_failure_signature": repeat_signature,
        "repeat_failure_reason": repeat_reason,
        "repeat_failure_count": int(repeat_count),
    }


def compact_metrics(telemetry_path: Optional[Path | str] = None, **kwargs: Any) -> Dict[str, Any]:
    """Return only the per-cycle metric fields written by engineer.py."""
    full = compute_health_metrics(telemetry_path, **kwargs)
    return {
        "artifacts_accepted_24h": full["artifacts_accepted_24h"],
        "toy_pass_rate": full["toy_pass_rate"],
        "repeat_failure_signature": full["repeat_failure_signature"],
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Compute SASK real-progress health metrics")
    parser.add_argument("--telemetry", default=str(DEFAULT_TELEMETRY_PATH))
    parser.add_argument("--now", default=None, help="ISO timestamp override (default: current UTC)")
    parser.add_argument("--window-hours", type=float, default=DEFAULT_WINDOW_HOURS)
    parser.add_argument("--json", action="store_true", help="print JSON report")
    args = parser.parse_args(argv)
    report = compute_health_metrics(
        args.telemetry,
        now=args.now,
        window_hours=args.window_hours,
    )
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(
            f"artifacts_accepted_24h={report['artifacts_accepted_24h']} "
            f"toy_pass_rate={report['toy_pass_rate']} "
            f"repeat_failure_signature={report['repeat_failure_signature']}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
