"""Tiered ingestion of free public real-world data into SASK research vaults.

Snapshots are written to ``research_vaults/world_telemetry/`` with TTLs,
exponential backoff, tiered retention, and offline fallback. Every snapshot
carries mandatory provenance and ``trust_level: untrusted_external``.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

TRUST_LEVEL = "untrusted_external"
DEFAULT_TTL_SECONDS = 3600.0
DEFAULT_DISK_CAP_BYTES = 100 * 1024 * 1024


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


SOURCE_CATALOG: Dict[str, Dict[str, Any]] = {
    "open_meteo": {
        "source_url": "https://api.open-meteo.com/v1/forecast",
        "license_or_tier": "free-public-api",
        "category": "atmosphere",
    },
    "noaa_nws": {
        "source_url": "https://api.weather.gov/",
        "license_or_tier": "public-domain-us-government",
        "category": "atmosphere",
    },
    "nasa_power": {
        "source_url": "https://power.larc.nasa.gov/",
        "license_or_tier": "public-open-data",
        "category": "space_weather",
    },
    "noaa_swpc": {
        "source_url": "https://services.swpc.noaa.gov/",
        "license_or_tier": "public-domain-us-government",
        "category": "space_weather",
    },
    "copernicus_stac": {
        "source_url": "https://catalogue.dataspace.copernicus.eu/stac",
        "license_or_tier": "free-registration-tier",
        "category": "earth_observation",
    },
    "usgs_landsat": {
        "source_url": "https://earthexplorer.usgs.gov/",
        "license_or_tier": "public-domain-us-government",
        "category": "earth_observation",
    },
    "nasa_worldview": {
        "source_url": "https://worldview.earthdata.nasa.gov/",
        "license_or_tier": "public-open-data",
        "category": "earth_observation",
    },
    "noaa_buoy": {
        "source_url": "https://www.ndbc.noaa.gov/",
        "license_or_tier": "public-domain-us-government",
        "category": "ocean",
    },
    "gbif": {
        "source_url": "https://api.gbif.org/v1/",
        "license_or_tier": "open-data-cc",
        "category": "biosphere",
    },
    "pangaea": {
        "source_url": "https://www.pangaea.de/",
        "license_or_tier": "open-data-cc",
        "category": "ocean",
    },
    "openaq": {
        "source_url": "https://api.openaq.org/v3/",
        "license_or_tier": "open-data",
        "category": "air_quality",
    },
    "epa_airnow": {
        "source_url": "https://www.airnowapi.org/",
        "license_or_tier": "free-key-tier",
        "category": "air_quality",
    },
    "opensky": {
        "source_url": "https://opensky-network.org/api/",
        "license_or_tier": "open-data",
        "category": "public_streams",
    },
    "thingspeak": {
        "source_url": "https://api.thingspeak.com/",
        "license_or_tier": "public-read-only-untrusted",
        "category": "public_streams",
    },
}


class WorldTelemetryIngester:
    def __init__(
        self,
        repo_root: Optional[Path | str] = None,
        *,
        output_dir: Optional[Path | str] = None,
        cache_ttl_seconds: float = DEFAULT_TTL_SECONDS,
        rate_limit_seconds: float = 1.0,
        max_retries: int = 3,
        disk_cap_bytes: int = DEFAULT_DISK_CAP_BYTES,
        transport: Optional[Callable[[str, float], Any]] = None,
        offline: bool = False,
    ) -> None:
        self.repo_root = Path(repo_root) if repo_root is not None else Path.cwd()
        self.output_dir = Path(output_dir) if output_dir is not None else (self.repo_root / "research_vaults" / "world_telemetry")
        self.cache_ttl_seconds = max(1.0, float(cache_ttl_seconds))
        self.rate_limit_seconds = max(0.0, float(rate_limit_seconds))
        self.max_retries = max(1, int(max_retries))
        self.disk_cap_bytes = max(1024, int(disk_cap_bytes))
        self.transport = transport
        self.offline = bool(offline)
        self._last_fetch: Dict[str, float] = {}
        self._state_path = self.repo_root / "sask_v2" / "state" / "world_telemetry_state.json"
        self._load_state()

    def _load_state(self) -> None:
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._last_fetch = {str(k): float(v) for k, v in (data.get("last_fetch") or {}).items()}
        except (OSError, ValueError):
            self._last_fetch = {}

    def _save_state(self) -> None:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            self._state_path.write_text(json.dumps({"last_fetch": self._last_fetch}, indent=2, sort_keys=True), encoding="utf-8")
        except OSError:
            pass

    def _rate_limit(self, source: str) -> None:
        now = time.monotonic()
        last = self._last_fetch.get(source, 0.0)
        wait = self.rate_limit_seconds - (now - last)
        if wait > 0:
            time.sleep(wait)
        self._last_fetch[source] = time.monotonic()
        self._save_state()

    def _cache_path(self, source: str) -> Path:
        return self.output_dir / f"{source}.json"

    def _is_fresh(self, path: Path) -> bool:
        if not path.is_file():
            return False
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            fetched = data.get("fetched_at_utc")
            if not fetched:
                return False
            parsed = datetime.fromisoformat(str(fetched).replace("Z", "+00:00"))
            age = (datetime.now(timezone.utc) - parsed).total_seconds()
            ttl = float(data.get("ttl_seconds", self.cache_ttl_seconds))
            return age <= ttl
        except (OSError, ValueError):
            return False

    def _detect_anomalies(self, source: str, payload: Any) -> List[Dict[str, Any]]:
        anomalies = []
        if not isinstance(payload, Mapping):
            anomalies.append({"kind": "schema", "reason": "payload_not_mapping"})
            return anomalies
        if not payload:
            anomalies.append({"kind": "value", "reason": "empty_payload"})
        for key, value in payload.items():
            if value is None:
                anomalies.append({"kind": "value", "reason": f"null_field:{key}"})
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                if not (abs(float(value)) < 1e12):
                    anomalies.append({"kind": "value", "reason": f"extreme_value:{key}"})
        return anomalies

    def _route_anomaly(self, source: str, anomalies: List[Dict[str, Any]], payload: Any) -> Optional[Dict[str, Any]]:
        if not anomalies:
            return None
        target = self.repo_root / "ip_quarantine" / "pending_leaps"
        try:
            target.mkdir(parents=True, exist_ok=True)
            path = target / f"telemetry_anomaly_{source}.json"
            path.write_text(json.dumps({"source": source, "anomalies": anomalies, "payload": payload}, indent=2, default=str), encoding="utf-8")
            return {"routed": True, "path": str(path), "count": len(anomalies)}
        except OSError:
            return {"routed": False, "count": len(anomalies)}

    def _fetch_with_backoff(self, source: str, meta: Mapping[str, Any]) -> Any:
        url = str(meta.get("source_url") or "")
        last_error = None
        for attempt in range(self.max_retries):
            try:
                if self.transport is not None:
                    return self.transport(url, 10.0 + attempt)
                # Default offline-safe fallback: no network in tests.
                return {"source": source, "status": "offline_fallback", "values": {}}
            except Exception as exc:
                last_error = exc
                time.sleep(min(2.0, 0.25 * (2 ** attempt)))
        raise RuntimeError(f"fetch failed for {source}: {last_error}")

    def _disk_usage(self) -> int:
        total = 0
        if self.output_dir.is_dir():
            for path in self.output_dir.rglob("*"):
                if path.is_file():
                    total += path.stat().st_size
        return total

    def _retain(self) -> None:
        # Tiered retention: keep compact summaries; drop heavy artifacts if over cap.
        if self._disk_usage() <= self.disk_cap_bytes:
            return
        heavy = sorted(
            (p for p in self.output_dir.rglob("*.bin") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
        )
        for path in heavy:
            if self._disk_usage() <= self.disk_cap_bytes:
                break
            try:
                path.unlink()
            except OSError:
                pass

    def ingest(self, source: str, *, force: bool = False, payload: Optional[Any] = None) -> Dict[str, Any]:
        source = str(source)
        meta = SOURCE_CATALOG.get(source, {"source_url": "", "license_or_tier": "unknown", "category": "unknown"})
        path = self._cache_path(source)
        if not force and self._is_fresh(path):
            try:
                cached = json.loads(path.read_text(encoding="utf-8"))
                cached["cache_hit"] = True
                return cached
            except (OSError, ValueError):
                pass

        self._rate_limit(source)
        anomalies: List[Dict[str, Any]] = []
        if payload is None:
            if self.offline:
                payload = {"source": source, "status": "offline_fallback", "values": {}}
            else:
                try:
                    payload = self._fetch_with_backoff(source, meta)
                except Exception as exc:
                    payload = {"source": source, "status": "fetch_failed", "error": str(exc), "values": {}}
        anomalies = self._detect_anomalies(source, payload if isinstance(payload, Mapping) else {"value": payload})
        anomaly_result = self._route_anomaly(source, anomalies, payload)

        snapshot = {
            "source": source,
            "source_url": meta.get("source_url"),
            "fetched_at_utc": _utc_now(),
            "license_or_tier": meta.get("license_or_tier"),
            "calibration_status": "uncalibrated",
            "trust_level": TRUST_LEVEL,
            "ttl_seconds": self.cache_ttl_seconds,
            "payload": payload,
            "anomalies": anomalies,
            "anomaly_route": anomaly_result,
            "cache_hit": False,
        }
        self.output_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(snapshot, indent=2, sort_keys=True, default=str), encoding="utf-8")
        self._retain()
        try:
            ledger = self.repo_root / "cycle_telemetry.jsonl"
            ledger.parent.mkdir(parents=True, exist_ok=True)
            with ledger.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "record_type": "telemetry_fetch",
                    "ts": _utc_now(),
                    "source": source,
                    "trust_level": TRUST_LEVEL,
                    "anomaly_count": len(anomalies),
                    "cache_hit": False,
                }, ensure_ascii=False, default=str) + "\n")
        except OSError:
            pass
        return snapshot

    def ingest_all(self, sources: Optional[Sequence[str]] = None, *, force: bool = False) -> List[Dict[str, Any]]:
        names = list(sources) if sources is not None else list(SOURCE_CATALOG)
        return [self.ingest(name, force=force) for name in names]

    # Flexible aliases.
    def fetch(self, source: str, **kwargs: Any) -> Dict[str, Any]:
        return self.ingest(source, **kwargs)

    def run(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.ingest_all(**kwargs)


def ingest_world_telemetry(*args: Any, **kwargs: Any) -> Any:
    ingester = WorldTelemetryIngester(*args, **kwargs) if not (args and isinstance(args[0], WorldTelemetryIngester)) else args[0]
    if "source" in kwargs:
        return ingester.ingest(kwargs.pop("source"))
    if "sources" in kwargs:
        return ingester.ingest_all(kwargs.pop("sources"))
    return ingester.ingest_all()