"""Model orchestrator: registry validation, failover, hot swap, redaction."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sask_v2.compute import ProviderError
from sask_v2.model_orchestrator import (
    LocalOpenAIProvider,
    ModelOrchestrator,
    ModelRegistry,
    RegistryError,
)

CLOUD_ENV = {"DEEPSEEK_API_KEY": "ds-key", "DASHSCOPE_API_KEY": "qw-key", "ZHIPU_API_KEY": "glm-key"}


class NullStore:
    def distill(self, *args, **kwargs):
        return {}

    def recall_distilled(self, prompt):
        return None


def provider(
    name,
    kind="cloud",
    ptype="openai_compat",
    model="demo-model",
    base_url="https://api.example.com/v1",
    env="DEMO_API_KEY",
    priority=50,
    enabled=True,
    capabilities=None,
):
    return {
        "name": name,
        "kind": kind,
        "type": ptype,
        "model": model,
        "base_url": base_url,
        "api_key_env": env,
        "priority": priority,
        "enabled": enabled,
        "capabilities": list(capabilities or []),
    }


def write_registry(path: Path, providers, version="v1", defaults=None) -> None:
    payload = {
        "schema": 1,
        "version": version,
        "defaults": defaults or {},
        "providers": providers,
    }
    path.write_text(json.dumps(payload), encoding="utf-8")


def chat_reply(text: str):
    body = json.dumps({"choices": [{"message": {"content": text}}]}).encode("utf-8")

    def transport(url, payload, headers, timeout):
        return body

    return transport


def chat_fail(category: str):
    def transport(url, payload, headers, timeout):
        raise ProviderError(category, "simulated")

    return transport


def ollama_reply(text: str):
    body = json.dumps({"response": text}).encode("utf-8")

    def transport(url, payload, timeout):
        return body

    return transport


class RegistryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sask-registry-")
        self.root = Path(self._tmp.name)
        self.path = self.root / "models_registry.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_valid_registry_loads_digest_and_specs(self) -> None:
        write_registry(
            self.path,
            [
                provider("deepseek-free", env="DEEPSEEK_API_KEY", priority=90),
                provider(
                    "ollama-local",
                    kind="local",
                    ptype="ollama",
                    model="gemma4:latest",
                    base_url="http://127.0.0.1:11434",
                    env="",
                    priority=40,
                ),
            ],
            version="2026.12",
        )
        registry = ModelRegistry(self.path)
        self.assertTrue(registry.load())
        self.assertEqual(registry.version, "2026.12")
        self.assertEqual(len(registry.digest), 64)
        self.assertEqual({spec.name for spec in registry.specs}, {"deepseek-free", "ollama-local"})

    def test_inline_secret_field_is_rejected(self) -> None:
        entry = provider("bad", env="DEEPSEEK_API_KEY")
        entry["api_key"] = "sk-live-abcdefghijklmnop"
        write_registry(self.path, [entry])
        registry = ModelRegistry(self.path)
        self.assertFalse(registry.load())
        self.assertIn("inline secret", registry.error)
        self.assertEqual(registry.specs, [])

    def test_cloud_requires_upper_env_name(self) -> None:
        write_registry(self.path, [provider("bad", env="deepseek_key")])
        registry = ModelRegistry(self.path)
        self.assertFalse(registry.load())
        self.assertIn("api_key_env", registry.error)

    def test_cloud_must_use_https(self) -> None:
        write_registry(self.path, [provider("bad", base_url="http://api.example.com/v1")])
        registry = ModelRegistry(self.path)
        self.assertFalse(registry.load())
        self.assertIn("https", registry.error)

    def test_base_url_userinfo_is_rejected(self) -> None:
        write_registry(
            self.path,
            [provider("bad", base_url="https://user:pass@api.example.com/v1")],
        )
        registry = ModelRegistry(self.path)
        self.assertFalse(registry.load())
        self.assertIn("userinfo", registry.error)

    def test_duplicate_names_and_empty_registry_rejected(self) -> None:
        write_registry(self.path, [provider("dup"), provider("dup")])
        self.assertFalse(ModelRegistry(self.path).load())
        write_registry(self.path, [])
        self.assertFalse(ModelRegistry(self.path).load())

    def test_registry_error_type_is_exposed(self) -> None:
        self.assertTrue(issubclass(RegistryError, RuntimeError))


class OrchestratorFailoverTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sask-orch-")
        self.root = Path(self._tmp.name)
        self.registry_path = self.root / "models_registry.json"
        self.state_path = self.root / "state" / "health.json"
        self._env = mock.patch.dict(
            os.environ, {**CLOUD_ENV, "SASK_VAULT_KEY": ""}, clear=False
        )
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def _orchestrator(self, providers, transports, clock=lambda: 1000.0):
        write_registry(self.registry_path, providers)
        return ModelOrchestrator(
            root=self.root,
            registry_path=self.registry_path,
            state_path=self.state_path,
            store=NullStore(),
            transports=transports,
            clock=clock,
        )

    def test_rate_limit_rotates_to_next_cloud(self) -> None:
        orchestrator = self._orchestrator(
            [
                provider("deepseek-free", env="DEEPSEEK_API_KEY", priority=90),
                provider("qwen-free", env="DASHSCOPE_API_KEY", priority=88),
            ],
            {
                "deepseek-free": chat_fail("rate_limit"),
                "qwen-free": chat_reply("qwen-answer"),
            },
        )
        result = orchestrator.complete("solve", task="reasoning")
        self.assertTrue(result["ok"])
        self.assertFalse(result["fallback"])
        self.assertEqual(result["provider"], "qwen-free")
        self.assertEqual(result["text"], "qwen-answer")
        categories = [attempt.get("category") for attempt in result["attempts"]]
        self.assertIn("rate_limit", categories)
        telemetry = orchestrator.get_telemetry()
        deepseek = next(p for p in telemetry["providers"] if p["name"] == "deepseek-free")
        self.assertEqual(deepseek["fails"], 1)
        self.assertGreater(deepseek["cooldown_remaining"], 0.0)

    def test_timeout_degrades_to_deterministic_offline(self) -> None:
        orchestrator = self._orchestrator(
            [
                provider("deepseek-free", env="DEEPSEEK_API_KEY", priority=90),
                provider("qwen-free", env="DASHSCOPE_API_KEY", priority=88),
            ],
            {
                "deepseek-free": chat_fail("connection"),
                "qwen-free": chat_fail("connection"),
            },
        )
        result = orchestrator.complete("solve", task="code")
        self.assertTrue(result["ok"])
        self.assertTrue(result["fallback"])
        self.assertEqual(result["provider"], "offline-rules")
        self.assertTrue(result["text"].startswith("[offline:"))

    def test_missing_env_skips_cloud_and_uses_offline(self) -> None:
        self._env.stop()
        with mock.patch.dict(os.environ, {"SASK_VAULT_KEY": ""}, clear=False):
            for key in CLOUD_ENV:
                os.environ.pop(key, None)
            orchestrator = self._orchestrator(
                [provider("deepseek-free", env="DEEPSEEK_API_KEY", priority=90)],
                {"deepseek-free": chat_reply("should-not-run")},
            )
            result = orchestrator.complete("solve")
            self.assertTrue(result["fallback"])
            self.assertEqual(result["provider"], "offline-rules")
        self._env.start()

    def test_keyless_llamacpp_local_openai_provider(self) -> None:
        orchestrator = self._orchestrator(
            [
                provider(
                    "llamacpp-local",
                    kind="local",
                    model="qwen2.5-coder-7b-instruct-q4_k_m",
                    base_url="http://127.0.0.1:8080/v1",
                    env="",
                    priority=45,
                    capabilities=["code"],
                )
            ],
            {"llamacpp-local": chat_reply("local-code")},
        )
        result = orchestrator.complete("write code", task="code")
        self.assertTrue(result["ok"])
        self.assertFalse(result["fallback"])
        self.assertEqual(result["provider"], "llamacpp-local")
        self.assertEqual(result["text"], "local-code")
        self.assertIsInstance(orchestrator._model_providers["llamacpp-local"], LocalOpenAIProvider)

    def test_ollama_local_provider(self) -> None:
        orchestrator = self._orchestrator(
            [
                provider(
                    "ollama-local",
                    kind="local",
                    ptype="ollama",
                    model="gemma4:latest",
                    base_url="http://127.0.0.1:11434",
                    env="",
                    priority=40,
                )
            ],
            {"ollama-local": ollama_reply("local-reasoning")},
        )
        result = orchestrator.complete("think", task="reasoning")
        self.assertTrue(result["ok"])
        self.assertEqual(result["provider"], "ollama-local")
        self.assertEqual(result["text"], "local-reasoning")

    def test_capability_ranking_prefers_matching_provider(self) -> None:
        orchestrator = self._orchestrator(
            [
                provider("reasoner", env="DEEPSEEK_API_KEY", priority=95, capabilities=["reasoning"]),
                provider("coder", env="DASHSCOPE_API_KEY", priority=60, capabilities=["code"]),
            ],
            {"reasoner": chat_reply("R"), "coder": chat_reply("C")},
        )
        code = orchestrator.complete("x", task="code")
        self.assertEqual(code["provider"], "coder")
        reasoning = orchestrator.complete("x", task="reasoning")
        self.assertEqual(reasoning["provider"], "reasoner")

    def test_task_timeout_comes_from_registry_defaults(self) -> None:
        orchestrator = self._orchestrator(
            [provider("qwen-free", env="DASHSCOPE_API_KEY")],
            {"qwen-free": chat_reply("ok")},
        )
        result = orchestrator.complete("x", task="evaluation")
        self.assertEqual(result["timeout_seconds"], 30.0)
        explicit = orchestrator.complete("x", task="evaluation", timeout=7)
        self.assertEqual(explicit["timeout_seconds"], 7.0)


class HotSwapAndStateTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sask-hotswap-")
        self.root = Path(self._tmp.name)
        self.registry_path = self.root / "models_registry.json"
        self.state_path = self.root / "state" / "health.json"
        self._env = mock.patch.dict(
            os.environ, {**CLOUD_ENV, "SASK_VAULT_KEY": ""}, clear=False
        )
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def test_hot_swap_promotes_new_provider_and_keeps_health(self) -> None:
        transports = {
            "deepseek-free": chat_fail("rate_limit"),
            "qwen-free": chat_reply("qwen"),
            "glm-free": chat_reply("glm"),
        }
        write_registry(
            self.registry_path,
            [
                provider("deepseek-free", env="DEEPSEEK_API_KEY", priority=90),
                provider("qwen-free", env="DASHSCOPE_API_KEY", priority=80),
            ],
        )
        orchestrator = ModelOrchestrator(
            root=self.root,
            registry_path=self.registry_path,
            state_path=self.state_path,
            store=NullStore(),
            transports=transports,
            clock=lambda: 1000.0,
        )
        first = orchestrator.complete("x")
        self.assertEqual(first["provider"], "qwen-free")

        write_registry(
            self.registry_path,
            [
                provider("deepseek-free", env="DEEPSEEK_API_KEY", priority=90),
                provider("qwen-free", env="DASHSCOPE_API_KEY", priority=80),
                provider("glm-free", env="ZHIPU_API_KEY", priority=99),
            ],
            version="v2",
        )
        report = orchestrator.reload_if_changed()
        self.assertTrue(report["reloaded"])
        self.assertEqual(report["version"], "v2")
        self.assertIn("glm-free", report["added"])
        self.assertIn("glm-free", report["promoted"])
        self.assertEqual(orchestrator.rank()[0]["name"], "glm-free")

        telemetry = orchestrator.get_telemetry()
        deepseek = next(p for p in telemetry["providers"] if p["name"] == "deepseek-free")
        self.assertEqual(deepseek["fails"], 1)
        self.assertGreater(deepseek["cooldown_remaining"], 0.0)

        second = orchestrator.complete("x")
        self.assertEqual(second["provider"], "glm-free")

    def test_invalid_reload_keeps_previous_registry(self) -> None:
        write_registry(
            self.registry_path,
            [provider("qwen-free", env="DASHSCOPE_API_KEY", priority=80)],
        )
        orchestrator = ModelOrchestrator(
            root=self.root,
            registry_path=self.registry_path,
            state_path=self.state_path,
            store=NullStore(),
            transports={"qwen-free": chat_reply("qwen")},
            clock=lambda: 1000.0,
        )
        self.assertEqual(orchestrator.complete("x")["provider"], "qwen-free")

        bad = provider("bad", env="DEEPSEEK_API_KEY")
        bad["token"] = "sk-live-should-be-rejected"
        write_registry(self.registry_path, [bad])
        report = orchestrator.reload_if_changed()
        self.assertFalse(report["reloaded"])
        self.assertTrue(report["error"])
        # Old registry remains active and functional.
        self.assertEqual(orchestrator.complete("x")["provider"], "qwen-free")

    def test_health_state_persists_across_instances(self) -> None:
        write_registry(
            self.registry_path,
            [
                provider("deepseek-free", env="DEEPSEEK_API_KEY", priority=90),
                provider("qwen-free", env="DASHSCOPE_API_KEY", priority=80),
            ],
        )
        first = ModelOrchestrator(
            root=self.root,
            registry_path=self.registry_path,
            state_path=self.state_path,
            store=NullStore(),
            transports={
                "deepseek-free": chat_fail("rate_limit"),
                "qwen-free": chat_reply("qwen"),
            },
            clock=lambda: 1000.0,
        )
        first.complete("x")
        saved = first.save()
        self.assertIsNotNone(saved)
        self.assertTrue(Path(saved).is_file())

        second = ModelOrchestrator(
            root=self.root,
            registry_path=self.registry_path,
            state_path=self.state_path,
            store=NullStore(),
            transports={
                "deepseek-free": chat_fail("rate_limit"),
                "qwen-free": chat_reply("qwen"),
            },
            clock=lambda: 1000.0,
        )
        deepseek = next(
            p for p in second.get_telemetry()["providers"] if p["name"] == "deepseek-free"
        )
        self.assertEqual(deepseek["fails"], 1)
        self.assertGreater(deepseek["cooldown_remaining"], 0.0)

    def test_missing_registry_degrades_to_offline(self) -> None:
        orchestrator = ModelOrchestrator(
            root=self.root,
            registry_path=self.root / "does_not_exist.json",
            state_path=self.state_path,
            store=NullStore(),
            transports={},
            clock=lambda: 1000.0,
        )
        result = orchestrator.complete("x")
        self.assertTrue(result["fallback"])
        self.assertEqual(result["provider"], "offline-rules")
        telemetry = orchestrator.get_telemetry()
        self.assertTrue(telemetry["registry_error"])
        self.assertEqual(telemetry["providers"], [])

    def test_telemetry_never_leaks_secret_values(self) -> None:
        secret = "sk-live-ultra-secret-value-1234567890"
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": secret}, clear=False):
            write_registry(
                self.registry_path,
                [provider("deepseek-free", env="DEEPSEEK_API_KEY", priority=90)],
            )
            orchestrator = ModelOrchestrator(
                root=self.root,
                registry_path=self.registry_path,
                state_path=self.state_path,
                store=NullStore(),
                transports={"deepseek-free": chat_reply("hi")},
                clock=lambda: 1000.0,
            )
            orchestrator.complete("x")
            telemetry = orchestrator.get_telemetry()
            dumped = json.dumps(telemetry)
            self.assertNotIn(secret, dumped)
            entry = telemetry["providers"][0]
            self.assertTrue(entry["key_configured"])
            self.assertNotIn("api_key", entry)
            self.assertEqual(entry["key_env"], "DEEPSEEK_API_KEY")


if __name__ == "__main__":
    unittest.main()
