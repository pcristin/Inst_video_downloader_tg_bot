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

    async def convert(input_path, output, start, end, *, mode):
        assert mode == clips.ClipMode.CLIP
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

    async def fail(source, output, *args, **kwargs):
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


@pytest.mark.asyncio
@pytest.mark.parametrize("local,language", [(True, "ru"), (False, "en")])
@pytest.mark.parametrize("rich", [False, True])
async def test_trim_delivered_video_without_cache(
    flow, monkeypatch, local, language, rich
):
    from datetime import timedelta
    from telegram import Message
    from src.instagram_video_bot.services.download_models import MediaItem, VideoInfo

    bot, context, update, reply, source = flow
    bot.state_store.invalidate_cached_result(
        7, "https://www.instagram.com/reel/example/"
    )
    source.unlink()
    update.effective_user.language_code = language
    if rich:
        update.callback_query.message = Message.de_json(
            {
                "message_id": 99,
                "date": 0,
                "chat": {"id": 7, "type": "private"},
                "rich_message": {
                    "blocks": [
                        {
                            "type": "video",
                            "video": {
                                "file_id": "delivered",
                                "file_unique_id": "unique",
                                "width": 720,
                                "height": 1280,
                                "duration": 75,
                            },
                        },
                        {
                            "type": "details",
                            "summary": "Expand description",
                            "blocks": [],
                        },
                    ]
                },
            },
            None,
        )
    else:
        update.callback_query.message.video = SimpleNamespace(
            file_id="delivered", duration=timedelta(seconds=75)
        )
    monkeypatch.setattr(clips.settings, "TELEGRAM_LOCAL_MODE", local)
    paths = []
    bot._audio_conversion_semaphore = asyncio.Semaphore(1)
    bot._clip_job_semaphore = asyncio.Semaphore(1)

    def check_recovery_slot():
        assert bot._clip_job_semaphore.locked()
        assert not bot._audio_conversion_semaphore.locked()

    async def fetch_provider(_self, url, directory):
        check_recovery_slot()
        assert url == "https://www.instagram.com/reel/example/"
        path = directory / "video.mp4"
        path.write_bytes(b"provider")
        return VideoInfo(path, "", media_items=[MediaItem(path, "video")])

    async def download(path):
        check_recovery_slot()
        path.write_bytes(b"telegram")
        return path

    async def send_video(**kwargs):
        assert bot._clip_job_semaphore.locked()
        assert not bot._audio_conversion_semaphore.locked()

    context.bot.send_video.side_effect = send_video
    context.bot.get_file = AsyncMock(
        return_value=SimpleNamespace(download_to_drive=download)
    )
    monkeypatch.setattr(clips.VideoDownloader, "download_video", fetch_provider)

    async def convert(path, output, start, end, *, mode):
        assert mode == clips.ClipMode.CLIP
        assert bot._audio_conversion_semaphore.locked()
        assert bot._clip_job_semaphore.locked()
        assert path.read_bytes() == (b"provider" if local else b"telegram")
        assert (start, end) == (12, 25)
        paths.append(path)
        output.write_bytes(b"clip")

    monkeypatch.setattr(clips, "convert_video_clip", convert)
    await bot.clip_action_callback_handler(update, context)
    prompt = context.bot.send_message.await_args.kwargs["text"]
    assert all(value in prompt for value in ["0:12–0:25", "1:15", "1:00"])
    assert ("Какой фрагмент" if local else "Which part") in prompt
    context.bot.get_file.assert_not_awaited()
    reply.message.text = "0:12–0:25"
    notice_sent = asyncio.Event()

    async def report_preparation(**kwargs):
        notice_sent.set()

    context.bot.send_message.side_effect = report_preparation
    async with bot._clip_job_semaphore:
        await bot.handle_message(reply, context)
        await asyncio.wait_for(notice_sent.wait(), timeout=2)
        context.bot.get_file.assert_not_awaited()
        context.bot.send_video.assert_not_awaited()
    await context.application.tasks[0]
    context.bot.send_video.assert_awaited_once()
    assert (
        "Готовлю видео" if local else "Preparing the video"
    ) in context.bot.send_message.await_args.kwargs["text"]
    assert len(paths) == 1 and not paths[0].exists()
    assert not bot._clip_job_semaphore.locked()
    if local:
        context.bot.get_file.assert_not_awaited()
    else:
        context.bot.get_file.assert_awaited_once_with("delivered")


