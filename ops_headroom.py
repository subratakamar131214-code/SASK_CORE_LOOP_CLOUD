"""Operational headroom probes for SASK v2.0-autonomy.

Read-only helpers that protect long runs on InstaBox and CI from silent
environment failures:

* PEP 668 solver-environment drift check against a pinned manifest
  (``state/instabox_solver_env.json``). Emits ``ok``, ``version_drift``, or
  ``missing_package`` and never reinstalls anything.
* Lightweight disk, inode, log-size, and quota/auth warning probes. Missing
  platform signals degrade to ``None`` / ``False`` and never fabricate a value.
* API warning flags read from environment counters or persisted state only.
  Raw token values are never read into the output, logged, or returned.

All functions are side-effect free except the optional CLI in
``scripts/check_solver_env.py``.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent
MANIFEST_RELATIVE = Path("state") / "instabox_solver_env.json"

DEFAULT_MANIFEST: Dict[str, Any] = {
    "version": 1,
    "schema_version": 1,
    "environment": "sask-loop-core-cloud",
    "os": "linux",
    "python": "3.13.5",
    "pip": "25.1.1",
    "user_site_packages": "/data/home/.local/lib/python3.13/site-packages",
    "install_mode": "PEP 668 managed; use --user --break-system-packages",
    "packages": {
        "z3-solver": "5.5.0.0",
        "sympy": "1.14.0",
        "pint": "0.26.2",
    },
    "optional_packages": {
        "python-sat": "1.9.dev28",
        "ortools": "9.15.6755",
    },
    "recovery_command": (
        "python3 -m pip install --user --break-system-packages --no-cache-dir "
        "z3-solver==5.5.0.0 sympy==1.14.0 pint==0.26.2"
    ),
    "recovery_note": (
        "Run only when status is missing_package or version_drift; routine "
        "heartbeats never reinstall."
    ),
}

# Import module name for each pinned distribution name.
PACKAGE_IMPORT_NAMES: Dict[str, str] = {
    "z3-solver": "z3",
    "sympy": "sympy",
    "pint": "pint",
    "python-sat": "pysat",
    "ortools": "ortools",
}

STORAGE_PRESSURE_DISK_PCT = 90.0
STORAGE_PRESSURE_FREE_MB = 512.0
QUOTA_BACKOFF_CODES = frozenset(
    {"machine_cooldown", "quota_exceeded", "rate_limited", "insufficient_quota"}
)
AUTH_FAILURE_CODES = frozenset(
    {"revoked_key", "not_logged_in", "suspended", "unauthorized", "auth_expired"}
)
LOG_GLOBS = (
    "cycle_telemetry.jsonl",
    "state/*.jsonl",
    "data/traces/*.jsonl",
    "data/training/*.jsonl",
)
MAX_REPORTED_LOGS = 32


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            return payload
    except (OSError, ValueError, TypeError):
        pass
    return {}


def load_pin_manifest(
    repo_root: Optional[Path | str] = None,
    manifest_path: Optional[Path | str] = None,
) -> Dict[str, Any]:
    root = Path(repo_root) if repo_root is not None else ROOT
    path = Path(manifest_path) if manifest_path is not None else root / MANIFEST_RELATIVE
    payload = _read_json(path)
    if not payload:
        return dict(DEFAULT_MANIFEST)
    merged = dict(DEFAULT_MANIFEST)
    merged.update(payload)
    if not isinstance(merged.get("packages"), dict):
        merged["packages"] = dict(DEFAULT_MANIFEST["packages"])
    if not isinstance(merged.get("optional_packages"), dict):
        merged["optional_packages"] = dict(DEFAULT_MANIFEST["optional_packages"])
    return merged


def user_site_paths() -> List[str]:
    paths: List[str] = []
    try:
        import site

        raw = site.getusersitepackages()
        candidates = raw if isinstance(raw, (list, tuple)) else [raw]
        for item in candidates:
            text = str(item).strip()
            if text and text not in paths:
                paths.append(text)
    except Exception:
        pass
    return paths


def _installed_version(dist_name: str) -> Optional[str]:
    try:
        return importlib.metadata.version(dist_name)
    except importlib.metadata.PackageNotFoundError:
        try:
            return importlib.metadata.version(dist_name.replace("-", "_"))
        except Exception:
            return None
    except Exception:
        return None


def _import_ok(dist_name: str) -> bool:
    module_name = PACKAGE_IMPORT_NAMES.get(dist_name, dist_name.replace("-", "_"))
    try:
        importlib.import_module(module_name)
        return True
    except Exception:
        return False


def check_solver_drift(
    repo_root: Optional[Path | str] = None,
    *,
    manifest_path: Optional[Path | str] = None,
    manifest: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Compare installed packages to the pinned manifest (read-only).

    Returns ``status`` in ``ok`` | ``version_drift`` | ``missing_package``.
    Missing or unimportable packages take priority over version drift.
    """
    root = Path(repo_root) if repo_root is not None else ROOT
    pins = manifest if manifest is not None else load_pin_manifest(root, manifest_path)
    packages: Dict[str, Dict[str, Any]] = {}
    missing: List[str] = []
    drifted: List[str] = []
    pinned_packages = pins.get("packages") if isinstance(pins.get("packages"), dict) else {}
    for name in sorted(pinned_packages):
        pinned = str(pinned_packages[name])
        installed = _installed_version(str(name))
        import_ok = _import_ok(str(name))
        packages[str(name)] = {
            "pinned": pinned,
            "installed": installed,
            "import_ok": bool(import_ok),
            "match": installed == pinned and import_ok,
        }
        if installed is None or not import_ok:
            missing.append(str(name))
        elif installed != pinned:
            drifted.append(str(name))
    optional_pinned = (
        pins.get("optional_packages")
        if isinstance(pins.get("optional_packages"), dict)
        else {}
    )
    optional_packages: Dict[str, Dict[str, Any]] = {}
    optional_missing: List[str] = []
    optional_drifted: List[str] = []
    demand_triggered_installs: Dict[str, Dict[str, Any]] = {}
    for name in sorted(optional_pinned):
        pinned = str(optional_pinned[name])
        installed = _installed_version(str(name))
        import_ok = _import_ok(str(name))
        present = installed is not None and import_ok
        optional_packages[str(name)] = {
            "pinned": pinned,
            "installed": installed,
            "import_ok": bool(import_ok),
            "present": bool(present),
            "match": present and installed == pinned,
        }
        if not present:
            optional_missing.append(str(name))
        elif installed != pinned:
            optional_drifted.append(str(name))
        if present:
            demand_triggered_installs[str(name)] = {
                "installed": installed,
                "pinned": pinned,
                "match": installed == pinned,
            }
    if missing:
        status = "missing_package"
    elif drifted or optional_drifted:
        status = "version_drift"
    else:
        status = "ok"
    python_version = ".".join(str(part) for part in sys.version_info[:3])
    python_pinned = str(pins.get("python") or "")
    return {
        "version": 1,
        "schema_version": 1,
        "status": status,
        "ok": status == "ok",
        "packages": packages,
        "missing": missing,
        "drifted": drifted,
        "optional_packages": optional_packages,
        "optional_missing": optional_missing,
        "optional_drifted": optional_drifted,
        "demand_triggered_installs": demand_triggered_installs,
        "python": python_version,
        "python_pinned": python_pinned,
        "python_match": (not python_pinned) or python_version == python_pinned,
        "user_site_paths": user_site_paths(),
        "manifest_path": (
            (root / MANIFEST_RELATIVE).relative_to(root).as_posix()
            if manifest_path is None and root.is_dir()
            else str(manifest_path or MANIFEST_RELATIVE)
        ),
        "recovery_command": str(pins.get("recovery_command") or ""),
        "recovery_note": str(pins.get("recovery_note") or ""),
    }


