"""The request id, the one log line per request, and the recovery-route rule.

Pure ASGI rather than BaseHTTPMiddleware, and registered last in `main.py` so
it is the outermost user middleware: the rate limit and suspicious traffic
middlewares run inside it, under its request id (logging-plan.md, §3.4).
"""

import re
import time
import uuid

from structlog.contextvars import bound_contextvars

from core.logging import getLogger, inRecovery

log = getLogger()

# nginx's $request_id. Anything else a client sends is replaced, so an id in a
# log line was always made by us.
_VALID_ID = re.compile(r"[0-9a-f]{32}")

# While one of these is in flight only `error` and above is written: a line per
# check-in, even with no id on it, is a record of someone's recovery that would
# outlive the consent withdrawal that deletes the streaks (logging-plan.md, §4.1).
# Exact paths: `/api` is stripped before the request gets here.
RECOVERY_ROUTES = frozenset({
    ("POST", "/streaks/start"),
    ("POST", "/streaks/end"),
    ("POST", "/streaks/checkin"),
    ("POST", "/users/me/consents"),
    ("DELETE", "/users/me/consents/health"),
})


def routeOf(scope) -> str:
    """The route template (`/users/{userId}`), never the path, which carries ids."""
    return getattr(scope.get("route"), "path", None) or "unmatched"


class RequestContextMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] != "http" or path == "/health" or path.startswith("/ws/"):
            await self.app(scope, receive, send)
            return

        sent = dict(scope["headers"]).get(b"x-request-id", b"").decode("latin-1")
        requestId = sent if _VALID_ID.fullmatch(sent) else uuid.uuid4().hex
        # The 500 handler runs outside this middleware, after the context
        # below is gone: it reads the id from here (request.state.requestId).
        scope.setdefault("state", {})["requestId"] = requestId

        status = 500  # what the client gets if the app raises before answering

        async def sendWithId(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message["headers"] = [*message.get("headers", []), (b"x-request-id", requestId.encode())]
            await send(message)

        token = inRecovery.set((scope["method"], path) in RECOVERY_ROUTES)
        started = time.perf_counter()
        try:
            with bound_contextvars(request_id=requestId):
                try:
                    await self.app(scope, receive, sendWithId)
                finally:
                    (log.error if status >= 500 else log.info)(
                        "REQUEST_COMPLETED",
                        method=scope["method"],
                        route=routeOf(scope),
                        status_code=status,
                        duration_ms=round((time.perf_counter() - started) * 1000, 1),
                    )
        finally:
            inRecovery.reset(token)
