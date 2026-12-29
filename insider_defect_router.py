"""Deterministic insider defect observer and router for SASK v2.0-autonomy.

Observes runtime, telemetry, and report defects without external LLM calls:

* Captures bad/inflated closure headers, buried caveats, stale/contradictory
  messages, repeated already-solved items, clock/shift noise, ``spec_drift``,
  ``translation_semantic_mismatch``, dropped constraints, unit mismatches,
  counterexample regressions, and ``rss_mb_peak`` creep.
* Normalizes each defect into a canonical fingerprint and suppresses repeats of
  already-solved defects.
* Routes real faults to the bounded surgical upgrader (including self-updates)
  and records deterministic regression checks without touching protected suites.
* Quarantines genuine caveats/warnings instead of scrubbing them.
* Classifies blockers that need a real human action as
  ``requires_real_human_task``; everything else stays autonomous.

All state writes are atomic. No file is deleted, renamed, or moved.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from atomic_state import atomic_write_json  # noqa: E402
import report_linter  # noqa: E402

ROUTER_RULES: Dict[str, Any] = {"revision": 1, "max_defects_per_cycle": 8, "dedupe_solved": True, "quarantine_caveats": True, "route_human_tasks": True}

STATE_RELATIVE = Path("state") / "insider_defects.json"
REGRESSIONS_RELATIVE = Path("state") / "insider_regressions.json"
MAX_OPEN = 100
MAX_SEEN = 500
MAX_REGRESSIONS = 200

DEFAULT_TARGETS: Dict[str, str] = {
    "false_closure_header": "report_linter",
    "buried_caveat": "report_linter",
    "contradictory_message": "report_linter",
    "stale_message": "report_linter",
    "clock_shift_noise": "report_linter",
    "repeat_solved_item": "report_linter",
    "spec_drift": "solver_factory",
    "translation_semantic_mismatch": "translation_parity",
    "dropped_constraint": "solver_factory",
    "unit_mismatch": "solver_factory",
    "counterexample_regression": "micro_solver",
    "rss_creep": "cycle_telemetry",
    "missing_backend": "solver_factory",
}

# Genuine caveats/warnings are preserved and quarantined, never scrubbed.
PRESERVE_KINDS = frozenset({"buried_caveat", "caveat", "warning", "genuine_warning"})

# Blockers that cannot be resolved by code/tests/solvers.
HUMAN_TASK_ACTIONS: Dict[str, str] = {
    "physical_validation": "Physically assemble and test the hardware or physical build; record the measurement.",
    "physical_validation_required": "Physically assemble and test the hardware or physical build; record the measurement.",
    "hardware": "Provide or connect the physical hardware and run the validation test.",
    "external_account": "Provision the external account or API credentials in the environment.",
    "secret_provisioning": "Create and set the required secret in the environment or CI secrets store.",
    "billing": "Resolve billing, quota, or paid-tier account settings with the provider.",
    "legal_policy": "Make the legal or policy decision required for this change.",
    "external_world_action": "Perform the required real-world action outside the machine.",
    "manual_provisioning": "Manually provision the external toolchain or service.",
}
_HUMAN_KEYWORDS = (
    ("physical_validation", "physical_validation"),
    ("hardware", "hardware"),
    ("external_account", "external_account"),
    ("billing", "billing"),
    ("secret", "secret_provisioning"),
    ("legal", "legal_policy"),
    ("policy", "legal_policy"),
)

_ISO_TS = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?")
_HEX = re.compile(r"\b[0-9a-f]{8,}\b", re.IGNORECASE)
_NUM = re.compile(r"\d+(?:\.\d+)?")
_ROTATION = ("first seen", "again", "repeat", "repeated")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_json(path: Path) -> Dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            return payload
    except (OSError, ValueError, TypeError):
        pass
    return {}


def _normalize_detail(detail: Any) -> str:
    text = str(detail or "").strip().lower()
    text = _ISO_TS.sub("<ts>", text)
    text = _HEX.sub("<hex>", text)
    text = _NUM.sub("<n>", text)
    text = re.sub(r"\s+", " ", text)
    return text[:240]


def canonical_fingerprint(
    kind: str,
    target: str = "",
    key: str = "",
    detail: Any = "",
) -> str:
    """Stable short fingerprint for a defect independent of clock/values."""
    material = "|".join(
        (
            str(kind or "unknown").strip().lower(),
            str(target or "").strip().lower(),
            str(key or "").strip().lower(),
            _normalize_detail(detail),
        )
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]


def _defect(
    kind: str,
    detail: str,
    *,
    target: Optional[str] = None,
    key: str = "",
    severity: str = "defect",
    **extra: Any,
) -> Dict[str, Any]:
    item: Dict[str, Any] = {
        "kind": str(kind),
        "target": str(target or DEFAULT_TARGETS.get(str(kind), "insider_defect_router")),
        "key": str(key),
        "detail": str(detail)[:300],
        "severity": str(severity),
    }
    item.update(extra)
    return item


# ---------------------------------------------------------------------------
# Report / output defect capture
# ---------------------------------------------------------------------------

def detect_report_defects(text: str, source: str = "report") -> List[Dict[str, Any]]:
    """Capture report/output defects deterministically from text."""
    defects: List[Dict[str, Any]] = []
    lines = str(text or "").splitlines()
    for tag in report_linter.assert_no_false_closure(text):
        defects.append(
            _defect(
                "false_closure_header",
                f"forbidden closure tag present: {tag}",
                key="false_closure",
                severity="critical",
                source=source,
            )
        )
    header_seen = False
    for index, line in enumerate(lines):
        low = line.lower()
        if report_linter._is_green_gate(line) or report_linter._is_solved(line):
            header_seen = True
        if report_linter.contains_protected(line) and any(
            marker in low for marker in ("caveat", "warning", "boundary", "physical_validation_required")
        ):
            if header_seen and index >= 8:
                defects.append(
                    _defect(
                        "buried_caveat",
                        f"caveat below success header at line {index}: {line.strip()[:160]}",
                        key="buried_caveat",
                        severity="warning",
                        preserve=True,
                        preserve_text=line,
                        source=source,
                    )
                )
            continue
        if report_linter._is_clock_noise(line):
            defects.append(
                _defect(
                    "clock_shift_noise",
                    line,
                    key="clock_noise",
                    severity="noise",
                    source=source,
                )
            )
        if report_linter._is_solved(line) or report_linter._is_green_gate(line):
            defects.append(
                _defect(
                    "repeat_solved_item",
                    line,
                    key="solved_or_green",
                    severity="noise",
                    source=source,
                )
            )
        if ("passed" in low or "success" in low) and ("failed" in low or "failure" in low):
            defects.append(
                _defect(
                    "contradictory_message",
                    line,
                    key="contradiction",
                    severity="defect",
                    source=source,
                )
            )
    return defects


# ---------------------------------------------------------------------------
# State / telemetry defect capture
# ---------------------------------------------------------------------------

def detect_rss_creep(
    records: Sequence[Mapping[str, Any]],
    *,
    window: int = 40,
    delta_mb: float = 16.0,
    peak_cap_mb: float = 600.0,
) -> Optional[Dict[str, Any]]:
    """Detect monotonic memory creep and attribute the top driver module."""
    recent = [r for r in list(records)[-max(1, int(window)) :] if isinstance(r, Mapping)]
    series: List[float] = []
    drivers: Dict[str, float] = {}
    for record in recent:
        value = record.get("rss_mb_peak")
        if value is None:
            value = record.get("rss_peak_mb")
        try:
            number = float(value)
        except (TypeError, ValueError):
            number = None
        if number is not None:
            series.append(number)
        steps = record.get("steps")
        if isinstance(steps, list):
            for step in steps:
                if not isinstance(step, Mapping):
                    continue
                try:
                    delta = float(step.get("rss_delta_mb") or 0.0)
                except (TypeError, ValueError):
                    continue
                if delta > 0:
                    module = str(step.get("module") or step.get("phase") or "core")
                    drivers[module] = drivers.get(module, 0.0) + delta
    if len(series) < 4:
        return None
    first = series[0]
    last = series[-1]
    delta = last - first
    if delta < float(delta_mb) and last < float(peak_cap_mb):
        return None
    driver = max(sorted(drivers.items()), key=lambda pair: pair[1], default=("unknown", 0.0))
    return _defect(
        "rss_creep",
        f"rss_mb_peak rose {delta:.1f} MB over {len(series)} cycles (last {last:.1f} MB, driver {driver[0]})",
        key="rss_creep",
        severity="defect",
        delta_mb=round(delta, 3),
        last_mb=round(last, 3),
        driver=driver[0],
        driver_delta_mb=round(driver[1], 3),
    )


def _recent_cycle_records(repo_root: Path, limit: int = 80) -> List[Dict[str, Any]]:
    """Read only the bounded tail of the telemetry ledger."""
    path = Path(repo_root) / "cycle_telemetry.jsonl"
    rows: List[Dict[str, Any]] = []
    cap = max(1, int(limit))
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(max(0, size - 512 * 1024))
            data = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    for line in data.splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            item = json.loads(text)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("record_type") not in ("fence_cache_hit",):
            rows.append(item)
    return rows[-cap:]


def detect_state_defects(
    repo_root: Optional[Path | str] = None,
    *,
    telemetry_records: Optional[Sequence[Mapping[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Inspect state files and telemetry for mechanically detectable defects."""
    root = Path(repo_root) if repo_root is not None else ROOT
    defects: List[Dict[str, Any]] = []

    gaps = _load_json(root / "state" / "solver_gaps.json")
    for gap in gaps.get("gaps") or []:
        if not isinstance(gap, Mapping):
            continue
        if gap.get("resolved") is True or gap.get("routed_fallback") is True:
            continue
        reason = str(gap.get("reason") or "").lower()
        key = str(gap.get("key") or f"{gap.get('domain')}|{gap.get('variant')}")
        backend = str(gap.get("backend") or "")
        capability_fallback = bool(
            gap.get("capability_wired") and gap.get("fallback_route")
        )
        if not capability_fallback:
            capability_fallback = bool(_capability_fallback_route(key))
        if "spec_drift" in reason or "drift" in reason:
            defects.append(
                _defect(
                    "spec_drift",
                    f"gap {key}: {reason}",
                    key=key,
                    backend=backend,
                    reason=reason,
                )
            )
        elif "unit" in reason or "dimension" in reason:
            defects.append(
                _defect(
                    "unit_mismatch",
                    f"gap {key}: {reason}",
                    key=key,
                    backend=backend,
                    reason=reason,
                )
            )
        elif (
            reason.startswith("optional_package_missing")
            or reason.startswith("external_toolchain_missing")
            or reason in ("missing_backend", "backend_unavailable")
        ) and not capability_fallback and not _backend_available(backend):
            defects.append(
                _defect(
                    "missing_backend",
                    f"gap {key}: {reason}",
                    key=key,
                    backend=backend,
                    reason=reason,
                )
            )

    parity = _load_json(root / "state" / "translation_parity.json")
    if bool(parity.get("translation_semantic_mismatch", False)) or parity.get("mismatches"):
        defects.append(
            _defect(
                "translation_semantic_mismatch",
                f"parity mismatch: {parity.get('mismatches')}",
                key="translation_semantic_mismatch",
            )
        )

    micro = _load_json(root / "state" / "micro_solver_state.json")
    counters = micro.get("counters") if isinstance(micro.get("counters"), dict) else {}
    if int(counters.get("parity_mismatches", 0) or 0) > 0:
        defects.append(
            _defect(
                "translation_semantic_mismatch",
                "micro_solver parity mismatch counter > 0",
                key="micro_solver_parity_mismatch",
            )
        )
    if int(counters.get("quarantined", 0) or 0) > 0:
        defects.append(
            _defect(
                "spec_drift",
                f"quarantined micro-solver candidates: {counters.get('quarantined')}",
                key="micro_solver_quarantined",
            )
        )
    if int(counters.get("rejected", 0) or 0) > 0 and int(counters.get("promoted_baked", 0) or 0) == 0:
        defects.append(
            _defect(
                "counterexample_regression",
                "micro_solver rejected candidates without promotion",
                key="micro_solver_rejected",
            )
        )

    adapter = _load_json(root / "state" / "adapter_trigger_state.json")
    if adapter.get("spec_drift") or adapter.get("rollback_reason") == "spec_drift":
        defects.append(
            _defect("spec_drift", "adapter rollback reason spec_drift", key="adapter_spec_drift")
        )

    surgical = _load_json(root / "state" / "surgical_upgrade.json")
    for entry in surgical.get("history") or []:
        if not isinstance(entry, Mapping):
            continue
        if entry.get("reason") in ("post_apply_regression_rolled_back", "shadow_veto"):
            defects.append(
                _defect(
                    "counterexample_regression",
                    f"surgical rollback: {entry.get('reason')} target={entry.get('target')}",
                    key=f"surgical_rollback|{entry.get('target')}",
                )
            )

    records = (
        list(telemetry_records)
        if telemetry_records is not None
        else _recent_cycle_records(root)
    )
    for record in records:
        if not isinstance(record, Mapping):
            continue
        if record.get("constraint_retention_ok") is False or record.get("dropped_constraints"):
            defects.append(
                _defect(
                    "dropped_constraint",
                    f"constraint dropped: {record.get('dropped_constraints') or record.get('constraint_retention_reason')}",
                    key="dropped_constraint",
                )
            )
        if record.get("counterexample_regression"):
            defects.append(
                _defect(
                    "counterexample_regression",
                    f"counterexample regression: {record.get('counterexample_regression')}",
                    key="counterexample_regression",
                )
            )
        if record.get("physical_validation_required") is True:
            defects.append(
                _defect(
                    "physical_validation",
                    "physical validation required before claiming closure",
                    key="physical_validation",
                    physical_validation_required=True,
                )
            )
    creep = detect_rss_creep(records)
    if creep is not None:
        defects.append(creep)
    return defects


