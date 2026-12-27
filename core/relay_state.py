"""Shared relay baton state for the GitHub Actions <-> InstaBox ping-pong loop.

The module stores one small JSON document at ``state/relay_state.json`` and
provides pure helpers plus a CLI. Both runners (``github_actions`` and
``instabox``) take turns by acquiring a lease on the baton. A stale or expired
lease can be taken over by a watchdog. InstaBox cooldown responses (HTTP 409
``machine_cooldown``) hand the baton back to GitHub Actions.

No secrets are written to the state file or printed. All output is redacted.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

SCHEMA_VERSION = 1
RUNNERS = ("github_actions", "instabox")
DEFAULT_STATE_RELATIVE = Path("state") / "relay_state.json"
DEFAULT_STATE_PATH = Path(__file__).resolve().parent.parent / DEFAULT_STATE_RELATIVE

# Shift caps (seconds). GitHub: 330 min job timeout, loop stops at 320 min.
GITHUB_SHIFT_SECONDS = 19800  # 5.5 h
GITHUB_LOOP_SECONDS = 19200  # 5 h 20 m, leaves margin to push and hand off
INSTABOX_SHIFT_SECONDS = 27000  # 7.5 h, under the 480 min free max-run
DEFAULT_LEASE_SECONDS = 900  # 15 min pickup / liveness lease
DEFAULT_COOLDOWN_SECONDS = 900

HISTORY_LIMIT = 20
CHECKPOINT_LIMIT = 50

# Hard circuit breaker for repeated InstaBox auth/wake failures.
CIRCUIT_BREAKER_THRESHOLD = 3
CIRCUIT_BACKOFF_BASE_SECONDS = 900  # 15 minutes
CIRCUIT_BACKOFF_MAX_SECONDS = 21600  # 6 hours
CIRCUIT_FAILURE_CODES = (
    "revoked_key",
    "not_logged_in",
    "suspended",
    "machine_cooldown",
    "wake_timeout",
    "probe_timeout",
    "probe_unavailable",
)

# Start-up gap detection for blackout/suspension recovery.
DEFAULT_RECOVERY_GAP_SECONDS = 1800  # 30 minutes

# Environment variables that must never leak into child processes.
SECRET_ENV_EXACT = frozenset(
    {
        "INSTABOX_API_KEY",
        "WATCHDOG_TOKEN",
        "GH_DISPATCH_TOKEN",
        "RELAY_PAT",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GIT_ASKPASS",
        "SSH_AUTH_SOCK",
    }
)
SECRET_ENV_PATTERN = re.compile(
    r"(?i)(token|api[_-]?key|apikey|secret|password|passwd|pwd|private[_-]?key|"
    r"credential|authorization|auth|cookie|ssh_key|vault_key|session)"
)

_SECRET_VALUE_PATTERNS = (
    re.compile(r"(?i)(gh[pousr]_[A-Za-z0-9_]{16,})"),
    re.compile(r"(?i)(github_pat_[A-Za-z0-9_]{16,})"),
    re.compile(r"(?i)(ibk_[A-Za-z0-9_\-]{8,})"),
    re.compile(r"(?i)(iboa_[A-Za-z0-9_\-]{8,})"),
    re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
        re.DOTALL,
    ),
    re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]{8,}"),
    re.compile(
        r"(?i)((?:token|api[_-]?key|secret|password|passwd|pwd|private[_-]?key)"
        r"\s*[=:]\s*)([^\s\"',;]+)"
    ),
)
_SECRET_KEY_PATTERN = re.compile(
    r"(?i)(^|[_-])(token|api[_-]?key|apikey|secret|password|passwd|pwd|"
    r"private[_-]?key|credential|authorization|ssh_key|vault_key)($|[_-])"
)
_SENSITIVE_KEYS = frozenset(
    {
        "token",
        "api_key",
        "apikey",
        "secret",
        "password",
        "passwd",
        "pwd",
        "private_key",
        "credential",
        "authorization",
        "ssh_key",
        "vault_key",
    }
)


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )


def parse_iso(value: Any) -> Optional[datetime]:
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
        return utc_now()
    if isinstance(now, datetime):
        return now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    if isinstance(now, (int, float)):
        return datetime.fromtimestamp(float(now), tz=timezone.utc)
    if isinstance(now, str):
        parsed = parse_iso(now)
        if parsed is not None:
            return parsed
    raise TypeError("now must be a datetime, epoch number, ISO string, or None")


# ---------------------------------------------------------------------------
# Redaction and environment scrubbing
# ---------------------------------------------------------------------------


def redact(text: Any, secrets: Optional[Iterable[str]] = None) -> str:
    """Replace explicit secret values and common credential patterns."""
    out = "" if text is None else str(text)
    values = [str(item) for item in (secrets or ()) if item]
    for value in sorted(set(values), key=len, reverse=True):
        if value:
            out = out.replace(value, "[REDACTED]")
    for pattern in _SECRET_VALUE_PATTERNS:
        if pattern.groups >= 2:
            out = pattern.sub(lambda m: f"{m.group(1)}[REDACTED]" if m.lastindex and m.lastindex >= 2 else "[REDACTED]", out)
        else:
            out = pattern.sub("[REDACTED]", out)
    return out


def _is_sensitive_key(key: str) -> bool:
    lowered = str(key).strip().lower()
    if lowered in _SENSITIVE_KEYS:
        return True
    return bool(_SECRET_KEY_PATTERN.search(lowered))


def redact_structure(value: Any, secrets: Optional[Iterable[str]] = None) -> Any:
    """Recursively redact a JSON-like structure."""
    secret_list = [str(item) for item in (secrets or ()) if item]
    if isinstance(value, dict):
        result: Dict[Any, Any] = {}
        for key, item in value.items():
            if _is_sensitive_key(str(key)):
                result[key] = "[REDACTED]"
            else:
                result[key] = redact_structure(item, secret_list)
        return result
    if isinstance(value, (list, tuple)):
        return [redact_structure(item, secret_list) for item in value]
    if isinstance(value, str):
        return redact(value, secret_list)
    return value


def sanitize_env(env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Return a copy of the environment without secret-like variables."""
    source = dict(os.environ if env is None else env)
    clean: Dict[str, str] = {}
    for key, value in source.items():
        name = str(key)
        if name in SECRET_ENV_EXACT:
            continue
        if SECRET_ENV_PATTERN.search(name):
            continue
        clean[name] = str(value)
    return clean


