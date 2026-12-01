"""Declarative, model-agnostic provider orchestration for SASK v2.0.

The sealed v1.0 ``scale_orchestrator.py`` is a cryptographically pinned compute
governor that contains no model identifiers and must not be edited. This module
is the outer-ring counterpart: it owns the *declarative* model layer while
reusing the already battle-tested health/backoff/failover mesh in ``compute.py``.

All reasoning, code-generation, and evaluation calls resolve their endpoint from
``models_registry.json``. Nothing here embeds a model id or a credential. Cloud
keys are referenced by environment-variable *name* only and are read at call
time; the registry is rejected outright if it tries to carry inline secrets.
Updating the registry file is enough to add, retire, or promote a provider: the
orchestrator reloads by content digest, carries accumulated health state across
the swap, and reports which endpoints were promoted. Local open-weight servers
(Ollama or a keyless llama.cpp OpenAI port) are first-class zero-key providers,
and the deterministic offline rule provider is always the final fallback.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .compute import (
    OfflineRulesProvider,
    OllamaProvider,
    OpenAICompatProvider,
    Provider,
    ProviderError,
    ProviderMesh,
)

SCHEMA_VERSION = 1
DEFAULT_REGISTRY_NAME = "models_registry.json"
DEFAULT_STATE_RELATIVE = Path("sask_v2") / "state" / "model_health.json"
DEFAULT_TIMEOUTS: Dict[str, float] = {
    "reasoning_timeout_seconds": 45.0,
    "code_timeout_seconds": 90.0,
    "evaluation_timeout_seconds": 30.0,
    "provider_timeout_seconds": 60.0,
    "total_timeout_seconds": 120.0,
}
TASKS: Tuple[str, ...] = ("reasoning", "code", "evaluation")
KINDS: Tuple[str, ...] = ("cloud", "local")
TYPES: Tuple[str, ...] = ("openai_compat", "ollama")
CAPABILITIES: Tuple[str, ...] = ("reasoning", "code", "evaluation")

# Fields that imply an inline credential. ``api_key_env`` is deliberately absent:
# it stores the *name* of an environment variable, never a value.
_FORBIDDEN_FIELDS = frozenset(
    {"api_key", "apikey", "key", "token", "secret", "password", "authorization", "bearer", "auth"}
)
_SECRET_QUERY_KEYS = frozenset({"api_key", "apikey", "key", "token", "access_token", "auth", "secret"})
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
_ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,127}$")
_SECRET_VALUE_RE = re.compile(r"(?i)(api_key=|bearer\s+[a-z0-9._-]{12,}|sk-[a-z0-9]{16,})")


class RegistryError(RuntimeError):
    """Raised when ``models_registry.json`` violates the declarative contract."""


def _sanitize_url(url: str) -> str:
    """Strip userinfo and redact any credential-like query value."""
    parts = urlsplit(str(url))
    host = parts.hostname or ""
    netloc = host
    if parts.port:
        netloc = f"{host}:{parts.port}"
    pairs = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key.lower() in _SECRET_QUERY_KEYS:
            value = "REDACTED"
        pairs.append((key, value))
    return urlunsplit((parts.scheme, netloc, parts.path, urlencode(pairs), ""))


@dataclass(frozen=True)
class ProviderSpec:
    """One validated registry entry. Contains no secret material."""

    name: str
    kind: str
    type: str
    model: str
    base_url: str
    api_key_env: str
    priority: int
    enabled: bool
    capabilities: Tuple[str, ...] = field(default_factory=tuple)

    def to_public(self) -> Dict[str, Any]:
        key_ready = bool(self.api_key_env) and bool(os.environ.get(self.api_key_env))
        return {
            "name": self.name,
            "kind": self.kind,
            "type": self.type,
            "model": self.model,
            "base_url": _sanitize_url(self.base_url),
            "priority": self.priority,
            "enabled": self.enabled,
            "capabilities": list(self.capabilities),
            "key_env": self.api_key_env,
            "key_configured": key_ready,
        }


def _scan_forbidden(provider: Mapping[str, Any], name: str) -> None:
    for key in provider:
        low = str(key).lower()
        if low in _FORBIDDEN_FIELDS or low.endswith(("_secret", "_token", "_password")):
            raise RegistryError(
                f"provider '{name}': inline secret field '{key}' is forbidden; "
                "reference an environment variable via api_key_env"
            )
    for field_name in ("base_url", "model"):
        value = str(provider.get(field_name) or "")
        if _SECRET_VALUE_RE.search(value):
            raise RegistryError(
                f"provider '{name}': '{field_name}' appears to embed a credential"
            )


def _coerce_int(value: Any, field_name: str, low: int, high: int) -> int:
    if isinstance(value, bool):
        raise RegistryError(f"provider field '{field_name}' must be an integer")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise RegistryError(f"provider field '{field_name}' must be an integer") from exc
    if number < low or number > high:
        raise RegistryError(f"provider field '{field_name}' must be within [{low}, {high}]")
    return number


def _parse_provider(raw: Any, index: int) -> ProviderSpec:
    if not isinstance(raw, dict):
        raise RegistryError(f"providers[{index}] must be an object")
    name = str(raw.get("name") or "").strip().lower()
    if not _NAME_RE.match(name):
        raise RegistryError(f"providers[{index}] has invalid name '{name}'")
    _scan_forbidden(raw, name)

    kind = str(raw.get("kind") or "").strip().lower()
    if kind not in KINDS:
        raise RegistryError(f"provider '{name}': kind must be one of {KINDS}")
    ptype = str(raw.get("type") or "").strip().lower()
    if ptype not in TYPES:
        raise RegistryError(f"provider '{name}': type must be one of {TYPES}")

    model = str(raw.get("model") or "").strip()
    if not model:
        raise RegistryError(f"provider '{name}': model is required")

    base_url = str(raw.get("base_url") or "").strip()
    parts = urlsplit(base_url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise RegistryError(f"provider '{name}': base_url must be an absolute http(s) URL")
    if parts.username or parts.password:
        raise RegistryError(f"provider '{name}': base_url must not carry userinfo")
    if kind == "cloud" and parts.scheme != "https":
        raise RegistryError(f"provider '{name}': cloud endpoints must use https")

    api_key_env = str(raw.get("api_key_env") or "").strip()
    if kind == "cloud":
        if not _ENV_RE.match(api_key_env):
            raise RegistryError(
                f"provider '{name}': cloud providers require api_key_env naming an "
                "uppercase environment variable"
            )
    elif api_key_env and not _ENV_RE.match(api_key_env):
        raise RegistryError(f"provider '{name}': api_key_env must be uppercase or empty")

    priority = _coerce_int(raw.get("priority", 50), "priority", 0, 1000)
    enabled = bool(raw.get("enabled", True))

    raw_caps = raw.get("capabilities") or []
    if not isinstance(raw_caps, list):
        raise RegistryError(f"provider '{name}': capabilities must be a list")
    capabilities: List[str] = []
    for cap in raw_caps:
        text = str(cap).strip().lower()
        if text and text not in capabilities:
            capabilities.append(text)

    return ProviderSpec(
        name=name,
        kind=kind,
        type=ptype,
        model=model,
        base_url=base_url,
        api_key_env=api_key_env,
        priority=priority,
        enabled=enabled,
        capabilities=tuple(capabilities),
    )


def _parse_registry(data: Any) -> Tuple[List[ProviderSpec], Dict[str, float], str]:
    if not isinstance(data, dict):
        raise RegistryError("registry root must be a JSON object")
    if data.get("schema") != SCHEMA_VERSION:
        raise RegistryError(f"registry schema must be {SCHEMA_VERSION}")
    raw_providers = data.get("providers")
    if not isinstance(raw_providers, list) or not raw_providers:
        raise RegistryError("registry must declare at least one provider")
    specs: List[ProviderSpec] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_providers):
        spec = _parse_provider(raw, index)
        if spec.name in seen:
            raise RegistryError(f"duplicate provider name '{spec.name}'")
        seen.add(spec.name)
        specs.append(spec)
    if not any(spec.enabled for spec in specs):
        raise RegistryError("registry must leave at least one provider enabled")

    defaults = dict(DEFAULT_TIMEOUTS)
    raw_defaults = data.get("defaults") or {}
    if isinstance(raw_defaults, dict):
        for key, value in raw_defaults.items():
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            if number > 0:
                defaults[str(key)] = number
    version = str(data.get("version") or "")
    return specs, defaults, version


class ModelRegistry:
    """Load and validate a declarative provider registry from disk."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.schema = SCHEMA_VERSION
        self.digest = ""
        self.version = ""
        self.defaults: Dict[str, float] = dict(DEFAULT_TIMEOUTS)
        self.specs: List[ProviderSpec] = []
        self.error = ""

    def load(self) -> bool:
        try:
            raw = self.path.read_bytes()
        except OSError as exc:
            self.error = f"registry_unreadable:{type(exc).__name__}"
            return False
        try:
            data = json.loads(raw.decode("utf-8"))
            specs, defaults, version = _parse_registry(data)
        except (ValueError, UnicodeDecodeError) as exc:
            self.error = f"registry_invalid_json:{exc}"[:200]
            return False
        except RegistryError as exc:
            self.error = str(exc)[:280]
            return False
        self.specs = specs
        self.defaults = defaults
        self.version = version
        self.digest = hashlib.sha256(raw).hexdigest()
        self.error = ""
        return True

    @staticmethod
    def digest_of(path: Path | str) -> str:
        try:
            return hashlib.sha256(Path(path).read_bytes()).hexdigest()
        except OSError:
            return ""


