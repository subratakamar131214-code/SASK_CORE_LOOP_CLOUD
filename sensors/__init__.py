"""Zero-paperwork read-only physical telemetry for SASK v2.0.

Every connector in this package talks to a public, sign-up-free scientific
endpoint over HTTPS, validates the response shape deterministically, and caches
the parsed payload beneath the ignored ``sask_v2/state/`` tree. A rate-limited
or offline run therefore degrades to the last known-good snapshot instead of
crashing. No connector ever writes upstream, and no credential is embedded or
persisted: the NASA identifiers are read from the environment (with NASA's
public ``DEMO_KEY`` placeholder as the documented rate-limited default) and are
stripped from every cache key and telemetry record.
"""

from .open_feeds import (
    DEFAULT_CACHE_TTL,
    DEFAULT_MAX_WAIT,
    DEFAULT_MIN_INTERVAL,
    DEFAULT_TIMEOUT,
    FeedSpec,
    FeedError,
    Observation,
    OpenFeedClient,
)

__all__ = [
    "DEFAULT_CACHE_TTL",
    "DEFAULT_MAX_WAIT",
    "DEFAULT_MIN_INTERVAL",
    "DEFAULT_TIMEOUT",
    "FeedError",
    "FeedSpec",
    "Observation",
    "OpenFeedClient",
]
