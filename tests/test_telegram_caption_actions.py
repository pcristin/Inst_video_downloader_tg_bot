from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telegram import MessageEntity
from telegram.error import BadRequest

from src.instagram_video_bot.config.settings import settings
from src.instagram_video_bot.services.download_models import MediaItem, VideoInfo
from src.instagram_video_bot.services.telegram import caption_actions
from src.instagram_video_bot.services.telegram_media_sender import TelegramMediaSender


def setup_delivery():
    sender = TelegramMediaSender(Mock())
    bot = SimpleNamespace(
        do_api_request=AsyncMock(side_effect=BadRequest("Rich messages unavailable")),
        send_message=AsyncMock(),
        send_photo=AsyncMock(return_value=None),
        send_video=AsyncMock(return_value=None),
        send_media_group=AsyncMock(return_value=[]),
    )
    request = SimpleNamespace(
        chat_id=-2,
        user_id=8,
        original_message_id=777,
        request_id="request",
        normalized_url="unused",
        language_code="ru",
    )
    return sender, request, SimpleNamespace(bot=bot)


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type", ["video", "photo"])
async def test_full_caption_without_cached_media_after_rich_rejection(
    monkeypatch, media_type
):
    monkeypatch.setattr(settings, "RESULT_CACHE_ENABLED", False)
    sender, request, context = setup_delivery()
    original = "😀<> &\n" * 1600
    file_path = Path("missing.mp4")
    item = MediaItem(file_path, media_type, caption=original, telegram_file_id="id")
    await sender.send_media(
        context, request, VideoInfo(file_path, "", media_items=[item])
    )
    context.bot.do_api_request.assert_awaited_once()
    sent = getattr(context.bot, f"send_{media_type}").await_args.kwargs
    rows = sent["reply_markup"].inline_keyboard
    if media_type == "video":
        assert [b.callback_data for b in rows[0]] == ["clip:request"]
    else:
        assert len(rows) == 1
    button = rows[-1][0]
    assert button.text == "Читать полностью"
    assert len(button.callback_data.encode()) <= 64
    assert sent["caption"].endswith("...")
    service = SimpleNamespace(
        media_sender=sender,
        _language_for_update=lambda _: "ru",
        _consume_user_rate_limit=Mock(
            side_effect=[
                {"allowed": False, "retry_after_seconds": 300},
                {"allowed": True},
            ]
        ),
    )
    query = SimpleNamespace(
        data=button.callback_data,
        from_user=SimpleNamespace(id=7),
        answer=AsyncMock(),
        message=SimpleNamespace(message_id=999),
    )
    update = SimpleNamespace(
        callback_query=query, effective_chat=SimpleNamespace(id=-2)
    )
    await caption_actions.full_caption_callback(service, update, context)
    query.answer.assert_awaited_with(
        "Это действие относится к другому запросу.", show_alert=True
    )
    context.bot.send_message.assert_not_awaited()
    query.from_user.id = 8
    update.effective_chat.id = -3
    await caption_actions.full_caption_callback(service, update, context)
    context.bot.send_message.assert_not_awaited()
    update.effective_chat.id = -2
    service._consume_user_rate_limit.assert_not_called()
    await caption_actions.full_caption_callback(service, update, context)
    service._consume_user_rate_limit.assert_called_once_with(8, source="caption")
    assert "5 мин" in query.answer.await_args.args[0]
    context.bot.send_message.assert_not_awaited()
    await caption_actions.full_caption_callback(service, update, context)
    messages = [call.kwargs for call in context.bot.send_message.await_args_list]
    assert "".join(m["text"] for m in messages) == original
    assert all(m["entities"][0].type == MessageEntity.PRE for m in messages)
    assert all(
        m["entities"][0].length == len(m["text"].encode("utf-16-le")) // 2 <= 4096
        for m in messages
    )


