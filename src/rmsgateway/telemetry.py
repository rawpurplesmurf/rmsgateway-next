"""
OpenTelemetry (Traces, Metrics, Logs) & Grafana Pyroscope instrumentation for rmsgateway-next.

Configures:
  - Grafana Pyroscope continuous profiling -> http://pyroscope-ingest.microk8s.internal:4040
  - OTLPSpanExporter, OTLPMetricExporter, OTLPLogExporter -> http://otel.microk8s.internal:4317
  - service.name = "rmsgateway-next"
  - aiohttp middleware tracing with W3C traceparent extraction and health/metrics exclusion
  - Observable gauges/counters and Prometheus plain-text /metrics rendering
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from typing import Any

import pyroscope
from aiohttp import web
from aiohttp.typedefs import Handler, Middleware
from opentelemetry import metrics, propagate, trace
from opentelemetry._logs import set_logger_provider
from opentelemetry.exporter.otlp.proto.grpc._log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.metrics import CallbackOptions, Observation
from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Span, SpanKind, Status, StatusCode

DEFAULT_SERVICE_NAME = "rmsgateway-next"
DEFAULT_OTEL_ENDPOINT = "http://otel.microk8s.internal:4317"
DEFAULT_PYROSCOPE_SERVER = "http://pyroscope-ingest.microk8s.internal:4040"
_TELEMETRY_TIMEOUT = 5.0

_initialized = False
_init_lock = threading.Lock()
_async_init_lock = asyncio.Lock()
_logger_provider: LoggerProvider | None = None
_otel_log_handler: LoggingHandler | None = None
_trace_provider: TracerProvider | None = None
_meter_provider: MeterProvider | None = None

log = logging.getLogger(__name__)


def should_ignore_health_path(path: str) -> bool:
    """Return True if the request path is a health probe or metrics scrape endpoint."""
    clean_path = (path or "").split("?", 1)[0]
    return (
        clean_path == "/health"
        or clean_path == "/healthz"
        or clean_path == "/api/health"
        or clean_path == "/metrics"
        or clean_path.startswith("/health/")
    )


def init_telemetry(
    service_name: str = DEFAULT_SERVICE_NAME,
    otel_endpoint: str | None = None,
    pyroscope_server: str | None = None,
    *,
    force: bool = False,
) -> bool:
    """
    Initialize Pyroscope continuous profiling and OpenTelemetry SDK
    (Traces, Metrics, and Logs) pointing to the cluster collectors.
    Thread-safe via _init_lock with explicit exporter network timeouts.
    """
    global _initialized, _logger_provider, _otel_log_handler, _trace_provider, _meter_provider

    if _initialized and not force:
        return True

    with _init_lock:
        if _initialized and not force:
            return True

        if (
            not force
            and (
                os.environ.get("PYTEST_CURRENT_TEST")
                or os.environ.get("RMSGATEWAY_DISABLE_TELEMETRY") == "1"
            )
        ):
            return False

        resolved_service = os.environ.get("OTEL_SERVICE_NAME", service_name)
        resolved_otel = otel_endpoint or os.environ.get(
            "OTEL_EXPORTER_OTLP_ENDPOINT", DEFAULT_OTEL_ENDPOINT
        )
        resolved_pyroscope = pyroscope_server or os.environ.get(
            "PYROSCOPE_SERVER_ADDRESS", DEFAULT_PYROSCOPE_SERVER
        )

        # 1. Configure Grafana Pyroscope continuous profiling
        try:
            pyroscope.configure(
                application_name=resolved_service,
                server_address=resolved_pyroscope,
            )
        except Exception as exc:
            log.warning("[Telemetry] Pyroscope initialization warning: %s", exc)

        # 2. Configure OpenTelemetry Resource
        resource = Resource(attributes={SERVICE_NAME: resolved_service})

        # 3. Configure Traces (OTLPSpanExporter with explicit network timeout)
        trace_provider = TracerProvider(resource=resource)
        span_exporter = OTLPSpanExporter(
            endpoint=resolved_otel,
            insecure=True,
            timeout=_TELEMETRY_TIMEOUT,
        )
        trace_provider.add_span_processor(BatchSpanProcessor(span_exporter))
        trace.set_tracer_provider(trace_provider)
        _trace_provider = trace_provider

        # 4. Configure Metrics (OTLPMetricExporter with explicit network timeout)
        metric_exporter = OTLPMetricExporter(
            endpoint=resolved_otel,
            insecure=True,
            timeout=_TELEMETRY_TIMEOUT,
        )
        metric_reader = PeriodicExportingMetricReader(
            metric_exporter, export_interval_millis=15_000
        )
        meter_provider = MeterProvider(resource=resource, metric_readers=[metric_reader])
        metrics.set_meter_provider(meter_provider)
        _meter_provider = meter_provider

        # 5. Configure Logs (OTLPLogExporter with explicit network timeout)
        logger_provider = LoggerProvider(resource=resource)
        log_exporter = OTLPLogExporter(
            endpoint=resolved_otel,
            insecure=True,
            timeout=_TELEMETRY_TIMEOUT,
        )
        logger_provider.add_log_record_processor(BatchLogRecordProcessor(log_exporter))
        set_logger_provider(logger_provider)
        _logger_provider = logger_provider
        _otel_log_handler = LoggingHandler(
            level=logging.NOTSET, logger_provider=logger_provider
        )
        attach_otel_log_handler()

        # Emit an initial startup span so Tempo registers the service immediately
        tracer = trace.get_tracer(resolved_service)
        with tracer.start_as_current_span(
            "rmsgateway.startup", kind=SpanKind.INTERNAL
        ) as span:
            span.set_attribute("service.name", resolved_service)
            span.set_attribute("telemetry.otel_endpoint", resolved_otel)
            span.set_attribute("telemetry.pyroscope_server", resolved_pyroscope)

        _initialized = True
        log.info(
            "[Telemetry] OTel (-> %s) & Pyroscope (-> %s) initialized for %s",
            resolved_otel,
            resolved_pyroscope,
            resolved_service,
        )
        return True


def attach_otel_log_handler() -> None:
    """Ensure the OpenTelemetry LoggingHandler is attached to the root logger."""
    if _otel_log_handler is None:
        return
    root_logger = logging.getLogger()
    if _otel_log_handler not in root_logger.handlers:
        root_logger.addHandler(_otel_log_handler)


@contextlib.contextmanager
def trace_operation(
    name: str, attributes: Mapping[str, Any] | None = None
) -> Iterator[Span]:
    """Record an internal OpenTelemetry span around an AX.25, B2F, beacon, or CMS action."""
    tracer = trace.get_tracer(DEFAULT_SERVICE_NAME)
    with tracer.start_as_current_span(name, kind=SpanKind.INTERNAL) as span:
        if attributes:
            for k, v in attributes.items():
                if v is not None:
                    span.set_attribute(k, v)
        try:
            yield span
        except Exception as exc:
            span.record_exception(exc)
            span.set_status(Status(StatusCode.ERROR, str(exc)))
            raise


GATEWAY_GAUGE_SPECS: tuple[tuple[str, str, str, str], ...] = (
    ("rmsgateway_up", "up", "1 when the RMS Gateway Next service is online", "1"),
    ("rmsgateway_uptime_seconds", "uptime_seconds", "Gateway uptime in seconds", "s"),
    (
        "rmsgateway_kiss_connected",
        "kiss_connected",
        "1 when Direwolf KISS TCP link is connected",
        "1",
    ),
    (
        "rmsgateway_active_sessions",
        "active_sessions",
        "Currently active proxy sessions",
        "1",
    ),
    (
        "rmsgateway_ultra_enabled",
        "ultra_enabled",
        "1 when ProjectUltra network TNC transport is enabled",
        "1",
    ),
    (
        "rmsgateway_ultra_connected",
        "ultra_connected",
        "1 when ProjectUltra cmd and data TCP links are connected",
        "1",
    ),
    (
        "rmsgateway_ultra_listening",
        "ultra_listening",
        "1 when ProjectUltra TNC is listening for incoming RF calls",
        "1",
    ),
    (
        "rmsgateway_ultra_ptt",
        "ultra_ptt",
        "1 when ProjectUltra TNC PTT is actively keyed",
        "1",
    ),
    (
        "rmsgateway_ultra_snr_db",
        "ultra_snr_db",
        "Latest ProjectUltra RF channel SNR in dB",
        "dB",
    ),
    (
        "rmsgateway_ultra_bitrate_bps",
        "ultra_bitrate_bps",
        "Latest ProjectUltra PHY data rate in bps",
        "bit/s",
    ),
    (
        "rmsgateway_ultra_tx_backlog_bytes",
        "ultra_tx_backlog_bytes",
        "Current ProjectUltra unacknowledged TX buffer depth in bytes",
        "By",
    ),
    (
        "rmsgateway_mercury_enabled",
        "mercury_enabled",
        "1 when Rhizomatica Mercury network TNC transport is enabled",
        "1",
    ),
    (
        "rmsgateway_mercury_connected",
        "mercury_connected",
        "1 when Mercury control and data TCP links are connected",
        "1",
    ),
    (
        "rmsgateway_mercury_listening",
        "mercury_listening",
        "1 when Mercury TNC is listening for incoming RF calls",
        "1",
    ),
    (
        "rmsgateway_mercury_ptt",
        "mercury_ptt",
        "1 when Mercury TNC PTT is actively keyed",
        "1",
    ),
    (
        "rmsgateway_mercury_busy",
        "mercury_busy",
        "1 when Mercury channel busy detector reports busy",
        "1",
    ),
    (
        "rmsgateway_mercury_snr_db",
        "mercury_snr_db",
        "Latest Mercury RF channel SNR in dB",
        "dB",
    ),
    (
        "rmsgateway_mercury_bitrate_bps",
        "mercury_bitrate_bps",
        "Latest Mercury data rate in bps",
        "bit/s",
    ),
    (
        "rmsgateway_mercury_tx_backlog_bytes",
        "mercury_tx_backlog_bytes",
        "Current Mercury unacknowledged TX buffer depth in bytes",
        "By",
    ),
    (
        "rmsgateway_ardop_enabled",
        "ardop_enabled",
        "1 when ARDOP (ardopcf) network TNC transport is enabled",
        "1",
    ),
    (
        "rmsgateway_ardop_connected",
        "ardop_connected",
        "1 when ARDOP command and data TCP links are connected",
        "1",
    ),
    (
        "rmsgateway_ardop_listening",
        "ardop_listening",
        "1 when ARDOP TNC is listening for incoming ARQ calls",
        "1",
    ),
    (
        "rmsgateway_ardop_ptt",
        "ardop_ptt",
        "1 when ARDOP TNC PTT is actively keyed",
        "1",
    ),
    (
        "rmsgateway_ardop_busy",
        "ardop_busy",
        "1 when ARDOP channel busy detector reports busy",
        "1",
    ),
    (
        "rmsgateway_ardop_tx_backlog_bytes",
        "ardop_tx_backlog_bytes",
        "Current ARDOP unacknowledged TX buffer depth in bytes",
        "By",
    ),
)

GATEWAY_COUNTER_SPECS: tuple[tuple[str, str, str, str], ...] = (
    (
        "rmsgateway_total_sessions_total",
        "total_sessions",
        "Total sessions since start",
        "1",
    ),
    (
        "rmsgateway_bytes_rf_to_cms_total",
        "bytes_rf_to_cms",
        "Total bytes transferred RF to CMS",
        "By",
    ),
    (
        "rmsgateway_bytes_cms_to_rf_total",
        "bytes_cms_to_rf",
        "Total bytes transferred CMS to RF",
        "By",
    ),
    (
        "rmsgateway_frames_rx_total",
        "frames_rx_total",
        "Total KISS AX.25 frames received from Direwolf",
        "1",
    ),
    (
        "rmsgateway_frames_tx_total",
        "frames_tx_total",
        "Total KISS AX.25 frames transmitted to Direwolf",
        "1",
    ),
    (
        "rmsgateway_beacons_tx_total",
        "beacons_tx_total",
        "Total FCC station ID UI frames transmitted",
        "1",
    ),
    (
        "rmsgateway_channel_reports_total",
        "channel_reports_total",
        "Total successful Winlink CMS channel registration heartbeats",
        "1",
    ),
    (
        "rmsgateway_channel_report_failures_total",
        "channel_report_failures_total",
        "Total failed Winlink CMS channel registration attempts",
        "1",
    ),
    (
        "rmsgateway_ultra_sessions_total",
        "ultra_sessions_total",
        "Total inbound ProjectUltra RF sessions accepted",
        "1",
    ),
    (
        "rmsgateway_ultra_bytes_rx_total",
        "ultra_bytes_rx_total",
        "Total raw payload bytes received from ProjectUltra data port",
        "By",
    ),
    (
        "rmsgateway_ultra_bytes_tx_total",
        "ultra_bytes_tx_total",
        "Total raw payload bytes transmitted to ProjectUltra data port",
        "By",
    ),
    (
        "rmsgateway_mercury_sessions_total",
        "mercury_sessions_total",
        "Total inbound Mercury RF sessions accepted",
        "1",
    ),
    (
        "rmsgateway_mercury_bytes_rx_total",
        "mercury_bytes_rx_total",
        "Total raw payload bytes received from Mercury data port",
        "By",
    ),
    (
        "rmsgateway_mercury_bytes_tx_total",
        "mercury_bytes_tx_total",
        "Total raw payload bytes transmitted to Mercury data port",
        "By",
    ),
    (
        "rmsgateway_mercury_beacons_tx_total",
        "mercury_beacons_tx_total",
        "Total Mercury RF gateway beacons transmitted",
        "1",
    ),
    (
        "rmsgateway_ardop_sessions_total",
        "ardop_sessions_total",
        "Total inbound ARDOP RF sessions accepted",
        "1",
    ),
    (
        "rmsgateway_ardop_bytes_rx_total",
        "ardop_bytes_rx_total",
        "Total ARQ payload bytes received from ARDOP data port",
        "By",
    ),
    (
        "rmsgateway_ardop_bytes_tx_total",
        "ardop_bytes_tx_total",
        "Total ARQ payload bytes transmitted to ARDOP data port",
        "By",
    ),
    (
        "rmsgateway_ardop_beacons_tx_total",
        "ardop_beacons_tx_total",
        "Total ARDOP SENDID RF beacons transmitted",
        "1",
    ),
)


def register_gateway_metrics(
    stats_snapshot_fn: Callable[[], Mapping[str, int | float]],
) -> None:
    """Register OpenTelemetry observable gauges/counters for gateway telemetry."""
    meter = metrics.get_meter(DEFAULT_SERVICE_NAME)

    def _observe_key(key: str) -> Callable[[CallbackOptions], list[Observation]]:
        def _callback(_options: CallbackOptions) -> list[Observation]:
            snapshot = stats_snapshot_fn()
            return [Observation(snapshot.get(key, 0))]

        return _callback

    for metric_name, snap_key, desc, unit in GATEWAY_GAUGE_SPECS:
        meter.create_observable_gauge(
            name=metric_name,
            callbacks=[_observe_key(snap_key)],
            description=desc,
            unit=unit,
        )

    for metric_name, snap_key, desc, unit in GATEWAY_COUNTER_SPECS:
        meter.create_observable_counter(
            name=metric_name,
            callbacks=[_observe_key(snap_key)],
            description=desc,
            unit=unit,
        )


def format_prometheus_metrics(snap: Mapping[str, int | float]) -> str:
    """Render gateway telemetry snapshot in Prometheus plain-text exposition format."""
    lines: list[str] = []
    for metric_name, snap_key, desc, _unit in GATEWAY_GAUGE_SPECS:
        val = snap.get(snap_key, 0)
        lines.append(f"# HELP {metric_name} {desc}")
        lines.append(f"# TYPE {metric_name} gauge")
        lines.append(f"{metric_name} {val}")
    for metric_name, snap_key, desc, _unit in GATEWAY_COUNTER_SPECS:
        val = snap.get(snap_key, 0)
        lines.append(f"# HELP {metric_name} {desc}")
        lines.append(f"# TYPE {metric_name} counter")
        lines.append(f"{metric_name} {val}")
    return "\n".join(lines) + "\n"


def create_otel_middleware() -> Middleware:
    """
    Create an aiohttp middleware that traces incoming HTTP requests, extracts
    W3C traceparent context, and excludes /health, /healthz, and /metrics endpoints.
    """
    tracer = trace.get_tracer(DEFAULT_SERVICE_NAME)
    meter = metrics.get_meter(DEFAULT_SERVICE_NAME)
    req_duration = meter.create_histogram(
        name="http.server.request.duration",
        description="Duration of HTTP server requests in seconds",
        unit="s",
    )
    req_counter = meter.create_counter(
        name="http.server.request.count",
        description="Total inbound HTTP server requests",
        unit="1",
    )

    @web.middleware
    async def _otel_middleware(
        request: web.Request,
        handler: Handler,
    ) -> web.StreamResponse:
        if should_ignore_health_path(request.path):
            return await handler(request)

        parent_ctx = propagate.extract(dict(request.headers))
        start = time.perf_counter()
        span_name = f"{request.method} {request.path}"
        with tracer.start_as_current_span(
            span_name, context=parent_ctx, kind=SpanKind.SERVER
        ) as span:
            span.set_attribute("http.request.method", request.method)
            span.set_attribute("url.path", request.path)
            status_code = 500
            try:
                response = await handler(request)
                status_code = response.status
                span.set_attribute("http.response.status_code", status_code)
                if status_code >= 500:
                    span.set_status(Status(StatusCode.ERROR))
                return response
            except web.HTTPException as http_exc:
                status_code = http_exc.status
                span.set_attribute("http.response.status_code", status_code)
                if status_code >= 500:
                    span.set_status(Status(StatusCode.ERROR))
                raise
            except Exception as exc:
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, str(exc)))
                raise
            finally:
                elapsed = max(0.0, time.perf_counter() - start)
                attrs: dict[str, Any] = {
                    "http.request.method": request.method,
                    "url.path": request.path,
                    "http.response.status_code": status_code,
                }
                req_duration.record(elapsed, attributes=attrs)
                req_counter.add(1, attributes=attrs)

    return _otel_middleware


def shutdown_telemetry() -> None:
    """Flush and shut down OpenTelemetry providers cleanly."""
    global _initialized, _logger_provider, _otel_log_handler, _trace_provider, _meter_provider

    with _init_lock:
        if _trace_provider is not None:
            try:
                _trace_provider.shutdown()
            except Exception as exc:
                log.debug("[Telemetry] Error shutting down TracerProvider: %s", exc)
            _trace_provider = None

        if _meter_provider is not None:
            try:
                _meter_provider.shutdown()
            except Exception as exc:
                log.debug("[Telemetry] Error shutting down MeterProvider: %s", exc)
            _meter_provider = None

        if _logger_provider is not None:
            try:
                _logger_provider.shutdown()
            except Exception as exc:
                log.debug("[Telemetry] Error shutting down LoggerProvider: %s", exc)
            _logger_provider = None

        if _otel_log_handler is not None:
            root_logger = logging.getLogger()
            if _otel_log_handler in root_logger.handlers:
                root_logger.removeHandler(_otel_log_handler)
            _otel_log_handler = None

        _initialized = False
