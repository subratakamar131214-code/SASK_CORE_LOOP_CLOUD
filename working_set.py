"""Bounded baked-in working set with ephemeral synthesis and drift guards.

This replaces any external cold store / large permanent archive with one
bounded working set:

* ``state/baked_working_set.json`` persists only promoted capabilities.
* An in-process registry holds the current workspace and ephemeral scratch
  slots. Ephemeral artifacts are materialized in a bounded slot, executed for
  one task/cycle, and destroyed immediately after use. Unpromoted payloads are
  never written to disk.
* Promotion is frequency-gated (``hit_count >= N`` inside the rolling window),
  bounded by ``capacity_bytes`` and ``max_slots``, and guarded by a semantic
  preservation contract (``spec_hash``, ``unit_signature``, ``axiom_set_hash``,
  ``logic_system`` and fixed translation-parity smoke checks).
* Eviction and compaction keep only a small content-addressed digest hash for
  an anti-thrash cooldown. Raw payloads are dropped.
* The adapter rollback pointer (``active_adapter``,
  ``previous_known_good_adapter``, ``rollback_reason``) is mirrored read-only
  from ``state/adapter_trigger_state.json`` and never mutated here.
"""

from __future__ import annotations

import copy
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional

from atomic_state import atomic_write_json

ROOT = Path(__file__).resolve().parent
STATE_RELATIVE = Path("state") / "baked_working_set.json"
ADAPTER_STATE_RELATIVE = Path("state") / "adapter_trigger_state.json"

DEFAULT_CONFIG: Dict[str, Any] = {
    "capacity_bytes": 262144,
    "max_slots": 24,
    "promotion_min_hits": 3,
    "rolling_window_cycles": 8,
    "idle_cycles": 12,
    "ephemeral_ttl_cycles": 1,
    "max_ephemeral_slots": 8,
    "cooldown_cycles": 8,
    "require_parity": True,
}

DEFAULT_COUNTERS: Dict[str, int] = {
    "ephemeral_created": 0,
    "ephemeral_destroyed": 0,
    "ephemeral_expired": 0,
    "promotions": 0,
    "evictions": 0,
    "idle_evictions": 0,
    "capacity_evictions": 0,
    "blocked_drift_promotions": 0,
    "blocked_capacity_promotions": 0,
    "blocked_cooldown_promotions": 0,
    "blocked_drift_evictions": 0,
    "quarantined_candidates": 0,
}

VOLATILE_KEYS = frozenset(
    {
        "slot",
        "slot_id",
        "cycle",
        "task",
        "expected",
        "expected_fingerprint",
        "expected_constraints",
        "promotable",
        "spec_drift",
    }
)

