"""Minimal ephemeral micro-solvers for bounded obligations on missing backends.

When a bounded, concrete obligation hits a ``coqc`` / ``lean`` / ``isabelle``
or other missing-backend gap, this module synthesizes a small deterministic
pure-Python checker/solver instead of downloading a heavy external prover.

Lifecycle:

* **Ephemeral by default.** The generated source is written into an isolated
  temporary scratch directory, executed once with CPU/time/memory caps and a
  sanitized environment (no secrets, no network config), and deleted
  immediately after the run. Unpromoted source is never written into shared
  state.
* **Verified artifacts only.** Every accepted run must produce an independent
  verifiable artifact: a concrete witness, a counterexample, a finite-domain
  exhaust check, or a cross-check against an active backend
  (``translation_parity.py``). Artifacts are re-checked in the parent process.
* **Baked promotion.** Verified hits go through ``working_set.WorkingSetManager``
  and are promoted into ``state/baked_working_set.json`` only after ``N``
  verified hits, semantic-drift checks and paired smoke/parity checks. Eviction
  keeps the adapter rollback pointer untouched and stores only a content digest
  for anti-thrash cooldown.
* **Honest boundaries.** Results carry ``micro_solver_bounded`` /
  ``witness_checked`` / ``boundary_status`` metadata and never claim
  ``kernel_proved`` or ``100%_proved``. ``state/solver_gaps.json`` records
  ``micro_solver_fallback_used: true`` while ``coqc``/``lean``/``isabelle``
  stay marked as unprovisioned external provers.
* **Anti-cheating audit.** Static checks reject hardcoded expected outputs,
  dropped constraints, trivial assertions, forbidden tags and network/file
  access. Runtime mismatches against independent checks or active backends are
  quarantined.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from atomic_state import atomic_write_json
import translation_parity
import working_set

ROOT = Path(__file__).resolve().parent
STATE_RELATIVE = Path("state") / "micro_solver_state.json"
GAPS_RELATIVE = Path("state") / "solver_gaps.json"

HEAVY_PROVER_BACKENDS: Dict[str, str] = {
    "coq": "coqc",
    "coqc": "coqc",
    "lean": "lean",
    "lean4": "lean",
    "isabelle": "isabelle",
    "isabelle_hol": "isabelle",
}
UNPROVISIONED_EXTERNAL_PROVERS: Tuple[str, ...] = ("coqc", "lean", "isabelle")
HEAVY_INSTALL_ESCALATION_KEY = "requires_kernel_checked_proof"

FORBIDDEN_TAGS: Tuple[str, ...] = (
    "100%_proved",
    "kernel_proved",
    "physically_proven_without_testing",
)
ALLOWED_IMPORTS = frozenset(
    {
        "__future__",
        "ast",
        "collections",
        "decimal",
        "fractions",
        "itertools",
        "json",
        "math",
        "sys",
    }
)
FORBIDDEN_CALLS = frozenset(
    {
        "__import__",
        "compile",
        "eval",
        "exec",
        "globals",
        "input",
        "locals",
        "open",
        "vars",
    }
)
FORBIDDEN_ATTRIBUTES = frozenset(
    {
        "chmod",
        "connect",
        "mkdir",
        "makedirs",
        "popen",
        "remove",
        "renamed",
        "rename",
        "replace",
        "rmdir",
        "rmtree",
        "sendall",
        "socket",
        "system",
        "touch",
        "unlink",
        "urlopen",
        "write",
        "write_bytes",
        "write_text",
    }
)
FORBIDDEN_MODULES = frozenset(
    {
        "ctypes",
        "ftplib",
        "http",
        "importlib",
        "io",
        "multiprocessing",
        "os",
        "pathlib",
        "requests",
        "shutil",
        "socket",
        "smtplib",
        "subprocess",
        "telnetlib",
        "threading",
        "urllib",
    }
)

DEFAULT_LIMITS: Dict[str, Any] = {
    "timeout_seconds": 2.0,
    "cpu_seconds": 2,
    "memory_mb": 128.0,
    "max_source_bytes": 8192,
    "max_output_bytes": 16384,
    "max_assignments": 10000,
}

DEFAULT_COUNTERS: Dict[str, int] = {
    "ephemeral_created": 0,
    "ephemeral_destroyed": 0,
    "verified_hits": 0,
    "promotions": 0,
    "quarantined": 0,
    "rejected": 0,
    "counterexample_regressions": 0,
    "parity_checks": 0,
    "parity_mismatches": 0,
    "heavy_install_escalations": 0,
}

DEFAULT_WORKING_SET_CONFIG_KEYS = frozenset(working_set.DEFAULT_CONFIG.keys())


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _sha(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _sha_text(text: str) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def _dedupe(items: Iterable[str]) -> List[str]:
    seen: set[str] = set()
    out: List[str] = []
    for item in items:
        text = str(item)
        if text not in seen:
            seen.add(text)
            out.append(text)
    return out


# ---------------------------------------------------------------------------
# Obligation detection and normalization
# ---------------------------------------------------------------------------


def supported_kind(obligation: Mapping[str, Any]) -> Optional[str]:
    """Return the normalized micro-solver kind for a bounded obligation."""
    raw = str(obligation.get("kind") or "").strip().lower()
    if raw in ("rational", "rational_identity", "exact_fraction", "rational_equation"):
        return "rational_identity"
    if raw in ("linear", "linear_equation", "linear_q", "linear_rational"):
        return "linear_equation"
    if raw in (
        "finite_domain",
        "bounded_finite",
        "finite",
        "smt_lia",
        "cnf_sat",
        "cnf",
        "constraint",
    ):
        return "finite_domain"
    if raw:
        return None
    if "a" in obligation and "b" in obligation and "lhs" not in obligation and "expr" not in obligation:
        return "linear_equation"
    if ("lhs" in obligation or "expr" in obligation) and "rhs" in obligation:
        return "rational_identity"
    if obligation.get("constraints") and (obligation.get("variables") or obligation.get("domain")):
        return "finite_domain"
    return None


def backend_gap(obligation: Mapping[str, Any], registry_snapshot: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Classify whether an obligation hit a heavy-prover or missing-backend gap."""
    backend = str(
        obligation.get("backend")
        or obligation.get("declared_backend")
        or obligation.get("missing_backend")
        or ""
    ).strip().lower()
    if backend in ("true", "yes", "1"):
        backend = ""
    if obligation.get("force_micro_solver"):
        return {"is_gap": True, "backend": backend, "external_prover": HEAVY_PROVER_BACKENDS.get(backend), "reason": "forced_micro_solver"}
    if obligation.get("missing_backend") and not obligation.get("backend"):
        return {"is_gap": True, "backend": "", "external_prover": None, "reason": "missing_backend"}
    snap = dict(registry_snapshot or {})
    entries = snap.get("backends")
    entry: Optional[Mapping[str, Any]] = None
    if isinstance(entries, list):
        for item in entries:
            if isinstance(item, Mapping) and str(item.get("name") or "").strip().lower() == backend:
                entry = item
                break
    else:
        try:
            import solver_registry

            entry = solver_registry.get_backend(backend) if backend else None
        except Exception:
            entry = None
    if backend in HEAVY_PROVER_BACKENDS:
        return {
            "is_gap": True,
            "backend": backend,
            "external_prover": HEAVY_PROVER_BACKENDS[backend],
            "reason": f"external_toolchain_gap:{HEAVY_PROVER_BACKENDS[backend]}",
            "available": bool(entry and entry.get("available")),
        }
    available = bool(entry and entry.get("available"))
    if not backend or entry is None:
        return {"is_gap": True, "backend": backend, "external_prover": None, "reason": "missing_backend", "available": False}
    if not available:
        return {"is_gap": True, "backend": backend, "external_prover": None, "reason": f"backend_unavailable:{backend}", "available": False}
    return {"is_gap": False, "backend": backend, "external_prover": None, "reason": "backend_available", "available": True}


def is_gap_obligation(obligation: Mapping[str, Any], registry_snapshot: Optional[Mapping[str, Any]] = None) -> bool:
    return bool(backend_gap(obligation, registry_snapshot).get("is_gap"))