def _capability_fallback_route(key: str) -> Optional[Dict[str, Any]]:
    """Return the declared capability fallback route for a ``domain|variant`` key."""
    if "|" not in str(key or ""):
        return None
    domain, variant = str(key).split("|", 1)
    try:
        import solver_registry

        route = solver_registry.obligation_capability(domain, variant)
    except Exception:
        return None
    if route and route.get("capability_wired") and route.get("fallback_route"):
        return route
    return None


def _backend_available(backend: str) -> bool:
    target = str(backend or "").strip().lower()
    if not target:
        return False
    try:
        import solver_registry

        entry = solver_registry.get_backend(target)
    except Exception:
        return False
    return bool(entry is not None and entry.get("available"))


def _missing_backend_closed(repo_root: Path, key: str) -> bool:
    """Return True when a missing-backend key is resolved or explicitly routed."""
    gaps = _load_json(repo_root / "state" / "solver_gaps.json")
    for gap in gaps.get("gaps") or []:
        if not isinstance(gap, Mapping):
            continue
        gap_key = str(gap.get("key") or f"{gap.get('domain')}|{gap.get('variant')}")
        if gap_key != key:
            continue
        if gap.get("resolved") is True or gap.get("routed_fallback") is True:
            return True
        if gap.get("capability_wired") and gap.get("fallback_route"):
            return True
        backend = str(gap.get("backend") or "").strip().lower()
        if backend:
            try:
                import solver_registry

                entry = solver_registry.get_backend(backend)
            except Exception:
                entry = None
            if entry is not None and entry.get("available"):
                return True
        break
    return bool(_capability_fallback_route(key))


