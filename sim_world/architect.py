"""Deterministic, software-only simulated-world engine for SASK v2.0.

The architect lets the kernel author, drive, inspect, pause, snapshot, and
restore a virtual world entirely in memory. Nothing here claims to alter or
predict physical reality: every rule, variable, assertion, and trace produced by
this module is permanently labeled ``[SIM-RULE]``. Attempts to relabel a virtual
control as ``[REAL-PHYSICS]`` or ``[FORMAL-MATH]`` are rejected, so downstream
consumers (``telos_v2.py``, ``mutate.py``, telemetry) can distinguish simulated
laws from physics or mathematics without inference.

Determinism contract
--------------------
Identical ``seed`` + variable definitions + rule order + inputs produce byte
identical trajectories. Rule ordering is ``(-priority, insertion index)``; rules
receive the world's seeded ``random.Random`` instance; and every snapshot stores
the RNG state so ``restore()`` resumes the exact same future.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import random
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

SIM_RULE = "[SIM-RULE]"
REAL_PHYSICS = "[REAL-PHYSICS]"
FORMAL_MATH = "[FORMAL-MATH]"
PROVENANCE_LABELS = frozenset({SIM_RULE, REAL_PHYSICS, FORMAL_MATH})

VALID_KINDS = frozenset({"float", "int", "bool", "str", "any"})
_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")


class SimError(RuntimeError):
    """Raised for invalid world configuration or illegal operations."""


class SimRuleError(SimError):
    """Raised inside a rule when it returns an unusable update."""


@dataclass
class SimVariable:
    name: str
    kind: str
    value: Any
    description: str = ""
    provenance: str = SIM_RULE

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "value": copy.deepcopy(self.value),
            "description": self.description,
            "provenance": SIM_RULE,
        }


@dataclass
class SimRule:
    name: str
    fn: Callable[[Dict[str, Any], "SimContext"], Any]
    priority: int
    description: str
    provenance: str = SIM_RULE
    order: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "priority": self.priority,
            "description": self.description,
            "provenance": SIM_RULE,
        }


@dataclass
class SimAssertion:
    name: str
    predicate: Callable[[Mapping[str, Any]], Any]
    description: str
    provenance: str = SIM_RULE

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "provenance": SIM_RULE,
        }


@dataclass
class SimContext:
    """Read-only step context passed to every rule."""

    name: str
    dt: float
    t: float
    step: int
    rng: random.Random
    provenance: str = SIM_RULE

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "dt": self.dt,
            "t": self.t,
            "step": self.step,
            "provenance": SIM_RULE,
        }


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


class SimWorld:
    """Seeded deterministic world with inspectable state and reversible time."""

    def __init__(
        self,
        seed: int = 0,
        name: str = "sim",
        max_trace: int = 256,
        variables: Optional[Mapping[str, Any]] = None,
    ) -> None:
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise SimError("seed must be an integer")
        self.seed = int(seed)
        self.name = str(name or "sim")
        self.max_trace = max(16, int(max_trace))
        self._rng = random.Random(self.seed)
        self._variables: Dict[str, SimVariable] = {}
        self._rules: List[SimRule] = []
        self._assertions: Dict[str, SimAssertion] = {}
        self._order = 0
        self._snapshots: Dict[str, Dict[str, Any]] = {}
        self._snap_counter = 0
        self._t = 0.0
        self._step = 0
        self._paused = False
        self._trace: List[Dict[str, Any]] = []
        self._failures: List[Dict[str, Any]] = []
        self._events: List[Dict[str, Any]] = []
        self._initial: Dict[str, Any] = {}
        for key, value in (variables or {}).items():
            self.define_variable(key, value)
        self._initial = self.state_values()
        self._initial_rng_state = self._rng.getstate()

    # ------------------------------------------------------------------
    # Variables
    # ------------------------------------------------------------------

    def _coerce(self, value: Any, kind: str) -> Any:
        if kind == "float":
            if isinstance(value, bool):
                raise SimError("float variable cannot be bool")
            try:
                number = float(value)
            except (TypeError, ValueError) as exc:
                raise SimError("float variable requires a number") from exc
            if not math.isfinite(number):
                raise SimError("float variable must be finite")
            return number
        if kind == "int":
            if isinstance(value, bool) or not isinstance(value, int):
                raise SimError("int variable requires an integer")
            return int(value)
        if kind == "bool":
            if not isinstance(value, bool):
                raise SimError("bool variable requires a boolean")
            return value
        if kind == "str":
            if not isinstance(value, str):
                raise SimError("str variable requires text")
            return value
        if kind == "any":
            try:
                json.dumps(value)
            except (TypeError, ValueError) as exc:
                raise SimError("any variable must be JSON-serializable") from exc
            return copy.deepcopy(value)
        raise SimError(f"unsupported variable kind: {kind}")

    def define_variable(
        self,
        name: str,
        value: Any,
        kind: str = "float",
        description: str = "",
        provenance: str = SIM_RULE,
    ) -> Dict[str, Any]:
        if not isinstance(name, str) or not _NAME_RE.match(name):
            raise SimError(f"invalid variable name: {name!r}")
        if provenance != SIM_RULE:
            raise SimError("simulated variables must be labeled [SIM-RULE]")
        kind = str(kind).lower()
        if kind not in VALID_KINDS:
            raise SimError(f"unsupported variable kind: {kind}")
        coerced = self._coerce(value, kind)
        self._variables[name] = SimVariable(
            name=name,
            kind=kind,
            value=coerced,
            description=str(description or ""),
            provenance=SIM_RULE,
        )
        self._initial.setdefault(name, copy.deepcopy(coerced))
        return self._variables[name].to_dict()

    def set_variable(self, name: str, value: Any) -> Any:
        variable = self._variables.get(name)
        if variable is None:
            raise SimError(f"unknown variable: {name}")
        variable.value = self._coerce(value, variable.kind)
        return copy.deepcopy(variable.value)

    def get_variable(self, name: str) -> Any:
        variable = self._variables.get(name)
        if variable is None:
            raise SimError(f"unknown variable: {name}")
        return copy.deepcopy(variable.value)

    def state_values(self) -> Dict[str, Any]:
        return {
            key: copy.deepcopy(variable.value)
            for key, variable in sorted(self._variables.items())
        }

    def inspect_state(self) -> Dict[str, Any]:
        """Full, JSON-safe inspection of every variable and attached hook."""
        return {
            "name": self.name,
            "mode": "software_simulation",
            "provenance": SIM_RULE,
            "claims_physical_reality": False,
            "seed": self.seed,
            "step": self._step,
            "t": round(self._t, 12),
            "paused": self._paused,
            "variables": {
                key: variable.to_dict()
                for key, variable in sorted(self._variables.items())
            },
            "variable_values": self.state_values(),
            "rules": [rule.to_dict() for rule in self._rules],
            "assertions": [item.to_dict() for item in self._assertions.values()],
            "snapshots": sorted(self._snapshots),
            "state_hash": self.state_hash(),
        }

    def state_hash(self) -> str:
        return _digest(self.state_values())

    # ------------------------------------------------------------------
    # Rules and assertions
    # ------------------------------------------------------------------

    def add_rule(
        self,
        name: str,
        fn: Callable[[Dict[str, Any], SimContext], Any],
        priority: int = 0,
        description: str = "",
        provenance: str = SIM_RULE,
    ) -> Dict[str, Any]:
        if not isinstance(name, str) or not _NAME_RE.match(name):
            raise SimError(f"invalid rule name: {name!r}")
        if not callable(fn):
            raise SimError("rule must be callable")
        if provenance != SIM_RULE:
            raise SimError("simulated rules must be labeled [SIM-RULE]")
        if any(rule.name == name for rule in self._rules):
            raise SimError(f"duplicate rule name: {name}")
        self._order += 1
        rule = SimRule(
            name=name,
            fn=fn,
            priority=int(priority),
            description=str(description or ""),
            provenance=SIM_RULE,
            order=self._order,
        )
        self._rules.append(rule)
        self._rules.sort(key=lambda item: (-item.priority, item.order))
        return rule.to_dict()

    def remove_rule(self, name: str) -> bool:
        before = len(self._rules)
        self._rules = [rule for rule in self._rules if rule.name != name]
        return len(self._rules) != before

    def list_rules(self) -> List[Dict[str, Any]]:
        return [rule.to_dict() for rule in self._rules]

    def add_assertion(
        self,
        name: str,
        predicate: Callable[[Mapping[str, Any]], Any],
        description: str = "",
        provenance: str = SIM_RULE,
    ) -> Dict[str, Any]:
        if not isinstance(name, str) or not _NAME_RE.match(name):
            raise SimError(f"invalid assertion name: {name!r}")
        if not callable(predicate):
            raise SimError("assertion predicate must be callable")
        if provenance != SIM_RULE:
            raise SimError("simulated assertions must be labeled [SIM-RULE]")
        assertion = SimAssertion(
            name=name,
            predicate=predicate,
            description=str(description or ""),
            provenance=SIM_RULE,
        )
        self._assertions[name] = assertion
        return assertion.to_dict()

    def remove_assertion(self, name: str) -> bool:
        return self._assertions.pop(name, None) is not None

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------

    @staticmethod
    def _coerce_dt(dt: Any) -> float:
        if isinstance(dt, bool):
            raise SimError("dt must be a positive finite number")
        try:
            value = float(dt)
        except (TypeError, ValueError) as exc:
            raise SimError("dt must be a positive finite number") from exc
        if not math.isfinite(value) or value <= 0:
            raise SimError("dt must be a positive finite number")
        return value

    def _evaluate_assertions(self) -> List[Dict[str, Any]]:
        failures: List[Dict[str, Any]] = []
        snapshot = self.state_values()
        for assertion in self._assertions.values():
            try:
                outcome = assertion.predicate(copy.deepcopy(snapshot))
                ok = bool(outcome)
            except Exception as exc:
                failures.append(
                    {
                        "type": "assertion_error",
                        "assertion": assertion.name,
                        "step": self._step,
                        "error": f"{type(exc).__name__}: {exc}",
                        "provenance": SIM_RULE,
                    }
                )
                continue
            if not ok:
                failures.append(
                    {
                        "type": "assertion_failed",
                        "assertion": assertion.name,
                        "step": self._step,
                        "description": assertion.description,
                        "provenance": SIM_RULE,
                    }
                )
        return failures

    def _record_failure(self, failure: Dict[str, Any]) -> None:
        self._failures.append(copy.deepcopy(failure))
        if len(self._failures) > self.max_trace:
            self._failures = self._failures[-self.max_trace :]

    def _append_trace(self, record: Dict[str, Any]) -> None:
        self._trace.append(record)
        if len(self._trace) > self.max_trace:
            self._trace = self._trace[-self.max_trace :]

    def step(self, dt: float = 1.0) -> Dict[str, Any]:
        """Advance one time step; a paused world records a no-op trace entry."""
        dt_value = self._coerce_dt(dt)
        if self._paused:
            record = {
                "step": self._step,
                "t": round(self._t, 12),
                "dt": dt_value,
                "paused": True,
                "skipped": True,
                "reason": "paused",
                "provenance": SIM_RULE,
            }
            self._append_trace(record)
            return copy.deepcopy(record)

        self._step += 1
        self._t = round(self._t + dt_value, 12)
        context = SimContext(
            name=self.name,
            dt=dt_value,
            t=self._t,
            step=self._step,
            rng=self._rng,
        )
        working = self.state_values()
        fired: List[str] = []
        failures: List[Dict[str, Any]] = []

        for rule in list(self._rules):
            before_values = copy.deepcopy(working)
            before_rng = self._rng.getstate()
            candidate = copy.deepcopy(working)
            try:
                outcome = rule.fn(candidate, context)
                if outcome is not None:
                    if not isinstance(outcome, dict):
                        raise SimRuleError(
                            "rule must return a mapping or None, got "
                            f"{type(outcome).__name__}"
                        )
                    for key, value in outcome.items():
                        if key not in self._variables:
                            raise SimRuleError(f"unknown variable update: {key}")
                        candidate[key] = self._coerce(
                            value, self._variables[key].kind
                        )
                for key, variable in self._variables.items():
                    candidate[key] = self._coerce(
                        candidate.get(key, variable.value), variable.kind
                    )
            except Exception as exc:
                self._rng.setstate(before_rng)
                failure = {
                    "type": "rule_error",
                    "rule": rule.name,
                    "step": self._step,
                    "error": f"{type(exc).__name__}: {exc}",
                    "provenance": SIM_RULE,
                }
                failures.append(failure)
                self._record_failure(failure)
                working = before_values
                continue
            working = candidate
            fired.append(rule.name)

        for key, value in working.items():
            self._variables[key].value = value

        assertion_failures = self._evaluate_assertions()
        for failure in assertion_failures:
            self._record_failure(failure)
        failures.extend(assertion_failures)

        record = {
            "step": self._step,
            "t": round(self._t, 12),
            "dt": dt_value,
            "paused": False,
            "skipped": False,
            "fired_rules": fired,
            "state": self.state_values(),
            "state_hash": self.state_hash(),
            "failures": copy.deepcopy(failures),
            "failure_count": len(failures),
            "provenance": SIM_RULE,
        }
        self._append_trace(record)
        return copy.deepcopy(record)

    def run(self, steps: int = 1, dt: Any = 1.0) -> List[Dict[str, Any]]:
        """Run ``steps`` transitions; ``dt`` may be a scalar or a per-step list."""
        if isinstance(dt, (list, tuple)):
            schedule = [self._coerce_dt(item) for item in dt]
            count = min(max(0, int(steps)), len(schedule)) if steps is not None else len(schedule)
            deltas = schedule[:count]
        else:
            count = max(0, int(steps))
            deltas = [self._coerce_dt(dt)] * count
        records: List[Dict[str, Any]] = []
        for delta in deltas:
            if self._paused:
                break
            records.append(self.step(delta))
        return records

    def pause(self) -> Dict[str, Any]:
        self._paused = True
        self._events.append({"event": "pause", "step": self._step, "provenance": SIM_RULE})
        return {"paused": True, "step": self._step, "t": round(self._t, 12)}

    def resume(self) -> Dict[str, Any]:
        self._paused = False
        self._events.append({"event": "resume", "step": self._step, "provenance": SIM_RULE})
        return {"paused": False, "step": self._step, "t": round(self._t, 12)}

    @property
    def paused(self) -> bool:
        return self._paused

    # ------------------------------------------------------------------
    # Snapshots and reset
    # ------------------------------------------------------------------

    def snapshot(self, name: Optional[str] = None, description: str = "") -> str:
        """Capture the full state (including RNG) and return its identifier."""
        if name is None:
            self._snap_counter += 1
            snapshot_id = f"snap-{self._step}-{self._snap_counter}"
        else:
            snapshot_id = str(name).strip()
            if not snapshot_id:
                raise SimError("snapshot name must be non-empty")
        self._snapshots[snapshot_id] = {
            "id": snapshot_id,
            "step": self._step,
            "t": round(self._t, 12),
            "paused": self._paused,
            "variables": self.state_values(),
            "rng_state": self._rng.getstate(),
            "description": str(description or ""),
            "provenance": SIM_RULE,
        }
        return snapshot_id

    def list_snapshots(self) -> List[str]:
        return sorted(self._snapshots)

    def snapshot_info(self, snapshot_id: str) -> Dict[str, Any]:
        snapshot = self._snapshots.get(snapshot_id)
        if snapshot is None:
            raise SimError(f"unknown snapshot: {snapshot_id}")
        return {
            "id": snapshot["id"],
            "step": snapshot["step"],
            "t": snapshot["t"],
            "paused": snapshot["paused"],
            "description": snapshot["description"],
            "variables": copy.deepcopy(snapshot["variables"]),
            "provenance": SIM_RULE,
        }

    def restore(self, snapshot_id: str) -> Dict[str, Any]:
        """Restore variables, time, pause flag, and RNG to a snapshot."""
        snapshot = self._snapshots.get(snapshot_id)
        if snapshot is None:
            raise SimError(f"unknown snapshot: {snapshot_id}")
        for key, value in snapshot["variables"].items():
            variable = self._variables.get(key)
            if variable is not None:
                variable.value = self._coerce(value, variable.kind)
        self._step = int(snapshot["step"])
        self._t = float(snapshot["t"])
        self._paused = bool(snapshot["paused"])
        self._rng.setstate(snapshot["rng_state"])
        self._events.append(
            {
                "event": "restore",
                "snapshot": snapshot_id,
                "step": self._step,
                "provenance": SIM_RULE,
            }
        )
        return {
            "ok": True,
            "id": snapshot_id,
            "step": self._step,
            "t": round(self._t, 12),
            "state": self.state_values(),
            "state_hash": self.state_hash(),
            "provenance": SIM_RULE,
        }

    def delete_snapshot(self, snapshot_id: str) -> bool:
        return self._snapshots.pop(snapshot_id, None) is not None

    def reset(self) -> Dict[str, Any]:
        for key, value in self._initial.items():
            variable = self._variables.get(key)
            if variable is not None:
                variable.value = copy.deepcopy(value)
        self._step = 0
        self._t = 0.0
        self._paused = False
        self._rng.setstate(self._initial_rng_state)
        self._trace.clear()
        self._failures.clear()
        self._events.clear()
        self._snapshots.clear()
        self._snap_counter = 0
        return self.inspect_state()

    # ------------------------------------------------------------------
    # Traces and telemetry
    # ------------------------------------------------------------------

    def trace(self, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        data = copy.deepcopy(self._trace)
        if limit is not None:
            data = data[-max(0, int(limit)) :]
        return data

    def failures(self, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        data = copy.deepcopy(self._failures)
        if limit is not None:
            data = data[-max(0, int(limit)) :]
        return data

    def events(self, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        data = copy.deepcopy(self._events)
        if limit is not None:
            data = data[-max(0, int(limit)) :]
        return data

    def last_step(self) -> Optional[Dict[str, Any]]:
        return copy.deepcopy(self._trace[-1]) if self._trace else None

    def trajectory_digest(self) -> str:
        """Digest of the ordered step records; identical runs collide exactly."""
        payload = [
            {
                "step": record.get("step"),
                "t": record.get("t"),
                "dt": record.get("dt"),
                "skipped": record.get("skipped"),
                "fired_rules": record.get("fired_rules"),
                "state": record.get("state"),
                "failures": record.get("failures"),
            }
            for record in self._trace
        ]
        return _digest(payload)

    def get_telemetry(self) -> Dict[str, Any]:
        last = self._trace[-1] if self._trace else None
        return {
            "available": True,
            "engine": "sim_world",
            "mode": "software_simulation",
            "provenance": SIM_RULE,
            "claims_physical_reality": False,
            "name": self.name,
            "seed": self.seed,
            "step": self._step,
            "t": round(self._t, 12),
            "paused": self._paused,
            "variable_count": len(self._variables),
            "rule_count": len(self._rules),
            "assertion_count": len(self._assertions),
            "snapshot_count": len(self._snapshots),
            "failure_count": len(self._failures),
            "trajectory_digest": self.trajectory_digest(),
            "last_step": {
                "step": last.get("step"),
                "t": last.get("t"),
                "dt": last.get("dt"),
                "skipped": last.get("skipped"),
                "failure_count": last.get("failure_count", 0),
            }
            if last
            else None,
        }


def deterministic_probe(
    seed: int = 0,
    steps: int = 6,
    dt: Any = 0.5,
    initial: float = 1.0,
    decay: float = 0.15,
    tolerance: float = 1e-9,
) -> Dict[str, Any]:
    """Run a seeded bounded-decay world twice and prove identical trajectories.

    This is the reusable bridge used by ``mutate.py`` and engineering plans to
    execute ``[SIM-RULE]`` verification checks without touching physical systems.
    """
    def build() -> SimWorld:
        world = SimWorld(seed=seed, name="deterministic-probe")
        world.define_variable("signal", float(initial), kind="float", description="virtual signal")
        world.define_variable("energy", 1.0, kind="float", description="virtual energy ledger")

        def decay_rule(state: Dict[str, Any], context: SimContext) -> None:
            cost = float(decay) * abs(float(state["signal"])) * context.dt
            state["signal"] = max(0.0, float(state["signal"]) - cost)
            state["energy"] = max(0.0, float(state["energy"]) - cost)

        world.add_rule("bounded_decay", decay_rule, priority=10, description="bounded virtual decay")
        world.add_assertion(
            "signal_bounded",
            lambda state: -tolerance <= float(state["signal"]) <= 1.0 + tolerance,
            "signal stays within [0, 1]",
        )
        world.add_assertion(
            "energy_nonnegative",
            lambda state: float(state["energy"]) >= -tolerance,
            "energy ledger never goes negative",
        )
        world.add_assertion(
            "state_finite",
            lambda state: all(
                math.isfinite(float(value))
                for value in state.values()
                if isinstance(value, (int, float)) and not isinstance(value, bool)
            ),
            "all numeric variables remain finite",
        )
        return world

    first = build()
    first.run(int(steps), dt)
    second = build()
    second.run(int(steps), dt)
    deterministic = first.trajectory_digest() == second.trajectory_digest()
    failures = first.failures(limit=8) + second.failures(limit=8)
    return {
        "ok": bool(deterministic and not failures),
        "engine": "sim_world",
        "mode": "software_simulation",
        "provenance": SIM_RULE,
        "claims_physical_reality": False,
        "seed": seed,
        "steps": int(steps),
        "dt": copy.deepcopy(dt),
        "digest": first.trajectory_digest(),
        "replay_digest": second.trajectory_digest(),
        "deterministic": deterministic,
        "failures": failures,
        "trace": first.trace(limit=8),
        "state_hash": first.state_hash(),
    }


def fuse_world_observations(
    observations: Sequence[Mapping[str, Any]],
    *,
    now_epoch: Optional[float] = None,
    default_ttl_seconds: float = 300.0,
) -> Dict[str, Any]:
    """Reconcile multi-source simulated observations with staleness and causal checks."""
    from sask_v2.precision import StateFusionEngine  # type: ignore[import-not-found]

    engine = StateFusionEngine(default_ttl_seconds=default_ttl_seconds)
    keys: List[str] = []
    for obs in observations:
        key = str(obs.get("key", "state"))
        if key not in keys:
            keys.append(key)
        engine.ingest(
            key,
            obs.get("value"),
            source=str(obs.get("source", "sim_world")),
            observed_at_epoch=obs.get("observed_at_epoch"),
            ttl_seconds=obs.get("ttl_seconds"),
            confidence=float(obs.get("confidence", 1.0)),
            causal_seq=obs.get("causal_seq"),
        )
    fused = {key: engine.resolve(key, now_epoch=now_epoch) for key in keys}
    return {
        "provenance": SIM_RULE,
        "fused": fused,
        "gaps": list(engine.gaps),
        "all_known": all(item.get("known", False) for item in fused.values()),
    }


__all__ = [
    "FORMAL_MATH",
    "PROVENANCE_LABELS",
    "REAL_PHYSICS",
    "SIM_RULE",
    "SimAssertion",
    "SimContext",
    "SimError",
    "SimRule",
    "SimRuleError",
    "SimVariable",
    "SimWorld",
    "VALID_KINDS",
    "deterministic_probe",
    "fuse_world_observations",
]
