"""Open scientific feeds: schema validation, caching, staleness, politeness."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sensors import FeedError, OpenFeedClient

USGS_PAYLOAD = {
    "type": "FeatureCollection",
    "features": [
        {"properties": {"mag": 4.2, "place": "UNIQUE_MARKER_PLACE"}},
        {"properties": {"mag": 1.1, "place": "Elsewhere"}},
    ],
}
NASA_PAYLOAD = [{"messageID": "20261201-1", "messageType": "CME"}]
CERN_PAYLOAD = {"hits": {"hits": [{"id": 1}, {"id": 2}, {"id": 3}]}}


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = float(start)
        self.sleeps = []

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += float(seconds)


def json_transport(payload, calls=None, fail=None):
    body = json.dumps(payload).encode("utf-8")
    urls = calls if calls is not None else []

    def transport(url, timeout):
        urls.append(url)
        if fail is not None:
            raise fail
        return body

    return transport


class FeedClientTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sask-feeds-")
        self.root = Path(self._tmp.name)
        self.cache = self.root / "cache"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _client(self, transport, clock=None, **overrides):
        clock = clock or FakeClock()
        options = dict(
            root=self.root,
            cache_dir=self.cache,
            transport=transport,
            clock=clock.now,
            sleep=clock.sleep,
            min_interval=0.0,
            cache_ttl=300.0,
        )
        options.update(overrides)
        return OpenFeedClient(**options)

    def test_usgs_ingest_validates_and_caches(self) -> None:
        calls = []
        client = self._client(json_transport(USGS_PAYLOAD, calls))
        first = client.fetch_usgs_earthquakes(endtime="2026-12-01", min_magnitude=1.0, limit=10)
        self.assertTrue(first.ok)
        self.assertFalse(first.cached)
        self.assertEqual(first.count, 2)
        self.assertEqual(len(first.sha256), 64)
        self.assertEqual(len(calls), 1)
        self.assertIn("starttime=2026-11-30", calls[0])

        second = client.fetch_usgs_earthquakes(endtime="2026-12-01", min_magnitude=1.0, limit=10)
        self.assertTrue(second.ok)
        self.assertTrue(second.cached)
        self.assertFalse(second.stale)
        self.assertEqual(len(calls), 1)
        cached_files = list((self.cache / "usgs-earthquakes").glob("*.json"))
        self.assertEqual(len(cached_files), 1)

    def test_usgs_bad_schema_without_cache_reports_error(self) -> None:
        client = self._client(json_transport({"unexpected": True}))
        observation = client.fetch_usgs_earthquakes()
        self.assertFalse(observation.ok)
        self.assertTrue(observation.error.startswith("schema:"))
        self.assertEqual(observation.count, 0)

    def test_stale_cache_served_when_transport_fails(self) -> None:
        clock = FakeClock()
        good = self._client(json_transport(USGS_PAYLOAD), clock=clock)
        self.assertTrue(good.fetch_usgs_earthquakes().ok)

        failing = self._client(
            json_transport({}, fail=OSError("offline")), clock=clock, cache_ttl=0.0
        )
        stale = failing.fetch_usgs_earthquakes()
        self.assertTrue(stale.ok)
        self.assertTrue(stale.cached)
        self.assertTrue(stale.stale)
        self.assertTrue(stale.error.startswith("network:"))
        self.assertEqual(stale.count, 2)

    def test_stale_cache_survives_schema_regression(self) -> None:
        clock = FakeClock()
        good = self._client(json_transport(USGS_PAYLOAD), clock=clock)
        self.assertTrue(good.fetch_usgs_earthquakes().ok)

        broken = self._client(json_transport({"type": "Nope"}), clock=clock, cache_ttl=0.0)
        stale = broken.fetch_usgs_earthquakes()
        self.assertTrue(stale.ok)
        self.assertTrue(stale.stale)
        self.assertTrue(stale.error.startswith("schema:"))

    def test_nasa_uses_env_key_but_redacts_everywhere(self) -> None:
        secret = "nasa-private-key-abcdef123456"
        calls = []
        with mock.patch.dict(os.environ, {"NASA_API_KEY": secret}, clear=False):
            client = self._client(json_transport(NASA_PAYLOAD, calls))
            observation = client.fetch_nasa_donki(start_date="2026-11-28", end_date="2026-12-01")
            self.assertTrue(observation.ok)
            self.assertEqual(observation.count, 1)
            self.assertIn("api_key=" + secret, calls[0])
            telemetry = json.dumps(client.get_telemetry())
            self.assertNotIn(secret, telemetry)

        cached_files = list((self.cache / "nasa-donki").glob("*.json"))
        self.assertEqual(len(cached_files), 1)
        envelope = json.loads(cached_files[0].read_text(encoding="utf-8"))
        self.assertNotIn(secret, json.dumps(envelope))
        self.assertIn("REDACTED", envelope["url"])

    def test_nasa_defaults_to_public_demo_key(self) -> None:
        calls = []
        clean = {k: v for k, v in os.environ.items() if k != "NASA_API_KEY"}
        with mock.patch.dict(os.environ, clean, clear=True):
            client = self._client(json_transport(NASA_PAYLOAD, calls))
            observation = client.fetch_nasa_donki()
        self.assertTrue(observation.ok)
        self.assertIn("api_key=DEMO_KEY", calls[0])

    def test_cern_records_ingest(self) -> None:
        calls = []
        client = self._client(json_transport(CERN_PAYLOAD, calls))
        observation = client.fetch_cern_records(size=3, page=1, query="higgs")
        self.assertTrue(observation.ok)
        self.assertEqual(observation.count, 3)
        self.assertIn("q=higgs", calls[0])

    def test_cern_bad_schema_rejected(self) -> None:
        client = self._client(json_transport({"hits": {"hits": [{"no_id": True}]}}))
        observation = client.fetch_cern_records(size=1)
        self.assertFalse(observation.ok)
        self.assertTrue(observation.error.startswith("schema:cern"))

    def test_rate_limit_throttle_sleeps_between_calls(self) -> None:
        clock = FakeClock()
        client = self._client(
            json_transport(USGS_PAYLOAD),
            clock=clock,
            min_interval=2.0,
            max_wait=5.0,
        )
        self.assertTrue(client.fetch_usgs_earthquakes(endtime="2026-12-01").ok)
        self.assertTrue(client.fetch_usgs_earthquakes(endtime="2026-12-02").ok)
        self.assertEqual(len(clock.sleeps), 1)
        self.assertAlmostEqual(clock.sleeps[0], 2.0, places=6)

    def test_rate_limit_beyond_max_wait_degrades_without_cache(self) -> None:
        clock = FakeClock()
        client = self._client(
            json_transport(USGS_PAYLOAD),
            clock=clock,
            min_interval=10.0,
            max_wait=5.0,
        )
        self.assertTrue(client.fetch_usgs_earthquakes(endtime="2026-12-01").ok)
        blocked = client.fetch_usgs_earthquakes(endtime="2026-12-02")
        self.assertFalse(blocked.ok)
        self.assertTrue(blocked.error.startswith("rate_limited:"))
        self.assertEqual(client.get_telemetry()["stats"]["rate_limited"], 1)

    def test_parameter_validation_rejects_out_of_range(self) -> None:
        client = self._client(json_transport(USGS_PAYLOAD))
        for kwargs in (
            {"min_magnitude": 99},
            {"limit": 0},
            {"starttime": "not-a-date"},
            {"endtime": "2026-13-01"},
        ):
            with self.assertRaises(FeedError):
                client.fetch_usgs_earthquakes(**kwargs)
        with self.assertRaises(FeedError):
            client.fetch_cern_records(size=0)
        with self.assertRaises(FeedError):
            client.fetch_cern_records(page=0)
        with self.assertRaises(FeedError):
            client.fetch_nasa_donki(event_type="bad\x00type")

    def test_host_allowlist_blocks_unknown_hosts(self) -> None:
        client = self._client(
            json_transport(USGS_PAYLOAD), allow_hosts=["example.com"]
        )
        observation = client.fetch_usgs_earthquakes()
        self.assertFalse(observation.ok)
        self.assertTrue(observation.error.startswith("host_not_allowlisted:"))

    def test_non_https_is_rejected(self) -> None:
        client = self._client(json_transport(USGS_PAYLOAD))
        with self.assertRaises(FeedError):
            client._validate_host("http://earthquake.usgs.gov/fdsnws/event/1/query")

    def test_disabled_client_never_calls_transport(self) -> None:
        calls = []
        client = self._client(json_transport(USGS_PAYLOAD, calls), enabled=False)
        observation = client.fetch_usgs_earthquakes()
        self.assertFalse(observation.ok)
        self.assertEqual(observation.error, "disabled")
        self.assertEqual(calls, [])

    def test_cache_ttl_expiry_triggers_refetch(self) -> None:
        clock = FakeClock()
        calls = []
        client = self._client(json_transport(USGS_PAYLOAD, calls), clock=clock, cache_ttl=60.0)
        self.assertTrue(client.fetch_usgs_earthquakes().ok)
        clock.t += 120.0
        refreshed = client.fetch_usgs_earthquakes()
        self.assertTrue(refreshed.ok)
        self.assertFalse(refreshed.cached)
        self.assertEqual(len(calls), 2)

    def test_telemetry_is_payload_free_and_lists_feeds(self) -> None:
        client = self._client(json_transport(USGS_PAYLOAD))
        self.assertTrue(client.fetch_usgs_earthquakes().ok)
        telemetry = client.get_telemetry()
        dumped = json.dumps(telemetry)
        self.assertNotIn("UNIQUE_MARKER_PLACE", dumped)
        self.assertEqual(len(telemetry["feeds"]), 3)
        summary = telemetry["last_observations"]["usgs-earthquakes"]
        self.assertEqual(summary["count"], 2)
        self.assertNotIn("payload", summary)

    def test_unknown_feed_reports_error(self) -> None:
        client = self._client(json_transport(USGS_PAYLOAD))
        observation = client.fetch("not-a-feed")
        self.assertFalse(observation.ok)
        self.assertTrue(observation.error.startswith("unknown_feed:"))


if __name__ == "__main__":
    unittest.main()