def classify_human_task(defect: Mapping[str, Any]) -> Optional[Dict[str, str]]:
    """Return ``requires_real_human_task`` info when no code fix can resolve it."""
    kind = str(defect.get("kind") or "").strip().lower()
    if kind in HUMAN_TASK_ACTIONS:
        return {
            "kind": kind,
            "action": HUMAN_TASK_ACTIONS[kind],
            "classification": "requires_real_human_task",
        }
    if defect.get("physical_validation_required") is True or defect.get("requires_real_human_task"):
        action = str(
            defect.get("human_action")
            or HUMAN_TASK_ACTIONS[kind]
            or HUMAN_TASK_ACTIONS["physical_validation"]
        )
        return {
            "kind": kind or "physical_validation",
            "action": action,
            "classification": "requires_real_human_task",
        }
    haystack = " ".join(
        str(defect.get(field) or "").lower()
        for field in ("kind", "reason", "key", "detail", "target")
    )
    for marker, mapped in _HUMAN_KEYWORDS:
        if marker in haystack:
            # Secret/drift defects stay autonomous unless explicitly external.
            if marker == "secret" and "provision" not in haystack and "external" not in haystack:
                continue
            if marker == "policy" and "policy_decision" not in haystack:
                continue
            return {
                "kind": mapped,
                "action": HUMAN_TASK_ACTIONS[mapped],
                "classification": "requires_real_human_task",
            }
    return None


