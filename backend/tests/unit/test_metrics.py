"""The metrics catalog (core/metrics.py) and the places that feed it.

What matters most here is what may never become a label: an id, an address, a
real path, or any string a client chooses (logging-plan.md, §5.1).
"""
import re
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import redis
from fastapi import FastAPI
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY, generate_latest
from prometheus_client.metrics import MetricWrapperBase
from sqlalchemy import create_engine, text

from core import metrics
from core.logEvents import LOGIN_REFUSALS
from core.requestContext import RECOVERY_ROUTES, RequestContextMiddleware
from exceptions.baseExceptions import NoHarmException

USER_ID = "3f2a91bc-1111-4222-8333-444455556666"


def value(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0


@pytest.fixture
def delta():
    """`delta(name, **labels)`: how much a series grew since its first call."""
    first = {}

    def read(name, **labels):
        key = (name, *sorted(labels.items()))
        now = value(name, **labels)
        return now - first.setdefault(key, now)
    return read


# ── the catalog ─────────────────────────────────────────────────────────────

def test_every_label_is_one_the_plan_allows():
    allowed = {
        "method", "route", "status_code", "outcome", "reason", "limit", "kind", "socket_event",
        "transport", "category", "sqlstate", "component", "exception_type", "version", "service",
        "error_code",
    }
    used = {label for metric in vars(metrics).values() if isinstance(metric, MetricWrapperBase)
            for label in metric._labelnames}
    assert used <= allowed, f"not in logging-plan.md, §5.2: {used - allowed}"


# ── HTTP ────────────────────────────────────────────────────────────────────

@pytest.fixture
def client():
    app = FastAPI()
    app.add_middleware(RequestContextMiddleware)

    @app.get("/users/{userId}")
    def user(userId: str): ...

    @app.get("/health")
    def health(): ...

    @app.post("/streaks/checkin")
    def checkin(): ...

    return TestClient(app)


def test_a_request_is_counted_by_template_and_never_by_path(client, delta):
    ok = dict(method="GET", route="/users/{userId}", status_code="200")
    lost = dict(method="GET", route="unmatched", status_code="404")
    delta("http_requests_total", **ok), delta("http_requests_total", **lost)

    client.get(f"/users/{USER_ID}?token=secret")
    client.get(f"/nowhere/{USER_ID}")

    assert delta("http_requests_total", **ok) == 1
    assert delta("http_requests_total", **lost) == 1
    exposed = generate_latest().decode()
    assert USER_ID not in exposed and "secret" not in exposed
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-", exposed)
    assert value("http_requests_in_flight") == 0


def test_a_method_the_client_invents_is_not_a_series(client):
    client.request("PWNED", "/users/x")
    exposed = generate_latest().decode()
    assert "PWNED" not in exposed
    assert 'method="other"' in exposed


def test_health_is_not_counted(client):
    client.get("/health")
    assert 'route="/health"' not in generate_latest().decode()


def test_a_recovery_route_is_counted_without_a_line(client, delta, capsys):
    from core.logging import configureLogging
    configureLogging("api")
    series = dict(method="POST", route="/streaks/checkin", status_code="200")
    delta("http_requests_total", **series)
    capsys.readouterr()

    client.post("/streaks/checkin")

    assert delta("http_requests_total", **series) == 1
    assert "checkin" not in capsys.readouterr().out


# ── tracing ─────────────────────────────────────────────────────────────────

def test_only_ordinary_requests_are_traced(monkeypatch):
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from core.tracing import telemetryConfig

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:1")
    config = telemetryConfig()
    spans = InMemorySpanExporter()
    # In place of the OTLP exporter, which has nowhere to send to here.
    config["tracer_provider"]._active_span_processor._span_processors = (SimpleSpanProcessor(spans),)

    app = FastAPI(telemetry=config)  # type: ignore[arg-type]
    app.add_middleware(RequestContextMiddleware)

    @app.api_route("/{anything:path}", methods=["GET", "POST", "DELETE"])
    def anything(anything: str):
        if anything == "boom":
            raise ValueError(f"Key (id)=({USER_ID})")

    client = TestClient(app, raise_server_exceptions=False)
    for method, path in RECOVERY_ROUTES:
        client.request(method, path)
    client.get("/health"), client.get("/ws/socket.io/?token=x")
    assert spans.get_finished_spans() == ()

    traceparent = f"00-{'a' * 32}-{'b' * 16}-01"
    assert client.get("/users/me", headers={"traceparent": traceparent}).status_code == 200
    client.get("/boom")
    ordinary, failed = spans.get_finished_spans()  # one span each: no internal ones
    assert format(ordinary.context.trace_id, "032x") != "a" * 32
    assert not failed.events and USER_ID not in str(failed.status.description)


def test_tracing_is_off_without_the_endpoint(monkeypatch):
    from core.tracing import telemetryConfig

    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    # Named one by one: FastAPI turns on whatever is left out.
    assert telemetryConfig() == {"tracing": False, "metrics": False, "logs": False,
                                 "operation_spans": False, "auto_configure": False}


# ── authentication and limits ───────────────────────────────────────────────

def test_a_refused_token_is_counted_by_reason(delta):
    from security.jwtHandler import JwtHandler

    blacklist = MagicMock()
    blacklist.isBlacklisted.return_value = True
    handler = JwtHandler(blacklist)
    for metric in ("invalid", "revoked"):
        delta("auth_token_rejected_total", reason=metric)
    delta("auth_refresh_total", outcome="revoked")

    assert handler.verifyToken("garbage", "access") is None
    assert handler.verifyToken(handler.createAccessToken("u"), "access") is None
    assert handler.verifyToken(handler.createRefreshToken("u"), "refresh") is None

    assert delta("auth_token_rejected_total", reason="invalid") == 1
    assert delta("auth_token_rejected_total", reason="revoked") == 1
    assert delta("auth_refresh_total", outcome="revoked") == 1


def test_sign_in_outcomes(delta):
    from domain.services.authService import _countSignIn

    @_countSignIn
    def signIn(error=None):
        if error:
            raise error
        return {}

    outcomes = ("success", "ACCOUNT_BANNED", "locked_out", "other")
    for o in outcomes:
        delta("auth_logins_total", outcome=o)
    signIn()
    for error in (NoHarmException(statusCode=403, errorCode="ACCOUNT_BANNED"),
                  NoHarmException(statusCode=429, errorCode="TOO_MANY_REQUESTS"),
                  NoHarmException(statusCode=500, errorCode="SOMETHING_NEW")):
        with pytest.raises(NoHarmException):
            signIn(error)
    assert [delta("auth_logins_total", outcome=o) for o in outcomes] == [1, 1, 1, 1]


def test_every_code_auth_service_raises_is_a_declared_reason():
    """A new errorCode there would be counted as "other" and never noticed."""
    import inspect

    from domain.services import authService

    raised = set(re.findall(r'errorCode="([A-Z_]+)"', inspect.getsource(authService)))
    # Not sign-ins: the rate limit has its own outcome; the others are refresh's.
    raised -= {"TOO_MANY_REQUESTS", "ACCOUNT_UNAVAILABLE", "INVALID_CREDENTIALS"}
    assert raised <= LOGIN_REFUSALS


def test_a_blacklist_that_lost_redis_is_counted_and_still_raises(delta):
    from security.tokenBlacklist import TokenBlacklist

    blacklist = TokenBlacklist()
    blacklist._redis = MagicMock()
    blacklist._redis.exists.side_effect = redis.ConnectionError()
    delta("redis_errors_total", component="blacklist")
    with pytest.raises(redis.ConnectionError):
        blacklist.isBlacklisted("jti")
    assert delta("redis_errors_total", component="blacklist") == 1


# ── audit ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name, logged", [
    ("LOGIN_SUCCESS", True), ("BOARD_READ", True),
    ("STREAK_RESET", False), ("BADGE_GRANTED", False), ("CONSENT_WITHDRAWN", False),
    ("DATA_EXPORT", False), ("USER_BLOCKED", False),
])
def test_only_operational_audit_types_leave_a_line(name, logged, mock_db, capsys):
    from core.auditTypes import AuditType
    from core.logging import configureLogging
    from infrastructure.database.models.auditLogsModel import AuditLogsModel
    from infrastructure.database.repositories.auditLogsRepository import AuditLogsRepository

    configureLogging("api")
    AuditLogsRepository(mock_db).create(
        AuditLogsModel(type=AuditType[name], catalyst_id=USER_ID, description=f"by {USER_ID}"))
    out = capsys.readouterr().out
    assert ("AUDIT_RECORDED" in out) is logged
    assert USER_ID not in out


