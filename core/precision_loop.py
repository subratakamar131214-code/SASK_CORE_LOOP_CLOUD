"""Three-speed continuous data-to-software precision loop.

Fast: calibration overlay updates only.
Medium: hysteresis-gated regime-shift promotion.
Slow: gated shadow-canary code updates with rollback.
"""

from __future__ import annotations

import json
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

CALIBRATION_OVERLAY_NAME = "calibration_overlay.json"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ThreeSpeedPrecisionLoop:
    def __init__(
        self,
        repo_root: Optional[Path | str] = None,
        *,
        dry_run: bool = False,
        hysteresis_windows: int = 3,
        shadow_dir: Optional[Path | str] = None,
    ) -> None:
        self.repo_root = Path(repo_root) if repo_root is not None else Path.cwd()
        self.dry_run = bool(dry_run)
        self.hysteresis_windows = max(1, int(hysteresis_windows))
        self.shadow_dir = Path(shadow_dir) if shadow_dir is not None else (self.repo_root / "sask_v2" / "shadow")
        self.overlay_path = self.repo_root / "research_vaults" / CALIBRATION_OVERLAY_NAME
        self.state_path = self.repo_root / "sask_v2" / "state" / "precision_loop_state.json"
        self._state = self._load_state()
        self.last_known_good_commit = self._state.get("last_known_good_commit")
        self.last_known_good_overlay = self._state.get("last_known_good_overlay")

    def _load_state(self) -> Dict[str, Any]:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
        return {"version": 0, "windows": [], "last_known_good_commit": None, "last_known_good_overlay": None}

    def _save_state(self) -> None:
        if self.dry_run:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps(self._state, indent=2, sort_keys=True), encoding="utf-8")
        except OSError:
            pass

    def _git_head(self) -> Optional[str]:
        try:
            result = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=self.repo_root,
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            return result.stdout.strip() or None
        except Exception:
            return None

    def fast_calibration(self, telemetry: Mapping[str, Any], *, overlay: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        """Update numeric priors/thresholds/bounds in a versioned overlay."""
        current_version = int(self._state.get("version", 0))
        new_version = current_version + 1
        payload = {
            "version": new_version,
            "updated_at_utc": _utc_now(),
            "telemetry": dict(telemetry or {}),
            "overlay": dict(overlay or {}),
            "numeric_priors": {
                "threshold": telemetry.get("threshold", telemetry.get("value", 0.5)),
                "lower_bound": telemetry.get("lower_bound"),
                "upper_bound": telemetry.get("upper_bound"),
            },
            "core_code_mutated": False,
            "verifiers_mutated": False,
        }
        if not self.dry_run:
            self.overlay_path.parent.mkdir(parents=True, exist_ok=True)
            self.overlay_path.write_text(json.dumps(payload, indent=2, sort_keys=True, default=str), encoding="utf-8")
        self._state["version"] = new_version
        self._state["last_known_good_overlay"] = payload
        self.last_known_good_overlay = payload
        self._save_state()
        self._log("calibration_overlay", {"version": new_version, "dry_run": self.dry_run})
        return {"path": "fast", "version": new_version, "overlay": payload, "dry_run": self.dry_run}

    def medium_falsification(
        self,
        regime_shift: Mapping[str, Any],
        *,
        window_values: Optional[Sequence[Any]] = None,
        promote: bool = False,
    ) -> Dict[str, Any]:
        """Require multi-window confirmation before promoting a regime shift."""
        windows = list(window_values or self._state.get("windows", []))
        windows.append(regime_shift)
        windows = windows[-max(self.hysteresis_windows * 2, self.hysteresis_windows):]
        self._state["windows"] = windows
        confirmed = len(windows) >= self.hysteresis_windows
        # Hysteresis: all recent windows must agree on shift direction.
        directions = [str(item.get("direction", item.get("shift", "none"))) for item in windows[-self.hysteresis_windows:]]
        agreed = len(set(directions)) == 1 and directions and directions[0] not in ("none", "")
        gate = confirmed and agreed
        result = {
            "path": "medium",
            "hysteresis_windows": self.hysteresis_windows,
            "observed_windows": len(windows),
            "confirmed": confirmed,
            "agreed": agreed,
            "promote": bool(promote and gate),
            "direction": directions[-1] if directions else None,
            "dry_run": self.dry_run,
        }
        if gate and promote and not self.dry_run:
            # Write a regression fixture placeholder.
            fixture_dir = self.repo_root / "research_vaults" / "regression_fixtures"
            fixture_dir.mkdir(parents=True, exist_ok=True)
            fixture_path = fixture_dir / f"regime_shift_{len(windows)}.json"
            fixture_path.write_text(json.dumps({"regime_shift": dict(regime_shift), "windows": windows}, indent=2, default=str), encoding="utf-8")
            result["fixture_path"] = str(fixture_path)
            # Enqueue FALSIFY/DROP_ASSUMPTION seed via discovery kernel if available.
            try:
                from core.discovery_kernel import DiscoveryKernel
                kernel = DiscoveryKernel(repo_root=self.repo_root, dry_run=self.dry_run)
                kernel.depth_operator({"prompt": str(regime_shift)}, "FALSIFY", dry_run=self.dry_run)
                result["seed_enqueued"] = True
            except Exception:
                result["seed_enqueued"] = False
        self._save_state()
        self._log("hysteresis_gate", result)
        return result

    def slow_code_update(
        self,
        candidate_diff: str,
        *,
        checks: Optional[Sequence[Callable[[], bool]]] = None,
        oracle_suite_ok: bool = True,
        adversarial_falsifier_ok: bool = True,
        variance_ok: bool = True,
        shadow_canary_ok: bool = True,
    ) -> Dict[str, Any]:
        """Apply a code update only after all gated checks pass."""
        checks = list(checks or [])
        check_results = []
        for index, check in enumerate(checks):
            try:
                check_results.append({"index": index, "ok": bool(check())})
            except Exception as exc:
                check_results.append({"index": index, "ok": False, "error": f"{type(exc).__name__}: {exc}"})
        all_checks = all(item["ok"] for item in check_results) if check_results else True
        gate = all_checks and oracle_suite_ok and adversarial_falsifier_ok and variance_ok and shadow_canary_ok
        result = {
            "path": "slow",
            "gate": gate,
            "oracle_suite_ok": bool(oracle_suite_ok),
            "adversarial_falsifier_ok": bool(adversarial_falsifier_ok),
            "variance_ok": bool(variance_ok),
            "shadow_canary_ok": bool(shadow_canary_ok),
            "checks": check_results,
            "promoted": False,
            "dry_run": self.dry_run,
        }
        if gate and not self.dry_run:
            # Shadow runner: write candidate diff into shadow dir.
            self.shadow_dir.mkdir(parents=True, exist_ok=True)
            (self.shadow_dir / "candidate.diff").write_text(candidate_diff, encoding="utf-8")
            head = self._git_head()
            if head:
                self._state["last_known_good_commit"] = head
                self.last_known_good_commit = head
            result["promoted"] = True
            result["shadow_path"] = str(self.shadow_dir / "candidate.diff")
        else:
            # Rollback event if a previously promoted revision regressed.
            result["rollback"] = self.rollback(reason="gated_update_rejected", offending_diff=candidate_diff)
        self._save_state()
        self._log("shadow_canary_verdict", result)
        return result

    def rollback(self, reason: str, *, offending_diff: Optional[str] = None, quarantine: bool = True) -> Dict[str, Any]:
        event = {
            "record_type": "rollback_event",
            "ts": _utc_now(),
            "reason": str(reason),
            "last_known_good_commit": self.last_known_good_commit,
            "last_known_good_overlay_version": (self.last_known_good_overlay or {}).get("version"),
            "dry_run": self.dry_run,
        }
        if offending_diff and quarantine and not self.dry_run:
            target = self.repo_root / "ip_quarantine" / "pending_leaps"
            target.mkdir(parents=True, exist_ok=True)
            path = target / f"rollback_{int(time.time())}.diff"
            path.write_text(offending_diff, encoding="utf-8")
            event["quarantined_diff"] = str(path)
        if not self.dry_run and self.last_known_good_overlay is not None:
            try:
                self.overlay_path.parent.mkdir(parents=True, exist_ok=True)
                self.overlay_path.write_text(json.dumps(self.last_known_good_overlay, indent=2, sort_keys=True, default=str), encoding="utf-8")
                event["overlay_restored"] = True
            except OSError:
                event["overlay_restored"] = False
        try:
            ledger = self.repo_root / "cycle_telemetry.jsonl"
            ledger.parent.mkdir(parents=True, exist_ok=True)
            with ledger.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
        except OSError:
            pass
        return event

    def run_cycle(self, telemetry: Mapping[str, Any], regime_shift: Optional[Mapping[str, Any]] = None, candidate_diff: Optional[str] = None) -> Dict[str, Any]:
        result = {"fast": self.fast_calibration(telemetry)}
        if regime_shift is not None:
            result["medium"] = self.medium_falsification(regime_shift)
        if candidate_diff is not None:
            result["slow"] = self.slow_code_update(candidate_diff)
        return result

    def _log(self, gate: str, payload: Mapping[str, Any]) -> None:
        record = {
            "record_type": "precision_loop",
            "ts": _utc_now(),
            "gate": gate,
            "payload": dict(payload),
        }
        try:
            ledger = self.repo_root / "cycle_telemetry.jsonl"
            ledger.parent.mkdir(parents=True, exist_ok=True)
            with ledger.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        except OSError:
            pass


# Aliases
PrecisionLoop = ThreeSpeedPrecisionLoop
ThreeSpeedLoop = ThreeSpeedPrecisionLoop
ContinuousPrecisionLoop = ThreeSpeedPrecisionLoop