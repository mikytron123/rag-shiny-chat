from __future__ import annotations

import os

from appconfig import config
from langfuse import get_client
from langfuse._client.client import Langfuse
from litestar.plugins.opentelemetry import OpenTelemetryConfig, OpenTelemetryPlugin
from openinference.instrumentation.haystack import HaystackInstrumentor
from opentelemetry import metrics
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.metrics._internal.instrument import Counter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import SERVICE_NAME, Resource


class Telemetry:
    """Holds the OpenTelemetry and Langfuse state for the application."""

    def __init__(self) -> None:
        self.meter_provider: MeterProvider | None = None
        self.db_requests: Counter | None = None
        self.cache_requests: Counter | None = None
        self.langfuse_client: Langfuse | None = None
        self.initialize()

    def initialize(self) -> None:
        if not config.telemetry_enabled:
            return

        self.setup_opentelemetry()
        self.setup_langfuse()

    def setup_opentelemetry(self) -> None:
        resource = Resource(attributes={SERVICE_NAME: "ragproject"})

        reader = PeriodicExportingMetricReader(
            OTLPMetricExporter(endpoint="http://alloy:4318/v1/metrics")
        )

        self.meter_provider = MeterProvider(resource=resource, metric_readers=[reader])
        metrics.set_meter_provider(self.meter_provider)

        meter = metrics.get_meter("ragproject.backend")

        self.db_requests = meter.create_counter(
            name="db.total.requests",
            description="Number of requests to VectorDBs",
            unit="1",
        )
        self.cache_requests = meter.create_counter(
            name="cache.total.requests",
            description="Number of requests to Cache",
            unit="1",
        )

    def setup_langfuse(self) -> None:
        if not config.telemetry_enabled:
            return

        os.environ["LANGFUSE_PUBLIC_KEY"] = config.langfuse_project_public_key
        os.environ["LANGFUSE_SECRET_KEY"] = config.langfuse_project_secret_key
        os.environ["LANGFUSE_BASE_URL"] = (
            f"http://{config.langfuse_host}:{config.langfuse_port}"
        )

        self.langfuse_client = get_client()
        HaystackInstrumentor().instrument()

    def flush(self) -> None:
        if not config.telemetry_enabled or self.langfuse_client is None:
            return
        self.langfuse_client.flush()

    def get_plugins(self) -> list[OpenTelemetryPlugin]:
        if not config.telemetry_enabled or self.meter_provider is None:
            return []

        open_telemetry_config = OpenTelemetryConfig(
            meter_provider=self.meter_provider,
        )
        return [OpenTelemetryPlugin(open_telemetry_config)]

    def record_cache_request(self, count: int = 1) -> None:
        if not config.telemetry_enabled or self.cache_requests is None:
            return
        self.cache_requests.add(count)

    def record_db_request(self, count: int = 1) -> None:
        if not config.telemetry_enabled or self.db_requests is None:
            return
        self.db_requests.add(count)
