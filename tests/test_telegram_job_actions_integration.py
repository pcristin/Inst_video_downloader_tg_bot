import asyncio
from types import SimpleNamespace

import pytest

from src.instagram_video_bot.services.state_store import StateStore
from src.instagram_video_bot.services.telegram_bot import TelegramBot
from src.instagram_video_bot.services.video_downloader import DownloadError, VideoInfo


class _StatusMessage:
    def __init__(self, message_id=501):
        self.message_id = message_id
        self.edits = []
        self.replies = []
        self.deleted = False

    async def edit_text(self, text, **kwargs):
        self.edits.append((text, kwargs))

    async def reply_text(self, text, **kwargs):
        self.replies.append((text, kwargs))

    async def delete(self):
        self.deleted = True


class _Message:
    def __init__(self, text):
        self.text = text
        self.caption = None
        self.message_id = 101
        self.replies = []
        self.status_messages = []

    async def reply_text(self, text, **kwargs):
        status = _StatusMessage()
        self.replies.append((text, kwargs))
        self.status_messages.append(status)
        return status


class _Update:
    def __init__(self, text, *, chat_id=77, user_id=1001):
        self.edited_message = None
        self.edited_channel_post = None
        self.edited_business_message = None
        self.callback_query = None
        self.effective_message = _Message(text)
        self.message = self.effective_message
        self.effective_chat = SimpleNamespace(id=chat_id, type="private")
        self.effective_user = SimpleNamespace(
            id=user_id,
            username="alice",
            full_name="Alice",
            language_code="en",
        )


class _Context:
    def __init__(self):
        self.bot = SimpleNamespace()


class _CallbackQuery:
    def __init__(self, data, message, *, user_id=1001):
        self.data = data
        self.message = message
        self.from_user = SimpleNamespace(
            id=user_id,
            username="alice",
            full_name="Alice",
            language_code="en",
        )
        self.answers = []

    async def answer(self, text=None, *, show_alert=False):
        self.answers.append((text, show_alert))


class _CallbackUpdate:
    def __init__(self, query, *, chat_id=77):
        self.callback_query = query
        self.effective_chat = SimpleNamespace(id=chat_id, type="private")
        self.effective_user = query.from_user
        self.effective_message = query.message
        self.message = None


@pytest.mark.asyncio
async def test_initial_status_has_cancel_keyboard(monkeypatch, tmp_path):
    bot = TelegramBot(state_store=StateStore(tmp_path / "state.db"))
    release = asyncio.Event()

    async def execute(_job):
        await release.wait()
        return SimpleNamespace(media_items=[], from_cache=True)

    monkeypatch.setattr(bot, "_build_job_executor", lambda *_args: execute)
    update = _Update("https://x.com/example/status/123")

    await bot.handle_message(update, _Context())

    request_id = next(iter(bot.request_contexts))
    reply_markup = update.message.replies[0][1]["reply_markup"]
    button = reply_markup.inline_keyboard[0][0]
    assert button.text == "Cancel"
    assert button.callback_data == f"job:cancel:{request_id}"

    request_tasks = list(bot.active_request_tasks.values())
    bot.job_manager.cancel_request(request_id)
    release.set()
    await asyncio.wait_for(
        asyncio.gather(*request_tasks, return_exceptions=True),
        timeout=1,
    )


async def _submit_waiting_request(bot, monkeypatch):
    release = asyncio.Event()

    async def execute(_job):
        await release.wait()
        return SimpleNamespace(media_items=[], from_cache=True)

    monkeypatch.setattr(bot, "_build_job_executor", lambda *_args: execute)
    update = _Update("https://x.com/example/status/123")
    await bot.handle_message(update, _Context())
    request_id = next(iter(bot.request_contexts))
    status = update.message.status_messages[0]
    return request_id, status, release