# ---------------------------------------------------------------------------
# State load / save / lock
# ---------------------------------------------------------------------------


def default_state(now: Optional[datetime] = None) -> Dict[str, Any]:
    stamp = to_iso(_resolve_now(now))
    return {
        "schema_version": SCHEMA_VERSION,
        "active_runner": None,
        "last_commit": "",
        "cycle_count": 0,
        "shift_started_at": None,
        "shift_ends_at": None,
        "lease_expires_at": None,
        "handoff_reason": "initial",
        "last_checkpoint_at": None,
        "telemetry_line_count": 0,
        "fence_line_count": 0,
        "updated_at": stamp,
        "cooldown_until": None,
        "last_cooldown_reason": None,
        "instabox_consecutive_failures": 0,
        "instabox_circuit_open": False,
        "instabox_retry_after": None,
        "instabox_circuit_backoff_seconds": 0,
        "instabox_last_failure_code": None,
        "instabox_last_failure_at": None,
        "last_recovery_gap_recorded_for": None,
        "history": [],
        "checkpoints": [],
    }


def _normalize_state(raw: Any) -> Dict[str, Any]:
    base = default_state()
    if isinstance(raw, dict):
        for key in base:
            if key in raw:
                base[key] = raw[key]
        for key, value in raw.items():
            if key not in base:
                base[key] = value
    if base.get("active_runner") not in (None, *RUNNERS):
        base["active_runner"] = None
    for key in ("history", "checkpoints"):
        if not isinstance(base.get(key), list):
            base[key] = []
    return base


def load_state(path: Optional[Path] = None) -> Dict[str, Any]:
    target = Path(path) if path is not None else DEFAULT_STATE_PATH
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default_state()
    return _normalize_state(raw)


def save_state(
    state: Dict[str, Any], path: Optional[Path] = None, now: Optional[datetime] = None
) -> Dict[str, Any]:
    target = Path(path) if path is not None else DEFAULT_STATE_PATH
    normalized = _normalize_state(state)
    normalized["updated_at"] = to_iso(_resolve_now(now))
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    payload = json.dumps(normalized, indent=2, sort_keys=True) + "\n"
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(tmp, target)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
    return normalized


@contextmanager
def state_lock(
    path: Optional[Path] = None, timeout: float = 15.0, stale_after: float = 60.0
):
    """Portable best-effort inter-process lock next to the state file."""
    target = Path(path) if path is not None else DEFAULT_STATE_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name(target.name + ".lock")
    deadline = time.time() + max(0.0, float(timeout))
    acquired = False
    fd: Optional[int] = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            acquired = True
            break
        except FileExistsError:
            try:
                age = time.time() - lock_path.stat().st_mtime
                if age > stale_after:
                    lock_path.unlink()
                    continue
            except OSError:
                pass
            if time.time() >= deadline:
                break
            time.sleep(0.05)
    try:
        yield acquired
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if acquired:
            try:
                lock_path.unlink()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Baton logic
# ---------------------------------------------------------------------------


def other_runner(runner: str) -> str:
    if runner == "github_actions":
        return "instabox"
    if runner == "instabox":
        return "github_actions"
    raise ValueError(f"unknown runner: {runner!r}")