class LocalOpenAIProvider(OpenAICompatProvider):
    """Keyless OpenAI-compatible localhost server (llama.cpp / vLLM port)."""

    kind = "local"

    def __init__(
        self,
        name: str,
        base_url: str,
        model: str,
        transport: Optional[Callable[[str, bytes, Dict[str, str], float], bytes]] = None,
    ) -> None:
        super().__init__(name=name, base_url=base_url, env_key="", model=model, transport=transport)

    def available(self) -> bool:
        return True

    def complete(self, prompt: str, timeout: float = 60.0) -> str:
        payload = json.dumps(
            {"model": self.model, "messages": [{"role": "user", "content": str(prompt)}]}
        ).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.transport is not None:
            body = self.transport(f"{self.base_url}/chat/completions", payload, headers, timeout)
        else:
            request = urllib.request.Request(
                f"{self.base_url}/chat/completions", data=payload, headers=headers
            )
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed localhost
                    body = response.read()
            except urllib.error.HTTPError as exc:
                if exc.code == 429:
                    raise ProviderError("rate_limit", "429") from exc
                if exc.code in (404, 410):
                    raise ProviderError("deprecated", str(exc.code)) from exc
                raise ProviderError("http", str(exc.code)) from exc
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                raise ProviderError("connection", type(exc).__name__) from exc
        try:
            parsed = json.loads(body)
            return str(parsed["choices"][0]["message"]["content"])
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ProviderError("schema", "chat completion shape changed") from exc


