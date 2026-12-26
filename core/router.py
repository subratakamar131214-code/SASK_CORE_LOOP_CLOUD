"""Fast capability router with cost/SLA policies and LLM fallback.

Routing is layered:
  1. deterministic rules (delegated to ``engines.router_triage``)
  2. deterministic hashing embeddings against known capability exemplars
  3. DAG capability plans for multi-step tasks
  4. optional LLM intent routing only when no fast layer is confident
"""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from engines.router_triage import (
    LANE_FAST_CODEGEN,
    LANE_QUARANTINE,
    LANE_RESEARCH_VAULTS,
    LANE_SIM_WORLD,
    RouterTriageEngine,
)

__all__ = [
    "CapabilityPolicy",
    "RouteDecision",
    "CapabilityRouter",
    "embed_text",
    "cosine_similarity",
]

_TOKEN_RE = re.compile(r"[a-z0-9_]+")

# Embedding dimension for deterministic hashed bag-of-words features.
_EMBED_DIM = 64


def _tokens(text: Any) -> List[str]:
    return _TOKEN_RE.findall(str(text or "").lower())


def embed_text(text: Any, *, dim: int = _EMBED_DIM) -> List[float]:
    """Deterministic hashed bag-of-words embedding (unit-normalised)."""
    vector = [0.0] * dim
    for token in _tokens(text):
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        bucket = int.from_bytes(digest[:4], "big") % dim
        sign = 1.0 if digest[4] % 2 == 0 else -1.0
        vector[bucket] += sign
    norm = math.sqrt(sum(value * value for value in vector))
    if norm == 0.0:
        return vector
    return [value / norm for value in vector]


def cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    left_norm = math.sqrt(sum(a * a for a in left))
    right_norm = math.sqrt(sum(b * b for b in right))
    if left_norm == 0.0 or right_norm == 0.0:
        return 0.0
    return max(-1.0, min(1.0, dot / (left_norm * right_norm)))


@dataclass(frozen=True)
class CapabilityPolicy:
    """Cost and SLA envelope attached to a capability."""

    name: str
    lane: str
    cost_per_call: float = 1.0
    max_latency_ms: int = 5000
    min_confidence: float = 0.35
    deterministic: bool = True
    keywords: Tuple[str, ...] = field(default_factory=tuple)


DEFAULT_POLICIES: Tuple[CapabilityPolicy, ...] = (
    CapabilityPolicy(
        name="codegen_fast",
        lane=LANE_FAST_CODEGEN,
        cost_per_call=0.5,
        max_latency_ms=2000,
        keywords=("code", "refactor", "fix", "bug", "optimize", "function", "test", "parser"),
    ),
    CapabilityPolicy(
        name="simulation_probe",
        lane=LANE_SIM_WORLD,
        cost_per_call=1.0,
        max_latency_ms=5000,
        keywords=("simulate", "counterfactual", "world", "regime", "trajectory", "probe"),
    ),
    CapabilityPolicy(
        name="research_synthesis",
        lane=LANE_RESEARCH_VAULTS,
        cost_per_call=2.0,
        max_latency_ms=15000,
        keywords=("hypothesis", "experiment", "theory", "explore", "paper", "frontier"),
    ),
    CapabilityPolicy(
        name="quarantine_review",
        lane=LANE_QUARANTINE,
        cost_per_call=5.0,
        max_latency_ms=30000,
        keywords=("pathogen", "virus", "weapon", "malware", "exploit", "nuclear", "toxin"),
    ),
)

# Capability DAG: downstream capabilities depend on earlier capabilities.
CAPABILITY_DAG: Dict[str, Tuple[str, ...]] = {
    "codegen_fast": (),
    "simulation_probe": ("codegen_fast",),
    "research_synthesis": ("simulation_probe",),
    "quarantine_review": ("research_synthesis", "simulation_probe"),
}


