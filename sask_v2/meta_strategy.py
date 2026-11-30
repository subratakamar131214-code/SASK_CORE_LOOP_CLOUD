"""Self-referential meta-strategy layer: plateau detection, structural shifts,
and an immutability guard for any candidate self-modification.

The guard is deliberately conservative: a mutation payload that mentions a
sealed path in a write-like AST position, or a diff that touches one, is
rejected before anything reaches disk.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

_ROOT = Path(__file__).resolve().parent.parent

PROTECTED_RELATIVE: Tuple[str, ...] = (
    "verify.py",
    "verify_integrity.json",
    "verify_golden_suite.json",
    "verify_holdout_suite.json",
    "cycle_telemetry.py",
    "scale_orchestrator.py",
    "novelty_vault.py",
    "sask_v2/boundary.py",
    "sask_v2/supervisor.py",
    "sask_v2/kernel_manifest.json",
    ".sask_ego_ratchet.json",
)
PROTECTED_PREFIXES: Tuple[str, ...] = ("ip_quarantine/", "artifacts/private_candidates/")
_PROTECTED_BASENAMES = frozenset(Path(name).name for name in PROTECTED_RELATIVE)
_WRITE_MODES = frozenset("wax+")
_WRITE_METHODS = frozenset(
    {
        "write_text",
        "write_bytes",
        "unlink",
        "remove",
        "rmtree",
        "rename",
        "replace",
        "move",
        "copy",
        "copyfile",
        "copy2",
        "chmod",
        "chown",
        "symlink",
        "touch",
        "rmdir",
        "truncate",
    }
)

REPRESENTATION_SHIFTS: Tuple[Dict[str, str], ...] = (
    {
        "id": "symbolic_constraints",
        "description": "Reframe the search as a constraint-satisfaction problem with explicit symbolic invariants.",
    },
    {
        "id": "graph_flows",
        "description": "Reframe the search as a network-flow / cut problem over the dependency graph.",
    },
    {
        "id": "formal_synthesis",
        "description": "Reframe the search as deductive program synthesis from a specification.",
    },
    {
        "id": "probabilistic_programming",
        "description": "Reframe the search as posterior inference in a probabilistic program.",
    },
)
META_TARGETS: Tuple[str, ...] = ("mutation_selection", "abstraction", "goal_generation")


class MutationImmutableError(PermissionError):
    """Raised when a candidate mutation touches a sealed verification/safety file."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def _norm(path: str) -> str:
    return os.path.normcase(str(path)).replace("\\", "/")


def _protected_resolved(root: Path) -> Dict[str, str]:
    mapping: Dict[str, str] = {}
    for name in PROTECTED_RELATIVE:
        mapping[_norm(str((root / name).resolve()))] = name
    return mapping


def _is_protected_literal(value: str) -> Optional[str]:
    candidate = str(value).strip().strip("'\"").replace("\\", "/")
    while candidate.startswith("./"):
        candidate = candidate[2:]
    lowered = candidate.lower()
    if lowered in {name.lower() for name in PROTECTED_RELATIVE}:
        return lowered
    if lowered in _PROTECTED_BASENAMES:
        return lowered
    return None


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _const_strings(node: ast.AST) -> List[str]:
    return [
        item.value
        for item in ast.walk(node)
        if isinstance(item, ast.Constant) and isinstance(item.value, str)
    ]


def _write_literals(source_text: str) -> List[str]:
    """Return protected path literals used in write-like calls, if any."""
    tree = ast.parse(source_text)
    hits: List[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node.func)
        strings = _const_strings(node)
        if name == "open":
            mode = ""
            if (
                len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
            ):
                mode = node.args[1].value
            for keyword in node.keywords:
                if (
                    keyword.arg == "mode"
                    and isinstance(keyword.value, ast.Constant)
                    and isinstance(keyword.value.value, str)
                ):
                    mode = keyword.value.value
            if not any(flag in mode for flag in _WRITE_MODES):
                continue
            strings = [item for item in strings if item != mode]
        elif name not in _WRITE_METHODS:
            continue
        for text in strings:
            match = _is_protected_literal(text)
            if match:
                hits.append(match)
    return sorted(set(hits))


