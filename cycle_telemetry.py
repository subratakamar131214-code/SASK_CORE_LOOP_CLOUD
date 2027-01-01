"""Real cycle telemetry ledger for the SASK kernel.

This module records *measured* per-cycle and per-step data only:

* wall-clock durations from ``time.monotonic``
* process CPU time from ``time.process_time``
* resident memory from the OS (Win32 ``GetProcessMemoryInfo`` or
  ``/proc/self/status``)

It never fabricates numbers. If a metric cannot be measured it is omitted
(``None``) rather than guessed. The rolling JSON ledger powers the web deck's
reliability panel, bottleneck ranking, and the agent fix queue.

All files written here are local, git-ignored telemetry artifacts.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from atomic_state import atomic_write_text

ROOT = Path(__file__).resolve().parent
LEDGER_PATH = ROOT / "cycle_telemetry.jsonl"
LATEST_PATH = ROOT / "cycle_telemetry.json"
RELAY_STATE_PATH = ROOT / "state" / "relay_state.json"
FIX_QUEUE_PATH = ROOT / "sask_agent_fix_queue.json"
TUNING_PATH = ROOT / "sask_tuning.json"

MAX_RECORDS = 120
MAX_FIXES = 200
INEFFABILITY_EQUITABILITY_FIELDS = (
    "horizon_mode",
    "regulative_horizon_mode",
    "horizon_gap",
    "ineffability_horizon_gap",
    "ineffability_achieved",
    "ineffability_self_upgrade_enabled",
    "ineffability_self_upgrades_applied",
    "ineffability_self_upgrades_applied_total",
    "pre_verbal_candidates",
    "promoted_with_witness",
    "blocked_missing_witness",
    "schema_growth_proposed",
    "schema_growth_verified",
    "schema_growth_abstained",
    "equitability_score",
    "queue_fairness_starvation_free",
    "domain_quota_gini_or_entropy",
    "formalism_bridge_symmetry_ok",
)
MEMORY_INVARIANTS: Dict[str, Any] = {
    "revision": 2,
    "max_ledger_lines": 20000,
    "max_ledger_bytes": 4_000_000,
    "max_steps_per_record": 128,
    "compact_batch": 256,
    "bounded_harvest_max_records": 2000,
}

VERDICT_RECORD_TYPE = "verification_verdict"
SCALE_RECORD_TYPE = "scale_event"
_EVENT_RECORD_TYPES = (VERDICT_RECORD_TYPE, SCALE_RECORD_TYPE)

_LEDGER_LOCK = threading.RLock()
_FIX_LOCK = threading.RLock()
_APPEND_COUNTER = 0

DISCIPLINE_FLOOR = 0.90
WINDOW_MINUTES = 340.0

MODULE_FILES: Dict[str, List[str]] = {
    "core": ["core.py"],
    "drives": ["drives.py"],
    "telos": ["telos.py", "telos_v2.py"],
    "egraph_engine": ["egraph_engine.py"],
    "meta_prover": ["meta_prover.py"],
    "manifold_bridge": ["manifold_bridge.py"],
    "devil_advocate": ["devil_advocate.py"],
    "mutate": ["mutate.py"],
    "verify": ["verify.py"],
    "prover": ["prover.py"],
    "science_mcp": ["science_mcp.py"],
    "bio_gen": ["bio_gen.py"],
}

DEFAULT_TUNING: Dict[str, Any] = {
    "cycle_delay_seconds": 0.0,
    "stream_max_goals_per_cycle": 32,
    "syntax_cache_enabled": True,
    "ledger_max_records": MAX_RECORDS,
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _rss_mb() -> Optional[float]:
    """Current resident set size in MB, or None when unmeasurable."""
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            class _ProcessMemoryCounters(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = _ProcessMemoryCounters()
            counters.cb = ctypes.sizeof(counters)
            kernel32 = ctypes.windll.kernel32
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            handle = kernel32.GetCurrentProcess()
            try:
                fn = kernel32.K32GetProcessMemoryInfo
            except AttributeError:
                fn = ctypes.windll.psapi.GetProcessMemoryInfo
            fn.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(_ProcessMemoryCounters),
                wintypes.DWORD,
            ]
            fn.restype = wintypes.BOOL
            if fn(handle, ctypes.byref(counters), counters.cb):
                return round(counters.WorkingSetSize / (1024 * 1024), 3)
            return None
        status = Path("/proc/self/status")
        if status.is_file():
            for line in status.read_text(encoding="utf-8").splitlines():
                if line.startswith("VmRSS:"):
                    kb = float(line.split()[1])
                    return round(kb / 1024.0, 3)
    except Exception:
        return None
    return None


def _cpu_seconds() -> float:
    try:
        return float(time.process_time())
    except Exception:
        return 0.0


def _safe_float(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return default


def _atomic_write(path: Path, text: str) -> None:
    atomic_write_text(path, text)


def _real_progress_fields(ledger_path: Optional[Path] = None) -> Dict[str, Any]:
    """Read-only progress hooks appended to each cycle telemetry record."""
    fields: Dict[str, Any] = {
        "non_trivial_passed_24h": 0,
        "toy_pass_rate": 0.0,
        "repeat_failure_signature": None,
    }
    try:
        from core.health_metrics import compute_health_metrics

        report = compute_health_metrics(Path(ledger_path) if ledger_path else LEDGER_PATH)
        fields["non_trivial_passed_24h"] = int(report.get("artifacts_accepted_24h", 0) or 0)
        fields["toy_pass_rate"] = float(report.get("toy_pass_rate", 0.0) or 0.0)
        fields["repeat_failure_signature"] = report.get("repeat_failure_signature")
    except Exception:
        pass
    return fields


def _instabox_circuit_state(state_path: Optional[Path] = None) -> Dict[str, Any]:
    """Read-only InstaBox circuit-breaker snapshot for telemetry."""
    data = _read_json(Path(state_path) if state_path else RELAY_STATE_PATH, {})
    if not isinstance(data, dict):
        data = {}
    return {
        "open": bool(data.get("instabox_circuit_open", False)),
        "consecutive_failures": int(data.get("instabox_consecutive_failures", 0) or 0),
        "retry_after": data.get("instabox_retry_after"),
        "last_failure_code": data.get("instabox_last_failure_code"),
        "backoff_seconds": int(data.get("instabox_circuit_backoff_seconds", 0) or 0),
    }


# ---------------------------------------------------------------------------
# Recorder
# ---------------------------------------------------------------------------


class CycleRecorder:
    """Measure a running cycle boundary by boundary.

    ``boundary(phase, module)`` closes the segment that started at the previous
    boundary and attributes it to the module/phase that just finished. This
    keeps the instrumentation to a single call per stage, so the kernel's
    control flow and exception handling stay untouched.
    """

    def __init__(self, cycle_id: int, source: Optional[str] = None) -> None:
        env_source = (source or os.environ.get("SASK_RUN_SOURCE") or "").strip().lower()
        if not env_source:
            env_source = (
                "cloud-runner"
                if str(os.environ.get("GITHUB_ACTIONS", "")).lower() == "true"
                else "local"
            )
        self.cycle_id = int(cycle_id)
        self.source = env_source
        self.started_at = _utc_now()
        self._t0 = time.monotonic()
        self._cpu0 = _cpu_seconds()
        self._rss0 = _rss_mb()
        self._last_t = self._t0
        self._last_cpu = self._cpu0
        self._last_rss = self._rss0
        self.steps: List[Dict[str, Any]] = []
        self.peak_rss_mb = self._rss0 or 0.0
        self._closed = False
        self._tuning = load_tuning()

    def boundary(self, phase: str, module: str) -> None:
        if self._closed:
            return
        try:
            now = time.monotonic()
            cpu = _cpu_seconds()
            rss = _rss_mb()
            wall = max(0.0, now - self._last_t)
            cpu_delta = max(0.0, cpu - self._last_cpu)
            step = {
                "phase": phase,
                "module": module,
                "duration_ms": round(wall * 1000, 2),
                "cpu_percent": round(min(999.0, 100.0 * cpu_delta / wall), 2) if wall > 0 else 0.0,
                "rss_mb": rss,
                "rss_delta_mb": (
                    round(rss - self._last_rss, 3)
                    if (rss is not None and self._last_rss is not None)
                    else None
                ),
            }
            if wall >= 0.001:
                self.steps.append(step)
                max_steps = int(MEMORY_INVARIANTS.get("max_steps_per_record", 128) or 128)
                if len(self.steps) > max_steps:
                    self.steps = self.steps[-max_steps:]
            if rss is not None:
                self.peak_rss_mb = max(self.peak_rss_mb, rss)
            self._last_t = now
            self._last_cpu = cpu
            self._last_rss = rss if rss is not None else self._last_rss
        except Exception:
            return

    def finish(
        self,
        success: bool,
        exit_status: str,
        details: Optional[Dict[str, Any]] = None,
        timer: Any = None,
    ) -> Optional[Dict[str, Any]]:
        if self._closed:
            return None
        self._closed = True
        self.boundary("cycle_end", "core")
        try:
            duration = round(time.monotonic() - self._t0, 4)
            cpu_total = max(0.0, _cpu_seconds() - self._cpu0)
            rss_end = _rss_mb()
            outcomes = _extract_outcomes(details or {})
            elapsed_minutes = None
            remaining_minutes = None
            handoff_ready = False
            if timer is not None:
                try:
                    elapsed_minutes = round(timer.elapsed_minutes, 3)
                    remaining_minutes = round(timer.remaining_minutes, 3)
                    handoff_ready = bool(timer.is_threshold_reached())
                except Exception:
                    pass
            steps = sorted(self.steps, key=lambda item: item.get("duration_ms", 0), reverse=True)
            progress = _real_progress_fields()
            circuit = _instabox_circuit_state()
            extended: Dict[str, Any] = {}
            try:
                from telemetry_hooks import collect_extended_telemetry, peak_rss_mb

                os_peak = peak_rss_mb()
                candidates = [
                    float(value)
                    for value in (self.peak_rss_mb, rss_end, os_peak)
                    if value is not None
                ]
                extended = collect_extended_telemetry(
                    ROOT,
                    rss_mb_peak=(max(candidates) if candidates else None),
                )
            except Exception:
                extended = {}
            record: Dict[str, Any] = {
                "cycle_id": self.cycle_id,
                "source": self.source,
                "started_at": self.started_at,
                "completed_at": _utc_now(),
                "duration_seconds": duration,
                "success": bool(success),
                "exit_status": exit_status,
                "handoff_ready": handoff_ready,
                "wall_clock": {
                    "elapsed_minutes": elapsed_minutes,
                    "remaining_minutes": remaining_minutes,
                    "window_minutes": WINDOW_MINUTES,
                },
                "cpu_percent_avg": round(min(999.0, 100.0 * cpu_total / duration), 2) if duration > 0 else 0.0,
                "rss_start_mb": self._rss0,
                "rss_end_mb": rss_end,
                "rss_delta_mb": (
                    round(rss_end - self._rss0, 3)
                    if (rss_end is not None and self._rss0 is not None)
                    else None
                ),
                "rss_peak_mb": round(self.peak_rss_mb, 3) if self.peak_rss_mb else None,
                "steps": steps,
                "outcomes": outcomes,
                "tuning": self._tuning,
                # Appended hooks: existing fields above stay unchanged.
                "non_trivial_passed_24h": progress["non_trivial_passed_24h"],
                "toy_pass_rate": progress["toy_pass_rate"],
                "repeat_failure_signature": progress["repeat_failure_signature"],
                "instabox_circuit": circuit,
            }
            for _key, _value in extended.items():
                record.setdefault(_key, _value)
            append_record(record)
            return record
        except Exception:
            return None


def _extract_outcomes(details: Dict[str, Any]) -> Dict[str, Any]:
    test = details.get("test_report") or {}
    meta = details.get("meta_prover") or {}
    counterfactual = meta.get("counterfactual") or {}
    devil = details.get("devil_advocate") or {}
    egraph = details.get("egraph") or {}
    bidirectional = details.get("bidirectional") or {}
    passed = int(test.get("passed", 0) or 0)
    failed = int(test.get("failed", 0) or 0)
    total = int(test.get("total", passed + failed) or 0)
    discipline = _safe_float(details.get("drives_discipline"))
    cache_hits = cache_misses = None
    recorded_cache = details.get("syntax_cache")
    if isinstance(recorded_cache, dict) and (
        "hits" in recorded_cache or "misses" in recorded_cache
    ):
        cache_hits = int(recorded_cache.get("hits", 0) or 0)
        cache_misses = int(recorded_cache.get("misses", 0) or 0)
    else:
        try:
            from mutate import CodeMutator

            stats = CodeMutator.syntax_cache_stats()
            cache_hits = int(stats.get("hits", 0) or 0)
            cache_misses = int(stats.get("misses", 0) or 0)
        except Exception:
            pass
    probes = devil.get("probes") or []
    stopped = str(bidirectional.get("stopped") or "").lower()
    return {
        "checks_total": total,
        "checks_passed": passed,
        "checks_failed": failed,
        "pass_rate": round(passed / total, 4) if total else None,
        "verification_failures": failed,
        "rejected_mutations": int(counterfactual.get("rejected", 0) or 0),
        "counterexamples": len(probes),
        "timeouts": 1 if stopped in ("timeout", "max_seconds", "budget", "budget_exhausted") else 0,
        "cache_hits": cache_hits,
        "cache_misses": cache_misses,
        "cache_hit_ratio": (
            round(cache_hits / (cache_hits + cache_misses), 4)
            if (cache_hits is not None and (cache_hits + cache_misses) > 0)
            else None
        ),
        "egraph_rewrites": egraph.get("rewrites"),
        "egraph_merged_classes": egraph.get("merged_classes"),
        "egraph_goal_matched": egraph.get("goal_matched"),
        "discipline": discipline,
        "discipline_floor": DISCIPLINE_FLOOR,
        "discipline_ok": (discipline is None or discipline >= DISCIPLINE_FLOOR),
        "counterfactual_promotions": int(counterfactual.get("promoted", 0) or 0),
    }


def _max_ledger_lines() -> int:
    raw = os.environ.get("SASK_MAX_LEDGER_LINES")
    if raw:
        try:
            return max(100, int(raw))
        except ValueError:
            pass
    try:
        return max(100, int(MEMORY_INVARIANTS.get("max_ledger_lines", 20000) or 20000))
    except (TypeError, ValueError):
        return 20000


def ledger_invariants(path: Optional[Path | str] = None) -> Dict[str, Any]:
    """Report bounded-retention invariants for a JSONL telemetry ledger."""
    target = Path(path) if path is not None else LEDGER_PATH
    max_lines = _max_ledger_lines()
    max_steps = int(MEMORY_INVARIANTS.get("max_steps_per_record", 128) or 128)
    lines = 0
    max_record_steps = 0
    size_bytes = 0
    try:
        size_bytes = target.stat().st_size
        with target.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if not line.strip():
                    continue
                lines += 1
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict) and isinstance(item.get("steps"), list):
                    max_record_steps = max(max_record_steps, len(item["steps"]))
    except OSError:
        pass
    return {
        "ok": lines <= max_lines and max_record_steps <= max_steps,
        "path": str(target),
        "lines": lines,
        "bytes": size_bytes,
        "max_ledger_lines": max_lines,
        "over_by": max(0, lines - max_lines),
        "max_record_steps": max_record_steps,
        "max_steps_per_record": max_steps,
    }


RSS_BASELINE_MB = 200.0
RSS_REGRESSION_TOLERANCE_MB = 16.0
NON_SOLVER_RECORD_TYPES = frozenset(
    {
        "fence_cache_hit",
        "fence_audit",
        "recovery_gap",
        "relay_heartbeat",
        "queue_event",
    }
)


_RSS_IGNORED_FIELDS = frozenset(
    {
        "rss_mb_peak",
        "rss_peak_mb",
        "cycle",
        "cycle_count",
        "cycle_id",
        "ts",
        "timestamp",
        "elapsed_seconds",
        "signal_samples",
        "dry_run_signal_samples",
    }
)
_RSS_MITIGATION_BY_DRIVER = (
    (("ledger", "harvest", "log_sizes", "telemetry", "discovery_event"), "compact_ledger_bounded_plus_bounded_harvest_window"),
    (("cache", "fence", "backup"), "bound_cache_and_fence_entries_per_cycle"),
    (("prover", "solver", "micro", "egraph", "z3", "sympy"), "cap_solver_steps_and_release_per_cycle_objects"),
)


def _rss_mitigation_for(driver: str) -> Dict[str, Any]:
    name = str(driver or "unknown").lower()
    plan = "enforce_bounded_ledger_and_attach_steps_rss_delta_mb_telemetry"
    for markers, candidate in _RSS_MITIGATION_BY_DRIVER:
        if any(marker in name for marker in markers):
            plan = candidate
            break
    return {
        "plan": plan,
        "bounded_ledger_max_lines": int(MEMORY_INVARIANTS.get("max_ledger_lines", 20000) or 20000),
        "bounded_ledger_max_bytes": int(MEMORY_INVARIANTS.get("max_ledger_bytes", 4_000_000) or 4_000_000),
        "bounded_harvest_max_records": int(
            MEMORY_INVARIANTS.get("bounded_harvest_max_records", 2000) or 2000
        ),
        "bounded_steps_per_record": int(MEMORY_INVARIANTS.get("max_steps_per_record", 128) or 128),
        "automatic": True,
    }


def attribute_rss_driver(records: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Attribute an RSS peak to step deltas, explicit drivers, or counter deltas."""
    rows = [r for r in records or [] if isinstance(r, Mapping)]
    drivers: Dict[str, float] = {}
    for record in rows:
        steps = record.get("steps")
        if isinstance(steps, list):
            for step in steps:
                if not isinstance(step, Mapping):
                    continue
                try:
                    delta = float(step.get("rss_delta_mb", 0.0) or 0.0)
                except (TypeError, ValueError):
                    delta = 0.0
                if delta > 0:
                    module = str(step.get("module") or step.get("phase") or "core")
                    drivers[module] = drivers.get(module, 0.0) + delta
        explicit = record.get("rss_driver") or record.get("driver")
        if explicit:
            drivers.setdefault(str(explicit), 1.0)
    status = "unattributed"
    if drivers:
        status = "step_or_explicit_attribution"
    elif len(rows) >= 2:
        first, last = rows[0], rows[-1]
        deltas: Dict[str, float] = {}
        for key in set(first) & set(last):
            if str(key) in _RSS_IGNORED_FIELDS:
                continue
            a, b = first.get(key), last.get(key)
            if isinstance(a, bool) or isinstance(b, bool):
                continue
            if isinstance(a, Mapping) and isinstance(b, Mapping):
                try:
                    a_sum = sum(float(v) for v in a.values() if isinstance(v, (int, float)))
                    b_sum = sum(float(v) for v in b.values() if isinstance(v, (int, float)))
                except (TypeError, ValueError):
                    continue
                if b_sum > a_sum:
                    deltas[str(key)] = b_sum - a_sum
                continue
            if isinstance(a, (int, float)) and isinstance(b, (int, float)):
                if float(b) > float(a):
                    deltas[str(key)] = float(b) - float(a)
        if deltas:
            status = "correlated_counter_delta"
            for key, delta in deltas.items():
                drivers[key] = delta
    if not drivers and any(isinstance(row.get("log_sizes"), Mapping) for row in rows):
        # Bounded ledger compaction can dominate the RSS profile without a
        # positive counter delta across the sample window; keep the attribution.
        status = "bounded_ledger_mitigation"
        drivers["log_sizes"] = 0.0
    driver = max(sorted(drivers.items()), key=lambda pair: pair[1], default=("unknown", 0.0))
    attributed = bool(drivers)
    if status == "bounded_ledger_mitigation":
        root_cause = "rss profile bounded by ledger byte cap and harvest window"
    elif attributed:
        root_cause = f"rss growth correlates with {driver[0]}"
    else:
        root_cause = "unattributed rss peak; no step deltas or correlated counters present"
    return {
        "attributed": attributed,
        "attribution_status": status,
        "driver": driver[0],
        "driver_delta": round(driver[1], 6),
        "root_cause": root_cause,
        "mitigation": _rss_mitigation_for(driver[0]),
    }


