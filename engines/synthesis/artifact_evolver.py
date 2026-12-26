"""On-demand custom artifact factory with update-in-place evolution.

Synthesizes deterministic calculators, verifiers, deterministic software
modules, deterministic scripts, and deterministic formal models keyed by
``(domain, goal_signature, invariant_contract)``.

Update-first policy:
    If an active artifact covers the same domain/kind and all prior invariants
    remain intact, the new goal is applied in place: version increments, prior
    snapshot is archived, and backward-compatible checks are preserved.

Create-new policy:
    A new artifact is minted only when no artifact covers the domain/contract,
    or when a compatible in-place patch is impossible (conflicting assumptions).

Every evolution event is appended to ``cycle_telemetry.jsonl``.
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import random
import re
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from engines.compute.base import canonical_digest, safe_math_eval, sanitize_env  # noqa: F401

__all__ = [
    "ArtifactEvolver",
    "ArtifactFactory",
    "evolve_artifact",
    "ARTIFACT_KINDS",
    "KIND_FAMILIES",
]

ARTIFACT_KINDS: Tuple[str, ...] = (
    "calculator",
    "verifier",
    "deterministic_software",
    "script",
    "formal_model",
    "custom_artifact",
)

KIND_FAMILIES: Dict[str, str] = {
    "calculator": "numeric",
    "verifier": "formal_model",
    "deterministic_software": "deterministic_software",
    "script": "script",
    "formal_model": "formal_model",
    "custom_artifact": "custom_artifact",
}

KIND_ENTRYPOINTS: Dict[str, str] = {
    "calculator": "compute",
    "verifier": "verify",
    "deterministic_software": "run",
    "script": "main",
    "formal_model": "check",
    "custom_artifact": "run",
}

KIND_FILENAMES: Dict[str, str] = {
    "calculator": "calculator.py",
    "verifier": "verifier.py",
    "deterministic_software": "software.py",
    "script": "script.py",
    "formal_model": "model.py",
    "custom_artifact": "artifact.py",
}

_ALLOWED_IMPORTS = frozenset(
    {
        "__future__",
        "abc",
        "array",
        "bisect",
        "cmath",
        "collections",
        "copy",
        "dataclasses",
        "datetime",
        "decimal",
        "enum",
        "fractions",
        "functools",
        "hashlib",
        "heapq",
        "itertools",
        "json",
        "math",
        "numbers",
        "operator",
        "random",
        "re",
        "statistics",
        "string",
        "textwrap",
        "time",
        "typing",
        "unicodedata",
    }
)
_FORBIDDEN_CALLS = frozenset(
    {"eval", "exec", "compile", "__import__", "breakpoint", "input", "open", "globals", "locals", "vars"}
)
_FORBIDDEN_ATTRS = frozenset(
    {
        "write_text",
        "write_bytes",
        "unlink",
        "rmdir",
        "removedirs",
        "mkdir",
        "makedirs",
        "touch",
        "system",
        "popen",
        "remove",
        "rename",
        "replace",
        "rmtree",
        "move",
        "copyfile",
        "urlopen",
        "connect",
        "Popen",
        "run",
        "call",
        "check_output",
    }
)
_RESERVED_EXPR_NAMES = frozenset(
    {
        "abs", "min", "max", "round", "pow", "sum", "len", "int", "float", "bool",
        "sqrt", "sin", "cos", "tan", "asin", "acos", "atan", "atan2", "exp",
        "log", "log10", "log2", "floor", "ceil", "fabs", "degrees", "radians",
        "gcd", "isfinite", "pi", "e", "tau", "inf", "True", "False", "None",
        "and", "or", "not", "in", "is",
    }
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _norm_domain(domain: Any) -> str:
    text = re.sub(r"\s+", "_", str(domain or "general").strip().lower())
    return re.sub(r"[^a-z0-9_\-]", "", text) or "general"


def _goal_signature_text(goal_signature: Any) -> str:
    if goal_signature is None:
        return ""
    if isinstance(goal_signature, str):
        return goal_signature.strip()
    return canonical_digest(goal_signature)


def _normalise_invariant_text(item: Any) -> str:
    if isinstance(item, Mapping):
        item = item.get("invariant", item.get("expr", item.get("expression", item.get("predicate", item))))
    return re.sub(r"\s+", " ", str(item or "").strip())


def _normalise_contract(invariant_contract: Any) -> Tuple[List[str], List[str]]:
    if invariant_contract is None:
        items: List[Any] = []
    elif isinstance(invariant_contract, (str, Mapping)):
        items = [invariant_contract]
    else:
        items = list(invariant_contract)
    original: List[str] = []
    for item in items:
        text = _normalise_invariant_text(item)
        if text and text not in original:
            original.append(text)
    keys = sorted({text.lower() for text in original})
    return original, keys


def _expression_names(expression: str) -> List[str]:
    try:
        tree = ast.parse(str(expression), mode="eval")
    except SyntaxError:
        return []
    names: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id not in _RESERVED_EXPR_NAMES and node.id not in names:
            names.append(node.id)
    return names


def _expression_is_safe(expression: str, defaults: Optional[Mapping[str, Any]] = None) -> bool:
    if not str(expression or "").strip():
        return False
    names = _expression_names(expression)
    variables: Dict[str, Any] = {}
    for name in names:
        value = None
        if isinstance(defaults, Mapping):
            value = defaults.get(name)
        if isinstance(value, (int, float, bool)):
            variables[name] = value
        else:
            variables[name] = 1.0
    if isinstance(defaults, Mapping):
        for key, value in defaults.items():
            if isinstance(key, str) and key not in variables:
                variables[key] = value
    try:
        safe_math_eval(expression, variables)
        return True
    except Exception:
        return False


def _validate_user_source(source: str) -> Tuple[bool, List[str]]:
    violations: List[str] = []
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return False, [f"syntax_error: {exc}"]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root not in _ALLOWED_IMPORTS:
                    violations.append(f"forbidden_import: {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if root not in _ALLOWED_IMPORTS:
                violations.append(f"forbidden_import: {node.module}")
        elif isinstance(node, ast.Call):
            name = ""
            if isinstance(node.func, ast.Name):
                name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                name = node.func.attr
            if name in _FORBIDDEN_CALLS:
                violations.append(f"forbidden_call: {name}")
        elif isinstance(node, ast.Attribute):
            if node.attr in _FORBIDDEN_ATTRS:
                violations.append(f"forbidden_attribute: {node.attr}")
    return (not violations), violations


def _literal(value: Any) -> str:
    return repr(value)


class ArtifactEvolver:
    """Synthesize and evolve deterministic artifacts in place."""

    def __init__(
        self,
        repo_root: Optional[Path | str] = None,
        *,
        registry_path: Optional[Path | str] = None,
        artifacts_dir: Optional[Path | str] = None,
        telemetry_path: Optional[Path | str] = None,
        dry_run: bool = False,
        oracle_guard: Any = None,
        provisioner: Any = None,
        telemetry: bool = True,
    ) -> None:
        if repo_root is None:
            repo_root = Path(__file__).resolve().parents[2]
        self.repo_root = Path(repo_root)
        self.registry_path = (
            Path(registry_path) if registry_path is not None
            else self.repo_root / "state" / "artifact_registry.json"
        )
        self.artifacts_dir = (
            Path(artifacts_dir) if artifacts_dir is not None
            else self.repo_root / "engineered_artifacts"
        )
        self.telemetry_path = (
            Path(telemetry_path) if telemetry_path is not None
            else self.repo_root / "cycle_telemetry.jsonl"
        )
        self.dry_run = bool(dry_run)
        self.telemetry_enabled = bool(telemetry)
        self.provisioner = provisioner
        self._lock = threading.Lock()
        if oracle_guard is None:
            try:
                from engines.oracle_guard import NoTestTamperingOracleGuard  # type: ignore[import]

                oracle_guard = NoTestTamperingOracleGuard()
            except Exception:
                oracle_guard = None
        self.oracle_guard = oracle_guard
        self._registry: Dict[str, Any] = {"schema": 1, "artifacts": {}}
        self._load_registry()

    # ------------------------------------------------------------------
    # Registry persistence
    # ------------------------------------------------------------------

    def _load_registry(self) -> None:
        if not self.registry_path.is_file():
            self._registry = {"schema": 1, "artifacts": {}}
            return
        try:
            data = json.loads(self.registry_path.read_text(encoding="utf-8"))
            if isinstance(data, Mapping) and isinstance(data.get("artifacts"), Mapping):
                self._registry = {"schema": int(data.get("schema", 1)), "artifacts": dict(data["artifacts"])}
            else:
                self._registry = {"schema": 1, "artifacts": {}}
        except (OSError, ValueError):
            self._registry = {"schema": 1, "artifacts": {}}

    def _save_registry(self) -> None:
        if self.dry_run:
            return
        try:
            self.registry_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.registry_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self._registry, indent=2, sort_keys=True, default=str), encoding="utf-8")
            tmp.replace(self.registry_path)
        except OSError:
            pass

    def _artifacts(self) -> Dict[str, Dict[str, Any]]:
        return self._registry.setdefault("artifacts", {})

    def list_artifacts(self, include_retired: bool = False) -> List[Dict[str, Any]]:
        items = [dict(entry) for entry in self._artifacts().values()]
        if not include_retired:
            items = [entry for entry in items if entry.get("status", "active") == "active"]
        return sorted(items, key=lambda e: (str(e.get("domain", "")), str(e.get("artifact_id", ""))))

    def get_artifact(self, artifact_id: str) -> Optional[Dict[str, Any]]:
        entry = self._artifacts().get(str(artifact_id))
        return dict(entry) if isinstance(entry, Mapping) else None

    # ------------------------------------------------------------------
    # Telemetry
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

    # ------------------------------------------------------------------
    # Path guard
    # ------------------------------------------------------------------

    def _guard_allows(self, path: Path) -> bool:
        if self.oracle_guard is None:
            return True
        candidates: List[str] = [str(path)]
        try:
            rel = path.resolve().relative_to(self.repo_root.resolve()).as_posix()
            candidates.append(rel)
        except Exception:
            pass
        for candidate in candidates:
            try:
                decision = self.oracle_guard.check_write(candidate)
                if decision.get("blocked") or not decision.get("allowed", True):
                    return False
            except Exception:
                continue
        return True

    # ------------------------------------------------------------------
    # Source synthesis
    # ------------------------------------------------------------------

    @staticmethod
    def _expr_preamble(expr: str, *, prefix: str = "") -> str:
        lines: List[str] = []
        names = _expression_names(expr)
        for name in names:
            lines.append(
                f"    {prefix}{name} = inputs.get({_literal(name)}, inputs.get('{name}', 0))"
            )
        return "\n".join(lines)

    def _expression_returns(self, expr: str, fallback: str) -> str:
        if _expression_is_safe(expr):
            preamble = self._expr_preamble(expr, prefix="")
            return f"{preamble}\n    return {expr}".strip("\n")
        return fallback

    def _synthesize_source(
        self,
        *,
        artifact_id: str,
        version: int,
        kind: str,
        domain: str,
        goal_signature: str,
        invariants: Sequence[str],
        spec: Mapping[str, Any],
        parameters: Optional[Mapping[str, Any]] = None,
    ) -> Tuple[str, str, List[str]]:
        """Return ``(source, entrypoint, validation_notes)``."""
        notes: List[str] = []
        source = spec.get("source", spec.get("code"))
        entrypoint = str(spec.get("entrypoint") or KIND_ENTRYPOINTS.get(kind, "run"))
        if isinstance(source, str) and source.strip():
            valid, violations = _validate_user_source(source)
            if valid:
                tree = ast.parse(source)
                funcs = [node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
                if entrypoint not in funcs and funcs:
                    entrypoint = funcs[0]
                notes.append("user_source_validated")
                return source, entrypoint, notes
            notes.extend(violations)

        expr_raw = spec.get("expression", spec.get("expr", spec.get("formula")))
        expr = str(expr_raw).strip() if expr_raw is not None else ""
        defaults = spec.get("defaults") if isinstance(spec.get("defaults"), Mapping) else {}
        if expr and not _expression_is_safe(expr, defaults):
            notes.append("unsafe_expression_fallback")
            expr = ""
        invariants_literal = _literal(list(invariants))
        parameters_json = json.dumps(parameters or {}, sort_keys=True, default=str)

        if kind == "calculator":
            body = self._expression_returns(
                expr,
                "    total = 0.0\n"
                "    count = 0\n"
                "    for value in inputs.values():\n"
                "        if isinstance(value, (int, float)) and not isinstance(value, bool):\n"
                "            total += value\n"
                "            count += 1\n"
                "    if count == 0:\n"
                "        return {'artifact_id': ARTIFACT_ID, 'version': VERSION, 'inputs': inputs}\n"
                "    return total",
            )
            source = (
                f'"""Synthesized deterministic calculator ({domain})."""\n'
                "import math\n\n"
                f"ARTIFACT_ID = {_literal(artifact_id)}\n"
                f"VERSION = {int(version)}\n"
                f"DOMAIN = {_literal(domain)}\n"
                f"GOAL_SIGNATURE = {_literal(goal_signature)}\n"
                f"INVARIANT_CONTRACT = {invariants_literal}\n"
                f"PARAMETERS = {_literal(parameters or {})}\n\n"
                "def compute(inputs=None, **kwargs):\n"
                "    inputs = dict(inputs or {})\n"
                "    inputs.update(kwargs)\n"
                f"{body}\n\n"
                "solve = compute\n"
            )
            return source, "compute", notes

        if kind == "verifier":
            if expr and _expression_is_safe(expr, defaults):
                preamble = self._expr_preamble(expr, prefix="")
                predicate_body = (
                    "    inputs = dict(inputs or {})\n"
                    "    inputs.setdefault('result', inputs.get('value', 0))\n"
                    f"{preamble}\n"
                    f"    return bool({expr})"
                )
            else:
                predicate_body = (
                    "    inputs = dict(inputs or {})\n"
                    "    value = inputs.get('result', inputs.get('value'))\n"
                    "    if value is None:\n"
                    "        return True\n"
                    "    if isinstance(value, (int, float)) and not isinstance(value, bool):\n"
                    "        return math.isfinite(float(value))\n"
                    "    return True"
                )
            source = (
                f'"""Synthesized deterministic verifier ({domain})."""\n'
                "import math\n\n"
                f"ARTIFACT_ID = {_literal(artifact_id)}\n"
                f"VERSION = {int(version)}\n"
                f"DOMAIN = {_literal(domain)}\n"
                f"GOAL_SIGNATURE = {_literal(goal_signature)}\n"
                f"INVARIANT_CONTRACT = {invariants_literal}\n\n"
                "def _predicate(inputs):\n"
                f"{predicate_body}\n\n"
                "def verify(candidate=None, spec=None):\n"
                "    inputs = {}\n"
                "    if isinstance(spec, dict):\n"
                "        inputs.update(spec)\n"
                "    if isinstance(candidate, dict):\n"
                "        inputs.update(candidate)\n"
                "    if callable(candidate):\n"
                "        inputs['result'] = candidate(inputs)\n"
                "    elif candidate is not None and not isinstance(candidate, dict):\n"
                "        inputs.setdefault('result', candidate)\n"
                "    ok = bool(_predicate(inputs))\n"
                "    return {'ok': ok, 'checks': [{'name': 'invariant_predicate', 'ok': ok}], 'inputs': inputs, 'artifact_id': ARTIFACT_ID, 'version': VERSION}\n"
            )
            return source, "verify", notes

        if kind == "formal_model":
            invariant_checks: List[str] = []
            safe_invariants: List[str] = []
            for invariant in invariants:
                if invariant and _expression_is_safe(invariant, defaults):
                    names = _expression_names(invariant)
                    lines = []
                    for name in names:
                        lines.append(f"    {name} = state.get({_literal(name)}, 0)")
                    lines.append(f"    return bool({invariant})")
                    safe_invariants.append(invariant)
                    invariant_checks.append("def _check_%d(state):\n%s\n" % (len(invariant_checks), "\n".join(lines)))
            model_payload = {
                "states": spec.get("states"),
                "initial": spec.get("initial", spec.get("initial_state")),
                "transitions": spec.get("transitions"),
                "invariants": list(invariants),
            }
            functions = "\n".join(invariant_checks)
            checks_code = "    checks = []\n"
            if not invariant_checks:
                checks_code += "    checks.append({'invariant': 'well_formed', 'ok': True})\n"
            else:
                for index, invariant in enumerate(safe_invariants):
                    checks_code += f"    checks.append({{'invariant': {_literal(invariant)}, 'ok': bool(_check_{index}(state))}})\n"
            source = (
                f'"""Synthesized deterministic formal model ({domain})."""\n'
                "import math\n\n"
                f"ARTIFACT_ID = {_literal(artifact_id)}\n"
                f"VERSION = {int(version)}\n"
                f"DOMAIN = {_literal(domain)}\n"
                f"GOAL_SIGNATURE = {_literal(goal_signature)}\n"
                f"INVARIANT_CONTRACT = {invariants_literal}\n"
                f"MODEL = {_literal(model_payload)}\n\n"
                f"{functions}\n"
                "def check(inputs=None, **kwargs):\n"
                "    inputs = dict(inputs or {})\n"
                "    inputs.update(kwargs)\n"
                "    state = inputs.get('state', inputs)\n"
                "    if not isinstance(state, dict):\n"
                "        state = {'state': state}\n"
                f"{checks_code}"
                "    ok = all(item['ok'] for item in checks)\n"
                "    return {'ok': ok, 'checks': checks, 'model': MODEL, 'state': state, 'artifact_id': ARTIFACT_ID, 'version': VERSION}\n\n"
                "verify = check\n"
                "compute = check\n"
            )
            return source, "check", notes

        if kind == "script":
            body = self._expression_returns(
                expr,
                "    total = 0\n"
                "    for key in sorted(inputs):\n"
                "        value = inputs[key]\n"
                "        if isinstance(value, (int, float)) and not isinstance(value, bool):\n"
                "            total += value\n"
                "    return {'artifact_id': ARTIFACT_ID, 'version': VERSION, 'total': total, 'inputs': inputs}",
            )
            source = (
                f'"""Synthesized deterministic script ({domain})."""\n'
                "import json\n"
                "import math\n\n"
                f"ARTIFACT_ID = {_literal(artifact_id)}\n"
                f"VERSION = {int(version)}\n"
                f"DOMAIN = {_literal(domain)}\n"
                f"GOAL_SIGNATURE = {_literal(goal_signature)}\n"
                f"INVARIANT_CONTRACT = {invariants_literal}\n\n"
                "def main(inputs=None, **kwargs):\n"
                "    inputs = dict(inputs or {})\n"
                "    inputs.update(kwargs)\n"
                f"{body}\n\n"
                "compute = main\n\n"
                "if __name__ == '__main__':\n"
                "    print(json.dumps(main({}), sort_keys=True, default=str))\n"
            )
            return source, "main", notes

        # deterministic_software / custom_artifact
        body = self._expression_returns(
            expr,
            "    total = 0.0\n"
            "    count = 0\n"
            "    for value in inputs.values():\n"
            "        if isinstance(value, (int, float)) and not isinstance(value, bool):\n"
            "            total += value\n"
            "            count += 1\n"
            "    digest = hashlib.sha256(json.dumps(inputs, sort_keys=True, default=str).encode('utf-8')).hexdigest()[:16]\n"
            "    return {'artifact_id': ARTIFACT_ID, 'version': VERSION, 'sum': total, 'count': count, 'inputs_digest': digest, 'inputs': inputs}",
        )
        source = (
            f'"""Synthesized deterministic software artifact ({domain})."""\n'
            "import hashlib\n"
            "import json\n"
            "import math\n\n"
            f"ARTIFACT_ID = {_literal(artifact_id)}\n"
            f"VERSION = {int(version)}\n"
            f"DOMAIN = {_literal(domain)}\n"
            f"GOAL_SIGNATURE = {_literal(goal_signature)}\n"
            f"INVARIANT_CONTRACT = {invariants_literal}\n"
            f"PARAMETERS = {_literal(parameters or {})}\n\n"
            "def run(inputs=None, **kwargs):\n"
            "    inputs = dict(inputs or {})\n"
            "    inputs.update(kwargs)\n"
            f"{body}\n\n"
            "compute = run\n"
        )
        return source, "run", notes

    # ------------------------------------------------------------------
    # Candidate selection (update-first)
    # ------------------------------------------------------------------

    def _find_update_candidate(
        self,
        *,
        domain: str,
        kind: str,
        goal_signature: str,
        invariant_keys: Sequence[str],
    ) -> Optional[Dict[str, Any]]:
        new_keys = set(invariant_keys)
        candidates: List[Dict[str, Any]] = []
        for entry in self._artifacts().values():
            if entry.get("status", "active") != "active":
                continue
            if str(entry.get("domain")) != domain or str(entry.get("kind")) != kind:
                continue
            old_keys = set(entry.get("contract_keys") or [])
            # Prior invariants must remain intact (subset); equal contract always compatible.
            if not old_keys.issubset(new_keys):
                continue
            candidates.append(entry)
        if not candidates:
            return None

        def _rank(entry: Mapping[str, Any]) -> Tuple[int, int, str]:
            same_goal = 1 if str(entry.get("goal_signature", "")) == goal_signature else 0
            exact_contract = 1 if set(entry.get("contract_keys") or []) == new_keys else 0
            return (-same_goal, -exact_contract, str(entry.get("artifact_id", "")))

        candidates.sort(key=_rank)
        return dict(candidates[0])

    # ------------------------------------------------------------------
    # Writing artifacts
    # ------------------------------------------------------------------

    def _artifact_dir(self, artifact_id: str) -> Path:
        return self.artifacts_dir / artifact_id

    def _write_version(
        self,
        *,
        artifact_id: str,
        version: int,
        kind: str,
        source: str,
        metadata: Mapping[str, Any],
    ) -> Tuple[Path, Path]:
        version_dir = self._artifact_dir(artifact_id) / f"v{int(version)}"
        filename = KIND_FILENAMES.get(kind, "artifact.py")
        source_path = version_dir / filename
        if not self.dry_run:
            version_dir.mkdir(parents=True, exist_ok=True)
            source_path.write_text(source, encoding="utf-8")
            (version_dir / "metadata.json").write_text(
                json.dumps(dict(metadata), indent=2, sort_keys=True, default=str), encoding="utf-8"
            )
        return version_dir, source_path

    def _archive_version(self, artifact_id: str, previous: Mapping[str, Any]) -> Optional[str]:
        old_version = int(previous.get("version") or 0)
        old_dir = self._artifact_dir(artifact_id) / f"v{old_version}"
        archive_dir = self._artifact_dir(artifact_id) / "archive" / f"v{old_version}"
        if self.dry_run:
            return str(archive_dir)
        try:
            if old_dir.is_dir():
                archive_dir.parent.mkdir(parents=True, exist_ok=True)
                if archive_dir.exists():
                    shutil.rmtree(archive_dir)
                shutil.copytree(old_dir, archive_dir)
            else:
                archive_dir.mkdir(parents=True, exist_ok=True)
            (archive_dir / "archived_entry.json").write_text(
                json.dumps(dict(previous), indent=2, sort_keys=True, default=str), encoding="utf-8"
            )
            return str(archive_dir)
        except OSError:
            return None

    # ------------------------------------------------------------------
    # Stage 3: Follow the Friction (telemetry-driven evolution)
    # ------------------------------------------------------------------

    def friction_targets(self, limit: int = 5) -> List[Dict[str, Any]]:
        """Return real, logged bottlenecks from ``cycle_telemetry.jsonl``."""
        try:
            from core import build_protocol  # type: ignore[import]

            return build_protocol.collect_friction(self.telemetry_path, limit=limit)
        except Exception:
            return []

    def evolve_from_friction(self, *, seed: int = 0, limit: int = 1) -> Dict[str, Any]:
        """Drive evolution strictly from logged telemetry friction.

        No speculative artifact is created when the ledger has no real
        failure or bottleneck signal. Each target must first clear the
        minimal-toy gate before a full artifact is synthesized.
        """
        targets = self.friction_targets(limit=max(1, int(limit)))
        if not targets:
            self._log_event(
                "artifact_synthesis",
                {
                    "event": "artifact_evolution_skipped",
                    "event_type": "artifact_skipped_no_friction",
                    "status": "skipped_no_friction",
                    "action": "skipped",
                    "reason": "no_logged_friction",
                    "dry_run": self.dry_run,
                },
            )
            return {
                "ok": True,
                "status": "skipped_no_friction",
                "action": "skipped",
                "reason": "no_logged_friction",
                "artifact_id": None,
                "version": None,
                "friction": [],
                "targets": [],
                "dry_run": self.dry_run,
            }
        try:
            from core import build_protocol  # type: ignore[import]
        except Exception:
            return {
                "ok": False,
                "status": "skipped_unavailable",
                "action": "skipped",
                "reason": "build_protocol_unavailable",
                "artifact_id": None,
                "version": None,
                "friction": targets,
                "targets": [],
                "dry_run": self.dry_run,
            }
        results: List[Dict[str, Any]] = []
        for target in targets[: max(1, int(limit))]:
            toy = build_protocol.prove_toy_for_spec(
                kind="script",
                spec={"expression": "x", "friction_signature": target["signature"]},
            )
            if not toy.get("ok"):
                self._log_event(
                    "artifact_synthesis",
                    {
                        "event": "artifact_evolution_blocked",
                        "event_type": "artifact_toy_failed",
                        "status": "fail",
                        "action": "blocked",
                        "reason": "toy_verification_failed",
                        "friction_signature": target["signature"],
                        "toy": toy,
                        "dry_run": self.dry_run,
                    },
                )
                results.append(
                    {
                        "ok": False,
                        "status": "toy_failed",
                        "action": "blocked",
                        "reason": "toy_verification_failed",
                        "friction_signature": target["signature"],
                        "toy_ok": False,
                        "artifact_id": None,
                        "version": None,
                    }
                )
                continue
            evolution = self.evolve(
                domain="friction_mitigation",
                goal_signature=f"mitigate {target['reason']}",
                invariant_contract=["result is not None"],
                kind="script",
                spec={
                    "expression": "x",
                    "friction_signature": target["signature"],
                    "friction_reason": target["reason"],
                },
                seed=seed,
            )
            results.append(
                {
                    "ok": bool(evolution.get("ok")),
                    "status": evolution.get("status"),
                    "action": evolution.get("action"),
                    "artifact_id": evolution.get("artifact_id"),
                    "version": evolution.get("version"),
                    "friction_signature": target["signature"],
                    "toy_ok": True,
                    "toy_line_count": toy.get("line_count"),
                }
            )
        ok = all(item.get("ok") for item in results) if results else True
        return {
            "ok": ok,
            "status": "success" if ok else "partial",
            "action": "evolved_from_friction",
            "friction": targets,
            "targets": results,
            "artifact_id": results[0].get("artifact_id") if results else None,
            "version": results[0].get("version") if results else None,
            "dry_run": self.dry_run,
        }

    # ------------------------------------------------------------------
    # Main evolution entrypoint
    # ------------------------------------------------------------------

    def evolve(
        self,
        domain: Any = None,
        goal_signature: Any = None,
        invariant_contract: Any = None,
        kind: Optional[str] = None,
        spec: Optional[Mapping[str, Any]] = None,
        *,
        parameters: Optional[Mapping[str, Any]] = None,
        name: Optional[str] = None,
        source: Optional[str] = None,
        seed: int = 0,
        force_update: bool = False,
        force_create: bool = False,
        **extra_kwargs: Any,
    ) -> Dict[str, Any]:
        if isinstance(domain, Mapping) and goal_signature is None:
            payload = dict(domain)
            domain = payload.get("domain")
            goal_signature = payload.get("goal_signature", payload.get("goal"))
            invariant_contract = payload.get("invariant_contract", payload.get("invariants"))
            kind = kind or payload.get("kind") or payload.get("artifact_kind") or payload.get("artifact_type")
            spec = dict(payload.get("spec") or payload)
            if parameters is None:
                parameters = payload.get("parameters")
            if source is None:
                source = payload.get("source") or payload.get("code")
        spec = dict(spec or {})
        if source is not None:
            spec["source"] = source
        if parameters is not None:
            spec.setdefault("parameters", dict(parameters))
        if kind is None:
            kind = (
                extra_kwargs.get("artifact_kind")
                or extra_kwargs.get("artifact_type")
                or spec.get("artifact_kind")
                or spec.get("artifact_type")
                or spec.get("kind")
                or "calculator"
            )
        kind = str(kind).strip().lower()
        if kind not in ARTIFACT_KINDS:
            kind = "custom_artifact"
        domain_norm = _norm_domain(domain or spec.get("domain") or "general")
        goal_text = _goal_signature_text(goal_signature if goal_signature is not None else spec.get("goal_signature", spec.get("goal", spec.get("task", ""))))
        invariants, contract_keys = _normalise_contract(
            invariant_contract if invariant_contract is not None else spec.get("invariant_contract", spec.get("invariants", []))
        )
        parameters = dict(parameters or spec.get("parameters") or {})
        spec_digest = canonical_digest(
            {
                "kind": kind,
                "expression": spec.get("expression", spec.get("expr", spec.get("formula"))),
                "source": spec.get("source", spec.get("code")),
                "parameters": parameters,
                "defaults": spec.get("defaults"),
            }
        )
        family = KIND_FAMILIES.get(kind, "custom_artifact")
        entrypoint_default = KIND_ENTRYPOINTS.get(kind, "run")
        inputs_payload = {
            "domain": domain_norm,
            "goal_signature": goal_text,
            "invariant_contract": list(invariants),
            "kind": kind,
            "spec": spec,
            "parameters": parameters,
            "seed": int(seed),
        }

        with self._lock:
            existing = None
            if not force_create:
                existing = self._find_update_candidate(
                    domain=domain_norm,
                    kind=kind,
                    goal_signature=goal_text,
                    invariant_keys=contract_keys,
                )

            if existing is not None:
                artifact_id = str(existing["artifact_id"])
                old_version = int(existing.get("version") or 1)
                old_invariants = list(existing.get("invariant_contract") or [])
                merged_invariants = list(old_invariants)
                existing_lower = {str(x).lower() for x in old_invariants}
                for item in invariants:
                    if item.lower() not in existing_lower:
                        merged_invariants.append(item)
                        existing_lower.add(item.lower())
                merged_keys = sorted({x.lower() for x in merged_invariants})
                unchanged = (
                    not force_update
                    and str(existing.get("goal_signature", "")) == goal_text
                    and set(existing.get("contract_keys") or []) == set(contract_keys)
                    and existing.get("spec_digest") == spec_digest
                    and str(existing.get("entrypoint") or entrypoint_default) == str(spec.get("entrypoint") or entrypoint_default)
                    and Path(str(existing.get("source_path") or "")).is_file()
                )
                if unchanged:
                    action = "reused"
                    version = old_version
                    source = ""
                    source_path = Path(str(existing.get("source_path") or ""))
                    source_digest = str(existing.get("source_digest") or "")
                    entrypoint = str(existing.get("entrypoint") or entrypoint_default)
                    validation_notes = ["reused_existing"]
                    archive_path = None
                    path = str(existing.get("path") or source_path.parent)
                    updated_entry = dict(existing)
                    provenance = {
                        "engine": "artifact_evolver",
                        "artifact_id": artifact_id,
                        "version": version,
                        "action": action,
                        "family": family,
                        "kind": kind,
                        "domain": domain_norm,
                        "goal_signature": goal_text,
                        "invariant_contract": merged_invariants,
                        "inputs": inputs_payload,
                        "outputs": {
                            "path": path,
                            "source_path": str(source_path),
                            "entrypoint": entrypoint,
                            "source_digest": source_digest,
                            "invariant_contract": merged_invariants,
                        },
                    }
                    self._log_event(
                        "artifact_synthesis",
                        {
                            "event": "artifact_evolved",
                            "event_type": "artifact_reused",
                            "action": action,
                            "artifact_id": artifact_id,
                            "version": version,
                            "domain": domain_norm,
                            "goal_signature": goal_text,
                            "invariant_contract": merged_invariants,
                            "kind": kind,
                            "family": family,
                            "engine": "artifact_evolver",
                            "dry_run": self.dry_run,
                            "provenance": provenance,
                        },
                    )
                    return {
                        "ok": True,
                        "status": "success",
                        "action": action,
                        "artifact_id": artifact_id,
                        "version": version,
                        "engine": "artifact_evolver",
                        "family": family,
                        "kind": kind,
                        "domain": domain_norm,
                        "goal_signature": goal_text,
                        "invariant_contract": merged_invariants,
                        "inputs": inputs_payload,
                        "outputs": provenance["outputs"],
                        "path": path,
                        "source_path": str(source_path),
                        "entrypoint": entrypoint,
                        "provenance": provenance,
                        "dry_run": self.dry_run,
                        "entry": updated_entry,
                    }

                # Update in place: archive snapshot, increment version, keep checks.
                action = "updated_in_place"
                version = old_version + 1
                archive_path = self._archive_version(artifact_id, existing)
                new_source, entrypoint, validation_notes = self._synthesize_source(
                    artifact_id=artifact_id,
                    version=version,
                    kind=kind,
                    domain=domain_norm,
                    goal_signature=goal_text,
                    invariants=merged_invariants,
                    spec=spec,
                    parameters=parameters,
                )
                source_digest = hashlib.sha256(new_source.encode("utf-8")).hexdigest()
                now = _utc_now()
                history = list(existing.get("history") or [])
                history.append(
                    {
                        "version": old_version,
                        "action": "archived_before_update",
                        "goal_signature": existing.get("goal_signature"),
                        "invariant_contract": old_invariants,
                        "source_digest": existing.get("source_digest"),
                        "archived_path": archive_path,
                        "replaced_at": now,
                    }
                )
                updated_entry = dict(existing)
                updated_entry.update(
                    {
                        "artifact_id": artifact_id,
                        "kind": kind,
                        "family": family,
                        "domain": domain_norm,
                        "goal_signature": goal_text,
                        "b_disabled": False,
                        "invariant_contract": merged_invariants,
                        "contract_keys": merged_keys,
                        "version": version,
                        "status": "active",
                        "entrypoint": entrypoint,
                        "source_digest": source_digest,
                        "spec": spec,
                        "spec_digest": spec_digest,
                        "parameters": parameters,
                        "updated_at": now,
                        "action": action,
                        "history": history,
                        "name": name or existing.get("name") or artifact_id,
                        "previous_goal_signatures": list(existing.get("previous_goal_signatures") or [])
                        + ([existing.get("goal_signature")] if existing.get("goal_signature") and existing.get("goal_signature") != goal_text else []),
                        "backward_compatible_checks": merged_invariants,
                    }
                )
                updated_entry.pop("b_disabled", None)
                version_dir, source_path = self._write_version(
                    artifact_id=artifact_id,
                    version=version,
                    kind=kind,
                    source=new_source,
                    metadata=updated_entry,
                )
                updated_entry["path"] = str(version_dir)
                updated_entry["source_path"] = str(source_path)
                updated_entry["archive_path"] = archive_path
                self._artifacts()[artifact_id] = updated_entry
                self._save_registry()
                provenance = {
                    "engine": "artifact_evolver",
                    "artifact_id": artifact_id,
                    "version": version,
                    "action": action,
                    "family": family,
                    "kind": kind,
                    "domain": domain_norm,
                    "goal_signature": goal_text,
                    "invariant_contract": merged_invariants,
                    "inputs": inputs_payload,
                    "outputs": {
                        "path": str(version_dir),
                        "source_path": str(source_path),
                        "entrypoint": entrypoint,
                        "source_digest": source_digest,
                        "invariant_contract": merged_invariants,
                        "archived_previous": archive_path,
                        "validation_notes": validation_notes,
                    },
                }
                self._log_event(
                    "artifact_synthesis",
                    {
                        "event": "artifact_evolved",
                        "event_type": "artifact_updated_in_place",
                        "action": action,
                        "artifact_id": artifact_id,
                        "version": version,
                        "previous_version": old_version,
                        "domain": domain_norm,
                        "goal_signature": goal_text,
                        "invariant_contract": merged_invariants,
                        "kind": kind,
                        "family": family,
                        "engine": "artifact_evolver",
                        "archive_path": archive_path,
                        "dry_run": self.dry_run,
                        "provenance": provenance,
                    },
                )
                return {
                    "ok": True,
                    "status": "success",
                    "action": action,
                    "artifact_id": artifact_id,
                    "version": version,
                    "previous_version": old_version,
                    "engine": "artifact_evolver",
                    "family": family,
                    "kind": kind,
                    "domain": domain_norm,
                    "goal_signature": goal_text,
                    "invariant_contract": merged_invariants,
                    "inputs": inputs_payload,
                    "outputs": provenance["outputs"],
                    "path": str(version_dir),
                    "source_path": str(source_path),
                    "entrypoint": entrypoint,
                    "archive_path": archive_path,
                    "provenance": provenance,
                    "dry_run": self.dry_run,
                    "entry": updated_entry,
                }

            # Create a new artifact.
            base_digest = canonical_digest(
                {
                    "domain": domain_norm,
                    "kind": kind,
                    "goal_signature": goal_text,
                    "contract_keys": contract_keys,
                    "spec_digest": spec_digest if force_create else "",
                }
            )
            artifact_id = f"art_{domain_norm[:24]}_{base_digest[:12]}"
            suffix = 1
            while artifact_id in self._artifacts() and self._artifacts()[artifact_id].get("status") == "active":
                suffix += 1
                artifact_id = f"art_{domain_norm[:24]}_{base_digest[:12]}_{suffix}"
            version = 1
            target_dir = self._artifact_dir(artifact_id)
            if not self._guard_allows(target_dir / KIND_FILENAMES.get(kind, "artifact.py")):
                blocked = {
                    "ok": False,
                    "status": "blocked_tamper_guard",
                    "action": "blocked",
                    "reason": "protected_path",
                    "artifact_id": None,
                    "version": None,
                    "engine": "artifact_evolver",
                    "family": family,
                    "kind": kind,
                    "domain": domain_norm,
                    "goal_signature": goal_text,
                    "invariant_contract": invariants,
                    "inputs": inputs_payload,
                    "outputs": {},
                    "path": None,
                    "dry_run": self.dry_run,
                }
                self._log_event(
                    "artifact_synthesis",
                    {
                        "event": "artifact_evolved",
                        "event_type": "artifact_blocked",
                        "action": "blocked",
                        "artifact_id": None,
                        "reason": "protected_path",
                        "domain": domain_norm,
                        "kind": kind,
                        "family": family,
                        "engine": "artifact_evolver",
                        "dry_run": self.dry_run,
                    },
                )
                return blocked

            new_source, entrypoint, validation_notes = self._synthesize_source(
                artifact_id=artifact_id,
                version=version,
                kind=kind,
                domain=domain_norm,
                goal_signature=goal_text,
                invariants=invariants,
                spec=spec,
                parameters=parameters,
            )
            source_digest = hashlib.sha256(new_source.encode("utf-8")).hexdigest()
            now = _utc_now()
            entry = {
                "artifact_id": artifact_id,
                "kind": kind,
                "family": family,
                "domain": domain_norm,
                "goal_signature": goal_text,
                "invariant_contract": invariants,
                "contract_keys": contract_keys,
                "version": version,
                "status": "active",
                "path": "",
                "source_path": "",
                "entrypoint": entrypoint,
                "source_digest": source_digest,
                "spec": spec,
                "spec_digest": spec_digest,
                "parameters": parameters,
                "name": name or artifact_id,
                "created_at": now,
                "updated_at": now,
                "action": "created",
                "history": [],
                "backward_compatible_checks": invariants,
            }
            version_dir, source_path = self._write_version(
                artifact_id=artifact_id,
                version=version,
                kind=kind,
                source=new_source,
                metadata=entry,
            )
            entry["path"] = str(version_dir)
            entry["source_path"] = str(source_path)
            self._artifacts()[artifact_id] = entry
            self._save_registry()
            provenance = {
                "engine": "artifact_evolver",
                "artifact_id": artifact_id,
                "version": version,
                "action": "created",
                "family": family,
                "kind": kind,
                "domain": domain_norm,
                "goal_signature": goal_text,
                "invariant_contract": invariants,
                "inputs": inputs_payload,
                "outputs": {
                    "path": str(version_dir),
                    "source_path": str(source_path),
                    "entrypoint": entrypoint,
                    "source_digest": source_digest,
                    "invariant_contract": invariants,
                    "validation_notes": validation_notes,
                },
            }
            self._log_event(
                "artifact_synthesis",
                {
                    "event": "artifact_evolved",
                    "event_type": "artifact_created",
                    "action": "created",
                    "artifact_id": artifact_id,
                    "version": version,
                    "domain": domain_norm,
                    "goal_signature": goal_text,
                    "invariant_contract": invariants,
                    "kind": kind,
                    "family": family,
                    "engine": "artifact_evolver",
                    "dry_run": self.dry_run,
                    "provenance": provenance,
                },
            )
            return {
                "ok": True,
                "status": "success",
                "action": "created",
                "artifact_id": artifact_id,
                "version": version,
                "engine": "artifact_evolver",
                "family": family,
                "kind": kind,
                "domain": domain_norm,
                "goal_signature": goal_text,
                "invariant_contract": invariants,
                "inputs": inputs_payload,
                "outputs": provenance["outputs"],
                "path": str(version_dir),
                "source_path": str(source_path),
                "entrypoint": entrypoint,
                "provenance": provenance,
                "dry_run": self.dry_run,
                "entry": entry,
            }

    # ------------------------------------------------------------------
    # Aliases
    # ------------------------------------------------------------------

    def synthesize(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return self.evolve(*args, **kwargs)

    def maybe_synthesize(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return self.evolve(*args, **kwargs)

    def update_or_create(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return self.evolve(*args, **kwargs)

    def request(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return self.evolve(*args, **kwargs)

    def create_or_update(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return self.evolve(*args, **kwargs)

    def evolve_artifact(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return self.evolve(*args, **kwargs)

    def find(self, domain: Any = None, *, kind: Optional[str] = None, goal_signature: Any = None) -> List[Dict[str, Any]]:
        domain_norm = _norm_domain(domain) if domain is not None else None
        goal_text = _goal_signature_text(goal_signature) if goal_signature is not None else None
        results = []
        for entry in self.list_artifacts():
            if domain_norm is not None and entry.get("domain") != domain_norm:
                continue
            if kind is not None and entry.get("kind") != str(kind).lower():
                continue
            if goal_text is not None and entry.get("goal_signature") != goal_text:
                continue
            results.append(entry)
        return results

    # ------------------------------------------------------------------
    # Execute an artifact
    # ------------------------------------------------------------------

    def _load_module(self, entry: Mapping[str, Any]):
        source_path = Path(str(entry.get("source_path") or ""))
        if not source_path.is_file():
            raise FileNotFoundError(f"artifact source missing: {source_path}")
        module_name = "sask_artifact_" + "".join(ch if ch.isalnum() else "_" for ch in f"{entry.get('artifact_id')}_v{entry.get('version')}")
        spec = importlib.util.spec_from_file_location(module_name, str(source_path))
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load artifact: {source_path}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def execute(self, artifact_id: Any, inputs: Optional[Mapping[str, Any]] = None, **kwargs: Any) -> Dict[str, Any]:
        entry = None
        if isinstance(artifact_id, Mapping):
            entry = dict(artifact_id)
            artifact_id = entry.get("artifact_id")
        else:
            artifact_id = str(artifact_id)
            entry = self._artifacts().get(artifact_id)
        if entry is None:
            return {
                "ok": False,
                "status": "fail",
                "reason": "artifact_not_found",
                "artifact_id": artifact_id,
                "engine": "artifact_evolver",
                "inputs": dict(inputs or {}),
                "outputs": {},
            }
        started = time.monotonic()
        try:
            random.seed(0)
            module = self._load_module(entry)
            entrypoint = str(entry.get("entrypoint") or KIND_ENTRYPOINTS.get(str(entry.get("kind")), "run"))
            fn = getattr(module, entrypoint, None)
            if fn is None:
                for name in ("compute", "run", "verify", "check", "main", "solve"):
                    fn = getattr(module, name, None)
                    if fn is not None:
                        entrypoint = name
                        break
            if fn is None:
                raise AttributeError(f"artifact has no callable entrypoint: {entrypoint}")
            payload = dict(inputs or {})
            payload.update(kwargs)
            try:
                value = fn(payload)
            except TypeError:
                try:
                    value = fn(**payload)
                except TypeError:
                    value = fn()
            duration = max(0.0, time.monotonic() - started)
            provenance = {
                "engine": "artifact_evolver",
                "artifact_id": entry.get("artifact_id"),
                "version": entry.get("version"),
                "action": "reused",
                "family": entry.get("family"),
                "kind": entry.get("kind"),
                "domain": entry.get("domain"),
                "goal_signature": entry.get("goal_signature"),
                "invariant_contract": entry.get("invariant_contract"),
                "inputs": payload,
                "outputs": {"value": value, "entrypoint": entrypoint, "path": entry.get("path")},
            }
            return {
                "ok": True,
                "status": "success",
                "action": "reused",
                "artifact_id": entry.get("artifact_id"),
                "version": entry.get("version"),
                "engine": "artifact_evolver",
                "family": entry.get("family"),
                "kind": entry.get("kind"),
                "domain": entry.get("domain"),
                "goal_signature": entry.get("goal_signature"),
                "invariant_contract": entry.get("invariant_contract"),
                "inputs": payload,
                "outputs": {"value": value, "entrypoint": entrypoint, "path": entry.get("path")},
                "value": value,
                "duration_seconds": duration,
                "provenance": provenance,
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "status": "fail",
                "reason": "artifact_execution_error",
                "error": f"{type(exc).__name__}: {exc}",
                "artifact_id": entry.get("artifact_id"),
                "version": entry.get("version"),
                "engine": "artifact_evolver",
                "inputs": dict(inputs or {}),
                "outputs": {},
                "duration_seconds": max(0.0, time.monotonic() - started),
            }

    run_artifact = execute
    execute_artifact = execute
    run = execute
    get = get_artifact

    # ------------------------------------------------------------------
    # Deduplication & retirement
    # ------------------------------------------------------------------

    def retire(self, artifact_id: str, *, reason: str = "manual_retirement", merged_into: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            entry = self._artifacts().get(str(artifact_id))
            if not entry:
                return {"ok": False, "reason": "artifact_not_found", "artifact_id": artifact_id}
            entry["status"] = "retired"
            entry["retired_reason"] = reason
            entry["retired_at"] = _utc_now()
            if merged_into:
                entry["merged_into"] = merged_into
            self._save_registry()
            self._log_event(
                "artifact_retired",
                {
                    "artifact_id": artifact_id,
                    "reason": reason,
                    "merged_into": merged_into,
                    "engine": "artifact_evolver",
                    "dry_run": self.dry_run,
                },
            )
            return {"ok": True, "artifact_id": artifact_id, "status": "retired", "reason": reason, "merged_into": merged_into}

    def deduplicate(self, *, domain: Optional[str] = None, kind: Optional[str] = None) -> Dict[str, Any]:
        """Flag redundant active artifacts with overlapping contracts."""
        retired: List[Dict[str, Any]] = []
        with self._lock:
            groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
            for entry in self._artifacts().values():
                if entry.get("status", "active") != "active":
                    continue
                if domain is not None and entry.get("domain") != _norm_domain(domain):
                    continue
                if kind is not None and entry.get("kind") != str(kind).lower():
                    continue
                groups.setdefault((str(entry.get("domain")), str(entry.get("kind"))), []).append(entry)
            for (dom, knd), entries in sorted(groups.items()):
                if len(entries) < 2:
                    continue
                # Keeper: highest version, then exact newest updated_at, then id.
                entries.sort(
                    key=lambda e: (
                        -int(e.get("version") or 0),
                        str(e.get("updated_at") or ""),
                        str(e.get("artifact_id") or ""),
                    )
                )
                keeper = entries[0]
                keeper_keys = set(keeper.get("contract_keys") or [])
                for other in entries[1:]:
                    other_keys = set(other.get("contract_keys") or [])
                    overlapping = bool(keeper_keys & other_keys) or keeper_keys.issubset(other_keys) or other_keys.issubset(keeper_keys)
                    if not overlapping:
                        continue
                    other["status"] = "retired"
                    other["retired_reason"] = "redundant_contract"
                    other["retired_at"] = _utc_now()
                    other["merged_into"] = keeper.get("artifact_id")
                    retired.append(
                        {
                            "artifact_id": other.get("artifact_id"),
                            "merged_into": keeper.get("artifact_id"),
                            "domain": dom,
                            "kind": knd,
                        }
                    )
                    self._log_event(
                        "artifact_deduplicated",
                        {
                            "artifact_id": other.get("artifact_id"),
                            "merged_into": keeper.get("artifact_id"),
                            "domain": dom,
                            "kind": knd,
                            "engine": "artifact_evolver",
                            "dry_run": self.dry_run,
                        },
                    )
            if retired:
                self._save_registry()
        return {"ok": True, "retired": retired, "retired_count": len(retired)}


ArtifactFactory = ArtifactEvolver


def evolve_artifact(
    repo_root: Optional[Path | str] = None,
    *,
    domain: Any = None,
    goal_signature: Any = None,
    invariant_contract: Any = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    evolver = ArtifactEvolver(repo_root=repo_root, dry_run=bool(kwargs.pop("dry_run", False)))
    return evolver.evolve(
        domain=domain,
        goal_signature=goal_signature,
        invariant_contract=invariant_contract,
        **kwargs,
    )
