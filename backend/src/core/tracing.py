"""Traces of the HTTP routes, only when OTEL_EXPORTER_OTLP_ENDPOINT is set.

FastAPI traces itself, and does so **by default** as soon as a tracer provider
exists: every request, the recovery routes included. So its telemetry is
always configured here, never left to the defaults, and its own logs (which
carry exception messages and stack traces) and metrics stay off.

Nothing else is instrumented. SQLAlchemy, Redis and outgoing HTTP spans carry
SQL, keys and URLs, and so ids (logging-plan.md, §6). What a request span holds
that must not be kept (path, query, client, user agent) is removed by Alloy on
the way to Tempo (docker/observability/alloy/config.alloy).
"""

import os

from core.requestContext import isRecovery, isUnrecorded


def _untraced(scope) -> bool:
    return scope["type"] != "http" or isUnrecorded(scope["path"]) or isRecovery(scope)


def telemetryConfig() -> dict:
    """The `telemetry` argument of `FastAPI()`."""
    config = {"tracing": False, "metrics": False, "logs": False, "operation_spans": False,
              "auto_configure": False}
    if not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return config

    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
    from opentelemetry.context import Context
    from opentelemetry.propagate import set_global_textmap
    from opentelemetry.propagators.composite import CompositePropagator
    from opentelemetry.sdk.resources import SERVICE_NAME, Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    class NoPropagation(CompositePropagator):
        """Ignore an incoming `traceparent`: like the request id, a trace id in
        our logs is always one we made. An empty CompositePropagator alone
        extracts None, which FastAPI cannot use as a context."""

        def extract(self, carrier, context=None, *args, **kwargs):
            return context if context is not None else Context()

    provider = TracerProvider(resource=Resource({SERVICE_NAME: "api"}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    set_global_textmap(NoPropagation([]))
    return {**config, "tracing": True, "tracer_provider": provider, "exclude": _untraced}
