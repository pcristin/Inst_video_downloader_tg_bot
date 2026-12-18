import asyncio

import pytest

from src.instagram_video_bot.config.settings import settings
from src.instagram_video_bot.services import instagram_delivery_race, video_downloader
from src.instagram_video_bot.services.download_models import DownloadError
from src.instagram_video_bot.utils import account_manager
from src.instagram_video_bot.utils.account_manager import AccountManager


@pytest.fixture
def pool(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings, "ACCOUNT_LOW_WATERMARK", 3)
    path = tmp_path / "accounts.txt"
    path.write_text("".join(f"user{i}|password|totp\n" for i in range(4)))
    manager = AccountManager(accounts_file=path, state_file=tmp_path / "state.json")
    for account in manager.accounts:
        account.session_file = tmp_path / account.username
        account.session_file.touch()
    monkeypatch.setattr(video_downloader, "get_account_manager", lambda: manager)
    monkeypatch.setattr(account_manager, "_account_manager", manager)
    return manager


def test_quarantine_alerts_at_low_watermark(pool):
    event = pool.record_account_failure(pool.accounts[0], "account_suspended")
    assert event.available_accounts == 3
    assert event.should_alert_owner


def test_small_pool_keeps_saved_sessions_for_single_downloads(pool):
    pool.accounts[0].is_banned = True
    assert instagram_delivery_race._reserve_accounts() is None
    assert pool.get_leasable_account_count() == 3
    pool.accounts[0].is_banned = False
    manager, (first, second) = instagram_delivery_race._reserve_accounts()
    assert first != second
    assert manager.get_leasable_account_count() == 2


@pytest.mark.asyncio
async def test_small_pool_queues_before_acquiring_leases_and_recovers(
    pool, tmp_path, monkeypatch
):
    started = asyncio.Queue()
    release = asyncio.Event()

    async def acquire(self, url, output_dir):
        started.put_nowait(url)
        await release.wait()
        raise DownloadError("test download")

    monkeypatch.setattr(
        video_downloader.VideoDownloader, "_acquire_instagram_media", acquire
    )

    def start(name):
        downloader = video_downloader.VideoDownloader()
        return asyncio.create_task(downloader._download_instagram_media(name, tmp_path))

    pool.accounts[0].is_banned = True
    first = start("first")
    assert await asyncio.wait_for(started.get(), 1) == "first"
    second = start("second")
    try:
        await asyncio.sleep(0)
        assert started.empty()
        first.cancel()
        assert await asyncio.wait_for(started.get(), 1) == "second"
        pool.accounts[0].is_banned = False
        third = start("third")
        assert await asyncio.wait_for(started.get(), 1) == "third"
    finally:
        release.set()
        await asyncio.gather(first, second, return_exceptions=True)
    with pytest.raises(DownloadError):
        await third


class OwnerBot:
    def __init__(self):
        self.messages = []

    async def send_message(self, *, chat_id, text):
        self.messages.append((chat_id, text))


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    from src.instagram_video_bot.services.state_store import StateStore
    from src.instagram_video_bot.services.telegram_bot import TelegramBot

    monkeypatch.setattr(settings, "BOT_OWNER_USER_ID", 123)
    monkeypatch.setattr(settings, "ACCOUNT_ALERT_COOLDOWN_SECONDS", 3600)
    return TelegramBot(state_store=StateStore(tmp_path / "health.db"))


@pytest.mark.asyncio
async def test_monitor_warns_at_startup_deduplicates_and_escalates_zero(pool, monitor):
    pool.accounts[0].is_banned = True
    bot = OwnerBot()
    await monitor.instagram_health.check(bot)
    await monitor.instagram_health.check(bot)
    restarted = type(monitor)(state_store=monitor.state_store)
    await restarted.instagram_health.check(bot)
    assert len(bot.messages) == 1
    assert bot.messages[0][0] == 123
    assert "3 of 4" in bot.messages[0][1]
    for account in pool.accounts:
        account.is_banned = True
    await restarted.instagram_health.check(bot)
    assert len(bot.messages) == 2
    assert "0 of 4" in bot.messages[-1][1]


