"""Cron jobs, each run as `python -m jobs.<name>` (see docs/operations.md)."""

import logging
import os
import time
import uuid

from structlog.contextvars import bound_contextvars

from core.logging import configureLogging, getLogger


logger = logging.getLogger(__name__)


def _pushSuccess(name: str, seconds: float) -> None:
    """Tell the Pushgateway this job completed; nothing without PUSHGATEWAY_URL.

    A job is gone long before a scrape would find it. Only a success is
    pushed: the alert is on the age of the last one (logging-plan.md, §5.2).
    """
    gateway = os.environ.get("PUSHGATEWAY_URL")
    if not gateway:
        return
    try:
        from prometheus_client import CollectorRegistry, Gauge, push_to_gateway

        # Its own registry, or every metric of the API would go along at zero.
        registry = CollectorRegistry()
        Gauge("job_last_success_timestamp_seconds", "When the job last completed.",
              registry=registry).set_to_current_time()
        Gauge("job_duration_seconds", "How long that run took.", registry=registry).set(seconds)
        push_to_gateway(gateway, job=name, registry=registry, timeout=5)
    except Exception:
        logger.warning("could not push the job's metrics", exc_info=True)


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
        elapsed = time.perf_counter() - started
        if code == 0:
            _pushSuccess(name, elapsed)
        (log.warning if code else log.info)(
            "JOB_COMPLETED",
            exit_code=code,
            duration_ms=round(elapsed * 1000, 1),
            **counts,
        )
        return code
