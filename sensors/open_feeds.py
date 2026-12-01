"""Read-only connectors for open physical-science telemetry feeds.

The three built-in connectors are deliberately boring and deterministic:

- **USGS earthquakes** - FDSN event query in GeoJSON (``earthquake.usgs.gov``).
- **NASA DONKI** - space-weather notifications (``api.nasa.gov``), using the
  publicly documented ``DEMO_KEY`` placeholder unless ``NASA_API_KEY`` is set.
- **CERN Open Data** - public record search results (``opendata.cern.ch``).

All HTTP is HTTPS-only against an explicit host allowlist, every parameter is
range/format validated before it reaches a URL, and every response is checked
against a strict shape before it is trusted. Payloads are cached by the hash of
a *sanitized* URL (credentials redacted), so cache keys and envelopes never
carry secrets. When the network fails, is rate-limited, or returns a bad shape,
the connector returns the last cached snapshot marked ``stale`` rather than
raising. With no snapshot available it returns an explicit ``ok=False`` result.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

SCHEMA_VERSION = 1
USER_AGENT = "sask-sensors/1.0 (+read-only)"
MAX_BYTES = 20_000_000
DEFAULT_TIMEOUT = 20.0
DEFAULT_MIN_INTERVAL = 1.0
DEFAULT_MAX_WAIT = 5.0
DEFAULT_CACHE_TTL = 300.0

# NASA's publicly documented, rate-limited placeholder. It is not a private
# credential; set https://api.nasa.gov key via the NASA_API_KEY environment
# variable for higher quotas, or point ``nasa_api_key`` at any override.
NASA_DEMO_KEY = "DEMO_KEY"
NASA_KEY_ENV = "NASA_API_KEY"

DEFAULT_ALLOW_HOSTS: Tuple[str, ...] = (
    "earthquake.usgs.gov",
    "api.nasa.gov",
    "opendata.cern.ch",
)

SECRET_QUERY_KEYS = frozenset(
    {"api_key", "apikey", "key", "token", "access_token", "auth", "secret"}
)
_EVENT_TYPE_RE = re.compile(r"^[A-Za-z][A-Za-z ]{0,39}$")
_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")


class FeedError(RuntimeError):
    """Raised internally for policy, validation, or transport violations."""


@dataclass
class Observation:
    """Standardized, cache-aware result returned by every connector."""

    feed: str
    ok: bool
    payload: Any = None
    sha256: str = ""
    fetched_at: str = ""
    cached: bool = False
    stale: bool = False
    error: str = ""
    count: int = 0
    params: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "feed": self.feed,
            "ok": self.ok,
            "payload": self.payload,
            "sha256": self.sha256,
            "fetched_at": self.fetched_at,
            "cached": self.cached,
            "stale": self.stale,
            "error": self.error,
            "count": self.count,
            "params": dict(self.params),
        }

    def summary(self) -> Dict[str, Any]:
        """Secret-free, payload-free summary suitable for telemetry."""
        return {
            "feed": self.feed,
            "ok": self.ok,
            "sha256": self.sha256,
            "fetched_at": self.fetched_at,
            "cached": self.cached,
            "stale": self.stale,
            "error": self.error,
            "count": self.count,
        }


@dataclass(frozen=True)
class FeedSpec:
    name: str
    host: str
    description: str
    requires_key: bool = False
    key_env: str = ""

    def to_public(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "host": self.host,
            "description": self.description,
            "requires_key": self.requires_key,
            "key_env": self.key_env,
            "key_configured": bool(self.key_env) and bool(os.environ.get(self.key_env)),
        }


FEED_SPECS: Tuple[FeedSpec, ...] = (
    FeedSpec(
        name="usgs-earthquakes",
        host="earthquake.usgs.gov",
        description="Real-time USGS earthquake catalog (GeoJSON FeatureCollection)",
    ),
    FeedSpec(
        name="nasa-donki",
        host="api.nasa.gov",
        description="NASA DONKI space-weather notifications",
        key_env=NASA_KEY_ENV,
    ),
    FeedSpec(
        name="cern-opendata",
        host="opendata.cern.ch",
        description="CERN Open Data public record search",
    ),
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _sanitize_url(url: str) -> str:
    parts = urlsplit(str(url))
    host = parts.hostname or ""
    netloc = host
    if parts.port:
        netloc = f"{host}:{parts.port}"
    pairs: List[Tuple[str, str]] = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key.lower() in SECRET_QUERY_KEYS:
            value = "REDACTED"
        pairs.append((key, value))
    return urlunsplit((parts.scheme, netloc, parts.path, urlencode(pairs), ""))


def _default_transport(url: str, timeout: float) -> bytes:
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - https allowlist
        return response.read(MAX_BYTES + 1)


def _coerce_date(value: Any, field_name: str) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    match = _DATE_RE.match(text)
    if not match:
        raise FeedError(f"invalid_date:{field_name}")
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError as exc:
        raise FeedError(f"invalid_date:{field_name}") from exc


def _coerce_float(value: Any, field_name: str, low: float, high: float) -> float:
    if isinstance(value, bool):
        raise FeedError(f"invalid_number:{field_name}")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise FeedError(f"invalid_number:{field_name}") from exc
    if not math.isfinite(number) or number < low or number > high:
        raise FeedError(f"out_of_range:{field_name}")
    return number


def _coerce_int(value: Any, field_name: str, low: int, high: int) -> int:
    if isinstance(value, bool):
        raise FeedError(f"invalid_integer:{field_name}")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise FeedError(f"invalid_integer:{field_name}") from exc
    if number < low or number > high:
        raise FeedError(f"out_of_range:{field_name}")
    return number


def _coerce_text(value: Any, field_name: str, max_len: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise FeedError(f"invalid_text:{field_name}")
    text = value.strip()
    if len(text) > max_len:
        raise FeedError(f"too_long:{field_name}")
    if any(ord(char) < 32 for char in text):
        raise FeedError(f"control_char:{field_name}")
    return text


def _validate_usgs(payload: Any) -> int:
    if not isinstance(payload, dict):
        raise FeedError("schema:usgs:not_object")
    if payload.get("type") != "FeatureCollection":
        raise FeedError("schema:usgs:not_featurecollection")
    features = payload.get("features")
    if not isinstance(features, list):
        raise FeedError("schema:usgs:features_not_list")
    for index, feature in enumerate(features):
        if not isinstance(feature, dict):
            raise FeedError(f"schema:usgs:feature_{index}_not_object")
        if not isinstance(feature.get("properties"), dict):
            raise FeedError(f"schema:usgs:feature_{index}_missing_properties")
    return len(features)


def _validate_nasa(payload: Any) -> int:
    if not isinstance(payload, list):
        raise FeedError("schema:nasa:not_list")
    for index, item in enumerate(payload):
        if not isinstance(item, dict):
            raise FeedError(f"schema:nasa:item_{index}_not_object")
    return len(payload)


def _validate_cern(payload: Any) -> int:
    if not isinstance(payload, dict):
        raise FeedError("schema:cern:not_object")
    hits = payload.get("hits")
    if not isinstance(hits, dict):
        raise FeedError("schema:cern:hits_not_object")
    rows = hits.get("hits")
    if not isinstance(rows, list):
        raise FeedError("schema:cern:hits_hits_not_list")
    for index, item in enumerate(rows):
        if not isinstance(item, dict) or "id" not in item:
            raise FeedError(f"schema:cern:record_{index}_invalid")
    return len(rows)


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class OpenFeedClient:
    """Zero-auth read-only client for the open physical-science feeds."""

    def __init__(
        self,
        root: Optional[Path | str] = None,
        cache_dir: Optional[Path | str] = None,
        transport: Optional[Callable[[str, float], bytes]] = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        timeout: float = DEFAULT_TIMEOUT,
        max_bytes: int = MAX_BYTES,
        min_interval: float = DEFAULT_MIN_INTERVAL,
        max_wait: float = DEFAULT_MAX_WAIT,
        cache_ttl: float = DEFAULT_CACHE_TTL,
        allow_hosts: Optional[Iterable[str]] = None,
        enabled: bool = True,
        nasa_api_key: Optional[str] = None,
    ) -> None:
        self.root = Path(root) if root is not None else Path.cwd()
        self.cache_dir = (
            Path(cache_dir) if cache_dir is not None else self.root / "sask_v2" / "state" / "sensors"
        )
        self.transport = transport or _default_transport
        self.clock = clock
        self.sleep = sleep
        self.timeout = max(1.0, float(timeout))
        self.max_bytes = max(1, int(max_bytes))
        self.min_interval = max(0.0, float(min_interval))
        self.max_wait = max(0.0, float(max_wait))
        self.cache_ttl = max(0.0, float(cache_ttl))
        self.allow_hosts = frozenset(host.lower() for host in (allow_hosts or DEFAULT_ALLOW_HOSTS))
        self.enabled = bool(enabled)
        self._nasa_api_key = nasa_api_key or NASA_DEMO_KEY
        self._last_call: Dict[str, float] = {}
        self._last_observation: Dict[str, Dict[str, Any]] = {}
        self._stats: Dict[str, int] = {
            "requests": 0,
            "network": 0,
            "cache_hits": 0,
            "errors": 0,
            "rate_limited": 0,
        }

    # -- public feeds ------------------------------------------------------

    def list_feeds(self) -> List[Dict[str, Any]]:
        return [spec.to_public() for spec in FEED_SPECS]

    def fetch(
        self,
        feed: str,
        params: Optional[Dict[str, Any]] = None,
        force: bool = False,
    ) -> Observation:
        """Dispatch to a connector by name with keyword parameters."""
        values = dict(params or {})
        if feed == "usgs-earthquakes":
            return self.fetch_usgs_earthquakes(**values, force=force)
        if feed == "nasa-donki":
            return self.fetch_nasa_donki(**values, force=force)
        if feed == "cern-opendata":
            return self.fetch_cern_records(**values, force=force)
        return Observation(
            feed=str(feed), ok=False, error=f"unknown_feed:{feed}", fetched_at=self._now()
        )

    def fetch_usgs_earthquakes(
        self,
        starttime: Any = None,
        endtime: Any = None,
        min_magnitude: Any = None,
        limit: Any = 50,
        force: bool = False,
    ) -> Observation:
        end = _coerce_date(endtime, "endtime") or self._today()
        start = _coerce_date(starttime, "starttime") or (end - timedelta(days=1))
        if start > end:
            raise FeedError("invalid_range:starttime>endtime")
        query = {
            "format": "geojson",
            "starttime": start.isoformat(),
            "endtime": end.isoformat(),
            "orderby": "time",
            "limit": _coerce_int(limit, "limit", 1, 20000),
        }
        if min_magnitude is not None:
            query["minmagnitude"] = _coerce_float(min_magnitude, "min_magnitude", 0.0, 10.0)
        url = "https://earthquake.usgs.gov/fdsnws/event/1/query?" + urlencode(query)
        return self._fetch(
            "usgs-earthquakes",
            url,
            _validate_usgs,
            params={
                "starttime": start.isoformat(),
                "endtime": end.isoformat(),
                "min_magnitude": query.get("minmagnitude"),
                "limit": query["limit"],
            },
            force=force,
        )

    def fetch_nasa_donki(
        self,
        start_date: Any = None,
        end_date: Any = None,
        event_type: Any = None,
        force: bool = False,
    ) -> Observation:
        end = _coerce_date(end_date, "end_date") or self._today()
        start = _coerce_date(start_date, "start_date") or (end - timedelta(days=3))
        if start > end:
            raise FeedError("invalid_range:start_date>end_date")
        query = {
            "startDate": start.isoformat(),
            "endDate": end.isoformat(),
            "api_key": self._nasa_key(),
        }
        text_type = _coerce_text(event_type, "event_type", 40)
        if text_type:
            if not _EVENT_TYPE_RE.match(text_type):
                raise FeedError("invalid_event_type")
            query["type"] = text_type
        url = "https://api.nasa.gov/DONKI/notifications?" + urlencode(query)
        return self._fetch(
            "nasa-donki",
            url,
            _validate_nasa,
            params={
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "event_type": text_type or None,
            },
            force=force,
        )

    def fetch_cern_records(
        self,
        size: Any = 5,
        page: Any = 1,
        query: Any = None,
        force: bool = False,
    ) -> Observation:
        text_query = _coerce_text(query, "query", 200)
        params = {
            "size": _coerce_int(size, "size", 1, 100),
            "page": _coerce_int(page, "page", 1, 1_000_000),
            "sort": "mostrecent",
        }
        if text_query:
            params["q"] = text_query
        url = "https://opendata.cern.ch/api/records?" + urlencode(params)
        return self._fetch(
            "cern-opendata",
            url,
            _validate_cern,
            params={
                "size": params["size"],
                "page": params["page"],
                "query": text_query or None,
            },
            force=force,
        )

    # -- internals ---------------------------------------------------------

    def _nasa_key(self) -> str:
        return os.environ.get(NASA_KEY_ENV) or self._nasa_api_key or NASA_DEMO_KEY

    def _today(self) -> date:
        return datetime.fromtimestamp(self.clock(), timezone.utc).date()

    def _now(self) -> str:
        return datetime.fromtimestamp(self.clock(), timezone.utc).isoformat()

    def _validate_host(self, url: str) -> str:
        parts = urlsplit(str(url))
        if parts.scheme != "https":
            raise FeedError("non_https_feed")
        host = (parts.hostname or "").lower()
        if host not in self.allow_hosts:
            raise FeedError(f"host_not_allowlisted:{host or '<none>'}")
        return host

    def _throttle(self, host: str) -> None:
        if self.min_interval <= 0:
            self._last_call[host] = self.clock()
            return
        now = self.clock()
        last = self._last_call.get(host)
        if last is not None:
            wait = self.min_interval - (now - last)
            if wait > 0:
                if wait > self.max_wait:
                    self._stats["rate_limited"] += 1
                    raise FeedError(f"rate_limited:{wait:.2f}s")
                self.sleep(wait)
        self._last_call[host] = self.clock()

    def _cache_path(self, feed: str, sanitized_url: str) -> Path:
        digest = hashlib.sha256(sanitized_url.encode("utf-8")).hexdigest()
        return self.cache_dir / feed / f"{digest}.json"

    def _read_cache(self, path: Path) -> Optional[Dict[str, Any]]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("schema") != SCHEMA_VERSION:
            return None
        return data

    def _write_cache(
        self,
        path: Path,
        feed: str,
        sanitized_url: str,
        payload: Any,
        sha256: str,
        fetched_at: str,
        count: int,
    ) -> None:
        envelope = {
            "schema": SCHEMA_VERSION,
            "feed": feed,
            "url": sanitized_url,
            "sha256": sha256,
            "fetched_at": fetched_at,
            "fetched_epoch": self.clock(),
            "count": count,
            "payload": payload,
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            tmp.write_text(
                json.dumps(envelope, ensure_ascii=False, sort_keys=True), encoding="utf-8"
            )
            os.replace(tmp, path)
        except OSError:
            pass

    def _from_cache(
        self, feed: str, cached: Dict[str, Any], stale: bool, error: str = ""
    ) -> Observation:
        payload = cached.get("payload")
        count = cached.get("count")
        if not isinstance(count, int):
            count = 0
        return Observation(
            feed=feed,
            ok=True,
            payload=payload,
            sha256=str(cached.get("sha256") or ""),
            fetched_at=str(cached.get("fetched_at") or ""),
            cached=True,
            stale=stale,
            error=error,
            count=count,
        )

    def _fetch(
        self,
        feed: str,
        url: str,
        validator: Callable[[Any], int],
        params: Dict[str, Any],
        force: bool = False,
    ) -> Observation:
        if not self.enabled:
            observation = Observation(
                feed=feed, ok=False, error="disabled", fetched_at=self._now(), params=params
            )
            self._last_observation[feed] = observation.summary()
            return observation

        sanitized = _sanitize_url(url)
        try:
            host = self._validate_host(url)
        except FeedError as exc:
            observation = Observation(
                feed=feed, ok=False, error=str(exc), fetched_at=self._now(), params=params
            )
            self._last_observation[feed] = observation.summary()
            return observation

        cache_path = self._cache_path(feed, sanitized)
        cached = self._read_cache(cache_path)
        now = self.clock()
        if cached is not None and not force:
            epoch = float(cached.get("fetched_epoch") or 0.0)
            if self.cache_ttl > 0 and (now - epoch) <= self.cache_ttl:
                self._stats["cache_hits"] += 1
                observation = self._from_cache(feed, cached, stale=False)
                observation.params = params
                self._last_observation[feed] = observation.summary()
                return observation

        try:
            self._stats["requests"] += 1
            self._throttle(host)
            raw = self.transport(url, self.timeout)
            if not isinstance(raw, (bytes, bytearray)):
                raise FeedError("transport:non_bytes")
            if len(raw) > self.max_bytes:
                raise FeedError(f"payload_too_large:{len(raw)}")
            self._stats["network"] += 1
            payload = json.loads(bytes(raw).decode("utf-8"))
            count = validator(payload)
        except FeedError as exc:
            self._stats["errors"] += 1
            return self._degrade(feed, cached, str(exc), params)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            self._stats["errors"] += 1
            return self._degrade(feed, cached, f"network:{type(exc).__name__}", params)
        except (ValueError, UnicodeDecodeError) as exc:
            self._stats["errors"] += 1
            return self._degrade(feed, cached, f"decode:{type(exc).__name__}", params)

        digest = hashlib.sha256(bytes(raw)).hexdigest()
        fetched_at = self._now()
        self._write_cache(cache_path, feed, sanitized, payload, digest, fetched_at, count)
        observation = Observation(
            feed=feed,
            ok=True,
            payload=payload,
            sha256=digest,
            fetched_at=fetched_at,
            cached=False,
            stale=False,
            count=count,
            params=params,
        )
        self._last_observation[feed] = observation.summary()
        return observation

    def _degrade(
        self,
        feed: str,
        cached: Optional[Dict[str, Any]],
        reason: str,
        params: Dict[str, Any],
    ) -> Observation:
        if cached is not None:
            self._stats["cache_hits"] += 1
            observation = self._from_cache(feed, cached, stale=True, error=reason)
            observation.params = params
            self._last_observation[feed] = observation.summary()
            return observation
        observation = Observation(
            feed=feed, ok=False, error=reason, fetched_at=self._now(), params=params
        )
        self._last_observation[feed] = observation.summary()
        return observation

    # -- telemetry ---------------------------------------------------------

    def get_telemetry(self) -> Dict[str, Any]:
        """Status digest with no payloads, no URLs, and no credential values."""
        cache_hint = self.cache_dir.name
        try:
            cache_hint = str(self.cache_dir.relative_to(self.root))
        except ValueError:
            pass
        return {
            "schema": SCHEMA_VERSION,
            "enabled": self.enabled,
            "cache_dir": cache_hint,
            "cache_ttl_seconds": self.cache_ttl,
            "rate_limit": {
                "min_interval_seconds": self.min_interval,
                "max_wait_seconds": self.max_wait,
            },
            "feeds": [spec.to_public() for spec in FEED_SPECS],
            "stats": dict(self._stats),
            "last_observations": {
                name: dict(summary) for name, summary in self._last_observation.items()
            },
        }

    def status(self) -> Dict[str, Any]:
        return self.get_telemetry()


__all__ = [
    "DEFAULT_ALLOW_HOSTS",
    "DEFAULT_CACHE_TTL",
    "DEFAULT_MAX_WAIT",
    "DEFAULT_MIN_INTERVAL",
    "DEFAULT_TIMEOUT",
    "FEED_SPECS",
    "FeedError",
    "FeedSpec",
    "MAX_BYTES",
    "Observation",
    "OpenFeedClient",
    "SCHEMA_VERSION",
]
