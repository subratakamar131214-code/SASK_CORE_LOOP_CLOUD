"""Peak-quality transcendental wish / fiction / friction compiler.

Deterministic, bounded, non-math synthesis of constructive artifacts from
wishes, fictional premises, and real logged frictions. The compiler:

* reframes concepts across non-mathematical horizons (matter-vision,
  structural-state, materials-cognition, ecological-systemic, and more),
* expands non-math breadth, depth, and auto-synthesized emergent axes,
* merges novel candidates with bounded prior/archived artifacts while keeping
  provenance hashes in ``merged_lineage``,
* links artifacts across shared axes with acyclic positive reinforcement,
* prunes redundant, circular, destructive, or low-signal working-set
  candidates with an additive audit (no file is deleted, renamed, or moved).

Formal math/logic provers, SAT/SMT encodings, and paradox solvers stay in
``frontier_axes.py`` and ``solver_factory.py``; they never leak into compiler
expansion axes. Every artifact keeps honest boundary metadata and a bounded
nearest feasible variant. It never claims physical proof and never emits
forbidden closure tags.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

SOURCE_MODES = ("wish", "fiction", "friction")
HORIZON_MODE = "regulative_absolute_and_ineffability_horizon"
REGULATIVE_HORIZON_MODE = "regulative_absolute_asymptotic"
FORBIDDEN_CLOSURE_TAGS = ("100%_proved", "kernel_proved", "physically_proven_without_testing")
REGULATIVE_FORBIDDEN_TAGS = FORBIDDEN_CLOSURE_TAGS + (
    "achieved_absolute",
    "achieved absolute",
    "absolute achieved",
    "ineffable_solved",
    "ineffable_achieved",
    "100% proved",
    "100% proven",
)


def _regulative_horizon(breadth: int, depth: int, synthesis: int) -> Dict[str, Any]:
    """Non-closing regulative-horizon metadata; gap stays strictly positive."""
    try:
        import frontier_axes

        return frontier_axes.regulative_horizon_metadata(breadth, depth, synthesis)
    except Exception:
        denominator = 1.0 + max(0, int(breadth)) + max(0, int(depth)) + max(0, int(synthesis))
        ineff_gap = max(
            0.000001,
            round(1.0 / (denominator + max(0, int(breadth)) + max(0, int(depth))), 6),
        )
        return {
            "horizon_mode": HORIZON_MODE,
            "regulative_horizon_mode": REGULATIVE_HORIZON_MODE,
            "horizon_gap": max(0.000001, round(1.0 / denominator, 6)),
            "ineffability_horizon_gap": ineff_gap,
            "ineffability_achieved": False,
            "ineffability_self_upgrade_enabled": True,
            "regulative_horizon": "never_reached_asymptotic_ceiling_no_closure",
            "non_closing": True,
            "absolute_achieved": False,
            "forbidden_closure_tags": list(REGULATIVE_FORBIDDEN_TAGS),
        }


def pre_verbal_candidates(*, limit: int = 8) -> List[Dict[str, Any]]:
    """Seed-independent sub-symbolic candidates for conceptual axes."""
    rows: List[Dict[str, Any]] = []
    for horizon in sorted(TRANSCENDENTAL_HORIZONS):
        for axis in _BASE_EXPANSION_AXES.get(horizon) or ():
            key = f"pre_verbal_compiler|{horizon}|{axis}"
            rows.append(
                {
                    "candidate_id": "pvc_" + _sha(key)[:12],
                    "discovery_stage": "pre_verbal_candidate",
                    "promotable": False,
                    "seed_independent": True,
                    "horizon": horizon,
                    "axis": str(axis),
                    "concept_hint": None,
                    "sub_symbolic_signal": [
                        round(_unit(key, "a"), 6),
                        round(_unit(key, "b"), 6),
                        round(_unit(key, "c"), 6),
                    ],
                    "witness_status": "not_yet_witnessed",
                    "physical_validation_required": bool(
                        (TRANSCENDENTAL_HORIZONS.get(horizon) or {}).get("physical")
                    ),
                    "source": "peak_compiler.pre_verbal",
                }
            )
    rows.sort(key=lambda row: (-float(row["sub_symbolic_signal"][0]), row["candidate_id"]))
    return rows[: max(0, int(limit))]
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
    "matter",
    "material",
    "soil",
    "ecolog",
    "organ",
    "tissue",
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
    "resilien",
    "sustain",
    "adaptive",
)
LOW_YIELD_MARKERS = ("destroy", "harm", "sabotage", "deceive", "cheat", "hide failure", "fake proof")

# Formal math/logic scope stays out of compiler expansion axes.
BANNED_SCOPE_TOKENS = frozenset(
    {
        "proof",
        "proofs",
        "prove",
        "prover",
        "theorem",
        "theorems",
        "lemma",
        "lemmas",
        "sat",
        "smt",
        "z3",
        "sympy",
        "egraph",
        "logic",
        "logical",
        "paradox",
        "paradoxes",
        "axiom",
        "axioms",
        "formalism",
        "formalisms",
        "coq",
        "coqc",
        "lean",
        "isabelle",
        "rocq",
    }
)

WORKING_SET_CAP = 24
MAX_ARCHIVE_ENTRIES = 200
MAX_ARCHIVE_BYTES = 512 * 1024
ARCHIVE_RELATIVE = Path("state") / "peak_compiler_archive.json"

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

# Non-mathematical horizons used for multi-order transcendental reframing.
# Every horizon is a non-math world/theme with concrete lenses. Matter-vision
# is deliberately included so structural/material analogies compile to bounded
# modeled-physical variants with ``physical_validation_required: true``.
TRANSCENDENTAL_HORIZONS: Dict[str, Dict[str, Any]] = {
    "matter_vision": {
        "theme": "matter vision",
        "lenses": (
            "viewing the goal as a structural material state with visible contrast",
            "treating the goal as a surface-to-core material story with defect memory",
            "reading the goal as a matter-state transition under a measured probe",
        ),
        "physical": True,
    },
    "structural_state": {
        "theme": "structural state",
        "lenses": (
            "load path and boundary condition of the system",
            "failure mode and reconfiguration of the structure",
            "constraint map between support and movement",
        ),
        "physical": True,
    },
    "materials_cognition": {
        "theme": "materials cognition",
        "lenses": (
            "learning from structure-property links and craft memory",
            "affordance and defect memory in making",
            "iterative material sense-making with feedback",
        ),
        "physical": True,
    },
    "ecological_systemic": {
        "theme": "ecological systemic",
        "lenses": (
            "resource loop and carrying capacity across the whole system",
            "succession and symbiosis in a living network",
            "feedback resilience under seasonal stress",
        ),
        "physical": True,
    },
    "systems_resilience": {
        "theme": "resilient operations",
        "lenses": (
            "redundancy and graceful degradation under load",
            "feedback latency and recovery loops",
            "observability and safe failure boundaries",
        ),
        "physical": False,
    },
    "human_workflow": {
        "theme": "human workflow",
        "lenses": (
            "handoff clarity and shared mental model",
            "trust signals and reduced rework",
            "learning loop across a working team",
        ),
        "physical": False,
    },
    "biological_adaptation": {
        "theme": "living adaptation",
        "lenses": (
            "niche fit and stress response",
            "redundant pathways and coevolution",
            "adaptation across generations of feedback",
        ),
        "physical": True,
    },
}

CORE_HORIZONS = (
    "matter_vision",
    "structural_state",
    "materials_cognition",
    "ecological_systemic",
)

# Non-math expansion axes per horizon. Emergent axes are appended from concept
# tokens so the catalog is never frozen to this list.
_BASE_EXPANSION_AXES: Dict[str, Tuple[str, ...]] = {
    "matter_vision": ("material_contrast", "phase_story", "surface_cue", "structural_state_read"),
    "structural_state": ("load_path", "boundary_condition", "failure_mode", "reconfiguration"),
    "materials_cognition": ("structure_property_link", "defect_memory", "affordance", "craft_learning"),
    "ecological_systemic": ("resource_loop", "carrying_capacity", "succession", "symbiosis"),
    "systems_resilience": ("redundancy", "feedback_latency", "observability", "graceful_degradation"),
    "human_workflow": ("handoff_clarity", "trust_signal", "rework_loop", "shared_model"),
    "biological_adaptation": ("niche_fit", "stress_response", "coevolution", "redundant_pathway"),
}

_STOPWORDS = frozenset(
    {
        "make",
        "more",
        "less",
        "with",
        "from",
        "that",
        "this",
        "into",
        "under",
        "through",
        "bounded",
        "goal",
        "wish",
        "fiction",
        "friction",
        "improve",
        "reduce",
        "enable",
        "help",
        "logged",
        "repair",
        "reliability",
        "solver",
        "system",
        "the",
        "and",
        "for",
        "are",
        "but",
        "not",
        "can",
        "will",
        "should",
        "would",
        "could",
        "have",
        "has",
        "was",
        "were",
        "their",
        "there",
        "then",
        "than",
        "when",
        "what",
        "where",
        "which",
        "while",
        "about",
        "across",
        "after",
        "before",
        "between",
        "during",
        "against",
        "without",
        "within",
        "toward",
        "towards",
        "using",
        "used",
        "use",
        "also",
        "such",
        "only",
        "main",
        "new",
        "old",
        "well",
        "very",
        "much",
        "many",
        "some",
        "each",
        "every",
        "other",
        "same",
        "both",
        "just",
        "like",
        "over",
        "under",
        "again",
        "still",
        "even",
        "once",
        "here",
        "there",
    }
)
_TOKEN_RE = re.compile(r"[a-z][a-z0-9_]{2,}")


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


def has_banned_scope_token(text: Any) -> bool:
    """Return True when a label leaks formal math/logic scope into the compiler."""
    lowered = _normalise(text)
    if not lowered:
        return False
    tokens = set(re.findall(r"[a-z0-9_]+", lowered))
    if tokens & BANNED_SCOPE_TOKENS:
        return True
    # Catch glued forms such as "z3solver" or "smt_lia" without flagging words
    # like "satisfy" that merely contain "sat".
    for banned in ("z3", "smt", "egraph", "sympy", "coqc", "isabelle", "rocq"):
        if banned in lowered:
            return True
    return False


def _safe_axis(label: str) -> bool:
    return bool(label) and not has_banned_scope_token(label) and label not in ("", "none")


class PeakCompiler:
    """Deterministic peak-quality transcendental artifact compiler."""

    def __init__(self, repo_root: Optional[Path | str] = None) -> None:
        self.repo_root = Path(repo_root) if repo_root is not None else None
        self._compiled = 0
        self._seen_signatures: set = set()
        self._emergent_axes: Dict[str, List[str]] = {}
        self._expanded_concepts: set = set()
        self._expansion_catalog: List[str] = []
        for horizon, axes in _BASE_EXPANSION_AXES.items():
            for axis in axes:
                entry = f"{horizon}.{axis}"
                if entry not in self._expansion_catalog and _safe_axis(axis):
                    self._expansion_catalog.append(entry)

    # ------------------------------------------------------------------
    # Expansion: non-math breadth, depth, emergent axes
    # ------------------------------------------------------------------

    def expansion_profile(self) -> Dict[str, Any]:
        """Return current breadth/depth/emergent-axis profile (no math scope)."""
        return {
            "horizons": list(TRANSCENDENTAL_HORIZONS),
            "horizon_count": len(TRANSCENDENTAL_HORIZONS),
            "breadth": len(TRANSCENDENTAL_HORIZONS),
            "catalog_axes": [a for a in self._expansion_catalog if _safe_axis(a)],
            "catalog_axis_count": len(self._expansion_catalog),
            "emergent_axes": {k: list(v) for k, v in sorted(self._emergent_axes.items())},
            "emergent_axis_count": sum(len(v) for v in self._emergent_axes.values()),
            "depth_hops": 3,
            "math_or_logic_axes_present": any(
                has_banned_scope_token(axis) for axis in self._expansion_catalog
            ),
            "scope_isolation": "compiler_only_non_math",
        }

    def _concept_tokens(self, concept: str) -> List[str]:
        tokens: List[str] = []
        for token in _TOKEN_RE.findall(_normalise(concept)):
            if token in _STOPWORDS or len(token) < 4:
                continue
            if has_banned_scope_token(token):
                continue
            if token not in tokens:
                tokens.append(token)
        return tokens

    def _expand_concept(self, concept: str) -> Tuple[List[str], List[str]]:
        """Expand breadth (horizons), depth (chain) and emergent axes."""
        normalised = _normalise(concept)
        tokens = self._concept_tokens(concept)
        horizons: List[str] = list(CORE_HORIZONS)
        # Pick a concept-adaptive extra horizon deterministically.
        extra_pool = [h for h in TRANSCENDENTAL_HORIZONS if h not in horizons]
        if extra_pool:
            pick = extra_pool[int(_unit(normalised, "extra_horizon") * 1_000_000) % len(extra_pool)]
            horizons.append(pick)
        emergent: List[str] = []
        for token in tokens[:4]:
            if token not in self._emergent_axes:
                self._emergent_axes[token] = []
            for axis_suffix in ("feedback_loop", "boundary_story", "adaptation_path"):
                axis = f"emergent_{token}_{axis_suffix}"
                if not _safe_axis(axis):
                    continue
                if axis not in self._emergent_axes[token]:
                    self._emergent_axes[token].append(axis)
                if axis not in self._expansion_catalog:
                    self._expansion_catalog.append(axis)
                if axis not in emergent:
                    emergent.append(axis)
        # Auto-synthesize a fresh non-math axis from cross-domain gaps when a new
        # concept arrives; the list is never frozen to the base catalog.
        if normalised and normalised not in self._expanded_concepts:
            self._expanded_concepts.add(normalised)
            stem = tokens[0] if tokens else "concept"
            cross = f"emergent_cross_{stem}_horizon_bridge"
            if _safe_axis(cross) and cross not in self._expansion_catalog:
                self._expansion_catalog.append(cross)
                emergent.append(cross)
        return horizons, emergent

    def _depth_chain(self, concept: str, horizons: Sequence[str]) -> List[Dict[str, str]]:
        """Multi-hop causal and realizability chain for a concept."""
        horizon = horizons[0] if horizons else CORE_HORIZONS[0]
        return [
            {
                "hop": 1,
                "stage": "assumption_question",
                "detail": f"Name the fixed assumption behind: {concept}",
            },
            {
                "hop": 2,
                "stage": "system_mechanism",
                "detail": f"Map the mechanism through the {horizon} horizon and one cross-domain bridge.",
            },
            {
                "hop": 3,
                "stage": "bounded_proxy",
                "detail": "Compile the nearest bounded, falsifiable computational or modeled-physical proxy.",
            },
            {
                "hop": 4,
                "stage": "validation_boundary",
                "detail": "State the ceiling and require physical validation where lab/bench/matter claims apply.",
            },
        ]

    def _reframe(
        self, *, concept: str, mode: str, horizons: Sequence[str], seed_signature: str
    ) -> List[Dict[str, Any]]:
        """Generate deterministic multi-order horizon reframings."""
        rows: List[Dict[str, Any]] = []
        for order in (1, 2, 3):
            for index, horizon in enumerate(horizons):
                spec = TRANSCENDENTAL_HORIZONS.get(horizon) or {}
                lenses = spec.get("lenses") or (f"{spec.get('theme', horizon)} lens",)
                lens_index = int(
                    _unit(f"{seed_signature}|{mode}|{order}|{horizon}", "lens") * 1_000_000
                ) % len(lenses)
                lens = lenses[lens_index]
                if order == 1:
                    text = f"Reframe ({mode}) '{concept}' as a {horizon} process: {lens}."
                elif order == 2:
                    second = horizons[(index + 1) % len(horizons)] if horizons else horizon
                    text = (
                        f"Question the fixed assumption in '{concept}' by comparing "
                        f"{horizon} ({lens}) with {second}."
                    )
                else:
                    text = (
                        f"Invert the constraint in '{concept}': start from the {horizon} "
                        f"boundary ({lens}) and walk back to a bounded testable proxy."
                    )
                if has_banned_scope_token(text):
                    continue
                rows.append(
                    {
                        "order": order,
                        "horizon": horizon,
                        "lens": lens,
                        "reframing": text,
                        "physical_validation_required": bool(spec.get("physical")),
                        "bounded_falsifiable": True,
                    }
                )
        rows.sort(key=lambda r: (r["order"], r["horizon"], r["reframing"]))
        return rows

    # ------------------------------------------------------------------
    # Scoring
    # ------------------------------------------------------------------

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
        horizons: Sequence[str],
        emergent_axes: Sequence[str],
        reframing_count: int,
    ) -> Dict[str, float]:
        text = _normalise(concept)
        low_yield = any(marker in text for marker in LOW_YIELD_MARKERS)
        novelty = _clamp(0.45 + 0.35 * novelty_hint + 0.2 * _unit(signature, "novelty"))
        if low_yield:
            novelty *= 0.35
        positive_hits = sum(1 for marker in POSITIVE_MARKERS if marker in text)
        positivity = _clamp(
            0.35 + 0.12 * min(positive_hits, 4) + 0.2 * _unit(signature, "positivity")
        )
        if mode == "wish":
            positivity = _clamp(positivity + 0.05)
        elif mode == "friction":
            positivity = _clamp(positivity + 0.03)
        if low_yield:
            positivity = _clamp(positivity * 0.45)
        realizability = 0.4 + 0.25 * _unit(signature, "realizability")
        proxy = plan.get("realizable_proxy") if isinstance(plan.get("realizable_proxy"), Mapping) else {}
        if proxy:
            realizability = 0.5 + 0.5 * float(proxy.get("composite", 0.5) or 0.0)
            if proxy.get("requires_quarantine"):
                realizability = _clamp(realizability - 0.15)
        if low_yield:
            realizability = _clamp(realizability * 0.6)
        transcendence = _clamp(
            0.35
            + 0.05 * min(len(horizons), 6)
            + 0.03 * min(len(emergent_axes), 6)
            + 0.12 * min(reframing_count, 12) / 12.0
            + 0.18 * _unit(signature, "transcendence")
        )
        if low_yield:
            transcendence = _clamp(transcendence * 0.35)
        if plan.get("quarantine_required"):
            transcendence = _clamp(transcendence - 0.1)
        novelty = round(novelty, 6)
        positivity = round(positivity, 6)
        realizability = round(realizability, 6)
        transcendence = round(transcendence, 6)
        composite = round(
            0.25 * novelty + 0.25 * positivity + 0.25 * realizability + 0.25 * transcendence,
            6,
        )
        return {
            "novelty": novelty,
            "positivity": positivity,
            "constructive_value": positivity,
            "realizability": realizability,
            "transcendence": transcendence,
            "composite": composite,
        }

    # ------------------------------------------------------------------
    # Merge with prior/archived artifacts
    # ------------------------------------------------------------------

    @staticmethod
    def _prior_signature(prior: Mapping[str, Any]) -> str:
        return str(
            prior.get("signature")
            or prior.get("provenance_hash")
            or _sha(
                {
                    "artifact_id": prior.get("artifact_id"),
                    "concept": _normalise(prior.get("concept")),
                    "mode": prior.get("source_mode"),
                }
            )[:24]
        )

    def _merge_prior(
        self,
        *,
        mode: str,
        concept: str,
        expansion_axes: Sequence[str],
        prior_artifacts: Sequence[Mapping[str, Any]],
    ) -> Tuple[List[str], str]:
        """Fuse a novel candidate with matching prior artifacts deterministically."""
        concept_tokens = set(self._concept_tokens(concept))
        lineage: List[str] = []
        for prior in prior_artifacts:
            if not isinstance(prior, Mapping):
                continue
            prior_mode = str(prior.get("source_mode") or prior.get("mode") or "")
            prior_concept = _normalise(prior.get("concept"))
            same_mode = (not prior_mode) or prior_mode == mode
            same_concept = bool(prior_concept) and prior_concept == _normalise(concept)
            prior_axes = set(str(a) for a in (prior.get("expansion_axes") or []))
            shared_axis = bool(prior_axes & set(expansion_axes))
            prior_tokens = set(self._concept_tokens(prior_concept))
            shared_token = bool(prior_tokens & concept_tokens)
            if same_mode and (same_concept or shared_axis or shared_token):
                signature = self._prior_signature(prior)
                if signature not in lineage:
                    lineage.append(f"archive:{signature}")
        lineage.sort()
        if not lineage:
            return [], ""
        clause = (
            " Merged with prior lineage "
            + ", ".join(lineage[:4])
            + (" ..." if len(lineage) > 4 else "")
            + "."
        )
        return lineage, clause

    # ------------------------------------------------------------------
    # Compile
    # ------------------------------------------------------------------

    def compile(
        self,
        concepts: Optional[Sequence[str]] = None,
        *,
        cycle: int = 1,
        seed: int = 0,
        limit: int = 12,
        include_modes: Sequence[str] = SOURCE_MODES,
        prior_artifacts: Optional[Sequence[Mapping[str, Any]]] = None,
        working_set_cap: int = WORKING_SET_CAP,
    ) -> Dict[str, Any]:
        """Compile and rank wish/fiction/friction artifacts deterministically."""
        seeds = [str(c).strip() for c in (concepts or []) if str(c or "").strip()]
        if not seeds:
            seeds = [
                "make the solver relay more reliable under bounded memory",
                "learn from logged friction and reduce repeated failures",
                "imagine a self-verifying helper with honest boundaries",
            ]
        modes = [m for m in include_modes if m in SOURCE_MODES] or list(SOURCE_MODES)
        priors = [p for p in (prior_artifacts or []) if isinstance(p, Mapping)]
        artifacts: List[Dict[str, Any]] = []
        for concept in seeds:
            lowered = concept.lower()
            plan = self._analyze(concept, seed=int(seed) + len(artifacts))
            domain = str(plan.get("domain") or "general")
            horizons, emergent_axes = self._expand_concept(concept)
            expansion_axes = [
                f"{h}.{a}" for h in horizons for a in (_BASE_EXPANSION_AXES.get(h) or ()) if _safe_axis(a)
            ]
            expansion_axes.extend(a for a in emergent_axes if _safe_axis(a))
            depth_chain = self._depth_chain(concept, horizons)
            physical = bool(
                domain in PHYSICAL_DOMAINS
                or any(marker in lowered for marker in PHYSICAL_MARKERS)
                or lowered.startswith("physics")
                or "physical" in lowered
                or any(
                    (TRANSCENDENTAL_HORIZONS.get(h) or {}).get("physical")
                    for h in horizons
                    if h in ("matter_vision",)
                )
            )
            boundary = plan.get("boundary_or_no_go") if isinstance(plan.get("boundary_or_no_go"), Mapping) else {}
            proxy = plan.get("realizable_proxy") if isinstance(plan.get("realizable_proxy"), Mapping) else {}
            base_signature = _sha({"concept": _normalise(concept), "cycle": int(cycle), "seed": int(seed)})[:12]
            pair_id = "ndpair_" + _sha(
                {"concept": _normalise(concept), "cycle": int(cycle), "seed": int(seed)}
            )[:12]
            for mode in modes:
                templates = _TEMPLATES.get(mode, _TEMPLATES["wish"])
                template = templates[int(_unit(base_signature, mode) * 1_000_000) % len(templates)]
                reframings = self._reframe(
                    concept=concept, mode=mode, horizons=horizons, seed_signature=base_signature
                )
                merged_lineage, merge_clause = self._merge_prior(
                    mode=mode,
                    concept=concept,
                    expansion_axes=expansion_axes,
                    prior_artifacts=priors,
                )
                prompt = template.format(goal=concept)
                if reframings:
                    prompt = prompt + " " + str(reframings[0]["reframing"])
                prompt = prompt + merge_clause
                signature = _sha(
                    {
                        "mode": mode,
                        "prompt": _normalise(prompt),
                        "concept": _normalise(concept),
                        "lineage": merged_lineage,
                    }
                )[:24]
                novelty_hint = 1.0 if signature not in self._seen_signatures else 0.0
                scores = self._score(
                    mode=mode,
                    concept=concept,
                    prompt=prompt,
                    signature=signature,
                    novelty_hint=novelty_hint,
                    plan=plan,
                    horizons=horizons,
                    emergent_axes=emergent_axes,
                    reframing_count=len(reframings),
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
                    "novelty": scores["novelty"],
                    "positivity": scores["positivity"],
                    "realizability": scores["realizability"],
                    "transcendence_score": scores["transcendence"],
                    "composite": scores["composite"],
                    "composite_score": scores["composite"],
                    "transcendence_orders": len(reframings),
                    "horizons": list(horizons),
                    "expansion_axes": list(expansion_axes),
                    "emergent_axes": list(emergent_axes),
                    "depth_chain": depth_chain,
                    "depth_hops": len(depth_chain),
                    "horizon_reframings": reframings,
                    "merged_lineage": merged_lineage,
                    "provenance_hash": signature,
                    "non_dual_tension_pair": {
                        "pair_id": pair_id,
                        "concept_key": _normalise(concept),
                        "source_mode": mode,
                        "partner_mode": {
                            "wish": "friction",
                            "fiction": "friction",
                            "friction": "wish",
                        }.get(mode),
                        "paired_modes": list(modes),
                        "tension_axis": "nearest_feasible_variant_vs_nearest_realizable_alternative",
                        "unified_intermediate": "nearest_realizable_variant",
                        "resolved_without_closure": True,
                        "formal_proof_claimed": False,
                    },
                    "connectivity_links": [],
                    "pruned_candidates_count": 0,
                    "nearest_realizable_variant": nearest,
                    "unit_signature": str(
                        plan.get("unit_signature") or ("physical_dimensioned" if physical else "dimensionless")
                    ),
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

        # Deduplicate and prune redundant, destructive, circular, or low-signal
        # working-set candidates. Pruning is audit-only; no file is touched.
        unique: List[Dict[str, Any]] = []
        seen: set = set()
        pruned: List[Dict[str, Any]] = []
        low_yield_markers = ("destroy", "harm", "sabotage", "deceive", "cheat")
        for artifact in artifacts:
            text = _normalise(artifact["concept"])
            reason = None
            if artifact["signature"] in seen:
                reason = "duplicate_signature"
            elif any(marker in text for marker in low_yield_markers):
                reason = "destructive_or_contradictory"
            elif artifact["composite_score"] < 0.3:
                reason = "low_yield_below_threshold"
            elif artifact["scores"]["positivity"] < 0.3:
                reason = "non_constructive"
            elif not artifact["expansion_axes"]:
                reason = "no_non_math_expansion_axis"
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
        cap = max(1, int(working_set_cap or WORKING_SET_CAP))
        if len(unique) > cap:
            for artifact in unique[cap:]:
                pruned.append(
                    {
                        "artifact_id": artifact["artifact_id"],
                        "source_mode": artifact["source_mode"],
                        "composite_score": artifact["composite_score"],
                        "reason": "working_set_cap_evicted",
                    }
                )
            unique = unique[:cap]

        # Cross-axis connectivity: deterministic acyclic positive reinforcement
        # from higher-ranked to lower-ranked artifacts sharing an axis/horizon.
        for i, artifact in enumerate(unique):
            links: List[Dict[str, Any]] = []
            axes_i = set(artifact.get("expansion_axes") or [])
            horizons_i = set(artifact.get("horizons") or [])
            for target in unique[i + 1 :]:
                shared = sorted(axes_i & set(target.get("expansion_axes") or []))
                shared_h = sorted(horizons_i & set(target.get("horizons") or []))
                if not shared and not shared_h:
                    continue
                if target["artifact_id"] == artifact["artifact_id"]:
                    continue
                links.append(
                    {
                        "target_artifact_id": target["artifact_id"],
                        "target_mode": target["source_mode"],
                        "shared_axis": shared[0] if shared else None,
                        "shared_horizon": shared_h[0] if shared_h else None,
                        "reinforcement": "positive",
                        "direction": "higher_to_lower",
                        "circular": False,
                        "confidence": round(
                            0.5 + 0.4 * _unit(f"{artifact['signature']}|{target['signature']}", "link"),
                            6,
                        ),
                    }
                )
            artifact["connectivity_links"] = links
            artifact["pruned_candidates_count"] = len(pruned)

        selected = unique[: max(0, int(limit))]
        by_mode: Dict[str, Dict[str, Any]] = {}
        for mode in SOURCE_MODES:
            items = [a for a in unique if a["source_mode"] == mode]
            by_mode[mode] = {
                "count": len(items),
                "top": items[:3],
                "top_composite": items[0]["composite_score"] if items else 0.0,
                "top_transcendence": items[0]["transcendence_score"] if items else 0.0,
            }
        profile = self.expansion_profile()
        emergence_axes = sorted(
            {
                axis
                for artifact in unique
                for axis in (artifact.get("emergent_axes") or [])
            }
        )
        top_transcendence = max(
            (float(a["transcendence_score"]) for a in unique), default=0.0
        )
        link_count = sum(len(a.get("connectivity_links") or []) for a in unique)
        horizon = _regulative_horizon(
            breadth=profile["horizon_count"] + profile["catalog_axis_count"],
            depth=profile["depth_hops"],
            synthesis=len(unique) + link_count,
        )
        non_dual_pairs = sorted(
            {
                str((a.get("non_dual_tension_pair") or {}).get("pair_id"))
                for a in unique
                if a.get("non_dual_tension_pair")
            }
        )
        return {
            "ok": True,
            "engine": "peak_compiler",
            "version": 2,
            "horizon_mode": horizon["horizon_mode"],
            "regulative_horizon_mode": horizon.get("regulative_horizon_mode"),
            "horizon_gap": horizon["horizon_gap"],
            "ineffability_horizon_gap": horizon.get("ineffability_horizon_gap"),
            "ineffability_achieved": False,
            "ineffability_self_upgrade_enabled": True,
            "regulative_horizon": horizon["regulative_horizon"],
            "non_closing": True,
            "absolute_achieved": False,
            "pre_verbal_candidates": pre_verbal_candidates(limit=8),
            "pre_verbal_candidate_count": len(pre_verbal_candidates(limit=8)),
            "non_dual_pair_count": len(non_dual_pairs),
            "non_dual_pair_ids": non_dual_pairs,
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
            "working_set_cap": cap,
            "working_set_size": len(unique),
            "quarantine_audit": {
                "policy": "additive_prune_quarantine_only_no_deletion",
                "pruned_ids": [p["artifact_id"] for p in pruned],
                "pruned_reasons": sorted({p["reason"] for p in pruned}),
                "working_set_cap": cap,
            },
            "transcendental": {
                "horizon_mode": horizon["horizon_mode"],
                "regulative_horizon_mode": horizon.get("regulative_horizon_mode"),
                "horizon_gap": horizon["horizon_gap"],
                "ineffability_horizon_gap": horizon.get("ineffability_horizon_gap"),
                "ineffability_achieved": False,
                "ineffability_self_upgrade_enabled": True,
                "regulative_horizon": horizon["regulative_horizon"],
                "non_closing": True,
                "absolute_achieved": False,
                "non_dual_pair_count": len(non_dual_pairs),
                "horizon_count": profile["horizon_count"],
                "breadth": profile["breadth"],
                "catalog_axis_count": profile["catalog_axis_count"],
                "emergent_axis_count": profile["emergent_axis_count"],
                "emergent_axes": emergence_axes,
                "depth_hops": profile["depth_hops"],
                "top_transcendence_score": round(top_transcendence, 6),
                "merge_lineage_count": sum(
                    1 for a in unique if a.get("merged_lineage")
                ),
                "connectivity_link_count": sum(
                    len(a.get("connectivity_links") or []) for a in unique
                ),
                "math_or_logic_axes_present": profile["math_or_logic_axes_present"],
                "scope_isolation": profile["scope_isolation"],
                "reframing_orders": sorted(
                    {
                        int(r.get("order", 0))
                        for a in unique
                        for r in (a.get("horizon_reframings") or [])
                    }
                ),
            },
            "prior_artifact_count": len(priors),
            "generated_at": _utc_now(),
        }


def load_peak_archive(
    repo_root: Optional[Path | str] = None,
    *,
    limit: int = MAX_ARCHIVE_ENTRIES,
) -> List[Dict[str, Any]]:
    """Read a bounded compact view of prior compiled artifacts (read-only)."""
    root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parent.parent
    path = root / ARCHIVE_RELATIVE
    try:
        if path.stat().st_size > MAX_ARCHIVE_BYTES:
            with path.open("rb") as handle:
                handle.seek(max(0, path.stat().st_size - MAX_ARCHIVE_BYTES))
                payload = json.loads(handle.read().decode("utf-8", errors="replace"))
        else:
            payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    rows = payload.get("artifacts") if isinstance(payload, Mapping) else payload
    if not isinstance(rows, list):
        return []
    out: List[Dict[str, Any]] = []
    for row in rows[-max(1, int(limit)) :]:
        if isinstance(row, Mapping):
            out.append(dict(row))
    return out


def persist_peak_archive(
    repo_root: Optional[Path | str],
    result: Mapping[str, Any],
    *,
    limit: int = MAX_ARCHIVE_ENTRIES,
) -> Optional[Path]:
    """Additively persist a bounded compact archive of compiled artifacts."""
    root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parent.parent
    path = root / ARCHIVE_RELATIVE
    existing = load_peak_archive(root, limit=limit)
    seen = {PeakCompiler._prior_signature(row) for row in existing}
    compact_rows: List[Dict[str, Any]] = [dict(row) for row in existing]
    for artifact in result.get("all_artifacts") or []:
        if not isinstance(artifact, Mapping):
            continue
        signature = PeakCompiler._prior_signature(artifact)
        if signature in seen:
            continue
        seen.add(signature)
        compact_rows.append(
            {
                "artifact_id": artifact.get("artifact_id"),
                "source_mode": artifact.get("source_mode"),
                "concept": artifact.get("concept"),
                "signature": signature,
                "composite_score": artifact.get("composite_score"),
                "expansion_axes": list(artifact.get("expansion_axes") or [])[:12],
                "horizons": list(artifact.get("horizons") or [])[:8],
            }
        )
    bounded_rows = compact_rows[-max(1, int(limit)) :]
    try:
        from atomic_state import atomic_write_json

        payload = {
            "version": 1,
            "updated_at": _utc_now(),
            "artifact_count": len(bounded_rows),
            "artifacts": bounded_rows,
        }
        atomic_write_json(path, payload, indent=2, sort_keys=True)
        return path
    except Exception:
        return None


def compile_peak_artifacts(
    concepts: Optional[Sequence[str]] = None,
    *,
    cycle: int = 1,
    seed: int = 0,
    limit: int = 12,
    repo_root: Optional[Path | str] = None,
    prior_artifacts: Optional[Sequence[Mapping[str, Any]]] = None,
    working_set_cap: int = WORKING_SET_CAP,
    use_archive: bool = False,
    persist_archive: bool = False,
) -> Dict[str, Any]:
    """Module-level convenience wrapper used by telos/engineer."""
    priors: List[Mapping[str, Any]] = list(prior_artifacts or [])
    if use_archive and repo_root is not None:
        priors.extend(load_peak_archive(repo_root))
    result = PeakCompiler(repo_root).compile(
        concepts,
        cycle=cycle,
        seed=seed,
        limit=limit,
        prior_artifacts=priors,
        working_set_cap=working_set_cap,
    )
    if persist_archive and repo_root is not None:
        path = persist_peak_archive(repo_root, result)
        result["archive_path"] = str(path) if path is not None else None
    return result

# Skill pointer (loaded on demand only; never imported by this module).
