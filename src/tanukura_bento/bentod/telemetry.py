"""Thin re-export facade for `telemetry`."""

from tanukura_bento.telemetry import (
    TelemetryStore,
    record_spark_telemetry,
    record_telemetry_sample,
)

__all__ = [
    "TelemetryStore",
    "record_spark_telemetry",
    "record_telemetry_sample",
]
