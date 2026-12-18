import json
import logging
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from src.instagram_video_bot.utils import account_manager as account_manager_module
from src.instagram_video_bot.utils.account_manager import AccountManager


def _write_accounts(path, *usernames):
    path.write_text("\n".join(f"{username}|password|totp" for username in usernames) + "\n")


def test_get_account_manager_ignores_directory_placeholder(monkeypatch, tmp_path: Path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "accounts.txt").mkdir()
    (tmp_path / "accounts_state.json").mkdir()
    monkeypatch.setattr(account_manager_module, "_account_manager", None)

    manager = account_manager_module.get_account_manager()

    assert manager is None


def test_new_accounts_have_a_gradual_lease_cooldown(tmp_path):
    accounts_file = tmp_path / "accounts.txt"
    _write_accounts(accounts_file, "new", "legacy")
    state_file = tmp_path / "accounts_state.json"
    now = datetime.now()
    state_file.write_text(json.dumps({"accounts": [
        {"username": "new", "activated_at": (now - timedelta(hours=1)).isoformat(),
         "last_used": now.isoformat()},
    ]}))
    manager = AccountManager(accounts_file=accounts_file, state_file=state_file)

    assert manager.get_next_account().username == "legacy"
    manager.accounts[1].is_banned = True
    assert manager.next_account_ready_in() > 250
    assert manager.acquire_account() is None
    manager.accounts[0].last_used = now - timedelta(minutes=6)
    assert manager.next_account_ready_in() == 0
    assert manager.acquire_account().username == "new"
    manager.release_account(manager.accounts[0])
    manager.accounts[0].activated_at = now - timedelta(hours=25)
    manager.accounts[0].last_used = now - timedelta(minutes=2)
    assert manager.acquire_account().username == "new"
    manager.release_account(manager.accounts[0])
    manager.accounts[0].activated_at = now - timedelta(hours=73)
    manager.accounts[0].last_used = now
    assert manager.acquire_account().username == "new"


def test_get_account_manager_uses_configured_state_file(
    monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)
    _write_accounts(tmp_path / "accounts.txt", "first")
    configured_state = tmp_path / "state" / "accounts.json"
    monkeypatch.setattr(
        account_manager_module.settings,
        "ACCOUNT_STATE_FILE",
        configured_state,
    )
    monkeypatch.setattr(account_manager_module, "_account_manager", None)

    manager = account_manager_module.get_account_manager()

    assert manager is not None
    assert manager.state_file == configured_state


def test_loading_legacy_state_removes_stored_credentials(tmp_path):
    accounts_file = tmp_path / "accounts.txt"
    state_file = tmp_path / "accounts_state.json"
    _write_accounts(accounts_file, "first")
    state_file.write_text(json.dumps({"accounts": [{
        "username": "first", "password": "old-secret", "totp_secret": "old-totp",
        "proxy": "http://old-proxy", "is_banned": True,
    }]}))

    manager = AccountManager(accounts_file=accounts_file, state_file=state_file)

    assert manager.accounts[0].is_banned is True
    saved = json.loads(state_file.read_text())["accounts"][0]
    assert all(key not in saved for key in ("password", "totp_secret", "proxy"))


def test_save_state_preserves_previous_file_when_replace_fails(
    monkeypatch, tmp_path
):
    accounts_file = tmp_path / "accounts.txt"
    state_file = tmp_path / "accounts_state.json"
    _write_accounts(accounts_file, "first")
    state_file.write_text('{"version": "previous"}\n')
    manager = AccountManager(accounts_file=accounts_file, state_file=state_file)

    monkeypatch.setattr(
        account_manager_module.os,
        "replace",
        lambda *_args: (_ for _ in ()).throw(OSError("replace failed")),
    )
    manager._save_state()

    assert json.loads(state_file.read_text()) == {"version": "previous"}
    assert list(tmp_path.glob(".accounts_state.json.*.tmp")) == []