def default_shift_seconds(runner: str) -> int:
    return GITHUB_SHIFT_SECONDS if runner == "github_actions" else INSTABOX_SHIFT_SECONDS


def cooldown_active(state: Dict[str, Any], now: Optional[Any] = None) -> bool:
    until = parse_iso(state.get("cooldown_until"))
    return until is not None and _resolve_now(now) < until


def lease_is_active(state: Dict[str, Any], now: Optional[Any] = None) -> bool:
    """True when a runner holds an unexpired lease and its shift has not ended."""
    moment = _resolve_now(now)
    runner = state.get("active_runner")
    if runner not in RUNNERS:
        return False
    lease_until = parse_iso(state.get("lease_expires_at"))
    if lease_until is None or moment >= lease_until:
        return False
    shift_end = parse_iso(state.get("shift_ends_at"))
    if shift_end is not None and moment >= shift_end:
        return False
    return True


def _append_history(
    state: Dict[str, Any], *, event: str, from_runner: Any, to_runner: Any, reason: str, now: datetime
) -> None:
    history = state.get("history")
    if not isinstance(history, list):
        history = []
    history.append(
        {
            "event": event,
            "from": from_runner,
            "to": to_runner,
            "reason": redact(reason),
            "at": to_iso(now),
        }
    )
    state["history"] = history[-HISTORY_LIMIT:]


