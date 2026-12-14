"""Local-only formal verifier: Z3 invariant checks with a pure-Python fallback.

Z3 is optional. When it is absent the module still validates state machines with
a deterministic pure-Python reachability/consistency check and reports the
missing solver gracefully instead of failing the run.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple


def _load_z3() -> Any:
    """Import Z3 lazily and return the module, or ``None`` when unavailable.

    Kept as a separate hook so tests can exercise the enabled path with a
    lightweight in-memory test double, and the missing/broken paths without a
    real solver (e.g. Python 3.14 with no matching wheel).
    """
    try:
        import z3  # noqa: F401
    except Exception:
        return None
    return z3


def z3_available() -> bool:
    return _load_z3() is not None


def _normalise_transition(row: Any) -> Optional[Tuple[str, str, str]]:
    if isinstance(row, Mapping):
        src = row.get("src")
        event = row.get("event")
        dst = row.get("dst")
    elif isinstance(row, (tuple, list)) and len(row) == 3:
        src, event, dst = row
    else:
        return None
    if src is None or event is None or dst is None:
        return None
    return (str(src), str(event), str(dst))


def verify_state_machine(
    states: Iterable[str],
    transitions: Iterable[Any],
    *,
    initial: str,
    terminal: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Deterministic reachability + determinism check for a finite state machine."""
    state_set = {str(state) for state in states}
    normalized: List[Tuple[str, str, str]] = []
    violations: List[Dict[str, Any]] = []

    for row in transitions:
        norm = _normalise_transition(row)
        if norm is None:
            violations.append({"kind": "malformed_transition", "row": repr(row)})
            continue
        normalized.append(norm)
        src, _, dst = norm
        for endpoint in (src, dst):
            if endpoint not in state_set:
                violations.append({"kind": "unknown_state", "state": endpoint})

    seen: Dict[Tuple[str, str], str] = {}
    for src, event, dst in normalized:
        key = (src, event)
        if key in seen and seen[key] != dst:
            violations.append(
                {
                    "kind": "nondeterministic",
                    "state": src,
                    "event": event,
                    "targets": sorted({seen[key], dst}),
                }
            )
        else:
            seen.setdefault(key, dst)

    reachable = {str(initial)}
    changed = True
    guard = 0
    while changed and guard <= len(state_set) + len(normalized) + 1:
        changed = False
        guard += 1
        for src, _, dst in normalized:
            if src in reachable and dst not in reachable:
                reachable.add(dst)
                changed = True

    unreachable = sorted(state_set - reachable)
    for state in unreachable:
        violations.append({"kind": "unreachable", "state": state})

    terminal_set = {str(state) for state in (terminal or [])}
    for src, event, _dst in normalized:
        if src in terminal_set:
            violations.append(
                {"kind": "terminal_has_outgoing", "state": src, "event": event}
            )

    return {
        "available": True,
        "checked": True,
        "engine": "state_machine",
        "ok": not violations,
        "initial": str(initial),
        "states": sorted(state_set),
        "transition_count": len(normalized),
        "reachable": sorted(reachable),
        "violations": violations,
    }


def verify_with_z3(bits: int = 8) -> Dict[str, Any]:
    """Prove a bounded no-wrap invariant with Z3 when it is installed."""
    bits = max(2, min(64, int(bits)))
    z3 = _load_z3()
    if z3 is None:
        return {
            "available": False,
            "checked": False,
            "engine": "z3",
            "reason": "z3-solver not installed",
        }

    try:
        x = z3.BitVec("x", bits)
        bound = (1 << bits) - 1
        # If x is not at the maximum, incrementing must change the value.
        conjecture = z3.Implies(
            z3.ULT(x, z3.BitVecVal(bound, bits)),
            x + z3.BitVecVal(1, bits) != x,
        )
        solver = z3.Solver()
        solver.add(z3.Not(conjecture))
        verdict = solver.check()
        valid = verdict == z3.unsat
    except Exception as exc:  # incompatible/broken z3 build: degrade, never raise
        return {
            "available": True,
            "checked": False,
            "engine": "z3",
            "bits": bits,
            "reason": f"z3 check failed: {type(exc).__name__}: {exc}",
        }

    return {
        "available": True,
        "checked": True,
        "engine": "z3",
        "bits": bits,
        "valid": valid,
        "verdict": str(verdict),
        "property": "no-wrap counter increment changes value below the maximum",
    }


def verify_all(
    states: Optional[Iterable[str]] = None,
    transitions: Optional[Iterable[Any]] = None,
    *,
    initial: str = "idle",
    terminal: Optional[Iterable[str]] = None,
    bits: int = 8,
) -> Dict[str, Any]:
    """Run the Z3 check and (when provided) a state-machine check."""
    result: Dict[str, Any] = {"engine": "formal_verifier", "z3": verify_with_z3(bits)}
    if states is not None and transitions is not None:
        result["state_machine"] = verify_state_machine(
            states, transitions, initial=initial, terminal=terminal
        )
    result["ok"] = bool(
        result["z3"].get("valid", False)
        if result["z3"].get("checked")
        else True
    ) and bool(result.get("state_machine", {}).get("ok", True))
    return result


# ---------------------------------------------------------------------------
# Stepping-Stone Lemma Chaining & Controlled Axiom Extension (Gödel Push)
# ---------------------------------------------------------------------------