def test_save_state_atomically_replaces_with_valid_json(tmp_path):
    accounts_file = tmp_path / "accounts.txt"
    state_file = tmp_path / "nested" / "accounts_state.json"
    _write_accounts(accounts_file, "first")
    manager = AccountManager(accounts_file=accounts_file, state_file=state_file)

    manager._save_state()

    payload = json.loads(state_file.read_text())
    assert payload["accounts"][0]["username"] == "first"
    assert "password" not in payload["accounts"][0]
    assert "totp_secret" not in payload["accounts"][0]
    assert list(state_file.parent.glob(".accounts_state.json.*.tmp")) == []


def test_save_state_fsyncs_file_and_parent_directory(monkeypatch, tmp_path):
    accounts_file = tmp_path / "accounts.txt"
    state_file = tmp_path / "accounts_state.json"
    _write_accounts(accounts_file, "first")
    manager = AccountManager(accounts_file=accounts_file, state_file=state_file)
    events = []
    directory_fds = []
    real_fsync = account_manager_module.os.fsync
    real_replace = account_manager_module.os.replace
    real_open = account_manager_module.os.open
    real_close = account_manager_module.os.close

    def recording_fsync(fd):
        events.append(("fsync", fd))
        return real_fsync(fd)

    def recording_replace(source, destination):
        events.append(("replace", Path(source), Path(destination)))
        return real_replace(source, destination)

    def recording_open(path, flags, mode=0o777):
        fd = real_open(path, flags, mode)
        if (
            Path(path) == state_file.parent
            and flags == account_manager_module.os.O_RDONLY
        ):
            directory_fds.append(fd)
            events.append(("open_directory", Path(path), flags, fd))
        return fd

    def recording_close(fd):
        if directory_fds and fd == directory_fds[-1]:
            events.append(("close", fd))
        return real_close(fd)

    monkeypatch.setattr(account_manager_module.os, "fsync", recording_fsync)
    monkeypatch.setattr(account_manager_module.os, "replace", recording_replace)
    monkeypatch.setattr(account_manager_module.os, "open", recording_open)
    monkeypatch.setattr(account_manager_module.os, "close", recording_close)

    manager._save_state()

    fsync_indexes = [
        index for index, event in enumerate(events) if event[0] == "fsync"
    ]
    replace_index = next(
        index for index, event in enumerate(events) if event[0] == "replace"
    )
    open_index = next(
        index for index, event in enumerate(events) if event[0] == "open_directory"
    )
    close_index = next(
        index for index, event in enumerate(events) if event[0] == "close"
    )
    directory_fd = events[open_index][3]

    assert len(fsync_indexes) == 2
    assert (
        fsync_indexes[0]
        < replace_index
        < open_index
        < fsync_indexes[1]
        < close_index
    )
    assert events[open_index][1:3] == (
        state_file.parent,
        account_manager_module.os.O_RDONLY,
    )
    assert events[fsync_indexes[1]][1] == directory_fd
    assert events[close_index][1] == directory_fd


def test_save_state_closes_parent_directory_when_directory_fsync_fails(
    monkeypatch, tmp_path
):
    accounts_file = tmp_path / "accounts.txt"
    state_file = tmp_path / "accounts_state.json"
    _write_accounts(accounts_file, "first")
    manager = AccountManager(accounts_file=accounts_file, state_file=state_file)
    events = []
    directory_fds = []
    real_fsync = account_manager_module.os.fsync
    real_open = account_manager_module.os.open
    real_close = account_manager_module.os.close

    def failing_directory_fsync(fd):
        if directory_fds and fd == directory_fds[-1]:
            events.append(("directory_fsync_failed", fd))
            raise OSError("directory fsync failed")
        events.append(("temporary_fsync", fd))
        return real_fsync(fd)

    def recording_open(path, flags, mode=0o777):
        fd = real_open(path, flags, mode)
        if (
            Path(path) == state_file.parent
            and flags == account_manager_module.os.O_RDONLY
        ):
            directory_fds.append(fd)
            events.append(("open_directory", Path(path), flags, fd))
        return fd

    def recording_close(fd):
        if directory_fds and fd == directory_fds[-1]:
            events.append(("close", fd))
        return real_close(fd)

    monkeypatch.setattr(account_manager_module.os, "fsync", failing_directory_fsync)
    monkeypatch.setattr(account_manager_module.os, "open", recording_open)
    monkeypatch.setattr(account_manager_module.os, "close", recording_close)

    manager._save_state()

    directory_fd = directory_fds[0]
    assert ("directory_fsync_failed", directory_fd) in events
    assert ("close", directory_fd) in events
    with pytest.raises(OSError):
        account_manager_module.os.fstat(directory_fd)
    assert json.loads(state_file.read_text())["accounts"][0]["username"] == "first"
    assert list(tmp_path.glob(".accounts_state.json.*.tmp")) == []


