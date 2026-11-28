"""Scoped, expiring access to the original text of a truncated media caption."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterator
from dataclasses import dataclass
import logging
import secrets
from time import monotonic

from telegram import InlineKeyboardButton, MessageEntity, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from ..chaos_text import ChaosText

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FullCaption:
    chat_id: int
    user_id: int
    text: str
    expires_at: float


class FullCaptions:
    """Retain a bounded set of captions independently from downloaded media."""

    def __init__(self, ttl_seconds: int, capacity: int = 1024):
        self.ttl_seconds = ttl_seconds
        self.capacity = capacity
        self._entries: OrderedDict[str, FullCaption] = OrderedDict()

    def _expire(self) -> None:
        now = monotonic()
        while self._entries:
            if next(iter(self._entries.values())).expires_at > now:
                break
            self._entries.popitem(last=False)

    def button(
        self, text: str, chat_id: int, user_id: int, language_code: str
    ) -> InlineKeyboardButton:
        self._expire()
        if len(self._entries) >= self.capacity:
            self._entries.popitem(last=False)
        token = secrets.token_urlsafe(12)
        self._entries[token] = FullCaption(
            chat_id, user_id, text, monotonic() + self.ttl_seconds
        )
        return InlineKeyboardButton(
            "Читать полностью" if language_code == "ru" else "Read full caption",
            callback_data=f"caption:{token}",
        )

    def get(self, token: str) -> FullCaption | None:
        self._expire()
        return self._entries.get(token)


def caption_chunks(text: str, limit: int = 4096) -> Iterator[str]:
    """Split without breaking Unicode characters or exceeding UTF-16 limits."""
    start = units = 0
    for index, char in enumerate(text):
        size = 2 if ord(char) > 0xFFFF else 1
        if units + size > limit:
            yield text[start:index]
            start, units = index, 0
        units += size
    if start < len(text):
        yield text[start:]


async def full_caption_callback(
    service, update: Update, context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    if (
        not query
        or not isinstance(query.data, str)
        or not query.data.startswith("caption:")
    ):
        return
    language = service._language_for_update(update)
    russian = language == "ru"
    caption = service.media_sender.full_captions.get(
        query.data.removeprefix("caption:")
    )
    if caption is None:
        await query.answer(
            "Подпись больше недоступна." if russian else "This caption has expired.",
            show_alert=True,
        )
        return
    if (
        not query.message
        or not update.effective_chat
        or not query.from_user
        or update.effective_chat.id != caption.chat_id
        or query.from_user.id != caption.user_id
    ):
        await query.answer(
            (
                "Это действие относится к другому запросу."
                if russian
                else "This action belongs to another request."
            ),
            show_alert=True,
        )
        return
    rate_limit = service._consume_user_rate_limit(caption.user_id, source="caption")
    if not rate_limit["allowed"]:
        await query.answer(
            ChaosText.rate_limited(rate_limit["retry_after_seconds"], language),
            show_alert=True,
        )
        return
    await query.answer()
    try:
        for chunk in caption_chunks(caption.text):
            await context.bot.send_message(
                chat_id=caption.chat_id,
                reply_to_message_id=query.message.message_id,
                text=chunk,
                entities=[
                    MessageEntity(
                        MessageEntity.PRE, 0, len(chunk.encode("utf-16-le")) // 2
                    )
                ],
            )
    except TelegramError:
        logger.warning("Full caption delivery interrupted", exc_info=True)
        try:
            await context.bot.send_message(
                chat_id=caption.chat_id,
                text=(
                    "Не удалось отправить всю подпись. Нажмите «Читать полностью» ещё раз."
                    if russian
                    else "Could not send the entire caption. Tap Read full caption to try again."
                ),
                reply_to_message_id=query.message.message_id,
            )
        except TelegramError:
            logger.warning(
                "Could not notify requester of caption delivery failure", exc_info=True
            )
