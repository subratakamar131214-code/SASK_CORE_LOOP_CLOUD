"""Quality-diversity / MAP-Elites helpers for candidate diversification.

These utilities are deterministic and dependency-free. They sit before any
LLM expansion step so that cheap candidates cover distinct behavioural niches
before expensive generation is attempted.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "Elite",
    "MAPElitesArchive",
    "ParameterSweep",
    "BayesianSweep",
    "diversify_candidates",
    "candidate_descriptors",
]


def _slug(value: Any) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")
    return text or "generic"


def _clamp01(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if math.isnan(number):
        return 0.0
    return max(0.0, min(1.0, number))


def _digest(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def candidate_descriptors(spec: Mapping[str, Any]) -> Tuple[str, ...]:
    """Extract deterministic niche descriptors from a candidate spec."""
    return (
        _slug(spec.get("scale") or "default"),
        _slug(spec.get("constraint_twist") or spec.get("twist") or "none"),
        _slug(spec.get("failure_mode") or "none"),
        _slug(spec.get("tradeoff_tier") or spec.get("tier") or "default"),
    )


def _niche_key(descriptors: Mapping[str, Any]) -> str:
    if not descriptors:
        return "default"
    parts = [f"{key}={_slug(value)}" for key, value in sorted(descriptors.items())]
    return "|".join(parts)


@dataclass
class Elite:
    id: str
    niche: str
    score: float
    payload: Dict[str, Any]
    descriptors: Dict[str, Any] = field(default_factory=dict)
    novelty: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "niche": self.niche,
            "score": round(float(self.score), 6),
            "novelty": round(float(self.novelty), 6),
            "descriptors": dict(self.descriptors),
            "payload": dict(self.payload),
        }


class MAPElitesArchive:
    """In-memory MAP-Elites archive: one elite per behavioural niche.

    The archive keeps the highest-scoring candidate in each niche. A candidate
    with a never-seen niche is always kept, even when its scalar score is low.
    """

    def __init__(self, *, per_niche: int = 1) -> None:
        self.per_niche = max(1, int(per_niche))
        self._buckets: Dict[str, List[Elite]] = {}
        self._seen_signatures: set = set()

    def __len__(self) -> int:
        return sum(len(items) for items in self._buckets.values())

    def niche_count(self) -> int:
        return len(self._buckets)

    def insert(
        self,
        payload: Mapping[str, Any],
        score: Any,
        *,
        descriptors: Optional[Mapping[str, Any]] = None,
        candidate_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        desc = dict(descriptors or {})
        if not desc:
            tuple_desc = candidate_descriptors(payload)
            desc = {
                "scale": tuple_desc[0],
                "twist": tuple_desc[1],
                "failure_mode": tuple_desc[2],
                "tier": tuple_desc[3],
            }
        niche = _niche_key(desc)
        signature = _digest(dict(payload))
        if signature in self._seen_signatures:
            return {"status": "duplicate", "niche": niche}
        self._seen_signatures.add(signature)
        cid = candidate_id or signature[:12]
        value = _clamp01(score)
        # Novelty is higher when the niche has never been occupied.
        novelty = 1.0 if niche not in self._buckets else 0.0
        elite = Elite(
            id=str(cid),
            niche=niche,
            score=value,
            payload=dict(payload),
            descriptors=desc,
            novelty=novelty,
        )
        bucket = self._buckets.setdefault(niche, [])
        if len(bucket) < self.per_niche:
            bucket.append(elite)
            bucket.sort(key=lambda item: (-item.score, item.id))
            return {"status": "inserted", "niche": niche, "id": elite.id, "score": elite.score}
        worst = bucket[-1]
        if (value, elite.id) > (worst.score, worst.id):
            bucket[-1] = elite
            bucket.sort(key=lambda item: (-item.score, item.id))
            return {"status": "replaced", "niche": niche, "id": elite.id, "evicted": worst.id}
        return {"status": "dominated", "niche": niche, "best_score": worst.score}

    def elites(self) -> List[Elite]:
        items: List[Elite] = []
        for key in sorted(self._buckets):
            items.extend(self._buckets[key])
        return items

    def stats(self) -> Dict[str, Any]:
        elites = self.elites()
        return {
            "entries": len(elites),
            "niches": len(self._buckets),
            "best_score": round(max((e.score for e in elites), default=0.0), 6),
        }


class ParameterSweep:
    """Deterministic Cartesian / low-discrepancy parameter sweeps."""

    def __init__(self, space: Mapping[str, Sequence[Any]]) -> None:
        if not isinstance(space, Mapping) or not space:
            raise ValueError("space must be a non-empty mapping")
        self.space: Dict[str, List[Any]] = {}
        for key in sorted(space):
            values = list(space[key])
            if not values:
                raise ValueError(f"parameter {key!r} has no values")
            self.space[str(key)] = values

    def grid(self, max_points: Optional[int] = None) -> List[Dict[str, Any]]:
        points: List[Dict[str, Any]] = [{}]
        for key in sorted(self.space):
            points = [
                {**point, key: value}
                for point in points
                for value in self.space[key]
            ]
        if max_points is not None:
            points = points[: max(0, int(max_points))]
        return points

    def latin_hypercube(self, n: int, *, seed: str = "sask") -> List[Dict[str, Any]]:
        """Deterministic stratified sample (no global RNG state)."""
        count = max(1, int(n))
        keys = sorted(self.space)
        points: List[Dict[str, Any]] = [{} for _ in range(count)]
        for key in keys:
            values = self.space[key]
            ordered = sorted(
                values,
                key=lambda value, k=key: _digest({"seed": seed, "key": k, "value": value}),
            )
            for index in range(count):
                points[index][key] = ordered[(index * len(ordered)) // count]
        return points

    def random_sample(self, n: int, *, seed: int = 0) -> List[Dict[str, Any]]:
        """Deterministic hash-driven sample with replacement."""
        keys = sorted(self.space)
        result: List[Dict[str, Any]] = []
        for index in range(max(0, int(n))):
            point: Dict[str, Any] = {}
            for key in keys:
                values = self.space[key]
                digest = _digest({"seed": seed, "index": index, "key": key})
                point[key] = values[int(digest[:8], 16) % len(values)]
            result.append(point)
        return result


class BayesianSweep:
    """Lightweight deterministic UCB bandit over discrete parameter arms."""

    def __init__(self, arms: Sequence[Mapping[str, Any]], *, exploration: float = 1.0) -> None:
        if not arms:
            raise ValueError("at least one arm is required")
        self.arms = [dict(arm) for arm in arms]
        self.exploration = float(exploration)
        self._stats: Dict[int, List[float]] = {i: [0.0, 0.0] for i in range(len(self.arms))}

    def update(self, index: int, reward: Any) -> None:
        if index not in self._stats:
            raise IndexError(f"unknown arm index: {index}")
        total, count = self._stats[index]
        self._stats[index] = [total + _clamp01(reward), count + 1.0]

    def suggest(self) -> Dict[str, Any]:
        total_pulls = sum(count for _, count in self._stats.values())
        best_index = 0
        best_value = -1.0
        for index in sorted(self._stats):
            total, count = self._stats[index]
            if count == 0:
                ucb = float("inf")
            else:
                mean = total / count
                bonus = self.exploration * math.sqrt(math.log(max(2.0, total_pulls + 1.0)) / count)
                ucb = mean + bonus
            if ucb > best_value:
                best_value = ucb
                best_index = index
        return {"index": best_index, "arm": dict(self.arms[best_index]), "ucb": best_value}


def diversify_candidates(
    candidates: Sequence[Mapping[str, Any]],
    *,
    score_fn: Callable[[Mapping[str, Any]], float],
    limit: Optional[int] = None,
    archive: Optional[MAPElitesArchive] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Archive candidates by niche and return a diverse ranked ordering.

    One elite per niche comes first, sorted by score. Remaining candidates are
    appended afterwards by score so no candidate is lost.
    """
    owns_archive = archive is None
    qd = archive if archive is not None else MAPElitesArchive(per_niche=1)
    scored: List[Tuple[float, int, Dict[str, Any]]] = []
    for index, candidate in enumerate(candidates):
        payload = dict(candidate)
        score = _clamp01(score_fn(payload))
        qd.insert(payload, score)
        scored.append((score, index, payload))
    elite_ids = {elite.id for elite in qd.elites()}
    elites: List[Dict[str, Any]] = []
    rest: List[Tuple[float, int, Dict[str, Any]]] = []
    for score, index, payload in scored:
        cid = _digest(payload)[:12]
        if cid in elite_ids and not any(payload is item for item in elites):
            elites.append(payload)
        else:
            rest.append((score, index, payload))
    elites.sort(key=lambda item: (-_clamp01(score_fn(item)), _digest(item)))
    rest.sort(key=lambda entry: (-entry[0], entry[1]))
    ordered = elites + [entry[2] for entry in rest]
    if limit is not None:
        ordered = ordered[: max(0, int(limit))]
    stats = qd.stats()
    stats["ordered"] = len(ordered)
    stats["persisted"] = not owns_archive and archive is not None
    return ordered, stats
