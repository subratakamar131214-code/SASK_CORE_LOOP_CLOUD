"""Unified solver/backend registry for SASK v2.0-autonomy.

Every backend declares explicit logic, domain, trusted-base (TCB), and maturity
metadata so incompatible logics and unaudited backends are never collapsed into
a single boolean. Availability is probed with ``importlib.util.find_spec`` and
``shutil.which`` only; nothing is auto-installed and no paid SDK is required.

Outcome vocabulary (fixed, shared by all backends):
    proved, disproved_with_counterexample, timeout, unknown_undecidable,
    out_of_fragment

Optional language adapters are strictly opt-in through environment flags:
    ENABLE_RUST_BACKEND=0|1      Rust native bridge (maturity: stable)
    ENABLE_RATTLE_ADAPTER=0|1    Rattle/AnTT research adapter (research_preview)
    ENABLE_BLOOD_EXPERIMENTAL=0|1 Blood effect sandbox (experimental_pre_alpha)
Rattle and Blood are never promoted to release or verification gates.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

OUTCOMES: Tuple[str, ...] = (
    "proved",
    "disproved_with_counterexample",
    "timeout",
    "unknown_undecidable",
    "out_of_fragment",
)
MATURITY_TIERS: Tuple[str, ...] = ("stable", "research_preview", "experimental_pre_alpha")
REQUIRED_METADATA: Tuple[str, ...] = (
    "domain",
    "variant",
    "language_or_solver",
    "logic_system",
    "axioms",
    "domain_assumptions",
    "trusted_base",
    "maturity_tier",
    "outcome",
)

HEAVY_SLOT_ALIASES: Dict[str, str] = {
    "coq": "coq",
    "coqc": "coq",
    "rocq": "coq",
    "lean": "lean4",
    "lean4": "lean4",
    "isabelle": "isabelle",
    "isabelle_hol": "isabelle",
}
SIMULATOR_ENV_FLAG = "ENABLE_SIMULATOR_SLOTS"
ALLOWLISTED_SIMULATORS: Dict[str, Dict[str, Any]] = {
    "ngspice": {
        "domain": ["physics", "electronics"],
        "variant": ["circuit_simulation"],
        "language_or_solver": "ngspice",
        "logic_system": "circuit simulation (model-level)",
        "axioms": ["kirchhoff_laws", "device_models"],
        "domain_assumptions": [
            "allowlisted simulator slot",
            "model-level only; physical validation still required",
        ],
        "trusted_base": "ngspice external simulator (unaudited binary)",
        "maturity_tier": "research_preview",
        "outcome": ["proved", "disproved_with_counterexample", "timeout", "out_of_fragment"],
        "binaries": ["ngspice"],
        "physical_validation_required": True,
    },
    "iverilog": {
        "domain": ["digital_logic", "rtl"],
        "variant": ["rtl_simulation"],
        "language_or_solver": "Icarus Verilog",
        "logic_system": "event-driven digital RTL simulation (model-level)",
        "axioms": ["verilog_semantics"],
        "domain_assumptions": [
            "allowlisted simulator slot",
            "model-level only; hardware validation still required",
        ],
        "trusted_base": "iverilog external simulator (unaudited binary)",
        "maturity_tier": "research_preview",
        "outcome": ["proved", "disproved_with_counterexample", "timeout", "out_of_fragment"],
        "binaries": ["iverilog"],
        "physical_validation_required": True,
    },
    "verilator": {
        "domain": ["digital_logic", "rtl"],
        "variant": ["rtl_simulation"],
        "language_or_solver": "Verilator",
        "logic_system": "compiled digital RTL simulation (model-level)",
        "axioms": ["verilog_semantics"],
        "domain_assumptions": [
            "allowlisted simulator slot",
            "model-level only; hardware validation still required",
        ],
        "trusted_base": "verilator external simulator (unaudited binary)",
        "maturity_tier": "research_preview",
        "outcome": ["proved", "disproved_with_counterexample", "timeout", "out_of_fragment"],
        "binaries": ["verilator"],
        "physical_validation_required": True,
    },
}
OBLIGATION_CAPABILITY_ROUTES: Dict[str, Dict[str, Any]] = {
    "boolean|cnf_sat": {
        "backend": "python-sat",
        "slot": "optional_package",
        "package": "python-sat",
        "fallback_route": "bounded_micro_solver",
        "demand_triggered_install": True,
    },
    "logic|cnf_sat": {
        "backend": "python-sat",
        "slot": "optional_package",
        "package": "python-sat",
        "fallback_route": "bounded_micro_solver",
        "demand_triggered_install": True,
    },
    "constraint|cp_sat": {
        "backend": "ortools",
        "slot": "optional_package",
        "package": "ortools",
        "fallback_route": "bounded_micro_solver",
        "demand_triggered_install": True,
    },
    "constraint|integer_linear": {
        "backend": "ortools",
        "slot": "optional_package",
        "package": "ortools",
        "fallback_route": "bounded_micro_solver",
        "demand_triggered_install": True,
    },
    "optimization|cp_sat": {
        "backend": "ortools",
        "slot": "optional_package",
        "package": "ortools",
        "fallback_route": "bounded_micro_solver",
        "demand_triggered_install": True,
    },
    "optimization|integer_linear": {
        "backend": "ortools",
        "slot": "optional_package",
        "package": "ortools",
        "fallback_route": "bounded_micro_solver",
        "demand_triggered_install": True,
    },
    "proof|dependent_type_theory": {
        "backend": "coq",
        "slot": "heavy_prover_slot",
        "slot_name": "coqc",
        "external_prover": "coqc",
        "fallback_route": "unprovisioned_heavy_slot_bounded_micro_solver",
        "demand_triggered_install": False,
    },
    "proof|higher_order_logic": {
        "backend": "isabelle",
        "slot": "heavy_prover_slot",
        "slot_name": "isabelle",
        "external_prover": "isabelle",
        "fallback_route": "unprovisioned_heavy_slot_bounded_micro_solver",
        "demand_triggered_install": False,
    },
}
HEAVY_PROVER_SPECS: Tuple[Dict[str, Any], ...] = (
    {
        "slot": "coqc",
        "canonical_backend": "coq",
        "aliases": ["coq", "coqc", "rocq"],
        "binaries": ["coqc", "rocq"],
    },
    {
        "slot": "lean",
        "canonical_backend": "lean4",
        "aliases": ["lean", "lean4"],
        "binaries": ["lean"],
    },
    {
        "slot": "isabelle",
        "canonical_backend": "isabelle",
        "aliases": ["isabelle", "isabelle_hol"],
        "binaries": ["isabelle"],
    },
)

_STATUS_TO_OUTCOME: Dict[str, str] = {
    "proved": "proved",
    "sat": "proved",
    "success": "proved",
    "disproved": "disproved_with_counterexample",
    "falsified": "disproved_with_counterexample",
    "counterexample": "disproved_with_counterexample",
    "unsat": "disproved_with_counterexample",
    "timeout": "timeout",
    "timeout_budget": "timeout",
    "unknown": "unknown_undecidable",
    "undecidable": "unknown_undecidable",
    "skipped": "out_of_fragment",
    "skipped_unavailable": "out_of_fragment",
    "out_of_fragment": "out_of_fragment",
    "unavailable": "out_of_fragment",
}


def outcome_from_status(status: Any) -> str:
    """Map an engine status string to the fixed outcome vocabulary."""
    return _STATUS_TO_OUTCOME.get(str(status or "").strip().lower(), "unknown_undecidable")


def _flag(name: str) -> bool:
    return str(os.environ.get(name, "0")).strip().lower() in ("1", "true", "yes", "on")


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _has_binary(*names: str) -> bool:
    return any(shutil.which(name) for name in names)


@dataclass
class Backend:
    """Declarative metadata for one solver or language backend."""

    name: str
    domain: List[str]
    variant: List[str]
    language_or_solver: str
    logic_system: str
    axioms: List[str]
    domain_assumptions: List[str]
    trusted_base: str
    maturity_tier: str
    outcome: List[str]
    probe: Dict[str, Any] = field(default_factory=dict)
    env_flag: Optional[str] = None
    gate_eligible: bool = True
    release_gate: bool = True
    auto_install: bool = False
    notes: str = ""

    def is_available(self) -> bool:
        if self.env_flag and not _flag(self.env_flag):
            return False
        kind = self.probe.get("kind")
        if kind == "always":
            return True
        if kind == "module":
            return _has_module(str(self.probe.get("value", "")))
        if kind == "binary":
            names = self.probe.get("value") or []
            if isinstance(names, str):
                names = [names]
            return _has_binary(*[str(n) for n in names])
        if kind == "module_or_binary":
            names = self.probe.get("value") or []
            if isinstance(names, str):
                names = [names]
            return any(_has_module(str(n)) for n in names) or _has_binary(
                *[str(n) for n in names]
            )
        return False

    def to_dict(self) -> Dict[str, Any]:
        payload = {
            "name": self.name,
            "domain": list(self.domain),
            "variant": list(self.variant),
            "language_or_solver": self.language_or_solver,
            "logic_system": self.logic_system,
            "axioms": list(self.axioms),
            "domain_assumptions": list(self.domain_assumptions),
            "trusted_base": self.trusted_base,
            "maturity_tier": self.maturity_tier,
            "outcome": list(self.outcome),
            "env_flag": self.env_flag,
            "probe": dict(self.probe),
            "flag_value": (
                str(os.environ.get(self.env_flag, "0")).strip().lower()
                if self.env_flag
                else None
            ),
            "available": bool(self.is_available()),
            "gate_eligible": bool(self.gate_eligible),
            "release_gate": bool(self.release_gate),
            "auto_install": bool(self.auto_install),
            "notes": self.notes,
        }
        return payload


def _builtin_backends() -> List[Backend]:
    stable_outcomes = list(OUTCOMES)
    return [
        Backend(
            name="stdlib_exact",
            domain=["arithmetic", "rationals", "units"],
            variant=["exact_fraction", "exact_decimal", "unit_check"],
            language_or_solver="Python stdlib fractions/decimal",
            logic_system="quantifier-free exact arithmetic over Q",
            axioms=["classical_logic", "field_axioms_Q", "ordering_axioms_Q"],
            domain_assumptions=["finite rational expressions", "no transcendental identities"],
            trusted_base="CPython fractions + decimal (standard library)",
            maturity_tier="stable",
            outcome=stable_outcomes,
            probe={"kind": "always"},
            notes="Always available fallback for exact rational arithmetic.",
        ),
        Backend(
            name="z3-solver",
            domain=["logic", "arithmetic", "bitvector"],
            variant=["smt_lia", "smt_bv", "smt_lra"],
            language_or_solver="Python API to Z3 (SMT-LIB2)",
            logic_system="SMT-LIB2: first-order logic modulo theories",
            axioms=["classical_logic", "theory_of_integers", "theory_of_bitvectors"],
            domain_assumptions=["fixed-width bitvectors", "uninterpreted functions"],
            trusted_base="z3-solver external SMT kernel (unaudited binary)",
            maturity_tier="stable",
            outcome=stable_outcomes,
            probe={"kind": "module", "value": "z3"},
        ),
        Backend(
            name="python-sat",
            domain=["logic", "boolean"],
            variant=["cnf_sat"],
            language_or_solver="PySAT (python-sat)",
            logic_system="propositional CNF",
            axioms=["classical_propositional_logic"],
            domain_assumptions=["finite clauses", "explicit variable mapping"],
            trusted_base="python-sat external SAT solver (unaudited binary)",
            maturity_tier="stable",
            outcome=stable_outcomes,
            probe={"kind": "module", "value": "pysat"},
        ),
        Backend(
            name="ortools",
            domain=["constraint", "optimization"],
            variant=["cp_sat", "integer_linear"],
            language_or_solver="Google OR-Tools (CP-SAT / linear solver)",
            logic_system="finite-domain constraints + integer linear arithmetic",
            axioms=["classical_logic", "integer_linear_arithmetic"],
            domain_assumptions=["bounded integer domains", "model-level only"],
            trusted_base="ortools external solver (unaudited binary)",
            maturity_tier="stable",
            outcome=stable_outcomes,
            probe={"kind": "module", "value": "ortools"},
        ),
        Backend(
            name="sympy",
            domain=["algebra", "calculus"],
            variant=["exact_symbolic"],
            language_or_solver="SymPy",
            logic_system="exact symbolic algebra / term rewriting",
            axioms=["field_axioms", "algebraic_identities"],
            domain_assumptions=["exact rational/symbolic inputs", "no numeric tolerance unless requested"],
            trusted_base="sympy external symbolic library",
            maturity_tier="stable",
            outcome=stable_outcomes,
            probe={"kind": "module", "value": "sympy"},
        ),
        Backend(
            name="egraph_engine",
            domain=["rewriting", "algebra"],
            variant=["equivalence_saturation"],
            language_or_solver="Python in-repo egraph_engine.py",
            logic_system="equational logic with congruence closure",
            axioms=["reflexivity", "symmetry", "transitivity", "congruence"],
            domain_assumptions=["bounded atom count and saturation budget", "numeric witness check"],
            trusted_base="in-repo egraph_engine.py + numeric witness verifier",
            maturity_tier="stable",
            outcome=stable_outcomes,
            probe={"kind": "always"},
        ),
        Backend(
            name="pint",
            domain=["units", "dimensional_analysis"],
            variant=["unit_check"],
            language_or_solver="pint",
            logic_system="dimensional algebra (model-level units)",
            axioms=["multiplicative unit algebra"],
            domain_assumptions=["model-level only", "no physical validation claim"],
            trusted_base="pint external units library",
            maturity_tier="stable",
            outcome=["proved", "disproved_with_counterexample", "out_of_fragment"],
            probe={"kind": "module", "value": "pint"},
        ),
        Backend(
            name="lean4",
            domain=["proof"],
            variant=["dependent_type_theory"],
            language_or_solver="Lean 4",
            logic_system="Calculus of Inductive Constructions",
            axioms=["axiom_of_choice (optional)", "propext", "Quot.sound"],
            domain_assumptions=["exported fragment only", "external kernel checked"],
            trusted_base="Lean 4 kernel (external, version-dependent)",
            maturity_tier="research_preview",
            outcome=["proved", "timeout", "out_of_fragment"],
            probe={"kind": "binary", "value": ["lean"]},
        ),
        Backend(
            name="coq",
            domain=["proof"],
            variant=["dependent_type_theory"],
            language_or_solver="Coq",
            logic_system="Calculus of Inductive Constructions",
            axioms=["Coq.Init.Logic classical axioms optional"],
            domain_assumptions=["exported fragment only", "external kernel checked"],
            trusted_base="Coq kernel (external, version-dependent)",
            maturity_tier="research_preview",
            outcome=["proved", "timeout", "out_of_fragment"],
            probe={"kind": "binary", "value": ["coqc", "rocq"]},
        ),
        Backend(
            name="isabelle",
            domain=["proof"],
            variant=["higher_order_logic"],
            language_or_solver="Isabelle/HOL",
            logic_system="Isabelle/HOL (simple type theory)",
            axioms=["HOL axioms", "classical logic"],
            domain_assumptions=["exported fragment only", "external kernel checked"],
            trusted_base="Isabelle/Pure kernel (external, version-dependent)",
            maturity_tier="research_preview",
            outcome=["proved", "timeout", "out_of_fragment"],
            probe={"kind": "binary", "value": ["isabelle"]},
        ),
        Backend(
            name="rust_backend",
            domain=["systems", "solver_bridge"],
            variant=["native_deterministic"],
            language_or_solver="Rust (cargo/rustc)",
            logic_system="native deterministic computation",
            axioms=["none beyond Rust semantics"],
            domain_assumptions=["x86_64/Linux runner model", "cached cargo build"],
            trusted_base="rustc/cargo toolchain (external)",
            maturity_tier="stable",
            outcome=stable_outcomes,
            env_flag="ENABLE_RUST_BACKEND",
            probe={"kind": "binary", "value": ["cargo", "rustc"]},
            notes="Optional native systems/solver-bridge target; gated by ENABLE_RUST_BACKEND=1.",
        ),
        Backend(
            name="rattle_adapter",
            domain=["contracts", "anTT"],
            variant=["research_contract"],
            language_or_solver="Rattle (AnTT research adapter)",
            logic_system="AnTT contract logic (research)",
            axioms=["AnTT contract axioms (unaudited)"],
            domain_assumptions=[
                "x86_64/Linux model assumptions",
                "unverified FFI and resource limits",
            ],
            trusted_base="Rattle unmaintained/unaudited research adapter (TCB unverified)",
            maturity_tier="research_preview",
            outcome=stable_outcomes,
            env_flag="ENABLE_RATTLE_ADAPTER",
            probe={"kind": "module_or_binary", "value": ["rattle"]},
            gate_eligible=False,
            release_gate=False,
            auto_install=False,
            notes="Research-only; never auto-installed or promoted to release gates.",
        ),
        Backend(
            name="blood_experimental",
            domain=["effects", "model_checking"],
            variant=["experimental_sandbox"],
            language_or_solver="Blood (pre-alpha effect sandbox)",
            logic_system="effect/model-checking calculus (quarantined)",
            axioms=["pre-alpha effect semantics (unaudited)"],
            domain_assumptions=[
                "isolated cache/workspace boundary",
                "resource limits unverified",
                "excluded from verify.py and promotion gates",
            ],
            trusted_base="Blood pre-alpha sandbox (quarantined, unaudited)",
            maturity_tier="experimental_pre_alpha",
            outcome=stable_outcomes,
            env_flag="ENABLE_BLOOD_EXPERIMENTAL",
            probe={"kind": "module_or_binary", "value": ["blood"]},
            gate_eligible=False,
            release_gate=False,
            auto_install=False,
            notes="Strictly gated quarantined adapter; excluded from required checks.",
        ),
    ]


_CUSTOM_BACKENDS: Dict[str, Dict[str, Any]] = {}


def validate_backend_metadata(entry: Mapping[str, Any]) -> List[str]:
    """Return a list of missing/invalid metadata fields for a backend entry."""
    problems: List[str] = []
    for key in REQUIRED_METADATA:
        if key not in entry or entry[key] in (None, "", []):
            problems.append(f"missing:{key}")
    tier = entry.get("maturity_tier")
    if tier is not None and tier not in MATURITY_TIERS:
        problems.append(f"invalid_maturity_tier:{tier}")
    outcomes = entry.get("outcome")
    if isinstance(outcomes, str):
        outcomes = [outcomes]
    if isinstance(outcomes, (list, tuple)):
        bad = [item for item in outcomes if item not in OUTCOMES]
        if bad:
            problems.append(f"invalid_outcome:{','.join(str(b) for b in bad)}")
    return problems


def register_custom_backend(entry: Mapping[str, Any]) -> Tuple[bool, List[str]]:
    """Register an in-memory custom backend after metadata validation."""
    payload = dict(entry)
    name = str(payload.get("name") or "").strip()
    if not name:
        return False, ["missing:name"]
    for key in ("domain", "variant", "axioms", "domain_assumptions", "outcome"):
        value = payload.get(key)
        if isinstance(value, str):
            payload[key] = [value]
    problems = validate_backend_metadata(payload)
    if problems:
        return False, problems
    payload.setdefault("release_gate", False)
    payload.setdefault("auto_install", False)
    payload.setdefault("gate_eligible", True)
    _CUSTOM_BACKENDS[name] = payload
    return True, []


def clear_custom_backends() -> None:
    _CUSTOM_BACKENDS.clear()


def all_backends() -> List[Backend]:
    return _builtin_backends()


def registry_entries(*, include_custom: bool = True) -> List[Dict[str, Any]]:
    entries = [backend.to_dict() for backend in all_backends()]
    if include_custom:
        for name, payload in sorted(_CUSTOM_BACKENDS.items()):
            item = dict(payload)
            item.setdefault("name", name)
            item.setdefault("available", True)
            item.setdefault("gate_eligible", True)
            item.setdefault("release_gate", False)
            item.setdefault("auto_install", False)
            item.setdefault("env_flag", None)
            item.setdefault("flag_value", None)
            entries.append(item)
    return entries


def resolve_backend_alias(name: str) -> str:
    """Resolve heavy-slot aliases to their canonical registry backend name."""
    target = str(name or "").strip().lower()
    if target in HEAVY_SLOT_ALIASES:
        return HEAVY_SLOT_ALIASES[target]
    if target in ALLOWLISTED_SIMULATORS:
        return target
    return target


def heavy_solver_slots() -> List[Dict[str, Any]]:
    """Return registered heavy-prover and allowlisted simulator slot metadata."""
    slots: List[Dict[str, Any]] = []
    for spec in HEAVY_PROVER_SPECS:
        canonical = str(spec["canonical_backend"])
        entry = get_backend(canonical) or {}
        binaries = [str(b) for b in spec.get("binaries") or []]
        slot_available = bool(entry.get("available"))
        slots.append(
            {
                "slot": str(spec["slot"]),
                "canonical_backend": canonical,
                "aliases": list(spec.get("aliases") or []),
                "binaries": binaries,
                "available": slot_available,
                "unprovisioned_heavy_slot": bool(not slot_available),
                "external_prover_provisioned": slot_available,
                "boundary_status": (
                    "external_slot_handoff" if slot_available else "missing_backend"
                ),
                "allowlisted": True,
                "provisioning_channel": "instabox_or_sidecar_only",
                "ci_heavy_download_allowed": False,
                "physical_validation_required": False,
                "domain": list(entry.get("domain") or []),
                "variant": list(entry.get("variant") or []),
                "logic_system": entry.get("logic_system"),
                "axioms": list(entry.get("axioms") or []),
                "trusted_base": entry.get("trusted_base"),
                "maturity_tier": entry.get("maturity_tier"),
                "probe": dict(entry.get("probe") or {}),
                "env_flag": entry.get("env_flag"),
            }
        )
    sim_enabled = _flag(SIMULATOR_ENV_FLAG)
    for name, meta in sorted(ALLOWLISTED_SIMULATORS.items()):
        binaries = [str(b) for b in meta.get("binaries") or []]
        available = bool(sim_enabled and _has_binary(*binaries))
        slots.append(
            {
                "slot": name,
                "canonical_backend": name,
                "aliases": [name],
                "binaries": binaries,
                "available": available,
                "allowlisted": True,
                "provisioning_channel": "instabox_or_sidecar_only",
                "ci_heavy_download_allowed": False,
                "physical_validation_required": bool(meta.get("physical_validation_required", True)),
                "domain": list(meta.get("domain") or []),
                "variant": list(meta.get("variant") or []),
                "logic_system": meta.get("logic_system"),
                "axioms": list(meta.get("axioms") or []),
                "trusted_base": meta.get("trusted_base"),
                "maturity_tier": meta.get("maturity_tier"),
                "probe": {"kind": "binary", "value": binaries},
                "env_flag": SIMULATOR_ENV_FLAG,
            }
        )
    return slots


def heavy_slot_for_backend(name: str) -> Optional[Dict[str, Any]]:
    """Return the registered heavy/simulator slot for a backend alias."""
    raw = str(name or "").strip().lower()
    canonical = resolve_backend_alias(raw)
    for slot in heavy_solver_slots():
        aliases = {str(a).lower() for a in (slot.get("aliases") or [])}
        if raw in aliases or canonical == str(slot.get("canonical_backend")).lower():
            return slot
    return None


def obligation_capability(
    domain: str,
    variant: str,
    registry_snapshot: Optional[Mapping[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Describe the declared backend and bounded fallback for a capability key."""
    key = f"{str(domain or '').strip().lower()}|{str(variant or '').strip().lower()}"
    spec = OBLIGATION_CAPABILITY_ROUTES.get(key)
    if spec is None:
        return None
    snap = dict(registry_snapshot or {})
    entries = {
        str(entry.get("name")): dict(entry)
        for entry in (snap.get("backends") or [])
        if isinstance(entry, Mapping)
    }
    if not entries:
        entries = {str(entry.get("name")): entry for entry in registry_entries()}
    slots = {
        str(slot.get("slot")): dict(slot)
        for slot in (snap.get("heavy_solver_slots") or [])
        if isinstance(slot, Mapping)
    }
    if not slots:
        slots = {str(slot.get("slot")): slot for slot in heavy_solver_slots()}
    backend = str(spec.get("backend"))
    entry = entries.get(backend) or {}
    slot: Optional[Dict[str, Any]] = None
    if spec.get("slot") == "heavy_prover_slot":
        slot_name = str(spec.get("slot_name") or "")
        slot = slots.get(slot_name)
        if slot is None:
            found = heavy_slot_for_backend(backend)
            if found is not None:
                slot = slots.get(str(found.get("slot"))) or found
        available = bool(slot.get("available")) if slot is not None else bool(entry.get("available"))
    else:
        available = bool(entry.get("available"))
    wired = bool(available) or bool(spec.get("fallback_route"))
    route: Dict[str, Any] = {
        "key": key,
        "domain": key.split("|", 1)[0],
        "variant": key.split("|", 1)[1],
        "backend": backend,
        "slot": str(spec.get("slot") or ""),
        "slot_name": spec.get("slot_name"),
        "package": spec.get("package"),
        "external_prover": spec.get("external_prover"),
        "available": available,
        "capability_wired": wired,
        "demand_triggered_install": bool(spec.get("demand_triggered_install", False)),
        "fallback_route": spec.get("fallback_route"),
        "unprovisioned_heavy_slot": bool(
            spec.get("slot") == "heavy_prover_slot" and not available
        ),
        "external_prover_provisioned": bool(available)
        if spec.get("slot") == "heavy_prover_slot"
        else None,
        "boundary_status": (
            "bounded_verified"
            if available
            else (
                "unprovisioned_heavy_slot"
                if spec.get("slot") == "heavy_prover_slot"
                else "missing_backend"
            )
        ),
    }
    return route


