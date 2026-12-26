"""Reality-to-formal contract pre-validators.

Deterministic grammar, schema, ABI, and type checks that prune malformed specs
before any solver or verifier is called. No network and no external deps.
"""

from __future__ import annotations

import ast
import json
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "ContractViolation",
    "ContractValidator",
    "validate_spec",
    "prune_specs",
]

_ALLOWED_SCALAR_TYPES = ("number", "int", "float", "bool", "str", "string", "list", "dict", "any")
_BALANCED_PAIRS = {"(": ")", "[": "]", "{": "}"}


class ContractViolation(Dict[str, str]):
    """A single validation violation."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(code=str(code), message=str(message))


class ContractValidator:
    """Validate a candidate spec before solver/verifier dispatch.

    Checks:
      * grammar: non-empty text, balanced delimiters, parseable expression/source
      * schema: required structure and field types
      * ABI: entrypoint names exist and are callable in supplied source
      * type-check: parameter declarations use known types and JSON-safe values
    """

    def __init__(self, *, required_fields: Sequence[str] = ("task", "expression", "source", "goal_signature")) -> None:
        self.required_fields = tuple(required_fields)

    # -- grammar -------------------------------------------------------
    def check_grammar(self, spec: Mapping[str, Any]) -> List[ContractViolation]:
        violations: List[ContractViolation] = []
        text_fields = ("task", "prompt", "goal_signature", "expression", "formula")
        for key in text_fields:
            value = spec.get(key)
            if isinstance(value, str):
                if "\x00" in value:
                    violations.append(ContractViolation("grammar.nul_byte", f"{key} contains NUL byte"))
                if not value.strip():
                    violations.append(ContractViolation("grammar.empty_text", f"{key} is empty"))
        for key in ("expression", "expr", "formula", "invariant"):
            value = spec.get(key)
            if isinstance(value, str) and value.strip():
                if not self._balanced(value):
                    violations.append(ContractViolation("grammar.unbalanced_delimiters", f"{key} has unbalanced delimiters"))
                    continue
                try:
                    ast.parse(value, mode="eval")
                except SyntaxError as exc:
                    violations.append(ContractViolation("grammar.expression_syntax", f"{key}: {exc.msg}"))
        source = spec.get("source", spec.get("code"))
        if isinstance(source, str) and source.strip():
            if not self._balanced(source):
                violations.append(ContractViolation("grammar.unbalanced_delimiters", "source has unbalanced delimiters"))
            else:
                try:
                    ast.parse(source, mode="exec")
                except SyntaxError as exc:
                    violations.append(ContractViolation("grammar.source_syntax", f"source: {exc.msg}"))
        return violations

    @staticmethod
    def _balanced(text: str) -> bool:
        stack: List[str] = []
        quote: Optional[str] = None
        escaped = False
        for char in text:
            if quote:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == quote:
                    quote = None
                continue
            if char in ("'", '"'):
                quote = char
            elif char in _BALANCED_PAIRS:
                stack.append(char)
            elif char in _BALANCED_PAIRS.values():
                if not stack or _BALANCED_PAIRS[stack.pop()] != char:
                    return False
        return not stack and quote is None

    # -- schema --------------------------------------------------------
    def check_schema(self, spec: Any) -> List[ContractViolation]:
        if not isinstance(spec, Mapping):
            return [ContractViolation("schema.not_object", "spec must be a mapping")]
        violations: List[ContractViolation] = []
        payload_keys = (
            "task", "prompt", "expression", "expr", "formula", "source", "code",
            "goal_signature", "goal", "constraints", "equations", "objective",
            "values", "operation", "op", "data", "matrix", "transitions",
            "states", "inputs", "variables", "smtlib", "smt2", "invariants",
            "invariant_contract", "preconditions", "postconditions", "assertions",
        )
        if not spec:
            violations.append(ContractViolation("schema.empty_spec", "spec is empty"))
        elif not any(spec.get(key) not in (None, "", [], {}) for key in payload_keys):
            violations.append(
                ContractViolation("schema.missing_payload", "spec has no task/expression/source/goal_signature")
            )
        for key in ("parameters", "defaults", "types"):
            value = spec.get(key)
            if value is not None and not isinstance(value, Mapping):
                violations.append(ContractViolation("schema.bad_field_type", f"{key} must be a mapping"))
        variables = spec.get("variables")
        if variables is not None and not isinstance(variables, (Mapping, list, tuple)):
            violations.append(ContractViolation("schema.bad_field_type", "variables must be a mapping or list"))
        for key in ("invariants", "invariant_contract", "constraints", "equations"):
            value = spec.get(key)
            if value is not None and not isinstance(value, (str, list, tuple)):
                violations.append(ContractViolation("schema.bad_field_type", f"{key} must be a string or list"))
        if "priority" in spec:
            try:
                int(spec["priority"])
            except (TypeError, ValueError):
                violations.append(ContractViolation("schema.bad_priority", "priority must be an integer"))
        return violations

    # -- ABI -----------------------------------------------------------
    def check_abi(self, spec: Mapping[str, Any]) -> List[ContractViolation]:
        violations: List[ContractViolation] = []
        source = spec.get("source", spec.get("code"))
        entrypoint = spec.get("entrypoint")
        if isinstance(source, str) and source.strip():
            try:
                tree = ast.parse(source, mode="exec")
            except SyntaxError:
                return violations  # grammar check already reports it
            callables = {
                node.name
                for node in tree.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            }
            if entrypoint:
                if str(entrypoint) not in callables:
                    violations.append(
                        ContractViolation("abi.missing_entrypoint", f"entrypoint {entrypoint!r} not defined in source")
                    )
            elif not callables:
                violations.append(ContractViolation("abi.no_callable", "source defines no callable entrypoint"))
        elif entrypoint and not isinstance(entrypoint, str):
            violations.append(ContractViolation("abi.bad_entrypoint", "entrypoint must be a string"))
        return violations

    # -- type-check ----------------------------------------------------
    def check_types(self, spec: Mapping[str, Any]) -> List[ContractViolation]:
        violations: List[ContractViolation] = []
        types_map = spec.get("types")
        if isinstance(types_map, Mapping):
            for name, declared in sorted(types_map.items()):
                if str(declared).lower() not in _ALLOWED_SCALAR_TYPES:
                    violations.append(
                        ContractViolation("type.unknown_type", f"variable {name!r} has unknown type {declared!r}")
                    )
        parameters = spec.get("parameters")
        if isinstance(parameters, Mapping):
            for name, value in sorted(parameters.items()):
                if not self._json_safe(value):
                    violations.append(
                        ContractViolation("type.not_json_safe", f"parameter {name!r} has non-JSON value")
                    )
                declared = types_map.get(name) if isinstance(types_map, Mapping) else None
                if declared and not self._matches_type(value, str(declared).lower()):
                    violations.append(
                        ContractViolation("type.parameter_mismatch", f"parameter {name!r} does not match {declared!r}")
                    )
        expr = spec.get("expression", spec.get("expr", spec.get("formula")))
        if isinstance(expr, str) and expr.strip():
            try:
                tree = ast.parse(expr, mode="eval")
            except SyntaxError:
                return violations
            names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
            known = set()
            for key in ("parameters", "defaults", "variables"):
                value = spec.get(key)
                if isinstance(value, Mapping):
                    known.update(str(name) for name in value)
                elif isinstance(value, (list, tuple)):
                    known.update(str(name) for name in value)
            allowed = {
                "abs", "min", "max", "round", "pow", "sum", "len", "int", "float", "bool",
                "sqrt", "sin", "cos", "tan", "exp", "log", "floor", "ceil", "pi", "e", "True",
                "False", "None", "and", "or", "not", "in", "is",
            }
            unknown = sorted(name for name in names if name not in known and name not in allowed)
            # Only enforce declared names when the caller opted into type checking.
            if unknown and isinstance(types_map, Mapping) and types_map:
                violations.append(
                    ContractViolation("type.undeclared_variable", "expression uses undeclared names: " + ", ".join(unknown))
                )
        return violations

    @staticmethod
    def _json_safe(value: Any) -> bool:
        try:
            json.dumps(value)
            return True
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _matches_type(value: Any, declared: str) -> bool:
        if declared in ("any", ""):
            return True
        if declared in ("number", "float"):
            return isinstance(value, (int, float)) and not isinstance(value, bool)
        if declared == "int":
            return isinstance(value, int) and not isinstance(value, bool)
        if declared == "bool":
            return isinstance(value, bool)
        if declared in ("str", "string"):
            return isinstance(value, str)
        if declared == "list":
            return isinstance(value, (list, tuple))
        if declared == "dict":
            return isinstance(value, Mapping)
        return False

    # -- combined entry ------------------------------------------------
    def validate(self, spec: Any) -> Dict[str, Any]:
        if not isinstance(spec, Mapping):
            violations = self.check_schema(spec)
            return {
                "ok": False,
                "pruned": True,
                "violations": violations,
                "checks": {"grammar": [], "schema": violations, "abi": [], "types": []},
            }
        grammar = self.check_grammar(spec)
        schema = self.check_schema(spec)
        abi = self.check_abi(spec)
        types = self.check_types(spec)
        violations = grammar + schema + abi + types
        return {
            "ok": not violations,
            "pruned": bool(violations),
            "violations": violations,
            "checks": {
                "grammar": grammar,
                "schema": schema,
                "abi": abi,
                "types": types,
            },
            "deterministic": True,
        }


def validate_spec(spec: Any, *, validator: Optional[ContractValidator] = None) -> Dict[str, Any]:
    """Validate one spec and return the pre-validation report."""
    engine = validator or ContractValidator()
    return engine.validate(spec)


def prune_specs(
    specs: Sequence[Any],
    *,
    validator: Optional[ContractValidator] = None,
) -> Tuple[List[Mapping[str, Any]], List[Dict[str, Any]]]:
    """Split specs into ``(accepted, rejected)`` before solver/verifier calls."""
    engine = validator or ContractValidator()
    accepted: List[Mapping[str, Any]] = []
    rejected: List[Dict[str, Any]] = []
    for index, spec in enumerate(specs):
        report = engine.validate(spec)
        if report["ok"]:
            accepted.append(spec)  # type: ignore[arg-type]
        else:
            rejected.append({"index": index, "spec": spec, "report": report})
    return accepted, rejected
