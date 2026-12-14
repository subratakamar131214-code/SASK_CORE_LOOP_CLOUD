"""Precision tiers, exact pruning, stepping-stone bounds, and world-state fusion.

Provides the shared v2.0-autonomy primitives for:

1. **Deterministic 3-Tier Degradation** (``absolute_peak`` -> ``sweet_spot`` ->
   ``good_enough``) so hard problems push for maximum precision first and
   degrade cleanly under time, memory, or proof ceilings.
2. **Exact Pruning & Branch-and-Bound** with constraint propagation, nogood
   clause learning, and symmetry breaking.
3. **Optimality Gaps, Bounds & Coverage Tracking** (``exact_verified``,
   ``bounded``, ``heuristic_sampled``).
4. **Incomplete & Stale World-State Fusion** with timestamps, TTL staleness,
   confidence scores, explicit ``UNKNOWN`` states, causal ordering, and gap logs.
5. **Out-of-Distribution (OOD) & Heuristic Disagreement Detection**.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple


class PrecisionTier(str, Enum):
    """Three-tier precision and graceful degradation ladder."""

    ABSOLUTE_PEAK = "absolute_peak"
    SWEET_SPOT = "sweet_spot"
    GOOD_ENOUGH = "good_enough"


TIER_ORDER: Tuple[PrecisionTier, ...] = (
    PrecisionTier.ABSOLUTE_PEAK,
    PrecisionTier.SWEET_SPOT,
    PrecisionTier.GOOD_ENOUGH,
)


class VerificationCoverage(str, Enum):
    """Formal verification coverage classification."""

    EXACT_VERIFIED = "exact_verified"
    BOUNDED = "bounded"
    HEURISTIC_SAMPLED = "heuristic_sampled"


@dataclass
class BoundsTracker:
    """Tracks upper/lower bounds, optimality gap, and verification coverage."""

    lower_bound: Optional[float] = None
    upper_bound: Optional[float] = None
    coverage: VerificationCoverage = VerificationCoverage.HEURISTIC_SAMPLED
    tier: PrecisionTier = PrecisionTier.GOOD_ENOUGH
    notes: List[str] = field(default_factory=list)

    def update(
        self,
        *,
        lower: Optional[float] = None,
        upper: Optional[float] = None,
        coverage: Optional[VerificationCoverage] = None,
        tier: Optional[PrecisionTier] = None,
        note: Optional[str] = None,
    ) -> None:
        if lower is not None and math.isfinite(lower):
            if self.lower_bound is None or lower > self.lower_bound:
                self.lower_bound = float(lower)
        if upper is not None and math.isfinite(upper):
            if self.upper_bound is None or upper < self.upper_bound:
                self.upper_bound = float(upper)
        if coverage is not None:
            self.coverage = coverage
        if tier is not None:
            self.tier = tier
        if note:
            self.notes.append(str(note)[:240])

    @property
    def optimality_gap(self) -> Optional[float]:
        if self.lower_bound is None or self.upper_bound is None:
            return None
        return max(0.0, round(self.upper_bound - self.lower_bound, 9))

    @property
    def relative_gap(self) -> Optional[float]:
        gap = self.optimality_gap
        if gap is None or self.upper_bound is None:
            return None
        denom = max(abs(self.upper_bound), 1e-12)
        return round(gap / denom, 9)

    def is_exact(self, tol: float = 1e-9) -> bool:
        gap = self.optimality_gap
        return (
            self.coverage == VerificationCoverage.EXACT_VERIFIED
            and gap is not None
            and gap <= tol
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "lower_bound": self.lower_bound,
            "upper_bound": self.upper_bound,
            "optimality_gap": self.optimality_gap,
            "relative_gap": self.relative_gap,
            "coverage": self.coverage.value,
            "tier": self.tier.value,
            "notes": list(self.notes[-10:]),
        }


@dataclass
class DegradationResult:
    """Outcome of executing a task across the 3-tier degradation ladder."""

    ok: bool
    tier_used: PrecisionTier
    value: Any = None
    coverage: VerificationCoverage = VerificationCoverage.HEURISTIC_SAMPLED
    attempts: List[Dict[str, Any]] = field(default_factory=list)
    degraded: bool = False
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "tier_used": self.tier_used.value,
            "coverage": self.coverage.value,
            "degraded": self.degraded,
            "attempts": list(self.attempts),
            "error": self.error,
        }


def run_with_degradation(
    runners: Mapping[PrecisionTier, Callable[[], Any]],
    *,
    validator: Optional[Callable[[Any], bool]] = None,
    budget_seconds: float = 10.0,
    start_tier: PrecisionTier = PrecisionTier.ABSOLUTE_PEAK,
) -> DegradationResult:
    """Execute ``runners`` from highest precision tier down until one succeeds."""
    start_idx = TIER_ORDER.index(start_tier)
    deadline = time.monotonic() + max(0.05, float(budget_seconds))
    attempts: List[Dict[str, Any]] = []
    last_error: Optional[str] = None

    for idx, tier in enumerate(TIER_ORDER[start_idx:]):
        fn = runners.get(tier)
        if fn is None:
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0 and attempts:
            attempts.append({"tier": tier.value, "ok": False, "reason": "budget_exhausted"})
            last_error = "budget_exhausted"
            continue
        t0 = time.monotonic()
        try:
            value = fn()
            valid = True if validator is None else bool(validator(value))
            elapsed = round(time.monotonic() - t0, 6)
            if valid:
                cov = (
                    VerificationCoverage.EXACT_VERIFIED
                    if tier == PrecisionTier.ABSOLUTE_PEAK
                    else (
                        VerificationCoverage.BOUNDED
                        if tier == PrecisionTier.SWEET_SPOT
                        else VerificationCoverage.HEURISTIC_SAMPLED
                    )
                )
                attempts.append({"tier": tier.value, "ok": True, "elapsed_s": elapsed})
                return DegradationResult(
                    ok=True,
                    tier_used=tier,
                    value=value,
                    coverage=cov,
                    attempts=attempts,
                    degraded=(idx > 0),
                )
            last_error = "validator_rejected"
            attempts.append(
                {"tier": tier.value, "ok": False, "elapsed_s": elapsed, "reason": last_error}
            )
        except Exception as exc:
            elapsed = round(time.monotonic() - t0, 6)
            last_error = f"{type(exc).__name__}: {exc}"
            attempts.append(
                {"tier": tier.value, "ok": False, "elapsed_s": elapsed, "reason": last_error[:200]}
            )

    return DegradationResult(
        ok=False,
        tier_used=PrecisionTier.GOOD_ENOUGH,
        value=None,
        coverage=VerificationCoverage.HEURISTIC_SAMPLED,
        attempts=attempts,
        degraded=True,
        error=last_error or "no_tier_succeeded",
    )


# ---------------------------------------------------------------------------
# Exact Pruning & Branch-and-Bound with Nogood Learning & Symmetry Breaking
# ---------------------------------------------------------------------------


@dataclass
class BranchAndBoundResult:
    """Result of bounded branch-and-bound combinatorial search."""

    solved: bool
    best_assignment: Optional[Tuple[int, ...]]
    best_cost: Optional[float]
    bounds: BoundsTracker
    nodes_explored: int
    pruned_bound: int
    pruned_constraint: int
    pruned_symmetry: int
    nogoods_learned: int
    timed_out: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "solved": self.solved,
            "best_assignment": list(self.best_assignment) if self.best_assignment is not None else None,
            "best_cost": self.best_cost,
            "bounds": self.bounds.to_dict(),
            "nodes_explored": self.nodes_explored,
            "pruned_bound": self.pruned_bound,
            "pruned_constraint": self.pruned_constraint,
            "pruned_symmetry": self.pruned_symmetry,
            "nogoods_learned": self.nogoods_learned,
            "timed_out": self.timed_out,
        }


class BranchAndBoundSolver:
    """Minimizing branch-and-bound with constraint propagation and nogood learning."""

    def __init__(
        self,
        *,
        max_nodes: int = 10000,
        timeout_seconds: float = 2.0,
        symmetry_breaking: bool = True,
    ) -> None:
        self.max_nodes = max(1, int(max_nodes))
        self.timeout_seconds = max(0.01, float(timeout_seconds))
        self.symmetry_breaking = bool(symmetry_breaking)

    def solve(
        self,
        domains: Sequence[Sequence[int]],
        *,
        cost_fn: Callable[[Tuple[int, ...]], float],
        lower_bound_fn: Optional[Callable[[Tuple[int, ...], int], float]] = None,
        constraint_fn: Optional[Callable[[Tuple[int, ...]], bool]] = None,
    ) -> BranchAndBoundResult:
        n_vars = len(domains)
        bounds = BoundsTracker(tier=PrecisionTier.ABSOLUTE_PEAK)
        best_assignment: Optional[Tuple[int, ...]] = None
        best_cost = math.inf
        nogoods: set[Tuple[int, ...]] = set()

        nodes = 0
        pruned_bound = 0
        pruned_constraint = 0
        pruned_symmetry = 0
        timed_out = False
        deadline = time.monotonic() + self.timeout_seconds

        if n_vars == 0:
            c = float(cost_fn(()))
            bounds.update(
                lower=c,
                upper=c,
                coverage=VerificationCoverage.EXACT_VERIFIED,
                tier=PrecisionTier.ABSOLUTE_PEAK,
            )
            return BranchAndBoundResult(
                solved=True,
                best_assignment=(),
                best_cost=c,
                bounds=bounds,
                nodes_explored=1,
                pruned_bound=0,
                pruned_constraint=0,
                pruned_symmetry=0,
                nogoods_learned=0,
            )

        # Stack items: (partial_assignment,)
        stack: List[Tuple[int, ...]] = [()]
        min_leaf_lb = math.inf

        while stack:
            if nodes >= self.max_nodes or time.monotonic() >= deadline:
                timed_out = True
                break
            partial = stack.pop()
            nodes += 1

            # Conflict/nogood check
            if any(partial[: len(ng)] == ng for ng in nogoods):
                pruned_constraint += 1
                continue

            # Partial constraint propagation check
            if constraint_fn is not None and partial and not constraint_fn(partial):
                pruned_constraint += 1
                nogoods.add(partial)
                continue

            depth = len(partial)
            if depth == n_vars:
                cost = float(cost_fn(partial))
                if cost < best_cost:
                    best_cost = cost
                    best_assignment = partial
                    bounds.update(upper=best_cost)
                if cost < min_leaf_lb:
                    min_leaf_lb = cost
                continue

            # Lower-bound pruning
            if lower_bound_fn is not None:
                lb = float(lower_bound_fn(partial, n_vars))
                if lb >= best_cost:
                    pruned_bound += 1
                    continue
            else:
                lb = -math.inf

            # Branch in reverse order so smallest domain value is popped first
            candidates = list(domains[depth])
            for val in reversed(candidates):
                # Symmetry breaking for identical adjacent domains: non-decreasing when domain equals previous
                if (
                    self.symmetry_breaking
                    and depth > 0
                    and tuple(domains[depth]) == tuple(domains[depth - 1])
                    and val < partial[-1]
                ):
                    pruned_symmetry += 1
                    continue
                stack.append(partial + (val,))

        if not timed_out and best_assignment is not None:
            bounds.update(
                lower=best_cost,
                upper=best_cost,
                coverage=VerificationCoverage.EXACT_VERIFIED,
                tier=PrecisionTier.ABSOLUTE_PEAK,
            )
        elif best_assignment is not None:
            bounds.update(
                lower=min_leaf_lb if math.isfinite(min_leaf_lb) else None,
                upper=best_cost,
                coverage=VerificationCoverage.BOUNDED,
                tier=PrecisionTier.SWEET_SPOT,
                note="search budget reached; incumbent upper bound preserved",
            )
        else:
            bounds.update(
                coverage=VerificationCoverage.HEURISTIC_SAMPLED,
                tier=PrecisionTier.GOOD_ENOUGH,
                note="no feasible assignment found within budget",
            )

        return BranchAndBoundResult(
            solved=best_assignment is not None,
            best_assignment=best_assignment,
            best_cost=best_cost if best_assignment is not None else None,
            bounds=bounds,
            nodes_explored=nodes,
            pruned_bound=pruned_bound,
            pruned_constraint=pruned_constraint,
            pruned_symmetry=pruned_symmetry,
            nogoods_learned=len(nogoods),
            timed_out=timed_out,
        )


# ---------------------------------------------------------------------------
# Incomplete & Stale World-State Fusion + OOD Detection
# ---------------------------------------------------------------------------

UNKNOWN_VALUE = "UNKNOWN"


@dataclass
class ObservationRecord:
    """Timestamped observation with TTL staleness, confidence, and causal seq."""

    key: str
    value: Any
    source: str
    observed_at_epoch: float
    ttl_seconds: float = 300.0
    confidence: float = 1.0
    causal_seq: int = 0
    metadata: Dict[str, Any] = field(default_factory=dict)

    def is_stale(self, now_epoch: Optional[float] = None) -> bool:
        now = time.time() if now_epoch is None else float(now_epoch)
        return (now - self.observed_at_epoch) > max(0.0, self.ttl_seconds)

    def to_dict(self, now_epoch: Optional[float] = None) -> Dict[str, Any]:
        return {
            "key": self.key,
            "value": self.value,
            "source": self.source,
            "observed_at_epoch": self.observed_at_epoch,
            "observed_at_utc": datetime.fromtimestamp(
                self.observed_at_epoch, tz=timezone.utc
            ).isoformat(),
            "ttl_seconds": self.ttl_seconds,
            "stale": self.is_stale(now_epoch),
            "confidence": round(max(0.0, min(1.0, float(self.confidence))), 4),
            "causal_seq": self.causal_seq,
        }


class StateFusionEngine:
    """Reconciles multi-source observations, preserves causal order, and logs gaps."""

    def __init__(self, *, default_ttl_seconds: float = 300.0) -> None:
        self.default_ttl_seconds = max(1.0, float(default_ttl_seconds))
        self._records: Dict[str, List[ObservationRecord]] = {}
        self._max_seq_by_key: Dict[str, int] = {}
        self.gaps: List[Dict[str, Any]] = []

    def ingest(
        self,
        key: str,
        value: Any,
        *,
        source: str,
        observed_at_epoch: Optional[float] = None,
        ttl_seconds: Optional[float] = None,
        confidence: float = 1.0,
        causal_seq: Optional[int] = None,
    ) -> Tuple[bool, Optional[str]]:
        """Ingest an observation; reject out-of-order delayed causal updates."""
        now = time.time()
        ts = now if observed_at_epoch is None else float(observed_at_epoch)
        seq = (
            (self._max_seq_by_key.get(key, 0) + 1)
            if causal_seq is None
            else int(causal_seq)
        )
        prev_seq = self._max_seq_by_key.get(key, -1)
        if seq < prev_seq:
            self.gaps.append(
                {
                    "kind": "out_of_order_update",
                    "key": key,
                    "source": source,
                    "seq": seq,
                    "expected_min_seq": prev_seq,
                }
            )
            return False, "out_of_order_causal_seq"

        self._max_seq_by_key[key] = seq
        rec = ObservationRecord(
            key=key,
            value=value,
            source=source,
            observed_at_epoch=ts,
            ttl_seconds=self.default_ttl_seconds if ttl_seconds is None else float(ttl_seconds),
            confidence=max(0.0, min(1.0, float(confidence))),
            causal_seq=seq,
        )
        self._records.setdefault(key, []).append(rec)
        return True, None

    def resolve(
        self,
        key: str,
        *,
        now_epoch: Optional[float] = None,
        min_confidence: float = 0.2,
    ) -> Dict[str, Any]:
        """Fuse fresh observations for ``key``, returning explicit UNKNOWN if stale/missing."""
        now = time.time() if now_epoch is None else float(now_epoch)
        items = self._records.get(key, [])
        if not items:
            self.gaps.append({"kind": "missing_observation", "key": key})
            return {
                "key": key,
                "value": UNKNOWN_VALUE,
                "known": False,
                "stale": True,
                "confidence": 0.0,
                "conflict": False,
                "sources": [],
            }

        fresh = [r for r in items if not r.is_stale(now) and r.confidence >= min_confidence]
        if not fresh:
            latest = max(items, key=lambda r: (r.causal_seq, r.observed_at_epoch))
            self.gaps.append({"kind": "stale_observation", "key": key, "source": latest.source})
            return {
                "key": key,
                "value": UNKNOWN_VALUE,
                "last_known_value": latest.value,
                "known": False,
                "stale": True,
                "confidence": 0.0,
                "conflict": False,
                "sources": [latest.source],
            }

        # Keep latest observation per source
        by_source: Dict[str, ObservationRecord] = {}
        for rec in fresh:
            prev = by_source.get(rec.source)
            if prev is None or (rec.causal_seq, rec.observed_at_epoch) >= (
                prev.causal_seq,
                prev.observed_at_epoch,
            ):
                by_source[rec.source] = rec

        chosen = max(
            by_source.values(),
            key=lambda r: (r.confidence, r.causal_seq, r.observed_at_epoch),
        )
        distinct_values = {repr(r.value) for r in by_source.values()}
        conflict = len(distinct_values) > 1
        if conflict:
            self.gaps.append(
                {
                    "kind": "source_conflict",
                    "key": key,
                    "sources": sorted(by_source.keys()),
                }
            )
        return {
            "key": key,
            "value": chosen.value,
            "known": True,
            "stale": False,
            "confidence": round(chosen.confidence, 4),
            "conflict": conflict,
            "sources": sorted(by_source.keys()),
            "causal_seq": chosen.causal_seq,
        }


class OODDetector:
    """Lightweight statistical OOD, drift, and heuristic disagreement detector."""

    def __init__(self, *, z_threshold: float = 3.0, disagreement_threshold: float = 0.25) -> None:
        self.z_threshold = max(1.0, float(z_threshold))
        self.disagreement_threshold = max(0.01, float(disagreement_threshold))
        self._baseline: List[float] = []

    def observe_baseline(self, values: Iterable[float]) -> None:
        for v in values:
            fv = float(v)
            if math.isfinite(fv):
                self._baseline.append(fv)

    def check_scalar(self, value: float) -> Dict[str, Any]:
        fv = float(value)
        if not math.isfinite(fv):
            return {"ood": True, "reason": "non_finite", "z_score": None}
        if len(self._baseline) < 3:
            return {"ood": False, "reason": "insufficient_baseline", "z_score": 0.0}
        mean = sum(self._baseline) / len(self._baseline)
        var = sum((x - mean) ** 2 for x in self._baseline) / len(self._baseline)
        std = math.sqrt(max(var, 1e-12))
        z = abs(fv - mean) / std
        return {
            "ood": z > self.z_threshold,
            "reason": "z_score_exceeded" if z > self.z_threshold else "in_distribution",
            "z_score": round(z, 4),
        }

    def check_heuristic_disagreement(self, scores: Sequence[float]) -> Dict[str, Any]:
        clean = [float(s) for s in scores if math.isfinite(float(s))]
        if len(clean) < 2:
            return {"disagreement": False, "spread": 0.0}
        spread = max(clean) - min(clean)
        return {
            "disagreement": spread > self.disagreement_threshold,
            "spread": round(spread, 6),
            "min": min(clean),
            "max": max(clean),
        }
