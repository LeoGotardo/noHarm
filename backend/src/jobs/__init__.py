"""Cron jobs, each run as `python -m jobs.<name>` (see docs/operations.md)."""

import time
import uuid

from structlog.contextvars import bound_contextvars

from core.logging import configureLogging, getLogger


def runJob(name: str, body) -> int:
    """Run one job under the shared logging, and return its exit code.

    `body()` returns `(exitCode, counts)`; the counts go on JOB_COMPLETED and
    must be declared for it in core/logEvents.py. An exception from it is
    JOB_FAILED, filed in tb_14 under the job's name, and exit code 1.
    """
    configureLogging("job", job=name)
    log = getLogger()
    started = time.perf_counter()
    with bound_contextvars(job_run_id=uuid.uuid4().hex):
        log.info("JOB_STARTED")
        try:
            code, counts = body()
        except Exception as exc:
            from domain.services.errorLogService import recordFault

            fp = recordFault(exc, kind="job", method="JOB", path=name, statusCode=500)
            log.error("JOB_FAILED", exception_type=type(exc).__name__, fingerprint=fp)
            return 1
        (log.warning if code else log.info)(
            "JOB_COMPLETED",
            exit_code=code,
            duration_ms=round((time.perf_counter() - started) * 1000, 1),
            **counts,
        )
        return code
