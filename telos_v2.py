"""Telos v2: Epistemic Curiosity Engine (Free Energy Principle).

Upgrades the fixed-objective Telos pipeline into an autonomous curiosity-driven
goal generator. The engine maintains a Gaussian belief over every knowledge
domain, converts observations into surprisal and variational information gain,
and scores candidate hypotheses by expected free energy. High-value hypotheses
are ingested into the goal engine and submitted to the asynchronous goal stream
without waiting for external input.

Intrinsic reward (per observation, bounded to ``[0, 1]``)::

    reward = 0.5 * normalized_surprisal + 0.5 * normalized_information_gain

Expected free energy for a hypothesis (lower is more attractive)::

    F = surprise_potential - expected_information_gain

Relationship to ``telos.py``: ``telos.py`` is the canonical goal-ingestion and
milestone-sequencing engine; this module is the epistemic-curiosity layer that
extends it. It imports ``GoalIngestionEngine``, ``GoalVector``, and
``GoalPriority`` from ``telos.py`` instead of replacing them. Both modules stay
intact, and ``telos.check_telos_consistency()`` validates the shared goal
snapshots without changing any behaviour.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import random
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from atomic_state import atomic_write_json

logger = logging.getLogger("SASK.TelosV2")

try:  # Goal engine is the natural consumer of curiosity proposals.
    # Relationship: telos.py owns the base goal engine and enums; telos_v2.py
    # extends that pipeline with curiosity-driven scoring (see module docstring).
    from telos import GoalIngestionEngine, GoalPriority, GoalVector  # type: ignore[import-not-found]

    _TELOS_AVAILABLE = True
except Exception:  # pragma: no cover - telos is a hard dependency in practice
    GoalIngestionEngine = Any  # type: ignore[assignment,misc]
    GoalVector = Any  # type: ignore[assignment,misc]
    GoalPriority = None  # type: ignore[assignment]
    _TELOS_AVAILABLE = False

try:  # Software-only simulated worlds (deterministic [SIM-RULE] engine)
    from sim_world import SIM_RULE as _SIM_RULE
    from sim_world import SimWorld

    _SIM_WORLD_AVAILABLE = True
except Exception:  # pragma: no cover - optional outer-ring capability
    SimWorld = Any  # type: ignore[assignment,misc]
    _SIM_RULE = "[SIM-RULE]"
    _SIM_WORLD_AVAILABLE = False

try:  # Fictional-concept -> bounded engineering-method compiler
    from compiler import FictionToEngineeringCompiler  # type: ignore[import-not-found]

    _ENGINEERING_AVAILABLE = True
except Exception:  # pragma: no cover - optional outer-ring capability
    FictionToEngineeringCompiler = Any  # type: ignore[assignment,misc]
    _ENGINEERING_AVAILABLE = False


_EPSILON = 1e-9
_MIN_VARIANCE = 1e-6
_MAX_VARIANCE = 1.0


def _hash_unit(*parts: Any) -> float:
    """Stable deterministic scalar in ``[0, 1)`` derived from the inputs."""
    digest = hashlib.blake2b(
        "\x1f".join(str(part) for part in parts).encode("utf-8"),
        digest_size=8,
    ).digest()
    return int.from_bytes(digest, "big") / float(1 << 64)


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _tokens(text: str) -> set:
    return {token for token in re.findall(r"[a-z0-9]+", text.lower()) if len(token) > 2}


# ---------------------------------------------------------------------------
# Domain model
# ---------------------------------------------------------------------------

DOMAINS: Dict[str, Dict[str, Any]] = {
    "compiler_theory": {
        "prior_mean": 0.55,
        "prior_variance": 0.18,
        "vector": "ALGORITHMIC_CODE",
        "concepts": (
            "SSA dominance frontiers",
            "polyhedral loop transformations",
            "register allocation pressure",
            "effect-typing inference",
            "speculative JIT guards",
        ),
        "templates": (
            "Derive a minimal rewrite rule set that collapses {concept} into a canonical normal form while preserving observable semantics.",
            "Formulate a hypothesis that {concept} admits a polynomial-time decision procedure under a stricter type discipline.",
            "Test whether {concept} can be expressed as a linear resource transformation with bounded proof obligations.",
        ),
    },
    "abstract_algebra": {
        "prior_mean": 0.5,
        "prior_variance": 0.22,
        "vector": "FORMAL_PROOF",
        "concepts": (
            "semidirect product decompositions",
            "Cayley graph spectra",
            "idempotent semifields",
            "quotient lattice congruences",
            "operadic composition laws",
        ),
        "templates": (
            "Conjecture a structure theorem for {concept} and search for a minimal counterexample with an automated prover.",
            "Hypothesize an isomorphism between {concept} and a refinement-typed state machine, then verify transport of invariants.",
            "Determine whether {concept} yields a compact equational basis and attempt a formal proof of its completeness.",
        ),
    },
    "distributed_systems": {
        "prior_mean": 0.5,
        "prior_variance": 0.2,
        "vector": "ALGORITHMIC_CODE",
        "concepts": (
            "consensus epochs",
            "vector-clock antichains",
            "quorum intersection lattices",
            "gossip convergence rates",
            "partition-tolerant commit protocols",
        ),
        "templates": (
            "Derive a liveness proof for {concept} under adversarial reordering and measure the information gain of the result.",
            "Conjecture a refinement-typed invariant that makes {concept} locally checkable, then attempt an automated proof.",
            "Test whether {concept} is isomorphic to a ring topology under a topology-preserving embedding.",
        ),
    },
    "physical_simulation": {
        "prior_mean": 0.5,
        "prior_variance": 0.24,
        "vector": "FRONTIER_EXPLORE",
        "concepts": (
            "lattice gauge excitations",
            "non-equilibrium free-energy flows",
            "topological defect transport",
            "multiscale PDE coupling",
            "entropy-production bounds",
        ),
        "templates": (
            "Formulate a falsifiable hypothesis about {concept} and design a simulation probe that maximizes expected information gain.",
            "Conjecture a symmetry that reduces {concept} to a lower-dimensional integrable model, then test it numerically.",
            "Hypothesize that {concept} is structurally equivalent to a distributed consensus protocol and transfer the convergence proof.",
        ),
    },
    "quantum_dynamics": {
        "prior_mean": 0.45,
        "prior_variance": 0.26,
        "vector": "FRONTIER_EXPLORE",
        "concepts": (
            "contextuality witnesses",
            "variational ansatz expressivity",
            "decoherence-free subspaces",
            "entanglement entropy scaling",
            "measurement incompatibility graphs",
        ),
        "templates": (
            "Design a low-depth circuit experiment that maximizes information gain about {concept}.",
            "Conjecture a structural analogy between {concept} and a compiler data-flow property, then map it through the manifold bridge.",
            "Hypothesize an invariant that survives {concept} transformations and attempt to verify it with the meta-prover.",
        ),
    },
    "formal_logic": {
        "prior_mean": 0.55,
        "prior_variance": 0.2,
        "vector": "FORMAL_PROOF",
        "concepts": (
            "univalent transport paths",
            "linear implication resource bounds",
            "refinement-type subtyping lattices",
            "cut-elimination normal forms",
            "constructive excluded-middle fragments",
        ),
        "templates": (
            "Search for an alternative axiom basis that shortens the proof path for {concept} without losing soundness.",
            "Conjecture a compactness ordering over {concept} and test it against at least three logical frameworks.",
            "Formulate a meta-theorem that {concept} is invariant under the axiom mutations explored by the meta-prover.",
        ),
    },
    "optimization": {
        "prior_mean": 0.6,
        "prior_variance": 0.16,
        "vector": "ALGORITHMIC_CODE",
        "concepts": (
            "saddle-point escape directions",
            "trust-region curvature estimates",
            "constraint-relaxation duals",
            "gradient-free perturbation schedules",
            "basin-of-attraction boundaries",
        ),
        "templates": (
            "Hypothesize a perturbation schedule that escapes the current basin for {concept} and predict the resulting information gain.",
            "Formulate a dual relaxation of {concept} that preserves constraint satisfaction and measure residual reduction.",
            "Test whether an adversarial inversion of {concept} reveals a previously unexplored feasible region.",
        ),
    },
    "biological_pipeline": {
        "prior_mean": 0.5,
        "prior_variance": 0.22,
        "vector": "FRONTIER_EXPLORE",
        "concepts": (
            "protein-folding funnels",
            "metabolic flux bottlenecks",
            "gene-regulatory feedback motifs",
            "sequence-to-structure mappings",
            "protocol reproducibility envelopes",
        ),
        "templates": (
            "Conjecture an algebraic invariant for {concept} and test it against simulator traces.",
            "Hypothesize that {concept} admits a compiler-style data-flow abstraction, then transfer an optimization from compiler theory.",
            "Design an information-maximizing wet-lab protocol variant for {concept} with explicit falsification criteria.",
        ),
    },
}

DOMAIN_NAMES: Tuple[str, ...] = tuple(DOMAINS)


@dataclass
class GaussianBelief:
    """Diagonal Gaussian posterior over one domain's latent truth signal."""

    domain: str
    mean: float
    variance: float
    observations: int = 0
    last_surprise: float = 0.0
    last_information_gain: float = 0.0
    updated_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    @property
    def uncertainty(self) -> float:
        """Uncertainty scales linearly with posterior variance."""
        return _clamp(self.variance, 0.0, _MAX_VARIANCE)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "domain": self.domain,
            "mean": round(self.mean, 8),
            "variance": round(self.variance, 8),
            "observations": self.observations,
            "last_surprise": round(self.last_surprise, 8),
            "last_information_gain": round(self.last_information_gain, 8),
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "GaussianBelief":
        domain = str(data.get("domain", "unknown"))
        return cls(
            domain=domain,
            mean=_clamp(float(data.get("mean", 0.5)), 0.0, 1.0),
            variance=_clamp(
                float(data.get("variance", 0.2)), _MIN_VARIANCE, _MAX_VARIANCE
            ),
            observations=int(data.get("observations", 0)),
            last_surprise=float(data.get("last_surprise", 0.0)),
            last_information_gain=float(data.get("last_information_gain", 0.0)),
            updated_at=str(
                data.get("updated_at", datetime.now(timezone.utc).isoformat())
            ),
        )


