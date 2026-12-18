"""Owner-only Instagram availability alerts independent of process liveness."""

from __future__ import annotations

import asyncio
import logging

from ..config.settings import settings
from ..utils.account_manager import account_pool_counts
from .async_state import call_state
from .state_store import StateStore

logger = logging.getLogger(__name__)


class InstagramHealthMonitor:
    def __init__(self, store: StateStore):
        self.store = store
        self._sending = asyncio.Lock()
        self._last_pool_size: int | None = None

    async def run(self, bot) -> None:
        while True:
            try:
                await self.check(bot)
            except Exception as exc:
                # A monitoring error must not disrupt polling or future checks.
                logger.warning("Instagram health check failed (%s)", type(exc).__name__)
            await asyncio.sleep(60)

    async def check(self, bot) -> None:
        if settings.BOT_OWNER_USER_ID is None:
            return
        counts = account_pool_counts()
        threshold = settings.ACCOUNT_LOW_WATERMARK
        if counts is not None and threshold > 0:
            available, total = counts
            if available > threshold:
                self._last_pool_size = None
            elif available != self._last_pool_size:
                await self.notify_pool(
                    bot,
                    available,
                    f"Instagram account pool warning. Usable accounts left {available} of {total}. "
                    f"The warning threshold is {threshold}.",
                )

        rate = settings.INSTAGRAM_FAILURE_ALERT_RATE
        if rate <= 0:
            return
        hours = settings.INSTAGRAM_FAILURE_ALERT_WINDOW_HOURS
        total, failures, latest = await call_state(
            self.store.instagram_download_health, hours
        )
        if (
            total >= settings.INSTAGRAM_FAILURE_ALERT_MIN_REQUESTS
            and failures / total >= rate
        ):
            await self._send(
                bot,
                "instagram-download-failures",
                f"Instagram downloads failed for {failures} of {total} requests "
                f"({failures / total:.0%}) in the last {hours} hours across chat and inline.",
                latest,
            )

    async def notify_pool(self, bot, available: int, text: str) -> None:
        # Losing the last account merits an immediate alert even during cooldown.
        key = "instagram-pool-empty" if available == 0 else "instagram-pool-low"
        if await self._send(bot, key, text):
            self._last_pool_size = available

    async def _send(self, bot, key: str, text: str, latest: str | None = None) -> bool:
        owner = settings.BOT_OWNER_USER_ID
        if owner is None:
            return False
        async with self._sending:
            try:
                due = await call_state(
                    self.store.health_alert_due,
                    key,
                    owner,
                    settings.ACCOUNT_ALERT_COOLDOWN_SECONDS,
                    latest,
                )
                if due:
                    await bot.send_message(chat_id=owner, text=text)
                    await call_state(
                        self.store.record_user_notification,
                        notification_key=key,
                        user_id=owner,
                        status="sent",
                    )
                    logger.info("Sent owner health alert %s", key)
                return True
            except Exception as exc:
                logger.warning(
                    "Owner health alert %s failed (%s)", key, type(exc).__name__
                )
                return False
