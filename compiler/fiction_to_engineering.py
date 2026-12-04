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

import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime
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


__all__ = [
    "DEFAULT_BUDGETS",
    "DISCLAIMER",
    "DOMAIN_ORDER",
    "DOMAIN_SPECS",
    "FictionToEngineeringCompiler",
    "METHOD_ORDER",
    "METHOD_TEMPLATES",
    "PROV_ENGINEERING",
    "PROV_FORMAL",
    "PROV_METHOD",
    "PROV_REAL",
    "PROV_SIM",
    "SCHEMA_VERSION",
]