def regression_check_for(defect: Mapping[str, Any], fingerprint: str) -> Dict[str, Any]:
    """Build a deterministic regression-check spec for a captured defect."""
    kind = str(defect.get("kind") or "unknown")
    spec: Dict[str, Any] = {
        "fingerprint": fingerprint,
        "kind": kind,
        "target": str(defect.get("target") or DEFAULT_TARGETS.get(kind, "insider_defect_router")),
        "check_id": f"insider_regression_{fingerprint[:12]}",
        "created_at": _utc_now(),
    }
    if kind == "false_closure_header":
        spec["predicate"] = {"assert": "absent_tokens", "tokens": list(report_linter.FORBIDDEN_CLOSURE_TAGS)}
    elif kind in ("buried_caveat", "caveat", "warning"):
        spec["predicate"] = {"assert": "caveat_present", "pattern": "caveat|warning|boundary"}
    elif kind == "clock_shift_noise":
        spec["predicate"] = {"assert": "no_time_only_lines"}
    elif kind == "unit_mismatch":
        spec["predicate"] = {"assert": "unit_dimension_consistent", "key": _normalize_detail(defect.get("key"))}
    elif kind == "dropped_constraint":
        spec["predicate"] = {"assert": "constraint_retention_ok"}
    elif kind == "counterexample_regression":
        spec["predicate"] = {"assert": "counterexample_checked", "key": _normalize_detail(defect.get("key"))}
    elif kind == "rss_creep":
        spec["predicate"] = {"assert": "rss_peak_under_cap", "window": 40, "cap_mb": 600.0}
    elif kind == "translation_semantic_mismatch":
        spec["predicate"] = {"assert": "translation_semantic_mismatch_false"}
    elif kind == "spec_drift":
        spec["predicate"] = {"assert": "no_spec_drift"}
    else:
        spec["predicate"] = {"assert": "defect_absent", "fingerprint": fingerprint}
    return spec


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

