"""Recursive mutation and recovery loop.

Provides deterministic failure shrinking (delta-debugging / bisect) and
counterexample clustering. Clusters feed ``core.fence_ledger.FenceLedger`` as
negative-cache entries. The loop never edits test or oracle files; the optional
oracle guard is consulted before writing any artefact.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "Counterexample",
    "delta_debug",
    "bisect_failure",
    "shrink_sequence",
    "cluster_counterexamples",
    "RecoveryLoop",
]


def _stable_id(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


@dataclass
class Counterexample:
    """One observed failure plus its minimal failing input."""

    input: Any
    error: str = ""
    labels: List[str] = field(default_factory=list)
    shrunk: bool = False
    attempts: int = 0

    def __post_init__(self) -> None:
        self.labels = sorted({str(label) for label in self.labels if str(label).strip()})

    @property
    def signature(self) -> str:
        kind = self.error.split(":", 1)[0].strip().lower() if self.error else "failure"
        return _stable_id({"kind": kind, "labels": self.labels})

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": _stable_id({"input": self.input, "error": self.error, "labels": self.labels}),
            "signature": self.signature,
            "input": self.input,
            "error": self.error,
            "labels": list(self.labels),
            "shrunk": self.shrunk,
            "attempts": self.attempts,
        }


def shrink_sequence(
    items: Sequence[Any],
    still_fails: Callable[[List[Any]], bool],
    *,
    max_attempts: int = 1000,
) -> Tuple[List[Any], int]:
    """Deterministic ddmin-style shrinker for a failing sequence.

    Returns ``(minimal_items, attempts)``. If the input does not fail on its
    own, the sequence is returned unchanged with zero attempts.
    """
    current = list(items)
    attempts = 0
    if not current or not bool(still_fails(current)):
        return current, attempts
    n = 2
    while len(current) >= 2 and attempts < max_attempts:
        chunks = [current[i::n] for i in range(n)]
        reduced = False
        for chunk in chunks:
            if not chunk or chunk == current:
                continue
            attempts += 1
            if bool(still_fails(chunk)):
                current = chunk
                n = max(n - 1, 2)
                reduced = True
                break
            if attempts >= max_attempts:
                break
        if not reduced:
            for index in range(len(current) - 1, -1, -1):
                if attempts >= max_attempts:
                    break
                candidate = current[:index] + current[index + 1:]
                attempts += 1
                if candidate and bool(still_fails(candidate)):
                    current = candidate
                    reduced = True
                    break
        if not reduced:
            if n >= len(current):
                break
            n = min(n * 2, len(current))
    return current, attempts


def bisect_failure(
    items: Sequence[Any],
    still_fails: Callable[[List[Any]], bool],
    *,
    max_attempts: int = 1000,
) -> Optional[Any]:
    """Deterministic bisect to a single failing item, or ``None``."""
    current = list(items)
    attempts = 0
    if not current or not bool(still_fails(current)):
        return None
    while len(current) > 1 and attempts < max_attempts:
        mid = len(current) // 2
        left, right = current[:mid], current[mid:]
        attempts += 1
        if bool(still_fails(left)):
            current = left
        elif bool(still_fails(right)):
            current = right
        else:
            # Both halves pass alone: return a failing pair representative.
            current = left[:1] + right[:1]
            break
    return current[0] if current else None


def delta_debug(
    input_value: Any,
    still_fails: Callable[[Any], bool],
    *,
    max_attempts: int = 1000,
) -> Dict[str, Any]:
    """Delta-debug a string, list, dict, or scalar input deterministically."""
    attempts = 0
    if not bool(still_fails(input_value)):
        return {"input": input_value, "shrunk": False, "attempts": 0, "changed": False}
    if isinstance(input_value, str):
        minimal, attempts = shrink_sequence(list(input_value), lambda items: still_fails("".join(items)), max_attempts=max_attempts)
        result: Any = "".join(minimal)
    elif isinstance(input_value, (list, tuple)):
        minimal, attempts = shrink_sequence(list(input_value), lambda items: still_fails(items), max_attempts=max_attempts)
        result = type(input_value)(minimal) if isinstance(input_value, tuple) else minimal
    elif isinstance(input_value, dict):
        keys = sorted(input_value)
        minimal_keys, attempts = shrink_sequence(keys, lambda ks: still_fails({k: input_value[k] for k in ks}), max_attempts=max_attempts)
        result = {key: input_value[key] for key in minimal_keys}
    else:
        result = input_value
    return {
        "input": result,
        "shrunk": result != input_value,
        "attempts": attempts,
        "changed": result != input_value,
    }


def cluster_counterexamples(
    counterexamples: Iterable[Mapping[str, Any] | Counterexample],
) -> List[Dict[str, Any]]:
    """Group counterexamples by deterministic failure signature."""
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for item in counterexamples:
        if isinstance(item, Counterexample):
            payload = item.to_dict()
        else:
            payload = dict(item)
            error = str(payload.get("error") or "")
            labels = sorted({str(x) for x in (payload.get("labels") or [])})
            signature = payload.get("signature") or _stable_id(
                {"kind": error.split(":", 1)[0].strip().lower() if error else "failure", "labels": labels}
            )
            payload["signature"] = signature
        groups.setdefault(str(payload["signature"]), []).append(payload)
    clusters: List[Dict[str, Any]] = []
    for signature in sorted(groups):
        items = groups[signature]
        labels = sorted({label for entry in items for label in (entry.get("labels") or [])})
        errors = sorted({str(entry.get("error") or "") for entry in items})
        clusters.append(
            {
                "signature": signature,
                "count": len(items),
                "labels": labels,
                "errors": errors,
                "representative": items[0],
                "members": items,
            }
        )
    clusters.sort(key=lambda cluster: (-cluster["count"], cluster["signature"]))
    return clusters


class RecoveryLoop:
    """Deterministic shrink + cluster loop that records fences."""

    def __init__(
        self,
        *,
        repo_root: Optional[Any] = None,
        fence_ledger: Any = None,
        oracle_guard: Any = None,
        dry_run: bool = False,
    ) -> None:
        self.repo_root = repo_root
        self.dry_run = bool(dry_run)
        self.oracle_guard = oracle_guard
        if fence_ledger is None and repo_root is not None:
            try:
                from core.fence_ledger import FenceLedger  # type: ignore[import]

                fence_ledger = FenceLedger(repo_root=repo_root, dry_run=dry_run)
            except Exception:
                fence_ledger = None
        self.fence_ledger = fence_ledger
        self._counterexamples: List[Counterexample] = []

    # -- guard ---------------------------------------------------------
    def _path_allowed(self, path: Any) -> bool:
        if self.oracle_guard is None or path is None:
            return True
        decision = self.oracle_guard.check_write(path)
        return bool(decision.get("allowed", True)) and not decision.get("blocked", False)

    # -- shrinking -----------------------------------------------------
    def shrink(
        self,
        input_value: Any,
        still_fails: Callable[[Any], bool],
        *,
        error: str = "",
        labels: Optional[Sequence[str]] = None,
        target_path: Any = None,
    ) -> Dict[str, Any]:
        """Shrink one failing input; refuses to touch protected test paths."""
        if target_path is not None and not self._path_allowed(target_path):
            return {
                "ok": False,
                "blocked": True,
                "reason": "protected_test_or_oracle_path",
                "input": input_value,
                "attempts": 0,
            }
        debug = delta_debug(input_value, still_fails)
        record = Counterexample(
            input=debug["input"],
            error=error,
            labels=list(labels or []),
            shrunk=bool(debug["shrunk"]),
            attempts=int(debug["attempts"]),
        )
        self._counterexamples.append(record)
        return {
            "ok": True,
            "blocked": False,
            "original": input_value,
            "input": record.input,
            "shrunk": record.shrunk,
            "attempts": record.attempts,
            "signature": record.signature,
            "counterexample": record.to_dict(),
        }

    def add_counterexample(
        self,
        input_value: Any,
        *,
        error: str = "",
        labels: Optional[Sequence[str]] = None,
    ) -> Counterexample:
        record = Counterexample(input=input_value, error=str(error), labels=list(labels or []))
        self._counterexamples.append(record)
        return record

    # -- clustering ----------------------------------------------------
    def clusters(self) -> List[Dict[str, Any]]:
        return cluster_counterexamples(self._counterexamples)

    # -- fence ledger feed --------------------------------------------
    def record_to_fence_ledger(self) -> List[Dict[str, Any]]:
        """Write one fence entry per counterexample cluster."""
        if self.fence_ledger is None:
            return []
        written: List[Dict[str, Any]] = []
        for cluster in self.clusters():
            signature = str(cluster["signature"])
            rep = cluster["representative"]
            labels = ", ".join(cluster["labels"]) or "unlabelled"
            try:
                entry = self.fence_ledger.record_boundary(
                    blocking_principle=f"recovery counterexample cluster ({labels})",
                    signature_hash=signature,
                    source_module="core/recovery_loop.py",
                    status="watch",
                    value_tier="low" if cluster["count"] == 1 else "medium",
                    reopen_triggers=[
                        "new_oracle_or_micro_engine",
                        "model_upgrade",
                        "corroborated_telemetry_shift",
                        "human_assumption_relaxation",
                    ],
                    outcome_kind="negative_cache",
                    metadata={
                        "cluster_size": cluster["count"],
                        "errors": cluster["errors"],
                        "labels": cluster["labels"],
                        "representative": rep,
                    },
                )
            except Exception:
                continue
            written.append(
                {
                    "fence_id": entry.get("fence_id") if isinstance(entry, Mapping) else None,
                    "signature": signature,
                    "cluster_size": cluster["count"],
                }
            )
        return written

    def run(
        self,
        input_value: Any,
        still_fails: Callable[[Any], bool],
        *,
        error: str = "",
        labels: Optional[Sequence[str]] = None,
        target_path: Any = None,
    ) -> Dict[str, Any]:
        """Shrink, cluster, and record fences in one deterministic pass."""
        result = self.shrink(
            input_value,
            still_fails,
            error=error,
            labels=labels,
            target_path=target_path,
        )
        if not result.get("ok"):
            return {**result, "fences": [], "clusters": self.clusters()}
        fences = self.record_to_fence_ledger()
        return {**result, "fences": fences, "clusters": self.clusters()}