# In-process registry keyed by resolved repo root path.
_IN_PROCESS_REGISTRY: Dict[str, Dict[str, Any]] = {}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _sha(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def capability_signature(capability: Mapping[str, Any]) -> str:
    """Stable logical signature for a capability (id + kind)."""
    ident = capability.get("id") or capability.get("name")
    kind = str(capability.get("kind") or "capability")
    if not ident:
        ident = _sha(
            capability.get("spec")
            if capability.get("spec") is not None
            else capability.get("payload")
            if capability.get("payload") is not None
            else dict(capability)
        )[:16]
    return _sha({"id": str(ident), "kind": kind})[:24]


def content_digest(capability: Mapping[str, Any]) -> str:
    """Content-addressed digest of the capability payload (anti-thrash key)."""
    payload = capability.get("payload")
    if payload is None:
        payload = capability.get("spec")
    if payload is None:
        payload = {k: v for k, v in capability.items() if k not in VOLATILE_KEYS}
    return _sha(payload)[:24]


def _unit_signature(capability: Mapping[str, Any]) -> str:
    explicit = capability.get("unit_signature")
    if explicit is not None:
        return str(explicit)
    if capability.get("unit") is not None:
        return str(capability.get("unit"))
    if capability.get("units") is not None:
        return _canonical(capability.get("units"))[:96]
    lhs = capability.get("lhs")
    rhs = capability.get("rhs")
    if lhs or rhs:
        try:
            import pint

            ureg = pint.UnitRegistry()
            left = ureg.Quantity(str(lhs)) if lhs else None
            right = ureg.Quantity(str(rhs)) if rhs else None
            return (
                f"{left.dimensionality if left is not None else 'none'}"
                f"|{right.dimensionality if right is not None else 'none'}"
            )
        except Exception:
            return "pint_unavailable"
    return "dimensionless"


def semantic_fingerprint(capability: Mapping[str, Any]) -> Dict[str, str]:
    """Compute the four-field anti-semantic-drift fingerprint."""
    spec = capability.get("spec")
    if spec is None:
        spec = capability.get("payload")
    if spec is None:
        spec = {k: v for k, v in capability.items() if k not in VOLATILE_KEYS}
    axioms = sorted(str(item) for item in (capability.get("axioms") or []))
    constraints = capability.get("constraints")
    if constraints is not None and isinstance(spec, Mapping) and "constraints" in spec:
        # Spec hash already captures constraints, but keep canonical order stable.
        pass
    return {
        "spec_hash": _sha(spec)[:24],
        "unit_signature": _unit_signature(capability),
        "axiom_set_hash": _sha(axioms)[:24],
        "logic_system": str(capability.get("logic_system") or ""),
    }


def _registry_key(root: Path) -> str:
    try:
        return str(root.resolve())
    except OSError:
        return str(root)


class WorkingSetManager:
    """Bounded baked working set manager (atomic state, in-process registry)."""

    def __init__(
        self,
        repo_root: Optional[Path | str] = None,
        *,
        config: Optional[Mapping[str, Any]] = None,
        dry_run: bool = False,
        parity_checker: Optional[Callable[[], Mapping[str, Any]]] = None,
    ) -> None:
        self.repo_root = Path(repo_root) if repo_root is not None else ROOT
        self.state_path = self.repo_root / STATE_RELATIVE
        self.adapter_state_path = self.repo_root / ADAPTER_STATE_RELATIVE
        self.config: Dict[str, Any] = dict(DEFAULT_CONFIG)
        if config:
            self.config.update(dict(config))
        self.dry_run = bool(dry_run)
        self._parity_checker = parity_checker
        self._parity_cache: Optional[Dict[str, Any]] = None
        self._ephemeral_slots: Dict[str, Dict[str, Any]] = {}
        self._pending: Dict[str, Dict[str, Any]] = {}
        self._slot_counter = 0
        self.state = self._load_state()
        self._sync_adapter_pointer()

    # ------------------------------------------------------------------
    # State load/save
    # ------------------------------------------------------------------

    def _default_state(self) -> Dict[str, Any]:
        return {
            "version": 1,
            "schema_version": 1,
            "updated_at": None,
            "last_cycle": 0,
            "config": dict(self.config),
            "baked": {},
            "usage": {},
            "cooldown_digests": {},
            "quarantined": [],
            "counters": dict(DEFAULT_COUNTERS),
            "adapter_pointer": {
                "active_adapter": "base",
                "previous_known_good_adapter": "base",
                "rollback_reason": None,
            },
        }

    def _load_state(self) -> Dict[str, Any]:
        key = _registry_key(self.repo_root)
        if key in _IN_PROCESS_REGISTRY:
            return copy.deepcopy(_IN_PROCESS_REGISTRY[key])
        payload: Dict[str, Any] = {}
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                payload = raw
        except (OSError, ValueError, TypeError):
            payload = {}
        defaults = self._default_state()
        if not payload:
            state = defaults
        else:
            state = defaults
            state.update(payload)
            for section in ("baked", "usage", "cooldown_digests"):
                if not isinstance(state.get(section), dict):
                    state[section] = {}
            if not isinstance(state.get("quarantined"), list):
                state["quarantined"] = []
            counters = dict(DEFAULT_COUNTERS)
            if isinstance(state.get("counters"), dict):
                counters.update({str(k): int(v or 0) for k, v in state["counters"].items()})
            state["counters"] = counters
            config = dict(self.config)
            if isinstance(state.get("config"), dict):
                config.update(state["config"])
            state["config"] = config
            if not isinstance(state.get("adapter_pointer"), dict):
                state["adapter_pointer"] = dict(defaults["adapter_pointer"])
        _IN_PROCESS_REGISTRY[key] = copy.deepcopy(state)
        return state

    def reload_state(self) -> Dict[str, Any]:
        _IN_PROCESS_REGISTRY.pop(_registry_key(self.repo_root), None)
        self.state = self._load_state()
        self._sync_adapter_pointer()
        return self.state

    def _sync_adapter_pointer(self) -> Dict[str, Any]:
        pointer = {
            "active_adapter": "base",
            "previous_known_good_adapter": "base",
            "rollback_reason": None,
        }
        try:
            raw = json.loads(self.adapter_state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                pointer["active_adapter"] = str(raw.get("active_adapter") or "base")
                pointer["previous_known_good_adapter"] = str(
                    raw.get("previous_known_good_adapter") or "base"
                )
                pointer["rollback_reason"] = raw.get("rollback_reason")
        except (OSError, ValueError, TypeError):
            pass
        self.state["adapter_pointer"] = pointer
        return pointer

    def save(self, cycle: Optional[int] = None) -> None:
        if cycle is not None:
            self.state["last_cycle"] = max(int(self.state.get("last_cycle", 0) or 0), int(cycle))
        self._sync_adapter_pointer()
        self.state["config"] = dict(self.config)
        self.state["updated_at"] = _utc_now()
        _IN_PROCESS_REGISTRY[_registry_key(self.repo_root)] = copy.deepcopy(self.state)
        if self.dry_run:
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(self.state_path, self.state, indent=2, sort_keys=True)

    def _counter(self, key: str, amount: int = 1) -> int:
        counters = self.state.setdefault("counters", dict(DEFAULT_COUNTERS))
        counters[key] = int(counters.get(key, 0)) + int(amount)
        return counters[key]

    # ------------------------------------------------------------------
    # Semantic preservation contract
    # ------------------------------------------------------------------

    def invalidate_parity_cache(self) -> None:
        self._parity_cache = None

    def parity_status(self) -> Dict[str, Any]:
        if self._parity_cache is not None:
            return dict(self._parity_cache)
        mismatch = False
        error: Optional[str] = None
        if self._parity_checker is not None:
            try:
                result = dict(self._parity_checker() or {})
                mismatch = bool(result.get("translation_semantic_mismatch", False))
            except Exception as exc:  # pragma: no cover - defensive
                mismatch = True
                error = f"parity_check_error:{type(exc).__name__}"
        else:
            try:
                import translation_parity

                result = translation_parity.run_parity_checks(self.repo_root, record=False)
                mismatch = bool(result.get("translation_semantic_mismatch", False))
            except Exception:
                mismatch = False
        self._parity_cache = {
            "translation_semantic_mismatch": mismatch,
            "ok": not mismatch,
        }
        if error:
            self._parity_cache["error"] = error
        return dict(self._parity_cache)

    def semantic_contract(
        self,
        capability: Mapping[str, Any],
        *,
        expected: Optional[Mapping[str, Any]] = None,
        existing: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Check the semantic-preservation contract before mutating the set."""
        fingerprint = semantic_fingerprint(capability)
        violations: list[str] = []
        if capability.get("spec_drift") is True:
            violations.append("spec_drift")
        if capability.get("translation_semantic_mismatch") is True:
            violations.append("translation_semantic_mismatch")
        if capability.get("silent_unit_conversion") is True:
            violations.append("silent_unit_conversion")

        expected_fp: Dict[str, Any] = {}
        if expected:
            nested = expected.get("fingerprint")
            if isinstance(nested, Mapping):
                expected_fp.update(dict(nested))
            expected_fp.update(
                {
                    key: expected.get(key)
                    for key in ("spec_hash", "unit_signature", "axiom_set_hash", "logic_system")
                    if expected.get(key) is not None
                }
            )
        embedded = capability.get("expected_fingerprint")
        if isinstance(embedded, Mapping):
            expected_fp.update(dict(embedded))
        if existing and isinstance(existing.get("fingerprint"), Mapping):
            expected_fp.update(dict(existing["fingerprint"]))

        for field, reason in (
            ("spec_hash", "spec_drift"),
            ("unit_signature", "silent_unit_conversion"),
            ("axiom_set_hash", "axiom_set_drift"),
            ("logic_system", "logic_system_drift"),
        ):
            wanted = expected_fp.get(field)
            if wanted is not None and str(wanted) != fingerprint.get(field):
                if reason not in violations:
                    violations.append(reason)

        expected_constraints = capability.get("expected_constraints")
        if isinstance(expected, Mapping) and expected.get("constraints") is not None:
            expected_constraints = expected.get("constraints")
        if expected_constraints is not None:
            got_constraints = capability.get("constraints")
            if got_constraints is None and existing and existing.get("constraints") is not None:
                got_constraints = existing.get("constraints")
            if got_constraints is None or set(map(str, expected_constraints)) - set(
                map(str, got_constraints)
            ):
                violations.append("dropped_constraints")

        parity = self.parity_status()
        if bool(self.config.get("require_parity", True)) and parity.get(
            "translation_semantic_mismatch", False
        ):
            if "translation_semantic_mismatch" not in violations:
                violations.append("translation_semantic_mismatch")

        regressions = capability.get("counterexample_regressions")
        if regressions is not None:
            try:
                if int(regressions) > 0:
                    violations.append("counterexample_regression")
            except (TypeError, ValueError):
                violations.append("invalid_counterexample_regressions")
        if capability.get("parity_ok") is False:
            violations.append("parity_mismatch")
        if capability.get("paired_parity_ok") is False:
            violations.append("paired_parity_failed")

        return {
            "ok": not violations,
            "violations": violations,
            "fingerprint": fingerprint,
            "parity_ok": bool(parity.get("ok", True)),
        }

    # ------------------------------------------------------------------
    # Ephemeral scratch slots
    # ------------------------------------------------------------------

    def _purge_slot(self, slot_id: str, *, expired: bool = False) -> bool:
        slot = self._ephemeral_slots.pop(slot_id, None)
        if slot is None:
            return False
        slot.clear()
        self._counter("ephemeral_destroyed")
        if expired:
            self._counter("ephemeral_expired")
        return True

    def purge_expired_ephemerals(self, cycle: int) -> int:
        ttl = max(1, int(self.config.get("ephemeral_ttl_cycles", 1)))
        removed = 0
        for slot_id, slot in list(self._ephemeral_slots.items()):
            if int(cycle) - int(slot.get("created_cycle", cycle)) >= ttl:
                if self._purge_slot(slot_id, expired=True):
                    removed += 1
        return removed

    def _ensure_slot_capacity(self) -> None:
        limit = max(1, int(self.config.get("max_ephemeral_slots", 8)))
        while len(self._ephemeral_slots) >= limit:
            oldest = min(
                self._ephemeral_slots,
                key=lambda sid: (
                    int(self._ephemeral_slots[sid].get("created_cycle", 0)),
                    sid,
                ),
            )
            self._purge_slot(oldest, expired=True)

    # ------------------------------------------------------------------
    # Hits, promotion, eviction
    # ------------------------------------------------------------------

    def _baked_bytes(self) -> int:
        return sum(int(entry.get("bytes", 0)) for entry in self.state["baked"].values())

    def _usage_entry(self, signature: str, capability: Mapping[str, Any]) -> Dict[str, Any]:
        usage = self.state["usage"].setdefault(
            signature,
            {
                "signature": signature,
                "capability_id": capability.get("id") or capability.get("name"),
                "kind": capability.get("kind") or "capability",
                "hit_count": 0,
                "rolling_window_hits": [],
                "last_used_cycle": None,
                "digest": content_digest(capability),
                "fingerprint": semantic_fingerprint(capability),
            },
        )
        return usage

    def record_hit(
        self,
        capability: Mapping[str, Any],
        cycle: int,
        *,
        auto_promote: bool = True,
        expected: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        signature = capability_signature(capability)
        digest = content_digest(capability)
        usage = self._usage_entry(signature, capability)
        window = max(1, int(self.config.get("rolling_window_cycles", 8)))
        hits = [
            int(item)
            for item in (usage.get("rolling_window_hits") or [])
            if int(cycle) - int(item) < window
        ]
        hits.append(int(cycle))
        usage.update(
            {
                "capability_id": capability.get("id") or capability.get("name"),
                "kind": capability.get("kind") or "capability",
                "hit_count": int(usage.get("hit_count", 0)) + 1,
                "rolling_window_hits": hits,
                "rolling_hits": len(hits),
                "last_used_cycle": int(cycle),
                "digest": digest,
                "fingerprint": semantic_fingerprint(capability),
            }
        )
        self._pending[signature] = copy.deepcopy(dict(capability))
        baked_entry = self.state["baked"].get(signature)
        if baked_entry is not None:
            baked_entry["hit_count"] = usage["hit_count"]
            baked_entry["rolling_window_hits"] = list(hits)
            baked_entry["rolling_hits"] = len(hits)
            baked_entry["last_used_cycle"] = int(cycle)
            return {
                "promoted": False,
                "already_baked": True,
                "signature": signature,
                "hit_count": usage["hit_count"],
                "rolling_hits": len(hits),
            }
        if not auto_promote:
            return {
                "promoted": False,
                "reason": "auto_promote_disabled",
                "signature": signature,
                "hit_count": usage["hit_count"],
                "rolling_hits": len(hits),
            }
        return self.maybe_promote(capability, cycle, expected=expected)

    def maybe_promote(
        self,
        capability: Mapping[str, Any],
        cycle: int,
        *,
        expected: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        signature = capability_signature(capability)
        digest = content_digest(capability)
        usage = self.state["usage"].get(signature) or self._usage_entry(signature, capability)
        window = max(1, int(self.config.get("rolling_window_cycles", 8)))
        recent = [
            int(item)
            for item in (usage.get("rolling_window_hits") or [])
            if int(cycle) - int(item) < window
        ]
        min_hits = max(1, int(self.config.get("promotion_min_hits", 3)))
        if int(usage.get("hit_count", 0)) < min_hits or len(recent) < min_hits:
            return {
                "promoted": False,
                "reason": "insufficient_hits",
                "signature": signature,
                "hit_count": int(usage.get("hit_count", 0)),
                "rolling_hits": len(recent),
                "required": min_hits,
            }
        if capability.get("promotable") is False:
            return {
                "promoted": False,
                "reason": "non_promotable",
                "signature": signature,
            }
        if signature in self.state["baked"]:
            return {"promoted": False, "reason": "already_baked", "signature": signature}
        cooldown = self.state["cooldown_digests"].get(digest)
        if cooldown is not None and int(cycle) < int(cooldown.get("expires_cycle", 0)):
            self._counter("blocked_cooldown_promotions")
            return {
                "promoted": False,
                "reason": "cooldown_active",
                "signature": signature,
                "digest": digest,
                "expires_cycle": cooldown.get("expires_cycle"),
            }
        contract = self.semantic_contract(
            capability, expected=expected, existing=None
        )
        if not contract["ok"]:
            self._counter("blocked_drift_promotions")
            self.state["quarantined"].append(
                {
                    "signature": signature,
                    "digest": digest,
                    "capability_id": capability.get("id") or capability.get("name"),
                    "violations": list(contract["violations"]),
                    "fingerprint": dict(contract["fingerprint"]),
                    "cycle": int(cycle),
                    "at": _utc_now(),
                }
            )
            self.save(cycle)
            return {
                "promoted": False,
                "reason": "semantic_drift_quarantined",
                "signature": signature,
                "violations": list(contract["violations"]),
                "fingerprint": dict(contract["fingerprint"]),
            }

        payload = capability.get("payload")
        if payload is None:
            payload = capability.get("spec")
        if payload is None:
            payload = {
                k: v for k, v in capability.items() if k not in VOLATILE_KEYS
            }
        payload_bytes = len(_canonical(payload).encode("utf-8"))
        capacity_bytes = max(1, int(self.config.get("capacity_bytes", 262144)))
        max_slots = max(1, int(self.config.get("max_slots", 24)))
        if (
            len(self.state["baked"]) >= max_slots
            or self._baked_bytes() + payload_bytes > capacity_bytes
        ):
            self._compact_idle(cycle)
            if (
                len(self.state["baked"]) >= max_slots
                or self._baked_bytes() + payload_bytes > capacity_bytes
            ):
                # Evict the coldest baked item to make room (contract-gated).
                order = sorted(
                    self.state["baked"].items(),
                    key=lambda pair: int(pair[1].get("last_used_cycle", 0)),
                )
                for cold_sig, _entry in order:
                    if self._evict_entry(cold_sig, cycle, reason="capacity"):
                        break
                    if len(self.state["baked"]) < max_slots:
                        break
            if (
                len(self.state["baked"]) >= max_slots
                or self._baked_bytes() + payload_bytes > capacity_bytes
            ):
                self._counter("blocked_capacity_promotions")
                self.save(cycle)
                return {
                    "promoted": False,
                    "reason": "capacity_exceeded",
                    "signature": signature,
                    "payload_bytes": payload_bytes,
                    "baked_slots": len(self.state["baked"]),
                    "baked_bytes": self._baked_bytes(),
                }

        entry = {
            "signature": signature,
            "capability_id": capability.get("id") or capability.get("name"),
            "kind": capability.get("kind") or "capability",
            "digest": digest,
            "bytes": payload_bytes,
            "payload": payload,
            "spec": capability.get("spec"),
            "constraints": capability.get("constraints"),
            "axioms": list(capability.get("axioms") or []),
            "unit_signature": contract["fingerprint"]["unit_signature"],
            "logic_system": contract["fingerprint"]["logic_system"],
            "fingerprint": dict(contract["fingerprint"]),
            "hit_count": int(usage.get("hit_count", 0)),
            "rolling_window_hits": list(recent),
            "rolling_hits": len(recent),
            "last_used_cycle": int(cycle),
            "promoted_cycle": int(cycle),
            "promoted_at": _utc_now(),
        }
        for extra_key in (
            "counterexample_regressions",
            "parity_ok",
            "paired_parity_ok",
            "micro_solver_bounded",
        ):
            if extra_key in capability:
                entry[extra_key] = capability[extra_key]
        self.state["baked"][signature] = entry
        self._counter("promotions")
        self.save(cycle)
        return {
            "promoted": True,
            "signature": signature,
            "digest": digest,
            "bytes": payload_bytes,
            "baked_slots": len(self.state["baked"]),
            "baked_bytes": self._baked_bytes(),
            "fingerprint": dict(contract["fingerprint"]),
        }

    def _evict_entry(self, signature: str, cycle: int, *, reason: str = "manual") -> bool:
        entry = self.state["baked"].get(signature)
        if entry is None:
            return False
        stored_capability = {
            "id": entry.get("capability_id") or signature,
            "kind": entry.get("kind") or "capability",
            "spec": entry.get("spec"),
            "payload": entry.get("payload"),
            "constraints": entry.get("constraints"),
            "axioms": entry.get("axioms"),
            "unit_signature": entry.get("unit_signature"),
            "logic_system": entry.get("logic_system"),
        }
        contract = self.semantic_contract(
            stored_capability,
            expected={"fingerprint": entry.get("fingerprint") or {}},
        )
        if not contract["ok"]:
            self._counter("blocked_drift_evictions")
            self.state["quarantined"].append(
                {
                    "signature": signature,
                    "digest": entry.get("digest"),
                    "capability_id": entry.get("capability_id"),
                    "violations": list(contract["violations"]),
                    "operation": "eviction_blocked",
                    "cycle": int(cycle),
                    "at": _utc_now(),
                }
            )
            return False
        digest = str(entry.get("digest") or "")
        cooldown_cycles = max(0, int(self.config.get("cooldown_cycles", 8)))
        self.state["baked"].pop(signature, None)
        if digest:
            self.state["cooldown_digests"][digest] = {
                "digest": digest,
                "signature": signature,
                "evicted_cycle": int(cycle),
                "expires_cycle": int(cycle) + cooldown_cycles,
                "reason": reason,
            }
        self._counter("evictions")
        if reason == "idle":
            self._counter("idle_evictions")
        elif reason == "capacity":
            self._counter("capacity_evictions")
        return True

    def quarantine(
        self,
        capability: Mapping[str, Any],
        cycle: int,
        violations: list[str],
        *,
        reason: str = "quarantined",
    ) -> Dict[str, Any]:
        """Record a rejected/dishonest candidate without baking it."""
        signature = capability_signature(capability)
        digest = content_digest(capability)
        self._counter("quarantined_candidates")
        self.state["quarantined"].append(
            {
                "signature": signature,
                "digest": digest,
                "capability_id": capability.get("id") or capability.get("name"),
                "violations": [str(v) for v in violations],
                "operation": "quarantine",
                "reason": str(reason),
                "cycle": int(cycle),
                "at": _utc_now(),
            }
        )
        self.save(cycle)
        return {
            "quarantined": True,
            "signature": signature,
            "digest": digest,
            "violations": [str(v) for v in violations],
            "reason": str(reason),
            "baked_slots": len(self.state["baked"]),
            "quarantined_count": len(self.state["quarantined"]),
        }

    def evict(self, signature: str, cycle: int, *, reason: str = "manual") -> Dict[str, Any]:
        ok = self._evict_entry(signature, cycle, reason=reason)
        self.save(cycle)
        entry = self.state["baked"].get(signature)
        return {
            "evicted": bool(ok),
            "signature": signature,
            "reason": "evicted" if ok else ("not_found" if entry is None else "semantic_contract_failed"),
            "baked_slots": len(self.state["baked"]),
            "cooldown_digests": len(self.state["cooldown_digests"]),
            "adapter_pointer": dict(self.state.get("adapter_pointer") or {}),
        }

    def _compact_idle(self, cycle: int) -> int:
        idle_cycles = max(1, int(self.config.get("idle_cycles", 12)))
        evicted = 0
        for signature, entry in list(self.state["baked"].items()):
            last_used = int(entry.get("last_used_cycle", 0))
            if int(cycle) - last_used >= idle_cycles:
                if self._evict_entry(signature, cycle, reason="idle"):
                    evicted += 1
        return evicted

    def tick(self, cycle: int) -> Dict[str, Any]:
        """Purge expired ephemerals/cooldown digests and evict idle baked items."""
        expired = self.purge_expired_ephemerals(cycle)
        cooldown_removed = 0
        for digest, item in list(self.state["cooldown_digests"].items()):
            if int(cycle) >= int(item.get("expires_cycle", 0)):
                self.state["cooldown_digests"].pop(digest, None)
                cooldown_removed += 1
        idle_evicted = self._compact_idle(cycle)
        self.save(cycle)
        return {
            "cycle": int(cycle),
            "ephemerals_expired": expired,
            "idle_evicted": idle_evicted,
            "cooldown_digests_expired": cooldown_removed,
        }

    # ------------------------------------------------------------------
    # Ephemeral materialization + burn-after-use
    # ------------------------------------------------------------------

    def execute_ephemeral(
        self,
        capability: Mapping[str, Any],
        cycle: int,
        *,
        executor: Optional[Callable[[Dict[str, Any], Any], Any]] = None,
        task: Any = None,
        auto_promote: bool = True,
        expected: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Materialize, execute, and destroy one ephemeral capability variant."""
        signature = capability_signature(capability)
        digest = content_digest(capability)
        baked_entry = self.state["baked"].get(signature)
        if baked_entry is not None:
            execution = None
            if executor is not None:
                execution = executor(copy.deepcopy(dict(capability)), task)
            else:
                execution = {"ok": True, "executed": True, "baked": True, "task": task}
            promotion = self.record_hit(
                capability, cycle, auto_promote=auto_promote, expected=expected
            )
            self.save(cycle)
            return {
                "ok": True,
                "baked": True,
                "ephemeral": False,
                "slot": None,
                "destroyed": False,
                "signature": signature,
                "digest": digest,
                "execution": execution,
                "promotion": promotion,
                "active_ephemeral_slots": len(self._ephemeral_slots),
            }
        cooldown = self.state["cooldown_digests"].get(digest)
        if cooldown is not None and int(cycle) < int(cooldown.get("expires_cycle", 0)):
            self._counter("blocked_cooldown_promotions")
            self.save(cycle)
            return {
                "ok": False,
                "reason": "cooldown_active",
                "signature": signature,
                "digest": digest,
                "expires_cycle": cooldown.get("expires_cycle"),
                "active_ephemeral_slots": len(self._ephemeral_slots),
            }
        self._ensure_slot_capacity()
        self._slot_counter += 1
        slot_id = f"ephemeral-{self._slot_counter}"
        self._ephemeral_slots[slot_id] = {
            "slot_id": slot_id,
            "signature": signature,
            "digest": digest,
            "created_cycle": int(cycle),
            "capability": copy.deepcopy(dict(capability)),
        }
        self._counter("ephemeral_created")
        self._pending[signature] = copy.deepcopy(dict(capability))
        execution: Any = None
        try:
            if executor is not None:
                execution = executor(copy.deepcopy(dict(capability)), task)
            else:
                execution = {"ok": True, "executed": True, "ephemeral": True, "task": task}
        finally:
            self._purge_slot(slot_id)
        promotion = self.record_hit(
            capability, cycle, auto_promote=auto_promote, expected=expected
        )
        self.save(cycle)
        return {
            "ok": True,
            "baked": False,
            "ephemeral": True,
            "slot": slot_id,
            "destroyed": True,
            "signature": signature,
            "digest": digest,
            "execution": execution,
            "promotion": promotion,
            "active_ephemeral_slots": len(self._ephemeral_slots),
        }

    # ------------------------------------------------------------------
    # Summary
    # ------------------------------------------------------------------

    def summary(self) -> Dict[str, Any]:
        self._sync_adapter_pointer()
        counters = dict(self.state.get("counters") or {})
        baked = self.state.get("baked") or {}
        return {
            "version": 1,
            "schema_version": 1,
            "state_path": STATE_RELATIVE.as_posix(),
            "capacity_bytes": int(self.config.get("capacity_bytes", 262144)),
            "max_slots": int(self.config.get("max_slots", 24)),
            "baked_slots": len(baked),
            "baked_bytes": self._baked_bytes(),
            "baked_digests": sorted(str(e.get("digest") or "") for e in baked.values()),
            "ephemeral_created": int(counters.get("ephemeral_created", 0)),
            "ephemeral_destroyed": int(counters.get("ephemeral_destroyed", 0)),
            "ephemeral_expired": int(counters.get("ephemeral_expired", 0)),
            "active_ephemeral_slots": len(self._ephemeral_slots),
            "promotions": int(counters.get("promotions", 0)),
            "evictions": int(counters.get("evictions", 0)),
            "idle_evictions": int(counters.get("idle_evictions", 0)),
            "capacity_evictions": int(counters.get("capacity_evictions", 0)),
            "blocked_drift_promotions": int(counters.get("blocked_drift_promotions", 0)),
            "blocked_capacity_promotions": int(counters.get("blocked_capacity_promotions", 0)),
            "blocked_cooldown_promotions": int(counters.get("blocked_cooldown_promotions", 0)),
            "blocked_drift_evictions": int(counters.get("blocked_drift_evictions", 0)),
            "quarantined_candidates": int(counters.get("quarantined_candidates", 0)),
            "cooldown_digest_count": len(self.state.get("cooldown_digests") or {}),
            "quarantined_count": len(self.state.get("quarantined") or []),
            "quarantined_violations": sorted(
                {
                    str(v)
                    for entry in (self.state.get("quarantined") or [])
                    for v in (entry.get("violations") or [])
                }
            ),
            "adapter_pointer": dict(self.state.get("adapter_pointer") or {}),
            "rollback_pointer": dict(self.state.get("adapter_pointer") or {}),
            "last_cycle": int(self.state.get("last_cycle", 0) or 0),
        }


def summary(repo_root: Optional[Path | str] = None) -> Dict[str, Any]:
    """Read-only style summary helper used by telemetry hooks."""
    try:
        return WorkingSetManager(repo_root).summary()
    except Exception:
        return {
            "baked_slots": 0,
            "baked_bytes": 0,
            "promotions": 0,
            "evictions": 0,
            "blocked_drift_promotions": 0,
            "ephemeral_created": 0,
            "ephemeral_destroyed": 0,
            "adapter_pointer": {
                "active_adapter": "base",
                "previous_known_good_adapter": "base",
                "rollback_reason": None,
            },
        }
