"""English and Russian text for normal and chaos-mode bot responses."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .job_states import FailureDetails, FailureReason


@dataclass(frozen=True)
class TextContext:
    """Rendering context for one Telegram-facing message."""

    provider_label: str = ""
    chaos_enabled: bool = False
    private_chat: bool = False
    language_code: str = "ru"


class ChaosText:
    """Build Telegram text without coupling it to bot control flow."""

    @staticmethod
    def start(language_code: str = "ru") -> str:
        if language_code == "en":
            return (
                "Hi! Send me a link from Instagram, Twitter/X or YouTube Shorts. "
                "I'll bring the media here.\n\n"
                "Link already in the chat? Reply to it with /save. "
                "Try 🪃 Boomerang under a video to make a reaction loop.\n\n"
                "Useful commands:\n"
                "- /help - usage help\n"
                "- /formats - supported link examples\n"
                "- /status - queue status\n"
                "- /language en|ru - switch language"
            )
        return (
            "Привет! Пришли ссылку из Instagram, Twitter/X или YouTube Shorts. "
            "Я скачаю медиа в этот чат.\n\n"
            "Ссылка уже в чате? Ответь на неё командой /save. "
            "А чтобы сделать гифку-реакцию, нажми «🪃 Бумеранг» под видео.\n\n"
            "Полезные команды:\n"
            "- /help - помощь\n"
            "- /formats - примеры ссылок\n"
            "- /status - статус очереди\n"
            "- /language en|ru - сменить язык"
        )

    @staticmethod
    def save_usage(language_code: str) -> str:
        if language_code == "en":
            return "Reply with /save to a message containing a link, or send /save followed by a link. See /formats for examples."
        return "Ответь командой /save на сообщение со ссылкой или пришли ссылку после /save. Примеры — в /formats."

    @staticmethod
    def unsupported_link(language_code: str) -> str:
        if language_code == "en":
            return "I couldn't find a supported post in that link. Try an Instagram post, an X post or a YouTube Short. See /formats."
        return "Не получилось распознать ссылку. Пришли публикацию из Instagram или X либо ролик YouTube Shorts. Примеры — в /formats."

    @staticmethod
    def language_usage(language_code: str = "ru") -> str:
        if language_code == "en":
            return "Usage: /language en|ru"
        return "Использование: /language en|ru"

    @staticmethod
    def language_updated(language_code: str) -> str:
        if language_code == "en":
            return "Language set to English."
        return "Язык переключен на русский."

    @staticmethod
    def help(chaos_enabled: bool, language_code: str = "ru") -> str:
        if language_code == "en":
            return (
                "Send me an Instagram post, reel or story, a Twitter/X post or a YouTube Short. "
                "Or reply with /save to a message containing a link.\n\n"
                "Single videos:\n"
                "- 🎵 Send audio gives you an MP3 while the video is cached.\n"
                "- ✂️ Trim video keeps a range like 0:12–0:25 (up to 60s).\n"
                "- 🎞 GIF loops silently. 🪃 Boomerang also plays backwards. "
                "Reply with 0:05 for the next 3s or 0:05–0:11 for up to 6s.\n\n"
                "Tap Expand description or Read full caption for longer text.\n\n"
                "Commands:\n"
                "- /formats - supported link examples\n"
                "- /status - bot queue and health\n"
                "- /cancel - cancel your latest request\n"
                "- /stats - stats for this chat\n"
                "- /recap - this chat’s weekly award\n"
                "- /language en|ru - switch language\n"
                f"- /chaos on|off|status - playful replies (currently {'on' if chaos_enabled else 'off'})"
            )
        return (
            "Пришли ссылку на пост, рилс или историю в Instagram, пост в Twitter/X "
            "или ролик YouTube Shorts. Можно ответить командой /save на сообщение со ссылкой.\n\n"
            "Кнопки под отдельным видео:\n"
            "- 🎵 Аудио — получить MP3, пока видео в кэше.\n"
            "- ✂️ Обрезать видео — оставить фрагмент до 60 секунд, например 0:12–0:25.\n"
            "- 🎞 GIF — по кругу без звука. 🪃 Бумеранг — ещё и в обратную сторону. "
            "Ответь 0:05 для трёх секунд или укажи интервал до шести секунд, например 0:05–0:11.\n\n"
            "Для длинных подписей нажми «Развернуть описание» или «Читать полностью».\n\n"
            "Команды:\n"
            "- /formats - примеры поддерживаемых ссылок\n"
            "- /status - очередь и состояние бота\n"
            "- /cancel - отменить твой последний запрос\n"
            "- /stats - статистика этого чата\n"
            "- /recap - награда чата за неделю\n"
            "- /language en|ru - сменить язык\n"
            f"- /chaos on|off|status - режим хаоса (сейчас {'включён' if chaos_enabled else 'выключен'})"
        )

    @staticmethod
    def bot_migration_redirect(target_username: str) -> str:
        username = target_username.strip().removeprefix("@")
        return (
            f"Мы переехали в @{username}.\nОткрыть нового бота: https://t.me/{username}"
        )

    @staticmethod
    def admin_help() -> str:
        return (
            "Admin commands:\n"
            "/help - public usage help\n"
            "/save - download links from a message by replying to it\n"
            "/formats - supported link formats\n"
            "/status - queue status for this chat\n"
            "/cancel - cancel your latest active request\n"
            "/stats - chat stats\n"
            "/recap - seven-day chat award\n"
            "/chaos on|off|status - manage chat chaos mode\n"
            "/quiet on|off - toggle quiet mode for this chat\n"
            "/dupes on|off - toggle duplicate suppression for this chat\n"
            "/statsmode on|off - toggle stats visibility for this chat\n"
            "/chatlimit <positive number> - set this chat concurrency limit\n"
            "/userlimit <positive number> - set per-user active request limit\n"
            "/admin_status - owner operational status for this chat\n"
            "/admin_global_status - owner operational status across all chats\n"
            "/inline_whitelist add <user_id> | remove <user_id> | list - manage free inline users\n"
            "/inline_price subscription <stars> - set inline monthly subscription price\n"
            "/inline_onetime on <stars> | off - manage one-time inline payments\n"
            "/inline_refund <telegram_payment_charge_id> [user_id] - refund an inline Stars payment\n"
            "Rate limits: USER_RATE_LIMIT_REQUESTS per USER_RATE_LIMIT_WINDOW_SECONDS.\n"
            "Promo: first 3 successful inline deliveries are free per user lifetime.\n"
            "Refunds: 30% subscription refund protection is evaluated after subscription expiry.\n"
            "/admin_help - show this admin command list"
        )

    @staticmethod
    def formats(language_code: str = "ru") -> str:
        if language_code == "en":
            return (
                "Supported links:\n"
                "- Instagram: posts, reels, stories, and share links\n"
                "- Twitter/X: /status/... links\n"
                "- YouTube Shorts: /shorts/... links"
            )
        return (
            "Поддерживаемые ссылки:\n"
            "- Instagram: посты, reels, stories и share-ссылки\n"
            "- Twitter/X: ссылки вида /status/...\n"
            "- YouTube Shorts: ссылки /shorts/..."
        )

    @staticmethod
    def submission(
        context: TextContext, *, queue_position: int, joined_existing: bool = False
    ) -> str:
        provider = context.provider_label
        if context.language_code == "en":
            if joined_existing:
                if context.chaos_enabled:
                    return f"{provider} is already in progress. Joined the same run."
                return f"{provider} is already downloading. I will wait for the shared result."

            if queue_position > 1:
                ahead = queue_position - 1
                if context.chaos_enabled:
                    return f"{provider} joined the queue. {ahead} ahead, the chat is already humming."
                return f"{provider} is queued. Ahead of you: {ahead}."

            if context.chaos_enabled:
                return f"{provider} accepted. Warming up the download path."
            return f"Got {provider}. I will start downloading soon."

        if joined_existing:
            if context.chaos_enabled:
                return (
                    f"{provider} уже в работе. Повтор засчитан, сидим рядом с таймером."
                )
            return f"{provider} уже скачивается. Дождусь общего результата."

        if queue_position > 1:
            ahead = queue_position - 1
            if context.chaos_enabled:
                return f"{provider} принят в очередь. Впереди еще {ahead}, в чате уже легкий шум."
            return f"{provider} в очереди. Перед тобой: {ahead}."

        if context.chaos_enabled:
            return f"{provider} принят. Включаю шум, достаю медиа."
        return f"Принял {provider}. Скоро начну скачивать."

    @staticmethod
    def running(context: TextContext) -> str:
        if context.language_code == "en":
            if context.chaos_enabled:
                return f"{context.provider_label}: fetching media, stay close."
            return f"{context.provider_label}: downloading."
        if context.chaos_enabled:
            return f"{context.provider_label}: пошла добыча, не моргаем."
        return f"{context.provider_label}: скачиваю."

    @staticmethod
    def preparing(context: TextContext) -> str:
        if context.language_code == "en":
            return f"{context.provider_label}: preparing media."
        return f"{context.provider_label}: подготавливаю медиа."

    @staticmethod
    def sending(context: TextContext) -> str:
        if context.language_code == "en":
            return f"{context.provider_label}: sending to Telegram."
        return f"{context.provider_label}: отправляю в Telegram."

    @staticmethod
    def cancelled(chaos_enabled: bool, language_code: str = "ru") -> str:
        if language_code == "en":
            if chaos_enabled:
                return "Request cancelled. The drama ended before the download."
            return "Request cancelled."
        if chaos_enabled:
            return "Запрос отменен. Драма закончилась раньше скачивания."
        return "Запрос отменен."

    @staticmethod
    def failed(chaos_enabled: bool, language_code: str = "ru") -> str:
        if language_code == "en":
            if chaos_enabled:
                return "The download failed. I will sort out what happened."
            return "Could not download media."
        if chaos_enabled:
            return "Скачивание упало. Сейчас разберу завалы и скажу, что случилось."
        return "Не удалось скачать медиа."

    @staticmethod
    def unexpected_error(language_code: str = "ru") -> str:
        if language_code == "en":
            return "Something unexpected happened. Try again later."
        return "Произошла неожиданная ошибка. Попробуй позже."

    @staticmethod
    def error(
        error: Exception, *, chaos_enabled: bool, language_code: str = "ru"
    ) -> str:
        error_text = str(error)
        error_lower = error_text.lower()
        if language_code == "en":
            if (
                "authentication failed" in error_lower
                or "cookies have expired" in error_lower
            ):
                return "Instagram authorization failed. The bot owner needs to refresh the session."
            if "rate-limit" in error_lower or "rate limit" in error_lower:
                if chaos_enabled:
                    return "The provider hit a rate limit. Backing off for now."
                return "Provider rate limit reached. Try again later."
            if "unsupported" in error_lower:
                return "This link is not supported."
            if "timed out" in error_lower:
                return "The download took too long. Try again."
            return "Could not download media. Try again later."
        if (
            "authentication failed" in error_lower
            or "cookies have expired" in error_lower
        ):
            return (
                "Не прошла авторизация Instagram. Владельцу бота нужно обновить сессию."
            )
        if "rate-limit" in error_lower or "rate limit" in error_lower:
            if chaos_enabled:
                return "Провайдер включил лимит. Отступаем, чтобы не получить по шапке."
            return "Достигнут лимит провайдера. Попробуй позже."
        if "unsupported" in error_lower:
            return "Эта ссылка не поддерживается."
        if "timed out" in error_lower:
            return "Скачивание не уложилось по времени. Попробуй еще раз."
        return "Не смог скачать медиа. Попробуй позже."

    @staticmethod
    def failure(
        details: FailureDetails,
        *,
        chaos_enabled: bool = False,
        language_code: str = "ru",
    ) -> str:
        """Render a typed failure without exposing provider exception text."""

        if (
            details.reason is FailureReason.TELEGRAM_DELIVERY
            and not details.retryable
        ):
            if language_code == "en":
                return "Telegram rejected the media. Retrying will not help."
            return "Telegram отклонил медиа. Повтор не поможет."

        if language_code == "en":
            messages = {
                FailureReason.UNSUPPORTED_URL: "This link is not supported.",
                FailureReason.AUTHENTICATION_REQUIRED: (
                    "Instagram access needs maintenance. Try another link for now."
                ),
                FailureReason.MEDIA_UNAVAILABLE: (
                    "This media is private, removed, or unavailable."
                ),
                FailureReason.SHARE_UNRESOLVED: (
                    "I couldn't open that Instagram share link. Open it in your browser "
                    "and send the direct /p/ or /reel/ link."
                ),
                FailureReason.FILE_TOO_LARGE: "This file is too large for Telegram.",
                FailureReason.PROVIDER_RATE_LIMITED: (
                    "The provider is rate-limited. You can retry later."
                ),
                FailureReason.PROVIDER_TIMEOUT: (
                    "The download took too long. You can retry."
                ),
                FailureReason.PROVIDER_UNAVAILABLE: (
                    "The provider is temporarily unavailable. You can retry."
                ),
                FailureReason.TELEGRAM_DELIVERY: (
                    "Telegram could not receive the media. You can retry."
                ),
                FailureReason.DELIVERY_AMBIGUOUS: (
                    "Telegram may have delivered the media. I will not retry to avoid a duplicate."
                ),
                FailureReason.UNKNOWN: "Could not download media. You can retry.",
            }
            return messages[details.reason]

        messages = {
            FailureReason.UNSUPPORTED_URL: "Эта ссылка не поддерживается.",
            FailureReason.AUTHENTICATION_REQUIRED: (
                "Instagram требует обновить доступ. Пока попробуй другую ссылку."
            ),
            FailureReason.MEDIA_UNAVAILABLE: (
                "Это медиа закрыто, удалено или недоступно."
            ),
            FailureReason.SHARE_UNRESOLVED: (
                "Не удалось открыть ссылку Instagram. Открой её в браузере "
                "и пришли прямую ссылку с /p/ или /reel/."
            ),
            FailureReason.FILE_TOO_LARGE: "Этот файл слишком большой для Telegram.",
            FailureReason.PROVIDER_RATE_LIMITED: (
                "Провайдер ограничил запросы. Можно повторить позже."
            ),
            FailureReason.PROVIDER_TIMEOUT: (
                "Скачивание не уложилось по времени. Можно повторить."
            ),
            FailureReason.PROVIDER_UNAVAILABLE: (
                "Провайдер временно недоступен. Можно повторить."
            ),
            FailureReason.TELEGRAM_DELIVERY: (
                "Telegram не принял медиа. Можно повторить."
            ),
            FailureReason.DELIVERY_AMBIGUOUS: (
                "Telegram мог уже доставить медиа. Не повторяю, чтобы не создать дубликат."
            ),
            FailureReason.UNKNOWN: "Не удалось скачать медиа. Можно повторить.",
        }
        return messages[details.reason]

    @staticmethod
    def recap(stats: dict[str, int], language_code: str) -> str:
        """Give the chat a weekly award based on aggregate activity only."""
        ru = language_code == "ru"
        downloads, links = stats["downloads"], stats["links"]
        days, platforms = stats["days"], stats["platforms"]
        if not downloads:
            if ru:
                return "🎬 Пока нет скачиваний за последние 7 дней.\nПришли ссылку — устроим премьеру!"
            return "🎬 No downloads in the last 7 days.\nSend a link to kick off the premiere!"
        if days == 7:
            title = "📺 Ежедневный сериал" if ru else "📺 Daily soap opera"
            joke = (
                "Семь дней, ни одной пропущенной серии."
                if ru
                else "Seven days. Didn't miss an episode."
            )
        elif platforms >= 3:
            title = "🌍 Мировой тур" if ru else "🌍 World tour"
            joke = (
                "Три площадки за неделю. Диван даже не остыл."
                if ru
                else "Three platforms in a week. Never left the couch."
            )
        elif downloads >= 2 * links:
            title = "🔁 Приз за лучший повтор" if ru else "🔁 Best rerun"
            joke = (
                "Ещё разок. Теперь со звуком."
                if ru
                else "One more time. With the sound on."
            )
        elif downloads == 1:
            title = "🍿 Короткий метр" if ru else "🍿 Best short film"
            joke = (
                "Титры пошли раньше, чем приготовился попкорн."
                if ru
                else "The credits rolled before the popcorn popped."
            )
        else:
            title = "🎬 Режиссёрская версия" if ru else "🎬 Director’s cut"
            joke = (
                "Всё лучшее уже в чате. Осталось найти время посмотреть."
                if ru
                else "Saved for later. Now casting someone to play Later."
            )
        if ru:
            return (
                f"{title}\n{joke}\n\nЭтот чат за 7 дней (UTC)\n"
                f"Скачиваний — {downloads} · Разных ссылок — {links}\n"
                f"Активных дней — {days}/7 · Площадок — {platforms}"
            )
        return (
            f"{title}\n{joke}\n\nThis chat over 7 days (UTC)\n"
            f"Downloads · {downloads}     Unique links · {links}\n"
            f"Active days · {days}/7     Platforms · {platforms}"
        )

    @staticmethod
    def stats_disabled(language_code: str = "ru") -> str:
        if language_code == "en":
            return "Stats are disabled for this chat."
        return "Статистика выключена для этого чата."

    @staticmethod
    def stats(
        stats: dict[str, Any], *, chaos_enabled: bool, language_code: str = "ru"
    ) -> str:
        empty = "none yet" if language_code == "en" else "пока пусто"
        top_users = (
            ", ".join(f"{name} ({count})" for name, count in stats["top_users"])
            or empty
        )
        top_providers = (
            ", ".join(
                f"{ChaosText.provider_name(provider)} ({count})"
                for provider, count in stats["top_providers"]
            )
            or empty
        )

        if language_code == "en":
            title = "Chaos stats" if chaos_enabled else "Chat stats"
            duplicate_label = (
                "Duplicate links in the same run"
                if chaos_enabled
                else "Duplicate links"
            )
            return (
                f"{title}:\n"
                f"- Successful: {stats['completed']}\n"
                f"- Failed: {stats['failed']}\n"
                f"- Cancelled: {stats['cancelled']}\n"
                f"- From cache: {stats['cache_hits']}\n"
                f"- {duplicate_label}: {stats['duplicate_joins']}\n"
                f"- Top users: {top_users}\n"
                f"- Top providers: {top_providers}"
            )

        if chaos_enabled:
            return (
                "Статистика хаоса:\n"
                f"- Успешных добыч: {stats['completed']}\n"
                f"- Падений: {stats['failed']}\n"
                f"- Отмен: {stats['cancelled']}\n"
                f"- Мгновенных возвратов из кэша: {stats['cache_hits']}\n"
                f"- Повторных ссылок в ту же мясорубку: {stats['duplicate_joins']}\n"
                f"- Главные поставщики ссылок: {top_users}\n"
                f"- Любимые площадки: {top_providers}"
            )

        return (
            "Статистика чата:\n"
            f"- Успешно: {stats['completed']}\n"
            f"- Ошибок: {stats['failed']}\n"
            f"- Отменено: {stats['cancelled']}\n"
            f"- Из кэша: {stats['cache_hits']}\n"
            f"- Повторных ссылок: {stats['duplicate_joins']}\n"
            f"- Топ пользователей: {top_users}\n"
            f"- Топ площадок: {top_providers}"
        )

    @staticmethod
    def status(
        snapshot: dict[str, int],
        persisted: dict[str, int],
        *,
        chaos_enabled: bool,
        language_code: str = "ru",
    ) -> str:
        if language_code == "en":
            title = "Chaos queue status" if chaos_enabled else "Queue status"
            return (
                f"{title}:\n"
                f"- Active jobs: {snapshot['active_jobs']}\n"
                f"- Queued jobs: {snapshot['queued_jobs']}\n"
                f"- Active requests: {snapshot['active_requests']}\n"
                f"- Chat limit: {snapshot['chat_limit']}\n"
                f"- Per-user limit: {snapshot['user_limit']}\n"
                f"- Completed: {persisted['completed']}\n"
                f"- Failed: {persisted['failed']}\n"
                f"- Cache hits: {persisted['cache_hits']}"
            )
        title = "Статус очереди хаоса" if chaos_enabled else "Статус очереди"
        return (
            f"{title}:\n"
            f"- Активные задачи: {snapshot['active_jobs']}\n"
            f"- В очереди: {snapshot['queued_jobs']}\n"
            f"- Активные запросы: {snapshot['active_requests']}\n"
            f"- Лимит чата: {snapshot['chat_limit']}\n"
            f"- Лимит на пользователя: {snapshot['user_limit']}\n"
            f"- Завершено: {persisted['completed']}\n"
            f"- Ошибок: {persisted['failed']}\n"
            f"- Попаданий в кэш: {persisted['cache_hits']}"
        )

    @staticmethod
    def setting_usage(command_name: str) -> str:
        return f"Использование: /{command_name} on|off"

    @staticmethod
    def setting_updated(label: str, enabled: bool) -> str:
        state = "включено" if enabled else "выключено"
        return f"{label}: {state}."

    @staticmethod
    def numeric_setting_usage(command_name: str) -> str:
        return f"Использование: /{command_name} <положительное число>"

    @staticmethod
    def numeric_setting_updated(label: str, value: int) -> str:
        return f"{label}: {value}."

    @staticmethod
    def owner_unconfigured() -> str:
        return "Команды владельца недоступны: BOT_OWNER_USER_ID не настроен."

    @staticmethod
    def owner_required() -> str:
        return "Эта команда доступна только владельцу бота."

    @staticmethod
    def chaos_usage(language_code: str = "ru") -> str:
        if language_code == "en":
            return "Use /chaos on, /chaos off or /chaos status."
        return "Использование: /chaos on|off|status"

    @staticmethod
    def chaos_status(enabled: bool, language_code: str = "ru") -> str:
        if language_code == "en":
            return f"Chaos mode is {'on' if enabled else 'off'} for this chat."
        if enabled:
            return "Режим хаоса включен для этого чата."
        return "Режим хаоса выключен для этого чата."

    @staticmethod
    def chaos_updated(enabled: bool, language_code: str = "ru") -> str:
        if language_code == "en":
            if enabled:
                return "Chaos mode on. The intern has the soundboard."
            return "Chaos mode off. Back to business."
        if enabled:
            return "Режим хаоса включен. Теперь бот будет шуметь по делу."
        return "Режим хаоса выключен. Возвращаюсь к спокойному режиму."

    @staticmethod
    def admin_required(language_code: str = "ru") -> str:
        if language_code == "en":
            return "Only chat admins or the bot owner can switch chaos mode."
        return "Режим хаоса могут переключать только админы чата или владелец бота."

    @staticmethod
    def no_active_request(language_code: str = "ru") -> str:
        if language_code == "en":
            return "You do not have any active queued or downloading requests."
        return "У тебя нет активных запросов в очереди или скачивании."

    @staticmethod
    def latest_cancelled(language_code: str = "ru") -> str:
        if language_code == "en":
            return "Latest request cancelled."
        return "Последний запрос отменен."

    @staticmethod
    def too_many_links(limit: int, language_code: str = "ru") -> str:
        if language_code == "en":
            return f"Only the first {limit} supported links will be queued."
        return f"В очередь попадут только первые {limit} поддерживаемых ссылок."

    @staticmethod
    def media_caption(title: str) -> str:
        return f"Медиа: {title}"

    @staticmethod
    def provider_name(provider: str) -> str:
        return {
            "instagram": "Instagram",
            "twitter": "Twitter/X",
            "youtube_shorts": "YouTube Shorts",
        }.get(provider, provider)

    @staticmethod
    def inline_preparing(provider_label: str) -> str:
        return f"Preparing {provider_label} media..."

    @staticmethod
    def inline_storage_missing() -> str:
        return "Inline delivery is not configured. Set INLINE_STORAGE_CHAT_ID."

    @staticmethod
    def inline_payment_unavailable() -> str:
        return "Inline payments are temporarily unavailable. Try again later."

    @staticmethod
    def inline_delivery_failed() -> str:
        return (
            "Inline delivery failed. If this was a one-time payment, it was refunded."
        )

    @staticmethod
    def inline_delivery_retryable(language_code: str = "ru") -> str:
        if language_code == "en":
            return "Inline delivery failed. You can retry safely."
        return "Не удалось доставить медиа. Можно безопасно повторить."

    @staticmethod
    def inline_delivery_cancelled(language_code: str = "ru") -> str:
        if language_code == "en":
            return "Inline delivery cancelled."
        return "Inline-доставка отменена."

    @staticmethod
    def inline_delivery_unknown(language_code: str = "ru") -> str:
        if language_code == "en":
            return (
                "Telegram may have delivered this media. Retry is disabled to prevent "
                "duplicates."
            )
        return (
            "Telegram мог уже доставить это медиа. Повтор отключён, чтобы избежать "
            "дубликатов."
        )

    @staticmethod
    def rate_limited(retry_after_seconds: int, language_code: str = "ru") -> str:
        minutes = max(1, (retry_after_seconds + 59) // 60)
        if language_code == "en":
            return f"Too many requests. Try again in about {minutes} min."
        return f"Слишком много запросов. Попробуй снова примерно через {minutes} мин."

    @staticmethod
    def inline_whitelist_usage() -> str:
        return "Usage: /inline_whitelist add <user_id> | remove <user_id> | list"

    @staticmethod
    def inline_whitelist_added(user_id: int) -> str:
        return f"Inline whitelist: added user {user_id}."

    @staticmethod
    def inline_whitelist_removed(user_id: int) -> str:
        return f"Inline whitelist: removed user {user_id}."

    @staticmethod
    def inline_whitelist_list(users: list[dict[str, Any]]) -> str:
        if not users:
            return "Inline whitelist is empty."
        lines = [f"- {user['user_id']}" for user in users]
        return "Inline whitelist:\n" + "\n".join(lines)

    @staticmethod
    def inline_price_usage() -> str:
        return "Usage: /inline_price subscription <stars>"

    @staticmethod
    def inline_subscription_price_updated(stars: int) -> str:
        return f"Inline subscription price: {stars} Stars."

    @staticmethod
    def inline_onetime_usage() -> str:
        return "Usage: /inline_onetime on <stars> | off"

    @staticmethod
    def inline_onetime_updated(runtime: dict[str, Any]) -> str:
        if runtime["one_time_enabled"]:
            return f"Inline one-time payment: on, {runtime['one_time_stars']} Stars."
        return "Inline one-time payment: off."

    @staticmethod
    def inline_refund_usage() -> str:
        return "Usage: /inline_refund <telegram_payment_charge_id> [user_id]"

    @staticmethod
    def inline_refund_sent(user_id: int) -> str:
        return f"Inline refund sent for user {user_id}."

    @staticmethod
    def inline_refund_not_found() -> str:
        return (
            "Inline refund charge not found. Add user_id to refund an unknown charge."
        )

    @staticmethod
    def inline_refund_already_refunded() -> str:
        return "Inline refund was already recorded for this charge."

    @staticmethod
    def inline_refund_failed() -> str:
        return "Inline refund failed. Check logs and try again."