def _disk_metrics(path: Path) -> Dict[str, Optional[float]]:
    free_mb: Optional[float] = None
    usage_pct: Optional[float] = None
    total_mb: Optional[float] = None
    inode_usage_pct: Optional[float] = None
    try:
        usage = shutil.disk_usage(str(path))
        total_mb = round(usage.total / (1024.0 * 1024.0), 3)
        free_mb = round(usage.free / (1024.0 * 1024.0), 3)
        if usage.total > 0:
            usage_pct = round(100.0 * (usage.total - usage.free) / usage.total, 3)
    except (OSError, ValueError):
        pass
    try:
        stat = os.statvfs(str(path))
        if getattr(stat, "f_files", 0) and stat.f_files > 0:
            inode_usage_pct = round(100.0 * (stat.f_files - stat.f_ffree) / stat.f_files, 3)
    except (AttributeError, OSError, ValueError):
        inode_usage_pct = None
    return {
        "total_mb": total_mb,
        "free_mb": free_mb,
        "usage_pct": usage_pct,
        "inode_usage_pct": inode_usage_pct,
    }


def _log_sizes(root: Path) -> Dict[str, int]:
    sizes: Dict[str, int] = {}
    for pattern in LOG_GLOBS:
        try:
            matches = sorted(root.glob(pattern))
        except OSError:
            continue
        for match in matches:
            if len(sizes) >= MAX_REPORTED_LOGS:
                return sizes
            try:
                if match.is_file():
                    sizes[match.relative_to(root).as_posix()] = int(match.stat().st_size)
            except OSError:
                continue
    return sizes


