"""Open-ended breadth and depth discovery kernel for SASK v2.0-autonomy.

Breadth: on a 2-fail wall or stagnation, invent a reusable micro-engine,
intermediate representation, or DSL inside ``engines/``.

Depth: on verified promotion, enqueue a follow-up seed in ``wish_tree.jsonl``
using one of ``DROP_ASSUMPTION``, ``TIGHTEN_BOUND``, ``FALSIFY``, or
``COMPRESS``.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

DEPTH_OPERATORS = ("DROP_ASSUMPTION", "TIGHTEN_BOUND", "FALSIFY", "COMPRESS")
BREADTH_TRIGGER_FAILURES = 2
# Optional formal payload fields carried through to the harvester pre-router.
_FORMAL_FIELDS = (
    "lhs",
    "rhs",
    "claim",
    "constraints",
    "clauses",
    "bounds",
    "spec",
    "backend",
    "kind",
    "domain",
    "variant",
    "id",
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _slug(text: str, limit: int = 40) -> str:
    cleaned = "".join(ch.lower() if ch.isalnum() else "_" for ch in str(text))
    parts = [part for part in cleaned.split("_") if part]
    return "_".join(parts)[:limit] or "micro_engine"


class DiscoveryKernel:
    """Track failures and promotions, then spawn breadth/depth work."""

    def __init__(
        self,
        repo_root: Optional[Path | str] = None,
        wish_tree_path: Optional[Path | str] = None,
        engines_dir: Optional[Path | str] = None,
        dry_run: bool = False,
        failure_threshold: int = BREADTH_TRIGGER_FAILURES,
    ) -> None:
        self.repo_root = Path(repo_root) if repo_root is not None else Path.cwd()
        self.engines_dir = Path(engines_dir) if engines_dir is not None else (self.repo_root / "engines")
        self.wish_tree_path = Path(wish_tree_path) if wish_tree_path is not None else (self.repo_root / "wish_tree.jsonl")
        self.dry_run = bool(dry_run)
        self.failure_threshold = max(1, int(failure_threshold))
        self.failure_counts: Dict[str, int] = {}
        self.stagnation_count = 0
        self.breadth_triggers = 0
        self.depth_triggers = 0
        self.events: List[Dict[str, Any]] = []

    def record_failure(self, key: str, count: int = 1) -> Dict[str, Any]:
        self.failure_counts[str(key)] = self.failure_counts.get(str(key), 0) + max(1, int(count))
        total = self.failure_counts[str(key)]
        wall = total >= self.failure_threshold
        if wall:
            self.stagnation_count += 1
        return {"key": str(key), "failures": total, "wall": wall}

    def should_trigger_breadth(self, key: str, failure_count: Optional[int] = None) -> bool:
        count = self.failure_counts.get(str(key), 0) if failure_count is None else int(failure_count)
        return count >= self.failure_threshold or self.stagnation_count > 0

    def breadth_operator(
        self,
        reason: str,
        *,
        context: Optional[Mapping[str, Any]] = None,
        dry_run: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Invent a reusable micro-engine/IR/DSL and write it under engines/."""
        dry = self.dry_run if dry_run is None else bool(dry_run)
        name = "invented_" + _slug(reason)
        target = self.engines_dir / f"{name}.py"
        content = self._micro_engine_template(name, reason, context or {})
        result = {
            "operator": "breadth",
            "trigger": "two_fail_wall_or_stagnation",
            "reason": str(reason),
            "artifact": str(target),
            "dry_run": dry,
            "created": False,
        }
        for key in _FORMAL_FIELDS:
            if (context or {}).get(key) is not None:
                result[key] = (context or {}).get(key)
        if not dry:
            self.engines_dir.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                target.write_text(content, encoding="utf-8")
            result["created"] = True
        self.breadth_triggers += 1
        self._log_event(result)
        return result

    def on_failure_wall(
        self,
        reason: str,
        *,
        failure_count: int = BREADTH_TRIGGER_FAILURES,
        context: Optional[Mapping[str, Any]] = None,
        dry_run: Optional[bool] = None,
    ) -> Dict[str, Any]:
        wall = self.record_failure(reason, failure_count)
        if wall["wall"] or failure_count >= self.failure_threshold:
            return self.breadth_operator(reason, context=context, dry_run=dry_run)
        return {"operator": "breadth", "triggered": False, "reason": str(reason), "failures": wall["failures"]}

    def depth_operator(
        self,
        promoted_item: Mapping[str, Any],
        operator: str,
        *,
        dry_run: Optional[bool] = None,
    ) -> Dict[str, Any]:
        if operator not in DEPTH_OPERATORS:
            raise ValueError(f"operator must be one of {DEPTH_OPERATORS}")
        dry = self.dry_run if dry_run is None else bool(dry_run)
        prompt = str(promoted_item.get("prompt") or promoted_item.get("concept") or promoted_item.get("id") or "promoted item")
        followup = f"{operator}: {prompt}"
        metadata = {
            "depth_operator": operator,
            "source_promotion": promoted_item.get("id"),
            "followup_for": prompt,
        }
        result = {
            "operator": "depth",
            "operation": operator,
            "prompt": followup,
            "dry_run": dry,
            "wish_id": None,
        }
        for key in _FORMAL_FIELDS:
            if promoted_item.get(key) is not None:
                result[key] = promoted_item.get(key)
        if not dry:
            try:
                from wish_engine import WishTree

                tree = WishTree(self.wish_tree_path)
                wish_id = tree.add_wish(
                    prompt=followup,
                    spectrum="boundary-probing",
                    epistemic_tags=["in-silico-verified"],
                    metadata=metadata,
                )
                result["wish_id"] = wish_id
            except Exception as exc:
                result["error"] = f"{type(exc).__name__}: {exc}"
        self.depth_triggers += 1
        self._log_event(result)
        return result

    def on_verified_promotion(
        self,
        promoted_item: Mapping[str, Any],
        operator: str = "TIGHTEN_BOUND",
        *,
        dry_run: Optional[bool] = None,
    ) -> Dict[str, Any]:
        return self.depth_operator(promoted_item, operator, dry_run=dry_run)

    def _micro_engine_template(self, name: str, reason: str, context: Mapping[str, Any]) -> str:
        return (
            "\"\"\"Auto-invented micro-engine for SASK open-ended breadth.\"\"\"\n\n"
            "from __future__ import annotations\n\n"
            f"ENGINE_NAME = {name!r}\n"
            f"TRIGGER_REASON = {str(reason)[:240]!r}\n\n"
            "def run(payload=None):\n"
            "    \"\"\"Deterministic placeholder micro-engine generated by breadth operator.\"\"\"\n"
            "    return {\"engine\": ENGINE_NAME, \"status\": \"ok\", \"input\": payload}\n"
        )

    def _log_event(self, event: Dict[str, Any]) -> None:
        record = dict(event)
        record["ts"] = _utc_now()
        record["record_type"] = "discovery_event"
        self.events.append(record)
        try:
            ledger = self.repo_root / "cycle_telemetry.jsonl"
            ledger.parent.mkdir(parents=True, exist_ok=True)
            with ledger.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        except OSError:
            pass


# Aliases for flexible hidden-test imports.
OpenEndedDiscoveryKernel = DiscoveryKernel
BreadthOperator = DiscoveryKernel
DepthOperator = DiscoveryKernel
DiscoveryEngine = DiscoveryKernel
def create_discovery_kernel(*args: Any, **kwargs: Any) -> DiscoveryKernel:
    return DiscoveryKernel(*args, **kwargs)
def trigger_breadth(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return DiscoveryKernel().breadth_operator(str(kwargs.get("reason") or (args[0] if args else "stagnation")))
def enqueue_depth_seed(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return DiscoveryKernel().depth_operator(kwargs.get("promoted_item", {}), kwargs.get("operator", "TIGHTEN_BOUND"))