@pytest.mark.asyncio
async def test_cancel_job_action_cancels_owned_request(monkeypatch, tmp_path):
    bot = TelegramBot(state_store=StateStore(tmp_path / "state.db"))
    request_id, status, release = await _submit_waiting_request(bot, monkeypatch)
    request_tasks = list(bot.active_request_tasks.values())
    query = _CallbackQuery(f"job:cancel:{request_id}", status)

    await bot.job_action_callback_handler(_CallbackUpdate(query), _Context())

    row = bot.state_store.get_request_for_action(request_id)
    assert row is not None
    assert row["status"] == "cancelled"
    assert query.answers == [("Request cancelled.", False)]
    assert status.edits[-1] == ("Request cancelled.", {"reply_markup": None})

    release.set()
    await asyncio.wait_for(
        asyncio.gather(*request_tasks, return_exceptions=True), timeout=1
    )


@pytest.mark.asyncio
async def test_cancel_job_action_rejects_another_user(monkeypatch, tmp_path):
    bot = TelegramBot(state_store=StateStore(tmp_path / "state.db"))
    request_id, status, release = await _submit_waiting_request(bot, monkeypatch)
    request_tasks = list(bot.active_request_tasks.values())
    query = _CallbackQuery(
        f"job:cancel:{request_id}",
        status,
        user_id=2002,
    )

    await bot.job_action_callback_handler(_CallbackUpdate(query), _Context())

    row = bot.state_store.get_request_for_action(request_id)
    assert row is not None
    assert row["status"] in {"queued", "running"}
    assert query.answers == [("This action belongs to another request.", True)]

    bot.job_manager.cancel_request(request_id)
    release.set()
    await asyncio.wait_for(
        asyncio.gather(*request_tasks, return_exceptions=True), timeout=1
    )


@pytest.mark.asyncio
async def test_cancel_job_action_rejects_another_chat(monkeypatch, tmp_path):
    bot = TelegramBot(state_store=StateStore(tmp_path / "state.db"))
    request_id, status, release = await _submit_waiting_request(bot, monkeypatch)
    request_tasks = list(bot.active_request_tasks.values())
    query = _CallbackQuery(f"job:cancel:{request_id}", status)

    await bot.job_action_callback_handler(
        _CallbackUpdate(query, chat_id=999),
        _Context(),
    )

    row = bot.state_store.get_request_for_action(request_id)
    assert row is not None
    assert row["status"] in {"queued", "running"}
    assert query.answers == [("This action belongs to another request.", True)]

    bot.job_manager.cancel_request(request_id)
    release.set()
    await asyncio.wait_for(
        asyncio.gather(*request_tasks, return_exceptions=True), timeout=1
    )


@pytest.mark.asyncio
async def test_repeated_cancel_action_is_stale_after_first_cancel(
    monkeypatch, tmp_path
):
    bot = TelegramBot(state_store=StateStore(tmp_path / "state.db"))
    request_id, status, release = await _submit_waiting_request(bot, monkeypatch)
    request_tasks = list(bot.active_request_tasks.values())
    first_query = _CallbackQuery(f"job:cancel:{request_id}", status)
    second_query = _CallbackQuery(f"job:cancel:{request_id}", status)

    await bot.job_action_callback_handler(_CallbackUpdate(first_query), _Context())
    await bot.job_action_callback_handler(_CallbackUpdate(second_query), _Context())

    assert first_query.answers == [("Request cancelled.", False)]
    assert second_query.answers == [("This action is no longer available.", True)]

    release.set()
    await asyncio.wait_for(
        asyncio.gather(*request_tasks, return_exceptions=True), timeout=1
    )


def _persist_failed_request(store, *, retryable=True, request_id="failed-request"):
    normalized_url = "https://x.com/example/status/123"
    store.create_job("failed-job", 77, normalized_url, "twitter", "failed")
    store.create_request(
        request_id=request_id,
        job_id="failed-job",
        chat_id=77,
        user_id=1001,
        user_label="alice",
        provider="twitter",
        normalized_url=normalized_url,
        status="failed",
    )
    store.update_request_status(
        request_id,
        "failed",
        failure_reason="provider_timeout",
        retryable=retryable,
    )


