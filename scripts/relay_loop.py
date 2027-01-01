#!/usr/bin/env python3
"""Shared ping-pong relay shift loop.

Runs bounded cycles of the SASK autonomous loop for one runner
(``github_actions`` or ``instabox``), records progress checkpoints in
``state/relay_state.json``, and hands the baton to the other runner at the end
of the shift. The workflow or InstaBox script then pushes the updated
telemetry, fence ledger, and relay state and signals the next runner.

The loop never prints secret values. Child processes get a sanitized
environment.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core import relay_state as rs  # noqa: E402

TELEMETRY_NAME = "cycle_telemetry.jsonl"
FENCE_CANDIDATES = (
    Path("state") / "fence_ledger.jsonl",
    Path("fence_ledger.jsonl"),
)


def count_lines(path: Path) -> int:
    try:
        with open(path, "rb") as handle:
            total = 0
            last = b""
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                total += chunk.count(b"\n")
                last = chunk[-1:]
            if last and last != b"\n":
                total += 1
            return total
    except OSError:
        return 0


def current_commit(repo_root: Path) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=15,
            env=rs.sanitize_env(),
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except OSError:
        pass
    return ""


def fence_path(repo_root: Path) -> Path:
    for candidate in FENCE_CANDIDATES:
        path = repo_root / candidate
        if path.exists():
            return path
    return repo_root / FENCE_CANDIDATES[0]


RELAY_TRACKED_FILES = (
    "cycle_telemetry.jsonl",
    "state/fence_ledger.jsonl",
    "fence_ledger.jsonl",
    "state/relay_state.json",
)


def push_relay_state(
    repo_root: Path,
    branch: str = "v2.0-autonomy",
    message: str = "relay: checkpoint [skip ci]",
    *,
    runner=subprocess.run,
) -> Dict[str, Any]:
    """Commit and push relay checkpoints without force-pushing.

    Used as a heartbeat during a shift so the remote lease stays fresh and the
    other runner cannot take over while this shift is alive.
    """
    root = Path(repo_root)
    existing = [rel for rel in RELAY_TRACKED_FILES if (root / rel).exists()]
    if not existing:
        return {"ok": True, "pushed": False, "reason": "no_tracked_files"}

    def git(args: List[str], timeout: float = 60.0):
        return runner(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=rs.sanitize_env(),
        )

    try:
        added = git(["add", "-f", "--", *existing])
        if added.returncode != 0:
            return {"ok": False, "pushed": False, "stage": "add", "stderr": rs.redact(added.stderr)}
        diff = git(["diff", "--cached", "--quiet"])
        if diff.returncode == 0:
            return {"ok": True, "pushed": False, "reason": "no_changes"}
        committed = git(
            [
                "-c",
                "user.name=github-actions[bot]",
                "-c",
                "user.email=github-actions[bot]@users.noreply.github.com",
                "commit",
                "-m",
                message,
            ]
        )
        if committed.returncode != 0:
            return {"ok": False, "pushed": False, "stage": "commit", "stderr": rs.redact(committed.stderr)}
        last_stderr = ""
        for attempt in (1, 2):
            fetched = git(["fetch", "origin", branch])
            if fetched.returncode == 0:
                rebased = git(["-c", "rebase.autoStash=true", "rebase", f"origin/{branch}"])
                if rebased.returncode == 0:
                    pushed = git(["push", "origin", f"HEAD:{branch}"])
                    if pushed.returncode == 0:
                        return {"ok": True, "pushed": True, "attempt": attempt}
                    last_stderr = rs.redact(pushed.stderr)
                else:
                    last_stderr = rs.redact(rebased.stderr)
            else:
                last_stderr = rs.redact(fetched.stderr)
            git(["rebase", "--abort"])
        return {"ok": False, "pushed": False, "stage": "push", "stderr": last_stderr}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "pushed": False, "stage": "exception", "stderr": rs.redact(str(exc))}


def write_outputs(pairs: Dict[str, Any]) -> None:
    out_file = os.environ.get("GITHUB_OUTPUT")
    if not out_file:
        return
    try:
        with open(out_file, "a", encoding="utf-8") as handle:
            for key, value in pairs.items():
                text = str(value).replace("\n", " ")
                handle.write(f"{key}={text}\n")
    except OSError:
        pass


def run_engineer_cycle(
    *,
    repo_root: Path,
    cycle: int,
    dry_run: bool,
    timeout_seconds: float,
) -> Dict[str, Any]:
    args: List[str] = [
        sys.executable,
        str(repo_root / "engineer.py"),
        "--cycle",
        str(cycle),
        "--seed",
        str(cycle),
        "--repo-root",
        str(repo_root),
    ]
    if dry_run:
        args.append("--dry-run")
    env = rs.sanitize_env()
    started = time.time()
    try:
        completed = subprocess.run(
            args,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=max(30.0, float(timeout_seconds)),
            env=env,
        )
        return {
            "ok": completed.returncode == 0,
            "returncode": completed.returncode,
            "stdout": rs.redact(completed.stdout or ""),
            "stderr": rs.redact(completed.stderr or ""),
            "seconds": round(time.time() - started, 3),
        }
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout if isinstance(exc.stdout, str) else ""
        stderr = exc.stderr if isinstance(exc.stderr, str) else ""
        return {
            "ok": False,
            "returncode": 124,
            "stdout": rs.redact(stdout),
            "stderr": rs.redact(stderr),
            "seconds": round(time.time() - started, 3),
            "timed_out": True,
        }
    except OSError as exc:
        return {
            "ok": False,
            "returncode": 127,
            "stdout": "",
            "stderr": rs.redact(str(exc)),
            "seconds": round(time.time() - started, 3),
        }


def run_shift(
    *,
    runner: str,
    repo_root: Path = REPO_ROOT,
    state_path: Optional[Path] = None,
    max_seconds: int = rs.GITHUB_LOOP_SECONDS,
    shift_seconds: Optional[int] = None,
    lease_seconds: int = rs.DEFAULT_LEASE_SECONDS,
    checkpoint_every: int = 3,
    max_cycles: Optional[int] = None,
    dry_run: bool = True,
    cycle_runner=run_engineer_cycle,
    clock=time.time,
    sleep_fn=time.sleep,
    push_heartbeat: bool = False,
    heartbeat_seconds: float = 300.0,
    cycle_pause_seconds: float = 0.0,
    branch: str = "v2.0-autonomy",
    push_fn=None,
) -> Dict[str, Any]:
    """Run one bounded shift and return a redacted summary."""
    target_state = Path(state_path) if state_path is not None else repo_root / rs.DEFAULT_STATE_RELATIVE
    shift = int(shift_seconds if shift_seconds is not None else rs.default_shift_seconds(runner))
    commit = current_commit(repo_root)
    gap_info: Optional[Dict[str, Any]] = None
    gap_marker: Optional[str] = None
    with rs.state_lock(target_state) as acquired:
        if not acquired:
            return {"ran": False, "acquired": False, "reason": "state_lock_timeout", "runner": runner}
        state = rs.load_state(target_state)
        gap_marker = state.get("last_checkpoint_at") or state.get("updated_at")
        if gap_marker and state.get("last_recovery_gap_recorded_for") == gap_marker:
            gap_info = None
        else:
            gap_info = rs.recovery_gap_info(state)
        result = rs.try_acquire(
            state,
            runner,
            shift_seconds=shift,
            lease_seconds=lease_seconds,
            commit=commit,
        )
        state = result["state"]
        if result.get("acquired") and gap_info:
            state["last_recovery_gap_recorded_for"] = gap_marker
        if result.get("acquired"):
            rs.save_state(state, target_state)
    if not result.get("acquired"):
        return {
            "ran": False,
            "acquired": False,
            "reason": result.get("reason", "lease_held"),
            "holder": result.get("holder"),
            "runner": runner,
        }

    # Startup recovery: log a long heartbeat gap once and resume from the last
    # verified checkpoint. Cycle numbering comes from persisted state, so no
    # completed cycle is replayed.
    if gap_info:
        try:
            telemetry_file = repo_root / TELEMETRY_NAME
            telemetry_file.parent.mkdir(parents=True, exist_ok=True)
            event = {
                "record_type": "recovery_gap",
                "event": "recovery_gap_detected",
                "ts": rs.to_iso(rs.utc_now()),
                "runner": runner,
                "cycle_count": int(state.get("cycle_count", 0) or 0),
                "last_checkpoint_at": gap_info.get("last_heartbeat_at"),
                "recovery_gap_seconds": gap_info["recovery_gap_seconds"],
                "last_verified_checkpoint": gap_info.get("last_verified_checkpoint"),
                "resume_cycle_count": gap_info.get("resume_cycle_count", int(state.get("cycle_count", 0) or 0)),
            }
            with open(telemetry_file, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
        except OSError:
            gap_info = None

    stop = {"signal": None}

    def _handler(signum, _frame):  # pragma: no cover - exercised by signals
        stop["signal"] = signum

    installed = []
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            previous = signal.signal(sig, _handler)
            installed.append((sig, previous))
        except (ValueError, OSError):
            pass

    started = clock()
    deadline = started + max(0.0, float(max_seconds))
    cycle = int(state.get("cycle_count", 0) or 0)
    cycles_run = 0
    cycle_results: List[Dict[str, Any]] = []
    reason = "shift_cap_reached"
    telemetry_file = repo_root / TELEMETRY_NAME
    fence_file = fence_path(repo_root)
    push_callback = push_fn or push_relay_state
    last_heartbeat = started
    heartbeat_pushes = 0
    last_compaction: Optional[Dict[str, Any]] = None
    inbox_forwarder: Optional[Dict[str, Any]] = None

    def _heartbeat(force: bool = False) -> None:
        nonlocal last_heartbeat, heartbeat_pushes
        if not push_heartbeat:
            return
        now = clock()
        if not force and (now - last_heartbeat) < float(heartbeat_seconds):
            return
        outcome = push_callback(
            repo_root,
            branch,
            f"relay({runner}): heartbeat checkpoint [skip ci]",
        )
        last_heartbeat = now
        heartbeat_pushes += 1
        if isinstance(outcome, dict) and outcome.get("ok") is False:
            print(
                "Relay heartbeat push failed; will retry: "
                + rs.redact(str(outcome.get("stderr", outcome.get("reason", "unknown")))),
                file=sys.stderr,
            )

    _heartbeat(force=True)

    try:
        while True:
            if stop["signal"] is not None:
                reason = "signal_received"
                break
            remaining = deadline - clock()
            if remaining <= 0:
                reason = "shift_cap_reached"
                break
            if max_cycles is not None and cycles_run >= int(max_cycles):
                reason = "cycle_limit"
                break

            cycle += 1
            outcome = cycle_runner(
                repo_root=repo_root,
                cycle=cycle,
                dry_run=dry_run,
                timeout_seconds=min(900.0, max(30.0, remaining)),
            )
            cycles_run += 1
            outcome["cycle"] = cycle
            cycle_results.append(outcome)
            if outcome.get("stdout"):
                print(outcome["stdout"].rstrip())
            if outcome.get("stderr"):
                print(outcome["stderr"].rstrip(), file=sys.stderr)
            try:
                from insider_defect_router import observe_report_output

                observe_report_output(
                    repo_root,
                    "\n".join([str(outcome.get("stdout") or ""), str(outcome.get("stderr") or "")]),
                    apply_surgical=False,
                )
            except Exception:
                pass

            should_record = (
                cycles_run % max(1, int(checkpoint_every)) == 0
                or outcome.get("ok") is False
            )
            with rs.state_lock(target_state) as acquired_lock:
                if acquired_lock:
                    latest = rs.load_state(target_state)
                    latest = rs.checkpoint(
                        latest,
                        cycle_count=cycle,
                        commit=current_commit(repo_root) or commit,
                        telemetry_line_count=count_lines(telemetry_file)
                        if should_record
                        else latest.get("telemetry_line_count"),
                        fence_line_count=count_lines(fence_file)
                        if should_record
                        else latest.get("fence_line_count"),
                        lease_seconds=lease_seconds,
                    )
                    rs.save_state(latest, target_state)
            try:
                import cycle_telemetry as _ct

                last_compaction = _ct.maybe_compact_ledger(telemetry_file)
            except Exception:
                last_compaction = None
            try:
                from scripts.inbox_gmail_forwarder import run_forwarder

                inbox_forwarder = run_forwarder(repo_root, dry_run=dry_run)
            except Exception as exc:  # pragma: no cover - non-blocking hook
                inbox_forwarder = {
                    "ok": False,
                    "reason": f"forwarder_error:{type(exc).__name__}",
                }
            _heartbeat()
            if outcome.get("ok") is False and outcome.get("returncode") == 2:
                # Engineer lock contention: another local worker holds the lock.
                reason = "engineer_lock_busy"
                break
            if not outcome.get("ok"):
                sleep_fn(min(5.0, max(0.0, deadline - clock())))
            elif float(cycle_pause_seconds) > 0:
                pause = min(float(cycle_pause_seconds), max(0.0, deadline - clock()))
                if pause > 0:
                    sleep_fn(pause)
    finally:
        for sig, previous in installed:
            try:
                signal.signal(sig, previous)
            except (ValueError, OSError):
                pass

    next_runner = rs.other_runner(runner)
    with rs.state_lock(target_state) as acquired_lock:
        if acquired_lock:
            latest = rs.load_state(target_state)
            latest = rs.checkpoint(
                latest,
                cycle_count=cycle,
                commit=current_commit(repo_root) or commit,
                telemetry_line_count=count_lines(telemetry_file),
                fence_line_count=count_lines(fence_file),
                lease_seconds=lease_seconds,
            )
            if latest.get("active_runner") == runner:
                latest = rs.handoff(
                    latest,
                    next_runner,
                    reason=f"{runner}_{reason}",
                    shift_seconds=rs.default_shift_seconds(next_runner),
                    lease_seconds=rs.DEFAULT_LEASE_SECONDS,
                    commit=current_commit(repo_root) or commit,
                )
            latest = rs.save_state(latest, target_state)
        else:  # pragma: no cover - defensive path
            latest = rs.load_state(target_state)

    memory_invariants_summary: Optional[Dict[str, Any]] = None
    try:
        import cycle_telemetry as _ct

        invariants = _ct.memory_and_signal_invariants(repo_root, ledger_path=telemetry_file)
        memory_invariants_summary = {
            "ok": bool(invariants["ok"]),
            "ledger_ok": bool(invariants["ledger"]["ok"]),
            "rss_ok": bool(invariants["rss"]["ok"]),
            "signal_ok": bool(invariants["signal"]["ok"]),
            "ledger_lines": int(invariants["ledger"].get("lines", 0) or 0),
            "rss_reason": invariants["rss"].get("reason"),
        }
    except Exception:
        memory_invariants_summary = None
    summary = {
        "ran": True,
        "acquired": True,
        "runner": runner,
        "cycles_run": cycles_run,
        "cycle_count": latest.get("cycle_count", cycle),
        "reason": reason,
        "handoff_to": next_runner,
        "last_commit": latest.get("last_commit", ""),
        "telemetry_line_count": latest.get("telemetry_line_count", 0),
        "fence_line_count": latest.get("fence_line_count", 0),
        "heartbeat_pushes": heartbeat_pushes,
        "recovery_gap_seconds": int((gap_info or {}).get("recovery_gap_seconds", 0) or 0),
        "ledger_compaction": last_compaction,
        "memory_invariants": memory_invariants_summary,
        "inbox_forwarder": inbox_forwarder,
        "state": rs.redact_structure(latest),
    }
    write_outputs(
        {
            "ran": "true",
            "handoff_to": next_runner,
            "cycles_run": cycles_run,
            "reason": reason,
        }
    )
    return rs.redact_structure(summary)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run one SASK relay shift")
    parser.add_argument("--runner", required=True, choices=rs.RUNNERS)
    parser.add_argument("--repo-root", default=str(REPO_ROOT))
    parser.add_argument("--state-path", default=None)
    parser.add_argument("--max-seconds", type=int, default=rs.GITHUB_LOOP_SECONDS)
    parser.add_argument("--shift-seconds", type=int, default=None)
    parser.add_argument("--lease-seconds", type=int, default=rs.DEFAULT_LEASE_SECONDS)
    parser.add_argument("--checkpoint-every", type=int, default=3)
    parser.add_argument("--max-cycles", type=int, default=None)
    parser.add_argument(
        "--cycle-pause-seconds",
        type=float,
        default=30.0,
        help="pause between engineer cycles to bound telemetry growth",
    )
    parser.add_argument("--summary-file", default=None)
    parser.add_argument(
        "--push-heartbeat",
        action="store_true",
        help="commit and push state/telemetry periodically to keep the remote lease fresh",
    )
    parser.add_argument("--heartbeat-seconds", type=float, default=300.0)
    parser.add_argument("--branch", default="v2.0-autonomy")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="pass --dry-run to engineer.py (default unless SASK_RELAY_DRY_RUN=0)",
    )
    parser.add_argument(
        "--allow-mutations",
        action="store_true",
        help="run engineer.py without --dry-run",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    dry_run = True
    if args.allow_mutations or os.environ.get("SASK_RELAY_DRY_RUN", "1") == "0":
        dry_run = False
    if args.dry_run:
        dry_run = True
    summary = run_shift(
        runner=args.runner,
        repo_root=Path(args.repo_root),
        state_path=Path(args.state_path) if args.state_path else None,
        max_seconds=args.max_seconds,
        shift_seconds=args.shift_seconds,
        lease_seconds=args.lease_seconds,
        checkpoint_every=args.checkpoint_every,
        max_cycles=args.max_cycles,
        dry_run=dry_run,
        push_heartbeat=args.push_heartbeat,
        heartbeat_seconds=args.heartbeat_seconds,
        cycle_pause_seconds=args.cycle_pause_seconds,
        branch=args.branch,
    )
    print(json.dumps(summary, indent=2, sort_keys=True))
    if args.summary_file:
        try:
            target = Path(args.summary_file)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        except OSError:
            pass
    if not summary.get("ran", False):
        write_outputs({"ran": "false", "handoff_to": ""})
    return 0


if __name__ == "__main__":
    sys.exit(main())

# Skill pointer (loaded on demand only; never imported by this module).