class DefectRouter:
    """Deduplicating defect router backed by atomic JSON state."""

    def __init__(
        self,
        repo_root: Optional[Path | str] = None,
        *,
        max_per_cycle: Optional[int] = None,
        surgical_runner: Optional[Callable[..., Mapping[str, Any]]] = None,
        post_apply_verifier: Optional[Callable[[Path, str], Any]] = None,
    ) -> None:
        self.repo_root = Path(repo_root) if repo_root is not None else ROOT
        self.state_path = self.repo_root / STATE_RELATIVE
        self.regressions_path = self.repo_root / REGRESSIONS_RELATIVE
        self.max_per_cycle = max(
            1, int(max_per_cycle if max_per_cycle is not None else ROUTER_RULES.get("max_defects_per_cycle", 8))
        )
        self.surgical_runner = surgical_runner
        self.post_apply_verifier = post_apply_verifier
        self._state: Optional[Dict[str, Any]] = None

    def _empty_state(self) -> Dict[str, Any]:
        return {
            "version": 1,
            "updated_at": None,
            "fingerprints": {},
            "open": [],
            "resolved": [],
            "quarantine": [],
            "human_tasks": [],
            "routes": [],
            "regression_checks": [],
            "stats": {
                "captured": 0,
                "deduplicated": 0,
                "suppressed_solved_repeats": 0,
                "routed": 0,
                "quarantined": 0,
                "human_tasks": 0,
                "rolled_back": 0,
            },
        }

    def load_state(self) -> Dict[str, Any]:
        if self._state is not None:
            return self._state
        payload = _load_json(self.state_path)
        state = self._empty_state()
        if payload:
            for key in ("fingerprints",):
                if isinstance(payload.get(key), dict):
                    state[key] = dict(payload[key])
            for key in ("open", "resolved", "quarantine", "human_tasks", "routes", "regression_checks"):
                if isinstance(payload.get(key), list):
                    state[key] = list(payload[key])
            stats = payload.get("stats")
            if isinstance(stats, dict):
                state["stats"].update({k: int(v or 0) for k, v in stats.items()})
            state["updated_at"] = payload.get("updated_at")
        self._state = state
        return state

    def _save_state(self, state: Dict[str, Any], *, dry_run: bool = False) -> None:
        state["updated_at"] = _utc_now()
        self._state = state
        if dry_run:
            return
        for key, limit in (("open", MAX_OPEN), ("resolved", MAX_SEEN), ("quarantine", MAX_SEEN), ("human_tasks", MAX_SEEN), ("routes", MAX_SEEN), ("regression_checks", MAX_REGRESSIONS)):
            value = state.get(key)
            if isinstance(value, list) and len(value) > limit:
                state[key] = value[-limit:]
        atomic_write_json(self.state_path, state, indent=2, sort_keys=True)
        atomic_write_json(
            self.regressions_path,
            {
                "version": 1,
                "updated_at": state["updated_at"],
                "count": len(state.get("regression_checks") or []),
                "checks": list(state.get("regression_checks") or []),
            },
            indent=2,
            sort_keys=True,
        )

    def _is_solved(self, state: Mapping[str, Any], fingerprint: str) -> bool:
        if fingerprint in {str(item.get("fingerprint")) for item in state.get("resolved") or [] if isinstance(item, Mapping)}:
            return True
        seen = state.get("fingerprints", {}).get(fingerprint)
        return bool(isinstance(seen, Mapping) and seen.get("status") == "resolved")

    def _add_regression_check(self, state: Dict[str, Any], defect: Mapping[str, Any], fingerprint: str) -> None:
        checks = state.setdefault("regression_checks", [])
        if any(isinstance(item, Mapping) and item.get("fingerprint") == fingerprint for item in checks):
            return
        checks.append(regression_check_for(defect, fingerprint))

    def _apply_surgical(
        self,
        state: Dict[str, Any],
        defect: Mapping[str, Any],
        trigger: Mapping[str, Any],
        fingerprint: str,
        *,
        dry_run: bool,
    ) -> Dict[str, Any]:
        from scripts import surgical_solver_upgrade as ssu  # local import to avoid cycles

        target = str(trigger.get("target") or "insider_defect_router")
        if target not in ssu.TARGET_FILES:
            return {
                "ok": False,
                "applied": False,
                "rolled_back": False,
                "reason": "target_not_allowlisted_or_protected",
                "target": target,
            }
        kwargs: Dict[str, Any] = {
            "trigger": dict(trigger),
            "triggers": [dict(trigger)],
            "record": True,
        }
        if self.surgical_runner is not None:
            kwargs["shadow_runner"] = self.surgical_runner
        if self.post_apply_verifier is not None:
            kwargs["post_apply_verifier"] = self.post_apply_verifier
        if dry_run:
            kwargs["dry_run"] = True
        try:
            result = dict(ssu.surgical_upgrade(self.repo_root, target=target, **kwargs) or {})
        except Exception as exc:
            result = {
                "ok": False,
                "applied": False,
                "rolled_back": False,
                "reason": f"surgical_error:{type(exc).__name__}",
                "target": target,
            }
        if result.get("rolled_back"):
            state["stats"]["rolled_back"] = int(state["stats"].get("rolled_back", 0)) + 1
        return result

    def observe(
        self,
        defects: Sequence[Mapping[str, Any]],
        *,
        apply_surgical: bool = False,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Capture, deduplicate, and route a bounded set of defects."""
        state = self.load_state()
        stats = state["stats"]
        seen = state["fingerprints"]
        captured: List[Dict[str, Any]] = []
        duplicated: List[Dict[str, Any]] = []
        suppressed: List[Dict[str, Any]] = []
        routed: List[Dict[str, Any]] = []
        quarantined: List[Dict[str, Any]] = []
        human: List[Dict[str, Any]] = []
        processed = 0
        now = _utc_now()

        for raw in defects or []:
            if not isinstance(raw, Mapping) or not raw:
                continue
            if processed >= self.max_per_cycle:
                break
            kind = str(raw.get("kind") or "").strip().lower()
            if not kind:
                continue
            target = str(raw.get("target") or DEFAULT_TARGETS.get(kind, "insider_defect_router"))
            key = str(raw.get("key") or "")
            detail = str(raw.get("detail") or raw.get("reason") or "")
            fingerprint = str(raw.get("fingerprint") or canonical_fingerprint(kind, target, key, detail))
            processed += 1
            stats["captured"] = int(stats.get("captured", 0)) + 1

            if self._is_solved(state, fingerprint):
                stats["suppressed_solved_repeats"] = int(
                    stats.get("suppressed_solved_repeats", 0)
                ) + 1
                suppressed.append(
                    {
                        "fingerprint": fingerprint,
                        "kind": kind,
                        "reason": "already_solved_repeat_suppressed",
                    }
                )
                continue

            existing = seen.get(fingerprint)
            if isinstance(existing, Mapping) and existing.get("status") in (
                "open",
                "routed",
                "quarantined",
                "requires_real_human_task",
                "rolled_back",
            ):
                existing["count"] = int(existing.get("count", 1) or 1) + 1
                existing["last_seen"] = now
                stats["deduplicated"] = int(stats.get("deduplicated", 0)) + 1
                duplicated.append(
                    {
                        "fingerprint": fingerprint,
                        "kind": kind,
                        "count": existing["count"],
                        "reason": "duplicate_suppressed",
                    }
                )
                continue

            record: Dict[str, Any] = {
                "fingerprint": fingerprint,
                "kind": kind,
                "target": target,
                "key": key,
                "detail": detail[:300],
                "severity": str(raw.get("severity") or "defect"),
                "count": 1,
                "first_seen": now,
                "last_seen": now,
                "status": "open",
            }
            captured.append(record)

            # Anti over-scrub: quarantine genuine warnings/caveats, keep them intact.
            if kind in PRESERVE_KINDS or raw.get("preserve") or raw.get("caveat") or raw.get("severity") == "warning":
                record["status"] = "quarantined"
                record["preserved_text"] = str(raw.get("preserve_text") or detail)[:500]
                record["quarantine_reason"] = "genuine_caveat_or_warning_preserved"
                seen[fingerprint] = record
                quarantine_entry = {
                    "fingerprint": fingerprint,
                    "kind": kind,
                    "target": target,
                    "detail": record["detail"],
                    "preserved_text": record["preserved_text"],
                    "reason": record["quarantine_reason"],
                    "quarantined_at": now,
                }
                state["quarantine"].append(quarantine_entry)
                quarantined.append(quarantine_entry)
                stats["quarantined"] = int(stats.get("quarantined", 0)) + 1
                continue

            human_info = classify_human_task(raw)
            if human_info is not None:
                record["status"] = "requires_real_human_task"
                record["human_task"] = human_info
                seen[fingerprint] = record
                human_entry = {
                    "fingerprint": fingerprint,
                    "kind": kind,
                    "detail": record["detail"],
                    "classification": "requires_real_human_task",
                    "action": human_info["action"],
                    "escalated_at": now,
                }
                state["human_tasks"].append(human_entry)
                human.append(human_entry)
                stats["human_tasks"] = int(stats.get("human_tasks", 0)) + 1
                continue

            trigger = {
                "kind": kind,
                "target": target,
                "key": key,
                "reason": detail or kind,
                "defect_fingerprint": fingerprint,
                "source": "insider_defect_router",
            }
            if raw.get("backend"):
                trigger["backend"] = raw.get("backend")
            if raw.get("physical_validation_required"):
                trigger["physical_validation_required"] = True
            self._add_regression_check(state, raw, fingerprint)
            route_result: Dict[str, Any] = {
                "fingerprint": fingerprint,
                "kind": kind,
                "target": target,
                "trigger": trigger,
                "queued": True,
            }
            if apply_surgical:
                surgical = self._apply_surgical(state, raw, trigger, fingerprint, dry_run=dry_run)
                route_result["surgical"] = surgical
                route_result["queued"] = False
                if surgical.get("rolled_back"):
                    record["status"] = "rolled_back"
                    record["rollback_reason"] = surgical.get("rollback_reason") or surgical.get("reason")
                elif surgical.get("ok") or surgical.get("applied"):
                    record["status"] = "routed"
                else:
                    record["status"] = "route_unavailable"
                    record["route_reason"] = surgical.get("reason")
            else:
                record["status"] = "routed"
            seen[fingerprint] = record
            state["open"].append(record)
            state["routes"].append(
                {
                    "fingerprint": fingerprint,
                    "kind": kind,
                    "target": target,
                    "status": record["status"],
                    "rollback_reason": record.get("rollback_reason"),
                    "routed_at": now,
                }
            )
            routed.append(route_result)
            stats["routed"] = int(stats.get("routed", 0)) + 1

        state["open"] = [
            item for item in state.get("open") or [] if isinstance(item, Mapping) and item.get("status") != "resolved"
        ][-MAX_OPEN:]
        self._save_state(state, dry_run=dry_run)
        return {
            "ok": True,
            "captured": captured,
            "captured_count": len(captured),
            "duplicates": duplicated,
            "duplicates_suppressed": len(duplicated),
            "suppressed_repeats": suppressed,
            "routed": routed,
            "routed_count": len(routed),
            "quarantined": quarantined,
            "quarantined_count": len(quarantined),
            "human_tasks": human,
            "human_task_count": len(human),
            "dry_run": dry_run,
            "summary": self.summary(state),
        }

    def reconcile_closed(
        self,
        repo_root: Optional[Path | str] = None,
        detected_defects: Optional[Sequence[Mapping[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Resolve stale open ``missing_backend`` defects that are now routed/closed."""
        root = Path(repo_root) if repo_root is not None else self.repo_root
        state = self.load_state()
        detected_fps: set = set()
        for item in detected_defects or []:
            if not isinstance(item, Mapping) or str(item.get("kind")) != "missing_backend":
                continue
            target = str(item.get("target") or DEFAULT_TARGETS["missing_backend"])
            key = str(item.get("key") or "")
            detail = str(item.get("detail") or item.get("reason") or "")
            detected_fps.add(
                str(item.get("fingerprint") or canonical_fingerprint("missing_backend", target, key, detail))
            )
        now = _utc_now()
        closed: List[Dict[str, Any]] = []
        remain: List[Any] = []
        for item in state.get("open") or []:
            if not isinstance(item, Mapping):
                continue
            fingerprint = str(item.get("fingerprint") or "")
            if (
                str(item.get("kind")) == "missing_backend"
                and str(item.get("status")) != "resolved"
                and fingerprint not in detected_fps
                and _missing_backend_closed(root, str(item.get("key") or ""))
            ):
                entry = state["fingerprints"].get(fingerprint)
                if isinstance(entry, dict):
                    entry["status"] = "resolved"
                    entry["resolved_at"] = now
                else:
                    state["fingerprints"][fingerprint] = {
                        "fingerprint": fingerprint,
                        "kind": "missing_backend",
                        "status": "resolved",
                        "resolved_at": now,
                    }
                state["resolved"].append(
                    {
                        "fingerprint": fingerprint,
                        "kind": "missing_backend",
                        "key": item.get("key"),
                        "resolved_at": now,
                        "resolved_reason": "routed_via_declared_capability_or_fallback",
                    }
                )
                closed.append(
                    {
                        "fingerprint": fingerprint,
                        "key": item.get("key"),
                        "resolved_reason": "routed_via_declared_capability_or_fallback",
                    }
                )
                continue
            remain.append(item)
        state["open"] = remain
        if closed:
            self._save_state(state)
        return {
            "closed_count": len(closed),
            "closed": closed,
            "open_count": len(state.get("open") or []),
        }

    def mark_resolved(self, fingerprint: str) -> Dict[str, Any]:
        state = self.load_state()
        now = _utc_now()
        entry = state["fingerprints"].get(fingerprint)
        if not isinstance(entry, dict):
            entry = {"fingerprint": fingerprint, "count": 1, "first_seen": now}
            state["fingerprints"][fingerprint] = entry
        entry["status"] = "resolved"
        entry["resolved_at"] = now
        state["open"] = [
            item for item in state.get("open") or [] if isinstance(item, Mapping) and item.get("fingerprint") != fingerprint
        ]
        state["resolved"].append(
            {"fingerprint": fingerprint, "kind": entry.get("kind"), "resolved_at": now}
        )
        self._save_state(state)
        return {"ok": True, "fingerprint": fingerprint, "status": "resolved"}

    def summary(self, state: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        data = state if state is not None else self.load_state()
        open_items = [
            {
                "fingerprint": item.get("fingerprint"),
                "kind": item.get("kind"),
                "target": item.get("target"),
                "status": item.get("status"),
                "count": item.get("count"),
            }
            for item in data.get("open") or []
            if isinstance(item, Mapping) and item.get("status") != "resolved"
        ]
        return {
            "open": open_items,
            "open_count": len(open_items),
            "quarantine_count": len(data.get("quarantine") or []),
            "human_tasks": list(data.get("human_tasks") or []),
            "human_task_count": len(data.get("human_tasks") or []),
            "regression_checks_count": len(data.get("regression_checks") or []),
            "stats": dict(data.get("stats") or {}),
        }


def run_cycle(
    repo_root: Optional[Path | str] = None,
    *,
    report_text: Optional[str] = None,
    telemetry_records: Optional[Sequence[Mapping[str, Any]]] = None,
    apply_surgical: bool = False,
    dry_run: bool = False,
    surgical_runner: Optional[Callable[..., Mapping[str, Any]]] = None,
    post_apply_verifier: Optional[Callable[[Path, str], Any]] = None,
) -> Dict[str, Any]:
    """Capture report/state/telemetry defects and route them in one bounded pass."""
    root = Path(repo_root) if repo_root is not None else ROOT
    defects: List[Dict[str, Any]] = []
    if report_text is not None:
        defects.extend(detect_report_defects(str(report_text), source="report"))
    defects.extend(detect_state_defects(root, telemetry_records=telemetry_records))
    router = DefectRouter(
        root,
        surgical_runner=surgical_runner,
        post_apply_verifier=post_apply_verifier,
    )
    result = router.observe(defects, apply_surgical=apply_surgical, dry_run=dry_run)
    reconciled = router.reconcile_closed(root, defects)
    result["reconciled"] = reconciled
    result["summary"] = router.summary()
    result["defects_detected"] = len(defects)
    return result


def observe_report_output(
    repo_root: Optional[Path | str],
    report_text: Optional[str],
    *,
    apply_surgical: bool = False,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Near-real-time bounded hook for the execution/telemetry pipeline."""
    try:
        return run_cycle(
            repo_root,
            report_text=report_text or "",
            apply_surgical=apply_surgical,
            dry_run=dry_run,
        )
    except Exception as exc:  # pragma: no cover - defensive pipeline hook
        return {"ok": False, "reason": f"router_error:{type(exc).__name__}"}


def audit_quarantine(
    sample_text: Optional[str] = None,
) -> Dict[str, Any]:
    """Deterministically verify caveats/anomalies quarantine and never become missing_backend."""
    text = sample_text if sample_text is not None else "\n".join(
        [
            "All gates passed",
        ]
        + ["body line %d" % i for i in range(10)]
        + [
            "Solved warning: caveat backend missing_backend unverified anomaly",
            "Warning caveat: backend missing_backend for coqc; unverified anomaly preserved",
            "Anomaly: translation mismatch drift in solver_factory; bounded fallback not proven",
        ]
    )
    lint = report_linter.lint_report(text)
    defects = detect_report_defects(text, source="quarantine_audit")
    report_misclassified = [d for d in defects if str(d.get("kind")) == "missing_backend"]
    preserve_defects = [
        d
        for d in defects
        if d.get("preserve")
        or str(d.get("kind")) in PRESERVE_KINDS
        or str(d.get("severity")) == "warning"
    ]
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        router = DefectRouter(Path(tmp))
        observed = router.observe(preserve_defects)
    routed_missing = [
        item
        for item in observed.get("routed") or []
        if str(item.get("kind")) == "missing_backend"
    ]
    ok = bool(
        lint["quarantined_count"] > 0
        and observed["quarantined_count"] > 0
        and not report_misclassified
        and not routed_missing
    )
    return {
        "ok": ok,
        "sample": text,
        "lint_quarantined_count": int(lint["quarantined_count"]),
        "lint_kept_count": int(lint["kept_count"]),
        "preserved_in_cleaned_text": all(
            line in lint["cleaned_text"]
            for line in (
                "Solved warning: caveat backend missing_backend",
                "Warning caveat: backend missing_backend",
                "Anomaly: translation mismatch",
            )
        ),
        "report_defects": len(defects),
        "report_preserve_defects": len(preserve_defects),
        "report_misclassified_missing_backend": len(report_misclassified),
        "router_quarantined_count": int(observed["quarantined_count"]),
        "router_routed_missing_backend": len(routed_missing),
        "router_quarantine_entries": observed.get("quarantined") or [],
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="SASK insider defect router")
    parser.add_argument("--repo-root", default=str(ROOT))
    parser.add_argument("--report-file", default=None)
    parser.add_argument("--apply-surgical", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--summary", action="store_true")
    parser.add_argument("--audit-quarantine", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)
    root = Path(args.repo_root)
    if args.summary:
        print(json.dumps(DefectRouter(root).summary(), indent=2, sort_keys=True, default=str))
        return 0
    if args.audit_quarantine:
        report_text = None
        if args.report_file:
            report_text = Path(args.report_file).read_text(encoding="utf-8")
        audit = audit_quarantine(report_text)
        print(json.dumps(audit, indent=2, sort_keys=True, default=str))
        return 0 if audit["ok"] else 1
    report_text = None
    if args.report_file:
        report_text = Path(args.report_file).read_text(encoding="utf-8")
    result = run_cycle(
        root,
        report_text=report_text,
        apply_surgical=args.apply_surgical,
        dry_run=args.dry_run,
    )
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