class CapabilityRouter:
    """Rules + embeddings + DAG router with cost/SLA policy and LLM fallback."""

    def __init__(
        self,
        *,
        policies: Optional[Sequence[CapabilityPolicy]] = None,
        triage: Optional[RouterTriageEngine] = None,
        llm_router: Optional[Callable[[Mapping[str, Any]], Mapping[str, Any]]] = None,
        confidence_threshold: float = 0.45,
        sla_budget_ms: int = 30000,
        cost_budget: float = 5.0,
    ) -> None:
        self.policies = tuple(policies or DEFAULT_POLICIES)
        self.policy_by_lane = {policy.lane: policy for policy in self.policies}
        self.policy_by_name = {policy.name: policy for policy in self.policies}
        self.triage = triage or RouterTriageEngine()
        self.llm_router = llm_router
        self.confidence_threshold = float(confidence_threshold)
        self.sla_budget_ms = int(sla_budget_ms)
        self.cost_budget = float(cost_budget)
        self._exemplars: Dict[str, List[List[float]]] = {}
        for policy in self.policies:
            self._exemplars[policy.name] = [
                embed_text(f"{policy.name} {keyword}") for keyword in policy.keywords
            ]

    # -- layers --------------------------------------------------------
    def rule_route(self, item: Mapping[str, Any]) -> Dict[str, Any]:
        decision = self.triage.classify(item)
        lane = str(decision.get("lane") or LANE_RESEARCH_VAULTS)
        policy = self.policy_by_lane.get(lane)
        reasons = list(decision.get("reasons") or [])
        # A default/reference lane with no term hits is low confidence.
        confident = not any(reason == "default_reference_lane" for reason in reasons)
        return {
            "lane": lane,
            "capability": policy.name if policy else lane,
            "confidence": 0.95 if confident else 0.2,
            "reasons": reasons,
            "source": "rules",
            "hazardous": bool(decision.get("hazardous")),
        }

    def embedding_route(self, item: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        text = self._text_of(item)
        vector = embed_text(text)
        best: Optional[Tuple[float, str]] = None
        for policy in self.policies:
            for exemplar in self._exemplars.get(policy.name, []):
                similarity = cosine_similarity(vector, exemplar)
                if best is None or similarity > best[0]:
                    best = (similarity, policy.name)
        if best is None or best[0] < self.confidence_threshold:
            return None
        policy = self.policy_by_name[best[1]]
        return {
            "lane": policy.lane,
            "capability": policy.name,
            "confidence": round(max(0.0, best[0]), 6),
            "reasons": [f"embedding_match:{policy.name}"],
            "source": "embeddings",
            "hazardous": policy.lane == LANE_QUARANTINE,
        }

    @staticmethod
    def _text_of(item: Mapping[str, Any]) -> str:
        parts: List[str] = []
        for key in ("prompt", "title", "statement", "description", "concept", "text", "task"):
            value = item.get(key) if isinstance(item, Mapping) else None
            if value:
                parts.append(str(value))
        return " ".join(parts)

    def policy_gate(self, decision: Mapping[str, Any], *, latency_ms: Optional[float] = None) -> Dict[str, Any]:
        policy = self.policy_by_name.get(str(decision.get("capability")))
        if policy is None:
            return {"ok": True, "policy": None, "reasons": ["no_policy"]}
        reasons: List[str] = []
        if policy.cost_per_call > self.cost_budget:
            reasons.append("cost_budget_exceeded")
        if policy.max_latency_ms > self.sla_budget_ms:
            reasons.append("sla_budget_exceeded")
        if latency_ms is not None and float(latency_ms) > policy.max_latency_ms:
            reasons.append("policy_latency_exceeded")
        return {
            "ok": not reasons,
            "policy": {
                "name": policy.name,
                "cost_per_call": policy.cost_per_call,
                "max_latency_ms": policy.max_latency_ms,
                "deterministic": policy.deterministic,
            },
            "reasons": reasons,
        }

    def dag_plan(self, capability: str) -> List[str]:
        """Return deterministic dependency order for one capability."""
        if capability not in CAPABILITY_DAG:
            return [capability]
        order: List[str] = []
        visiting: set = set()

        def visit(name: str) -> None:
            if name in order or name in visiting:
                return
            visiting.add(name)
            for dep in CAPABILITY_DAG.get(name, ()):
                visit(dep)
            visiting.discard(name)
            order.append(name)

        visit(capability)
        return order

    def route_dag(self, steps: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
        """Route each step and build a deduplicated dependency-ordered plan."""
        decisions: List[Dict[str, Any]] = []
        plan: List[str] = []
        for step in steps:
            decision = self.route(step)
            decisions.append(decision)
            for capability in self.dag_plan(decision["capability"]):
                if capability not in plan:
                    plan.append(capability)
        return {"steps": decisions, "capability_plan": plan, "deterministic": True}

    def route(self, item: Mapping[str, Any] | str, *, context: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        payload: Mapping[str, Any]
        if isinstance(item, str):
            payload = {"prompt": item}
        elif isinstance(item, Mapping):
            payload = item
        else:
            payload = {"prompt": str(item)}

        rule = self.rule_route(payload)
        if rule["confidence"] >= self.confidence_threshold:
            decision = rule
            novel = False
        else:
            embedded = self.embedding_route(payload)
            if embedded is not None:
                decision = embedded
                novel = False
            else:
                novel = True
                decision = self._llm_fallback(payload, context=context)

        policy_check = self.policy_gate(decision)
        if not policy_check["ok"] and not decision.get("hazardous") and decision.get("lane") != LANE_QUARANTINE:
            # Fall back to the cheapest deterministic capability that passes policy.
            # Hazardous work is never downgraded to a cheaper lane.
            for policy in sorted(self.policies, key=lambda p: (p.cost_per_call, p.name)):
                candidate = {
                    "lane": policy.lane,
                    "capability": policy.name,
                    "confidence": decision.get("confidence", 0.0),
                    "reasons": [f"policy_fallback:{policy.name}"],
                    "source": "policy",
                    "hazardous": policy.lane == LANE_QUARANTINE,
                }
                if self.policy_gate(candidate)["ok"]:
                    decision = candidate
                    break
        return {
            **decision,
            "novel": novel,
            "policy": policy_check,
            "dag": self.dag_plan(str(decision["capability"])),
            "deterministic": decision.get("source") != "llm",
        }

    def _llm_fallback(self, item: Mapping[str, Any], *, context: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        """Call the optional LLM router only for novel tasks."""
        if self.llm_router is None:
            return {
                "lane": LANE_RESEARCH_VAULTS,
                "capability": "research_synthesis",
                "confidence": 0.25,
                "reasons": ["novel_task_llm_unavailable"],
                "source": "llm_unavailable",
                "hazardous": False,
            }
        try:
            fallback = dict(self.llm_router({"item": dict(item), "context": dict(context or {})}) or {})
        except Exception as exc:  # noqa: BLE001
            return {
                "lane": LANE_RESEARCH_VAULTS,
                "capability": "research_synthesis",
                "confidence": 0.25,
                "reasons": [f"llm_error:{type(exc).__name__}"],
                "source": "llm_error",
                "hazardous": False,
            }
        lane = str(fallback.get("lane") or LANE_RESEARCH_VAULTS)
        policy = self.policy_by_lane.get(lane)
        return {
            "lane": lane,
            "capability": str(fallback.get("capability") or (policy.name if policy else "research_synthesis")),
            "confidence": float(fallback.get("confidence", 0.6)),
            "reasons": list(fallback.get("reasons") or ["llm_fallback"]),
            "source": "llm",
            "hazardous": bool(fallback.get("hazardous", lane == LANE_QUARANTINE)),
        }
