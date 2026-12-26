#!/usr/bin/env python3
"""Permanent rollout helper for the ``v2.0-autonomy`` branch.

Only two modes exist:

* ``--status`` reports ``present`` / ``missing`` / ``403`` / ``404`` for each
  required deployment credential. It never prints a credential value.
* ``--push`` pushes ``origin/v2.0-autonomy`` without force-push, syncs the
  InstaBox mirror, restarts the 24/7 runner, verifies live
  ``cycle_telemetry.jsonl`` growth, and records rollback steps when a stage
  fails.

This script deliberately contains no secret-import logic and no self-destruct
logic. It never reads a secret file and never prompts for a secret.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

BRANCH = "v2.0-autonomy"
DEFAULT_CLOUD_ROOT = "/data/SASK_CORE_LOOP_CLOUD"
RUNNER_REL = "deploy/instabox/run_session.sh"
TELEMETRY_REL = "cycle_telemetry.jsonl"
REPORT_REL = "reports/vault_push_report.json"

REQUIRED_CREDENTIALS = (
    "INSTABOX_HOST",
    "INSTABOX_PORT",
    "INSTABOX_SSH_KEY",
    "GH_DISPATCH_TOKEN",
    "WATCHDOG_TOKEN",
)

# Strict allow-list for child processes. Everything else (tokens, keys,
# passwords, arbitrary user variables) is removed from the child environment.
SAFE_ENV_KEYS = (
    "PATH",
    "PATH_EXT",
    "PATHEXT",
    "HOME",
    "USERPROFILE",
    "USERNAME",
    "LOGNAME",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "SHELL",
    "TERM",
    "LANG",
    "LC_ALL",
    "TEMP",
    "TMP",
    "TMPDIR",
    "APPDATA",
    "LOCALAPPDATA",
    "XDG_CONFIG_HOME",
    "GH_CONFIG_DIR",
    "GH_HOST",
    "GH_REPO",
    "SSH_AUTH_SOCK",
    "SSH_AGENT_PID",
    "SSH_CONFIG",
    "GIT_EXEC_PATH",
    "GIT_CONFIG_GLOBAL",
    "GIT_TERMINAL_PROMPT",
    "SASK_SSH_IDENTITY",
)

SECRET_ENV_MARKERS = (
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "CREDENTIAL",
    "PRIVATE",
    "API_KEY",
    "SSH_KEY",
)

FORCE_PUSH_FLAGS = ("--force", "-f", "--force-with-lease", "--force-if-includes")


# ---------------------------------------------------------------------------
# Redaction and environment hygiene
# ---------------------------------------------------------------------------


def redact(value: Any, secrets: Iterable[str]) -> str:
    """Replace every non-empty secret value in ``value`` with [REDACTED]."""
    text = "" if value is None else str(value)
    for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
        text = text.replace(secret, "[REDACTED]")
    return text


def redact_structure(value: Any, secrets: Iterable[str]) -> Any:
    """Recursively redact strings inside a JSON-like structure."""
    secret_list = [s for s in secrets if s]
    if isinstance(value, str):
        return redact(value, secret_list)
    if isinstance(value, list):
        return [redact_structure(item, secret_list) for item in value]
    if isinstance(value, tuple):
        return [redact_structure(item, secret_list) for item in value]
    if isinstance(value, dict):
        return {str(k): redact_structure(v, secret_list) for k, v in value.items()}
    return value


def sanitize_env(source: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Return a child environment that contains no secret-like variables."""
    src = dict(os.environ if source is None else source)
    clean: Dict[str, str] = {}
    for key in SAFE_ENV_KEYS:
        if key in src:
            clean[key] = src[key]
    # Defence in depth: remove anything whose name still looks secret-like.
    for key in list(clean):
        upper = key.upper()
        if any(marker in upper for marker in SECRET_ENV_MARKERS):
            clean.pop(key, None)
    return clean


def _secrets_from_env(env: Optional[Mapping[str, str]] = None) -> List[str]:
    source = dict(os.environ if env is None else env)
    return [str(source[name]) for name in REQUIRED_CREDENTIALS if source.get(name)]


# ---------------------------------------------------------------------------
# Generic command runner (stdin-capable, never argv-leaking)
# ---------------------------------------------------------------------------


