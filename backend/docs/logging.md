# Logging

Every line the API and the jobs write is one JSON object on stdout, and passes
through one filter, `src/core/logging.py`, before it gets there. This page is
how that filter works, what it lets through, and how to follow a failure from
a response to its traceback.

> Built on the `feat/logging` branch for a local test of the observability
> tools (`logging-plan.md` at the repository root). It is not deployed.

## A line

```json
{"timestamp": "2026-12-18T17:10:00.647Z", "level": "error", "event": "UNHANDLED_EXCEPTION",
 "service": "api", "environment": "dev", "method": "GET", "route": "/users/me",
 "status_code": 500, "exception_type": "ConnectionError",
 "fingerprint": "7d269a22…", "request_id": "64b979f0e4ca4acebf7bb45416c4797a"}
```

Fields every line may carry, besides the event's own:

| Field | Set by | Links |
| --- | --- | --- |
| `request_id` | `core/requestContext.py`: nginx's `X-Request-ID` when it is 32 lowercase hex, else a new `uuid4().hex`. Returned in the response's `X-Request-ID` | a response, its log lines, its nginx line |
| `connection_id` | the Socket.IO `sid`, bound for every event (`websocket/socketManager.py`) | the lines of one websocket |
| `job`, `job_run_id` | `jobs.runJob` | the lines of one job run |
| `trace_id` | the active OpenTelemetry span, when the SDK is installed (Fase 4) | the trace in Tempo |
| `exception_type`, `fingerprint` | any line logged with an exception | the fault's row in `tb_14` |

## Two ways in

**A catalog event** — `getLogger().info("REQUEST_COMPLETED", route=..., ...)`
with `from core.logging import getLogger`. The event must be a key of `EVENTS`
in `src/core/logEvents.py`, and every field must be declared for it, with its
type. That file is the allowlist: adding a field is an edit to it, and that
edit is the review.

- A running server drops a field it does not know (or of the wrong type) and
  names it in `dropped_fields`; an unknown event becomes `LOG_SCHEMA_VIOLATION`
  with nothing but the attempted name. A log call never fails a request.
- The test suite raises instead (`core.logging.STRICT`, turned on in
  `tests/conftest.py`), so the test that exercises the new call fails.

**Anything else** — the `logging.getLogger(...)` calls that predate this, and
every library — becomes `LIB_LOG` with `logger` and `message`. The message is
redacted (e-mails, JWTs, `Bearer …`, UUIDs, Firebase uids, IPs, any run of 32+
token characters) and cut to 300 characters. Redaction is a second line of
defence for old code, not a licence: never put an id in a message.

## What never reaches a line

The rules are in `logging-plan.md` §3.2. The ones the code enforces:

- **No traceback, no exception message.** An exception becomes `exception_type`
  and `fingerprint`; the message and traceback are in `tb_14`, encrypted. A
  message can carry a statement's parameters.
- **No path.** Requests are logged by route template (`/users/{userId}`), or
  `unmatched`. The fault in `tb_14` is filed under the template too, so the
  fingerprint — a hash of type, route and the last three frames — identifies a
  bug, never a person.
- **No context outside the allowlist.** Only `request_id`, `connection_id` and
  `job_run_id` are copied from the bound context; anything else bound there
  stays there.
- **No access log, no Socket.IO packets, no HTTP client lines.** uvicorn runs
  with `access_log=False, log_config=None` (`run.py`), and `configureLogging`
  routes `uvicorn`, `engineio` and `socketio` into the chain at `ERROR`, with
  `httpx`, `urllib3`, `sqlalchemy.engine` and `firebase_admin` at `WARNING`.
- **Recovery routes are silent unless they fail.** While `POST /streaks/start`,
  `/streaks/end`, `/streaks/checkin`, `POST /users/me/consents` or
  `DELETE /users/me/consents/health` is in flight, only `error` and above is
  written — a line per check-in, even without an id, is a record of someone's
  recovery that would outlive the consent withdrawal that deletes the streaks.
- `/health` and `/ws/` write no request line.

## Where each process is configured

`configureLogging(service, job=None, level=INFO)` installs the only handler, on
the root logger:

- `src/main.py` calls it before importing the modules that log while loading.
- Every job's `main()` goes through `jobs.runJob(name, body)`, which configures
  logging, binds `job_run_id`, and writes `JOB_STARTED`, then `JOB_COMPLETED`
  (exit code, duration, the counts `body` returns) or `JOB_FAILED`.

A process that calls `logging.basicConfig` itself writes around every rule
above; `tests/unit/test_logging_privacy.py` fails if one does.

## Following a failure

1. The client got a 500. Its response has `X-Request-ID`.
2. Find the lines with that `request_id`: `REQUEST_COMPLETED` (status 500) and
   `UNHANDLED_EXCEPTION`, with the route and the `fingerprint`.
3. The admin board's Errors tab (or `tb_14`) has one row per fingerprint, with
   the decrypted message and traceback and a count.

A websocket handler that raises is the same, with `WS_HANDLER_ERROR`
(`socket_event`, `connection_id`) and a `tb_14` row of kind `ws` filed under
the event name; a job that raises is `JOB_FAILED` and kind `job`.

## Events

The catalog, its fields and their types are `src/core/logEvents.py`; this is
where each one is written today.

| Event | Written by |
| --- | --- |
| `APP_STARTED`, `APP_SHUTDOWN` | `main.py` startup / shutdown |
| `REQUEST_COMPLETED` | `core/requestContext.py`, one per request; `error` for 5xx |
| `UNHANDLED_EXCEPTION` | `main.py`'s 5xx handlers (`_fault`) |
| `WS_CONNECTED`, `WS_DISCONNECTED`, `WS_SESSION_REPLACED` | `websocket/socketManager.py` |
| `WS_REFUSED`, `WS_HANDLER_ERROR` | `socketManager._Server._trigger_event` |
| `EXTERNAL_CALL_FAILED` | `infrastructure/external/fcmService.py` (`service="fcm"`) |
| `JOB_STARTED`, `JOB_COMPLETED`, `JOB_FAILED` | `jobs.runJob` |
| `LOG_SCHEMA_VIOLATION` | the filter itself |
| `AUDIT_RECORDED`, `LOGIN_REFUSED`, `RATE_LIMIT_EXCEEDED`, `FIREBASE_AUTH_ERROR`, `DB_ERROR`, `DB_POOL_EXHAUSTED`, `SLOW_QUERY`, `EXTERNAL_TIMEOUT` | declared, not written yet (later phases of the plan) |