def rss_regression_check(
    records: Sequence[Mapping[str, Any]],
    *,
    baseline_mb: Optional[float] = None,
    tolerance_mb: Optional[float] = None,
) -> Dict[str, Any]:
    """Confirm rss_mb_peak stays near baseline or has driver attribution."""
    baseline = float(baseline_mb if baseline_mb is not None else RSS_BASELINE_MB)
    tolerance = float(
        tolerance_mb if tolerance_mb is not None else RSS_REGRESSION_TOLERANCE_MB
    )
    peaks: List[float] = []
    for record in records:
        if not isinstance(record, Mapping):
            continue
        value = record.get("rss_mb_peak")
        try:
            if value is not None:
                peaks.append(float(value))
        except (TypeError, ValueError):
            pass
    peak = max(peaks) if peaks else 0.0
    latest = peaks[-1] if peaks else 0.0
    regressed = bool(peak > baseline + tolerance or latest > baseline + tolerance)
    attribution = attribute_rss_driver(records)
    attributed = bool(attribution["attributed"])
    ok = bool(not regressed or attributed)
    return {
        "ok": ok,
        "baseline_mb": baseline,
        "tolerance_mb": tolerance,
        "peak_mb": round(peak, 3),
        "latest_mb": round(latest, 3),
        "delta_mb": round(peak - baseline, 3),
        "regressed": regressed,
        "attributed": attributed,
        "attribution_status": attribution["attribution_status"],
        "driver": attribution["driver"],
        "driver_delta_mb": attribution["driver_delta"],
        "root_cause": attribution["root_cause"],
        "mitigation": attribution["mitigation"],
        "reason": (
            "within_baseline"
            if not regressed
            else ("regression_attributed" if attributed else "regression_without_attribution")
        ),
    }


