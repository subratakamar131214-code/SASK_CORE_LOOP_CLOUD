"""Base types and shared helpers for the constructive compute layer.

Constructive compute engines are mid-loop calculators and solvers.  They are
separate from the end-of-loop checking layer (``verify.py`` + ``engines/oracles``)
and never bypass it.
"""

from __future__ import annotations

import ast
import hashlib
import json
import math
import os
import re
import time
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "ComputeEngine",
    "ComputeResult",
    "ComputeTimeout",
    "FAMILIES",
    "STATUS_SUCCESS",
    "STATUS_FAIL",
    "STATUS_SKIPPED",
    "STATUS_TIMEOUT",
    "STATUS_UNSAT",
    "STATUS_SAT",
    "STATUS_UNKNOWN",
    "STATUS_PROVED",
    "STATUS_FALSIFIED",
    "sanitize_env",
    "strip_secrets_from_env",
    "deterministic_env",
    "safe_math_eval",
    "stable_seed",
    "utc_now",
    "canonical_digest",
]

FAMILIES: Tuple[str, ...] = (
    "symbolic",
    "numeric",
    "constraint",
    "optimization",
    "simulation",
    "formal_model",
    "deterministic_software",
    "script",
    "custom_artifact",
)

STATUS_SUCCESS = "success"
STATUS_FAIL = "fail"
STATUS_SKIPPED = "skipped_unavailable"
STATUS_TIMEOUT = "timeout"
STATUS_UNSAT = "unsat"
STATUS_SAT = "sat"
STATUS_UNKNOWN = "unknown"
STATUS_PROVED = "proved"
STATUS_FALSIFIED = "falsified"

FENCED_STATUSES = frozenset({STATUS_UNSAT, STATUS_TIMEOUT, STATUS_UNKNOWN})


class ComputeTimeout(TimeoutError):
    """Raised when a compute action exceeds its wall-clock budget."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical_digest(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class ComputeResult(dict):
    """Result of one constructive compute execution.

    Subclasses ``dict`` so callers can use either mapping access
    (``result["status"]``) or attribute access (``result.status``).
    """

    DEFAULTS: Dict[str, Any] = {
        "ok": False,
        "engine": "",
        "family": "",
        "status": STATUS_UNKNOWN,
        "outputs": {},
        "value": None,
        "error": None,
        "reason": "",
        "inputs": {},
        "seed": 0,
        "duration_seconds": 0.0,
        "deterministic": True,
        "provenance": {},
        "trace": [],
        "verdict": "",
        "satisfiable": None,
        "model": None,
        "fenced": False,
        "synthesized": False,
        "artifact_id": None,
        "version": None,
        "action": None,
        "unavailable": False,
    }

    def __init__(self, **kwargs: Any) -> None:
        super().__init__()
        self.update(self.DEFAULTS)
        outputs = kwargs.get("outputs")
        if outputs is not None and not isinstance(outputs, Mapping):
            kwargs["outputs"] = {"value": outputs}
        self.update(kwargs)

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value

    def to_dict(self) -> Dict[str, Any]:
        return dict(self)


# ---------------------------------------------------------------------------
# Environment hardening: strip secret keys/credentials from solver/subprocess
# ---------------------------------------------------------------------------

_SECRET_TOKENS = frozenset(
    {
        "KEY",
        "TOKEN",
        "SECRET",
        "PASSWORD",
        "PASSWD",
        "PWD",
        "CREDENTIAL",
        "CREDENTIALS",
        "AUTH",
        "AUTHORIZATION",
        "COOKIE",
        "COOKIES",
        "SESSION",
        "PRIVATE",
        "CERT",
        "CERTIFICATE",
        "PASSPHRASE",
        "SIGNATURE",
    }
)
_TOKEN_SPLIT = re.compile(r"[^A-Za-z0-9]+")
_URL_CREDENTIALS = re.compile(r"://[^/\s:@]+:[^/\s@]+@")


def _is_secret_env_name(name: str) -> bool:
    upper = str(name).upper()
    tokens = [tok for tok in _TOKEN_SPLIT.split(upper) if tok]
    if any(tok in _SECRET_TOKENS for tok in tokens):
        return True
    upper_compact = "_".join(tokens)
    return any(
        needle in upper_compact
        for needle in (
            "API_KEY",
            "ACCESS_KEY",
            "SECRET_KEY",
            "CLIENT_SECRET",
            "PRIVATE_KEY",
            "BEARER",
            "DSN",
        )
    )


def sanitize_env(env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Return a copy of *env* with secret-looking variables removed.

    Secrets are matched by name (API keys, tokens, passwords, credentials,
    cookies, sessions, certificates, ...).  Values that embed URL credentials
    are dropped as well.
    """
    source: Mapping[str, Any] = os.environ if env is None else env
    clean: Dict[str, str] = {}
    for raw_key, raw_value in source.items():
        key = str(raw_key)
        if _is_secret_env_name(key):
            continue
        value = str(raw_value)
        if _URL_CREDENTIALS.search(value):
            continue
        clean[key] = value
    return clean


