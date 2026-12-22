"""The request id, the one log line per request, the HTTP metrics, and the
recovery-route rule.

Pure ASGI rather than BaseHTTPMiddleware, and registered last in `main.py` so
it is the outermost user middleware: the rate limit and suspicious traffic
middlewares run inside it, under its request id (logging-plan.md, §3.4).
"""

import re
import time
import uuid
from contextvars import ContextVar

from structlog.contextvars import bound_contextvars

from core import metrics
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


def isRecovery(scope) -> bool:
    return (scope["method"], scope["path"]) in RECOVERY_ROUTES


def isUnrecorded(path: str) -> bool:
    """Probes and Socket.IO: no line, no HTTP metric, no span."""
    return path == "/health" or path.startswith("/ws/")


def routeOf(scope) -> str:
    """The route template (`/users/{userId}`), never the path, which carries ids."""
    return getattr(scope.get("route"), "path", None) or "unmatched"


# The HTTP request being answered, for code far from it. None in a socket event
# or a job. The scope itself, because its route is only known after routing.
_requestScope: ContextVar[dict | None] = ContextVar("requestScope", default=None)


def inHttpRequest() -> bool:
    return _requestScope.get() is not None


def currentRoute() -> str:
    """The template of the route being answered, or "none" outside a request."""
    scope = _requestScope.get()
    return "none" if scope is None else routeOf(scope)


class RequestContextMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or isUnrecorded(scope["path"]):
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

        scopeToken = _requestScope.set(scope)
        token = inRecovery.set(isRecovery(scope))
        started = time.perf_counter()
        metrics.httpInFlight.inc()
        try:
            with bound_contextvars(request_id=requestId):
                try:
                    await self.app(scope, receive, sendWithId)
                finally:
                    elapsed = time.perf_counter() - started
                    route = routeOf(scope)
                    method = metrics.known(scope["method"], metrics.METHODS)
                    # Recovery routes count here like any other: a line is
                    # about one request, a counter is not (§4.1).
                    # Declared at 0 with the route's first request: a series born
                    # at 1 hides the first 500 from increase().
                    metrics.httpRequests.labels(method, route, 500)
                    metrics.httpRequests.labels(method, route, status).inc()
                    metrics.httpDuration.labels(method, route).observe(elapsed)
                    (log.error if status >= 500 else log.info)(
                        "REQUEST_COMPLETED",
                        method=scope["method"],
                        route=route,
                        status_code=status,
                        duration_ms=round(elapsed * 1000, 1),
                    )
        finally:
            metrics.httpInFlight.dec()
            inRecovery.reset(token)
            _requestScope.reset(scopeToken)