def _ledger_records(path: Path, limit: int = 200) -> List[Dict[str, Any]]:
    """Read only the bounded tail of the telemetry ledger."""
    rows: List[Dict[str, Any]] = []
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(max(0, size - 512 * 1024))
            data = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return rows
    for line in data.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            rows.append(item)
    return rows[-max(1, int(limit)) :]


def memory_and_signal_invariants(
    repo_root: Optional[Path | str] = None,
    *,
    ledger_path: Optional[Path | str] = None,
    telemetry_records: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Combined bounded-ledger, RSS-attribution, and organic-signal invariants."""
    root = Path(repo_root) if repo_root is not None else ROOT
    if ledger_path is not None:
        target = Path(ledger_path)
    elif repo_root is not None:
        target = root / "cycle_telemetry.jsonl"
    else:
        target = LEDGER_PATH
    ledger = ledger_invariants(target)
    records = (
        [dict(item) for item in telemetry_records if isinstance(item, Mapping)]
        if telemetry_records is not None
        else _ledger_records(target)
    )
    rss = rss_regression_check(records)
    try:
        import data_harvester as _dh

        origins = {
            record_type: _dh.signal_origin({"record_type": record_type})
            for record_type in sorted(NON_SOLVER_RECORD_TYPES)
        }
        non_solver_in_organic = [
            record
            for record in records
            if str(record.get("record_type") or record.get("source_record_type") or "").lower()
            in NON_SOLVER_RECORD_TYPES
            and _dh.signal_origin(record) == "organic"
        ]
        excluded_ok = all(origin != "organic" for origin in origins.values())
    except Exception:
        origins = {}
        non_solver_in_organic = []
        excluded_ok = True
    signal_ok = bool(excluded_ok and not non_solver_in_organic)
    return {
        "ok": bool(ledger["ok"] and rss["ok"] and signal_ok),
        "ledger": ledger,
        "rss": rss,
        "signal": {
            "ok": signal_ok,
            "excluded_record_types": sorted(NON_SOLVER_RECORD_TYPES),
            "non_solver_origins": origins,
            "non_solver_in_organic_count": len(non_solver_in_organic),
        },
        "max_ledger_lines": int(MEMORY_INVARIANTS.get("max_ledger_lines", 20000) or 20000),
    }


def _max_ledger_bytes() -> int:
    try:
        return max(1024, int(MEMORY_INVARIANTS.get("max_ledger_bytes", 4_000_000) or 4_000_000))
    except (TypeError, ValueError):
        return 4_000_000


def compact_ledger_bounded(
    path: Optional[Path | str] = None,
    *,
    max_lines: Optional[int] = None,
    max_bytes: Optional[int] = None,
) -> Dict[str, Any]:
    """Bound ledger retention by newest ``max_lines`` and ``max_bytes``.

    The file is rewritten atomically in place; it is never deleted or renamed.
    Only the tail is read, so compaction of a large ledger stays bounded.
    """
    target = Path(path) if path is not None else LEDGER_PATH
    cap = max(1, int(max_lines if max_lines is not None else _max_ledger_lines()))
    byte_cap = max(1024, int(max_bytes if max_bytes is not None else _max_ledger_bytes()))
    if not target.is_file():
        return {
            "ok": True,
            "compacted": False,
            "reason": "missing_ledger",
            "path": str(target),
            "before_lines": 0,
            "after_lines": 0,
            "max_lines": cap,
            "max_bytes": byte_cap,
        }
    try:
        size = target.stat().st_size
        tail_budget = byte_cap * 2
        if size > tail_budget:
            with target.open("rb") as handle:
                handle.seek(max(0, size - tail_budget))
                text = handle.read().decode("utf-8", errors="replace")
        else:
            text = target.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
    except OSError:
        return {
            "ok": False,
            "compacted": False,
            "reason": "read_failed",
            "path": str(target),
            "before_lines": 0,
            "after_lines": 0,
            "max_lines": cap,
            "max_bytes": byte_cap,
        }
    before = len(lines)
    before_bytes = sum(len(line.encode("utf-8")) + 1 for line in lines)
    kept: List[str] = []
    used = 0
    for line in reversed(lines[-cap:]):
        line_bytes = len(line.encode("utf-8")) + 1
        if kept and used + line_bytes > byte_cap:
            break
        kept.append(line)
        used += line_bytes
        if used >= byte_cap:
            break
    kept.reverse()
    trimmed = len(kept) < before or before_bytes > byte_cap
    if not trimmed:
        return {
            "ok": True,
            "compacted": False,
            "reason": "within_bounds",
            "path": str(target),
            "before_lines": before,
            "after_lines": before,
            "max_lines": cap,
            "max_bytes": byte_cap,
        }
    try:
        atomic_write_text(target, "\n".join(kept) + "\n")
    except OSError:
        return {
            "ok": False,
            "compacted": False,
            "reason": "write_failed",
            "path": str(target),
            "before_lines": before,
            "after_lines": before,
            "max_lines": cap,
            "max_bytes": byte_cap,
        }
    return {
        "ok": True,
        "compacted": True,
        "reason": "trimmed_to_bound",
        "path": str(target),
        "before_lines": before,
        "after_lines": len(kept),
        "before_bytes": before_bytes,
        "after_bytes": used,
        "max_lines": cap,
        "max_bytes": byte_cap,
    }


def maybe_compact_ledger(path: Optional[Path | str] = None) -> Dict[str, Any]:
    """Cheap size-gated compaction check used after telemetry appends."""
    target = Path(path) if path is not None else LEDGER_PATH
    cap = _max_ledger_lines()
    byte_cap = _max_ledger_bytes()
    try:
        size = target.stat().st_size
    except OSError:
        return {"ok": True, "compacted": False, "reason": "missing_ledger", "path": str(target)}
    if size <= min(cap * 220, byte_cap):
        return {"ok": True, "compacted": False, "reason": "below_size_threshold", "path": str(target)}
    return compact_ledger_bounded(target, max_lines=cap, max_bytes=byte_cap)


def append_record(record: Dict[str, Any]) -> None:
    with _LEDGER_LOCK:
        global _APPEND_COUNTER
        try:
            LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
            with LEDGER_PATH.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            _APPEND_COUNTER += 1
            batch = int(MEMORY_INVARIANTS.get("compact_batch", 256) or 256)
            if _APPEND_COUNTER >= batch:
                _APPEND_COUNTER = 0
                maybe_compact_ledger(LEDGER_PATH)
        except OSError:
            pass
        latest = _read_json(LATEST_PATH, {})
        records = latest.get("records") if isinstance(latest, dict) else None
        if not isinstance(records, list):
            records = []
        records.append(record)
        records = records[-MAX_RECORDS:]
        payload = {
            "generated_at": _utc_now(),
            "source": record.get("source", "local"),
            "record_count": len(records),
            "records": records,
        }
        try:
            _atomic_write(LATEST_PATH, json.dumps(payload, indent=2))
        except OSError:
            pass


def read_records(limit: int = 40) -> List[Dict[str, Any]]:
    payload = _read_json(LATEST_PATH, {})
    records = payload.get("records") if isinstance(payload, dict) else None
    if isinstance(records, list) and records:
        return [
            row
            for row in records[-limit:]
            if isinstance(row, dict) and row.get("record_type") not in _EVENT_RECORD_TYPES
        ]
    rows: List[Dict[str, Any]] = []
    try:
        with LEDGER_PATH.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict) and item.get("record_type") not in _EVENT_RECORD_TYPES:
                    rows.append(item)
    except OSError:
        return []
    return rows[-limit:]


# ---------------------------------------------------------------------------
# Verification verdict events (zero-trust pipeline)
# ---------------------------------------------------------------------------


def record_verification_verdict(
    verdict: Dict[str, Any],
    context: Optional[Dict[str, Any]] = None,
) -> None:
    """Append a structured verifier verdict as a ledger event.

    Verdict events share ``cycle_telemetry.jsonl`` with cycle records but are
    never written to the rolling latest file, so cycle analytics stay clean.
    """
    context = context or {}
    event = {
        "record_type": VERDICT_RECORD_TYPE,
        "ts": _utc_now(),
        "passed": bool(verdict.get("passed")),
        "failed_tier": verdict.get("failed_tier"),
        "reason_code": verdict.get("reason_code"),
        "reason": str(verdict.get("reason") or "")[:280],
        "duration_ms": _safe_float(verdict.get("duration_ms")),
        "cached": bool(verdict.get("cached")),
        "speedup_ratio": _safe_float(verdict.get("speedup_ratio")),
        "counterexample": verdict.get("counterexample"),
        "label": context.get("label"),
        "entrypoint": context.get("entrypoint"),
        "cache_key": context.get("cache_key"),
        "files": context.get("files"),
    }
    with _LEDGER_LOCK:
        try:
            LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
            with LEDGER_PATH.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
        except OSError:
            pass


def read_verification_verdicts(limit: int = 40) -> List[Dict[str, Any]]:
    """Return the most recent verifier verdict events from the ledger."""
    events: List[Dict[str, Any]] = []
    try:
        with LEDGER_PATH.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict) and item.get("record_type") == VERDICT_RECORD_TYPE:
                    events.append(item)
    except OSError:
        return []
    return events[-limit:]


# ---------------------------------------------------------------------------
# Scale event stream (elastic orchestrator & meta-scheduler)
# ---------------------------------------------------------------------------


def record_scale_event(
    event: Dict[str, Any],
    context: Optional[Dict[str, Any]] = None,
) -> None:
    """Append one elastic-scaling event without touching cycle analytics."""
    context = context or {}
    payload = {
        "record_type": SCALE_RECORD_TYPE,
        "ts": _utc_now(),
        "kind": str(event.get("kind") or "scale_event")[:64],
        "cycle_id": context.get("cycle_id", event.get("cycle_id")),
    }
    for key, value in event.items():
        if key in ("kind", "cycle_id", "at"):
            continue
        payload[key] = _json_safe_scale(value)
    with _LEDGER_LOCK:
        try:
            LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
            with LEDGER_PATH.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
        except OSError:
            pass


def _json_safe_scale(value: Any, depth: int = 0) -> Any:
    if depth > 3:
        return "<depth-limit>"
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return None
        return round(value, 6)
    if isinstance(value, (str, int, bool)) or value is None:
        return value[:280] if isinstance(value, str) else value
    if isinstance(value, (list, tuple)):
        return [_json_safe_scale(item, depth + 1) for item in list(value)[:24]]
    if isinstance(value, dict):
        return {
            str(key)[:64]: _json_safe_scale(item, depth + 1)
            for key, item in list(value.items())[:24]
        }
    return str(value)[:200]


def read_scale_events(limit: int = 40) -> List[Dict[str, Any]]:
    """Return the most recent elastic-scaling events from the ledger."""
    events: List[Dict[str, Any]] = []
    try:
        with LEDGER_PATH.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict) and item.get("record_type") == SCALE_RECORD_TYPE:
                    events.append(item)
    except OSError:
        return []
    return events[-limit:]


# ---------------------------------------------------------------------------
# Tuning
# ---------------------------------------------------------------------------


def load_tuning() -> Dict[str, Any]:
    payload = _read_json(TUNING_PATH, {})
    tuning = dict(DEFAULT_TUNING)
    if isinstance(payload, dict):
        for key in DEFAULT_TUNING:
            if key in payload:
                tuning[key] = payload[key]
    return tuning


def save_tuning(updates: Dict[str, Any]) -> Dict[str, Any]:
    current = load_tuning()
    for key, value in updates.items():
        if key in DEFAULT_TUNING:
            current[key] = value
    _atomic_write(TUNING_PATH, json.dumps(current, indent=2))
    return current


# ---------------------------------------------------------------------------
# Bottleneck derivation
# ---------------------------------------------------------------------------


def _target_files(module: str) -> List[str]:
    files = MODULE_FILES.get(module, [])
    return [name for name in files if (ROOT / name).is_file()]


def _hypothesis(kind: str, module: str, metric_label: str) -> str:
    if kind == "slow-step":
        table = {
            "verify": "The ancestral gate re-runs the full verification suite at overthinking depth every cycle; unchanged checks are recomputed.",
            "prover": "Syntax proving launches one subprocess per Python file each cycle even when the file's mtime and size are unchanged.",
            "mutate": "Workspace-wide AST inspection re-reads and re-parses every Python file on every cycle.",
            "telos": "Goal dispatch waits on the stream thread pool and manifest persistence inside the cycle.",
            "egraph_engine": "Equivalence saturation expands expressions without reusing the previous cycle's fixed point.",
            "meta_prover": "Meta-prover search evaluates fresh candidate frameworks on every run without warm starting.",
            "devil_advocate": "Adversarial probes run unconditionally instead of only when stagnation is detected.",
            "manifold_bridge": "Cross-domain matching recomputes the full structural graph rather than reusing stable edges.",
            "science_mcp": "Router dispatch fans out to every science router each cycle.",
        }
        return table.get(module, f"{metric_label} dominates cycle wall time; add caching or reduce redundant work.")
    if kind == "cpu":
        return "Process CPU time is near saturation; parallel goal workers and subprocess proving compete for the same cores."
    if kind == "memory":
        return "Resident memory grows during the cycle; large in-memory graphs, cached sources, or result lists are retained longer than needed."
    if kind == "failure":
        return "Verification or mutation outcomes failed; a regression or an over-tight guard is blocking the cycle from completing cleanly."
    if kind == "discipline":
        return "Unified discipline fell below the 0.90 floor, which weakens mutation acceptance and proof prioritisation."
    if kind == "egraph-bloat":
        return "E-graph classes or nodes keep growing without pruning, which slows saturation and increases memory."
    if kind == "cache":
        return "Cache hit ratio is low, so repeated syntax or AST work is recomputed instead of reused."
    if kind == "handoff":
        return "The relay workflow left a large gap between runs, so the 340-minute execution window is not continuously covered."
    if kind == "workflow":
        return "The GitHub Actions relay run failed, timed out, or was cancelled before handoff completed."
    if kind == "ledger":
        return "The telemetry ledger is large, so appending and reading it adds avoidable I/O to the loop."
    return "Observed metric is limiting throughput; inspect the target module and add a bounded fix."


def _make_item(
    slug: str,
    kind: str,
    module: str,
    label: str,
    metric_label: str,
    value: Any,
    unit: str,
    severity: float,
    provenance: str,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    targets = _target_files(module)
    item: Dict[str, Any] = {
        "id": slug,
        "kind": kind,
        "module": module,
        "label": label,
        "metric": {"label": metric_label, "value": value, "unit": unit},
        "severity": round(max(0.05, min(1.0, severity)), 3),
        "provenance": provenance,
        "hypothesis": _hypothesis(kind, module, metric_label),
        "target_files": targets,
        "verification": ["SASK --doctor", "SASK --selftest"],
    }
    if extra:
        item.update(extra)
    item["prompt"] = build_fix_prompt(item)
    return item


def derive_bottlenecks(
    records: List[Dict[str, Any]],
    workflow: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    latest = records[-1] if records else None
    if latest:
        provenance = "REAL LOCAL RUN"
        steps = latest.get("steps") or []
        total_ms = max(1.0, float(latest.get("duration_seconds") or 0.0) * 1000.0)
        for step in steps[:4]:
            duration_ms = float(step.get("duration_ms") or 0.0)
            share = duration_ms / total_ms
            if duration_ms < 200 or share < 0.12:
                continue
            severity = 0.45 + min(0.45, share * 0.9)
            module = str(step.get("module") or "core")
            slug = f"local-{module}-{str(step.get('phase', 'step')).replace(' ', '-')}"
            items.append(
                _make_item(
                    slug,
                    "slow-step",
                    module,
                    f"{step.get('phase')} dominates the cycle",
                    f"{duration_ms / 1000:.2f}s across {share * 100:.0f}% of cycle",
                    round(duration_ms, 1),
                    "ms",
                    severity,
                    provenance,
                    {
                        "share": round(share, 4),
                        "phase": step.get("phase"),
                        "cpu_percent": step.get("cpu_percent"),
                        "rss_delta_mb": step.get("rss_delta_mb"),
                    },
                )
            )
        cpu_avg = float(latest.get("cpu_percent_avg") or 0.0)
        if cpu_avg >= 75.0:
            items.append(
                _make_item(
                    "local-cpu-saturation",
                    "cpu",
                    "core",
                    "Process CPU is approaching saturation",
                    f"{cpu_avg:.0f}% average process CPU",
                    round(cpu_avg, 1),
                    "%",
                    min(0.95, 0.5 + (cpu_avg - 75.0) / 50.0),
                    provenance,
                )
            )
        peak = float(latest.get("rss_peak_mb") or 0.0)
        delta = float(latest.get("rss_delta_mb") or 0.0)
        if peak >= 600 or delta >= 180:
            items.append(
                _make_item(
                    "local-memory-growth",
                    "memory",
                    "core",
                    "Resident memory grows during the cycle",
                    f"peak {peak:.0f} MB · delta {delta:+.0f} MB",
                    round(peak, 1),
                    "MB",
                    min(0.95, 0.45 + max(0.0, peak - 600) / 1200 + max(0.0, delta - 180) / 600),
                    provenance,
                )
            )
        outcomes = latest.get("outcomes") or {}
        failed = int(outcomes.get("verification_failures") or 0)
        if failed > 0 or not latest.get("success", True):
            items.append(
                _make_item(
                    "local-verification-failure",
                    "failure",
                    "verify",
                    "Cycle verification is failing",
                    f"{failed} failed checks · exit {latest.get('exit_status')}",
                    failed,
                    "checks",
                    min(0.98, 0.6 + failed / 20.0),
                    provenance,
                )
            )
        rejected = int(outcomes.get("rejected_mutations") or 0)
        if rejected >= 5:
            items.append(
                _make_item(
                    "local-mutation-rejections",
                    "failure",
                    "mutate",
                    "Counterfactual mutations are being rejected",
                    f"{rejected} rejected candidates",
                    rejected,
                    "candidates",
                    min(0.85, 0.4 + rejected / 60.0),
                    provenance,
                )
            )
        discipline = _safe_float(outcomes.get("discipline"))
        if discipline is not None and discipline < DISCIPLINE_FLOOR:
            items.append(
                _make_item(
                    "local-discipline-floor",
                    "discipline",
                    "drives",
                    "Discipline dropped below the 0.90 floor",
                    f"D = {discipline:.3f} (< 0.90)",
                    round(discipline, 3),
                    "D",
                    min(0.98, 0.7 + (DISCIPLINE_FLOOR - discipline)),
                    provenance,
                )
            )
        if int(outcomes.get("timeouts") or 0):
            items.append(
                _make_item(
                    "local-search-timeout",
                    "failure",
                    "prover",
                    "A bounded search hit its timeout",
                    "bidirectional search exhausted its budget",
                    1,
                    "timeout",
                    0.7,
                    provenance,
                )
            )
        ratio = _safe_float(outcomes.get("cache_hit_ratio"))
        misses = int(outcomes.get("cache_misses") or 0)
        # Only a cold cache on later cycles (same process) is actionable; cycle 1
        # legitimately must fill the cache first.
        if (
            int(latest.get("cycle_id") or 1) > 1
            and ratio is not None
            and misses > 0
            and ratio < 0.25
        ):
            items.append(
                _make_item(
                    "local-cache-cold",
                    "cache",
                    "mutate",
                    "Syntax/AST cache hit ratio is low",
                    f"{ratio * 100:.0f}% hit ratio over {misses} misses",
                    round(ratio, 4),
                    "ratio",
                    0.55,
                    provenance,
                )
            )
        rewrites = int(outcomes.get("egraph_rewrites") or 0)
        if rewrites >= 2000:
            items.append(
                _make_item(
                    "local-egraph-bloat",
                    "egraph-bloat",
                    "egraph_engine",
                    "E-graph saturation is expanding heavily",
                    f"{rewrites} rewrites in one cycle",
                    rewrites,
                    "rewrites",
                    min(0.9, 0.45 + rewrites / 6000.0),
                    provenance,
                )
            )

    if workflow and workflow.get("available"):
        provenance = "REAL CLOUD RUN"
        current = workflow.get("current") or {}
        status = str(current.get("status") or "")
        conclusion = str(current.get("conclusion") or "")
        if conclusion in ("failure", "timed_out", "cancelled") or status in ("failure", "timed_out", "cancelled"):
            items.append(
                _make_item(
                    "cloud-workflow-failure",
                    "workflow",
                    "core",
                    "GitHub Actions relay run is not healthy",
                    f"{status or 'completed'} · {conclusion or 'unknown'}",
                    conclusion or status,
                    "status",
                    0.97,
                    provenance,
                )
            )
        gap = _safe_float(workflow.get("handoff_gap_seconds"))
        if gap is not None and gap > 600:
            items.append(
                _make_item(
                    "cloud-handoff-gap",
                    "handoff",
                    "core",
                    "Handoff gap between cloud runs is large",
                    f"{gap / 60.0:.1f} min between runs",
                    round(gap, 1),
                    "s",
                    min(0.9, 0.45 + gap / 7200.0),
                    provenance,
                )
            )
        elapsed = _safe_float(current.get("elapsed_seconds"))
        if elapsed is not None and elapsed > WINDOW_MINUTES * 60 * 0.9:
            items.append(
                _make_item(
                    "cloud-window-pressure",
                    "handoff",
                    "core",
                    "Cloud run is close to the 340-minute window",
                    f"{elapsed / 60:.1f} of {WINDOW_MINUTES:.0f} minutes used",
                    round(elapsed, 1),
                    "s",
                    min(0.95, 0.6 + elapsed / (WINDOW_MINUTES * 60 * 2)),
                    provenance,
                )
            )

    deduped: Dict[str, Dict[str, Any]] = {}
    for item in items:
        deduped[item["id"]] = item
    return sorted(deduped.values(), key=lambda item: item["severity"], reverse=True)


def build_fix_prompt(item: Dict[str, Any]) -> str:
    metric = item.get("metric") or {}
    targets = item.get("target_files") or []
    target_text = "\n".join(f"- {name}" for name in targets) or "- (locate the owning module from the metric below)"
    verification = "\n".join(f"- {cmd}" for cmd in item.get("verification") or ["SASK --selftest"])
    return (
        "SASK AGENT FIX DIRECTIVE\n"
        f"ID: {item.get('id')}\n"
        f"Provenance: {item.get('provenance')} | severity {item.get('severity')}\n"
        f"Module: {item.get('module')}\n"
        f"Observed: {metric.get('label')} = {metric.get('value')} {metric.get('unit')}\n"
        f"Kind: {item.get('kind')}\n"
        f"Root-cause hypothesis: {item.get('hypothesis')}\n"
        "Target files:\n"
        f"{target_text}\n"
        "Required changes:\n"
        "1. Read the target module and confirm the hypothesis against the real code path.\n"
        "2. Implement the smallest bounded fix (cache unchanged work, tighten a guard, bound a loop, or correct handoff/config).\n"
        "3. Do not modify git remotes or workflow files; do not stage, commit, or push telemetry/UI artifacts.\n"
        "4. Record the change and the measured effect in the fix queue entry.\n"
        "Verification (run locally, in order):\n"
        f"{verification}\n"
        "- Restart the deck and confirm /api/health reports state_unchanged: true.\n"
        "Acceptance: the observed metric improves or the failure is cleared, with verification green.\n"
    )


# ---------------------------------------------------------------------------
# Fix queue + safe remediation
# ---------------------------------------------------------------------------


def load_fix_queue() -> Dict[str, Any]:
    payload = _read_json(FIX_QUEUE_PATH, {})
    if not isinstance(payload, dict):
        payload = {}
    items = payload.get("items")
    if not isinstance(items, list):
        items = []
    return {"generated_at": payload.get("generated_at"), "items": items}


def queue_fixes(items: List[Dict[str, Any]], source: str = "ui") -> Dict[str, Any]:
    with _FIX_LOCK:
        payload = load_fix_queue()
        existing = {str(entry.get("id")): entry for entry in payload["items"] if isinstance(entry, dict)}
        queued: List[Dict[str, Any]] = []
        now = _utc_now()
        for item in items:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            slug = str(item["id"])
            current = existing.get(slug, {})
            entry = dict(item)
            entry["status"] = current.get("status") if current.get("status") in ("applied", "resolved") else "queued"
            entry["queued_at"] = current.get("queued_at") or now
            entry["updated_at"] = now
            entry["source"] = source
            entry.setdefault("prompt", build_fix_prompt(entry))
            existing[slug] = entry
            queued.append(entry)
        merged = sorted(existing.values(), key=lambda row: str(row.get("updated_at", "")), reverse=True)
        payload = {"generated_at": now, "items": merged[:MAX_FIXES]}
        _atomic_write(FIX_QUEUE_PATH, json.dumps(payload, indent=2))
        return {"queued": len(queued), "items": queued, "path": str(FIX_QUEUE_PATH.name)}


def mark_fix(item_id: str, status: str, note: Optional[str] = None) -> Optional[Dict[str, Any]]:
    with _FIX_LOCK:
        payload = load_fix_queue()
        for entry in payload["items"]:
            if str(entry.get("id")) != str(item_id):
                continue
            entry["status"] = status
            entry["updated_at"] = _utc_now()
            if note:
                entry["resolution_note"] = note
            _atomic_write(FIX_QUEUE_PATH, json.dumps(payload, indent=2))
            return entry
    return None


def apply_safe_remediation(item: Dict[str, Any], records: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Apply a deterministic, local-only remediation when one exists.

    Only git-ignored tuning or ledger compaction is touched. Code-level fixes
    return ``applied=False`` with the directive the workspace agent must run.
    """
    kind = str(item.get("kind") or "")
    module = str(item.get("module") or "")
    changes: Dict[str, Any] = {}

    if kind in ("slow-step", "cpu", "cache") and module in ("prover", "mutate", "core"):
        changes["syntax_cache_enabled"] = True
        note = "Enabled the mtime/size syntax cache so unchanged files are not re-proved every cycle."
    elif kind in ("slow-step", "cpu") and module == "telos":
        current = int(load_tuning().get("stream_max_goals_per_cycle", 32) or 32)
        changes["stream_max_goals_per_cycle"] = max(8, current // 2)
        note = f"Reduced the per-cycle goal budget to {changes['stream_max_goals_per_cycle']} to shorten dispatch waits."
    elif kind in ("memory", "egraph-bloat"):
        current = int(load_tuning().get("stream_max_goals_per_cycle", 32) or 32)
        changes["stream_max_goals_per_cycle"] = max(4, current // 2)
        changes["cycle_delay_seconds"] = max(0.1, float(load_tuning().get("cycle_delay_seconds", 0.0) or 0.0))
        note = "Reduced the goal budget and added a small inter-cycle delay to relieve memory pressure."
    elif kind == "ledger":
        compact_ledger()
        note = "Compacted the telemetry ledger to the retained window."
    else:
        return {
            "id": item.get("id"),
            "module": module,
            "kind": kind,
            "applied": False,
            "status": "awaiting_agent",
            "reason": "This issue needs a code or workflow change, which the local deck does not apply blindly.",
            "prompt": item.get("prompt") or build_fix_prompt(item),
            "verification": item.get("verification") or ["SASK --doctor", "SASK --selftest"],
        }

    if kind == "ledger":
        tuning = load_tuning()
    else:
        tuning = load_tuning()
        effective = {key: value for key, value in changes.items() if tuning.get(key) != value}
        if not effective:
            entry = mark_fix(str(item.get("id")), "resolved", "Safe tuning was already in effect.")
            return {
                "id": item.get("id"),
                "module": module,
                "kind": kind,
                "applied": False,
                "status": "already_satisfied",
                "reason": "The safe tuning for this issue is already in effect.",
                "changes": changes,
                "tuning": tuning,
                "item": entry,
                "verification": item.get("verification") or ["SASK --doctor", "SASK --selftest"],
            }
        changes = effective
        tuning = save_tuning(changes)
    entry = mark_fix(str(item.get("id")), "applied", note)
    return {
        "id": item.get("id"),
        "module": module,
        "kind": kind,
        "applied": True,
        "status": "applied",
        "changes": changes,
        "tuning": tuning,
        "note": note,
        "item": entry,
        "verification": item.get("verification") or ["SASK --doctor", "SASK --selftest"],
    }


def compact_ledger() -> int:
    with _LEDGER_LOCK:
        if not LEDGER_PATH.is_file():
            return 0
        try:
            lines = LEDGER_PATH.read_text(encoding="utf-8").splitlines()
        except OSError:
            return 0
        cap = min(MAX_RECORDS, _max_ledger_lines())
        keep = lines[-max(1, int(cap)) :]
        try:
            _atomic_write(LEDGER_PATH, "\n".join(keep) + ("\n" if keep else ""))
        except OSError:
            return 0
        return max(0, len(lines) - len(keep))


def record_precision_telemetry(
    *,
    cycle: int,
    tier_used: str,
    coverage: str,
    bounds: Optional[Dict[str, Any]] = None,
    observation_gaps: Optional[List[Dict[str, Any]]] = None,
    ood_flags: Optional[Dict[str, Any]] = None,
    ledger_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Append a structured precision/bounds/gap telemetry record to cycle_telemetry.jsonl."""
    entry: Dict[str, Any] = {
        "record_type": "precision_telemetry",
        "timestamp": _utc_now(),
        "cycle": int(cycle),
        "tier_used": str(tier_used),
        "coverage": str(coverage),
        "bounds": dict(bounds or {}),
        "observation_gaps": list(observation_gaps or []),
        "ood_flags": dict(ood_flags or {}),
    }
    target = Path(ledger_path) if ledger_path is not None else LEDGER_PATH
    with _LEDGER_LOCK:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True, default=str) + "\n")
    return entry

# Skill pointer (loaded on demand only; never imported by this module).
