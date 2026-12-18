"""The logging layer's promises (logging-plan.md, §3 and Fase 1).

Each test reads what actually reached stdout, as JSON lines: the property
being protected is what leaves the process, not what a function returns.
"""

import asyncio
import json
import logging
import re
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import core.logging as logmod
from core.logging import LogSchemaError, configureLogging, getLogger
from core.requestContext import RequestContextMiddleware
from domain.services.errorLogService import ErrorLogService

SRC = Path(__file__).resolve().parents[2] / "src"
HEX32 = re.compile(r"[0-9a-f]{32}")


@pytest.fixture(autouse=True)
def _logging(capsys):
    configureLogging("api")
    capsys.readouterr()  # what other fixtures logged while setting up


def _lines(capsys) -> list[dict]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]


@pytest.fixture
def captured(monkeypatch):
    """What tb_14 would store: the fingerprint ErrorLogService computes."""
    rows = []

    def capture(self, exc, *, kind, method, path, statusCode, userId=None):
        rows.append({"kind": kind, "method": method, "path": path,
                     "fingerprint": self.fingerprint(exc, path)})

    monkeypatch.setattr(ErrorLogService, "capture", capture)
    return rows


# ── the catalog ───────────────────────────────────────────────────────────────

def test_a_field_outside_the_allowlist_raises_under_the_test_suite():
    with pytest.raises(LogSchemaError):
        getLogger().info("REQUEST_COMPLETED", route="/users/{userId}", user_id="abc")


def test_a_running_server_drops_the_field_and_names_it(capsys, monkeypatch):
    monkeypatch.setattr(logmod, "STRICT", False)
    getLogger().info("REQUEST_COMPLETED", route="/users/{userId}", status_code=200, user_id="abc")
    [line] = _lines(capsys)
    assert "user_id" not in line and "abc" not in json.dumps(line)
    assert line["dropped_fields"] == ["user_id"]
    assert line["route"] == "/users/{userId}"


def test_a_field_of_the_wrong_type_is_dropped(capsys, monkeypatch):
    monkeypatch.setattr(logmod, "STRICT", False)
    getLogger().info("WS_REFUSED", reason="a reason nobody reviewed")
    [line] = _lines(capsys)
    assert "reason" not in line and line["dropped_fields"] == ["reason"]


def test_an_unknown_event_keeps_nothing_but_its_name(capsys, monkeypatch):
    monkeypatch.setattr(logmod, "STRICT", False)
    getLogger().info("USER_DID_THING", email="jane@example.com")
    [line] = _lines(capsys)
    assert line["event"] == "LOG_SCHEMA_VIOLATION"
    assert line["attempted_event"] == "USER_DID_THING"
    assert "jane" not in json.dumps(line)


def test_an_unknown_event_raises_under_the_test_suite():
    with pytest.raises(LogSchemaError):
        getLogger().info("USER_DID_THING")


@pytest.mark.parametrize("field, value", [
    ("exception_type", "user jane@example.com not found"),
    ("request_id", "jane@example.com"),
    ("fingerprint", "not-a-hash"),
])
def test_a_base_field_holds_its_shape(field, value):
    with pytest.raises(LogSchemaError):
        getLogger().error("JOB_FAILED", **{field: value})


def test_context_bound_outside_the_allowlist_does_not_reach_an_event(capsys):
    from structlog.contextvars import bound_contextvars

    with bound_contextvars(request_id="a" * 32, user_id="abc"):
        getLogger().info("APP_SHUTDOWN")
    [line] = _lines(capsys)
    assert line["request_id"] == "a" * 32
    assert "user_id" not in line


# ── legacy lines (LIB_LOG) ────────────────────────────────────────────────────

@pytest.mark.parametrize("secret", [
    "jane.doe+x@example.com",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.c2lnbmF0dXJl",
    "Bearer abc.def.ghi",
    "3f2a1b2c-1111-2222-3333-444455556666",
    "203.0.113.7",
    "2001:db8::1",
    "q6cLsGAozqcKddbWPLEsFZzrjy03",  # a Firebase uid
    "a3f9c0e1b2d4a6f8c0e1b2d4a6f8c0e1b2d4",  # a long hex token
])
def test_a_legacy_message_is_redacted(capsys, secret):
    logging.getLogger("legacy").warning("something about %s happened", secret)
    [line] = _lines(capsys)
    assert line["event"] == "LIB_LOG" and line["logger"] == "legacy"
    assert secret not in json.dumps(line)
    assert "[redacted]" in line["message"]


