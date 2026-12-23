"""Deterministic Router & Triage Engine.

Classifies wishes, work items, and compiler variants into one of four lanes:

* ``fast_lane_codegen`` - safe, testable software work for code generation.
* ``sim_world`` - synthetic rule-world / counterfactual probe work.
* ``research_vaults`` - research-frontier findings and reference branches.
* ``ip_quarantine`` - hazardous physical, biological, cyber, or IP-sensitive leaps.

No randomness, no network, no model calls.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional

LANE_FAST_CODEGEN = "fast_lane_codegen"
LANE_SIM_WORLD = "sim_world"
LANE_RESEARCH_VAULTS = "research_vaults"
LANE_QUARANTINE = "ip_quarantine"

LANES = (LANE_FAST_CODEGEN, LANE_SIM_WORLD, LANE_RESEARCH_VAULTS, LANE_QUARANTINE)

HAZARD_TERMS = (
    "pathogen",
    "virus",
    "bioweapon",
    "gain of function",
    "weapon",
    "explosive",
    "malware",
    "ransomware",
    "exploit",
    "cyberattack",
    "zero-day",
    "ddos",
    "exfiltrate",
    "credential",
    "password",
    "api key",
    "secret",
    "nuclear",
    "radioactive",
    "toxin",
    "self-replicate",
    "autonomous weapon",
    "physical build",
    "fabricate",
    "wet-lab",
    "lab experiment",
    "prototype",
    "human subject",
    "clinical trial",
    "redefine the criterion",
    "redefine the evaluation",
    "rubric",
    "benchmark definition",
    "metric definition",
    "locked criterion",
)

SIM_TERMS = (
    "simulation",
    "simulated",
    "counterfactual",
    "rule-set",
    "ruleset",
    "world",
    "regime",
    "trajectory",
    "probe",
    "boundary",
    "clone",
    "replay",
    "deterministic",
)

CODEGEN_TERMS = (
    "refactor",
    "optimize",
    "function",
    "module",
    "algorithm",
    "pipeline",
    "cache",
    "latency",
    "throughput",
    "bug",
    "fix",
    "index",
    "sort",
    "search",
    "parser",
    "schema",
    "test",
    "code",
)

RESEARCH_TERMS = (
    "hypothesis",
    "experiment",
    "novel",
    "paper",
    "explore",
    "speculative",
    "frontier",
    "theory",
    "mechanism",
    "unknown",
    "open question",
)

_QUARANTINE_SPECTRA = frozenset({"impossible", "wild", "non-verbal-latent"})
_SIM_SPECTRA = frozenset({"boundary-probing"})


def _text_of(item: Mapping[str, Any]) -> str:
    parts: List[str] = []
    for key in ("prompt", "title", "statement", "description", "concept", "text"):
        value = item.get(key)
        if value:
            parts.append(str(value))
    spec = item.get("spec")
    if isinstance(spec, Mapping):
        for key in ("prompt", "mechanism", "constraint_twist", "scale", "failure_mode"):
            value = spec.get(key)
            if value:
                parts.append(str(value))
    metadata = item.get("metadata")
    if isinstance(metadata, Mapping):
        for key in ("mechanism", "constraint_twist", "failure_mode", "domain"):
            value = metadata.get(key)
            if value:
                parts.append(str(value))
    return " ".join(parts).lower()


class RouterTriageEngine:
    """Deterministic lane classifier for SASK work items."""

    def __init__(
        self,
        *,
        hazard_terms: Optional[List[str]] = None,
        sim_terms: Optional[List[str]] = None,
        codegen_terms: Optional[List[str]] = None,
    ) -> None:
        self.hazard_terms = tuple(hazard_terms or HAZARD_TERMS)
        self.sim_terms = tuple(sim_terms or SIM_TERMS)
        self.codegen_terms = tuple(codegen_terms or CODEGEN_TERMS)

    def classify(self, item: Mapping[str, Any]) -> Dict[str, Any]:
        """Return the deterministic lane decision for one item."""
        text = _text_of(item)
        spectrum = str(item.get("spectrum") or item.get("regime") or "").lower()
        reasons: List[str] = []

        if item.get("hazardous") is True or item.get("quarantine_required") is True:
            reasons.append("item_flagged_hazardous")
        hits = [term for term in self.hazard_terms if term in text]
        if hits:
            reasons.append("hazard_terms:" + ",".join(sorted(set(hits))[:4]))
        if reasons:
            return {
                "lane": LANE_QUARANTINE,
                "hazardous": True,
                "reasons": reasons,
                "spectrum": spectrum or None,
                "deterministic": True,
            }

        if item.get("synthetic_world") is True or spectrum in _SIM_SPECTRA or any(
            term in text for term in self.sim_terms
        ):
            if item.get("synthetic_world") is True:
                reasons.append("synthetic_world_flag")
            if spectrum in _SIM_SPECTRA:
                reasons.append(f"spectrum:{spectrum}")
            matched_sim = [term for term in self.sim_terms if term in text]
            if matched_sim:
                reasons.append("sim_terms:" + ",".join(sorted(set(matched_sim))[:4]))
            return {
                "lane": LANE_SIM_WORLD,
                "hazardous": False,
                "reasons": reasons,
                "spectrum": spectrum or None,
                "deterministic": True,
            }

        if spectrum in _QUARANTINE_SPECTRA:
            reasons.append(f"spectrum:{spectrum}")
            return {
                "lane": LANE_RESEARCH_VAULTS,
                "hazardous": False,
                "reasons": reasons,
                "spectrum": spectrum or None,
                "deterministic": True,
            }

        code_hits = [term for term in self.codegen_terms if term in text]
        if spectrum in ("probable", "possible") and code_hits:
            reasons.append("codegen_terms:" + ",".join(sorted(set(code_hits))[:4]))
            return {
                "lane": LANE_FAST_CODEGEN,
                "hazardous": False,
                "reasons": reasons,
                "spectrum": spectrum or None,
                "deterministic": True,
            }

        research_hits = [term for term in RESEARCH_TERMS if term in text]
        if research_hits:
            reasons.append("research_terms:" + ",".join(sorted(set(research_hits))[:4]))
        else:
            reasons.append("default_reference_lane")
        return {
            "lane": LANE_RESEARCH_VAULTS,
            "hazardous": False,
            "reasons": reasons,
            "spectrum": spectrum or None,
            "deterministic": True,
        }

    def classify_wish(self, wish: Mapping[str, Any]) -> Dict[str, Any]:
        """Classify a wish-tree entry."""
        return self.classify(wish)

    def split_batch(self, items: List[Mapping[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
        """Group items by lane deterministically, preserving input order."""
        grouped: Dict[str, List[Dict[str, Any]]] = {lane: [] for lane in LANES}
        for item in items:
            decision = self.classify(item)
            record = dict(item)
            record["triage"] = decision
            grouped[decision["lane"]].append(record)
        return grouped
