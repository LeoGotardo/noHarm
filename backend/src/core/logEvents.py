"""The catalog of log events: the allowlist of what the API and the jobs may write.

Every structured log line names one of these events, and may carry only the
fields declared for it, of the declared type, on top of the base fields that
`core.logging` adds itself. A field outside its event's entry is dropped (and,
under the test suite, raises), so adding one means editing this file — and that
edit is the review the logging policy asks for (logging-plan.md, §3.1).

A type is `int`, `float`, `bool`, `str` (cut to 200 characters on output) or a
frozenset of the only strings the field may hold.

Never declare a field that identifies a person or carries content: no user id
(or a hash of one), username, e-mail, IP, real path, token, message text or
per-item metadata (logging-plan.md, §3.2).
"""

SOCKET_EVENTS = frozenset({
    "join_chat", "leave_chat", "send_message", "mark_read", "typing", "get_online_status",
})

# Shared with the labels in core/metrics.py: a line and its counter name the
# same thing by the same word.
WS_REFUSALS = frozenset({"missing_token", "invalid_token", "account_unavailable", "other"})

# The errorCodes authService answers a sign-in, a registration or a restore with.
LOGIN_REFUSALS = frozenset({
    "INVALID_TOKEN", "AUTH_UNAVAILABLE", "ACCOUNT_NOT_FOUND", "ACCOUNT_BANNED", "ACCOUNT_SUSPENDED",
    "ACCOUNT_BLOCKED", "ACCOUNT_DELETED", "ACCOUNT_NOT_DELETED", "ACCOUNT_PENDING_DELETION", "UNDERAGE",
    "INVALID_BIRTH_DATE", "CONSENT_REQUIRED", "EMAIL_REQUIRED", "INVALID_USERNAME", "CONFLICT",
})

# `route` is slowapi's per-route limit, `socket` the one on socket events.
RATE_LIMITS = frozenset({"ip", "route", "login", "report", "post", "comment", "socket"})

_FAULT = {"exception_type": str, "fingerprint": str}

EVENTS: dict[str, dict[str, object]] = {
    # ── Application and HTTP (§4.1) ─────────────────────────────────────────
    "APP_STARTED": {"version": str},
    "APP_SHUTDOWN": {},
    # `route` is always the route template or "unmatched", never the path.
    "REQUEST_COMPLETED": {"method": str, "route": str, "status_code": int, "duration_ms": float},
    "UNHANDLED_EXCEPTION": {"method": str, "route": str, "status_code": int, **_FAULT},

    # ── Authentication and security (§4.2) ──────────────────────────────────
    "AUDIT_RECORDED": {"audit_type": int, "outcome": frozenset({"recorded", "failed"})},
    "LOGIN_REFUSED": {"reason": LOGIN_REFUSALS | {"other"}},
    "RATE_LIMIT_EXCEEDED": {"route": str, "limit": RATE_LIMITS},

    # ── Database (§4.3) ─────────────────────────────────────────────────────
    "DB_ERROR": {"sqlstate": str, "exception_type": str},
    "DB_POOL_EXHAUSTED": {"pool_size": int, "checked_out": int},
    "SLOW_QUERY": {"duration_ms": float, "route": str, "statement_hash": str},

    # ── WebSocket (§4.4); connection_id is a base field ─────────────────────
    "WS_CONNECTED": {},
    "WS_REFUSED": {"reason": WS_REFUSALS},
    "WS_DISCONNECTED": {"duration_s": float},
    "WS_SESSION_REPLACED": {},
    "WS_HANDLER_ERROR": {"socket_event": SOCKET_EVENTS, **_FAULT},

    # ── External services (§4.5) ────────────────────────────────────────────
    "EXTERNAL_CALL_FAILED": {
        "service": frozenset({"firebase_auth", "fcm"}), "error_code": str, "duration_ms": float,
    },
    "EXTERNAL_TIMEOUT": {"service": frozenset({"firebase_auth", "fcm"}), "duration_ms": float},

    # ── Jobs (§4.6); job and job_run_id are base fields ─────────────────────
    "JOB_STARTED": {},
    # The counts each job reports. Numbers only: never an id.
    "JOB_COMPLETED": {
        "exit_code": int, "duration_ms": float, "dry_run": bool,
        "purged": int, "failed": int, "deleted": int, "posts": int, "comments": int,
        "rewritten": int, "already": int, "undecryptable": int,
        "stored": int, "duplicates": int, "failures": int, "unparsed": int,
    },
    "JOB_FAILED": {**_FAULT},

    # ── The logging layer's own ─────────────────────────────────────────────
    "LOG_SCHEMA_VIOLATION": {"attempted_event": str},
}
