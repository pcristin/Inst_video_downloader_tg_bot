from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telegram import MessageEntity

from src.instagram_video_bot.services import state_store
from src.instagram_video_bot.services.chaos_text import ChaosText
from src.instagram_video_bot.services.telegram_bot import TelegramBot


def test_recap_only_counts_completed_direct_requests_in_chat_this_week(
    tmp_path, monkeypatch
):
    store = state_store.StateStore(tmp_path / "state.db")
    now = datetime(2027, 1, 2, 15, tzinfo=timezone.utc)
    first = datetime(2026, 12, 27, tzinfo=timezone.utc)
    events = [
        (first - timedelta(microseconds=1), -1, "old", "completed"),
        (first, -1, "one", "completed"),
        (first, -1, "one", "completed"),
        (now, -2, "another-chat", "completed"),
        (now, -1, "failed", "failed"),
        (now, -1, "cancelled", "cancelled"),
        (now, -1, "two", "completed"),
    ]
    for index, (when, chat, url, status) in enumerate(events):
        monkeypatch.setattr(state_store, "_utc_now", lambda: when)
        store.create_request(
            str(index), "job", chat, 42, "Private Name", "instagram", url, status
        )
    store.create_request(
        "inline:test", "job", -1, 42, "Private Name", "instagram", "hidden", "completed"
    )
    assert store.get_chat_recap(-1) == {
        "downloads": 3,
        "links": 2,
        "days": 2,
        "platforms": 1,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["en", "ru"])
async def test_recap_is_localized_private_and_respects_stats_setting(
    tmp_path, language
):
    store = state_store.StateStore(tmp_path / "state.db")
    bot = TelegramBot(state_store=store)
    store.set_user_language(42, language)
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(
        message=message,
        effective_chat=SimpleNamespace(id=-1),
        effective_user=SimpleNamespace(id=42, language_code="en"),
    )
    await bot.recap_command(update, None)
    assert (
        "No downloads" if language == "en" else "нет скачиваний"
    ) in message.reply_text.await_args.args[0]
    store.create_request(
        "one", "job", -1, 42, "Secret", "instagram", "https://example.org", "completed"
    )
    await bot.recap_command(update, None)
    text = message.reply_text.await_args.args[0]
    assert "Secret" not in text and "https" not in text and "42" not in text
    assert ("Downloads" if language == "en" else "Скачиваний") in text
    assert "1/7" in text and "UTC" in text
    assert (
        message.reply_text.await_args.kwargs["entities"][0].type == MessageEntity.BOLD
    )

    store.update_group_settings(-1, stats_enabled=False)
    store.get_chat_recap = Mock(side_effect=AssertionError("stats disabled"))
    await bot.recap_command(update, None)
    assert message.reply_text.await_args.args[0] == ChaosText.stats_disabled(language)


@pytest.mark.parametrize("language", ["en", "ru"])
def test_recap_award_changes_with_real_chat_activity(language):
    titles = set()
    for downloads, links, days, platforms in [
        (1, 1, 1, 1),
        (10, 2, 2, 1),
        (7, 7, 7, 1),
        (5, 5, 4, 3),
        (3, 3, 2, 1),
    ]:
        stats = dict(downloads=downloads, links=links, days=days, platforms=platforms)
        text = ChaosText.recap(stats, language)
        assert f"{days}/7" in text
        titles.add(text.splitlines()[0])
    assert len(titles) == 5