# ── database ────────────────────────────────────────────────────────────────

@pytest.fixture
def engine(tmp_path):
    from core.dbMetrics import MeasuredPool, instrument

    engine = create_engine(f"sqlite:///{tmp_path}/t.db", poolclass=MeasuredPool,
                           pool_size=1, max_overflow=0, pool_timeout=0.05)
    instrument(engine)
    yield engine
    engine.dispose()


def test_a_slow_query_is_logged_without_its_text(engine, delta, capsys):
    from core.logging import configureLogging
    configureLogging("api")
    delta("db_slow_queries_total", route="none")
    with patch("core.dbMetrics._SLOW_SECONDS", 0), engine.connect() as conn:
        conn.execute(text("SELECT :who AS person"), {"who": "ana@example.com"})
    out = capsys.readouterr().out
    assert delta("db_slow_queries_total", route="none") == 1
    assert "SLOW_QUERY" in out and "statement_hash" in out
    assert "SELECT" not in out and "ana@" not in out


def test_the_pool_does_not_log_its_connections(engine, capsys):
    """Each line carries the DSN: user, host and database."""
    from core.logging import configureLogging
    configureLogging("api", level=10)
    with engine.connect():
        pass
    assert "onnection" not in capsys.readouterr().out


def test_a_refused_statement_is_counted_by_sqlstate(engine, delta, capsys):
    from core.dbMetrics import _failed
    from core.logging import configureLogging
    configureLogging("api")
    delta("db_errors_total", sqlstate="none"), delta("db_errors_total", sqlstate="23505")

    with engine.connect() as conn, pytest.raises(Exception):
        conn.execute(text("SELECT * FROM missing_table"))
    duplicate = Exception("Key (email)=(ana@example.com) already exists")
    duplicate.pgcode = "23505"  # type: ignore[attr-defined]
    _failed(SimpleNamespace(original_exception=duplicate))

    out = capsys.readouterr().out
    assert delta("db_errors_total", sqlstate="none") == 1
    assert delta("db_errors_total", sqlstate="23505") == 1
    assert "missing_table" not in out and "ana@" not in out