def run_command(
    args: Sequence[str],
    *,
    input_text: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    cwd: Optional[Path | str] = None,
    runner: Callable[..., Any] = subprocess.run,
    timeout: float = 120.0,
) -> Dict[str, Any]:
    """Run ``args`` with a sanitized environment and optional stdin text.

    Secret values passed through ``input_text`` travel over stdin only and are
    never placed in ``argv``. The returned dict contains the argv for audit,
    but never the stdin content.
    """
    argv = [str(item) for item in args]
    child_env = sanitize_env(env)
    kwargs: Dict[str, Any] = {
        "input": input_text,
        "capture_output": True,
        "text": True,
        "env": child_env,
        "timeout": timeout,
    }
    if cwd is not None:
        kwargs["cwd"] = str(cwd)
    try:
        completed = runner(argv, **kwargs)
    except FileNotFoundError as exc:
        return {
            "ok": False,
            "returncode": 127,
            "stdout": "",
            "stderr": f"command not found: {type(exc).__name__}",
            "argv": argv,
        }
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "returncode": 124,
            "stdout": "",
            "stderr": "command timed out",
            "argv": argv,
        }
    except OSError as exc:
        return {
            "ok": False,
            "returncode": 126,
            "stdout": "",
            "stderr": f"command failed to start: {type(exc).__name__}",
            "argv": argv,
        }
    return {
        "ok": getattr(completed, "returncode", 1) == 0,
        "returncode": int(getattr(completed, "returncode", 1)),
        "stdout": getattr(completed, "stdout", "") or "",
        "stderr": getattr(completed, "stderr", "") or "",
        "argv": argv,
    }


# ---------------------------------------------------------------------------
# Preflight status
# ---------------------------------------------------------------------------


def _classify_gh_error(text: str) -> str:
    lowered = (text or "").lower()
    if "404" in lowered or "not found" in lowered:
        return "404"
    if "403" in lowered or "forbidden" in lowered:
        return "403"
    if (
        "auth login" in lowered
        or "not logged" in lowered
        or "authentication" in lowered
        or "gh_token" in lowered
        or "unauthorized" in lowered
    ):
        return "403"
    return "missing"


def detect_repo(
    repo_root: Optional[Path | str] = None,
    runner: Callable[..., Any] = subprocess.run,
) -> Optional[str]:
    """Resolve ``owner/repo`` from GH_REPO or the git remote (never printed)."""
    env_repo = os.environ.get("GH_REPO")
    if env_repo:
        return env_repo
    root = Path(repo_root) if repo_root else Path(__file__).resolve().parent.parent
    result = run_command(
        ["git", "-C", str(root), "config", "--get", "remote.origin.url"],
        runner=runner,
        timeout=30.0,
    )
    if not result["ok"]:
        return None
    url = (result.get("stdout") or "").strip()
    match = re.search(r"github\.com[:/]+([^/\s]+)/([^/\s]+?)(?:\.git)?$", url)
    if not match:
        return None
    return f"{match.group(1)}/{match.group(2)}"


