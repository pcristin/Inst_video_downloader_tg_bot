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


class _Cooldown:
    def __init__(self):
        self.retry_at: WeakKeyDictionary[asyncio.AbstractEventLoop, float] = (
            WeakKeyDictionary()
        )
        self.probing: WeakSet[asyncio.AbstractEventLoop] = WeakSet()


# A Bright Data API quota is independent of public Instagram throttling.
_instagram = _Cooldown()
_brightdata = _Cooldown()
# A share redirect reads only Location. It never calls a media endpoint.
_share_redirect = _Cooldown()


class InstagramPublicRateLimit(DownloadError):
    """A public request was throttled. Carry the wait and endpoint observations across workers."""

    provider = "Instagram"

    @classmethod
    def from_response(cls, name: str, response):
        error = cls(response.headers.get("Retry-After"))
        error.endpoint_timings = [
            {
                "name": name,
                "status": "rate_limited",
                "http_status": response.status_code,
                "duration_ms": max(0, round(response.elapsed.total_seconds() * 1000)),
                "retry_after_seconds": error.retry_after_seconds,
            }
        ]
        return error

    def __init__(self, retry_after: str | int | None = None):
        super().__init__(f"{self.provider} public rate limit reached")
        self.endpoint_timings: list[dict] = []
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


class BrightDataRateLimit(InstagramPublicRateLimit):
    provider = "Bright Data"


@contextmanager
def public_instagram_request(*, brightdata: bool = False, share_redirect: bool = False):
    """Check cooldown after waiting for a provider slot, before starting a worker."""
    cooldown = _brightdata if brightdata else _instagram
    if share_redirect:
        cooldown = _share_redirect
    loop = asyncio.get_running_loop()
    probe = loop in cooldown.retry_at
    if probe:
        remaining = cooldown.retry_at[loop] - time.monotonic()
        if remaining > 0 or loop in cooldown.probing:
            error_type = BrightDataRateLimit if brightdata else InstagramPublicRateLimit
            error = error_type(max(1, math.ceil(remaining)))
            name = (
                "share" if share_redirect else "brightdata" if brightdata else "cobalt"
            )
            error.endpoint_timings = [
                {
                    "name": name,
                    "status": "cooldown",
                    "duration_ms": 0,
                    "retry_after_seconds": error.retry_after_seconds,
                }
            ]
            raise error
        cooldown.probing.add(loop)
    try:
        yield
    except InstagramPublicRateLimit as error:
        # A direct CDN transfer can be throttled even after a successful lookup.
        affected = _brightdata if isinstance(error, BrightDataRateLimit) else _instagram
        if share_redirect:
            affected = _share_redirect
        deadline = time.monotonic() + error.retry_after_seconds
        affected.retry_at[loop] = max(affected.retry_at.get(loop, 0), deadline)
        logger.warning(
            "%s limited public downloads for %d seconds",
            "Instagram share resolver" if share_redirect else error.provider,
            error.retry_after_seconds,
        )
        raise
    finally:
        if probe:
            cooldown.probing.discard(loop)
            # A concurrent response may have extended the deadline.
            if cooldown.retry_at[loop] <= time.monotonic():
                del cooldown.retry_at[loop]
