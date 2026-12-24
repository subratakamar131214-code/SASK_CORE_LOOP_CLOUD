"""Structural cross-domain memory and quality-diversity archive."""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from sask_v2.qd_archive import (
    SteppingStoneArchive,
    Variant,
    niche_key,
    normalize_descriptors,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _slug(text: str, limit: int = 48) -> str:
    cleaned = "".join(ch.lower() if ch.isalnum() else "-" for ch in str(text))
    parts = [part for part in cleaned.split("-") if part]
    return "-".join(parts)[:limit] or "generic"


@dataclass
class StructuralArtifact:
    id: str
    source: str
    score: float
    inputs_invariants: List[str] = field(default_factory=list)
    bottleneck_class: str = "unknown"
    tradeoff_vector: List[float] = field(default_factory=list)
    verified_lemmas_or_primitives: List[str] = field(default_factory=list)
    known_failure_boundaries: List[str] = field(default_factory=list)
    niche: Dict[str, Any] = field(default_factory=dict)
    mechanisms: List[str] = field(default_factory=list)
    parents: List[str] = field(default_factory=list)
    created_at: str = field(default_factory=_utc_now)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "score": round(float(self.score), 6),
            "inputs_invariants": list(self.inputs_invariants),
            "bottleneck_class": self.bottleneck_class,
            "tradeoff_vector": [round(float(x), 6) for x in self.tradeoff_vector],
            "verified_lemmas_or_primitives": list(self.verified_lemmas_or_primitives),
            "known_failure_boundaries": list(self.known_failure_boundaries),
            "niche": self.niche,
            "mechanisms": list(self.mechanisms),
            "parents": list(self.parents),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "StructuralArtifact":
        return cls(
            id=str(data.get("id", "")),
            source=str(data.get("source", "")),
            score=float(data.get("score", 0.0)),
            inputs_invariants=[str(x) for x in (data.get("inputs_invariants") or [])],
            bottleneck_class=str(data.get("bottleneck_class") or "unknown"),
            tradeoff_vector=[float(x) for x in (data.get("tradeoff_vector") or [])],
            verified_lemmas_or_primitives=[str(x) for x in (data.get("verified_lemmas_or_primitives") or [])],
            known_failure_boundaries=[str(x) for x in (data.get("known_failure_boundaries") or [])],
            niche=dict(data.get("niche") or {}),
            mechanisms=[str(x) for x in (data.get("mechanisms") or [])],
            parents=[str(x) for x in (data.get("parents") or [])],
            created_at=str(data.get("created_at") or _utc_now()),
        )


class StructuralQDArchive:
    """Archive of verified artifacts with structural cross-domain querying."""

    def __init__(
        self,
        root: Optional[Path | str] = None,
        path: Optional[Path | str] = None,
        max_entries: int = 256,
    ) -> None:
        self.root = Path(root).resolve() if root is not None else Path.cwd()
        self.path = Path(path).resolve() if path is not None else (self.root / "archive" / "structural_qd.json")
        self.max_entries = max(8, int(max_entries))
        self._lock = threading.RLock()
        self._artifacts: Dict[str, StructuralArtifact] = {}
        self._base_archive = SteppingStoneArchive(root=self.root, path=self.root / "archive" / "stepping_stones.json")
        self._load()

    def _load(self) -> None:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        rows = payload.get("artifacts") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return
        for row in rows:
            if isinstance(row, dict):
                artifact = StructuralArtifact.from_dict(row)
                if artifact.id:
                    self._artifacts[artifact.id] = artifact

    def _save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            document = {
                "schema": 1,
                "updated_at": _utc_now(),
                "artifacts": [self._artifacts[key].to_dict() for key in sorted(self._artifacts)],
            }
            tmp = self.path.with_name(f".{self.path.name}.{__import__('os').getpid()}.tmp")
            tmp.write_text(json.dumps(document, indent=2, sort_keys=True), encoding="utf-8")
            __import__("os").replace(tmp, self.path)

    def insert_verified_artifact(
        self,
        source: str,
        score: float,
        *,
        inputs_invariants: Optional[Sequence[str]] = None,
        bottleneck_class: str = "unknown",
        tradeoff_vector: Optional[Sequence[float]] = None,
        verified_lemmas_or_primitives: Optional[Sequence[str]] = None,
        known_failure_boundaries: Optional[Sequence[str]] = None,
        descriptors: Optional[Mapping[str, Any]] = None,
        mechanisms: Optional[Sequence[str]] = None,
        parents: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        artifact_id = hashlib.sha256(json.dumps({
            "source": source,
            "invariants": list(inputs_invariants or []),
            "bottleneck": bottleneck_class,
            "tradeoff": list(tradeoff_vector or []),
            "lemmas": list(verified_lemmas_or_primitives or []),
            "boundaries": list(known_failure_boundaries or []),
        }, sort_keys=True).encode("utf-8")).hexdigest()[:16]
        artifact = StructuralArtifact(
            id=artifact_id,
            source=str(source),
            score=float(score),
            inputs_invariants=[str(x) for x in (inputs_invariants or [])],
            bottleneck_class=str(bottleneck_class or "unknown"),
            tradeoff_vector=[float(x) for x in (tradeoff_vector or [])],
            verified_lemmas_or_primitives=[str(x) for x in (verified_lemmas_or_primitives or [])],
            known_failure_boundaries=[str(x) for x in (known_failure_boundaries or [])],
            niche=normalize_descriptors(dict(descriptors or {})),
            mechanisms=[_slug(str(x)) for x in (mechanisms or [])],
            parents=[str(x) for x in (parents or [])],
        )
        with self._lock:
            self._artifacts[artifact_id] = artifact
            # Mirror into base MAP-Elites archive for compatibility.
            self._base_archive.insert(
                source=source,
                score=score,
                descriptors=artifact.niche,
                mechanisms=artifact.verified_lemmas_or_primitives or artifact.mechanisms,
                parents=artifact.parents,
            )
            if len(self._artifacts) > self.max_entries:
                victim = min(self._artifacts.values(), key=lambda a: (a.score, a.id))
                self._artifacts.pop(victim.id, None)
            self._save()
        return {"status": "inserted", "id": artifact_id, "bottleneck_class": artifact.bottleneck_class}

    def query_isomorphic(
        self,
        *,
        inputs_invariants: Optional[Sequence[str]] = None,
        bottleneck_class: Optional[str] = None,
        tradeoff_vector: Optional[Sequence[float]] = None,
    ) -> List[Dict[str, Any]]:
        """Return structurally isomorphic archived solutions."""
        wanted_invariants = set(inputs_invariants or [])
        wanted_bottleneck = bottleneck_class
        results = []
        for artifact in self._artifacts.values():
            if wanted_bottleneck and artifact.bottleneck_class != wanted_bottleneck:
                continue
            if wanted_invariants and not (wanted_invariants & set(artifact.inputs_invariants)):
                continue
            if tradeoff_vector:
                # Cosine-ish simple distance.
                if len(tradeoff_vector) == len(artifact.tradeoff_vector) and tradeoff_vector:
                    dist = sum((float(a) - float(b)) ** 2 for a, b in zip(tradeoff_vector, artifact.tradeoff_vector)) ** 0.5
                else:
                    dist = 1.0
            else:
                dist = 0.0
            results.append({"artifact": artifact.to_dict(), "distance": round(dist, 6)})
        results.sort(key=lambda item: (item["distance"], -item["artifact"]["score"]))
        return results

    def query_on_stall(self, failure_key: str, bottleneck_class: Optional[str] = None) -> List[Dict[str, Any]]:
        return self.query_isomorphic(bottleneck_class=bottleneck_class or failure_key)

    def mutate_winners(self, limit: int = 2) -> List[Dict[str, Any]]:
        """Mutate/cross-pollinate distinct archived winners."""
        winners = sorted(self._artifacts.values(), key=lambda a: (-a.score, a.id))[:max(2, limit + 1)]
        proposals = []
        for i in range(min(limit, len(winners) - 1)):
            left = winners[i]
            right = winners[(i + 1) % len(winners)]
            if left.id == right.id:
                continue
            proposals.append({
                "strategy": "structural_cross_pollination",
                "parents": [left.id, right.id],
                "bottleneck_class": left.bottleneck_class,
                "tradeoff_vector": [round((a + b) / 2.0, 6) for a, b in zip(left.tradeoff_vector, right.tradeoff_vector)] if left.tradeoff_vector and right.tradeoff_vector else left.tradeoff_vector or right.tradeoff_vector,
                "verified_lemmas_or_primitives": sorted(set(left.verified_lemmas_or_primitives) | set(right.verified_lemmas_or_primitives)),
                "known_failure_boundaries": sorted(set(left.known_failure_boundaries) | set(right.known_failure_boundaries)),
                "score_hint": round(max(left.score, right.score), 6),
            })
        return proposals

    def cross_pollinate(self, limit: int = 2) -> List[Dict[str, Any]]:
        return self.mutate_winners(limit=limit)

    def all(self) -> List[Dict[str, Any]]:
        return [a.to_dict() for a in sorted(self._artifacts.values(), key=lambda a: a.id)]

    def stats(self) -> Dict[str, Any]:
        return {"entries": len(self._artifacts), "bottleneck_classes": sorted({a.bottleneck_class for a in self._artifacts.values()})}

    # Compatibility with base archive API.
    def insert(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return self.insert_verified_artifact(
            source=kwargs.get("source", "variant"),
            score=kwargs.get("score", 0.0),
            descriptors=kwargs.get("descriptors"),
            mechanisms=kwargs.get("mechanisms"),
            parents=kwargs.get("parents"),
        )


# Aliases
QDArchive = StructuralQDArchive
StructuralArchive = StructuralQDArchive
CrossDomainArchive = StructuralQDArchive
VerifiedSkillArchive = StructuralQDArchive
def create_qd_archive(*args: Any, **kwargs: Any) -> StructuralQDArchive:
    return StructuralQDArchive(*args, **kwargs)