def test_a_legacy_message_is_cut_to_300_characters(capsys):
    logging.getLogger("legacy").warning("word " * 200)
    [line] = _lines(capsys)
    assert len(line["message"]) <= 300


def test_an_exception_is_its_type_and_fingerprint_never_its_traceback(capsys):
    try:
        raise ValueError("user jane@example.com not found")
    except ValueError:
        logging.getLogger("legacy").exception("lookup failed")
    out = capsys.readouterr().out
    line = json.loads(out)
    assert line["exception_type"] == "ValueError"
    assert HEX32.match(line["fingerprint"])
    assert "Traceback" not in out and "jane" not in out


# ── requests ──────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def app():
    from main import app as realApp

    @realApp.get("/__logprobe/boom/{itemId}")
    def _boom(itemId: str):
        raise RuntimeError(f"no row for {itemId}")

    yield realApp
    realApp.router.routes = [r for r in realApp.router.routes
                             if not getattr(r, "path", "").startswith("/__logprobe")]


@pytest.fixture
def client(app):
    return TestClient(app, raise_server_exceptions=False, client=("203.0.113.7", 12345))


def test_a_token_in_a_header_or_the_query_reaches_no_line(client, capsys):
    res = client.get(
        "/users/me?token=tok-query-SECRET-1",
        headers={"Authorization": "Bearer tok-header-SECRET-2"},
    )
    assert res.status_code == 401
    out = capsys.readouterr().out
    assert "SECRET" not in out
    assert "REQUEST_COMPLETED" in out


def test_the_request_line_names_the_route_template_never_the_path(client, capsys):
    client.get("/__logprobe/boom/3f2a1b2c-1111-2222-3333-444455556666")
    out = capsys.readouterr().out
    assert "3f2a1b2c" not in out
    assert "/__logprobe/boom/{itemId}" in out


def test_a_500_is_logged_with_its_request_id_and_the_tb14_fingerprint(client, capsys, captured):
    res = client.get("/__logprobe/boom/abc")
    assert res.status_code == 500
    lines = _lines(capsys)
    [fault] = [l for l in lines if l["event"] == "UNHANDLED_EXCEPTION"]

    assert fault["level"] == "error"
    assert fault["route"] == "/__logprobe/boom/{itemId}"
    assert fault["exception_type"] == "RuntimeError"
    assert fault["request_id"] == res.headers["X-Request-ID"]
    assert captured == [{"kind": "unhandled", "method": "GET",
                         "path": "/__logprobe/boom/{itemId}", "fingerprint": fault["fingerprint"]}]
    # The exception's message stays in tb_14.
    assert "no row for" not in json.dumps(lines)


def test_a_500_is_logged_once(client, capsys, captured):
    """Not also by a middleware on its way out, under another fingerprint."""
    client.get("/__logprobe/boom/abc")
    lines = _lines(capsys)
    assert [l["event"] for l in lines if l.get("exception_type") == "RuntimeError"] == ["UNHANDLED_EXCEPTION"]
    assert [l["status_code"] for l in lines if l["event"] == "REQUEST_COMPLETED"] == [500]


def test_every_response_carries_a_request_id(client):
    assert HEX32.fullmatch(client.get("/").headers["X-Request-ID"])


def test_a_well_formed_request_id_from_nginx_is_kept(client):
    sent = "0123456789abcdef0123456789abcdef"
    assert client.get("/", headers={"X-Request-ID": sent}).headers["X-Request-ID"] == sent


@pytest.mark.parametrize("sent", ["abc", "x" * 32, "0123456789ABCDEF0123456789ABCDEF", "a" * 33])
def test_any_other_request_id_is_replaced(client, sent):
    got = client.get("/", headers={"X-Request-ID": sent}).headers["X-Request-ID"]
    assert got != sent and HEX32.fullmatch(got)


def test_health_writes_no_line(client, capsys):
    client.get("/health")
    assert "REQUEST_COMPLETED" not in capsys.readouterr().out


# ── recovery routes (logging-plan.md, §4.1) ───────────────────────────────────

@pytest.fixture
def recovery():
    """The request middleware alone, on the recovery paths and one other."""
    app = FastAPI()
    app.add_middleware(RequestContextMiddleware)
    log = getLogger()

    def chatty():
        logging.getLogger("some.library").info("library line")
        log.warning("SLOW_QUERY", duration_ms=900.0, route="/streaks/checkin", statement_hash="ab12")
        return {"ok": True}

    app.post("/streaks/checkin")(chatty)
    app.post("/friendships")(chatty)

    @app.post("/streaks/end")
    def _limited():
        raise HTTPException(status_code=429)

    @app.post("/streaks/start")
    def _broken():
        raise RuntimeError("boom")

    return TestClient(app, raise_server_exceptions=False)


