"""One logging pipeline for the API and the jobs, with privacy built in.

Every line is JSON on stdout. There are two ways in:

- **Catalog events** (`log.info("REQUEST_COMPLETED", route=..., ...)`): the
  event must exist in `core.logEvents.EVENTS`, and a field it does not declare,
  or of the wrong type, is dropped and named in `dropped_fields`. Under the test
  suite (`STRICT`, set by tests/conftest.py) either one raises instead, at the call
  site, so the test of whoever added it breaks.
- **Everything else** — the existing `logging.getLogger(...)` calls and every
  third-party library — becomes `LIB_LOG`: logger name and message only, the
  message redacted and cut to 300 characters.

A traceback is never rendered: an exception becomes `exception_type` plus the
`fingerprint` that names its row in tb_14, where the traceback is kept,
encrypted. See logging-plan.md, §3, for the rules this enforces.
"""

from __future__ import annotations

import hashlib
import logging
import re
import sys
import traceback as tb
from contextvars import ContextVar
from datetime import datetime, timezone

import structlog
from structlog.stdlib import ProcessorFormatter

from core.logEvents import EVENTS


# ── Context the pipeline reads ──────────────────────────────────────────────

# Set while a request to a recovery-data route is in flight: only lines at
# `error` or above leave the process then (logging-plan.md, §4.1).
inRecovery: ContextVar[bool] = ContextVar("inRecovery", default=False)


def fingerprint(exc: BaseException, path: str) -> str:
    """What makes two failures the same failure.

    The exception type, the path it is filed under, and the bottom few frames
    by file and line. Deliberately not the message: "User 3f2a not found" and
    "User 91bc not found" are one bug, and keying on the text would file them
    as two — and would put a user id in a column that is meant to be safe to
    read. `ErrorLogService.fingerprint` is this function.
    """
    # The last frames are where it broke; everything above is how the request
    # got there, which differs between two hits of the same bug.
    frames = tb.extract_tb(exc.__traceback__)[-3:]
    where = "|".join(f"{f.filename}:{f.lineno}" for f in frames)
    seed = f"{type(exc).__name__}|{path}|{where}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


# ── Catalog enforcement (structlog events only) ─────────────────────────────

class LogSchemaError(ValueError):
    """A log call outside the catalog, raised only when STRICT is on."""


# Only tests/conftest.py turns this on. A running server drops the field and
# carries on: a log line must never fail a request (logging-plan.md, §3.3).
STRICT = False


# Fields any event may carry: the context the pipeline binds, and what it
# derives from an exception.
_BASE_FIELDS = frozenset({
    "event", "request_id", "connection_id", "job_run_id", "trace_id",
    "exc_info", "exception_type", "fingerprint",
})


# The base fields skip the per-event spec, so they are held to a shape instead:
# `request_id=str(exc)` would otherwise reach the output untouched.
_HEX32 = re.compile(r"[0-9a-f]{32}")
_BASE_SHAPES = {
    "request_id": _HEX32,
    "job_run_id": _HEX32,
    "trace_id": _HEX32,
    "fingerprint": re.compile(r"[0-9a-f]{64}"),
    "exception_type": re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,127}"),
    "connection_id": re.compile(r"[A-Za-z0-9_-]{1,64}"),
}


def _violation(message: str) -> None:
    if STRICT:
        raise LogSchemaError(message)


def _fits(value, kind) -> bool:
    if isinstance(kind, frozenset):
        return value in kind
    if kind is float:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if kind is int:
        return isinstance(value, int) and not isinstance(value, bool)
    return isinstance(value, kind)


def _enforceCatalog(_logger, _method, ed):
    name = ed.get("event")
    spec = EVENTS.get(name)
    if spec is None:
        _violation(f"log event {name!r} is not in core/logEvents.py")
        # Nothing else of the line survives: none of it was ever reviewed.
        return {"event": "LOG_SCHEMA_VIOLATION", "attempted_event": str(name)[:64]}

    dropped = []
    for key in list(ed):
        value = ed[key]
        if key in _BASE_FIELDS:
            shape = _BASE_SHAPES.get(key)
            if shape is None or value is None or (isinstance(value, str) and shape.fullmatch(value)):
                continue
            kind = None
        else:
            kind = spec.get(key)
        if kind is None or not _fits(value, kind):
            dropped.append(key)
            del ed[key]
    if dropped:
        _violation(f"{name}: {sorted(dropped)} are not declared for it in core/logEvents.py, or have the wrong type")
        ed["dropped_fields"] = sorted(dropped)
    return ed


# ── Redaction (LIB_LOG only) ────────────────────────────────────────────────

# Order matters: the specific shapes go before the generic long-token one.
_REDACT = [re.compile(p) for p in (
    r"(?i)\bbearer\s+\S+",
    r"eyJ[\w-]+\.[\w-]+\.[\w-]*",                                    # JWT
    r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+",                                 # e-mail
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b",
    r"[A-Za-z0-9+/_=-]{32,}",                                        # hex / base64 / tokens
    # Firebase UIDs, the account ids here: 28 letters and digits, too short for
    # the rule above. Both a letter and a digit, so a long word survives.
    r"\b(?=[A-Za-z0-9]*\d)(?=[A-Za-z0-9]*[A-Za-z])[A-Za-z0-9]{20,}\b",
    r"\b\d{1,3}(?:\.\d{1,3}){3}\b",                                  # IPv4
    r"(?<![\w:])(?:[0-9a-fA-F]{0,4}:){2,7}[0-9a-fA-F]{0,4}(?![\w:])",  # IPv6
)]


def redact(text: str) -> str:
    for pattern in _REDACT:
        text = pattern.sub("[redacted]", text)
    return text


# ── The output chain (every record) ─────────────────────────────────────────