def strip_secrets_from_env(env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Alias for :func:`sanitize_env`."""
    return sanitize_env(env)


def deterministic_env(extra: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Sanitized environment with deterministic execution flags and *extra*."""
    base = sanitize_env()
    base.update(
        {
            "PYTHONHASHSEED": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
            "TZ": "UTC",
            "LC_ALL": "C",
            "SASK_DETERMINISTIC": "1",
        }
    )
    if extra:
        for key, value in extra.items():
            if not _is_secret_env_name(str(key)):
                base[str(key)] = str(value)
    return sanitize_env(base)


# ---------------------------------------------------------------------------
# Deterministic seed + safe arithmetic expression evaluation
# ---------------------------------------------------------------------------

def stable_seed(spec: Any, default: int = 0) -> int:
    if isinstance(spec, Mapping):
        raw = spec.get("seed", spec.get("random_seed"))
    else:
        raw = None
    if raw is not None:
        try:
            return int(raw)
        except (TypeError, ValueError):
            pass
    digest = canonical_digest(spec)
    return int(digest[:8], 16) % 100_000 if digest else int(default)


_SAFE_FUNCTIONS: Dict[str, Any] = {
    "abs": abs,
    "min": min,
    "max": max,
    "round": round,
    "pow": pow,
    "sum": sum,
    "len": len,
    "int": int,
    "float": float,
    "bool": bool,
    "sqrt": math.sqrt,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "asin": math.asin,
    "acos": math.acos,
    "atan": math.atan,
    "atan2": math.atan2,
    "exp": math.exp,
    "log": math.log,
    "log10": math.log10,
    "log2": math.log2,
    "floor": math.floor,
    "ceil": math.ceil,
    "fabs": math.fabs,
    "degrees": math.degrees,
    "radians": math.radians,
    "gcd": math.gcd,
    "isfinite": math.isfinite,
    "pi": math.pi,
    "e": math.e,
    "tau": math.tau,
    "inf": math.inf,
    "True": True,
    "False": False,
    "None": None,
}

_SAFE_BINOPS = {
    ast.Add: lambda a, b: a + b,
    ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b,
    ast.Div: lambda a, b: a / b,
    ast.FloorDiv: lambda a, b: a // b,
    ast.Mod: lambda a, b: a % b,
    ast.Pow: lambda a, b: a ** b,
    ast.BitAnd: lambda a, b: a & b,
    ast.BitOr: lambda a, b: a | b,
    ast.BitXor: lambda a, b: a ^ b,
    ast.LShift: lambda a, b: a << b,
    ast.RShift: lambda a, b: a >> b,
}
_SAFE_UNARYOPS = {
    ast.UAdd: lambda a: +a,
    ast.USub: lambda a: -a,
    ast.Not: lambda a: not a,
    ast.Invert: lambda a: ~a,
}
_SAFE_CMPOPS = {
    ast.Eq: lambda a, b: a == b,
    ast.NotEq: lambda a, b: a != b,
    ast.Lt: lambda a, b: a < b,
    ast.LtE: lambda a, b: a <= b,
    ast.Gt: lambda a, b: a > b,
    ast.GtE: lambda a, b: a >= b,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
    ast.Is: lambda a, b: a is b,
    ast.IsNot: lambda a, b: a is not b,
}


def _eval_node(node: ast.AST, env: Mapping[str, Any]) -> Any:
    if isinstance(node, ast.Expression):
        return _eval_node(node.body, env)
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in env:
            return env[node.id]
        if node.id in _SAFE_FUNCTIONS and callable(_SAFE_FUNCTIONS[node.id]):
            return _SAFE_FUNCTIONS[node.id]
        raise ValueError(f"unsafe or unknown name: {node.id}")
    if isinstance(node, ast.BinOp):
        handler = _SAFE_BINOPS.get(type(node.op))
        if handler is None:
            raise ValueError("unsupported binary operator")
        return handler(_eval_node(node.left, env), _eval_node(node.right, env))
    if isinstance(node, ast.UnaryOp):
        handler = _SAFE_UNARYOPS.get(type(node.op))
        if handler is None:
            raise ValueError("unsupported unary operator")
        return handler(_eval_node(node.operand, env))
    if isinstance(node, ast.BoolOp):
        values = [_eval_node(v, env) for v in node.values]
        if isinstance(node.op, ast.And):
            return all(bool(v) for v in values)
        if isinstance(node.op, ast.Or):
            return any(bool(v) for v in values)
        raise ValueError("unsupported boolean operator")
    if isinstance(node, ast.Compare):
        left = _eval_node(node.left, env)
        for op, comparator in zip(node.ops, node.comparators):
            handler = _SAFE_CMPOPS.get(type(op))
            if handler is None:
                raise ValueError("unsupported comparison")
            right = _eval_node(comparator, env)
            if not handler(left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.IfExp):
        return _eval_node(node.body if _eval_node(node.test, env) else node.orelse, env)
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name):
            raise ValueError("only whitelisted function calls are allowed")
        fn = env.get(node.func.id, _SAFE_FUNCTIONS.get(node.func.id))
        if not callable(fn) or node.func.id not in _SAFE_FUNCTIONS and node.func.id not in env:
            raise ValueError(f"unsafe function call: {node.func.id}")
        args = [_eval_node(a, env) for a in node.args]
        kwargs = {}
        for kw in node.keywords:
            if kw.arg is None:
                raise ValueError("star kwargs not allowed")
            kwargs[kw.arg] = _eval_node(kw.value, env)
        return fn(*args, **kwargs)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        items = [_eval_node(e, env) for e in node.elts]
        if isinstance(node, ast.Tuple):
            return tuple(items)
        if isinstance(node, ast.Set):
            return set(items)
        return items
    if isinstance(node, ast.Dict):
        return {_eval_node(k, env): _eval_node(v, env) for k, v in zip(node.keys, node.values) if k is not None}
    if isinstance(node, ast.Subscript):
        container = _eval_node(node.value, env)
        key = _eval_node(node.slice, env)
        return container[key]
    if isinstance(node, ast.Slice):
        return slice(
            _eval_node(node.lower, env) if node.lower is not None else None,
            _eval_node(node.upper, env) if node.upper is not None else None,
            _eval_node(node.step, env) if node.step is not None else None,
        )
    if isinstance(node, (ast.ListComp, ast.GeneratorExp)):
        # Bounded comprehension support over literal iterables.
        if len(node.generators) != 1:
            raise ValueError("only single-generator comprehensions allowed")
        gen = node.generators[0]
        iterable = _eval_node(gen.iter, env)
        if not isinstance(gen.target, ast.Name):
            raise ValueError("comprehension target must be a name")
        results = []
        for item in iterable:
            local = dict(env)
            local[gen.target.id] = item
            if all(_eval_node(cond, local) for cond in gen.ifs):
                results.append(_eval_node(node.elt, local))
        return results
    raise ValueError(f"unsupported syntax: {type(node).__name__}")


