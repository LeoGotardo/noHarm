"""The catalog of metrics: everything `/metrics` may expose.

The counterpart of `core/logEvents.py`. A metric's label names are its
allowlist, and every label holds a value from a set the code closes: a route
template, a status, a name declared here. Never a user id (or a hash of one),
an IP, a request, connection, chat or post id, a token or a real path
(logging-plan.md, §5.1). tests/unit/test_metrics.py holds this file to that.

Adding one means editing this file, and it has to answer a question someone
would ask: usage per feature is analytics, which the privacy policy rules out.

`/metrics` is served by `serve()` on a port of its own, only when METRICS_PORT
is set, and never as a route of the app: nginx forwards the whole of `/api/`.
"""

import logging
import os

from prometheus_client import Counter, Gauge, Histogram, disable_created_metrics, start_http_server

from core.logEvents import LOGIN_REFUSALS, RATE_LIMITS, SOCKET_EVENTS, WS_REFUSALS

logger = logging.getLogger(__name__)

disable_created_metrics()

_LATENCY = (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5)


def known(value, allowed, fallback: str = "other") -> str:
    """`value` when it belongs to the closed set, else `fallback`.

    For every label whose value reaches us from outside: a method or a code
    nobody declared would otherwise mint a series of its own.
    """
    return value if value in allowed else fallback


def _counter(name, doc, label=None, values=()):
    """A counter whose closed set starts at 0.

    A series born at 1 shows no increase, so the first failure of its kind
    would be invisible to `increase()` and to the alerts built on it.
    """
    metric = Counter(name, doc, [label] if label else [])
    for value in values:
        metric.labels(value)
    return metric


# ── HTTP: core/requestContext.py ────────────────────────────────────────────
METHODS = frozenset({"GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS", "PATCH"})

httpRequests = Counter("http_requests_total", "Requests answered.", ["method", "route", "status_code"])
httpDuration = Histogram(
    "http_request_duration_seconds", "Time to answer.", ["method", "route"], buckets=_LATENCY)
httpInFlight = Gauge("http_requests_in_flight", "Requests being answered now.")

# ── Authentication and security ─────────────────────────────────────────────
logins = _counter("auth_logins_total", "Sign-ins, registrations and restores.", "outcome",
                  ("success", "locked_out", "other", *sorted(LOGIN_REFUSALS)))
refreshes = _counter("auth_refresh_total", "Token refreshes.", "outcome",
                     ("success", "invalid", "revoked", "unavailable"))
tokensRejected = _counter("auth_token_rejected_total", "Access tokens refused.", "reason",
                          ("expired", "invalid", "revoked"))
rateLimitExceeded = _counter("rate_limit_exceeded_total", "Refusals by a rate limit.", "limit",
                             sorted(RATE_LIMITS))
suspiciousFlags = _counter("suspicious_flags_total", "Refused requests by kind (no address).", "kind",
                           ("notfound", "auth", "server", "client"))

# ── WebSocket: websocket/socketManager.py ───────────────────────────────────
DISCONNECT_REASONS = frozenset({
    "client_disconnect", "server_disconnect", "ping_timeout", "transport_close",
    "transport_error", "session_replaced",
})

wsActive = Gauge("ws_connections_active", "Sockets open now.")
wsConnects = _counter("ws_connects_total", "Handshakes.", "outcome", ("accepted", *sorted(WS_REFUSALS)))
wsDisconnects = _counter("ws_disconnects_total", "Sockets closed.", "reason",
                         (*sorted(DISCONNECT_REASONS), "other"))
wsConnectionDuration = Histogram(
    "ws_connection_duration_seconds", "How long a socket stayed open.", buckets=(10, 60, 300, 1800, 7200))
wsEvents = _counter("ws_events_total", "Events received.", "socket_event", sorted(SOCKET_EVENTS))
wsEventDuration = Histogram(
    "ws_event_duration_seconds", "Time to handle an event.", ["socket_event"], buckets=_LATENCY)
wsHandlerErrors = _counter("ws_handler_errors_total", "Handlers that raised.", "socket_event",
                           sorted(SOCKET_EVENTS))
wsEmitFailures = Counter("ws_emit_failures_total", "Emits that failed or had no loop to run on.")

# ── Messages and push: aggregates, never a measure per message (§3.6) ───────
MESSAGE_REFUSALS = frozenset({
    "MESSAGE_TOO_LONG", "EMPTY_MESSAGE", "CHAT_CLOSED", "FORBIDDEN", "NOT_FOUND",
    "INVALID_DATA", "OFFICIAL_CHAT_READONLY", "RATE_LIMITED",
})

messagesSent = _counter("messages_sent_total", "Messages stored.", "transport", ("rest", "socket"))
messagesRejected = _counter("messages_rejected_total", "Messages refused.", "reason",
                            (*sorted(MESSAGE_REFUSALS), "other"))
messageLength = Histogram(
    "message_length_chars", "Length of the messages stored, as the limit counts it.",
    buckets=(100, 500, 1000, 2000))
messageDuration = Histogram(
    "message_send_duration_seconds", "Time to store and fan out.", ["transport"], buckets=_LATENCY)

# One per device, or one `no_device` for a user with none registered.
pushSends = Counter("push_sends_total", "Pushes.", ["category", "outcome"])
for _category in ("messages", "friends", "community", "badges"):
    for _outcome in ("sent", "failed", "no_device"):
        pushSends.labels(_category, _outcome)
pushInvalidTokens = Counter("push_invalid_tokens_total", "Pushes refused because the token is dead.")

# ── Database: core/dbMetrics.py ─────────────────────────────────────────────
dbQueryDuration = Histogram(
    "db_query_duration_seconds", "Time per statement.", buckets=(0.001, 0.005, 0.02, 0.1, 0.5, 2))
dbSlowQueries = Counter("db_slow_queries_total", "Statements over 500 ms.", ["route"])
dbErrors = Counter("db_errors_total", "Statements the database refused.", ["sqlstate"])
dbPoolCheckedOut = Gauge("db_pool_checked_out", "Pooled connections in use.")
dbPoolSize = Gauge("db_pool_size", "Connections the pool keeps.")
dbPoolOverflow = Gauge("db_pool_overflow", "Connections open past the pool's size.")
dbPoolTimeouts = Counter("db_pool_timeouts_total", "Requests that gave up waiting for a connection.")

# ── Redis, errors, external services ────────────────────────────────────────
redisErrors = _counter("redis_errors_total", "Redis calls that failed.", "component", (
    "ip_limit", "login_limit", "quota", "presence", "blacklist", "suspicious", "cache"))
errors = Counter("errors_total", "Faults filed in tb_14.", ["kind", "exception_type"])
rateLimiterDegraded = Gauge("rate_limiter_degraded", "1 while the per-route limits count in memory.")
appInfo = Gauge("app_info", "Always 1; the version is the label.", ["version"])
externalDuration = Histogram(
    "external_call_duration_seconds", "Time per call.", ["service"], buckets=_LATENCY)
externalFailures = Counter("external_call_failures_total", "Calls that failed.", ["service", "error_code"])


def serve(version: str) -> None:
    """Open `/metrics` on METRICS_PORT; without the variable, nothing listens."""
    appInfo.labels(version).set(1)
    port = os.environ.get("METRICS_PORT")
    if not port:
        return
    try:
        start_http_server(int(port))
    except OSError:
        # A port still held by the process being reloaded must not stop the API.
        logger.warning("metrics port unavailable", exc_info=True)
