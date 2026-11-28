"""Telegram clip prompts and timestamp replies for completed direct requests."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from telegram import ForceReply, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes
from telegram.helpers import mention_html

from ...config.settings import settings
from ..chaos_text import ChaosText
from ..clip_conversion import MAX_CLIP_SECONDS, convert_video_clip
from ..download_models import VideoDownloadError
from ..request_parser import RequestParser
from ..media_metadata import probe_video_metadata
from ..telegram_media_files import effective_upload_limit_bytes, media_input
from ..telegram_media_retry import is_ambiguous_telegram_delivery_error

if TYPE_CHECKING:
    from ..telegram_bot import TelegramBot

logger = logging.getLogger(__name__)
PROMPT_TTL_SECONDS = 300
MAX_PENDING_PROMPTS = 1024
_TIMESTAMP = r"(?:[0-9]{1,5}:[0-5][0-9]|[0-9]{1,6})"
_RANGE = re.compile(rf"({_TIMESTAMP})\s*[-–—]\s*({_TIMESTAMP})")


@dataclass(frozen=True)
class ClipPrompt:
    request_id: str
    duration: float
    expires: float


def parse_clip_range(text: str) -> tuple[int, int] | None:
    match = _RANGE.fullmatch(text.strip())
    if not match:
        return None

    def seconds(timestamp: str) -> int:
        minutes, sep, value = timestamp.rpartition(":")
        return int(value) + (60 * int(minutes) if sep else 0)

    start, end = map(seconds, match.groups())
    return (start, end) if 0 < end - start <= MAX_CLIP_SECONDS else None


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
        and query.data.startswith("clip:")
    ):
        return
    ru = bot._language_for_update(update) == "ru"
    request_id = query.data.removeprefix("clip:")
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
    if item is None:
        await query.answer(_expired(ru), show_alert=True)
        return
    await query.answer()
    duration = item.get("duration")
    if not _valid_duration(duration):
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
    text = (
        "Ответьте временем начала и конца, например 0:05–0:15. Максимум 60 секунд."
        if ru
        else "Reply with the start and end times, for example 0:05–0:15. Maximum 60 seconds."
    )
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
        ClipPrompt(request_id, duration, time.monotonic() + PROMPT_TTL_SECONDS),
    )


def _valid_duration(duration: object) -> bool:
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
        not parent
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
    row = bot.state_store.get_request_for_action(prompt.request_id)
    item = None
    if (
        row
        and row["status"] == "completed"
        and row["chat_id"] == chat_id
        and row["user_id"] == user_id
    ):
        item = _cached_video(bot, row)
    if prompt.expires <= time.monotonic() or item is None:
        await context.bot.send_message(
            chat_id=chat_id, text=_expired(ru), reply_to_message_id=msg.message_id
        )
        return True
    interval = parse_clip_range(msg.text)
    if interval is None or interval[1] > prompt.duration:
        text = (
            f"Укажите интервал в пределах видео ({prompt.duration:g} с), например 0:05–0:15. Максимум 60 секунд."
            if ru
            else f"Reply with a range within the video ({prompt.duration:g} s), for example 0:05–0:15. Maximum 60 seconds."
        )
        await _send_prompt(bot, context, chat_id, user_id, msg.message_id, text, prompt)
        return True
    if prompt.request_id in bot._active_clip_requests:
        text = "Клип уже готовится." if ru else "A clip is already being prepared."
    else:
        limit = bot._consume_user_rate_limit(user_id, source="clip")
        if limit["allowed"]:
            bot._active_clip_requests.add(prompt.request_id)
            context.application.create_task(
                _deliver_clip(
                    bot,
                    context,
                    chat_id,
                    msg.message_id,
                    prompt.request_id,
                    Path(item["file_path"]),
                    interval,
                    ru,
                )
            )
            return True
        text = ChaosText.rate_limited(limit["retry_after_seconds"], language)
    await context.bot.send_message(
        chat_id=chat_id, reply_to_message_id=msg.message_id, text=text
    )
    return True


async def _deliver_clip(
    bot, context, chat_id, message_id, request_id, source, interval, ru
):
    try:
        async with bot._audio_conversion_semaphore:
            with tempfile.TemporaryDirectory(
                prefix="bot-clip-", dir=settings.TEMP_DIR
            ) as directory:
                output = Path(directory) / "clip.mp4"
                await convert_video_clip(source, output, *interval)
                with media_input(
                    output,
                    local_mode=settings.TELEGRAM_LOCAL_MODE,
                    max_upload_bytes=effective_upload_limit_bytes(
                        settings.TELEGRAM_LOCAL_MODE, settings.TELEGRAM_MAX_UPLOAD_BYTES
                    ),
                    shared_root=settings.TEMP_DIR,
                ) as video:
                    await context.bot.send_video(
                        chat_id=chat_id,
                        video=video,
                        **bot.media_sender._telegram_media_timeout_kwargs(),
                        supports_streaming=True,
                        reply_to_message_id=message_id,
                    )
    except (OSError, TelegramError, VideoDownloadError) as error:
        logger.warning("Clip failed for request %s: %s", request_id, error)
        if is_ambiguous_telegram_delivery_error(error):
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
    finally:
        bot._active_clip_requests.discard(request_id)