def try_acquire(
    state: Dict[str, Any],
    runner: str,
    *,
    now: Optional[Any] = None,
    shift_seconds: Optional[int] = None,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    commit: Optional[str] = None,
    force: bool = False,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Try to take or renew the baton for ``runner``.

    Returns ``{"acquired": bool, "state": state, "reason": str, ...}``.
    """
    if runner not in RUNNERS:
        raise ValueError(f"unknown runner: {runner!r}")
    moment = _resolve_now(now)
    working = _normalize_state(json.loads(json.dumps(state)))
    shift = int(shift_seconds if shift_seconds is not None else default_shift_seconds(runner))
    lease = max(30, int(lease_seconds))

    # InstaBox cannot take a shift while its circuit breaker is open.
    if runner == "instabox" and circuit_open(working, moment) and not force:
        return {
            "acquired": False,
            "state": working,
            "reason": "instabox_circuit_open",
            "holder": "github_actions",
            "retry_after": working.get("instabox_retry_after"),
            "fallback": "github_actions",
        }

    # InstaBox cannot take a shift during a 409 machine_cooldown.
    if runner == "instabox" and cooldown_active(working, moment) and not force:
        return {
            "acquired": False,
            "state": working,
            "reason": "machine_cooldown",
            "holder": "github_actions",
            "cooldown_until": working.get("cooldown_until"),
            "fallback": "github_actions",
        }

    holder = working.get("active_runner")
    active = lease_is_active(working, moment)
    if active and holder != runner and not force:
        return {
            "acquired": False,
            "state": working,
            "reason": "lease_held",
            "holder": holder,
            "lease_expires_at": working.get("lease_expires_at"),
        }

    if active and holder == runner and not force:
        # Same runner renews its lease without resetting the shift clock.
        working["lease_expires_at"] = to_iso(moment + timedelta(seconds=lease))
        if commit:
            working["last_commit"] = str(commit)
        working["updated_at"] = to_iso(moment)
        return {
            "acquired": True,
            "state": working,
            "reason": "renewed",
            "holder": runner,
            "lease_expires_at": working["lease_expires_at"],
            "shift_ends_at": working.get("shift_ends_at"),
        }

    if active and holder == runner and force:
        acquired_reason = reason or "forced_renewal"
        working["shift_started_at"] = to_iso(moment)
        working["shift_ends_at"] = to_iso(moment + timedelta(seconds=shift))
        working["lease_expires_at"] = to_iso(moment + timedelta(seconds=lease))
        working["handoff_reason"] = acquired_reason
        _append_history(
            working,
            event="acquire",
            from_runner=runner,
            to_runner=runner,
            reason=acquired_reason,
            now=moment,
        )
    elif active and holder != runner and force:
        acquired_reason = reason or "forced_handoff"
        working["active_runner"] = runner
        working["shift_started_at"] = to_iso(moment)
        working["shift_ends_at"] = to_iso(moment + timedelta(seconds=shift))
        working["lease_expires_at"] = to_iso(moment + timedelta(seconds=lease))
        working["handoff_reason"] = acquired_reason
        _append_history(
            working,
            event="handoff",
            from_runner=holder,
            to_runner=runner,
            reason=acquired_reason,
            now=moment,
        )
    elif holder == runner and not active:
        acquired_reason = reason or ("lease_expired_renew" if working.get("lease_expires_at") else "initial")
        working["shift_started_at"] = to_iso(moment)
        working["shift_ends_at"] = to_iso(moment + timedelta(seconds=shift))
        working["lease_expires_at"] = to_iso(moment + timedelta(seconds=lease))
        working["handoff_reason"] = acquired_reason
        _append_history(
            working,
            event="acquire",
            from_runner=holder,
            to_runner=runner,
            reason=acquired_reason,
            now=moment,
        )
    else:
        # No active lease: initial acquisition or takeover from an expired holder.
        had_previous = holder in RUNNERS
        acquired_reason = reason or ("lease_expired_takeover" if had_previous else "initial")
        working["active_runner"] = runner
        working["shift_started_at"] = to_iso(moment)
        working["shift_ends_at"] = to_iso(moment + timedelta(seconds=shift))
        working["lease_expires_at"] = to_iso(moment + timedelta(seconds=lease))
        working["handoff_reason"] = acquired_reason
        _append_history(
            working,
            event="handoff" if had_previous else "acquire",
            from_runner=holder,
            to_runner=runner,
            reason=acquired_reason,
            now=moment,
        )

    if commit:
        working["last_commit"] = str(commit)
    working["updated_at"] = to_iso(moment)
    return {
        "acquired": True,
        "state": working,
        "reason": working["handoff_reason"],
        "holder": runner,
        "lease_expires_at": working["lease_expires_at"],
        "shift_ends_at": working["shift_ends_at"],
    }


def handoff(
    state: Dict[str, Any],
    to_runner: str,
    *,
    now: Optional[Any] = None,
    reason: str = "shift_complete",
    shift_seconds: Optional[int] = None,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    commit: Optional[str] = None,
) -> Dict[str, Any]:
    """Pass the baton to ``to_runner`` with a fresh pickup lease."""
    if to_runner not in RUNNERS:
        raise ValueError(f"unknown runner: {to_runner!r}")
    moment = _resolve_now(now)
    working = _normalize_state(json.loads(json.dumps(state)))
    previous = working.get("active_runner")
    shift = int(shift_seconds if shift_seconds is not None else default_shift_seconds(to_runner))
    working["active_runner"] = to_runner
    working["shift_started_at"] = to_iso(moment)
    working["shift_ends_at"] = to_iso(moment + timedelta(seconds=shift))
    working["lease_expires_at"] = to_iso(moment + timedelta(seconds=max(30, int(lease_seconds))))
    working["handoff_reason"] = redact(reason)
    if commit:
        working["last_commit"] = str(commit)
    _append_history(
        working,
        event="handoff",
        from_runner=previous,
        to_runner=to_runner,
        reason=reason,
        now=moment,
    )
    working["updated_at"] = to_iso(moment)
    return working


def checkpoint(
    state: Dict[str, Any],
    *,
    now: Optional[Any] = None,
    cycle_count: Optional[int] = None,
    commit: Optional[str] = None,
    telemetry_line_count: Optional[int] = None,
    fence_line_count: Optional[int] = None,
    lease_seconds: Optional[int] = None,
) -> Dict[str, Any]:
    """Record progress and optionally extend the active lease."""
    moment = _resolve_now(now)
    working = _normalize_state(json.loads(json.dumps(state)))
    if cycle_count is not None:
        working["cycle_count"] = max(0, int(cycle_count))
    if commit:
        working["last_commit"] = str(commit)
    if telemetry_line_count is not None:
        working["telemetry_line_count"] = max(0, int(telemetry_line_count))
    if fence_line_count is not None:
        working["fence_line_count"] = max(0, int(fence_line_count))
    if lease_seconds is not None and working.get("active_runner") in RUNNERS:
        candidate = moment + timedelta(seconds=max(30, int(lease_seconds)))
        shift_end = parse_iso(working.get("shift_ends_at"))
        if shift_end is not None and candidate > shift_end:
            candidate = shift_end
        current_lease = parse_iso(working.get("lease_expires_at"))
        if current_lease is None or candidate > current_lease:
            working["lease_expires_at"] = to_iso(candidate)
    working["last_checkpoint_at"] = to_iso(moment)
    checkpoints = working.get("checkpoints")
    if not isinstance(checkpoints, list):
        checkpoints = []
    checkpoints.append(
        {
            "at": to_iso(moment),
            "runner": working.get("active_runner"),
            "cycle_count": working.get("cycle_count", 0),
            "telemetry_line_count": working.get("telemetry_line_count", 0),
            "fence_line_count": working.get("fence_line_count", 0),
            "commit": working.get("last_commit", ""),
        }
    )
    working["checkpoints"] = checkpoints[-CHECKPOINT_LIMIT:]
    working["updated_at"] = to_iso(moment)
    return working


def circuit_backoff_seconds(failures: int, *, threshold: int = CIRCUIT_BREAKER_THRESHOLD) -> int:
    """Exponential backoff: 15m -> 30m -> 60m -> ... capped at 6h."""
    count = max(0, int(failures or 0))
    if count < int(threshold):
        return 0
    exponent = min(count - int(threshold), 10)
    return int(min(CIRCUIT_BACKOFF_MAX_SECONDS, CIRCUIT_BACKOFF_BASE_SECONDS * (2 ** exponent)))


def circuit_open(state: Dict[str, Any], now: Optional[Any] = None) -> bool:
    """True while the InstaBox circuit breaker is open and retry is in the future."""
    if not state.get("instabox_circuit_open"):
        return False
    retry_at = parse_iso(state.get("instabox_retry_after"))
    if retry_at is None:
        return False
    return _resolve_now(now) < retry_at


def classify_instabox_failure(probe: Optional[Dict[str, Any]]) -> str:
    """Map an InstaBox probe failure into a stable short failure code."""
    payload = probe if isinstance(probe, dict) else {}
    code = str(payload.get("code") or "").strip().lower()
    text = " ".join(
        str(payload.get(key) or "")
        for key in ("code", "text", "stderr", "stdout", "message", "error")
    ).lower()
    if "revoked_key" in text or "revoked key" in text or "key revoked" in text or "revoked_key" in code:
        return "revoked_key"
    if (
        "not_logged_in" in text
        or "not logged in" in text
        or "login required" in text
        or "unauthorized" in text
        or "invalid token" in text
    ):
        return "not_logged_in"
    if "suspended" in text or "machine suspended" in text:
        return "suspended"
    if detect_machine_cooldown(text) or "cooldown" in text or code == "machine_cooldown":
        return "machine_cooldown"
    if "timeout" in text or "timed out" in text or code in ("probe_timeout", "wake_timeout", "timeout"):
        return "wake_timeout"
    if code:
        return code
    if "unavailable" in text or "refused" in text or "unreachable" in text:
        return "probe_unavailable"
    return "probe_unavailable"


def record_instabox_failure(
    state: Dict[str, Any],
    *,
    now: Optional[Any] = None,
    failure_code: Optional[str] = None,
    probe: Optional[Dict[str, Any]] = None,
    threshold: int = CIRCUIT_BREAKER_THRESHOLD,
) -> Dict[str, Any]:
    """Count one consecutive InstaBox failure and open the circuit at threshold."""
    moment = _resolve_now(now)
    working = _normalize_state(json.loads(json.dumps(state)))
    code = failure_code or classify_instabox_failure(probe)
    failures = max(0, int(working.get("instabox_consecutive_failures", 0) or 0)) + 1
    working["instabox_consecutive_failures"] = failures
    working["instabox_last_failure_code"] = redact(code)
    working["instabox_last_failure_at"] = to_iso(moment)
    if failures >= int(threshold):
        backoff = circuit_backoff_seconds(failures, threshold=threshold)
        working["instabox_circuit_open"] = True
        working["instabox_circuit_backoff_seconds"] = backoff
        working["instabox_retry_after"] = to_iso(moment + timedelta(seconds=backoff))
    else:
        working["instabox_circuit_open"] = False
        working["instabox_retry_after"] = None
        working["instabox_circuit_backoff_seconds"] = 0
    working["updated_at"] = to_iso(moment)
    return working


def reset_instabox_circuit(state: Dict[str, Any], *, now: Optional[Any] = None) -> Dict[str, Any]:
    """Reset breaker counters after a successful InstaBox probe."""
    moment = _resolve_now(now)
    working = _normalize_state(json.loads(json.dumps(state)))
    working["instabox_consecutive_failures"] = 0
    working["instabox_circuit_open"] = False
    working["instabox_retry_after"] = None
    working["instabox_circuit_backoff_seconds"] = 0
    working["instabox_last_failure_code"] = None
    working["instabox_last_failure_at"] = None
    working["updated_at"] = to_iso(moment)
    return working


def recovery_gap_info(
    state: Dict[str, Any],
    *,
    now: Optional[Any] = None,
    threshold_seconds: float = DEFAULT_RECOVERY_GAP_SECONDS,
) -> Optional[Dict[str, Any]]:
    """Return gap details when the last heartbeat is older than the threshold."""
    moment = _resolve_now(now)
    reference = parse_iso(state.get("last_checkpoint_at")) or parse_iso(state.get("updated_at"))
    if reference is None:
        return None
    gap_seconds = int(round((moment - reference).total_seconds()))
    if gap_seconds <= float(threshold_seconds):
        return None
    checkpoints = state.get("checkpoints")
    last_checkpoint = None
    if isinstance(checkpoints, list) and checkpoints:
        candidate = checkpoints[-1]
        if isinstance(candidate, dict):
            last_checkpoint = dict(candidate)
    return {
        "recovery_gap_seconds": gap_seconds,
        "last_heartbeat_at": to_iso(reference),
        "threshold_seconds": int(threshold_seconds),
        "last_verified_checkpoint": last_checkpoint,
        "resume_cycle_count": int(state.get("cycle_count", 0) or 0),
    }


def detect_machine_cooldown(text: Any) -> bool:
    lowered = str(text or "").lower()
    if "machine_cooldown" in lowered:
        return True
    return "409" in lowered and "cooldown" in lowered


def parse_retry_after_seconds(text: Any) -> Optional[int]:
    raw = str(text or "")
    match = re.search(r"(?i)retryAfterSeconds\"?\s*[:=]\s*(\d+)", raw)
    if not match:
        match = re.search(r"(?i)retry[-_\s]?after\"?\s*[:=]\s*(\d+)", raw)
    if match:
        try:
            return max(1, int(match.group(1)))
        except ValueError:
            return None
    return None


def apply_cooldown(
    state: Dict[str, Any],
    *,
    now: Optional[Any] = None,
    retry_after_seconds: Optional[int] = None,
    reason: str = "machine_cooldown",
    commit: Optional[str] = None,
    handoff_lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> Dict[str, Any]:
    """Record InstaBox cooldown and hand the baton to GitHub Actions if needed."""
    moment = _resolve_now(now)
    working = _normalize_state(json.loads(json.dumps(state)))
    retry = int(retry_after_seconds or DEFAULT_COOLDOWN_SECONDS)
    retry = max(30, retry)
    working["cooldown_until"] = to_iso(moment + timedelta(seconds=retry))
    working["last_cooldown_reason"] = redact(reason)
    working["cooldown_seconds"] = retry
    if working.get("active_runner") == "instabox":
        working = handoff(
            working,
            "github_actions",
            now=moment,
            reason=f"instabox_machine_cooldown: {reason}",
            shift_seconds=GITHUB_SHIFT_SECONDS,
            lease_seconds=handoff_lease_seconds,
            commit=commit,
        )
        working["cooldown_until"] = to_iso(moment + timedelta(seconds=retry))
        working["last_cooldown_reason"] = redact(reason)
        working["cooldown_seconds"] = retry
    else:
        _append_history(
            working,
            event="cooldown",
            from_runner="instabox",
            to_runner=working.get("active_runner"),
            reason=reason,
            now=moment,
        )
    if commit:
        working["last_commit"] = str(commit)
    working["updated_at"] = to_iso(moment)
    return working


def watchdog_decide(
    state: Dict[str, Any],
    *,
    now: Optional[Any] = None,
    instabox_probe: Optional[Callable[[], Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Decide what the watchdog should do with an expired or stale lease.

    ``instabox_probe`` returns a dict such as ``{"ok": True}`` or
    ``{"ok": False, "code": "machine_cooldown", "retry_after_seconds": 900}``.
    Returns ``(new_state, decision)``. Never raises for cooldown responses.
    Repeated InstaBox failures trip a circuit breaker and skip further probes
    until the exponential backoff expires.
    """
    moment = _resolve_now(now)
    working = _normalize_state(json.loads(json.dumps(state)))
    if lease_is_active(working, moment):
        return working, {
            "action": "noop",
            "reason": "lease_active",
            "holder": working.get("active_runner"),
            "lease_expires_at": working.get("lease_expires_at"),
        }

    previous = working.get("active_runner")
    stale_reason = "lease_expired_takeover" if previous in RUNNERS else "initial_takeover"

    # Circuit breaker open: stay on GitHub Actions fallback and skip probing.
    if circuit_open(working, moment):
        if previous != "github_actions":
            working = handoff(
                working,
                "github_actions",
                now=moment,
                reason="instabox_circuit_open",
                shift_seconds=GITHUB_SHIFT_SECONDS,
                lease_seconds=DEFAULT_LEASE_SECONDS,
            )
        return working, {
            "action": "dispatch_github",
            "reason": "instabox_circuit_open",
            "from": previous,
            "to": "github_actions",
            "probe_skipped": True,
            "instabox_circuit_open": True,
            "instabox_retry_after": working.get("instabox_retry_after"),
            "instabox_consecutive_failures": int(
                working.get("instabox_consecutive_failures", 0) or 0
            ),
            "instabox_last_failure_code": working.get("instabox_last_failure_code"),
            "lease_expires_at": working.get("lease_expires_at"),
        }

    probe: Dict[str, Any]
    if instabox_probe is None:
        probe = {"ok": False, "code": "not_configured"}
    else:
        try:
            result = instabox_probe()
            probe = result if isinstance(result, dict) else {"ok": bool(result)}
        except Exception as exc:  # pragma: no cover - defensive path
            probe = {"ok": False, "code": "probe_error", "text": redact(str(exc))}

    probe_text = " ".join(
        str(probe.get(key, "")) for key in ("code", "text", "stderr", "stdout", "message")
    )
    if probe.get("ok") and not cooldown_active(working, moment):
        target = "instabox"
        working = reset_instabox_circuit(working, now=moment)
        working = handoff(
            working,
            target,
            now=moment,
            reason=stale_reason,
            shift_seconds=INSTABOX_SHIFT_SECONDS,
            lease_seconds=DEFAULT_LEASE_SECONDS,
        )
        return working, {
            "action": "run_instabox",
            "reason": stale_reason,
            "from": previous,
            "to": target,
            "lease_expires_at": working.get("lease_expires_at"),
            "instabox_circuit_open": False,
            "instabox_consecutive_failures": 0,
            "instabox_retry_after": None,
        }

    failure_code = classify_instabox_failure(probe)
    if detect_machine_cooldown(probe_text) or str(probe.get("code", "")) == "machine_cooldown":
        failure_code = "machine_cooldown"
        retry = probe.get("retry_after_seconds")
        if not retry:
            retry = parse_retry_after_seconds(probe_text) or DEFAULT_COOLDOWN_SECONDS
        working = record_instabox_failure(
            working, now=moment, failure_code=failure_code, probe=probe
        )
        working = handoff(
            working,
            "instabox",
            now=moment,
            reason="instabox_cooldown_observed",
            shift_seconds=INSTABOX_SHIFT_SECONDS,
            lease_seconds=1,
        )
        working = apply_cooldown(
            working,
            now=moment,
            retry_after_seconds=int(retry),
            reason="machine_cooldown",
            handoff_lease_seconds=DEFAULT_LEASE_SECONDS,
        )
        return working, {
            "action": "dispatch_github",
            "reason": "instabox_machine_cooldown",
            "from": previous,
            "to": "github_actions",
            "retry_after_seconds": int(retry),
            "cooldown_until": working.get("cooldown_until"),
            "instabox_circuit_open": bool(working.get("instabox_circuit_open")),
            "instabox_retry_after": working.get("instabox_retry_after"),
            "instabox_consecutive_failures": int(
                working.get("instabox_consecutive_failures", 0) or 0
            ),
            "failure_code": failure_code,
        }

    working = record_instabox_failure(
        working, now=moment, failure_code=failure_code, probe=probe
    )
    circuit_tripped = bool(working.get("instabox_circuit_open"))
    reason = "instabox_circuit_open" if circuit_tripped else "instabox_unavailable"
    working = handoff(
        working,
        "github_actions",
        now=moment,
        reason=reason,
        shift_seconds=GITHUB_SHIFT_SECONDS,
        lease_seconds=DEFAULT_LEASE_SECONDS,
    )
    return working, {
        "action": "dispatch_github",
        "reason": reason,
        "from": previous,
        "to": "github_actions",
        "probe_code": str(probe.get("code", "unavailable")),
        "failure_code": failure_code,
        "instabox_circuit_open": circuit_tripped,
        "instabox_consecutive_failures": int(
            working.get("instabox_consecutive_failures", 0) or 0
        ),
        "instabox_retry_after": working.get("instabox_retry_after"),
        "instabox_circuit_backoff_seconds": int(
            working.get("instabox_circuit_backoff_seconds", 0) or 0
        ),
        "lease_expires_at": working.get("lease_expires_at"),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _add_state_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--state",
        default=str(DEFAULT_STATE_PATH),
        help="path to relay_state.json (default: state/relay_state.json)",
    )


def _mutate_with_lock(path: Path, mutator: Callable[[Dict[str, Any]], Tuple[Dict[str, Any], Any]]):
    with state_lock(path) as acquired:
        if not acquired:
            return None, {"error": "state lock timeout"}
        state = load_state(path)
        new_state, payload = mutator(state)
        save_state(new_state, path)
        return new_state, payload


def _print(payload: Any) -> None:
    print(json.dumps(redact_structure(payload), indent=2, sort_keys=True))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="SASK relay baton state tools")
    sub = parser.add_subparsers(dest="command", required=True)

    status = sub.add_parser("status", help="show relay state (redacted)")
    _add_state_arg(status)

    acquire = sub.add_parser("acquire", help="try to acquire the baton")
    _add_state_arg(acquire)
    acquire.add_argument("--runner", required=True, choices=RUNNERS)
    acquire.add_argument("--shift-seconds", type=int, default=None)
    acquire.add_argument("--lease-seconds", type=int, default=DEFAULT_LEASE_SECONDS)
    acquire.add_argument("--commit", default=None)
    acquire.add_argument("--force", action="store_true")
    acquire.add_argument("--reason", default=None)

    hand = sub.add_parser("handoff", help="hand the baton to the other runner")
    _add_state_arg(hand)
    hand.add_argument("--to", required=True, choices=RUNNERS)
    hand.add_argument("--reason", default="shift_complete")
    hand.add_argument("--shift-seconds", type=int, default=None)
    hand.add_argument("--lease-seconds", type=int, default=DEFAULT_LEASE_SECONDS)
    hand.add_argument("--commit", default=None)

    cp = sub.add_parser("checkpoint", help="record a progress checkpoint")
    _add_state_arg(cp)
    cp.add_argument("--cycle-count", type=int, default=None)
    cp.add_argument("--commit", default=None)
    cp.add_argument("--telemetry-lines", type=int, default=None)
    cp.add_argument("--fence-lines", type=int, default=None)
    cp.add_argument("--lease-seconds", type=int, default=None)

    cool = sub.add_parser("cooldown", help="record InstaBox 409 machine_cooldown")
    _add_state_arg(cool)
    cool.add_argument("--reason", default="machine_cooldown")
    cool.add_argument("--retry-after-seconds", type=int, default=None)
    cool.add_argument("--commit", default=None)

    wd = sub.add_parser("watchdog", help="reassign an expired lease")
    _add_state_arg(wd)
    wd.add_argument("--probe-ok", action="store_true", help="treat InstaBox as available")
    wd.add_argument("--probe-cooldown", type=int, default=None, metavar="SECONDS")
    wd.add_argument("--probe-unavailable", action="store_true")
    wd.add_argument("--commit", default=None)
    wd.add_argument("--github-output", default=None)

    return parser


