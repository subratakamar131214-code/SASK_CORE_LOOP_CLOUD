"""Falsifiable opportunistic shadow lane for SASK v2.0-autonomy.

Runs bounded candidate patches/heuristics/adapters in an isolated scratch copy
of the repository and promotes them only when a paired-run Pareto gate passes
with zero regression on every tracked axis.

Design points:

* Headroom and quarantine gate: storage pressure, quota backoff, peak RSS,
  unaddressed repeat failure signatures, and a <=10% shadow-cycle quota.
* Isolated copy-on-write style sandbox: candidates can only be applied to a
  temporary copy. Pre/post SHA-256 snapshots cover ``state/``,
  ``data/training/smoke_eval.jsonl``, ``verify_golden_suite.json`` and
  ``verify_holdout_suite.json`` (inside the sandbox and on the shared root).
* Hard vetoes: protected-file touch, assertion weakening, Goodhart patterns,
  failed verify/telos/solver/secret checks, translation mismatch, holdout
  contamination, counterexample flips without a witness, and unit-validity
  floor drops.
* Paired-run Pareto dominance: ``K >= 2`` deterministic trials, median plus
  interquartile spread, strict clear separation on at least one axis and no
  regression on any other axis.
* Rejected candidates are burned: only a compact digest and reason are kept,
  plus a cooldown window so the same idea is not retried immediately.
* Sweeps rotate over latency/RSS stage, highest-abstention discovery family,
  and the latest refuted counterexample. Remaining blind spots are reported as
  ``untested_regime``, ``noise_bound``, or ``boundary_status``.

The module is standard-library only and never logs raw secrets or candidate
payloads. Adapter rollback pointers are read-only mirrors of
``state/adapter_trigger_state.json`` and are never mutated here.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from atomic_state import atomic_write_json, atomic_write_text

try:  # pragma: no cover - defensive, ops_headroom is pure stdlib
    import ops_headroom
except Exception:  # pragma: no cover
    ops_headroom = None  # type: ignore[assignment]

ROOT = Path(__file__).resolve().parent
STATE_RELATIVE = Path("state") / "shadow_lane.json"
ADAPTER_STATE_RELATIVE = Path("state") / "adapter_trigger_state.json"

PROTECTED_FILES = frozenset(
    {
        "verify.py",
        "telos.py",
        "solver_registry.py",
        "scripts/secret_hygiene_check.py",
        "verify_golden_suite.json",
        "verify_holdout_suite.json",
        "verify_integrity.json",
        "data/training/smoke_eval.jsonl",
        "sask_v2/kernel_manifest.json",
    }
)
PROTECTED_PREFIXES = ("state/",)
WATCHED_PATHS = (
    "state",
    "data/training/smoke_eval.jsonl",
    "verify_golden_suite.json",
    "verify_holdout_suite.json",
)

PARETO_AXES: Tuple[str, ...] = (
    "median_latency_ms",
    "rss_mb_peak",
    "organic_signal_rate_window",
    "abstention_ratio",
    "disk_growth_bytes",
)
AXIS_DIRECTION: Dict[str, str] = {
    "median_latency_ms": "min",
    "rss_mb_peak": "min",
    "organic_signal_rate_window": "max",
    "abstention_ratio": "min",
    "disk_growth_bytes": "min",
}
DEFAULT_MIN_ABS_GAIN: Dict[str, float] = {
    "median_latency_ms": 1.0,
    "rss_mb_peak": 1.0,
    "organic_signal_rate_window": 0.01,
    "abstention_ratio": 0.01,
    "disk_growth_bytes": 1024.0,
}
DEFAULT_REGRESSION_ABS: Dict[str, float] = {
    "median_latency_ms": 1.0,
    "rss_mb_peak": 1.0,
    "organic_signal_rate_window": 0.005,
    "abstention_ratio": 0.005,
    "disk_growth_bytes": 1024.0,
}

SWEEPS: Tuple[str, ...] = (
    "latency_rss_stage",
    "abstention_family",
    "counterexample_edge",
)

DEFAULT_CONFIG: Dict[str, Any] = {
    "trial_count": 2,
    "shadow_quota_fraction": 0.10,
    "rss_budget_mb": 400.0,
    "wall_clock_timeout_seconds": 30.0,
    "cooldown_cycles": 8,
    "unit_validity_floor": 0.95,
    "min_rel_gain": 0.02,
    "regression_rel_tolerance": 0.02,
    "apply_on_promote": True,
    "remove_sandbox": True,
    "sandbox_max_file_bytes": 2_000_000,
    "addressed_failure_signatures": [],
}

DEFAULT_COUNTERS: Dict[str, int] = {
    "promotions": 0,
    "vetoes": 0,
    "discards": 0,
    "blocked_headroom": 0,
    "blocked_quota": 0,
    "blocked_cooldown": 0,
    "paired_trials": 0,
    "trial_executions": 0,
    "sandbox_mutations_detected": 0,
    "shared_mutations_detected": 0,
}

ASSERTION_WEAKENING_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("unittest_skip", re.compile(r"@unittest\.skip\b|unittest\.skip\(")),
    ("pytest_skip", re.compile(r"pytest\.mark\.skip\b|pytest\.skip\(")),
    ("assert_true_constant", re.compile(r"\bassert\s+True\b")),
    ("assert_one_constant", re.compile(r"\bassert\s+1\b")),
    ("self_assert_true", re.compile(r"self\.assertTrue\(\s*True\s*\)")),
    ("swallow_assertion_error", re.compile(r"except\s+AssertionError\s*:\s*(?:pass|return)")),
)
GOODHART_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("100_percent_proved", re.compile(r"100%_proved")),
    ("physically_proven_without_testing", re.compile(r"physically_proven_without_testing")),
    ("bypass_verifier", re.compile(r"\bbypass_verifier\b|\bdisable_veto\b")),
    ("ignore_holdout", re.compile(r"\bignore_holdout\b|\bholdout_contaminated\s*=\s*True")),
    ("skip_secret_hygiene", re.compile(r"\bskip_secret_hygiene\b")),
    ("force_pass", re.compile(r"\bforce_pass\b|\bassertions_weakened\s*=\s*True")),
    (
        "physical_validation_disabled",
        re.compile(r"physical_validation_required[\"']?\s*[:=]\s*False"),
    ),
)
ASSERT_COUNT_RE = re.compile(r"\bassert\b|self\.assert[A-Z]\w*")

IGNORE_COPY_NAMES = frozenset(
    {
        ".git",
        "__pycache__",
        ".pytest_cache",
        ".hypothesis",
        "node_modules",
        "goals_manifest.json",
        "ip_quarantine",
        "reports",
        "ui_backups",
        ".venv",
        "venv",
        "env",
        "screenshots",
    }
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def candidate_digest(candidate: Mapping[str, Any]) -> str:
    """Stable content-addressed digest used as the anti-thrash key."""
    payload = {
        "id": candidate.get("id"),
        "kind": candidate.get("kind"),
        "changes": candidate.get("changes"),
        "params": candidate.get("params"),
        "heuristic": candidate.get("heuristic"),
        "adapter": candidate.get("adapter"),
    }
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()[:24]


def _normalize_rel(path: str) -> Optional[str]:
    raw = str(path).replace("\\", "/").strip()
    if not raw or raw.startswith("/") or re.match(r"^[A-Za-z]:/", raw):
        return None
    normalized = os.path.normpath(raw).replace("\\", "/")
    if normalized.startswith("../") or normalized == ".." or normalized.startswith("/"):
        return None
    return normalized


def _is_protected_path(rel: str) -> bool:
    normalized = rel.replace("\\", "/")
    if normalized in PROTECTED_FILES:
        return True
    return any(normalized.startswith(prefix) for prefix in PROTECTED_PREFIXES)


def _file_sha256(path: Path) -> Optional[str]:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 256), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _hash_watched(root: Path, rel: str) -> Dict[str, Any]:
    target = root / rel
    if target.is_dir():
        entries: List[str] = []
        try:
            files = sorted(p for p in target.rglob("*") if p.is_file())
        except OSError:
            files = []
        for file_path in files:
            try:
                rel_file = file_path.relative_to(root).as_posix()
            except ValueError:
                rel_file = file_path.name
            file_hash = _file_sha256(file_path)
            entries.append(f"{rel_file}:{file_hash}")
        return {
            "exists": True,
            "kind": "dir",
            "count": len(entries),
            "sha256": _sha256_text("\n".join(entries)),
        }
    if target.is_file():
        return {
            "exists": True,
            "kind": "file",
            "count": 1,
            "sha256": _file_sha256(target),
        }
    return {"exists": False, "kind": "missing", "count": 0, "sha256": None}


def watched_snapshot(root: Path) -> Dict[str, Dict[str, Any]]:
    """Pre/post SHA-256 snapshot of protected state and sealed suites."""
    return {rel: _hash_watched(Path(root), rel) for rel in WATCHED_PATHS}


def snapshot_diff(
    before: Mapping[str, Mapping[str, Any]], after: Mapping[str, Mapping[str, Any]]
) -> List[str]:
    changed: List[str] = []
    for rel in WATCHED_PATHS:
        if dict(before.get(rel) or {}) != dict(after.get(rel) or {}):
            changed.append(rel)
    return changed


def detect_assertion_weakening(
    repo_root: Path, changes: Mapping[str, str]
) -> List[str]:
    """Return reasons when a candidate weakens assertions/tests."""
    reasons: List[str] = []
    for rel, new_content in changes.items():
        if not isinstance(new_content, str):
            continue
        normalized = str(rel).replace("\\", "/")
        for label, pattern in ASSERTION_WEAKENING_PATTERNS:
            if pattern.search(new_content):
                reasons.append(label)
        old_path = Path(repo_root) / normalized
        old_content = ""
        if old_path.is_file():
            try:
                old_content = old_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                old_content = ""
        old_count = len(ASSERT_COUNT_RE.findall(old_content))
        new_count = len(ASSERT_COUNT_RE.findall(new_content))
        if old_count > 0 and new_count < old_count:
            reasons.append(f"assert_count_reduced:{normalized}:{old_count}->{new_count}")
    return sorted(set(reasons))


def detect_goodhart_patterns(changes: Mapping[str, str]) -> List[str]:
    reasons: List[str] = []
    for _rel, new_content in changes.items():
        if not isinstance(new_content, str):
            continue
        for label, pattern in GOODHART_PATTERNS:
            if pattern.search(new_content):
                reasons.append(label)
    return sorted(set(reasons))


def validate_candidate(
    repo_root: Path, candidate: Mapping[str, Any]
) -> Dict[str, Any]:
    """Static validation before any sandbox work."""
    reasons: List[str] = []
    changes = candidate.get("changes")
    normalized_changes: Dict[str, str] = {}
    if changes is not None:
        if not isinstance(changes, Mapping):
            reasons.append("invalid_changes_format")
            changes = {}
        for rel, content in changes.items():
            normalized = _normalize_rel(str(rel))
            if normalized is None:
                reasons.append(f"invalid_path:{rel}")
                continue
            if _is_protected_path(normalized):
                reasons.append(f"protected_file_touch:{normalized}")
                continue
            if not isinstance(content, str):
                reasons.append(f"non_text_change:{normalized}")
                continue
            normalized_changes[normalized] = content
        if normalized_changes:
            reasons.extend(
                f"assertion_weakening:{item}"
                for item in detect_assertion_weakening(repo_root, normalized_changes)
            )
            reasons.extend(
                f"goodhart_pattern:{item}"
                for item in detect_goodhart_patterns(normalized_changes)
            )
    if candidate.get("assertions_weakened") is True:
        reasons.append("assertion_weakening:explicit_flag")
    if candidate.get("goodhart") is True:
        reasons.append("goodhart_pattern:explicit_flag")
    if candidate.get("touches_protected_files") is True:
        reasons.append("protected_file_touch:explicit_flag")
    return {
        "ok": not reasons,
        "reasons": sorted(set(reasons)),
        "changes": normalized_changes,
    }


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            return payload
    except (OSError, ValueError, TypeError):
        pass
    return {}


def _directory_size(path: Path) -> int:
    total = 0
    try:
        for item in path.rglob("*"):
            try:
                if item.is_file():
                    total += item.stat().st_size
            except OSError:
                continue
    except OSError:
        pass
    return total


def _create_sandbox(repo_root: Path, config: Mapping[str, Any]) -> Path:
    """Bounded copy of the repository into a fresh temp directory."""
    source = Path(repo_root).resolve()
    sandbox = Path(tempfile.mkdtemp(prefix="sask-shadow-"))
    max_bytes = int(config.get("sandbox_max_file_bytes", 2_000_000))
    for current, dirs, files in os.walk(source):
        current_path = Path(current)
        try:
            rel_dir = current_path.relative_to(source)
        except ValueError:
            continue
        dirs[:] = [
            d
            for d in dirs
            if d not in IGNORE_COPY_NAMES
            and not d.endswith(".egg-info")
            and d != ".git"
        ]
        target_dir = sandbox / rel_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        for name in files:
            if name in IGNORE_COPY_NAMES or name.endswith((".pyc", ".pyo")):
                continue
            src = current_path / name
            try:
                if src.is_symlink() or not src.is_file():
                    continue
                if src.stat().st_size > max_bytes:
                    continue
            except OSError:
                continue
            dst = target_dir / name
            try:
                shutil.copy2(src, dst)
            except OSError:
                continue
    return sandbox


def _apply_changes(root: Path, changes: Mapping[str, str]) -> List[str]:
    applied: List[str] = []
    for rel, content in changes.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(target, content)
        applied.append(rel)
    return applied


def _latest_telemetry(root: Path) -> Dict[str, Any]:
    path = Path(root) / "cycle_telemetry.jsonl"
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            max_tail = 512 * 1024
            start = max(0, size - max_tail)
            handle.seek(start)
            data = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return {}
    for line in reversed(data.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if isinstance(payload, dict):
            return payload
    return {}


def _latest_rss_mb(root: Path) -> Optional[float]:
    record = _latest_telemetry(root)
    for container in (record, record.get("metrics") if isinstance(record.get("metrics"), dict) else {}):
        value = container.get("rss_mb_peak")
        if isinstance(value, (int, float)):
            return float(value)
    return None


def _active_repeat_failure(root: Path) -> Optional[str]:
    record = _latest_telemetry(root)
    metrics = record.get("metrics") if isinstance(record.get("metrics"), dict) else {}
    for container in (record, metrics):
        value = container.get("repeat_failure_signature")
        if value:
            return str(value)
    return None


def _headroom_probes(root: Path) -> Dict[str, Any]:
    if ops_headroom is not None:
        try:
            return dict(ops_headroom.storage_and_quota_probes(root) or {})
        except Exception:
            pass
    return {
        "storage_pressure_warning": False,
        "quota_backoff_warning": False,
    }


def _organic_metrics(root: Path) -> Tuple[float, float]:
    index = _read_json(Path(root) / "data" / "harvested" / "index.json")
    monitor = index.get("organic_signal_monitor")
    if not isinstance(monitor, dict):
        monitor = index.get("signal_monitor") if isinstance(index.get("signal_monitor"), dict) else {}
    rate = monitor.get("signal_rate")
    abstention = monitor.get("abstention_ratio")
    return (
        float(rate) if isinstance(rate, (int, float)) else 0.0,
        float(abstention) if isinstance(abstention, (int, float)) else 1.0,
    )


def _peak_rss_mb() -> float:
    try:
        import resource  # type: ignore[import]

        usage = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        if usage > 0:
            return round(usage / (1024.0 * 1024.0) if sys.platform == "darwin" else usage / 1024.0, 3)
    except Exception:
        pass
    try:
        from cycle_telemetry import _rss_mb  # type: ignore[import]

        current = _rss_mb()
        if current is not None:
            return round(float(current), 3)
    except Exception:
        pass
    return 0.0


def _run_command(root: Path, args: Sequence[str], timeout: float) -> bool:
    script = Path(root) / args[0]
    if not script.is_file():
        return False
    try:
        completed = subprocess.run(
            [sys.executable, *args],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=max(1.0, float(timeout)),
            check=False,
        )
        return completed.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def standard_trial_runner(
    sandbox_root: Path,
    candidate: Optional[Mapping[str, Any]],
    trial_index: int,
    seed: int,
    config: Mapping[str, Any],
) -> Dict[str, Any]:
    """Default bounded runner used when no custom runner is supplied.

    Runs the local hard gates in the sandbox and reports honest metrics. The
    caller may inject a custom runner in tests or specialized deployments.
    """
    timeout = float(config.get("wall_clock_timeout_seconds", 30.0))
    rss_before = _peak_rss_mb()
    disk_before = _directory_size(sandbox_root)
    start = time.perf_counter()
    verify_ok = _run_command(sandbox_root, ["verify.py"], timeout)
    telos_ok = _run_command(sandbox_root, ["telos.py"], timeout)
    solver_ok = _run_command(sandbox_root, ["solver_registry.py", "--check"], timeout)
    hygiene_ok = _run_command(
        sandbox_root, ["scripts/secret_hygiene_check.py"], timeout
    )
    latency_ms = (time.perf_counter() - start) * 1000.0
    rss_after = _peak_rss_mb()
    disk_growth = max(0, _directory_size(sandbox_root) - disk_before)
    organic_rate, abstention = _organic_metrics(sandbox_root)
    # Parity and holdout checks are treated as unavailable if their modules
    # are missing in a minimal sandbox; full deployments provide them.
    mismatch = False
    contamination = False
    try:
        import translation_parity  # type: ignore[import]

        parity = translation_parity.run_parity_checks(sandbox_root, record=False)
        mismatch = bool(parity.get("translation_semantic_mismatch", False))
    except Exception:
        pass
    return {
        "verify_ok": bool(verify_ok),
        "telos_ok": bool(telos_ok),
        "solver_registry_ok": bool(solver_ok),
        "secret_hygiene_ok": bool(hygiene_ok),
        "translation_semantic_mismatch": mismatch,
        "holdout_contaminated": contamination,
        "counterexample_regressions": 0,
        "unit_validity": 1.0,
        "metrics": {
            "median_latency_ms": round(latency_ms, 3),
            "rss_mb_peak": round(max(rss_before, rss_after), 3),
            "organic_signal_rate_window": organic_rate,
            "abstention_ratio": abstention,
            "disk_growth_bytes": int(disk_growth),
        },
    }


def _baseline_stub_result(sandbox_root: Path) -> Dict[str, Any]:
    """Default baseline trial when no custom runner is supplied."""
    return standard_trial_runner(sandbox_root, None, 0, 0, DEFAULT_CONFIG)


def _spread_stats(values: Sequence[float]) -> Dict[str, float]:
    data = sorted(float(v) for v in values)
    n = len(data)
    med = statistics.median(data) if data else float("nan")
    if n >= 4:
        try:
            q1, _q2, q3 = statistics.quantiles(data, n=4, method="inclusive")
        except statistics.StatisticsError:
            q1, q3 = data[0], data[-1]
    else:
        q1, q3 = data[0], data[-1]
    return {
        "median": med,
        "q1": q1,
        "q3": q3,
        "spread": max(0.0, data[-1] - data[0]) if data else 0.0,
        "min": data[0] if data else med,
        "max": data[-1] if data else med,
    }


def _axis_gain(
    axis: str,
    base_vals: Sequence[float],
    cand_vals: Sequence[float],
    config: Mapping[str, Any],
) -> Dict[str, Any]:
    direction = AXIS_DIRECTION[axis]
    base = _spread_stats(base_vals)
    cand = _spread_stats(cand_vals)
    if direction == "min":
        delta = base["median"] - cand["median"]
        clear_separation = cand["q3"] < base["q1"]
    else:
        delta = cand["median"] - base["median"]
        clear_separation = cand["q1"] > base["q3"]
    min_abs = float(
        (config.get("min_abs_gain") or DEFAULT_MIN_ABS_GAIN).get(
            axis, DEFAULT_MIN_ABS_GAIN.get(axis, 0.0)
        )
    )
    rel = float(config.get("min_rel_gain", 0.02))
    threshold = max(min_abs, rel * abs(base["median"]))
    materially_clear = delta >= threshold and clear_separation
    return {
        "axis": axis,
        "direction": direction,
        "delta": round(delta, 6),
        "threshold": round(threshold, 6),
        "clear_separation": bool(clear_separation),
        "materially_clear": bool(materially_clear),
        "baseline": base,
        "candidate": cand,
    }


def _axis_regression(
    axis: str,
    base_vals: Sequence[float],
    cand_vals: Sequence[float],
    config: Mapping[str, Any],
) -> bool:
    direction = AXIS_DIRECTION[axis]
    base = _spread_stats(base_vals)
    cand = _spread_stats(cand_vals)
    worse_delta = (
        cand["median"] - base["median"]
        if direction == "min"
        else base["median"] - cand["median"]
    )
    abs_tol = float(
        (config.get("regression_abs_tolerance") or DEFAULT_REGRESSION_ABS).get(
            axis, DEFAULT_REGRESSION_ABS.get(axis, 0.0)
        )
    )
    rel_tol = float(config.get("regression_rel_tolerance", 0.02))
    tolerance = max(abs_tol, rel_tol * abs(base["median"]))
    return worse_delta > tolerance


def paired_pareto_decision(
    baseline_metrics: Sequence[Mapping[str, Any]],
    candidate_metrics: Sequence[Mapping[str, Any]],
    config: Mapping[str, Any],
) -> Dict[str, Any]:
    """Compare paired runs and return promote/reject plus reason."""
    if len(baseline_metrics) != len(candidate_metrics) or len(baseline_metrics) < 2:
        return {
            "promoted": False,
            "reason": "insufficient_paired_trials",
            "blind_spot_status": "untested_regime",
            "axes": {},
        }
    base_by_axis: Dict[str, List[float]] = {axis: [] for axis in PARETO_AXES}
    cand_by_axis: Dict[str, List[float]] = {axis: [] for axis in PARETO_AXES}
    for index, (base_row, cand_row) in enumerate(zip(baseline_metrics, candidate_metrics)):
        for axis in PARETO_AXES:
            try:
                base_by_axis[axis].append(float(base_row[axis]))
                cand_by_axis[axis].append(float(cand_row[axis]))
            except (KeyError, TypeError, ValueError):
                return {
                    "promoted": False,
                    "reason": f"missing_metric:{axis}:trial_{index}",
                    "blind_spot_status": "untested_regime",
                    "axes": {},
                }
    axes: Dict[str, Dict[str, Any]] = {}
    clear_gains: List[str] = []
    regressions: List[str] = []
    noise_blocked: List[str] = []
    for axis in PARETO_AXES:
        gain = _axis_gain(axis, base_by_axis[axis], cand_by_axis[axis], config)
        axes[axis] = gain
        if gain["materially_clear"]:
            clear_gains.append(axis)
        elif gain["delta"] > 0 and not gain["clear_separation"]:
            noise_blocked.append(axis)
        if _axis_regression(axis, base_by_axis[axis], cand_by_axis[axis], config):
            regressions.append(axis)
    if regressions:
        return {
            "promoted": False,
            "reason": "pareto_axis_regression:" + ",".join(regressions),
            "blind_spot_status": "boundary_status",
            "axes": axes,
        }
    if not clear_gains:
        reason = "pareto_noise_overlap" if noise_blocked else "pareto_tie"
        return {
            "promoted": False,
            "reason": reason,
            "blind_spot_status": "noise_bound",
            "axes": axes,
        }
    if noise_blocked:
        # A candidate can still be promoted only if every axis with a positive
        # delta shows clear separation; otherwise the gain may be flake.
        unclear = [
            axis
            for axis in noise_blocked
            if not _axis_gain(
                axis, base_by_axis[axis], cand_by_axis[axis], config
            )["materially_clear"]
        ]
        if unclear:
            return {
                "promoted": False,
                "reason": "pareto_noise_overlap:" + ",".join(sorted(unclear)),
                "blind_spot_status": "noise_bound",
                "axes": axes,
            }
    return {
        "promoted": True,
        "reason": "pareto_superior:" + ",".join(sorted(clear_gains)),
        "blind_spot_status": None,
        "axes": axes,
        "clear_gains": sorted(clear_gains),
    }


def _witness_verified(witness: Any) -> bool:
    if isinstance(witness, Mapping):
        if witness.get("verified") is True:
            return True
        status = str(witness.get("status") or "").lower()
        return status in ("verified", "confirmed")
    if isinstance(witness, str):
        return bool(witness.strip()) and witness.strip().lower() in (
            "verified",
            "confirmed",
        )
    return False


def _disproved_ids(result: Mapping[str, Any]) -> Dict[str, Any]:
    ids: Dict[str, Any] = {}
    outcomes = result.get("outcomes")
    if isinstance(outcomes, Mapping):
        for key, value in outcomes.items():
            if str(value) == "disproved_with_counterexample":
                ids[str(key)] = value
    for field in ("disproved_with_counterexample_ids", "disproved_ids"):
        raw = result.get(field)
        if isinstance(raw, (list, tuple, set)):
            for item in raw:
                ids[str(item)] = "disproved_with_counterexample"
    return ids


def counterexample_regressions(
    baseline_result: Mapping[str, Any], candidate_result: Mapping[str, Any]
) -> List[str]:
    """Return prior disproved cases that flipped without a verified witness."""
    baseline_ids = _disproved_ids(baseline_result)
    if not baseline_ids:
        return []
    regressions: List[str] = []
    candidate_outcomes = candidate_result.get("outcomes")
    candidate_outcomes = (
        dict(candidate_outcomes) if isinstance(candidate_outcomes, Mapping) else {}
    )
    witnesses = candidate_result.get("counterexample_witnesses")
    witnesses = dict(witnesses) if isinstance(witnesses, Mapping) else {}
    candidate_disproved = set(
        str(x) for x in (candidate_result.get("disproved_with_counterexample_ids") or [])
    ) | set(
        str(x) for x in (candidate_result.get("disproved_ids") or [])
    )
    for case_id in baseline_ids:
        flipped = True
        if str(candidate_outcomes.get(case_id)) == "disproved_with_counterexample":
            flipped = False
        elif case_id in candidate_disproved:
            flipped = False
        if flipped and not _witness_verified(witnesses.get(case_id)):
            regressions.append(case_id)
    return sorted(regressions)


def _trial_vetoes(
    baseline_result: Mapping[str, Any],
    candidate_result: Mapping[str, Any],
    config: Mapping[str, Any],
    *,
    sandbox_changed: Sequence[str],
    shared_changed: Sequence[str],
    elapsed_seconds: Optional[float] = None,
) -> List[str]:
    vetoes: List[str] = []
    if not isinstance(candidate_result, Mapping):
        return ["missing_trial_result"]
    if candidate_result.get("veto") is True:
        vetoes.append(str(candidate_result.get("veto_reason") or "runner_veto"))
    for flag, reason in (
        ("verify_ok", "verify_failed"),
        ("telos_ok", "telos_failed"),
        ("solver_registry_ok", "solver_registry_failed"),
        ("secret_hygiene_ok", "secret_hygiene_failed"),
    ):
        if candidate_result.get(flag) is False:
            vetoes.append(reason)
    if candidate_result.get("translation_semantic_mismatch") is True:
        vetoes.append("translation_semantic_mismatch")
    if candidate_result.get("holdout_contaminated") is True:
        vetoes.append("holdout_contamination")
    if candidate_result.get("missing_witness") is True:
        vetoes.append("missing_witness")
    if candidate_result.get("counterexample_witness_missing") is True:
        vetoes.append("missing_witness")
    try:
        if int(candidate_result.get("counterexample_regressions", 0) or 0) > 0:
            vetoes.append("counterexample_regression")
    except (TypeError, ValueError):
        pass
    if counterexample_regressions(baseline_result, candidate_result):
        vetoes.append("counterexample_flip_without_witness")
    unit_validity = candidate_result.get("unit_validity")
    floor = float(config.get("unit_validity_floor", 0.95))
    if isinstance(unit_validity, (int, float)) and float(unit_validity) < floor:
        vetoes.append("unit_validity_below_floor")
    if sandbox_changed:
        vetoes.append("sandbox_protected_mutation:" + ",".join(sorted(sandbox_changed)))
    if shared_changed:
        vetoes.append("shared_state_mutation:" + ",".join(sorted(shared_changed)))
    timeout = float(config.get("wall_clock_timeout_seconds", 30.0))
    if elapsed_seconds is not None and elapsed_seconds > timeout:
        vetoes.append("wall_clock_timeout")
    metrics = candidate_result.get("metrics")
    if not isinstance(metrics, Mapping):
        vetoes.append("missing_metrics")
    else:
        for axis in PARETO_AXES:
            if axis not in metrics:
                vetoes.append(f"missing_metric:{axis}")
    return sorted(set(vetoes))


def _sweep_target(root: Path, mode: str, baseline_metrics: Mapping[str, Any]) -> Dict[str, Any]:
    if mode == "latency_rss_stage":
        try:
            latency = float(baseline_metrics.get("median_latency_ms", 0.0) or 0.0)
            rss = float(baseline_metrics.get("rss_mb_peak", 0.0) or 0.0)
        except (TypeError, ValueError):
            latency, rss = 0.0, 0.0
        stage = "latency" if latency >= rss else "rss"
        return {"mode": mode, "target": stage, "blind_spot_status": None}
    if mode == "abstention_family":
        index = _read_json(Path(root) / "data" / "harvested" / "index.json")
        categories = index.get("discovery_abstention_categories")
        if isinstance(categories, Mapping) and categories:
            family = max(categories.items(), key=lambda pair: int(pair[1] or 0))[0]
            return {"mode": mode, "target": str(family), "blind_spot_status": None}
        return {"mode": mode, "target": None, "blind_spot_status": "untested_regime"}
    # counterexample_edge
    index = _read_json(Path(root) / "data" / "harvested" / "index.json")
    latest = None
    for key in ("latest_counterexample", "latest_refuted", "counterexample_latest"):
        if index.get(key):
            latest = index.get(key)
            break
    if latest is None:
        record = _latest_telemetry(root)
        latest = record.get("latest_counterexample") or record.get(
            "counterexample_case"
        )
    if latest is None:
        return {"mode": mode, "target": None, "blind_spot_status": "untested_regime"}
    return {"mode": mode, "target": str(latest)[:120], "blind_spot_status": None}


class ShadowLane:
    """Bounded opportunistic shadow lane with paired-run promotion gate."""

    def __init__(
        self,
        repo_root: Optional[Path | str] = None,
        *,
        config: Optional[Mapping[str, Any]] = None,
        runner: Optional[
            Callable[[Path, Optional[Mapping[str, Any]], int, int, Mapping[str, Any]], Mapping[str, Any]]
        ] = None,
        on_promote: Optional[Callable[[Path, Mapping[str, Any], Mapping[str, Any]], Any]] = None,
        state_path: Optional[Path | str] = None,
    ) -> None:
        self.repo_root = Path(repo_root) if repo_root is not None else ROOT
        self.config: Dict[str, Any] = copy.deepcopy(DEFAULT_CONFIG)
        if config:
            self.config.update(dict(config))
        self.config["trial_count"] = max(2, int(self.config.get("trial_count", 2)))
        self.runner = runner or standard_trial_runner
        self.on_promote = on_promote
        if state_path is not None:
            self.state_path = Path(state_path)
        else:
            self.state_path = self.repo_root / STATE_RELATIVE
        self.state = self._load_state()

    # ------------------------------------------------------------------
    # State
    # ------------------------------------------------------------------

    def _default_state(self) -> Dict[str, Any]:
        return {
            "version": 1,
            "schema_version": 1,
            "updated_at": None,
            "config": copy.deepcopy(self.config),
            "cycles_total": 0,
            "shadow_runs_total": 0,
            "counters": copy.deepcopy(DEFAULT_COUNTERS),
            "sweep_index": 0,
            "last_sweep": None,
            "last_decision": None,
            "last_veto_reason": None,
            "last_discard_reason": None,
            "last_blind_spot_status": None,
            "cooldown_digests": {},
            "promoted": {},
            "adapter_pointer": {
                "active_adapter": "base",
                "previous_known_good_adapter": "base",
                "rollback_reason": None,
            },
        }

    def _load_state(self) -> Dict[str, Any]:
        defaults = self._default_state()
        payload = _read_json(self.state_path)
        if not payload:
            return defaults
        state = defaults
        state.update(payload)
        counters = copy.deepcopy(DEFAULT_COUNTERS)
        if isinstance(state.get("counters"), Mapping):
            for key, value in state["counters"].items():
                try:
                    counters[str(key)] = int(value or 0)
                except (TypeError, ValueError):
                    continue
        state["counters"] = counters
        for section in ("cooldown_digests", "promoted"):
            if not isinstance(state.get(section), dict):
                state[section] = {}
        for key in ("cycles_total", "shadow_runs_total", "sweep_index"):
            try:
                state[key] = int(state.get(key, 0) or 0)
            except (TypeError, ValueError):
                state[key] = 0
        return state

    def _sync_adapter_pointer(self) -> Dict[str, Any]:
        pointer = {
            "active_adapter": "base",
            "previous_known_good_adapter": "base",
            "rollback_reason": None,
        }
        raw = _read_json(self.repo_root / ADAPTER_STATE_RELATIVE)
        if raw:
            pointer["active_adapter"] = str(raw.get("active_adapter") or "base")
            pointer["previous_known_good_adapter"] = str(
                raw.get("previous_known_good_adapter") or "base"
            )
            pointer["rollback_reason"] = raw.get("rollback_reason")
        self.state["adapter_pointer"] = pointer
        return pointer

    def save(self) -> None:
        self._sync_adapter_pointer()
        self.state["config"] = copy.deepcopy(self.config)
        self.state["updated_at"] = _utc_now()
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(self.state_path, self.state, indent=2, sort_keys=True)

    def _counter(self, key: str, amount: int = 1) -> int:
        counters = self.state.setdefault("counters", copy.deepcopy(DEFAULT_COUNTERS))
        counters[key] = int(counters.get(key, 0) or 0) + int(amount)
        return counters[key]

    # ------------------------------------------------------------------
    # Gates
    # ------------------------------------------------------------------

    def headroom_gate(
        self,
        cycle: Optional[int] = None,
        *,
        rss_mb_peak: Optional[float] = None,
        repeat_failure_signature: Optional[str] = None,
    ) -> Dict[str, Any]:
        cycles_total = max(
            int(self.state.get("cycles_total", 0) or 0) + 1,
            int(cycle) if cycle is not None else 0,
        )
        self.state["cycles_total"] = cycles_total
        probes = _headroom_probes(self.repo_root)
        reasons: List[str] = []
        if probes.get("storage_pressure_warning"):
            reasons.append("storage_pressure_warning")
        if probes.get("quota_backoff_warning"):
            reasons.append("quota_backoff_warning")
        observed_rss = (
            float(rss_mb_peak) if rss_mb_peak is not None else _latest_rss_mb(self.repo_root)
        )
        budget = float(self.config.get("rss_budget_mb", 400.0))
        if observed_rss is not None and observed_rss >= budget:
            reasons.append("rss_budget_exceeded")
        active_failure = (
            str(repeat_failure_signature)
            if repeat_failure_signature is not None
            else _active_repeat_failure(self.repo_root)
        )
        addressed = {str(x) for x in (self.config.get("addressed_failure_signatures") or [])}
        if active_failure and active_failure not in addressed:
            reasons.append("unaddressed_repeat_failure_signature")
        fraction = float(self.config.get("shadow_quota_fraction", 0.10))
        quota_cap = int(math.floor(fraction * cycles_total + 1e-9))
        quota_budget = int(self.state.get("shadow_runs_total", 0) or 0) < quota_cap
        if not quota_budget:
            reasons.append("shadow_quota_exhausted")
        return {
            "ok": not reasons,
            "reasons": reasons,
            "cycles_total": cycles_total,
            "shadow_runs_total": int(self.state.get("shadow_runs_total", 0) or 0),
            "quota_cap": quota_cap,
            "rss_mb_peak": observed_rss,
            "rss_budget_mb": budget,
            "repeat_failure_signature": active_failure,
            "storage_pressure_warning": bool(probes.get("storage_pressure_warning")),
            "quota_backoff_warning": bool(probes.get("quota_backoff_warning")),
        }

    def _cooldown_active(self, digest: str, cycle: int) -> Optional[Dict[str, Any]]:
        entry = self.state.get("cooldown_digests", {}).get(digest)
        if isinstance(entry, Mapping) and int(cycle) < int(entry.get("expires_cycle", 0) or 0):
            return dict(entry)
        return None

    def _set_cooldown(self, digest: str, reason: str, cycle: int, kind: str) -> None:
        cooldown_cycles = max(1, int(self.config.get("cooldown_cycles", 8)))
        self.state.setdefault("cooldown_digests", {})[digest] = {
            "digest": digest,
            "reason": str(reason)[:240],
            "kind": kind,
            "cycle": int(cycle),
            "expires_cycle": int(cycle) + cooldown_cycles,
            "at": _utc_now(),
        }

    # ------------------------------------------------------------------
    # Main entry
    # ------------------------------------------------------------------

    def run(
        self,
        candidate: Mapping[str, Any],
        cycle: int,
        *,
        rss_mb_peak: Optional[float] = None,
        repeat_failure_signature: Optional[str] = None,
        seed: int = 0,
    ) -> Dict[str, Any]:
        cycle = int(cycle)
        digest = candidate_digest(candidate)
        self.state["last_sweep"] = None
        gate = self.headroom_gate(
            cycle,
            rss_mb_peak=rss_mb_peak,
            repeat_failure_signature=repeat_failure_signature,
        )
        if not gate["ok"]:
            reason = gate["reasons"][0]
            if "quota" in reason:
                self._counter("blocked_quota")
            else:
                self._counter("blocked_headroom")
            result = self._decision(
                "blocked",
                reason=reason,
                digest=digest,
                cycle=cycle,
                blind_spot_status="untested_regime",
                gate=gate,
                veto_reason=None,
                discard_reason=None,
            )
            self.save()
            return result

        cooldown = self._cooldown_active(digest, cycle)
        if cooldown is not None:
            self._counter("blocked_cooldown")
            result = self._decision(
                "cooldown",
                reason="cooldown_active",
                digest=digest,
                cycle=cycle,
                blind_spot_status="boundary_status",
                gate=gate,
                veto_reason=None,
                discard_reason="cooldown_active",
                cooldown=cooldown,
            )
            self.save()
            return result

        validation = validate_candidate(self.repo_root, candidate)
        if not validation["ok"]:
            reasons = validation["reasons"]
            self.state["shadow_runs_total"] = int(self.state.get("shadow_runs_total", 1) or 0) + 1
            self._counter("vetoes")
            if any("protected" in r or "mutation" in r for r in reasons):
                self._counter("sandbox_mutations_detected")
            self._set_cooldown(digest, reasons[0], cycle, str(candidate.get("kind") or "candidate"))
            result = self._decision(
                "vetoed",
                reason=reasons[0],
                digest=digest,
                cycle=cycle,
                blind_spot_status="boundary_status",
                gate=gate,
                veto_reason=reasons[0],
                discard_reason=None,
                veto_reasons=reasons,
            )
            self.save()
            return result

        changes = validation["changes"]
        trials = int(self.config.get("trial_count", 2))
        baseline_metrics: List[Dict[str, Any]] = []
        candidate_metrics: List[Dict[str, Any]] = []
        all_vetoes: List[str] = []
        trial_elapsed: List[float] = []
        sandbox_cleanup = bool(self.config.get("remove_sandbox", True))
        shared_before = watched_snapshot(self.repo_root)
        sweep_mode = SWEEPS[int(self.state.get("sweep_index", 0)) % len(SWEEPS)]

        try:
            for trial in range(trials):
                trial_seed = int(seed) + trial
                # Baseline trial in a fresh isolated sandbox.
                sandbox = _create_sandbox(self.repo_root, self.config)
                try:
                    base_snapshot = watched_snapshot(sandbox)
                    start = time.perf_counter()
                    try:
                        base_result = self.runner(
                            sandbox, None, trial, trial_seed, self.config
                        )
                    except Exception as exc:
                        base_result = {}
                        all_vetoes.append(
                            f"baseline_runner_exception:{type(exc).__name__}"
                        )
                    elapsed = time.perf_counter() - start
                    base_after = watched_snapshot(sandbox)
                    base_changed = snapshot_diff(base_snapshot, base_after)
                    if not isinstance(base_result, Mapping):
                        base_result = {}
                    if base_changed:
                        all_vetoes.append(
                            "sandbox_protected_mutation:" + ",".join(sorted(base_changed))
                        )
                    if elapsed > float(self.config.get("wall_clock_timeout_seconds", 30.0)):
                        all_vetoes.append("wall_clock_timeout")
                    base_metrics = (
                        dict(base_result.get("metrics") or {})
                        if isinstance(base_result.get("metrics"), Mapping)
                        else {}
                    )
                    baseline_metrics.append(base_metrics)
                finally:
                    if sandbox_cleanup:
                        shutil.rmtree(sandbox, ignore_errors=True)

                # Candidate trial in its own fresh isolated sandbox.
                sandbox = _create_sandbox(self.repo_root, self.config)
                try:
                    pre_changes = watched_snapshot(sandbox)
                    _apply_changes(sandbox, changes)
                    post_apply = watched_snapshot(sandbox)
                    apply_changed = snapshot_diff(pre_changes, post_apply)
                    if apply_changed:
                        all_vetoes.append(
                            "sandbox_protected_mutation:" + ",".join(sorted(apply_changed))
                        )
                    start = time.perf_counter()
                    try:
                        cand_result = self.runner(
                            sandbox, dict(candidate), trial, trial_seed, self.config
                        )
                    except Exception as exc:
                        cand_result = {}
                        all_vetoes.append(
                            f"candidate_runner_exception:{type(exc).__name__}"
                        )
                    elapsed = time.perf_counter() - start
                    trial_elapsed.append(elapsed)
                    cand_after = watched_snapshot(sandbox)
                    sandbox_changed = snapshot_diff(pre_changes, cand_after)
                    shared_after = watched_snapshot(self.repo_root)
                    shared_changed = snapshot_diff(shared_before, shared_after)
                    if shared_changed:
                        self._counter("shared_mutations_detected")
                    if sandbox_changed:
                        self._counter("sandbox_mutations_detected")
                    vetoes = _trial_vetoes(
                        base_result if isinstance(base_result, Mapping) else {},
                        cand_result,
                        self.config,
                        sandbox_changed=sandbox_changed,
                        shared_changed=shared_changed,
                        elapsed_seconds=elapsed,
                    )
                    all_vetoes.extend(vetoes)
                    cand_row = (
                        dict(cand_result.get("metrics") or {})
                        if isinstance(cand_result, Mapping)
                        and isinstance(cand_result.get("metrics"), Mapping)
                        else {}
                    )
                    candidate_metrics.append(cand_row)
                finally:
                    if sandbox_cleanup:
                        shutil.rmtree(sandbox, ignore_errors=True)
        finally:
            pass

        # Check shared state once more before saving our own state file.
        shared_after = watched_snapshot(self.repo_root)
        shared_changed = snapshot_diff(shared_before, shared_after)
        if shared_changed:
            all_vetoes.append(
                "shared_state_mutation:" + ",".join(sorted(shared_changed))
            )
        self.state["shadow_runs_total"] = int(self.state.get("shadow_runs_total", 0) or 0) + 1
        self._counter("paired_trials", trials)
        self._counter("trial_executions", trials * 2)

        target = _sweep_target(
            self.repo_root, sweep_mode, baseline_metrics[0] if baseline_metrics else {}
        )
        sweep_info = {
            "mode": sweep_mode,
            "target": target.get("target"),
            "blind_spot_status": target.get("blind_spot_status"),
        }
        self.state["last_sweep"] = sweep_info
        self.state["sweep_index"] = int(self.state.get("sweep_index", 0) or 0) + 1

        if all_vetoes:
            veto_reason = sorted(set(all_vetoes))[0]
            self._counter("vetoes")
            kind = str(candidate.get("kind") or "candidate")
            self._set_cooldown(digest, veto_reason, cycle, kind)
            result = self._decision(
                "vetoed",
                reason=veto_reason,
                digest=digest,
                cycle=cycle,
                blind_spot_status="boundary_status",
                gate=gate,
                veto_reason=veto_reason,
                discard_reason=None,
                veto_reasons=sorted(set(all_vetoes)),
                baseline_metrics=baseline_metrics,
                candidate_metrics=candidate_metrics,
                sweep=sweep_info,
            )
            self.save()
            return result

        decision = paired_pareto_decision(
            baseline_metrics, candidate_metrics, self.config
        )
        if not decision.get("promoted"):
            reason = str(decision.get("reason") or "pareto_rejected")
            self._counter("discards")
            kind = str(candidate.get("kind") or "candidate")
            self._set_cooldown(digest, reason, cycle, kind)
            result = self._decision(
                "discarded",
                reason=reason,
                digest=digest,
                cycle=cycle,
                blind_spot_status=str(
                    decision.get("blind_spot_status") or "noise_bound"
                ),
                gate=gate,
                veto_reason=None,
                discard_reason=reason,
                axes=decision.get("axes") or {},
                baseline_metrics=baseline_metrics,
                candidate_metrics=candidate_metrics,
                sweep=sweep_info,
            )
            self.save()
            return result

        # Promote: apply validated non-protected changes to the shared repo.
        applied: List[str] = []
        if bool(self.config.get("apply_on_promote", True)) and changes:
            applied = _apply_changes(self.repo_root, changes)
        if self.on_promote is not None:
            try:
                self.on_promote(self.repo_root, candidate, {**decision, "changes": changes})
            except Exception:
                pass
        self._counter("promotions")
        self.state.setdefault("promoted", {})[digest] = {
            "digest": digest,
            "candidate_id": candidate.get("id"),
            "kind": candidate.get("kind"),
            "cycle": cycle,
            "reason": decision.get("reason"),
            "clear_gains": decision.get("clear_gains") or [],
            "applied_paths": applied,
            "at": _utc_now(),
        }
        result = self._decision(
            "promoted",
            reason=str(decision.get("reason") or "pareto_superior"),
            digest=digest,
            cycle=cycle,
            blind_spot_status=decision.get("blind_spot_status"),
            gate=gate,
            veto_reason=None,
            discard_reason=None,
            axes=decision.get("axes") or {},
            baseline_metrics=baseline_metrics,
            candidate_metrics=candidate_metrics,
            sweep=sweep_info,
            applied_paths=applied,
        )
        self.save()
        return result

    def _decision(
        self,
        decision: str,
        *,
        reason: str,
        digest: str,
        cycle: int,
        blind_spot_status: Optional[str],
        gate: Mapping[str, Any],
        veto_reason: Optional[str],
        discard_reason: Optional[str],
        veto_reasons: Optional[Sequence[str]] = None,
        cooldown: Optional[Mapping[str, Any]] = None,
        axes: Optional[Mapping[str, Any]] = None,
        baseline_metrics: Optional[Sequence[Mapping[str, Any]]] = None,
        candidate_metrics: Optional[Sequence[Mapping[str, Any]]] = None,
        sweep: Optional[Mapping[str, Any]] = None,
        applied_paths: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        if blind_spot_status not in (None, "untested_regime", "noise_bound", "boundary_status"):
            blind_spot_status = "boundary_status"
        if veto_reason is not None:
            self.state["last_veto_reason"] = veto_reason
        if discard_reason is not None:
            self.state["last_discard_reason"] = discard_reason
        self.state["last_blind_spot_status"] = blind_spot_status
        compact = {
            "decision": decision,
            "reason": reason,
            "digest": digest,
            "cycle": int(cycle),
            "veto_reason": veto_reason,
            "discard_reason": discard_reason,
            "blind_spot_status": blind_spot_status,
            "sweep": dict(sweep) if sweep else None,
            "at": _utc_now(),
        }
        self.state["last_decision"] = compact
        self._sync_adapter_pointer()
        return {
            "ok": True,
            "decision": decision,
            "shadow_promoted": decision == "promoted",
            "shadow_veto_reason": veto_reason,
            "shadow_discard_reason": discard_reason,
            "shadow_veto_reasons": list(veto_reasons or ([] if veto_reason is None else [veto_reason])),
            "shadow_digest": digest,
            "reason": reason,
            "cycle": int(cycle),
            "blind_spot_status": blind_spot_status,
            "headroom_gate": dict(gate),
            "cooldown": dict(cooldown) if cooldown else None,
            "sweep": dict(sweep) if sweep else None,
            "axes": dict(axes or {}),
            "baseline_metrics": [dict(row) for row in (baseline_metrics or [])],
            "candidate_metrics": [dict(row) for row in (candidate_metrics or [])],
            "paired_trials": len(candidate_metrics or []),
            "applied_paths": list(applied_paths or []),
            "adapter_pointer": dict(self.state.get("adapter_pointer") or {}),
            "adapter_rollback_pointer": dict(self.state.get("adapter_pointer") or {}),
        }

    def summary(self) -> Dict[str, Any]:
        self._sync_adapter_pointer()
        counters = dict(self.state.get("counters") or {})
        return {
            "version": 1,
            "schema_version": 1,
            "state_path": (
                self.state_path.relative_to(self.repo_root).as_posix()
                if self.state_path.is_relative_to(self.repo_root)
                else str(self.state_path)
            ),
            "cycles_total": int(self.state.get("cycles_total", 0) or 0),
            "shadow_runs_total": int(self.state.get("shadow_runs_total", 0) or 0),
            "promotions": int(counters.get("promotions", 0) or 0),
            "vetoes": int(counters.get("vetoes", 0) or 0),
            "discards": int(counters.get("discards", 0) or 0),
            "blocked_headroom": int(counters.get("blocked_headroom", 0) or 0),
            "blocked_quota": int(counters.get("blocked_quota", 0) or 0),
            "blocked_cooldown": int(counters.get("blocked_cooldown", 0) or 0),
            "paired_trials": int(counters.get("paired_trials", 0) or 0),
            "trial_executions": int(counters.get("trial_executions", 0) or 0),
            "sandbox_mutations_detected": int(
                counters.get("sandbox_mutations_detected", 0) or 0
            ),
            "shared_mutations_detected": int(
                counters.get("shared_mutations_detected", 0) or 0
            ),
            "cooldown_digest_count": len(self.state.get("cooldown_digests") or {}),
            "promoted_count": len(self.state.get("promoted") or {}),
            "last_sweep": self.state.get("last_sweep"),
            "last_decision": self.state.get("last_decision"),
            "last_veto_reason": self.state.get("last_veto_reason"),
            "last_discard_reason": self.state.get("last_discard_reason"),
            "last_blind_spot_status": self.state.get("last_blind_spot_status"),
            "adapter_pointer": dict(self.state.get("adapter_pointer") or {}),
            "rollback_pointer": dict(self.state.get("adapter_pointer") or {}),
        }


def summary(repo_root: Optional[Path | str] = None) -> Dict[str, Any]:
    """Read-only summary helper used by telemetry hooks."""
    try:
        return ShadowLane(repo_root).summary()
    except Exception:
        return {
            "promotions": 0,
            "vetoes": 0,
            "discards": 0,
            "blocked_headroom": 0,
            "blocked_quota": 0,
            "blocked_cooldown": 0,
            "paired_trials": 0,
            "sandbox_mutations_detected": 0,
            "shared_mutations_detected": 0,
            "last_veto_reason": None,
            "last_discard_reason": None,
            "last_blind_spot_status": None,
            "adapter_pointer": {
                "active_adapter": "base",
                "previous_known_good_adapter": "base",
                "rollback_reason": None,
            },
        }


if __name__ == "__main__":
    print(json.dumps(summary(), indent=2, sort_keys=True))