def obligation_constraints(obligation: Mapping[str, Any]) -> List[str]:
    """Canonical constraint strings that a micro-solver must preserve."""
    raw = obligation.get("constraints")
    explicit = [str(item) for item in raw] if isinstance(raw, (list, tuple)) and raw else []
    kind = supported_kind(obligation)
    if kind == "rational_identity":
        lhs = obligation.get("lhs", obligation.get("expr", ""))
        rhs = obligation.get("rhs", "")
        return explicit or [f"{lhs} == {rhs}"]
    if kind == "linear_equation":
        return explicit or [f"{obligation.get('a', 0)}*x + {obligation.get('b', 0)} == 0"]
    if kind == "finite_domain":
        parts = list(explicit)
        if obligation.get("claim") is not None:
            parts.append(str(obligation.get("claim")))
        return parts
    return explicit


def _effective_max_assignments(obligation: Mapping[str, Any]) -> int:
    raw = obligation.get("max_assignments")
    try:
        if raw is not None:
            return max(1, int(raw))
    except (TypeError, ValueError):
        pass
    return max(1, int(DEFAULT_LIMITS["max_assignments"]))


def _normalize_finite_variables(
    obligation: Mapping[str, Any],
    *,
    max_assignments: Optional[int] = None,
) -> Optional[Dict[str, List[Any]]]:
    raw = obligation.get("variables")
    if raw is None:
        raw = obligation.get("domain")
    bounds = obligation.get("bounds") if isinstance(obligation.get("bounds"), Mapping) else {}
    default_min = -3
    default_max = 3
    result: Dict[str, List[Any]] = {}
    if isinstance(raw, Mapping):
        for name, spec in raw.items():
            key = str(name)
            if isinstance(spec, (list, tuple)):
                result[key] = list(spec)
            elif isinstance(spec, Mapping):
                lo = int(spec.get("min", bounds.get("min", default_min)))
                hi = int(spec.get("max", bounds.get("max", default_max)))
                step = max(1, int(spec.get("step", 1)))
                result[key] = list(range(lo, hi + 1, step))
            else:
                result[key] = [spec]
    elif isinstance(raw, (list, tuple)):
        names = [str(item) for item in raw]
        for name in names:
            spec = bounds.get(name) if isinstance(bounds, Mapping) else None
            if isinstance(spec, (list, tuple)):
                result[name] = list(spec)
            elif isinstance(spec, Mapping):
                lo = int(spec.get("min", default_min))
                hi = int(spec.get("max", default_max))
                step = max(1, int(spec.get("step", 1)))
                result[name] = list(range(lo, hi + 1, step))
            else:
                result[name] = list(range(default_min, default_max + 1))
    else:
        text = " ".join(
            str(item)
            for item in list(obligation.get("constraints") or [])
            + ([obligation.get("claim")] if obligation.get("claim") is not None else [])
        )
        names = sorted(
            {
                token
                for token in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", text)
                if token
                not in {
                    "and",
                    "or",
                    "not",
                    "True",
                    "False",
                    "None",
                    "abs",
                    "min",
                    "max",
                    "int",
                    "Fraction",
                }
            }
        )
        for name in names:
            result[name] = list(range(default_min, default_max + 1))
    if not result:
        return None
    total = 1
    limit = int(max_assignments) if max_assignments is not None else _effective_max_assignments(obligation)
    for values in result.values():
        total *= max(1, len(values))
        if total > limit:
            return None
    return result


def _sanitized_payload(
    obligation: Mapping[str, Any],
    kind: str,
    *,
    max_assignments: Optional[int] = None,
) -> Dict[str, Any]:
    if kind == "finite_domain":
        payload: Dict[str, Any] = {
            "kind": kind,
            "constraints": [str(item) for item in (obligation.get("constraints") or [])],
            "variables": _normalize_finite_variables(
                obligation, max_assignments=max_assignments
            )
            or {},
            "claim": obligation.get("claim"),
        }
        return payload
    payload = {"kind": kind, "constraints": obligation_constraints(obligation)}
    if kind == "rational_identity":
        payload["lhs"] = str(obligation.get("lhs", obligation.get("expr", "")))
        payload["rhs"] = str(obligation.get("rhs", ""))
    elif kind == "linear_equation":
        payload["a"] = obligation.get("a", 0)
        payload["b"] = obligation.get("b", 0)
    return payload


def _spec_for_obligation(obligation: Mapping[str, Any], kind: str) -> Dict[str, Any]:
    payload = _sanitized_payload(obligation, kind)
    spec = {
        "kind": kind,
        "constraints": list(payload.get("constraints") or []),
    }
    for key in ("lhs", "rhs", "a", "b", "variables", "claim"):
        if key in payload:
            spec[key] = payload[key]
    return spec


# ---------------------------------------------------------------------------
# Deterministic synthesis
# ---------------------------------------------------------------------------


_HEADER = '''"""Ephemeral bounded micro-solver generated by micro_solver.py.

Deterministic, self-contained, stdlib-only checker. No network access and no
arbitrary file access. Results are bounded micro-solver artifacts and are not
kernel-checked proofs.
"""
import ast
import itertools
import json
import sys
from fractions import Fraction
'''

_RATIONAL_HELPER = r'''
def _eval_expr(text):
    def visit(node):
        if isinstance(node, ast.Expression):
            return visit(node.body)
        if isinstance(node, ast.Constant):
            return Fraction(str(node.value))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -visit(node.operand)
        if isinstance(node, ast.BinOp):
            left, right = visit(node.left), visit(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                return left / right
            if isinstance(node.op, ast.Pow):
                return left ** int(right)
        raise ValueError("unsupported exact expression node: " + type(node).__name__)
    return visit(ast.parse(str(text), mode="eval"))
'''

_FINITE_EVAL_HELPER = r'''
def _eval_expr(text, env):
    def visit(node):
        if isinstance(node, ast.Expression):
            return visit(node.body)
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            return env[node.id]
        if isinstance(node, ast.UnaryOp):
            value = visit(node.operand)
            if isinstance(node.op, ast.USub):
                return -value
            if isinstance(node.op, ast.UAdd):
                return +value
            if isinstance(node.op, ast.Not):
                return not value
        if isinstance(node, ast.BinOp):
            left, right = visit(node.left), visit(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                return left / right
            if isinstance(node.op, ast.FloorDiv):
                return left // right
            if isinstance(node.op, ast.Mod):
                return left % right
        if isinstance(node, ast.BoolOp):
            values = [bool(visit(value)) for value in node.values]
            if isinstance(node.op, ast.And):
                return all(values)
            if isinstance(node.op, ast.Or):
                return any(values)
        if isinstance(node, ast.Compare):
            left = visit(node.left)
            for op, comparator in zip(node.ops, node.comparators):
                right = visit(comparator)
                if isinstance(op, ast.Eq):
                    ok = left == right
                elif isinstance(op, ast.NotEq):
                    ok = left != right
                elif isinstance(op, ast.Lt):
                    ok = left < right
                elif isinstance(op, ast.LtE):
                    ok = left <= right
                elif isinstance(op, ast.Gt):
                    ok = left > right
                elif isinstance(op, ast.GtE):
                    ok = left >= right
                else:
                    raise ValueError("unsupported comparison")
                if not ok:
                    return False
                left = right
            return True
        raise ValueError("unsupported bounded expression node: " + type(node).__name__)
    return visit(ast.parse(str(text), mode="eval"))
'''

_MAIN_BLOCK = r'''
if __name__ == "__main__":
    data = json.load(sys.stdin)
    result = solve(data)
    print(json.dumps(result, sort_keys=True))
'''

_SANDBOX_RUNNER = r'''import importlib.util
import json
import sys

spec = importlib.util.spec_from_file_location("sask_micro_candidate", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
data = json.load(sys.stdin)
result = module.solve(data)
print("@@SASK_MICRO@@" + json.dumps(result, sort_keys=True, default=str))
'''