def _optional_int_env(name: str) -> Optional[int]:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return None
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return None


def storage_and_quota_probes(repo_root: Optional[Path | str] = None) -> Dict[str, Any]:
    """Disk/inode/log-size/rate-limit/auth warning probes (read-only)."""
    root = Path(repo_root) if repo_root is not None else ROOT
    metrics = _disk_metrics(root if root.is_dir() else Path("."))
    log_sizes = _log_sizes(root) if root.is_dir() else {}
    state = _read_json(root / "state" / "relay_state.json")
    last_code = str(state.get("instabox_last_failure_code") or "").strip().lower()
    circuit_open = bool(state.get("instabox_circuit_open", False))

    storage_pressure = bool(
        (metrics["usage_pct"] is not None and metrics["usage_pct"] >= STORAGE_PRESSURE_DISK_PCT)
        or (metrics["free_mb"] is not None and metrics["free_mb"] < STORAGE_PRESSURE_FREE_MB)
        or (metrics["inode_usage_pct"] is not None and metrics["inode_usage_pct"] >= STORAGE_PRESSURE_DISK_PCT)
    )
    quota_backoff = bool(
        circuit_open and last_code in QUOTA_BACKOFF_CODES
    ) or str(os.environ.get("SASK_QUOTA_BACKOFF", "")).strip().lower() in ("1", "true", "yes", "on")

    github_remaining = _optional_int_env("SASK_GITHUB_RATE_REMAINING")
    instabox_remaining = _optional_int_env("SASK_INSTABOX_RATE_REMAINING")
    github_rate_warning = github_remaining is not None and github_remaining < 100
    instabox_rate_warning = instabox_remaining is not None and instabox_remaining < 10
    github_auth_warning = str(os.environ.get("SASK_GITHUB_AUTH_WARNING", "")).strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    ) or bool(state.get("github_auth_warning", False))
    instabox_auth_warning = last_code in AUTH_FAILURE_CODES or bool(
        state.get("instabox_auth_warning", False)
    )
    return {
        "version": 1,
        "schema_version": 1,
        "free_disk_mb": metrics["free_mb"],
        "total_disk_mb": metrics["total_mb"],
        "disk_usage_pct": metrics["usage_pct"],
        "inode_usage_pct": metrics["inode_usage_pct"],
        "log_sizes": log_sizes,
        "storage_pressure_warning": storage_pressure,
        "quota_backoff_warning": quota_backoff,
        "github_rate_limit_warning": bool(github_rate_warning),
        "instabox_rate_limit_warning": bool(instabox_rate_warning),
        "github_auth_warning": bool(github_auth_warning),
        "instabox_auth_warning": bool(instabox_auth_warning),
    }


def headroom_summary(repo_root: Optional[Path | str] = None) -> Dict[str, Any]:
    """Combined drift + storage/quota snapshot for telemetry hooks."""
    drift = check_solver_drift(repo_root)
    storage = storage_and_quota_probes(repo_root)
    return {
        "instabox_solver_env_status": drift["status"],
        "instabox_solver_env_ok": drift["ok"],
        "instabox_solver_env": {
            "status": drift["status"],
            "python": drift["python"],
            "python_pinned": drift["python_pinned"],
            "packages": drift["packages"],
            "missing": drift["missing"],
            "drifted": drift["drifted"],
            "optional_packages": drift.get("optional_packages", {}),
            "optional_missing": drift.get("optional_missing", []),
            "optional_drifted": drift.get("optional_drifted", []),
            "demand_triggered_installs": drift.get("demand_triggered_installs", {}),
            "user_site_paths": drift["user_site_paths"],
            "recovery_command": drift["recovery_command"],
        },
        "optional_packages": drift.get("optional_packages", {}),
        "optional_missing": drift.get("optional_missing", []),
        "optional_drifted": drift.get("optional_drifted", []),
        "demand_triggered_installs": drift.get("demand_triggered_installs", {}),
        **storage,
    }
