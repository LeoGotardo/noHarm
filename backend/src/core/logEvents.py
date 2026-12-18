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

_SOCKET_EVENTS = frozenset({
    "join_chat", "leave_chat", "send_message", "mark_read", "typing", "get_online_status",
})

_FAULT = {"exception_type": str, "fingerprint": str}

EVENTS: dict[str, dict[str, object]] = {
    # ── Application and HTTP (§4.1) ─────────────────────────────────────────
    "APP_STARTED": {"version": str},
    "APP_SHUTDOWN": {},
    # `route` is always the route template or "unmatched", never the path.
    "REQUEST_COMPLETED": {"method": str, "route": str, "status_code": int, "duration_ms": float},
    "UNHANDLED_EXCEPTION": {"method": str, "route": str, "status_code": int, **_FAULT},

    # ── Authentication and security (§4.2) ──────────────────────────────────
    "AUDIT_RECORDED": {"audit_type": int, "outcome": str},
    "LOGIN_REFUSED": {"reason": str},
    "RATE_LIMIT_EXCEEDED": {"route": str, "limit": str},
    "FIREBASE_AUTH_ERROR": {"error_code": str, "duration_ms": float},

    # ── Database (§4.3) ─────────────────────────────────────────────────────
    "DB_ERROR": {"sqlstate": str, **_FAULT},
    "DB_POOL_EXHAUSTED": {"pool_size": int, "checked_out": int},
    "SLOW_QUERY": {"duration_ms": float, "route": str, "statement_hash": str},

    # ── WebSocket (§4.4); connection_id is a base field ─────────────────────
    "WS_CONNECTED": {},
    "WS_REFUSED": {"reason": frozenset({"missing_token", "invalid_token", "account_unavailable", "other"})},
    "WS_DISCONNECTED": {"duration_s": float},
    "WS_SESSION_REPLACED": {},
    "WS_HANDLER_ERROR": {"socket_event": _SOCKET_EVENTS, **_FAULT},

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
