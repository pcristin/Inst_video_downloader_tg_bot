from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from telegram import Message, MessageEntity

from src.instagram_video_bot.config.settings import settings
from src.instagram_video_bot.services.state_store import StateStore
from src.instagram_video_bot.services.telegram_bot import TelegramBot


@pytest.fixture
def intake(tmp_path):
    bot = TelegramBot(state_store=StateStore(tmp_path / "state.db"))
    bot.request_intake.submit_parsed_link = AsyncMock()
    bot._consume_user_rate_limit = Mock(return_value={"allowed": True})
    msg = SimpleNamespace(
        text="/save", reply_to_message=None, message_id=10, reply_text=AsyncMock()
    )
    update = SimpleNamespace(
        message=msg,
        effective_message=msg,
        effective_chat=SimpleNamespace(id=-1, type="group"),
        effective_user=SimpleNamespace(id=7, language_code="en"),
    )
    return bot, update, SimpleNamespace(args=[])


@pytest.mark.asyncio
@pytest.mark.parametrize("caption", [False, True])
async def test_save_replied_links_belong_to_command_sender(intake, caption):
    bot, update, context = intake
    text = "🦊 watch this https://x.com/author/status/1"
    url = "https://www.instagram.com/reel/post/?utm=share"
    parent = Message.de_json(
        {
            "message_id": 1,
            "date": 0,
            "chat": {"id": -1, "type": "group"},
            "from": {"id": 8, "first_name": "Other", "is_bot": False},
            "caption" if caption else "text": text,
            "caption_entities" if caption else "entities": [
                dict(type=MessageEntity.TEXT_LINK, offset=3, length=10, url=url),
                dict(type=MessageEntity.URL, offset=14, length=len(text.split()[-1])),
            ],
        },
        None,
    )
    update.message.reply_to_message = parent
    await bot.save_command(update, context)

    submissions = bot.request_intake.submit_parsed_link.await_args_list
    assert [c.args[2].normalized_url for c in submissions] == [
        "https://www.instagram.com/reel/post/",
        "https://x.com/author/status/1",
    ]
    assert all(c.args[:2] == (update, context) for c in submissions)
    assert bot._consume_user_rate_limit.call_args_list == [call(7, source="direct")] * 2
    update.message.reply_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_save_explicit_link_takes_precedence_and_obeys_rate_limit(intake):
    bot, update, context = intake
    update.message.reply_to_message = SimpleNamespace(
        message_id=1, text="https://x.com/a/status/1"
    )
    context.args = ["https://x.com/a/status/2", "https://x.com/a/status/3"]
    update.message.text = "/save@mybot " + " ".join(context.args)
    bot._consume_user_rate_limit.side_effect = [
        {"allowed": True},
        {"allowed": False, "retry_after_seconds": 10},
    ]
    await bot.save_command(update, context)
    submit = bot.request_intake.submit_parsed_link
    submit.assert_awaited_once()
    assert submit.await_args.args[2].normalized_url == "https://x.com/a/status/2"
    assert "Too many requests" in update.message.reply_text.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "parent",
    [None, SimpleNamespace(text=None, caption=None, caption_entities=None)],
    ids=["no-reply", "uncaptioned-media"],
)
async def test_missing_save_target_gets_localized_guidance_without_spending_quota(
    intake, parent
):
    bot, update, context = intake
    update.message.reply_to_message = parent
    bot.state_store.set_user_language(7, "ru")
    await bot.save_command(update, context)
    text = update.message.reply_text.await_args.args[0]
    assert "/save" in text and "ссылк" in text
    bot._consume_user_rate_limit.assert_not_called()
    bot.request_intake.submit_parsed_link.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["text", "caption"])
async def test_save_handles_plain_links_when_entities_are_null(intake, field):
    bot, update, context = intake
    parent = SimpleNamespace(
        text=None, caption=None, entities=None, caption_entities=None
    )
    url = "https://x.com/a/status/1"
    setattr(parent, field, url)
    update.message.reply_to_message = parent

    await bot.save_command(update, context)

    submit = bot.request_intake.submit_parsed_link
    submit.assert_awaited_once()
    assert submit.await_args.args[2].normalized_url == url


@pytest.mark.asyncio
async def test_plain_messages_ignore_hidden_links_and_replied_text(intake):
    bot, update, context = intake
    update.message.text = "watch"
    update.message.entities = [
        MessageEntity(MessageEntity.TEXT_LINK, 0, 5, url="https://x.com/a/status/2")
    ]
    update.message.reply_to_message = SimpleNamespace(
        message_id=1, text="https://x.com/a/status/1"
    )
    await bot.handle_message(update, context)
    bot.request_intake.submit_parsed_link.assert_not_awaited()
    update.message.reply_text.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [False, True])
async def test_only_distinct_supported_links_count_toward_limit(
    intake, monkeypatch, extra
):
    bot, update, context = intake
    monkeypatch.setattr(settings, "MAX_LINKS_PER_MESSAGE", 1)
    update.message.text = (
        "https://example.org https://twitter.com/a/status/1 https://x.com/a/status/1?s=1"
        + (" https://x.com/a/status/2" if extra else "")
    )
    await bot.handle_message(update, context)
    bot.request_intake.submit_parsed_link.assert_awaited_once()
    assert update.message.reply_text.await_count == int(extra)
    bot._consume_user_rate_limit.assert_called_once_with(7, source="direct")


@pytest.mark.asyncio
@pytest.mark.parametrize("private", [False, True])
async def test_standalone_unsupported_link_only_gets_help_in_private(intake, private):
    bot, update, context = intake
    update.effective_chat.type = "private" if private else "supergroup"
    update.message.text = "https://www.youtube.com/watch?v=example"
    await bot.handle_message(update, context)
    if private:
        assert "/formats" in update.message.reply_text.await_args.args[0]
    else:
        update.message.reply_text.assert_not_awaited()
    bot._consume_user_rate_limit.assert_not_called()


@pytest.mark.asyncio
async def test_save_ignores_url_shaped_label_and_deduplicates_link_target(intake):
    bot, update, context = intake
    label = "https://x.com/a/status/1"
    target = "https://x.com/a/status/2"
    update.message.reply_to_message = SimpleNamespace(
        text=f"🔥 {label} {target}?s=1",
        entities=[MessageEntity(MessageEntity.TEXT_LINK, 3, len(label), url=target)],
    )
    await bot.save_command(update, context)
    bot.request_intake.submit_parsed_link.assert_awaited_once()
    assert (
        bot.request_intake.submit_parsed_link.await_args.args[2].original_url == target
    )


@pytest.mark.asyncio
async def test_save_ignores_edited_commands(intake):
    bot, update, context = intake
    update.edited_message = update.message
    update.message.reply_to_message = SimpleNamespace(text="https://x.com/a/status/1")
    await bot.save_command(update, context)
    bot.request_intake.submit_parsed_link.assert_not_awaited()
    update.message.reply_text.assert_not_awaited()