class ModelOrchestrator:
    """Registry-driven provider rotation with hot-swap and health carry-over."""

    def __init__(
        self,
        root: Optional[Path | str] = None,
        registry_path: Optional[Path | str] = None,
        state_path: Optional[Path | str] = None,
        store: Optional[Any] = None,
        clock: Callable[[], float] = time.time,
        transports: Optional[Mapping[str, Callable[..., bytes]]] = None,
        base_backoff: float = 2.0,
        max_backoff: float = 300.0,
    ) -> None:
        self.root = Path(root) if root is not None else Path.cwd()
        self.registry_path = (
            Path(registry_path)
            if registry_path is not None
            else self.root / DEFAULT_REGISTRY_NAME
        )
        self.state_path = (
            Path(state_path) if state_path is not None else self.root / DEFAULT_STATE_RELATIVE
        )
        self._clock = clock
        self._transports = dict(transports or {})
        self._base_backoff = max(0.01, float(base_backoff))
        self._max_backoff = max(self._base_backoff, float(max_backoff))

        self._store = store
        if self._store is None:
            try:  # memory-only without SASK_VAULT_KEY; never writes plaintext
                from .knowledge import KnowledgeStore

                self._store = KnowledgeStore(
                    root=self.root / "ip_quarantine" / "knowledge"
                )
            except Exception:
                self._store = None

        self.registry = ModelRegistry(self.registry_path)
        self.registry.load()
        self._model_providers: Dict[str, Provider] = {}
        self._mesh = self._build_mesh(previous_health=None)
        self.last_reload: Dict[str, Any] = {
            "reloaded": False,
            "digest": self.registry.digest,
            "version": self.registry.version,
            "error": self.registry.error,
        }
        self.last_completion: Dict[str, Any] = {}

    # -- construction ------------------------------------------------------

    def _build_provider(self, spec: ProviderSpec) -> Optional[Provider]:
        transport = self._transports.get(spec.name)
        if spec.type == "ollama":
            return OllamaProvider(
                model=spec.model, base_url=spec.base_url, transport=transport
            )
        if spec.type == "openai_compat":
            if spec.kind == "cloud":
                return OpenAICompatProvider(
                    name=spec.name,
                    base_url=spec.base_url,
                    env_key=spec.api_key_env,
                    model=spec.model,
                    transport=transport,
                )
            return LocalOpenAIProvider(
                name=spec.name,
                base_url=spec.base_url,
                model=spec.model,
                transport=transport,
            )
        return None

    def _build_mesh(self, previous_health: Optional[Dict[str, Dict[str, Any]]]) -> ProviderMesh:
        providers: List[Provider] = []
        self._model_providers = {}
        enabled = [spec for spec in self.registry.specs if spec.enabled]
        for spec in sorted(enabled, key=lambda item: (-item.priority, item.name)):
            provider = self._build_provider(spec)
            if provider is None:
                continue
            provider.name = spec.name
            self._model_providers[spec.name] = provider
            providers.append(provider)
        offline = OfflineRulesProvider(self._store)
        providers.append(offline)
        mesh = ProviderMesh(
            providers,
            store=self._store,
            state_path=self.state_path,
            base_backoff=self._base_backoff,
            max_backoff=self._max_backoff,
            clock=self._clock,
        )
        if previous_health:
            for name, state in previous_health.items():
                if name in mesh._health:
                    mesh._health[name].update(state)
        return mesh

    # -- hot reload --------------------------------------------------------

    def reload_if_changed(self) -> Dict[str, Any]:
        """Reload when the registry bytes change, carrying health state over."""
        digest = ModelRegistry.digest_of(self.registry_path)
        if not digest:
            self.last_reload = {
                "reloaded": False,
                "digest": self.registry.digest,
                "version": self.registry.version,
                "error": "registry_unreadable",
            }
            return self.last_reload
        if digest == self.registry.digest:
            return {
                "reloaded": False,
                "digest": digest,
                "version": self.registry.version,
                "error": "",
            }

        old_specs = {spec.name: spec for spec in self.registry.specs}
        old_top = max((spec.priority for spec in old_specs.values() if spec.enabled), default=0)
        candidate = ModelRegistry(self.registry_path)
        if not candidate.load():
            self.last_reload = {
                "reloaded": False,
                "digest": self.registry.digest,
                "version": self.registry.version,
                "error": candidate.error,
            }
            return self.last_reload

        previous_health = dict(self._mesh._health)
        self.registry = candidate
        self._mesh = self._build_mesh(previous_health)

        new_specs = {spec.name: spec for spec in candidate.specs}
        added = sorted(set(new_specs) - set(old_specs))
        removed = sorted(set(old_specs) - set(new_specs))
        changed = sorted(
            name
            for name in set(old_specs) & set(new_specs)
            if old_specs[name] != new_specs[name]
        )
        promoted = sorted(
            name
            for name in added + changed
            if new_specs[name].enabled and new_specs[name].priority >= old_top
        )
        self.last_reload = {
            "reloaded": True,
            "digest": candidate.digest,
            "version": candidate.version,
            "added": added,
            "removed": removed,
            "changed": changed,
            "promoted": promoted,
            "error": "",
        }
        return self.last_reload

    # -- ranking -----------------------------------------------------------

    def rank(self, capability: Optional[str] = None) -> List[Dict[str, Any]]:
        health = self._mesh.health()
        entries: List[Dict[str, Any]] = []
        for spec in self.registry.specs:
            if not spec.enabled:
                continue
            row = health.get(spec.name, {})
            score = float(row.get("score", 0.0) or 0.0)
            deprecated = bool(row.get("deprecated"))
            available = bool(row.get("available", spec.kind == "local"))
            composite = 0.0 if deprecated else round(
                score * (1.0 + spec.priority / 200.0), 6
            )
            entries.append(
                {
                    "name": spec.name,
                    "kind": spec.kind,
                    "model": spec.model,
                    "priority": spec.priority,
                    "available": available,
                    "deprecated": deprecated,
                    "score": score,
                    "cooldown_remaining": float(row.get("cooldown_remaining", 0.0) or 0.0),
                    "composite": composite,
                    "capabilities": list(spec.capabilities),
                }
            )
        if capability:
            matching = [
                entry
                for entry in entries
                if not entry["capabilities"] or capability in entry["capabilities"]
            ]
            if matching:
                entries = matching
        entries.sort(
            key=lambda entry: (
                not entry["deprecated"],
                entry["available"],
                entry["composite"],
                entry["priority"],
            ),
            reverse=True,
        )
        return entries

    def _apply_ranking(self, capability: Optional[str]) -> List[Dict[str, Any]]:
        ranked = self.rank(capability)
        by_name = {
            provider.name: provider
            for provider in self._mesh.providers
            if provider.kind != "offline"
        }
        ordered: List[Provider] = []
        for entry in ranked:
            provider = by_name.pop(entry["name"], None)
            if provider is not None:
                ordered.append(provider)
        ordered.extend(by_name.values())
        self._mesh.providers = ordered + [self._mesh.offline]
        return ranked

    # -- completion --------------------------------------------------------

    def _resolve_timeout(self, task: str, timeout: Optional[float]) -> float:
        if timeout is not None:
            try:
                return max(1.0, float(timeout))
            except (TypeError, ValueError):
                pass
        defaults = self.registry.defaults
        value = defaults.get(f"{task}_timeout_seconds")
        if value is None:
            value = defaults.get("provider_timeout_seconds", 60.0)
        try:
            return max(1.0, float(value))
        except (TypeError, ValueError):
            return 60.0

    def complete(
        self,
        prompt: str,
        task: str = "reasoning",
        timeout: Optional[float] = None,
        capability: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Route a prompt through the best currently healthy provider."""
        reload_report = self.reload_if_changed()
        cap = (capability or task or "").strip().lower() or None
        if cap not in CAPABILITIES:
            cap = None
        self._apply_ranking(cap)
        resolved_timeout = self._resolve_timeout(task, timeout)
        started = self._clock()
        result = self._mesh.complete(str(prompt), timeout=resolved_timeout)
        elapsed = max(0.0, self._clock() - started)
        result.update(
            {
                "task": task,
                "capability": cap,
                "timeout_seconds": resolved_timeout,
                "latency_seconds": round(elapsed, 6),
                "registry_digest": self.registry.digest,
                "registry_version": self.registry.version,
                "reloaded": bool(reload_report.get("reloaded")),
            }
        )
        self.last_completion = {
            key: result.get(key)
            for key in ("ok", "provider", "fallback", "task", "latency_seconds", "registry_digest")
        }
        return result

    # -- persistence & telemetry ------------------------------------------

    def save(self) -> Optional[Path]:
        try:
            self._mesh._save()
        except Exception:
            return None
        return self.state_path

    def get_telemetry(self) -> Dict[str, Any]:
        """Redacted status: never exposes credentials or raw endpoint keys."""
        health = self._mesh.health()
        providers: List[Dict[str, Any]] = []
        for spec in self.registry.specs:
            public = spec.to_public()
            row = health.get(spec.name, {})
            public.update(
                {
                    "score": float(row.get("score", 0.0) or 0.0),
                    "available": bool(row.get("available", spec.kind == "local")),
                    "deprecated": bool(row.get("deprecated", False)),
                    "fails": int(row.get("fails", 0) or 0),
                    "cooldown_remaining": float(row.get("cooldown_remaining", 0.0) or 0.0),
                    "last_error": str(row.get("last_error", "") or ""),
                }
            )
            providers.append(public)
        return {
            "schema": SCHEMA_VERSION,
            "version": self.registry.version,
            "digest": self.registry.digest,
            "registry": self.registry_path.name,
            "registry_error": self.registry.error,
            "offline_provider": self._mesh.offline.name,
            "providers": providers,
            "ranked": [entry["name"] for entry in self.rank()],
            "defaults": dict(self.registry.defaults),
            "last_reload": dict(self.last_reload),
            "last_completion": dict(self.last_completion),
        }

    def status(self) -> Dict[str, Any]:
        return self.get_telemetry()


__all__ = [
    "CAPABILITIES",
    "DEFAULT_REGISTRY_NAME",
    "DEFAULT_STATE_RELATIVE",
    "DEFAULT_TIMEOUTS",
    "LocalOpenAIProvider",
    "ModelOrchestrator",
    "ModelRegistry",
    "ProviderSpec",
    "RegistryError",
    "SCHEMA_VERSION",
]
