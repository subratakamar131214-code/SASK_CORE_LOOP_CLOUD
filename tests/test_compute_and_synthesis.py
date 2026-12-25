"""Tests for constructive compute, on-demand synthesis, and update-in-place evolution."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from engines.compute import (
    ComputeEngine,
    ComputeRegistry,
    ComputeResult,
    sanitize_env,
    deterministic_env,
)
from engines.compute.base import STATUS_FAIL, STATUS_SKIPPED, STATUS_SUCCESS, STATUS_UNSAT
from engines.synthesis.artifact_evolver import ArtifactEvolver
from core.fence_ledger import FenceLedger
from core.verifier_provisioner import VerifierProvisioner

REPO_ROOT = Path(__file__).resolve().parent.parent


class _UnavailableEngine(ComputeEngine):
    name = "unavailable_demo"
    family = "numeric"
    required_packages = ("numpy",)
    capabilities = ("unavailable", "demo")

    def is_available(self) -> bool:
        return False

    def availability_reason(self) -> str:
        return "missing_package:numpy"

    def execute(self, spec: dict, timeout_s: float = 15.0) -> ComputeResult:
        return self.unavailable_result(spec, reason="missing_package:numpy")


class _UnsatEngine(ComputeEngine):
    name = "fake_unsat"
    family = "constraint"
    required_packages = ()
    capabilities = ("unsat", "constraint")

    def is_available(self) -> bool:
        return True

    def execute(self, spec: dict, timeout_s: float = 15.0) -> ComputeResult:
        return self.make_result(
            ok=False,
            status=STATUS_UNSAT,
            verdict=STATUS_UNSAT,
            satisfiable=False,
            inputs=dict(spec or {}),
            outputs={"verdict": STATUS_UNSAT},
            reason="unsat",
        )


def _temp_manifest(root: Path) -> Path:
    config = root / "config"
    config.mkdir(parents=True, exist_ok=True)
    target = config / "verifier_manifest.yaml"
    shutil.copy(REPO_ROOT / "config" / "verifier_manifest.yaml", target)
    return target


class RegistryDiscoveryTest(unittest.TestCase):
    def test_discovery_catalog_and_capability_routing(self) -> None:
        registry = ComputeRegistry(telemetry=False)
        discovered = registry.discover()
        self.assertGreaterEqual(len(discovered), 5)
        self.assertIn("sympy", discovered)
        self.assertIn("constraint", discovered)
        catalog = registry.catalog()
        families = {entry["family"] for entry in catalog}
        self.assertTrue({"symbolic", "numeric", "constraint", "optimization", "formal_model"} <= families)
        for entry in catalog:
            self.assertIn("available", entry)
            self.assertIn("capabilities", entry)
        # Natural-language/capability routing is not a brittle phrase allowlist.
        symbolic = registry.route("solve the algebraic equation x squared minus one")
        self.assertEqual(symbolic[0].family, "symbolic")
        constraint = registry.route({"constraints": ["x + y == 5"], "variables": ["x", "y"]})
        self.assertEqual(constraint[0].family, "constraint")
        formal = registry.route({"transitions": [["a", "b"]], "initial": "a", "goal": "b"})
        self.assertEqual(formal[0].family, "formal_model")
        # Status reports available vs skipped_unavailable cleanly.
        status = registry.status()
        self.assertIn("available_names", status)
        self.assertIn("unavailable_names", status)

    def test_available_engines_execute_deterministically(self) -> None:
        registry = ComputeRegistry(telemetry=False)
        first = registry.execute({"engine": "numeric", "values": [1, 2, 3, 4], "operation": "mean"})
        if "numeric" in registry.available_engines():
            self.assertEqual(first.status, STATUS_SUCCESS)
            self.assertEqual(first.value, 2.5)
            self.assertEqual(first.seed, registry.execute(
                {"engine": "numeric", "values": [1, 2, 3, 4], "operation": "mean"}
            ).seed)
        formal = registry.execute(
            {
                "engine": "formal_model",
                "states": ["a", "b", "c"],
                "initial": "a",
                "transitions": [["a", "b"], ["b", "c"]],
                "goal": "c",
            }
        )
        self.assertEqual(formal.status, "sat")
        self.assertTrue(formal.ok)
        if "z3" in registry.available_engines():
            sat = registry.execute(
                {"engine": "z3", "constraints": ["x + y == 5", "x - y == 1"], "variables": ["x", "y"]}
            )
            self.assertEqual(sat.status, "sat")
            self.assertEqual(sat.outputs["model"], {"x": 3, "y": 2})
            unsat = registry.execute(
                {"engine": "z3", "constraints": ["x > 5", "x < 3"], "variables": ["x"]}
            )
            self.assertEqual(unsat.status, STATUS_UNSAT)
            self.assertFalse(unsat.ok)
        if "sympy" in registry.available_engines():
            sym = registry.execute(
                {"engine": "sympy", "expression": "x**2 + 2*x + 1", "operation": "factor", "variables": ["x"]}
            )
            self.assertEqual(sym.status, STATUS_SUCCESS)
            self.assertEqual(sym.outputs["result"], "(x + 1)**2")

    def test_graceful_skipped_unavailable(self) -> None:
        registry = ComputeRegistry(enable_synthesis=False, telemetry=False)
        registry.register(_UnavailableEngine())
        result = registry.execute({"engine": "unavailable_demo", "goal_signature": "demo"})
        self.assertEqual(result.status, STATUS_SKIPPED)
        self.assertFalse(result.ok)
        self.assertTrue(result.unavailable)
        self.assertIn("numpy", result.outputs["missing_packages"])
        self.assertEqual(result.outputs["unavailable_engines"][0]["engine"], "unavailable_demo")
        # Missing optional optimization packages degrade cleanly as well.
        opt = registry.execute(
            {"engine": "optimization", "objective": [1, 2], "A_ub": [[-1, -1]], "b_ub": [-1]},
            allow_synthesis=False,
        )
        if "optimization" not in registry.available_engines():
            self.assertEqual(opt.status, STATUS_SKIPPED)


class ArtifactEvolutionTest(unittest.TestCase):
    def test_update_in_place_reuse_and_create_new(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            evolver = ArtifactEvolver(repo_root=root)
            created = evolver.evolve(
                domain="arithmetic",
                goal_signature="compute rectangle area",
                invariant_contract=["result >= 0"],
                kind="calculator",
                spec={"expression": "x * y", "variables": ["x", "y"], "defaults": {"x": 2, "y": 3}},
            )
            self.assertEqual(created["action"], "created")
            self.assertEqual(created["version"], 1)
            artifact_id = created["artifact_id"]
            self.assertTrue(Path(created["source_path"]).is_file())
            executed = evolver.execute(artifact_id, {"x": 4, "y": 5})
            self.assertTrue(executed["ok"])
            self.assertEqual(executed["value"], 20)

            updated = evolver.evolve(
                domain="arithmetic",
                goal_signature="compute rectangle area",
                invariant_contract=["result >= 0", "x >= 0"],
                kind="calculator",
                spec={"expression": "x * y", "variables": ["x", "y"], "defaults": {"x": 2, "y": 3}},
            )
            self.assertEqual(updated["action"], "updated_in_place")
            self.assertEqual(updated["artifact_id"], artifact_id)
            self.assertEqual(updated["version"], 2)
            self.assertEqual(updated["invariant_contract"], ["result >= 0", "x >= 0"])
            self.assertTrue(Path(updated["archive_path"]).is_dir())
            self.assertTrue((Path(updated["archive_path"]) / "archived_entry.json").is_file())
            self.assertTrue((Path(updated["archive_path"]) / "v2").exists() is False)

            reused = evolver.evolve(
                domain="arithmetic",
                goal_signature="compute rectangle area",
                invariant_contract=["result >= 0", "x >= 0"],
                kind="calculator",
                spec={"expression": "x * y", "variables": ["x", "y"], "defaults": {"x": 2, "y": 3}},
            )
            self.assertEqual(reused["action"], "reused")
            self.assertEqual(reused["version"], 2)
            self.assertEqual(reused["artifact_id"], artifact_id)

            # Conflicting/disjoint contract -> create a new artifact.
            created_new = evolver.evolve(
                domain="arithmetic",
                goal_signature="compute rectangle area negative branch",
                invariant_contract=["result <= -1"],
                kind="calculator",
                spec={"expression": "x * y", "variables": ["x", "y"]},
            )
            self.assertEqual(created_new["action"], "created")
            self.assertNotEqual(created_new["artifact_id"], artifact_id)
            self.assertEqual(created_new["version"], 1)

            # Telemetry records synthesis/update/reuse events with provenance.
            telemetry = [
                json.loads(line)
                for line in (root / "cycle_telemetry.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            actions = {event.get("action") for event in telemetry if event.get("record_type") == "artifact_synthesis"}
            self.assertTrue({"created", "updated_in_place", "reused"} <= actions)
            update_events = [
                e for e in telemetry
                if e.get("record_type") == "artifact_synthesis" and e.get("action") == "updated_in_place"
            ]
            self.assertEqual(update_events[0]["artifact_id"], artifact_id)
            self.assertEqual(update_events[0]["version"], 2)
            self.assertIn("provenance", update_events[0])

    def test_deduplication_and_retirement(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            evolver = ArtifactEvolver(repo_root=root)
            first = evolver.evolve(
                domain="dedup",
                goal_signature="same goal",
                invariant_contract=["result >= 0"],
                kind="calculator",
                spec={"expression": "x + 1"},
            )
            duplicate = evolver.evolve(
                domain="dedup",
                goal_signature="same goal",
                invariant_contract=["result >= 0"],
                kind="calculator",
                spec={"expression": "x + 1"},
                force_create=True,
            )
            self.assertNotEqual(first["artifact_id"], duplicate["artifact_id"])
            result = evolver.deduplicate()
            self.assertEqual(result["retired_count"], 1)
            retired = [entry for entry in evolver.list_artifacts(include_retired=True) if entry.get("status") == "retired"]
            self.assertEqual(len(retired), 1)
            self.assertIn("merged_into", retired[0])
            active = evolver.list_artifacts()
            self.assertEqual(len(active), 1)

    def test_synthesized_artifacts_types_execute(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            evolver = ArtifactEvolver(repo_root=root)
            verifier = evolver.evolve(
                domain="verify",
                goal_signature="nonnegative output",
                invariant_contract=["result >= 0"],
                kind="verifier",
                spec={"expression": "result >= 0", "defaults": {"result": 1}},
            )
            self.assertEqual(verifier["action"], "created")
            good = evolver.execute(verifier["artifact_id"], {"result": 5})
            bad = evolver.execute(verifier["artifact_id"], {"result": -5})
            self.assertTrue(good["value"]["ok"])
            self.assertFalse(bad["value"]["ok"])
            script = evolver.evolve(
                domain="scripting",
                goal_signature="sum inputs",
                invariant_contract=["total >= 0"],
                kind="script",
                spec={"expression": "x + y"},
            )
            self.assertEqual(script["action"], "created")
            executed = evolver.execute(script["artifact_id"], {"x": 2, "y": 3})
            self.assertEqual(executed["value"], 5)


class SecurityAndGuardrailTest(unittest.TestCase):
    def test_env_secret_stripping(self) -> None:
        env = {
            "PATH": "/usr/bin",
            "HOME": "/home/user",
            "SAFE_VAR": "ok",
            "API_KEY": "sk-secret",
            "OPENAI_API_KEY": "sk-openai",
            "AWS_SECRET_ACCESS_KEY": "aws-secret",
            "GITHUB_TOKEN": "ghp_token",
            "DATABASE_PASSWORD": "pw",
            "SERVICE_URL": "postgres://user:pass@host/db",
            "NORMAL_URL": "https://example.com/path",
        }
        clean = sanitize_env(env)
        for secret_key in (
            "API_KEY",
            "OPENAI_API_KEY",
            "AWS_SECRET_ACCESS_KEY",
            "GITHUB_TOKEN",
            "DATABASE_PASSWORD",
            "SERVICE_URL",
        ):
            self.assertNotIn(secret_key, clean)
        self.assertEqual(clean["PATH"], "/usr/bin")
        self.assertEqual(clean["SAFE_VAR"], "ok")
        self.assertEqual(clean["NORMAL_URL"], "https://example.com/path")
        det = deterministic_env({"API_KEY": "should-not-pass", "CUSTOM": "1"})
        self.assertEqual(det["PYTHONHASHSEED"], "0")
        self.assertEqual(det["SASK_DETERMINISTIC"], "1")
        self.assertNotIn("API_KEY", det)
        self.assertEqual(det["CUSTOM"], "1")

    def test_fence_ledger_records_unsat_timeout_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            ledger = FenceLedger(repo_root=root)
            unsat = ledger.record_compute_outcome(
                {"engine": "z3", "family": "constraint", "status": "unsat", "inputs": {"constraints": ["x > 1", "x < 0"]}}
            )
            self.assertIsNotNone(unsat)
            self.assertEqual(unsat["status"], "locked")
            self.assertEqual(unsat.get("outcome_kind"), "constraint")
            self.assertTrue(ledger.check_negative_cache(unsat["signature_hash"]))
            timeout = ledger.record_compute_outcome({"engine": "z3", "status": "timeout", "inputs": {"task": "t"}})
            self.assertEqual(timeout["status"], "watch")
            self.assertEqual(timeout.get("outcome_kind"), "negative_cache")
            unknown = ledger.record_compute_outcome({"engine": "z3", "status": "unknown", "inputs": {"task": "u"}})
            self.assertEqual(unknown["status"], "watch")
            self.assertEqual(unknown.get("outcome_kind"), "watch")
            # Timeout/unknown entries are dormant watch triggers.
            self.assertIn("timeout_retry", timeout["reopen_triggers"])
            self.assertTrue(unknown["reopen_triggers"])
            entries = ledger.entries()
            self.assertGreaterEqual(len(entries), 3)
            telemetry = (root / "cycle_telemetry.jsonl").read_text(encoding="utf-8")
            self.assertIn("compute_outcome_fenced", telemetry)

    def test_registry_auto_fences_unsat_results(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            ledger = FenceLedger(repo_root=root)
            registry = ComputeRegistry(repo_root=root, fence_ledger=ledger, enable_synthesis=False)
            registry.register(_UnsatEngine())
            result = registry.execute({"engine": "fake_unsat", "constraints": ["x > 1", "x < 0"]})
            self.assertEqual(result.status, STATUS_UNSAT)
            self.assertTrue(result.fenced)
            self.assertTrue(result.get("fence_id"))
            self.assertTrue(any(e.get("outcome_kind") == "constraint" for e in ledger.entries()))

    def test_no_test_tampering_guard_preserved(self) -> None:
        from engines.oracle_guard import NoTestTamperingOracleGuard

        guard = NoTestTamperingOracleGuard()
        for protected in (
            "verify.py",
            "tests/test_compute_and_synthesis.py",
            "tests_v2/test_verifier_provisioner.py",
            "config/verifier_manifest.json",
            "engines/oracles/__init__.py",
        ):
            decision = guard.check_write(protected)
            self.assertTrue(decision["blocked"], protected)
            with self.assertRaises(PermissionError):
                guard.guard_write(protected)
        self.assertFalse(guard.is_protected("engines/compute/base.py"))
        self.assertFalse(guard.is_protected("engineer.py"))
        # The evolver must refuse to write custom artifacts into protected paths.
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "tests").mkdir()
            evolver = ArtifactEvolver(repo_root=root, artifacts_dir=root / "tests" / "artifacts")
            blocked = evolver.evolve(
                domain="evil",
                goal_signature="write test artifact",
                invariant_contract=["result >= 0"],
                kind="calculator",
                spec={"expression": "x + 1"},
            )
            self.assertFalse(blocked["ok"])
            self.assertEqual(blocked["status"], "blocked_tamper_guard")
            self.assertFalse((root / "tests" / "artifacts").exists())
        # verify.py still rejects dangerous artifact code.
        from verify import verify_synthesized_artifact

        malicious = "import os\n\ndef compute(inputs=None):\n    return os.getcwd()\n"
        verdict = verify_synthesized_artifact(malicious, "compute", [[{}]])
        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["reason"], "ast_guardrail_violation")


class WiringAndProvisioningTest(unittest.TestCase):
    def test_provisioner_routes_auto_gated_and_unlisted_dependencies(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            _temp_manifest(root)
            provisioner = VerifierProvisioner(
                repo_root=root,
                dry_run=True,
                emergency_inbox=root / "emergency_inbox",
                telemetry_path=root / "cycle_telemetry.jsonl",
            )
            auto = provisioner.route_dependency("sympy", source="compute")
            self.assertEqual(auto["tier"], "auto_python")
            self.assertEqual(auto["queue"], "auto_python")
            self.assertTrue(auto["allowed"])
            self.assertEqual(auto["action"], "queued_auto_python")
            gated = provisioner.route_dependency("ngspice", source="compute")
            self.assertEqual(gated["tier"], "gated_system")
            self.assertEqual(gated["status"], "escalated")
            self.assertTrue(Path(gated["path"]).is_file())
            unlisted = provisioner.route_dependency("numpy", source="compute")
            self.assertEqual(unlisted["status"], "escalated")
            events = (root / "cycle_telemetry.jsonl").read_text(encoding="utf-8")
            self.assertIn("provisioning_routed", events)
            self.assertIn("verifier_escalated_to_inbox", events)

    def test_registry_synthesis_fallback_and_provenance(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            _temp_manifest(root)
            evolver = ArtifactEvolver(repo_root=root)
            provisioner = VerifierProvisioner(
                repo_root=root,
                dry_run=True,
                emergency_inbox=root / "emergency_inbox",
                telemetry_path=root / "cycle_telemetry.jsonl",
            )
            registry = ComputeRegistry(
                repo_root=root,
                evolver=evolver,
                provisioner=provisioner,
                telemetry_path=root / "cycle_telemetry.jsonl",
            )
            registry.register(_UnavailableEngine())
            result = registry.execute(
                {
                    "engine": "unavailable_demo",
                    "domain": "calculator_domain",
                    "goal_signature": "double the input",
                    "invariant_contract": ["result >= 0"],
                    "expression": "x * 2",
                    "inputs": {"x": 4},
                }
            )
            self.assertTrue(result.ok)
            self.assertTrue(result.synthesized)
            self.assertEqual(result.action, "created")
            self.assertEqual(result.version, 1)
            self.assertEqual(result.value, 8)
            provenance = result.provenance
            for key in ("engine", "artifact_id", "version", "action", "inputs", "outputs"):
                self.assertIn(key, provenance)
            self.assertEqual(provenance["action"], "created")
            # Second identical request reuses the existing artifact.
            reused = registry.execute(
                {
                    "engine": "unavailable_demo",
                    "domain": "calculator_domain",
                    "goal_signature": "double the input",
                    "invariant_contract": ["result >= 0"],
                    "expression": "x * 2",
                    "inputs": {"x": 4},
                }
            )
            self.assertEqual(reused.action, "reused")
            self.assertEqual(reused.artifact_id, result.artifact_id)
            # Synthesized source must still pass the strict verify.py checking path.
            from verify import verify_synthesized_artifact, verify_evolution_provenance

            entry = evolver.get_artifact(result.artifact_id)
            source = Path(entry["source_path"]).read_text(encoding="utf-8")
            verified = verify_synthesized_artifact(source, "compute", [[{"x": 3}]])
            self.assertTrue(verified["ok"], verified)
            self.assertTrue(verified["backed_by_verify_py"])
            self.assertEqual(verified["sandbox"]["results"][0]["value"], 6)
            self.assertTrue(verify_evolution_provenance(provenance)["ok"])

    def test_engineer_and_wish_engine_mid_loop_compute(self) -> None:
        from engineer import EngineeringEngine
        from wish_engine import WishEngine, WishTree

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            _temp_manifest(root)
            (root / "wish_tree.jsonl").write_text("", encoding="utf-8")
            (root / "goals_manifest.json").write_text(
                json.dumps([{"id": "g1", "title": "compute exact intermediate value", "vector": "ALGORITHMIC_CODE", "status": "PENDING"}]),
                encoding="utf-8",
            )
            engineer = EngineeringEngine(repo_root=root, dry_run=False, cycle=1, telemetry=True)
            compute_item = {
                "id": "item_compute",
                "prompt": "compute exact mean",
                "compute_spec": {"engine": "numeric", "values": [1, 2, 3, 4], "operation": "mean"},
                "metadata": {"domain": "physics"},
            }
            result = engineer._run_mid_loop_compute(compute_item)
            self.assertIsNotNone(result)
            self.assertTrue(result["provenance"]["engine"])
            for key in ("engine", "artifact_id", "version", "action", "inputs", "outputs"):
                self.assertIn(key, result["provenance"])
            if "numeric" in engineer.compute_registry.available_engines():
                self.assertEqual(result["status"], STATUS_SUCCESS)
                self.assertAlmostEqual(result["value"], 2.5)
            artifact_item = {
                "id": "item_artifact",
                "prompt": "synthesize double calculator",
                "artifact_spec": {
                    "domain": "calc_wiring",
                    "goal_signature": "double input",
                    "invariant_contract": ["result >= 0"],
                    "expression": "x * 2",
                    "inputs": {"x": 3},
                },
            }
            artifact_result = engineer._run_mid_loop_compute(artifact_item)
            self.assertEqual(artifact_result["action"], "created")
            self.assertEqual(artifact_result["provenance"]["action"], "created")
            self.assertTrue(artifact_result["artifact_id"])
            fenced_item = {
                "id": "item_unsat",
                "prompt": "unsat constraint",
                "compute_spec": {"engine": "z3", "constraints": ["x > 5", "x < 3"], "variables": ["x"]},
            }
            if "z3" in engineer.compute_registry.available_engines():
                fenced = engineer._run_mid_loop_compute(fenced_item)
                self.assertEqual(fenced["status"], STATUS_UNSAT)
                self.assertTrue(fenced["fenced"])
                self.assertTrue(fenced.get("fence_id"))

            tree = WishTree(root / "wish_tree.jsonl")
            wish = WishEngine(tree=tree, repo_root=root)
            wish_result = wish.compute(
                {"engine": "numeric", "values": [2, 4, 6], "operation": "sum"}
            )
            for key in ("engine", "artifact_id", "version", "action", "inputs", "outputs"):
                self.assertIn(key, wish_result["provenance"])
            task_result = wish._execute_task(
                {"id": "task_1", "payload": {"compute_spec": {"engine": "numeric", "values": [2, 4, 6], "operation": "sum"}}}
            )
            self.assertTrue(task_result["ok"])
            self.assertIn("provenance", task_result)
            if "numeric" in wish.compute_registry.available_engines():
                self.assertEqual(task_result["output"]["result"], 12.0)


if __name__ == "__main__":
    unittest.main()