_static: dict[str, str] = {}
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


_CONTEXT = ("request_id", "connection_id", "job_run_id")


def _context(_logger, _method, ed):
    # Not merge_contextvars: anything else bound to the context would reach a
    # catalog event's output after the allowlist was checked.
    bound = structlog.contextvars.get_contextvars()
    for key in _CONTEXT:
        if key in bound:
            ed.setdefault(key, bound[key])
    return ed


def _libLog(_logger, _method, ed):
    if ed.get("_from_structlog"):
        return ed
    record: logging.LogRecord = ed["_record"]
    out = {
        "event": "LIB_LOG",
        "logger": record.name,
        "message": redact(str(ed.get("event", "")))[:300],
        "_record": record,
        "_from_structlog": False,
    }
    # The bound context (request_id…) and the exception survive; nothing else
    # a library put on the record does.
    for key in ("exc_info", *(_BASE_FIELDS - {"event"})):
        if key in ed:
            out[key] = ed[key]
    return out


def _base(_logger, _method, ed):
    ed["level"] = ed["_record"].levelname.lower()
    ed["timestamp"] = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    for key, value in _static.items():
        ed.setdefault(key, value)
    try:
        from opentelemetry import trace  # an SDK only exists under the observability overlay
        context = trace.get_current_span().get_span_context()
        if context.is_valid:
            ed.setdefault("trace_id", format(context.trace_id, "032x"))
    except Exception:
        pass
    return ed


def _exceptions(_logger, _method, ed):
    excInfo = ed.pop("exc_info", None)
    ed.pop("stack_info", None)
    if excInfo is True:
        excInfo = sys.exc_info()
    exc = excInfo if isinstance(excInfo, BaseException) else (
        excInfo[1] if isinstance(excInfo, tuple) and len(excInfo) == 3 else None
    )
    if exc is not None:
        ed.setdefault("exception_type", type(exc).__name__)
        # A line that must match a tb_14 row (UNHANDLED_EXCEPTION, WS_HANDLER_ERROR,
        # JOB_FAILED) passes the fingerprint recordFault returned; this one is
        # only for grouping lines.
        ed.setdefault("fingerprint", fingerprint(exc, ""))
    return ed


def _limits(_logger, _method, ed):
    for key, value in ed.items():
        if isinstance(value, str) and not key.startswith("_"):
            value = _CONTROL.sub(" ", value)
            ed[key] = value if key == "message" else value[:200]
    return ed


_FIRST = ("timestamp", "level", "event", "service", "environment")


def _ordered(_logger, _method, ed):
    return {**{k: ed[k] for k in _FIRST if k in ed}, **ed}


class _Stdout(logging.StreamHandler):
    """Writes to whatever sys.stdout is at the time, so pytest's capture sees it."""

    @property
    def stream(self):
        return sys.stdout

    @stream.setter
    def stream(self, _value):
        pass


class _RecoveryFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno >= logging.ERROR or not inRecovery.get()


# Catalog events are validated where they are raised, so STRICT can fail
# the caller: an exception inside a handler's formatter is swallowed by
# `logging`. Configured at import, so a module that logs an event is checked
# even when nothing called configureLogging (a unit test).
structlog.configure(
    processors=[_enforceCatalog, ProcessorFormatter.wrap_for_formatter],
    logger_factory=structlog.stdlib.LoggerFactory(),
    wrapper_class=structlog.stdlib.BoundLogger,
    cache_logger_on_first_use=False,
)


def getLogger():
    """The logger for catalog events."""
    return structlog.get_logger()


def configureLogging(service: str, job: str | None = None, level: int = logging.INFO) -> None:
    """Route every record in the process through the chain above.

    Replaces `logging.basicConfig` in `main.py` and in every job; a process
    that skips it writes without any filter.
    """
    from core.config import config

    _static.clear()
    _static.update(service=service, environment=config.EXEC_MODE)
    if job:
        _static["job"] = job

    handler = _Stdout()
    handler.setFormatter(ProcessorFormatter(processors=[
        _context,
        _libLog,
        _base,
        _exceptions,
        _limits,
        ProcessorFormatter.remove_processors_meta,
        _ordered,
        structlog.processors.JSONRenderer(),
    ]))
    handler.addFilter(_RecoveryFilter())
    handler._noharm = True  # type: ignore[attr-defined]

    root = logging.getLogger()
    for existing in root.handlers[:]:
        # Ours from a previous call, and basicConfig's. Anything else (pytest's
        # capture handlers) is not this process's output and stays.
        if getattr(existing, "_noharm", False) or type(existing) is logging.StreamHandler:
            root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level)

    # One handler, on the root: engineio and socketio give their own loggers a
    # raw StreamHandler when built with logger=False, which would print their
    # errors — tracebacks included — around this chain. Their level is set too,
    # so a server built after this call does not add one again.
    for name in ("engineio.server", "socketio.server", "socketio.client"):
        lg = logging.getLogger(name)
        lg.handlers.clear()
        lg.propagate = True
        lg.setLevel(logging.ERROR)

    # uvicorn's own config is off in run.py (log_config=None), but a process
    # launched by the uvicorn CLI configures these before the app is imported:
    # access lines carry the client IP and the real path, and "Exception in
    # ASGI application" a traceback.
    for name in ("uvicorn", "uvicorn.error"):
        lg = logging.getLogger(name)
        lg.handlers.clear()
        lg.propagate = True
    logging.getLogger("uvicorn.access").disabled = True

    # httpx logs every request it makes, URL and query string included.
    for name in ("sqlalchemy.engine", "firebase_admin", "urllib3", "httpx", "httpcore", "opentelemetry"):
        logging.getLogger(name).setLevel(logging.WARNING)