@pytest.mark.asyncio
async def test_retry_action_uses_persisted_request_after_restart(monkeypatch, tmp_path):
    store = StateStore(tmp_path / "state.db")
    _persist_failed_request(store)
    bot = TelegramBot(state_store=store)
    release = asyncio.Event()

    async def execute(_job):
        await release.wait()
        return SimpleNamespace(media_items=[], from_cache=True)

    monkeypatch.setattr(bot, "_build_job_executor", lambda *_args: execute)
    status = _StatusMessage()
    query = _CallbackQuery("job:retry:failed-request", status)

    await bot.job_action_callback_handler(_CallbackUpdate(query), _Context())

    with store._lock:
        retry = store._conn.execute("""
            SELECT request_id, normalized_url, retry_of_request_id
            FROM request_events
            WHERE retry_of_request_id = 'failed-request'
            """).fetchone()
    assert retry is not None
    assert retry["normalized_url"] == "https://x.com/example/status/123"
    assert query.answers == [("Retry started.", False)]
    markup = status.edits[-1][1]["reply_markup"]
    assert markup.inline_keyboard[0][0].callback_data == (
        f"job:cancel:{retry['request_id']}"
    )

    request_tasks = list(bot.active_request_tasks.values())
    bot.job_manager.cancel_request(retry["request_id"])
    release.set()
    await asyncio.wait_for(
        asyncio.gather(*request_tasks, return_exceptions=True), timeout=1
    )


@pytest.mark.asyncio
async def test_retry_action_rejects_non_retryable_failure(tmp_path):
    store = StateStore(tmp_path / "state.db")
    _persist_failed_request(store, retryable=False)
    bot = TelegramBot(state_store=store)
    query = _CallbackQuery("job:retry:failed-request", _StatusMessage())

    await bot.job_action_callback_handler(_CallbackUpdate(query), _Context())

    with store._lock:
        request_count = store._conn.execute(
            "SELECT COUNT(*) AS count FROM request_events"
        ).fetchone()["count"]
    assert request_count == 1
    assert query.answers == [("This request cannot be retried safely.", True)]


@pytest.mark.asyncio
async def test_repeated_retry_action_creates_only_one_new_request(
    monkeypatch, tmp_path
):
    store = StateStore(tmp_path / "state.db")
    _persist_failed_request(store)
    bot = TelegramBot(state_store=store)
    release = asyncio.Event()

    async def execute(_job):
        await release.wait()
        return SimpleNamespace(media_items=[], from_cache=True)

    monkeypatch.setattr(bot, "_build_job_executor", lambda *_args: execute)
    first_query = _CallbackQuery("job:retry:failed-request", _StatusMessage())
    second_query = _CallbackQuery("job:retry:failed-request", _StatusMessage())

    await bot.job_action_callback_handler(_CallbackUpdate(first_query), _Context())
    await bot.job_action_callback_handler(_CallbackUpdate(second_query), _Context())

    with store._lock:
        retries = store._conn.execute("""
            SELECT request_id
            FROM request_events
            WHERE retry_of_request_id = 'failed-request'
            """).fetchall()
    assert len(retries) == 1
    assert second_query.answers == [("Retry already started.", False)]

    request_tasks = list(bot.active_request_tasks.values())
    bot.job_manager.cancel_request(retries[0]["request_id"])
    release.set()
    await asyncio.wait_for(
        asyncio.gather(*request_tasks, return_exceptions=True), timeout=1
    )


