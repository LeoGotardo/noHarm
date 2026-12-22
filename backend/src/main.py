import os, sys

sys.path.insert(0, os.path.dirname(__file__))

import logging

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from exceptions.baseExceptions import NoHarmException
from core.config import config
from core.logging import configureLogging, getLogger

# Before the imports below: some modules log while loading (security.clientIp
# reads TRUSTED_PROXIES), and a line written before this goes out unfiltered.
configureLogging("api", level=logging.DEBUG if config.DEBUG else logging.INFO)

from core import metrics
from core.database import database
from core.tracing import telemetryConfig
from api.dependencies.database import _DbProxy
from domain.services.errorLogService import ErrorLogService, recordFault
from core.requestContext import RequestContextMiddleware, routeOf
from security.middleware import (
    RateLimitMiddleware,
    SecurityHeadersMiddleware,
    SuspiciousTrafficMiddleware,
)
from security.limiter import limiter
from security.rateLimiter import rateLimited
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from fastapi.responses import JSONResponse, RedirectResponse
from starlette.status import HTTP_200_OK

from api.routes.authRoutes import router as authRouter
from api.routes.userRoutes import router as userRouter
from api.routes.chatRoutes import router as chatRouter
from api.routes.messageRoutes import router as messageRouter
from api.routes.streakRoutes import router as streakRouter
from api.routes.badgesRoutes import router as badgesRouter
from api.routes.userBadgesRoutes import router as userBadgesRouter
from api.routes.auditLogsRoutes import router as auditLogsRouter
from api.routes.friendshipRoutes import router as friendshipRouter
from api.routes.notificationRoutes import router as notificationRouter
from api.routes.noticeRoutes import router as noticeRouter
from api.routes.adminRoutes import router as adminRouter
from api.routes.reportRoutes import router as reportRouter
from api.routes.postRoutes import router as postRouter
from websocket.socketManager import socketApp
from websocket import emitter


logger = logging.getLogger("noharm")
log = getLogger()


app = FastAPI(
    title="NoHarm API",
    version="1.0.0",
    # No `debug`: with it Starlette answers an unhandled exception itself and
    # genericExceptionHandler never runs, so no log line, tb_14 row or metric.
    telemetry=telemetryConfig(),  # type: ignore[arg-type]
)


@app.on_event("startup")
async def _announceStart():
    metrics.serve(app.version)
    log.info("APP_STARTED", version=app.version)


@app.on_event("shutdown")
async def _announceShutdown():
    log.info("APP_SHUTDOWN")


@app.on_event("startup")
async def _bindWebsocketLoop():
    """Socket.IO emits from REST handlers run in the threadpool — they need a
    handle on the loop the server is actually running."""
    emitter.bindLoop()


class RateLimiterDegraded(RuntimeError):
    """The per-route limiter is counting in memory instead of Redis."""


@app.on_event("startup")
async def _reportDegradedLimiter():
    """Make a limiter that fell back to memory visible, not just logged.

    It is recorded as a fault — the board's Errors tab and its health panel —
    and pushed to any administrator with the app open. Both are best effort:
    this runs at boot, and nothing here may stop the API from starting.
    """
    from security import limiter as limiterModule

    reason = limiterModule.degradedReason
    if reason is None:
        return

    metrics.rateLimiterDegraded.set(1)
    exc = RateLimiterDegraded(
        f"per-route rate limits fell back to in-memory storage: {type(reason).__name__}: {reason}"
    )
    session = None
    try:
        session = database.session
        ErrorLogService(_DbProxy(session)).capture(
            exc, kind="startup", method="BOOT", path="security/limiter", statusCode=503,
        )
    except Exception:
        logger.warning("could not record the degraded limiter", exc_info=True)
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass

    emitter.notifyAdmins(
        "rate_limiter_degraded",
        "Rate limits degraded",
        "Per-route limits are counting in memory: Redis was unreachable at startup. "
        "Restart the app once Redis is back.",
    )

app.state.limiter = limiter