@pytest.mark.asyncio
async def test_unavailable_telegram_file_rechecks_provider_media(tmp_path, monkeypatch):
    from telegram.error import BadRequest
    from src.instagram_video_bot.services.download_models import (
        MediaItem,
        VideoInfo,
        VideoDownloadError,
    )

    monkeypatch.setattr(clips.settings, "TELEGRAM_LOCAL_MODE", False)
    telegram = SimpleNamespace(
        get_file=AsyncMock(side_effect=BadRequest("File is too big"))
    )
    photo = MediaItem(tmp_path / "image.jpg", "photo")
    download = AsyncMock(
        return_value=VideoInfo(photo.file_path, "", media_items=[photo])
    )
    monkeypatch.setattr(clips.VideoDownloader, "download_video", download)
    with pytest.raises(VideoDownloadError, match="single video"):
        await clips._recover_source(
            telegram,
            "sent-video-id",
            "https://www.instagram.com/reel/example/",
            tmp_path / "source",
        )
    download.assert_awaited_once()


@pytest.mark.asyncio
async def test_uncached_source_produces_playable_clip(flow, monkeypatch, tmp_path):
    import shutil
    import subprocess

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools unavailable")

    bot, context, update, reply, source = flow
    source.unlink()
    update.callback_query.message.video = SimpleNamespace(
        file_id="delivered", duration=4
    )
    monkeypatch.setattr(clips.settings, "TELEGRAM_LOCAL_MODE", False)
    recovered_paths = []

    async def download(path):
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=s=32x32:d=4",
                str(path),
            ],
            check=True,
        )
        recovered_paths.append(path)
        return path

    async def inspect_upload(**kwargs):
        duration = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "csv=p=0",
                kwargs["video"].name,
            ]
        )
        assert float(duration) == pytest.approx(2, abs=0.1)

    context.bot.get_file = AsyncMock(
        return_value=SimpleNamespace(download_to_drive=download)
    )
    context.bot.send_video.side_effect = inspect_upload
    await bot.clip_action_callback_handler(update, context)
    assert "0:00–0:04" in context.bot.send_message.await_args.kwargs["text"]
    reply.message.text = "0:01–0:03"
    await bot.handle_message(reply, context)
    await context.application.tasks[0]
    context.bot.send_video.assert_awaited_once()
    assert len(recovered_paths) == 1 and not recovered_paths[0].exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,language,label", [("gif", "en", "GIF"), ("boomerang", "ru", "Бумеранг")]
)
async def test_animation_prompt_retries_and_delivers(
    flow, monkeypatch, mode, language, label
):
    bot, context, update, reply, source = flow
    update.callback_query.data = f"{mode}:req"
    update.effective_user.language_code = language
    outputs = []

    async def convert(path, output, start, end, *, mode):
        assert path == source
        assert (start, end) == (5, 8)
        assert mode.value == update.callback_query.data.split(":")[0]
        output.write_bytes(b"animation")
        outputs.append(output)

    async def send_animation(**kwargs):
        assert kwargs["reply_to_message_id"] == 101
        assert kwargs["chat_id"] == 7
        assert kwargs["animation"].read() == b"animation"

    monkeypatch.setattr(clips, "convert_video_clip", convert)
    monkeypatch.setattr(clips.settings, "TELEGRAM_LOCAL_MODE", False)
    context.bot.send_animation = AsyncMock(side_effect=send_animation)
    rate = Mock(return_value={"allowed": True})
    monkeypatch.setattr(bot, "_consume_user_rate_limit", rate)
    await bot.clip_action_callback_handler(update, context)
    prompt = context.bot.send_message.await_args.kwargs
    assert label in prompt["text"] and "0:06" in prompt["text"]
    assert prompt["reply_markup"].selective
    # The initial reply covers ten seconds. Keep the mode on a shorter retry.
    assert await clips.handle_clip_reply(bot, reply, context)
    assert label in context.bot.send_message.await_args.kwargs["text"]
    assert not context.application.tasks
    rate.assert_not_called()
    reply.message.text = "0:05"
    await bot.handle_message(reply, context)
    await context.application.tasks[0]
    rate.assert_called_once_with(3, source=mode)
    context.bot.send_animation.assert_awaited_once()
    context.bot.send_video.assert_not_awaited()
    assert not outputs[0].exists() and source.exists()
    assert not bot._active_clip_requests


@pytest.mark.asyncio
async def test_animation_rejects_another_requester(flow):
    bot, context, update, _, _ = flow
    update.callback_query.data = "gif:req"
    update.callback_query.from_user.id = 9
    await bot.clip_action_callback_handler(update, context)
    assert update.callback_query.answer.await_args.kwargs["show_alert"]
    assert not bot._clip_prompts
    context.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_animation_cannot_race_trim_for_same_request(flow, monkeypatch):
    bot, context, update, reply, _ = flow
    update.callback_query.data = "boomerang:req"
    await bot.clip_action_callback_handler(update, context)
    bot._active_clip_requests.add("req")
    reply.message.text = "42-45"
    rate = Mock()
    monkeypatch.setattr(bot, "_consume_user_rate_limit", rate)
    assert await clips.handle_clip_reply(bot, reply, context)
    assert "already" in context.bot.send_message.await_args.kwargs["text"]
    rate.assert_not_called()
    assert not context.application.tasks


