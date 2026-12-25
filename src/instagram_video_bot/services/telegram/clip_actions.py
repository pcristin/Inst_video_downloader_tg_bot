"""Telegram clip prompts and timestamp replies for completed direct requests."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import tempfile
import time
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, TypeGuard

from telegram import ForceReply, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes
from telegram.helpers import mention_html

from ...config.settings import settings
from ..chaos_text import ChaosText
from ..clip_conversion import ClipMode, convert_video_clip
from ..download_models import VideoDownloadError
from ..media_metadata import probe_video_metadata
from ..request_parser import RequestParser
from ..telegram_media_files import effective_upload_limit_bytes, media_input
from ..telegram_media_retry import is_ambiguous_telegram_delivery_error
from ..video_downloader import VideoDownloader
from .rich_media import rich_attachment

if TYPE_CHECKING:
    from ..telegram_bot import TelegramBot

logger = logging.getLogger(__name__)
PROMPT_TTL_SECONDS = 300
MAX_PENDING_PROMPTS = 1024
_TIMESTAMP = r"(?:[0-9]{1,5}:[0-5][0-9]|[0-9]{1,6})"
_RANGE = re.compile(rf"({_TIMESTAMP})\s*[-–—]\s*({_TIMESTAMP})")
DEFAULT_ANIMATION_SECONDS = 3


@dataclass(frozen=True)
class ClipPrompt:
    request_id: str
    duration: float
    expires: float
    file_id: str | None
    mode: ClipMode


def _seconds(timestamp: str) -> int:
    minutes, sep, value = timestamp.rpartition(":")
    return int(value) + (60 * int(minutes) if sep else 0)


def parse_clip_range(
    text: str, mode: ClipMode = ClipMode.CLIP, duration: float | None = None
) -> tuple[int, int] | None:
    text = text.strip()
    if match := _RANGE.fullmatch(text):
        start, end = map(_seconds, match.groups())
    elif (
        mode != ClipMode.CLIP
        and duration is not None
        and re.fullmatch(_TIMESTAMP, text)
    ):
        start = _seconds(text)
        end = min(start + DEFAULT_ANIMATION_SECONDS, int(duration))
    else:
        return None
    if duration is not None and end > duration:
        return None
    return (start, end) if 0 < end - start <= mode.max_seconds else None


def _expired(ru: bool) -> str:
    if ru:
        return "Клип больше недоступен. Отправьте ссылку ещё раз."
    return "This clip is no longer available. Send the link again."


def _cached_video(bot: TelegramBot, row):
    cached = bot.state_store.get_cached_result(
        row["chat_id"], row["job_normalized_url"]
    )
    if cached and len(cached.media_items) == 1:
        item = cached.media_items[0]
        if item.get("media_type") == "video" and item.get("file_path"):
            if Path(item["file_path"]).is_file():
                return item
    return None


async def clip_callback(
    bot: TelegramBot, update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    chat = update.effective_chat
    if not (
        query
        and query.message
        and query.from_user
        and chat
        and isinstance(query.data, str)
    ):
        return
    action, _, request_id = query.data.partition(":")
    if not request_id:
        return
    try:
        mode = ClipMode(action)
    except ValueError:
        return
    ru = bot._language_for_update(update) == "ru"
    row = bot.state_store.get_request_for_action(request_id)
    if not row or row["status"] != "completed" or request_id.startswith("inline:"):
        await query.answer(_expired(ru), show_alert=True)
        return
    if row["chat_id"] != chat.id or row["user_id"] != query.from_user.id:
        text = (
            "Это действие относится к другому запросу."
            if ru
            else "This action belongs to another request."
        )
        await query.answer(text, show_alert=True)
        return
    item = _cached_video(bot, row)
    video = getattr(query.message, "video", None)
    rich_video = (
        rich_attachment(getattr(query.message, "api_kwargs", {}), "video") or {}
    )
    file_id = video.file_id if video else rich_video.get("file_id")
    if item is None and not file_id:
        await query.answer(_expired(ru), show_alert=True)
        return
    await query.answer()
    duration = item.get("duration") if item else None
    if not _valid_duration(duration):
        duration = video.duration if video else rich_video.get("duration")
        if isinstance(duration, timedelta):
            duration = duration.total_seconds()
    if not _valid_duration(duration) and item:
        async with bot._audio_conversion_semaphore:
            metadata = await asyncio.to_thread(
                probe_video_metadata, Path(item["file_path"])
            )
        duration = metadata.duration
    if not _valid_duration(duration):
        text = (
            "Не удалось определить длительность видео."
            if ru
            else "Could not read the video duration."
        )
        await context.bot.send_message(
            chat_id=chat.id, text=text, reply_to_message_id=query.message.message_id
        )
        return
    if duration < 1:
        await context.bot.send_message(
            chat_id=chat.id,
            reply_to_message_id=query.message.message_id,
            text=(
                "Видео короче одной секунды."
                if ru
                else "This video is under one second long."
            ),
        )
        return
    text = _range_prompt(duration, ru, mode)
    if getattr(chat, "type", None) in {"group", "supergroup"}:
        mention = mention_html(query.from_user.id, query.from_user.first_name)
        text = f"{mention}, {text}"
    await _send_prompt(
        bot,
        context,
        chat.id,
        query.from_user.id,
        query.message.message_id,
        text,
        ClipPrompt(
            request_id,
            duration,
            time.monotonic() + PROMPT_TTL_SECONDS,
            file_id,
            mode,
        ),
    )


def _range_prompt(duration: float, ru: bool, mode: ClipMode) -> str:
    def stamp(seconds: int) -> str:
        return f"{seconds // 60}:{seconds % 60:02d}"

    length = int(duration)
    maximum = stamp(min(mode.max_seconds, length))
    if mode != ClipMode.CLIP:
        seconds = min(DEFAULT_ANIMATION_SECONDS, length)
        start = 5 if length >= 5 + seconds else 0
        example = f"{stamp(start)}–{stamp(start + seconds)}"
        if ru:
            title = (
                "🪃 Бумеранг — вперёд и назад без звука."
                if mode == ClipMode.BOOMERANG
                else "🎞 GIF — по кругу без звука."
            )
            return (
                f"{title} Видео длится {stamp(length)}.\n"
                f"Ответь временем начала, например {stamp(start)} (до {seconds} сек.), "
                f"или укажи интервал {example}. Длина фрагмента — до {maximum}."
            )
        title = (
            "🪃 Boomerang plays forward and back without sound."
            if mode == ClipMode.BOOMERANG
            else "🎞 GIF loops without sound."
        )
        return (
            f"{title} The video is {stamp(length)} long.\n"
            f"Reply with a start time like {stamp(start)} for up to {seconds}s, "
            f"or a range like {example}. The segment can be up to {maximum} long."
        )
    start, end = (12, 25) if length >= 25 else (0, min(length, 10))
    example = f"{stamp(start)}–{stamp(end)}"
    if ru:
        return f"Какой фрагмент оставить? Ответьте, например, {example}. Длина видео — {stamp(length)}, максимум для фрагмента — {maximum}."
    return f"Which part should I keep? Reply with a range like {example}. Video length: {stamp(length)}. Maximum clip length: {maximum}."


def _valid_duration(duration: object) -> TypeGuard[float]:
    return (
        isinstance(duration, (float, int)) and math.isfinite(duration) and duration > 0
    )


async def _send_prompt(bot, context, chat_id, user_id, message_id, text, prompt):
    sent = await context.bot.send_message(
        chat_id=chat_id,
        text=text,
        reply_to_message_id=message_id,
        reply_markup=ForceReply(selective=True),
        parse_mode="HTML",
    )
    pending = bot._clip_prompts
    now = time.monotonic()
    for key, previous in list(pending.items()):
        if previous.expires <= now:
            del pending[key]
    if len(pending) >= MAX_PENDING_PROMPTS:
        del pending[next(iter(pending))]
    pending[(chat_id, user_id, sent.message_id)] = prompt


async def handle_clip_reply(
    bot: TelegramBot, update: Update, context: ContextTypes.DEFAULT_TYPE
) -> bool:
    msg = getattr(update, "message", None)
    parent = getattr(msg, "reply_to_message", None)
    if (
        msg is None
        or not parent
        or not getattr(msg, "text", None)
        or not update.effective_chat
        or not update.effective_user
    ):
        return False
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id
    key = (chat_id, user_id, parent.message_id)
    prompt = bot._clip_prompts.get(key)
    if prompt is None or RequestParser.extract_supported_links(msg.text, limit=1):
        return False
    del bot._clip_prompts[key]
    language = bot._language_for_update(update)
    ru = language == "ru"

    async def reply(text: str) -> None:
        await context.bot.send_message(
            chat_id=chat_id, reply_to_message_id=msg.message_id, text=text
        )

    row = bot.state_store.get_request_for_action(prompt.request_id)
    if (
        prompt.expires <= time.monotonic()
        or not row
        or row["status"] != "completed"
        or row["chat_id"] != chat_id
        or row["user_id"] != user_id
    ):
        await reply(_expired(ru))
        return True
    interval = parse_clip_range(msg.text, prompt.mode, prompt.duration)
    if interval is None:
        hint = (
            "Проверь начало и длину фрагмента."
            if ru
            else "Check the start time and length."
        )
        text = hint + "\n" + _range_prompt(prompt.duration, ru, prompt.mode)
        await _send_prompt(bot, context, chat_id, user_id, msg.message_id, text, prompt)
        return True
    if prompt.request_id in bot._active_clip_requests:
        await reply(
            "Клип уже готовится." if ru else "A clip is already being prepared."
        )
        return True
    item = _cached_video(bot, row)
    if item is None and not prompt.file_id:
        await reply(_expired(ru))
        return True
    limit = bot._consume_user_rate_limit(user_id, source=prompt.mode.value)
    if not limit["allowed"]:
        await reply(ChaosText.rate_limited(limit["retry_after_seconds"], language))
        return True

    task = context.application.create_task(
        _deliver_clip(
            bot,
            context,
            chat_id,
            msg.message_id,
            prompt,
            Path(item["file_path"]) if item else None,
            row["job_normalized_url"],
            interval,
            ru,
        )
    )
    # Cancellation can happen before the coroutine has entered its try block.
    bot._active_clip_requests.add(prompt.request_id)
    task.add_done_callback(
        lambda _: bot._active_clip_requests.discard(prompt.request_id)
    )
    return True


async def _recover_source(
    telegram, file_id: str | None, url: str, directory: Path
) -> Path:
    directory.mkdir()
    # The Local Bot API keeps downloaded files in its own private container.
    if file_id and not settings.TELEGRAM_LOCAL_MODE:
        try:
            remote = await telegram.get_file(file_id)
            return await remote.download_to_drive(directory / "original.mp4")
        except TelegramError:
            logger.info(
                "Telegram source unavailable; fetching the original provider link"
            )
    recovered = await VideoDownloader().download_video(url, directory)
    if (
        len(recovered.media_items) != 1
        or recovered.media_items[0].media_type != "video"
    ):
        raise VideoDownloadError("The original link no longer contains a single video")
    return recovered.media_items[0].file_path


async def _deliver_clip(
    bot, context, chat_id, message_id, prompt: ClipPrompt, source, url, interval, ru
):
    request_id = prompt.request_id
    animation = prompt.mode != ClipMode.CLIP
    sending_media = False
    try:
        if source is None or not source.is_file() or bot._clip_job_semaphore.locked():
            await context.bot.send_message(
                chat_id=chat_id,
                reply_to_message_id=message_id,
                text=("Готовлю видео…" if ru else "Preparing the video…"),
            )
        async with bot._clip_job_semaphore:
            with tempfile.TemporaryDirectory(
                prefix="bot-clip-", dir=settings.TEMP_DIR
            ) as directory:
                if source is None or not source.is_file():
                    source = await _recover_source(
                        context.bot, prompt.file_id, url, Path(directory) / "source"
                    )
                output = Path(directory) / "clip.mp4"
                async with bot._audio_conversion_semaphore:
                    await convert_video_clip(
                        source, output, *interval, mode=prompt.mode
                    )
                with media_input(
                    output,
                    local_mode=settings.TELEGRAM_LOCAL_MODE,
                    max_upload_bytes=effective_upload_limit_bytes(
                        settings.TELEGRAM_LOCAL_MODE, settings.TELEGRAM_MAX_UPLOAD_BYTES
                    ),
                    shared_root=settings.TEMP_DIR,
                ) as media:
                    options = dict(
                        chat_id=chat_id,
                        reply_to_message_id=message_id,
                        **bot.media_sender._telegram_media_timeout_kwargs(),
                    )
                    sending_media = True
                    if animation:
                        await context.bot.send_animation(animation=media, **options)
                    else:
                        await context.bot.send_video(
                            video=media, supports_streaming=True, **options
                        )
    except (OSError, TelegramError, VideoDownloadError) as error:
        logger.warning("Clip failed for request %s: %s", request_id, error)
        if sending_media and is_ambiguous_telegram_delivery_error(error):
            text = (
                "Проверьте чат перед повторной отправкой клипа."
                if ru
                else "Check the chat before sending the clip again."
            )
        else:
            text = (
                "Не удалось подготовить клип. Попробуйте ещё раз."
                if ru
                else "Could not prepare the clip. Please try again."
            )
        try:
            await context.bot.send_message(
                chat_id=chat_id, text=text, reply_to_message_id=message_id
            )
        except TelegramError as send_error:
            logger.warning(
                "Clip error message failed for request %s: %s", request_id, send_error
            )