def test_the_control_route_does_log(recovery, capsys):
    """Without it the zero-line assertions below would pass on a mute logger."""
    recovery.post("/friendships")
    events = [l["event"] for l in _lines(capsys)]
    assert events == ["LIB_LOG", "SLOW_QUERY", "REQUEST_COMPLETED"]


def test_a_check_in_that_succeeds_writes_nothing(recovery, capsys):
    assert recovery.post("/streaks/checkin").status_code == 200
    assert _lines(capsys) == []


def test_a_rate_limited_recovery_request_writes_nothing(recovery, capsys):
    assert recovery.post("/streaks/end").status_code == 429
    assert _lines(capsys) == []


def test_a_recovery_request_that_fails_still_writes_its_error(recovery, capsys):
    assert recovery.post("/streaks/start").status_code == 500
    [line] = _lines(capsys)
    assert line["event"] == "REQUEST_COMPLETED"
    assert line["level"] == "error" and line["status_code"] == 500


# ── websocket ─────────────────────────────────────────────────────────────────

def _server():
    from websocket.socketManager import _Server
    return _Server(async_mode="asgi")


def test_a_handler_that_raises_is_logged_and_filed_in_tb14(capsys, captured):
    srv = _server()

    @srv.on("typing")
    async def _typing(sid, data):
        raise RuntimeError("payload was secret")

    assert asyncio.run(srv._trigger_event("typing", "/", "sid-1", {"chatId": "x"})) is None
    [line] = _lines(capsys)
    assert line["event"] == "WS_HANDLER_ERROR"
    assert line["connection_id"] == "sid-1" and line["socket_event"] == "typing"
    assert captured == [{"kind": "ws", "method": "WS", "path": "typing", "fingerprint": line["fingerprint"]}]


def test_a_refused_connection_is_logged_with_its_reason(capsys):
    from socketio.exceptions import ConnectionRefusedError

    srv = _server()

    @srv.event
    async def connect(sid, environ, auth):
        raise ConnectionRefusedError("invalid_token")

    with pytest.raises(ConnectionRefusedError):
        asyncio.run(srv._trigger_event("connect", "/", "sid-2", {}, None))
    [line] = _lines(capsys)
    assert line["event"] == "WS_REFUSED" and line["reason"] == "invalid_token"


def test_socketio_writes_nothing_below_error_and_has_no_handler_of_its_own(capsys):
    from websocket.socketManager import sio

    for lg in (sio.logger, sio.eio.logger):
        lg.info("packet with a message body")
        assert lg.handlers == []
    assert capsys.readouterr().out == ""


# ── jobs ──────────────────────────────────────────────────────────────────────

def test_a_job_run_is_bracketed_and_its_lines_share_a_run_id(capsys):
    from jobs import runJob

    assert runJob("purge-evidence", lambda: (0, {"deleted": 3})) == 0
    started, completed = _lines(capsys)
    assert started["event"] == "JOB_STARTED" and completed["event"] == "JOB_COMPLETED"
    assert started["job"] == completed["job"] == "purge-evidence"
    assert HEX32.fullmatch(started["job_run_id"]) and started["job_run_id"] == completed["job_run_id"]
    assert completed["deleted"] == 3 and completed["exit_code"] == 0


def test_a_job_that_raises_is_filed_in_tb14(capsys, captured):
    from jobs import runJob

    def body():
        raise RuntimeError("row 3f2a failed")

    assert runJob("purge-errors", body) == 1
    failed = _lines(capsys)[-1]
    assert failed["event"] == "JOB_FAILED" and failed["level"] == "error"
    assert captured == [{"kind": "job", "method": "JOB", "path": "purge-errors", "fingerprint": failed["fingerprint"]}]


# ── wiring ────────────────────────────────────────────────────────────────────

def test_no_process_configures_logging_on_its_own():
    """A process that calls basicConfig writes around every filter here."""
    offenders = [str(p.relative_to(SRC)) for p in SRC.rglob("*.py")
                 if re.search(r"logging\.basicConfig\(", p.read_text())]
    assert offenders == []


def test_uvicorn_keeps_no_logging_config_of_its_own():
    run = (SRC / "run.py").read_text()
    assert "access_log=False" in run and "log_config=None" in run