@pytest.mark.parametrize(
    "text, expected",
    [
        ("0", (0, 3)),
        ("44", (44, 45)),
        ("39—45", (39, 45)),
        ("0:45", None),
        ("39–46", None),
        ("0:60", None),
        ("", None),
    ],
)
def test_animation_accepts_only_bounded_ranges_and_start_times(text, expected):
    assert clips.parse_clip_range(text, clips.ClipMode.GIF, 45) == expected


@pytest.mark.asyncio
async def test_ambiguous_animation_is_not_retried_and_frees_slot(flow, monkeypatch):
    from telegram.error import TimedOut

    bot, context, update, reply, _ = flow
    update.callback_query.data = "gif:req"
    await bot.clip_action_callback_handler(update, context)
    outputs = []

    async def convert(path, output, *args, **kwargs):
        output.write_bytes(b"silent mp4")
        outputs.append(output)

    context.bot.send_animation = AsyncMock(side_effect=TimedOut("response lost"))
    monkeypatch.setattr(clips, "convert_video_clip", convert)
    reply.message.text = "5"
    assert await clips.handle_clip_reply(bot, reply, context)
    await context.application.tasks[0]
    context.bot.send_animation.assert_awaited_once()
    context.bot.send_video.assert_not_awaited()
    assert "Check the chat" in context.bot.send_message.await_args.kwargs["text"]
    assert not bot._active_clip_requests and not outputs[0].exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "during_conversion", [False, True], ids=["before-start", "in-flight"]
)
async def test_cancelled_animation_releases_slots_and_allows_retry(
    flow, monkeypatch, during_conversion
):
    bot, context, update, reply, source = flow
    update.callback_query.data = "boomerang:req"
    reply.message.text = "2–4"
    bot._clip_job_semaphore = asyncio.Semaphore(1)
    bot._audio_conversion_semaphore = asyncio.Semaphore(1)
    context.bot.send_animation = AsyncMock()
    converting = asyncio.Event()
    outputs = []

    async def convert(path, output, *args, **kwargs):
        outputs.append(output)
        output.write_bytes(b"animation")
        if during_conversion and not converting.is_set():
            converting.set()
            await asyncio.Event().wait()

    async def start():
        await bot.clip_action_callback_handler(update, context)
        assert await clips.handle_clip_reply(bot, reply, context)
        assert "req" in bot._active_clip_requests
        return context.application.tasks[-1]

    monkeypatch.setattr(clips, "convert_video_clip", convert)
    task = await start()
    if during_conversion:
        await asyncio.wait_for(converting.wait(), timeout=2)
        assert bot._clip_job_semaphore.locked()
        assert bot._audio_conversion_semaphore.locked()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not bot._clip_job_semaphore.locked()
    assert not bot._audio_conversion_semaphore.locked()
    assert not bot._active_clip_requests
    assert len(outputs) == int(during_conversion)
    assert all(not path.exists() for path in outputs)
    context.bot.send_animation.assert_not_awaited()

    retry = await start()
    await asyncio.wait_for(retry, timeout=2)
    context.bot.send_animation.assert_awaited_once()
    assert source.exists() and not outputs[-1].exists()
    assert not bot._active_clip_requests


@pytest.mark.asyncio
async def test_expired_source_without_telegram_id_does_not_use_quota(flow, monkeypatch):
    bot, context, update, reply, source = flow
    rate = Mock(return_value={"allowed": True})
    monkeypatch.setattr(bot, "_consume_user_rate_limit", rate)
    await bot.clip_action_callback_handler(update, context)
    source.unlink()
    assert await clips.handle_clip_reply(bot, reply, context)
    rate.assert_not_called()
    assert not context.application.tasks


@pytest.mark.asyncio
async def test_animation_uses_recovered_source_after_cache_expiry(flow, monkeypatch):
    bot, context, update, reply, source = flow
    update.callback_query.message.video = SimpleNamespace(
        file_id="delivered", duration=45
    )
    update.callback_query.data = "gif:req"
    await bot.clip_action_callback_handler(update, context)
    source.unlink()
    recovered = []

    async def download(path):
        path.write_bytes(b"original")
        recovered.append(path)
        return path

    async def convert(path, output, start, end, *, mode):
        assert path.read_bytes() == b"original"
        assert (start, end, mode) == (10, 14, clips.ClipMode.GIF)
        output.write_bytes(b"gif")

    monkeypatch.setattr(clips.settings, "TELEGRAM_LOCAL_MODE", False)
    monkeypatch.setattr(clips, "convert_video_clip", convert)
    context.bot.get_file = AsyncMock(
        return_value=SimpleNamespace(download_to_drive=download)
    )
    context.bot.send_animation = AsyncMock()
    reply.message.text = "10-14"
    assert await clips.handle_clip_reply(bot, reply, context)
    await context.application.tasks[0]
    context.bot.get_file.assert_awaited_once_with("delivered")
    context.bot.send_animation.assert_awaited_once()
    assert not recovered[0].exists()