app.add_middleware(RateLimitMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
# Added last, so it wraps the others and sees the status the client actually
# gets — including the ones the exception handlers produce.
app.add_middleware(SuspiciousTrafficMiddleware)


def _routeLimitExceeded(request: Request, exc: RateLimitExceeded):
    rateLimited("route")
    return _rate_limit_exceeded_handler(request, exc)


app.add_exception_handler(RateLimitExceeded, _routeLimitExceeded)  # type: ignore[arg-type]

app.add_middleware(
    CORSMiddleware,
    allow_origins=config.ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
)

# Last, so it is the outermost: everything above runs under its request id.
app.add_middleware(RequestContextMiddleware)

app.include_router(authRouter)
app.include_router(userRouter)
app.include_router(chatRouter)
app.include_router(messageRouter)
app.include_router(streakRouter)
app.include_router(badgesRouter)
app.include_router(userBadgesRouter)
app.include_router(auditLogsRouter)
app.include_router(friendshipRouter)
app.include_router(notificationRouter)
app.include_router(reportRouter)
app.include_router(noticeRouter)
app.include_router(adminRouter)
app.include_router(postRouter)


_GENERIC_500 = {"errorCode": "INTERNAL_ERROR", "message": "An internal server error occurred."}
# EXEC_MODE is "dev" / "prod" (see .secrets.toml); "development" never matched.
_IS_DEV = config.EXEC_MODE.lower() in ("dev", "development")

# Every error response uses the same envelope: {errorCode, message, details?}.
# `detail` (FastAPI's default key) is never emitted, so clients read one shape.
_STATUS_ERROR_CODES = {
    400: "BAD_REQUEST",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    409: "CONFLICT",
    422: "VALIDATION_ERROR",
    429: "RATE_LIMIT_EXCEEDED",
}


def _corsHeaders(request: Request) -> dict:
    origin = request.headers.get("origin", "")
    allowed = config.ALLOWED_ORIGINS
    if origin and (origin in allowed or "*" in allowed):
        return {"Access-Control-Allow-Origin": origin}
    return {}


def _errorCodeFor(statusCode: int) -> str:
    return _STATUS_ERROR_CODES.get(statusCode, "INTERNAL_ERROR" if statusCode >= 500 else "ERROR")


def _fault(request: Request, exc: BaseException, *, kind: str, statusCode: int) -> None:
    """Log a 5xx (UNHANDLED_EXCEPTION) and file it in tb_14 under one fingerprint.

    The route template, not the path, in both: the path carries other people's
    ids, and the fingerprint is a hash of it. The request id comes from
    request.state because the Exception handler runs outside every user
    middleware, after their context is gone.

    Neither the message nor the traceback reaches the log: either can carry a
    statement's parameters. Both go to tb_14, encrypted, and show on the admin
    board.
    """
    route = routeOf(request.scope)
    fp = recordFault(
        exc,
        kind=kind,
        method=request.method,
        path=route,
        statusCode=statusCode,
        userId=getattr(request.state, "userId", None),
    )
    log.error(
        "UNHANDLED_EXCEPTION",
        method=request.method,
        route=route,
        status_code=statusCode,
        exception_type=type(exc).__name__,
        fingerprint=fp,
        request_id=getattr(request.state, "requestId", None),
    )


@app.exception_handler(NoHarmException)
def noHarmExceptionHandler(request: Request, exc: NoHarmException):
    headers = _corsHeaders(request)
    if exc.statusCode >= 500:
        _fault(request, exc, kind="domain", statusCode=exc.statusCode)
        if not _IS_DEV:
            return JSONResponse(status_code=exc.statusCode, content=_GENERIC_500, headers=headers)
    return JSONResponse(status_code=exc.statusCode, content=exc.toDict(), headers=headers)


@app.exception_handler(StarletteHTTPException)
def httpExceptionHandler(request: Request, exc: StarletteHTTPException):
    """Normalise FastAPI's `{"detail": ...}` into the shared envelope."""
    headers = _corsHeaders(request)
    detail = exc.detail
    message = detail if isinstance(detail, str) else "Request failed."
    content = {"errorCode": _errorCodeFor(exc.status_code), "message": message}
    if not isinstance(detail, str):
        content["details"] = detail
    if exc.status_code >= 500:
        # Routes re-raise NoHarmException as HTTPException(detail=e.message), so
        # a repository failure arrives here as SQL and parameters: kept out of
        # the log by _fault and out of the response below.
        _fault(request, exc, kind="http", statusCode=exc.status_code)
        if not _IS_DEV:
            return JSONResponse(status_code=exc.status_code, content=_GENERIC_500, headers=headers)
    return JSONResponse(status_code=exc.status_code, content=content, headers=headers)


@app.exception_handler(RequestValidationError)
def validationExceptionHandler(request: Request, exc: RequestValidationError):
    headers = _corsHeaders(request)
    return JSONResponse(
        status_code=422,
        content={
            "errorCode": "VALIDATION_ERROR",
            "message": "Request validation failed.",
            "details": jsonable_encoder(exc.errors()),
        },
        headers=headers,
    )


@app.exception_handler(Exception)
def genericExceptionHandler(request: Request, exc: Exception):
    headers = _corsHeaders(request)
    # This response leaves through ServerErrorMiddleware, outside the request
    # context middleware that adds the header to every other one.
    requestId = getattr(request.state, "requestId", None)
    if requestId:
        headers["X-Request-ID"] = requestId
    _fault(request, exc, kind="unhandled", statusCode=500)
    if _IS_DEV:
        import traceback
        return JSONResponse(
            status_code=500,
            content={"errorCode": "INTERNAL_ERROR", "message": f"{type(exc).__name__}: {exc}", "details": traceback.format_exc()},
            headers=headers,
        )
    return JSONResponse(status_code=500, content=_GENERIC_500, headers=headers)


@app.get("/")
def __redirect_to_docs():
    return RedirectResponse(url="/docs")


app.mount("/ws", socketApp)


@app.get("/health",
    name="health_check",
    summary="Checa o status da API",
    status_code=HTTP_200_OK,
    responses={
        HTTP_200_OK: {"description": '{"status": "ok", "database": "connected", "env": ...}'},
        503: {"description": '{"status": "unavailable", "database": "disconnected", "env": ...}'},
    },
)
def healthCheck():
    # 503 without the database: the container's HEALTHCHECK, deploy-host.sh and
    # the uptime monitor all read the status, and an API that cannot reach its
    # data is not up.
    try:
        with database.engine.connect():
            connected = True
    except Exception:
        connected = False

    return JSONResponse(
        status_code=HTTP_200_OK if connected else 503,
        content={
            "status": "ok" if connected else "unavailable",
            "database": "connected" if connected else "disconnected",
            "env": config.EXEC_MODE,
        },
    )