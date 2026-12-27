#!/usr/bin/env python3
"""Watchdog for the SASK relay baton.

Checks whether the active lease is expired or stale. If InstaBox is reachable it
hands the baton to InstaBox; if InstaBox answers 409 ``machine_cooldown`` or is
not configured, it records the cooldown and hands the baton to GitHub Actions.
Output is redacted and never contains API keys.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core import relay_state as rs  # noqa: E402


def _cli_env() -> Dict[str, str]:
    env = rs.sanitize_env()
    api_key = os.environ.get("INSTABOX_API_KEY")
    if api_key:
        # The InstaBox CLI needs the key; child output is redacted before print.
        env["INSTABOX_API_KEY"] = api_key
    return env


def probe_instabox(machine: str, *, runner=subprocess.run) -> Dict[str, Any]:
    """Return a small availability map without exposing credentials."""
    if not machine:
        return {"ok": False, "code": "machine_not_configured"}
    cli = shlex.split(os.environ.get("INSTABOX_CLI", "npx --yes instabox@latest"))
    args = [*cli, "get", machine, "--json"]
    try:
        completed = runner(
            args,
            capture_output=True,
            text=True,
            timeout=90,
            env=_cli_env(),
        )
    except FileNotFoundError:
        return {"ok": False, "code": "cli_not_found"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "code": "probe_timeout"}
    except OSError as exc:
        return {"ok": False, "code": "probe_error", "text": rs.redact(str(exc))}

    stdout = rs.redact(completed.stdout or "")
    stderr = rs.redact(completed.stderr or "")
    payload: Any = None
    for candidate in (completed.stdout or "", stderr):
        text = candidate.strip()
        if not text:
            continue
        try:
            payload = json.loads(text)
            break
        except ValueError:
            continue
    probe_text = f"{stdout}\n{stderr}"
    if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
        error = payload["error"]
        code = str(error.get("code", "error"))
        retry = error.get("retryAfterSeconds") or rs.parse_retry_after_seconds(probe_text)
        result: Dict[str, Any] = {"ok": False, "code": code}
        if retry:
            result["retry_after_seconds"] = int(retry)
        if code == "machine_cooldown" or rs.detect_machine_cooldown(probe_text):
            result["code"] = "machine_cooldown"
            result["text"] = probe_text[-500:]
        return result
    if completed.returncode != 0:
        if rs.detect_machine_cooldown(probe_text):
            return {
                "ok": False,
                "code": "machine_cooldown",
                "retry_after_seconds": rs.parse_retry_after_seconds(probe_text),
                "text": probe_text[-500:],
            }
        lowered = probe_text.lower()
        for token in ("revoked_key", "not_logged_in", "suspended"):
            if token in lowered:
                return {"ok": False, "code": token, "text": probe_text[-500:]}
        if "timeout" in lowered or "timed out" in lowered:
            return {"ok": False, "code": "wake_timeout", "text": probe_text[-500:]}
        return {
            "ok": False,
            "code": "cli_error",
            "text": probe_text[-500:],
        }
    if isinstance(payload, dict):
        cooldown_until = rs.parse_iso(payload.get("cooldownUntil"))
        if cooldown_until is not None:
            remaining = int((cooldown_until - rs.utc_now()).total_seconds())
            if remaining > 0:
                return {
                    "ok": False,
                    "code": "machine_cooldown",
                    "retry_after_seconds": remaining,
                }
    return {"ok": True, "code": "available"}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="SASK relay watchdog")
    parser.add_argument("--state", default=str(rs.DEFAULT_STATE_PATH))
    parser.add_argument("--machine", default=os.environ.get("INSTABOX_MACHINE", ""))
    parser.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT"))
    parser.add_argument("--commit", default="")
    parser.add_argument("--skip-probe", action="store_true")
    parser.add_argument(
        "--probe-only",
        action="store_true",
        help="probe InstaBox and print the redacted result without changing state",
    )
    args = parser.parse_args(argv)

    if args.probe_only:
        probe = probe_instabox(args.machine)
        payload = rs.redact_structure(
            {"ok": True, "machine": args.machine, "probe": probe}
        )
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0

    state_path = Path(args.state)

    def _probe() -> Dict[str, Any]:
        if args.skip_probe:
            return {"ok": False, "code": "probe_skipped"}
        return probe_instabox(args.machine)

    with rs.state_lock(state_path) as acquired:
        if not acquired:
            print(json.dumps({"ok": False, "error": "state_lock_timeout"}))
            return 0
        state = rs.load_state(state_path)
        if args.commit:
            state["last_commit"] = args.commit
        new_state, decision = rs.watchdog_decide(state, instabox_probe=_probe)
        rs.save_state(new_state, state_path)

    payload = rs.redact_structure(
        {
            "ok": True,
            "decision": decision,
            "state": new_state,
        }
    )
    print(json.dumps(payload, indent=2, sort_keys=True))
    if args.github_output:
        try:
            with open(args.github_output, "a", encoding="utf-8") as handle:
                handle.write(f"action={decision.get('action', 'noop')}\n")
                handle.write(f"reason={decision.get('reason', '')}\n")
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