def assert_mutation_allowed(
    changed_paths: Iterable[Path | str],
    *,
    root: Optional[Path | str] = None,
    diff_text: str = "",
    source_text: str = "",
) -> None:
    """Reject any mutation that targets verification, logging, or safety files."""
    boundary_root = Path(root).resolve() if root is not None else _ROOT
    protected = _protected_resolved(boundary_root)
    for raw in changed_paths:
        path = Path(raw)
        if not path.is_absolute():
            rel = os.path.normpath(str(path)).replace("\\", "/")
            if rel in PROTECTED_RELATIVE or any(
                rel.startswith(prefix) for prefix in PROTECTED_PREFIXES
            ):
                raise MutationImmutableError(f"mutation target is sealed: {rel}")
            path = boundary_root / rel
        try:
            resolved = _norm(str(path.resolve()))
        except OSError:
            resolved = _norm(str(path))
        if resolved in protected:
            raise MutationImmutableError(
                f"mutation target is sealed: {protected[resolved]}"
            )
    if diff_text:
        for line in diff_text.splitlines():
            if not line.startswith(
                ("+++ ", "--- ", "rename to ", "rename from ", "diff --git ")
            ):
                continue
            lowered = line.replace("\\", "/").lower()
            for name in PROTECTED_RELATIVE:
                if name.lower() in lowered:
                    raise MutationImmutableError(f"diff touches sealed file: {name}")
    if source_text:
        hits = _write_literals(source_text)
        if hits:
            raise MutationImmutableError(
                "candidate source writes a sealed file: " + ", ".join(hits)
            )


class PlateauDetector:
    """Track validation gains and flag consecutive flat cycles."""

    def __init__(self, window: int = 5, min_improvement: float = 0.01) -> None:
        self.window = max(1, int(window))
        self.min_improvement = max(0.0, float(min_improvement))
        self._best = float("-inf")
        self._flat = 0
        self._scores: List[float] = []

    def record(self, score: Any) -> Dict[str, Any]:
        value = float(score)
        if value > self._best + self.min_improvement:
            self._best = value
            self._flat = 0
        else:
            self._best = max(self._best, value)
            self._flat += 1
        self._scores.append(value)
        if len(self._scores) > self.window * 4:
            self._scores = self._scores[-self.window * 4 :]
        return self.state()

    def state(self) -> Dict[str, Any]:
        plateau = self._flat >= self.window
        return {
            "window": self.window,
            "samples": len(self._scores),
            "best": round(self._best, 6) if self._best > float("-inf") else None,
            "last": round(self._scores[-1], 6) if self._scores else None,
            "flat_cycles": self._flat,
            "plateau": plateau,
            "mode": "explore" if plateau else "exploit",
            "min_improvement": self.min_improvement,
        }

    def recommendation(self) -> Dict[str, Any]:
        state = self.state()
        explore = bool(state["plateau"])
        return {
            **state,
            "structural_rewrite_share": 0.8 if explore else 0.2,
            "local_tweak_share": 0.2 if explore else 0.8,
            "representation_shifts": [item["id"] for item in REPRESENTATION_SHIFTS]
            if explore
            else [],
        }


@dataclass
class MetaStrategyProposal:
    id: str
    target: str
    representation_shift: str
    hypothesis: str
    expected_mechanism: str
    falsification_test: str
    allocation: Dict[str, float] = field(default_factory=dict)
    created_at: str = field(default_factory=_utc_now)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "target": self.target,
            "representation_shift": self.representation_shift,
            "hypothesis": self.hypothesis,
            "expected_mechanism": self.expected_mechanism,
            "falsification_test": self.falsification_test,
            "allocation": dict(self.allocation),
            "created_at": self.created_at,
        }


def _stable_unit(*parts: Any) -> float:
    digest = hashlib.blake2b(
        "\x1f".join(str(part) for part in parts).encode("utf-8"), digest_size=8
    ).digest()
    return int.from_bytes(digest, "big") / float(1 << 64)