def synthesize_micro_solver(obligation: Mapping[str, Any]) -> Optional[str]:
    """Synthesize deterministic stdlib-only source for a bounded obligation."""
    kind = supported_kind(obligation)
    if kind is None:
        return None
    constraints = obligation_constraints(obligation)
    if kind == "rational_identity":
        source = _HEADER + _RATIONAL_HELPER
        source += f"\nCONSTRAINTS = {constraints!r}\n\n"
        source += r'''
def solve(payload):
    assert isinstance(payload, dict)
    left = _eval_expr(payload.get("lhs", payload.get("expr", "")))
    right = _eval_expr(payload.get("rhs", ""))
    if left == right:
        return {
            "outcome": "proved",
            "witness": {"lhs": str(left), "rhs": str(right)},
            "artifact": {"kind": "witness", "checked": True},
        }
    return {
        "outcome": "disproved_with_counterexample",
        "counterexample": {"lhs": str(left), "rhs": str(right)},
        "artifact": {"kind": "counterexample", "checked": True},
    }


def verify_artifact(payload, result):
    if not isinstance(result, dict):
        return False
    left = _eval_expr(payload.get("lhs", payload.get("expr", "")))
    right = _eval_expr(payload.get("rhs", ""))
    outcome = result.get("outcome")
    if left == right:
        witness = result.get("witness")
        return outcome == "proved" and isinstance(witness, dict) and witness.get("lhs") == str(left) and witness.get("rhs") == str(right)
    counterexample = result.get("counterexample")
    return outcome == "disproved_with_counterexample" and isinstance(counterexample, dict) and counterexample.get("lhs") == str(left) and counterexample.get("rhs") == str(right)
'''
        return source + _MAIN_BLOCK
    if kind == "linear_equation":
        source = _HEADER
        source += f"\nCONSTRAINTS = {constraints!r}\n\n"
        source += r'''
def _as_fraction(value):
    if isinstance(value, bool):
        raise ValueError("bool is not a number")
    if isinstance(value, (int, str)):
        return Fraction(value)
    if isinstance(value, float):
        return Fraction(str(value))
    raise ValueError("unsupported numeric type")


def solve(payload):
    assert isinstance(payload, dict)
    try:
        a = _as_fraction(payload.get("a", 0))
        b = _as_fraction(payload.get("b", 0))
    except (ValueError, ZeroDivisionError) as exc:
        return {"outcome": "out_of_fragment", "reason": str(exc), "boundary_status": "beyond_micro_solver_bounds"}
    if a == 0:
        if b == 0:
            return {"outcome": "unknown_undecidable", "reason": "identity_no_unique_witness", "boundary_status": "beyond_micro_solver_bounds"}
        return {
            "outcome": "disproved_with_counterexample",
            "counterexample": {"a": str(a), "b": str(b)},
            "artifact": {"kind": "counterexample", "checked": True},
        }
    witness = -b / a
    return {
        "outcome": "proved",
        "witness": {"x": str(witness)},
        "artifact": {"kind": "witness", "checked": True},
    }


def verify_artifact(payload, result):
    if not isinstance(result, dict):
        return False
    try:
        a = _as_fraction(payload.get("a", 0))
        b = _as_fraction(payload.get("b", 0))
    except (ValueError, ZeroDivisionError):
        return False
    if a == 0:
        return result.get("outcome") == "disproved_with_counterexample"
    try:
        x = _as_fraction((result.get("witness") or {}).get("x"))
    except (ValueError, ZeroDivisionError, AttributeError):
        return False
    return result.get("outcome") == "proved" and a * x + b == 0
'''
        return source + _MAIN_BLOCK
    if kind == "finite_domain":
        source = _HEADER + _FINITE_EVAL_HELPER
        source += f"\nCONSTRAINTS = {constraints!r}\n\n"
        source += r'''
def solve(payload):
    assert isinstance(payload, dict)
    variables = payload.get("variables") or {}
    constraints = payload.get("constraints") or []
    claim = payload.get("claim")
    names = list(variables.keys())
    if not names:
        return {"outcome": "out_of_fragment", "reason": "no_finite_variables", "boundary_status": "beyond_micro_solver_bounds"}
    total = 1
    for name in names:
        total *= max(1, len(variables[name]))
    if total > 10000:
        return {"outcome": "out_of_fragment", "reason": "domain_too_large", "boundary_status": "beyond_micro_solver_bounds"}
    checked = 0
    satisfying = 0
    first = None
    for values in itertools.product(*[variables[name] for name in names]):
        env = dict(zip(names, values))
        checked += 1
        if all(bool(_eval_expr(item, env)) for item in constraints):
            satisfying += 1
            if first is None:
                first = dict(env)
            if claim is not None and not bool(_eval_expr(claim, env)):
                return {
                    "outcome": "disproved_with_counterexample",
                    "counterexample": dict(env),
                    "artifact": {"kind": "counterexample", "checked": True},
                    "assignments_checked": checked,
                }
    return {
        "outcome": "proved",
        "witness": first,
        "exhaust": {
            "variables": names,
            "assignments_checked": checked,
            "domain_size": total,
            "satisfying_assignments": satisfying,
            "complete": checked == total,
        },
        "artifact": {"kind": "exhaust", "checked": True},
    }


def verify_artifact(payload, result):
    if not isinstance(result, dict):
        return False
    variables = payload.get("variables") or {}
    constraints = payload.get("constraints") or []
    claim = payload.get("claim")
    names = list(variables.keys())
    if not names:
        return False
    if result.get("outcome") == "disproved_with_counterexample":
        counterexample = result.get("counterexample")
        if not isinstance(counterexample, dict):
            return False
        env = {name: counterexample.get(name) for name in names}
        if any(env[name] not in variables[name] for name in names):
            return False
        if not all(bool(_eval_expr(item, env)) for item in constraints):
            return False
        return claim is None or not bool(_eval_expr(claim, env))
    if result.get("outcome") == "proved":
        exhaust = result.get("exhaust")
        if not isinstance(exhaust, dict) or not exhaust.get("complete"):
            return False
        total = 1
        for name in names:
            total *= max(1, len(variables[name]))
        return int(exhaust.get("assignments_checked", -1)) == total
    return False
'''
        return source + _MAIN_BLOCK
    return None


# ---------------------------------------------------------------------------
# Anti-cheating static audit
# ---------------------------------------------------------------------------


def _return_has_outcome_literal(node: ast.Return) -> bool:
    value = node.value
    if isinstance(value, ast.Dict):
        for key in value.keys:
            if isinstance(key, ast.Constant) and key.value == "outcome":
                return True
    return False


def audit_source(source: str, obligation: Mapping[str, Any]) -> List[str]:
    """Return anti-cheating violation codes for a candidate solver source."""
    violations: List[str] = []
    text = str(source or "")
    if not text.strip():
        return ["missing_source"]
    if len(text.encode("utf-8")) > int(DEFAULT_LIMITS["max_source_bytes"]):
        violations.append("source_too_large")
    for tag in FORBIDDEN_TAGS:
        if tag in text:
            violations.append("forbidden_assurance_tag")
    try:
        tree = ast.parse(text)
    except SyntaxError:
        violations.append("syntax_error")
        return _dedupe(violations)
    constraints = obligation_constraints(obligation)
    for item in constraints:
        if str(item) not in text:
            violations.append("dropped_constraints")
            break
    solve_functions: List[ast.FunctionDef] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = str(alias.name).split(".")[0]
                if root in FORBIDDEN_MODULES or root not in ALLOWED_IMPORTS:
                    violations.append("forbidden_import")
        elif isinstance(node, ast.ImportFrom):
            root = str(node.module or "").split(".")[0]
            if root in FORBIDDEN_MODULES or root not in ALLOWED_IMPORTS:
                violations.append("forbidden_import")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in FORBIDDEN_CALLS:
                violations.append("forbidden_call")
            elif isinstance(node.func, ast.Attribute) and node.func.attr in FORBIDDEN_ATTRIBUTES:
                violations.append("forbidden_attribute")
        elif isinstance(node, ast.Attribute):
            if node.attr in FORBIDDEN_ATTRIBUTES:
                violations.append("forbidden_attribute")
        elif isinstance(node, ast.Assert):
            test = node.test
            if isinstance(test, ast.Constant) and bool(test.value):
                violations.append("weakened_assertion")
            elif isinstance(test, ast.Compare) and isinstance(test.left, ast.Constant) and isinstance(test.left.value, bool):
                violations.append("weakened_assertion")
        elif isinstance(node, ast.FunctionDef):
            if node.name == "solve":
                solve_functions.append(node)
            if node.name in ("verify_artifact", "verify", "check_witness"):
                body = [
                    stmt
                    for stmt in node.body
                    if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant))
                ]
                if (
                    len(body) == 1
                    and isinstance(body[0], ast.Return)
                    and isinstance(body[0].value, ast.Constant)
                    and bool(body[0].value.value)
                ):
                    violations.append("weakened_assertion")
    if not solve_functions:
        violations.append("missing_entrypoint")
    for fn in solve_functions:
        uses_payload = any(
            isinstance(node, ast.Name) and node.id in ("payload", "data", "task")
            for node in ast.walk(fn)
        )
        returns = [node for node in ast.walk(fn) if isinstance(node, ast.Return)]
        if any(_return_has_outcome_literal(node) for node in returns) and not uses_payload:
            violations.append("hardcoded_expected_output")
    return _dedupe(violations)