@dataclass
class CuriosityHypothesis:
    """A self-generated hypothesis scored by expected free energy."""

    id: str
    statement: str
    domain: str
    vector: str
    novelty: float
    expected_information_gain: float
    surprise_potential: float
    free_energy: float
    intrinsic_reward: float
    score: float
    priority: str = "LOW"
    status: str = "FORMULATED"
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "statement": self.statement,
            "domain": self.domain,
            "vector": self.vector,
            "novelty": round(self.novelty, 6),
            "expected_information_gain": round(
                self.expected_information_gain, 6
            ),
            "surprise_potential": round(self.surprise_potential, 6),
            "free_energy": round(self.free_energy, 6),
            "intrinsic_reward": round(self.intrinsic_reward, 6),
            "score": round(self.score, 6),
            "priority": self.priority,
            "status": self.status,
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CuriosityHypothesis":
        return cls(
            id=str(data.get("id", "")),
            statement=str(data.get("statement", "")),
            domain=str(data.get("domain", "optimization")),
            vector=str(data.get("vector", "FRONTIER_EXPLORE")),
            novelty=float(data.get("novelty", 0.0)),
            expected_information_gain=float(
                data.get("expected_information_gain", 0.0)
            ),
            surprise_potential=float(data.get("surprise_potential", 0.0)),
            free_energy=float(data.get("free_energy", 0.0)),
            intrinsic_reward=float(data.get("intrinsic_reward", 0.0)),
            score=float(data.get("score", 0.0)),
            priority=str(data.get("priority", "LOW")),
            status=str(data.get("status", "FORMULATED")),
            created_at=str(
                data.get("created_at", datetime.now(timezone.utc).isoformat())
            ),
            metadata=dict(data.get("metadata") or {}),
        )


