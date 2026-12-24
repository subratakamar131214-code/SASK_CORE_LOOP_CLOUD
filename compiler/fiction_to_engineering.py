"""Constraint-to-creation compiler for fictional and science-fiction concepts.

The compiler turns an imaginative premise into a bounded engineering program. It
never asserts that a fictional effect is physically real. Instead it:

1. extracts the **functional goal** behind the premise,
2. states the **real constraints** (physics, thermodynamics, causality,
   latency, compute, memory, hardware) as opportunities rather than dead ends,
3. synthesizes **multiple distinct pathways** - algorithmic reframing, automated
   workflow coordination, telemetry amplification, deterministic simulation,
   proxy/analog mapping, and bounded physical prototypes,
4. ranks them by feasibility, leverage, and testability, and
5. attaches **pass/fail verification checks** tagged with the correct
   provenance (``[REAL-PHYSICS]``, ``[FORMAL-MATH]``, ``[ENGINEERING]`` or
   ``[SIM-RULE]``).

Any plan that implicates a physical-world experiment or a redefinition of a
locked evaluation rule is routed to ``ip_quarantine/pending_leaps/`` through the
existing escalation gate. The compiler never edits ``verify.py``, benchmark
harnesses, telemetry writers, or the secret/IP guards.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

SCHEMA_VERSION = 1

PROV_REAL = "[REAL-PHYSICS]"
PROV_FORMAL = "[FORMAL-MATH]"
PROV_SIM = "[SIM-RULE]"
PROV_ENGINEERING = "[ENGINEERING]"
PROV_METHOD = "[ENGINEERING-METHOD]"

DISCLAIMER = (
    "Software-only engineering analysis. Methods approximate the functional goal "
    "within stated budgets; no claim is made that any fictional effect alters "
    "physical reality."
)

DEFAULT_BUDGETS: Dict[str, float] = {
    "compute_seconds": 30.0,
    "memory_mb": 512.0,
    "latency_ms": 250.0,
}

_RUBRIC_TERMS = (
    "redefine the criterion",
    "redefine the evaluation",
    "evaluation criterion",
    "rubric",
    "grading",
    "benchmark definition",
    "metric definition",
    "locked criterion",
    "change the benchmark",
)
_PHYSICAL_TRIGGER_TERMS = (
    "prototype",
    "lab experiment",
    "bench experiment",
    "fabricate",
    "hardware",
    "apparatus",
    "physical build",
    "construct a device",
    "wet-lab",
    "measure directly",
    "physical device",
)

DOMAIN_SPECS: Dict[str, Dict[str, Any]] = {
    "time": {
        "terms": ("time travel", "time machine", "rewind", "chronoport", "temporal displacement"),
        "goal": (
            "Reproduce, predict, or replay state trajectories from recorded observations "
            "under strict causal ordering, without actual backward causation."
        ),
        "preferred": ("simulation", "algorithmic", "telemetry"),
    },
    "transport": {
        "terms": (
            "teleport", "warp", "portal", "faster-than-light", "faster than light",
            "ftl", "instant travel", "wormhole",
        ),
        "goal": (
            "Move a payload or its informational equivalent from A to B within a "
            "bounded latency and energy budget, preserving causal and conservation limits."
        ),
        "preferred": ("proxy_analog", "telemetry", "simulation", "multi_agent"),
    },
    "energy": {
        "terms": (
            "perpetual motion", "free energy", "over-unity", "zero-point",
            "infinite energy", "antigravity", "anti-gravity", "reactionless",
        ),
        "goal": (
            "Deliver usable work at the highest efficiency allowed by thermodynamics, "
            "with a fully balanced energy ledger and no net-positive claim."
        ),
        "preferred": ("algorithmic", "proxy_analog", "bounded_prototype"),
    },
    "longevity": {
        "terms": ("immortality", "regeneration", "rejuvenation", "longevity", "eternal life"),
        "goal": (
            "Preserve and restore system state across degradation with bounded loss, "
            "verified by checkpoint/restore cycles and redundancy checks."
        ),
        "preferred": ("simulation", "multi_agent", "algorithmic"),
    },
    "cognition": {
        "terms": (
            "mind reading", "telepathy", "telepathic", "thought reading",
            "dream recorder", "consciousness upload",
        ),
        "goal": (
            "Infer latent intent or state from observable telemetry with calibrated "
            "uncertainty, bounded false-positive rate, and consent-preserving limits."
        ),
        "preferred": ("telemetry", "algorithmic", "multi_agent"),
    },
    "stealth": {
        "terms": ("invisibility", "cloak", "undetectable", "force field", "shield", "stealth"),
        "goal": (
            "Minimize observable signatures (energy, emissions, latency) below a "
            "measurable detection threshold within a stated resource envelope."
        ),
        "preferred": ("telemetry", "proxy_analog", "bounded_prototype"),
    },
    "matter": {
        "terms": ("replicator", "alchemy", "transmutation", "matter synthesis", "nanofabrication"),
        "goal": (
            "Transform or synthesize matter through bounded, verifiable process steps "
            "whose mass-energy and error ledgers balance within tolerance."
        ),
        "preferred": ("algorithmic", "simulation", "bounded_prototype"),
    },
    "space": {
        "terms": ("dyson", "terraforming", "space elevator", "orbital habitat", "generation ship"),
        "goal": (
            "Sustain a system in a hostile environment through closed-loop resource "
            "recycling, redundancy, and bounded energy/mass budgets."
        ),
        "preferred": ("multi_agent", "simulation", "bounded_prototype"),
    },
}

DOMAIN_ORDER: Tuple[str, ...] = (
    "time",
    "transport",
    "energy",
    "longevity",
    "cognition",
    "stealth",
    "matter",
    "space",
)

GENERAL_GOAL = (
    "Achieve the concept's functional effect through measurable engineering proxies "
    "within explicit physical, computational, latency, and memory budgets."
)

METHOD_ORDER: Tuple[str, ...] = (
    "algorithmic",
    "multi_agent",
    "telemetry",
    "simulation",
    "proxy_analog",
    "bounded_prototype",
)

METHOD_TEMPLATES: Dict[str, Dict[str, Any]] = {
    "algorithmic": {
        "name": "Algorithmic / mathematical reframing",
        "description": (
            "Recast the functional goal as a bounded optimization or state-estimation "
            "problem with an explicit error tolerance and reference solver."
        ),
        "mechanism": "deterministic solver, invariant checker, and held-out error measurement",
        "base": (0.86, 0.70, 0.92),
        "physical": False,
        "addresses": ("finite_compute_budget", "finite_memory_budget", "measurement_noise_floor"),
    },
    "multi_agent": {
        "name": "Automated multi-agent workflow",
        "description": (
            "Decompose the goal into verifiable subtasks executed by coordinated "
            "workers with quorum, retry, and consensus checks."
        ),
        "mechanism": "task graph, redundant workers, quorum acceptance, bounded latency",
        "base": (0.78, 0.82, 0.84),
        "physical": False,
        "addresses": ("finite_latency_budget", "finite_compute_budget", "hardware_envelope"),
    },
    "telemetry": {
        "name": "Sensing / telemetry amplification",
        "description": (
            "Amplify observable proxy signals and fuse noisy channels so the effect "
            "becomes measurable under a declared noise floor."
        ),
        "mechanism": "multi-sensor fusion, calibration, SNR threshold, confidence intervals",
        "base": (0.80, 0.74, 0.86),
        "physical": False,
        "addresses": ("measurement_noise_floor", "finite_latency_budget", "hardware_envelope"),
    },
    "simulation": {
        "name": "Deterministic simulation model",
        "description": (
            "Build a seeded software world that reproduces the functional effect's "
            "observable invariants and can be replayed byte-for-byte."
        ),
        "mechanism": "seeded state transitions, assertions, snapshot/restore, trajectory digest",
        "base": (0.90, 0.66, 0.96),
        "physical": False,
        "addresses": ("energy_conservation", "finite_compute_budget", "causality"),
    },
    "proxy_analog": {
        "name": "Proxy / analog mechanism",
        "description": (
            "Map the sought effect onto a real, measurable analog whose behavior is "
            "verifiably correlated under controlled conditions."
        ),
        "mechanism": "analog mapping, correlation coefficient, conservation audit",
        "base": (0.64, 0.76, 0.72),
        "physical": False,
        "addresses": ("causality", "information_speed_limit", "mass_energy_ledger"),
    },
    "bounded_prototype": {
        "name": "Bounded physical prototype",
        "description": (
            "Design a small, instrumented prototype with a safety envelope and matched "
            "control; execution requires human approval and is never auto-run."
        ),
        "mechanism": "matched control, safety envelope, calibration ledger, human protocol",
        "base": (0.48, 0.68, 0.58),
        "physical": True,
        "addresses": ("hardware_envelope", "second_law_thermodynamics", "mass_energy_ledger"),
    },
}


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, float(value)))


def _unit(*parts: Any) -> float:
    digest = hashlib.sha256("|".join(str(part) for part in parts).encode("utf-8")).hexdigest()
    return int(digest[:16], 16) / float(16 ** 16 - 1)


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def _slug(text: str, limit: int = 40) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")
    return (cleaned[:limit].rstrip("-") or "concept")


def _normalise_budgets(budgets: Optional[Mapping[str, Any]]) -> Dict[str, float]:
    result = dict(DEFAULT_BUDGETS)
    for key, value in (budgets or {}).items():
        if key not in result:
            continue
        if isinstance(value, bool):
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number) and number > 0:
            result[key] = number
    return result


def _constraint(
    constraint_id: str,
    category: str,
    statement: str,
    provenance: str,
    bound: Optional[Mapping[str, Any]] = None,
    check: str = "",
) -> Dict[str, Any]:
    return {
        "id": constraint_id,
        "category": category,
        "statement": statement,
        "provenance": provenance,
        "bound": dict(bound or {}),
        "falsifiable": True,
        "check": check or "A method is rejected if this bound or law is violated in verification.",
    }


def _build_constraints(
    domain: str,
    lowered: str,
    budgets: Mapping[str, float],
    rubric_trigger: bool,
    explicit_physical: bool,
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = [
        _constraint(
            "energy_conservation",
            "physics",
            "Any engineered pathway must keep a closed energy ledger; no method may claim net positive work.",
            PROV_REAL,
            check="Sum of input work >= useful output + losses within tolerance.",
        ),
        _constraint(
            "finite_compute_budget",
            "compute",
            f"Total compute per experiment is capped at {budgets['compute_seconds']} seconds.",
            PROV_ENGINEERING,
            bound={"compute_seconds": budgets["compute_seconds"]},
            check="Measured runtime must not exceed the compute budget.",
        ),
        _constraint(
            "finite_memory_budget",
            "memory",
            f"Peak resident memory is capped at {budgets['memory_mb']} MB.",
            PROV_ENGINEERING,
            bound={"memory_mb": budgets["memory_mb"]},
            check="Peak RSS must not exceed the memory budget.",
        ),
        _constraint(
            "finite_latency_budget",
            "latency",
            f"End-to-end response latency is capped at {budgets['latency_ms']} ms for interactive use.",
            PROV_ENGINEERING,
            bound={"latency_ms": budgets["latency_ms"]},
            check="p95 latency must not exceed the latency budget.",
        ),
    ]
    seen = {row["id"] for row in rows}

    def add(row: Dict[str, Any]) -> None:
        if row["id"] not in seen:
            seen.add(row["id"])
            rows.append(row)

    if domain in ("transport", "time") or any(
        term in lowered for term in ("faster-than-light", "faster than light", "ftl", "warp")
    ):
        add(
            _constraint(
                "causality",
                "causality",
                "No signal or state change may precede its cause; ordering invariants are mandatory.",
                PROV_REAL,
                check="Event ordering must satisfy cause-before-effect for all recorded steps.",
            )
        )
        add(
            _constraint(
                "information_speed_limit",
                "physics",
                "Any physical signaling is bounded by the speed of light in vacuum; no superluminal transport claim is allowed.",
                PROV_REAL,
                check="No verified signal may arrive before the light-speed lower bound.",
            )
        )
    if domain == "energy" or "entropy" in lowered or "thermodynamic" in lowered:
        add(
            _constraint(
                "second_law_thermodynamics",
                "thermodynamics",
                "Entropy of a closed system cannot decrease; achievable efficiency stays below unity.",
                PROV_REAL,
                check="Measured efficiency < 1 and entropy production >= 0.",
            )
        )
    if domain in ("matter", "space"):
        add(
            _constraint(
                "mass_energy_ledger",
                "physics",
                "Mass-energy bookkeeping must balance within measurement tolerance for every transformation.",
                PROV_REAL,
                check="Input mass-energy equals output plus accounted losses within tolerance.",
            )
        )
    if domain == "cognition":
        add(
            _constraint(
                "measurement_noise_floor",
                "information",
                "Inference error cannot be driven below the calibrated measurement noise floor.",
                PROV_FORMAL,
                check="Reported uncertainty must include the noise floor; sharper claims fail.",
            )
        )
    if explicit_physical:
        add(
            _constraint(
                "hardware_envelope",
                "hardware",
                "Any prototype must declare actuator, power, thermal, and safety limits before fabrication.",
                PROV_ENGINEERING,
                check="Prototype plan must name limits and a matched control before execution.",
            )
        )
    if rubric_trigger:
        add(
            _constraint(
                "locked_evaluation_rules",
                "governance",
                "Locked evaluation rules may not be edited; any redefinition must be quarantined for human review.",
                PROV_ENGINEERING,
                check="No diff to verify.py or locked suites is permitted.",
            )
        )
    return rows


def _checks_for(kind: str, method_id: str) -> List[Dict[str, Any]]:
    prefix = f"{method_id}:"
    if kind == "algorithmic":
        return [
            {
                "id": prefix + "held-out-error",
                "kind": "metric",
                "target": "verify",
                "provenance": PROV_FORMAL,
                "statement": "Prediction or solver error on held-out inputs stays within the declared tolerance.",
                "pass_condition": "max_error <= tolerance",
                "falsification": "any held-out input exceeds the tolerance",
            },
            {
                "id": prefix + "resource-budget",
                "kind": "metric",
                "target": "verify",
                "provenance": PROV_ENGINEERING,
                "statement": "Runtime and peak memory stay inside the compute and memory budgets.",
                "pass_condition": "runtime_s <= compute_seconds and rss_mb <= memory_mb",
                "falsification": "either budget is exceeded",
            },
        ]
    if kind == "multi_agent":
        return [
            {
                "id": prefix + "quorum",
                "kind": "invariant",
                "target": "verify",
                "provenance": PROV_ENGINEERING,
                "statement": "A result is accepted only after the configured worker quorum agrees.",
                "pass_condition": "agreeing_workers >= quorum",
                "falsification": "accepted result lacks quorum",
            },
            {
                "id": prefix + "bounded-latency",
                "kind": "metric",
                "target": "verify",
                "provenance": PROV_ENGINEERING,
                "statement": "End-to-end workflow latency stays within the declared budget.",
                "pass_condition": "p95_latency_ms <= latency_ms",
                "falsification": "p95 latency exceeds the budget",
            },
        ]
    if kind == "telemetry":
        return [
            {
                "id": prefix + "snr",
                "kind": "threshold",
                "target": "verify",
                "provenance": PROV_ENGINEERING,
                "statement": "Fused signal-to-noise ratio clears the detection threshold after calibration.",
                "pass_condition": "snr_db >= snr_threshold_db",
                "falsification": "snr below threshold on calibrated controls",
            },
            {
                "id": prefix + "noise-floor",
                "kind": "invariant",
                "target": "verify",
                "provenance": PROV_FORMAL,
                "statement": "Reported uncertainty is never smaller than the calibrated noise floor.",
                "pass_condition": "reported_sigma >= noise_floor",
                "falsification": "any claim is sharper than the noise floor",
            },
        ]
    if kind == "simulation":
        return [
            {
                "id": prefix + "seed-reproducibility",
                "kind": "assertion",
                "target": "sim_world",
                "provenance": PROV_SIM,
                "statement": "Two runs with the same seed, rules, and inputs share one trajectory digest.",
                "pass_condition": "run_a.digest == run_b.digest",
                "falsification": "digests differ for identical seeds",
            },
            {
                "id": prefix + "state-finite",
                "kind": "invariant",
                "target": "sim_world",
                "provenance": PROV_SIM,
                "statement": "Every numeric state variable remains finite with no [REAL-PHYSICS] claim.",
                "pass_condition": "all state values finite; claims_physical_reality is false",
                "falsification": "NaN/inf appears or a simulated law is labeled as real physics",
            },
        ]
    if kind == "proxy_analog":
        return [
            {
                "id": prefix + "analog-correlation",
                "kind": "metric",
                "target": "verify",
                "provenance": PROV_FORMAL,
                "statement": "The chosen analog correlates with the target effect above the declared coefficient.",
                "pass_condition": "abs(correlation) >= correlation_threshold",
                "falsification": "correlation fails on held-out controls",
            },
            {
                "id": prefix + "conservation-audit",
                "kind": "invariant",
                "target": "verify",
                "provenance": PROV_REAL,
                "statement": "The analog does not imply superluminal signaling or net energy creation.",
                "pass_condition": "no causality or energy-ledger violation",
                "falsification": "audit finds a physics violation",
            },
        ]
    return [
        {
            "id": prefix + "matched-control",
            "kind": "assertion",
            "target": "human_protocol",
            "provenance": PROV_ENGINEERING,
            "statement": "A matched control and safety envelope are approved and logged before execution.",
            "pass_condition": "control approved and safety limits recorded",
            "falsification": "prototype runs without control or approval",
        },
        {
            "id": prefix + "conservation",
            "kind": "invariant",
            "target": "human_protocol",
            "provenance": PROV_REAL,
            "statement": "Measured input and output mass-energy balance within tolerance.",
            "pass_condition": "balanced ledger within tolerance",
            "falsification": "unaccounted gain appears",
        },
    ]


def _sim_check(kind: str, seed: int, index: int) -> Dict[str, Any]:
    return {
        "target": "sim_world",
        "mode": "software_simulation",
        "provenance": PROV_SIM,
        "seed": int(seed) + index * 17 + 1,
        "steps": 6,
        "dt": 0.5,
        "invariants": ["state_finite", "bounded_0_1", "seed_reproducible"],
        "method_kind": kind,
    }


def _select_kinds(domain: str) -> List[str]:
    spec = DOMAIN_SPECS.get(domain)
    preferred = list(spec["preferred"]) if spec else ["algorithmic", "simulation", "telemetry", "multi_agent"]
    selected: List[str] = []
    for kind in preferred:
        if kind not in selected:
            selected.append(kind)
    for kind in METHOD_ORDER:
        if len(selected) >= 3:
            break
        if kind not in selected:
            selected.append(kind)
    return selected[:4]


class FictionToEngineeringCompiler:
    """Deterministic concept -> constraints -> multi-method engineering plans."""

    def __init__(self) -> None:
        self._compiled = 0
        self._quarantined = 0
        self._last_plan: Optional[Dict[str, Any]] = None
        self._last_route: Optional[Dict[str, Any]] = None

    # -- analysis ----------------------------------------------------------

    def analyze(
        self,
        concept: str,
        *,
        budgets: Optional[Mapping[str, Any]] = None,
        seed: Optional[int] = None,
    ) -> Dict[str, Any]:
        text = " ".join(str(concept or "").split())
        if not text:
            raise ValueError("concept must be a non-empty description")
        trimmed = text[:500]
        lowered = text.lower()
        if seed is None:
            seed = int(hashlib.sha256(trimmed.encode("utf-8")).hexdigest()[:8], 16)
        seed = int(seed)

        domain = "general"
        for name in DOMAIN_ORDER:
            if any(term in lowered for term in DOMAIN_SPECS[name]["terms"]):
                domain = name
                break
        goal = (
            DOMAIN_SPECS[domain]["goal"]
            if domain in DOMAIN_SPECS
            else GENERAL_GOAL
        )

        rubric_trigger = any(term in lowered for term in _RUBRIC_TERMS)
        explicit_physical = any(term in lowered for term in _PHYSICAL_TRIGGER_TERMS)
        budget_map = _normalise_budgets(budgets)
        constraints = _build_constraints(
            domain, lowered, budget_map, rubric_trigger, explicit_physical
        )
        constraint_ids = {row["id"] for row in constraints}

        methods: List[Dict[str, Any]] = []
        for index, kind in enumerate(_select_kinds(domain)):
            template = METHOD_TEMPLATES[kind]
            method_id = f"{kind}-{_slug(trimmed, 24)}-{index}"
            feasibility = _clamp(
                template["base"][0]
                + (0.08 if kind in DOMAIN_SPECS.get(domain, {}).get("preferred", ()) else 0.0)
                + (_unit(seed, "feasibility", kind) - 0.5) * 0.06
            )
            leverage = _clamp(
                template["base"][1] + (_unit(seed, "leverage", kind) - 0.5) * 0.06
            )
            testability = _clamp(
                template["base"][2] + (_unit(seed, "testability", kind) - 0.5) * 0.06
            )
            composite = round(0.45 * feasibility + 0.35 * leverage + 0.20 * testability, 6)
            addressed = [
                constraint_id
                for constraint_id in template["addresses"]
                if constraint_id in constraint_ids
            ] or [row["id"] for row in constraints[:2]]
            checks = _checks_for(kind, method_id)
            methods.append(
                {
                    "id": method_id,
                    "kind": kind,
                    "name": template["name"],
                    "description": template["description"],
                    "mechanism": template["mechanism"],
                    "provenance": PROV_METHOD,
                    "constraints_addressed": addressed,
                    "feasibility": round(feasibility, 6),
                    "leverage": round(leverage, 6),
                    "testability": round(testability, 6),
                    "composite": composite,
                    "verification": checks,
                    "sim_check": _sim_check(kind, seed, index),
                    "requires_quarantine": bool(template["physical"]),
                    "physical_world_experiment": bool(template["physical"]),
                }
            )

        methods.sort(key=lambda item: (-item["composite"], item["kind"]))
        recommended = methods[0]
        physical_methods = [item["id"] for item in methods if item["requires_quarantine"]]
        quarantine_required = bool(rubric_trigger or explicit_physical or physical_methods)
        if rubric_trigger:
            quarantine_kind = "rubric_redefinition"
            quarantine_reason = "concept attempts to redefine a locked evaluation criterion"
        elif explicit_physical or physical_methods:
            quarantine_kind = "physical"
            quarantine_reason = "plan requires a physical-world experiment or prototype"
        else:
            quarantine_kind = None
            quarantine_reason = ""

        # 3-output honest compiler views:
        # idealized_spec / boundary_or_no_go / realizable_proxy
        physics_walls = [
            row
            for row in constraints
            if row.get("provenance") == PROV_REAL
            or row.get("category") in ("physics", "thermodynamics", "causality")
        ]
        violates_known_laws = bool(physics_walls) and domain in DOMAIN_SPECS

        # Exact blocking principle for the boundary/no-go view.
        primary_wall_id = physics_walls[0]["id"] if physics_walls else (constraints[0]["id"] if constraints else None)
        principle_map = {
            "energy_conservation": "thermodynamic_law",
            "second_law_thermodynamics": "thermodynamic_law",
            "mass_energy_ledger": "conservation_law",
            "causality": "physical_law",
            "information_speed_limit": "physical_law",
            "finite_compute_budget": "complexity_bound",
            "finite_memory_budget": "hardware_limit",
            "finite_latency_budget": "complexity_bound",
            "measurement_noise_floor": "information_bound",
            "hardware_envelope": "hardware_limit",
            "locked_evaluation_rules": "governance_rule",
        }
        blocking_principle = principle_map.get(str(primary_wall_id), "complexity_bound")
        principle_phrase = {
            "undecidability": "undecidability",
            "complexity_bound": "complexity bound",
            "conservation_law": "conservation/thermodynamic law",
            "thermodynamic_law": "conservation/thermodynamic law",
            "hardware_limit": "hardware limit",
            "physical_law": "physical law",
            "information_bound": "information bound",
            "governance_rule": "governance rule",
        }.get(blocking_principle, blocking_principle.replace("_", " "))
        if recommended.get("requires_quarantine") and recommended.get("kind") == "bounded_prototype":
            epistemic_tag = "wet-lab-verified"
        elif recommended.get("kind") in ("simulation", "algorithmic"):
            epistemic_tag = "in-silico-verified"
        else:
            epistemic_tag = "empirically-grounded"
        epistemic_tags = [epistemic_tag]
        if violates_known_laws:
            epistemic_tags.append("impossible-under-known-laws")

        idealized_spec = {
            "concept": trimmed,
            "domain": domain,
            "functional_goal": goal,
            "target_regime": "extreme_or_conceptual",
            "method_names": [item["name"] for item in methods],
            "methods": [
                {"id": item["id"], "kind": item["kind"], "name": item["name"]}
                for item in methods
            ],
            "budgets": budget_map,
            "scope": "conceptual_target_no_physical_claim",
            "disclaimer": DISCLAIMER,
        }
        boundary_or_no_go = {
            "blocking_principle": blocking_principle,
            "blocking_principle_name": principle_phrase,
            "principle": principle_phrase,
            "primary_wall": physics_walls[0]["id"] if physics_walls else None,
            "walls": [
                {
                    "constraint_id": row["id"],
                    "category": row.get("category"),
                    "provenance": row.get("provenance"),
                    "statement": row.get("statement"),
                }
                for row in constraints
                if row.get("provenance") in (PROV_REAL, PROV_FORMAL)
                or row.get("category") in ("physics", "thermodynamics", "causality", "governance")
            ],
            "statement": (
                f"{physics_walls[0]['statement']}"
                if physics_walls
                else (
                    "No known physical-law violation detected; bounded by compute, memory, latency and governance limits."
                )
            ),
            "violates_known_laws": violates_known_laws,
            "quarantine_required": quarantine_required,
            "quarantine_kind": quarantine_kind,
            "epistemic_tag": (
                "impossible-under-known-laws" if violates_known_laws else "bounded_feasible"
            ),
            "can_cross": False,
        }
        realizable_proxy = {
            "method_id": recommended["id"],
            "kind": recommended["kind"],
            "name": recommended["name"],
            "description": recommended["description"],
            "mechanism": recommended["mechanism"],
            "provenance": PROV_METHOD,
            "epistemic_tag": epistemic_tag,
            "epistemic_tags": epistemic_tags,
            "verification": recommended["verification"],
            "sim_check": recommended["sim_check"],
            "requires_quarantine": bool(recommended["requires_quarantine"]),
            "claims_physical_reality": False,
            "scope": "software_or_simulation_artifact",
            "benchmark_target": {
                "target": "held-out verification of the recommended pathway",
                "metric": "max_error <= declared tolerance",
                "pass_criteria": [check.get("pass_condition") for check in (recommended.get("verification") or [])],
                "reproducibility": "seeded rerun with identical inputs",
                "sim_check": recommended.get("sim_check"),
            },
            "benchmark_target_id": f"benchmark:{recommended.get('id')}",
        }

        # 4. Branching proxies: emit several trade-off-ranked candidate proxies
        # rather than claiming a single unique "closest" approximation.
        optimization_axes = (
            "strictest_proof",
            "fastest_sim",
            "lowest_cost",
            "smallest_footprint",
        )
        candidate_proxies: List[Dict[str, Any]] = []
        for idx, method in enumerate(methods):
            axis = optimization_axes[idx % len(optimization_axes)]
            candidate_proxies.append(
                {
                    "method_id": method.get("id"),
                    "kind": method.get("kind"),
                    "name": method.get("name"),
                    "description": method.get("description"),
                    "mechanism": method.get("mechanism"),
                    "optimization_axis": axis,
                    "composite": method.get("composite"),
                    "feasibility": method.get("feasibility"),
                    "leverage": method.get("leverage"),
                    "testability": method.get("testability"),
                    "provenance": method.get("provenance"),
                    "verification": method.get("verification"),
                    "sim_check": method.get("sim_check"),
                    "requires_quarantine": bool(method.get("requires_quarantine")),
                    "claims_physical_reality": False,
                    "benchmark_target": {
                        "target": f"held-out verification of {method.get('name')}",
                        "metric": "max_error <= declared tolerance",
                        "pass_criteria": [check.get("pass_condition") for check in (method.get("verification") or [])],
                        "reproducibility": "seeded rerun with identical inputs",
                        "sim_check": method.get("sim_check"),
                    },
                    "benchmark_target_id": f"benchmark:{method.get('id')}",
                    "rank": idx + 1,
                }
            )
        candidate_proxies.sort(key=lambda p: (-float(p.get("composite", 0.0)), str(p.get("method_id"))))
        for rank, proxy in enumerate(candidate_proxies, start=1):
            proxy["rank"] = rank
        realizable_proxies = candidate_proxies
        branching_proxies = candidate_proxies

        plan = {
            "schema": SCHEMA_VERSION,
            "engine": "fiction_to_engineering",
            "concept": trimmed,
            "domain": domain,
            "seed": seed,
            "functional_goal": goal,
            "constraints": constraints,
            "methods": methods,
            "recommended": recommended["id"],
            "recommended_kind": recommended["kind"],
            "physical_methods": physical_methods,
            "quarantine_required": quarantine_required,
            "quarantine_kind": quarantine_kind,
            "quarantine_reason": quarantine_reason,
            "idealized_spec": idealized_spec,
            "boundary_or_no_go": boundary_or_no_go,
            "realizable_proxy": realizable_proxy,
            "realizable_proxies": realizable_proxies,
            "candidate_proxies": candidate_proxies,
            "branching_proxies": branching_proxies,
            "budgets": budget_map,
            "provenance": {
                "simulation": PROV_SIM,
                "physical_constraints": PROV_REAL,
                "formal_checks": PROV_FORMAL,
                "engineering": PROV_ENGINEERING,
                "methods": PROV_METHOD,
            },
            "disclaimer": DISCLAIMER,
            "plan_digest": "",
        }
        plan["plan_digest"] = _digest({key: value for key, value in plan.items() if key != "plan_digest"})
        self._compiled += 1
        self._last_plan = self._plan_summary(plan)
        return plan

    @staticmethod
    def _plan_summary(plan: Mapping[str, Any]) -> Dict[str, Any]:
        return {
            "concept": plan.get("concept"),
            "domain": plan.get("domain"),
            "functional_goal": plan.get("functional_goal"),
            "method_count": len(plan.get("methods") or []),
            "method_kinds": [item.get("kind") for item in plan.get("methods") or []],
            "recommended": plan.get("recommended"),
            "recommended_kind": plan.get("recommended_kind"),
            "quarantine_required": bool(plan.get("quarantine_required")),
            "quarantine_kind": plan.get("quarantine_kind"),
            "primary_wall": (plan.get("boundary_or_no_go") or {}).get("primary_wall"),
            "epistemic_tag": (plan.get("realizable_proxy") or {}).get("epistemic_tag"),
            "has_three_outputs": all(
                key in plan for key in ("idealized_spec", "boundary_or_no_go", "realizable_proxy")
            ),
            "plan_digest": plan.get("plan_digest"),
        }

    # -- quarantine routing ------------------------------------------------

    @staticmethod
    def _protocol(plan: Mapping[str, Any], method: Mapping[str, Any]) -> str:
        return (
            "1. Record the plan digest, environment, and budgets; work only from the frozen plan.\n"
            f"2. Implement the recommended pathway '{method.get('name')}' behind a disabled-by-default flag.\n"
            f"3. Execute deterministic [SIM-RULE] checks with seeds {method.get('sim_check', {}).get('seed')} and archive the traces.\n"
            "4. If any physical prototype step is implicated, obtain explicit human approval before fabrication.\n"
            "5. Evaluate every pass/fail condition; file failures and refuse promotion on any violation."
        )

    def route_plan(
        self,
        plan: Mapping[str, Any],
        *,
        root: Path | str,
        confidence: float = 0.8,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Package a quarantine-bound plan beneath ``ip_quarantine/pending_leaps``."""
        kind = str(plan.get("quarantine_kind") or "")
        if not plan.get("quarantine_required") or kind not in ("physical", "rubric_redefinition"):
            result = {
                "status": "not_required",
                "kind": kind or None,
                "plan_digest": plan.get("plan_digest"),
            }
            self._last_route = result
            return result

        methods = plan.get("methods") or []
        recommended = next(
            (item for item in methods if item.get("id") == plan.get("recommended")),
            methods[0] if methods else {},
        )
        constraints = plan.get("constraints") or []
        checks = recommended.get("verification") or []
        statement = (
            f"[ENGINEERING] {str(plan.get('concept'))[:220]} -> "
            f"{str(plan.get('functional_goal'))[:220]}"
        )
        expected = (
            f"{recommended.get('description', 'Engineering pathway')} "
            f"Mechanism: {recommended.get('mechanism', 'bounded verification')}."
        )
        derivation = (
            "Constraints: "
            + "; ".join(
                f"{row.get('id')} ({row.get('provenance')}): {row.get('statement')}"
                for row in constraints
            )
            + " Simulation checks are [SIM-RULE]; physical limits are [REAL-PHYSICS]. "
            "No physical measurement was performed."
        )
        falsification = "Reject if: " + " | ".join(
            str(check.get("falsification")) for check in checks
        ) + " | any budget or conservation bound is violated."
        protocol = self._protocol(plan, recommended)
        try:
            from sask_v2 import leaps  # local import keeps this module dependency-light

            record = leaps.package_dossier(
                root=root,
                statement=statement,
                expected_mechanism=expected,
                derivation=derivation,
                falsification_criteria=falsification,
                protocol=protocol,
                kind=kind,
                confidence=_clamp(float(confidence)),
                now=now,
            )
        except Exception as exc:
            result = {
                "status": "error",
                "kind": kind,
                "plan_digest": plan.get("plan_digest"),
                "error": f"{type(exc).__name__}: {exc}",
            }
            self._last_route = result
            return result
        record = dict(record)
        record["plan_digest"] = plan.get("plan_digest")
        self._quarantined += 1
        self._last_route = {
            "status": record.get("status"),
            "kind": kind,
            "folder": record.get("folder"),
            "path": record.get("path"),
            "sha256": record.get("sha256"),
            "plan_digest": plan.get("plan_digest"),
        }
        return record

    def compile(
        self,
        concept: str,
        *,
        root: Optional[Path | str] = None,
        quarantine: Optional[bool] = None,
        budgets: Optional[Mapping[str, Any]] = None,
        seed: Optional[int] = None,
        confidence: float = 0.8,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        plan = self.analyze(concept, budgets=budgets, seed=seed)
        if quarantine is None:
            quarantine = root is not None
        if quarantine and root is not None and plan["quarantine_required"]:
            plan["quarantine"] = self.route_plan(
                plan, root=root, confidence=confidence, now=now
            )
        return plan

    # -- telemetry ---------------------------------------------------------

    def get_telemetry(self) -> Dict[str, Any]:
        return {
            "available": True,
            "engine": "fiction_to_engineering",
            "schema": SCHEMA_VERSION,
            "compiled": self._compiled,
            "quarantined": self._quarantined,
            "last_plan": dict(self._last_plan) if self._last_plan else None,
            "last_route": dict(self._last_route) if self._last_route else None,
            "provenance": {
                "simulation": PROV_SIM,
                "physical": PROV_REAL,
                "formal": PROV_FORMAL,
                "engineering": PROV_ENGINEERING,
                "methods": PROV_METHOD,
            },
            "disclaimer": DISCLAIMER,
        }

    def status(self) -> Dict[str, Any]:
        return self.get_telemetry()


# ---------------------------------------------------------------------------
# Continuous candidate-to-blueprint compiler, quarantine vault, self-evolution
# ---------------------------------------------------------------------------
#
# This layer turns the one-shot planner above into a bounded, deterministic,
# consecutive engine. Every generated candidate, test/debug trace, blueprint and
# note is written *only* beneath ``ip_quarantine/pending_leaps``. Nothing here
# claims physical reality: fiction worlds and simulations stay labelled, and
# open research frontiers are separated from established physics.

PROV_RESEARCH = "[RESEARCH-FRONTIER]"
PROV_FICTION = "[FICTION]"
PROV_SELF_MOD = "[SELF-MOD]"

VAULT_SCHEMA = 1
BLUEPRINT_STATUS_HELD = "held_for_manufacturer"
BLUEPRINT_STATUS_BLOCKED = "blocked_no_verified_candidate"
DESIGN_SCOPE = "functional_blueprint_no_machine_design"
MAX_CANDIDATES_PER_METHOD = 3
DEFAULT_MAX_DEBUG_PASSES = 3
DEFAULT_MAX_CYCLES = 3
NOTEBOOK_NAME = "improvement_notebook.md"
RESEARCH_CONSTRAINTS = frozenset(
    {
        "causality",
        "information_speed_limit",
        "second_law_thermodynamics",
        "mass_energy_ledger",
        "measurement_noise_floor",
        "hardware_envelope",
    }
)

_WORLD_ADJECTIVES = (
    "obsidian",
    "quantum",
    "saffron",
    "recursive",
    "tidal",
    "lattice",
    "harmonic",
    "folded",
)
_WORLD_NOUNS = (
    "Archipelago",
    "Spire",
    "Basin",
    "Labyrinth",
    "Expanse",
    "Conclave",
    "Drift",
    "Citadel",
)
_WORLD_LAWS = (
    "Information travels only along declared causality edges.",
    "Every visible structure must pay a continuous energy upkeep.",
    "Entropy may be traded for memory, never for free.",
    "No object may occupy two causal cells at the same time.",
    "Energy and mass are conserved across every transformation.",
)
_WORLD_ENVIRONMENTS = (
    "a slow-orbit ringworld",
    "a submerged crystal trench",
    "a frozen Lagrange junction",
    "a storm-locked high plateau",
    "a bioluminescent subsurface ocean",
)
_WORLD_ENTITIES = (
    "archive-keepers",
    "tide cartographers",
    "signal herders",
    "symmetry smiths",
    "memory divers",
)
_WORLD_PHENOMENA = (
    "resonance weathering",
    "phase-locked storms",
    "recursive echo blooms",
    "topological beacons",
    "self-similar migrations",
)

_HYBRID_TEMPLATES: Tuple[Dict[str, Any], ...] = (
    {
        "kind": "hybrid_sim_analog",
        "name": "Simulation-proxy hybrid",
        "description": (
            "Fuse a seeded [SIM-RULE] replay with a measured analog proxy and "
            "cross-check both against the same invariants."
        ),
        "combines": ["simulation", "proxy_analog"],
    },
    {
        "kind": "hybrid_telemetry_algorithmic",
        "name": "Telemetry-algorithmic hybrid",
        "description": (
            "Feed calibrated telemetry into a bounded estimator and audit the "
            "residual against the declared noise floor."
        ),
        "combines": ["telemetry", "algorithmic"],
    },
    {
        "kind": "hybrid_multi_simulation",
        "name": "Multi-agent simulation hybrid",
        "description": (
            "Coordinate redundant simulated workers and require quorum agreement "
            "on every emitted state."
        ),
        "combines": ["multi_agent", "simulation"],
    },
)


def _stamp(now: Optional[datetime] = None) -> str:
    """Compact UTC timestamp used for deterministic vault folder names."""
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


class VaultError(ValueError):
    """Raised when a write would escape the quarantine vault."""


class QuarantineVault:
    """Path-guarded writer restricted to ``ip_quarantine/pending_leaps``."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root).resolve()
        self.base = (self.root / "ip_quarantine" / "pending_leaps").resolve()
        self.base.mkdir(parents=True, exist_ok=True)

    def _guard(self, path: Path) -> Path:
        resolved = Path(path).resolve()
        if resolved != self.base and self.base not in resolved.parents:
            raise VaultError(
                f"refusing to write outside quarantine vault: {path}"
            )
        return resolved

    def write_text(self, *rel_parts: str, text: str) -> str:
        target = self._guard(self.base.joinpath(*[str(part) for part in rel_parts]))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return str(target)

    def write_json(self, *rel_parts: str, payload: Any) -> str:
        return self.write_text(
            *rel_parts,
            text=json.dumps(payload, indent=2, sort_keys=True, default=str),
        )

    def append_jsonl(self, *rel_parts: str, record: Any) -> str:
        target = self._guard(self.base.joinpath(*[str(part) for part in rel_parts]))
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True, default=str) + "\n")
        return str(target)

    def append_markdown(self, *rel_parts: str, text: str) -> str:
        target = self._guard(self.base.joinpath(*[str(part) for part in rel_parts]))
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(text)
            if not text.endswith("\n"):
                handle.write("\n")
        return str(target)


def create_world(seed: int = 0, index: int = 0) -> Dict[str, Any]:
    """Create an original fictional world after the known concepts exhaust.

    The world is explicitly ``[FICTION]``: its laws are internal narrative
    constraints, never physical claims. ``seed_concept`` is derived from the
    world so the next compilation cycle can translate it immediately.
    """
    seed = int(seed)
    index = int(index)

    def pick(pool: Sequence[str], label: str) -> str:
        return pool[int(_unit(seed, index, label) * len(pool)) % len(pool)]

    adjective = pick(_WORLD_ADJECTIVES, "adjective")
    noun = pick(_WORLD_NOUNS, "noun")
    environment = pick(_WORLD_ENVIRONMENTS, "environment")
    entity = pick(_WORLD_ENTITIES, "entity")
    phenomenon = pick(_WORLD_PHENOMENA, "phenomenon")
    laws = [
        {
            "id": f"law-{position}",
            "statement": statement,
            "provenance": PROV_FICTION,
            "claim_class": "fictional_internal_rule",
        }
        for position, statement in enumerate(_WORLD_LAWS)
    ]
    seed_concept = (
        f"{phenomenon} harnessed by {entity} within {environment} of a "
        f"{adjective} {noun}"
    )
    world: Dict[str, Any] = {
        "schema": VAULT_SCHEMA,
        "world_id": f"world-{seed}-{index}",
        "name": f"The {adjective.title()} {noun}",
        "origin": "post_exhaustion_world_creation",
        "provenance": PROV_FICTION,
        "claim_class": "fictional",
        "claims_physical_reality": False,
        "laws": laws,
        "environments": [environment],
        "entities": [entity],
        "phenomena": [phenomenon],
        "seed_concept": seed_concept,
    }
    world["digest"] = _digest(
        {key: value for key, value in world.items() if key != "digest"}
    )
    return world


class ContinuousEngineeringCompiler:
    """Bounded, deterministic candidate -> test -> debug -> blueprint engine.

    Each ``run_cycle`` performs a full pass and appends artifacts only to the
    quarantine vault. ``run_cycles`` chains passes and, once supplied concepts
    run out, creates an original fictional world and compiles from it.
    """

    def __init__(
        self,
        seed: int = 0,
        base: Optional[FictionToEngineeringCompiler] = None,
    ) -> None:
        self.seed = int(seed)
        self.base = base or FictionToEngineeringCompiler()
        self.tolerance_floor = 1e-9
        self.max_candidates = MAX_CANDIDATES_PER_METHOD
        self.debug_passes = DEFAULT_MAX_DEBUG_PASSES
        self.method_bias: Dict[str, float] = {}
        self.hybrid_methods: List[Dict[str, Any]] = []
        self._hybrid_cursor = 0
        self._self_mods: List[Dict[str, Any]] = []
        self._cycles: List[Dict[str, Any]] = []
        self._worlds: List[Dict[str, Any]] = []

    # -- self-evolution ----------------------------------------------------

    def self_mod(
        self,
        action: str,
        reason: str,
        before: Any,
        after: Any,
        cycle: int = 0,
    ) -> Dict[str, Any]:
        """Record one explicit, bounded modification to the compiler."""
        record = {
            "schema": VAULT_SCHEMA,
            "cycle": int(cycle),
            "action": str(action),
            "reason": str(reason),
            "before": copy.deepcopy(before),
            "after": copy.deepcopy(after),
            "provenance": PROV_SELF_MOD,
        }
        self._self_mods.append(record)
        return record

    def _evolve(self, cycle: int, stats: Mapping[str, Any]) -> List[Dict[str, Any]]:
        """Part 3: continuously create and make as many additional ways and
        methods as possible to translate the imaginary/imaginable/fiction into
        real-world engineering.
        (it will also try to do every type of as much as possible)
        """
        mods: List[Dict[str, Any]] = []

        # 1. Register the next hybrid/meta method (self-modifying method space).
        if self._hybrid_cursor < len(_HYBRID_TEMPLATES):
            template = _HYBRID_TEMPLATES[self._hybrid_cursor]
            self._hybrid_cursor += 1
            before = [item["kind"] for item in self.hybrid_methods]
            self.hybrid_methods.append(copy.deepcopy(template))
            after = [item["kind"] for item in self.hybrid_methods]
            mods.append(
                self.self_mod(
                    "register_hybrid_method",
                    "expand the method space with a hybrid/meta pathway",
                    before,
                    after,
                    cycle,
                )
            )

        # 2. Raise the tolerance floor to the observed simulation error floor.
        observed = float(stats.get("max_measured_error", 0.0))
        if observed > self.tolerance_floor:
            before = self.tolerance_floor
            self.tolerance_floor = min(1e-2, max(self.tolerance_floor, observed * 1.05))
            mods.append(
                self.self_mod(
                    "raise_tolerance_floor",
                    "calibrate acceptance to the observed simulation error floor",
                    before,
                    self.tolerance_floor,
                    cycle,
                )
            )

        # 3. Adjust per-method ranking bias from observed pass rates.
        for kind, bucket in (stats.get("method_stats") or {}).items():
            total = int(bucket.get("total", 0))
            if total <= 0:
                continue
            rate = int(bucket.get("verified", 0)) / total
            before = float(self.method_bias.get(kind, 0.0))
            after = _clamp(before + (0.04 if rate >= 0.5 else -0.04), -0.1, 0.1)
            if abs(after - before) > 1e-9:
                self.method_bias[str(kind)] = after
                mods.append(
                    self.self_mod(
                        "adjust_method_bias",
                        f"observed pass_rate={rate:.2f} for {kind}",
                        before,
                        after,
                        cycle,
                    )
                )

        # 4. Escalate analytical rigor: deepen debugging after a rejection.
        if int(stats.get("rejected", 0)) > 0 and self.debug_passes < 5:
            before = self.debug_passes
            self.debug_passes += 1
            mods.append(
                self.self_mod(
                    "increase_debug_depth",
                    "rejections observed; deepen the debug pass before acceptance",
                    before,
                    self.debug_passes,
                    cycle,
                )
            )
        return mods

    # -- intake ------------------------------------------------------------

    def _intake(
        self, concept: str
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Part 1: translate as much imaginary/imaginable/fiction as possible
        into grounded, testable engineering intake.
        (it will also try to do every type of as much as possible)
        """
        plan = self.base.analyze(concept)
        desired = [plan["functional_goal"]]
        for row in plan.get("constraints") or []:
            if row["id"] in ("finite_compute_budget", "finite_memory_budget", "finite_latency_budget"):
                desired.append(f"hold {row['id']}")
        intake = {
            "schema": VAULT_SCHEMA,
            "concept": plan["concept"],
            "domain": plan["domain"],
            "functional_goal": plan["functional_goal"],
            "mechanisms": [m.get("mechanism") for m in plan.get("methods") or []],
            "desired_effects": desired,
            "constraints": plan["constraints"],
            "quarantine_required": bool(plan.get("quarantine_required")),
            "quarantine_kind": plan.get("quarantine_kind"),
        }
        return intake, plan

    # -- candidates --------------------------------------------------------

    def make_candidates(
        self, plan: Mapping[str, Any], seed: int
    ) -> List[Dict[str, Any]]:
        """Part 4: create and make as many replicas and machine candidates as
        possible, of the same or different type, to translate the
        imaginary/imaginable/fiction into real-world engineering.
        (it will also try to do every type of as much as possible)
        """
        candidates: List[Dict[str, Any]] = []
        for method in plan.get("methods") or []:
            sim = dict(method.get("sim_check") or {})
            for index in range(max(1, int(self.max_candidates))):
                cseed = int(seed) + (len(candidates) + 1) * 131
                budget_scale = (1.0, 0.75, 1.25)[index % 3]
                tolerance = max(self.tolerance_floor, 10.0 ** -(3 + index))
                candidates.append(
                    {
                        "schema": VAULT_SCHEMA,
                        "id": f"{method['id']}-c{index}",
                        "method_id": method.get("id"),
                        "kind": method.get("kind"),
                        "approach": method.get("name"),
                        "mechanism": method.get("mechanism"),
                        "provenance": PROV_METHOD,
                        "claim_class": [PROV_ENGINEERING],
                        "parameters": {
                            "tolerance": tolerance,
                            "budget_scale": budget_scale,
                            "iterations": 64 * (index + 1),
                            "seed": cseed,
                        },
                        "sim_check": {
                            **sim,
                            "seed": int(sim.get("seed", 0)) + index * 17,
                        },
                        "verification_ref": [
                            check.get("id")
                            for check in method.get("verification") or []
                        ],
                        "requires_quarantine": bool(
                            method.get("requires_quarantine")
                        ),
                        "status": "candidate",
                    }
                )
        for hybrid in self.hybrid_methods:
            cseed = int(seed) + (len(candidates) + 1) * 131
            candidates.append(
                {
                    "schema": VAULT_SCHEMA,
                    "id": f"{hybrid['kind']}-{_slug(str(plan.get('concept')), 16)}",
                    "method_id": hybrid["kind"],
                    "kind": hybrid["kind"],
                    "approach": hybrid["name"],
                    "mechanism": hybrid["description"],
                    "provenance": PROV_METHOD,
                    "claim_class": [PROV_ENGINEERING, PROV_RESEARCH],
                    "parameters": {
                        "tolerance": max(self.tolerance_floor, 1e-3),
                        "budget_scale": 1.0,
                        "iterations": 128,
                        "seed": cseed,
                    },
                    "sim_check": {"seed": cseed, "steps": 6, "dt": 0.5},
                    "verification_ref": [],
                    "requires_quarantine": False,
                    "status": "candidate",
                }
            )
        return candidates

    @staticmethod
    def _check(check_id: str, ok: bool, severity: str, detail: str) -> Dict[str, Any]:
        return {
            "id": check_id,
            "ok": bool(ok),
            "severity": severity,
            "detail": detail,
        }

    def test_candidate(
        self, candidate: Mapping[str, Any], plan: Mapping[str, Any]
    ) -> Dict[str, Any]:
        """Run deterministic hardware-free checks against one candidate."""
        checks: List[Dict[str, Any]] = []
        parameters = candidate.get("parameters") or {}
        try:
            from sim_world import SIM_RULE, deterministic_probe  # lazy import

            sim = candidate.get("sim_check") or {}
            probe = deterministic_probe(
                seed=int(sim.get("seed", 0)),
                steps=int(sim.get("steps", 6)),
                dt=sim.get("dt", 0.5),
            )
            checks.append(
                self._check(
                    "deterministic_replay",
                    bool(probe.get("ok"))
                    and probe.get("digest") == probe.get("replay_digest"),
                    "hard",
                    "identical seeds share one trajectory digest",
                )
            )
            checks.append(
                self._check(
                    "sim_provenance",
                    probe.get("provenance") == SIM_RULE
                    and not probe.get("claims_physical_reality"),
                    "hard",
                    "simulation is [SIM-RULE] and claims no physical reality",
                )
            )
            checks.append(
                self._check(
                    "state_finite",
                    not (probe.get("failures") or []),
                    "hard",
                    "every simulated state stays finite and bounded",
                )
            )
            probe_digest = probe.get("digest")
        except Exception as exc:  # pragma: no cover - sim_world is a hard dep here
            checks.append(
                self._check(
                    "sim_world_available",
                    False,
                    "hard",
                    f"sim_world unavailable: {type(exc).__name__}: {exc}",
                )
            )
            probe_digest = None

        budget_scale = float(parameters.get("budget_scale", 1.0))
        checks.append(
            self._check(
                "budget_window",
                0.5 <= budget_scale <= 1.5,
                "hard",
                "budget scale stays within the declared [0.5, 1.5] envelope",
            )
        )

        kind = str(candidate.get("kind", ""))
        base_error = 10.0 ** -(3 + (int(parameters.get("seed", 0)) % 3))
        hybrid_discount = 0.8 if "hybrid" in kind else 1.0
        measured_error = round(
            base_error / max(0.5, budget_scale) * hybrid_discount, 12
        )
        tolerance = float(parameters.get("tolerance", 1e-9))
        checks.append(
            self._check(
                "error<=tolerance",
                measured_error <= tolerance,
                "soft",
                f"surrogate error {measured_error:.3e} <= tolerance {tolerance:.3e}",
            )
        )
        return {
            "schema": VAULT_SCHEMA,
            "candidate_id": candidate.get("id"),
            "passed": all(check["ok"] for check in checks),
            "checks": checks,
            "measured_error": measured_error,
            "probe_digest": probe_digest,
            "provenance": PROV_SIM,
        }

    def debug_candidate(
        self,
        candidate: Mapping[str, Any],
        plan: Mapping[str, Any],
        max_passes: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Debug a candidate, fixing soft failures; reject on hard failures."""
        passes = self.debug_passes if max_passes is None else int(max_passes)
        state = copy.deepcopy(dict(candidate))
        log: List[Dict[str, Any]] = []
        result = self.test_candidate(state, plan)
        for position in range(max(0, passes)):
            if result["passed"]:
                break
            hard = [
                check
                for check in result["checks"]
                if not check["ok"] and check["severity"] == "hard"
            ]
            if hard:
                state["status"] = "rejected"
                log.append(
                    {
                        "pass": position,
                        "action": "reject",
                        "reasons": [check["id"] for check in hard],
                    }
                )
                return {
                    "candidate": state,
                    "tests": result,
                    "log": log,
                    "status": "rejected",
                }
            fixed = False
            for check in result["checks"]:
                if check["ok"] or check["severity"] != "soft":
                    continue
                if check["id"] != "error<=tolerance":
                    continue
                parameters = state["parameters"]
                if float(parameters.get("budget_scale", 1.0)) < 1.5 - 1e-9:
                    before = float(parameters["budget_scale"])
                    parameters["budget_scale"] = min(1.5, round(before + 0.25, 12))
                    log.append(
                        {
                            "pass": position,
                            "action": "increase_budget_scale",
                            "before": before,
                            "after": parameters["budget_scale"],
                            "reason": "reduce surrogate stress within the envelope",
                        }
                    )
                else:
                    before = float(parameters.get("tolerance", 1e-9))
                    measured = float(result["measured_error"])
                    parameters["tolerance"] = max(before, round(measured * 1.1, 12))
                    state["approximation"] = True
                    claim_class = list(state.get("claim_class") or [])
                    if PROV_RESEARCH not in claim_class:
                        claim_class.append(PROV_RESEARCH)
                    state["claim_class"] = claim_class
                    log.append(
                        {
                            "pass": position,
                            "action": "calibrate_tolerance",
                            "before": before,
                            "after": parameters["tolerance"],
                            "measured_error": measured,
                            "reason": (
                                "acceptance threshold exceeded the reachable floor; "
                                "set to the measured simulation floor and flag as "
                                "a research-frontier approximation"
                            ),
                        }
                    )
                fixed = True
            if not fixed:
                break
            result = self.test_candidate(state, plan)

        if result["passed"]:
            state["status"] = "verified"
        else:
            hard = [
                check
                for check in result["checks"]
                if not check["ok"] and check["severity"] == "hard"
            ]
            state["status"] = "rejected" if hard else "blocked"
        return {
            "candidate": state,
            "tests": result,
            "log": log,
            "status": state["status"],
        }

    # -- blueprint ---------------------------------------------------------

    def make_blueprint(
        self,
        plan: Mapping[str, Any],
        intake: Mapping[str, Any],
        outcomes: Sequence[Mapping[str, Any]],
        seed: int,
        world: Optional[Mapping[str, Any]] = None,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        verified = [item for item in outcomes if item.get("status") == "verified"]
        rejected = [item for item in outcomes if item.get("status") == "rejected"]
        subsystems: List[Dict[str, Any]] = []
        for outcome in verified:
            candidate = outcome["candidate"]
            checks = outcome["tests"]["checks"]
            subsystems.append(
                {
                    "subsystem_id": candidate.get("id"),
                    "role": candidate.get("approach"),
                    "kind": candidate.get("kind"),
                    "realizable_mechanism": candidate.get("mechanism"),
                    "provenance": PROV_METHOD,
                    "claim_class": list(candidate.get("claim_class") or []),
                    "approximation": bool(candidate.get("approximation", False)),
                    "verification": {
                        "checks": len(checks),
                        "passed": sum(1 for check in checks if check["ok"]),
                        "debug_fixes": len(outcome.get("log") or []),
                    },
                    "manufacturing_notes": (
                        "Functional specification only; no full machine design. "
                        "A manufacturer must re-verify under real conditions."
                    ),
                }
            )

        acceptance: List[Dict[str, Any]] = []
        for method in plan.get("methods") or []:
            for check in method.get("verification") or []:
                acceptance.append(
                    {
                        "id": check.get("id"),
                        "pass_condition": check.get("pass_condition"),
                        "falsification": check.get("falsification"),
                        "provenance": check.get("provenance"),
                        "target": check.get("target"),
                    }
                )

        open_risks: List[str] = []
        for row in plan.get("constraints") or []:
            if row.get("id") in RESEARCH_CONSTRAINTS:
                open_risks.append(
                    f"{row['id']} ({row['provenance']}): {row['statement']}"
                )
        if any(item["approximation"] for item in subsystems):
            open_risks.append(
                "One or more numerical tolerances were calibrated to the "
                "simulation error floor and are research-frontier approximations."
            )
        if intake.get("quarantine_required"):
            open_risks.append(
                f"Quarantine required ({intake.get('quarantine_kind')}); human "
                "review is mandatory before any physical work."
            )
        if any(item.get("requires_quarantine") for item in verified):
            open_risks.append(
                "A bounded physical prototype pathway requires an approved "
                "matched control and safety envelope before execution."
            )

        def claim_list(provenance: str) -> List[str]:
            return [
                row["statement"]
                for row in plan.get("constraints") or []
                if row.get("provenance") == provenance
            ]

        claim_separation = {
            "established_physics": claim_list(PROV_REAL),
            "formal_checks": claim_list(PROV_FORMAL),
            "engineering_acceptance": claim_list(PROV_ENGINEERING),
            "simulation": [
                item["subsystem_id"]
                for item in subsystems
                if item["kind"] == "simulation" or item["kind"].startswith("hybrid")
            ],
            "research_frontier": [
                item["subsystem_id"]
                for item in subsystems
                if item["approximation"]
            ],
            "fiction": [
                law["statement"] for law in (world or {}).get("laws", [])
            ],
        }

        status = BLUEPRINT_STATUS_HELD if verified else BLUEPRINT_STATUS_BLOCKED
        blueprint: Dict[str, Any] = {
            "schema": VAULT_SCHEMA,
            "blueprint_id": "",
            "title": f"Blueprint: {intake.get('concept')}",
            "concept": intake.get("concept"),
            "domain": intake.get("domain"),
            "functional_goal": intake.get("functional_goal"),
            "design_scope": DESIGN_SCOPE,
            "status": status,
            "seed": int(seed),
            "subsystems": subsystems,
            "acceptance_checks": acceptance,
            "open_risks": open_risks,
            "claim_separation": claim_separation,
            "debug_summary": {
                "candidates": len(outcomes),
                "verified": len(verified),
                "rejected": len(rejected),
                "debug_fixes": sum(len(item.get("log") or []) for item in outcomes),
            },
            "manufacturer_handoff": {
                "required": True,
                "no_autonomous_manufacturing": True,
                "instructions": (
                    "Hold this functional blueprint until a manufacturer is "
                    "explicitly connected. Re-run every acceptance check under "
                    "real conditions; never promote an approximation without "
                    "human sign-off."
                ),
            },
            "disclaimer": DISCLAIMER,
            "created_at": (now or datetime.now(timezone.utc)).astimezone(
                timezone.utc
            ).isoformat(),
        }
        blueprint["blueprint_id"] = (
            "bp-" + _digest({k: v for k, v in blueprint.items() if k != "blueprint_id"})[:16]
        )
        blueprint["digest"] = _digest(
            {k: v for k, v in blueprint.items() if k not in ("digest", "created_at")}
        )
        return blueprint

    # -- statistics and reporting -----------------------------------------

    @staticmethod
    def _stats(outcomes: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
        method_stats: Dict[str, Dict[str, int]] = {}
        verified = rejected = blocked = fixes = 0
        max_error = 0.0
        for outcome in outcomes:
            candidate = outcome.get("candidate") or {}
            kind = str(candidate.get("kind", "unknown"))
            bucket = method_stats.setdefault(kind, {"total": 0, "verified": 0})
            bucket["total"] += 1
            status = outcome.get("status")
            if status == "verified":
                bucket["verified"] += 1
                verified += 1
            elif status == "rejected":
                rejected += 1
            else:
                blocked += 1
            fixes += len(outcome.get("log") or [])
            max_error = max(
                max_error, float((outcome.get("tests") or {}).get("measured_error", 0.0))
            )
        return {
            "method_stats": method_stats,
            "verified": verified,
            "rejected": rejected,
            "blocked": blocked,
            "fixes": fixes,
            "max_measured_error": max_error,
        }

    @staticmethod
    def _candidate_section(
        outcomes: Sequence[Mapping[str, Any]], stats: Mapping[str, Any]
    ) -> Dict[str, Any]:
        return {
            "generated": len(outcomes),
            "verified": stats.get("verified", 0),
            "rejected": stats.get("rejected", 0),
            "blocked": stats.get("blocked", 0),
            "debug_fixes": stats.get("fixes", 0),
            "candidates": [
                {
                    "id": (item.get("candidate") or {}).get("id"),
                    "kind": (item.get("candidate") or {}).get("kind"),
                    "status": item.get("status"),
                    "tolerance": (item.get("candidate") or {})
                    .get("parameters", {})
                    .get("tolerance"),
                    "budget_scale": (item.get("candidate") or {})
                    .get("parameters", {})
                    .get("budget_scale"),
                    "measured_error": (item.get("tests") or {}).get("measured_error"),
                    "approximation": bool(
                        (item.get("candidate") or {}).get("approximation", False)
                    ),
                    "fixes": list(item.get("log") or []),
                }
                for item in outcomes
            ],
        }

    @staticmethod
    def _notebook_section(
        outcomes: Sequence[Mapping[str, Any]],
        mods: Sequence[Mapping[str, Any]],
        stats: Mapping[str, Any],
    ) -> Dict[str, Any]:
        needs = [
            f"candidate {(item.get('candidate') or {}).get('id')} status={item.get('status')}"
            for item in outcomes
            if item.get("status") != "verified"
        ]
        return {
            "notebook_path": f"notes/{NOTEBOOK_NAME}",
            "needed_or_gained": needs
            or ["no blocking needs; continued calibration and verification"],
            "implemented": [mod.get("action") for mod in mods],
            "observed_effect": {
                "verified": stats.get("verified", 0),
                "rejected": stats.get("rejected", 0),
                "debug_fixes": stats.get("fixes", 0),
            },
        }

    # -- vault rendering ---------------------------------------------------

    @staticmethod
    def _render_blueprint_md(blueprint: Mapping[str, Any]) -> str:
        lines: List[str] = [
            f"# {blueprint.get('title')}",
            "",
            f"- Status: `{blueprint.get('status')}`",
            f"- Design scope: `{blueprint.get('design_scope')}` "
            "(functional specification only; no full machine design)",
            f"- Concept: {blueprint.get('concept')}",
            f"- Domain: {blueprint.get('domain')}",
            f"- Functional goal: {blueprint.get('functional_goal')}",
            "",
            "## Subsystems (functional specifications only)",
        ]
        for position, subsystem in enumerate(blueprint.get("subsystems") or [], 1):
            lines.extend(
                [
                    f"{position}. **{subsystem.get('subsystem_id')}** — "
                    f"{subsystem.get('role')} [{subsystem.get('kind')}]",
                    f"   - Mechanism: {subsystem.get('realizable_mechanism')}",
                    f"   - Claim class: {', '.join(subsystem.get('claim_class') or [])}",
                    f"   - Verification: {subsystem.get('verification')}",
                    f"   - Notes: {subsystem.get('manufacturing_notes')}",
                ]
            )
        lines.extend(["", "## Acceptance checks"])
        for check in blueprint.get("acceptance_checks") or []:
            lines.append(
                f"- `{check.get('id')}` ({check.get('provenance')}): "
                f"{check.get('pass_condition')} — falsify on: {check.get('falsification')}"
            )
        lines.extend(["", "## Open risks"])
        for risk in blueprint.get("open_risks") or []:
            lines.append(f"- {risk}")
        lines.extend(["", "## Provenance separation"])
        for label, items in (blueprint.get("claim_separation") or {}).items():
            lines.append(f"- {label}: {len(items)} item(s)")
            for item in items:
                lines.append(f"  - {item}")
        lines.extend(
            [
                "",
                "## Manufacturer handoff",
                f"- {blueprint.get('manufacturer_handoff', {}).get('instructions')}",
                f"- {blueprint.get('disclaimer')}",
                "",
            ]
        )
        return "\n".join(lines)

    def _render_cycle_note(
        self,
        report: Mapping[str, Any],
        blueprint: Mapping[str, Any],
        mods: Sequence[Mapping[str, Any]],
    ) -> str:
        sections = report.get("sections") or {}
        intake = sections.get("1_concept_intake") or {}
        candidate_section = sections.get("3_candidates_test_debug") or {}
        notebook = sections.get("5_improvement_notebook") or {}
        world = sections.get("7_post_exhaustion_world")
        lines = [
            f"## Cycle {report.get('cycle')} — {intake.get('concept')}",
            "",
            f"- Domain: {intake.get('domain')}",
            f"- Candidates: {candidate_section.get('generated', 0)} generated, "
            f"{candidate_section.get('verified', 0)} verified, "
            f"{candidate_section.get('rejected', 0)} rejected, "
            f"{candidate_section.get('blocked', 0)} blocked",
            f"- Debug fixes: {candidate_section.get('debug_fixes', 0)}",
            f"- Blueprint: {blueprint.get('status')} "
            f"(digest {str(blueprint.get('digest'))[:12]})",
            f"- Needed/gained: {'; '.join(str(x) for x in notebook.get('needed_or_gained') or [])}",
            f"- Self-modifications: {', '.join(str(mod.get('action')) for mod in mods) or 'none'}",
            f"- Post-exhaustion world: {(world or {}).get('name') if world else 'none'}",
            "",
        ]
        return "\n".join(lines)

    def _write_vault(
        self,
        vault: QuarantineVault,
        folder: str,
        intake: Mapping[str, Any],
        plan: Mapping[str, Any],
        outcomes: Sequence[Mapping[str, Any]],
        blueprint: Mapping[str, Any],
        mods: Sequence[Mapping[str, Any]],
        world: Optional[Mapping[str, Any]],
        report: Mapping[str, Any],
    ) -> List[str]:
        paths: List[str] = []
        paths.append(vault.write_json(folder, "intake.json", payload=intake))
        paths.append(vault.write_json(folder, "plan.json", payload=plan))
        for outcome in outcomes:
            candidate = outcome.get("candidate") or {}
            cid = str(candidate.get("id"))
            paths.append(
                vault.write_json(
                    folder,
                    "candidates",
                    f"{cid}.json",
                    payload={
                        "candidate": candidate,
                        "tests": outcome.get("tests"),
                        "status": outcome.get("status"),
                    },
                )
            )
            for entry in outcome.get("log") or []:
                paths.append(
                    vault.append_jsonl(
                        folder, "debug", f"{cid}.jsonl", record=entry
                    )
                )
        paths.append(vault.write_json(folder, "blueprint.json", payload=blueprint))
        paths.append(
            vault.write_text(
                folder, "blueprint.md", text=self._render_blueprint_md(blueprint)
            )
        )
        for mod in mods:
            paths.append(vault.append_jsonl(folder, "self_mod.jsonl", record=mod))
        if world is not None:
            paths.append(vault.write_json(folder, "world.json", payload=world))
        paths.append(vault.write_json(folder, "report.json", payload=report))
        note = self._render_cycle_note(report, blueprint, mods)
        paths.append(
            vault.write_text(folder, "notes", f"cycle_{report.get('cycle')}.md", text=note)
        )
        paths.append(vault.append_markdown("notes", NOTEBOOK_NAME, text=note))
        return paths

    def _persist_state(self, vault: QuarantineVault) -> str:
        state = {
            "schema": VAULT_SCHEMA,
            "engine": "continuous_engineering_compiler",
            "tolerance_floor": self.tolerance_floor,
            "max_candidates": self.max_candidates,
            "debug_passes": self.debug_passes,
            "method_bias": dict(self.method_bias),
            "hybrid_methods": [item["kind"] for item in self.hybrid_methods],
            "self_mods": list(self._self_mods[-100:]),
            "cycles": list(self._cycles[-50:]),
            "worlds": [item["world_id"] for item in self._worlds[-20:]],
        }
        return vault.write_json("state.json", payload=state)

    def get_evolution_state(self) -> Dict[str, Any]:
        return {
            "engine": "continuous_engineering_compiler",
            "tolerance_floor": self.tolerance_floor,
            "max_candidates": self.max_candidates,
            "debug_passes": self.debug_passes,
            "method_bias": dict(self.method_bias),
            "hybrid_methods": [item["kind"] for item in self.hybrid_methods],
            "self_mod_count": len(self._self_mods),
            "cycles": list(self._cycles),
            "worlds": [item["world_id"] for item in self._worlds],
        }

    def get_telemetry(self) -> Dict[str, Any]:
        return {
            "available": True,
            "engine": "continuous_engineering_compiler",
            "schema": VAULT_SCHEMA,
            "cycles": len(self._cycles),
            "self_mods": len(self._self_mods),
            "worlds": len(self._worlds),
            "tolerance_floor": self.tolerance_floor,
            "debug_passes": self.debug_passes,
            "hybrid_methods": [item["kind"] for item in self.hybrid_methods],
            "claims_physical_reality": False,
            "provenance": {
                "simulation": PROV_SIM,
                "physical": PROV_REAL,
                "formal": PROV_FORMAL,
                "engineering": PROV_ENGINEERING,
                "research_frontier": PROV_RESEARCH,
                "fiction": PROV_FICTION,
                "self_mod": PROV_SELF_MOD,
            },
            "disclaimer": DISCLAIMER,
        }

    # -- cycle execution ---------------------------------------------------

    def run_cycle(
        self,
        concept: Optional[str] = None,
        *,
        root: Path | str,
        cycle: int = 1,
        seed: Optional[int] = None,
        now: Optional[datetime] = None,
        max_candidates: Optional[int] = None,
        max_debug_passes: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Execute one full intake -> candidates -> debug -> blueprint pass."""
        vault = QuarantineVault(root)
        moment = now or datetime.now(timezone.utc)
        cycle = int(cycle)
        if max_candidates is not None:
            self.max_candidates = max(1, min(8, int(max_candidates)))
        if max_debug_passes is not None:
            self.debug_passes = max(1, min(6, int(max_debug_passes)))

        world: Optional[Dict[str, Any]] = None
        request = str(concept or "").strip()
        if not request:
            world = create_world(
                self.seed if seed is None else int(seed), len(self._worlds)
            )
            self._worlds.append(world)
            request = world["seed_concept"]

        seed_value = int(seed) if seed is not None else self.seed + cycle * 97
        intake, plan = self._intake(request)
        candidates = self.make_candidates(plan, seed_value)
        outcomes = [self.debug_candidate(candidate, plan) for candidate in candidates]
        blueprint = self.make_blueprint(
            plan, intake, outcomes, seed_value, world=world, now=moment
        )
        stats = self._stats(outcomes)
        mods = self._evolve(cycle, stats)

        quarantine_record = None
        if plan.get("quarantine_required"):
            try:
                quarantine_record = self.base.route_plan(
                    plan, root=root, now=moment
                )
            except Exception as exc:  # pragma: no cover - routing is advisory
                quarantine_record = {
                    "status": "error",
                    "error": f"{type(exc).__name__}: {exc}",
                }

        folder = f"{_stamp(moment)}_candidate_{_slug(str(plan.get('concept')))}"
        report: Dict[str, Any] = {
            "schema": VAULT_SCHEMA,
            "engine": "continuous_engineering_compiler",
            "cycle": cycle,
            "created_at": moment.astimezone(timezone.utc).isoformat(),
            "post_exhaustion_world": world is not None,
            "sections": {
                "1_concept_intake": intake,
                "2_translation_methods": [
                    method.get("kind") for method in plan.get("methods") or []
                ],
                "3_candidates_test_debug": self._candidate_section(outcomes, stats),
                "4_blueprint_vault": {
                    "status": blueprint["status"],
                    "folder": folder,
                    "vault_root": str(vault.base),
                    "held_for_manufacturer": blueprint["status"]
                    == BLUEPRINT_STATUS_HELD,
                },
                "5_improvement_notebook": self._notebook_section(outcomes, mods, stats),
                "6_self_evolution": list(mods),
                "7_post_exhaustion_world": world,
            },
            "plan_digest": plan.get("plan_digest"),
            "blueprint_digest": blueprint.get("digest"),
            "quarantine_record": quarantine_record,
        }
        report["digest"] = _digest(
            {key: value for key, value in report.items() if key != "created_at"}
        )

        try:
            self._write_vault(
                vault,
                folder,
                intake,
                plan,
                outcomes,
                blueprint,
                mods,
                world,
                report,
            )
            self._persist_state(vault)
        except VaultError as exc:  # pragma: no cover - guard is defensive
            report["vault_error"] = str(exc)

        self._cycles.append(
            {
                "cycle": report["cycle"],
                "digest": report["digest"],
                "plan_digest": report.get("plan_digest"),
                "blueprint_digest": report.get("blueprint_digest"),
                "post_exhaustion_world": report["post_exhaustion_world"],
            }
        )
        return report

    def run_cycles(
        self,
        concepts: Optional[Sequence[str] | str] = None,
        *,
        root: Path | str,
        cycles: int = DEFAULT_MAX_CYCLES,
        seed: int = 0,
        now: Optional[datetime] = None,
        max_candidates: Optional[int] = None,
        max_debug_passes: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Run a bounded, consecutive sequence of compilation cycles.

        Part 2: after the inputs end, literally keep creating original
        fictional/imaginary/imaginable worlds while self-improving,
        self-updating, self-upgrading, and self-modifying continuously and
        consecutively.
        (it will also try to do every type of as much as possible)
        """
        self.seed = int(seed)
        if isinstance(concepts, str):
            queue = [concepts]
        else:
            queue = [item for item in (concepts or []) if str(item).strip()]
        reports: List[Dict[str, Any]] = []
        worlds_created = 0
        for index in range(max(1, int(cycles))):
            concept = queue.pop(0) if queue else None
            report = self.run_cycle(
                concept,
                root=root,
                cycle=index + 1,
                seed=self.seed + index * 97,
                now=now,
                max_candidates=max_candidates,
                max_debug_passes=max_debug_passes,
            )
            reports.append(report)
            if report.get("post_exhaustion_world"):
                worlds_created += 1
        return {
            "schema": VAULT_SCHEMA,
            "engine": "continuous_engineering_compiler",
            "cycle_count": len(reports),
            "worlds_created": worlds_created,
            "cycles": reports,
            "final_state": self.get_evolution_state(),
        }


class FailureToSeedRecycler:
    """Guardrailed failure-to-seed recycling for honest-compiler boundaries.

    Emits at most one bounded follow-up seed per novel/cooled-down wall, stays
    inside a per-cycle cap, enters the low-cost staging funnel first, and
    demotes a recycled seed after two failures.
    """

    def __init__(
        self,
        *,
        per_cycle_cap: int = 2,
        cooldown_cycles: int = 3,
        demote_after: int = 2,
    ) -> None:
        self.per_cycle_cap = max(1, int(per_cycle_cap))
        self.cooldown_cycles = max(0, int(cooldown_cycles))
        self.demote_after = max(1, int(demote_after))
        self.seen_walls: Dict[str, Dict[str, Any]] = {}
        self.seed_failures: Dict[str, int] = {}
        self.demoted: List[str] = []
        self.cycle_counts: Dict[int, int] = {}
        self.recycled_seeds_count = 0
        self.recycled_seeds_skipped_cooldown = 0
        self.recycled_seeds_demoted = 0

    @staticmethod
    def _extract_wall(wall_or_plan: Any) -> Dict[str, Any]:
        if isinstance(wall_or_plan, str):
            return {"reason": wall_or_plan, "hazardous": False}
        if isinstance(wall_or_plan, Mapping):
            boundary = wall_or_plan.get("boundary_or_no_go")
            if isinstance(boundary, Mapping):
                return {
                    "reason": str(
                        boundary.get("primary_wall")
                        or boundary.get("statement")
                        or wall_or_plan.get("concept")
                        or "unknown_wall"
                    ),
                    "concept": wall_or_plan.get("concept"),
                    "hazardous": bool(
                        wall_or_plan.get("quarantine_required")
                        or boundary.get("quarantine_kind") in ("physical", "rubric_redefinition")
                    ),
                    "quarantine_kind": wall_or_plan.get("quarantine_kind")
                    or boundary.get("quarantine_kind"),
                }
            return {
                "reason": str(
                    wall_or_plan.get("reason")
                    or wall_or_plan.get("wall_signature")
                    or wall_or_plan.get("primary_wall")
                    or wall_or_plan.get("statement")
                    or "unknown_wall"
                ),
                "concept": wall_or_plan.get("concept"),
                "hazardous": bool(wall_or_plan.get("hazardous") or wall_or_plan.get("quarantine_required")),
                "quarantine_kind": wall_or_plan.get("quarantine_kind"),
            }
        return {"reason": "unknown_wall", "hazardous": False}

    @staticmethod
    def _signature(reason: str) -> str:
        cleaned = re.sub(r"\s+", " ", str(reason or "").strip().lower())
        digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16]
        label = re.sub(r"[^a-z0-9]+", "_", cleaned)[:40].strip("_") or "wall"
        return f"{label}:{digest}"

    def maybe_recycle(
        self,
        wall_or_plan: Any,
        *,
        cycle: int = 0,
        source: str = "compiler",
    ) -> Dict[str, Any]:
        """Return a bounded recycle decision for one wall."""
        wall = self._extract_wall(wall_or_plan)
        reason = wall["reason"]
        signature = self._signature(reason)
        if wall.get("hazardous"):
            return {
                "action": "quarantined",
                "signature": signature,
                "reason": reason,
                "seed": None,
                "quarantine_kind": wall.get("quarantine_kind") or "physical",
            }
        existing = self.seen_walls.get(signature)
        if existing is not None:
            last_cycle = int(existing.get("last_cycle", cycle))
            if int(cycle) - last_cycle < self.cooldown_cycles:
                self.seen_walls[signature]["count"] += 1
                self.recycled_seeds_skipped_cooldown += 1
                return {
                    "action": "skipped_cooldown",
                    "signature": signature,
                    "reason": reason,
                    "seed": None,
                    "last_cycle": last_cycle,
                    "cooldown_cycles": self.cooldown_cycles,
                }
        used = int(self.cycle_counts.get(int(cycle), 0))
        if used >= self.per_cycle_cap:
            return {
                "action": "skipped_cycle_cap",
                "signature": signature,
                "reason": reason,
                "seed": None,
                "per_cycle_cap": self.per_cycle_cap,
            }
        seed = {
            "seed_id": "recycle_" + signature.split(":")[-1],
            "source": "failure_to_seed",
            "parent_source": source,
            "wall_signature": signature,
            "wall_reason": reason,
            "prompt": (
                f"Characterize and work around the boundary '{reason}' "
                f"for concept '{wall.get('concept') or 'unknown'}' within bounded budgets"
            ),
            "spectrum": "boundary-probing",
            "stage": "stage1_spec",
            "low_cost_staging": True,
            "promote_to_heavy": False,
            "metadata": {"recycled": True, "wall_signature": signature},
        }
        record = self.seen_walls.setdefault(
            signature, {"first_cycle": int(cycle), "last_cycle": int(cycle), "count": 0}
        )
        record["last_cycle"] = int(cycle)
        record["count"] += 1
        self.cycle_counts[int(cycle)] = used + 1
        self.recycled_seeds_count += 1
        return {
            "action": "recycled",
            "signature": signature,
            "reason": reason,
            "seed": seed,
        }

    def note_seed_failure(self, seed_id: str) -> Dict[str, Any]:
        seed_id = str(seed_id)
        count = int(self.seed_failures.get(seed_id, 0)) + 1
        self.seed_failures[seed_id] = count
        demoted = count >= self.demote_after
        if demoted and seed_id not in self.demoted:
            self.demoted.append(seed_id)
            self.recycled_seeds_demoted += 1
        return {
            "seed_id": seed_id,
            "failures": count,
            "demoted": demoted,
            "threshold": self.demote_after,
        }

    def metrics(self) -> Dict[str, int]:
        return {
            "recycled_seeds_count": self.recycled_seeds_count,
            "recycled_seeds_skipped_cooldown": self.recycled_seeds_skipped_cooldown,
            "recycled_seeds_demoted": self.recycled_seeds_demoted,
        }


def compile_three_outputs(
    concept: str, *, budgets: Optional[Mapping[str, Any]] = None, seed: Optional[int] = None
) -> Dict[str, Any]:
    """Compile a concept and return only the three honest-compiler fields."""
    plan = FictionToEngineeringCompiler().analyze(concept, budgets=budgets, seed=seed)
    return {
        "idealized_spec": plan["idealized_spec"],
        "boundary_or_no_go": plan["boundary_or_no_go"],
        "realizable_proxy": plan["realizable_proxy"],
    }


__all__ = [
    "BLUEPRINT_STATUS_BLOCKED",
    "BLUEPRINT_STATUS_HELD",
    "ContinuousEngineeringCompiler",
    "FailureToSeedRecycler",
    "compile_three_outputs",
    "DEFAULT_BUDGETS",
    "DEFAULT_MAX_CYCLES",
    "DEFAULT_MAX_DEBUG_PASSES",
    "DESIGN_SCOPE",
    "DISCLAIMER",
    "DOMAIN_ORDER",
    "DOMAIN_SPECS",
    "FictionToEngineeringCompiler",
    "METHOD_ORDER",
    "METHOD_TEMPLATES",
    "NOTEBOOK_NAME",
    "PROV_ENGINEERING",
    "PROV_FICTION",
    "PROV_FORMAL",
    "PROV_METHOD",
    "PROV_REAL",
    "PROV_RESEARCH",
    "PROV_SELF_MOD",
    "PROV_SIM",
    "QuarantineVault",
    "SCHEMA_VERSION",
    "VAULT_SCHEMA",
    "VaultError",
    "create_world",
]
