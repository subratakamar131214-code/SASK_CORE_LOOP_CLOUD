"""Deterministic formal-model, state-model checker, and proof/spec runner."""

from __future__ import annotations

import itertools
import time
from collections import deque
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .base import (
    ComputeEngine,
    ComputeResult,
    STATUS_FAIL,
    STATUS_FALSIFIED,
    STATUS_PROVED,
    STATUS_SAT,
    STATUS_SUCCESS,
    STATUS_TIMEOUT,
    STATUS_UNKNOWN,
    STATUS_UNSAT,
    safe_math_eval,
    stable_seed,
)

__all__ = ["FormalModelEngine"]


def _state_key(state: Any) -> str:
    if isinstance(state, Mapping):
        return "dict:" + repr(sorted(state.items(), key=lambda kv: str(kv[0])))
    return repr(state)


def _state_env(state: Any) -> Dict[str, Any]:
    if isinstance(state, Mapping):
        env = {str(k): v for k, v in state.items()}
        env["state"] = dict(state)
        return env
    return {"state": state}


class FormalModelEngine(ComputeEngine):
    name = "formal_model"
    family = "formal_model"
    version = "1.0.0"
    required_packages = ()
    capabilities = (
        "formal",
        "formal_model",
        "model_check",
        "model_checking",
        "state_machine",
        "state_machines",
        "transitions",
        "states",
        "invariant",
        "invariants",
        "proof",
        "prove",
        "tautology",
        "propositional",
        "spec",
        "contract",
        "verification",
        "reachability",
    )
    description = "Deterministic finite-state model checker and proof/spec runner."

    def is_available(self) -> bool:
        return True

    def execute(self, spec: dict, timeout_s: float = 15.0) -> ComputeResult:
        spec = dict(spec or {})
        seed = stable_seed(spec)
        started = time.monotonic()
        try:
            if self._is_state_model(spec):
                return self._check_state_model(spec, seed, started, timeout_s)
            if self._is_truth_table(spec):
                return self._check_truth_table(spec, seed, started, timeout_s)
            return self._check_spec(spec, seed, started, timeout_s)
        except Exception as exc:  # noqa: BLE001
            return self.make_result(
                ok=False,
                status=STATUS_TIMEOUT if isinstance(exc, TimeoutError) else STATUS_FAIL,
                inputs=spec,
                seed=seed,
                duration_seconds=max(0.0, time.monotonic() - started),
                error=f"{type(exc).__name__}: {exc}",
                reason="formal_model_error",
            )

    # -- detection ---------------------------------------------------------

    @staticmethod
    def _is_state_model(spec: Mapping[str, Any]) -> bool:
        if any(key in spec for key in ("transitions", "initial_state", "initial")):
            return True
        op = str(spec.get("operation") or spec.get("op") or "").lower()
        if op in ("model_check", "model_checking", "reachability", "check_model"):
            return True
        return "states" in spec and any(key in spec for key in ("invariants", "goal", "target", "property"))

    @staticmethod
    def _is_truth_table(spec: Mapping[str, Any]) -> bool:
        op = str(spec.get("operation") or spec.get("op") or "").lower()
        if op in ("prove", "prove_formula", "tautology", "satisfiable", "sat_formula"):
            return True
        if any(key in spec for key in ("formula", "proposition", "property")) and isinstance(
            spec.get("variables"), (list, tuple)
        ) and all(isinstance(v, str) for v in spec.get("variables") or []):
            return "transitions" not in spec and "constraints" not in spec
        return False

    # -- state machine model check ----------------------------------------

    def _normalise_transitions(self, spec: Mapping[str, Any]) -> Tuple[List[Any], List[Tuple[Any, Any, Any]]]:
        raw_states = spec.get("states")
        raw_transitions = spec.get("transitions") or []
        transitions: List[Tuple[Any, Any, Any]] = []
        states: List[Any] = []
        if isinstance(raw_states, Mapping):
            states.extend(raw_states.keys())
        elif isinstance(raw_states, (list, tuple)):
            states.extend(raw_states)
        if isinstance(raw_transitions, Mapping):
            iterator = []
            for src, dests in raw_transitions.items():
                if isinstance(dests, (list, tuple)):
                    for dest in dests:
                        iterator.append({"from": src, "to": dest})
                else:
                    iterator.append({"from": src, "to": dests})
        else:
            iterator = list(raw_transitions or [])
        for item in iterator:
            if isinstance(item, Mapping):
                src = item.get("from", item.get("from_state", item.get("source", item.get("src"))))
                dst = item.get("to", item.get("to_state", item.get("destination", item.get("dest", item.get("dst")))))
                guard = item.get("guard", item.get("condition", item.get("when")))
                action = item.get("action", item.get("label"))
                updates = item.get("updates") or item.get("effect")
                if guard is None:
                    guard = None
                if updates is not None:
                    transitions.append((src, dst, {"guard": guard, "updates": updates, "action": action, "raw": item}))
                else:
                    transitions.append((src, dst, guard))
                states.extend([src, dst])
            elif isinstance(item, (list, tuple)):
                src, dst = item[0], item[1]
                guard = item[2] if len(item) > 2 else None
                transitions.append((src, dst, guard))
                states.extend([src, dst])
            elif isinstance(item, str) and "->" in item:
                parts = [p.strip() for p in item.split("->", 1)]
                transitions.append((parts[0], parts[1], None))
                states.extend(parts)
        # Deterministic unique state list preserving order.
        seen: set = set()
        unique_states: List[Any] = []
        for state in states:
            key = _state_key(state)
            if key not in seen:
                seen.add(key)
                unique_states.append(state)
        return unique_states, transitions

    def _check_state_model(self, spec: Mapping[str, Any], seed: int, started: float, timeout_s: float) -> ComputeResult:
        states, transitions = self._normalise_transitions(spec)
        initial = spec.get("initial_state", spec.get("initial", spec.get("start")))
        if initial is None:
            if states:
                initial = states[0]
            elif transitions:
                initial = transitions[0][0]
            else:
                initial = "init"

        invariants = spec.get("invariants") or spec.get("safety_properties") or []
        if isinstance(invariants, (str, Mapping)):
            invariants = [invariants]
        invariants = [self._extract_predicate(item) for item in invariants]
        goal = spec.get("goal", spec.get("target", spec.get("property")))
        goal_predicate = self._extract_predicate(goal) if goal is not None else None
        max_states = int(spec.get("max_states") or 10_000)
        goal_is_state_member = goal is not None and any(_state_key(goal) == _state_key(s) for s in states)
        if isinstance(goal, (list, tuple)) and all(any(_state_key(g) == _state_key(s) for s in states) for g in goal):
            goal_is_state_member = True

        def _matches_goal(state: Any) -> bool:
            if goal_predicate is None:
                return False
            if goal_is_state_member:
                if isinstance(goal, (list, tuple)):
                    return any(_state_key(state) == _state_key(g) for g in goal)
                return _state_key(state) == _state_key(goal)
            try:
                return bool(safe_math_eval(str(goal_predicate), _state_env(state)))
            except Exception:
                return False

        def _apply_updates(state: Any, updates: Any) -> Any:
            if updates is None:
                return state
            if isinstance(updates, Mapping):
                if isinstance(state, Mapping):
                    merged = dict(state)
                    merged.update(updates)
                    return merged
                # Allow template dict with "$state" placeholder.
                updated = dict(updates)
                if "_from_state" in updated:
                    updated = {"state": updated["_from_state"]}
                return updated
            return state

        def _enabled(state: Any, item: Tuple[Any, Any, Any]) -> bool:
            src, dst, meta = item
            if meta is not None and not isinstance(meta, Mapping):
                env = _state_env(state)
                if isinstance(state, Mapping):
                    env.update({"_from": src, "_to": dst})
                try:
                    if not bool(safe_math_eval(str(meta), env)):
                        return False
                except Exception:
                    return False
            elif isinstance(meta, Mapping):
                guard = meta.get("guard")
                if guard is not None:
                    try:
                        if not bool(safe_math_eval(str(guard), _state_env(state))):
                            return False
                    except Exception:
                        return False
            if isinstance(state, Mapping):
                if isinstance(src, Mapping):
                    if _state_key(state) != _state_key(src):
                        return False
                else:
                    return False
            else:
                if _state_key(state) != _state_key(src):
                    return False
            return True

        def _successors(state: Any) -> List[Tuple[Any, Any]]:
            result: List[Tuple[Any, Any]] = []
            for item in transitions:
                src, dst, meta = item
                if not _enabled(state, item):
                    continue
                next_state = dst
                if isinstance(meta, Mapping) and meta.get("updates") is not None:
                    next_state = _apply_updates(state, meta.get("updates"))
                    if dst is not None and isinstance(next_state, Mapping) and isinstance(dst, Mapping):
                        next_state = {**next_state, **dst}
                result.append((next_state, meta))
            return result

        # BFS for deterministic shortest counterexample/reachability trace.
        queue = deque([(initial, [initial], [])])
        visited = {_state_key(initial)}
        reachable = 1
        goal_path: Optional[List[Any]] = None
        violation: Optional[Dict[str, Any]] = None

        while queue:
            if time.monotonic() - started > float(timeout_s):
                return self.make_result(
                    ok=False,
                    status=STATUS_TIMEOUT,
                    inputs=dict(spec),
                    seed=seed,
                    outputs={"reachable_states": reachable, "visited": len(visited)},
                    duration_seconds=time.monotonic() - started,
                    reason="timeout",
                )
            state, path, actions = queue.popleft()

            for invariant in invariants:
                try:
                    holds = bool(safe_math_eval(str(invariant), _state_env(state)))
                except Exception as exc:  # noqa: BLE001
                    holds = False
                    invariant_error = f"{type(exc).__name__}: {exc}"
                else:
                    invariant_error = ""
                if not holds:
                    violation = {
                        "invariant": str(invariant),
                        "state": state,
                        "trace": list(path),
                        "actions": list(actions),
                        "error": invariant_error,
                    }
                    break
            if violation:
                break

            if goal_predicate is not None and _matches_goal(state):
                goal_path = list(path)
                break

            for next_state, meta in _successors(state):
                key = _state_key(next_state)
                if key in visited:
                    continue
                if len(visited) >= max_states:
                    return self.make_result(
                        ok=False,
                        status=STATUS_UNKNOWN,
                        inputs=dict(spec),
                        seed=seed,
                        outputs={"reason": "max_states_reached", "reachable_states": len(visited)},
                        duration_seconds=time.monotonic() - started,
                        reason="max_states_reached",
                        verdict=STATUS_UNKNOWN,
                    )
                visited.add(key)
                reachable += 1
                action = meta.get("action") if isinstance(meta, Mapping) else None
                queue.append((next_state, path + [next_state], actions + ([action] if action else [])))

        duration = time.monotonic() - started
        if violation is not None:
            outputs = {
                "verdict": STATUS_SAT,
                "safe": False,
                "counterexample": violation,
                "violated_invariant": violation["invariant"],
                "reachable_states": reachable,
            }
            return self.make_result(
                ok=False,
                status=STATUS_FALSIFIED,
                verdict=STATUS_SAT,
                value=violation,
                outputs=outputs,
                inputs=dict(spec),
                seed=seed,
                duration_seconds=duration,
                reason="invariant_violated",
                trace=violation["trace"],
            )
        if goal_predicate is not None:
            if goal_path is not None:
                outputs = {
                    "verdict": STATUS_SAT,
                    "reachable": True,
                    "path": goal_path,
                    "reachable_states": reachable,
                }
                return self.make_result(
                    ok=True,
                    status=STATUS_SAT,
                    verdict=STATUS_SAT,
                    value=goal_path,
                    outputs=outputs,
                    inputs=dict(spec),
                    seed=seed,
                    duration_seconds=duration,
                    reason="goal_reachable",
                    trace=goal_path,
                )
            outputs = {
                "verdict": STATUS_UNSAT,
                "reachable": False,
                "reachable_states": reachable,
            }
            return self.make_result(
                ok=False,
                status=STATUS_UNSAT,
                verdict=STATUS_UNSAT,
                outputs=outputs,
                inputs=dict(spec),
                seed=seed,
                duration_seconds=duration,
                reason="goal_unreachable",
            )

        outputs = {
            "verdict": STATUS_UNSAT if invariants else STATUS_SUCCESS,
            "safe": True,
            "proved": bool(invariants),
            "reachable_states": reachable,
            "invariants_checked": len(invariants),
        }
        status = STATUS_PROVED if invariants else STATUS_SUCCESS
        return self.make_result(
            ok=True,
            status=status,
            verdict=STATUS_UNSAT if invariants else STATUS_SUCCESS,
            outputs=outputs,
            inputs=dict(spec),
            seed=seed,
            duration_seconds=duration,
            reason="invariants_hold" if invariants else "state_space_explored",
            trace=[{"step": "explore", "reachable_states": reachable}],
        )

    @staticmethod
    def _extract_predicate(item: Any) -> Any:
        if isinstance(item, Mapping):
            return item.get("expr", item.get("expression", item.get("predicate", item.get("formula", item.get("invariant", "")))))
        return item

    # -- truth table / propositional proof --------------------------------

    def _check_truth_table(self, spec: Mapping[str, Any], seed: int, started: float, timeout_s: float) -> ComputeResult:
        formula = spec.get("formula", spec.get("expression", spec.get("property", spec.get("goal"))))
        if formula is None:
            raise ValueError("formula/property required for propositional proof")
        variables = spec.get("variables") or []
        variables = [str(v) for v in variables if isinstance(v, str)]
        if not variables:
            # Infer names from expression.
            import ast

            tree = ast.parse(str(formula), mode="eval")
            reserved = {"and", "or", "not", "True", "False", "True", "False", "abs", "min", "max", "sum", "len", "round", "pow", "int", "float", "bool"}
            found: List[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Name) and node.id not in reserved and node.id not in found:
                    found.append(node.id)
            variables = found
        max_vars = int(spec.get("max_variables") or 16)
        if len(variables) > max_vars:
            return self.make_result(
                ok=False,
                status=STATUS_UNKNOWN,
                inputs=dict(spec),
                outputs={"reason": "too_many_variables", "variable_count": len(variables)},
                seed=seed,
                reason="too_many_variables",
                verdict=STATUS_UNKNOWN,
            )
        op = str(spec.get("operation") or spec.get("op") or "").lower()
        satisfiable_only = op in ("satisfiable", "sat_formula")
        counterexample: Optional[Dict[str, bool]] = None
        satisfying: Optional[Dict[str, bool]] = None
        checked = 0
        tautology = True
        for values in itertools.product((False, True), repeat=len(variables)):
            if time.monotonic() - started > float(timeout_s):
                return self.make_result(
                    ok=False,
                    status=STATUS_TIMEOUT,
                    inputs=dict(spec),
                    seed=seed,
                    duration_seconds=time.monotonic() - started,
                    reason="timeout",
                )
            assignment = dict(zip(variables, values))
            result = bool(safe_math_eval(str(formula), assignment))
            checked += 1
            if not result:
                tautology = False
                if counterexample is None:
                    counterexample = assignment
            elif satisfying is None:
                satisfying = assignment
            if satisfiable_only and satisfying is not None:
                break
        duration = time.monotonic() - started
        outputs = {
            "formula": str(formula),
            "variables": variables,
            "assignments_checked": checked,
            "tautology": tautology,
            "satisfiable": satisfying is not None,
        }
        if satisfiable_only:
            if satisfying is not None:
                outputs["assignment"] = satisfying
                return self.make_result(
                    ok=True,
                    status=STATUS_SAT,
                    verdict=STATUS_SAT,
                    satisfiable=True,
                    value=satisfying,
                    outputs=outputs,
                    inputs=dict(spec),
                    seed=seed,
                    duration_seconds=duration,
                    reason="satisfiable",
                )
            return self.make_result(
                ok=False,
                status=STATUS_UNSAT,
                verdict=STATUS_UNSAT,
                satisfiable=False,
                outputs=outputs,
                inputs=dict(spec),
                seed=seed,
                duration_seconds=duration,
                reason="unsatisfiable",
            )
        if tautology:
            return self.make_result(
                ok=True,
                status=STATUS_PROVED,
                verdict=STATUS_PROVED,
                outputs=outputs,
                inputs=dict(spec),
                seed=seed,
                duration_seconds=duration,
                reason="tautology_proved",
                trace=[{"step": "truth_table", "assignments": checked}],
            )
        outputs["counterexample"] = counterexample
        return self.make_result(
            ok=False,
            status=STATUS_FALSIFIED,
            verdict=STATUS_FALSIFIED,
            outputs=outputs,
            inputs=dict(spec),
            seed=seed,
            duration_seconds=duration,
            reason="counterexample_found",
            trace=[{"step": "truth_table", "counterexample": counterexample}],
        )

    # -- deterministic spec / contract runner ------------------------------

    def _check_spec(self, spec: Mapping[str, Any], seed: int, started: float, timeout_s: float) -> ComputeResult:
        requirements: List[Any] = []
        for key in ("preconditions", "postconditions", "requirements", "assertions", "claims", "spec", "invariants"):
            value = spec.get(key)
            if value is None:
                continue
            if isinstance(value, (str, Mapping)):
                requirements.append(value)
            else:
                requirements.extend(list(value))
        if not requirements:
            raise ValueError("formal_model spec requires transitions/states, formula, or requirements/assertions")
        env: Dict[str, Any] = {}
        for key in ("variables", "values", "inputs", "state"):
            value = spec.get(key)
            if isinstance(value, Mapping):
                env.update({str(k): v for k, v in value.items()})
                if key == "state":
                    env["state"] = dict(value)
        failed: List[Dict[str, Any]] = []
        passed = 0
        for item in requirements:
            raw = self._extract_predicate(item) if isinstance(item, Mapping) else item
            try:
                if callable(raw):
                    ok = bool(raw(env))
                else:
                    ok = bool(safe_math_eval(str(raw), env))
            except Exception as exc:  # noqa: BLE001
                ok = False
                failed.append({"requirement": str(raw), "error": f"{type(exc).__name__}: {exc}"})
                continue
            if ok:
                passed += 1
            else:
                failed.append({"requirement": str(raw)})
        duration = time.monotonic() - started
        outputs = {
            "checked": len(requirements),
            "passed": passed,
            "failed": failed,
            "all_hold": not failed,
        }
        if not failed:
            return self.make_result(
                ok=True,
                status=STATUS_PROVED,
                verdict=STATUS_PROVED,
                outputs=outputs,
                inputs=dict(spec),
                seed=seed,
                duration_seconds=duration,
                reason="spec_holds",
                trace=[{"step": "spec_check", "passed": passed}],
            )
        outputs["counterexample"] = failed[0] if failed else None
        return self.make_result(
            ok=False,
            status=STATUS_FALSIFIED,
            verdict=STATUS_FALSIFIED,
            outputs=outputs,
            inputs=dict(spec),
            seed=seed,
            duration_seconds=duration,
            reason="spec_violated",
            trace=[{"step": "spec_check", "failed": failed}],
        )