class EpistemicCuriosityEngine:
    """Autonomous curiosity loop driven by variational free energy."""

    def __init__(
        self,
        goal_engine: Optional[Any] = None,
        stream: Optional[Any] = None,
        state_path: Optional[Path] = None,
        seed: int = 0x5A5C,
        hypothesis_limit: int = 256,
        trace_limit: int = 256,
        min_proposal_score: float = 0.45,
        plateau_window: int = 5,
        plateau_min_improvement: float = 0.01,
    ) -> None:
        self.goal_engine = goal_engine
        self.stream = stream
        self.state_path = Path(state_path) if state_path else None
        self.seed = int(seed)
        self.hypothesis_limit = max(16, int(hypothesis_limit))
        self.trace_limit = max(16, int(trace_limit))
        self.min_proposal_score = _clamp(float(min_proposal_score), 0.0, 1.0)

        self._lock = threading.RLock()
        self._beliefs: Dict[str, GaussianBelief] = {
            domain: GaussianBelief(
                domain=domain,
                mean=_clamp(spec["prior_mean"], 0.0, 1.0),
                variance=_clamp(
                    spec["prior_variance"], _MIN_VARIANCE, _MAX_VARIANCE
                ),
            )
            for domain, spec in DOMAINS.items()
        }
        self._hypotheses: Dict[str, CuriosityHypothesis] = {}
        self._statements: List[str] = []
        self._trace: List[Dict[str, Any]] = []
        self._observations = 0
        self._generated = 0
        self._proposed = 0
        self._ticks = 0
        self._last_reward = 0.0
        self._total_surprise = 0.0
        self._total_information_gain = 0.0
        self._background: Optional[threading.Thread] = None
        self._background_stop = threading.Event()
        self._rng = random.Random(self.seed)
        self._plateau: Optional[Any] = None
        try:
            from sask_v2.meta_strategy import PlateauDetector

            self._plateau = PlateauDetector(
                window=plateau_window,
                min_improvement=plateau_min_improvement,
            )
        except Exception:  # optional outer-ring capability
            self._plateau = None

        # Software-only simulation + fiction-to-engineering bridge. Both are
        # additive: the core curiosity loop works identically when absent.
        self.engineering_compiler: Optional[Any] = (
            FictionToEngineeringCompiler() if _ENGINEERING_AVAILABLE else None
        )
        self._sim_runs = 0
        self._sim_failures = 0
        self._plans = 0
        self._load()

    # ------------------------------------------------------------------
    # Bayesian observation model
    # ------------------------------------------------------------------

    def observe(
        self,
        domain: str,
        value: float,
        weight: float = 1.0,
        source: str = "internal",
    ) -> Dict[str, Any]:
        """Fold one bounded observation into a domain posterior.

        Surprisal is the Gaussian negative log-likelihood of the observation
        under the prior; information gain is the entropy reduction from the
        conjugate posterior update.
        """
        belief = self._beliefs.get(domain)
        if belief is None:
            spec = DOMAINS.get(domain, DOMAINS["optimization"])
            belief = GaussianBelief(
                domain=domain,
                mean=float(spec["prior_mean"]),
                variance=float(spec["prior_variance"]),
            )
            self._beliefs[domain] = belief

        observed = _clamp(float(value), 0.0, 1.0)
        effective_weight = max(_EPSILON, float(weight))
        with self._lock:
            prior_variance = _clamp(
                belief.variance, _MIN_VARIANCE, _MAX_VARIANCE
            )
            sigma = math.sqrt(prior_variance)
            z_score = (observed - belief.mean) / sigma
            surprisal = max(
                0.0, 0.5 * z_score * z_score + math.log(sigma * math.sqrt(2 * math.pi))
            )

            observation_variance = max(1e-4, 0.05 / effective_weight)
            prior_precision = 1.0 / prior_variance
            posterior_precision = prior_precision + 1.0 / observation_variance
            posterior_variance = _clamp(
                1.0 / posterior_precision, _MIN_VARIANCE, _MAX_VARIANCE
            )
            posterior_mean = _clamp(
                posterior_variance
                * (belief.mean * prior_precision + observed / observation_variance),
                0.0,
                1.0,
            )
            information_gain = max(
                0.0, 0.5 * math.log2(prior_variance / posterior_variance)
            )

            normalized_surprise = surprisal / (1.0 + surprisal)
            normalized_gain = information_gain / (1.0 + information_gain)
            intrinsic_reward = _clamp(
                0.5 * normalized_surprise + 0.5 * normalized_gain, 0.0, 1.0
            )

            belief.mean = posterior_mean
            belief.variance = posterior_variance
            belief.observations += 1
            belief.last_surprise = surprisal
            belief.last_information_gain = information_gain
            belief.updated_at = datetime.now(timezone.utc).isoformat()

            self._observations += 1
            self._last_reward = intrinsic_reward
            self._total_surprise += surprisal
            self._total_information_gain += information_gain
            record = {
                "domain": domain,
                "value": round(observed, 6),
                "source": source,
                "surprisal": round(surprisal, 6),
                "information_gain": round(information_gain, 6),
                "intrinsic_reward": round(intrinsic_reward, 6),
                "posterior_mean": round(posterior_mean, 6),
                "posterior_variance": round(posterior_variance, 6),
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            self._trace.append(record)
            if len(self._trace) > self.trace_limit:
                self._trace = self._trace[-self.trace_limit:]
        return record

    def observe_telemetry(self, telemetry: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Map kernel telemetry into domain observations."""
        if not isinstance(telemetry, dict):
            return []

        records: List[Dict[str, Any]] = []
        mapping: List[Tuple[str, Optional[float]]] = [
            ("mastery", telemetry.get("system_mastery")),
            ("success", telemetry.get("success_rate")),
            (
                "error",
                telemetry.get("error_rate")
                if telemetry.get("error_rate") is not None
                else telemetry.get("errors"),
            ),
            ("discipline", telemetry.get("unified_discipline")),
            ("residual", telemetry.get("residual")),
        ]
        for key, raw in mapping:
            if raw is None:
                continue
            try:
                value = float(raw)
            except (TypeError, ValueError):
                continue
            if key == "error":
                value = 1.0 - _clamp(value, 0.0, 1.0)
            domain = self._telemetry_domain(key)
            records.append(self.observe(domain, value, weight=1.0, source=f"telemetry:{key}"))
        return records

    @staticmethod
    def _telemetry_domain(key: str) -> str:
        return {
            "mastery": "optimization",
            "success": "distributed_systems",
            "error": "compiler_theory",
            "discipline": "formal_logic",
            "residual": "physical_simulation",
        }.get(key, "optimization")

    # ------------------------------------------------------------------
    # Hypothesis synthesis
    # ------------------------------------------------------------------

    def _novelty(self, statement: str) -> float:
        candidate = _tokens(statement)
        if not candidate:
            return 1.0
        best_overlap = 0.0
        for previous in self._statements[-64:]:
            prior = _tokens(previous)
            if not prior:
                continue
            union = candidate | prior
            if not union:
                continue
            overlap = len(candidate & prior) / len(union)
            best_overlap = max(best_overlap, overlap)
        return _clamp(1.0 - best_overlap, 0.0, 1.0)

    def _rank_domains(self) -> List[str]:
        ranked = sorted(
            self._beliefs.values(),
            key=lambda belief: (
                belief.variance * 2.0
                + 0.5 / (1.0 + belief.observations)
                + 0.25 * _hash_unit(self._ticks, belief.domain, self._generated)
            ),
            reverse=True,
        )
        return [belief.domain for belief in ranked]

    def _build_hypothesis(self, domain: str, attempt: int) -> Optional[CuriosityHypothesis]:
        spec = DOMAINS.get(domain, DOMAINS["optimization"])
        pick = self._rng.random()
        concept = spec["concepts"][int(pick * len(spec["concepts"])) % len(spec["concepts"])]
        template_index = (self._generated + attempt) % len(spec["templates"])
        statement = spec["templates"][template_index].format(concept=concept)
        novelty = self._novelty(statement)
        if novelty < 0.05 and attempt < 12:
            return None

        belief = self._beliefs.get(domain)
        variance = belief.variance if belief else float(spec["prior_variance"])
        observation_confidence = (
            1.0 - 1.0 / (1.0 + (belief.observations if belief else 0))
        )
        expected_gain = _clamp(variance * (1.0 + 0.25 * novelty), 0.0, 1.0)
        surprise_potential = _clamp(
            0.4 + 0.6 * (1.0 - observation_confidence), 0.0, 1.0
        )
        free_energy = _clamp(surprise_potential - expected_gain, 0.0, 1.0)
        intrinsic_reward = _clamp(
            0.5 * surprise_potential + 0.5 * expected_gain, 0.0, 1.0
        )
        score = _clamp(
            0.40 * expected_gain
            + 0.30 * surprise_potential
            + 0.20 * novelty
            + 0.10 * (1.0 / (1.0 + free_energy)),
            0.0,
            1.0,
        )
        if score >= 0.80:
            priority = "HIGH"
        elif score >= 0.60:
            priority = "NORMAL"
        else:
            priority = "LOW"

        digest = hashlib.blake2b(
            statement.encode("utf-8"), digest_size=6
        ).hexdigest()
        return CuriosityHypothesis(
            id=f"hyp-{digest}",
            statement=statement[:240],
            domain=domain,
            vector=str(spec["vector"]),
            novelty=round(novelty, 6),
            expected_information_gain=round(expected_gain, 6),
            surprise_potential=round(surprise_potential, 6),
            free_energy=round(free_energy, 6),
            intrinsic_reward=round(intrinsic_reward, 6),
            score=round(score, 6),
            priority=priority,
            metadata={
                "concept": concept,
                "template_index": template_index,
                "belief_variance": round(variance, 6),
                "expected_free_energy": round(free_energy, 6),
                "hypothesis": (
                    f"If {statement[:160]} then the {domain} posterior mean "
                    "will move measurably toward the new evidence."
                ),
                "expected_mechanism": (
                    f"{domain} variance {variance:.3f} contracts while the "
                    "expected information gain stays above the free-energy floor."
                ),
                "falsification_test": (
                    f"Reject if the held-out {domain} score does not improve by "
                    "at least 0.02 with zero invariant regressions."
                ),
            },
        )

    def generate_hypotheses(
        self,
        count: int = 1,
        domains: Optional[Iterable[str]] = None,
    ) -> List[CuriosityHypothesis]:
        """Synthesize novel, deduplicated hypotheses from epistemic uncertainty."""
        wanted = max(0, int(count))
        if wanted == 0:
            return []

        with self._lock:
            ranked = list(domains) if domains is not None else self._rank_domains()
            produced: List[CuriosityHypothesis] = []
            attempts = 0
            while len(produced) < wanted and attempts < wanted * 16:
                domain = ranked[attempts % len(ranked)]
                hypothesis = self._build_hypothesis(domain, attempts)
                attempts += 1
                if hypothesis is None:
                    continue
                if hypothesis.id in self._hypotheses:
                    continue
                self._hypotheses[hypothesis.id] = hypothesis
                self._statements.append(hypothesis.statement)
                if len(self._statements) > 512:
                    self._statements = self._statements[-512:]
                self._generated += 1
                produced.append(hypothesis)

            if len(self._hypotheses) > self.hypothesis_limit:
                ordered = sorted(
                    self._hypotheses.values(),
                    key=lambda item: (item.score, item.created_at),
                )
                for hypothesis in ordered[: len(self._hypotheses) - self.hypothesis_limit]:
                    self._hypotheses.pop(hypothesis.id, None)
            return produced

    # ------------------------------------------------------------------
    # Goal proposition
    # ------------------------------------------------------------------

    def propose_goals(
        self,
        limit: int = 1,
        min_score: Optional[float] = None,
        use_stream: bool = True,
    ) -> List[Dict[str, Any]]:
        """Ingest the highest-scoring hypotheses as executable goals."""
        threshold = (
            self.min_proposal_score if min_score is None else _clamp(float(min_score), 0.0, 1.0)
        )
        with self._lock:
            candidates = [
                hypothesis
                for hypothesis in self._hypotheses.values()
                if hypothesis.status == "FORMULATED" and hypothesis.score >= threshold
            ]
            candidates.sort(key=lambda item: item.score, reverse=True)
            selected = candidates[: max(0, int(limit))]

        proposals: List[Dict[str, Any]] = []
        for hypothesis in selected:
            record: Dict[str, Any] = {
                "hypothesis_id": hypothesis.id,
                "statement": hypothesis.statement,
                "score": hypothesis.score,
                "priority": hypothesis.priority,
                "domain": hypothesis.domain,
                "ingested": False,
                "streamed": False,
            }
            goal_id = f"curio-{hypothesis.id}"

            if self.goal_engine is not None and hasattr(self.goal_engine, "ingest_goal"):
                try:
                    vector = (
                        getattr(GoalVector, hypothesis.vector, None)
                        if _TELOS_AVAILABLE
                        else hypothesis.vector
                    )
                    priority = (
                        getattr(GoalPriority, hypothesis.priority, None)
                        if _TELOS_AVAILABLE
                        else None
                    )
                    goal = self.goal_engine.ingest_goal(
                        hypothesis.statement,
                        vector=vector,
                        priority=priority,
                        title=f"Curiosity: {hypothesis.domain}",
                        discipline_weight=1.0 + hypothesis.score,
                        goal_id=goal_id,
                    )
                    goal.metadata["curiosity"] = {
                        "hypothesis_id": hypothesis.id,
                        "expected_information_gain": hypothesis.expected_information_gain,
                        "free_energy": hypothesis.free_energy,
                        "novelty": hypothesis.novelty,
                    }
                    record["ingested"] = True
                    record["goal_id"] = getattr(goal, "id", goal_id)
                except Exception as exc:
                    record["ingest_error"] = f"{type(exc).__name__}: {exc}"

            if use_stream and self.stream is not None and getattr(self.stream, "is_running", False):
                try:
                    stream_priority = (
                        getattr(GoalPriority, hypothesis.priority, None)
                        if _TELOS_AVAILABLE
                        else None
                    )
                    stream_info = self.stream.submit_objective(
                        hypothesis.statement,
                        level=2,
                        priority=stream_priority,
                        objective_id=f"curio-obj-{hypothesis.id}",
                        metadata={
                            "source": "epistemic_curiosity",
                            "domain": hypothesis.domain,
                            "free_energy": hypothesis.free_energy,
                        },
                    )
                    record["streamed"] = bool(stream_info.get("new", True))
                    record["objective_id"] = stream_info.get("objective_id")
                except Exception as exc:
                    record["stream_error"] = f"{type(exc).__name__}: {exc}"

            hypothesis.status = "PROPOSED"
            if record["ingested"] or record["streamed"]:
                self._proposed += 1
            proposals.append(record)

        if proposals:
            self.save()
        return proposals

    def propose_boundary_goals(
        self,
        probes: Iterable[Any],
        limit: int = 4,
        use_stream: bool = True,
    ) -> List[Dict[str, Any]]:
        """Ingest manifold boundary probes as executable, verified goals."""
        records: List[Dict[str, Any]] = []
        for probe in list(probes)[: max(0, int(limit))]:
            payload = (
                probe.to_dict()
                if hasattr(probe, "to_dict")
                else dict(probe) if isinstance(probe, dict) else {}
            )
            probe_id = str(payload.get("id") or "").strip()
            objective = str(payload.get("objective") or "").strip()
            if not probe_id or not objective:
                continue
            goal_id = f"boundary-{probe_id}"
            record: Dict[str, Any] = {
                "probe_id": probe_id,
                "dimension": payload.get("dimension"),
                "structure_id": payload.get("structure_id"),
                "goal_id": goal_id,
                "injected": False,
                "streamed": False,
            }

            if self.goal_engine is not None and hasattr(self.goal_engine, "ingest_goal"):
                existing = None
                try:
                    if hasattr(self.goal_engine, "get_goal"):
                        existing = self.goal_engine.get_goal(goal_id)
                except Exception:
                    existing = None
                if existing is not None:
                    record["reason"] = "exists"
                else:
                    try:
                        vector = (
                            getattr(GoalVector, "FRONTIER_EXPLORE", None)
                            if _TELOS_AVAILABLE
                            else None
                        )
                        priority = (
                            getattr(GoalPriority, "HIGH", None)
                            if _TELOS_AVAILABLE
                            else None
                        )
                        goal = self.goal_engine.ingest_goal(
                            objective,
                            vector=vector,
                            priority=priority,
                            title=f"Boundary probe: {payload.get('dimension')}",
                            discipline_weight=1.0
                            + float(payload.get("severity", 0.5) or 0.0),
                            goal_id=goal_id,
                        )
                        goal.metadata["boundary_probe"] = payload
                        record["injected"] = True
                    except Exception as exc:
                        record["ingest_error"] = f"{type(exc).__name__}: {exc}"

            if use_stream and self.stream is not None and getattr(
                self.stream, "is_running", False
            ):
                try:
                    priority = (
                        getattr(GoalPriority, "HIGH", None)
                        if _TELOS_AVAILABLE
                        else None
                    )
                    stream_info = self.stream.submit_objective(
                        objective,
                        level=1,
                        priority=priority,
                        objective_id=f"boundary-obj-{probe_id}",
                        metadata={
                            "source": "boundary_probe",
                            "dimension": payload.get("dimension"),
                            "structure_id": payload.get("structure_id"),
                        },
                    )
                    record["streamed"] = bool(stream_info.get("new", True))
                except Exception as exc:
                    record["stream_error"] = f"{type(exc).__name__}: {exc}"

            if record["injected"] or record["streamed"]:
                with self._lock:
                    self._proposed += 1
            records.append(record)

        if records:
            self.save()
        return records

    # ------------------------------------------------------------------
    # Autonomous tick / background loop
    # ------------------------------------------------------------------

    def tick(
        self,
        telemetry: Optional[Dict[str, Any]] = None,
        generate: int = 2,
        propose_limit: int = 1,
    ) -> Dict[str, Any]:
        """Advance one curiosity step without external prompting."""
        with self._lock:
            self._ticks += 1

        observed = self.observe_telemetry(telemetry or {})

        if not observed:
            # No external signal: sample the engine's own posterior to surface
            # the most uncertain domain through an endogenous probe.
            ranked = self._rank_domains()
            target = ranked[0]
            belief = self._beliefs[target]
            probe = _clamp(
                belief.mean + (self._rng.random() - 0.5) * 2.0 * math.sqrt(belief.variance),
                0.0,
                1.0,
            )
            observed.append(
                self.observe(target, probe, weight=0.25, source="endogenous_probe")
            )

        hypotheses = self.generate_hypotheses(count=max(1, int(generate)))
        proposals = self.propose_goals(limit=max(0, int(propose_limit)))

        # Additive software-only probes: simulate the top hypothesis in a
        # [SIM-RULE] world and decompose its statement into bounded engineering
        # methods. Neither probe writes to disk or claims physical reality.
        sim_probe: Optional[Dict[str, Any]] = None
        engineering: Optional[Dict[str, Any]] = None
        if hypotheses:
            top = hypotheses[0]
            if _SIM_WORLD_AVAILABLE:
                try:
                    sim_probe = self.simulate_hypothesis(top)
                except Exception as exc:  # pragma: no cover - advisory probe
                    sim_probe = {
                        "available": True,
                        "engine": "sim_world",
                        "error": f"{type(exc).__name__}: {exc}",
                    }
            if self.engineering_compiler is not None:
                try:
                    engineering = self.analyze_concept(top.statement)
                except Exception as exc:  # pragma: no cover - advisory probe
                    engineering = {
                        "available": True,
                        "engine": "fiction_to_engineering",
                        "error": f"{type(exc).__name__}: {exc}",
                    }

        result = {
            "tick": self._ticks,
            "observations": observed,
            "hypotheses": [item.to_dict() for item in hypotheses],
            "proposals": proposals,
            "intrinsic_reward": round(self._last_reward, 6),
            "mean_surprise": round(
                self._total_surprise / max(1, self._observations), 6
            ),
            "mean_information_gain": round(
                self._total_information_gain / max(1, self._observations), 6
            ),
            "free_energy": round(
                max(
                    0.0,
                    (
                        self._total_surprise / max(1, self._observations)
                    )
                    - (
                        self._total_information_gain / max(1, self._observations)
                    ),
                ),
                6,
            ),
            "plateau": self._plateau.state() if self._plateau is not None else None,
            "sim_probe": sim_probe,
            "engineering": engineering,
        }
        self.save()
        return result

    # ------------------------------------------------------------------
    # Software-only simulation and fiction-to-engineering bridge
    # ------------------------------------------------------------------

    def simulate_hypothesis(
        self,
        hypothesis: Any,
        *,
        seed: Optional[int] = None,
        steps: int = 8,
        dt: float = 0.5,
    ) -> Dict[str, Any]:
        """Execute a seeded ``[SIM-RULE]`` world derived from a hypothesis.

        The world is purely software: every variable, rule, and trace is labeled
        ``[SIM-RULE]`` and ``claims_physical_reality`` is always ``False``.
        Identical hypothesis text, seed, and step count reproduce the same
        trajectory digest.
        """
        if not _SIM_WORLD_AVAILABLE or SimWorld is None:
            return {
                "available": False,
                "engine": "sim_world",
                "reason": "sim_world_unavailable",
            }
        data = (
            hypothesis.to_dict()
            if hasattr(hypothesis, "to_dict")
            else dict(hypothesis or {})
        )
        statement = str(data.get("statement") or "curiosity probe")
        if seed is None:
            seed = int(
                hashlib.sha256(
                    f"hypothesis|{statement}".encode("utf-8")
                ).hexdigest()[:8],
                16,
            )
        seed = int(seed)
        novelty = _clamp(float(data.get("novelty", 0.5)), 0.0, 1.0)
        information = _clamp(
            float(data.get("expected_information_gain", 0.5)), 0.0, 1.0
        )
        surprise = _clamp(float(data.get("surprise_potential", 0.5)), 0.0, 1.0)

        world = SimWorld(seed=seed, name="hypothesis-probe")
        world.define_variable(
            "signal", novelty, kind="float", description="virtual novelty signal"
        )
        world.define_variable(
            "information",
            information,
            kind="float",
            description="information-gain reservoir",
        )
        world.define_variable(
            "surprise", surprise, kind="float", description="surprise potential"
        )

        def relax(state: Dict[str, Any], context: Any) -> None:
            rate = 0.35 * float(context.dt)
            delta = float(state["information"]) - float(state["signal"])
            state["signal"] = _clamp(
                float(state["signal"]) + delta * rate, 0.0, 1.0
            )
            state["surprise"] = _clamp(
                float(state["surprise"]) * (1.0 - 0.2 * float(context.dt)),
                0.0,
                1.0,
            )

        world.add_rule(
            "information_relaxation",
            relax,
            priority=10,
            description="virtual information-seeking dynamic",
        )
        world.add_assertion(
            "state_bounded",
            lambda state: all(
                0.0 <= float(state[key]) <= 1.0
                for key in ("signal", "information", "surprise")
            ),
            "all virtual signals stay within [0, 1]",
        )
        world.add_assertion(
            "state_finite",
            lambda state: all(math.isfinite(float(value)) for value in state.values()),
            "all virtual signals remain finite",
        )
        world.run(int(steps), float(dt))
        failures = world.failures()
        with self._lock:
            self._sim_runs += 1
            self._sim_failures += len(failures)
        return {
            "available": True,
            "engine": "sim_world",
            "mode": "software_simulation",
            "provenance": _SIM_RULE,
            "claims_physical_reality": False,
            "seed": seed,
            "steps": int(steps),
            "dt": float(dt),
            "state": world.state_values(),
            "state_hash": world.state_hash(),
            "trajectory_digest": world.trajectory_digest(),
            "failure_count": len(failures),
            "failures": failures[:4],
        }

    def analyze_concept(
        self,
        concept: str,
        *,
        budgets: Optional[Dict[str, Any]] = None,
        seed: Optional[int] = None,
        include_plan: bool = False,
    ) -> Dict[str, Any]:
        """Decompose a concept into bounded, ranked engineering methods.

        Side-effect free apart from a counter. Set ``include_plan=True`` to
        receive the full plan needed for quarantine routing.
        """
        if self.engineering_compiler is None:
            return {
                "available": False,
                "engine": "fiction_to_engineering",
                "reason": "compiler_unavailable",
            }
        try:
            plan = self.engineering_compiler.analyze(
                concept, budgets=budgets, seed=seed
            )
        except Exception as exc:
            return {
                "available": True,
                "engine": "fiction_to_engineering",
                "error": f"{type(exc).__name__}: {exc}",
            }
        summary = {
            "available": True,
            "engine": "fiction_to_engineering",
            "concept": plan.get("concept"),
            "domain": plan.get("domain"),
            "functional_goal": plan.get("functional_goal"),
            "constraint_ids": [
                row.get("id") for row in plan.get("constraints") or []
            ],
            "method_count": len(plan.get("methods") or []),
            "method_kinds": [
                row.get("kind") for row in plan.get("methods") or []
            ],
            "recommended": plan.get("recommended"),
            "recommended_kind": plan.get("recommended_kind"),
            "quarantine_required": bool(plan.get("quarantine_required")),
            "quarantine_kind": plan.get("quarantine_kind"),
            "plan_digest": plan.get("plan_digest"),
        }
        with self._lock:
            self._plans += 1
        if include_plan:
            summary["plan"] = plan
        return summary

    def record_validation(self, score: float) -> Dict[str, Any]:
        """Feed one validation score into the plateau detector."""
        if self._plateau is None:
            return {"plateau": False, "mode": "exploit", "unavailable": True}
        return self._plateau.record(score)

    def strategy_recommendation(self) -> Dict[str, Any]:
        """Current exploit/explore allocation recommended by the detector."""
        if self._plateau is None:
            return {"plateau": False, "mode": "exploit", "unavailable": True}
        return self._plateau.recommendation()

    def propose_meta_strategy(self, *, cycle: int = 0) -> Dict[str, Any]:
        """Emit a falsifiable meta-strategy proposal when gains flatten."""
        if self._plateau is None:
            return {}
        from sask_v2.meta_strategy import propose

        state = self._plateau.state()
        return propose(
            state,
            seed=self.seed,
            cycle=int(cycle),
            best_score=float(state.get("best") or 0.0),
        ).to_dict()

    def start_background(
        self,
        interval_seconds: float = 60.0,
        generate: int = 1,
        propose_limit: int = 1,
    ) -> bool:
        """Start a daemon curiosity loop that runs without external input."""
        with self._lock:
            if self._background is not None and self._background.is_alive():
                return False
            self._background_stop.clear()
            interval = max(1.0, float(interval_seconds))

            def _loop() -> None:
                while not self._background_stop.wait(interval):
                    try:
                        self.tick(generate=generate, propose_limit=propose_limit)
                    except Exception as exc:  # Never kill the daemon
                        logger.warning("Curiosity tick failed: %s", exc)

            thread = threading.Thread(
                target=_loop,
                name="sask-curiosity",
                daemon=True,
            )
            self._background = thread
            thread.start()
            return True

    def stop_background(self, timeout: float = 3.0) -> bool:
        """Signal and join the background curiosity loop."""
        self._background_stop.set()
        with self._lock:
            thread = self._background
            self._background = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.0, float(timeout)))
        return thread is None or not thread.is_alive()

    @property
    def background_running(self) -> bool:
        with self._lock:
            return self._background is not None and self._background.is_alive()

    # ------------------------------------------------------------------
    # Telemetry / persistence
    # ------------------------------------------------------------------

    def get_telemetry(self) -> Dict[str, Any]:
        with self._lock:
            beliefs = {
                domain: belief.to_dict()
                for domain, belief in sorted(self._beliefs.items())
            }
            top = sorted(
                self._hypotheses.values(),
                key=lambda item: item.score,
                reverse=True,
            )[:3]
            return {
                "available": True,
                "engine": "epistemic_curiosity",
                "observations": self._observations,
                "hypotheses_generated": self._generated,
                "hypotheses_proposed": self._proposed,
                "ticks": self._ticks,
                "intrinsic_reward": round(self._last_reward, 6),
                "mean_surprise": round(
                    self._total_surprise / max(1, self._observations), 6
                ),
                "mean_information_gain": round(
                    self._total_information_gain / max(1, self._observations), 6
                ),
                "free_energy": round(
                    max(
                        0.0,
                        (
                            self._total_surprise / max(1, self._observations)
                        )
                        - (
                            self._total_information_gain / max(1, self._observations)
                        ),
                    ),
                    6,
                ),
                "background_running": self.background_running,
                "sim_world_available": _SIM_WORLD_AVAILABLE,
                "engineering_available": _ENGINEERING_AVAILABLE,
                "sim_runs": self._sim_runs,
                "sim_failures": self._sim_failures,
                "engineering_plans": self._plans,
                "engineering": (
                    self.engineering_compiler.get_telemetry()
                    if self.engineering_compiler is not None
                    else None
                ),
                "beliefs": beliefs,
                "top_hypotheses": [item.to_dict() for item in top],
                "recent_observations": list(self._trace[-5:]),
            }

    def to_dict(self) -> Dict[str, Any]:
        with self._lock:
            hypotheses = sorted(
                self._hypotheses.values(),
                key=lambda item: item.created_at,
            )[-self.hypothesis_limit:]
            return {
                "version": 2,
                "seed": self.seed,
                "observations": self._observations,
                "generated": self._generated,
                "proposed": self._proposed,
                "ticks": self._ticks,
                "last_reward": self._last_reward,
                "total_surprise": self._total_surprise,
                "total_information_gain": self._total_information_gain,
                "sim_runs": self._sim_runs,
                "sim_failures": self._sim_failures,
                "plans": self._plans,
                "beliefs": {
                    domain: belief.to_dict()
                    for domain, belief in self._beliefs.items()
                },
                "statements": list(self._statements[-128:]),
                "trace": list(self._trace[-64:]),
                "hypotheses": [item.to_dict() for item in hypotheses],
            }

    def from_dict(self, data: Dict[str, Any]) -> None:
        if not isinstance(data, dict):
            return
        with self._lock:
            self.seed = int(data.get("seed", self.seed))
            self._rng = random.Random(self.seed + int(data.get("generated", 0)))
            self._observations = max(self._observations, int(data.get("observations", 0)))
            self._generated = max(self._generated, int(data.get("generated", 0)))
            self._proposed = max(self._proposed, int(data.get("proposed", 0)))
            self._ticks = max(self._ticks, int(data.get("ticks", 0)))
            self._last_reward = float(data.get("last_reward", self._last_reward))
            self._total_surprise = max(
                self._total_surprise, float(data.get("total_surprise", 0.0))
            )
            self._total_information_gain = max(
                self._total_information_gain,
                float(data.get("total_information_gain", 0.0)),
            )
            self._sim_runs = max(self._sim_runs, int(data.get("sim_runs", 0)))
            self._sim_failures = max(
                self._sim_failures, int(data.get("sim_failures", 0))
            )
            self._plans = max(self._plans, int(data.get("plans", 0)))
            for domain, payload in (data.get("beliefs") or {}).items():
                if isinstance(payload, dict):
                    payload.setdefault("domain", domain)
                    self._beliefs[str(domain)] = GaussianBelief.from_dict(payload)
            for statement in data.get("statements") or []:
                if isinstance(statement, str):
                    self._statements.append(statement)
            for record in data.get("trace") or []:
                if isinstance(record, dict):
                    self._trace.append(record)
            for payload in data.get("hypotheses") or []:
                if isinstance(payload, dict) and payload.get("id"):
                    hypothesis = CuriosityHypothesis.from_dict(payload)
                    self._hypotheses[hypothesis.id] = hypothesis

    def save(self) -> Optional[Path]:
        if self.state_path is None:
            return None
        atomic_write_json(self.state_path, self.to_dict(), indent=2)
        return self.state_path

    # ------------------------------------------------------------------
    # End-of-cycle research archiving
    # ------------------------------------------------------------------

    def archive_cycle(
        self,
        cycle: int,
        details: Dict[str, Any],
        *,
        success: bool = True,
    ) -> Dict[str, Any]:
        """Route this cycle's outputs into the three-tier research vault."""
        root = self.state_path.parent if self.state_path else Path.cwd()
        result = archive_cycle_outputs(root, cycle, details, success=success)
        self._last_archive = result
        return result

    def _load(self) -> None:
        if self.state_path is None or not self.state_path.is_file():
            return
        try:
            self.from_dict(json.loads(self.state_path.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, OSError):
            logger.warning("Curiosity state at %s is unreadable; starting fresh.", self.state_path)



# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Signal handlers for graceful shutdown (SIGINT/SIGTERM)
# ---------------------------------------------------------------
# Wired in telos_v2.py so shutdown signals complete the active atomic step,
# flush cycle_telemetry.jsonl and state cleanly, and exit with code 0 without
# corrupting state files.
# ---------------------------------------------------------------------------
import signal
import sys

_graceful_requested = False

def _graceful_shutdown(signum, frame):
    """Handle SIGINT/SIGTERM: request graceful shutdown flag."""
    global _graceful_requested
    _graceful_requested = True

def check_graceful_exit():
    """Check if graceful shutdown was requested and exit cleanly."""
    global _graceful_requested
    if _graceful_requested:
        sys.exit(0)
    return False
    global _graceful_installed
    if not _graceful_installed:
        _setup_signal_handlers(None)  # will be called per-engine when needed
        _graceful_installed = True
# ---------------------------------------------------------------------------
# Signal handlers for graceful shutdown (SIGINT/SIGTERM)
# ---------------------------------------------------------------
# Wired in telos_v2.py so shutdown signals complete the active atomic step,
# flush cycle_telemetry.jsonl and state cleanly, and exit with code 0 without
# corrupting state files.
# ---------------------------------------------------------------------------
import signal
import json

_graceful_requested = False

def _graceful_shutdown(signum, frame):
    """Handle SIGINT/SIGTERM: request graceful shutdown flag."""
    global _graceful_requested
    _graceful_requested = True

def _setup_signal_handlers(engine):
    """Attach SIGINT/SIGTERM handlers to the curiosity engine."""
    signal.signal(signal.SIGINT, _graceful_shutdown)
    signal.signal(signal.SIGTERM, _graceful_shutdown)
    return engine

# Monkey-patch the engine's save method to respect graceful request
_original_save = EpistemicCuriosityEngine.save

_graceful_saved = False

def _save_with_graceful_check(self):
    global _graceful_saved
    if _graceful_requested and not _graceful_saved:
        # Flush telemetry and state cleanly before exit, once only
        try:
            if self.state_path is not None:
                self.save()
        except Exception:
            pass
        _graceful_saved = True
        sys.exit(0)
    return _original_save(self)

EpistemicCuriosityEngine.save = _save_with_graceful_check

# Module-level install when imported
_graceful_installed = False

def install_graceful_shutdown():
    global _graceful_installed
    if not _graceful_installed:
        _setup_signal_handlers(None)  # will be called per-engine when needed
        _graceful_installed = True
# Backwards-friendly alias
CuriosityEngine = EpistemicCuriosityEngine


# ---------------------------------------------------------------------------
# End-of-cycle hooks (research vault archiving + operator alert surfacing)
# ---------------------------------------------------------------------------


def archive_cycle_outputs(
    root: Path | str,
    cycle: int,
    details: Dict[str, Any],
    *,
    success: bool = True,
) -> Dict[str, Any]:
    """Score and file one completed cycle's outputs into ``research_vaults/``.

    Invoked automatically by the core loop at the end of every cycle. Failures
    degrade to an ``{"available": False, ...}`` record instead of breaking the
    cycle.
    """
    try:
        from research_vaults import route_cycle_outputs  # type: ignore[import-not-found]
    except Exception as exc:  # pragma: no cover - optional outer-ring package
        logger.warning("Research vaults unavailable: %s", exc)
        return {"available": False, "reason": f"{type(exc).__name__}: {exc}"}
    try:
        result = route_cycle_outputs(
            root=root,
            cycle=cycle,
            details=details or {},
            success=success,
        )
    except Exception as exc:  # pragma: no cover - archiving must never be fatal
        logger.warning("Research vault routing failed: %s", exc)
        return {"available": False, "reason": f"{type(exc).__name__}: {exc}"}
    return {"available": True, **result}


def emergency_inbox_header(root: Path | str) -> str:
    """Pending operator-review banner for the top of cycle logs ('' when clear)."""
    try:
        from crypto_audit.emergency_inbox import EmergencyInbox  # type: ignore[import-not-found]
    except Exception:  # pragma: no cover - optional package
        return ""
    try:
        return EmergencyInbox(root).cycle_header()
    except Exception as exc:  # pragma: no cover - surfacing must never be fatal
        logger.debug("Emergency inbox unreadable: %s", exc)
        return ""


def deliberate_and_rank(
    hypotheses: Iterable[Dict[str, Any]],
    *,
    depth: int = 3,
    budget_seconds: float = 5.0,
    observations: Optional[Iterable[Dict[str, Any]]] = None,
    now_epoch: Optional[float] = None,
) -> Dict[str, Any]:
    """Selective 'thinking' & deliberation compute with freshness and 3-tier degradation.

    Allocates extra best-first deliberation iterations to hard/high-stakes
    hypotheses, checks observation staleness/causal ordering via
    ``sask_v2.precision.StateFusionEngine``, and degrades cleanly from
    ``absolute_peak`` -> ``sweet_spot`` -> ``good_enough``.
    """
    from sask_v2.precision import (  # type: ignore[import-not-found]
        PrecisionTier,
        StateFusionEngine,
        run_with_degradation,
    )

    items = [dict(h) for h in hypotheses]
    fusion = StateFusionEngine()
    obs_gaps: List[Dict[str, Any]] = []
    if observations:
        for obs in observations:
            fusion.ingest(
                str(obs.get("key", "signal")),
                obs.get("value"),
                source=str(obs.get("source", "telemetry")),
                observed_at_epoch=obs.get("observed_at_epoch"),
                ttl_seconds=obs.get("ttl_seconds"),
                confidence=float(obs.get("confidence", 1.0)),
                causal_seq=obs.get("causal_seq"),
            )
    resolved_states: Dict[str, Any] = {}
    for key in list(fusion._records.keys()):  # noqa: SLF001 - intentional summary read
        resolved_states[key] = fusion.resolve(key, now_epoch=now_epoch)
    obs_gaps.extend(fusion.gaps)

    stale_penalty = 0.15 if any(not v.get("known", True) for v in resolved_states.values()) else 0.0

    def _score(iterations: int, tier_label: str) -> Dict[str, Any]:
        ranked: List[Dict[str, Any]] = []
        for idx, hyp in enumerate(items):
            base = float(hyp.get("expected_gain", 0.5))
            stakes = float(hyp.get("stakes", 1.0))
            novelty = float(hyp.get("novelty", 0.5))
            # Iterative refinement bonus
            refined = base
            for step in range(max(1, iterations)):
                refined = min(1.0, refined + 0.02 * stakes * novelty / float(step + 1))
            final_score = max(0.0, round(refined - stale_penalty, 6))
            ranked.append(
                {
                    "index": idx,
                    "id": hyp.get("id", f"hyp_{idx}"),
                    "score": final_score,
                    "tier": tier_label,
                    "iterations": iterations,
                    **hyp,
                }
            )
        ranked.sort(key=lambda r: (-r["score"], r["index"]))
        return {
            "ranked": ranked,
            "best": ranked[0] if ranked else None,
            "stale_penalty": stale_penalty,
            "observation_states": resolved_states,
            "observation_gaps": obs_gaps,
        }

    res = run_with_degradation(
        {
            PrecisionTier.ABSOLUTE_PEAK: lambda: _score(max(3, int(depth)), "absolute_peak"),
            PrecisionTier.SWEET_SPOT: lambda: _score(2, "sweet_spot"),
            PrecisionTier.GOOD_ENOUGH: lambda: _score(1, "good_enough"),
        },
        budget_seconds=budget_seconds,
    )
    payload = res.value if isinstance(res.value, dict) else {"ranked": [], "best": None}
    return {
        "ok": res.ok,
        "tier_used": res.tier_used.value,
        "coverage": res.coverage.value,
        "degraded": res.degraded,
        **payload,
    }


def export_objectives(
    *,
    repo_root: Optional[Path | str] = None,
    limit: int = 3,
    seed: int = 17,
) -> List[Dict[str, Any]]:
    """Export normalized objectives/invariants for engineer.py ingestion.

    Combines system invariants, live curiosity hypotheses, and manifest goals.
    Deterministic and side-effect free (no state file writes).
    """
    items: List[Dict[str, Any]] = []
    invariants = (
        "Keep main branch frozen and verify.py integrity intact",
        "Respect constitutional compute, memory, shard, and tier limits",
    )
    for idx, statement in enumerate(invariants):
        items.append(
            {
                "id": f"telos_invariant_{idx}",
                "source": "telos",
                "kind": "invariant",
                "prompt": statement,
                "spectrum": "probable",
                "metadata": {"telos_kind": "invariant"},
            }
        )
    try:
        engine = EpistemicCuriosityEngine(seed=int(seed))
        for idx, hypothesis in enumerate(engine.generate_hypotheses(count=max(1, min(2, int(limit))))):
            data = hypothesis.to_dict() if hasattr(hypothesis, "to_dict") else dict(hypothesis)
            items.append(
                {
                    "id": f"telos_hyp_{idx}",
                    "source": "telos",
                    "kind": "objective",
                    "prompt": str(data.get("statement") or "Explore uncertainty"),
                    "spectrum": "boundary-probing",
                    "metadata": {
                        "telos_kind": "hypothesis",
                        "domain": data.get("domain"),
                        "score": data.get("score"),
                    },
                }
            )
    except Exception:
        pass
    root = Path(repo_root) if repo_root is not None else Path(".")
    manifest = root / "goals_manifest.json"
    if manifest.is_file():
        try:
            goals = json.loads(manifest.read_text(encoding="utf-8"))
            if isinstance(goals, list):
                seen = set()
                for goal in goals:
                    if not isinstance(goal, dict):
                        continue
                    title = str(goal.get("title") or "").strip()
                    if not title or title in seen:
                        continue
                    seen.add(title)
                    items.append(
                        {
                            "id": "telos_goal_" + str(goal.get("id") or len(items)),
                            "source": "telos",
                            "kind": "objective",
                            "prompt": title,
                            "spectrum": "probable",
                            "metadata": {
                                "telos_kind": "manifest_goal",
                                "vector": goal.get("vector"),
                                "status": goal.get("status"),
                            },
                        }
                    )
                    if len(seen) >= max(1, int(limit)):
                        break
        except (OSError, ValueError):
            pass
    return items
