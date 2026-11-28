import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.instagram_video_bot.services.telegram import clip_actions as clips
from src.instagram_video_bot.services.telegram_bot import TelegramBot
from src.instagram_video_bot.services.state_store import StateStore


@pytest.fixture
def flow(tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"video")
    url = "https://www.instagram.com/reel/example/"
    store = StateStore(tmp_path / "state.db")
    store.create_job("job", 7, url, "instagram", "completed")
    store.create_request("req", "job", 7, 3, "Alice", "instagram", url, "completed")
    store.save_cached_result(
        7,
        url,
        "instagram",
        "example",
        [{"file_path": str(source), "media_type": "video", "duration": 45}],
        60,
    )
    bot = TelegramBot(state_store=store)
    chat = SimpleNamespace(id=7)
    user = SimpleNamespace(id=3, language_code="en")
    query = SimpleNamespace(
        data="clip:req",
        message=SimpleNamespace(message_id=99),
        from_user=user,
        answer=AsyncMock(),
    )
    update = SimpleNamespace(
        callback_query=query, effective_chat=chat, effective_user=user
    )
    telegram = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=100)),
        send_video=AsyncMock(),
    )
    tasks = []

    def create_task(coroutine):
        task = asyncio.create_task(coroutine)
        tasks.append(task)
        return task

    context = SimpleNamespace(
        bot=telegram,
        application=SimpleNamespace(
            create_task=Mock(side_effect=create_task), tasks=tasks
        ),
    )
    msg = SimpleNamespace(
        text="0:05–0:15",
        message_id=101,
        reply_to_message=SimpleNamespace(message_id=100),
    )
    reply = SimpleNamespace(message=msg, effective_chat=chat, effective_user=user)
    return bot, context, update, reply, source


@pytest.mark.asyncio
async def test_range_and_delivery(flow, monkeypatch):
    bot, context, update, reply, source = flow
    outputs = []

    async def convert(input_path, output, start, end):
        assert (input_path, start, end) == (source, 5, 15)
        outputs.append(output)
        output.write_bytes(b"clip")

    monkeypatch.setattr(clips, "convert_video_clip", convert)
    await clips.clip_callback(bot, update, context)
    assert context.bot.send_message.await_args.kwargs["reply_markup"].force_reply
    reply.message.text = "0:10-0:46"
    assert await clips.handle_clip_reply(bot, reply, context)
    assert not context.application.create_task.called
    reply.message.text = "0:05–0:15"
    assert await clips.handle_clip_reply(bot, reply, context)
    await context.application.tasks[0]
    assert context.bot.send_video.await_args.kwargs["reply_to_message_id"] == 101
    assert len(outputs) == 1 and not outputs[0].exists() and source.exists()
    assert not await clips.handle_clip_reply(bot, reply, context)


@pytest.mark.asyncio
async def test_ownership_and_expiry(flow):
    bot, context, update, reply, source = flow
    update.callback_query.from_user.id = 2
    await clips.clip_callback(bot, update, context)
    assert not context.bot.send_message.called
    update.callback_query.from_user.id = 3
    await clips.clip_callback(bot, update, context)
    reply.effective_user = SimpleNamespace(id=2)
    assert not await clips.handle_clip_reply(bot, reply, context)
    reply.effective_user = update.effective_user
    source.unlink()
    assert await clips.handle_clip_reply(bot, reply, context)
    assert "again" in context.bot.send_message.await_args.kwargs["text"]
    assert not context.application.create_task.called


@pytest.mark.asyncio
async def test_rate_limit(flow, monkeypatch):
    bot, context, update, reply, _ = flow
    await clips.clip_callback(bot, update, context)
    rate = Mock(return_value={"allowed": False, "retry_after_seconds": 20})
    monkeypatch.setattr(bot, "_consume_user_rate_limit", rate)
    assert await clips.handle_clip_reply(bot, reply, context)
    rate.assert_called_once_with(3, source="clip")
    assert "Too many requests" in context.bot.send_message.await_args.kwargs["text"]
    assert not context.application.create_task.called


@pytest.mark.parametrize(
    "text",
    ["0:20-0:19", "0:00-1:01", "8:60-9:01", "-1-5", "0:00-0:00", "www.example.com"],
)
def test_invalid_ranges(text):
    assert clips.parse_clip_range(text) is None


@pytest.mark.asyncio
async def test_group_prompt_only_targets_requester(flow):
    bot, context, update, _, _ = flow
    update.effective_chat.type = "supergroup"
    update.effective_user.first_name = "Ann <A>"
    await clips.clip_callback(bot, update, context)
    kwargs = context.bot.send_message.await_args.kwargs
    assert kwargs["reply_markup"].selective
    assert "tg://user?id=3" in kwargs["text"] and "Ann &lt;A&gt;" in kwargs["text"]


@pytest.mark.asyncio
async def test_missing_duration_probe_and_prompt_expiry(flow, monkeypatch):
    bot, context, update, reply, source = flow
    item = {"media_type": "video", "file_path": str(source)}
    probe = Mock(return_value=SimpleNamespace(duration=4.85))
    monkeypatch.setattr(clips, "_cached_video", lambda *args: item)
    monkeypatch.setattr(clips, "probe_video_metadata", probe)
    monkeypatch.setattr(clips, "PROMPT_TTL_SECONDS", -1)
    update.effective_user.language_code = "ru"
    await clips.clip_callback(bot, update, context)
    probe.assert_called_once_with(source)
    assert await clips.handle_clip_reply(bot, reply, context)
    assert "недоступен" in context.bot.send_message.await_args.kwargs["text"]
    assert not context.application.create_task.called


@pytest.mark.asyncio
async def test_conversion_failure_cleans_files_and_allows_retry(flow, monkeypatch):
    bot, context, update, reply, _ = flow
    outputs = []

    async def fail(source, output, *args):
        output.write_bytes(b"partial")
        outputs.append(output)
        raise OSError("conversion failed")

    monkeypatch.setattr(clips, "convert_video_clip", fail)
    await clips.clip_callback(bot, update, context)
    assert await clips.handle_clip_reply(bot, reply, context)
    await context.application.tasks[0]
    assert not outputs[0].exists()
    assert not bot._active_clip_requests
    assert "Could not prepare" in context.bot.send_message.await_args.kwargs["text"]


@pytest.mark.asyncio
async def test_provider_link_in_clip_reply_reaches_normal_intake(flow):
    bot, context, update, reply, _ = flow
    await clips.clip_callback(bot, update, context)
    reply.message.text = "Next: https://www.instagram.com/reel/example/"
    bot.request_intake.handle_message = AsyncMock()
    await bot.handle_message(reply, context)
    bot.request_intake.handle_message.assert_awaited_once_with(reply, context)
    assert bot._clip_prompts
    assert not context.application.create_task.called
