"""Free, public, real-world telemetry ingestion for SASK v2.0-autonomy."""

from .world_ingestion import (
    SOURCE_CATALOG,
    WorldTelemetryIngester,
    ingest_world_telemetry,
)

__all__ = ["SOURCE_CATALOG", "WorldTelemetryIngester", "ingest_world_telemetry"]