def test_an_exhausted_pool_is_counted(engine, delta):
    from sqlalchemy.exc import TimeoutError as PoolTimeout

    delta("db_pool_timeouts_total")
    with engine.connect():
        assert value("db_pool_checked_out") == 1
        with pytest.raises(PoolTimeout):
            engine.connect()
    assert delta("db_pool_timeouts_total") == 1


# ── messages, push, sockets ─────────────────────────────────────────────────

def test_a_refused_message_is_counted_by_reason(mock_db, delta):
    from domain.services.messageService import MAX_MESSAGE_LENGTH, MessageService

    service = MessageService(mock_db)
    service.chatRepository = MagicMock()
    service.chatRepository.findById.side_effect = NoHarmException(statusCode=404, message="Chat not found")
    delta("messages_rejected_total", reason="MESSAGE_TOO_LONG")
    delta("messages_rejected_total", reason="NOT_FOUND")
    for content in ("x" * (MAX_MESSAGE_LENGTH + 1), "hi"):
        with pytest.raises(NoHarmException):
            service.sendMessage("c", "u", content)  # type: ignore[arg-type]
    assert delta("messages_rejected_total", reason="MESSAGE_TOO_LONG") == 1
    assert delta("messages_rejected_total", reason="NOT_FOUND") == 1


def test_push_outcomes_and_dead_tokens(delta):
    from firebase_admin import messaging

    from infrastructure.external import fcmService

    outcomes = ("sent", "failed", "no_device")
    for o in outcomes:
        delta("push_sends_total", category="friends", outcome=o)
    delta("push_invalid_tokens_total")
    response = SimpleNamespace(success_count=1, failure_count=1, responses=[
        SimpleNamespace(exception=None), SimpleNamespace(exception=messaging.UnregisteredError("gone"))])
    with patch.object(fcmService, "getFirebaseApp"), \
         patch.object(messaging, "send_each_for_multicast", return_value=response):
        fcmService.sendPush(["a", "b"], "t", "b", "friends")
        fcmService.sendPush([], "t", "b", "friends")
    assert [delta("push_sends_total", category="friends", outcome=o) for o in outcomes] == [1, 1, 1]
    assert delta("push_invalid_tokens_total") == 1


def test_a_refusal_by_the_service_is_not_its_failure(delta):
    from infrastructure.external.externalCall import externalCall

    delta("external_call_failures_total", service="fcm", error_code="KeyError")
    for error in (ValueError, KeyError):
        with pytest.raises(error), externalCall("fcm", refusals=(ValueError,)):
            raise error()
    assert delta("external_call_failures_total", service="fcm", error_code="KeyError") == 1
    assert value("external_call_failures_total", service="fcm", error_code="ValueError") == 0


def test_the_disconnect_reasons_are_the_librarys():
    from websocket.socketManager import sio

    ours = metrics.DISCONNECT_REASONS - {"session_replaced"}
    theirs = {v.replace(" ", "_") for k, v in vars(sio.reason).items() if k.isupper()}
    assert ours == theirs


# ── jobs ────────────────────────────────────────────────────────────────────

def test_a_job_pushes_only_a_success_and_survives_a_dead_gateway(monkeypatch):
    from jobs import runJob

    monkeypatch.setenv("PUSHGATEWAY_URL", "127.0.0.1:1")
    started = time.perf_counter()
    assert runJob("t", lambda: (0, {})) == 0
    assert time.perf_counter() - started < 5
    with patch("prometheus_client.push_to_gateway") as push:
        assert runJob("t", lambda: (1, {})) == 1
        push.assert_not_called()
        runJob("t", lambda: (0, {}))
        push.assert_called_once()
