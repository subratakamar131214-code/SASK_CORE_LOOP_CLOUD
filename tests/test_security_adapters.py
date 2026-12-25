"""Tests for the self-hardening security adapter layer."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from core.fence_ledger import FenceLedger
from core.verifier_provisioner import VerifierProvisioner
from engines.security import (
    DecepticonAdapter,
    SecurityRegistry,
    ShannonAdapter,
    StrixAdapter,
    make_finding,
    redact_secrets,
    sanitized_env,
    validate_scope,
)
from engines.security.base import STATUS_REJECTED, STATUS_SKIPPED

REPO_ROOT = Path(__file__).resolve().parent.parent


def _temp_manifest(root: Path) -> Path:
    config = root / "config"
    config.mkdir(parents=True, exist_ok=True)
    target = config / "verifier_manifest.yaml"
    shutil.copy(REPO_ROOT / "config" / "verifier_manifest.yaml", target)
    return target


def _read_telemetry(root: Path):
    path = root / "cycle_telemetry.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class _Runner:
    """Deterministic fake binaries keyed by adapter command name."""

    def __init__(self, *, verified: bool = True, patch_path: str = "app.py", non_reproducible: bool = True):
        self.verified = verified
        self.patch_path = patch_path
        self.non_reproducible = non_reproducible
        self.calls = []

    def __call__(self, command, *, timeout_s=None, env=None, cwd=None):
        self.calls.append(list(command))
        name = Path(str(command[0])).name.lower()
        verb = str(command[1]) if len(command) > 1 else ""
        request_path = None
        if "--request" in command:
            index = command.index("--request")
            request_path = command[index + 1] if index + 1 < len(command) else None
        if name == "decepticon":
            return {
                "returncode": 0,
                "stdout": json.dumps(
                    {
                        "findings": [
                            {
                                "title": "Exposed debug endpoint",
                                "severity": "high",
                                "target": "sandbox://local/app",
                                "endpoint": "/debug",
                                "reachability": "reachable",
                                "reproducible": True,
                            },
                            {
                                "title": "Flaky timing probe",
                                "severity": "low",
                                "target": "sandbox://local/app",
                                "reachability": "unreachable",
                                "reproducible": not self.non_reproducible,
                            },
                        ]
                    }
                ),
            }
        if name == "shannon":
            return {
                "returncode": 0,
                "stdout": json.dumps(
                    {
                        "findings": [
                            {
                                "title": "Hardcoded token in source",
                                "severity": "critical",
                                "file": "app.py",
                                "location": "app.py:4",
                                "cwe": "CWE-798",
                                "reachability": "reachable",
                                "reproducible": True,
                                "evidence": "token = sk-live-SECRETTOKEN123456",
                            }
                        ]
                    }
                ),
            }
        if name == "strix":
            request = {}
            if request_path and Path(request_path).is_file():
                request = json.loads(Path(request_path).read_text(encoding="utf-8"))
            if verb == "draft":
                patches = []
                for finding in request.get("findings") or []:
                    if finding.get("reproducible") is False:
                        continue
                    patches.append(
                        {
                            "finding_id": finding.get("finding_id"),
                            "target": finding.get("target") or "sandbox://local/app",
                            "path": self.patch_path,
                            "diff": "--- a/app.py\n+++ b/app.py\n- debug = True\n+ debug = False\n",
                            "description": "Disable debug endpoint",
                        }
                    )
                return {"returncode": 0, "stdout": json.dumps({"patches": patches})}
            if verb == "verify":
                results = []
                for patch in request.get("patches") or []:
                    results.append(
                        {
                            "patch_id": patch.get("patch_id"),
                            "finding_id": patch.get("finding_id"),
                            "verified": self.verified,
                            "retest": self.verified,
                            "reason": "retest_passed" if self.verified else "retest_failed",
                        }
                    )
                return {"returncode": 0, "stdout": json.dumps({"results": results})}
        return {"returncode": 127, "stdout": "", "stderr": "unknown command"}


class AdapterDiscoveryTest(unittest.TestCase):
    def test_discovery_catalog_roles_and_gated_queue(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            _temp_manifest(root)
            # Blank PATH so no real security binaries are found.
            adapters = [
                cls(binary="", environ={"PATH": ""}, repo_root=root, telemetry=False)
                for cls in (DecepticonAdapter, ShannonAdapter, StrixAdapter)
            ]
            registry = SecurityRegistry(repo_root=root, adapters=adapters, telemetry=False)
            discovered = registry.discover()
            self.assertEqual(len(discovered), 3)
            self.assertIn("decepticon", discovered)
            self.assertIn("red_team", discovered)
            self.assertIn("strix", discovered)
            catalog = registry.catalog()
            roles = {entry["role"] for entry in catalog}
            self.assertTrue({"red_team", "vuln_discovery", "remediation"} <= roles)
            for entry in catalog:
                self.assertIn("available", entry)
                self.assertIn("availability_reason", entry)
                self.assertEqual(entry["status"], STATUS_SKIPPED)
            status = registry.status()
            self.assertEqual(set(status["unavailable_names"]), {"decepticon", "shannon", "strix"})
            self.assertEqual(len(status["gated_system_queue"]), 3)
            self.assertTrue(all(item["queue"] == "gated_system" for item in status["gated_system_queue"]))


class SkippedUnavailableTest(unittest.TestCase):
    def test_missing_binaries_skip_and_queue_approval(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            _temp_manifest(root)
            provisioner = VerifierProvisioner(
                repo_root=root,
                dry_run=True,
                emergency_inbox=root / "emergency_inbox",
                telemetry_path=root / "cycle_telemetry.jsonl",
            )
            adapter = DecepticonAdapter(
                binary="",
                environ={"PATH": ""},
                allowed_targets=["sandbox://local/app"],
                provisioner=provisioner,
                repo_root=root,
                telemetry_path=root / "cycle_telemetry.jsonl",
            )
            result = adapter.run_scoped(
                {"targets": ["sandbox://local/app"], "network_isolation": True}
            )
            self.assertFalse(result.ok)
            self.assertTrue(result.skipped)
            self.assertEqual(result.status, STATUS_SKIPPED)
            self.assertIn("missing_binary:decepticon", result.reason)
            provisioning = result.outputs["provisioning"]
            self.assertEqual(provisioning["tier"], "gated_system")
            self.assertEqual(provisioning["status"], "escalated")
            self.assertTrue(Path(provisioning["path"]).is_file())
            events = _read_telemetry(root)
            record_types = {event.get("record_type") for event in events}
            self.assertIn("security_adapter_skipped_unavailable", record_types)
            self.assertIn("security_dependency_routed", record_types)
            self.assertIn("verifier_escalated_to_inbox", record_types)
            # Full hardening pass with unavailable adapters still degrades cleanly.
            registry = SecurityRegistry(
                repo_root=root,
                provisioner=provisioner,
                telemetry_path=root / "cycle_telemetry.jsonl",
                adapters=[
                    DecepticonAdapter(
                        binary="",
                        environ={"PATH": ""},
                        allowed_targets=["sandbox://local/app"],
                        provisioner=provisioner,
                        repo_root=root,
                        telemetry_path=root / "cycle_telemetry.jsonl",
                    ),
                    ShannonAdapter(
                        binary="",
                        environ={"PATH": ""},
                        provisioner=provisioner,
                        repo_root=root,
                        telemetry_path=root / "cycle_telemetry.jsonl",
                    ),
                    StrixAdapter(
                        binary="",
                        environ={"PATH": ""},
                        provisioner=provisioner,
                        repo_root=root,
                        telemetry_path=root / "cycle_telemetry.jsonl",
                    ),
                ],
            )
            pass_result = registry.hardening_pass(
                {"targets": ["sandbox://local/app"], "allowed_targets": ["sandbox://local/app"]}
            )
            self.assertTrue(pass_result.ok)
            self.assertEqual(pass_result.findings, [])
            self.assertEqual(pass_result.outputs["adapters"]["decepticon"]["status"], STATUS_SKIPPED)


class ScopeRejectionTest(unittest.TestCase):
    def test_roe_and_allowlist_reject_out_of_bounds_targets(self) -> None:
        calls = []

        def runner(command, **kwargs):
            calls.append(command)
            return {"returncode": 0, "stdout": "{}"}

        adapter = DecepticonAdapter(
            runner=runner,
            allowed_targets=["sandbox://local/app", "*.allowed.test"],
            telemetry=False,
        )
        for scope, needle in (
            ({"targets": ["sandbox://local/other"]}, "target_out_of_scope"),
            ({"targets": ["http://169.254.169.254/latest/meta-data"]}, "blocked_metadata_target"),
            ({"targets": ["sandbox://local/app; rm -rf /"]}, "unsafe_target_reference"),
            (
                {"targets": ["sandbox://local/app"], "network_isolation": False},
                "isolation_required",
            ),
            (
                {
                    "targets": ["sandbox://local/app"],
                    "rules_of_engagement": {"allow_destructive": True},
                },
                "destructive_actions_not_allowed",
            ),
        ):
            result = adapter.run_scoped(scope)
            self.assertEqual(result.status, STATUS_REJECTED, scope)
            self.assertFalse(result.ok)
            self.assertEqual(result.reason, "scope_rejected")
            joined = " ".join(result.outputs.get("violations") or [])
            self.assertIn(needle, joined)
        # Missing allowlist is rejected for Decepticon.
        no_allow = DecepticonAdapter(runner=runner, telemetry=False)
        rejected = no_allow.run_scoped({"targets": ["sandbox://local/app"]})
        self.assertEqual(rejected.status, STATUS_REJECTED)
        self.assertIn("no_target_allowlist", " ".join(rejected.outputs["violations"]))
        # Out-of-bounds request must never invoke the runner.
        self.assertEqual(calls, [])

    def test_validate_scope_allows_exact_wildcard_and_cidr(self) -> None:
        ok = validate_scope(
            {
                "targets": [
                    "sandbox://local/app",
                    "api.allowed.test",
                    "10.0.0.5",
                ],
                "allowed_targets": ["sandbox://local/app", "*.allowed.test", "10.0.0.0/24"],
            },
            require_allowlist=True,
            require_isolation=True,
        )
        self.assertTrue(ok["ok"], ok)
        bad = validate_scope(
            {"targets": ["sandbox://local/app", "evil.test"], "allowed_targets": ["sandbox://local/app"]},
            require_allowlist=True,
        )
        self.assertFalse(bad["ok"])
        self.assertIn("target_out_of_scope:evil.test", bad["violations"])


class SecretRedactionTest(unittest.TestCase):
    def test_redaction_in_findings_telemetry_and_env(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            adapter = ShannonAdapter(
                runner=lambda command, **kwargs: {
                    "returncode": 0,
                    "stdout": json.dumps(
                        {
                            "findings": [
                                {
                                    "title": "Leaked credential",
                                    "severity": "critical",
                                    "file": "config.py",
                                    "evidence": "Authorization: Bearer abcdefghijklmnopqrstuvwxyz123456",
                                    "metadata": {
                                        "token": "plain-secret",
                                        "password": "hunter2",
                                        "url": "postgres://user:pass@db.local/app",
                                    },
                                }
                            ]
                        }
                    ),
                },
                repo_root=root,
                telemetry_path=root / "cycle_telemetry.jsonl",
                allowed_targets=[str(root)],
            )
            result = adapter.run_scoped({"targets": [str(root)]})
            self.assertTrue(result.ok)
            finding = result.findings[0]
            serialized = json.dumps(result)
            for secret in (
                "abcdefghijklmnopqrstuvwxyz123456",
                "plain-secret",
                "hunter2",
                "user:pass",
            ):
                self.assertNotIn(secret, serialized)
            self.assertEqual(finding["metadata"]["token"], "[REDACTED]")
            self.assertEqual(finding["metadata"]["password"], "[REDACTED]")
            self.assertNotIn("user:pass", finding["metadata"]["url"])
            self.assertIn("Bearer [REDACTED]", finding["evidence"])
            telemetry_text = (root / "cycle_telemetry.jsonl").read_text(encoding="utf-8")
            for secret in ("abcdefghijklmnopqrstuvwxyz123456", "plain-secret", "hunter2", "user:pass"):
                self.assertNotIn(secret, telemetry_text)
            self.assertIn("security_adapter_run", telemetry_text)

        payload = {
            "API_KEY": "sk-live-raw",
            "nested": {"GITHUB_TOKEN": "ghp_rawtoken", "safe": "ok"},
            "text": "api_key=sk-1234567890abcdef and https://u:p@example.test/x",
        }
        clean = redact_secrets(payload)
        self.assertEqual(clean["API_KEY"], "[REDACTED]")
        self.assertEqual(clean["nested"]["GITHUB_TOKEN"], "[REDACTED]")
        self.assertEqual(clean["nested"]["safe"], "ok")
        self.assertNotIn("sk-1234567890abcdef", clean["text"])
        self.assertNotIn("u:p@", clean["text"])
        env = sanitized_env(
            {
                "PATH": "/usr/bin",
                "OPENAI_API_KEY": "sk-env",
                "GITHUB_TOKEN": "ghp_env",
                "SAFE": "yes",
                "DB_URL": "mysql://user:pass@host/db",
            }
        )
        self.assertEqual(env["PATH"], "/usr/bin")
        self.assertEqual(env["SAFE"], "yes")
        for key in ("OPENAI_API_KEY", "GITHUB_TOKEN", "DB_URL"):
            self.assertNotIn(key, env)
        self.assertEqual(env["PYTHONHASHSEED"], "0")


class PipelineAndFenceTest(unittest.TestCase):
    def test_attack_triage_patch_verify_pipeline_and_fencing(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "config").mkdir(parents=True, exist_ok=True)
            shutil.copy(REPO_ROOT / "config" / "verifier_manifest.yaml", root / "config" / "verifier_manifest.yaml")
            ledger = FenceLedger(repo_root=root)
            runner = _Runner(verified=True)
            adapters = [
                DecepticonAdapter(
                    binary="decepticon",
                    runner=runner,
                    allowed_targets=["sandbox://local/app", str(root)],
                    repo_root=root,
                    telemetry_path=root / "cycle_telemetry.jsonl",
                ),
                ShannonAdapter(
                    binary="shannon",
                    runner=runner,
                    allowed_targets=[str(root), "sandbox://local/app", "app.py"],
                    repo_root=root,
                    telemetry_path=root / "cycle_telemetry.jsonl",
                ),
                StrixAdapter(
                    binary="strix",
                    runner=runner,
                    allowed_targets=["sandbox://local/app", str(root), "app.py"],
                    repo_root=root,
                    telemetry_path=root / "cycle_telemetry.jsonl",
                ),
            ]
            registry = SecurityRegistry(
                repo_root=root,
                adapters=adapters,
                fence_ledger=ledger,
                telemetry_path=root / "cycle_telemetry.jsonl",
            )
            from verify import verify_security_patch, verify_security_pass

            result = registry.hardening_pass(
                {
                    "targets": ["sandbox://local/app", str(root)],
                    "allowed_targets": ["sandbox://local/app", str(root), "app.py"],
                },
                verify_func=verify_security_patch,
            )
            self.assertTrue(result.ok)
            self.assertEqual(result.status, "success")
            # Decepticon + Shannon findings are deduplicated into 3 unique findings.
            self.assertEqual(len(result.findings), 3)
            self.assertEqual(result.findings[0]["severity"], "critical")
            self.assertGreaterEqual(len(result.verified_patches), 2)
            self.assertTrue(all(p["status"] == "verified" for p in result.verified_patches))
            # Non-reproducible finding is never patched and is fenced as negative cache.
            non_repro = [f for f in result.findings if f.get("reproducible") is False]
            self.assertEqual(len(non_repro), 1)
            self.assertTrue(any(item["finding_id"] == non_repro[0]["finding_id"] for item in result.unpatched))
            self.assertTrue(result.fenced)
            self.assertTrue(any(item["outcome_kind"] == "negative_cache" for item in result.fenced))
            entries = ledger.entries()
            self.assertTrue(any(entry.get("outcome_kind") == "negative_cache" for entry in entries))
            self.assertTrue(any(entry.get("status") == "watch" for entry in entries))
            self.assertTrue(any("reproduced_finding" in (entry.get("reopen_triggers") or []) for entry in entries))
            self.assertTrue(ledger.check_negative_cache(entries[0]["signature_hash"]))
            # verify.py gate accepts the overall pass result.
            verdict = verify_security_pass(result)
            self.assertTrue(verdict["ok"], verdict)
            # Telemetry records the pass and the fenced finding, with secrets redacted.
            events = _read_telemetry(root)
            record_types = {event.get("record_type") for event in events}
            self.assertIn("security_hardening_pass", record_types)
            self.assertIn("security_finding_fenced", record_types)
            self.assertNotIn("SECRETTOKEN123456", (root / "cycle_telemetry.jsonl").read_text(encoding="utf-8"))

    def test_unpatched_and_failed_verification_are_fenced(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            ledger = FenceLedger(repo_root=root)
            runner = _Runner(verified=False)
            adapters = [
                DecepticonAdapter(
                    binary="decepticon",
                    runner=runner,
                    allowed_targets=["sandbox://local/app"],
                    telemetry_path=root / "cycle_telemetry.jsonl",
                    telemetry=False,
                ),
                StrixAdapter(
                    binary="strix",
                    runner=runner,
                    telemetry_path=root / "cycle_telemetry.jsonl",
                    telemetry=False,
                ),
            ]
            registry = SecurityRegistry(
                repo_root=root,
                adapters=adapters,
                fence_ledger=ledger,
                telemetry_path=root / "cycle_telemetry.jsonl",
                telemetry=False,
            )
            result = registry.hardening_pass(
                {
                    "targets": ["sandbox://local/app"],
                    "allowed_targets": ["sandbox://local/app"],
                }
            )
            self.assertTrue(result.ok)
            self.assertEqual(result.verified_patches, [])
            self.assertTrue(result.unpatched)
            watch_fenced = [entry for entry in ledger.entries() if entry.get("outcome_kind") == "watch"]
            self.assertTrue(watch_fenced)
            self.assertTrue(any("patched" in (entry.get("reopen_triggers") or []) for entry in watch_fenced))
            # Direct ledger call also works with normalized findings.
            direct = ledger.record_security_outcome(
                make_finding(
                    "shannon",
                    title="Unpatched issue",
                    severity="high",
                    target="app.py",
                    reproducible=True,
                    evidence="token=sk-raw-secret",
                ),
                source_module="tests",
            )
            self.assertIsNotNone(direct)
            self.assertEqual(direct["status"], "watch")
            self.assertEqual(direct["outcome_kind"], "watch")
            raw = json.dumps(direct)
            self.assertNotIn("sk-raw-secret", raw)

    def test_verify_hook_blocks_protected_patch_paths(self) -> None:
        from verify import verify_security_patch, verify_security_pass

        blocked = verify_security_patch(
            {
                "patch_id": "patch_1",
                "finding_id": "sec_1",
                "path": "tests/test_compute_and_synthesis.py",
                "diff": "--- a/tests/test_compute_and_synthesis.py\n+++ b/tests/test_compute_and_synthesis.py\n",
                "description": "weaken test",
                "status": "verified",
                "verification": {"verified": True, "retest": True},
            }
        )
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["reason"], "tamper_guard_blocked")
        self.assertIn("tests/test_compute_and_synthesis.py", blocked["blocked_paths"])

        blocked_diff = verify_security_patch(
            {
                "patch_id": "patch_2",
                "finding_id": "sec_1",
                "path": "app.py",
                "diff": "--- a/verify.py\n+++ b/verify.py\n@@\n-weakened\n",
                "description": "tamper verify",
                "status": "verified",
                "verification": {"verified": True, "retest": True},
            }
        )
        self.assertFalse(blocked_diff["ok"])
        self.assertEqual(blocked_diff["reason"], "tamper_guard_blocked")

        missing_retest = verify_security_patch(
            {
                "patch_id": "patch_3",
                "finding_id": "sec_1",
                "path": "app.py",
                "diff": "--- a/app.py\n+++ b/app.py\n-x\n+y\n",
                "description": "safe patch",
                "status": "verified",
                "verification": {"verified": False, "retest": False},
            },
            require_retest=True,
        )
        self.assertFalse(missing_retest["ok"])
        self.assertEqual(missing_retest["reason"], "retest_required")

        # A pass result containing a tampering patch is rejected as a whole.
        verdict = verify_security_pass(
            {
                "ok": True,
                "status": "success",
                "redacted": True,
                "findings": [],
                "verified_patches": [],
                "fenced": [],
                "patches": [
                    {
                        "patch_id": "patch_4",
                        "finding_id": "sec_1",
                        "path": "tests/test_security_adapters.py",
                        "diff": "--- a/tests/test_security_adapters.py\n+++ b/tests/test_security_adapters.py\n",
                        "description": "tamper test",
                    }
                ],
            }
        )
        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["reason"], "tamper_guard_blocked")


class EngineerWiringTest(unittest.TestCase):
    def test_engineer_security_pass_is_wired_and_verify_backed(self) -> None:
        from engineer import EngineeringEngine

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            _temp_manifest(root)
            runner = _Runner(verified=True)
            engineer = EngineeringEngine(repo_root=root, dry_run=False, cycle=1, telemetry=True)
            self.assertIsNotNone(engineer.security_registry)
            engineer.security_registry = SecurityRegistry(
                repo_root=root,
                fence_ledger=engineer.fence_ledger,
                telemetry_path=root / "cycle_telemetry.jsonl",
                adapters=[
                    DecepticonAdapter(
                        binary="decepticon",
                        runner=runner,
                        allowed_targets=["sandbox://local/app"],
                        repo_root=root,
                        telemetry_path=root / "cycle_telemetry.jsonl",
                    ),
                    ShannonAdapter(
                        binary="shannon",
                        runner=runner,
                        allowed_targets=[str(root), "sandbox://local/app"],
                        repo_root=root,
                        telemetry_path=root / "cycle_telemetry.jsonl",
                    ),
                    StrixAdapter(
                        binary="strix",
                        runner=runner,
                        allowed_targets=["sandbox://local/app", str(root)],
                        repo_root=root,
                        telemetry_path=root / "cycle_telemetry.jsonl",
                    ),
                ],
            )
            result = engineer.run_security_pass(
                {
                    "targets": ["sandbox://local/app"],
                    "allowed_targets": ["sandbox://local/app"],
                }
            )
            self.assertTrue(result["ok"])
            self.assertTrue(result["provenance"]["verify_backed"])
            self.assertTrue(result["verified_patches"])
            # Item-scoped trigger is recognized by the engineer loop.
            scope = engineer._item_security_spec(
                {"security_scope": {"targets": ["sandbox://local/app"], "allowed_targets": ["sandbox://local/app"]}}
            )
            self.assertEqual(scope["targets"], ["sandbox://local/app"])
            self.assertIsNone(engineer._item_security_spec({"prompt": "normal item"}))


if __name__ == "__main__":
    unittest.main()
