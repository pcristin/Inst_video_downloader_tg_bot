"""Back off public Instagram downloads independently of account health."""

import asyncio
import logging
import math
import time
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from weakref import WeakKeyDictionary, WeakSet

from ..config.settings import settings
from .download_models import DownloadError

logger = logging.getLogger(__name__)

# The parent coordinates both public extractors, including racing workers.
_retry_at: WeakKeyDictionary[asyncio.AbstractEventLoop, float] = WeakKeyDictionary()
_probing: WeakSet[asyncio.AbstractEventLoop] = WeakSet()


class InstagramPublicRateLimit(DownloadError):
    """A public request was throttled. Keep only the wait time across workers."""

    def __init__(self, retry_after: str | int | None = None):
        super().__init__("Instagram public rate limit reached")
        self.retry_after_seconds = settings.IG_PUBLIC_RATE_LIMIT_COOLDOWN_SECONDS
        if retry_after is None:
            return
        try:
            value = str(retry_after).strip()
            if value.isdecimal():
                seconds = int(value)
            else:
                deadline = parsedate_to_datetime(value)
                seconds = math.ceil(deadline.timestamp() - time.time())
            if 0 < seconds <= 2**31 - 1:
                self.retry_after_seconds = seconds
        except (ValueError, OverflowError, OSError):
            pass


@contextmanager
def public_instagram_request():
    """Check cooldown after waiting for a provider slot, before starting a worker."""
    loop = asyncio.get_running_loop()
    probe = loop in _retry_at
    if probe:
        remaining = _retry_at[loop] - time.monotonic()
        if remaining > 0 or loop in _probing:
            raise InstagramPublicRateLimit(max(1, math.ceil(remaining)))
        _probing.add(loop)
    try:
        yield
    except InstagramPublicRateLimit as error:
        deadline = time.monotonic() + error.retry_after_seconds
        _retry_at[loop] = max(_retry_at.get(loop, 0), deadline)
        logger.warning(
            "Instagram limited public downloads for %d seconds",
            error.retry_after_seconds,
        )
        raise
    finally:
        if probe:
            _probing.discard(loop)
            # A concurrent response may have extended the deadline.
            if _retry_at[loop] <= time.monotonic():
                del _retry_at[loop]
