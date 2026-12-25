"""Telegram bot service for handling group-friendly media downloads."""

from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
import time
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional, TypeGuard

from telegram import (
    InaccessibleMessage,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputInvoiceMessageContent,
    InputTextMessageContent,
    LabeledPrice,
    MaybeInaccessibleMessage,
    Message,
    Update,
)
from telegram.error import BadRequest, NetworkError, TelegramError
from telegram.ext import Application, ContextTypes

from ..config.settings import settings
from . import video_downloader as video_downloader_module
from .async_state import call_state
from .audio_conversion import AudioConversionError, convert_video_to_mp3
from .chaos_text import ChaosText, TextContext
from .download_models import InstagramMediaUnavailable, InstagramShareUnresolved
from .inline_access import (
    build_inline_result_id,
    build_one_time_entitlement_result_id,
    build_one_time_payload,
    build_subscription_payload,
    generate_session_token,
    parse_inline_payment_payload,
    validate_star_amount,
)
from .inline_delivery import (
    InlineCachedMediaItem,
    build_inline_input_media,
    build_inline_rich_message,
    upload_first_media_to_storage,
)
from .job_manager import JobManager, SharedJob
from .job_states import FailureDetails, FailureStage, classify_failure
from .instagram_rate_limit import InstagramPublicRateLimit
from .instagram_health import InstagramHealthMonitor
from .request_parser import ParsedRequestLink, RequestParser
from .state_store import CachedMediaEntry, StateStore
from .telegram.caption_actions import full_caption_callback
from .telegram.clip_actions import ClipPrompt, clip_callback, handle_clip_reply
from .telegram.command_handlers import TelegramCommandHandlers
from .telegram.inline_actions import (
    InlineAction,
    inline_cancel_keyboard,
    inline_gallery_keyboard,
    inline_retry_keyboard,
    parse_inline_action_data,
    parse_inline_gallery_data,
)
from .telegram.job_actions import (
    JobAction,
    cancel_keyboard,
    parse_job_action_data,
    retry_keyboard,
)
from .telegram.request_context import RequestContext
from .telegram.request_intake import TelegramRequestIntake
from .telegram.rich_media import MAX_CAPTION_LENGTH, description_source
from .telegram_cache import purge_expired_cache_files, video_info_from_cache
from .telegram_inline_sessions import (
    inline_session_is_expired,
    parse_chosen_inline_session_token,
    record_failed_inline_access,
    record_successful_inline_access,
    subscription_expires_at,
)
from .telegram_media_files import effective_upload_limit_bytes
from .telegram_media_retry import (
    classify_telegram_delivery_error,
    is_ambiguous_telegram_delivery_error,
    is_retriable_telegram_delivery_error,
)
from .telegram_media_sender import (
    RejectedTelegramFileIdError,
    TelegramMediaSender,
    VideoOptions,
)
from .telegram_media_stager import TelegramMediaStager
from .telegram_performance import (
    build_admin_performance_summary,
    format_performance_summary,
)
from .telegram_provider_metrics import record_provider_metrics
from .telegram_status import (
    build_error_message,
    build_submission_message,
    delete_status_message,
    edit_status_message,
    safe_edit_text,
)
from .telegram_update_helpers import (
    language_from_profile,
    parse_positive_int_arg,
    parse_toggle_arg,
    request_user_id,
    request_user_label,
    user_label,
)
from .telegram_wiring import build_telegram_application
from .video_downloader import DownloadError, MediaItem, VideoDownloader, VideoInfo

logger = logging.getLogger(__name__)
_REPLY_MARKUP_UNSET = object()
_INSTAGRAM_INLINE_MEDIA_CACHE_VERSION = "av3"


def _accessible_message(message: MaybeInaccessibleMessage) -> TypeGuard[Message]:
    """A callback may refer to a deleted status that can no longer be edited."""
    return not isinstance(message, InaccessibleMessage)


def _inline_media_cache_key(provider: str, normalized_url: str) -> str:
    if provider == "instagram":
        return f"{provider}:{_INSTAGRAM_INLINE_MEDIA_CACHE_VERSION}:{normalized_url}"
    if provider == "twitter":
        return f"{provider}:gallery1:{normalized_url}"
    return f"{provider}:{normalized_url}"