def safe_math_eval(expression: str, variables: Optional[Mapping[str, Any]] = None) -> Any:
    """Evaluate a deterministic arithmetic/boolean expression safely.

    Only whitelisted math functions and operators are allowed.  Attribute
    access, dunder access, and non-whitelisted calls are rejected.
    """
    if isinstance(expression, (int, float, bool)):
        return expression
    text = str(expression)
    tree = ast.parse(text, mode="eval")
    env: Dict[str, Any] = {k: v for k, v in (variables or {}).items() if isinstance(k, str)}
    return _eval_node(tree, env)


# ---------------------------------------------------------------------------
# Abstract compute engine
# ---------------------------------------------------------------------------

class ComputeEngine(ABC):
    """Abstract constructive compute engine."""

    name: str = "base"
    family: str = "custom_artifact"
    version: str = "1.0.0"
    required_packages: Tuple[str, ...] = ()
    capabilities: Tuple[str, ...] = ()
    description: str = ""

    def __init__(self, **options: Any) -> None:
        self.options = dict(options)

    def is_available(self) -> bool:
        """Return True when this engine can run in the current environment."""
        return True

    def availability_reason(self) -> str:
        return "available" if self.is_available() else "missing_optional_dependency"

    @abstractmethod
    def execute(self, spec: dict, timeout_s: float = 15.0) -> ComputeResult:
        """Run one bounded compute request and return a :class:`ComputeResult`."""

    # -- helpers shared by adapters ----------------------------------------

    def make_result(self, **kwargs: Any) -> ComputeResult:
        kwargs.setdefault("engine", self.name)
        kwargs.setdefault("family", self.family)
        return ComputeResult(**kwargs)

    def unavailable_result(self, spec: Optional[Mapping[str, Any]] = None, reason: str = "missing_optional_dependency") -> ComputeResult:
        return self.make_result(
            ok=False,
            status=STATUS_SKIPPED,
            reason=reason,
            inputs=dict(spec or {}),
            outputs={"missing_packages": list(self.required_packages)},
            unavailable=True,
        )

    def describe(self) -> Dict[str, Any]:
        available = bool(self.is_available())
        return {
            "name": self.name,
            "family": self.family,
            "version": self.version,
            "available": available,
            "status": "available" if available else STATUS_SKIPPED,
            "required_packages": list(self.required_packages),
            "capabilities": list(self.capabilities),
            "description": self.description,
            "availability_reason": self.availability_reason() if not available else "available",
        }

    def _timed(self, started: float, timeout_s: float) -> float:
        return max(0.0, time.monotonic() - started)