def main(argv: Optional[Iterable[str]] = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    path = Path(args.state)

    if args.command == "status":
        state = load_state(path)
        _print(
            {
                "state_path": str(path),
                "state": redact_structure(state),
                "lease_active": lease_is_active(state),
                "cooldown_active": cooldown_active(state),
            }
        )
        return 0

    if args.command == "acquire":
        def mutate(state: Dict[str, Any]):
            result = try_acquire(
                state,
                args.runner,
                shift_seconds=args.shift_seconds,
                lease_seconds=args.lease_seconds,
                commit=args.commit,
                force=args.force,
                reason=args.reason,
            )
            return result["state"], result

        _, result = _mutate_with_lock(path, mutate)
        _print(result)
        if result.get("acquired"):
            return 0
        if result.get("reason") == "machine_cooldown":
            return 4
        return 3

    if args.command == "handoff":
        def mutate(state: Dict[str, Any]):
            new_state = handoff(
                state,
                args.to,
                reason=args.reason,
                shift_seconds=args.shift_seconds,
                lease_seconds=args.lease_seconds,
                commit=args.commit,
            )
            return new_state, {"ok": True, "state": new_state}

        _, result = _mutate_with_lock(path, mutate)
        _print(result)
        return 0

    if args.command == "checkpoint":
        def mutate(state: Dict[str, Any]):
            new_state = checkpoint(
                state,
                cycle_count=args.cycle_count,
                commit=args.commit,
                telemetry_line_count=args.telemetry_lines,
                fence_line_count=args.fence_lines,
                lease_seconds=args.lease_seconds,
            )
            return new_state, {"ok": True, "state": new_state}

        _, result = _mutate_with_lock(path, mutate)
        _print(result)
        return 0

    if args.command == "cooldown":
        def mutate(state: Dict[str, Any]):
            new_state = apply_cooldown(
                state,
                retry_after_seconds=args.retry_after_seconds,
                reason=args.reason,
                commit=args.commit,
            )
            return new_state, {"ok": True, "state": new_state}

        _, result = _mutate_with_lock(path, mutate)
        _print(result)
        return 0

    if args.command == "watchdog":
        probe_result: Dict[str, Any]
        if args.probe_cooldown is not None:
            probe_result = {
                "ok": False,
                "code": "machine_cooldown",
                "retry_after_seconds": int(args.probe_cooldown),
            }
        elif args.probe_ok:
            probe_result = {"ok": True}
        else:
            probe_result = {"ok": False, "code": "not_configured"}

        def mutate(state: Dict[str, Any]):
            if args.commit:
                state = dict(state)
                state["last_commit"] = str(args.commit)
            new_state, decision = watchdog_decide(
                state, instabox_probe=lambda: probe_result
            )
            return new_state, {"ok": True, "decision": decision, "state": new_state}

        _, result = _mutate_with_lock(path, mutate)
        _print(result)
        out_file = args.github_output or os.environ.get("GITHUB_OUTPUT")
        if out_file:
            decision = result.get("decision", {})
            try:
                with open(out_file, "a", encoding="utf-8") as handle:
                    handle.write(f"action={decision.get('action', 'noop')}\n")
                    handle.write(f"reason={decision.get('reason', '')}\n")
            except OSError:
                pass
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