def list_github_secret_names(
    repo: Optional[str] = None,
    *,
    runner: Callable[..., Any] = subprocess.run,
    repo_root: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """List repository secret names only; classify auth/visibility failures."""
    args = ["gh", "secret", "list"]
    if repo:
        args += ["--repo", repo]
    result = run_command(args, runner=runner, cwd=repo_root, timeout=60.0)
    if not result["ok"]:
        blob = f"{result.get('stderr', '')}\n{result.get('stdout', '')}"
        status = _classify_gh_error(blob)
        return {
            "ok": False,
            "status": status,
            "names": [],
            "reason": "gh_secret_list_failed",
        }
    names: List[str] = []
    for line in (result.get("stdout") or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        names.append(line.split()[0])
    return {"ok": True, "status": "present", "names": sorted(set(names)), "reason": "ok"}


def preflight_status(
    required: Sequence[str] = REQUIRED_CREDENTIALS,
    *,
    repo: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    secret_names: Optional[Iterable[str]] = None,
    lister: Callable[..., Any] = subprocess.run,
    repo_root: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Report only ``present`` / ``missing`` / ``403`` / ``404`` per name."""
    source = dict(os.environ if env is None else env)
    local_present = {name for name in required if str(source.get(name, "")).strip()}
    statuses: Dict[str, str] = {}
    listing: Dict[str, Any] = {"ok": True, "status": "present", "names": []}

    if secret_names is not None:
        listed = set(secret_names)
    elif len(local_present) == len(required):
        listed = set()
    else:
        listing = list_github_secret_names(repo, runner=lister, repo_root=repo_root)
        listed = set(listing.get("names") or [])

    for name in required:
        if name in local_present or name in listed:
            statuses[name] = "present"
        elif listing.get("status") in ("403", "404"):
            statuses[name] = str(listing["status"])
        else:
            statuses[name] = "missing"

    present = all(value == "present" for value in statuses.values())
    if present:
        overall = "present"
    elif "403" in statuses.values():
        overall = "403"
    elif "404" in statuses.values():
        overall = "404"
    else:
        overall = "missing"

    return {
        "ok": present,
        "overall": overall,
        "statuses": statuses,
        "missing": [name for name, value in statuses.items() if value != "present"],
        "repo": repo,
    }


# ---------------------------------------------------------------------------
# Rollout: push -> sync -> restart -> telemetry
# ---------------------------------------------------------------------------


def _line_count(path: Path) -> Optional[int]:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            return sum(1 for _ in handle)
    except OSError:
        return None


def _default_spawner(argv: Sequence[str], cwd: Path, env: Mapping[str, str]) -> int:
    reports = Path(cwd) / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    log_path = reports / "session.log"
    kwargs: Dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    with log_path.open("ab") as log_handle:
        process = subprocess.Popen(
            [str(item) for item in argv],
            cwd=str(cwd),
            env=dict(env),
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            **kwargs,
        )
    return int(process.pid)


def _rollback_steps(
    completed: Sequence[str],
    repo_root: Path,
    cloud_root: Path,
    previous_cloud_sha: Optional[str],
    pushed_sha: Optional[str],
) -> List[str]:
    steps: List[str] = []
    if "restart_runner" in completed:
        steps.append(
            "stop the restarted runner process and start the previous commit in "
            f"{cloud_root}"
        )
    if "sync_instabox" in completed:
        if previous_cloud_sha:
            steps.append(
                f"git -C {cloud_root} reset --hard {previous_cloud_sha}  "
                "# restore the pre-sync InstaBox mirror commit"
            )
        else:
            steps.append(
                f"git -C {cloud_root} reset --hard HEAD~1  "
                "# restore the pre-sync InstaBox mirror commit"
            )
    if "git_push" in completed:
        if pushed_sha:
            steps.append(
                f"git -C {repo_root} revert --no-edit {pushed_sha} && "
                f"git -C {repo_root} push origin {BRANCH}  "
                "# forward revert; never force-push shared history"
            )
        else:
            steps.append(
                f"git -C {repo_root} revert --no-edit HEAD && "
                f"git -C {repo_root} push origin {BRANCH}  "
                "# forward revert; never force-push shared history"
            )
    return steps


def _remote_ssh_args(
    host: str,
    port: Optional[str],
    ssh_key_path: Optional[str],
) -> List[str]:
    args = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=accept-new",
    ]
    if ssh_key_path:
        args += ["-i", ssh_key_path]
    if port:
        args += ["-p", str(port)]
    args.append(host)
    return args


def push_rollout(
    repo_root: Path | str,
    *,
    repo: Optional[str] = None,
    branch: str = BRANCH,
    cloud_root: Path | str = DEFAULT_CLOUD_ROOT,
    required: Sequence[str] = REQUIRED_CREDENTIALS,
    env: Optional[Mapping[str, str]] = None,
    runner: Callable[..., Any] = subprocess.run,
    spawner: Callable[..., int] = _default_spawner,
    telemetry_probe: Optional[Callable[[], Optional[int]]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    ssh_key_path: Optional[str] = None,
    timeout: float = 120.0,
    telemetry_wait_seconds: float = 20.0,
    poll_interval: float = 1.0,
) -> Dict[str, Any]:
    """Run the full rollout and record rollback steps on any partial failure."""
    root = Path(repo_root)
    cloud = Path(cloud_root)
    env_source = dict(os.environ if env is None else env)
    secret_values = _secrets_from_env(env_source)
    report: Dict[str, Any] = {
        "ok": False,
        "branch": branch,
        "stages": [],
        "rollback": [],
        "preflight": None,
    }
    completed: List[str] = []
    previous_cloud_sha: Optional[str] = None
    pushed_sha: Optional[str] = None

    def redacted(result: Mapping[str, Any]) -> Dict[str, Any]:
        data = {
            "returncode": result.get("returncode"),
            "stderr": redact(result.get("stderr", ""), secret_values)[:2000],
            "stdout": redact(result.get("stdout", ""), secret_values)[:2000],
            "argv": [redact(item, secret_values) for item in result.get("argv", [])],
        }
        return data

    def fail(stage: str, reason: str, detail: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        report["ok"] = False
        report["failed_stage"] = stage
        report["reason"] = reason
        report["stages"].append(
            {"stage": stage, "ok": False, "reason": reason, "detail": dict(detail or {})}
        )
        report["rollback"] = _rollback_steps(
            completed, root, cloud, previous_cloud_sha, pushed_sha
        )
        return report

    # 1. Preflight -----------------------------------------------------------
    if repo is None:
        repo = detect_repo(root, runner=runner)
    status = preflight_status(
        required=required,
        repo=repo,
        env=env_source,
        lister=runner,
        repo_root=root,
    )
    report["preflight"] = status
    if not status["ok"]:
        return fail(
            "preflight",
            "missing_or_blocked_credentials",
            {"missing": status["missing"], "statuses": status["statuses"]},
        )
    completed.append("preflight")
    report["stages"].append({"stage": "preflight", "ok": True, "missing": []})

    # 2. Push origin/v2.0-autonomy (never force) -----------------------------
    head = run_command(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        runner=runner,
        timeout=timeout,
    )
    if head["ok"]:
        pushed_sha = (head.get("stdout") or "").strip() or None
    push_args = ["git", "-C", str(root), "push", "origin", branch]
    if any(flag in push_args for flag in FORCE_PUSH_FLAGS):
        return fail("git_push", "force_push_forbidden")
    push_result = run_command(push_args, runner=runner, timeout=timeout)
    if not push_result["ok"]:
        return fail("git_push", "git_push_failed", redacted(push_result))
    completed.append("git_push")
    report["stages"].append(
        {"stage": "git_push", "ok": True, "commit": pushed_sha}
    )

    # 3. Sync the InstaBox mirror -------------------------------------------
    host = str(env_source.get("INSTABOX_HOST", "")).strip()
    port = str(env_source.get("INSTABOX_PORT", "")).strip() or None
    local_mirror = cloud.exists() and (cloud / ".git").exists()

    if local_mirror:
        prev = run_command(
            ["git", "-C", str(cloud), "rev-parse", "HEAD"],
            runner=runner,
            timeout=timeout,
        )
        if prev["ok"]:
            previous_cloud_sha = (prev.get("stdout") or "").strip() or None
        for sync_args in (
            ["git", "-C", str(cloud), "fetch", "origin", branch],
            ["git", "-C", str(cloud), "checkout", branch],
            ["git", "-C", str(cloud), "reset", "--hard", f"origin/{branch}"],
        ):
            result = run_command(sync_args, runner=runner, timeout=timeout)
            if not result["ok"]:
                return fail("sync_instabox", "sync_command_failed", redacted(result))
        remote_ssh: Optional[List[str]] = None
    else:
        if not host:
            return fail(
                "sync_instabox",
                "instabox_cloud_path_unreachable",
                {"cloud_root": str(cloud), "reason": "INSTABOX_HOST missing"},
            )
        remote_ssh = _remote_ssh_args(host, port, ssh_key_path)
        remote_sync = (
            f"cd {DEFAULT_CLOUD_ROOT} && git fetch origin {branch} && "
            f"git checkout {branch} && git reset --hard origin/{branch}"
        )
        result = run_command(remote_ssh + [remote_sync], runner=runner, timeout=timeout)
        if not result["ok"]:
            return fail("sync_instabox", "remote_sync_failed", redacted(result))
    completed.append("sync_instabox")
    report["stages"].append(
        {"stage": "sync_instabox", "ok": True, "mode": "local" if local_mirror else "remote"}
    )

    # 4. Capture telemetry baseline, then restart the runner ----------------
    if telemetry_probe is None:
        if local_mirror:
            telemetry_file = cloud / TELEMETRY_REL

            def probe() -> Optional[int]:
                return _line_count(telemetry_file)

        else:
            ssh_prefix = list(remote_ssh or [])
            remote_wc = f"wc -l < {DEFAULT_CLOUD_ROOT}/{TELEMETRY_REL}"

            def probe() -> Optional[int]:
                result = run_command(
                    ssh_prefix + [remote_wc], runner=runner, timeout=60.0
                )
                if not result["ok"]:
                    return None
                try:
                    return int((result.get("stdout") or "").strip().split()[0])
                except (ValueError, IndexError):
                    return None

        active_probe: Callable[[], Optional[int]] = probe
    else:
        active_probe = telemetry_probe

    lines_before = active_probe()

    child_env = sanitize_env(env_source)
    if local_mirror:
        runner_script = cloud / RUNNER_REL
        if not runner_script.exists():
            return fail(
                "restart_runner",
                "runner_script_missing",
                {"path": str(runner_script)},
            )
        try:
            spawner(["bash", str(runner_script)], cloud, child_env)
        except OSError as exc:
            return fail(
                "restart_runner",
                "runner_start_failed",
                {"error": type(exc).__name__},
            )
    else:
        remote_restart = (
            f"pkill -f run_session.sh >/dev/null 2>&1 || true; "
            f"cd {DEFAULT_CLOUD_ROOT} && nohup bash {RUNNER_REL} "
            f">> reports/session.log 2>&1 < /dev/null & echo $!"
        )
        result = run_command(
            list(remote_ssh or []) + [remote_restart],
            runner=runner,
            timeout=timeout,
        )
        if not result["ok"]:
            return fail("restart_runner", "remote_restart_failed", redacted(result))
    completed.append("restart_runner")
    report["stages"].append(
        {"stage": "restart_runner", "ok": True, "mode": "local" if local_mirror else "remote"}
    )

    # 5. Verify live telemetry growth ---------------------------------------
    lines_after: Optional[int] = None
    deadline = time.monotonic() + max(0.0, telemetry_wait_seconds)
    while True:
        lines_after = active_probe()
        if (
            lines_before is not None
            and lines_after is not None
            and lines_after > lines_before
        ):
            break
        if time.monotonic() >= deadline:
            return fail(
                "verify_telemetry",
                "telemetry_did_not_grow",
                {
                    "lines_before": lines_before,
                    "lines_after": lines_after,
                    "waited_seconds": telemetry_wait_seconds,
                },
            )
        sleep_fn(poll_interval)

    completed.append("verify_telemetry")
    report["stages"].append(
        {
            "stage": "verify_telemetry",
            "ok": True,
            "lines_before": lines_before,
            "lines_after": lines_after,
            "growth": int(lines_after) - int(lines_before),
        }
    )

    report["ok"] = True
    report["rollback"] = []
    report["summary"] = {"commit": pushed_sha}
    return report


def _write_report(path: Path, payload: Mapping[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    except OSError:
        pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Preflight and rollout helper for v2.0-autonomy."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--status",
        action="store_true",
        help="Report present/missing/403/404 credential status only.",
    )
    mode.add_argument(
        "--push",
        action="store_true",
        help="Push branch, sync InstaBox, restart runner, verify telemetry.",
    )
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parent.parent
    repo = detect_repo(repo_root)
    secret_values = _secrets_from_env()

    if args.status:
        result = preflight_status(
            repo=repo,
            lister=subprocess.run,
            repo_root=repo_root,
        )
        print(redact(json.dumps(result, indent=2, sort_keys=True), secret_values))
        return 0 if result["ok"] else 1

    result = push_rollout(
        repo_root,
        repo=repo,
        ssh_key_path=os.environ.get("SASK_SSH_IDENTITY"),
    )
    result = redact_structure(result, secret_values)
    _write_report(repo_root / REPORT_REL, result)
    print(redact(json.dumps(result, indent=2, sort_keys=True), secret_values))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
