"""Base contract for the self-hardening security adapters.

Security adapters wrap external tools (Decepticon, Shannon, Strix) behind a
strict scope/Rules-of-Engagement (RoE) gate.  They are a *gated* layer: they
never bypass ``verify.py`` or the ``No-Test-Tampering & Oracle Guard`` and
always return normalized, secret-redacted records.
"""

from __future__ import annotations

import fnmatch
import hashlib
import ipaddress
import json
import os
import re
import shutil
import subprocess
import time
import urllib.parse
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from engines.compute.base import sanitize_env

__all__ = [
    "SecurityAdapter",
    "SecurityResult",
    "STATUS_SUCCESS",
    "STATUS_FAIL",
    "STATUS_SKIPPED",
    "STATUS_REJECTED",
    "STATUS_TIMEOUT",
    "SEVERITIES",
    "REACHABILITY",
    "redact_secrets",
    "redact_text",
    "sanitized_env",
    "validate_scope",
    "normalize_severity",
    "normalize_reachability",
    "make_finding",
    "make_patch",
]

STATUS_SUCCESS = "success"
STATUS_FAIL = "fail"
STATUS_SKIPPED = "skipped_unavailable"
STATUS_REJECTED = "scope_rejected"
STATUS_TIMEOUT = "timeout"
STATUS_ERROR = "error"

SEVERITIES: Tuple[str, ...] = ("critical", "high", "medium", "low", "info")
REACHABILITY: Tuple[str, ...] = ("reachable", "likely", "unreachable", "unknown")

