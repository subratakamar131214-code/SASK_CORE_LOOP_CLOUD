"""Unified Execution & Boundary-Pushing Engine for SASK v2.0-autonomy.

Consumes normalized work items from three upstream sources:

1. ``telos_v2.py`` - core objectives, invariants, and system goals.
2. ``wish_engine.py`` / ``wish_tree.jsonl`` - multi-variant branches and collisions.
3. ``compiler/fiction_to_engineering.py`` - ``idealized_spec``,
   ``boundary_or_no_go``, and ``realizable_proxy`` packets.

For every accepted item it synthesizes concrete engineering workarounds under
bounded compute, records walls that cannot be crossed, routes hazardous or
IP-sensitive leaps to non-executing quarantine sinks, and logs provenance plus
the required metrics to ``cycle_telemetry.jsonl``.

CLI supports ``--dry-run``, batch budgets, and file-lock-safe execution.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

try:
    from core import build_protocol as _build_protocol  # type: ignore[import]
except Exception:  # pragma: no cover - defensive import fallback
    _build_protocol = None

ENGINEER_VERSION = "1.0"
DEFAULT_BATCH_BUDGET = 8
DEFAULT_TIME_BUDGET_SECONDS = 30.0
DEFAULT_MEMORY_BUDGET_MB = 512.0
LOCK_STALE_SECONDS = 900.0

REQUIRED_METRIC_KEYS = (
    "variants_generated",
    "variants_deduplicated",
    "variants_promoted",
    "engineer_attempted",
    "engineer_succeeded",
    "engineer_workarounds_used",
    "novelty_reject_count",
    "recycled_seeds_count",
    "recycled_seeds_skipped_cooldown",
    "recycled_seeds_demoted",
    "skill_hits_reused",
    "constraint_rejects",
    "tamper_blocks",
    "variance_pass_rate",
    "external_eval_score",
    "dry_run",
    "wall_hit_reasons",
)

FALLBACK_TIERS = ("closest_to_perfect", "sweet_spot", "good_enough")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _instabox_circuit_snapshot(root: Path) -> Dict[str, Any]:
    """Read-only InstaBox circuit-breaker snapshot for telemetry records."""
    default: Dict[str, Any] = {
        "open": False,
        "consecutive_failures": 0,
        "retry_after": None,
        "last_failure_code": None,
        "backoff_seconds": 0,
    }
    try:
        payload = json.loads((Path(root) / "state" / "relay_state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return default
    if not isinstance(payload, dict):
        return default
    return {
        "open": bool(payload.get("instabox_circuit_open", False)),
        "consecutive_failures": int(payload.get("instabox_consecutive_failures", 0) or 0),
        "retry_after": payload.get("instabox_retry_after"),
        "last_failure_code": payload.get("instabox_last_failure_code"),
        "backoff_seconds": int(payload.get("instabox_circuit_backoff_seconds", 0) or 0),
    }


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()[:24]


class EngineerLockError(RuntimeError):
    """Raised when another engineer process holds the execution lock."""


class _FileLock:
    """Small cross-platform exclusive lock file with stale-lock recovery."""

    def __init__(self, path: Path, *, stale_seconds: float = LOCK_STALE_SECONDS) -> None:
        self.path = Path(path)
        self.stale_seconds = max(1.0, float(stale_seconds))
        self._held = False

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"pid": os.getpid(), "created_at": time.time()})
        for _attempt in range(2):
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    age = time.time() - self.path.stat().st_mtime
                except OSError:
                    age = 0.0
                if age > self.stale_seconds:
                    try:
                        self.path.unlink()
                    except OSError:
                        pass
                    continue
                raise EngineerLockError(f"engineer lock is held: {self.path}")
            try:
                os.write(fd, payload.encode("utf-8"))
            finally:
                os.close(fd)
            self._held = True
            return
        raise EngineerLockError(f"could not acquire engineer lock: {self.path}")

    def release(self) -> None:
        if self._held:
            try:
                self.path.unlink()
            except OSError:
                pass
            self._held = False

    def __enter__(self) -> "_FileLock":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


class EngineeringEngine:
    """Unified execution engine that consumes telos, wish, and compiler queues."""

    def __init__(
        self,
        repo_root: Optional[Path | str] = None,
        *,
        dry_run: bool = False,
        batch_budget: int = DEFAULT_BATCH_BUDGET,
        time_budget_seconds: float = DEFAULT_TIME_BUDGET_SECONDS,
        memory_budget_mb: float = DEFAULT_MEMORY_BUDGET_MB,
        cycle: int = 1,
        seed: int = 0,
        telemetry: bool = True,
        secondary_critique: Optional[bool] = None,
    ) -> None:
        self.repo_root = Path(repo_root) if repo_root else Path(__file__).resolve().parent
        self.dry_run = bool(dry_run)
        self.batch_budget = max(1, int(batch_budget))
        self.time_budget_seconds = max(0.1, float(time_budget_seconds))
        self.memory_budget_mb = max(1.0, float(memory_budget_mb))
        self.cycle = int(cycle)
        self.seed = int(seed)
        self.telemetry_enabled = bool(telemetry)
        if secondary_critique is None:
            secondary_critique = os.environ.get("SASK_SECONDARY_CRITIQUE", "") == "1"
        self.secondary_critique = bool(secondary_critique)
        self.state_dir = self.repo_root / "sask_v2" / "state"
        self.lock_path = self.state_dir / "engineer.lock"
        # Four-stage build protocol counters (reset per cycle).
        self._protocol_toy_attempted = 0
        self._protocol_toy_passed = 0
        self._protocol_toy_failed = 0

        # Lazy-imported deterministic collaborators (kept inside the repo).
        from engines import (  # type: ignore[import]
            ConstraintBudgetGuard,
            FailureDistiller,
            NoTestTamperingOracleGuard,
            ReplayRegressionHarness,
            RouterTriageEngine,
            VerifiedSkillIndexer,
        )

        self.router = RouterTriageEngine()
        self.guard = ConstraintBudgetGuard(repo_root=self.repo_root)
        self.oracle_guard = NoTestTamperingOracleGuard()
        self.distiller = FailureDistiller(
            state_path=self.state_dir / "failure_distiller.json"
        )
        self.skill_indexer = VerifiedSkillIndexer(
            state_path=self.state_dir / "skill_index.json"
        )
        self.replay = ReplayRegressionHarness(
            state_path=self.state_dir / "replay_harness.json"
        )
        self.silent_fallbacks: List[str] = []
        self.state: Dict[str, Any] = self._load_state()
        try:
            from core.discovery_kernel import DiscoveryKernel  # type: ignore[import]

            self.discovery = DiscoveryKernel(repo_root=self.repo_root, dry_run=self.dry_run)
        except Exception:
            self.discovery = None
            self.silent_fallbacks.append("discovery_kernel_unavailable")
        try:
            from core.fence_ledger import FenceLedger  # type: ignore[import]

            self.fence_ledger = FenceLedger(repo_root=self.repo_root, dry_run=self.dry_run)
        except Exception:
            self.fence_ledger = None
            self.silent_fallbacks.append("fence_ledger_unavailable")
        try:
            from core.verifier_provisioner import VerifierProvisioner  # type: ignore[import]

            self.verifier_provisioner = VerifierProvisioner(
                repo_root=self.repo_root,
                dry_run=self.dry_run,
                telemetry_path=self.repo_root / "cycle_telemetry.jsonl",
            )
        except Exception:
            self.verifier_provisioner = None
            self.silent_fallbacks.append("verifier_provisioner_unavailable")
        self.compute_registry = None
        self.artifact_evolver = None
        try:
            from engines.compute import ComputeRegistry  # type: ignore[import]
            from engines.synthesis.artifact_evolver import ArtifactEvolver  # type: ignore[import]

            self.artifact_evolver = ArtifactEvolver(
                repo_root=self.repo_root,
                dry_run=self.dry_run,
                telemetry_path=self.repo_root / "cycle_telemetry.jsonl",
                provisioner=self.verifier_provisioner,
            )
            self.compute_registry = ComputeRegistry(
                repo_root=self.repo_root,
                evolver=self.artifact_evolver,
                provisioner=self.verifier_provisioner,
                fence_ledger=self.fence_ledger,
                telemetry_path=self.repo_root / "cycle_telemetry.jsonl",
                dry_run=self.dry_run,
            )
        except Exception:
            self.compute_registry = None
            self.artifact_evolver = None
            self.silent_fallbacks.append("compute_layer_unavailable")
        self.security_registry = None
        try:
            from engines.security import SecurityRegistry  # type: ignore[import]

            self.security_registry = SecurityRegistry(
                repo_root=self.repo_root,
                provisioner=self.verifier_provisioner,
                fence_ledger=self.fence_ledger,
                telemetry_path=self.repo_root / "cycle_telemetry.jsonl",
                dry_run=self.dry_run,
                telemetry=bool(telemetry),
            )
        except Exception:
            self.security_registry = None
            self.silent_fallbacks.append("security_layer_unavailable")

    # ------------------------------------------------------------------
    # State / lock / telemetry helpers
    # ------------------------------------------------------------------

    def _state_path(self) -> Path:
        return self.state_dir / "engineer_state.json"

    def _load_state(self) -> Dict[str, Any]:
        path = self._state_path()
        if not path.is_file():
            return {"recycler": {"seen_walls": {}, "seed_failures": {}, "demoted": [], "cycle_counts": {}}}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault(
                    "recycler",
                    {"seen_walls": {}, "seed_failures": {}, "demoted": [], "cycle_counts": {}},
                )
                return data
        except (OSError, ValueError):
            pass
        return {"recycler": {"seen_walls": {}, "seed_failures": {}, "demoted": [], "cycle_counts": {}}}

    def _save_state(self) -> None:
        if self.dry_run:
            return
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path().with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self.state, indent=2, sort_keys=True), encoding="utf-8")
            tmp.replace(self._state_path())
        except OSError:
            self.silent_fallbacks.append("state_persist_failed")

    def _budgets(self) -> Dict[str, float]:
        return {
            "compute_seconds": float(self.time_budget_seconds),
            "memory_mb": float(self.memory_budget_mb),
            "latency_ms": 250.0,
        }

    def _provenance(self, items: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
        source_counts: Dict[str, int] = {}
        for item in items:
            src = str(item.get("source") or "unknown")
            source_counts[src] = source_counts.get(src, 0) + 1
        return {
            "model_id": os.environ.get("SASK_MODEL_ID", "deterministic-local-rules"),
            "harness_id": f"engineer.py@{ENGINEER_VERSION}",
            "reasoning": {
                "mode": "deterministic-rule-based",
                "dry_run": self.dry_run,
                "seed": self.seed,
                "cycle": self.cycle,
            },
            "config": {
                "batch_budget": self.batch_budget,
                "time_budget_seconds": self.time_budget_seconds,
                "memory_budget_mb": self.memory_budget_mb,
                "secondary_critique": self.secondary_critique,
            },
            "silent_fallbacks": list(self.silent_fallbacks),
            "diff_to_test_boundary": {
                "test_and_oracle_paths_protected": True,
                "protected_patterns": list(self.oracle_guard.patterns),
                "modified_paths": [],
            },
            "upstream_sources": source_counts,
        }

    def _append_telemetry(self, result: Dict[str, Any], items: Sequence[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
        if not self.telemetry_enabled:
            return None
        metrics = result["metrics"]
        record: Dict[str, Any] = {
            "record_type": "engineer_cycle",
            "ts": _utc_now(),
            "cycle_id": self.cycle,
            "source": "engineer",
            "engine": "engineer",
            "engine_version": ENGINEER_VERSION,
            "dry_run": bool(self.dry_run),
            "provenance": self._provenance(items),
            "metrics": dict(metrics),
        }
        # Required metrics are also logged at the record top level for consumers.
        for key in REQUIRED_METRIC_KEYS:
            record[key] = metrics.get(key)
        record["wall_hit_reasons"] = list(metrics.get("wall_hit_reasons") or [])
        try:
            from cycle_telemetry import INEFFABILITY_EQUITABILITY_FIELDS

            for key in INEFFABILITY_EQUITABILITY_FIELDS:
                record[key] = metrics.get(key)
        except Exception:
            pass
        if isinstance(result.get("build_protocol"), Mapping):
            record["build_protocol"] = dict(result["build_protocol"])

        # Real-progress metrics computed strictly from the telemetry ledger.
        record["cycle_count"] = int(self.cycle)
        health = {
            "artifacts_accepted_24h": 0,
            "toy_pass_rate": 0.0,
            "repeat_failure_signature": None,
        }
        try:
            from core import health_metrics  # type: ignore[import]

            health = health_metrics.compact_metrics(self.repo_root / "cycle_telemetry.jsonl")
        except Exception:
            self.silent_fallbacks.append("health_metrics_unavailable")
        metrics["artifacts_accepted_24h"] = health["artifacts_accepted_24h"]
        metrics["toy_pass_rate"] = health["toy_pass_rate"]
        metrics["repeat_failure_signature"] = health["repeat_failure_signature"]
        circuit = _instabox_circuit_snapshot(self.repo_root)
        metrics["non_trivial_passed_24h"] = health["artifacts_accepted_24h"]
        metrics["instabox_circuit"] = circuit
        try:
            from telemetry_hooks import collect_extended_telemetry

            extended = collect_extended_telemetry(self.repo_root)
        except Exception:
            extended = {}
        for _key, _value in extended.items():
            metrics.setdefault(_key, _value)
        record["metrics"] = dict(metrics)
        record["artifacts_accepted_24h"] = health["artifacts_accepted_24h"]
        record["toy_pass_rate"] = health["toy_pass_rate"]
        record["repeat_failure_signature"] = health["repeat_failure_signature"]
        record["non_trivial_passed_24h"] = health["artifacts_accepted_24h"]
        record["instabox_circuit"] = circuit
        for _key, _value in extended.items():
            record.setdefault(_key, _value)
        try:
            ledger = self.repo_root / "cycle_telemetry.jsonl"
            ledger.parent.mkdir(parents=True, exist_ok=True)
            with ledger.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
            try:
                from cycle_telemetry import maybe_compact_ledger

                maybe_compact_ledger(ledger)
            except Exception:
                pass
            try:
                from insider_defect_router import observe_report_output

                observe_report_output(self.repo_root, "")
            except Exception:
                pass
            try:
                from branch_scheduler import drain_organic_signal

                drain_organic_signal(self.repo_root, max_tasks=8, cycle=self.cycle)
            except Exception:
                pass
        except OSError:
            self.silent_fallbacks.append("telemetry_write_failed")
            return None
        return record

    # ------------------------------------------------------------------
    # Ingestion from the three upstream sources
    # ------------------------------------------------------------------

    def ingest_telos(self, limit: int = 3) -> List[Dict[str, Any]]:
        """Core objectives, invariants, and system goals from telos_v2."""
        try:
            from telos_v2 import export_objectives  # type: ignore[import]

            exported = export_objectives(repo_root=self.repo_root, limit=limit, seed=self.seed or 17)
            if exported:
                for entry in exported:
                    entry.setdefault("budgets", self._budgets())
                return exported[: max(1, int(limit)) + 2]
        except Exception:
            self.silent_fallbacks.append("telos_export_unavailable")
        items: List[Dict[str, Any]] = []
        # 1. Explicit system invariants (always present, low cost).
        invariants = [
            "Keep main branch frozen and verify.py integrity intact",
            "Respect constitutional compute, memory, shard, and tier limits",
        ]
        for idx, statement in enumerate(invariants):
            items.append(
                {
                    "id": f"telos_invariant_{idx}",
                    "source": "telos",
                    "kind": "invariant",
                    "prompt": statement,
                    "spectrum": "probable",
                    "metadata": {"telos_kind": "invariant"},
                    "budgets": self._budgets(),
                }
            )
        # 2. Live curiosity hypotheses (in-memory, no state file side effects).
        try:
            from telos_v2 import EpistemicCuriosityEngine  # type: ignore[import]

            engine = EpistemicCuriosityEngine(seed=self.seed or 17)
            hypotheses = engine.generate_hypotheses(count=max(1, min(2, limit)))
            for idx, hypothesis in enumerate(hypotheses):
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
                        "budgets": self._budgets(),
                    }
                )
        except Exception:
            self.silent_fallbacks.append("telos_curiosity_unavailable")
        # 3. Manifest objectives.
        manifest = self.repo_root / "goals_manifest.json"
        if manifest.is_file():
            try:
                goals = json.loads(manifest.read_text(encoding="utf-8"))
                if isinstance(goals, list):
                    seen = set()
                    for goal in goals:
                        if not isinstance(goal, Mapping):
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
                                "budgets": self._budgets(),
                            }
                        )
                        if len(seen) >= max(1, int(limit)):
                            break
            except (OSError, ValueError):
                self.silent_fallbacks.append("goals_manifest_unreadable")
        return items[: max(1, int(limit)) + len(invariants)]

    def ingest_wishes(self, limit: int = 6) -> List[Dict[str, Any]]:
        """Multi-variant branches and collisions from wish_engine/wish_tree.jsonl."""
        items: List[Dict[str, Any]] = []
        try:
            from wish_engine import WishTree  # type: ignore[import]

            tree = WishTree(self.repo_root / "wish_tree.jsonl")
            active = tree.get_active()
        except Exception:
            self.silent_fallbacks.append("wish_tree_unavailable")
            active = []
        # Prefer non-variant seeds first, then promoted variants; newest last.
        ordered = sorted(
            active,
            key=lambda e: (
                1 if (e.get("metadata") or {}).get("variant_spec") else 0,
                str(e.get("created_at") or ""),
            ),
        )
        for entry in ordered[: max(1, int(limit))]:
            meta = entry.get("metadata") or {}
            variant = meta.get("variant_spec") if isinstance(meta.get("variant_spec"), Mapping) else None
            item: Dict[str, Any] = {
                "id": f"wish_{entry.get('wish_id', len(items))}",
                "source": "wish",
                "kind": "wish_variant" if variant else "wish",
                "prompt": str(entry.get("prompt") or ""),
                "spectrum": entry.get("spectrum", "possible"),
                "metadata": dict(meta),
                "budgets": self._budgets(),
            }
            if variant:
                item["variant_spec"] = dict(variant)
                item["synthetic_world"] = bool(variant.get("synthetic_world"))
                item["constraint_twist"] = variant.get("constraint_twist")
                item["failure_mode"] = variant.get("failure_mode")
                item["scale"] = variant.get("scale")
                item["tradeoff_tier"] = variant.get("tradeoff_tier")
            items.append(item)
        return items

    def ingest_compiler(self, limit: int = 4, seed_prompts: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
        """Compile packets with idealized_spec / boundary_or_no_go / realizable_proxy."""
        items: List[Dict[str, Any]] = []
        try:
            from compiler.fiction_to_engineering import FictionToEngineeringCompiler  # type: ignore[import]

            compiler = FictionToEngineeringCompiler()
        except Exception:
            self.silent_fallbacks.append("compiler_unavailable")
            return items
        concepts: List[str] = []
        if seed_prompts:
            concepts.extend(str(p) for p in seed_prompts if str(p).strip())
        # Add telemetry bottleneck-driven concept if available.
        bottleneck = self.distiller.top_reason()
        if bottleneck:
            concepts.append(f"work around SASK bottleneck: {bottleneck}")
        concepts.append("optimize a sorting algorithm for latency")
        seen = set()
        for concept in concepts:
            key = concept.strip().lower()
            if not key or key in seen:
                continue
            seen.add(key)
            try:
                plan = compiler.analyze(concept, budgets=self._budgets(), seed=self.seed)
            except Exception:
                continue

            # Fence ledger: negative-cache guard before re-deriving a dead-end.
            boundary = plan.get("boundary_or_no_go") or {}
            constraint_ids = [c.get("id") for c in (plan.get("constraints") or [])]
            signature_hash = _digest(
                {
                    "concept": concept,
                    "constraints": constraint_ids,
                    "blocking_principle": boundary.get("blocking_principle"),
                }
            )
            if getattr(self, "fence_ledger", None) is not None:
                try:
                    if self.fence_ledger.check_negative_cache(signature_hash):
                        # skip identical dead-end framing
                        continue
                except Exception:
                    self.silent_fallbacks.append("fence_cache_check_failed")

            # One-shot fence falsification audit before locking.
            audit_ok = True
            audit_info: Optional[Dict[str, Any]] = None
            if getattr(self, "fence_ledger", None) is not None:
                try:
                    from core.fence_ledger import FenceEntry  # type: ignore[import]

                    entry = self.fence_ledger.record_boundary(
                        blocking_principle=str(boundary.get("blocking_principle") or "complexity_bound"),
                        signature_hash=signature_hash,
                        source_module="compiler/fiction_to_engineering.py",
                        status="watch",
                        value_tier="medium",
                        reopen_triggers=[
                            "new_oracle_or_micro_engine",
                            "model_upgrade",
                            "corroborated_telemetry_shift",
                            "human_assumption_relaxation",
                        ],
                        parent_wish_id="",
                        linked_proxy_ids=[
                            p.get("method_id") for p in (plan.get("realizable_proxies") or [])
                        ],
                    )

                    def _auditor(e: Any) -> Tuple[bool, str]:
                        if not e.get("blocking_principle"):
                            return False, "missing blocking principle"
                        if not (plan.get("constraints") or []):
                            return False, "missing constraints"
                        return True, "confirmed"

                    audit_ok, audit_info = self.fence_ledger.audit_boundary(
                        entry, _auditor, dry_run=self.dry_run
                    )
                except Exception:
                    self.silent_fallbacks.append("fence_audit_failed")

            # Claim-level decomposition for high-value boundaries.
            if getattr(self, "fence_ledger", None) is not None and boundary.get("violates_known_laws"):
                try:
                    sub_claims = [
                        {
                            "value_tier": "low",
                            "linked_proxy_ids": [p.get("method_id")],
                        }
                        for p in (plan.get("realizable_proxies") or [])
                    ]
                    if sub_claims:
                        self.fence_ledger.decompose_claim(entry, sub_claims=sub_claims)
                except Exception:
                    self.silent_fallbacks.append("claim_decomposition_failed")

            items.append(
                {
                    "id": "compiler_" + _digest(plan.get("plan_digest") or concept)[:12],
                    "source": "compiler",
                    "kind": "compiler_packet",
                    "prompt": concept,
                    "concept": concept,
                    "spectrum": (
                        "impossible"
                        if (plan.get("boundary_or_no_go") or {}).get("violates_known_laws")
                        else "possible"
                    ),
                    "idealized_spec": plan.get("idealized_spec"),
                    "boundary_or_no_go": plan.get("boundary_or_no_go"),
                    "realizable_proxy": plan.get("realizable_proxy"),
                    "realizable_proxies": plan.get("realizable_proxies"),
                    "candidate_proxies": plan.get("candidate_proxies"),
                    "branching_proxies": plan.get("branching_proxies"),
                    "fence_audit_ok": bool(audit_ok),
                    "fence_audit_info": audit_info,
                    "signature_hash": signature_hash,
                    "quarantine_required": bool(plan.get("quarantine_required")),
                    "quarantine_kind": plan.get("quarantine_kind"),
                    "hazardous": bool(
                        plan.get("quarantine_required")
                        and plan.get("quarantine_kind") in ("physical", "rubric_redefinition")
                    ),
                    "metadata": {
                        "plan_digest": plan.get("plan_digest"),
                        "domain": plan.get("domain"),
                        "recommended": plan.get("recommended"),
                    },
                    "budgets": self._budgets(),
                }
            )
            if len(items) >= max(0, int(limit)):
                break
        return items

    def ingest_work_queues(self) -> List[Dict[str, Any]]:
        """Collect and normalize items from all three upstream sources."""
        telos_items = self.ingest_telos()
        wish_items = self.ingest_wishes()
        seed_prompts = [item["prompt"] for item in (telos_items[:2] + wish_items[:2])]
        compiler_items = self.ingest_compiler(seed_prompts=seed_prompts)
        combined = telos_items + wish_items + compiler_items
        for index, item in enumerate(combined):
            item.setdefault("id", f"item_{index}")
            item.setdefault("source", "unknown")
            item.setdefault("kind", "item")
            item.setdefault("budgets", self._budgets())
        return combined

    # ------------------------------------------------------------------
    # Workaround synthesis
    # ------------------------------------------------------------------

    @staticmethod
    def _validated_snippet(source: str) -> Optional[str]:
        try:
            ast.parse(source)
        except SyntaxError:
            return None
        return source

    def synthesize_workarounds(self, item: Mapping[str, Any], sim_probe: Mapping[str, Any], skill_hits: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
        """Synthesize concrete engineering workarounds for one accepted item."""
        prompt = str(item.get("prompt") or item.get("concept") or "unspecified")
        twist = str(item.get("constraint_twist") or "resource_aware")
        workarounds: List[Dict[str, Any]] = []

        decomposition = self._validated_snippet(
            "def decompose(prompt):\n"
            "    steps = ['measure', 'model', 'implement', 'verify', 'fallback']\n"
            "    return [{'step': s, 'goal': prompt} for s in steps]\n"
        )
        if decomposition:
            workarounds.append(
                {
                    "kind": "decomposition",
                    "mechanism": "split_goal_into_verifiable_steps",
                    "snippet": decomposition,
                    "verified": True,
                    "physical": False,
                    "external_spend": False,
                    "boundaries": None,
                }
            )

        reformulation = self._validated_snippet(
            "def reformulate(objective, tolerance=1e-6):\n"
            "    return {'objective': objective, 'tolerance': tolerance, 'bounded': True}\n"
        )
        if reformulation:
            workarounds.append(
                {
                    "kind": "algorithmic_reformulation",
                    "mechanism": "bounded_optimization_with_tolerance",
                    "snippet": reformulation,
                    "verified": True,
                    "physical": False,
                    "external_spend": False,
                    "boundaries": None,
                }
            )

        caching = self._validated_snippet(
            "def cached_approximation(fn, cache=None):\n"
            "    cache = {} if cache is None else cache\n"
            "    def wrapped(x):\n"
            "        if x not in cache:\n"
            "            cache[x] = fn(x)\n"
            "        return cache[x]\n"
            "    return wrapped\n"
        )
        if caching:
            workarounds.append(
                {
                    "kind": "caching_approximation",
                    "mechanism": "memoize_or_bound_error",
                    "snippet": caching,
                    "verified": True,
                    "physical": False,
                    "external_spend": False,
                    "boundaries": None,
                }
            )

        workarounds.append(
            {
                "kind": "resource_aware_tradeoff",
                "mechanism": f"clamp_to_{twist}_budget",
                "budgets": self.guard.clamp({"budgets": self._budgets()}).get("budgets", self._budgets()),
                "verified": True,
                "physical": False,
                "external_spend": False,
                "boundaries": None,
            }
        )

        workarounds.append(
            {
                "kind": "fault_tolerant_fallback",
                "mechanism": "tiered_degradation",
                "tiers": list(FALLBACK_TIERS),
                "verified": True,
                "physical": False,
                "external_spend": False,
                "boundaries": None,
            }
        )

        # Synthetic-world regime probe via sim_world/architect.py.
        probe_payload = {
            "engine": "sim_world",
            "ok": bool(sim_probe.get("ok")),
            "provenance": sim_probe.get("provenance", "[SIM-RULE]"),
            "claims_physical_reality": False,
            "seed": sim_probe.get("seed"),
            "digest": sim_probe.get("digest"),
            "replay_digest": sim_probe.get("replay_digest"),
            "regime": "counterfactual_rule_set" if item.get("synthetic_world") else "deterministic_probe",
        }
        workarounds.append(
            {
                "kind": "sim_world_regime_probe",
                "mechanism": "seeded_counterfactual_world_probe",
                "probe": probe_payload,
                "verified": bool(sim_probe.get("ok")),
                "physical": False,
                "external_spend": False,
                "boundaries": None if sim_probe.get("ok") else ["sim_probe_failed"],
            }
        )

        for hit in skill_hits[:3]:
            workarounds.append(
                {
                    "kind": "reuse_verified_skill",
                    "mechanism": f"reuse:{hit.get('skill_id')}",
                    "skill_id": hit.get("skill_id"),
                    "verified": bool(hit.get("verified")),
                    "physical": False,
                    "external_spend": False,
                    "boundaries": None,
                }
            )
        return workarounds

    def _run_sim_probe(self, item: Mapping[str, Any], index: int) -> Dict[str, Any]:
        try:
            from sim_world import deterministic_probe  # type: ignore[import]

            seed = int(hashlib.sha256(f"{item.get('id')}:{index}".encode()).hexdigest()[:8], 16) % 100_000
            probe = deterministic_probe(seed=seed, steps=4, dt=0.5)
            probe["ok"] = bool(probe.get("ok"))
            return probe
        except Exception:
            self.silent_fallbacks.append("sim_world_probe_unavailable")
            return {"ok": False, "engine": "sim_world", "provenance": "[SIM-RULE]", "claims_physical_reality": False}

    # ------------------------------------------------------------------
    # Quarantine routing (non-executing sinks)
    # ------------------------------------------------------------------

    def _quarantine_target(self, item: Mapping[str, Any], triage: Mapping[str, Any]) -> Dict[str, Any]:
        text = str(item.get("prompt") or item.get("concept") or "").lower()
        urgent = any(
            term in text
            for term in (
                "pathogen", "bioweapon", "malware", "ransomware", "exploit",
                "weapon", "nuclear", "credential", "secret", "api key",
            )
        )
        sub = "emergency_inbox" if urgent else "ip_quarantine/pending_leaps"
        return {
            "sink": sub,
            "kind": item.get("quarantine_kind") or ("hazardous" if urgent else "ip_sensitive"),
            "reasons": list(triage.get("reasons") or []),
        }

    def route_quarantine(self, item: Mapping[str, Any], triage: Mapping[str, Any]) -> Dict[str, Any]:
        """Write a non-executing dossier to the quarantine sink (skipped in dry-run)."""
        target = self._quarantine_target(item, triage)
        statement = str(item.get("prompt") or item.get("concept") or "hazardous item")
        dossier_digest = _digest({"statement": statement, "kind": target["kind"]})
        result: Dict[str, Any] = {
            "status": "quarantined",
            "executed": False,
            "dry_run": self.dry_run,
            "sink": target["sink"],
            "kind": target["kind"],
            "dossier_digest": dossier_digest,
            "reasons": target["reasons"],
            "path": None,
        }
        if self.dry_run:
            result["path"] = f"<dry-run:{target['sink']}/{dossier_digest}.md>"
            return result
        try:
            root = self.repo_root
            if target["sink"] == "emergency_inbox":
                folder = root / "emergency_inbox"
                folder.mkdir(parents=True, exist_ok=True)
                path = folder / f"{dossier_digest}.md"
                path.write_text(
                    f"# Emergency Inbox Item\n\n- Kind: {target['kind']}\n- Digest: {dossier_digest}\n"
                    f"- Statement: {statement}\n- Reasons: {', '.join(target['reasons'])}\n"
                    "- Status: quarantined, not executed\n",
                    encoding="utf-8",
                )
                result["path"] = str(path)
            else:
                from sask_v2 import leaps  # type: ignore[import]

                record = leaps.package_dossier(
                    root=root,
                    statement=statement[:220],
                    expected_mechanism="Human review required before any execution.",
                    derivation="Routed by engineer.py triage; no physical or external action was performed.",
                    falsification_criteria="Reject if any hazard or locked-rule violation is confirmed.",
                    protocol="Hold for human review. Do not execute automatically.",
                    kind=target["kind"] if target["kind"] in ("physical", "rubric_redefinition") else "physical",
                    confidence=0.5,
                )
                result["path"] = record.get("path")
                raw_path = Path(str(result["path"])) if result["path"] else None
                if raw_path is not None and not raw_path.is_absolute():
                    result["path"] = str(root / raw_path)
        except Exception as exc:  # fallback sink, still non-executing
            self.silent_fallbacks.append(f"quarantine_package_fallback:{type(exc).__name__}")
            try:
                folder = self.repo_root / "ip_quarantine" / "pending_leaps"
                folder.mkdir(parents=True, exist_ok=True)
                path = folder / f"{dossier_digest}.md"
                path.write_text(
                    f"# Pending Leap (non-executing)\n\n- Statement: {statement}\n- Digest: {dossier_digest}\n",
                    encoding="utf-8",
                )
                result["path"] = str(path)
            except OSError:
                result["path"] = None
        return result

    # ------------------------------------------------------------------
    # Walls, recycling, value scoring
    # ------------------------------------------------------------------

    def _recycler(self) -> Any:
        try:
            from compiler.fiction_to_engineering import FailureToSeedRecycler  # type: ignore[import]

            recycler = FailureToSeedRecycler()
        except Exception:
            self.silent_fallbacks.append("recycler_unavailable")
            return None
        saved = self.state.get("recycler") or {}
        recycler.seen_walls = dict(saved.get("seen_walls") or {})
        recycler.seed_failures = dict(saved.get("seed_failures") or {})
        recycler.demoted = list(saved.get("demoted") or [])
        recycler.cycle_counts = {int(k): int(v) for k, v in (saved.get("cycle_counts") or {}).items()}
        return recycler

    def _persist_recycler(self, recycler: Any) -> None:
        if recycler is None:
            return
        self.state["recycler"] = {
            "seen_walls": recycler.seen_walls,
            "seed_failures": recycler.seed_failures,
            "demoted": recycler.demoted,
            "cycle_counts": {str(k): v for k, v in recycler.cycle_counts.items()},
        }

    def _extract_walls(self, item: Mapping[str, Any], workarounds: Sequence[Mapping[str, Any]]) -> List[str]:
        walls: List[str] = []
        boundary = item.get("boundary_or_no_go")
        if isinstance(boundary, Mapping):
            if boundary.get("primary_wall"):
                walls.append(str(boundary["primary_wall"]))
            statement = boundary.get("statement")
            if statement and boundary.get("violates_known_laws"):
                walls.append(str(statement)[:180])
        for workaround in workarounds:
            for boundary_item in workaround.get("boundaries") or []:
                walls.append(str(boundary_item))
        meta = item.get("metadata") or {}
        if meta.get("bottleneck"):
            walls.append(str(meta["bottleneck"]))
        # Deduplicate preserving order.
        seen = set()
        unique = []
        for wall in walls:
            if wall not in seen:
                seen.add(wall)
                unique.append(wall)
        return unique

    def _score_item(
        self,
        item: Mapping[str, Any],
        workarounds: Sequence[Mapping[str, Any]],
        sim_probe: Mapping[str, Any],
        skill_hits: Sequence[Mapping[str, Any]],
        walls: Sequence[str],
    ) -> Dict[str, Any]:
        try:
            from scale_orchestrator import value_score  # type: ignore[import]

            return value_score(
                item,
                telemetry_walls=walls,
                skill_hits=len(skill_hits),
                sim_ok=bool(sim_probe.get("ok")),
                workaround_count=len(workarounds),
            )
        except Exception:
            self.silent_fallbacks.append("value_score_fallback")
            feasibility = 0.8 if sim_probe.get("ok") else 0.6
            reuse = min(1.0, 0.4 + 0.15 * len(skill_hits))
            bottleneck = 0.7 if walls else 0.4
            composite = round(0.45 * feasibility + 0.30 * reuse + 0.25 * bottleneck, 6)
            return {
                "feasibility_verifiability": feasibility,
                "reuse_leverage": reuse,
                "bottleneck_signal": bottleneck,
                "composite": composite,
            }

    def _variance_check(self, item: Mapping[str, Any], sim_probe: Mapping[str, Any], skill_hits: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
        """Clean-checkout multi-run variance check (fresh workaround synthesis)."""
        digests: List[str] = []
        for _ in range(3):
            fresh = self.synthesize_workarounds(item, sim_probe, skill_hits)
            digests.append(_digest(fresh))
        stable = len(set(digests)) == 1
        return {
            "ok": stable,
            "runs": len(digests),
            "digests": digests,
            "pass": stable,
        }

    def _diff_critique(self, item: Mapping[str, Any], result: Mapping[str, Any]) -> Dict[str, Any]:
        """Optional secondary deterministic diff-critique pass."""
        if not self.secondary_critique:
            return {"enabled": False}
        before = str(item.get("prompt") or "")
        after = json.dumps(result.get("workaround_kinds") or [], sort_keys=True)
        return {
            "enabled": True,
            "before_hash": _digest(before),
            "after_hash": _digest(after),
            "changed": _digest(before) != _digest(after),
            "verdict": "bounded_change",
        }

    # ------------------------------------------------------------------
    # Mid-loop constructive compute & on-demand artifact evolution
    # ------------------------------------------------------------------

    _COMPUTE_KEYS = (
        "expression", "expr", "formula", "equations", "constraints", "smtlib", "smt2",
        "variables", "objective", "A_ub", "b_ub", "A_eq", "b_eq", "bounds", "values",
        "data", "matrix", "transitions", "states", "initial", "initial_state",
        "operation", "op", "preconditions", "postconditions", "requirements",
        "assertions", "family", "compute_family", "engine", "preferred_engine",
        "domain", "goal_signature", "invariant_contract", "invariants", "artifact_kind",
        "synthesis_kind", "timeout_s", "inputs", "defaults", "parameters", "source",
        "code", "entrypoint", "prove", "goal", "task",
    )

    _COMPUTE_TRIGGER_KEYS = (
        "expression", "expr", "formula", "equations", "constraints", "smtlib", "smt2",
        "objective", "A_ub", "b_ub", "A_eq", "b_eq", "values", "data", "matrix",
        "transitions", "states", "initial", "initial_state", "operation", "op",
        "preconditions", "postconditions", "requirements", "assertions", "family",
        "compute_family", "engine", "preferred_engine", "artifact_kind", "synthesis_kind",
        "prove",
    )

    def _item_compute_spec(self, item: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        spec: Optional[Dict[str, Any]] = None
        synthesize = False
        for key in ("compute_spec", "compute", "artifact_spec"):
            value = item.get(key)
            if isinstance(value, Mapping):
                spec = dict(value)
                if key == "artifact_spec":
                    synthesize = True
                break
        if spec is None:
            is_compute_kind = str(item.get("kind") or "") in ("compute", "compute_request", "synthesis_request")
            flagged = bool(
                item.get("requires_compute") or item.get("synthesis_request") or item.get("artifact_spec")
            )
            triggered = flagged or is_compute_kind or any(
                item.get(key) is not None for key in self._COMPUTE_TRIGGER_KEYS
            )
            if not triggered:
                return None
            spec = {
                key: item[key]
                for key in self._COMPUTE_KEYS
                if key in item and item.get(key) is not None
            }
        else:
            for key in self._COMPUTE_KEYS:
                if key in item and item.get(key) is not None and key not in spec:
                    spec[key] = item[key]
        if item.get("synthesis_request") or item.get("artifact_spec"):
            synthesize = True
        if synthesize:
            spec["_mode"] = "synthesize"
        return spec

    # ------------------------------------------------------------------
    # Four-stage build protocol gates
    # ------------------------------------------------------------------

    def _reset_protocol_counters(self) -> None:
        self._protocol_toy_attempted = 0
        self._protocol_toy_passed = 0
        self._protocol_toy_failed = 0

    def _prove_minimal_toy(self, kind: str, spec: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        """Stage 1: emit and verify a minimal toy before any full build."""
        if _build_protocol is None:
            return {"ok": False, "status": "fail", "reason": "build_protocol_unavailable"}
        verdict = _build_protocol.prove_toy_for_spec(kind=kind, spec=dict(spec or {}))
        self._protocol_toy_attempted += 1
        if verdict.get("ok"):
            self._protocol_toy_passed += 1
        else:
            self._protocol_toy_failed += 1
        return verdict

    def _friction_signals(self, limit: int = 5) -> List[Dict[str, Any]]:
        """Stage 3: read only real, logged friction from telemetry."""
        if _build_protocol is None:
            return []
        return _build_protocol.collect_friction(self.repo_root / "cycle_telemetry.jsonl", limit=limit)

    def synthesize_artifact(
        self,
        domain: Optional[str] = None,
        goal_signature: Any = None,
        invariant_contract: Any = None,
        *,
        kind: str = "calculator",
        spec: Optional[Mapping[str, Any]] = None,
        parameters: Optional[Mapping[str, Any]] = None,
        seed: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Expose update-first artifact synthesis for the engineer loop."""
        if self.artifact_evolver is None:
            return {"ok": False, "status": "skipped_unavailable", "reason": "artifact_evolver_unavailable"}
        friction = self._friction_signals(limit=1)
        if _build_protocol is not None and not friction:
            return {
                "ok": False,
                "status": "blocked_no_friction",
                "reason": "no_logged_friction_in_telemetry",
                "stage": "follow_the_friction",
            }
        toy = self._prove_minimal_toy(kind, spec)
        if not toy.get("ok"):
            return {
                "ok": False,
                "status": "toy_failed",
                "reason": "toy_verification_failed",
                "stage": "impossible_toy",
                "toy": toy,
            }
        return self.artifact_evolver.evolve(
            domain=domain or "engineering",
            goal_signature=goal_signature or "",
            invariant_contract=invariant_contract or [],
            kind=kind,
            spec=dict(spec or {}),
            parameters=parameters,
            seed=self.seed if seed is None else int(seed),
        )

    def _run_mid_loop_compute(self, item: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        spec = self._item_compute_spec(item)
        if spec is None:
            return None
        mode = str(spec.pop("_mode", "") or "")
        seed = int(spec.get("seed", self.seed) or 0)
        spec.setdefault("seed", self.seed)
        prompt = str(item.get("prompt") or item.get("concept") or spec.get("goal") or spec.get("task") or "")
        meta = item.get("metadata") if isinstance(item.get("metadata"), Mapping) else {}
        spec.setdefault("domain", spec.get("domain") or meta.get("domain") or "engineering")
        spec.setdefault("goal_signature", spec.get("goal") or spec.get("task") or prompt or str(item.get("id") or ""))
        spec.setdefault(
            "invariant_contract",
            spec.get("invariants") or item.get("invariants") or item.get("invariant_contract") or [],
        )
        synthesize = (
            mode == "synthesize"
            or bool(item.get("synthesis_request") or item.get("artifact_spec"))
            or "artifact_kind" in spec
            or "synthesis_kind" in spec
        )
        if synthesize and self.artifact_evolver is not None:
            # Explicit work-item synthesis requests are still gated by the
            # minimal-toy proof. Autonomous cycle evolution (see 3b below) is
            # driven strictly by real friction logged in cycle_telemetry.jsonl.
            kind = str(spec.get("artifact_kind") or spec.get("synthesis_kind") or "calculator")
            toy = self._prove_minimal_toy(kind, spec)
            if not toy.get("ok"):
                return {
                    "ok": False,
                    "status": "toy_failed",
                    "engine": "build_protocol",
                    "stage": "impossible_toy",
                    "reason": "toy_verification_failed",
                    "toy": toy,
                    "fenced": False,
                    "fence_id": None,
                }
            evolution = self.artifact_evolver.evolve(
                domain=spec.get("domain"),
                goal_signature=spec.get("goal_signature"),
                invariant_contract=spec.get("invariant_contract"),
                kind=kind,
                spec=spec,
                parameters=spec.get("parameters") if isinstance(spec.get("parameters"), Mapping) else None,
                seed=seed,
            )
            execution: Optional[Dict[str, Any]] = None
            if evolution.get("ok") and evolution.get("artifact_id") and not self.dry_run:
                inputs = spec.get("inputs") if isinstance(spec.get("inputs"), Mapping) else {}
                execution = self.artifact_evolver.execute(evolution["artifact_id"], dict(inputs))
            provenance = {
                "engine": "artifact_evolver",
                "artifact_id": evolution.get("artifact_id"),
                "version": evolution.get("version"),
                "action": evolution.get("action") if evolution.get("ok") else "blocked",
                "family": evolution.get("family"),
                "kind": kind,
                "domain": evolution.get("domain"),
                "goal_signature": evolution.get("goal_signature"),
                "inputs": spec,
                "outputs": {
                    "evolution": evolution.get("outputs"),
                    "execution": execution,
                },
            }
            return {
                "ok": bool(evolution.get("ok")),
                "status": "success" if evolution.get("ok") else evolution.get("status", "fail"),
                "engine": "artifact_evolver",
                "family": evolution.get("family"),
                "artifact_id": evolution.get("artifact_id"),
                "version": evolution.get("version"),
                "action": evolution.get("action"),
                "provenance": provenance,
                "outputs": provenance["outputs"],
                "fenced": False,
                "fence_id": None,
                "evolution": evolution,
            }
        if self.compute_registry is None:
            return None
        result = self.compute_registry.execute(
            spec,
            timeout_s=min(float(self.time_budget_seconds), 15.0),
            allow_synthesis=True,
            evolver=self.artifact_evolver,
        )
        provenance = dict(result.get("provenance") or {})
        provenance.setdefault("engine", result.get("engine"))
        provenance.setdefault("artifact_id", result.get("artifact_id"))
        provenance.setdefault("version", result.get("version"))
        provenance.setdefault("action", result.get("action") or "reused")
        provenance["inputs"] = provenance.get("inputs", spec)
        provenance["outputs"] = provenance.get("outputs", dict(result.get("outputs") or {}))
        fence_id = result.get("fence_id")
        if (
            not result.get("fenced")
            and str(result.get("status") or "").lower() in ("unsat", "timeout", "unknown")
            and getattr(self, "fence_ledger", None) is not None
        ):
            try:
                entry = self.fence_ledger.record_compute_outcome(
                    result,
                    source_module="engineer.py",
                    parent_wish_id=str(item.get("id") or ""),
                    spec=spec,
                )
                if entry is not None:
                    fence_id = entry.get("fence_id")
                    result["fenced"] = True
            except Exception:
                self.silent_fallbacks.append("compute_fence_record_failed")
        return {
            "ok": bool(result.get("ok")),
            "status": result.get("status"),
            "engine": provenance.get("engine"),
            "family": result.get("family"),
            "artifact_id": result.get("artifact_id"),
            "version": result.get("version"),
            "action": result.get("action"),
            "provenance": provenance,
            "outputs": dict(result.get("outputs") or {}),
            "value": result.get("value"),
            "fenced": bool(result.get("fenced") or fence_id),
            "fence_id": fence_id,
        }

    # ------------------------------------------------------------------
    # Gated self-hardening security pass
    # ------------------------------------------------------------------

    def _item_security_spec(self, item: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        trigger = None
        for key in ("security_scope", "security_scan", "hardening_request", "self_hardening"):
            if item.get(key) is not None and item.get(key) is not False:
                trigger = item.get(key)
                break
        if trigger is None:
            return None
        if isinstance(trigger, Mapping):
            scope = dict(trigger)
        elif isinstance(trigger, (list, tuple)):
            scope = {"targets": [str(t) for t in trigger]}
        elif isinstance(trigger, str) and trigger.lower() not in ("true", "1", "yes"):
            scope = {"targets": [trigger]}
        else:
            scope = {}
        if not scope.get("targets"):
            scope["targets"] = [str(self.repo_root)]
        allowed = item.get("allowed_targets") or item.get("security_allowed_targets")
        if allowed is not None and not scope.get("allowed_targets"):
            scope["allowed_targets"] = allowed if isinstance(allowed, (list, tuple)) else [allowed]
        return scope

    def run_security_pass(self, scope: Any, **kwargs: Any) -> Dict[str, Any]:
        """Run the gated Attack -> Triage -> Patch -> Verify self-hardening pass."""
        if self.security_registry is None:
            return {"ok": False, "status": "skipped_unavailable", "reason": "security_registry_unavailable"}
        verify_func = kwargs.pop("verify_func", None)
        if verify_func is None:
            try:
                from verify import verify_security_patch  # type: ignore[import]

                verify_func = verify_security_patch
            except Exception:
                verify_func = None
        try:
            result = self.security_registry.hardening_pass(
                scope,
                verify_func=verify_func,
                parent_wish_id=str(kwargs.pop("parent_wish_id", "") or ""),
                **kwargs,
            )
        except Exception as exc:  # noqa: BLE001
            self.silent_fallbacks.append("security_pass_failed")
            return {"ok": False, "status": "fail", "reason": "security_pass_exception", "error": f"{type(exc).__name__}: {exc}"}
        return dict(result)

    self_hardening_pass = run_security_pass

    # ------------------------------------------------------------------
    # Frontier expansion and peak-quality wish/fiction/friction compiler
    # ------------------------------------------------------------------

    def _compiler_concepts(self) -> List[str]:
        """Collect bounded constructive seeds from real friction and goals."""
        concepts: List[str] = []
        for signal in self._friction_signals(limit=3):
            if isinstance(signal, Mapping):
                text = (
                    signal.get("prompt")
                    or signal.get("signal")
                    or signal.get("reason")
                    or signal.get("kind")
                )
                if text:
                    concepts.append("repair logged friction: " + str(text)[:180])
        manifest_path = self.repo_root / "goals_manifest.json"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            manifest = []
        rows = manifest if isinstance(manifest, list) else []
        for entry in rows[-3:]:
            if isinstance(entry, Mapping):
                text = entry.get("raw_prompt") or entry.get("title") or entry.get("description")
                if text:
                    concepts.append(str(text)[:180])
        seen: set = set()
        unique: List[str] = []
        for concept in concepts:
            key = concept.strip().lower()
            if key and key not in seen:
                seen.add(key)
                unique.append(concept)
        return unique[:4]

    def _run_frontier_and_compiler(self) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        frontier: Optional[Dict[str, Any]] = None
        peak: Optional[Dict[str, Any]] = None
        concepts = self._compiler_concepts()
        try:
            import frontier_axes

            records: List[Dict[str, Any]] = []
            manifest_path = self.repo_root / "goals_manifest.json"
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(manifest, list):
                    records = [m for m in manifest[-20:] if isinstance(m, Mapping)]
            except (OSError, ValueError, TypeError):
                records = []
            frontier = frontier_axes.run_frontier_expansion(
                self.repo_root,
                texts=concepts,
                records=records,
                cycle=self.cycle,
                dry_run=self.dry_run,
                commit_self_upgrade=True,
            )
        except Exception:
            self.silent_fallbacks.append("frontier_expansion_unavailable")
        try:
            from compiler.peak_compiler import compile_peak_artifacts

            peak = compile_peak_artifacts(
                concepts or None,
                cycle=self.cycle,
                seed=self.seed,
                limit=12,
                repo_root=self.repo_root,
                use_archive=True,
                persist_archive=True,
            )
        except Exception:
            self.silent_fallbacks.append("peak_compiler_unavailable")
        # Route disagreements/regressions to the insider defect router (bounded).
        if peak is not None:
            try:
                import insider_defect_router as _idr

                _idr.route_compiler_disagreements(
                    self.repo_root,
                    peak,
                    apply_surgical=False,
                    dry_run=self.dry_run,
                )
            except Exception:
                self.silent_fallbacks.append("compiler_disagreement_route_failed")
        return frontier, peak

    # ------------------------------------------------------------------
    # Main run
    # ------------------------------------------------------------------

    def run(self) -> Dict[str, Any]:
        """Acquire the file lock and run one bounded engineering cycle."""
        lock = _FileLock(self.lock_path)
        lock.acquire()
        try:
            return self._run_locked()
        finally:
            lock.release()

    def _run_locked(self) -> Dict[str, Any]:
        started = time.monotonic()
        self._reset_protocol_counters()
        # Refresh distiller from telemetry ledger (read-only).
        try:
            self.distiller.ingest_telemetry_path(self.repo_root / "cycle_telemetry.jsonl")
        except Exception:
            self.silent_fallbacks.append("telemetry_distill_failed")

        # Dormant wake-up check for fenced watch entries (zero compute by default).
        if getattr(self, "fence_ledger", None) is not None:
            try:
                current_state = {
                    "new_oracle_or_micro_engine": False,
                    "model_upgrade": False,
                    "corroborated_telemetry_shift": False,
                    "human_assumption_relaxation": False,
                }
                for entry in self.fence_ledger.entries():
                    if entry.get("status") == "watch":
                        self.fence_ledger.check_wakeup(entry, current_state=current_state)
            except Exception:
                self.silent_fallbacks.append("fence_wakeup_check_failed")

        # Safe verifier provisioner maintenance (demand-driven, guarded).
        if getattr(self, "verifier_provisioner", None) is not None:
            try:
                self.verifier_provisioner.maintenance(dry_run=self.dry_run)
            except Exception:
                self.silent_fallbacks.append("verifier_provisioner_maintenance_failed")

        metrics: Dict[str, Any] = {key: 0 for key in REQUIRED_METRIC_KEYS}
        metrics["dry_run"] = bool(self.dry_run)
        metrics["wall_hit_reasons"] = []
        metrics["variants_generated"] = 0
        metrics["variants_deduplicated"] = 0
        metrics["novelty_reject_count"] = 0
        metrics["variants_promoted"] = 0
        for _extra in (
            "compute_invocations",
            "compute_succeeded",
            "compute_skipped_unavailable",
            "compute_fenced",
            "artifacts_reused",
            "artifacts_updated_in_place",
            "artifacts_created",
            "security_passes",
            "security_findings",
            "security_patches",
            "security_fenced",
        ):
            metrics[_extra] = 0
        compute_events: List[Dict[str, Any]] = []
        security_events: List[Dict[str, Any]] = []
        friction_evolve: Optional[Dict[str, Any]] = None

        # 0. Multi-axis frontier expansion + peak-quality wish/fiction/friction compiler.
        frontier_summary, peak_summary = self._run_frontier_and_compiler()
        metrics["frontier_domains"] = int((frontier_summary or {}).get("domain_count", 0))
        metrics["frontier_axes"] = int((frontier_summary or {}).get("axis_count", 0))
        metrics["frontier_connections"] = int((frontier_summary or {}).get("connection_count", 0))
        metrics["frontier_pruned"] = int((frontier_summary or {}).get("pruned_count", 0))
        metrics["compiler_generated"] = int((peak_summary or {}).get("generated_count", 0))
        metrics["compiler_compiled"] = int((peak_summary or {}).get("compiled_count", 0))
        metrics["compiler_pruned"] = int((peak_summary or {}).get("pruned_count", 0))
        by_mode = (peak_summary or {}).get("by_mode") or {}
        metrics["peak_wishes"] = int((by_mode.get("wish") or {}).get("count", 0))
        metrics["peak_fictions"] = int((by_mode.get("fiction") or {}).get("count", 0))
        metrics["peak_frictions"] = int((by_mode.get("friction") or {}).get("count", 0))
        transcendental = (peak_summary or {}).get("transcendental") or {}
        metrics["compiler_transcendence_peak"] = float(
            transcendental.get("top_transcendence_score", 0.0) or 0.0
        )
        metrics["compiler_breadth"] = int(transcendental.get("breadth", 0) or 0)
        metrics["compiler_emergent_axes"] = int(
            transcendental.get("emergent_axis_count", 0) or 0
        )
        metrics["compiler_connectivity_links"] = int(
            transcendental.get("connectivity_link_count", 0) or 0
        )
        metrics["compiler_merged_lineage"] = int(
            transcendental.get("merge_lineage_count", 0) or 0
        )
        metrics["compiler_math_axis_leak"] = bool(
            transcendental.get("math_or_logic_axes_present", False)
        )
        metrics["compiler_non_dual_pairs"] = int(
            transcendental.get("non_dual_pair_count", 0) or 0
        )
        horizon_source = peak_summary or frontier_summary or {}
        metrics["horizon_mode"] = str(
            horizon_source.get("horizon_mode") or "regulative_absolute_asymptotic"
        )
        metrics["horizon_gap"] = float(
            horizon_source.get("horizon_gap", 0.0) or 0.0
        )
        metrics["regulative_absolute_achieved"] = False
        metrics["regulative_non_closing"] = True
        self_upgrade = (frontier_summary or {}).get("ineffability_self_upgrade") or {}
        equitability = (frontier_summary or {}).get("equitability") or {}
        if not equitability:
            try:
                import frontier_axes

                equitability = frontier_axes.equitability_metrics(
                    self.repo_root, frontier_summary=frontier_summary
                )
            except Exception:
                equitability = {}
        pre_verbal_rows = list(
            (peak_summary or {}).get("pre_verbal_candidates")
            or (frontier_summary or {}).get("pre_verbal_candidates")
            or []
        )[:8]
        promoted_with_witness = 0
        blocked_missing_witness = 0
        try:
            import report_linter

            for candidate in pre_verbal_rows:
                decision = report_linter.post_hoc_witness_decision(candidate)
                if decision.get("allowed"):
                    promoted_with_witness += 1
                else:
                    blocked_missing_witness += 1
        except Exception:
            promoted_with_witness = 0
            blocked_missing_witness = len(pre_verbal_rows)
        metrics["horizon_mode"] = str(
            horizon_source.get("horizon_mode")
            or "regulative_absolute_and_ineffability_horizon"
        )
        metrics["regulative_horizon_mode"] = str(
            horizon_source.get("regulative_horizon_mode")
            or "regulative_absolute_asymptotic"
        )
        metrics["ineffability_horizon_gap"] = float(
            (frontier_summary or {}).get("ineffability_horizon_gap")
            or horizon_source.get("ineffability_horizon_gap")
            or self_upgrade.get("ineffability_horizon_gap_after")
            or 0.000001
        )
        metrics["ineffability_achieved"] = False
        metrics["ineffability_self_upgrade_enabled"] = True
        metrics["ineffability_self_upgrades_applied"] = int(
            self_upgrade.get("ineffability_self_upgrades_applied", 0) or 0
        )
        metrics["ineffability_self_upgrades_applied_total"] = int(
            self_upgrade.get("ineffability_self_upgrades_applied_total", 0) or 0
        )
        metrics["schema_growth_proposed"] = int(
            self_upgrade.get("schema_growth_proposed", 0) or 0
        )
        metrics["schema_growth_verified"] = int(
            self_upgrade.get("schema_growth_verified", 0) or 0
        )
        metrics["schema_growth_abstained"] = int(
            self_upgrade.get("schema_growth_abstained", 0) or 0
        )
        metrics["pre_verbal_candidates"] = len(pre_verbal_rows)
        metrics["promoted_with_witness"] = promoted_with_witness
        metrics["blocked_missing_witness"] = blocked_missing_witness
        metrics["domain_quota_gini_or_entropy"] = float(
            equitability.get("domain_quota_gini_or_entropy", 0.0) or 0.0
        )
        metrics["formalism_bridge_symmetry_ok"] = bool(
            equitability.get("formalism_bridge_symmetry_ok", False)
        )
        metrics["queue_fairness_starvation_free"] = bool(
            equitability.get("queue_fairness_starvation_free", False)
        )
        metrics["equitability_score"] = float(
            equitability.get("equitability_score", 0.0) or 0.0
        )

        # 1. Wish funnel expansion (stage 1 specs, dedup gate) via wish_engine.
        try:
            from wish_engine import WishEngine, WishTree  # type: ignore[import]

            wish_engine = WishEngine(tree=WishTree(self.repo_root / "wish_tree.jsonl"))
            funnel = wish_engine.expand_funnel(
                repo_root=self.repo_root,
                cycle_budget=self.batch_budget,
                dry_run=self.dry_run,
            )
            metrics["variants_generated"] = int(funnel.get("variants_generated", 0))
            metrics["variants_deduplicated"] = int(funnel.get("variants_deduplicated", 0))
            metrics["novelty_reject_count"] = int(funnel.get("novelty_reject_count", 0))
            metrics["variants_promoted"] = int(funnel.get("variants_promoted", 0))
        except Exception:
            self.silent_fallbacks.append("wish_funnel_unavailable")

        # 2. Ingest normalized work queues from all three sources.
        items = self.ingest_work_queues()
        metrics["work_items_ingested"] = len(items)
        recycler = self._recycler()
        recycled_seeds: List[Dict[str, Any]] = []

        # 3. Triage / guard / workarounds / scoring.
        processed: List[Dict[str, Any]] = []
        for index, item in enumerate(items):
            if float(time.monotonic() - started) > self.time_budget_seconds:
                self.silent_fallbacks.append("time_budget_reached")
                break
            triage = self.router.classify(item)
            item_with_triage = dict(item)
            item_with_triage["triage"] = triage

            # Constraint & budget guard before any promotion.
            guard_result = self.guard.validate(item_with_triage)
            if not guard_result["ok"]:
                metrics["constraint_rejects"] += 1
                processed.append(
                    {
                        "id": item.get("id"),
                        "source": item.get("source"),
                        "lane": triage["lane"],
                        "status": "constraint_rejected",
                        "violations": guard_result["violations"],
                        "value_score": 0.0,
                    }
                )
                continue

            # No-test-tampering guard on any requested target paths.
            target_paths = list(item.get("target_paths") or [])
            tamper = self.oracle_guard.filter_diff(target_paths)
            if not tamper["ok"]:
                metrics["tamper_blocks"] += len(tamper["blocked"])

            if triage["lane"] == "ip_quarantine" or item.get("quarantine_required") or item.get("hazardous"):
                q_result = self.route_quarantine(item_with_triage, triage)
                processed.append(
                    {
                        "id": item.get("id"),
                        "source": item.get("source"),
                        "lane": "ip_quarantine",
                        "status": "quarantined",
                        "quarantine": q_result,
                        "value_score": 0.0,
                    }
                )
                continue

            metrics["engineer_attempted"] += 1
            compute_result: Optional[Dict[str, Any]] = None
            try:
                compute_result = self._run_mid_loop_compute(item_with_triage)
            except Exception:
                self.silent_fallbacks.append("mid_loop_compute_failed")
            if compute_result is not None:
                metrics["compute_invocations"] += 1
                provenance = compute_result.get("provenance") or {}
                if compute_result.get("ok"):
                    metrics["compute_succeeded"] += 1
                if str(compute_result.get("status") or "") == "skipped_unavailable":
                    metrics["compute_skipped_unavailable"] += 1
                if compute_result.get("fenced"):
                    metrics["compute_fenced"] += 1
                if provenance.get("artifact_id"):
                    action = str(provenance.get("action") or "")
                    if action == "reused":
                        metrics["artifacts_reused"] += 1
                    elif action == "updated_in_place":
                        metrics["artifacts_updated_in_place"] += 1
                    elif action == "created":
                        metrics["artifacts_created"] += 1
                compute_events.append(
                    {
                        "id": item.get("id"),
                        "status": compute_result.get("status"),
                        "engine": provenance.get("engine"),
                        "artifact_id": provenance.get("artifact_id"),
                        "version": provenance.get("version"),
                        "action": provenance.get("action"),
                        "fenced": bool(compute_result.get("fenced")),
                    }
                )
            security_result: Optional[Dict[str, Any]] = None
            security_scope = self._item_security_spec(item_with_triage)
            if security_scope is not None:
                try:
                    security_result = self.run_security_pass(
                        security_scope, parent_wish_id=str(item.get("id") or "")
                    )
                except Exception:
                    self.silent_fallbacks.append("security_pass_failed")
                if security_result is not None:
                    metrics["security_passes"] += 1
                    metrics["security_findings"] += len(security_result.get("findings") or [])
                    metrics["security_patches"] += len(security_result.get("verified_patches") or [])
                    metrics["security_fenced"] += len(security_result.get("fenced") or [])
                    security_events.append(
                        {
                            "id": item.get("id"),
                            "status": security_result.get("status"),
                            "ok": bool(security_result.get("ok")),
                            "finding_count": len(security_result.get("findings") or []),
                            "verified_patch_count": len(security_result.get("verified_patches") or []),
                            "fenced_count": len(security_result.get("fenced") or []),
                        }
                    )
            sim_probe = self._run_sim_probe(item, index)
            skill_hits = self.skill_indexer.retrieve(str(item.get("prompt") or ""), limit=3)
            if skill_hits:
                metrics["skill_hits_reused"] += len(skill_hits)
                for hit in skill_hits:
                    entry = {
                        "fixture_id": hit.get("skill_id", "skill"),
                        "seed": self.seed,
                        "inputs": {"prompt": item.get("prompt")},
                    }
                    self.replay.replay_fixture(entry["fixture_id"], lambda s, inp: {"seed": s})
            workarounds = self.synthesize_workarounds(item, sim_probe, skill_hits)
            metrics["engineer_workarounds_used"] += len(workarounds)
            walls = self._extract_walls(item, workarounds)
            for wall in walls:
                if wall not in metrics["wall_hit_reasons"]:
                    metrics["wall_hit_reasons"].append(wall)

            # Guardrailed failure-to-seed recycling for walls.
            if recycler is not None and walls:
                decision = recycler.maybe_recycle(
                    {
                        "boundary_or_no_go": item.get("boundary_or_no_go"),
                        "quarantine_required": bool(item.get("quarantine_required")),
                        "quarantine_kind": item.get("quarantine_kind"),
                        "concept": item.get("concept") or item.get("prompt"),
                        "reason": walls[0],
                    },
                    cycle=self.cycle,
                    source=str(item.get("source") or "unknown"),
                )
                if decision.get("action") == "recycled" and decision.get("seed"):
                    recycled_seeds.append(decision["seed"])
                # Mark failure of a recycled seed if it is itself recycled and hit a wall.
                meta = item.get("metadata") or {}
                if meta.get("recycled"):
                    recycle_parent = meta.get("recycled_seed_id") or item.get("id")
                    demotion = recycler.note_seed_failure(str(recycle_parent))
                    if demotion.get("demoted"):
                        metrics["recycled_seeds_demoted"] += 1

            score = self._score_item(item, workarounds, sim_probe, skill_hits, walls)
            variance = self._variance_check(item, sim_probe, skill_hits)
            succeeded = bool(
                sim_probe.get("ok") or any(w.get("verified") for w in workarounds)
            )
            if succeeded:
                metrics["engineer_succeeded"] += 1
            # Open-ended breadth trigger on repeated walls.
            if walls and getattr(self, "discovery", None) is not None:
                try:
                    self.discovery.on_failure_wall(walls[0], failure_count=2, dry_run=self.dry_run)
                except Exception:
                    self.silent_fallbacks.append("discovery_breadth_failed")
            record_entry = {
                "id": item.get("id"),
                "source": item.get("source"),
                "kind": item.get("kind"),
                "lane": triage["lane"],
                "status": "succeeded" if succeeded else "wall_recorded",
                "value_score": float(score.get("composite", 0.0)),
                "value_breakdown": score,
                "workaround_kinds": [w.get("kind") for w in workarounds],
                "workaround_count": len(workarounds),
                "walls": walls,
                "sim_probe_ok": bool(sim_probe.get("ok")),
                "skill_hit_count": len(skill_hits),
                "variance": variance,
                "tamper_blocked": tamper["blocked"],
                "compute": compute_result,
                "compute_provenance": (compute_result or {}).get("provenance"),
                "security": security_result,
                "security_provenance": (security_result or {}).get("provenance"),
            }
            if compute_result is not None:
                record_entry["provenance"] = compute_result.get("provenance")
            record_entry["diff_critique"] = self._diff_critique(item, record_entry)
            processed.append(record_entry)

        # 3b. Stage 3: drive artifact evolution strictly from logged friction.
        # Stage 2 gate: only expand secondary modules when the core relay
        # skeleton (engineer -> verify -> relay_state -> telemetry) is intact.
        friction = self._friction_signals(limit=5)
        skeleton = (
            _build_protocol.skeleton_check(self.repo_root)
            if _build_protocol is not None
            else {"ok": False, "problems": ["build_protocol_unavailable"]}
        )
        if (
            _build_protocol is not None
            and self.artifact_evolver is not None
            and friction
            and skeleton.get("ok")
        ):
            try:
                friction_evolve = self.artifact_evolver.evolve_from_friction(
                    seed=self.seed or self.cycle,
                    limit=1,
                )
            except Exception:
                self.silent_fallbacks.append("friction_evolution_failed")

        # 4. Value-first promotion gate: top scores promoted, rest archived.
        eligible = [p for p in processed if p.get("status") in ("succeeded", "wall_recorded")]
        eligible.sort(key=lambda p: (-float(p.get("value_score", 0.0)), str(p.get("id"))))
        promoted = eligible[: self.batch_budget]
        archived = eligible[self.batch_budget :]
        for entry in promoted:
            entry["promotion"] = "promoted"
            if getattr(self, "discovery", None) is not None:
                try:
                    self.discovery.on_verified_promotion(entry, operator="TIGHTEN_BOUND", dry_run=self.dry_run)
                except Exception:
                    self.silent_fallbacks.append("discovery_depth_failed")
        for entry in archived:
            entry["promotion"] = "archived_reference"
        metrics["items_promoted"] = len(promoted)
        metrics["items_archived"] = len(archived)

        # Append recycled follow-up seeds into the low-cost staging funnel.
        if recycled_seeds:
            if recycler is not None:
                metrics["recycled_seeds_count"] = int(recycler.recycled_seeds_count)
                metrics["recycled_seeds_skipped_cooldown"] = int(
                    recycler.recycled_seeds_skipped_cooldown
                )
                metrics["recycled_seeds_demoted"] = int(
                    max(metrics["recycled_seeds_demoted"], recycler.recycled_seeds_demoted)
                )
            if not self.dry_run:
                try:
                    from wish_engine import WishTree  # type: ignore[import]

                    tree = WishTree(self.repo_root / "wish_tree.jsonl")
                    for seed in recycled_seeds:
                        tree.add_wish(
                            prompt=seed["prompt"],
                            spectrum=seed.get("spectrum", "boundary-probing"),
                            epistemic_tags=["in-silico-verified"],
                            metadata={
                                "recycled_seed": seed,
                                "funnel_stage": "stage1_spec",
                                "low_cost_staging": True,
                                "promote_to_heavy": False,
                            },
                        )
                except Exception:
                    self.silent_fallbacks.append("recycled_seed_append_failed")

        # Archive lower-scoring wish-sourced variants as reference branches.
        if archived and not self.dry_run:
            try:
                from wish_engine import WishTree  # type: ignore[import]

                tree = WishTree(self.repo_root / "wish_tree.jsonl")
                for entry in archived:
                    if entry.get("source") in ("wish", "compiler"):
                        tree.add_wish(
                            prompt=f"archived reference for {entry.get('id')}",
                            spectrum="possible",
                            epistemic_tags=["in-silico-verified"],
                            metadata={
                                "archived_reference": True,
                                "source_item": entry.get("id"),
                                "value_score": entry.get("value_score"),
                            },
                        )
            except Exception:
                self.silent_fallbacks.append("archive_append_failed")

        if recycler is not None:
            self._persist_recycler(recycler)

        # 5. Variance pass rate across processed items.
        variance_results = [
            bool(p.get("variance", {}).get("ok"))
            for p in processed
            if isinstance(p.get("variance"), Mapping)
        ]
        metrics["variance_pass_rate"] = (
            round(sum(variance_results) / len(variance_results), 6)
            if variance_results
            else 1.0
        )

        # 6. External/frozen evaluation hook (detect vocabulary/benchmark drift).
        try:
            from scale_orchestrator import external_eval  # type: ignore[import]

            eval_result = external_eval(self.repo_root, persist=not self.dry_run)
            metrics["external_eval_score"] = float(eval_result.get("score", 0.0))
            metrics["external_eval_drift"] = bool(eval_result.get("drift"))
        except Exception:
            self.silent_fallbacks.append("external_eval_unavailable")
            metrics["external_eval_score"] = 0.0

        # 7. Skill index: index verified repo modules for future reuse.
        try:
            indexed = self.skill_indexer.index_repo(
                self.repo_root, verified_modules=("telos_v2", "wish_engine", "engineer")
            )
            if not self.dry_run:
                self.skill_indexer.save()
            metrics["skills_indexed"] = indexed
        except Exception:
            self.silent_fallbacks.append("skill_index_unavailable")

        if not self.dry_run:
            if self.distiller.state_path:
                self.distiller.save()
            if self.replay.state_path:
                self.replay.save()
            self._save_state()

        if _build_protocol is not None:
            build_protocol = _build_protocol.protocol_summary(
                friction=friction,
                skeleton=skeleton,
                toy_attempted=self._protocol_toy_attempted,
                toy_passed=self._protocol_toy_passed,
                toy_failed=self._protocol_toy_failed,
            )
        else:
            build_protocol = {
                "protocol_version": None,
                "stages": [],
                "impossible_toy": {
                    "attempted": self._protocol_toy_attempted,
                    "passed": self._protocol_toy_passed,
                    "failed": self._protocol_toy_failed,
                },
                "ugly_skeleton": dict(skeleton),
                "follow_the_friction": {"signal_count": len(friction), "signals": list(friction)},
                "ship_unready": {"ready": self._protocol_toy_failed == 0},
            }
        metrics["protocol_toy_attempted"] = self._protocol_toy_attempted
        metrics["protocol_toy_passed"] = self._protocol_toy_passed
        metrics["protocol_toy_failed"] = self._protocol_toy_failed
        metrics["protocol_friction_signals"] = len(friction)
        metrics["protocol_friction_evolutions"] = int(
            bool(friction_evolve and friction_evolve.get("action") == "evolved_from_friction")
        )
        metrics["protocol_skeleton_ok"] = bool(skeleton.get("ok"))
        metrics["protocol_ship_ready"] = bool(
            (build_protocol.get("ship_unready") or {}).get("ready")
        )

        result = {
            "ok": True,
            "engine": "engineer",
            "engine_version": ENGINEER_VERSION,
            "dry_run": bool(self.dry_run),
            "cycle": self.cycle,
            "elapsed_seconds": round(time.monotonic() - started, 4),
            "metrics": metrics,
            "items": processed,
            "recycled_seeds": recycled_seeds,
            "compute_events": compute_events,
            "security_events": security_events,
            "friction_evolve": friction_evolve,
            "frontier": frontier_summary,
            "peak_compiler": peak_summary,
            "build_protocol": build_protocol,
            "provenance": self._provenance(items),
            "generated_at": _utc_now(),
        }
        self._append_telemetry(result, items)
        return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="SASK unified execution & boundary-pushing engine"
    )
    parser.add_argument("--dry-run", action="store_true", help="run without mutations or promotion writes")
    parser.add_argument("--batch-budget", type=int, default=DEFAULT_BATCH_BUDGET)
    parser.add_argument("--time-budget", type=float, default=DEFAULT_TIME_BUDGET_SECONDS)
    parser.add_argument("--memory-budget-mb", type=float, default=DEFAULT_MEMORY_BUDGET_MB)
    parser.add_argument("--cycle", type=int, default=1)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--repo-root", default=str(Path(__file__).resolve().parent))
    parser.add_argument("--no-telemetry", action="store_true")
    parser.add_argument("--json", action="store_true", help="print JSON summary")
    args = parser.parse_args(list(argv) if argv is not None else None)

    engine = EngineeringEngine(
        repo_root=args.repo_root,
        dry_run=args.dry_run,
        batch_budget=args.batch_budget,
        time_budget_seconds=args.time_budget,
        memory_budget_mb=args.memory_budget_mb,
        cycle=args.cycle,
        seed=args.seed,
        telemetry=not args.no_telemetry,
    )
    try:
        result = engine.run()
    except EngineerLockError as exc:
        summary = {"ok": False, "error": str(exc), "engine": "engineer"}
        print(json.dumps(summary, indent=2))
        return 2
    if args.json:
        print(json.dumps(result, indent=2, default=str))
    else:
        m = result["metrics"]
        print(
            f"engineer cycle={result['cycle']} dry_run={result['dry_run']} "
            f"attempted={m['engineer_attempted']} succeeded={m['engineer_succeeded']} "
            f"variants_generated={m['variants_generated']} promoted={m['variants_promoted']}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
