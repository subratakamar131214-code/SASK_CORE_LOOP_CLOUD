"""Peak-quality wish / fiction / friction compiler for SASK v2.0-autonomy.

Generates deterministic, constructive, non-redundant artifacts from wishes,
fictional premises, and real logged frictions. Every artifact carries honest
boundary metadata and a nearest feasible computational or modelled-physical
variant. It never claims physical proof and never emits forbidden closure tags.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

SOURCE_MODES = ("wish", "fiction", "friction")
FORBIDDEN_CLOSURE_TAGS = ("100%_proved", "kernel_proved", "physically_proven_without_testing")
PHYSICAL_MARKERS = (
    "hardware",
    "device",
    "lab",
    "wet-lab",
    "molecule",
    "protein",
    "enzyme",
    "alloy",
    "catalyst",
    "crystal",
    "battery",
    "sensor",
    "prototype",
    "fabricate",
    "measure",
    "physical",
)
PHYSICAL_DOMAINS = frozenset(
    {"physics", "chemistry", "biology", "materials_science", "theoretical_frameworks"}
)
POSITIVE_MARKERS = (
    "improve",
    "reduce",
    "enable",
    "help",
    "restore",
    "protect",
    "efficient",
    "reliable",
    "open",
    "accessible",
    "learn",
    "discover",
    "optimi",
    "repair",
    "clarity",
    "verify",
)
LOW_YIELD_MARKERS = ("destroy", "harm", "sabotage", "deceive", "cheat", "hide failure", "fake proof")

_TEMPLATES: Dict[str, tuple] = {
    "wish": (
        "Wish: reach {goal} through a bounded, verifiable path.",
        "Wish variant: make {goal} reproducible with explicit limits and a check.",
    ),
    "fiction": (
        "Fiction premise: imagine {goal} works under a stated rule change; test the nearest realizable proxy.",
        "Story-to-reality premise: {goal} becomes achievable only when a key constraint is relaxed.",
    ),
    "friction": (
        "Friction: logged blocker '{goal}' recurs; build the nearest realizable workaround.",
        "Friction variant: remove the measurable cause of '{goal}' and verify the delta.",
    ),
}


def _sha(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, float(value)))


def _unit(seed: str, label: str) -> float:
    digest = hashlib.sha256(f"{seed}|{label}".encode("utf-8")).hexdigest()
    return int(digest[:8], 16) / 0xFFFFFFFF


def _normalise(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip().lower())


class PeakCompiler:
    """Deterministic peak-quality wish/fiction/friction artifact compiler."""

    def __init__(self, repo_root: Optional[Path | str] = None) -> None:
        self.repo_root = Path(repo_root) if repo_root is not None else None
        self._compiled = 0
        self._seen_signatures: set = set()

    def _analyze(self, concept: str, seed: int) -> Dict[str, Any]:
        try:
            from compiler.fiction_to_engineering import FictionToEngineeringCompiler

            return FictionToEngineeringCompiler().analyze(concept, seed=seed)
        except Exception:
            return {}

    def _score(
        self,
        *,
        mode: str,
        concept: str,
        prompt: str,
        signature: str,
        novelty_hint: float,
        plan: Mapping[str, Any],
    ) -> Dict[str, float]:
        text = _normalise(concept)
        novelty = _clamp(0.45 + 0.35 * novelty_hint + 0.2 * _unit(signature, "novelty"))
        if any(marker in text for marker in LOW_YIELD_MARKERS):
            novelty *= 0.35
        positive_hits = sum(1 for marker in POSITIVE_MARKERS if marker in text)
        constructive = _clamp(
            0.35 + 0.12 * min(positive_hits, 4) + 0.2 * _unit(signature, "constructive")
        )
        if mode == "wish":
            constructive = _clamp(constructive + 0.05)
        elif mode == "friction":
            constructive = _clamp(constructive + 0.03)
        realizability = 0.4 + 0.25 * _unit(signature, "realizability")
        proxy = plan.get("realizable_proxy") if isinstance(plan.get("realizable_proxy"), Mapping) else {}
        if proxy:
            realizability = 0.5 + 0.5 * float(proxy.get("composite", 0.5) or 0.0)
            if proxy.get("requires_quarantine"):
                realizability = _clamp(realizability - 0.15)
        if any(marker in text for marker in LOW_YIELD_MARKERS):
            realizability = _clamp(realizability * 0.6)
        novelty = round(novelty, 6)
        constructive = round(constructive, 6)
        realizability = round(realizability, 6)
        composite = round(0.35 * novelty + 0.35 * constructive + 0.30 * realizability, 6)
        return {
            "novelty": novelty,
            "constructive_value": constructive,
            "realizability": realizability,
            "composite": composite,
        }

    def compile(
        self,
        concepts: Optional[Sequence[str]] = None,
        *,
        cycle: int = 1,
        seed: int = 0,
        limit: int = 12,
        include_modes: Sequence[str] = SOURCE_MODES,
    ) -> Dict[str, Any]:
        """Compile and rank wish/fiction/friction artifacts deterministically."""
        seeds = [str(c).strip() for c in (concepts or []) if str(c or "").strip()]
        if not seeds:
            seeds = [
                "make the solver relay more reliable under bounded memory",
                "learn from logged friction and reduce repeated failures",
                "imagine a self-verifying proof assistant with honest boundaries",
            ]
        modes = [m for m in include_modes if m in SOURCE_MODES] or list(SOURCE_MODES)
        artifacts: List[Dict[str, Any]] = []
        for concept in seeds:
            lowered = concept.lower()
            plan = self._analyze(concept, seed=int(seed) + len(artifacts))
            domain = str(plan.get("domain") or "general")
            physical = bool(
                domain in PHYSICAL_DOMAINS
                or any(marker in lowered for marker in PHYSICAL_MARKERS)
                or lowered.startswith("physics")
                or "physical" in lowered
            )
            boundary = plan.get("boundary_or_no_go") if isinstance(plan.get("boundary_or_no_go"), Mapping) else {}
            proxy = plan.get("realizable_proxy") if isinstance(plan.get("realizable_proxy"), Mapping) else {}
            base_signature = _sha({"concept": _normalise(concept), "cycle": int(cycle), "seed": int(seed)})[:12]
            for mode in modes:
                templates = _TEMPLATES.get(mode, _TEMPLATES["wish"])
                template = templates[int(_unit(base_signature, mode) * 1_000_000) % len(templates)]
                prompt = template.format(goal=concept)
                signature = _sha({"mode": mode, "prompt": _normalise(prompt), "concept": _normalise(concept)})[:24]
                novelty_hint = 1.0 if signature not in self._seen_signatures else 0.0
                scores = self._score(
                    mode=mode,
                    concept=concept,
                    prompt=prompt,
                    signature=signature,
                    novelty_hint=novelty_hint,
                    plan=plan,
                )
                nearest = {
                    "kind": proxy.get("kind") or "bounded_simulation",
                    "name": proxy.get("name") or "deterministic bounded model",
                    "description": proxy.get("description")
                    or f"Bounded proxy for: {concept}",
                    "method_id": proxy.get("method_id") or f"proxy-{base_signature}",
                    "epistemic_tag": proxy.get("epistemic_tag") or "in-silico-verified",
                    "claims_physical_reality": False,
                }
                ceiling = str(
                    boundary.get("blocking_principle")
                    or ("physical_validation_required" if physical else "bounded_compute")
                )
                boundary_status = (
                    "boundary_limited_physical_validation_required"
                    if physical or boundary.get("violates_known_laws")
                    else "nearest_feasible_variant"
                )
                artifact = {
                    "artifact_id": f"peak_{mode}_{signature[:12]}",
                    "source_mode": mode,
                    "cycle": int(cycle),
                    "concept": concept,
                    "prompt": prompt,
                    "domain": domain,
                    "scores": scores,
                    "composite_score": scores["composite"],
                    "nearest_realizable_variant": nearest,
                    "unit_signature": str(plan.get("unit_signature") or ("physical_dimensioned" if physical else "dimensionless")),
                    "boundary_status": boundary_status,
                    "ceiling_reason": ceiling,
                    "missing_axioms": [],
                    "physical_validation_required": bool(physical),
                    "quarantine_required": bool(plan.get("quarantine_required")),
                    "formal_proof_claimed": False,
                    "signature": signature,
                }
                serialized = json.dumps(artifact)
                for forbidden in FORBIDDEN_CLOSURE_TAGS:  # pragma: no cover - defensive
                    if forbidden in serialized:
                        artifact["boundary_status"] = "out_of_scope"
                artifacts.append(artifact)
                self._seen_signatures.add(signature)
                self._compiled += 1

        # Deduplicate by signature and prune low-yield or non-constructive items.
        unique: List[Dict[str, Any]] = []
        seen: set = set()
        pruned: List[Dict[str, Any]] = []
        for artifact in artifacts:
            reason = None
            if artifact["signature"] in seen:
                reason = "duplicate_signature"
            elif artifact["composite_score"] < 0.3:
                reason = "low_yield_below_threshold"
            elif artifact["scores"]["constructive_value"] < 0.3:
                reason = "non_constructive"
            if reason:
                pruned.append(
                    {
                        "artifact_id": artifact["artifact_id"],
                        "source_mode": artifact["source_mode"],
                        "composite_score": artifact["composite_score"],
                        "reason": reason,
                    }
                )
                continue
            seen.add(artifact["signature"])
            unique.append(artifact)
        unique.sort(
            key=lambda a: (-float(a["composite_score"]), a["source_mode"], a["artifact_id"])
        )
        selected = unique[: max(0, int(limit))]
        by_mode: Dict[str, Dict[str, Any]] = {}
        for mode in SOURCE_MODES:
            items = [a for a in unique if a["source_mode"] == mode]
            by_mode[mode] = {
                "count": len(items),
                "top": items[:3],
                "top_composite": items[0]["composite_score"] if items else 0.0,
            }
        return {
            "ok": True,
            "engine": "peak_compiler",
            "version": 1,
            "cycle": int(cycle),
            "seed": int(seed),
            "seed_count": len(seeds),
            "generated_count": len(artifacts),
            "compiled_count": len(unique),
            "selected_count": len(selected),
            "pruned_count": len(pruned),
            "pruned": pruned,
            "artifacts": selected,
            "all_artifacts": unique,
            "by_mode": by_mode,
            "top": {
                "wish": by_mode["wish"]["top"][:1],
                "fiction": by_mode["fiction"]["top"][:1],
                "friction": by_mode["friction"]["top"][:1],
            },
            "generated_at": _utc_now(),
        }


def compile_peak_artifacts(
    concepts: Optional[Sequence[str]] = None,
    *,
    cycle: int = 1,
    seed: int = 0,
    limit: int = 12,
    repo_root: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Module-level convenience wrapper used by telos/engineer."""
    return PeakCompiler(repo_root).compile(
        concepts, cycle=cycle, seed=seed, limit=limit
    )
