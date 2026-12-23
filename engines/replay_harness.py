"""Replay & Regression Harness.

Maintains seeded fixtures and golden checks for previously encountered walls
and regressions, then replays deterministic callables against them.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .failure_distiller import wall_signature


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()[:24]


class ReplayRegressionHarness:
    """Seeded fixtures and golden checks, persisted as optional JSON."""

    def __init__(self, state_path: Optional[Path] = None) -> None:
        self.state_path = Path(state_path) if state_path else None
        self.fixtures: Dict[str, Dict[str, Any]] = {}
        self.golden: Dict[str, Dict[str, Any]] = {}
        self.results: List[Dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        if not self.state_path or not self.state_path.is_file():
            return
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.fixtures = dict(payload.get("fixtures") or {})
            self.golden = dict(payload.get("golden") or {})
        except (OSError, ValueError):
            return

    def save(self) -> None:
        if not self.state_path:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
            tmp.write_text(
                json.dumps(
                    {
                        "fixtures": self.fixtures,
                        "golden": self.golden,
                        "updated_at": _utc_now(),
                    },
                    indent=2,
                    sort_keys=True,
                ),
                encoding="utf-8",
            )
            tmp.replace(self.state_path)
        except OSError:
            return

    def register_fixture(
        self,
        fixture_id: str,
        *,
        seed: int,
        wall: Optional[str] = None,
        inputs: Optional[Dict[str, Any]] = None,
        expected: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        record = {
            "fixture_id": str(fixture_id),
            "seed": int(seed),
            "wall_signature": wall_signature(wall or fixture_id),
            "inputs": dict(inputs or {}),
            "expected": dict(expected or {}),
            "registered_at": _utc_now(),
        }
        self.fixtures[record["fixture_id"]] = record
        return dict(record)

    def register_golden(self, name: str, value: Any) -> Dict[str, Any]:
        record = {
            "name": str(name),
            "expected": value,
            "digest": _digest(value),
            "registered_at": _utc_now(),
        }
        self.golden[record["name"]] = record
        return dict(record)

    def replay_fixture(
        self,
        fixture_id: str,
        fn: Callable[[int, Dict[str, Any]], Any],
    ) -> Dict[str, Any]:
        fixture = self.fixtures.get(str(fixture_id))
        if fixture is None:
            return {"ok": False, "fixture_id": fixture_id, "error": "unknown_fixture"}
        try:
            value = fn(int(fixture["seed"]), dict(fixture.get("inputs") or {}))
            ok = True
            error = None
        except Exception as exc:  # noqa: BLE001 - replay reports failure cleanly
            value = None
            ok = False
            error = f"{type(exc).__name__}: {exc}"
        result = {
            "ok": ok,
            "fixture_id": fixture_id,
            "seed": fixture["seed"],
            "digest": _digest(value) if ok else None,
            "value": value,
            "error": error,
            "wall_signature": fixture.get("wall_signature"),
        }
        self.results.append(result)
        return result

    def check_golden(self, name: str, value: Any) -> Dict[str, Any]:
        record = self.golden.get(str(name))
        if record is None:
            return {"ok": False, "name": name, "error": "unknown_golden"}
        digest = _digest(value)
        match = digest == record.get("digest")
        result = {
            "ok": bool(match),
            "name": name,
            "value_digest": digest,
            "expected_digest": record.get("digest"),
            "regression": not match,
        }
        self.results.append(result)
        return result

    def run_deterministic(
        self,
        fn: Callable[[int, Dict[str, Any]], Any],
        *,
        seed: int = 0,
        runs: int = 2,
    ) -> Dict[str, Any]:
        """Replay a callable several times and check identical outputs."""
        digests: List[str] = []
        for _ in range(max(1, int(runs))):
            value = fn(int(seed), {})
            digests.append(_digest(value))
        ok = len(set(digests)) == 1
        result = {
            "ok": ok,
            "seed": int(seed),
            "runs": len(digests),
            "digests": digests,
            "deterministic": ok,
        }
        self.results.append(result)
        return result

    def status(self) -> Dict[str, Any]:
        return {
            "available": True,
            "engine": "replay_harness",
            "fixtures": len(self.fixtures),
            "golden": len(self.golden),
            "results": len(self.results),
        }
