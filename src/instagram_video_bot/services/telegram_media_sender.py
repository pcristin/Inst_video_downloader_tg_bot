"""Telegram media delivery service."""

from __future__ import annotations

import datetime as dtm
import logging
from collections.abc import Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import Any, BinaryIO, Protocol, TypedDict, Unpack

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
)
from telegram.error import BadRequest, EndPointNotFound, TelegramError
from telegram.ext import ContextTypes

from ..config.settings import settings
from .download_models import MediaItem, VideoInfo
from .async_state import call_state
from .rich_text import RichText, media_caption_rich_text
from .state_store import StateStore
from .telegram.caption_actions import FullCaptions
from .telegram.rich_media import (
    MAX_CAPTION_LENGTH,
    description_source,
    rich_attachment,
    send_rich_media,
)
from .telegram_media_files import (
    cleanup_large_staged_files,
    cleanup_media_files,
    effective_upload_limit_bytes,
    media_input,
    validate_media_path,
)
from .telegram_media_retry import (
    TelegramTimeouts,
    build_telegram_timeout_kwargs,
    call_telegram_with_retries,
)

logger = logging.getLogger(__name__)


class RejectedTelegramFileIdError(TelegramError):
    """A cached file ID was rejected before Telegram accepted a user send."""


class VideoOptions(TypedDict, total=False):
    width: int
    height: int
    duration: dtm.timedelta
    supports_streaming: bool


class MediaRequestContext(Protocol):
    """Request fields required to send and cache Telegram media."""

    chat_id: int
    user_id: int
    normalized_url: str
    original_message_id: int
    request_id: str


