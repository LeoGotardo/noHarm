import time
from contextlib import contextmanager

from core import metrics
from core.logging import getLogger

log = getLogger()


def errorCode(exc: BaseException) -> str:
    """The Firebase SDK's code (`UNAVAILABLE`…), or the exception's type."""
    code = getattr(exc, "code", None)
    return code if isinstance(code, str) else type(exc).__name__


@contextmanager
def externalCall(service: str, refusals: tuple[type[BaseException], ...] = ()):
    """Time a call to an outside service, and count and log it when it fails.

    `refusals` are the service answering "no" (a bad token): an answer, not a
    failure of the service. Every exception is re-raised.
    """
    started = time.perf_counter()
    try:
        yield
    except refusals:
        raise
    except Exception as exc:
        code = errorCode(exc)
        elapsed = round((time.perf_counter() - started) * 1000, 1)
        metrics.externalFailures.labels(service, code).inc()
        if code == "DEADLINE_EXCEEDED" or "Timeout" in code:
            log.error("EXTERNAL_TIMEOUT", service=service, duration_ms=elapsed)
        else:
            log.error("EXTERNAL_CALL_FAILED", service=service, error_code=code, duration_ms=elapsed)
        raise
    finally:
        metrics.externalDuration.labels(service).observe(time.perf_counter() - started)