def test_load_accounts_logs_only_aggregate_counts(monkeypatch, tmp_path: Path, caplog):
    monkeypatch.chdir(tmp_path)
    username = "SECRET_ACCOUNT_USERNAME"
    proxy = "proxy-user:proxy-pass@secret-proxy.example:1234"
    monkeypatch.setattr(
        account_manager_module.settings,
        "PROXIES",
        proxy,
    )
    accounts_file = tmp_path / "accounts.txt"
    state_file = tmp_path / "accounts_state.json"
    _write_accounts(accounts_file, username)

    with caplog.at_level(logging.INFO):
        AccountManager(accounts_file=accounts_file, state_file=state_file)

    for secret in (
        username,
        proxy,
        "proxy-user",
        "proxy-pass",
        "secret-proxy.example",
    ):
        assert secret not in caplog.text
    assert "Loaded 1 accounts total" in caplog.text


def test_account_operations_do_not_log_sensitive_metadata(
    monkeypatch,
    tmp_path: Path,
    caplog,
):
    monkeypatch.chdir(tmp_path)
    username = "SECRET_PRIMARY_USERNAME"
    second_username = "SECRET_SECONDARY_USERNAME"
    proxy = "http://SECRET_USER:SECRET_PASS@secret-proxy.example:8123"
    raw_reason = "SECRET_RAW_REASON"
    exception_text = "SECRET_EXCEPTION_TEXT challenge_required"
    monkeypatch.setattr(
        type(account_manager_module.settings),
        "get_proxy_list",
        lambda _self: [proxy],
    )
    accounts_file = tmp_path / "accounts.txt"
    state_file = tmp_path / "accounts_state.json"
    _write_accounts(accounts_file, username, second_username)

    class FailingInstagramClient:
        def __init__(self, **_kwargs):
            pass

        def login(self):
            raise RuntimeError(exception_text)

    from src.instagram_video_bot.services import instagram_client as client_module

    monkeypatch.setattr(client_module, "InstagramClient", FailingInstagramClient)

    with caplog.at_level(logging.INFO):
        manager = AccountManager(accounts_file=accounts_file, state_file=state_file)
        primary = manager.accounts[0]
        manager.setup_account(primary)
        manager.mark_account_unavailable(primary, raw_reason)
        primary.banned_at = account_manager_module.datetime.now() - timedelta(hours=7)
        manager.reset_old_banned_accounts(hours=6)
        manager.current_account = primary
        monkeypatch.setattr(manager, "setup_account", lambda _account: False)
        manager.rotate_account()

    for secret in (
        username,
        second_username,
        proxy,
        "SECRET_USER",
        "SECRET_PASS",
        "secret-proxy.example",
        raw_reason,
        exception_text,
    ):
        assert secret not in caplog.text


