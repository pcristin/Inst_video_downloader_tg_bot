"""Exercise actual PTB request serialization without contacting Telegram."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telegram.error import NetworkError
from telegram.ext import ExtBot
from telegram.request import BaseRequest

from src.instagram_video_bot.config.settings import settings
from src.instagram_video_bot.services.download_models import (
    DownloadError,
    MediaItem,
    VideoInfo,
)
from src.instagram_video_bot.services.state_store import StateStore
from src.instagram_video_bot.services.telegram import clip_actions
from src.instagram_video_bot.services.telegram_bot import (
    TelegramBot,
    _inline_media_cache_key,
)
from src.instagram_video_bot.services.telegram_media_sender import TelegramMediaSender

URL = "https://www.instagram.com/reel/abc/"
CAPTION = ("🥞 <ingredients> & instructions\n" * 40).ljust(1388, "x")
VIDEO = {
    "type": "video",
    "media": "existing-id",
    "width": 720,
    "height": 1280,
    "duration": 115,
    "supports_streaming": True,
}


class RecordingRequest(BaseRequest):
    read_timeout = 1

    def __init__(self):
        self.calls = []
        self.rich_error = None

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data, **kwargs):
        endpoint = url.rsplit("/", 1)[1]
        form = request_data.json_parameters
        self.calls.append((endpoint, form, request_data.multipart_data))
        if "rich_message" in form and self.rich_error:
            if self.rich_error == "timeout":
                raise NetworkError("response lost")
            return (
                400,
                b'{"ok":false,"error_code":400,"description":"Bad Request: unsupported rich message"}',
            )
        if endpoint == "sendRichMessage":
            result = {
                "rich_message": {
                    "blocks": [{"type": "video", "video": {"file_id": "returned-id"}}]
                }
            }
        elif endpoint in {"sendVideo", "sendAnimation"}:
            result = {
                "message_id": 1,
                "date": 0,
                "chat": {"id": 1, "type": "private"},
                "video" if endpoint == "sendVideo" else "animation": {
                    "file_id": "existing-id",
                    "file_unique_id": "unique",
                    "width": 720,
                    "height": 1280,
                    "duration": 115,
                },
            }
        else:
            result = True
        return 200, json.dumps({"ok": True, "result": result}).encode()


@pytest.fixture
def delivery(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "TEMP_DIR", tmp_path)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(settings, "INLINE_STORAGE_CHAT_ID", -100)
    monkeypatch.setattr(settings, "TELEGRAM_LOCAL_MODE", False)
    monkeypatch.setattr(settings, "RESULT_CACHE_ENABLED", True)
    transport = RecordingRequest()
    api = ExtBot("123:offline", request=transport, get_updates_request=transport)
    return transport, SimpleNamespace(bot=api)


def direct_request():
    return SimpleNamespace(
        chat_id=-2,
        user_id=4,
        original_message_id=5,
        request_id="id",
        normalized_url=URL,
        language_code="en",
        mark_first_media_sent=Mock(),
        mark_all_media_sent=Mock(),
    )


def video_info(path, caption=CAPTION, file_id="existing-id"):
    item = MediaItem(
        path,
        "video",
        caption=caption,
        duration=114.6,
        width=720,
        height=1280,
        telegram_file_id=file_id,
    )
    return VideoInfo(path, "Short title", description=caption, media_items=[item])


def check_rich_video(form, media="existing-id"):
    video, details = json.loads(form["rich_message"])["blocks"]
    assert video == {"type": "video", "video": {**VIDEO, "media": media}}
    assert details["type"] == "details"
    assert details["summary"] == "Expand description"
    assert not details.get("is_open")
    assert details["blocks"] == [{"type": "paragraph", "text": CAPTION}]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["cached", "cloud", "local"])
async def test_direct_video_keeps_streaming_reply_actions_and_reusable_id(
    delivery, tmp_path, monkeypatch, source
):
    transport, context = delivery
    request = direct_request()
    store = Mock()
    path = tmp_path / "portrait.mp4"
    path.write_bytes(b"video payload")
    monkeypatch.setattr(settings, "TELEGRAM_LOCAL_MODE", source == "local")
    info = video_info(path, file_id="existing-id" if source == "cached" else None)

    await TelegramMediaSender(store).send_media(context, request, info)

    ((endpoint, form, files),) = transport.calls
    assert endpoint == "sendRichMessage"
    assert form["chat_id"] == "-2"
    assert json.loads(form["reply_parameters"])["message_id"] == 5
    keyboard = json.loads(form["reply_markup"])["inline_keyboard"]
    assert [[b["callback_data"] for b in row] for row in keyboard] == [
        ["audio:id", "clip:id"],
        ["gif:id", "boomerang:id"],
    ]
    if source == "cloud":
        (field,) = files
        assert files[field][1] == b"video payload"
        check_rich_video(form, "attach://" + field)
    else:
        assert not files
        check_rich_video(form, "existing-id" if source == "cached" else path.as_uri())
    store.update_cached_telegram_file_ids.assert_called_once_with(
        -2, URL, ["returned-id"]
    )
    request.mark_all_media_sent.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("local", [False, True])
async def test_animation_serializes_as_cloud_upload_or_shared_path(
    delivery, tmp_path, monkeypatch, local
):
    transport, context = delivery
    monkeypatch.setattr(settings, "TELEGRAM_LOCAL_MODE", local)
    context.bot = ExtBot(
        "123:offline",
        request=transport,
        get_updates_request=transport,
        local_mode=local,
    )
    service = TelegramBot(StateStore(tmp_path / "state.db"))
    source = tmp_path / "original.mp4"
    source.write_bytes(b"source")
    outputs = []

    async def convert(path, output, start, end, *, mode):
        assert mode == clip_actions.ClipMode.BOOMERANG
        outputs.append(output)
        output.write_bytes(b"silent mp4")

    monkeypatch.setattr(clip_actions, "convert_video_clip", convert)
    prompt = clip_actions.ClipPrompt(
        "id", 10, 123, None, clip_actions.ClipMode.BOOMERANG
    )
    await clip_actions._deliver_clip(
        service, context, -2, 5, prompt, source, URL, (0, 3), False
    )
    ((endpoint, form, files),) = transport.calls
    assert endpoint == "sendAnimation"
    assert form["chat_id"] == "-2"
    assert json.loads(form["reply_parameters"])["message_id"] == 5
    if local:
        assert form["animation"] == outputs[0].as_uri()
        assert not files
    else:
        assert files["animation"][1] == b"silent mp4"
    assert source.exists() and not outputs[0].exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", ["rejected", "timeout"])
async def test_direct_rich_retries_only_a_definitive_rejection(
    delivery, tmp_path, error
):
    transport, context = delivery
    transport.rich_error = error
    request = direct_request()
    sender = TelegramMediaSender(Mock())
    send = sender.send_media(context, request, video_info(tmp_path / "missing.mp4"))
    if error == "timeout":
        with pytest.raises(NetworkError):
            await send
        assert [call[0] for call in transport.calls] == ["sendRichMessage"]
        request.mark_all_media_sent.assert_not_called()
    else:
        await send
        assert [call[0] for call in transport.calls] == ["sendRichMessage", "sendVideo"]
        fallback = transport.calls[-1][1]
        assert fallback["video"] == "existing-id"
        assert fallback["supports_streaming"] == "true"
        assert len(fallback["caption"]) <= 1024
        request.mark_all_media_sent.assert_called_once()


def inline_session(store, token):
    store.create_inline_session(
        session_token=token,
        user_id=1,
        original_url=URL,
        normalized_url=URL,
        provider="instagram",
        provider_label="Instagram",
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
    )
    store.attach_inline_message(token, inline_message_id=token + "-message")


@pytest.mark.asyncio
async def test_fresh_and_cached_inline_video_keep_full_text_and_original_id(
    delivery, tmp_path, monkeypatch
):
    transport, context = delivery
    store = StateStore(tmp_path / "test.db")
    service = TelegramBot(state_store=store)
    path = tmp_path / "portrait.mp4"
    path.write_bytes(b"video")
    download = AsyncMock(return_value=video_info(path, file_id=None))
    monkeypatch.setattr(service, "_download_inline_video_with_retries", download)
    for token in ("first", "second"):
        inline_session(store, token)
        await service._deliver_inline_session(
            context, session_token=token, one_time_payment_id=None
        )
        assert store.get_inline_session(token)["status"] == "delivered"
        endpoint, form, files = transport.calls[-1]
        assert endpoint == "editMessageText"
        assert "text" not in form and "reply_markup" not in form and not files
        assert form["inline_message_id"] == token + "-message"
        check_rich_video(form)
    download.assert_awaited_once()
    uploads = [form for endpoint, form, _ in transport.calls if endpoint == "sendVideo"]
    assert len(uploads) == 1 and len(uploads[0]["caption"]) <= 1024
    cached = store.get_inline_cached_media(_inline_media_cache_key("instagram", URL))
    assert cached["media_items"][0]["caption"] == CAPTION


def cache_video(store, key, caption):
    store.save_inline_cached_media(
        cache_key=key,
        provider="instagram",
        normalized_url=URL,
        media_items=[
            dict(
                media_type="video",
                file_id="existing-id",
                caption=caption,
                width=720,
                height=1280,
                duration=114.6,
            )
        ],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("error", ["rejected", "timeout"])
async def test_inline_rich_failure_never_overwrites_a_potential_success(
    delivery, tmp_path, error
):
    transport, context = delivery
    transport.rich_error = error
    store = StateStore(tmp_path / "test.db")
    cache_video(store, _inline_media_cache_key("instagram", URL), CAPTION)
    inline_session(store, "s")
    await TelegramBot(state_store=store)._deliver_inline_session(
        context, session_token="s", one_time_payment_id=None
    )
    assert "rich_message" in transport.calls[1][1]
    if error == "timeout":
        assert len(transport.calls) == 2
        assert store.get_inline_session("s")["status"] == "delivery_unknown"
    else:
        assert len(transport.calls) == 3
        endpoint, form, _ = transport.calls[-1]
        assert endpoint == "editMessageMedia"
        media = json.loads(form["media"])
        assert media.pop("caption") == CAPTION[:1021].rstrip() + "..."
        assert media == VIDEO
        assert store.get_inline_session("s")["status"] == "delivered"


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh", ["short", "success", "unavailable", "mismatched"])
async def test_av2_cache_upgrade_preserves_playable_video(
    delivery, tmp_path, monkeypatch, refresh
):
    transport, context = delivery
    store = StateStore(tmp_path / "test.db")
    old = "short" if refresh == "short" else CAPTION[:1021].rstrip() + "..."
    cache_video(store, "instagram:av2:" + URL, old)
    inline_session(store, "s")
    service = TelegramBot(state_store=store)
    download = AsyncMock(return_value=video_info(tmp_path / "unused.mp4", file_id=None))
    if refresh == "unavailable":
        download.side_effect = DownloadError("no metadata")
    if refresh == "mismatched":
        download.return_value = video_info(tmp_path / "unused.mp4", "different" * 250)
    monkeypatch.setattr(service, "_download_inline_video_with_retries", download)
    await service._deliver_inline_session(
        context, session_token="s", one_time_payment_id=None
    )

    assert store.get_inline_session("s")["status"] == "delivered"
    assert download.await_count == int(refresh != "short")
    assert len(transport.calls) == 2
    if refresh == "success":
        check_rich_video(transport.calls[-1][1])
        upgraded = store.get_inline_cached_media(
            _inline_media_cache_key("instagram", URL)
        )
        assert upgraded["media_items"][0]["caption"] == CAPTION
    else:
        media = json.loads(transport.calls[-1][1]["media"])
        assert media["media"] == "existing-id"
        assert media["caption"] == old


@pytest.mark.asyncio
async def test_direct_cache_keeps_description_when_title_is_short(
    delivery, tmp_path, monkeypatch
):
    from src.instagram_video_bot.services.request_parser import ParsedRequestLink

    transport, context = delivery
    store = StateStore(tmp_path / "test.db")
    service = TelegramBot(state_store=store)
    path = tmp_path / "video.mp4"
    path.write_bytes(b"video")
    info = video_info(path)
    info.media_items[0].caption = None
    fetch = AsyncMock(return_value=info)
    monkeypatch.setattr(
        "src.instagram_video_bot.services.instagram_delivery_race.prepare_instagram_delivery",
        fetch,
    )
    link = ParsedRequestLink(URL, URL, "instagram", "Instagram")
    execute = service._build_job_executor(-2, link, context)
    job = SimpleNamespace(job_id="id", delivery_request_id="req")
    await execute(job)
    cached = await execute(job)
    assert cached.from_cache
    await service.media_sender.send_media(context, direct_request(), cached)
    check_rich_video(transport.calls[-1][1])
    fetch.assert_awaited_once()


@pytest.mark.asyncio
async def test_direct_exact_limit_drops_prefix_before_shortening_text(
    delivery, tmp_path
):
    transport, context = delivery
    info = video_info(tmp_path / "video.mp4", caption="🥞" * 1024)
    info.title = info.description
    await TelegramMediaSender(Mock()).send_media(context, direct_request(), info)
    ((method, form, _),) = transport.calls
    assert method == "sendVideo"
    assert form["caption"] == info.description


@pytest.mark.asyncio
async def test_rejected_rich_upload_rewinds_before_regular_upload(delivery, tmp_path):
    transport, context = delivery
    transport.rich_error = "rejected"
    path = tmp_path / "file.mp4"
    path.write_bytes(b"original bytes")
    await TelegramMediaSender(Mock()).send_media(
        context, direct_request(), video_info(path, file_id=None)
    )
    assert [call[0] for call in transport.calls] == ["sendRichMessage", "sendVideo"]
    assert transport.calls[-1][2]["video"][1] == b"original bytes"