def capability_routes(
    registry_snapshot: Optional[Mapping[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Return the declared capability-key route table with live availability."""
    routes: List[Dict[str, Any]] = []
    for key in sorted(OBLIGATION_CAPABILITY_ROUTES):
        domain, variant = key.split("|", 1)
        route = obligation_capability(domain, variant, registry_snapshot)
        if route is not None:
            routes.append(route)
    return routes


def get_backend(name: str) -> Optional[Dict[str, Any]]:
    target = resolve_backend_alias(name)
    for entry in registry_entries():
        if str(entry.get("name", "")).strip().lower() == target:
            return entry
    return None


RUNTIME_MODULE_PROBES: Dict[str, str] = {
    "z3-solver": "z3",
    "python-sat": "pysat",
    "ortools": "ortools",
    "sympy": "sympy",
    "pint": "pint",
}
RUNTIME_BINARY_PROBES: Dict[str, Tuple[str, ...]] = {
    "lean4": ("lean",),
    "coq": ("coqc", "rocq"),
    "isabelle": ("isabelle",),
    "ngspice": ("ngspice",),
    "iverilog": ("iverilog",),
    "verilator": ("verilator",),
}


def runtime_probe(name: str, entry: Optional[Mapping[str, Any]] = None) -> bool:
    """Independently probe whether a backend/capability exists in this runtime."""
    target = resolve_backend_alias(name)
    if target in ("stdlib_exact", "egraph_engine"):
        return True
    if target in RUNTIME_MODULE_PROBES:
        return _has_module(RUNTIME_MODULE_PROBES[target])
    if target in RUNTIME_BINARY_PROBES:
        return _has_binary(*RUNTIME_BINARY_PROBES[target])
    payload = dict(entry) if isinstance(entry, Mapping) else (get_backend(target) or {})
    probe = payload.get("probe") if isinstance(payload, Mapping) else None
    if not isinstance(probe, Mapping):
        return False
    kind = str(probe.get("kind") or "")
    value = probe.get("value")
    if kind == "always":
        return True
    if kind == "module":
        return _has_module(str(value or ""))
    if kind == "binary":
        names = [value] if isinstance(value, str) else list(value or [])
        return _has_binary(*[str(item) for item in names])
    if kind == "module_or_binary":
        names = [value] if isinstance(value, str) else list(value or [])
        return any(_has_module(str(item)) for item in names) or _has_binary(
            *[str(item) for item in names]
        )
    return False


def available_backends(*, gate_eligible_only: bool = False) -> List[str]:
    names: List[str] = []
    for entry in registry_entries():
        if not entry.get("available"):
            continue
        if gate_eligible_only and not entry.get("gate_eligible", True):
            continue
        names.append(str(entry.get("name")))
    return names


def is_promotable(name: str) -> bool:
    entry = get_backend(name)
    if entry is None:
        return False
    if not entry.get("available"):
        return False
    if not entry.get("gate_eligible", True):
        return False
    if str(entry.get("maturity_tier")) == "experimental_pre_alpha":
        return False
    return True


def coverage_pairs() -> List[Tuple[str, str]]:
    pairs: List[Tuple[str, str]] = []
    for entry in registry_entries():
        if not entry.get("available"):
            continue
        if not entry.get("gate_eligible", True):
            continue
        for domain in entry.get("domain") or []:
            for variant in entry.get("variant") or []:
                pair = (str(domain), str(variant))
                if pair not in pairs:
                    pairs.append(pair)
    return pairs


def required_pairs() -> List[Tuple[str, str]]:
    pairs: List[Tuple[str, str]] = []
    for entry in registry_entries():
        for domain in entry.get("domain") or []:
            for variant in entry.get("variant") or []:
                pair = (str(domain), str(variant))
                if pair not in pairs:
                    pairs.append(pair)
    return pairs


def domain_axis_registry(repo_root: Optional[Path | str] = None) -> Dict[str, Any]:
    """Return the extensible multi-axis domain registry snapshot."""
    try:
        import frontier_axes

        return frontier_axes.domain_registry(repo_root)
    except Exception:
        return {
            "version": 1,
            "domains": {},
            "domain_count": 0,
            "axis_count": 0,
            "axes": [],
            "auto_discovered_domains": [],
            "auto_discovered_count": 0,
            "registry_extensible": True,
        }


def translate_obligation(
    obligation: Mapping[str, Any],
    source_formalism: str,
    target_formalism: str,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Facade wrapper for deterministic cross-math translation."""
    import solver_factory

    return solver_factory.translate_obligation(
        obligation, source_formalism, target_formalism, **kwargs
    )


def non_dual_bridge(obligation: Mapping[str, Any], **kwargs: Any) -> Dict[str, Any]:
    """Facade wrapper for the non-dual equivalence/quotient bridge."""
    import solver_factory

    return solver_factory.non_dual_bridge(obligation, **kwargs)


def snapshot() -> Dict[str, Any]:
    entries = registry_entries()
    problems: Dict[str, List[str]] = {}
    for entry in entries:
        issues = validate_backend_metadata(entry)
        if issues:
            problems[str(entry.get("name"))] = issues
    covered = coverage_pairs()
    required = required_pairs()
    frontier = domain_axis_registry()
    try:
        import frontier_axes

        ineff = frontier.get("ineffability_frontier_state") or {}
        horizon = frontier_axes.regulative_horizon_metadata(
            breadth=int(frontier.get("domain_count", 0) or 0),
            depth=int(frontier.get("axis_count", 0) or 0),
            synthesis=len(covered)
            + int(ineff.get("tracked_boundary_count", 0) or 0)
            + int(ineff.get("applied_upgrade_count", 0) or 0),
            boundary_count=int(ineff.get("tracked_boundary_count", 0) or 0),
            self_upgrades=int(ineff.get("applied_upgrade_count", 0) or 0),
        )
    except Exception:
        horizon = {
            "horizon_mode": "regulative_absolute_and_ineffability_horizon",
            "regulative_horizon_mode": "regulative_absolute_asymptotic",
            "horizon_gap": 0.000001,
            "ineffability_horizon_gap": 0.000001,
            "ineffability_achieved": False,
            "ineffability_self_upgrade_enabled": True,
            "regulative_horizon": "never_reached_asymptotic_ceiling_no_closure",
            "non_closing": True,
            "absolute_achieved": False,
        }
    return {
        "version": 1,
        "outcomes": list(OUTCOMES),
        "horizon_mode": horizon["horizon_mode"],
        "regulative_horizon_mode": horizon.get("regulative_horizon_mode", "regulative_absolute_asymptotic"),
        "horizon_gap": horizon["horizon_gap"],
        "ineffability_horizon_gap": horizon.get("ineffability_horizon_gap"),
        "ineffability_achieved": False,
        "ineffability_self_upgrade_enabled": True,
        "regulative_horizon": horizon["regulative_horizon"],
        "non_closing": True,
        "absolute_achieved": False,
        "non_dual_bridge_formalisms": [
            "sympy",
            "egraph_engine",
            "z3-solver",
            "python-sat",
            "ortools",
            "micro_solver",
        ],
        "maturity_tiers": list(MATURITY_TIERS),
        "backends": entries,
        "available": available_backends(),
        "gate_eligible_available": available_backends(gate_eligible_only=True),
        "heavy_solver_slots": heavy_solver_slots(),
        "obligation_capability_routes": capability_routes(
            {
                "backends": entries,
                "heavy_solver_slots": heavy_solver_slots(),
            }
        ),
        "heavy_slot_aliases": dict(HEAVY_SLOT_ALIASES),
        "simulator_env_flag": SIMULATOR_ENV_FLAG,
        "frontier_axes": frontier,
        "metadata_valid": not problems,
        "metadata_problems": problems,
        "domain_variant_coverage": {
            "covered": [list(pair) for pair in covered],
            "required": [list(pair) for pair in required],
            "ratio": round(len(covered) / len(required), 4) if required else 0.0,
        },
        "fragment_coverage": {
            "outcome_vocabulary": list(OUTCOMES),
            "backends_by_outcome": {
                outcome: [
                    str(e.get("name"))
                    for e in entries
                    if outcome in (e.get("outcome") or [])
                ]
                for outcome in OUTCOMES
            },
        },
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="SASK solver/backend registry")
    parser.add_argument("--json", action="store_true", help="print JSON snapshot")
    parser.add_argument("--check", action="store_true", help="exit 1 if metadata invalid")
    args = parser.parse_args(list(argv) if argv is not None else None)
    snap = snapshot()
    if args.json or not args.check:
        print(json.dumps(snap, indent=2, sort_keys=True))
    else:
        print(
            f"backends={len(snap['backends'])} available={len(snap['available'])} "
            f"metadata_valid={snap['metadata_valid']}"
        )
    if args.check and not snap["metadata_valid"]:
        return 1
    return 0


def route_obligation(obligation: Mapping[str, Any], **kwargs: Any) -> Dict[str, Any]:
    """Backward-compatible facade wrapper around ``solver_factory.route_obligation``."""
    import solver_factory

    return solver_factory.route_obligation(obligation, **kwargs)


def solve(obligation: Mapping[str, Any], **kwargs: Any) -> Dict[str, Any]:
    """Single facade entry point for active, micro, and heavy-slot routing."""
    return route_obligation(obligation, **kwargs)


def compute_bounded_dimensions(
    obligation: Optional[Mapping[str, Any]] = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Backward-compatible wrapper for runtime bounded dimension capacity."""
    import solver_factory

    return solver_factory.compute_bounded_dimensions(obligation, **kwargs)


if __name__ == "__main__":
    raise SystemExit(main())