def test_account_failure_counter_quarantines_after_threshold(monkeypatch, tmp_path: Path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(account_manager_module.settings, "ACCOUNT_FAILURE_THRESHOLD", 2)
    monkeypatch.setattr(account_manager_module.settings, "ACCOUNT_LOW_WATERMARK", 0)
    accounts_file = tmp_path / "accounts.txt"
    state_file = tmp_path / "accounts_state.json"
    _write_accounts(accounts_file, "first", "second")
    manager = AccountManager(accounts_file=accounts_file, state_file=state_file)
    account = manager.accounts[0]

    first_event = manager.record_account_failure(account, "login_failed")

    assert first_event.consecutive_failures == 1
    assert first_event.threshold_reached is False
    assert account.is_banned is False
    assert len(manager.get_available_accounts()) == 2

    second_event = manager.record_account_failure(account, "login_failed")

    assert second_event.consecutive_failures == 2
    assert second_event.threshold_reached is True
    assert account.is_banned is True
    assert account.ban_reason == "sequential_failures:login_failed"
    assert len(manager.get_available_accounts()) == 1

    state = json.loads(state_file.read_text())
    saved_account = next(acc for acc in state["accounts"] if acc["username"] == "first")
    assert saved_account["consecutive_failures"] == 2
    assert saved_account["last_failure_reason"] == "login_failed"
    assert saved_account["last_failure_at"]


def test_hard_account_failure_quarantines_immediately(monkeypatch, tmp_path: Path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(account_manager_module.settings, "ACCOUNT_FAILURE_THRESHOLD", 3)
    monkeypatch.setattr(account_manager_module.settings, "ACCOUNT_LOW_WATERMARK", 0)
    accounts_file = tmp_path / "accounts.txt"
    state_file = tmp_path / "accounts_state.json"
    _write_accounts(accounts_file, "first", "second")
    manager = AccountManager(accounts_file=accounts_file, state_file=state_file)
    account = manager.accounts[0]

    event = manager.record_account_failure(account, "manual_verification")

    assert event.consecutive_failures == 1
    assert event.threshold == 1
    assert event.threshold_reached is True
    assert account.is_banned is True
    assert account.ban_reason == "replacement_required:manual_verification"
    assert [acc.username for acc in manager.get_available_accounts()] == ["second"]

    state = json.loads(state_file.read_text())
    saved_account = next(acc for acc in state["accounts"] if acc["username"] == "first")
    assert saved_account["is_banned"] is True
    assert saved_account["ban_reason"] == "replacement_required:manual_verification"


def test_suspension_survives_restart_and_cooldown(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    roster = tmp_path / "accounts.txt"
    state = tmp_path / "state.json"
    _write_accounts(roster, "suspended", "available")
    manager = AccountManager(roster, state)
    account = manager.accounts[0]
    manager.record_account_failure(account, "account_suspended")
    assert account.ban_reason == "replacement_required:account_suspended"

    restarted = AccountManager(roster, state)
    restarted.reset_old_banned_accounts(hours=0)
    assert [a.username for a in restarted.get_available_accounts()] == ["available"]


def test_account_setup_keeps_a_confirmed_suspension_out_of_rotation(monkeypatch, tmp_path):
    from src.instagram_video_bot.services.instagram_client import InstagramAuthError, InstagramClient

    def suspended(self):
        raise InstagramAuthError("account_suspended")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(InstagramClient, "login", suspended)
    _write_accounts(tmp_path / "accounts.txt", "suspended")
    manager = AccountManager()
    assert not manager.setup_account(manager.accounts[0])
    assert manager.accounts[0].ban_reason == "replacement_required:account_suspended"


def test_rate_limit_failure_quarantines_temporarily(monkeypatch, tmp_path: Path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(account_manager_module.settings, "ACCOUNT_FAILURE_THRESHOLD", 3)
    monkeypatch.setattr(account_manager_module.settings, "ACCOUNT_LOW_WATERMARK", 0)
    accounts_file = tmp_path / "accounts.txt"
    state_file = tmp_path / "accounts_state.json"
    _write_accounts(accounts_file, "first", "second")
    manager = AccountManager(accounts_file=accounts_file, state_file=state_file)
    account = manager.accounts[0]

    event = manager.record_account_failure(account, "rate_limited")

    assert event.consecutive_failures == 1
    assert event.threshold == 1
    assert event.threshold_reached is True
    assert account.is_banned is True
    assert account.ban_reason == "hard_failure:rate_limited"
    assert [acc.username for acc in manager.get_available_accounts()] == ["second"]

    account.banned_at = account_manager_module.datetime.now() - timedelta(hours=7)
    manager.reset_old_banned_accounts(hours=6)

    assert account.is_banned is False
    assert account.ban_reason is None
    assert account.consecutive_failures == 0
    assert [acc.username for acc in manager.get_available_accounts()] == ["first", "second"]


def test_hard_account_failure_quarantines_after_prior_soft_failure(monkeypatch, tmp_path: Path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(account_manager_module.settings, "ACCOUNT_FAILURE_THRESHOLD", 3)
    monkeypatch.setattr(account_manager_module.settings, "ACCOUNT_LOW_WATERMARK", 0)
    accounts_file = tmp_path / "accounts.txt"
    state_file = tmp_path / "accounts_state.json"
    _write_accounts(accounts_file, "first", "second")
    manager = AccountManager(accounts_file=accounts_file, state_file=state_file)
    account = manager.accounts[0]

    soft_event = manager.record_account_failure(account, "timeout")

    assert soft_event.threshold_reached is False
    assert account.is_banned is False

    hard_event = manager.record_account_failure(account, "manual_verification")

    assert hard_event.consecutive_failures == 2
    assert hard_event.threshold == 1
    assert hard_event.threshold_reached is True
    assert account.is_banned is True
    assert account.ban_reason == "replacement_required:manual_verification"
    assert [acc.username for acc in manager.get_available_accounts()] == ["second"]


def test_failure_after_hard_quarantine_preserves_original_ban(monkeypatch, tmp_path: Path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(account_manager_module.settings, "ACCOUNT_FAILURE_THRESHOLD", 2)
    monkeypatch.setattr(account_manager_module.settings, "ACCOUNT_LOW_WATERMARK", 0)
    accounts_file = tmp_path / "accounts.txt"
    state_file = tmp_path / "accounts_state.json"
    _write_accounts(accounts_file, "first", "second")
    manager = AccountManager(accounts_file=accounts_file, state_file=state_file)
    account = manager.accounts[0]

    hard_event = manager.record_account_failure(account, "manual_verification")
    repeated_event = manager.record_account_failure(account, "timeout")

    assert hard_event.threshold_reached is True
    assert repeated_event.consecutive_failures == 2
    assert repeated_event.threshold_reached is False
    assert account.is_banned is True
    assert account.ban_reason == "replacement_required:manual_verification"
    assert [acc.username for acc in manager.get_available_accounts()] == ["second"]


def test_old_replacement_required_accounts_are_not_reset(monkeypatch, tmp_path: Path):
    monkeypatch.chdir(tmp_path)
    accounts_file = tmp_path / "accounts.txt"
    state_file = tmp_path / "accounts_state.json"
    _write_accounts(accounts_file, "first", "second")
    manager = AccountManager(accounts_file=accounts_file, state_file=state_file)
    replace_account = manager.accounts[0]
    temporary_account = manager.accounts[1]
    old_ban_time = account_manager_module.datetime.now() - timedelta(hours=7)
    for account, reason in (
        (replace_account, "replacement_required:manual_verification"),
        (temporary_account, "provider_timeout_stale"),
    ):
        account.is_banned = True
        account.ban_reason = reason
        account.banned_at = old_ban_time
        account.consecutive_failures = 1
        account.last_failure_reason = reason.split(":", 1)[-1]
        account.last_failure_at = old_ban_time
    manager._save_state()

    manager.reset_old_banned_accounts(hours=6)

    assert replace_account.is_banned is True
    assert replace_account.ban_reason == "replacement_required:manual_verification"
    assert replace_account.consecutive_failures == 1
    assert temporary_account.is_banned is False
    assert temporary_account.ban_reason is None
    assert [acc.username for acc in manager.get_available_accounts()] == ["second"]


def test_legacy_hard_failure_reset_only_for_temporary_reasons(monkeypatch, tmp_path: Path):
    monkeypatch.chdir(tmp_path)
    accounts_file = tmp_path / "accounts.txt"
    state_file = tmp_path / "accounts_state.json"
    _write_accounts(accounts_file, "manual", "limited")
    manager = AccountManager(accounts_file=accounts_file, state_file=state_file)
    manual_account = manager.accounts[0]
    limited_account = manager.accounts[1]
    old_ban_time = account_manager_module.datetime.now() - timedelta(hours=7)
    for account, reason in (
        (manual_account, "hard_failure:manual_verification"),
        (limited_account, "hard_failure:rate_limited"),
    ):
        account.is_banned = True
        account.ban_reason = reason
        account.banned_at = old_ban_time
        account.consecutive_failures = 1
        account.last_failure_reason = reason.split(":", 1)[-1]
        account.last_failure_at = old_ban_time
    manager._save_state()

    manager.reset_old_banned_accounts(hours=6)

    assert manual_account.is_banned is True
    assert manual_account.ban_reason == "hard_failure:manual_verification"
    assert limited_account.is_banned is False
    assert limited_account.ban_reason is None
    assert [acc.username for acc in manager.get_available_accounts()] == ["limited"]


def test_raw_setup_failure_reset_only_for_temporary_reasons(monkeypatch, tmp_path: Path):
    monkeypatch.chdir(tmp_path)
    accounts_file = tmp_path / "accounts.txt"
    state_file = tmp_path / "accounts_state.json"
    _write_accounts(accounts_file, "challenge", "auth", "limited")
    manager = AccountManager(accounts_file=accounts_file, state_file=state_file)
    challenge_account = manager.accounts[0]
    auth_account = manager.accounts[1]
    limited_account = manager.accounts[2]
    old_ban_time = account_manager_module.datetime.now() - timedelta(hours=7)
    for account, reason in (
        (challenge_account, "challenge_required"),
        (auth_account, "auth_failed"),
        (limited_account, "rate_limited"),
    ):
        account.is_banned = True
        account.ban_reason = reason
        account.banned_at = old_ban_time
        account.consecutive_failures = 1
        account.last_failure_reason = reason
        account.last_failure_at = old_ban_time
    manager._save_state()

    manager.reset_old_banned_accounts(hours=6)

    assert challenge_account.is_banned is True
    assert challenge_account.ban_reason == "challenge_required"
    assert auth_account.is_banned is True
    assert auth_account.ban_reason == "auth_failed"
    assert limited_account.is_banned is False
    assert limited_account.ban_reason is None
    assert [acc.username for acc in manager.get_available_accounts()] == ["limited"]


def test_account_success_resets_failure_counter(monkeypatch, tmp_path: Path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(account_manager_module.settings, "ACCOUNT_FAILURE_THRESHOLD", 2)
    monkeypatch.setattr(account_manager_module.settings, "ACCOUNT_LOW_WATERMARK", 0)
    accounts_file = tmp_path / "accounts.txt"
    state_file = tmp_path / "accounts_state.json"
    _write_accounts(accounts_file, "first")
    manager = AccountManager(accounts_file=accounts_file, state_file=state_file)
    account = manager.accounts[0]
    manager.record_account_failure(account, "timeout")

    manager.record_account_success(account)

    assert account.consecutive_failures == 0
    assert account.last_failure_reason is None
    assert account.last_failure_at is None
    assert account.is_banned is False
    state = json.loads(state_file.read_text())
    saved_account = state["accounts"][0]
    assert saved_account["consecutive_failures"] == 0
    assert saved_account["last_failure_reason"] is None
    assert saved_account["last_failure_at"] is None


def test_acquire_account_excludes_usernames(monkeypatch, tmp_path: Path):
    monkeypatch.chdir(tmp_path)
    accounts_file = tmp_path / "accounts.txt"
    state_file = tmp_path / "accounts_state.json"
    _write_accounts(accounts_file, "first", "second")
    manager = AccountManager(accounts_file=accounts_file, state_file=state_file)

    account = manager.acquire_account(excluded_usernames={"first"})

    assert account is not None
    assert account.username == "second"
    assert manager._leased_accounts == {"second"}


def test_leasable_account_count_excludes_current_leases(monkeypatch, tmp_path: Path):
    monkeypatch.chdir(tmp_path)
    accounts_file = tmp_path / "accounts.txt"
    state_file = tmp_path / "accounts_state.json"
    _write_accounts(accounts_file, "first", "second")
    manager = AccountManager(accounts_file=accounts_file, state_file=state_file)

    leased = manager.acquire_account()

    assert leased is not None
    assert manager.get_leasable_account_count() == 1

    manager.release_account(leased)

    assert manager.get_leasable_account_count() == 2


def test_eligible_account_count_includes_current_leases(monkeypatch, tmp_path: Path):
    monkeypatch.chdir(tmp_path)
    accounts_file = tmp_path / "accounts.txt"
    state_file = tmp_path / "accounts_state.json"
    _write_accounts(accounts_file, "first", "second")
    manager = AccountManager(accounts_file=accounts_file, state_file=state_file)

    leased = manager.acquire_account()

    assert leased is not None
    assert manager.get_eligible_account_count() == 2
    assert manager.get_eligible_account_count(excluded_usernames={leased.username}) == 1


def test_below_threshold_failure_does_not_alert_when_pool_is_low(monkeypatch, tmp_path: Path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(account_manager_module.settings, "ACCOUNT_FAILURE_THRESHOLD", 2)
    monkeypatch.setattr(account_manager_module.settings, "ACCOUNT_LOW_WATERMARK", 2)
    accounts_file = tmp_path / "accounts.txt"
    state_file = tmp_path / "accounts_state.json"
    _write_accounts(accounts_file, "first", "second")
    manager = AccountManager(accounts_file=accounts_file, state_file=state_file)
    manager.accounts[1].is_banned = True

    event = manager.record_account_failure(manager.accounts[0], "timeout")

    assert event.threshold_reached is False
    assert event.available_accounts == 1
    assert event.should_alert_owner is False
    assert manager._last_low_pool_alert_at is None


def test_low_pool_alert_respects_cooldown(monkeypatch, tmp_path: Path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(account_manager_module.settings, "ACCOUNT_FAILURE_THRESHOLD", 1)
    monkeypatch.setattr(account_manager_module.settings, "ACCOUNT_LOW_WATERMARK", 2)
    monkeypatch.setattr(account_manager_module.settings, "ACCOUNT_ALERT_COOLDOWN_SECONDS", 3600)
    accounts_file = tmp_path / "accounts.txt"
    state_file = tmp_path / "accounts_state.json"
    _write_accounts(accounts_file, "first", "second")
    manager = AccountManager(accounts_file=accounts_file, state_file=state_file)

    first_event = manager.record_account_failure(manager.accounts[0], "challenge_required")
    second_event = manager.record_account_failure(manager.accounts[1], "challenge_required")

    assert first_event.should_alert_owner is True
    assert second_event.should_alert_owner is False

    manager._last_low_pool_alert_at = manager._last_low_pool_alert_at - timedelta(seconds=3601)

    assert manager.should_alert_low_pool() is True


def test_repeated_failure_after_quarantine_does_not_alert_again(monkeypatch, tmp_path: Path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(account_manager_module.settings, "ACCOUNT_FAILURE_THRESHOLD", 1)
    monkeypatch.setattr(account_manager_module.settings, "ACCOUNT_LOW_WATERMARK", 2)
    monkeypatch.setattr(account_manager_module.settings, "ACCOUNT_ALERT_COOLDOWN_SECONDS", 3600)
    accounts_file = tmp_path / "accounts.txt"
    state_file = tmp_path / "accounts_state.json"
    _write_accounts(accounts_file, "first", "second")
    manager = AccountManager(accounts_file=accounts_file, state_file=state_file)

    first_event = manager.record_account_failure(manager.accounts[0], "challenge_required")
    manager._last_low_pool_alert_at = manager._last_low_pool_alert_at - timedelta(seconds=3601)
    repeated_event = manager.record_account_failure(manager.accounts[0], "challenge_required")

    assert first_event.threshold_reached is True
    assert first_event.should_alert_owner is True
    assert repeated_event.consecutive_failures == 2
    assert repeated_event.threshold_reached is False
    assert repeated_event.should_alert_owner is False
