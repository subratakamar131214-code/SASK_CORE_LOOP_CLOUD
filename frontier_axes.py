"""Extensible multi-axis frontier registry for SASK v2.0-autonomy.

This module holds one deterministic, dependency-free registry of domains and
breadth/depth axes. It supports:

* auto-discovery of new domains/axes from goals, telemetry, and prompts,
* deterministic hypothesis generation and structural cross-domain connections,
* bounded pruning/quarantine of redundant, circular, or low-yield working-set
  candidates (audit log only; no file is deleted, renamed, or moved),
* bounded paradox/boundary stress-testing with explicit ``boundary_status``,
  ``ceiling_reason``, ``missing_axioms`` and minimal witnesses.

Heavy provers and simulators are never downloaded or invoked here. Every
physical-domain output keeps ``physical_validation_required: true``.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent
AUDIT_RELATIVE = Path("state") / "frontier_axis_audit.json"
MAX_AUTO_DISCOVERED = 64
HORIZON_MODE = "regulative_absolute_asymptotic"
REGULATIVE_HORIZON_NOTE = "never_reached_asymptotic_ceiling_no_closure"
REGULATIVE_FORBIDDEN_TAGS = (
    "achieved absolute",
    "achieved_absolute",
    "absolute achieved",
    "100%_proved",
    "kernel_proved",
    "physically_proven_without_testing",
)


def regulative_horizon_metadata(
    breadth: int = 0,
    depth: int = 0,
    synthesis: int = 0,
) -> Dict[str, Any]:
    """Return a deterministic, non-closing regulative-horizon gap metric.

    The gap is always strictly positive for finite breadth/depth/synthesis, so
    no artifact can claim the absolute horizon was reached.
    """
    denominator = 1.0 + max(0, int(breadth)) + max(0, int(depth)) + max(0, int(synthesis))
    gap = round(1.0 / denominator, 6)
    return {
        "horizon_mode": HORIZON_MODE,
        "horizon_gap": gap if gap > 0 else 0.000001,
        "regulative_horizon": REGULATIVE_HORIZON_NOTE,
        "non_closing": True,
        "absolute_achieved": False,
        "forbidden_closure_tags": list(REGULATIVE_FORBIDDEN_TAGS),
    }

PHYSICAL_DOMAINS = frozenset(
    {
        "physics",
        "materials_science",
        "chemistry",
        "biology",
        "theoretical_frameworks",
        "engineering",
    }
)

# Base domain registry: each domain declares keywords, structural motifs, and
# breadth/depth axes. The registry is extensible at runtime.
BASE_DOMAINS: Dict[str, Dict[str, Any]] = {
    "mathematics": {
        "keywords": ("math", "theorem", "proof", "lemma", "algebra", "topology", "analysis", "number"),
        "motifs": ("symmetry", "invariance", "conservation", "duality", "recursion", "scaling"),
        "axes": ("algebraic_structure", "analytic_limit", "combinatorial_search", "logical_foundation"),
    },
    "physics": {
        "keywords": ("physics", "quantum", "thermo", "relativity", "field", "particle", "mechanics"),
        "motifs": ("conservation", "symmetry", "scaling", "causality", "entropy", "wave"),
        "axes": ("scale_regime", "conservation_law", "symmetry_breaking", "measurement_boundary"),
    },
    "theoretical_frameworks": {
        "keywords": ("framework", "theory", "paradigm", "ontology", "meta-model", "formalism"),
        "motifs": ("duality", "invariance", "emergence", "causality", "recursion"),
        "axes": ("axiom_choice", "model_bridge", "falsifiability", "scope_boundary"),
    },
    "materials_science": {
        "keywords": ("materials", "alloy", "crystal", "lattice", "polymer", "ceramic", "microstructure"),
        "motifs": ("scaling", "phase_transition", "conservation", "symmetry", "defect"),
        "axes": ("composition_space", "processing_path", "microstructure_scale", "property_tradeoff"),
    },
    "chemistry": {
        "keywords": ("chemistry", "molecule", "reaction", "catalyst", "synthesis", "bond", "solvent"),
        "motifs": ("equilibrium", "conservation", "catalysis", "symmetry", "pathway"),
        "axes": ("reaction_network", "selectivity", "thermodynamic_limit", "kinetic_control"),
    },
    "biology": {
        "keywords": ("biology", "cell", "protein", "gene", "genome", "organism", "protein", "enzyme"),
        "motifs": ("feedback", "emergence", "scaling", "information", "adaptation"),
        "axes": ("molecular_scale", "network_dynamics", "evolutionary_pressure", "assay_boundary"),
    },
    "imagination": {
        "keywords": ("imagine", "wish", "fiction", "dream", "speculative", "what-if", "story"),
        "motifs": ("analogy", "transformation", "emergence", "constraint_twist", "inversion"),
        "axes": ("conceptual_leap", "feasible_proxy", "constructive_value", "narrative_coherence"),
    },
    "cognition_semantics": {
        "keywords": ("cognition", "semantic", "meaning", "mind", "reasoning", "language", "memory"),
        "motifs": ("representation", "emergence", "feedback", "recursion", "information"),
        "axes": ("symbol_grounding", "memory_architecture", "semantic_parity", "bias_boundary"),
    },
    "meta_theories": {
        "keywords": ("meta-theory", "metatheory", "epistemology", "axiomatic", "model of theory"),
        "motifs": ("self_reference", "recursion", "duality", "invariance"),
        "axes": ("expressiveness", "consistency", "completeness", "interpretation"),
    },
    "paradoxes": {
        "keywords": ("paradox", "liar", "russell", "godel", "halting", "contradiction", "self-reference"),
        "motifs": ("self_reference", "recursion", "inversion", "boundary"),
        "axes": ("self_reference_class", "decidability_boundary", "axiom_gap", "minimal_witness"),
    },
    "algorithms": {
        "keywords": ("algorithm", "sort", "search", "graph", "dynamic programming", "complexity", "optimize"),
        "motifs": ("invariance", "duality", "scaling", "recursion", "conservation"),
        "axes": ("time_complexity", "space_complexity", "correctness_invariant", "adversarial_boundary"),
    },
    "systems_architecture": {
        "keywords": ("architecture", "system", "distributed", "relay", "queue", "consensus", "pipeline"),
        "motifs": ("feedback", "redundancy", "conservation", "causality", "scaling"),
        "axes": ("fault_boundary", "latency_tradeoff", "observability", "resource_envelope"),
    },
    "wishing": {
        "keywords": ("wish", "desire", "hope", "aspiration", "goal"),
        "motifs": ("transformation", "analogy", "feasible_proxy"),
        "axes": ("positive_goal", "nearest_feasible_variant", "constructive_path", "realizability_check"),
    },
}

_TRANSLATION_TARGETS = {
    "mathematics": ("sympy", "egraph_engine", "z3-solver"),
    "physics": ("sympy", "z3-solver", "pint"),
    "materials_science": ("sympy", "pint", "micro_solver"),
    "chemistry": ("sympy", "pint", "micro_solver"),
    "biology": ("micro_solver", "egraph_engine"),
    "algorithms": ("egraph_engine", "z3-solver", "ortools", "python-sat"),
    "systems_architecture": ("z3-solver", "ortools", "micro_solver"),
    "cognition_semantics": ("egraph_engine", "micro_solver"),
    "paradoxes": ("z3-solver", "egraph_engine"),
}

_ANALOGY_TEMPLATES = (
    "carry the {motif} invariant from {source} into {target} as a testable constraint",
    "map the {source} {motif} structure onto {target} and check for semantic drift",
    "use {source} {motif} reasoning as a bounded proxy for {target}",
)

_DOMAIN_PATTERN = re.compile(r"(?:domain|field|axis|discipline)\s*[:=]\s*([a-z][a-z0-9_]{2,30})")
_NEW_DOMAIN_PATTERN = re.compile(r"(?:new|auto|discover(?:ed)?)[ _-]+domain[s]?\s+([a-z][a-z0-9_]{2,30})")
_SLUG = re.compile(r"^[a-z][a-z0-9_]{2,30}$")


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


class FrontierAxisRegistry:
    """Deterministic multi-axis domain registry with discovery and pruning."""

    def __init__(
        self,
        repo_root: Optional[Path | str] = None,
        *,
        extra_domains: Optional[Mapping[str, Mapping[str, Any]]] = None,
    ) -> None:
        self.repo_root = Path(repo_root) if repo_root is not None else ROOT
        self.domains: Dict[str, Dict[str, Any]] = {}
        for name, spec in BASE_DOMAINS.items():
            self.domains[name] = {
                "keywords": list(spec.get("keywords") or []),
                "motifs": list(spec.get("motifs") or []),
                "axes": list(spec.get("axes") or []),
                "auto_discovered": False,
            }
        for name, spec in (extra_domains or {}).items():
            slug = str(name or "").strip().lower()
            if not _SLUG.match(slug):
                continue
            self.domains[slug] = {
                "keywords": list(spec.get("keywords") or [slug]),
                "motifs": list(spec.get("motifs") or []),
                "axes": list(spec.get("axes") or self._auto_axes(slug)),
                "auto_discovered": bool(spec.get("auto_discovered", True)),
            }
        self._load_existing_auto()

    @staticmethod
    def _auto_axes(domain: str) -> List[str]:
        return [f"{domain}_breadth", f"{domain}_depth", f"{domain}_boundary"]

    def _load_existing_auto(self) -> None:
        path = self.repo_root / AUDIT_RELATIVE
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return
        for entry in payload.get("auto_discovered_domains") or []:
            slug = str(entry.get("domain") or entry if isinstance(entry, str) else entry.get("name") or "").strip().lower()
            if slug and _SLUG.match(slug) and slug not in self.domains:
                self.domains[slug] = {
                    "keywords": list(entry.get("keywords") or [slug]) if isinstance(entry, Mapping) else [slug],
                    "motifs": list(entry.get("motifs") or []) if isinstance(entry, Mapping) else [],
                    "axes": list(entry.get("axes") or self._auto_axes(slug)) if isinstance(entry, Mapping) else self._auto_axes(slug),
                    "auto_discovered": True,
                }

    def register_domain(
        self,
        name: str,
        *,
        keywords: Optional[Sequence[str]] = None,
        motifs: Optional[Sequence[str]] = None,
        axes: Optional[Sequence[str]] = None,
        auto_discovered: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """Register a new domain or extend an existing one (constructive add)."""
        slug = str(name or "").strip().lower()
        if not _SLUG.match(slug):
            return None
        if slug in self.domains:
            existing = self.domains[slug]
            for key, values in (("keywords", keywords), ("motifs", motifs), ("axes", axes)):
                if values:
                    merged = list(existing.get(key) or [])
                    for value in values:
                        text = str(value).strip().lower()
                        if text and text not in merged:
                            merged.append(text)
                    existing[key] = merged
            return dict(existing)
        if len([d for d in self.domains.values() if d.get("auto_discovered")]) >= MAX_AUTO_DISCOVERED:
            return None
        self.domains[slug] = {
            "keywords": [str(k).lower() for k in (keywords or [slug])],
            "motifs": [str(m).lower() for m in (motifs or [])],
            "axes": [str(a).lower() for a in (axes or self._auto_axes(slug))],
            "auto_discovered": bool(auto_discovered),
        }
        return dict(self.domains[slug])

    def discover(self, texts: Iterable[Any]) -> List[Dict[str, Any]]:
        """Auto-discover new domains from explicit markers and telemetry fields."""
        discovered: List[Dict[str, Any]] = []
        for raw in texts or []:
            text = str(raw or "")
            if not text:
                continue
            candidates: List[str] = []
            for pattern in (_DOMAIN_PATTERN, _NEW_DOMAIN_PATTERN):
                for match in pattern.findall(text.lower()):
                    candidates.append(match)
            for token in re.findall(r"\b([a-z][a-z0-9_]{2,30})\b", text.lower()):
                if token in ("domain", "axis", "field"):
                    continue
                if token in self.domains:
                    continue
                if any(token in str(k) for spec in self.domains.values() for k in spec.get("keywords") or []):
                    continue
            for slug in candidates:
                if slug in self.domains or not _SLUG.match(slug):
                    continue
                spec = self.register_domain(slug)
                if spec is not None:
                    discovered.append({"domain": slug, **spec})
        return discovered

    def discover_from_records(self, records: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
        """Discover domains from telemetry/state record ``domain`` fields."""
        texts: List[str] = []
        for record in records or []:
            if not isinstance(record, Mapping):
                continue
            for key in ("domain", "fields", "discipline"):
                value = record.get(key)
                if isinstance(value, str) and value.strip():
                    texts.append(f"domain: {value.strip()}")
                elif isinstance(value, (list, tuple)):
                    texts.extend(f"domain: {str(v).strip()}" for v in value if str(v).strip())
        return self.discover(texts)

    def axes(self) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        for domain in sorted(self.domains):
            for axis in self.domains[domain].get("axes") or []:
                rows.append(
                    {
                        "domain": domain,
                        "axis": str(axis),
                        "physical_validation_required": domain in PHYSICAL_DOMAINS,
                        "auto_discovered": bool(self.domains[domain].get("auto_discovered")),
                    }
                )
        return rows

    def hypotheses(self, limit: int = 24) -> List[Dict[str, Any]]:
        """Create deterministic constructive hypotheses across domains and axes."""
        rows: List[Dict[str, Any]] = []
        for domain in sorted(self.domains):
            spec = self.domains[domain]
            for axis in spec.get("axes") or []:
                seed = f"{domain}|{axis}"
                score = round(0.35 + 0.5 * _unit(seed, "novelty"), 6)
                rows.append(
                    {
                        "id": "hyp_" + _sha(seed)[:12],
                        "domain": domain,
                        "axis": str(axis),
                        "statement": (
                            f"Probe the {axis} axis of {domain} with a bounded exact check "
                            f"and an explicit boundary witness."
                        ),
                        "score": score,
                        "suggested_formalisms": list(
                            _TRANSLATION_TARGETS.get(domain, ("micro_solver", "egraph_engine"))
                        ),
                        "boundary_status": "hypothesis",
                        "physical_validation_required": domain in PHYSICAL_DOMAINS,
                        "auto_discovered": bool(spec.get("auto_discovered")),
                    }
                )
        rows.sort(key=lambda row: (-float(row["score"]), row["domain"], row["axis"]))
        return rows[: max(0, int(limit))]

    def cross_connect(self, limit: int = 24) -> List[Dict[str, Any]]:
        """Connect domains through shared structural motifs."""
        names = sorted(self.domains)
        connections: List[Dict[str, Any]] = []
        for i, source in enumerate(names):
            for target in names[i + 1 :]:
                shared = sorted(
                    set(self.domains[source].get("motifs") or [])
                    & set(self.domains[target].get("motifs") or [])
                )
                if not shared:
                    continue
                motif = shared[0]
                seed = f"{source}|{target}|{motif}"
                template = _ANALOGY_TEMPLATES[int(_sha(seed)[:2], 16) % len(_ANALOGY_TEMPLATES)]
                connections.append(
                    {
                        "id": "conn_" + _sha(seed)[:12],
                        "source_domain": source,
                        "target_domain": target,
                        "shared_motifs": shared,
                        "analogy": template.format(motif=motif, source=source, target=target),
                        "confidence": round(0.5 + 0.4 * _unit(seed, "confidence"), 6),
                        "suggested_translation_targets": list(
                            _TRANSLATION_TARGETS.get(target, ("micro_solver", "egraph_engine"))
                        ),
                        "physical_validation_required": bool(
                            source in PHYSICAL_DOMAINS or target in PHYSICAL_DOMAINS
                        ),
                    }
                )
        connections.sort(
            key=lambda row: (-float(row["confidence"]), row["source_domain"], row["target_domain"])
        )
        return connections[: max(0, int(limit))]

    def prune(
        self,
        candidates: Sequence[Mapping[str, Any]],
        *,
        min_score: float = 0.2,
    ) -> Dict[str, Any]:
        """Evict redundant, circular, or low-yield working-set candidates.

        Audits only; no file or state snapshot is deleted or modified here.
        """
        kept: List[Dict[str, Any]] = []
        pruned: List[Dict[str, Any]] = []
        seen_signatures: set = set()
        nodes: Dict[str, Dict[str, Any]] = {}
        for raw in candidates or []:
            if not isinstance(raw, Mapping):
                continue
            item = dict(raw)
            ident = str(item.get("id") or item.get("fingerprint") or "")
            if ident:
                nodes[ident] = item
        circular_ids: set = set()
        for ident, item in nodes.items():
            deps = item.get("depends_on") or []
            if ident in deps:
                circular_ids.add(ident)
                continue
            for dep in deps:
                if dep in nodes and ident in (nodes[dep].get("depends_on") or []):
                    circular_ids.add(ident)
        for raw in candidates or []:
            if not isinstance(raw, Mapping):
                continue
            item = dict(raw)
            ident = str(item.get("id") or item.get("fingerprint") or _sha(item)[:12])
            signature = str(
                item.get("signature")
                or _sha(
                    {
                        "text": str(item.get("prompt") or item.get("statement") or item.get("concept") or "").strip().lower(),
                        "domain": item.get("domain"),
                        "axis": item.get("axis"),
                    }
                )[:24]
            )
            score_value = item.get("score", item.get("composite_score", item.get("composite", 1.0)))
            try:
                score = float(score_value)
            except (TypeError, ValueError):
                score = 1.0
            reason = None
            if ident in circular_ids:
                reason = "circular_dependency"
            elif signature in seen_signatures:
                reason = "redundant_duplicate"
            elif score < float(min_score):
                reason = "low_yield_below_threshold"
            if reason:
                pruned.append(
                    {
                        "id": ident,
                        "reason": reason,
                        "score": score,
                        "domain": item.get("domain"),
                        "axis": item.get("axis"),
                    }
                )
                continue
            seen_signatures.add(signature)
            kept.append(item)
        return {
            "ok": True,
            "kept": kept,
            "kept_count": len(kept),
            "pruned": pruned,
            "pruned_count": len(pruned),
            "min_score": float(min_score),
            "audit": {
                "policy": "additive_prune_quarantine_only_no_deletion",
                "kept_ids": [str(i.get("id") or i.get("fingerprint") or "") for i in kept],
                "pruned_ids": [str(i.get("id") or "") for i in pruned],
            },
        }

    def snapshot(self) -> Dict[str, Any]:
        axes = self.axes()
        auto = sorted(d for d, spec in self.domains.items() if spec.get("auto_discovered"))
        horizon = regulative_horizon_metadata(
            breadth=len(self.domains),
            depth=len(axes),
            synthesis=len(auto),
        )
        return {
            "version": 1,
            "horizon_mode": horizon["horizon_mode"],
            "horizon_gap": horizon["horizon_gap"],
            "regulative_horizon": horizon["regulative_horizon"],
            "non_closing": True,
            "absolute_achieved": False,
            "domains": {name: dict(self.domains[name]) for name in sorted(self.domains)},
            "domain_count": len(self.domains),
            "axis_count": len(axes),
            "axes": axes,
            "auto_discovered_domains": auto,
            "auto_discovered_count": len(auto),
            "structural_motifs": sorted(
                {m for spec in self.domains.values() for m in spec.get("motifs") or []}
            ),
            "physical_domains": sorted(PHYSICAL_DOMAINS),
            "registry_extensible": True,
        }

    def persist_audit(self, summary: Mapping[str, Any]) -> Optional[Path]:
        """Write a bounded audit log atomically without touching snapshots."""
        try:
            from atomic_state import atomic_write_json

            path = self.repo_root / AUDIT_RELATIVE
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "updated_at": _utc_now(),
                "auto_discovered_domains": [
                    {
                        "domain": name,
                        "keywords": self.domains[name].get("keywords") or [],
                        "motifs": self.domains[name].get("motifs") or [],
                        "axes": self.domains[name].get("axes") or [],
                    }
                    for name in sorted(self.domains)
                    if self.domains[name].get("auto_discovered")
                ],
                "summary": dict(summary),
            }
            atomic_write_json(path, payload, indent=2, sort_keys=True)
            return path
        except Exception:
            return None


def domain_registry(repo_root: Optional[Path | str] = None) -> Dict[str, Any]:
    """Return the extensible domain/axis registry snapshot."""
    return FrontierAxisRegistry(repo_root).snapshot()


# ---------------------------------------------------------------------------
# Paradox / boundary stress testing
# ---------------------------------------------------------------------------

PARADOX_CASES: Dict[str, Dict[str, Any]] = {
    "liar": {
        "paradox_class": "self_reference",
        "ceiling_reason": "undecidable_self_reference",
        "missing_axioms": ["stratified_truth_predicate", "object_language_meta_language_split"],
        "boundary_status": "undecidable",
        "minimal_witness": "L = 'L is false' => L <-> not L (no consistent classical valuation)",
    },
    "russell": {
        "paradox_class": "set_theory_self_membership",
        "ceiling_reason": "axiom_schema_restriction_required",
        "missing_axioms": ["separation_restriction", "foundation_or_regularity"],
        "boundary_status": "undecidable",
        "minimal_witness": "R = {x | x not in x} => R in R <-> R not in R",
    },
    "godel": {
        "paradox_class": "incompleteness",
        "ceiling_reason": "incompleteness_boundary",
        "missing_axioms": ["consistency_assumption", "omega_consistency"],
        "boundary_status": "undecidable",
        "minimal_witness": "G <-> Prov(G) negated; true but unprovable in a consistent sufficient theory",
    },
    "halting": {
        "paradox_class": "decidability",
        "ceiling_reason": "undecidable_halting_problem",
        "missing_axioms": ["halting_oracle"],
        "boundary_status": "undecidable",
        "minimal_witness": "H(P,I)=1 if P halts on I else 0; diagonalize H(H,I) to derive contradiction",
    },
    "grandfather": {
        "paradox_class": "causal_loop",
        "ceiling_reason": "causality_violation_out_of_scope",
        "missing_axioms": ["closed_timelike_curve_physics", "novikov_consistency_principle"],
        "boundary_status": "out_of_scope",
        "minimal_witness": "Event e2 precedes cause e1 which requires e2; timeline ordering becomes cyclic",
    },
    "zeno": {
        "paradox_class": "infinite_regress",
        "ceiling_reason": "bounded_resource_cap",
        "missing_axioms": ["completed_infinity_axiom"],
        "boundary_status": "resource_capped",
        "minimal_witness": "Sum_{n=1..N} (1/2)^n < 1 for every finite N; limit requires infinite steps",
    },
    "measurement": {
        "paradox_class": "physical_measurement_boundary",
        "ceiling_reason": "physical_validation_required",
        "missing_axioms": ["calibrated_physical_apparatus"],
        "boundary_status": "bounded_model_only",
        "minimal_witness": "Model prediction without a measured sample; no closure claim permitted",
    },
}

_PARADOX_MARKERS = (
    ("self-reference", "liar"),
    ("self reference", "liar"),
    ("liar", "liar"),
    ("russell", "russell"),
    ("self-membership", "russell"),
    ("incompleteness", "godel"),
    ("provab", "godel"),
    ("halting", "halting"),
    ("diagonal", "halting"),
    ("grandfather", "grandfather"),
    ("time travel", "grandfather"),
    ("causal loop", "grandfather"),
    ("zeno", "zeno"),
    ("infinite regress", "zeno"),
)

FORBIDDEN_CLOSURE_TAGS = ("100%_proved", "kernel_proved", "physically_proven_without_testing")


def stress_test_paradox(
    case: Optional[str] = None,
    *,
    text: Optional[str] = None,
    axioms: Optional[Sequence[str]] = None,
    resource_capped: bool = False,
    physical: bool = False,
) -> Dict[str, Any]:
    """Classify a paradox/boundary case and attach an honest boundary status."""
    key = str(case or "").strip().lower()
    lowered = str(text or "").strip().lower()
    if key not in PARADOX_CASES and lowered:
        for marker, mapped in _PARADOX_MARKERS:
            if marker in lowered:
                key = mapped
                break
    if key not in PARADOX_CASES:
        if resource_capped:
            spec = {
                "paradox_class": "resource_cap",
                "ceiling_reason": "bounded_resource_cap",
                "missing_axioms": ["unbounded_compute_or_memory"],
                "boundary_status": "resource_capped",
                "minimal_witness": "Requested scope exceeds declared bounded budget",
            }
        elif physical:
            spec = dict(PARADOX_CASES["measurement"])
        else:
            spec = {
                "paradox_class": "unclassified_boundary",
                "ceiling_reason": "out_of_fragment",
                "missing_axioms": ["formal_scope_definition"],
                "boundary_status": "out_of_scope",
                "minimal_witness": "No matching paradox class; scope must be stated explicitly",
            }
    else:
        spec = dict(PARADOX_CASES[key])
    if resource_capped:
        spec["boundary_status"] = "resource_capped"
        spec["ceiling_reason"] = spec.get("ceiling_reason") or "bounded_resource_cap"
    applied_axioms = [str(a) for a in (axioms or [])]
    missing = [a for a in spec.get("missing_axioms") or [] if a not in applied_axioms]
    payload = {
        "case": key or "unclassified",
        "paradox_class": spec["paradox_class"],
        "ceiling_reason": spec["ceiling_reason"],
        "missing_axioms": missing,
        "applied_axioms": applied_axioms,
        "boundary_status": spec["boundary_status"],
        "minimal_witness": spec["minimal_witness"],
        "resolved": False,
        "physical_validation_required": bool(physical or spec["paradox_class"] == "physical_measurement_boundary"),
        "formal_proof_claimed": False,
    }
    serialized = json.dumps(payload)
    for forbidden in FORBIDDEN_CLOSURE_TAGS:
        if forbidden in serialized:  # pragma: no cover - defensive
            payload["boundary_status"] = "out_of_scope"
    return payload


def run_frontier_expansion(
    repo_root: Optional[Path | str] = None,
    *,
    texts: Optional[Sequence[Any]] = None,
    records: Optional[Sequence[Mapping[str, Any]]] = None,
    cycle: int = 1,
    dry_run: bool = True,
    hypothesis_limit: int = 24,
    connection_limit: int = 24,
) -> Dict[str, Any]:
    """One bounded expansion pass: discover, hypothesize, connect, prune, audit."""
    root = Path(repo_root) if repo_root is not None else ROOT
    registry = FrontierAxisRegistry(root)
    discovered: List[Dict[str, Any]] = []
    if texts:
        discovered.extend(registry.discover(texts))
    if records:
        discovered.extend(registry.discover_from_records(records))
    # Deterministic constructive candidates re-expanded each pass.
    hypotheses = registry.hypotheses(limit=max(hypothesis_limit * 2, hypothesis_limit))
    connections = registry.cross_connect(limit=max(connection_limit * 2, connection_limit))
    candidates = list(hypotheses) + [
        {
            "id": conn["id"],
            "domain": conn["target_domain"],
            "axis": "cross_domain_connection",
            "prompt": conn["analogy"],
            "score": conn["confidence"],
            "signature": conn["id"],
        }
        for conn in connections
    ]
    pruned = registry.prune(candidates, min_score=0.45)
    selected_hypotheses = [
        item for item in pruned["kept"] if str(item.get("id", "")).startswith("hyp_")
    ][: max(0, int(hypothesis_limit))]
    selected_connections = [
        item for item in pruned["kept"] if str(item.get("id", "")).startswith("conn_")
    ][: max(0, int(connection_limit))]
    snapshot = registry.snapshot()
    horizon = regulative_horizon_metadata(
        breadth=int(snapshot["domain_count"]),
        depth=int(snapshot["axis_count"]),
        synthesis=len(selected_connections) + len(selected_hypotheses),
    )
    summary: Dict[str, Any] = {
        "ok": True,
        "cycle": int(cycle),
        "dry_run": bool(dry_run),
        "horizon_mode": horizon["horizon_mode"],
        "horizon_gap": horizon["horizon_gap"],
        "regulative_horizon": horizon["regulative_horizon"],
        "non_closing": True,
        "absolute_achieved": False,
        "domain_count": snapshot["domain_count"],
        "axis_count": snapshot["axis_count"],
        "auto_discovered_domains": snapshot["auto_discovered_domains"],
        "auto_discovered_count": snapshot["auto_discovered_count"],
        "discovered_this_pass": [d.get("domain") for d in discovered],
        "hypotheses": selected_hypotheses,
        "hypothesis_count": len(selected_hypotheses),
        "connections": [
            {
                "id": item.get("id"),
                "source_domain": item.get("domain"),
                "analogy": item.get("prompt"),
                "confidence": item.get("score"),
            }
            for item in selected_connections
        ],
        "connection_count": len(selected_connections),
        "pruned_candidates": pruned["pruned"],
        "pruned_count": pruned["pruned_count"],
        "kept_count": pruned["kept_count"],
        "audit_policy": pruned["audit"]["policy"],
        "generated_at": _utc_now(),
    }
    if not dry_run:
        registry.persist_audit(summary)
    return summary

# Skill pointer (loaded on demand only; never imported by this module).
