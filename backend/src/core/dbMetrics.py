"""What the database engine reports: query time, refused statements, the pool.

Hooked on the engine rather than on the exception handlers, because the
repositories turn every driver error into a NoHarmException long before a
handler sees it. The SQL text and its parameters never leave this module
(logging-plan.md, §4.3): a slow query is named by a hash of its template.
"""

import hashlib
import logging
import time

from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.pool import QueuePool

from core import metrics
from core.logging import getLogger
from core.requestContext import currentRoute

log = getLogger()

_SLOW_SECONDS = 0.5


class MeasuredPool(QueuePool):
    def connect(self):
        try:
            return super().connect()
        except PoolTimeout:
            metrics.dbPoolTimeouts.inc()
            log.error("DB_POOL_EXHAUSTED", pool_size=self.size(), checked_out=self.checkedout())
            raise


# SQLAlchemy names a pool's logger after its class. Under this module it leaves
# the `sqlalchemy` logger, and its level, and writes the DSN on every checkout.
logging.getLogger(f"{MeasuredPool.__module__}.{MeasuredPool.__name__}").setLevel(logging.WARNING)


def instrument(engine: Engine) -> None:
    metrics.dbPoolCheckedOut.set_function(lambda: engine.pool.checkedout())
    metrics.dbPoolSize.set_function(lambda: engine.pool.size())
    # SQLAlchemy counts up from -size, so below 0 only means "not full yet".
    metrics.dbPoolOverflow.set_function(lambda: max(0, engine.pool.overflow()))
    event.listen(engine, "before_cursor_execute", _before)
    event.listen(engine, "after_cursor_execute", _after)
    event.listen(engine, "handle_error", _failed)


def _before(conn, cursor, statement, parameters, context, executemany):
    context._noharmStarted = time.perf_counter()


def _after(conn, cursor, statement, parameters, context, executemany):
    elapsed = time.perf_counter() - context._noharmStarted
    metrics.dbQueryDuration.observe(elapsed)
    if elapsed < _SLOW_SECONDS:
        return
    route = currentRoute()
    metrics.dbSlowQueries.labels(route).inc()
    log.warning(
        "SLOW_QUERY",
        duration_ms=round(elapsed * 1000, 1),
        route=route,
        statement_hash=hashlib.sha256(statement.encode("utf-8")).hexdigest()[:16],
    )


def _failed(context):
    # None when the server was never reached or went away mid-statement.
    sqlstate = getattr(context.original_exception, "pgcode", None) or "none"
    metrics.dbErrors.labels(sqlstate).inc()
    # Warning, not error: a unique violation is often how a 409 is found out.
    # When it does end in a 5xx, UNHANDLED_EXCEPTION follows, with the
    # fingerprint that names the row in tb_14.
    log.warning(
        "DB_ERROR", sqlstate=sqlstate, exception_type=type(context.original_exception).__name__)