class TelegramMediaSender:
    """Send downloaded media to Telegram and persist reusable file IDs."""

    MAX_MEDIA_CAPTION_LENGTH = MAX_CAPTION_LENGTH
    TELEGRAM_MEDIA_GROUP_LIMIT = 10

    def __init__(self, state_store: StateStore):
        self.state_store = state_store
        self.full_captions = FullCaptions(settings.RECENT_RESULT_TTL_SECONDS)

    async def send_media(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        request_context: MediaRequestContext,
        video_info: VideoInfo,
        *,
        fallback_to_local_on_rejected_file_id: bool = True,
    ) -> None:
        """Send one media item or a multi-item album based on downloader result."""
        media_items = video_info.media_items
        source_text = description_source(
            video_info.title,
            video_info.description,
            *(item.caption for item in media_items),
        )
        caption = self.build_caption(source_text)
        full_caption = (
            source_text
            if len(source_text.strip()) > self.MAX_MEDIA_CAPTION_LENGTH
            else None
        )
        caption_button = None
        if (
            len(media_items) > 1
            and full_caption
            and getattr(request_context, "user_id", None) is not None
        ):
            caption_button = self.full_captions.button(
                source_text,
                request_context.chat_id,
                request_context.user_id,
                getattr(request_context, "language_code", "en"),
            )

        telegram_file_ids: list[str | None] = []

        if len(media_items) == 1:
            media_item = media_items[0]
            telegram_file_ids.append(
                await self._send_single_media_item(
                    context,
                    request_context,
                    media_item,
                    caption,
                    fallback_to_local_on_rejected_file_id,
                    offer_video_actions=True,
                    full_caption=full_caption,
                )
            )
            self._mark_first_media_sent(request_context)
            self._mark_all_media_sent(request_context)
            await self._persist_telegram_file_ids(
                request_context, media_items, telegram_file_ids
            )
            return

        self.validate_media_files(
            [
                media_item.file_path
                for media_item in media_items
                if not media_item.telegram_file_id
            ]
        )
        caption_available = caption
        for offset in range(0, len(media_items), self.TELEGRAM_MEDIA_GROUP_LIMIT):
            chunk = media_items[offset : offset + self.TELEGRAM_MEDIA_GROUP_LIMIT]
            chunk_caption = caption_available if offset == 0 else None
            try:
                if len(chunk) == 1:
                    telegram_file_ids.append(
                        await self._send_single_media_item(
                            context,
                            request_context,
                            chunk[0],
                            chunk_caption,
                            fallback_to_local_on_rejected_file_id,
                        )
                    )
                else:
                    telegram_file_ids.extend(
                        await self._send_media_group_chunk(
                            context,
                            request_context,
                            chunk,
                            chunk_caption,
                            fallback_to_local_on_rejected_file_id,
                        )
                    )
                self._mark_first_media_sent(request_context)
            except RejectedTelegramFileIdError as error:
                if offset:
                    setattr(error, "telegram_user_send_ambiguous", True)
                raise
        self._mark_all_media_sent(request_context)
        await self._persist_telegram_file_ids(
            request_context, media_items, telegram_file_ids
        )

        if caption_button:
            try:
                await context.bot.send_message(
                    chat_id=request_context.chat_id,
                    reply_to_message_id=request_context.original_message_id,
                    text=(
                        "Подпись к альбому"
                        if getattr(request_context, "language_code", "en") == "ru"
                        else "Album caption"
                    ),
                    reply_markup=InlineKeyboardMarkup([[caption_button]]),
                )
            except Exception:
                # The album was acknowledged. An optional action must not replay it.
                logger.warning(
                    "Could not send full-caption button for delivered album",
                    exc_info=True,
                )

    @staticmethod
    def _mark_all_media_sent(request_context: MediaRequestContext) -> None:
        mark = getattr(request_context, "mark_all_media_sent", None)
        if mark is not None:
            mark()

    @staticmethod
    def _mark_first_media_sent(request_context: MediaRequestContext) -> None:
        mark = getattr(request_context, "mark_first_media_sent", None)
        if mark is not None:
            mark()

    @staticmethod
    def validate_media_files(files: list[Path]) -> None:
        """Validate that all files exist and are non-empty."""
        for file_path in files:
            validate_media_path(
                file_path,
                max_upload_bytes=effective_upload_limit_bytes(
                    settings.TELEGRAM_LOCAL_MODE,
                    settings.TELEGRAM_MAX_UPLOAD_BYTES,
                ),
            )

    async def _send_single_media_item(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        request_context: MediaRequestContext,
        media_item: MediaItem,
        caption: RichText | None,
        fallback_to_local_on_rejected_file_id: bool,
        offer_video_actions: bool = False,
        full_caption: str | None = None,
    ) -> str | None:
        rows: list[list[InlineKeyboardButton]] = []
        if (
            offer_video_actions
            and media_item.media_type == "video"
            and getattr(request_context, "request_id", None)
        ):
            russian = getattr(request_context, "language_code", "en") == "ru"
            actions = []
            if (
                settings.RESULT_CACHE_ENABLED
                and media_item.file_path.is_file()
                and media_item.file_path.stat().st_size
                <= settings.TELEGRAM_LARGE_FILE_CACHE_THRESHOLD_BYTES
            ):
                actions.append(
                    InlineKeyboardButton(
                        "🎵 Аудио" if russian else "🎵 Send audio",
                        callback_data=f"audio:{request_context.request_id}",
                    )
                )
            actions.append(
                InlineKeyboardButton(
                    "✂️ Обрезать видео" if russian else "✂️ Trim video",
                    callback_data=f"clip:{request_context.request_id}",
                )
            )
            rows.append(actions)
            rows.append(
                [
                    InlineKeyboardButton(
                        "🎞 GIF", callback_data=f"gif:{request_context.request_id}"
                    ),
                    InlineKeyboardButton(
                        "🪃 Бумеранг" if russian else "🪃 Boomerang",
                        callback_data=f"boomerang:{request_context.request_id}",
                    ),
                ]
            )
        markup = InlineKeyboardMarkup(rows) if rows else None
        if media_item.telegram_file_id:
            try:
                message = await self._send_single_media_value(
                    context,
                    request_context,
                    media_item,
                    caption,
                    media_item.telegram_file_id,
                    reply_markup=markup,
                    full_caption=full_caption,
                )
                return self.extract_telegram_file_id(message, media_item.media_type)
            except BadRequest as exc:
                if not self.is_rejected_telegram_file_id(exc):
                    raise
                if not fallback_to_local_on_rejected_file_id:
                    raise RejectedTelegramFileIdError(str(exc)) from exc
                logger.info(
                    "Cached Telegram file_id rejected; retrying local media upload",
                    extra={
                        "chat_id": request_context.chat_id,
                        "media_type": media_item.media_type,
                        "failure_class": "telegram_file_id_rejected",
                    },
                )

        self.validate_media_files([media_item.file_path])

        async def upload_local_media(
            **timeout_kwargs: Unpack[TelegramTimeouts],
        ) -> Message | dict[str, Any]:
            with media_input(
                media_item.file_path,
                local_mode=settings.TELEGRAM_LOCAL_MODE,
                max_upload_bytes=effective_upload_limit_bytes(
                    settings.TELEGRAM_LOCAL_MODE,
                    settings.TELEGRAM_MAX_UPLOAD_BYTES,
                ),
                shared_root=settings.TEMP_DIR,
            ) as media_file:
                return await self._send_single_media_value(
                    context,
                    request_context,
                    media_item,
                    caption,
                    media_file,
                    timeout_kwargs=timeout_kwargs,
                    reply_markup=markup,
                    full_caption=full_caption,
                )

        message = await call_telegram_with_retries(
            upload_local_media,
            attempts=settings.TELEGRAM_MEDIA_UPLOAD_RETRY_ATTEMPTS,
            backoff_seconds=settings.TELEGRAM_MEDIA_UPLOAD_RETRY_BACKOFF_SECONDS,
            timeout_kwargs=self._telegram_media_timeout_kwargs(),
            retry_network_errors=False,
            context={
                "chat_id": request_context.chat_id,
                "media_type": media_item.media_type,
            },
        )
        return self.extract_telegram_file_id(message, media_item.media_type)

    async def _send_single_media_value(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        request_context: MediaRequestContext,
        media_item: MediaItem,
        caption: RichText | None,
        media_value: Any,
        *,
        timeout_kwargs: TelegramTimeouts | None = None,
        reply_markup: InlineKeyboardMarkup | None = None,
        full_caption: str | None = None,
    ) -> Message | dict[str, Any]:
        timeout_kwargs = timeout_kwargs or {}
        if full_caption:
            language = getattr(request_context, "language_code", "en")
            try:
                result = await send_rich_media(
                    context.bot,
                    chat_id=request_context.chat_id,
                    message_id=request_context.original_message_id,
                    media_type=media_item.media_type,
                    media=media_value,
                    description=full_caption,
                    video_kwargs=self.telegram_video_kwargs(media_item),
                    language_code=language,
                    reply_markup=reply_markup,
                    timeout_kwargs=timeout_kwargs,
                )
                if result is not None:
                    return result
            except (BadRequest, EndPointNotFound) as exc:
                if self.is_rejected_telegram_file_id(exc):
                    raise
                logger.info("Telegram rejected rich media, using a regular caption")
                # InputFile consumes cloud streams when building the request.
                if not isinstance(media_value, (str, Path)):
                    media_value.seek(0)

            if getattr(request_context, "user_id", None) is not None:
                button = self.full_captions.button(
                    full_caption,
                    request_context.chat_id,
                    request_context.user_id,
                    language,
                )
                rows = list(reply_markup.inline_keyboard) if reply_markup else []
                reply_markup = InlineKeyboardMarkup([*rows, [button]])

        caption_entities = caption.entities if caption and caption.entities else None
        caption_text = caption.text if caption is not None else None
        if media_item.media_type == "video":
            return await context.bot.send_video(
                chat_id=request_context.chat_id,
                video=media_value,
                caption=caption_text,
                caption_entities=caption_entities,
                reply_to_message_id=request_context.original_message_id,
                reply_markup=reply_markup,
                **self.telegram_video_kwargs(media_item),
                **timeout_kwargs,
            )
        return await context.bot.send_photo(
            chat_id=request_context.chat_id,
            photo=media_value,
            reply_markup=reply_markup,
            caption=caption_text,
            caption_entities=caption_entities,
            reply_to_message_id=request_context.original_message_id,
            **timeout_kwargs,
        )

    @staticmethod
    def _telegram_media_timeout_kwargs() -> TelegramTimeouts:
        return build_telegram_timeout_kwargs(
            read_timeout=settings.TELEGRAM_MEDIA_READ_TIMEOUT_SECONDS,
            write_timeout=settings.TELEGRAM_MEDIA_WRITE_TIMEOUT_SECONDS,
            connect_timeout=settings.TELEGRAM_MEDIA_CONNECT_TIMEOUT_SECONDS,
            pool_timeout=settings.TELEGRAM_MEDIA_POOL_TIMEOUT_SECONDS,
        )

    async def _send_media_group_chunk(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        request_context: MediaRequestContext,
        media_items: list[MediaItem],
        caption: RichText | None,
        fallback_to_local_on_rejected_file_id: bool,
    ) -> list[str | None]:
        try:
            messages = await self._send_media_group_values(
                context,
                request_context,
                media_items,
                caption,
            )
        except BadRequest as exc:
            if not any(
                item.telegram_file_id for item in media_items
            ) or not self.is_rejected_telegram_file_id(exc):
                raise
            if not fallback_to_local_on_rejected_file_id:
                raise RejectedTelegramFileIdError(str(exc)) from exc
            logger.info(
                "Cached Telegram file_id rejected in media group; retrying local media upload",
                extra={
                    "chat_id": request_context.chat_id,
                    "media_count": len(media_items),
                    "failure_class": "telegram_file_id_rejected",
                },
            )
            messages = await self._send_media_group_values(
                context,
                request_context,
                media_items,
                caption,
                force_local_upload=True,
            )
        return [
            self.extract_telegram_file_id(message, media_item.media_type)
            for message, media_item in zip(messages or [], media_items)
        ]

    async def _send_media_group_values(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        request_context: MediaRequestContext,
        media_items: list[MediaItem],
        caption: RichText | None,
        *,
        force_local_upload: bool = False,
    ) -> Sequence[Message]:
        uses_local_upload = force_local_upload or any(
            not media_item.telegram_file_id for media_item in media_items
        )

        async def send_group(
            **timeout_kwargs: Unpack[TelegramTimeouts],
        ) -> Sequence[Message]:
            return await self._send_media_group_values_once(
                context,
                request_context,
                media_items,
                caption,
                force_local_upload=force_local_upload,
                timeout_kwargs=timeout_kwargs,
            )

        if not uses_local_upload:
            return await send_group()

        return await call_telegram_with_retries(
            send_group,
            attempts=settings.TELEGRAM_MEDIA_UPLOAD_RETRY_ATTEMPTS,
            backoff_seconds=settings.TELEGRAM_MEDIA_UPLOAD_RETRY_BACKOFF_SECONDS,
            timeout_kwargs=self._telegram_media_timeout_kwargs(),
            retry_network_errors=False,
            context={
                "chat_id": request_context.chat_id,
                "media_count": len(media_items),
            },
        )

    async def _send_media_group_values_once(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        request_context: MediaRequestContext,
        media_items: list[MediaItem],
        caption: RichText | None,
        *,
        force_local_upload: bool = False,
        timeout_kwargs: TelegramTimeouts | None = None,
    ) -> Sequence[Message]:
        timeout_kwargs = timeout_kwargs or {}
        with ExitStack() as stack:
            media_group: list[InputMediaVideo | InputMediaPhoto] = []
            for index, media_item in enumerate(media_items):
                media_value: str | Path | BinaryIO | None = (
                    None if force_local_upload else media_item.telegram_file_id
                )
                if not media_value:
                    self.validate_media_files([media_item.file_path])
                    media_value = stack.enter_context(
                        media_input(
                            media_item.file_path,
                            local_mode=settings.TELEGRAM_LOCAL_MODE,
                            max_upload_bytes=effective_upload_limit_bytes(
                                settings.TELEGRAM_LOCAL_MODE,
                                settings.TELEGRAM_MAX_UPLOAD_BYTES,
                            ),
                            shared_root=settings.TEMP_DIR,
                        )
                    )
                item_caption = caption if index == 0 else None
                item_caption_text = (
                    item_caption.text if item_caption is not None else None
                )
                item_caption_entities = (
                    item_caption.entities
                    if item_caption and item_caption.entities
                    else None
                )
                if media_item.media_type == "video":
                    media_group.append(
                        InputMediaVideo(
                            media=media_value,
                            caption=item_caption_text,
                            caption_entities=item_caption_entities,
                            **self.telegram_video_kwargs(media_item),
                        )
                    )
                else:
                    media_group.append(
                        InputMediaPhoto(
                            media=media_value,
                            caption=item_caption_text,
                            caption_entities=item_caption_entities,
                        )
                    )
            return await context.bot.send_media_group(
                chat_id=request_context.chat_id,
                media=media_group,
                reply_to_message_id=request_context.original_message_id,
                **timeout_kwargs,
            )

    @staticmethod
    def is_rejected_telegram_file_id(error: TelegramError) -> bool:
        message = str(error).lower()
        return any(
            marker in message
            for marker in (
                "wrong file identifier",
                "file_id_invalid",
                "file reference expired",
            )
        )

    async def _persist_telegram_file_ids(
        self,
        request_context: MediaRequestContext,
        media_items: list[MediaItem],
        telegram_file_ids: list[str | None],
    ) -> None:
        if not telegram_file_ids or not any(telegram_file_ids):
            return
        try:
            await call_state(
                self.state_store.update_cached_telegram_file_ids,
                request_context.chat_id,
                request_context.normalized_url,
                telegram_file_ids,
            )
        except Exception:
            # The user send is acknowledged. Cache failure must not trigger replay.
            logger.exception("Could not cache acknowledged Telegram file IDs")
            return
        staged_items = [
            MediaItem(
                file_path=item.file_path,
                media_type=item.media_type,
                caption=item.caption,
                duration=item.duration,
                width=item.width,
                height=item.height,
                telegram_file_id=file_id,
            )
            for item, file_id in zip(media_items, telegram_file_ids)
        ]
        self.cleanup_large_staged_files(staged_items)

    @staticmethod
    def cleanup_large_staged_files(media_items: list[MediaItem]) -> list[Path]:
        """Remove staged local payloads above the configured cache threshold."""
        return cleanup_large_staged_files(
            media_items,
            threshold_bytes=settings.TELEGRAM_LARGE_FILE_CACHE_THRESHOLD_BYTES,
        )

    @staticmethod
    def extract_telegram_file_id(message: Any, media_type: str) -> str | None:
        if isinstance(message, dict):
            media = rich_attachment(message, media_type)
            return media.get("file_id") if media else None
        if media_type == "video":
            video = getattr(message, "video", None)
            return getattr(video, "file_id", None)
        photos = getattr(message, "photo", None)
        if photos:
            return getattr(photos[-1], "file_id", None)
        return None

    @staticmethod
    def cleanup_files(files: list[Path]) -> None:
        """Delete downloaded files and their empty owned staging directories."""
        cleanup_media_files(files)

    @classmethod
    def build_caption_text(cls, title: str) -> str:
        """Build a Telegram-safe media caption."""
        return cls.build_caption(title).text

    @classmethod
    def build_caption(cls, title: str) -> RichText:
        """Build a Telegram-safe media caption with optional entities."""
        caption = title.strip()
        if not caption:
            return RichText("")
        rich_caption = media_caption_rich_text(caption)
        if len(rich_caption.text) <= cls.MAX_MEDIA_CAPTION_LENGTH:
            return rich_caption
        if len(caption) <= cls.MAX_MEDIA_CAPTION_LENGTH:
            return RichText(caption)
        truncated_text = (
            rich_caption.text[: cls.MAX_MEDIA_CAPTION_LENGTH - 3].rstrip() + "..."
        )
        truncated_utf16_length = len(truncated_text.encode("utf-16-le")) // 2
        entities = [
            entity
            for entity in rich_caption.entities
            if entity.offset + entity.length <= truncated_utf16_length
        ]
        return RichText(truncated_text, entities)

    @staticmethod
    def telegram_video_kwargs(media_item: MediaItem) -> VideoOptions:
        """Build optional Telegram video metadata from a media item."""
        kwargs: VideoOptions = {}
        if media_item.width:
            kwargs["width"] = int(media_item.width)
        if media_item.height:
            kwargs["height"] = int(media_item.height)
        if media_item.duration is not None:
            kwargs["duration"] = dtm.timedelta(
                seconds=max(0, round(float(media_item.duration)))
            )
        if media_item.file_path.suffix.lower() in {".mp4", ".mov"}:
            kwargs["supports_streaming"] = True
        return kwargs