@pytest.mark.asyncio
async def test_successful_request_updates_one_status_through_delivery_stages(
    monkeypatch, tmp_path
):
    bot = TelegramBot(state_store=StateStore(tmp_path / "state.db"))
    video_info = VideoInfo(file_path=tmp_path / "video.mp4", title="Video")

    acquired = asyncio.Event()

    async def execute(_job):
        await acquired.wait()
        return video_info

    async def stage(_context, _request_context, result):
        return result

    async def send(_context, _request_context, _result):
        return None

    monkeypatch.setattr(bot, "_build_job_executor", lambda *_args: execute)
    monkeypatch.setattr(bot, "_stage_media_for_delivery", stage)
    monkeypatch.setattr(bot, "_send_staged_media", send)
    update = _Update("https://x.com/example/status/123")

    await bot.handle_message(update, _Context())
    acquired.set()
    request_tasks = list(bot.active_request_tasks.values())
    await asyncio.wait_for(asyncio.gather(*request_tasks), timeout=1)

    status = update.message.status_messages[0]
    texts = [text for text, _kwargs in status.edits]
    assert texts == [
        "Twitter/X: downloading.",
        "Twitter/X: preparing media.",
        "Twitter/X: sending to Telegram.",
    ]
    for _text, kwargs in status.edits[:2]:
        markup = kwargs["reply_markup"]
        assert markup.inline_keyboard[0][0].callback_data.startswith("job:cancel:")
    assert status.edits[-1][1] == {"reply_markup": None}
    assert status.deleted is True


@pytest.mark.asyncio
async def test_retryable_provider_failure_shows_retry_button(monkeypatch, tmp_path):
    bot = TelegramBot(state_store=StateStore(tmp_path / "state.db"))

    async def execute(_job):
        raise DownloadError("provider timed out")

    monkeypatch.setattr(bot, "_build_job_executor", lambda *_args: execute)
    update = _Update("https://x.com/example/status/123")

    await bot.handle_message(update, _Context())
    request_id = next(iter(bot.request_contexts))
    request_tasks = list(bot.active_request_tasks.values())
    await asyncio.wait_for(
        asyncio.gather(*request_tasks, return_exceptions=True), timeout=1
    )

    status = update.message.status_messages[0]
    text, kwargs = status.edits[-1]
    assert text == "The download took too long. You can retry."
    assert kwargs["reply_markup"].inline_keyboard[0][0].callback_data == (
        f"job:retry:{request_id}"
    )
    row = bot.state_store.get_request_for_action(request_id)
    assert row is not None
    assert row["failure_reason"] == "provider_timeout"
    assert row["retryable"] == 1


@pytest.mark.asyncio
async def test_permanent_provider_failure_removes_actions(monkeypatch, tmp_path):
    bot = TelegramBot(state_store=StateStore(tmp_path / "state.db"))

    async def execute(_job):
        raise DownloadError("Unsupported Twitter/X URL")

    monkeypatch.setattr(bot, "_build_job_executor", lambda *_args: execute)
    update = _Update("https://x.com/example/status/123")

    await bot.handle_message(update, _Context())
    request_tasks = list(bot.active_request_tasks.values())
    await asyncio.wait_for(
        asyncio.gather(*request_tasks, return_exceptions=True), timeout=1
    )

    status = update.message.status_messages[0]
    assert status.edits[-1] == (
        "This link is not supported.",
        {"reply_markup": None},
    )


@pytest.mark.asyncio
async def test_inaccessible_status_cannot_start_an_invisible_retry(
    tmp_path, monkeypatch
):
    from telegram import InaccessibleMessage
    from unittest.mock import AsyncMock

    store = StateStore(tmp_path / "state.db")
    _persist_failed_request(store)
    bot = TelegramBot(state_store=store)
    retry = AsyncMock()
    monkeypatch.setattr(bot.request_intake, "submit_parsed_link", retry)
    inaccessible = InaccessibleMessage.de_json(
        {"chat": {"id": 77, "type": "private"}, "message_id": 101, "date": 0}, None
    )
    query = _CallbackQuery("job:retry:failed-request", inaccessible)
    await bot.job_action_callback_handler(_CallbackUpdate(query), _Context())
    retry.assert_not_awaited()
    assert query.answers == [("This action is no longer available.", True)]
