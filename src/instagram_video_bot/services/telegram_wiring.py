"""Telegram application construction and handler registration."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from telegram.error import TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    ChosenInlineResultHandler,
    CommandHandler,
    InlineQueryHandler,
    MessageHandler,
    PreCheckoutQueryHandler,
    filters,
)

from ..config.settings import settings

logger = logging.getLogger(__name__)


async def _diagnose_group_privacy(telegram_bot: Any) -> None:
    """Warn when Telegram privacy mode hides ordinary group URL messages."""

    get_me = getattr(telegram_bot, "get_me", None)
    if get_me is None:
        logger.warning("Unable to check Telegram group privacy mode")
        return
    try:
        bot_user = await get_me()
    except TelegramError:
        logger.warning("Unable to check Telegram group privacy mode", exc_info=True)
        return
    if getattr(bot_user, "can_read_all_group_messages", None) is False:
        logger.warning(
            "Telegram privacy mode is enabled; ordinary URL messages in groups "
            "will not reach the bot. Disable privacy mode for this bot in BotFather."
        )


def build_telegram_application(bot: Any) -> tuple[Application, str]:
    """Build and wire a Telegram application for the configured bot mode."""

    builder = _build_application_builder()
    builder = _configure_post_init(builder, bot)
    application = builder.build()

    if settings.BOT_LEGACY_REDIRECT_MODE and settings.BOT_MIGRATION_TARGET_USERNAME:
        _register_legacy_redirect_handlers(application, bot)
        mode = "legacy_redirect"
    else:
        _register_standard_handlers(application, bot)
        mode = "standard"

    application.add_error_handler(bot._global_error_handler)
    return application, mode


def _build_application_builder() -> ApplicationBuilder:
    """Create an application builder for the configured Telegram API endpoint."""
    builder = (
        ApplicationBuilder()
        .token(settings.BOT_TOKEN)
        .concurrent_updates(settings.TELEGRAM_CONCURRENT_UPDATES)
        .connection_pool_size(settings.TELEGRAM_CONNECTION_POOL_SIZE)
        .media_write_timeout(settings.TELEGRAM_MEDIA_WRITE_TIMEOUT_SECONDS)
    )
    if settings.TELEGRAM_LOCAL_MODE:
        builder = (
            builder.base_url(settings.TELEGRAM_BOT_API_BASE_URL)
            .base_file_url(settings.TELEGRAM_BOT_API_BASE_FILE_URL)
            .local_mode(True)
        )
    return builder


def _configure_post_init(builder: Any, bot: Any) -> Any:
    has_inline_post_init = (
        settings.INLINE_MODE_ENABLED and settings.INLINE_STORAGE_CHAT_ID is not None
    )
    has_migration_post_init = bool(settings.BOT_MIGRATION_TARGET_USERNAME)
    from .post_deploy_notifications import (
        send_bot_migration_announcement_once,
        send_inline_mode_announcement_once,
        send_inline_promo_refund_announcement_once,
    )

    post_deploy_task: asyncio.Task[None] | None = None
    health_task: asyncio.Task[None] | None = None

    async def _post_init(application: Application) -> None:
        nonlocal post_deploy_task, health_task
        await _diagnose_group_privacy(application.bot)
        if settings.BOT_OWNER_USER_ID is not None and not settings.BOT_LEGACY_REDIRECT_MODE:
            health_task = asyncio.create_task(
                bot.instagram_health.run(application.bot), name="instagram-health"
            )
        if has_inline_post_init or has_migration_post_init:
            post_deploy_task = asyncio.create_task(
                _run_post_deploy_tasks_safely(application),
                name="post-deploy-notifications",
            )

    async def _post_stop(_application: Application) -> None:
        nonlocal post_deploy_task, health_task
        from .instagram_delivery_race import drain_race_cleanup
        if health_task is not None:
            health_task.cancel()
            await asyncio.gather(health_task, return_exceptions=True)
            health_task = None
        if post_deploy_task is not None:
            if not post_deploy_task.done():
                post_deploy_task.cancel()
            try:
                await post_deploy_task
            except asyncio.CancelledError:
                pass
            post_deploy_task = None
        # Finish notification bookkeeping even if a killed worker is stuck in
        # kernel I/O. Race cleanup retains ownership until workers really stop.
        await drain_race_cleanup()

    async def _run_post_deploy_tasks_safely(application: Application) -> None:
        try:
            await _run_post_deploy_tasks(application)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            await application.process_error(update=None, error=error)

    async def _run_post_deploy_tasks(application: Application) -> None:
        if has_inline_post_init:
            await bot._evaluate_expired_inline_subscription_refunds(application)
            inline_result = await send_inline_mode_announcement_once(
                application.bot, bot.state_store
            )
            promo_result = await send_inline_promo_refund_announcement_once(
                application.bot, bot.state_store
            )
            logger.info("Inline mode announcement result: %s", inline_result)
            logger.info("Inline promo/refund announcement result: %s", promo_result)
        if settings.BOT_MIGRATION_TARGET_USERNAME:
            migration_result = await send_bot_migration_announcement_once(
                application.bot,
                bot.state_store,
                target_username=settings.BOT_MIGRATION_TARGET_USERNAME,
            )
            logger.info("Bot migration announcement result: %s", migration_result)

    return builder.post_init(_post_init).post_stop(_post_stop).post_shutdown(_post_stop)


def _register_legacy_redirect_handlers(application: Application, bot: Any) -> None:
    application.add_handler(InlineQueryHandler(bot.legacy_inline_query_handler))
    application.add_handler(CallbackQueryHandler(bot.legacy_callback_handler))
    application.add_handler(MessageHandler(filters.ALL, bot.legacy_redirect_handler))


def _register_standard_handlers(application: Application, bot: Any) -> None:
    application.add_handler(CommandHandler("start", bot.start_command))
    application.add_handler(CommandHandler("help", bot.help_command))
    application.add_handler(CommandHandler("save", bot.save_command))
    application.add_handler(CommandHandler("language", bot.language_command))
    application.add_handler(CommandHandler("admin_help", bot.admin_help_command))
    application.add_handler(CommandHandler("status", bot.status_command))
    application.add_handler(CommandHandler("formats", bot.formats_command))
    application.add_handler(CommandHandler("cancel", bot.cancel_command))
    application.add_handler(CommandHandler("stats", bot.stats_command))
    application.add_handler(CommandHandler("recap", bot.recap_command))
    application.add_handler(CommandHandler("chaos", bot.chaos_command))
    application.add_handler(CommandHandler("quiet", bot.quiet_command))
    application.add_handler(CommandHandler("dupes", bot.dupes_command))
    application.add_handler(CommandHandler("statsmode", bot.statsmode_command))
    application.add_handler(CommandHandler("chatlimit", bot.chatlimit_command))
    application.add_handler(CommandHandler("userlimit", bot.userlimit_command))
    application.add_handler(CommandHandler("admin_status", bot.admin_status_command))
    application.add_handler(
        CommandHandler("admin_global_status", bot.admin_global_status_command)
    )
    application.add_handler(InlineQueryHandler(bot.inline_query_handler))
    application.add_handler(ChosenInlineResultHandler(bot.chosen_inline_result_handler))
    application.add_handler(
        CallbackQueryHandler(
            bot.inline_callback_handler,
            pattern=r"^inline(?:_once)?:[A-Za-z0-9_-]+$",
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            bot.inline_action_callback_handler,
            pattern=r"^inline-action:(?:cancel|retry):[A-Za-z0-9_-]+$",
        )
    )
    application.add_handler(PreCheckoutQueryHandler(bot.pre_checkout_handler))
    application.add_handler(
        CallbackQueryHandler(
            bot.inline_gallery_callback_handler,
            pattern=r"^inline-gallery:",
        )
    )
    application.add_handler(
        MessageHandler(filters.SUCCESSFUL_PAYMENT, bot.successful_payment_handler)
    )
    application.add_handler(
        CommandHandler("inline_whitelist", bot.inline_whitelist_command)
    )
    application.add_handler(CommandHandler("inline_price", bot.inline_price_command))
    application.add_handler(
        CommandHandler("inline_onetime", bot.inline_onetime_command)
    )
    application.add_handler(CommandHandler("inline_refund", bot.inline_refund_command))
    application.add_handler(
        CallbackQueryHandler(
            bot.job_action_callback_handler,
            pattern=r"^job:(?:cancel|retry):[A-Za-z0-9_-]+$",
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            bot.clip_action_callback_handler,
            pattern=r"^(?:clip|gif|boomerang):[A-Za-z0-9_-]+$",
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            bot.full_caption_callback_handler, pattern=r"^caption:[A-Za-z0-9_-]+$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            bot.audio_action_callback_handler,
            pattern=r"^audio:[A-Za-z0-9_-]+$",
        )
    )
    application.add_handler(
        MessageHandler(
            (filters.TEXT | filters.CAPTION) & ~filters.COMMAND,
            bot.handle_message,
        )
    )
