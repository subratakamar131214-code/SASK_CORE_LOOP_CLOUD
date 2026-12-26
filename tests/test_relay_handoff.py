"""Mocked tests for the GitHub Actions <-> InstaBox ping-pong relay.

No real credentials, network calls, or InstaBox API calls are used here.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
for extra in (ROOT, SCRIPTS):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from core import relay_state as rs  # noqa: E402
import relay_loop  # noqa: E402
import relay_watchdog  # noqa: E402

T0 = datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc)
FAKE_API_KEY = "ibk_fake_key_1234567890abcdef"
FAKE_GH_TOKEN = "ghp_fakeToken1234567890abcdefghij"


class FakeCompleted:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class FakeRunner:
    def __init__(self, handler=None):
        self.calls = []
        self.handler = handler

    def __call__(self, argv, **kwargs):
        call = {"argv": [str(item) for item in argv], "kwargs": dict(kwargs)}
        self.calls.append(call)
        if self.handler is not None:
            result = self.handler(call["argv"], call["kwargs"])
            if isinstance(result, FakeCompleted):
                return result
            if isinstance(result, tuple):
                return FakeCompleted(*result)
            return FakeCompleted(0, "", "")
        return FakeCompleted(0, "", "")


class TestBatonHandoff(unittest.TestCase):
    def test_handoff_github_actions_to_instabox_and_back(self):
        state = rs.default_state(T0)
        first = rs.try_acquire(
            state,
            "github_actions",
            now=T0,
            shift_seconds=rs.GITHUB_SHIFT_SECONDS,
            lease_seconds=rs.DEFAULT_LEASE_SECONDS,
            commit="abc123",
        )
        self.assertTrue(first["acquired"])
        state = first["state"]
        self.assertEqual(state["active_runner"], "github_actions")
        self.assertEqual(state["last_commit"], "abc123")
        self.assertEqual(state["handoff_reason"], "initial")
        self.assertEqual(state["shift_started_at"], "2026-12-26T00:00:00Z")
        self.assertEqual(state["lease_expires_at"], "2026-12-26T00:15:00Z")

        # InstaBox must not take the baton while the GitHub lease is active.
        blocked = rs.try_acquire(
            state, "instabox", now=T0 + timedelta(seconds=60), lease_seconds=900
        )
        self.assertFalse(blocked["acquired"])
        self.assertEqual(blocked["reason"], "lease_held")
        self.assertEqual(blocked["holder"], "github_actions")

        # GitHub Actions hands the baton to InstaBox at shift end.
        handed = rs.handoff(
            state,
            "instabox",
            now=T0 + timedelta(seconds=3600),
            reason="github_actions_shift_complete",
            commit="def456",
        )
        self.assertEqual(handed["active_runner"], "instabox")
        self.assertEqual(handed["handoff_reason"], "github_actions_shift_complete")
        self.assertEqual(handed["shift_ends_at"], "2026-12-26T08:30:00Z")  # +7.5h
        self.assertEqual(handed["history"][-1]["event"], "handoff")
        self.assertEqual(handed["history"][-1]["from"], "github_actions")
        self.assertEqual(handed["history"][-1]["to"], "instabox")
        self.assertEqual(handed["last_commit"], "def456")

        # InstaBox picks up its own handed-off lease (renewal).
        picked = rs.try_acquire(
            handed,
            "instabox",
            now=T0 + timedelta(seconds=3610),
            lease_seconds=900,
        )
        self.assertTrue(picked["acquired"])
        self.assertEqual(picked["reason"], "renewed")
        self.assertEqual(picked["state"]["shift_started_at"], handed["shift_started_at"])

        # InstaBox hands back to GitHub Actions.
        back = rs.handoff(
            picked["state"],
            "github_actions",
            now=T0 + timedelta(seconds=27000),
            reason="instabox_shift_complete",
            commit="fedcba",
        )
        self.assertEqual(back["active_runner"], "github_actions")
        self.assertEqual(back["history"][-1]["to"], "github_actions")
        self.assertEqual(back["history"][-1]["reason"], "instabox_shift_complete")

    def test_state_round_trip_is_atomic_and_has_no_secrets(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "state" / "relay_state.json"
            state = rs.try_acquire(rs.default_state(T0), "github_actions", now=T0)["state"]
            state = rs.checkpoint(
                state,
                now=T0 + timedelta(seconds=30),
                cycle_count=7,
                telemetry_line_count=11,
                fence_line_count=3,
            )
            saved = rs.save_state(state, path)
            loaded = rs.load_state(path)
            self.assertEqual(loaded["cycle_count"], 7)
            self.assertEqual(loaded["telemetry_line_count"], 11)
            self.assertEqual(loaded["fence_line_count"], 3)
            self.assertEqual(loaded["last_checkpoint_at"], "2026-12-26T00:00:30Z")
            self.assertEqual(saved["checkpoints"][-1]["cycle_count"], 7)
            self.assertNotIn(FAKE_API_KEY, path.read_text(encoding="utf-8"))
            self.assertNotIn(FAKE_GH_TOKEN, path.read_text(encoding="utf-8"))


class TestLeaseExpiryTakeover(unittest.TestCase):
    def _expired_github_state(self):
        state = rs.try_acquire(
            rs.default_state(T0),
            "github_actions",
            now=T0,
            shift_seconds=19800,
            lease_seconds=900,
        )["state"]
        return state

    def test_expired_lease_watchdog_takes_over_for_instabox(self):
        state = self._expired_github_state()
        expired_at = T0 + timedelta(seconds=901)
        new_state, decision = rs.watchdog_decide(
            state, now=expired_at, instabox_probe=lambda: {"ok": True}
        )
        self.assertEqual(decision["action"], "run_instabox")
        self.assertEqual(decision["reason"], "lease_expired_takeover")
        self.assertEqual(decision["from"], "github_actions")
        self.assertEqual(decision["to"], "instabox")
        self.assertEqual(new_state["active_runner"], "instabox")
        self.assertEqual(new_state["history"][-1]["reason"], "lease_expired_takeover")

        # A fresh lease makes the watchdog a no-op.
        live_state, live_decision = rs.watchdog_decide(
            new_state,
            now=expired_at + timedelta(seconds=30),
            instabox_probe=lambda: {"ok": True},
        )
        self.assertEqual(live_decision["action"], "noop")
        self.assertEqual(live_decision["holder"], "instabox")
        self.assertEqual(live_state["active_runner"], "instabox")

    def test_other_runner_can_take_over_only_after_expiry(self):
        state = self._expired_github_state()
        blocked = rs.try_acquire(
            state, "instabox", now=T0 + timedelta(seconds=300), lease_seconds=900
        )
        self.assertFalse(blocked["acquired"])

        taken = rs.try_acquire(
            state, "instabox", now=T0 + timedelta(seconds=901), lease_seconds=900
        )
        self.assertTrue(taken["acquired"])
        self.assertEqual(taken["reason"], "lease_expired_takeover")
        self.assertEqual(taken["state"]["active_runner"], "instabox")

    def test_watchdog_falls_back_to_github_when_instabox_unavailable(self):
        state = self._expired_github_state()
        new_state, decision = rs.watchdog_decide(
            state,
            now=T0 + timedelta(seconds=901),
            instabox_probe=lambda: {"ok": False, "code": "not_configured"},
        )
        self.assertEqual(decision["action"], "dispatch_github")
        self.assertEqual(decision["to"], "github_actions")
        self.assertEqual(new_state["active_runner"], "github_actions")
        self.assertEqual(new_state["history"][-1]["reason"], "instabox_unavailable")


class TestCooldownFallback(unittest.TestCase):
    def _expired_state(self):
        return rs.try_acquire(
            rs.default_state(T0),
            "github_actions",
            now=T0,
            shift_seconds=19800,
            lease_seconds=900,
        )["state"]

    def test_watchdog_409_machine_cooldown_hands_baton_to_github_actions(self):
        state = self._expired_state()
        try_at = T0 + timedelta(seconds=901)
        new_state, decision = rs.watchdog_decide(
            state,
            now=try_at,
            instabox_probe=lambda: {
                "ok": False,
                "code": "machine_cooldown",
                "retry_after_seconds": 600,
            },
        )
        self.assertEqual(decision["action"], "dispatch_github")
        self.assertEqual(decision["reason"], "instabox_machine_cooldown")
        self.assertEqual(decision["retry_after_seconds"], 600)
        self.assertEqual(new_state["active_runner"], "github_actions")
        self.assertEqual(new_state["cooldown_until"], "2026-12-26T00:25:01Z")
        self.assertEqual(new_state["last_cooldown_reason"], "machine_cooldown")
        self.assertFalse(decision.get("error"))

        # Once the cooldown ends, InstaBox can take the next shift.
        later_state, later_decision = rs.watchdog_decide(
            new_state,
            now=try_at + timedelta(seconds=1000),
            instabox_probe=lambda: {"ok": True},
        )
        self.assertEqual(later_decision["action"], "run_instabox")
        self.assertEqual(later_state["active_runner"], "instabox")
        self.assertEqual(later_state["history"][-1]["reason"], "lease_expired_takeover")

    def test_apply_cooldown_hands_baton_from_instabox_to_github_actions(self):
        instabox_state = rs.try_acquire(
            rs.default_state(T0),
            "instabox",
            now=T0,
            lease_seconds=900,
            shift_seconds=rs.INSTABOX_SHIFT_SECONDS,
        )["state"]
        cooled = rs.apply_cooldown(
            instabox_state,
            now=T0 + timedelta(seconds=120),
            retry_after_seconds=900,
            reason="machine_cooldown",
        )
        self.assertEqual(cooled["active_runner"], "github_actions")
        self.assertEqual(cooled["cooldown_until"], "2026-12-26T00:17:00Z")
        self.assertEqual(cooled["history"][-1]["to"], "github_actions")
        self.assertEqual(cooled["handoff_reason"], "instabox_machine_cooldown: machine_cooldown")
        # While cooling down, InstaBox cannot acquire.
        blocked = rs.try_acquire(
            cooled, "instabox", now=T0 + timedelta(seconds=200), lease_seconds=900
        )
        self.assertFalse(blocked["acquired"])
        self.assertEqual(blocked["reason"], "machine_cooldown")
        self.assertEqual(blocked["fallback"], "github_actions")

    def test_detect_and_parse_cooldown_response(self):
        text = 'HTTP 409 {"error":{"code":"machine_cooldown","retryAfterSeconds":420}}'
        self.assertTrue(rs.detect_machine_cooldown(text))
        self.assertFalse(rs.detect_machine_cooldown("HTTP 500 internal error"))
        self.assertEqual(rs.parse_retry_after_seconds(text), 420)
        self.assertEqual(rs.parse_retry_after_seconds("Retry-After: 120"), 120)
        self.assertIsNone(rs.parse_retry_after_seconds("no retry field"))

    def test_probe_instabox_reports_cooldown_without_leaking_key(self):
        out = json.dumps(
            {
                "error": {
                    "code": "machine_cooldown",
                    "message": f"refused for {FAKE_API_KEY}",
                    "retryAfterSeconds": 300,
                    "retryable": True,
                }
            }
        )
        runner = FakeRunner(lambda argv, kwargs: (1, out, ""))
        with mock.patch.dict(
            os.environ,
            {"INSTABOX_API_KEY": FAKE_API_KEY, "PATH": os.environ.get("PATH", "")},
            clear=False,
        ):
            probe = relay_watchdog.probe_instabox("demo-box", runner=runner)
        self.assertFalse(probe["ok"])
        self.assertEqual(probe["code"], "machine_cooldown")
        self.assertEqual(probe.get("retry_after_seconds"), 300)
        self.assertNotIn(FAKE_API_KEY, json.dumps(probe))
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(runner.calls[0]["argv"][-2:], ["demo-box", "--json"])
        # The CLI receives the key in its child environment, not in argv.
        self.assertEqual(runner.calls[0]["kwargs"]["env"].get("INSTABOX_API_KEY"), FAKE_API_KEY)
        self.assertNotIn(FAKE_API_KEY, " ".join(runner.calls[0]["argv"]))

    def test_probe_instabox_available_and_cooldown_until(self):
        runner = FakeRunner(lambda argv, kwargs: (0, json.dumps({"name": "demo", "state": "paused"}), ""))
        with mock.patch.dict(
            os.environ,
            {"INSTABOX_API_KEY": FAKE_API_KEY, "PATH": os.environ.get("PATH", "")},
            clear=False,
        ):
            probe = relay_watchdog.probe_instabox("demo-box", runner=runner)
        self.assertTrue(probe["ok"])
        self.assertEqual(probe["code"], "available")


class TestSecretRedaction(unittest.TestCase):
    def test_redact_secret_values_and_patterns(self):
        secrets = ["super-secret-value-42", FAKE_API_KEY, FAKE_GH_TOKEN]
        text = (
            f"api={FAKE_API_KEY} gh={FAKE_GH_TOKEN} raw=super-secret-value-42 "
            "Authorization: Bearer abcdefgh12345 token=plainvalue "
            "-----BEGIN OPENSSH PRIVATE KEY-----\nbody\n-----END OPENSSH PRIVATE KEY-----"
        )
        out = rs.redact(text, secrets)
        for value in secrets:
            self.assertNotIn(value, out)
        self.assertNotIn("abcdefgh12345", out)
        self.assertNotIn("plainvalue", out)
        self.assertNotIn("BEGIN OPENSSH PRIVATE KEY", out)
        self.assertIn("[REDACTED]", out)

    def test_redact_structure_hides_secret_keys(self):
        payload = {
            "active_runner": "instabox",
            "cycle_count": 12,
            "INSTABOX_API_KEY": FAKE_API_KEY,
            "nested": {
                "gh_token": FAKE_GH_TOKEN,
                "note": f"value {FAKE_API_KEY}",
                "items": [f"Bearer {FAKE_GH_TOKEN}"],
            },
        }
        out = rs.redact_structure(payload, [FAKE_API_KEY, FAKE_GH_TOKEN])
        dumped = json.dumps(out)
        self.assertNotIn(FAKE_API_KEY, dumped)
        self.assertNotIn(FAKE_GH_TOKEN, dumped)
        self.assertEqual(out["active_runner"], "instabox")
        self.assertEqual(out["cycle_count"], 12)
        self.assertEqual(out["INSTABOX_API_KEY"], "[REDACTED]")
        self.assertEqual(out["nested"]["gh_token"], "[REDACTED]")

    def test_sanitize_env_strips_secret_like_variables(self):
        clean = rs.sanitize_env(
            {
                "PATH": "/usr/bin",
                "HOME": "/home/runner",
                "INSTABOX_API_KEY": FAKE_API_KEY,
                "GH_TOKEN": FAKE_GH_TOKEN,
                "GITHUB_TOKEN": "x",
                "WATCHDOG_TOKEN": "y",
                "SASK_VAULT_KEY": "z",
                "AWS_SECRET_ACCESS_KEY": "w",
                "MY_API_KEY": "v",
                "SAFE_SETTING": "1",
            }
        )
        self.assertEqual(clean.get("PATH"), "/usr/bin")
        self.assertEqual(clean.get("HOME"), "/home/runner")
        self.assertEqual(clean.get("SAFE_SETTING"), "1")
        for forbidden in (
            "INSTABOX_API_KEY",
            "GH_TOKEN",
            "GITHUB_TOKEN",
            "WATCHDOG_TOKEN",
            "SASK_VAULT_KEY",
            "AWS_SECRET_ACCESS_KEY",
            "MY_API_KEY",
        ):
            self.assertNotIn(forbidden, clean)


class TestRelayLoopWithMockedCycles(unittest.TestCase):
    def _fake_cycle(self, seen):
        def runner(*, repo_root, cycle, dry_run, timeout_seconds):
            seen.append({"cycle": cycle, "dry_run": dry_run, "timeout": timeout_seconds})
            telemetry = Path(repo_root) / "cycle_telemetry.jsonl"
            with open(telemetry, "a", encoding="utf-8") as handle:
                handle.write(json.dumps({"record_type": "engineer_cycle", "cycle": cycle}) + "\n")
            return {"ok": True, "returncode": 0, "stdout": f"cycle {cycle}", "stderr": ""}

        return runner

    def test_ping_pong_loop_checkpoints_and_handoffs_both_ways(self):
        with tempfile.TemporaryDirectory() as raw:
            repo = Path(raw)
            state_path = repo / "state" / "relay_state.json"
            (repo / "cycle_telemetry.jsonl").write_text(
                json.dumps({"record_type": "seed"}) + "\n", encoding="utf-8"
            )
            seen = []
            summary = relay_loop.run_shift(
                runner="github_actions",
                repo_root=repo,
                state_path=state_path,
                max_seconds=60,
                shift_seconds=19800,
                lease_seconds=900,
                checkpoint_every=1,
                max_cycles=2,
                dry_run=True,
                cycle_runner=self._fake_cycle(seen),
            )
            self.assertTrue(summary["ran"])
            self.assertEqual(summary["cycles_run"], 2)
            self.assertEqual(summary["handoff_to"], "instabox")
            self.assertEqual(summary["reason"], "cycle_limit")
            self.assertEqual(summary["telemetry_line_count"], 3)
            self.assertEqual([item["cycle"] for item in seen], [1, 2])
            self.assertTrue(all(item["dry_run"] for item in seen))
            state = rs.load_state(state_path)
            self.assertEqual(state["active_runner"], "instabox")
            self.assertEqual(state["cycle_count"], 2)
            self.assertEqual(state["telemetry_line_count"], 3)
            self.assertEqual(state["history"][-1]["reason"], "github_actions_cycle_limit")
            self.assertGreaterEqual(len(state["checkpoints"]), 2)
            self.assertEqual(state["checkpoints"][-1]["cycle_count"], 2)
            self.assertNotIn(FAKE_API_KEY, json.dumps(summary))

            # InstaBox runs its shift and hands the baton back to GitHub Actions.
            summary2 = relay_loop.run_shift(
                runner="instabox",
                repo_root=repo,
                state_path=state_path,
                max_seconds=60,
                shift_seconds=rs.INSTABOX_SHIFT_SECONDS,
                lease_seconds=900,
                checkpoint_every=1,
                max_cycles=1,
                dry_run=True,
                cycle_runner=self._fake_cycle(seen),
            )
            self.assertTrue(summary2["ran"])
            self.assertEqual(summary2["handoff_to"], "github_actions")
            state2 = rs.load_state(state_path)
            self.assertEqual(state2["active_runner"], "github_actions")
            self.assertEqual(state2["cycle_count"], 3)
            self.assertEqual(state2["history"][-1]["reason"], "instabox_cycle_limit")
            self.assertGreaterEqual(len(state2["history"]), 3)
            self.assertEqual(state2["history"][-1]["to"], "github_actions")

    def test_heartbeat_pushes_keep_lease_fresh_without_force(self):
        with tempfile.TemporaryDirectory() as raw:
            repo = Path(raw)
            state_path = repo / "state" / "relay_state.json"
            pushes = []

            def fake_push(repo_root, branch, message):
                pushes.append((str(repo_root), branch, message))
                return {"ok": True, "pushed": True}

            summary = relay_loop.run_shift(
                runner="github_actions",
                repo_root=repo,
                state_path=state_path,
                max_seconds=60,
                max_cycles=2,
                checkpoint_every=1,
                dry_run=True,
                cycle_runner=self._fake_cycle([]),
                push_heartbeat=True,
                heartbeat_seconds=0,
                push_fn=fake_push,
            )
            self.assertTrue(summary["ran"])
            self.assertGreaterEqual(len(pushes), 2)
            self.assertEqual(summary["heartbeat_pushes"], len(pushes))
            for _, branch, message in pushes:
                self.assertEqual(branch, "v2.0-autonomy")
                self.assertIn("[skip ci]", message)

            # Direct push helper uses pull --rebase and push without --force.
            runner = FakeRunner(
                lambda argv, kwargs: FakeCompleted(1, "", "") if "--quiet" in argv and "diff" in argv else FakeCompleted(0, "", "")
            )
            (repo / "cycle_telemetry.jsonl").write_text("{}\n", encoding="utf-8")
            result = relay_loop.push_relay_state(repo, "v2.0-autonomy", "relay: test [skip ci]", runner=runner)
            self.assertTrue(result["ok"])
            self.assertTrue(result["pushed"])
            all_argv = " ".join(" ".join(call["argv"]) for call in runner.calls)
            self.assertIn("add -f --", all_argv)
            self.assertIn("fetch origin v2.0-autonomy", all_argv)
            self.assertIn("rebase origin/v2.0-autonomy", all_argv)
            self.assertIn("HEAD:v2.0-autonomy", all_argv)
            self.assertNotIn("--force", all_argv)

    def test_loop_does_not_run_when_other_runner_holds_lease(self):
        with tempfile.TemporaryDirectory() as raw:
            repo = Path(raw)
            state_path = repo / "state" / "relay_state.json"
            state = rs.try_acquire(
                rs.default_state(),
                "github_actions",
                lease_seconds=900,
                shift_seconds=rs.GITHUB_SHIFT_SECONDS,
            )["state"]
            rs.save_state(state, state_path)
            called = []

            def runner(**kwargs):
                called.append(kwargs)
                return {"ok": True, "returncode": 0}

            summary = relay_loop.run_shift(
                runner="instabox",
                repo_root=repo,
                state_path=state_path,
                max_seconds=10,
                max_cycles=1,
                cycle_runner=runner,
            )
            self.assertFalse(summary["ran"])
            self.assertEqual(summary["reason"], "lease_held")
            self.assertEqual(called, [])

    def test_loop_pause_bounds_cycle_rate(self):
        with tempfile.TemporaryDirectory() as raw:
            repo = Path(raw)
            state_path = repo / "state" / "relay_state.json"
            sleeps = []
            clock_state = {"t": 0.0}

            def clock():
                return clock_state["t"]

            def sleep_fn(seconds):
                sleeps.append(seconds)
                clock_state["t"] += seconds

            summary = relay_loop.run_shift(
                runner="github_actions",
                repo_root=repo,
                state_path=state_path,
                max_seconds=100,
                max_cycles=3,
                checkpoint_every=1,
                dry_run=True,
                cycle_runner=self._fake_cycle([]),
                clock=clock,
                sleep_fn=sleep_fn,
                cycle_pause_seconds=30.0,
            )
            self.assertEqual(summary["cycles_run"], 3)
            self.assertTrue(sleeps)
            self.assertTrue(all(0 < item <= 30.0 for item in sleeps))

    def test_loop_handles_signal_and_handoff(self):
        with tempfile.TemporaryDirectory() as raw:
            repo = Path(raw)
            state_path = repo / "state" / "relay_state.json"
            state = rs.try_acquire(
                rs.default_state(), "github_actions", lease_seconds=900, shift_seconds=19800
            )["state"]
            rs.save_state(state, state_path)

            def runner(**kwargs):
                return {"ok": True, "returncode": 0}

            # max_seconds=0 forces the shift cap path at once.
            summary = relay_loop.run_shift(
                runner="github_actions",
                repo_root=repo,
                state_path=state_path,
                max_seconds=0,
                max_cycles=None,
                cycle_runner=runner,
            )
            self.assertTrue(summary["ran"])
            self.assertEqual(summary["cycles_run"], 0)
            self.assertEqual(summary["reason"], "shift_cap_reached")
            self.assertEqual(summary["handoff_to"], "instabox")


class TestRelayWorkflowsAndScript(unittest.TestCase):
    def test_relay_github_workflow_shape(self):
        text = (ROOT / ".github" / "workflows" / "relay-github.yml").read_text(encoding="utf-8")
        for needle in (
            "schedule:",
            "workflow_dispatch:",
            "concurrency:",
            "sask-relay-baton",
            "timeout-minutes: 330",
            "ref: v2.0-autonomy",
            "scripts/relay_loop.py",
            "--runner github_actions",
            "--push-heartbeat",
            "cycle_telemetry.jsonl",
            "state/fence_ledger.jsonl",
            "state/relay_state.json",
            "instabox@latest wake",
            "instabox@latest exec --background",
            "machine_cooldown",
            "secrets.INSTABOX_API_KEY",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)
        self.assertRegex(text, r'cron:\s*"[0-9]+ \*/2 \* \* \*"')
        self.assertNotIn("--force", text)
        self.assertNotRegex(text, r"ibk_[A-Za-z0-9_\-]{8,}|ghp_[A-Za-z0-9]{16,}")

    def test_wake_instabox_watchdog_workflow_shape(self):
        text = (ROOT / ".github" / "workflows" / "wake-instabox.yml").read_text(encoding="utf-8")
        for needle in (
            'cron: "13,43 * * * *"',
            "workflow_dispatch:",
            "scripts/relay_watchdog.py",
            "machine_cooldown",
            "relay_state.py cooldown",
            "dispatch_github",
            "run_instabox",
            "gh workflow run relay-github.yml --ref main",
            "ref: v2.0-autonomy",
            "secrets.INSTABOX_API_KEY",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)
        self.assertNotRegex(text, r"ibk_[A-Za-z0-9_\-]{8,}|ghp_[A-Za-z0-9]{16,}")

    def test_instabox_turn_b_script_shape(self):
        path = ROOT / "deploy" / "instabox" / "run_session.sh"
        text = path.read_text(encoding="utf-8")
        for needle in (
            "Turn B: InstaBox relay shift",
            "scripts/relay_loop.py",
            "--runner instabox",
            "--push-heartbeat",
            "state/relay_state.json",
            "cycle_telemetry.jsonl",
            "state/fence_ledger.jsonl",
            "gh workflow run relay-github.yml --ref main",
            "SASK_RELAY_MAX_SECONDS:-27000",
            "git push origin \"HEAD:$BRANCH\"",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)
        self.assertNotIn("--force", text)
        self.assertNotRegex(text, r"ibk_[A-Za-z0-9_\-]{8,}|ghp_[A-Za-z0-9]{16,}")

    def test_instabox_bootstrap_and_guard_still_present(self):
        self.assertTrue((ROOT / "deploy" / "instabox" / "bootstrap.sh").exists())
        self.assertTrue((ROOT / "engines" / "oracle_guard.py").exists())
        source = (ROOT / "deploy" / "instabox" / "run_session.sh").read_text(encoding="utf-8")
        self.assertTrue(source.startswith("#!/usr/bin/env bash"))


if __name__ == "__main__":
    unittest.main()
