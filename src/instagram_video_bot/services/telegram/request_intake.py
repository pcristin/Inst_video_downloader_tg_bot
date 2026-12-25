"""Direct Telegram message intake workflow."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from time import perf_counter
from typing import Any

from telegram import Message, MessageEntity, Update
from telegram.ext import ContextTypes

from ...config.settings import settings
from ..async_state import call_state
from ..chaos_text import ChaosText
from ..job_states import JobState
from ..request_parser import ParsedRequestLink, RequestParser
from .job_actions import cancel_keyboard
from .request_context import RequestContext


def _save_text(message: Message | None) -> str:
    """Expand embedded link targets only on an explicit /save, in message order."""
    if not message:
        return ""
    text = message.text or message.caption or ""
    field = "entities" if message.text else "caption_entities"
    links = [
        entity
        for entity in (getattr(message, field, None) or ())
        if entity.type == MessageEntity.TEXT_LINK
    ]
    if not links:
        return text
    # Telegram offsets count UTF-16 code units, even after an emoji. Replace
    # the visible label so a URL-shaped label cannot queue a second target.
    raw = text.encode("utf-16-le")
    parts = []
    cursor = 0
    for link in sorted(links, key=lambda entity: entity.offset):
        start = link.offset * 2
        end = start + link.length * 2
        if start < cursor or end > len(raw):
            continue
        parts.append(raw[cursor:start].decode("utf-16-le", errors="replace"))
        if link.url and RequestParser.URL_PATTERN.fullmatch(link.url):
            parts.append(link.url)
        cursor = end
    parts.append(raw[cursor:].decode("utf-16-le", errors="replace"))
    return " ".join(parts)


class TelegramRequestIntake:
    """Handle incoming text/caption messages and queue provider downloads."""

    def __init__(self, bot: Any):
        self._bot = bot

    async def handle_message(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        *,
        explicit_save: bool = False,
    ) -> None:
        """Handle incoming messages by queueing supported provider links."""
        received_monotonic = perf_counter()
        received_at = datetime.now(timezone.utc)
        bot = self._bot
        if (
            getattr(update, "edited_message", None)
            or getattr(update, "edited_channel_post", None)
            or getattr(update, "edited_business_message", None)
        ):
            return
        message = update.effective_message
        if not message or not update.effective_chat:
            return
        request_user_id = bot._request_user_id(update)
        if request_user_id is None:
            return
        if settings.BOT_LEGACY_REDIRECT_MODE and settings.BOT_MIGRATION_TARGET_USERNAME:
            await bot.legacy_redirect_handler(update, context)
            return

        bot._purge_expired_cache()
        if explicit_save:
            message_text = _save_text(
                message if context.args else message.reply_to_message
            )
        else:
            message_text = message.text or getattr(message, "caption", None) or ""
        limit = settings.MAX_LINKS_PER_MESSAGE
        extracted_links = RequestParser.extract_supported_links(
            message_text, limit=limit + 1
        )
        if not extracted_links:
            if explicit_save:
                await message.reply_text(
                    ChaosText.save_usage(bot._language_for_update(update))
                )
            elif (
                getattr(update.effective_chat, "type", None) == "private"
                and message.text
                and RequestParser.URL_PATTERN.fullmatch(message.text.strip())
            ):
                await message.reply_text(
                    ChaosText.unsupported_link(bot._language_for_update(update))
                )
            return

        language_code = bot._language_for_update(update)
        group_settings = bot.state_store.ensure_group_settings(update.effective_chat.id)
        if len(extracted_links) > limit:
            await message.reply_text(ChaosText.too_many_links(limit, language_code))

        for parsed_link in extracted_links[:limit]:
            rate_limit = bot._consume_user_rate_limit(request_user_id, source="direct")
            if not rate_limit["allowed"]:
                await message.reply_text(
                    ChaosText.rate_limited(
                        rate_limit["retry_after_seconds"], language_code
                    )
                )
                break
            await self.submit_parsed_link(
                update,
                context,
                parsed_link,
                group_settings=group_settings,
                language_code=language_code,
                received_monotonic=received_monotonic,
                received_at=received_at,
            )

    async def submit_parsed_link(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        parsed_link: ParsedRequestLink,
        *,
        group_settings: dict[str, Any] | None = None,
        language_code: str | None = None,
        status_message: Message | None = None,
        retry_of_request_id: str | None = None,
        received_monotonic: float | None = None,
        received_at: datetime | None = None,
    ) -> str | None:
        """Submit one parsed link, optionally reusing a failed status message."""

        bot = self._bot
        received_monotonic = (
            received_monotonic if received_monotonic is not None else perf_counter()
        )
        received_at = received_at or datetime.now(timezone.utc)
        message = update.effective_message
        chat = update.effective_chat
        request_user_id = bot._request_user_id(update)
        if not message or not chat or request_user_id is None:
            return None
        language_code = language_code or bot._language_for_update(update)
        group_settings = group_settings or bot.state_store.ensure_group_settings(
            chat.id
        )
        submission = bot.job_manager.submit(
            chat_id=chat.id,
            user_id=request_user_id,
            user_label=bot._request_user_label(update),
            provider=parsed_link.provider,
            provider_label=parsed_link.provider_label,
            original_url=parsed_link.original_url,
            normalized_url=parsed_link.normalized_url,
            execute=bot._build_job_executor(chat.id, parsed_link, context),
            duplicate_suppression=group_settings["duplicate_suppression"],
            retry_of_request_id=retry_of_request_id,
        )
        try:
            await call_state(
                bot.state_store.record_request_received,
                request_id=submission.request_id,
                job_id=submission.job.job_id,
                received_at=received_at,
            )
            text = bot._build_submission_message(
                parsed_link.provider_label,
                queue_position=submission.queue_position,
                joined_existing=not submission.is_new_job,
                chaos_enabled=group_settings["chaos_mode_enabled"],
                language_code=language_code,
            )
            markup = cancel_keyboard(
                submission.request_id,
                language_code=language_code,
            )
            if status_message is None:
                status_message = await message.reply_text(text, reply_markup=markup)
            else:
                await bot._safe_edit_text(status_message, text, reply_markup=markup)
        except (Exception, asyncio.CancelledError):
            # Submission owns a request before the first metrics await. Do not
            # leave it active if cancellation arrives during that disk write.
            await self._cancel_submission(submission.request_id, received_monotonic)
            raise
        request_context = RequestContext(
            request_id=submission.request_id,
            chat_id=chat.id,
            user_id=request_user_id,
            provider_label=parsed_link.provider_label,
            normalized_url=parsed_link.normalized_url,
            original_url=parsed_link.original_url,
            original_message_id=message.message_id,
            status_message=status_message,
            quiet_mode=group_settings["quiet_mode"],
            joined_existing=not submission.is_new_job,
            chaos_enabled=group_settings["chaos_mode_enabled"],
            language_code=language_code,
            received_monotonic=received_monotonic,
            received_at=received_at,
        )
        bot.request_contexts[submission.request_id] = request_context
        try:
            if submission.job.state is JobState.RUNNING:
                await bot._on_job_state_change(submission.job)
        except (Exception, asyncio.CancelledError):
            await self._cancel_submission(submission.request_id, received_monotonic)
            raise
        task = asyncio.create_task(
            bot._await_request(context, request_context, submission.job)
        )
        bot.active_request_tasks[submission.request_id] = task
        request_id = submission.request_id
        task.add_done_callback(lambda _task: bot._cleanup_request_task(request_id))
        return submission.request_id

    async def _cancel_submission(
        self, request_id: str, received_monotonic: float
    ) -> None:
        """Release an intake-owned request before its delivery waiter exists."""
        bot = self._bot
        bot.job_manager.cancel_request(request_id)
        bot.request_contexts.pop(request_id, None)
        await call_state(
            bot.state_store.record_request_outcome,
            request_id,
            status="cancelled",
            total_duration_ms=round((perf_counter() - received_monotonic) * 1000),
        )