def propose(
    plateau_state: Optional[Dict[str, Any]] = None,
    *,
    seed: int = 0,
    cycle: int = 0,
    best_score: float = 0.0,
) -> MetaStrategyProposal:
    state = plateau_state or {}
    flat = int(state.get("flat_cycles") or 0)
    index = int(_stable_unit(seed, flat, cycle, round(float(best_score), 6)) * len(REPRESENTATION_SHIFTS))
    shift = REPRESENTATION_SHIFTS[index % len(REPRESENTATION_SHIFTS)]
    target = META_TARGETS[int(cycle) % len(META_TARGETS)]
    explore = bool(state.get("plateau"))
    allocation = {
        "structural_rewrite_share": 0.8 if explore else 0.4,
        "local_tweak_share": 0.2 if explore else 0.6,
    }
    hypothesis = (
        f"After {flat} flat validation cycles, replacing {target} with a "
        f"{shift['id']} representation will raise held-out generalization."
    )
    falsification = (
        "Held-out score must improve by at least 0.02 with zero invariant "
        "regressions across the full task family; otherwise revert."
    )
    proposal_id = "meta-" + _digest(
        {"target": target, "shift": shift["id"], "flat": flat, "cycle": cycle}
    )[:12]
    return MetaStrategyProposal(
        id=proposal_id,
        target=target,
        representation_shift=shift["id"],
        hypothesis=hypothesis,
        expected_mechanism=shift["description"],
        falsification_test=falsification,
        allocation=allocation,
    )


def validate_proposal(proposal: Any) -> Tuple[bool, str]:
    data = proposal.to_dict() if hasattr(proposal, "to_dict") else dict(proposal or {})
    for name in ("hypothesis", "expected_mechanism", "falsification_test"):
        text = str(data.get(name) or "").strip()
        if len(text) < 20:
            return False, f"{name} is missing or too short"
    return True, "ok"


class SelfModificationPipeline:
    """Propose, sandbox-test, and only then atomically commit a self-edit."""

    def __init__(self, root: Optional[Path | str] = None) -> None:
        self.root = Path(root).resolve() if root is not None else _ROOT
        self._staged: Optional[Dict[str, Any]] = None

    def stage(
        self,
        proposal: Any,
        target_path: Path | str,
        candidate_source: str,
        held_out_cases: Sequence[Dict[str, Any]],
        *,
        baseline_source: str = "",
        baseline_score: float = 0.0,
        min_gain: float = 0.02,
    ) -> Dict[str, Any]:
        ok, reason = validate_proposal(proposal)
        if not ok:
            return {"status": "rejected", "reason": reason}
        try:
            ast.parse(candidate_source)
        except SyntaxError as exc:
            return {"status": "rejected", "reason": f"syntax: {exc.msg}"}
        assert_mutation_allowed(
            [target_path], root=self.root, source_text=candidate_source
        )
        from sask_v2 import falsification

        evaluated = falsification.evaluate_sources(
            candidate_source, baseline_source, held_out_cases
        )
        decision = falsification.decide(
            evaluated, min_gain=min_gain
        )
        path = Path(target_path)
        if not path.is_absolute():
            path = self.root / path
        path = path.resolve()
        try:
            snapshot = path.read_text(encoding="utf-8")
        except OSError:
            snapshot = None
        staged = {
            "proposal": proposal.to_dict() if hasattr(proposal, "to_dict") else dict(proposal),
            "path": str(path),
            "candidate_source": candidate_source,
            "snapshot": snapshot,
            "decision": decision,
            "evaluated": evaluated,
        }
        self._staged = staged
        return {
            "status": "staged",
            "path": path.relative_to(self.root).as_posix()
            if path.is_relative_to(self.root)
            else str(path),
            "decision": decision,
            "evaluation": evaluated,
        }

    def commit(self, staged: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        entry = staged or self._staged
        if not entry:
            return {"status": "refused", "reason": "nothing staged"}
        decision = entry.get("decision") or {}
        if decision.get("action") != "promote":
            return {"status": "refused", "reason": decision.get("reason", "not promoted")}
        path = Path(entry["path"])
        try:
            current = path.read_text(encoding="utf-8")
        except OSError:
            current = None
        if current != entry.get("snapshot"):
            return {"status": "conflict", "reason": "target changed after staging"}
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(entry["candidate_source"], encoding="utf-8")
        os.replace(tmp, path)
        self._staged = None
        return {
            "status": "committed",
            "path": path.relative_to(self.root).as_posix()
            if path.is_relative_to(self.root)
            else str(path),
            "evaluation": entry.get("evaluation"),
        }