@pytest.mark.asyncio
async def test_rich_photo_retains_largest_file_id_and_localized_expansion():
    sender, request, context = setup_delivery()
    context.bot.do_api_request.side_effect = None
    context.bot.do_api_request.return_value = {
        "rich_message": {
            "blocks": [
                {"type": "photo", "photo": [{"file_id": "small"}, {"file_id": "full"}]}
            ]
        }
    }
    path = Path("missing.jpg")
    item = MediaItem(path, "photo", telegram_file_id="photo")
    await sender.send_media(
        context, request, VideoInfo(path, "я" * 1025, media_items=[item])
    )
    data = context.bot.do_api_request.await_args.kwargs["api_kwargs"]
    photo, details = data["rich_message"]["blocks"]
    assert photo == {"type": "photo", "photo": {"type": "photo", "media": "photo"}}
    assert details["summary"] == "Развернуть описание"
    assert data["reply_markup"] is None
    sender.state_store.update_cached_telegram_file_ids.assert_called_once_with(
        request.chat_id, request.normalized_url, ["full"]
    )
    context.bot.send_photo.assert_not_awaited()


@pytest.mark.asyncio
async def test_album_sends_one_action_after_all_groups_and_tolerates_failure():
    sender, request, context = setup_delivery()
    request.language_code = "en"
    info = VideoInfo(
        Path("x"),
        "",
        description="x" * 1400,
        media_items=[
            MediaItem(Path("x"), "photo", telegram_file_id=str(i)) for i in range(14)
        ],
    )
    context.bot.send_message.side_effect = BadRequest("reply missing")
    await sender.send_media(context, request, info)
    assert context.bot.send_media_group.await_count == 2
    context.bot.send_message.assert_awaited_once()
    button = context.bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[
        0
    ][0]
    assert button.text == "Read full caption"
    assert (
        sender.full_captions.get(button.callback_data.split(":")[1]).text
        == info.description
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("title", ["", "x" * 1017])
async def test_caption_button_hidden_when_full_caption_fits(title):
    sender, request, context = setup_delivery()
    info = VideoInfo(
        Path("x"),
        title,
        media_items=[MediaItem(Path("x"), "photo", telegram_file_id="id")],
    )
    await sender.send_media(context, request, info)
    assert context.bot.send_photo.await_args.kwargs["reply_markup"] is None


@pytest.mark.asyncio
async def test_caption_expiry_and_bounded_retention(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(caption_actions, "monotonic", lambda: clock[0])
    store = caption_actions.FullCaptions(30, capacity=1)
    first = store.button("first", 1, 1, "en").callback_data
    second = store.button("second", 1, 1, "en").callback_data
    assert store.get(first.split(":")[1]) is None
    assert store.get(second.split(":")[1]).text == "second"
    clock[0] = 30.0
    query = SimpleNamespace(data=second, answer=AsyncMock())
    await caption_actions.full_caption_callback(
        SimpleNamespace(
            media_sender=SimpleNamespace(full_captions=store),
            _language_for_update=lambda _: "en",
        ),
        SimpleNamespace(callback_query=query),
        None,
    )
    query.answer.assert_awaited_with("This caption has expired.", show_alert=True)


@pytest.mark.asyncio
async def test_partial_caption_failure_notifies_without_replaying_chunks():
    sender, request, context = setup_delivery()
    button = sender.full_captions.button(
        "x" * 10000, request.chat_id, request.user_id, "en"
    )
    service = SimpleNamespace(
        media_sender=sender,
        _language_for_update=lambda _: "en",
        _consume_user_rate_limit=lambda *a, **kw: {"allowed": True},
    )
    query = SimpleNamespace(
        data=button.callback_data,
        from_user=SimpleNamespace(id=request.user_id),
        message=SimpleNamespace(message_id=9),
        answer=AsyncMock(),
    )
    update = SimpleNamespace(
        callback_query=query, effective_chat=SimpleNamespace(id=request.chat_id)
    )
    context.bot.send_message.side_effect = [None, BadRequest("failed"), None]
    await caption_actions.full_caption_callback(service, update, context)
    calls = context.bot.send_message.await_args_list
    assert len(calls) == 3
    assert (
        calls[2].kwargs["text"]
        == "Could not send the entire caption. Tap Read full caption to try again."
    )