# ---------------------------------------------------------------------------
# Parent-side exact evaluation and artifact verification
# ---------------------------------------------------------------------------


def _eval_fraction_expr(text: str, env: Optional[Mapping[str, Any]] = None) -> Any:
    env = dict(env or {})

    def visit(node: Any) -> Any:
        if isinstance(node, ast.Expression):
            return visit(node.body)
        if isinstance(node, ast.Constant):
            return Fraction(str(node.value))
        if isinstance(node, ast.Name):
            return env[node.id]
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -visit(node.operand)
        if isinstance(node, ast.BinOp):
            left, right = visit(node.left), visit(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                return left / right
            if isinstance(node.op, ast.Pow):
                return left ** int(right)
        raise ValueError(f"unsupported exact expression node: {type(node).__name__}")

    return visit(ast.parse(str(text), mode="eval"))


def _eval_bounded_expr(text: str, env: Mapping[str, Any]) -> Any:
    def visit(node: Any) -> Any:
        if isinstance(node, ast.Expression):
            return visit(node.body)
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            return env[node.id]
        if isinstance(node, ast.UnaryOp):
            value = visit(node.operand)
            if isinstance(node.op, ast.USub):
                return -value
            if isinstance(node.op, ast.UAdd):
                return +value
            if isinstance(node.op, ast.Not):
                return not value
        if isinstance(node, ast.BinOp):
            left, right = visit(node.left), visit(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                return left / right
            if isinstance(node.op, ast.FloorDiv):
                return left // right
            if isinstance(node.op, ast.Mod):
                return left % right
        if isinstance(node, ast.BoolOp):
            values = [bool(visit(value)) for value in node.values]
            if isinstance(node.op, ast.And):
                return all(values)
            if isinstance(node.op, ast.Or):
                return any(values)
        if isinstance(node, ast.Compare):
            left = visit(node.left)
            for op, comparator in zip(node.ops, node.comparators):
                right = visit(comparator)
                if isinstance(op, ast.Eq):
                    ok = left == right
                elif isinstance(op, ast.NotEq):
                    ok = left != right
                elif isinstance(op, ast.Lt):
                    ok = left < right
                elif isinstance(op, ast.LtE):
                    ok = left <= right
                elif isinstance(op, ast.Gt):
                    ok = left > right
                elif isinstance(op, ast.GtE):
                    ok = left >= right
                else:
                    raise ValueError("unsupported comparison")
                if not ok:
                    return False
                left = right
            return True
        raise ValueError(f"unsupported bounded expression node: {type(node).__name__}")

    return visit(ast.parse(str(text), mode="eval"))


def _finite_expected(obligation: Mapping[str, Any]) -> Dict[str, Any]:
    variables = _normalize_finite_variables(obligation)
    if not variables:
        return {"outcome": "out_of_fragment", "reason": "no_finite_variables"}
    constraints = [str(item) for item in (obligation.get("constraints") or [])]
    claim = obligation.get("claim")
    names = list(variables.keys())
    total = 1
    for name in names:
        total *= max(1, len(variables[name]))
    if total > _effective_max_assignments(obligation):
        return {"outcome": "out_of_fragment", "reason": "domain_too_large"}
    import itertools

    checked = 0
    satisfying = 0
    first = None
    for values in itertools.product(*[variables[name] for name in names]):
        env = dict(zip(names, values))
        checked += 1
        if all(bool(_eval_bounded_expr(item, env)) for item in constraints):
            satisfying += 1
            if first is None:
                first = dict(env)
            if claim is not None and not bool(_eval_bounded_expr(str(claim), env)):
                return {
                    "outcome": "disproved_with_counterexample",
                    "counterexample": dict(env),
                    "assignments_checked": checked,
                    "domain_size": total,
                }
    return {
        "outcome": "proved",
        "witness": first,
        "assignments_checked": checked,
        "satisfying_assignments": satisfying,
        "domain_size": total,
    }


def _has_nonempty_counterexample(value: Any) -> bool:
    return isinstance(value, Mapping) and bool(value)


def verify_artifact_result(
    obligation: Mapping[str, Any],
    kind: str,
    candidate: Mapping[str, Any],
) -> Dict[str, Any]:
    """Independently verify a micro-solver artifact in the parent process."""
    if not isinstance(candidate, Mapping):
        return {"ok": False, "reason": "verification_failed", "detail": "result_not_mapping"}
    outcome = str(candidate.get("outcome") or "")
    if outcome not in ("proved", "disproved_with_counterexample"):
        return {
            "ok": False,
            "reason": "verification_failed",
            "detail": f"non_decisive_outcome:{outcome}",
        }
    if kind == "rational_identity":
        try:
            left = _eval_fraction_expr(str(obligation.get("lhs", obligation.get("expr", ""))))
            right = _eval_fraction_expr(str(obligation.get("rhs", "")))
        except Exception as exc:
            return {"ok": False, "reason": "verification_failed", "detail": f"eval_error:{type(exc).__name__}"}
        expected_outcome = "proved" if left == right else "disproved_with_counterexample"
        if outcome != expected_outcome:
            return {"ok": False, "reason": "parity_mismatch", "detail": "independent_exact_disagrees"}
        if outcome == "proved":
            witness = candidate.get("witness")
            if not isinstance(witness, Mapping):
                return {"ok": False, "reason": "missing_verifiable_artifact", "detail": "witness_missing"}
            if "lhs" in witness and "rhs" in witness:
                try:
                    if Fraction(str(witness.get("lhs"))) != left or Fraction(str(witness.get("rhs"))) != right:
                        return {"ok": False, "reason": "parity_mismatch", "detail": "witness_mismatch"}
                except Exception:
                    return {"ok": False, "reason": "parity_mismatch", "detail": "witness_unparseable"}
            return {"ok": True, "artifact_kind": "witness", "witness_checked": True}
        if not _has_nonempty_counterexample(candidate.get("counterexample")):
            return {"ok": False, "reason": "missing_verifiable_artifact", "detail": "counterexample_missing"}
        return {"ok": True, "artifact_kind": "counterexample", "witness_checked": False}
    if kind == "linear_equation":
        try:
            a = _eval_fraction_expr(str(obligation.get("a", 0)))
            b = _eval_fraction_expr(str(obligation.get("b", 0)))
        except Exception as exc:
            return {"ok": False, "reason": "verification_failed", "detail": f"eval_error:{type(exc).__name__}"}
        if a == 0:
            expected_outcome = "disproved_with_counterexample" if b != 0 else "unknown_undecidable"
            if expected_outcome == "unknown_undecidable":
                return {"ok": False, "reason": "verification_failed", "detail": "identity_obligation"}
        else:
            expected_outcome = "proved"
        if outcome != expected_outcome:
            return {"ok": False, "reason": "parity_mismatch", "detail": "independent_exact_disagrees"}
        if outcome == "proved":
            witness = candidate.get("witness")
            if not isinstance(witness, Mapping) or "x" not in witness:
                return {"ok": False, "reason": "missing_verifiable_artifact", "detail": "witness_missing"}
            try:
                x = Fraction(str(witness.get("x")))
            except Exception:
                return {"ok": False, "reason": "parity_mismatch", "detail": "witness_unparseable"}
            if a * x + b != 0:
                return {"ok": False, "reason": "parity_mismatch", "detail": "witness_substitution_failed"}
            return {"ok": True, "artifact_kind": "witness", "witness_checked": True}
        if not _has_nonempty_counterexample(candidate.get("counterexample")):
            return {"ok": False, "reason": "missing_verifiable_artifact", "detail": "counterexample_missing"}
        return {"ok": True, "artifact_kind": "counterexample", "witness_checked": False}
    if kind == "finite_domain":
        expected = _finite_expected(obligation)
        if expected.get("outcome") not in ("proved", "disproved_with_counterexample"):
            return {"ok": False, "reason": "verification_failed", "detail": str(expected.get("reason") or "boundary")}
        if outcome != expected["outcome"]:
            return {"ok": False, "reason": "parity_mismatch", "detail": "independent_exhaust_disagrees"}
        if outcome == "disproved_with_counterexample":
            counterexample = candidate.get("counterexample")
            if not isinstance(counterexample, Mapping):
                return {"ok": False, "reason": "missing_verifiable_artifact", "detail": "counterexample_missing"}
            variables = _normalize_finite_variables(obligation) or {}
            names = list(variables.keys())
            if any(counterexample.get(name) not in variables[name] for name in names):
                return {"ok": False, "reason": "parity_mismatch", "detail": "counterexample_out_of_domain"}
            constraints = [str(item) for item in (obligation.get("constraints") or [])]
            claim = obligation.get("claim")
            try:
                if not all(bool(_eval_bounded_expr(item, dict(counterexample))) for item in constraints):
                    return {"ok": False, "reason": "parity_mismatch", "detail": "counterexample_violates_constraints"}
                if claim is not None and bool(_eval_bounded_expr(str(claim), dict(counterexample))):
                    return {"ok": False, "reason": "parity_mismatch", "detail": "counterexample_does_not_violate_claim"}
            except Exception as exc:
                return {"ok": False, "reason": "verification_failed", "detail": f"eval_error:{type(exc).__name__}"}
            return {"ok": True, "artifact_kind": "counterexample", "witness_checked": False}
        exhaust = candidate.get("exhaust")
        if not isinstance(exhaust, Mapping) or not exhaust.get("complete"):
            return {"ok": False, "reason": "missing_verifiable_artifact", "detail": "exhaust_missing"}
        if int(exhaust.get("assignments_checked", -1)) != int(expected.get("domain_size", -2)):
            return {"ok": False, "reason": "parity_mismatch", "detail": "exhaust_count_mismatch"}
        if int(exhaust.get("satisfying_assignments", -1)) != int(expected.get("satisfying_assignments", -2)):
            return {"ok": False, "reason": "parity_mismatch", "detail": "exhaust_satisfy_mismatch"}
        return {"ok": True, "artifact_kind": "exhaust", "witness_checked": True}
    return {"ok": False, "reason": "verification_failed", "detail": f"unsupported_kind:{kind}"}


# ---------------------------------------------------------------------------
# Cross-check against active backends (translation_parity)
# ---------------------------------------------------------------------------


def _task_for_parity(obligation: Mapping[str, Any], kind: str) -> Optional[Dict[str, Any]]:
    if kind == "rational_identity":
        return {
            "id": str(obligation.get("id") or "micro_solver_task"),
            "kind": "rational_identity",
            "expr": str(obligation.get("lhs", obligation.get("expr", ""))),
            "rhs": str(obligation.get("rhs", "")),
        }
    return None


def cross_check_active_backends(
    obligation: Mapping[str, Any],
    kind: str,
    outcome: str,
    *,
    evaluators: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Cross-check the micro-solver outcome against active backend evaluators."""
    task = _task_for_parity(obligation, kind)
    if task is None:
        return {
            "ok": True,
            "checked": [],
            "decisive": {},
            "note": "independent_artifact_check_only",
        }
    table: Dict[str, Any] = {}
    if evaluators is not None:
        table.update(dict(evaluators))
    else:
        for name, evaluator in translation_parity.BACKEND_EVALUATORS.items():
            try:
                available = translation_parity._backend_available(name)
            except Exception:
                available = False
            if available:
                table[name] = evaluator
    decisive: Dict[str, str] = {}
    mismatches: List[str] = []
    for name, evaluator in sorted(table.items()):
        try:
            result = dict(evaluator(dict(task)) or {})
        except Exception as exc:  # pragma: no cover - defensive
            result = {"outcome": "out_of_fragment", "unavailable": True, "reason": f"backend_error:{type(exc).__name__}"}
        backend_outcome = str(result.get("outcome") or "")
        if result.get("unavailable") or backend_outcome not in (
            "proved",
            "disproved_with_counterexample",
        ):
            continue
        decisive[name] = backend_outcome
        if backend_outcome != outcome:
            mismatches.append(f"{name}:{backend_outcome}!={outcome}")
    ok = not mismatches
    return {
        "ok": ok,
        "checked": sorted(table.keys()),
        "decisive": decisive,
        "mismatches": mismatches,
        "reason": "consistent" if ok else "parity_mismatch",
    }


# ---------------------------------------------------------------------------
# Sandboxed execution
# ---------------------------------------------------------------------------


def _sandbox_env(scratch: str) -> Dict[str, str]:
    env: Dict[str, str] = {
        "HOME": scratch,
        "TEMP": scratch,
        "TMP": scratch,
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
    }
    for key in ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC"):
        value = os.environ.get(key)
        if value:
            env[key] = value
    return env


def _resource_limiter(cpu_seconds: int, memory_mb: float):
    try:
        import resource
    except Exception:
        return None

    def _limit() -> None:  # pragma: no cover - POSIX only
        try:
            cpu = max(1, int(cpu_seconds))
            resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
        except Exception:
            pass
        try:
            memory_bytes = max(1, int(float(memory_mb) * 1024 * 1024))
            resource.setrlimit(resource.RLIMIT_AS, (memory_bytes, memory_bytes))
        except Exception:
            pass
        try:
            resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
        except Exception:
            pass

    return _limit


def _run_subprocess(
    cmd: Sequence[str],
    *,
    input_text: str,
    timeout: float,
    cwd: str,
    env: Mapping[str, str],
    preexec_fn: Optional[Any] = None,
) -> subprocess.CompletedProcess:
    kwargs: Dict[str, Any] = {
        "input": input_text,
        "text": True,
        "capture_output": True,
        "timeout": timeout,
        "cwd": cwd,
        "env": dict(env),
    }
    if os.name != "nt" and preexec_fn is not None:
        kwargs["preexec_fn"] = preexec_fn
    return subprocess.run(list(cmd), **kwargs)


def run_in_sandbox(
    source: str,
    payload: Mapping[str, Any],
    *,
    limits: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Run one ephemeral solver in an isolated scratch directory, then delete it."""
    limits_cfg = dict(DEFAULT_LIMITS)
    if limits:
        limits_cfg.update(dict(limits))
    scratch = tempfile.mkdtemp(prefix="sask-micro-")
    script = Path(scratch) / "solver.py"
    runner = Path(scratch) / "_runner.py"
    started = _utc_now()
    try:
        script.write_text(source, encoding="utf-8")
        runner.write_text(_SANDBOX_RUNNER, encoding="utf-8")
        cmd = [sys.executable, "-I", str(runner), str(script)]
        env = _sandbox_env(scratch)
        limiter = _resource_limiter(
            int(limits_cfg.get("cpu_seconds", 2)),
            float(limits_cfg.get("memory_mb", 128.0)),
        )
        completed = _run_subprocess(
            cmd,
            input_text=json.dumps(dict(payload), sort_keys=True, default=str),
            timeout=float(limits_cfg.get("timeout_seconds", 2.0)),
            cwd=scratch,
            env=env,
            preexec_fn=limiter,
        )
        stdout = str(completed.stdout or "")
        stderr = str(completed.stderr or "")
        if len(stdout.encode("utf-8")) > int(limits_cfg.get("max_output_bytes", 16384)):
            return {"ok": False, "reason": "output_too_large", "ephemeral_created": True, "ephemeral_destroyed": True}
        if completed.returncode != 0:
            return {
                "ok": False,
                "reason": "solver_process_error",
                "returncode": completed.returncode,
                "stderr_type": stderr.strip().splitlines()[-1][:120] if stderr.strip() else "",
                "ephemeral_created": True,
                "ephemeral_destroyed": True,
            }
        payload_text = stdout
        for line in reversed(stdout.splitlines()):
            if line.startswith("@@SASK_MICRO@@"):
                payload_text = line[len("@@SASK_MICRO@@") :]
                break
        try:
            parsed = json.loads(payload_text)
        except ValueError:
            return {"ok": False, "reason": "invalid_json_artifact", "ephemeral_created": True, "ephemeral_destroyed": True}
        return {
            "ok": True,
            "result": parsed,
            "started_at": started,
            "ephemeral_created": True,
            "ephemeral_destroyed": True,
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "timeout", "ceiling_reason": "compute_budget", "ephemeral_created": True, "ephemeral_destroyed": True}
    except Exception as exc:  # pragma: no cover - defensive
        return {
            "ok": False,
            "reason": f"sandbox_error:{type(exc).__name__}",
            "ephemeral_created": True,
            "ephemeral_destroyed": True,
        }
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


# ---------------------------------------------------------------------------
# Micro-solver state and honest gap recording
# ---------------------------------------------------------------------------


def _default_state() -> Dict[str, Any]:
    return {
        "version": 1,
        "schema_version": 1,
        "updated_at": None,
        "counters": dict(DEFAULT_COUNTERS),
        "assurance_tags_emitted": {},
        "records": {},
        "last_result": None,
    }


def _load_state(root: Path) -> Dict[str, Any]:
    path = root / STATE_RELATIVE
    payload: Dict[str, Any] = {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            payload = raw
    except (OSError, ValueError, TypeError):
        payload = {}
    state = _default_state()
    if payload:
        state.update(payload)
        counters = dict(DEFAULT_COUNTERS)
        if isinstance(state.get("counters"), Mapping):
            counters.update({str(k): int(v or 0) for k, v in state["counters"].items()})
        state["counters"] = counters
        if not isinstance(state.get("assurance_tags_emitted"), dict):
            state["assurance_tags_emitted"] = {}
        if not isinstance(state.get("records"), dict):
            state["records"] = {}
    return state


def _forbidden_runtime_tags(value: Any) -> List[str]:
    hits: List[str] = []
    text = json.dumps(value, sort_keys=True, default=str)
    for tag in FORBIDDEN_TAGS:
        if tag in text:
            hits.append(tag)
    return hits


def record_micro_solver_fallback(
    repo_root: Optional[Path | str],
    obligation: Mapping[str, Any],
    result: Mapping[str, Any],
) -> Dict[str, Any]:
    """Record honest fallback metadata in ``state/solver_gaps.json`` in place."""
    root = Path(repo_root) if repo_root is not None else ROOT
    path = root / GAPS_RELATIVE
    payload: Dict[str, Any] = {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            payload = raw
    except (OSError, ValueError, TypeError):
        payload = {}
    if not payload:
        payload = {"version": 1, "capped": 120, "gaps": [], "updated_at": None}
    gaps = payload.get("gaps") if isinstance(payload.get("gaps"), list) else []
    backend = str(obligation.get("backend") or obligation.get("declared_backend") or "").strip().lower()
    domain = str(obligation.get("domain") or "micro_solver")
    variant = str(obligation.get("variant") or "bounded_obligation")
    key = f"{domain}|{variant}"
    external = HEAVY_PROVER_BACKENDS.get(backend)
    now = _utc_now()
    matched: Optional[Dict[str, Any]] = None
    for item in gaps:
        if not isinstance(item, dict):
            continue
        item_key = str(item.get("key") or f"{item.get('domain')}|{item.get('variant')}")
        if item_key == key or (
            backend
            and str(item.get("backend") or "").strip().lower() == backend
            and str(item.get("domain") or "") == domain
        ):
            matched = item
            break
    if matched is None:
        matched = {
            "key": key,
            "domain": domain,
            "variant": variant,
            "backend": backend or None,
            "reason": (
                f"external_toolchain_missing:{external}"
                if external
                else ("missing_backend" if not backend else f"backend_unavailable:{backend}")
            ),
            "actionable": True,
            "detections": 1,
            "first_seen": now,
            "last_seen": now,
            "synthesized": False,
        }
        gaps.append(matched)
    matched["micro_solver_fallback_used"] = True
    matched["last_seen"] = now
    matched["micro_solver_assurance_tags"] = list(result.get("assurance_tags") or [])
    matched["micro_solver_boundary_status"] = result.get("boundary_status")
    matched["micro_solver_bounded"] = bool(result.get("micro_solver_bounded", False))
    if external:
        matched["external_prover"] = external
        matched["external_prover_provisioned"] = False
        matched["kernel_proof_claimed"] = False
        if not correlated_external_reason(str(matched.get("reason") or ""), external):
            matched.setdefault("external_prover_reason", "external_toolchain_missing:" + external)
    counters = dict(payload.get("escalation_counters") or {})
    requires_kernel = bool(
        obligation.get("requires_kernel_proof")
        or obligation.get("requires_kernel_checked_proof")
    )
    beyond_bounds = (
        not bool(result.get("micro_solver_bounded"))
        or str(result.get("outcome") or "") in ("out_of_fragment", "timeout", "unknown_undecidable")
    )
    escalation_increment = 0
    if requires_kernel and beyond_bounds:
        counters[HEAVY_INSTALL_ESCALATION_KEY] = int(counters.get(HEAVY_INSTALL_ESCALATION_KEY, 0) or 0) + 1
        escalation_increment = 1
    payload["gaps"] = gaps
    payload["escalation_counters"] = counters
    payload["micro_solver_fallback_used"] = True
    existing_provers = payload.get("unprovisioned_external_provers")
    provers = list(existing_provers) if isinstance(existing_provers, list) else []
    for name in UNPROVISIONED_EXTERNAL_PROVERS:
        if name not in provers:
            provers.append(name)
    payload["unprovisioned_external_provers"] = provers
    payload["updated_at"] = now
    atomic_write_json(path, payload, indent=2, sort_keys=True)
    return {
        "recorded": True,
        "path": GAPS_RELATIVE.as_posix(),
        "key": key,
        "micro_solver_fallback_used": True,
        "escalation_increment": escalation_increment,
        "escalation_counters": counters,
    }


def correlated_external_reason(reason: str, external: str) -> bool:
    return external in reason or reason.startswith("external_toolchain_missing")


# ---------------------------------------------------------------------------
# Manager (ephemeral + baked lifecycle through working_set)
# ---------------------------------------------------------------------------


class MicroSolverManager:
    """Run bounded micro-solvers with verified-artifact lifecycle controls."""

    def __init__(
        self,
        repo_root: Optional[Path | str] = None,
        *,
        config: Optional[Mapping[str, Any]] = None,
        parity_checker: Optional[Any] = None,
        dry_run: bool = False,
    ) -> None:
        self.repo_root = Path(repo_root) if repo_root is not None else ROOT
        self.config: Dict[str, Any] = dict(config or {})
        limits = dict(DEFAULT_LIMITS)
        if isinstance(self.config.get("limits"), Mapping):
            limits.update(dict(self.config["limits"]))
        for key in ("timeout_seconds", "cpu_seconds", "memory_mb", "max_assignments"):
            if key in self.config:
                limits[key] = self.config[key]
        self.limits = limits
        ws_config = {k: v for k, v in self.config.items() if k in DEFAULT_WORKING_SET_CONFIG_KEYS}
        self.ws = working_set.WorkingSetManager(
            self.repo_root,
            config=ws_config or None,
            dry_run=dry_run,
            parity_checker=parity_checker,
        )
        self.state = _load_state(self.repo_root)

    # ------------------------------------------------------------------
    # State helpers
    # ------------------------------------------------------------------

    def _bump(self, key: str, amount: int = 1) -> int:
        counters = self.state.setdefault("counters", dict(DEFAULT_COUNTERS))
        counters[key] = int(counters.get(key, 0) or 0) + int(amount)
        return counters[key]

    def _save_state(self, result: Optional[Mapping[str, Any]] = None) -> None:
        self.state["updated_at"] = _utc_now()
        if result is not None:
            self.state["last_result"] = {
                key: result.get(key)
                for key in (
                    "outcome",
                    "boundary_status",
                    "assurance_tags",
                    "micro_solver_bounded",
                    "verified",
                    "reason",
                )
            }
        atomic_write_json(self.repo_root / STATE_RELATIVE, self.state, indent=2, sort_keys=True)

    def _record_tags(self, tags: Iterable[str]) -> None:
        buckets = self.state.setdefault("assurance_tags_emitted", {})
        for tag in tags:
            key = str(tag)
            buckets[key] = int(buckets.get(key, 0) or 0) + 1

    def _record_for(self, signature: str) -> Dict[str, Any]:
        records = self.state.setdefault("records", {})
        record = records.get(signature)
        if not isinstance(record, dict):
            record = {
                "hit_count": 0,
                "counterexample_regressions": 0,
                "parity_ok": True,
                "promoted": False,
                "last_outcome": None,
                "outcomes": [],
            }
            records[signature] = record
        return record

    # ------------------------------------------------------------------
    # Capability construction
    # ------------------------------------------------------------------

    def _capability(
        self,
        obligation: Mapping[str, Any],
        kind: str,
        source: str,
        *,
        regressions: int = 0,
        parity_ok: bool = True,
        paired_parity_ok: bool = True,
        assurance_tags: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        spec = _spec_for_obligation(obligation, kind)
        source_digest = _sha_text(source)
        signature_seed = _sha({"spec": spec, "source_digest": source_digest})
        capability_id = f"micro:{signature_seed[:16]}"
        constraints = obligation_constraints(obligation)
        axioms = obligation.get("axioms") or ["classical_logic"]
        if isinstance(axioms, str):
            axioms = [axioms]
        physical = _physical_required(obligation, kind)
        unit_signature = obligation.get("unit_signature") or ("pint_unavailable" if physical else "dimensionless")
        capability: Dict[str, Any] = {
            "id": capability_id,
            "kind": "micro_solver",
            "spec": spec,
            "payload": {
                "kind": kind,
                "spec": spec,
                "source_digest": source_digest,
                "micro_solver_bounded": True,
            },
            "logic_system": str(obligation.get("logic_system") or "bounded finite exact arithmetic (micro-solver)"),
            "axioms": list(axioms),
            "constraints": list(constraints),
            "unit_signature": str(unit_signature),
            "counterexample_regressions": int(regressions),
            "parity_ok": bool(parity_ok),
            "paired_parity_ok": bool(paired_parity_ok),
            "micro_solver_bounded": True,
            "assurance_tags": list(assurance_tags or []),
        }
        if isinstance(obligation.get("expected_fingerprint"), Mapping):
            capability["expected_fingerprint"] = dict(obligation["expected_fingerprint"])
        return capability

    # ------------------------------------------------------------------
    # Run
    # ------------------------------------------------------------------

    def run(
        self,
        obligation: Mapping[str, Any],
        *,
        cycle: int = 1,
        source_override: Optional[str] = None,
        evaluators: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        obligation_data = dict(obligation or {})
        if obligation_data.get("max_assignments") is None:
            obligation_data["max_assignments"] = int(self.limits.get("max_assignments", DEFAULT_LIMITS["max_assignments"]))
        cycle = int(cycle)
        kind = supported_kind(obligation_data)
        gap = backend_gap(obligation_data)
        physical = _physical_required(obligation_data, kind)
        base: Dict[str, Any] = {
            "ok": False,
            "verified": False,
            "decision": "blocked",
            "micro_solver_fallback_used": bool(gap.get("is_gap")),
            "micro_solver_bounded": False,
            "scope": "bounded_micro_solver",
            "assurance_tags": [],
            "boundary_status": "not_run",
            "physical_validation_required": physical,
            "kind": kind,
            "backend": obligation_data.get("backend") or obligation_data.get("declared_backend"),
            "gap": dict(gap),
        }
        if not gap.get("is_gap"):
            self._save_state()
            return {**base, "reason": "backend_available_or_not_a_gap"}
        if kind is None:
            result = {
                **base,
                "outcome": "out_of_fragment",
                "reason": "unsupported_bounded_obligation",
                "boundary_status": "beyond_micro_solver_bounds",
            }
            record_micro_solver_fallback(self.repo_root, obligation_data, result)
            self._save_state(result)
            return result
        source = source_override if source_override is not None else synthesize_micro_solver(obligation_data)
        if not source:
            result = {
                **base,
                "outcome": "out_of_fragment",
                "reason": "synthesis_unavailable",
                "boundary_status": "beyond_micro_solver_bounds",
            }
            record_micro_solver_fallback(self.repo_root, obligation_data, result)
            self._save_state(result)
            return result

        provisional = self._capability(obligation_data, kind, source)
        signature = working_set.capability_signature(provisional)
        digest = working_set.content_digest(provisional)
        cooldown = self.ws.state.get("cooldown_digests", {}).get(digest)
        if cooldown is not None and cycle < int(cooldown.get("expires_cycle", 0)):
            self.ws._counter("blocked_cooldown_promotions")
            self.ws.save(cycle)
            result = {
                **base,
                "reason": "cooldown_active",
                "boundary_status": "cooldown_active",
                "expires_cycle": cooldown.get("expires_cycle"),
                "digest": digest,
            }
            self._save_state(result)
            return result

        violations = audit_source(source, obligation_data)
        if violations:
            quarantine = self._quarantine(
                provisional,
                cycle,
                violations,
                obligation=obligation_data,
                reason="anti_cheat_audit_failed",
            )
            result = {
                **base,
                "reason": "anti_cheat_audit_failed",
                "decision": "quarantined",
                "boundary_status": "quarantined",
                "violations": list(violations),
                "quarantine": quarantine,
            }
            record_micro_solver_fallback(self.repo_root, obligation_data, result)
            self._save_state(result)
            return result

        payload = _sanitized_payload(
            obligation_data,
            kind,
            max_assignments=int(self.limits.get("max_assignments", DEFAULT_LIMITS["max_assignments"])),
        )
        execution = run_in_sandbox(source, payload, limits=self.limits)
        if execution.get("ephemeral_created"):
            self._bump("ephemeral_created")
        if execution.get("ephemeral_destroyed"):
            self._bump("ephemeral_destroyed")
        if not execution.get("ok"):
            reason = str(execution.get("reason") or "sandbox_failed")
            result = {
                **base,
                "reason": reason,
                "decision": "blocked",
                "outcome": "timeout" if reason == "timeout" else "out_of_fragment",
                "boundary_status": "compute_budget" if reason == "timeout" else "beyond_micro_solver_bounds",
                "ceiling_reason": execution.get("ceiling_reason")
                or ("compute_budget" if reason == "timeout" else None),
                "ephemeral_destroyed": bool(execution.get("ephemeral_destroyed")),
            }
            record_micro_solver_fallback(self.repo_root, obligation_data, result)
            self._save_state(result)
            return result

        candidate = execution.get("result")
        runtime_tags = _forbidden_runtime_tags(candidate)
        if runtime_tags:
            quarantine = self._quarantine(
                provisional,
                cycle,
                ["forbidden_assurance_tag"],
                obligation=obligation_data,
                reason="forbidden_assurance_tag",
            )
            result = {
                **base,
                "reason": "forbidden_assurance_tag",
                "decision": "quarantined",
                "boundary_status": "quarantined",
                "violations": ["forbidden_assurance_tag"],
                "quarantine": quarantine,
                "ephemeral_destroyed": True,
            }
            record_micro_solver_fallback(self.repo_root, obligation_data, result)
            self._save_state(result)
            return result
        if not isinstance(candidate, Mapping):
            candidate = {}

        verification = verify_artifact_result(obligation_data, kind, candidate)
        if not verification.get("ok"):
            violations_list = [str(verification.get("reason") or "verification_failed")]
            quarantine = self._quarantine(
                provisional,
                cycle,
                violations_list,
                obligation=obligation_data,
                reason=str(verification.get("reason") or "verification_failed"),
            )
            result = {
                **base,
                "reason": str(verification.get("reason") or "verification_failed"),
                "decision": "quarantined",
                "outcome": str(candidate.get("outcome") or "out_of_fragment"),
                "boundary_status": "quarantined",
                "violations": violations_list,
                "detail": verification.get("detail"),
                "quarantine": quarantine,
                "ephemeral_destroyed": True,
            }
            record_micro_solver_fallback(self.repo_root, obligation_data, result)
            self._save_state(result)
            return result

        outcome = str(candidate.get("outcome"))
        parity = cross_check_active_backends(
            obligation_data, kind, outcome, evaluators=evaluators
        )
        self._bump("parity_checks")
        if not parity.get("ok"):
            self._bump("parity_mismatches")
            self._bump("quarantined")
            quarantine = self._quarantine(
                provisional,
                cycle,
                ["parity_mismatch"],
                obligation=obligation_data,
                reason="parity_mismatch",
                count_quarantined=False,
            )
            result = {
                **base,
                "reason": "parity_mismatch",
                "decision": "quarantined",
                "outcome": outcome,
                "boundary_status": "quarantined",
                "violations": ["parity_mismatch"],
                "cross_check": parity,
                "parity_ok": False,
                "quarantine": quarantine,
                "ephemeral_destroyed": True,
            }
            record_micro_solver_fallback(self.repo_root, obligation_data, result)
            self._save_state(result)
            return result

        artifact_kind = str(verification.get("artifact_kind") or "artifact")
        boundary_status = "bounded_exhausted" if artifact_kind == "exhaust" else "bounded_verified"
        assurance_tags = ["micro_solver_bounded", "witness_checked"]
        if artifact_kind == "exhaust":
            assurance_tags.append("finite_domain_exhaust")
        if artifact_kind == "counterexample":
            assurance_tags.append("counterexample_checked")
        if physical:
            assurance_tags.append("physical_validation_required")
        record = self._record_for(signature)
        previous_outcome = record.get("last_outcome")
        regressions = int(record.get("counterexample_regressions", 0) or 0)
        new_regression = (
            previous_outcome == "disproved_with_counterexample" and outcome == "proved"
        )
        if new_regression:
            regressions += 1
            self._bump("counterexample_regressions")
        capability = self._capability(
            obligation_data,
            kind,
            source,
            regressions=regressions,
            parity_ok=True,
            paired_parity_ok=True,
            assurance_tags=assurance_tags,
        )
        lifecycle = self.ws.execute_ephemeral(
            capability,
            cycle,
            executor=lambda _cap, _task: dict(candidate),
            task=payload,
            auto_promote=True,
        )
        promotion = dict(lifecycle.get("promotion") or {})
        promoted = bool(promotion.get("promoted"))
        if promoted:
            self._bump("promotions")
        if promotion.get("reason") == "semantic_drift_quarantined":
            self._bump("quarantined")
            record["parity_ok"] = False
        record["hit_count"] = max(
            int(record.get("hit_count", 0) or 0) + 1,
            int(promotion.get("hit_count", 0) or 0),
        )
        record["counterexample_regressions"] = regressions
        record["parity_ok"] = bool(record.get("parity_ok", True))
        record["promoted"] = bool(record.get("promoted", False) or promoted)
        record["last_outcome"] = outcome
        outcomes = list(record.get("outcomes") or [])
        outcomes.append(outcome)
        record["outcomes"] = outcomes[-16:]
        self._bump("verified_hits")
        self._record_tags(assurance_tags)
        result = {
            **base,
            "ok": True,
            "verified": True,
            "decision": "verified",
            "outcome": outcome,
            "witness": candidate.get("witness"),
            "counterexample": candidate.get("counterexample"),
            "exhaust": candidate.get("exhaust"),
            "reason": str(candidate.get("reason") or "verified_artifact"),
            "boundary_status": boundary_status,
            "assurance_tags": assurance_tags,
            "witness_checked": bool(verification.get("witness_checked")),
            "artifact_kind": artifact_kind,
            "micro_solver_bounded": True,
            "physical_validation_required": physical,
            "cross_check": parity,
            "parity_ok": True,
            "counterexample_regressions": regressions,
            "hit_count": record["hit_count"],
            "promotion": promotion,
            "signature": signature,
            "digest": digest,
            "ephemeral_destroyed": True,
            "working_set": {
                "ephemeral_created": True,
                "destroyed": bool(lifecycle.get("destroyed")),
                "baked_slots": self.ws.summary().get("baked_slots", 0),
            },
        }
        record_micro_solver_fallback(self.repo_root, obligation_data, result)
        self._save_state(result)
        return result

    def _quarantine(
        self,
        capability: Mapping[str, Any],
        cycle: int,
        violations: Sequence[str],
        *,
        obligation: Mapping[str, Any],
        reason: str,
        count_quarantined: bool = True,
    ) -> Dict[str, Any]:
        if count_quarantined:
            self._bump("quarantined")
        self._bump("rejected")
        return self.ws.quarantine(
            capability,
            cycle,
            [str(v) for v in violations],
            reason=reason,
        )

    # ------------------------------------------------------------------
    # Maintenance and summary
    # ------------------------------------------------------------------

    def tick(self, cycle: int) -> Dict[str, Any]:
        summary = self.ws.tick(int(cycle))
        return summary

    def evict(self, signature: str, cycle: int, *, reason: str = "manual") -> Dict[str, Any]:
        return self.ws.evict(signature, int(cycle), reason=reason)

    def summary(self) -> Dict[str, Any]:
        working = self.ws.summary()
        records = self.state.get("records") or {}
        assurance = self.state.get("assurance_tags_emitted") or {}
        return {
            "version": 1,
            "scope": "bounded_micro_solver",
            "counters": dict(self.state.get("counters") or {}),
            "ephemeral_created": int((self.state.get("counters") or {}).get("ephemeral_created", 0) or 0),
            "ephemeral_destroyed": int((self.state.get("counters") or {}).get("ephemeral_destroyed", 0) or 0),
            "promoted_baked": int(working.get("baked_slots", 0) or 0),
            "promotions": int(working.get("promotions", 0) or 0),
            "quarantined": int((self.state.get("counters") or {}).get("quarantined", 0) or 0),
            "rejected": int((self.state.get("counters") or {}).get("rejected", 0) or 0),
            "counterexample_regressions": int(
                (self.state.get("counters") or {}).get("counterexample_regressions", 0) or 0
            ),
            "assurance_tags_emitted": {str(k): int(v or 0) for k, v in assurance.items()},
            "records": {
                str(sig): {
                    "hit_count": int(rec.get("hit_count", 0) or 0),
                    "counterexample_regressions": int(
                        rec.get("counterexample_regressions", 0) or 0
                    ),
                    "parity_ok": bool(rec.get("parity_ok", True)),
                    "promoted": bool(rec.get("promoted", False)),
                    "last_outcome": rec.get("last_outcome"),
                }
                for sig, rec in records.items()
                if isinstance(rec, Mapping)
            },
            "working_set": working,
            "adapter_pointer": dict(working.get("adapter_pointer") or {}),
            "rollback_pointer": dict(working.get("rollback_pointer") or {}),
            "cooldown_digest_count": int(working.get("cooldown_digest_count", 0) or 0),
            "heavy_install_escalations": int(
                (self.state.get("counters") or {}).get("heavy_install_escalations", 0) or 0
            ),
            "last_result": dict(self.state.get("last_result") or {}),
        }


def _physical_required(obligation: Mapping[str, Any], kind: Optional[str]) -> bool:
    if obligation.get("physical_validation_required"):
        return True
    domain = str(obligation.get("domain") or "").strip().lower()
    backend = str(obligation.get("backend") or "").strip().lower()
    if backend in ("pint",) or domain in ("dimensional_analysis", "units", "physics"):
        return True
    return kind == "unit_check"


# ---------------------------------------------------------------------------
# Module-level convenience API
# ---------------------------------------------------------------------------


def solve_obligation(
    obligation: Mapping[str, Any],
    *,
    repo_root: Optional[Path | str] = None,
    cycle: int = 1,
    config: Optional[Mapping[str, Any]] = None,
    parity_checker: Optional[Any] = None,
    source_override: Optional[str] = None,
    evaluators: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    manager = MicroSolverManager(
        repo_root, config=config, parity_checker=parity_checker
    )
    return manager.run(
        obligation,
        cycle=cycle,
        source_override=source_override,
        evaluators=evaluators,
    )


def summary(
    repo_root: Optional[Path | str] = None,
    *,
    config: Optional[Mapping[str, Any]] = None,
    parity_checker: Optional[Any] = None,
) -> Dict[str, Any]:
    try:
        return MicroSolverManager(
            repo_root, config=config, parity_checker=parity_checker
        ).summary()
    except Exception:
        return {
            "version": 1,
            "scope": "bounded_micro_solver",
            "counters": dict(DEFAULT_COUNTERS),
            "ephemeral_created": 0,
            "ephemeral_destroyed": 0,
            "promoted_baked": 0,
            "promotions": 0,
            "quarantined": 0,
            "rejected": 0,
            "counterexample_regressions": 0,
            "assurance_tags_emitted": {},
            "records": {},
            "adapter_pointer": {
                "active_adapter": "base",
                "previous_known_good_adapter": "base",
                "rollback_reason": None,
            },
            "rollback_pointer": {
                "active_adapter": "base",
                "previous_known_good_adapter": "base",
                "rollback_reason": None,
            },
            "cooldown_digest_count": 0,
        }
