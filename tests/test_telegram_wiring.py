from src.instagram_video_bot.services import telegram_wiring


def test_application_builder_uses_cloud_api_by_default(monkeypatch):
    monkeypatch.setattr(telegram_wiring.settings, "BOT_TOKEN", "123:test", raising=False)
    monkeypatch.setattr(
        telegram_wiring.settings, "TELEGRAM_LOCAL_MODE", False, raising=False
    )

    application = telegram_wiring._build_application_builder().build()

    assert application.bot.local_mode is False
    assert str(application.bot.base_url) == "https://api.telegram.org/bot123:test"


def test_application_builder_uses_local_api_urls(monkeypatch):
    monkeypatch.setattr(telegram_wiring.settings, "BOT_TOKEN", "123:test", raising=False)
    monkeypatch.setattr(
        telegram_wiring.settings, "TELEGRAM_LOCAL_MODE", True, raising=False
    )
    monkeypatch.setattr(
        telegram_wiring.settings,
        "TELEGRAM_BOT_API_BASE_URL",
        "http://local-api:8081/bot",
        raising=False,
    )
    monkeypatch.setattr(
        telegram_wiring.settings,
        "TELEGRAM_BOT_API_BASE_FILE_URL",
        "http://local-api:8081/file/bot",
        raising=False,
    )

    application = telegram_wiring._build_application_builder().build()

    assert application.bot.local_mode is True
    assert str(application.bot.base_url) == "http://local-api:8081/bot123:test"
    assert str(application.bot.base_file_url) == "http://local-api:8081/file/bot123:test"


def test_standard_app_routes_media_action_buttons(tmp_path, monkeypatch):
    from telegram.ext import CallbackQueryHandler, CommandHandler

    from src.instagram_video_bot.services.state_store import StateStore
    from src.instagram_video_bot.services.telegram_bot import TelegramBot

    monkeypatch.setattr(telegram_wiring.settings, "BOT_TOKEN", "123:test")
    monkeypatch.setattr(telegram_wiring.settings, "BOT_LEGACY_REDIRECT_MODE", False)
    service = TelegramBot(state_store=StateStore(tmp_path / "state.db"))
    application, mode = telegram_wiring.build_telegram_application(service)
    assert mode == "standard"
    for name, callback in [
        ("save", service.save_command),
        ("recap", service.recap_command),
    ]:
        assert [
            h.callback
            for h in application.handlers[0]
            if isinstance(h, CommandHandler) and name in h.commands
        ] == [callback]
    for data, expected in [
        ("clip:req-1", service.clip_action_callback_handler),
        ("gif:req-1", service.clip_action_callback_handler),
        ("boomerang:req-1", service.clip_action_callback_handler),
        ("caption:some_token", service.full_caption_callback_handler),
    ]:
        matches = [
            handler.callback
            for handler in application.handlers[0]
            if isinstance(handler, CallbackQueryHandler)
            and handler.pattern.fullmatch(data)
        ]
        assert matches == [expected]
