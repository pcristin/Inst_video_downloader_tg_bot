"""Telegram Bot API 10.2 media blocks, exposed via PTB's raw API support."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path
from typing import Any

from telegram import InlineKeyboardMarkup, InputFile

from ..telegram_media_retry import TelegramTimeouts

MAX_CAPTION_LENGTH = 1024
MAX_RICH_TEXT_LENGTH = 32768


def description_source(*candidates: str | None) -> str:
    """Don't let a short provider title mask a full description."""
    values = [s for s in candidates if s and s.strip()]
    if not values:
        return ""
    longest = max(values, key=lambda s: len(s.strip()))
    return longest if len(longest.strip()) > MAX_CAPTION_LENGTH else values[0]


def rich_attachment(
    message: Mapping[str, Any], media_type: str
) -> dict[str, Any] | None:
    """Read a raw Bot API result or PTB's unrecognized Message.api_kwargs."""
    for block in message.get("rich_message", {}).get("blocks", []):
        if block.get("type") == media_type:
            media = block.get(media_type)
            if media_type == "photo" and media:
                return media[-1]
            return media
    return None


def rich_media_message(
    media_type: str,
    media: str,
    description: str,
    *,
    video_kwargs: Mapping[str, Any],
    language_code: str = "en",
) -> dict[str, Any] | None:
    """Keep the text outside InputMedia.caption. Never parse it as markup."""
    summary = "Развернуть описание" if language_code == "ru" else "Expand description"
    if len(description) + len(summary) > MAX_RICH_TEXT_LENGTH:
        return None
    source: dict[str, Any] = {"type": media_type, "media": media}
    if media_type == "video":
        source.update(video_kwargs)
        if isinstance(source.get("duration"), timedelta):
            source["duration"] = int(source["duration"].total_seconds())
    return {
        "blocks": [
            {"type": media_type, media_type: source},
            {
                "type": "details",
                "summary": summary,
                "blocks": [{"type": "paragraph", "text": description}],
            },
        ],
    }


async def send_rich_media(
    bot,
    *,
    chat_id: int,
    message_id: int,
    media_type: str,
    media: Any,
    description: str,
    video_kwargs: Mapping[str, Any],
    language_code: str,
    reply_markup: InlineKeyboardMarkup | None,
    timeout_kwargs: TelegramTimeouts,
) -> dict[str, Any] | None:
    """Send a single staged ID, shared local path or cloud attachment."""
    data: dict[str, Any] = {
        "chat_id": chat_id,
        "reply_parameters": {"message_id": message_id},
        "reply_markup": reply_markup,
    }
    if isinstance(media, Path):
        reference = media.as_uri()
    elif isinstance(media, str):
        reference = media
    else:
        reference = "attach://payload"
    rich = rich_media_message(
        media_type,
        reference,
        description,
        video_kwargs=video_kwargs,
        language_code=language_code,
    )
    if rich is None:
        return None
    data["rich_message"] = rich
    if reference == "attach://payload":
        data["payload"] = InputFile(media)
    return await bot.do_api_request(
        "sendRichMessage", api_kwargs=data, **timeout_kwargs
    )