_SECRET_KEY_TOKENS = frozenset(
    {
        "KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "PWD", "CREDENTIAL",
        "CREDENTIALS", "AUTH", "AUTHORIZATION", "COOKIE", "COOKIES", "SESSION",
        "PRIVATE", "CERT", "CERTIFICATE", "PASSPHRASE", "SIGNATURE",
    }
)
_SECRET_KEY_COMPACT = (
    "API_KEY", "ACCESS_KEY", "SECRET_KEY", "CLIENT_SECRET", "PRIVATE_KEY",
    "BEARER", "DSN",
)
_URL_CREDENTIALS = re.compile(r"://[^/\s:@]+:[^/\s@]+@")
_SECRET_VALUE_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----", re.S), "[REDACTED]"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-+/=]{8,}"), r"\1[REDACTED]"),
    (re.compile(r"(?i)((?:api[_-]?key|token|secret|password|passwd|authorization)\s*[:=]\s*)(?!\[REDACTED\])(?!bearer\s+\[REDACTED\])[^\s,;\"']+"), r"\1[REDACTED]"),
    (re.compile(r"\b(?:sk|pk|ghp|gho|ghu|ghs|ghr|AKIA|ASIA|xox[baprs])[-_]?[A-Za-z0-9_\-]{8,}\b"), "[REDACTED]"),
    (re.compile(r"://[^/\s:@]+:[^/\s@]+@"), "://[REDACTED]@"),
)
_UNSAFE_TARGET_CHARS = re.compile(r"[;|&$`<>(){}\r\n\"']")
_BLOCKED_TARGETS = frozenset(
    {
        "169.254.169.254",
        "metadata.google.internal",
        "metadata",
        "fd00:ec2::254",
    }
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_secret_key(key: Any) -> bool:
    upper = str(key).upper()
    tokens = [tok for tok in re.split(r"[^A-Za-z0-9]+", upper) if tok]
    if any(tok in _SECRET_KEY_TOKENS for tok in tokens):
        return True
    compact = "_".join(tokens)
    return any(needle in compact for needle in _SECRET_KEY_COMPACT)


def redact_text(text: Any, replacement: str = "[REDACTED]") -> Any:
    """Redact secret-looking substrings from a string."""
    if not isinstance(text, str):
        return text
    value = text
    for pattern, repl in _SECRET_VALUE_PATTERNS:
        value = pattern.sub(repl, value)
    if replacement != "[REDACTED]" and value == text:
        return value
    return value


def redact_secrets(value: Any, *, replacement: str = "[REDACTED]", _depth: int = 0) -> Any:
    """Return a deep copy of *value* with secret keys and secret tokens redacted."""
    if _depth > 12:
        return "[TRUNCATED]"
    if isinstance(value, Mapping):
        clean: Dict[str, Any] = {}
        for raw_key, raw_val in value.items():
            key = str(raw_key)
            if _is_secret_key(key):
                clean[key] = replacement
            else:
                clean[key] = redact_secrets(raw_val, replacement=replacement, _depth=_depth + 1)
        return clean
    if isinstance(value, list):
        return [redact_secrets(item, replacement=replacement, _depth=_depth + 1) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_secrets(item, replacement=replacement, _depth=_depth + 1) for item in value)
    if isinstance(value, set):
        return sorted(
            str(redact_secrets(item, replacement=replacement, _depth=_depth + 1)) for item in value
        )
    if isinstance(value, str):
        redacted = redact_text(value, replacement=replacement)
        if replacement != "[REDACTED]" and redacted == value and _URL_CREDENTIALS.search(value):
            redacted = _URL_CREDENTIALS.sub("://[REDACTED]@", value)
        return redacted
    return value


def sanitized_env(extra: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Sanitized deterministic subprocess environment (no secret variables)."""
    env = sanitize_env()
    env.update(
        {
            "PYTHONHASHSEED": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
            "TZ": "UTC",
            "LC_ALL": "C",
            "SASK_DETERMINISTIC": "1",
        }
    )
    for key, value in (extra or {}).items():
        if not _is_secret_key(key):
            env[str(key)] = str(value)
    return sanitize_env(env)


class SecurityResult(dict):
    """Result of one scoped security adapter or pipeline run."""

    DEFAULTS: Dict[str, Any] = {
        "ok": False,
        "adapter": "",
        "role": "",
        "status": "unknown",
        "skipped": False,
        "reason": "",
        "error": None,
        "target": None,
        "scope": {},
        "findings": [],
        "patches": [],
        "verified_patches": [],
        "unpatched": [],
        "fenced": [],
        "outputs": {},
        "provenance": {},
        "redacted": True,
        "dry_run": False,
    }

    def __init__(self, **kwargs: Any) -> None:
        super().__init__()
        self.update(self.DEFAULTS)
        self.update(kwargs)

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value

    def to_dict(self) -> Dict[str, Any]:
        return dict(self)


# ---------------------------------------------------------------------------
# Scope / Rules-of-Engagement validation
# ---------------------------------------------------------------------------

def _scope_mapping(scope: Any) -> Dict[str, Any]:
    if isinstance(scope, Mapping):
        return dict(scope)
    if isinstance(scope, str):
        return {"targets": [scope]}
    if isinstance(scope, (list, tuple, set)):
        return {"targets": [str(item) for item in scope]}
    return {}


def _normalize_target_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        items = [str(value)]
    out: List[str] = []
    for item in items:
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
    return out


def _target_candidates(target: str) -> List[str]:
    text = str(target).strip()
    candidates = [text.lower()]
    try:
        parsed = urllib.parse.urlparse(text)
        # Host extraction applies only to network schemes.  Opaque schemes
        # such as sandbox:// and local:// match on the full reference.
        if parsed.scheme in {"http", "https", "ws", "wss", "ssh", "tcp", "udp", "ftp"}:
            if parsed.hostname:
                host = parsed.hostname.lower()
                candidates.append(host)
                candidates.append(f"{host}:{parsed.port}" if parsed.port else host)
    except Exception:
        pass
    return candidates


def _target_matches(target: str, allowed: Sequence[str]) -> bool:
    candidates = _target_candidates(target)
    try:
        target_ip = ipaddress.ip_address(candidates[0])
    except ValueError:
        target_ip = None
    for raw_allowed in allowed:
        allowed_text = str(raw_allowed or "").strip().lower()
        if not allowed_text:
            continue
        if any(fnmatch.fnmatchcase(cand, allowed_text) for cand in candidates):
            return True
        if target_ip is not None:
            try:
                if "/" in allowed_text and target_ip in ipaddress.ip_network(allowed_text, strict=False):
                    return True
                if target_ip == ipaddress.ip_address(allowed_text):
                    return True
            except ValueError:
                pass
        allowed_candidates = _target_candidates(allowed_text)
        if any(a == c for a in allowed_candidates for c in candidates):
            return True
    return False


def validate_scope(
    scope: Any,
    allowed_targets: Optional[Sequence[str]] = None,
    *,
    require_allowlist: bool = True,
    require_isolation: bool = False,
    repo_root: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Validate target scope and Rules of Engagement before execution."""
    data = _scope_mapping(scope)
    violations: List[str] = []
    targets = _normalize_target_list(
        data.get("targets", data.get("target", data.get("paths", data.get("path"))))
    )
    if not targets:
        violations.append("missing_target_scope")

    allow = _normalize_target_list(allowed_targets)
    allow.extend(_normalize_target_list(data.get("allowed_targets")))
    allow.extend(_normalize_target_list(data.get("scope_allowlist")))
    # Preserve order and deduplicate.
    seen: set[str] = set()
    allowlist = [item for item in allow if not (item in seen or seen.add(item))]

    if require_allowlist and not allowlist:
        violations.append("no_target_allowlist")

    for target in targets:
        if _UNSAFE_TARGET_CHARS.search(target):
            violations.append(f"unsafe_target_reference:{target}")
            continue
        candidates = _target_candidates(target)
        if any(cand in _BLOCKED_TARGETS for cand in candidates):
            violations.append(f"blocked_metadata_target:{target}")
            continue
        if allowlist and not _target_matches(target, allowlist):
            violations.append(f"target_out_of_scope:{target}")
            continue
        if not allowlist and repo_root is not None and require_allowlist is False:
            # Local-only adapters may scan inside the repository without an
            # explicit allowlist, but never outside it.
            try:
                root = Path(repo_root).resolve()
                candidate_path = Path(target).resolve()
                candidate_path.relative_to(root)
            except Exception:
                violations.append(f"target_outside_repo:{target}")

    if require_isolation:
        for key in ("network_isolation", "isolated", "sandbox", "container"):
            if key in data and data.get(key) is False:
                violations.append(f"isolation_required:{key}=false")
        roe = data.get("rules_of_engagement")
        if isinstance(roe, Mapping):
            if roe.get("network_isolation") is False or roe.get("container") is False:
                violations.append("isolation_required:roe")
            if roe.get("allow_destructive") or roe.get("destructive"):
                violations.append("destructive_actions_not_allowed")

    return {
        "ok": not violations,
        "reason": "scope_valid" if not violations else "scope_rejected",
        "violations": violations,
        "targets": targets,
        "allowed_targets": allowlist,
    }


# ---------------------------------------------------------------------------
# Finding / patch normalization
# ---------------------------------------------------------------------------

def normalize_severity(value: Any) -> str:
    text = str(value or "").strip().lower()
    mapping = {
        "crit": "critical", "critical": "critical", "sev0": "critical", "p0": "critical",
        "high": "high", "sev1": "high", "p1": "high", "major": "high",
        "medium": "medium", "med": "medium", "moderate": "medium", "sev2": "medium", "p2": "medium",
        "low": "low", "minor": "low", "sev3": "low", "p3": "low",
        "info": "info", "informational": "info", "none": "info", "sev4": "info", "p4": "info",
    }
    if text in mapping:
        return mapping[text]
    for name in SEVERITIES:
        if name in text:
            return name
    return "unknown"


def normalize_reachability(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return "unknown"
    if "unreach" in text or text in ("no", "false", "dead"):
        return "unreachable"
    if "reach" in text or text in ("yes", "true", "confirmed", "exposed"):
        return "reachable"
    if "likely" in text or "probable" in text or "suspected" in text:
        return "likely"
    return "unknown"


def _stable_id(prefix: str, payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return f"{prefix}_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]}"


def make_finding(
    adapter: str,
    *,
    title: str = "",
    severity: Any = "medium",
    kind: str = "",
    target: str = "",
    location: str = "",
    reachability: Any = "unknown",
    cwe: str = "",
    evidence: Any = "",
    reproducible: Optional[bool] = None,
    status: str = "open",
    finding_id: Optional[str] = None,
    metadata: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    finding = {
        "finding_id": finding_id or _stable_id(
            "sec", {"adapter": adapter, "title": title, "target": target, "location": location, "cwe": cwe}
        ),
        "adapter": str(adapter or ""),
        "kind": str(kind or "vulnerability"),
        "title": str(title or "unnamed finding"),
        "severity": normalize_severity(severity),
        "reachability": normalize_reachability(reachability),
        "target": str(target or ""),
        "location": str(location or ""),
        "cwe": str(cwe or ""),
        "evidence": redact_secrets(evidence),
        "reproducible": reproducible if isinstance(reproducible, bool) else None,
        "status": str(status or "open"),
        "metadata": redact_secrets(dict(metadata or {})),
    }
    return finding


def make_patch(
    adapter: str,
    *,
    finding_id: str = "",
    target: str = "",
    path: str = "",
    diff: str = "",
    description: str = "",
    status: str = "proposed",
    verification: Optional[Mapping[str, Any]] = None,
    patch_id: Optional[str] = None,
    metadata: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    patch = {
        "patch_id": patch_id or _stable_id(
            "patch", {"adapter": adapter, "finding_id": finding_id, "target": target, "path": path, "diff": diff}
        ),
        "adapter": str(adapter or ""),
        "finding_id": str(finding_id or ""),
        "target": str(target or ""),
        "path": str(path or ""),
        "diff": redact_secrets(str(diff or "")),
        "description": str(description or ""),
        "status": str(status or "proposed"),
        "verification": redact_secrets(dict(verification or {})) if verification else None,
        "metadata": redact_secrets(dict(metadata or {})),
    }
    return patch


# ---------------------------------------------------------------------------
# Adapter contract
# ---------------------------------------------------------------------------

class SecurityAdapter(ABC):
    """Common adapter contract for Decepticon / Shannon / Strix."""

    name: str = "base"
    role: str = "security"
    description: str = ""
    binary_names: Tuple[str, ...] = ()
    capabilities: Tuple[str, ...] = ()
    requires_allowlist: bool = False
    requires_isolation: bool = False

    def __init__(
        self,
        *,
        binary: Optional[str] = None,
        runner: Optional[Any] = None,
        allowed_targets: Optional[Sequence[str]] = None,
        timeout_s: float = 30.0,
        provisioner: Any = None,
        repo_root: Optional[Path | str] = None,
        telemetry_path: Optional[Path | str] = None,
        telemetry: bool = True,
        dry_run: bool = False,
        environ: Optional[Mapping[str, str]] = None,
    ) -> None:
        self.binary = binary
        self.runner = runner
        self.allowed_targets = _normalize_target_list(allowed_targets)
        self.timeout_s = max(0.1, float(timeout_s))
        self.provisioner = provisioner
        self.repo_root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[2]
        self.telemetry_path = (
            Path(telemetry_path) if telemetry_path is not None
            else self.repo_root / "cycle_telemetry.jsonl"
        )
        self.telemetry_enabled = bool(telemetry)
        self.dry_run = bool(dry_run)
        self.environ = dict(environ) if environ is not None else dict(os.environ)

    # -- availability -----------------------------------------------------

    def _env_binary_var(self) -> str:
        return f"{self.name.upper()}_BIN"

    def resolved_binary(self) -> Optional[str]:
        if self.binary:
            return self.binary
        env_value = self.environ.get(self._env_binary_var())
        if env_value:
            return env_value
        for name in self.binary_names:
            found = shutil.which(name, path=self.environ.get("PATH"))
            if found:
                return found
        return None

    def is_available(self) -> bool:
        if self.runner is not None:
            return True
        return bool(self.resolved_binary())

    def availability_reason(self) -> str:
        if self.is_available():
            return "available"
        return f"missing_binary:{self.dependency_name()}"

    def dependency_name(self) -> str:
        return self.binary_names[0] if self.binary_names else self.name

    def describe(self) -> Dict[str, Any]:
        available = bool(self.is_available())
        return {
            "name": self.name,
            "role": self.role,
            "available": available,
            "status": "available" if available else STATUS_SKIPPED,
            "binary": self.resolved_binary(),
            "required_binaries": list(self.binary_names),
            "capabilities": list(self.capabilities),
            "description": self.description,
            "availability_reason": self.availability_reason() if not available else "available",
            "requires_allowlist": bool(self.requires_allowlist),
            "requires_isolation": bool(self.requires_isolation),
        }

    # -- telemetry / provisioning ----------------------------------------

    def log_event(self, record_type: str, payload: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        event: Dict[str, Any] = {"record_type": record_type, "ts": utc_now()}
        event.update(redact_secrets(dict(payload or {})))
        event["redacted"] = True
        if self.dry_run or not self.telemetry_enabled:
            return event
        try:
            self.telemetry_path.parent.mkdir(parents=True, exist_ok=True)
            with self.telemetry_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
        except OSError:
            return None
        return event

    def route_missing_dependency(self) -> Optional[Dict[str, Any]]:
        if self.provisioner is None:
            return None
        dependency = self.dependency_name()
        try:
            if hasattr(self.provisioner, "route_dependency"):
                route = self.provisioner.route_dependency(
                    dependency,
                    source=f"security:{self.name}",
                    reason="missing_security_binary",
                    dry_run=self.dry_run,
                )
            elif hasattr(self.provisioner, "provision"):
                route = self.provisioner.provision(dependency, dry_run=self.dry_run)
            else:
                return None
            route = redact_secrets(dict(route or {}))
            self.log_event(
                "security_dependency_routed",
                {
                    "adapter": self.name,
                    "dependency": dependency,
                    "tier": route.get("tier"),
                    "queue": route.get("queue"),
                    "status": route.get("status"),
                    "action": route.get("action"),
                    "reason": route.get("reason"),
                    "path": route.get("path"),
                },
            )
            return route
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "dependency": dependency, "error": f"{type(exc).__name__}: {exc}"}

    # -- scope gate -------------------------------------------------------

    def validate_scope(self, scope: Any) -> Dict[str, Any]:
        return validate_scope(
            scope,
            self.allowed_targets,
            require_allowlist=self.requires_allowlist,
            require_isolation=self.requires_isolation,
            repo_root=self.repo_root,
        )

    # -- public entrypoint ------------------------------------------------

    def run_scoped(self, scope: Any, **kwargs: Any) -> SecurityResult:
        """Validate scope, then execute (or degrade cleanly when unavailable)."""
        validation = self.validate_scope(scope)
        data = _scope_mapping(scope)
        if not validation["ok"]:
            result = SecurityResult(
                ok=False,
                adapter=self.name,
                role=self.role,
                status=STATUS_REJECTED,
                reason="scope_rejected",
                target=(validation.get("targets") or [None])[0],
                scope=redact_secrets(data),
                outputs={"violations": validation["violations"], "allowed_targets": validation["allowed_targets"]},
                provenance={"adapter": self.name, "role": self.role, "action": "rejected", "scope": redact_secrets(data)},
                dry_run=self.dry_run,
            )
            self.log_event(
                "security_scope_rejected",
                {
                    "adapter": self.name,
                    "role": self.role,
                    "targets": validation.get("targets"),
                    "violations": validation["violations"],
                    "dry_run": self.dry_run,
                },
            )
            return result

        if not self.is_available():
            route = self.route_missing_dependency()
            result = SecurityResult(
                ok=False,
                adapter=self.name,
                role=self.role,
                status=STATUS_SKIPPED,
                skipped=True,
                reason=self.availability_reason(),
                target=(validation["targets"] or [None])[0],
                scope=redact_secrets(data),
                outputs={
                    "missing_binaries": list(self.binary_names),
                    "provisioning": route,
                },
                provenance={"adapter": self.name, "role": self.role, "action": "skipped_unavailable"},
                dry_run=self.dry_run,
            )
            self.log_event(
                "security_adapter_skipped_unavailable",
                {
                    "adapter": self.name,
                    "role": self.role,
                    "reason": self.availability_reason(),
                    "dependency": self.dependency_name(),
                    "provisioning": route,
                    "dry_run": self.dry_run,
                },
            )
            return result

        started = time.monotonic()
        try:
            raw = self._execute_scoped(data, **kwargs)
            result = raw if isinstance(raw, SecurityResult) else SecurityResult(**dict(raw or {}))
        except subprocess.TimeoutExpired as exc:
            result = SecurityResult(
                ok=False,
                adapter=self.name,
                role=self.role,
                status=STATUS_TIMEOUT,
                reason="timeout",
                error=str(exc),
                target=(validation["targets"] or [None])[0],
                scope=redact_secrets(data),
            )
        except Exception as exc:  # noqa: BLE001
            result = SecurityResult(
                ok=False,
                adapter=self.name,
                role=self.role,
                status=STATUS_ERROR,
                reason="adapter_exception",
                error=f"{type(exc).__name__}: {exc}",
                target=(validation["targets"] or [None])[0],
                scope=redact_secrets(data),
            )
        result.setdefault("adapter", self.name)
        result["adapter"] = self.name
        result["role"] = self.role
        if not result.get("target"):
            result["target"] = (validation["targets"] or [None])[0]
        result["scope"] = redact_secrets(data)
        result["redacted"] = True
        if not result.get("provenance"):
            result["provenance"] = {
                "adapter": self.name,
                "role": self.role,
                "action": "executed",
                "targets": validation["targets"],
                "inputs": redact_secrets(data),
            }
        result["findings"] = [redact_secrets(dict(item)) for item in (result.get("findings") or []) if isinstance(item, Mapping)]
        result["patches"] = [redact_secrets(dict(item)) for item in (result.get("patches") or []) if isinstance(item, Mapping)]
        result["outputs"] = redact_secrets(dict(result.get("outputs") or {}))
        result["duration_seconds"] = round(max(0.0, time.monotonic() - started), 4)
        result["dry_run"] = self.dry_run
        self.log_event(
            "security_adapter_run",
            {
                "adapter": self.name,
                "role": self.role,
                "status": result.get("status"),
                "ok": bool(result.get("ok")),
                "targets": validation["targets"],
                "finding_count": len(result.get("findings") or []),
                "patch_count": len(result.get("patches") or []),
                "reason": result.get("reason"),
                "duration_seconds": result.get("duration_seconds"),
                "dry_run": self.dry_run,
            },
        )
        return result

    run = run_scoped

    @abstractmethod
    def _execute_scoped(self, scope: Dict[str, Any], **kwargs: Any) -> SecurityResult:
        """Run the tool under an already-validated scope."""

    # -- isolated command execution --------------------------------------

    def _invoke(
        self,
        args: Sequence[str],
        *,
        timeout_s: Optional[float] = None,
        cwd: Optional[Path | str] = None,
        env_extra: Optional[Mapping[str, str]] = None,
    ) -> Dict[str, Any]:
        """Run the adapter binary without a shell and with a sanitized env."""
        binary = self.resolved_binary() or self.dependency_name()
        command = [str(binary), *[str(a) for a in args]]
        timeout = float(timeout_s if timeout_s is not None else self.timeout_s)
        env = sanitized_env(env_extra)
        if self.runner is not None:
            raw = self.runner(command, timeout_s=timeout, env=env, cwd=str(cwd) if cwd else None)
            if hasattr(raw, "returncode"):
                return {
                    "ok": getattr(raw, "returncode", 0) == 0,
                    "returncode": getattr(raw, "returncode", 0),
                    "stdout": getattr(raw, "stdout", "") or "",
                    "stderr": getattr(raw, "stderr", "") or "",
                    "timed_out": False,
                }
            payload = dict(raw or {})
            if "output" in payload and "stdout" not in payload:
                payload["stdout"] = payload["output"]
            if "timeout" in payload and "timed_out" not in payload:
                payload["timed_out"] = bool(payload["timeout"])
            payload.setdefault("returncode", 0 if payload.get("ok", True) else 1)
            payload.setdefault("ok", payload.get("returncode") == 0)
            payload.setdefault("stdout", "")
            payload.setdefault("stderr", "")
            return payload
        try:
            proc = subprocess.run(
                command,
                cwd=str(cwd) if cwd else None,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
                shell=False,
            )
        except subprocess.TimeoutExpired as exc:
            return {
                "ok": False,
                "returncode": 124,
                "stdout": exc.stdout or "",
                "stderr": exc.stderr or "",
                "timed_out": True,
            }
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": proc.stdout or "",
            "stderr": proc.stderr or "",
            "timed_out": False,
        }

    @staticmethod
    def _parse_json(output: Any) -> Any:
        if isinstance(output, (Mapping, list)):
            return output
        text = str(output or "").strip()
        if not text:
            return {}
        try:
            return json.loads(text)
        except ValueError:
            pass
        # Accept one JSON object on the last non-empty line.
        for line in reversed(text.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                return json.loads(line)
            except ValueError:
                continue
        return {"raw": text}
