#!/usr/bin/env python3
"""Bounded surgical solver and self-update helper for SASK v2.0-autonomy.

Design rules:

* One target per run: the upgrader itself, ``solver_factory.py``, or another
  allowlisted solver module. Protected suites and ``state/`` snapshots are
  never edited.
* Snapshot hashes first, validate the candidate schema and AST, run shadow
  verification (``verify.py``, ``telos.py``, ``solver_registry.py --check``,
  translation parity, and counterexample checks), then apply atomically.
* Any schema failure, shadow veto, or post-apply regression restores the
  previous known-good target bytes and records the rollback.
* Heavy provisioning requests are only recorded in ``state/solver_gaps.json``
  when headroom and allowlist checks pass, and never inside GitHub CI runners.

No file is deleted, renamed, or moved. All state writes are atomic.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from atomic_state import atomic_write_json, atomic_write_text  # noqa: E402

STATE_RELATIVE = Path("state") / "surgical_upgrade.json"
GAPS_RELATIVE = Path("state") / "solver_gaps.json"
PROTECTED_BASENAMES = frozenset(
    {
        "verify_golden_suite.json",
        "verify_holdout_suite.json",
        "verify_integrity.json",
    }
)
TARGET_FILES: Dict[str, str] = {
    "self": "scripts/surgical_solver_upgrade.py",
    "solver_factory": "solver_factory.py",
    "solver_registry": "solver_registry.py",
    "micro_solver": "micro_solver.py",
    "translation_parity": "translation_parity.py",
    "seed_signal_tasks": "scripts/seed_signal_tasks.py",
    "cycle_telemetry": "cycle_telemetry.py",
    "insider_defect_router": "insider_defect_router.py",
    "report_linter": "report_linter.py",
    "frontier_axes": "frontier_axes.py",
    "peak_compiler": "compiler/peak_compiler.py",
    "inbox_gmail_forwarder": "scripts/inbox_gmail_forwarder.py",
    "skill_registry": "scripts/skill_registry.py",
}
REQUIRED_SYMBOLS: Dict[str, Tuple[str, ...]] = {
    "self": ("detect_triggers", "surgical_upgrade", "request_upgrade"),
    "solver_factory": ("route_obligation", "compute_bounded_dimensions"),
    "solver_registry": ("snapshot", "route_obligation"),
    "micro_solver": ("solve_obligation", "MicroSolverManager"),
    "translation_parity": ("run_parity_checks",),
    "seed_signal_tasks": ("run_seed",),
    "cycle_telemetry": ("compact_ledger", "ledger_invariants", "append_record"),
    "insider_defect_router": ("canonical_fingerprint", "DefectRouter", "run_cycle", "observe_report_output", "escalate_boundary_case", "summarize_escalations"),
    "report_linter": ("lint_report", "filter_open_items", "assert_no_false_closure"),
    "frontier_axes": ("FrontierAxisRegistry", "domain_registry", "run_frontier_expansion", "stress_test_paradox"),
    "peak_compiler": ("PeakCompiler", "compile_peak_artifacts"),
    "inbox_gmail_forwarder": ("run_forwarder", "collect_alerts", "alert_fingerprint"),
    "skill_registry": ("check_skills", "match_skills"),
}
CIRCUIT_BREAKER_MAX_ATTEMPTS = 3
ROLLBACK_REASONS = frozenset(
    {
        "schema_rejected",
        "shadow_veto",
        "post_apply_regression_rolled_back",
    }
)
ALLOWED_REQUEST_BACKENDS = frozenset(
    {
        "stdlib_exact",
        "z3-solver",
        "sympy",
        "egraph_engine",
        "pint",
        "python-sat",
        "ortools",
        "coq",
        "coqc",
        "rocq",
        "lean",
        "lean4",
        "isabelle",
        "ngspice",
        "iverilog",
        "verilator",
    }
)
HEAVY_BACKENDS = frozenset(
    {"coq", "coqc", "rocq", "lean", "lean4", "isabelle", "ngspice", "iverilog", "verilator"}
)
SECRET_PATTERN = re.compile(r"\b(?:ibk_|ghp_|github_pat_)[A-Za-z0-9_]{8,}")
SELF_UPGRADE_MARKER: Dict[str, Any] = {"revision": 1, "last_trigger": None, "updated_at": None}
_SHADOW_KEEP = frozenset({".sask_goal_ledger.json", ".sask_goal_stream.json"})
_SHADOW_IGNORE = frozenset(
    {
        ".git",
        ".venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        "state",
        "data",
        "reports",
        "ip_quarantine",
        "ui_backups",
        "cycle_telemetry.jsonl",
        "execution_state.json",
        "ui_telemetry.json",
        "cycle_telemetry.json",
    }
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    try:
        return _sha256_bytes(Path(path).read_bytes())
    except OSError:
        return ""


def _target_path(repo_root: Path, target: str) -> Optional[Path]:
    key = str(target or "").strip()
    if key not in TARGET_FILES:
        return None
    path = (repo_root / TARGET_FILES[key]).resolve()
    try:
        path.relative_to(repo_root.resolve())
    except ValueError:
        return None
    if path.name.lower() in PROTECTED_BASENAMES:
        return None
    if "state" in [part.lower() for part in path.relative_to(repo_root.resolve()).parts]:
        return None
    return path


def snapshot_hashes(repo_root: Path, target: Optional[str] = None) -> Dict[str, str]:
    """Hash protected suites and allowlisted target files before an edit."""
    root = Path(repo_root)
    paths: List[Path] = []
    for name in sorted(PROTECTED_BASENAMES):
        candidate = root / name
        if candidate.is_file():
            paths.append(candidate)
    for key, rel in TARGET_FILES.items():
        if target is not None and key != target:
            continue
        candidate = root / rel
        if candidate.is_file() and candidate not in paths:
            paths.append(candidate)
    return {path.relative_to(root).as_posix(): sha256_file(path) for path in paths}


def _sanitized_env() -> Dict[str, str]:
    clean: Dict[str, str] = {}
    for key, value in os.environ.items():
        upper = str(key).upper()
        if any(tok in upper for tok in ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")):
            continue
        clean[str(key)] = str(value)
    clean.update(
        {
            "PYTHONHASHSEED": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
            "TZ": "UTC",
        }
    )
    return clean


def _schema_check(
    repo_root: Path,
    target: str,
    path: Path,
    new_text: str,
) -> Tuple[bool, List[str]]:
    problems: List[str] = []
    if not isinstance(new_text, str) or not new_text.strip():
        return False, ["empty_candidate"]
    if "\x00" in new_text:
        problems.append("nul_byte")
    if SECRET_PATTERN.search(new_text):
        problems.append("secret_like_literal")
    if path.name.lower() in PROTECTED_BASENAMES:
        problems.append("protected_file")
    try:
        tree = ast.parse(new_text, filename=str(path))
        compile(new_text, str(path), "exec")
    except (SyntaxError, ValueError) as exc:
        return False, problems + [f"syntax_error:{type(exc).__name__}"]
    names = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    names.update(
        str(item.id)
        for item in ast.walk(tree)
        if isinstance(item, ast.Name)
    )
    for symbol in REQUIRED_SYMBOLS.get(target, ()):
        if symbol not in names:
            problems.append(f"missing_symbol:{symbol}")
    if new_text and not new_text.endswith("\n"):
        problems.append("missing_trailing_newline")
    return not problems, problems


def _load_json(path: Path) -> Dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            return payload
    except (OSError, ValueError, TypeError):
        pass
    return {}


def _record_history(repo_root: Path, entry: Mapping[str, Any]) -> Dict[str, Any]:
    path = Path(repo_root) / STATE_RELATIVE
    payload = _load_json(path)
    if not payload:
        payload = {
            "version": 1,
            "schema_version": 1,
            "updated_at": None,
            "history": [],
            "rejected_requests": [],
        }
    for key in ("history", "rejected_requests"):
        if not isinstance(payload.get(key), list):
            payload[key] = []
    history = list(payload.get("history") or [])
    record = dict(entry)
    if not record.get("defect_fingerprint"):
        trigger = record.get("trigger") if isinstance(record.get("trigger"), Mapping) else {}
        record["defect_fingerprint"] = trigger.get("defect_fingerprint")
    history.append(record)
    payload["history"] = history[-100:]
    payload["updated_at"] = _utc_now()
    atomic_write_json(path, payload, indent=2, sort_keys=True)
    return payload


def rollback_circuit_breaker(
    repo_root: Optional[Path | str] = None,
    *,
    fingerprint: Optional[str] = None,
    target: Optional[str] = None,
    max_attempts: int = CIRCUIT_BREAKER_MAX_ATTEMPTS,
) -> Dict[str, Any]:
    """Count consecutive rollbacks for a fingerprint/target and report trip state."""
    root = Path(repo_root) if repo_root is not None else ROOT
    limit = max(1, int(max_attempts))
    payload = _load_json(root / STATE_RELATIVE)
    history = list(payload.get("history") or [])
    consecutive = 0
    last_reason: Optional[str] = None
    for entry in reversed(history):
        if not isinstance(entry, Mapping):
            continue
        entry_fp = entry.get("defect_fingerprint")
        if not entry_fp:
            trigger = entry.get("trigger") if isinstance(entry.get("trigger"), Mapping) else {}
            entry_fp = trigger.get("defect_fingerprint")
        if fingerprint is not None and str(entry_fp or "") != str(fingerprint):
            continue
        if target is not None and str(entry.get("target") or "") != str(target):
            continue
        reason = str(entry.get("rollback_reason") or "")
        if reason not in ROLLBACK_REASONS:
            if entry_fp or target is not None:
                break
            continue
        consecutive += 1
        last_reason = reason
        if consecutive >= limit:
            break
    return {
        "tripped": consecutive >= limit,
        "consecutive_rollbacks": consecutive,
        "max_attempts": limit,
        "last_rollback_reason": last_reason,
        "fingerprint": fingerprint,
        "target": target,
    }


def _record_rejected_request(repo_root: Path, request: Mapping[str, Any]) -> Dict[str, Any]:
    path = Path(repo_root) / STATE_RELATIVE
    payload = _load_json(path)
    if not payload:
        payload = {
            "version": 1,
            "schema_version": 1,
            "updated_at": None,
            "history": [],
            "rejected_requests": [],
        }
    rejected = list(payload.get("rejected_requests") or [])
    rejected.append(dict(request))
    payload["rejected_requests"] = rejected[-100:]
    payload["updated_at"] = _utc_now()
    atomic_write_json(path, payload, indent=2, sort_keys=True)
    return payload


def _headroom_check(
    repo_root: Path,
    headroom: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    data: Dict[str, Any] = {}
    if isinstance(headroom, Mapping):
        data = dict(headroom)
    else:
        try:
            import ops_headroom

            data = dict(ops_headroom.headroom_summary(repo_root) or {})
        except Exception:
            data = {}
    free_disk = data.get("free_disk_mb")
    disk_pct = data.get("disk_usage_pct")
    inode_pct = data.get("inode_usage_pct")
    ok = True
    reasons: List[str] = []
    if bool(data.get("storage_pressure_warning", False)):
        ok = False
        reasons.append("storage_pressure_warning")
    if bool(data.get("quota_backoff_warning", False)):
        ok = False
        reasons.append("quota_backoff_warning")
    if free_disk is not None:
        try:
            if float(free_disk) < 50.0:
                ok = False
                reasons.append("low_free_disk")
        except (TypeError, ValueError):
            pass
    if disk_pct is not None:
        try:
            if float(disk_pct) >= 90.0:
                ok = False
                reasons.append("disk_usage_high")
        except (TypeError, ValueError):
            pass
    if inode_pct is not None:
        try:
            if float(inode_pct) >= 90.0:
                ok = False
                reasons.append("inode_usage_high")
        except (TypeError, ValueError):
            pass
    return {
        "ok": ok,
        "reasons": reasons,
        "free_disk_mb": free_disk,
        "disk_usage_pct": disk_pct,
        "inode_usage_pct": inode_pct,
        "storage_pressure_warning": bool(data.get("storage_pressure_warning", False)),
        "quota_backoff_warning": bool(data.get("quota_backoff_warning", False)),
    }


def request_upgrade(
    repo_root: Optional[Path | str] = None,
    *,
    backend: str,
    kind: str = "demand",
    headroom: Optional[Mapping[str, Any]] = None,
    allowlist: Optional[Iterable[str]] = None,
    env: Optional[Mapping[str, str]] = None,
    reason: str = "surgical_upgrade_request",
) -> Dict[str, Any]:
    """Record a demand or opportunistic request when headroom and allowlist pass."""
    root = Path(repo_root) if repo_root is not None else ROOT
    request_kind = str(kind or "").strip().lower()
    backend_name = str(backend or "").strip().lower()
    allowed_kinds = ("demand", "opportunistic_improvement")
    allowed_backends = {
        str(item).strip().lower() for item in (allowlist or ALLOWED_REQUEST_BACKENDS)
    }
    environment = dict(os.environ if env is None else env)
    ci_runner = str(environment.get("GITHUB_ACTIONS", "")).strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    head = _headroom_check(root, headroom=headroom)
    allowlisted = backend_name in allowed_backends
    heavy = backend_name in HEAVY_BACKENDS
    ci_ok = not (ci_runner and heavy)
    allowed = request_kind in allowed_kinds and allowlisted and bool(head.get("ok")) and ci_ok
    rejection_reasons: List[str] = []
    if request_kind not in allowed_kinds:
        rejection_reasons.append("invalid_request_kind")
    if not allowlisted:
        rejection_reasons.append("backend_not_allowlisted")
    if not head.get("ok"):
        rejection_reasons.extend(list(head.get("reasons") or []))
    if not ci_ok:
        rejection_reasons.append("heavy_provisioning_outside_github_ci_required")
    entry = {
        "backend": backend_name,
        "kind": request_kind,
        "reason": str(reason),
        "allowed": allowed,
        "allowlisted": allowlisted,
        "headroom_ok": bool(head.get("ok")),
        "ci_runner": ci_runner,
        "heavy": heavy,
        "provisioning_channel": (
            "instabox_or_sidecar_manual_only" if heavy else "free_standard_channel"
        ),
        "recorded_at": _utc_now(),
    }
    if not allowed:
        entry["rejection_reasons"] = rejection_reasons
        _record_rejected_request(root, entry)
        return {
            "ok": False,
            "recorded": False,
            "reason": "request_rejected",
            "rejection_reasons": rejection_reasons,
            "request": entry,
            "headroom": head,
        }
    gaps_path = root / GAPS_RELATIVE
    payload = _load_json(gaps_path)
    if not payload:
        payload = {
            "version": 1,
            "capped": 120,
            "gaps": [],
            "updated_at": None,
        }
    demand = payload.get("demand_requests")
    if not isinstance(demand, dict):
        demand = {}
    opportunistic = payload.get("opportunistic_improvement_requests")
    if not isinstance(opportunistic, dict):
        opportunistic = {}
    key = f"{backend_name}|{request_kind}"
    bucket = demand if request_kind == "demand" else opportunistic
    previous = bucket.get(key) if isinstance(bucket.get(key), dict) else {}
    entry["count"] = int(previous.get("count", 0) or 0) + 1
    bucket[key] = entry
    if request_kind == "demand":
        payload["demand_requests"] = demand
    else:
        payload["opportunistic_improvement_requests"] = opportunistic
    payload["updated_at"] = _utc_now()
    atomic_write_json(gaps_path, payload, indent=2, sort_keys=True)
    return {
        "ok": True,
        "recorded": True,
        "reason": "request_recorded",
        "request": entry,
        "headroom": head,
        "gaps_path": GAPS_RELATIVE.as_posix(),
    }


def detect_triggers(
    repo_root: Optional[Path | str] = None,
    *,
    extra: Optional[Sequence[Mapping[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Inspect state files for targeted upgrade triggers."""
    root = Path(repo_root) if repo_root is not None else ROOT
    triggers: List[Dict[str, Any]] = []
    gaps = _load_json(root / GAPS_RELATIVE)
    for gap in gaps.get("gaps") or []:
        if not isinstance(gap, Mapping):
            continue
        reason = str(gap.get("reason") or "").lower()
        key = str(gap.get("key") or f"{gap.get('domain')}|{gap.get('variant')}")
        backend = str(gap.get("backend") or "")
        if "spec_drift" in reason or "drift" in reason:
            triggers.append(
                {
                    "kind": "spec_drift",
                    "target": "micro_solver",
                    "source": "solver_gaps",
                    "key": key,
                    "backend": backend,
                    "reason": reason,
                }
            )
        elif "unit" in reason or "dimension" in reason:
            triggers.append(
                {
                    "kind": "unit_mismatch",
                    "target": "solver_factory",
                    "source": "solver_gaps",
                    "key": key,
                    "backend": backend,
                    "reason": reason,
                }
            )
        elif (
            reason.startswith("optional_package_missing")
            or reason.startswith("external_toolchain_missing")
            or reason in ("missing_backend", "backend_unavailable")
        ):
            triggers.append(
                {
                    "kind": "missing_backend",
                    "target": "solver_factory",
                    "source": "solver_gaps",
                    "key": key,
                    "backend": backend,
                    "reason": reason,
                    "demand_escalation": True,
                }
            )
    parity = _load_json(root / "state" / "translation_parity.json")
    if bool(parity.get("translation_semantic_mismatch", False)) or parity.get("mismatches"):
        triggers.append(
            {
                "kind": "translation_semantic_mismatch",
                "target": "translation_parity",
                "source": "translation_parity",
                "reason": "parity_mismatch",
                "mismatches": list(parity.get("mismatches") or []),
            }
        )
    micro = _load_json(root / "state" / "micro_solver_state.json")
    counters = micro.get("counters") if isinstance(micro.get("counters"), dict) else {}
    if int(counters.get("parity_mismatches", 0) or 0) > 0:
        triggers.append(
            {
                "kind": "translation_semantic_mismatch",
                "target": "translation_parity",
                "source": "micro_solver_state",
                "reason": "micro_solver_parity_mismatch",
            }
        )
    if int(counters.get("quarantined", 0) or 0) > 0:
        triggers.append(
            {
                "kind": "spec_drift",
                "target": "micro_solver",
                "source": "micro_solver_state",
                "reason": "quarantined_candidate",
            }
        )
    adapter = _load_json(root / "state" / "adapter_trigger_state.json")
    if adapter.get("spec_drift") or adapter.get("rollback_reason") == "spec_drift":
        triggers.append(
            {
                "kind": "spec_drift",
                "target": "solver_factory",
                "source": "adapter_trigger_state",
                "reason": "adapter_spec_drift",
            }
        )
    try:
        import insider_defect_router  # local import to avoid cycles

        for item in insider_defect_router.detect_state_defects(root):
            if not isinstance(item, Mapping):
                continue
            trigger = {
                "kind": str(item.get("kind") or "insider_defect"),
                "target": str(item.get("target") or "insider_defect_router"),
                "source": "insider_defect_router",
                "key": str(item.get("key") or ""),
                "reason": str(item.get("detail") or item.get("reason") or ""),
            }
            if item.get("backend"):
                trigger["backend"] = item.get("backend")
            triggers.append(trigger)
    except Exception:
        pass
    for item in extra or []:
        if isinstance(item, Mapping) and item:
            triggers.append(dict(item))
    # Deduplicate by kind/backend/target without losing order.
    seen: set[Tuple[str, str, str]] = set()
    unique: List[Dict[str, Any]] = []
    for item in triggers:
        key_tuple = (
            str(item.get("kind")),
            str(item.get("backend") or ""),
            str(item.get("target") or ""),
        )
        if key_tuple in seen:
            continue
        seen.add(key_tuple)
        unique.append(item)
    return unique