def chat(store, name, status, provider="instagram"):
    store.start_job_metrics(name, 100, provider, "https://example.org/secret")
    store.finalize_job_metrics(name, status=status)


def inline_failure(store, name, stage="download"):
    from datetime import datetime, timedelta, timezone

    store.create_inline_session(
        session_token=name,
        user_id=555,
        original_url="private",
        normalized_url="private",
        provider="instagram",
        provider_label="Instagram",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    store.mark_inline_session_failed(
        name, failure_class="download_failed", failure_stage=stage, error_class="error"
    )


@pytest.mark.asyncio
async def test_failure_rate_uses_recent_completed_chat_and_inline_downloads(
    monitor, monkeypatch
):
    from datetime import datetime, timedelta, timezone
    from src.instagram_video_bot.services import state_store

    store = monitor.state_store
    bot = OwnerBot()
    yesterday = datetime.now(timezone.utc) - timedelta(hours=25)
    with monkeypatch.context() as past:
        past.setattr(state_store, "_utc_now", lambda: yesterday)
        chat(store, "old", "failed")
        inline_failure(store, "old-inline")
    chat(store, "other", "failed", "twitter")
    chat(store, "cancelled", "cancelled")
    inline_failure(store, "telegram", "inline_edit")
    chat(store, "failed", "failed")
    for i in range(3):
        chat(store, f"ok{i}", "completed")
    await monitor.instagram_health.check(bot)
    assert not bot.messages
    inline_failure(store, "inline")
    await monitor.instagram_health.check(bot)
    assert len(bot.messages) == 1
    owner, text = bot.messages[0]
    assert owner == 123 and "2 of 5" in text and "40%" in text
    assert "private" not in text and "secret" not in text
    inline_failure(store, "next")
    await monitor.instagram_health.check(bot)
    assert len(bot.messages) == 1
    later = datetime.now(timezone.utc) + timedelta(hours=2)
    monkeypatch.setattr(state_store, "_utc_now", lambda: later)
    await monitor.instagram_health.check(bot)
    await monitor.instagram_health.check(bot)
    assert len(bot.messages) == 2


@pytest.mark.asyncio
async def test_monitor_skips_unconfigured_owner_and_healthy_rate(
    monitor, monkeypatch, pool
):
    bot = OwnerBot()
    for i in range(5):
        chat(monitor.state_store, str(i), "failed" if i == 0 else "completed")
    await monitor.instagram_health.check(bot)
    assert not bot.messages
    monkeypatch.setattr(settings, "BOT_OWNER_USER_ID", None)
    pool.accounts[0].is_banned = True
    inline_failure(monitor.state_store, "inline")
    await monitor.instagram_health.check(bot)
    assert not bot.messages


@pytest.mark.asyncio
async def test_owner_monitor_starts_and_stops_with_polling(monitor, monkeypatch, pool):
    from types import SimpleNamespace
    from src.instagram_video_bot.services.telegram_wiring import (
        _build_application_builder,
        _configure_post_init,
    )

    pool.accounts[0].is_banned = True
    monkeypatch.setattr(settings, "BOT_TOKEN", "test-token")
    monkeypatch.setattr(settings, "INLINE_MODE_ENABLED", False)
    monkeypatch.setattr(settings, "BOT_MIGRATION_TARGET_USERNAME", None)
    monkeypatch.setattr(settings, "BOT_LEGACY_REDIRECT_MODE", False)
    callbacks = _configure_post_init(_build_application_builder(), monitor).build()
    fake = SimpleNamespace(bot=OwnerBot())
    await callbacks.post_init(fake)
    try:
        async with asyncio.timeout(2):
            while not fake.bot.messages:
                await asyncio.sleep(0.01)
    finally:
        await callbacks.post_stop(fake)
        await callbacks.post_shutdown(fake)
    assert len(fake.bot.messages) == 1
    assert not any(t.get_name() == "instagram-health" for t in asyncio.all_tasks())
