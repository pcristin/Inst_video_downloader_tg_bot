import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any, TypedDict, TypeVar

from telegram.error import BadRequest, NetworkError, RetryAfter, TimedOut

logger = logging.getLogger(__name__)
T = TypeVar("T")
_RESERVED_LOG_RECORD_KEYS = set(
    logging.LogRecord(
        name="",
        level=0,
        pathname="",
        lineno=0,
        msg="",
        args=(),
        exc_info=None,
    ).__dict__,
) | {"message", "asctime"}


class TelegramTimeouts(TypedDict, total=False):
    read_timeout: float
    write_timeout: float
    connect_timeout: float
    pool_timeout: float


def build_telegram_timeout_kwargs(
    *,
    read_timeout: float | None,
    write_timeout: float | None,
    connect_timeout: float | None,
    pool_timeout: float | None,
) -> TelegramTimeouts:
    kwargs: TelegramTimeouts = {}
    if read_timeout is not None:
        kwargs["read_timeout"] = read_timeout
    if write_timeout is not None:
        kwargs["write_timeout"] = write_timeout
    if connect_timeout is not None:
        kwargs["connect_timeout"] = connect_timeout
    if pool_timeout is not None:
        kwargs["pool_timeout"] = pool_timeout
    return kwargs


def classify_telegram_delivery_error(error: Exception) -> str:
    if _is_file_too_large_error(error):
        return "telegram_file_too_large"
    if isinstance(error, BadRequest):
        return "telegram_bad_request"
    if isinstance(error, TimedOut):
        return "telegram_timeout"
    if isinstance(error, RetryAfter):
        return "telegram_retry_after"
    if isinstance(error, NetworkError):
        return "telegram_network"
    return error.__class__.__name__


def is_retriable_telegram_delivery_error(
    error: Exception, *, retry_network_errors: bool = True
) -> bool:
    if _is_file_too_large_error(error):
        return False
    if isinstance(error, BadRequest):
        return False
    if isinstance(error, RetryAfter):
        return True
    if retry_network_errors and isinstance(error, (NetworkError, TimedOut)):
        return True
    return False


def is_ambiguous_telegram_delivery_error(error: Exception) -> bool:
    """Return whether Telegram may have accepted a send before transport failed."""
    return isinstance(error, NetworkError) and not isinstance(error, BadRequest)


def _is_file_too_large_error(error: Exception) -> bool:
    text = str(error).lower()
    return "entity too large" in text or "file is too large" in text


def _safe_log_context(context: dict[str, Any] | None) -> dict[str, Any]:
    if context is None:
        return {}
    return {
        key: value
        for key, value in context.items()
        if key not in _RESERVED_LOG_RECORD_KEYS
    }


def _retry_sleep_seconds(
    error: Exception, *, backoff_seconds: float, attempt: int
) -> float:
    generic_backoff = max(0.0, backoff_seconds) * (attempt + 1)
    if not isinstance(error, RetryAfter):
        return generic_backoff

    retry_after = error.retry_after
    seconds = (
        retry_after.total_seconds()
        if isinstance(retry_after, timedelta)
        else float(retry_after)
    )
    return max(generic_backoff, seconds)


async def call_telegram_with_retries(
    operation: Callable[..., Awaitable[T]],
    *,
    attempts: int,
    backoff_seconds: float,
    timeout_kwargs: TelegramTimeouts,
    context: dict[str, Any] | None = None,
    retry_network_errors: bool = True,
    on_retry_after: Callable[[float], None] | None = None,
) -> T:
    max_attempts = max(1, attempts)
    last_error: Exception | None = None
    for attempt in range(max_attempts):
        try:
            return await operation(**timeout_kwargs)
        except Exception as error:
            last_error = error
            if isinstance(error, RetryAfter) and on_retry_after is not None:
                on_retry_after(
                    _retry_sleep_seconds(
                        error, backoff_seconds=backoff_seconds, attempt=attempt
                    )
                )
            if (
                not is_retriable_telegram_delivery_error(
                    error, retry_network_errors=retry_network_errors
                )
                or attempt == max_attempts - 1
            ):
                raise
            logger.warning(
                "Retrying Telegram media operation after transient error",
                extra={
                    "attempt": attempt + 1,
                    "attempts": max_attempts,
                    "failure_class": classify_telegram_delivery_error(error),
                    **_safe_log_context(context),
                },
            )
            await asyncio.sleep(
                _retry_sleep_seconds(
                    error, backoff_seconds=backoff_seconds, attempt=attempt
                ),
            )
    assert last_error is not None
    raise last_error