def _call_edit(
    edit: Callable[..., str],
    original_text: str,
    trigger: Mapping[str, Any],
) -> str:
    try:
        sig = inspect.signature(edit)
        positional = [
            p
            for p in sig.parameters.values()
            if p.kind
            in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(
            p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values()
        )
        if has_varargs or len(positional) >= 2:
            result = edit(original_text, dict(trigger))
        else:
            result = edit(original_text)
    except (TypeError, ValueError):
        result = edit(original_text)
    if not isinstance(result, str):
        raise TypeError("edit callable must return a string")
    return result


def _default_edit(target: str, original_text: str, trigger: Mapping[str, Any]) -> str:
    stamp = _utc_now()
    if target == "self":
        match = re.search(
            r"^SELF_UPGRADE_MARKER(?:: Dict\[str, Any\])? = (.*)$",
            original_text,
            flags=re.MULTILINE,
        )
        if not match:
            raise ValueError("self_update_marker_missing")
        try:
            current = ast.literal_eval(match.group(1))
            revision = int(current.get("revision", 1) or 1) + 1
        except Exception:
            revision = 2
        marker = {
            "revision": revision,
            "last_trigger": str(trigger.get("kind") or "manual"),
            "updated_at": stamp,
        }
        line = f"SELF_UPGRADE_MARKER: Dict[str, Any] = {json.dumps(marker, sort_keys=True)}"
        return original_text[: match.start()] + line + original_text[match.end() :]
    if target == "solver_factory":
        match = re.search(
            r"^SURGICAL_UPGRADE_RULES(?:: Dict\[str, Any\])? = (.*)$",
            original_text,
            flags=re.MULTILINE,
        )
        if not match:
            raise ValueError("solver_upgrade_rules_marker_missing")
        try:
            current = ast.literal_eval(match.group(1))
            if not isinstance(current, dict):
                current = {}
        except Exception:
            current = {}
        rules = dict(current)
        key = str(trigger.get("kind") or "opportunistic_improvement")
        rules[key] = {
            "target": target,
            "reason": str(trigger.get("reason") or key),
            "recorded_at": stamp,
        }
        line = f"SURGICAL_UPGRADE_RULES: Dict[str, Any] = {json.dumps(rules, sort_keys=True)}"
        return original_text[: match.start()] + line + original_text[match.end() :]
    rule_markers = {
        "insider_defect_router": "ROUTER_RULES",
        "report_linter": "LINTER_RULES",
        "cycle_telemetry": "MEMORY_INVARIANTS",
    }
    marker_name = rule_markers.get(target)
    if marker_name:
        match = re.search(
            rf"^{marker_name}(?:: Dict\[str, Any\])? = (.*)$",
            original_text,
            flags=re.MULTILINE,
        )
        if not match:
            raise ValueError(f"{marker_name.lower()}_marker_missing")
        try:
            current = ast.literal_eval(match.group(1))
            if not isinstance(current, dict):
                current = {}
        except Exception:
            current = {}
        rules = dict(current)
        key = str(trigger.get("kind") or "opportunistic_improvement")
        rules["revision"] = int(rules.get("revision", 1) or 1) + 1
        rules["last_trigger"] = key
        rules["updated_at"] = stamp
        rules[key] = {
            "target": target,
            "reason": str(trigger.get("reason") or key),
            "recorded_at": stamp,
        }
        line = f"{marker_name}: Dict[str, Any] = {json.dumps(rules, sort_keys=True)}"
        return original_text[: match.start()] + line + original_text[match.end() :]
    raise ValueError(f"no_default_edit_for_target:{target}")


def _shadow_ignore(directory: str, names: List[str]) -> set[str]:
    ignored: set[str] = set()
    for name in names:
        if name in _SHADOW_IGNORE:
            ignored.add(name)
        elif name.startswith(".sask_") and name not in _SHADOW_KEEP:
            ignored.add(name)
        if name.endswith((".pyc", ".pyo")):
            ignored.add(name)
    return ignored


def _prepare_shadow(repo_root: Path, target_rel: str, candidate_text: str) -> Path:
    shadow = Path(tempfile.mkdtemp(prefix="sask-surgical-shadow-"))
    try:
        shutil.copytree(repo_root, shadow, dirs_exist_ok=True, ignore=_shadow_ignore)
        target = shadow / target_rel
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(target, candidate_text)
    except Exception:
        shutil.rmtree(shadow, ignore_errors=True)
        raise
    return shadow


def _shadow_commands() -> List[Tuple[str, List[str]]]:
    parity_code = (
        "import sys, translation_parity; "
        "r = translation_parity.run_parity_checks('.', record=False); "
        "sys.exit(0 if not r.get('translation_semantic_mismatch') else 1)"
    )
    counterexample_code = (
        "import sys, tempfile, solver_factory; "
        "d = tempfile.mkdtemp(prefix='sask-ce-'); "
        "caps = {'wall_clock_timeout_seconds': 1.0}; "
        "a = solver_factory.route_obligation("
        "{'backend':'coqc','domain':'proof','variant':'dependent_type_theory','kind':'rational_identity','lhs':'1/3 + 1/6','rhs':'1/2'}, "
        "repo_root=d, cycle=1, runtime_caps=caps); "
        "b = solver_factory.route_obligation("
        "{'backend':'coqc','domain':'proof','variant':'dependent_type_theory','kind':'rational_identity','lhs':'1/2 + 1/3','rhs':'4/5'}, "
        "repo_root=d, cycle=2, runtime_caps=caps); "
        "ok = (a.get('verified') and a.get('outcome') == 'proved' and "
        "b.get('verified') and b.get('outcome') == 'disproved_with_counterexample'); "
        "sys.exit(0 if ok else 1)"
    )
    return [
        ("verify", [sys.executable, "verify.py"]),
        ("telos", [sys.executable, "telos.py"]),
        ("solver_registry", [sys.executable, "solver_registry.py", "--check"]),
        ("translation_parity", [sys.executable, "-c", parity_code]),
        ("counterexamples", [sys.executable, "-c", counterexample_code]),
    ]


def _run_command(command: Sequence[str], cwd: Path, timeout: float = 45.0) -> Dict[str, Any]:
    try:
        proc = subprocess.run(
            list(command),
            cwd=str(cwd),
            env=_sanitized_env(),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "returncode": None, "reason": "timeout", "stdout": "", "stderr": ""}
    except OSError as exc:
        return {
            "ok": False,
            "returncode": None,
            "reason": f"os_error:{type(exc).__name__}",
            "stdout": "",
            "stderr": str(exc)[:300],
        }
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout": proc.stdout[-2000:],
        "stderr": proc.stderr[-2000:],
    }