class TelegramBot:
    """Telegram bot for downloading media links."""

    INSTAGRAM_VIDEO_PATTERN = RequestParser.URL_PATTERN
    MAX_MEDIA_CAPTION_LENGTH = TelegramMediaSender.MAX_MEDIA_CAPTION_LENGTH
    TELEGRAM_MEDIA_GROUP_LIMIT = TelegramMediaSender.TELEGRAM_MEDIA_GROUP_LIMIT

    def __init__(self, state_store: StateStore | None = None):
        self.application: Optional[Application] = None
        self.state_store = state_store or StateStore()
        self.instagram_health = InstagramHealthMonitor(self.state_store)
        self.media_sender = TelegramMediaSender(self.state_store)
        media_storage_chat_id = settings.TELEGRAM_MEDIA_STORAGE_CHAT_ID
        if media_storage_chat_id is None:
            media_storage_chat_id = settings.INLINE_STORAGE_CHAT_ID
        self.media_stager = (
            TelegramMediaStager(media_storage_chat_id)
            if media_storage_chat_id is not None
            else None
        )
        self.job_manager = JobManager(self.state_store)
        self.job_manager.add_state_listener(self._on_job_state_change)
        self.active_request_tasks: dict[str, asyncio.Task[None]] = {}
        self._active_audio_requests: set[str] = set()
        self._audio_action_tasks: dict[str, asyncio.Task[None]] = {}
        self._audio_conversion_semaphore = asyncio.Semaphore(2)
        self._clip_job_semaphore = asyncio.Semaphore(2)
        self._clip_prompts: dict[tuple[int, int, int], ClipPrompt] = {}
        self._active_clip_requests: set[str] = set()
        self.request_contexts: dict[str, RequestContext] = {}
        self.request_intake = TelegramRequestIntake(self)
        self.command_handlers = TelegramCommandHandlers(self)
        self._inline_delivery_session_tokens: set[str] = set()
        self.inline_delivery_tasks: dict[str, asyncio.Task[None]] = {}
        self.started_at = time.time()
        self._purge_expired_cache()

    async def handle_message(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle incoming messages by queueing supported provider links."""
        if await handle_clip_reply(self, update, context):
            return
        await self.request_intake.handle_message(update, context)

    async def save_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Queue links on behalf of the command sender, including replies."""
        await self.request_intake.handle_message(update, context, explicit_save=True)

    async def clip_action_callback_handler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        await clip_callback(self, update, context)

    async def full_caption_callback_handler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        await full_caption_callback(self, update, context)

    async def job_action_callback_handler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Apply an authorized Cancel or Retry action to a persisted request."""

        query = update.callback_query
        if not query or not query.data or not query.from_user or not query.message:
            return
        parsed = parse_job_action_data(query.data)
        if parsed is None:
            await query.answer("This action is no longer available.", show_alert=True)
            return
        action, request_id = parsed
        row = self.state_store.get_request_for_action(request_id)
        if row is None:
            await query.answer("This action is no longer available.", show_alert=True)
            return
        if (
            not update.effective_chat
            or int(row["chat_id"]) != update.effective_chat.id
            or int(row["user_id"]) != query.from_user.id
        ):
            await query.answer(
                "This action belongs to another request.", show_alert=True
            )
            return

        if action is JobAction.CANCEL:
            task = self.active_request_tasks.get(request_id)
            if task and not task.done():
                task.cancel()
            job = self.job_manager.cancel_request(request_id)
            if job is None:
                await query.answer(
                    "This action is no longer available.", show_alert=True
                )
                return
            text = ChaosText.cancelled(
                False,
                self._language_for_update(update),
            )
            if _accessible_message(query.message):
                await self._safe_edit_text(query.message, text, reply_markup=None)
            await query.answer(text)
            return

        if not _accessible_message(query.message):
            await query.answer("This action is no longer available.", show_alert=True)
            return
        if row["status"] != "failed" or not bool(row["retryable"]):
            await query.answer(
                "This request cannot be retried safely.", show_alert=True
            )
            return
        if self.state_store.get_retry_request_id(request_id) is not None:
            await query.answer("Retry already started.")
            return
        rate_limit = self._consume_user_rate_limit(
            query.from_user.id,
            source="direct",
        )
        if not rate_limit["allowed"]:
            await query.answer(
                ChaosText.rate_limited(
                    rate_limit["retry_after_seconds"],
                    self._language_for_update(update),
                ),
                show_alert=True,
            )
            return
        links = RequestParser.extract_supported_links(
            str(row["job_normalized_url"]),
            limit=1,
        )
        if not links:
            await query.answer("This action is no longer available.", show_alert=True)
            return
        new_request_id = await self.request_intake.submit_parsed_link(
            update,
            context,
            links[0],
            status_message=query.message,
            retry_of_request_id=request_id,
        )
        if new_request_id is None:
            await query.answer("This action is no longer available.", show_alert=True)
            return
        await query.answer("Retry started.")
        return

    async def audio_action_callback_handler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Send MP3 audio from a recently delivered single video."""
        query = update.callback_query
        if not query or not query.data or not query.from_user or not query.message:
            return
        if not query.data.startswith("audio:"):
            return
        russian = self._language_for_update(update) == "ru"

        def label(english: str, russian_text: str) -> str:
            return russian_text if russian else english

        request_id = query.data.removeprefix("audio:")
        row = self.state_store.get_request_for_action(request_id)
        if row is None or row["status"] != "completed":
            await query.answer(
                label("This audio is no longer available.", "Аудио больше недоступно."),
                show_alert=True,
            )
            return
        if (
            not update.effective_chat
            or int(row["chat_id"]) != update.effective_chat.id
            or int(row["user_id"]) != query.from_user.id
        ):
            await query.answer(
                label(
                    "This action belongs to another request.",
                    "Это действие относится к другому запросу.",
                ),
                show_alert=True,
            )
            return
        cached = self.state_store.get_cached_result(
            int(row["chat_id"]), str(row["job_normalized_url"])
        )
        if (
            cached is None
            or len(cached.media_items) != 1
            or cached.media_items[0]["media_type"] != "video"
        ):
            await query.answer(
                label(
                    "Audio expired. Send the link again.",
                    "Аудио больше недоступно. Отправьте ссылку ещё раз.",
                ),
                show_alert=True,
            )
            return
        source = Path(cached.media_items[0]["file_path"])
        if not source.is_file():
            await query.answer(
                label(
                    "Audio expired. Send the link again.",
                    "Аудио больше недоступно. Отправьте ссылку ещё раз.",
                ),
                show_alert=True,
            )
            return
        if request_id in self._active_audio_requests:
            await query.answer(
                label("Audio is already being prepared.", "Аудио уже готовится.")
            )
            return
        rate_limit = self._consume_user_rate_limit(query.from_user.id, source="audio")
        if not rate_limit["allowed"]:
            await query.answer(
                ChaosText.rate_limited(
                    rate_limit["retry_after_seconds"], self._language_for_update(update)
                ),
                show_alert=True,
            )
            return

        self._active_audio_requests.add(request_id)
        try:
            await query.answer(label("Preparing audio…", "Готовлю аудио…"))
        except (TelegramError, asyncio.CancelledError):
            self._active_audio_requests.discard(request_id)
            raise
        task = context.application.create_task(
            self._deliver_audio_action(
                request_id=request_id,
                source=source,
                chat_id=int(row["chat_id"]),
                message_id=query.message.message_id,
                bot=context.bot,
                russian=russian,
            )
        )
        self._audio_action_tasks[request_id] = task
        task.add_done_callback(
            lambda completed: self._finish_audio_action_task(request_id, completed)
        )

    def _finish_audio_action_task(
        self, request_id: str, task: asyncio.Task[None]
    ) -> None:
        self._audio_action_tasks.pop(request_id, None)
        self._active_audio_requests.discard(request_id)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logger.error(
                "Audio action task failed for request %s",
                request_id,
                exc_info=(type(error), error, error.__traceback__),
            )

    async def _deliver_audio_action(
        self,
        *,
        request_id: str,
        source: Path,
        chat_id: int,
        message_id: int,
        bot: Any,
        russian: bool,
    ) -> None:
        def label(english: str, russian_text: str) -> str:
            return russian_text if russian else english

        audio_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                prefix="bot-audio-", suffix=".mp3", dir=settings.TEMP_DIR, delete=False
            ) as temp_file:
                audio_path = Path(temp_file.name)
            async with self._audio_conversion_semaphore:
                await convert_video_to_mp3(source, audio_path)
                if audio_path.stat().st_size > effective_upload_limit_bytes(
                    settings.TELEGRAM_LOCAL_MODE, settings.TELEGRAM_MAX_UPLOAD_BYTES
                ):
                    raise AudioConversionError("Audio is too large for Telegram")
                with audio_path.open("rb") as audio_file:
                    await bot.send_audio(
                        chat_id=chat_id,
                        audio=audio_file,
                        reply_to_message_id=message_id,
                    )
        except (
            AudioConversionError,
            asyncio.TimeoutError,
            FileNotFoundError,
            OSError,
            TelegramError,
        ) as error:
            logger.warning("Audio action failed for request %s: %s", request_id, error)
            message = (
                label(
                    "Audio delivery status is unknown. Check the chat before trying again.",
                    "Неясно, доставлено ли аудио. Проверьте чат перед повтором.",
                )
                if is_ambiguous_telegram_delivery_error(error)
                else label(
                    "Could not prepare audio. Please try the link again.",
                    "Не удалось подготовить аудио. Отправьте ссылку ещё раз.",
                )
            )
            try:
                await bot.send_message(
                    chat_id=chat_id,
                    text=message,
                    reply_to_message_id=message_id,
                )
            except TelegramError as fallback_error:
                logger.warning(
                    "Audio fallback message failed for request %s: %s",
                    request_id,
                    fallback_error,
                )
        finally:
            if audio_path is not None:
                audio_path.unlink(missing_ok=True)

    async def start_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Greet a user and show the shortest useful onboarding message."""
        await self.command_handlers.start_command(update, context)

    async def language_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Persist a user's language preference."""
        await self.command_handlers.language_command(update, context)

    async def help_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Show supported providers and usage help."""
        await self.command_handlers.help_command(update, context)

    async def admin_help_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Show owner-only operational command usage."""
        await self.command_handlers.admin_help_command(update, context)

    async def legacy_redirect_handler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Redirect any old-bot message to the new bot username."""
        if not update.message or not settings.BOT_MIGRATION_TARGET_USERNAME:
            return
        await update.message.reply_text(
            ChaosText.bot_migration_redirect(settings.BOT_MIGRATION_TARGET_USERNAME)
        )

    async def legacy_callback_handler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Redirect stale inline callbacks from the old bot."""
        if not update.callback_query or not settings.BOT_MIGRATION_TARGET_USERNAME:
            return
        await update.callback_query.answer(
            ChaosText.bot_migration_redirect(settings.BOT_MIGRATION_TARGET_USERNAME),
            show_alert=True,
        )

    async def legacy_inline_query_handler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Return a migration result for inline queries sent to the old bot."""
        if not update.inline_query or not settings.BOT_MIGRATION_TARGET_USERNAME:
            return
        username = settings.BOT_MIGRATION_TARGET_USERNAME.strip().removeprefix("@")
        await update.inline_query.answer(
            [
                InlineQueryResultArticle(
                    id=f"bot_migration_{username}",
                    title=f"Мы переехали в @{username}",
                    description=f"Открой нового бота: https://t.me/{username}",
                    input_message_content=InputTextMessageContent(
                        ChaosText.bot_migration_redirect(username)
                    ),
                )
            ],
            cache_time=30,
            is_personal=True,
        )

    async def formats_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Show supported URL shapes."""
        await self.command_handlers.formats_command(update, context)

    async def status_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Show a safe queue and health summary."""
        await self.command_handlers.status_command(update, context)

    async def cancel_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Cancel the latest active request from the current user."""
        await self.command_handlers.cancel_command(update, context)

    async def stats_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Show lightweight group stats."""
        await self.command_handlers.stats_command(update, context)

    async def recap_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        await self.command_handlers.recap_command(update, context)

    async def chaos_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Toggle or inspect chat-level chaos mode."""
        await self.command_handlers.chaos_command(update, context)

    async def quiet_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Toggle quiet mode for the current chat. Owner-only."""
        await self.command_handlers.quiet_command(update, context)

    async def dupes_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Toggle duplicate suppression for the current chat. Owner-only."""
        await self.command_handlers.dupes_command(update, context)

    async def statsmode_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Toggle stats collection visibility for the current chat. Owner-only."""
        await self.command_handlers.statsmode_command(update, context)

    async def chatlimit_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Override per-chat concurrent job limit. Owner-only."""
        await self.command_handlers.chatlimit_command(update, context)

    async def userlimit_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Override per-user active job limit for the current chat. Owner-only."""
        await self.command_handlers.userlimit_command(update, context)

    async def admin_status_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Show owner-facing operational status for the current chat."""
        if not update.message or not update.effective_chat:
            return
        if not await self._require_owner(update):
            return
        snapshot = self.job_manager.get_snapshot(update.effective_chat.id)
        admin_status = await call_state(
            self.state_store.get_admin_status, update.effective_chat.id
        )
        performance = await call_state(
            self._build_admin_performance_summary,
            chat_id=update.effective_chat.id,
            duplicate_joins=self.state_store.get_group_stats(update.effective_chat.id)[
                "duplicate_joins"
            ],
            recent_failures=admin_status["recent_failures"],
        )
        settings_row = admin_status["settings"]
        provider_lines = (
            ", ".join(
                f"{provider}:{status}={count}"
                for provider, status, count in admin_status["provider_job_counts"]
            )
            or "нет"
        )
        failure_lines = (
            "\n".join(
                f"  - {provider} | {error_class} | {normalized_url}"
                for provider, normalized_url, error_class, _finished_at in admin_status[
                    "recent_failures"
                ]
            )
            or "  - нет"
        )
        uptime_seconds = int(time.time() - self.started_at)
        await update.message.reply_text(
            "Админ-статус:\n"
            f"- Аптайм: {uptime_seconds}с\n"
            f"- Тихий режим: {self._ru_on_off(settings_row['quiet_mode'])}\n"
            f"- Защита от повторов: {self._ru_on_off(settings_row['duplicate_suppression'], feminine=True)}\n"
            f"- Статистика: {self._ru_on_off(settings_row['stats_enabled'], feminine=True)}\n"
            f"- Режим хаоса: {self._ru_on_off(settings_row['chaos_mode_enabled'])}\n"
            f"- Лимит чата: {settings_row['chat_max_concurrent_jobs']}\n"
            f"- Лимит на пользователя: {settings_row['user_max_active_jobs']}\n"
            f"- Выполняется задач: {admin_status['running_jobs']}\n"
            f"- В очереди задач: {admin_status['queued_jobs']}\n"
            f"- Зависших активных задач: {admin_status['stale_active_jobs']}\n"
            f"- Provider timeout за час: {admin_status['recent_provider_timeouts']}\n"
            f"- Активные запросы: {snapshot['active_requests']}\n"
            f"- Ошибочных задач: {admin_status['failed_jobs']}\n"
            f"- Записей в кэше: {admin_status['cache_entries']}\n"
            f"- Кэш результатов: {self._ru_on_off(settings.RESULT_CACHE_ENABLED)}\n"
            f"- Менеджер очереди: {self._ru_on_off(settings.QUEUE_MANAGER_ENABLED)}\n"
            f"- Задачи по площадкам: {provider_lines}\n"
            f"- Последние ошибки:\n{failure_lines}\n\n"
            f"{self._format_performance_summary(performance)}"
        )

    async def admin_global_status_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Show owner-facing operational status across all chats."""
        if not update.message:
            return
        if not await self._require_owner(update):
            return
        snapshot = self.job_manager.get_global_snapshot()
        admin_status = await call_state(self.state_store.get_global_admin_status)
        performance = await call_state(
            self._build_admin_performance_summary,
            chat_id=None,
            duplicate_joins=admin_status["duplicate_joins"],
            recent_failures=admin_status["recent_failures"],
        )
        provider_lines = (
            ", ".join(
                f"{provider}:{status}={count}"
                for provider, status, count in admin_status["provider_job_counts"]
            )
            or "нет"
        )
        failure_lines = (
            "\n".join(
                f"  - {provider} | {error_class} | {normalized_url}"
                for provider, normalized_url, error_class, _finished_at in admin_status[
                    "recent_failures"
                ]
            )
            or "  - нет"
        )
        uptime_seconds = int(time.time() - self.started_at)
        await update.message.reply_text(
            "Глобальный админ-статус:\n"
            f"- Аптайм: {uptime_seconds}с\n"
            f"- Чатов с задачами: {admin_status['chats_with_jobs']}\n"
            f"- Пользователей с запросами: {admin_status['users_with_requests']}\n"
            f"- Выполняется задач: {admin_status['running_jobs']}\n"
            f"- В очереди задач: {admin_status['queued_jobs']}\n"
            f"- Зависших активных задач: {admin_status['stale_active_jobs']}\n"
            f"- Provider timeout за час: {admin_status['recent_provider_timeouts']}\n"
            f"- Активные запросы: {snapshot['active_requests']}\n"
            f"- Глобальный лимит: {snapshot['global_limit']}\n"
            f"- Ошибочных задач: {admin_status['failed_jobs']}\n"
            f"- Записей в кэше: {admin_status['cache_entries']}\n"
            f"- Кэш результатов: {self._ru_on_off(settings.RESULT_CACHE_ENABLED)}\n"
            f"- Менеджер очереди: {self._ru_on_off(settings.QUEUE_MANAGER_ENABLED)}\n"
            f"- Задачи по площадкам: {provider_lines}\n"
            f"- Последние ошибки:\n{failure_lines}\n\n"
            f"{self._format_performance_summary(performance)}"
        )

    async def inline_whitelist_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Manage owner-controlled true-inline whitelist."""
        if not update.message or not update.effective_user:
            return
        if not await self._require_owner(update):
            return
        args = list(getattr(context, "args", []) or [])
        action = args[0].lower() if args else ""
        if action == "list":
            users = self.state_store.list_inline_whitelist_users()
            await update.message.reply_text(ChaosText.inline_whitelist_list(users))
            return
        if action not in {"add", "remove"} or len(args) != 2:
            await update.message.reply_text(ChaosText.inline_whitelist_usage())
            return
        user_id = self._parse_positive_int_arg(args[1])
        if user_id is None:
            await update.message.reply_text(ChaosText.inline_whitelist_usage())
            return
        if action == "add":
            self.state_store.add_inline_whitelist_user(
                user_id,
                added_by_user_id=update.effective_user.id,
                note="owner_command",
            )
            await update.message.reply_text(ChaosText.inline_whitelist_added(user_id))
            return
        self.state_store.remove_inline_whitelist_user(user_id)
        await update.message.reply_text(ChaosText.inline_whitelist_removed(user_id))

    async def inline_price_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Manage Stars subscription price for true-inline mode."""
        if not update.message:
            return
        if not await self._require_owner(update):
            return
        args = list(getattr(context, "args", []) or [])
        if len(args) != 2 or args[0].lower() != "subscription":
            await update.message.reply_text(ChaosText.inline_price_usage())
            return
        stars = validate_star_amount(args[1])
        if stars is None:
            await update.message.reply_text(ChaosText.inline_price_usage())
            return
        runtime = self.state_store.update_inline_runtime_settings(
            subscription_stars=stars
        )
        await update.message.reply_text(
            ChaosText.inline_subscription_price_updated(runtime["subscription_stars"])
        )

    async def inline_onetime_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Manage optional one-time Stars payments for true-inline mode."""
        if not update.message:
            return
        if not await self._require_owner(update):
            return
        args = list(getattr(context, "args", []) or [])
        action = args[0].lower() if args else ""
        if action == "off" and len(args) == 1:
            runtime = self.state_store.update_inline_runtime_settings(
                one_time_enabled=False
            )
            await update.message.reply_text(ChaosText.inline_onetime_updated(runtime))
            return
        if action != "on" or len(args) != 2:
            await update.message.reply_text(ChaosText.inline_onetime_usage())
            return
        stars = validate_star_amount(args[1])
        if stars is None:
            await update.message.reply_text(ChaosText.inline_onetime_usage())
            return
        runtime = self.state_store.update_inline_runtime_settings(
            one_time_enabled=True,
            one_time_stars=stars,
        )
        await update.message.reply_text(ChaosText.inline_onetime_updated(runtime))

    async def inline_refund_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Refund a Telegram Stars inline payment. Owner-only."""
        if not update.message:
            return
        if not await self._require_owner(update):
            return

        args = list(getattr(context, "args", []) or [])
        if len(args) not in {1, 2} or not args[0].strip():
            await update.message.reply_text(ChaosText.inline_refund_usage())
            return

        telegram_payment_charge_id = args[0].strip()
        fallback_user_id = None
        if len(args) == 2:
            fallback_user_id = self._parse_positive_int_arg(args[1])
            if fallback_user_id is None:
                await update.message.reply_text(ChaosText.inline_refund_usage())
                return

        payment_kind: str | None = None
        payment_id: str | None = None
        user_id = fallback_user_id
        one_time_payment = self.state_store.get_inline_one_time_payment_by_charge_id(
            telegram_payment_charge_id
        )
        if one_time_payment is not None:
            if one_time_payment["status"] == "refunded":
                await update.message.reply_text(
                    ChaosText.inline_refund_already_refunded()
                )
                return
            payment_kind = "one_time"
            payment_id = one_time_payment["payment_id"]
            user_id = int(one_time_payment["user_id"])
        else:
            subscription = self.state_store.get_inline_subscription_by_charge_id(
                telegram_payment_charge_id
            )
            if subscription is not None:
                if subscription["status"] == "refunded":
                    await update.message.reply_text(
                        ChaosText.inline_refund_already_refunded()
                    )
                    return
                payment_kind = "subscription"
                user_id = int(subscription["user_id"])

        if user_id is None:
            await update.message.reply_text(ChaosText.inline_refund_not_found())
            return

        try:
            await context.bot.refund_star_payment(
                user_id=user_id,
                telegram_payment_charge_id=telegram_payment_charge_id,
            )
        except TelegramError:
            logger.exception(
                "Owner inline refund failed for charge %s", telegram_payment_charge_id
            )
            if payment_kind == "one_time" and payment_id is not None:
                self.state_store.mark_inline_one_time_payment_refund_failed(
                    payment_id,
                    reason="owner_command:TelegramError",
                )
            await update.message.reply_text(ChaosText.inline_refund_failed())
            return

        if payment_kind == "one_time" and payment_id is not None:
            self.state_store.mark_inline_one_time_payment_refunded(
                payment_id,
                reason="owner_command",
            )
        elif payment_kind == "subscription":
            self.state_store.mark_inline_subscription_refunded(user_id)
        await update.message.reply_text(ChaosText.inline_refund_sent(user_id))

    async def inline_query_handler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Return true inline placeholder results that will be edited into media."""

        query = update.inline_query
        if not query or not settings.INLINE_MODE_ENABLED:
            return
        await self._evaluate_expired_inline_subscription_refunds(context)
        parsed_links = RequestParser.extract_supported_links(query.query, limit=1)
        if not parsed_links:
            result = InlineQueryResultArticle(
                id="inline-help",
                title="Paste a supported media link",
                input_message_content=InputTextMessageContent(
                    "Paste an Instagram, X/Twitter, or YouTube Shorts link."
                ),
            )
            await query.answer([result], cache_time=0, is_personal=True)
            return

        parsed_link = parsed_links[0]
        if settings.INLINE_STORAGE_CHAT_ID is None:
            result = InlineQueryResultArticle(
                id="inline-storage-missing",
                title="Inline delivery is not configured",
                input_message_content=InputTextMessageContent(
                    ChaosText.inline_storage_missing()
                ),
            )
            await query.answer([result], cache_time=0, is_personal=True)
            return

        access_kind = self._paid_or_free_inline_access_kind_for_user(query.from_user.id)
        if access_kind is not None:
            await self._answer_inline_delivery_option(
                query,
                parsed_link,
                one_time_entitlement=False,
                access_kind=access_kind,
            )
            return

        if settings.INLINE_SUBSCRIPTION_REQUIRED:
            self.state_store.release_stale_inline_one_time_claims(
                older_than=datetime.now(timezone.utc)
                - timedelta(seconds=settings.INLINE_ONE_TIME_CLAIM_RECOVERY_SECONDS)
            )
            one_time_payment = self.state_store.get_available_inline_one_time_payment(
                user_id=query.from_user.id,
                provider=parsed_link.provider,
                normalized_url=parsed_link.normalized_url,
            )
            if one_time_payment is not None:
                await self._answer_inline_delivery_option(
                    query,
                    parsed_link,
                    one_time_entitlement=True,
                    access_kind="one_time",
                )
                return
            if (
                self.state_store.get_inline_promo_success_count(query.from_user.id)
                < settings.INLINE_FREE_SUCCESSFUL_DELIVERIES
            ):
                await self._answer_inline_delivery_option(
                    query,
                    parsed_link,
                    one_time_entitlement=False,
                    access_kind="promo",
                )
                return
            await self._answer_paid_inline_options(context, query, parsed_link)
            return

        await self._answer_inline_delivery_option(
            query,
            parsed_link,
            one_time_entitlement=False,
            access_kind="free",
        )

    async def _answer_inline_delivery_option(
        self,
        query: Any,
        parsed_link: ParsedRequestLink,
        *,
        one_time_entitlement: bool,
        access_kind: str,
    ) -> None:
        session_token = generate_session_token()
        expires_at = datetime.now(timezone.utc) + timedelta(
            seconds=settings.INLINE_SESSION_TTL_SECONDS
        )
        self.state_store.create_inline_session(
            session_token=session_token,
            user_id=query.from_user.id,
            original_url=parsed_link.original_url,
            normalized_url=parsed_link.normalized_url,
            provider=parsed_link.provider,
            provider_label=parsed_link.provider_label,
            expires_at=expires_at,
            access_kind=access_kind,
        )
        result_id = (
            build_one_time_entitlement_result_id(session_token)
            if one_time_entitlement
            else build_inline_result_id(session_token)
        )
        callback_prefix = "inline_once" if one_time_entitlement else "inline"
        result = InlineQueryResultArticle(
            id=result_id,
            title="Send media here",
            description=parsed_link.provider_label,
            input_message_content=InputTextMessageContent(
                ChaosText.inline_preparing(parsed_link.provider_label)
            ),
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "Preparing",
                            callback_data=f"{callback_prefix}:{session_token}",
                        )
                    ]
                ]
            ),
        )
        await query.answer([result], cache_time=0, is_personal=True)

    async def chosen_inline_result_handler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Capture the inline message ID and start delivery."""

        chosen = update.chosen_inline_result
        if not chosen or not chosen.inline_message_id:
            return
        result_kind, session_token = self._parse_chosen_inline_session_token(
            chosen.result_id
        )
        if not session_token:
            return
        if result_kind == "paid":
            return
        claim_status = self._claim_inline_delivery_session(
            session_token,
            user_id=chosen.from_user.id,
            inline_message_id=chosen.inline_message_id,
        )
        if claim_status != "claimed":
            return
        rate_limit = self._consume_user_rate_limit(chosen.from_user.id, source="inline")
        if not rate_limit["allowed"]:
            self._inline_delivery_session_tokens.discard(session_token)
            self.state_store.mark_inline_session_status(session_token, "failed")
            await self._safe_edit_inline_text(
                context,
                inline_message_id=chosen.inline_message_id,
                text=self._inline_failure_text(
                    ChaosText.rate_limited(rate_limit["retry_after_seconds"]),
                    session_token,
                ),
            )
            return
        one_time_payment_id = None
        if result_kind == "one_time":
            one_time_payment_id = self._claim_one_time_payment_for_session(
                session_token,
                user_id=chosen.from_user.id,
            )
            if one_time_payment_id is None:
                self._inline_delivery_session_tokens.discard(session_token)
                self.state_store.mark_inline_session_status(session_token, "failed")
                await self._safe_edit_inline_text(
                    context,
                    inline_message_id=chosen.inline_message_id,
                    text=self._inline_failure_text(
                        ChaosText.inline_delivery_failed(), session_token
                    ),
                )
                return
        self._schedule_inline_delivery(
            context,
            session_token=session_token,
            one_time_payment_id=one_time_payment_id,
        )

    async def inline_callback_handler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Fallback: user taps the inline keyboard if chosen feedback did not start delivery."""

        query = update.callback_query
        if (
            not query
            or not query.inline_message_id
            or not query.data
            or not query.from_user
        ):
            return
        result_kind, session_token = self._parse_chosen_inline_session_token(query.data)
        if not session_token or result_kind == "paid":
            return
        claim_status = self._claim_inline_delivery_session(
            session_token,
            user_id=query.from_user.id,
            inline_message_id=query.inline_message_id,
        )
        if claim_status == "expired":
            await query.answer("This inline request expired.")
            return
        if claim_status == "duplicate":
            await query.answer("Already preparing media.")
            return
        rate_limit = self._consume_user_rate_limit(query.from_user.id, source="inline")
        if not rate_limit["allowed"]:
            self._inline_delivery_session_tokens.discard(session_token)
            self.state_store.mark_inline_session_status(session_token, "failed")
            await query.answer("Rate limit reached.")
            await self._safe_edit_inline_text(
                context,
                inline_message_id=query.inline_message_id,
                text=self._inline_failure_text(
                    ChaosText.rate_limited(rate_limit["retry_after_seconds"]),
                    session_token,
                ),
            )
            return
        await query.answer("Preparing media.")
        one_time_payment_id = None
        if result_kind == "one_time":
            one_time_payment_id = self._claim_one_time_payment_for_session(
                session_token,
                user_id=query.from_user.id,
            )
            if one_time_payment_id is None:
                self._inline_delivery_session_tokens.discard(session_token)
                self.state_store.mark_inline_session_status(session_token, "failed")
                await self._safe_edit_inline_text(
                    context,
                    inline_message_id=query.inline_message_id,
                    text=self._inline_failure_text(
                        ChaosText.inline_delivery_failed(), session_token
                    ),
                )
                return
        self._schedule_inline_delivery(
            context,
            session_token=session_token,
            one_time_payment_id=one_time_payment_id,
        )

    async def inline_gallery_callback_handler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Let recipients browse persisted media without a new download or charge."""
        query = update.callback_query
        if not query or not query.data or not query.inline_message_id:
            return
        parsed = parse_inline_gallery_data(query.data)
        if parsed is None:
            await query.answer("This gallery is no longer available.")
            return
        session_token, index = parsed
        session = self.state_store.get_inline_session(session_token)
        if (
            session is None
            or session["status"] != "delivered"
            or session["inline_message_id"] != query.inline_message_id
        ):
            await query.answer("This gallery is no longer available.")
            return
        cached = self.state_store.get_inline_cached_media(
            _inline_media_cache_key(session["provider"], session["normalized_url"])
        )
        if not cached or index >= len(cached["media_items"]):
            await query.answer("This gallery is no longer available.")
            return
        await query.answer()
        try:
            await context.bot.edit_message_media(
                inline_message_id=query.inline_message_id,
                media=build_inline_input_media(
                    InlineCachedMediaItem(**cached["media_items"][index])
                ),
                reply_markup=inline_gallery_keyboard(
                    session_token, index, len(cached["media_items"])
                ),
            )
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                logger.warning(
                    "Inline gallery edit rejected for session %s", session_token
                )
        except TelegramError:
            logger.warning("Inline gallery edit failed for session %s", session_token)

    async def inline_action_callback_handler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Apply an owner-authorized action to a persisted inline session."""

        query = update.callback_query
        if (
            not query
            or not query.data
            or not query.from_user
            or not query.inline_message_id
        ):
            return
        parsed = parse_inline_action_data(query.data)
        if parsed is None:
            await query.answer("This action is no longer available.", show_alert=True)
            return
        action, session_token = parsed
        session = self.state_store.get_inline_session(session_token)
        if session is None:
            await query.answer("This inline request expired.", show_alert=True)
            return
        if int(session["user_id"]) != query.from_user.id:
            await query.answer(
                "Only the person who started this request can use this action.",
                show_alert=True,
            )
            return

        language_code = self._language_for_update(update)
        if action is InlineAction.CANCEL:
            result = self.state_store.cancel_inline_delivery(
                session_token,
                user_id=query.from_user.id,
                inline_message_id=query.inline_message_id,
            )
            if result == "unsafe":
                await query.answer(
                    "Delivery may already be completing and cannot be cancelled safely.",
                    show_alert=True,
                )
                return
            if result != "cancelled":
                await query.answer("This action was already handled.")
                return
            task = self.inline_delivery_tasks.pop(session_token, None)
            if task is not None:
                task.cancel()
            self._inline_delivery_session_tokens.discard(session_token)
            payment = self.state_store.get_claimed_inline_one_time_payment(
                session_token
            )
            if payment is not None:
                await self._refund_one_time_payment(
                    context,
                    payment_id=str(payment["payment_id"]),
                    user_id=query.from_user.id,
                    reason="user_cancelled",
                )
            await self._safe_edit_inline_text(
                context,
                inline_message_id=query.inline_message_id,
                text=ChaosText.inline_delivery_cancelled(language_code),
                reply_markup=None,
            )
            await query.answer("Cancelled.")
            return

        payment_id = None
        if session.get("access_kind") == "one_time":
            payment = self.state_store.get_claimed_inline_one_time_payment(
                session_token
            )
            if payment is None:
                await query.answer(
                    "This paid delivery is no longer available.", show_alert=True
                )
                return
            payment_id = str(payment["payment_id"])
        result = self.state_store.claim_inline_retry(
            session_token,
            user_id=query.from_user.id,
            inline_message_id=query.inline_message_id,
        )
        if result == "expired":
            await query.answer("This inline request expired.", show_alert=True)
            return
        if result != "claimed":
            await query.answer("This action was already handled.")
            return
        self._inline_delivery_session_tokens.add(session_token)
        await self._safe_edit_inline_text(
            context,
            inline_message_id=query.inline_message_id,
            text=ChaosText.inline_preparing(str(session["provider_label"])),
            reply_markup=inline_cancel_keyboard(
                session_token, language_code=language_code
            ),
        )
        self._schedule_inline_delivery(
            context,
            session_token=session_token,
            one_time_payment_id=payment_id,
        )
        await query.answer("Retry started.")

    async def _answer_paid_inline_options(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        query: Any,
        parsed_link: ParsedRequestLink,
    ) -> None:
        runtime = self.state_store.get_inline_runtime_settings()
        session_token = generate_session_token()
        expires_at = datetime.now(timezone.utc) + timedelta(
            seconds=settings.INLINE_SESSION_TTL_SECONDS
        )
        subscription_payload = build_subscription_payload(
            user_id=query.from_user.id, session_token=session_token
        )
        try:
            subscription_invoice_link = await context.bot.create_invoice_link(
                title="Inline Mode",
                description="Monthly access to send downloaded media into any chat.",
                payload=subscription_payload,
                provider_token="",
                currency="XTR",
                prices=[
                    LabeledPrice("Inline Mode Monthly", runtime["subscription_stars"])
                ],
                subscription_period=settings.INLINE_SUBSCRIPTION_PERIOD_SECONDS,
            )
        except TelegramError:
            logger.exception("Failed to create inline subscription invoice link")
            result = InlineQueryResultArticle(
                id="inline-payment-unavailable",
                title="Inline payments are temporarily unavailable",
                input_message_content=InputTextMessageContent(
                    ChaosText.inline_payment_unavailable()
                ),
            )
            await query.answer([result], cache_time=0, is_personal=True)
            return

        self.state_store.create_inline_session(
            session_token=session_token,
            user_id=query.from_user.id,
            original_url=parsed_link.original_url,
            normalized_url=parsed_link.normalized_url,
            provider=parsed_link.provider,
            provider_label=parsed_link.provider_label,
            expires_at=expires_at,
        )
        results = [
            InlineQueryResultArticle(
                id=f"sub:{session_token}",
                title=f"Subscribe for {runtime['subscription_stars']} Stars/month",
                input_message_content=InputTextMessageContent(
                    "Open the invoice to activate inline mode, then run this inline query again."
                ),
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "Pay with Stars", url=subscription_invoice_link
                            )
                        ]
                    ]
                ),
            ),
        ]
        if runtime["one_time_enabled"]:
            results.append(
                InlineQueryResultArticle(
                    id=f"once:{session_token}",
                    title=f"Pay {runtime['one_time_stars']} Stars for this link",
                    input_message_content=InputInvoiceMessageContent(
                        title="One Inline Download",
                        description="One-time access for this inline media link.",
                        payload=build_one_time_payload(
                            user_id=query.from_user.id, session_token=session_token
                        ),
                        provider_token="",
                        currency="XTR",
                        prices=[
                            LabeledPrice(
                                "One Inline Download", runtime["one_time_stars"]
                            )
                        ],
                    ),
                )
            )
        await query.answer(results, cache_time=0, is_personal=True)

    async def pre_checkout_handler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Approve Telegram Stars inline invoices only when payload and amount match runtime settings."""

        query = getattr(update, "pre_checkout_query", None)
        if not query or not query.from_user:
            return
        payload = parse_inline_payment_payload(query.invoice_payload)
        runtime = self.state_store.get_inline_runtime_settings()
        approved = False
        if (
            payload is not None
            and query.currency == "XTR"
            and payload.user_id == query.from_user.id
        ):
            if payload.kind == "subscription":
                approved = query.total_amount == runtime["subscription_stars"]
            elif (
                payload.kind == "one_time"
                and runtime["one_time_enabled"]
                and query.total_amount == runtime["one_time_stars"]
            ):
                session = self.state_store.get_inline_session(
                    payload.session_token,
                    user_id=payload.user_id,
                )
                approved = session is not None and not self._inline_session_is_expired(
                    session
                )
        if approved:
            await query.answer(ok=True)
            return
        await query.answer(
            ok=False, error_message="Inline payment details are no longer valid."
        )

    async def successful_payment_handler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Record successful Stars payments and deliver or refund linked inline sessions."""

        if not update.message or not update.effective_user:
            return
        payment = getattr(update.message, "successful_payment", None)
        if payment is None:
            return
        payload = parse_inline_payment_payload(payment.invoice_payload)
        if (
            payload is None
            or payload.user_id != update.effective_user.id
            or payment.currency != "XTR"
        ):
            return

        if payload.kind == "subscription":
            self.state_store.record_inline_subscription(
                user_id=payload.user_id,
                expires_at=self._subscription_expires_at(payment),
                telegram_payment_charge_id=payment.telegram_payment_charge_id,
                provider_payment_charge_id=getattr(
                    payment, "provider_payment_charge_id", ""
                )
                or "",
                total_amount=payment.total_amount,
                started_at=datetime.now(timezone.utc),
            )
            return

        if payload.kind != "one_time":
            return
        existing_payment = self.state_store.get_inline_one_time_payment_by_charge_id(
            payment.telegram_payment_charge_id
        )
        if existing_payment is not None:
            return
        session = self.state_store.get_inline_session(
            payload.session_token, user_id=payload.user_id
        )
        payment_id = self.state_store.record_inline_one_time_payment(
            user_id=payload.user_id,
            session_token=payload.session_token,
            telegram_payment_charge_id=payment.telegram_payment_charge_id,
            total_amount=payment.total_amount,
            provider=str(session["provider"]) if session else None,
            normalized_url=str(session["normalized_url"]) if session else None,
        )
        if session is None or self._inline_session_is_expired(session):
            await self._refund_one_time_payment(
                context,
                payment_id=payment_id,
                user_id=payload.user_id,
                reason="inline_session_expired",
            )
            return
        return

    @staticmethod
    def _subscription_expires_at(payment: Any) -> datetime:
        return subscription_expires_at(payment)

    @staticmethod
    def _parse_chosen_inline_session_token(
        result_id: str,
    ) -> tuple[str | None, str | None]:
        return parse_chosen_inline_session_token(result_id)

    @staticmethod
    def _inline_session_is_expired(session: dict[str, Any]) -> bool:
        return inline_session_is_expired(session)

    def _claim_inline_delivery_session(
        self,
        session_token: str,
        *,
        user_id: int,
        inline_message_id: str,
    ) -> str:
        result = self.state_store.claim_inline_delivery(
            session_token,
            user_id=user_id,
            inline_message_id=inline_message_id,
        )
        if result == "claimed":
            self._inline_delivery_session_tokens.add(session_token)
        return result

    def _claim_one_time_payment_for_session(
        self, session_token: str, *, user_id: int
    ) -> str | None:
        session = self.state_store.get_inline_session(session_token, user_id=user_id)
        if session is None:
            return None
        payment = self.state_store.get_available_inline_one_time_payment(
            user_id=user_id,
            provider=str(session["provider"]),
            normalized_url=str(session["normalized_url"]),
        )
        if payment is None:
            return None
        payment_id = str(payment["payment_id"])
        request_id = f"inline:{session_token}"
        if not self.state_store.claim_inline_one_time_payment(
            payment_id, request_id=request_id
        ):
            return None
        return payment_id

    def _paid_or_free_inline_access_kind_for_user(self, user_id: int) -> str | None:
        if not settings.INLINE_SUBSCRIPTION_REQUIRED:
            return "free"
        if self.state_store.is_inline_whitelisted(user_id):
            return "whitelist"
        if self.state_store.has_active_inline_subscription(user_id):
            return "subscription"
        return None

    def _consume_user_rate_limit(self, user_id: int, *, source: str) -> dict[str, Any]:
        return self.state_store.check_user_rate_limit(
            user_id,
            limit=settings.USER_RATE_LIMIT_REQUESTS,
            window_seconds=settings.USER_RATE_LIMIT_WINDOW_SECONDS,
            source=source,
        )

    def _schedule_inline_delivery(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        *,
        session_token: str,
        one_time_payment_id: str | None,
    ) -> None:
        task = asyncio.create_task(
            self._deliver_inline_session(
                context,
                session_token=session_token,
                one_time_payment_id=one_time_payment_id,
            )
        )
        if hasattr(task, "cancel"):
            self.inline_delivery_tasks[session_token] = task
        if hasattr(task, "add_done_callback"):
            task.add_done_callback(
                lambda _task: self._cleanup_inline_delivery_task(session_token)
            )

    def _cleanup_inline_delivery_task(self, session_token: str) -> None:
        self.inline_delivery_tasks.pop(session_token, None)
        self._inline_delivery_session_tokens.discard(session_token)

    async def _legacy_instagram_media(
        self, session: dict[str, Any], cache_key: str
    ) -> dict[str, Any] | None:
        """Keep av2's normalized video ID and recover only shortened captions."""
        url = session["normalized_url"]
        cached = self.state_store.get_inline_cached_media(f"instagram:av2:{url}")
        if not cached:
            return None
        item = cached["media_items"][0]
        preview = item.get("caption") or ""
        # av2 used rstrip() before adding the three dots.
        if not preview.endswith("...") or len(preview) < MAX_CAPTION_LENGTH - 3:
            return cached
        token = session["session_token"]
        if not self.state_store.advance_inline_delivery_stage(token, "download"):
            return cached
        output_dir = settings.CACHE_DIR / "inline" / token
        try:
            async with self.job_manager.bounded_execution(
                chat_id=int(session["user_id"]),
                user_id=int(session["user_id"]),
                provider="instagram",
                provider_label=session["provider_label"],
            ):
                output_dir.mkdir(parents=True, exist_ok=True)
                info = await self._download_inline_video_with_retries(
                    ParsedRequestLink(
                        original_url=session["original_url"],
                        normalized_url=url,
                        provider="instagram",
                        provider_label=session["provider_label"],
                    ),
                    output_dir,
                )
            text = description_source(
                info.media_items[0].caption, info.title, info.description
            ).strip()
            if len(text) > MAX_CAPTION_LENGTH and text.startswith(preview[:-3]):
                item["caption"] = text
                self.state_store.save_inline_cached_media(
                    cache_key=cache_key,
                    provider="instagram",
                    normalized_url=url,
                    media_items=cached["media_items"],
                )
        except Exception:
            logger.warning("Could not refresh caption, reusing cached media", exc_info=True)
        finally:
            shutil.rmtree(output_dir, ignore_errors=True)
        return cached

    async def _deliver_inline_session(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        *,
        session_token: str,
        one_time_payment_id: str | None,
    ) -> None:
        """Download, cache, and edit the chosen inline placeholder into media."""

        inline_message_id = None
        editing_rich_message = False
        failure_stage = "preflight"
        try:
            if one_time_payment_id is None:
                claimed_payment = self.state_store.get_claimed_inline_one_time_payment(
                    session_token
                )
                if claimed_payment is not None:
                    one_time_payment_id = str(claimed_payment["payment_id"])

            session = self.state_store.get_inline_session(session_token)
            if session is None or not session.get("inline_message_id"):
                return
            inline_message_id = session["inline_message_id"]
            if session["status"] == "chosen":
                self.state_store.mark_inline_session_status(session_token, "delivering")
                self.state_store.advance_inline_delivery_stage(
                    session_token, "preflight"
                )
                session = self.state_store.get_inline_session(session_token)
            if session is None or session["status"] != "delivering":
                return

            await self._safe_edit_inline_text(
                context,
                inline_message_id=inline_message_id,
                text=ChaosText.inline_preparing(str(session["provider_label"])),
                reply_markup=inline_cancel_keyboard(session_token, language_code="en"),
            )
            if settings.INLINE_STORAGE_CHAT_ID is None:
                transitioned = self.state_store.finish_inline_delivery(
                    session_token,
                    status="failed",
                    failure_class="inline_storage_missing",
                    failure_stage="preflight",
                    error_class=None,
                    retryable=False,
                )
                if not transitioned:
                    return
                failed_session = self.state_store.get_inline_session(session_token)
                if failed_session is not None:
                    self._record_failed_inline_access(failed_session)
                if one_time_payment_id and failed_session is not None:
                    await self._refund_one_time_payment(
                        context,
                        payment_id=one_time_payment_id,
                        user_id=int(failed_session["user_id"]),
                        reason="inline_storage_missing",
                    )
                await self._safe_edit_inline_text(
                    context,
                    inline_message_id=inline_message_id,
                    text=self._inline_failure_text(
                        ChaosText.inline_storage_missing(), session_token
                    ),
                    reply_markup=None,
                )
                return

            cache_key = _inline_media_cache_key(
                str(session["provider"]),
                str(session["normalized_url"]),
            )
            cached = self.state_store.get_inline_cached_media(cache_key)
            if not cached and session["provider"] == "instagram":
                cached = await self._legacy_instagram_media(session, cache_key)
            if cached:
                media_items = cached["media_items"]
            else:
                parsed_link = ParsedRequestLink(
                    original_url=session["original_url"],
                    normalized_url=session["normalized_url"],
                    provider=session["provider"],
                    provider_label=session["provider_label"],
                )
                output_dir = settings.CACHE_DIR / "inline" / session_token
                try:
                    async with self.job_manager.bounded_execution(
                        chat_id=int(session["user_id"]),
                        user_id=int(session["user_id"]),
                        provider=parsed_link.provider,
                        provider_label=parsed_link.provider_label,
                    ):
                        output_dir.mkdir(parents=True, exist_ok=True)
                        failure_stage = "download"
                        if not self.state_store.advance_inline_delivery_stage(
                            session_token, failure_stage
                        ):
                            return
                        video_info = await self._download_inline_video_with_retries(
                            parsed_link, output_dir
                        )
                        failure_stage = "storage_upload"
                        if not self.state_store.advance_inline_delivery_stage(
                            session_token, failure_stage
                        ):
                            return
                        media_items = []
                        items = (
                            video_info.media_items
                            if parsed_link.provider == "twitter"
                            else video_info.media_items[:1]
                        )
                        for item in items:
                            inline_item = await upload_first_media_to_storage(
                                context.bot,
                                storage_chat_id=settings.INLINE_STORAGE_CHAT_ID,
                                video_info=replace(
                                    video_info,
                                    file_path=item.file_path,
                                    media_items=[item],
                                ),
                            )
                            media_items.append(asdict(inline_item))
                finally:
                    shutil.rmtree(output_dir, ignore_errors=True)
                self.state_store.save_inline_cached_media(
                    cache_key=cache_key,
                    provider=parsed_link.provider,
                    normalized_url=parsed_link.normalized_url,
                    media_items=media_items,
                )

            failure_stage = "inline_edit"
            if not self.state_store.advance_inline_delivery_stage(
                session_token, failure_stage
            ):
                return
            first = InlineCachedMediaItem(**media_items[0])
            # Galleries must remain editable via editMessageMedia for navigation.
            rich = build_inline_rich_message(first) if len(media_items) == 1 else None
            if rich:
                editing_rich_message = True
                try:
                    # PTB 22.8 requires a text argument. Override it with None
                    # so only rich_message goes over the wire.
                    await context.bot.edit_message_text(
                        inline_message_id=inline_message_id,
                        text="",
                        api_kwargs={"text": None, "rich_message": rich},
                        reply_markup=None,
                    )
                except BadRequest:
                    editing_rich_message = False
                    logger.info("Telegram rejected rich inline media, using regular media")
            if not editing_rich_message:
                await context.bot.edit_message_media(
                    inline_message_id=inline_message_id,
                    media=build_inline_input_media(first),
                    reply_markup=inline_gallery_keyboard(
                        session_token, 0, len(media_items)
                    ),
                )
            if not self.state_store.finish_inline_delivery(
                session_token, status="delivered"
            ):
                return
            delivered_session = self.state_store.get_inline_session(session_token)
            if delivered_session is not None:
                self._record_successful_inline_access(delivered_session)
            if one_time_payment_id:
                self.state_store.mark_inline_one_time_payment_delivered(
                    one_time_payment_id,
                    request_id=f"inline:{session_token}",
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Inline delivery failed for session %s", session_token)
            failure_class = self._classify_inline_delivery_failure(
                exc,
                failure_stage=failure_stage,
            )
            delivery_unknown = (
                failure_stage == "inline_edit"
                and is_ambiguous_telegram_delivery_error(exc)
            )
            limited = failure_stage == "download" and isinstance(exc, InstagramPublicRateLimit)
            retryable = (limited and one_time_payment_id is None) or (
                failure_stage == "storage_upload"
                and is_retriable_telegram_delivery_error(exc)
            ) or (
                failure_stage == "download"
                and isinstance(exc, DownloadError)
                and self._should_retry_inline_download(exc)
            )
            transitioned = self.state_store.finish_inline_delivery(
                session_token,
                status="delivery_unknown" if delivery_unknown else "failed",
                failure_class=failure_class,
                failure_stage=failure_stage,
                error_class=exc.__class__.__name__,
                retryable=retryable,
            )
            if not transitioned:
                return
            failed_session = self.state_store.get_inline_session(session_token)

            if delivery_unknown:
                # A text edit could erase a successfully delivered rich video.
                if inline_message_id is not None and not editing_rich_message:
                    await self._safe_edit_inline_text(
                        context,
                        inline_message_id=inline_message_id,
                        text=self._inline_failure_text(
                            ChaosText.inline_delivery_unknown("en"), session_token
                        ),
                        reply_markup=None,
                    )
                return

            download_error_text = None
            if limited or isinstance(
                exc, (InstagramMediaUnavailable, InstagramShareUnresolved)
            ):
                download_error_text = ChaosText.failure(
                    classify_failure(exc, stage=FailureStage.ACQUISITION),
                    language_code="en",
                )
            if retryable:
                if inline_message_id is not None:
                    await self._safe_edit_inline_text(
                        context,
                        inline_message_id=inline_message_id,
                        text=self._inline_failure_text(
                            download_error_text or ChaosText.inline_delivery_retryable("en"),
                            session_token,
                        ),
                        reply_markup=inline_retry_keyboard(
                            session_token, language_code="en"
                        ),
                    )
                return

            if failed_session is not None:
                self._record_failed_inline_access(failed_session)
            if one_time_payment_id and failed_session is not None:
                await self._refund_one_time_payment(
                    context,
                    payment_id=one_time_payment_id,
                    user_id=int(failed_session["user_id"]),
                    reason=failure_class,
                )
            if inline_message_id is not None:
                await self._safe_edit_inline_text(
                    context,
                    inline_message_id=inline_message_id,
                    text=self._inline_failure_text(
                        download_error_text or ChaosText.inline_delivery_failed(),
                        session_token,
                    ),
                    reply_markup=None,
                )
        finally:
            self._inline_delivery_session_tokens.discard(session_token)

    async def _download_inline_video_with_retries(
        self, parsed_link: ParsedRequestLink, output_dir: Path
    ) -> VideoInfo:
        attempts = (
            max(1, settings.PROVIDER_TRANSIENT_RETRY_ATTEMPTS)
            if parsed_link.provider == "instagram"
            else 1
        )
        # A timeout after submission can still produce a billable snapshot.
        if (
            parsed_link.provider == "instagram"
            and settings.INSTAGRAM_PUBLIC_PROVIDER
            in ("brightdata", "cobalt_brightdata")
        ):
            from .instagram_public import public_post_url, public_share_url

            url = parsed_link.original_url
            if public_post_url(url) or public_share_url(url):
                attempts = 1
        last_error: DownloadError | None = None
        for attempt in range(attempts):
            downloader = VideoDownloader()
            try:
                return await downloader.download_video(
                    parsed_link.original_url, output_dir
                )
            except DownloadError as error:
                last_error = error
                if attempt == attempts - 1 or not self._should_retry_inline_download(
                    error
                ):
                    raise
                logger.warning(
                    "Retrying inline provider download after failure",
                    extra={
                        "provider": parsed_link.provider,
                        "normalized_url": parsed_link.normalized_url,
                        "attempt": attempt + 1,
                        "attempts": attempts,
                        "error_class": error.__class__.__name__,
                    },
                )
                shutil.rmtree(output_dir, ignore_errors=True)
                output_dir.mkdir(parents=True, exist_ok=True)
                await asyncio.sleep(
                    max(0.0, settings.PROVIDER_RETRY_BACKOFF_SECONDS) * (attempt + 1)
                )
        assert last_error is not None
        raise last_error

    @staticmethod
    def _should_retry_inline_download(error: DownloadError) -> bool:
        if isinstance(error, video_downloader_module.InstagramProviderTimeoutError):
            return False
        error_text = TelegramBot._primary_inline_download_error_text(error)
        if error_text.startswith(
            "instagram provider timed out"
        ) or error_text.startswith("fast_path_error=instagram provider timed out"):
            return False
        return video_downloader_module.is_transient_download_error(
            DownloadError(error_text)
        )

    @staticmethod
    def _primary_inline_download_error_text(error: DownloadError) -> str:
        error_text = str(error).lower()
        if error_text.startswith("download failed:"):
            error_text = error_text.removeprefix("download failed:").strip()
        return error_text.split("(fast_path_error=", 1)[0].strip()

    def _mark_inline_session_failed_and_record_access(
        self,
        session_token: str,
        *,
        failure_class: str,
        failure_stage: str,
        error_class: str | None,
    ) -> dict[str, Any] | None:
        self.state_store.mark_inline_session_failed(
            session_token,
            failure_class=failure_class,
            failure_stage=failure_stage,
            error_class=error_class,
        )
        failed_session = self.state_store.get_inline_session(session_token)
        if failed_session is not None:
            self._record_failed_inline_access(failed_session)
        return failed_session

    @staticmethod
    def _classify_inline_delivery_failure(
        error: Exception, *, failure_stage: str
    ) -> str:
        if failure_stage == "download":
            if isinstance(error, InstagramPublicRateLimit):
                return "provider_rate_limited"
            if isinstance(error, InstagramMediaUnavailable):
                return "media_unavailable"
            if isinstance(error, InstagramShareUnresolved):
                return "share_unresolved"
            return "download_failed"
        if failure_stage == "preflight":
            return "inline_delivery_failed"
        if failure_stage in {"storage_upload", "inline_edit"} and isinstance(
            error, TelegramError
        ):
            return classify_telegram_delivery_error(error)
        return "inline_delivery_failed"

    def _record_successful_inline_access(self, session: dict[str, Any]) -> None:
        record_successful_inline_access(self.state_store, session)

    def _record_failed_inline_access(self, session: dict[str, Any]) -> None:
        record_failed_inline_access(self.state_store, session)

    async def _evaluate_expired_inline_subscription_refunds(
        self,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        for (
            subscription
        ) in self.state_store.list_expired_unchecked_inline_subscriptions():
            user_id = int(subscription["user_id"])
            try:
                started_at = datetime.fromisoformat(str(subscription["started_at"]))
                expires_at = datetime.fromisoformat(str(subscription["expires_at"]))
            except ValueError:
                self.state_store.mark_inline_subscription_auto_refund_failed(
                    user_id,
                    reason="malformed_subscription_period",
                )
                continue
            stats = self.state_store.get_subscription_delivery_stats(
                user_id=user_id,
                started_at=started_at,
                expires_at=expires_at,
            )
            reason = f"failure_rate:{stats['failure_rate']:.2f}"
            if (
                stats["attempts"] > 0
                and stats["failure_rate"]
                >= settings.INLINE_SUBSCRIPTION_AUTO_REFUND_FAILURE_THRESHOLD
            ):
                try:
                    await context.bot.refund_star_payment(
                        user_id=user_id,
                        telegram_payment_charge_id=str(
                            subscription["telegram_payment_charge_id"]
                        ),
                    )
                except TelegramError as exc:
                    self.state_store.mark_inline_subscription_auto_refund_failed(
                        user_id,
                        reason=f"{reason}:{exc.__class__.__name__}",
                    )
                else:
                    self.state_store.mark_inline_subscription_auto_refunded(
                        user_id, reason=reason
                    )
                continue
            self.state_store.mark_inline_subscription_refund_checked(
                user_id, reason=reason
            )

    async def _refund_one_time_payment(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        *,
        payment_id: str,
        user_id: int,
        reason: str,
    ) -> None:
        payment = self.state_store.get_inline_one_time_payment(payment_id)
        if not payment or payment["status"] != "paid":
            return
        try:
            await context.bot.refund_star_payment(
                user_id=user_id,
                telegram_payment_charge_id=payment["telegram_payment_charge_id"],
            )
        except TelegramError as exc:
            self.state_store.mark_inline_one_time_payment_refund_failed(
                payment_id,
                reason=f"{reason}:{exc.__class__.__name__}",
            )
            return
        self.state_store.mark_inline_one_time_payment_refunded(
            payment_id, reason=reason
        )

    def _inline_failure_text(self, text: str, session_token: str) -> str:
        session = self.state_store.get_inline_session(session_token)
        source_url = session.get("original_url") if session else None
        return f"{text}\n\nSource: {source_url}" if source_url else text

    @staticmethod
    async def _safe_edit_inline_text(
        context: ContextTypes.DEFAULT_TYPE,
        *,
        inline_message_id: str,
        text: str,
        reply_markup: InlineKeyboardMarkup | None | object = _REPLY_MARKUP_UNSET,
    ) -> None:
        try:
            kwargs: dict[str, Any] = {
                "inline_message_id": inline_message_id,
                "text": text,
            }
            if reply_markup is not _REPLY_MARKUP_UNSET:
                kwargs["reply_markup"] = reply_markup
            await context.bot.edit_message_text(**kwargs)
        except Exception:
            logger.debug("Failed to edit inline placeholder text", exc_info=True)

    async def _await_request(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        request_context: RequestContext,
        job: SharedJob,
    ) -> None:
        """Wait for a shared job result and deliver it to one requester."""

        def acknowledge_delivery() -> None:
            job.all_media_sent_monotonic = (
                request_context.all_media_sent_monotonic or time.perf_counter()
            )
            job.first_media_sent_monotonic = (
                request_context.first_media_sent_monotonic
                or job.all_media_sent_monotonic
            )
            self.job_manager.mark_delivery_completed(job)

        request_context.on_all_media_sent = acknowledge_delivery
        request_failure: FailureDetails | None = None
        try:
            if not job.result_future:
                raise DownloadError("Job result future was not initialized")
            video_info = await asyncio.shield(job.result_future)
            while True:
                if self.job_manager.is_delivery_request(
                    job, request_context.request_id
                ):
                    if not request_context.quiet_mode:
                        await self._edit_status_message(
                            request_context.status_message,
                            ChaosText.preparing(
                                TextContext(
                                    provider_label=request_context.provider_label,
                                    chaos_enabled=request_context.chaos_enabled,
                                    language_code=request_context.language_code,
                                )
                            ),
                            reply_markup=cancel_keyboard(
                                request_context.request_id,
                                language_code=request_context.language_code,
                            ),
                        )
                    staging_started_at = time.perf_counter()
                    staging_required = self.media_stager is not None and any(
                        not item.telegram_file_id for item in video_info.media_items
                    )
                    upload_bytes = (
                        sum(
                            item.file_path.stat().st_size
                            for item in video_info.media_items
                            if not item.telegram_file_id and item.file_path.exists()
                        )
                        if staging_required
                        else 0
                    )
                    upload_count = sum(
                        not item.telegram_file_id for item in video_info.media_items
                    )
                    try:
                        delivery_info = await self._stage_media_for_delivery(
                            context, request_context, video_info
                        )
                    except Exception as error:
                        request_failure = classify_failure(
                            error,
                            stage=FailureStage.DELIVERY,
                            ambiguous_delivery=False,
                        )
                        setattr(error, "job_failure_details", request_failure)
                        staging_duration_ms = self._elapsed_ms(staging_started_at)
                        await call_state(
                            self.state_store.record_delivery_metrics,
                            job.job_id,
                            delivery_duration_ms=staging_duration_ms,
                            delivery_status="failed",
                            delivery_error_class=error.__class__.__name__,
                        )
                        await call_state(
                            self.state_store.record_delivery_attempt,
                            job_id=job.job_id,
                            request_id=request_context.request_id,
                            stage="storage_upload",
                            status="failed",
                            duration_ms=staging_duration_ms,
                            error_class=error.__class__.__name__,
                        )
                        raise
                    if staging_required:
                        await call_state(
                            self.state_store.record_delivery_attempt,
                            job_id=job.job_id,
                            request_id=request_context.request_id,
                            stage="storage_upload",
                            status="delivered",
                            duration_ms=self._elapsed_ms(staging_started_at),
                            media_bytes=upload_bytes,
                            media_count=upload_count,
                        )

                    delivery_started_at = time.perf_counter()
                    if not request_context.quiet_mode:
                        await self._edit_status_message(
                            request_context.status_message,
                            ChaosText.sending(
                                TextContext(
                                    provider_label=request_context.provider_label,
                                    chaos_enabled=request_context.chaos_enabled,
                                    language_code=request_context.language_code,
                                )
                            ),
                            reply_markup=None,
                        )
                    try:
                        restage_duration_ms = await self._send_staged_media(
                            context, request_context, delivery_info
                        )
                        # Never yield to cancellation after an acknowledged send
                        # while another requester can still be promoted to resend.
                        acknowledge_delivery()
                        if restage_duration_ms is not None:
                            await call_state(
                                self.state_store.record_delivery_attempt,
                                job_id=job.job_id,
                                request_id=request_context.request_id,
                                stage="storage_upload",
                                status="delivered",
                                duration_ms=restage_duration_ms,
                            )
                        await call_state(
                            self.state_store.record_delivery_metrics,
                            job.job_id,
                            delivery_duration_ms=self._elapsed_ms(delivery_started_at),
                            delivery_status="delivered",
                        )
                        await call_state(
                            self.state_store.record_delivery_attempt,
                            job_id=job.job_id,
                            request_id=request_context.request_id,
                            stage="user_send",
                            status="delivered",
                            duration_ms=self._elapsed_ms(delivery_started_at),
                        )
                    except Exception as error:
                        delivery_duration_ms = self._elapsed_ms(delivery_started_at)
                        storage_upload_attempted = getattr(
                            error, "telegram_storage_upload_attempted", False
                        )
                        restage_duration_ms = getattr(
                            error, "telegram_storage_upload_duration_ms", None
                        )
                        user_send_ambiguous = getattr(
                            error, "telegram_user_send_ambiguous", False
                        )
                        delivery_status = (
                            "unknown"
                            if (
                                is_ambiguous_telegram_delivery_error(error)
                                or user_send_ambiguous
                            )
                            and not storage_upload_attempted
                            else "failed"
                        )
                        request_failure = classify_failure(
                            error,
                            stage=FailureStage.DELIVERY,
                            ambiguous_delivery=delivery_status == "unknown",
                        )
                        setattr(error, "job_failure_details", request_failure)
                        if restage_duration_ms is not None:
                            await call_state(
                                self.state_store.record_delivery_attempt,
                                job_id=job.job_id,
                                request_id=request_context.request_id,
                                stage="storage_upload",
                                status="delivered",
                                duration_ms=restage_duration_ms,
                            )
                        await call_state(
                            self.state_store.record_delivery_metrics,
                            job.job_id,
                            delivery_duration_ms=delivery_duration_ms,
                            delivery_status=delivery_status,
                            delivery_error_class=error.__class__.__name__,
                        )
                        await call_state(
                            self.state_store.record_delivery_attempt,
                            job_id=job.job_id,
                            request_id=request_context.request_id,
                            stage=(
                                "storage_upload"
                                if storage_upload_attempted
                                else "user_send"
                            ),
                            status=delivery_status,
                            duration_ms=delivery_duration_ms,
                            error_class=error.__class__.__name__,
                        )
                        if (
                            delivery_status == "unknown"
                            and not storage_upload_attempted
                        ):
                            # Telegram may have accepted the send before the timeout.
                            # Do not replay it, but report the unknown outcome to every waiter.
                            self.job_manager.mark_delivery_unknown(job, error)
                            raise
                        handed_off = self.job_manager.mark_delivery_failed(
                            job,
                            request_context.request_id,
                            error,
                        )
                        if handed_off:
                            logger.warning(
                                "Delivery handoff triggered after Telegram send failure",
                                extra={
                                    "request_id": request_context.request_id,
                                    "job_id": job.job_id,
                                    "chat_id": request_context.chat_id,
                                },
                            )
                            continue
                        raise
                    break
                delivered = await self.job_manager.wait_for_delivery(job)
                if delivered:
                    break
                if job.delivery_request_id is not None:
                    continue
                if job.last_delivery_error is not None:
                    raise job.last_delivery_error
                raise RuntimeError("Shared delivery finished without a result")
            await self._record_request_latency(request_context, "delivered", job)
            self.job_manager.mark_request_completed(
                request_context.request_id,
                cache_hit=video_info.from_cache,
            )
            await self._delete_status_message(request_context.status_message)
            if (
                not video_info.from_cache
                and not settings.RESULT_CACHE_ENABLED
                and len(job.requesters) == 1
            ):
                self._cleanup_files([item.file_path for item in video_info.media_items])
        except asyncio.CancelledError:
            if job.all_media_sent_monotonic is not None:
                await self._record_request_latency(request_context, "delivered", job)
                self.job_manager.mark_request_completed(request_context.request_id)
            else:
                await self._record_request_latency(request_context, "cancelled", job)
                self.job_manager.mark_request_failed(
                    request_context.request_id, status="cancelled"
                )
            raise
        except Exception as error:
            failure = (
                getattr(error, "job_failure_details", None)
                or job.failure
                or request_failure
                or classify_failure(error, stage=FailureStage.ACQUISITION)
            )
            await self._record_request_latency(
                request_context,
                "unknown" if failure.reason.value == "delivery_ambiguous" else "failed",
                job,
            )
            error_message = ChaosText.failure(
                failure,
                chaos_enabled=request_context.chaos_enabled,
                language_code=request_context.language_code,
            )
            logger.exception("Request failed (%s)", failure.reason.value)
            if self.job_manager.is_delivery_request(job, request_context.request_id):
                self.job_manager.mark_delivery_failed(
                    job, request_context.request_id, error
                )
            markup = (
                retry_keyboard(
                    request_context.request_id,
                    language_code=request_context.language_code,
                )
                if failure.retryable
                else None
            )
            await self._safe_edit_text(
                request_context.status_message,
                error_message,
                reply_markup=markup,
            )
            self.job_manager.mark_request_failed(
                request_context.request_id,
                status="failed",
                failure=failure,
            )

    async def _record_request_latency(
        self, request_context: RequestContext, status: str, job: SharedJob
    ) -> None:
        """Record actual receipt-to-send time before cosmetic cleanup."""
        end = job.all_media_sent_monotonic if status == "delivered" else None
        first = (
            request_context.first_media_sent_monotonic or job.first_media_sent_monotonic
        )
        await call_state(
            self.state_store.record_request_outcome,
            request_context.request_id,
            status=status,
            total_duration_ms=max(
                0,
                round(
                    ((end or time.perf_counter()) - request_context.received_monotonic)
                    * 1000
                ),
            ),
            first_media_ms=(
                max(0, round((first - request_context.received_monotonic) * 1000))
                if first is not None
                else None
            ),
        )

    def _build_job_executor(
        self,
        chat_id: int,
        parsed_link: ParsedRequestLink,
        context: ContextTypes.DEFAULT_TYPE,
    ):
        """Create the underlying shared job executor closure."""

        async def _execute(job: SharedJob) -> VideoInfo:
            cached = None
            if settings.RESULT_CACHE_ENABLED:
                cached = await call_state(
                    self.state_store.get_cached_result,
                    chat_id,
                    parsed_link.normalized_url,
                )
            if cached:
                await call_state(self.state_store.record_cache_hit, job.job_id)
                return self._video_info_from_cache(cached)

            downloader = VideoDownloader()
            cache_segment = (
                parsed_link.normalized_url.replace("https://", "")
                .replace("http://", "")
                .replace("/", "_")
            )
            output_dir = (
                settings.CACHE_DIR / parsed_link.provider / cache_segment
                if settings.RESULT_CACHE_ENABLED
                else settings.TEMP_DIR / parsed_link.provider
            )
            output_dir.mkdir(parents=True, exist_ok=True)
            download_started_at = time.perf_counter()

            staging_request_id = job.delivery_request_id or next(
                iter(getattr(job, "requesters", {})), job.job_id
            )

            async def record_race_staging(attempt):
                await call_state(
                    self.state_store.record_delivery_attempt,
                    job_id=job.job_id,
                    request_id=job.delivery_request_id or staging_request_id,
                    **{
                        key: value
                        for key, value in attempt.items()
                        if key != "candidate"
                    },
                )

            def provider_duration_ms():
                preparation_ms = getattr(
                    downloader, "last_race_download_duration_ms", None
                )
                if preparation_ms is not None:
                    return preparation_ms
                return max(
                    0,
                    self._elapsed_ms(download_started_at)
                    - getattr(downloader, "last_race_staging_duration_ms", 0),
                )

            try:
                if parsed_link.provider == "instagram":
                    from .instagram_delivery_race import prepare_instagram_delivery

                    video_info = await prepare_instagram_delivery(
                        downloader,
                        parsed_link.original_url,
                        output_dir,
                        context.bot,
                        getattr(self, "media_stager", None),
                        on_staging_attempt=record_race_staging,
                        on_account_health=lambda event: self._notify_owner_about_low_account_pool(
                            context, event
                        ),
                    )
                else:
                    video_info = await downloader.download_video(
                        parsed_link.original_url, output_dir
                    )
            except Exception as error:
                await call_state(
                    self._record_provider_metrics,
                    job.job_id,
                    getattr(downloader, "last_provider_metrics", None),
                    download_duration_ms=provider_duration_ms(),
                    failure_class=error.__class__.__name__,
                )
                await self._notify_owner_about_low_account_pool(
                    context,
                    getattr(downloader, "last_account_health_event", None),
                )
                raise
            await call_state(
                self._record_provider_metrics,
                job.job_id,
                getattr(downloader, "last_provider_metrics", None),
                download_duration_ms=provider_duration_ms(),
            )
            if settings.RESULT_CACHE_ENABLED:
                await call_state(
                    self.state_store.save_cached_result,
                    chat_id=chat_id,
                    normalized_url=parsed_link.normalized_url,
                    provider=parsed_link.provider,
                    title=description_source(video_info.title, video_info.description),
                    media_items=[
                        {
                            "file_path": str(item.file_path),
                            "media_type": item.media_type,
                            "caption": item.caption,
                            "duration": item.duration,
                            "width": item.width,
                            "height": item.height,
                            "telegram_file_id": item.telegram_file_id,
                        }
                        for item in video_info.media_items
                    ],
                    ttl_seconds=settings.RECENT_RESULT_TTL_SECONDS,
                )
            await self._notify_owner_about_low_account_pool(
                context,
                getattr(downloader, "last_account_health_event", None),
            )
            return video_info

        return _execute

    def _record_provider_metrics(
        self,
        job_id: str,
        provider_metrics: Any | None,
        *,
        download_duration_ms: int,
        failure_class: str | None = None,
    ) -> None:
        record_provider_metrics(
            self.state_store,
            job_id,
            provider_metrics,
            download_duration_ms=download_duration_ms,
            failure_class=failure_class,
        )

    @staticmethod
    def _elapsed_ms(started_at: float) -> int:
        return max(0, round((time.perf_counter() - started_at) * 1000))

    @staticmethod
    def _format_performance_summary(performance: dict) -> str:
        return format_performance_summary(performance)

    def _build_admin_performance_summary(
        self,
        *,
        chat_id: int | None,
        duplicate_joins: int,
        recent_failures: list[tuple[str, str, str, str]],
    ) -> dict[str, Any]:
        return build_admin_performance_summary(
            self.state_store,
            chat_id=chat_id,
            duplicate_joins=duplicate_joins,
            recent_failures=recent_failures,
        )

    async def _on_job_state_change(self, job: SharedJob) -> None:
        """Propagate shared job state changes to per-request status messages."""
        if job.state not in {"running", "failed", "cancelled"}:
            return
        for request_id, request_context in list(self.request_contexts.items()):
            if request_id not in job.requesters:
                continue
            if job.state == "running":
                if request_context.quiet_mode or request_context.joined_existing:
                    continue
                text = ChaosText.running(
                    TextContext(
                        provider_label=request_context.provider_label,
                        chaos_enabled=request_context.chaos_enabled,
                        language_code=request_context.language_code,
                    )
                )
                await self._edit_status_message(
                    request_context.status_message,
                    text,
                    reply_markup=cancel_keyboard(
                        request_id,
                        language_code=request_context.language_code,
                    ),
                )
            elif job.state == "cancelled":
                text = ChaosText.cancelled(
                    request_context.chaos_enabled, request_context.language_code
                )
                await self._safe_edit_text(
                    request_context.status_message,
                    text,
                    reply_markup=None,
                )
            else:
                failure = job.failure or classify_failure(
                    RuntimeError("unknown provider failure"),
                    stage=FailureStage.ACQUISITION,
                )
                text = ChaosText.failure(
                    failure,
                    chaos_enabled=request_context.chaos_enabled,
                    language_code=request_context.language_code,
                )
                markup = (
                    retry_keyboard(
                        request_id,
                        language_code=request_context.language_code,
                    )
                    if failure.retryable
                    else None
                )
                await self._safe_edit_text(
                    request_context.status_message,
                    text,
                    reply_markup=markup,
                )

    async def _global_error_handler(
        self, update: object, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle unhandled Telegram polling/runtime exceptions."""
        error = context.error
        if isinstance(error, BadRequest):
            logger.error(
                "Telegram API request rejected",
                extra={
                    "failure_class": classify_telegram_delivery_error(error),
                    "error": str(error),
                },
            )
            return
        if isinstance(error, NetworkError):
            logger.warning(
                "Transient Telegram network error",
                extra={"failure_class": "telegram_network", "error": str(error)},
            )
            return
        if isinstance(error, TelegramError):
            logger.error(
                "Telegram API error",
                extra={"failure_class": "telegram_api", "error": str(error)},
            )
            return

        logger.exception(
            "Unhandled Telegram runtime error",
            extra={"failure_class": "telegram_unhandled", "error": str(error)},
        )

    async def _send_media(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        request_context: RequestContext,
        video_info: VideoInfo,
    ) -> None:
        """Send one media item or a multi-item album based on downloader result."""
        delivery_info = await self._stage_media_for_delivery(
            context, request_context, video_info
        )
        await self._send_staged_media(context, request_context, delivery_info)

    async def _stage_media_for_delivery(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        request_context: RequestContext,
        video_info: VideoInfo,
    ) -> VideoInfo:
        """Stage local media privately so final user delivery uses file IDs."""
        delivery_info = video_info
        if self.media_stager and any(
            not item.telegram_file_id for item in video_info.media_items
        ):
            try:
                staged_items = await self.media_stager.stage_media(
                    context.bot, video_info.media_items
                )
            finally:
                # Preserve successful uploads even when another album item fails.
                await call_state(
                    self.state_store.update_cached_telegram_file_ids,
                    request_context.chat_id,
                    request_context.normalized_url,
                    [item.telegram_file_id for item in video_info.media_items],
                )
            self.media_sender.cleanup_large_staged_files(staged_items)
            delivery_info = replace(video_info, media_items=staged_items)
        return delivery_info

    async def _send_staged_media(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        request_context: RequestContext,
        video_info: VideoInfo,
    ) -> int | None:
        """Send staged file IDs to the user chat without ambiguous retries."""
        try:
            await self.media_sender.send_media(
                context,
                request_context,
                video_info,
                fallback_to_local_on_rejected_file_id=self.media_stager is None,
            )
            return None
        except RejectedTelegramFileIdError as error:
            if self.media_stager is None:
                raise
            if getattr(error, "telegram_user_send_ambiguous", False):
                raise
            restage_started_at = time.perf_counter()
            recovery_dir = None
            recovery_complete = False
            try:
                recovered_info = None
                if any(not item.file_path.is_file() for item in video_info.media_items):
                    # Direct URL winners retain durable IDs but no local files. Once
                    # an ID is definitively rejected, do not serve this cache again.
                    await call_state(
                        self.state_store.invalidate_cached_result,
                        request_context.chat_id,
                        request_context.normalized_url,
                    )
                    recovery_dir = Path(
                        tempfile.mkdtemp(
                            prefix="telegram-restage-", dir=settings.TEMP_DIR
                        )
                    )
                    recovered_info = await VideoDownloader().download_video(
                        request_context.original_url, recovery_dir
                    )
                try:
                    staged_items = await self.media_stager.stage_media(
                        context.bot,
                        (recovered_info or video_info).media_items,
                        force=True,
                    )
                except Exception as error:
                    setattr(error, "telegram_storage_upload_attempted", True)
                    raise
                if recovered_info is not None:
                    recovered_info.media_items = staged_items
                    # Keep the shared job result current for subsequent delivery
                    # owners, including a changed album length or media type.
                    vars(video_info).update(vars(recovered_info))
                    if settings.RESULT_CACHE_ENABLED:
                        parsed = RequestParser._parse_supported_url(
                            request_context.original_url
                        )
                        await call_state(
                            self.state_store.save_cached_result,
                            chat_id=request_context.chat_id,
                            normalized_url=request_context.normalized_url,
                            provider=parsed.provider if parsed else "unknown",
                            title=description_source(
                                video_info.title, video_info.description
                            ),
                            media_items=[
                                {
                                    "file_path": str(item.file_path),
                                    "media_type": item.media_type,
                                    "caption": item.caption,
                                    "duration": item.duration,
                                    "width": item.width,
                                    "height": item.height,
                                    "telegram_file_id": item.telegram_file_id,
                                }
                                for item in staged_items
                            ],
                            ttl_seconds=settings.RECENT_RESULT_TTL_SECONDS,
                        )
                else:
                    video_info.media_items = staged_items
                    await call_state(
                        self.state_store.update_cached_telegram_file_ids,
                        request_context.chat_id,
                        request_context.normalized_url,
                        [item.telegram_file_id for item in staged_items],
                    )
                restage_duration_ms = self._elapsed_ms(restage_started_at)
                try:
                    await self.media_sender.send_media(
                        context,
                        request_context,
                        replace(video_info, media_items=staged_items),
                        fallback_to_local_on_rejected_file_id=False,
                    )
                except Exception as error:
                    setattr(
                        error,
                        "telegram_storage_upload_duration_ms",
                        restage_duration_ms,
                    )
                    raise
                recovery_complete = True
                return restage_duration_ms
            finally:
                if recovery_dir is not None and (
                    not recovery_complete or not settings.RESULT_CACHE_ENABLED
                ):
                    try:
                        if not recovery_complete:
                            await call_state(
                                self.state_store.invalidate_cached_result,
                                request_context.chat_id,
                                request_context.normalized_url,
                            )
                    finally:
                        await call_state(
                            shutil.rmtree, recovery_dir, ignore_errors=True
                        )

    @staticmethod
    def _cleanup_files(files: list[Path]) -> None:
        """Delete downloaded files safely."""
        TelegramMediaSender.cleanup_files(files)

    def _purge_expired_cache(self) -> None:
        """Delete expired cache files and state rows."""
        purge_expired_cache_files(
            self.state_store,
            result_cache_enabled=settings.RESULT_CACHE_ENABLED,
        )

    @staticmethod
    def _video_info_from_cache(cached: CachedMediaEntry) -> VideoInfo:
        return video_info_from_cache(cached)

    @staticmethod
    def _build_submission_message(
        provider_label: str,
        *,
        queue_position: int,
        joined_existing: bool = False,
        chaos_enabled: bool = False,
        language_code: str = "ru",
    ) -> str:
        return build_submission_message(
            provider_label,
            queue_position=queue_position,
            joined_existing=joined_existing,
            chaos_enabled=chaos_enabled,
            language_code=language_code,
        )

    @classmethod
    def _build_caption_text(cls, title: str) -> str:
        """Build a Telegram-safe media caption."""
        return TelegramMediaSender.build_caption_text(title)

    @staticmethod
    def _telegram_video_kwargs(media_item: MediaItem) -> VideoOptions:
        """Build optional Telegram video metadata from a media item."""
        return TelegramMediaSender.telegram_video_kwargs(media_item)

    @staticmethod
    def _build_error_message(
        error: Exception,
        *,
        chaos_enabled: bool = False,
        language_code: str = "ru",
    ) -> str:
        return build_error_message(
            error, chaos_enabled=chaos_enabled, language_code=language_code
        )

    @staticmethod
    async def _edit_status_message(
        message: Message,
        text: str,
        *,
        reply_markup: InlineKeyboardMarkup | None | object = _REPLY_MARKUP_UNSET,
    ) -> None:
        """Try to edit a transient status message without creating extra chat noise."""
        if reply_markup is _REPLY_MARKUP_UNSET:
            await edit_status_message(message, text)
        else:
            await edit_status_message(message, text, reply_markup=reply_markup)

    @staticmethod
    async def _safe_edit_text(
        message: Message,
        text: str,
        *,
        reply_markup: InlineKeyboardMarkup | None | object = _REPLY_MARKUP_UNSET,
    ) -> None:
        """Edit status text, falling back to a new visible reply for important states."""
        if reply_markup is _REPLY_MARKUP_UNSET:
            await safe_edit_text(message, text)
        else:
            await safe_edit_text(message, text, reply_markup=reply_markup)

    @staticmethod
    async def _delete_status_message(message: Message) -> None:
        """Delete a transient status message after successful completion."""
        await delete_status_message(message)

    @staticmethod
    def _user_label(update: Update) -> str:
        return user_label(update)

    @staticmethod
    def _request_user_id(update: Update) -> int | None:
        return request_user_id(update)

    @classmethod
    def _request_user_label(cls, update: Update) -> str:
        return request_user_label(update)

    def _language_for_update(self, update: Update) -> str:
        """Resolve explicit user preference, then Telegram profile language, then English."""
        user = update.effective_user
        if user is None:
            return "en"
        stored_language = self.state_store.get_user_language(user.id)
        if stored_language in {"en", "ru"}:
            return stored_language
        return self._language_from_profile(getattr(user, "language_code", None))

    @staticmethod
    def _language_from_profile(language_code: str | None) -> str:
        return language_from_profile(language_code)

    async def _toggle_group_setting(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        *,
        setting_name: str,
        command_name: str,
        label: str,
    ) -> None:
        """Update a boolean group setting after owner validation."""
        if not update.message or not update.effective_chat or not update.effective_user:
            return
        if not await self._require_owner(update):
            return
        desired = self._parse_toggle_arg(context.args[0] if context.args else "")
        if desired is None:
            await update.message.reply_text(ChaosText.setting_usage(command_name))
            return
        result = self.state_store.update_group_settings(
            update.effective_chat.id, **{setting_name: desired}
        )
        await update.message.reply_text(
            ChaosText.setting_updated(label, result[setting_name])
        )

    async def _set_numeric_group_setting(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        *,
        setting_name: str,
        command_name: str,
        label: str,
    ) -> None:
        """Update an integer group setting after owner validation."""
        if not update.message or not update.effective_chat:
            return
        if not await self._require_owner(update):
            return
        value = self._parse_positive_int_arg(context.args[0] if context.args else "")
        if value is None:
            await update.message.reply_text(
                ChaosText.numeric_setting_usage(command_name)
            )
            return
        result = self.state_store.update_group_settings(
            update.effective_chat.id, **{setting_name: value}
        )
        if setting_name == "chat_max_concurrent_jobs":
            self.job_manager.update_chat_limits(
                update.effective_chat.id, chat_limit=value
            )
        elif setting_name == "user_max_active_jobs":
            self.job_manager.update_chat_limits(
                update.effective_chat.id, user_limit=value
            )
        await update.message.reply_text(
            ChaosText.numeric_setting_updated(label, result[setting_name])
        )

    @staticmethod
    def _ru_on_off(value: bool, *, feminine: bool = False) -> str:
        if feminine:
            return "включена" if value else "выключена"
        return "включен" if value else "выключен"

    async def _require_owner(self, update: Update) -> bool:
        """Return whether the sender is the configured bot owner."""
        if not update.message or not update.effective_user:
            return False
        if settings.BOT_OWNER_USER_ID is None:
            await update.message.reply_text(ChaosText.owner_unconfigured())
            return False
        if update.effective_user.id != settings.BOT_OWNER_USER_ID:
            await update.message.reply_text(ChaosText.owner_required())
            return False
        return True

    async def _require_chaos_admin(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> bool:
        """Return whether the sender can manage chat-level chaos mode."""
        if not update.message or not update.effective_chat or not update.effective_user:
            return False
        if getattr(update.effective_chat, "type", "") == "private":
            return True
        if (
            settings.BOT_OWNER_USER_ID is not None
            and update.effective_user.id == settings.BOT_OWNER_USER_ID
        ):
            return True
        try:
            member = await context.bot.get_chat_member(
                update.effective_chat.id,
                update.effective_user.id,
            )
        except Exception:
            await update.message.reply_text(
                ChaosText.admin_required(self._language_for_update(update))
            )
            return False
        if getattr(member, "status", "") in {"administrator", "creator"}:
            return True
        await update.message.reply_text(
            ChaosText.admin_required(self._language_for_update(update))
        )
        return False

    @staticmethod
    def _parse_toggle_arg(value: str) -> bool | None:
        return parse_toggle_arg(value)

    @staticmethod
    def _parse_positive_int_arg(value: str) -> int | None:
        return parse_positive_int_arg(value)

    async def _notify_owner_about_low_account_pool(self, context, event) -> None:
        if event is None or not event.should_alert_owner:
            return
        if settings.BOT_OWNER_USER_ID is None:
            logger.warning(
                "Skipping low account pool owner alert: BOT_OWNER_USER_ID is not configured"
            )
            return
        if not getattr(context, "bot", None):
            logger.warning(
                "Skipping low account pool owner alert: Telegram bot context is unavailable"
            )
            return

        text = (
            "Instagram account pool warning:\n"
            f"Usable accounts left: {event.available_accounts} of {event.total_accounts}.\n"
            f"Low-watermark threshold: {event.low_watermark}.\n"
            f"Last removed account: {event.username}.\n"
            f"Reason: {event.reason} after {event.consecutive_failures} sequential failures."
        )
        await self.instagram_health.notify_pool(context.bot, event.available_accounts, text)

    def _cleanup_request_task(self, request_id: str) -> None:
        self.active_request_tasks.pop(request_id, None)
        self.request_contexts.pop(request_id, None)

    def run(self) -> None:
        """Start the Telegram bot."""
        if not settings.BOT_TOKEN:
            raise ValueError("BOT_TOKEN is not set in environment variables")

        self.application, mode = build_telegram_application(self)
        if mode == "legacy_redirect":
            logger.info("Bot started in legacy redirect mode")
            self.application.run_polling()
            return

        logger.info("Bot started and ready to process messages")
        self.application.run_polling()
