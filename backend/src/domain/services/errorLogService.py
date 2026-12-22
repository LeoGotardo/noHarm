from infrastructure.database.repositories.errorLogRepository import ErrorLogRepository
from domain.entities.errorLog import ErrorLog
from core import metrics
from core.database import Database, database
from core.logging import fingerprint
from websocket.emitter import notifyAdmins

from datetime import datetime, timezone
from typing import Optional
import logging
import traceback as tb


logger = logging.getLogger("noharm")

# A traceback is stored to be read, not scrolled. Anything past this is almost
# always the same framework stack repeated.
_MAX_TRACEBACK = 8000


def _utcNow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class ErrorLogService:
    """Keeps a record of what is failing, without becoming a failure itself.

    Every method here is **fail-open**: it is called from the exception
    handlers in `main.py`, where raising would replace the error the user is
    about to be told about with a different one, and turn a 404 into a 500. A
    logger line is the fallback, because stdout is where all of this went
    before this table existed.
    """

    def __init__(self, db: Database):
        self.database: Database = db
        self.repository = ErrorLogRepository(self.database)

    # The log line of a fault carries the same value, so the two can be joined.
    fingerprint = staticmethod(fingerprint)

    def capture(
        self,
        exc: BaseException,
        *,
        kind: str,
        method: str,
        path: str,
        statusCode: int,
        userId: Optional[str] = None,
    ) -> None:
        """Record one occurrence. Never raises, never blocks the response."""
        metrics.errors.labels(kind, type(exc).__name__).inc()
        try:
            entry = ErrorLog(
                kind=kind,
                path=path,
                method=method,
                fingerprint=self.fingerprint(exc, path),
                exception_type=type(exc).__name__,
                status_code=statusCode,
                last_seen=_utcNow(),
                message=str(exc) or None,
                traceback="".join(
                    tb.format_exception(type(exc), exc, exc.__traceback__)
                )[-_MAX_TRACEBACK:],
                user_id=userId,
            )
            recorded = self.repository.record(entry)

            # Only the first sighting. A crash loop is one fault that happened
            # four thousand times, and four thousand notifications is how an
            # alert channel gets muted — which costs the next real one.
            if recorded is not None and recorded.count == 1:
                notifyAdmins(
                    "error",
                    "New error in NoHarm",
                    f"{entry.exception_type} on {entry.method} {entry.path}",
                    fingerprint=entry.fingerprint,
                )
        except Exception:
            # The whole point of this class is that it cannot be the reason a
            # request fails. stdout is where every one of these went before the
            # table existed, so it is the right floor to fall back to.
            logger.warning("error log capture failed", exc_info=True)


def recordFault(
    exc: BaseException,
    *,
    kind: str,
    method: str,
    path: str,
    statusCode: int,
    userId: Optional[str] = None,
) -> str:
    """Capture a fault on a session of its own, and return its fingerprint.

    Its own session because the caller's has very likely just been rolled
    back, and because `tb_14`'s policy passes only for a session with no RLS
    context — which a fresh one is. Never raises: it runs inside exception
    handlers, where a new exception would replace the one being reported.

    The fingerprint is returned even when the capture failed, so the log line
    still carries it.
    """
    from api.dependencies.database import _DbProxy

    session = None
    try:
        session = database.session
        ErrorLogService(_DbProxy(session)).capture(
            exc, kind=kind, method=method, path=path, statusCode=statusCode, userId=userId,
        )
    except Exception:
        logger.warning("could not record error", exc_info=True)
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass
    return fingerprint(exc, path)