def _run_shadow_checks(shadow_root: Path) -> Dict[str, Any]:
    commands = _shadow_commands()
    checks: Dict[str, Any] = {}
    vetoes: List[str] = []
    for name, command in commands:
        outcome = _run_command(command, shadow_root)
        checks[name] = outcome
        if not outcome.get("ok"):
            vetoes.append(f"shadow_failed:{name}")
    return {"ok": not vetoes, "checks": checks, "vetoes": vetoes}


def _restore_original(path: Path, original_bytes: bytes) -> bool:
    try:
        if path.is_file() and path.read_bytes() == original_bytes:
            return True
        atomic_write_text(path, original_bytes.decode("utf-8"))
        return path.read_bytes() == original_bytes
    except (OSError, UnicodeDecodeError):
        return False


def surgical_upgrade(
    repo_root: Optional[Path | str] = None,
    *,
    target: str,
    edit: Optional[Callable[..., str]] = None,
    trigger: Optional[Mapping[str, Any]] = None,
    triggers: Optional[Sequence[Mapping[str, Any]]] = None,
    shadow_runner: Optional[Callable[[Path, str, List[str]], Mapping[str, Any]]] = None,
    post_apply_verifier: Optional[Callable[[Path, str], Any]] = None,
    dry_run: bool = False,
    record: bool = True,
) -> Dict[str, Any]:
    """Apply one validated shadow-checked patch to one allowlisted target."""
    root = Path(repo_root) if repo_root is not None else ROOT
    target_key = str(target or "").strip()
    target_path = _target_path(root, target_key)
    if target_path is None:
        return {
            "ok": False,
            "applied": False,
            "rolled_back": False,
            "reason": "target_not_allowlisted_or_protected",
            "target": target_key,
        }
    if not target_path.is_file():
        return {
            "ok": False,
            "applied": False,
            "rolled_back": False,
            "reason": "target_missing",
            "target": target_key,
            "path": TARGET_FILES[target_key],
        }
    original_bytes = target_path.read_bytes()
    try:
        original_text = original_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return {
            "ok": False,
            "applied": False,
            "rolled_back": False,
            "reason": "target_not_utf8",
            "target": target_key,
        }
    snapshot_before = snapshot_hashes(root, target_key)
    original_hash = snapshot_before.get(TARGET_FILES[target_key], sha256_file(target_path))
    detected = list(triggers) if triggers is not None else detect_triggers(root, extra=[trigger] if trigger else None)
    primary = dict(trigger or (detected[0] if detected else {"kind": "opportunistic_improvement"}))
    try:
        if edit is None:
            candidate_text = _default_edit(target_key, original_text, primary)
        else:
            candidate_text = _call_edit(edit, original_text, primary)
    except Exception as exc:
        result = {
            "ok": False,
            "applied": False,
            "rolled_back": True,
            "reason": "edit_failed",
            "rollback_reason": "edit_failed",
            "detail": f"{type(exc).__name__}:{str(exc)[:200]}",
            "target": target_key,
            "trigger": primary,
            "snapshot_before": snapshot_before,
        }
        if record and not dry_run:
            _record_history(root, {**result, "recorded_at": _utc_now()})
        return result
    if candidate_text == original_text:
        return {
            "ok": False,
            "applied": False,
            "rolled_back": False,
            "reason": "no_change",
            "target": target_key,
            "trigger": primary,
            "snapshot_before": snapshot_before,
        }
    schema_ok, schema_problems = _schema_check(root, target_key, target_path, candidate_text)
    if not schema_ok:
        restored = _restore_original(target_path, original_bytes)
        result = {
            "ok": False,
            "applied": False,
            "rolled_back": restored,
            "reason": "schema_rejected",
            "rollback_reason": "schema_rejected",
            "schema_problems": schema_problems,
            "target": target_key,
            "trigger": primary,
            "snapshot_before": snapshot_before,
            "snapshot_after": snapshot_hashes(root, target_key),
        }
        if record and not dry_run:
            _record_history(root, {**result, "recorded_at": _utc_now()})
        return result
    target_rel = TARGET_FILES[target_key]
    shadow_root = _prepare_shadow(root, target_rel, candidate_text)
    try:
        if shadow_runner is not None:
            try:
                shadow_result = dict(
                    shadow_runner(shadow_root, target_rel, [name for name, _ in _shadow_commands()])
                    or {}
                )
            except TypeError:
                shadow_result = dict(shadow_runner(shadow_root, target_rel) or {})
            except Exception as exc:
                shadow_result = {
                    "ok": False,
                    "checks": {},
                    "vetoes": [f"shadow_runner_error:{type(exc).__name__}"],
                }
        else:
            shadow_result = _run_shadow_checks(shadow_root)
    finally:
        shutil.rmtree(shadow_root, ignore_errors=True)
    if not shadow_result.get("ok", False):
        vetoes = list(shadow_result.get("vetoes") or ["shadow_veto"])
        restored = _restore_original(target_path, original_bytes)
        result = {
            "ok": False,
            "applied": False,
            "rolled_back": restored,
            "reason": "shadow_veto",
            "rollback_reason": "shadow_veto",
            "vetoes": vetoes,
            "target": target_key,
            "trigger": primary,
            "snapshot_before": snapshot_before,
            "snapshot_after": snapshot_hashes(root, target_key),
            "shadow": {
                "ok": False,
                "vetoes": vetoes,
                "checks": shadow_result.get("checks") or {},
            },
        }
        if record and not dry_run:
            _record_history(root, {**result, "recorded_at": _utc_now()})
        return result
    if dry_run:
        return {
            "ok": True,
            "applied": False,
            "dry_run": True,
            "rolled_back": False,
            "target": target_key,
            "trigger": primary,
            "snapshot_before": snapshot_before,
            "shadow": shadow_result,
            "reason": "dry_run_shadow_passed",
        }
    # Apply atomically, then verify hashes and optional post-apply check.
    atomic_write_text(target_path, candidate_text)
    live_vetoes: List[str] = []
    after_apply = snapshot_hashes(root, target_key)
    for rel, before_hash in snapshot_before.items():
        if rel == target_rel:
            continue
        if after_apply.get(rel) != before_hash:
            live_vetoes.append(f"collateral_change:{rel}")
    if after_apply.get(target_rel) != _sha256_bytes(candidate_text.encode("utf-8")):
        live_vetoes.append("applied_hash_mismatch")
    if callable(post_apply_verifier):
        try:
            verified_live = post_apply_verifier(root, target_key)
            if isinstance(verified_live, Mapping):
                passed_live = bool(verified_live.get("ok", False))
                if not passed_live:
                    live_vetoes.extend(list(verified_live.get("vetoes") or ["post_apply_veto"]))
            elif not bool(verified_live):
                live_vetoes.append("post_apply_veto")
        except Exception as exc:
            live_vetoes.append(f"post_apply_error:{type(exc).__name__}")
    if live_vetoes:
        restored = _restore_original(target_path, original_bytes)
        result = {
            "ok": False,
            "applied": False,
            "rolled_back": restored,
            "reason": "post_apply_regression_rolled_back",
            "rollback_reason": "post_apply_regression_rolled_back",
            "vetoes": live_vetoes,
            "target": target_key,
            "trigger": primary,
            "snapshot_before": snapshot_before,
            "snapshot_after": snapshot_hashes(root, target_key),
            "shadow": shadow_result,
        }
        if record:
            _record_history(root, {**result, "recorded_at": _utc_now()})
        return result
    result = {
        "ok": True,
        "applied": True,
        "rolled_back": False,
        "rollback_reason": None,
        "target": target_key,
        "path": target_rel,
        "trigger": primary,
        "snapshot_before": snapshot_before,
        "snapshot_after": after_apply,
        "hash_changed": after_apply.get(target_rel) != original_hash,
        "shadow": shadow_result,
        "reason": "applied_after_shadow_verification",
    }
    if record:
        _record_history(root, {**result, "recorded_at": _utc_now()})
    return result


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Bounded surgical solver/self updater")
    parser.add_argument("--repo-root", default=str(ROOT))
    parser.add_argument("--target", choices=sorted(TARGET_FILES.keys()))
    parser.add_argument("--trigger", default="opportunistic_improvement")
    parser.add_argument("--request-backend")
    parser.add_argument(
        "--request-kind",
        choices=("demand", "opportunistic_improvement"),
        default="demand",
    )
    parser.add_argument("--detect", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)
    root = Path(args.repo_root)
    if args.detect:
        print(json.dumps({"ok": True, "triggers": detect_triggers(root)}, indent=2, sort_keys=True))
        return 0
    if args.request_backend:
        result = request_upgrade(
            root, backend=args.request_backend, kind=args.request_kind
        )
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result.get("ok") else 1
    if not args.target:
        parser.error("--target is required unless --detect or --request-backend is used")
    result = surgical_upgrade(
        root,
        target=args.target,
        trigger={"kind": args.trigger, "reason": "cli_requested"},
        dry_run=args.dry_run,
    )
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
