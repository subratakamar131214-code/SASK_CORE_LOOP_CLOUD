"""Unified compute registry: discovery, capability routing, degradation."""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .base import (
    ComputeEngine,
    ComputeResult,
    FAMILIES,
    FENCED_STATUSES,
    STATUS_FAIL,
    STATUS_SKIPPED,
    STATUS_SUCCESS,
    STATUS_TIMEOUT,
    canonical_digest,
    sanitize_env,
    stable_seed,
)
from .symbolic_engine import SymbolicEngine
from .numeric_engine import NumericEngine
from .constraint_engine import ConstraintEngine
from .optimization_engine import OptimizationEngine
from .formal_model_engine import FormalModelEngine
from engines.synthesis.contracts import validate_spec

__all__ = [
    "ComputeRegistry",
    "EngineCollection",
    "CatalogList",
    "default_engines",
    "compute_registry",
]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def default_engines() -> List[ComputeEngine]:
    return [
        SymbolicEngine(),
        NumericEngine(),
        ConstraintEngine(),
        OptimizationEngine(),
        FormalModelEngine(),
    ]


class EngineCollection(list):
    """List of engines that also supports lookup by name or family."""

    def _match(self, key: str) -> Optional[ComputeEngine]:
        target = str(key).lower()
        for engine in self:
            if engine.name.lower() == target or engine.family.lower() == target:
                return engine
        return None

    def __contains__(self, item: Any) -> bool:
        if isinstance(item, str):
            return self._match(item) is not None
        return super().__contains__(item)

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str):
            engine = self._match(key)
            if engine is None:
                raise KeyError(key)
            return engine
        return super().__getitem__(key)

    def get(self, key: str, default: Any = None) -> Any:
        engine = self._match(str(key))
        return engine if engine is not None else default

    def keys(self) -> List[str]:
        return [engine.name for engine in self]

    def values(self) -> List[ComputeEngine]:
        return list(self)

    def items(self) -> List[Tuple[str, ComputeEngine]]:
        return [(engine.name, engine) for engine in self]


class CatalogList(list):
    """List of catalog entries that also supports lookup by name/family."""

    def _match(self, key: str) -> Optional[Dict[str, Any]]:
        target = str(key).lower()
        for entry in self:
            if str(entry.get("name", "")).lower() == target or str(entry.get("family", "")).lower() == target:
                return entry
        return None

    def __contains__(self, item: Any) -> bool:
        if isinstance(item, str):
            return self._match(item) is not None
        return super().__contains__(item)

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str):
            entry = self._match(key)
            if entry is None:
                raise KeyError(key)
            return entry
        return super().__getitem__(key)

    def get(self, key: str, default: Any = None) -> Any:
        entry = self._match(str(key))
        return entry if entry is not None else default

    def keys(self) -> List[str]:
        return [str(entry.get("name")) for entry in self]

    def by_family(self) -> Dict[str, List[Dict[str, Any]]]:
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for entry in self:
            grouped.setdefault(str(entry.get("family")), []).append(entry)
        return grouped


_TOKEN_SPLIT = re.compile(r"[^a-z0-9_]+")
_STOP_WORDS = frozenset(
    {"the", "a", "an", "and", "or", "to", "of", "for", "with", "on", "in", "by", "from", "this", "that", "is", "be", "as", "at", "it"}
)


def _tokens(text: Any) -> List[str]:
    return [t for t in _TOKEN_SPLIT.split(str(text).lower()) if t and t not in _STOP_WORDS]


def _flatten_text(value: Any, depth: int = 0) -> str:
    if depth > 3:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        return " ".join(f"{k} {_flatten_text(v, depth + 1)}" for k, v in value.items())
    if isinstance(value, (list, tuple, set)):
        return " ".join(_flatten_text(v, depth + 1) for v in value)
    return ""