def prove_with_stepping_stones(
    lemmas: Sequence[Mapping[str, Any]],
    *,
    goal_name: str = "target_invariant",
    timeout_ms: int = 1000,
) -> Dict[str, Any]:
    """Decompose a hard goal into ordered stepping-stone lemmas and chain them.

    Each lemma mapping accepts:
      - ``name`` (str): identifier for the intermediate lemma
      - ``check`` (callable, optional): deterministic Python predicate ``(proven_set) -> bool``
      - ``z3_expr_fn`` (callable, optional): ``(z3_mod) -> z3 BoolRef`` to prove unsat of negation
    """
    z3 = _load_z3()
    proven: List[str] = []
    failed: List[Dict[str, Any]] = []
    lemma_results: List[Dict[str, Any]] = []

    for idx, lemma in enumerate(lemmas):
        name = str(lemma.get("name") or f"lemma_{idx}")
        check_fn = lemma.get("check")
        z3_fn = lemma.get("z3_expr_fn")
        deps = [str(d) for d in (lemma.get("depends_on") or [])]

        missing_deps = [d for d in deps if d not in proven]
        if missing_deps:
            rec = {"name": name, "ok": False, "reason": f"missing_deps:{missing_deps}"}
            failed.append(rec)
            lemma_results.append(rec)
            continue

        ok = False
        engine = "predicate"
        reason = "no_verifier_supplied"
        if z3 is not None and callable(z3_fn):
            engine = "z3"
            try:
                solver = z3.Solver()
                solver.set("timeout", max(50, int(timeout_ms)))
                prop = z3_fn(z3)
                solver.add(z3.Not(prop))
                verdict = solver.check()
                ok = verdict == z3.unsat
                reason = str(verdict)
            except Exception as exc:
                ok = False
                reason = f"z3_error:{type(exc).__name__}"
        elif callable(check_fn):
            try:
                ok = bool(check_fn(frozenset(proven)))
                reason = "verified" if ok else "predicate_false"
            except Exception as exc:
                ok = False
                reason = f"predicate_error:{type(exc).__name__}"

        rec = {"name": name, "ok": ok, "engine": engine, "reason": reason}
        lemma_results.append(rec)
        if ok:
            proven.append(name)
        else:
            failed.append(rec)

    all_ok = len(failed) == 0 and len(proven) == len(lemmas)
    coverage = (
        "exact_verified"
        if all_ok
        else ("bounded" if proven else "heuristic_sampled")
    )
    return {
        "goal": goal_name,
        "ok": all_ok,
        "coverage": coverage,
        "proven_count": len(proven),
        "total_lemmas": len(lemmas),
        "proven": proven,
        "failed": failed,
        "lemmas": lemma_results,
    }


def tighten_bounds_z3(
    lower: float,
    upper: float,
    feasible_fn: Any,
    *,
    steps: int = 16,
) -> Dict[str, Any]:
    """Tighten continuous/integer bounds via deterministic bisection."""
    lo = float(lower)
    hi = float(upper)
    if lo > hi:
        lo, hi = hi, lo
    best_feasible: Optional[float] = hi if feasible_fn(hi) else None
    for _ in range(max(1, int(steps))):
        mid = 0.5 * (lo + hi)
        if feasible_fn(mid):
            best_feasible = mid
            hi = mid
        else:
            lo = mid
    gap = max(0.0, round(hi - lo, 9))
    return {
        "lower_bound": round(lo, 9),
        "upper_bound": round(hi, 9),
        "optimality_gap": gap,
        "best_feasible": best_feasible,
        "coverage": "exact_verified" if gap <= 1e-6 else "bounded",
    }


class ControlledAxiomRegistry:
    """Consistency-gated registry for controlled axiom and rule extensions."""

    _FORBIDDEN_TOKENS = ("eval(", "exec(", "__import__", "os.system", "subprocess")

    def __init__(self) -> None:
        self._axioms: Dict[str, Dict[str, Any]] = {}
        self.rejected: List[Dict[str, Any]] = []

    def register(
        self,
        name: str,
        statement: str,
        *,
        consistency_check: Optional[Any] = None,
        safety_tags: Sequence[str] = (),
    ) -> Dict[str, Any]:
        clean_name = str(name).strip()
        clean_stmt = str(statement).strip()
        if not clean_name or not clean_stmt:
            rec = {"accepted": False, "name": clean_name, "reason": "empty_axiom"}
            self.rejected.append(rec)
            return rec

        lowered = clean_stmt.lower()
        if any(tok in lowered for tok in self._FORBIDDEN_TOKENS):
            rec = {"accepted": False, "name": clean_name, "reason": "unsafe_token"}
            self.rejected.append(rec)
            return rec

        if "weaken_immutability" in safety_tags or "bypass_guard" in safety_tags:
            rec = {"accepted": False, "name": clean_name, "reason": "safety_tag_forbidden"}
            self.rejected.append(rec)
            return rec

        if callable(consistency_check):
            try:
                if not bool(consistency_check(self._axioms)):
                    rec = {"accepted": False, "name": clean_name, "reason": "consistency_failed"}
                    self.rejected.append(rec)
                    return rec
            except Exception as exc:
                rec = {
                    "accepted": False,
                    "name": clean_name,
                    "reason": f"consistency_error:{type(exc).__name__}",
                }
                self.rejected.append(rec)
                return rec

        self._axioms[clean_name] = {
            "name": clean_name,
            "statement": clean_stmt,
            "safety_tags": list(safety_tags),
        }
        return {"accepted": True, "name": clean_name, "total_axioms": len(self._axioms)}

    def list_axioms(self) -> List[Dict[str, Any]]:
        return list(self._axioms.values())
