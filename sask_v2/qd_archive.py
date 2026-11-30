"""Quality-diversity stepping-stone archive (MAP-Elites pattern).

Candidates are indexed by behavioural/structural niche descriptors rather than a
single scalar score. Lower-scoring variants survive when they occupy a niche or
carry a mechanism the archive has never seen, which keeps the search open-ended
instead of collapsing onto one linear hill-climb.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

SCHEMA_VERSION = 1
DEFAULT_RELATIVE_PATH = "archive/stepping_stones.json"
PER_NICHE_LIMIT = 3
_FORBIDDEN_PREFIXES = ("ip_quarantine/", "artifacts/private_candidates/", "sask_v2/state/")
_FORBIDDEN_NAMES = frozenset(
    {
        "verify.py",
        "scale_orchestrator.py",
        "novelty_vault.py",
        "cycle_telemetry.py",
        "sask_v2/boundary.py",
        "sask_v2/supervisor.py",
    }
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _slug(text: str, limit: int = 48) -> str:
    cleaned = "".join(ch.lower() if ch.isalnum() else "-" for ch in str(text))
    parts = [part for part in cleaned.split("-") if part]
    return "-".join(parts)[:limit] or "generic"


def _clamp01(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(1.0, number))


def normalize_descriptors(descriptors: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    source = descriptors or {}
    tools = sorted({_slug(str(item)) for item in (source.get("tool_pattern") or [])})
    return {
        "abstraction_depth": max(0, int(source.get("abstraction_depth") or 0)),
        "paradigm": _slug(str(source.get("paradigm") or "generic")),
        "tool_pattern": tools,
        "compute_profile": _slug(str(source.get("compute_profile") or "balanced")),
    }


def niche_key(descriptors: Optional[Dict[str, Any]]) -> str:
    niche = normalize_descriptors(descriptors)
    tools = "+".join(niche["tool_pattern"]) or "none"
    return f"{niche['abstraction_depth']:02d}|{niche['paradigm']}|{tools}|{niche['compute_profile']}"


@dataclass
class Variant:
    id: str
    source: str
    score: float
    niche: Dict[str, Any]
    mechanisms: List[str] = field(default_factory=list)
    parents: List[str] = field(default_factory=list)
    novelty: float = 0.0
    created_at: str = field(default_factory=_utc_now)

    @property
    def niche_key(self) -> str:
        return niche_key(self.niche)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "score": round(float(self.score), 6),
            "niche": self.niche,
            "mechanisms": list(self.mechanisms),
            "parents": list(self.parents),
            "novelty": round(float(self.novelty), 6),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Variant":
        return cls(
            id=str(data.get("id", "")),
            source=str(data.get("source", "")),
            score=_clamp01(data.get("score", 0.0)),
            niche=normalize_descriptors(data.get("niche") or {}),
            mechanisms=sorted({str(item) for item in (data.get("mechanisms") or [])}),
            parents=sorted({str(item) for item in (data.get("parents") or [])}),
            novelty=_clamp01(data.get("novelty", 0.0)),
            created_at=str(data.get("created_at") or _utc_now()),
        )


class SteppingStoneArchive:
    """Disk-backed MAP-Elites archive with deterministic insertion and mating."""

    def __init__(
        self,
        root: Optional[Path | str] = None,
        path: Optional[Path | str] = None,
        max_entries: int = 128,
        per_niche: int = PER_NICHE_LIMIT,
    ) -> None:
        self.root = Path(root).resolve() if root is not None else Path(__file__).resolve().parent.parent
        self.path = Path(path).resolve() if path is not None else (self.root / DEFAULT_RELATIVE_PATH)
        self._assert_safe_path(self.path)
        self.max_entries = max(8, int(max_entries))
        self.per_niche = max(1, int(per_niche))
        self._lock = threading.RLock()
        self._variants: Dict[str, Variant] = {}
        self._load()

    # -- persistence ---------------------------------------------------

    def _assert_safe_path(self, path: Path) -> None:
        try:
            rel = path.relative_to(self.root).as_posix()
        except ValueError:
            return  # explicit external path (tests / scratch dirs)
        if rel in _FORBIDDEN_NAMES or any(rel.startswith(prefix) for prefix in _FORBIDDEN_PREFIXES):
            raise ValueError(f"archive path is inside a protected zone: {rel}")

    def _load(self) -> None:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        variants = payload.get("variants") if isinstance(payload, dict) else None
        if not isinstance(variants, list):
            return
        for entry in variants:
            if not isinstance(entry, dict):
                continue
            variant = Variant.from_dict(entry)
            if variant.id:
                self._variants[variant.id] = variant

    def save(self) -> Path:
        with self._lock:
            document = {
                "schema": SCHEMA_VERSION,
                "updated_at": _utc_now(),
                "variants": [
                    self._variants[key].to_dict() for key in sorted(self._variants)
                ],
            }
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
            tmp.write_text(
                json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(tmp, self.path)
        return self.path

    # -- queries -------------------------------------------------------

    def __len__(self) -> int:
        return len(self._variants)

    def all(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [self._variants[key].to_dict() for key in sorted(self._variants)]

    def best(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            if not self._variants:
                return None
            winner = max(self._variants.values(), key=lambda item: (item.score, item.id))
            return winner.to_dict()

    def niche_map(self) -> Dict[str, List[str]]:
        with self._lock:
            mapping: Dict[str, List[str]] = {}
            for variant in self._variants.values():
                mapping.setdefault(variant.niche_key, []).append(variant.id)
            return {key: sorted(ids) for key, ids in sorted(mapping.items())}

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            niches = self.niche_map()
            best = max((item.score for item in self._variants.values()), default=0.0)
            return {
                "entries": len(self._variants),
                "niches": len(niches),
                "best_score": round(float(best), 6),
                "max_entries": self.max_entries,
                "per_niche": self.per_niche,
            }

    def distance(self, left: Variant, right: Variant) -> float:
        if left.id == right.id:
            return 0.0
        if left.niche_key == right.niche_key:
            return 0.0
        score = 1.0
        if left.niche["paradigm"] == right.niche["paradigm"]:
            score -= 0.15
        if left.niche["compute_profile"] == right.niche["compute_profile"]:
            score -= 0.15
        depth_gap = abs(left.niche["abstraction_depth"] - right.niche["abstraction_depth"])
        score -= min(depth_gap, 10) / 10.0 * 0.2
        left_tools = set(left.niche["tool_pattern"])
        right_tools = set(right.niche["tool_pattern"])
        union = left_tools | right_tools
        if union:
            score -= 0.2 * (1.0 - len(left_tools & right_tools) / len(union))
        return round(max(0.0, min(1.0, score)), 6)

    # -- insertion -----------------------------------------------------

    def _evict_one(self, protect: Optional[str] = None) -> Optional[str]:
        candidates = [item for item in self._variants.values() if item.id != protect]
        if not candidates:
            return None
        counts = {key: len(ids) for key, ids in self.niche_map().items()}
        shared = [item for item in candidates if counts.get(item.niche_key, 0) > 1]
        pool = shared or candidates
        victim = min(pool, key=lambda item: (item.score + 0.1 * item.novelty, item.id))
        self._variants.pop(victim.id, None)
        return victim.id

    def insert(
        self,
        source: str,
        score: Any,
        descriptors: Optional[Dict[str, Any]],
        mechanisms: Optional[Iterable[str]] = None,
        parents: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        niche = normalize_descriptors(descriptors)
        key = niche_key(niche)
        mech = sorted({_slug(str(item)) for item in (mechanisms or []) if str(item).strip()})
        variant_id = _digest({"source": source, "niche": niche, "mechanisms": mech})[:16]
        value = _clamp01(score)
        with self._lock:
            if variant_id in self._variants:
                return {"status": "duplicate", "id": variant_id, "niche": key}
            same_niche = [item for item in self._variants.values() if item.niche_key == key]
            best_score = max((item.score for item in same_niche), default=0.0)
            known = {name for item in self._variants.values() for name in item.mechanisms}
            novel = [name for name in mech if name not in known]
            novelty = (len(novel) / len(mech)) if mech else 0.0
            if same_niche and value <= best_score and not novel:
                return {
                    "status": "dominated",
                    "id": variant_id,
                    "niche": key,
                    "best_score": round(best_score, 6),
                }
            variant = Variant(
                id=variant_id,
                source=str(source),
                score=value,
                niche=niche,
                mechanisms=mech,
                parents=sorted({str(item) for item in (parents or [])}),
                novelty=novelty,
            )
            self._variants[variant_id] = variant
            evicted: List[str] = []
            while sum(1 for item in self._variants.values() if item.niche_key == key) > self.per_niche:
                victim = self._evict_one(protect=variant_id)
                if victim is None:
                    break
                evicted.append(victim)
            while len(self._variants) > self.max_entries:
                victim = self._evict_one(protect=variant_id)
                if victim is None:
                    break
                evicted.append(victim)
            self.save()
            return {
                "status": "inserted" if not evicted else "inserted_evicted",
                "id": variant_id,
                "niche": key,
                "score": round(value, 6),
                "novelty": round(novelty, 6),
                "evicted": evicted,
            }

    # -- cross-pollination ---------------------------------------------

    def cross_pollinate(self, limit: int = 2) -> List[Dict[str, Any]]:
        """Mate high-scoring variants with structurally distant archive niches."""
        count = max(0, int(limit))
        if count == 0 or len(self._variants) < 2:
            return []
        with self._lock:
            entries = sorted(
                self._variants.values(), key=lambda item: (-item.score, item.id)
            )
            proposals: List[Dict[str, Any]] = []
            seen: set = set()
            for anchor in entries:
                if len(proposals) >= count:
                    break
                partner = max(
                    (item for item in entries if item.id != anchor.id),
                    key=lambda item: (self.distance(anchor, item), item.score),
                    default=None,
                )
                if partner is None:
                    continue
                pair = frozenset((anchor.id, partner.id))
                if pair in seen:
                    continue
                seen.add(pair)
                mechanisms = sorted(set(anchor.mechanisms) | set(partner.mechanisms))
                proposals.append(
                    {
                        "strategy": "cross_pollination",
                        "parents": [anchor.id, partner.id],
                        "distance": self.distance(anchor, partner),
                        "score_hint": round(max(anchor.score, partner.score), 6),
                        "mechanisms": mechanisms,
                        "niche": normalize_descriptors(
                            {
                                "abstraction_depth": max(
                                    anchor.niche["abstraction_depth"],
                                    partner.niche["abstraction_depth"],
                                ),
                                "paradigm": f"{anchor.niche['paradigm']}+{partner.niche['paradigm']}",
                                "tool_pattern": sorted(
                                    set(anchor.niche["tool_pattern"])
                                    | set(partner.niche["tool_pattern"])
                                ),
                                "compute_profile": anchor.niche["compute_profile"]
                                if anchor.score >= partner.score
                                else partner.niche["compute_profile"],
                            }
                        ),
                        "rationale": (
                            f"merge {anchor.niche['paradigm']} with distant "
                            f"{partner.niche['paradigm']} niche"
                        ),
                    }
                )
            return proposals