class ComputeRegistry:
    """Discovers available engines and routes specs by capability."""

    def __init__(
        self,
        *,
        repo_root: Optional[Path | str] = None,
        evolver: Any = None,
        provisioner: Any = None,
        fence_ledger: Any = None,
        telemetry_path: Optional[Path | str] = None,
        telemetry: bool = True,
        dry_run: bool = False,
        enable_synthesis: bool = True,
        extra_engines: Optional[Iterable[ComputeEngine]] = None,
    ) -> None:
        self.repo_root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[2]
        self.evolver = evolver
        self.provisioner = provisioner
        self.fence_ledger = fence_ledger
        self.telemetry_path = (
            Path(telemetry_path) if telemetry_path is not None
            else self.repo_root / "cycle_telemetry.jsonl"
        )
        self.telemetry_enabled = bool(telemetry)
        self.dry_run = bool(dry_run)
        self.enable_synthesis = bool(enable_synthesis)
        self._engines: Dict[str, ComputeEngine] = {}
        self._order: List[str] = []
        for engine in default_engines():
            self.register(engine)
        for engine in extra_engines or []:
            self.register(engine)

    # ------------------------------------------------------------------
    # Registration & discovery
    # ------------------------------------------------------------------

    def register(self, engine: ComputeEngine) -> None:
        name = str(getattr(engine, "name", "") or type(engine).__name__)
        self._engines[name] = engine
        if name not in self._order:
            self._order.append(name)

    def unregister(self, name: str) -> bool:
        if name in self._engines:
            del self._engines[name]
            if name in self._order:
                self._order.remove(name)
            return True
        return False

    def _ordered_engines(self) -> List[ComputeEngine]:
        return [self._engines[name] for name in self._order if name in self._engines]

    def discover(self) -> EngineCollection:
        """Return all registered engines (probe availability on each)."""
        return EngineCollection(self._ordered_engines())

    def engines(self) -> EngineCollection:
        return self.discover()

    def list_engines(self) -> List[str]:
        return list(self._order)

    def available_engines(self) -> EngineCollection:
        return EngineCollection([engine for engine in self._ordered_engines() if engine.is_available()])

    def unavailable_engines(self) -> EngineCollection:
        return EngineCollection([engine for engine in self._ordered_engines() if not engine.is_available()])

    def get(self, name_or_family: str) -> Optional[ComputeEngine]:
        target = str(name_or_family).lower()
        for engine in self._ordered_engines():
            if engine.name.lower() == target or engine.family.lower() == target:
                return engine
        return None

    def catalog(self) -> CatalogList:
        return CatalogList([engine.describe() for engine in self._ordered_engines()])

    def capability_catalog(self) -> CatalogList:
        return self.catalog()

    def catalog_map(self) -> Dict[str, Dict[str, Any]]:
        return {entry["name"]: entry for entry in self.catalog()}

    def status(self) -> Dict[str, Any]:
        available = []
        unavailable = []
        for entry in self.catalog():
            if entry.get("available"):
                available.append(entry)
            else:
                unavailable.append(entry)
        gated_queue: List[Dict[str, Any]] = []
        for entry in unavailable:
            for package in entry.get("required_packages") or []:
                route = self._route_dependency(package)
                if route and route.get("tier") != "auto_python":
                    gated_queue.append(route)
        return {
            "available": available,
            "unavailable": unavailable,
            "available_names": [e["name"] for e in available],
            "unavailable_names": [e["name"] for e in unavailable],
            "catalog": list(self.catalog()),
            "gated_system_queue": gated_queue,
        }

    # ------------------------------------------------------------------
    # Capability routing
    # ------------------------------------------------------------------

    def route(
        self,
        spec_or_text: Mapping[str, Any] | str,
        *,
        engine: Optional[str] = None,
        family: Optional[str] = None,
    ) -> EngineCollection:
        text = spec_or_text if isinstance(spec_or_text, str) else _flatten_text(spec_or_text)
        spec = spec_or_text if isinstance(spec_or_text, Mapping) else {}
        spec_tokens = set(_tokens(text))
        explicit_engine = (engine or (spec.get("engine") if isinstance(spec, Mapping) else None) or spec.get("preferred_engine") if isinstance(spec, Mapping) else None)
        explicit_engine = str(explicit_engine).lower() if explicit_engine else None
        explicit_family = str(family or (spec.get("family") or spec.get("compute_family") or "")).lower() or None

        if explicit_engine:
            matches = [
                eng for eng in self._ordered_engines()
                if eng.name.lower() == explicit_engine or eng.family.lower() == explicit_engine
            ]
            return EngineCollection(matches)
        if explicit_family:
            matches = [
                eng for eng in self._ordered_engines()
                if eng.family.lower() == explicit_family
            ]
            if matches:
                return EngineCollection(matches)
            return EngineCollection()

        # Structural signals (capability-based, not phrase allowlists).
        family_bonus: Dict[str, float] = {fam: 0.0 for fam in FAMILIES}
        if isinstance(spec, Mapping):
            if any(k in spec for k in ("constraints", "smtlib", "smt2", "assertions")):
                family_bonus["constraint"] += 20.0
            if any(k in spec for k in ("equations", "expression", "expr", "formula")):
                family_bonus["symbolic"] += 10.0
            if any(k in spec for k in ("objective", "A_ub", "A_eq", "b_ub", "b_eq", "linprog")):
                family_bonus["optimization"] += 20.0
            if any(k in spec for k in ("transitions", "initial_state", "states", "preconditions", "postconditions")):
                family_bonus["formal_model"] += 20.0
            if any(k in spec for k in ("values", "array", "matrix", "matmul")):
                family_bonus["numeric"] += 12.0
            if any(k in spec for k in ("source", "script", "artifact_kind", "synthesis_request")):
                family_bonus["custom_artifact"] += 8.0
            op = str(spec.get("operation") or spec.get("op") or "").lower()
            if op:
                op_family = {
                    "solve": "symbolic",
                    "simplify": "symbolic",
                    "derivative": "symbolic",
                    "integrate": "symbolic",
                    "factor": "symbolic",
                    "expand": "symbolic",
                    "sat": "constraint",
                    "unsat": "constraint",
                    "check_sat": "constraint",
                    "smt": "constraint",
                    "lp": "optimization",
                    "linear_program": "optimization",
                    "minimize": "optimization",
                    "maximize": "optimization",
                    "model_check": "formal_model",
                    "prove": "formal_model",
                    "tautology": "formal_model",
                    "mean": "numeric",
                    "sum": "numeric",
                    "std": "numeric",
                    "dot": "numeric",
                    "matmul": "numeric",
                    "solve_linear": "numeric",
                }.get(op)
                if op_family:
                    family_bonus[op_family] += 15.0
                if op in ("integrate", "integral", "quadrature") and "expression" in spec:
                    family_bonus["numeric"] += 12.0

        scored: List[Tuple[float, int, ComputeEngine]] = []
        for index, eng in enumerate(self._ordered_engines()):
            score = family_bonus.get(eng.family, 0.0)
            if explicit_engine and (eng.name.lower() == explicit_engine or eng.family.lower() == explicit_engine):
                score += 1000.0
            if explicit_family and eng.family.lower() == explicit_family:
                score += 500.0
            capability_tokens = set()
            for capability in eng.capabilities:
                capability_tokens.update(_tokens(capability))
            capability_tokens.update(_tokens(eng.name))
            capability_tokens.update(_tokens(eng.family))
            overlap = len(spec_tokens & capability_tokens)
            score += float(overlap) * 5.0
            scored.append((score, index, eng))
        if not scored:
            return EngineCollection()
        if all(score <= 0 for score, _, _ in scored):
            return EngineCollection([eng for _, _, eng in scored])
        scored.sort(key=lambda item: (-item[0], item[1]))
        return EngineCollection([eng for score, _, eng in scored if score > 0] or [eng for _, _, eng in scored])

    def select(self, spec_or_text: Mapping[str, Any] | str, **kwargs: Any) -> Optional[ComputeEngine]:
        candidates = self.route(spec_or_text, **kwargs)
        for engine in candidates:
            if engine.is_available():
                return engine
        return candidates[0] if candidates else None

    # ------------------------------------------------------------------
    # Dependency routing
    # ------------------------------------------------------------------

    def _route_dependency(self, package: str, *, attempt: bool = False) -> Optional[Dict[str, Any]]:
        if not package or self.provisioner is None:
            return None
        try:
            if hasattr(self.provisioner, "route_dependency"):
                return dict(
                    self.provisioner.route_dependency(
                        package,
                        source="compute_registry",
                        attempt=attempt,
                        dry_run=self.dry_run,
                    )
                )
            if hasattr(self.provisioner, "provision"):
                result = dict(self.provisioner.provision(package, dry_run=self.dry_run))
                result.setdefault("dependency", package)
                return result
        except Exception as exc:  # noqa: BLE001
            return {"dependency": package, "ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return None

    # ------------------------------------------------------------------
    # Telemetry & fencing
    # ------------------------------------------------------------------

    def _log_event(self, record_type: str, payload: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        event = {"record_type": record_type, "ts": _utc_now()}
        event.update(dict(payload or {}))
        if self.dry_run or not self.telemetry_enabled:
            return event
        try:
            self.telemetry_path.parent.mkdir(parents=True, exist_ok=True)
            with self.telemetry_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
        except OSError:
            return None
        return event

    def _maybe_fence(self, result: ComputeResult, spec: Mapping[str, Any]) -> None:
        ledger = self.fence_ledger
        if ledger is None or result.get("fenced"):
            return
        status = str(result.get("status") or "").lower()
        verdict = str(result.get("verdict") or "").lower()
        if status not in FENCED_STATUSES and verdict not in FENCED_STATUSES:
            return
        try:
            if hasattr(ledger, "record_compute_outcome"):
                entry = ledger.record_compute_outcome(
                    result,
                    source_module="engines/compute/registry.py",
                    spec=dict(spec),
                )
                if entry is not None:
                    result["fenced"] = True
                    result["fence_id"] = entry.get("fence_id") if isinstance(entry, Mapping) else None
                    result["fence_status"] = entry.get("status") if isinstance(entry, Mapping) else None
        except Exception:
            return

    # ------------------------------------------------------------------
    # Execution with clean degradation and synthesized fallback
    # ------------------------------------------------------------------

    def execute(
        self,
        spec: Mapping[str, Any] | str,
        timeout_s: float = 15.0,
        *,
        engine: Optional[str] = None,
        family: Optional[str] = None,
        allow_synthesis: Optional[bool] = None,
        evolver: Any = None,
        fence_ledger: Any = None,
        context: Optional[Mapping[str, Any]] = None,
    ) -> ComputeResult:
        if isinstance(spec, str):
            raw_spec: Dict[str, Any] = {"task": spec, "goal_signature": spec}
        else:
            raw_spec = dict(spec or {})
        seed = stable_seed(raw_spec)
        raw_spec.setdefault("seed", seed)
        # Pre-validate grammar/schema/ABI/types before any solver or verifier.
        contract_report = validate_spec(raw_spec)
        if not contract_report.get("ok", True):
            rejected = ComputeResult(
                ok=False,
                engine="contract_prevalidator",
                family=str(family or raw_spec.get("family") or ""),
                status=STATUS_FAIL,
                reason="contract_prevalidation_failed",
                inputs=raw_spec,
                outputs={"contract_violations": list(contract_report.get("violations") or [])},
                seed=seed,
                provenance={
                    "engine": "contract_prevalidator",
                    "family": str(family or raw_spec.get("family") or ""),
                    "artifact_id": None,
                    "version": None,
                    "action": "rejected",
                    "inputs": raw_spec,
                    "outputs": {"contract_violations": list(contract_report.get("violations") or [])},
                },
            )
            self._log_event(
                "spec_pruned",
                {
                    "reason": "contract_prevalidation_failed",
                    "violations": list(contract_report.get("violations") or []),
                    "inputs": raw_spec,
                    "deterministic": True,
                    "dry_run": self.dry_run,
                },
            )
            return rejected
        if context:
            raw_spec.setdefault("_context", dict(context))
        timeout_value = float(timeout_s)
        if raw_spec.get("timeout_s") is not None:
            try:
                timeout_value = min(timeout_value, max(0.05, float(raw_spec["timeout_s"])))
            except (TypeError, ValueError):
                pass
        previous_ledger = self.fence_ledger
        if fence_ledger is not None:
            self.fence_ledger = fence_ledger
        try:
            candidates = self.route(raw_spec, engine=engine, family=family)
            unavailable_attempts: List[Dict[str, Any]] = []
            for eng in candidates:
                if not eng.is_available():
                    attempt: Dict[str, Any] = {
                        "engine": eng.name,
                        "family": eng.family,
                        "status": STATUS_SKIPPED,
                        "reason": eng.availability_reason(),
                        "required_packages": list(eng.required_packages),
                    }
                    routes = []
                    for package in eng.required_packages:
                        route = self._route_dependency(package)
                        if route is not None:
                            routes.append(route)
                    if routes:
                        attempt["provisioning"] = routes
                    unavailable_attempts.append(attempt)
                    continue
                started = time.monotonic()
                try:
                    result = eng.execute(raw_spec, timeout_s=timeout_value)
                except Exception as exc:  # noqa: BLE001
                    result = eng.make_result(
                        ok=False,
                        status=STATUS_FAIL,
                        inputs=raw_spec,
                        seed=seed,
                        error=f"{type(exc).__name__}: {exc}",
                        reason="engine_exception",
                        duration_seconds=max(0.0, time.monotonic() - started),
                    )
                if not isinstance(result, ComputeResult):
                    result = ComputeResult(**dict(result))
                result["engine"] = result.get("engine") or eng.name
                result["family"] = result.get("family") or eng.family
                result["duration_seconds"] = float(
                    result.get("duration_seconds") or max(0.0, time.monotonic() - started)
                )
                result["inputs"] = raw_spec
                result["seed"] = result.get("seed", seed)
                result["provenance"] = {
                    "engine": eng.name,
                    "family": eng.family,
                    "artifact_id": None,
                    "version": None,
                    "action": "reused",
                    "inputs": raw_spec,
                    "outputs": dict(result.get("outputs") or {}),
                }
                if unavailable_attempts:
                    result["degraded_from"] = list(unavailable_attempts)
                self._maybe_fence(result, raw_spec)
                self._log_event(
                    "compute_execution",
                    {
                        "engine": result.get("engine"),
                        "family": result.get("family"),
                        "status": result.get("status"),
                        "ok": bool(result.get("ok")),
                        "inputs": raw_spec,
                        "outputs": dict(result.get("outputs") or {}),
                        "seed": result.get("seed"),
                        "deterministic": True,
                        "fenced": bool(result.get("fenced")),
                        "fence_id": result.get("fence_id"),
                        "dry_run": self.dry_run,
                        "provenance": result.get("provenance"),
                    },
                )
                return result

            # No engine was available: try synthesized fallback.
            synth_enabled = self.enable_synthesis if allow_synthesis is None else bool(allow_synthesis)
            target_evolver = evolver if evolver is not None else self.evolver
            if synth_enabled and target_evolver is not None and hasattr(target_evolver, "evolve"):
                synthesized = self._synthesize_fallback(
                    target_evolver, raw_spec, unavailable_attempts, timeout_value, seed
                )
                if synthesized is not None:
                    return synthesized

            missing_packages: List[str] = []
            for attempt in unavailable_attempts:
                for package in attempt.get("required_packages") or []:
                    if package not in missing_packages:
                        missing_packages.append(package)
            result = ComputeResult(
                ok=False,
                engine=(engine or "registry"),
                family=(family or ""),
                status=STATUS_SKIPPED,
                unavailable=True,
                reason="no_available_engine",
                inputs=raw_spec,
                outputs={
                    "unavailable_engines": unavailable_attempts,
                    "missing_packages": missing_packages,
                },
                seed=seed,
                provenance={
                    "engine": engine or "registry",
                    "family": family or "",
                    "artifact_id": None,
                    "version": None,
                    "action": "reused",
                    "inputs": raw_spec,
                    "outputs": {"unavailable_engines": unavailable_attempts},
                },
            )
            self._log_event(
                "compute_execution",
                {
                    "engine": result.get("engine"),
                    "family": result.get("family"),
                    "status": STATUS_SKIPPED,
                    "ok": False,
                    "inputs": raw_spec,
                    "outputs": dict(result.get("outputs") or {}),
                    "seed": seed,
                    "deterministic": True,
                    "dry_run": self.dry_run,
                    "provenance": result.get("provenance"),
                },
            )
            return result
        finally:
            self.fence_ledger = previous_ledger

    run = execute
    compute = execute
    solve = execute

    def _synthesize_fallback(
        self,
        evolver: Any,
        spec: Dict[str, Any],
        unavailable_attempts: Sequence[Mapping[str, Any]],
        timeout_s: float,
        seed: int,
    ) -> Optional[ComputeResult]:
        family_hint = str(spec.get("family") or spec.get("compute_family") or "").lower()
        kind = str(spec.get("artifact_kind") or spec.get("kind") or "").lower()
        if kind not in ("calculator", "verifier", "deterministic_software", "script", "formal_model", "custom_artifact"):
            if any(k in spec for k in ("transitions", "states", "initial", "initial_state", "preconditions", "postconditions")):
                kind = "formal_model"
            elif spec.get("verifier") or str(spec.get("operation") or spec.get("op") or "").lower().endswith("verify"):
                kind = "verifier"
            elif str(spec.get("operation") or spec.get("op") or "").lower() in ("script",):
                kind = "script"
            elif family_hint in ("formal_model",):
                kind = "formal_model"
            elif spec.get("source") and "def " in str(spec.get("source")):
                kind = "deterministic_software"
            else:
                kind = "calculator"
        domain = spec.get("domain") or (unavailable_attempts[0]["family"] if unavailable_attempts else None) or "compute"
        goal_signature = spec.get("goal_signature") or spec.get("goal") or spec.get("task") or spec.get("name")
        if not goal_signature:
            goal_signature = canonical_digest(
                {k: spec.get(k) for k in ("expression", "constraints", "objective", "operation", "op") if k in spec}
            )
        invariants = spec.get("invariant_contract", spec.get("invariants", spec.get("constraints", [])))
        synth_spec = dict(spec)
        try:
            evolution = evolver.evolve(
                domain=domain,
                goal_signature=goal_signature,
                invariant_contract=invariants,
                kind=kind,
                spec=synth_spec,
                parameters=spec.get("parameters"),
                seed=seed,
            )
        except Exception as exc:  # noqa: BLE001
            evolution = {"ok": False, "status": "fail", "error": f"{type(exc).__name__}: {exc}", "action": "failed"}
        if not evolution.get("ok"):
            self._log_event(
                "compute_synthesis_failed",
                {
                    "domain": domain,
                    "kind": kind,
                    "goal_signature": str(goal_signature),
                    "error": evolution.get("error") or evolution.get("reason"),
                    "dry_run": self.dry_run,
                },
            )
            return None
        artifact_id = evolution.get("artifact_id")
        action = evolution.get("action")
        version = evolution.get("version")
        outputs: Dict[str, Any] = {"evolution": dict(evolution.get("outputs") or {})}
        inputs_payload = spec.get("inputs")
        if inputs_payload is None:
            inputs_payload = {
                k: spec[k]
                for k in ("variables", "values", "state", "defaults", "parameters")
                if k in spec
            }
        if not isinstance(inputs_payload, Mapping):
            inputs_payload = {}
        value: Any = None
        execution: Optional[Dict[str, Any]] = None
        if hasattr(evolver, "execute") and artifact_id and not self.dry_run:
            try:
                execution = evolver.execute(artifact_id, dict(inputs_payload))
            except Exception as exc:  # noqa: BLE001
                execution = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            if execution and execution.get("ok"):
                value = execution.get("value")
                outputs["result"] = value
                outputs["entrypoint"] = (execution.get("outputs") or {}).get("entrypoint")
            else:
                outputs["execution_error"] = (execution or {}).get("error") or (execution or {}).get("reason")
        provenance = {
            "engine": "artifact_evolver",
            "family": evolution.get("family"),
            "kind": kind,
            "artifact_id": artifact_id,
            "version": version,
            "action": action,
            "domain": evolution.get("domain"),
            "goal_signature": evolution.get("goal_signature"),
            "invariant_contract": evolution.get("invariant_contract"),
            "inputs": inputs_payload if inputs_payload else dict(spec),
            "outputs": outputs,
            "evolution": {
                "action": action,
                "path": evolution.get("path"),
                "source_path": evolution.get("source_path"),
                "entrypoint": evolution.get("entrypoint"),
                "validation_notes": (evolution.get("outputs") or {}).get("validation_notes"),
            },
        }
        result = ComputeResult(
            ok=True,
            engine="artifact_evolver",
            family=str(evolution.get("family") or "custom_artifact"),
            status=STATUS_SUCCESS,
            synthesized=True,
            unavailable=False,
            inputs=dict(spec),
            outputs=outputs,
            value=value,
            seed=seed,
            artifact_id=artifact_id,
            version=version,
            action=action,
            provenance=provenance,
            trace=[{"step": "synthesize_fallback", "artifact_id": artifact_id, "action": action}],
        )
        if unavailable_attempts:
            result["degraded_from"] = list(unavailable_attempts)
        self._log_event(
            "compute_execution",
            {
                "engine": "artifact_evolver",
                "family": result.get("family"),
                "status": STATUS_SUCCESS,
                "ok": True,
                "synthesized": True,
                "artifact_id": artifact_id,
                "version": version,
                "action": action,
                "inputs": dict(spec),
                "outputs": outputs,
                "seed": seed,
                "deterministic": True,
                "dry_run": self.dry_run,
                "provenance": provenance,
            },
        )
        return result


def compute_registry(**kwargs: Any) -> ComputeRegistry:
    return ComputeRegistry(**kwargs)
