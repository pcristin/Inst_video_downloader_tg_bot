"""Killable subprocess boundary for blocking Instagram downloads."""

from __future__ import annotations

import asyncio
import json
import time
import os
import subprocess
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ..config.settings import settings
from .download_models import (
    AuthenticationError,
    DownloadError,
    InstagramMediaUnavailable,
    InstagramShareUnresolved,
    MediaItem,
    VideoInfo,
)
from .instagram_fast_extractor import InstagramFastExtractorError
from .instagram_rate_limit import BrightDataRateLimit, InstagramPublicRateLimit
from .subprocess_lifecycle import terminate_process_group
from .instagram_auth_pool import load_configured_instagram_auth_pool

def encode_result(result: VideoInfo | None) -> dict[str, Any] | None:
    if result is None:
        return None
    return json.loads(json.dumps(asdict(result), default=str))


def decode_result(data: dict[str, Any] | None) -> VideoInfo | None:
    if data is None:
        return None
    data = dict(data)
    data["file_path"] = Path(data["file_path"])
    data["media_items"] = [
        MediaItem(**{**item, "file_path": Path(item["file_path"])})
        for item in data["media_items"]
    ]
    return VideoInfo(**data)


def decode_error(response: dict[str, Any]) -> Exception:
    error_type = response.get("error_type")
    message = str(response.get("message", "Instagram worker failed"))
    if error_type in ("InstagramPublicRateLimit", "BrightDataRateLimit"):
        cls = (
            BrightDataRateLimit
            if error_type == "BrightDataRateLimit"
            else InstagramPublicRateLimit
        )
        limit = cls(response.get("retry_after_seconds"))
        limit.endpoint_timings = response.get("endpoint_timings", [])
        return limit
    if error_type == "InstagramMediaUnavailable":
        return InstagramMediaUnavailable()
    if error_type == "InstagramShareUnresolved":
        return InstagramShareUnresolved()
    if error_type == "InstagramFastExtractorError":
        error = InstagramFastExtractorError(message)
        error.endpoint_timings = response.get("endpoint_timings", [])
        error.budget_exhausted = bool(response.get("budget_exhausted", False))
        return error
    if error_type == "AuthenticationError":
        return AuthenticationError(message)
    if error_type in {"InstagramAuthError", "AccountSuspended"}:
        from .instagram_client import InstagramAuthError

        if error_type == "AccountSuspended":
            return InstagramAuthError("account_suspended")
        return InstagramAuthError(message)
    return DownloadError(message)


def worker_command() -> list[str]:
    return [
        sys.executable,
        "-m",
        "src.instagram_video_bot.services.instagram_isolated_worker",
    ]


async def run_isolated_instagram_operation(
    payload: dict[str, Any], *, timeout_seconds: float
) -> VideoInfo | None:
    return decode_result(await _run_worker(payload, timeout_seconds=timeout_seconds))


async def resolve_share_isolated(url: str, *, timing: dict | None = None) -> str:
    """Use the metadata deadline for a redirect, with no media or account payload."""
    from .instagram_public import public_post_url

    result = await _run_worker(
        {"action": "resolve_share", "url": url},
        share_timing=timing,
        timeout_seconds=min(
            settings.IG_PUBLIC_METADATA_TIMEOUT_SECONDS,
            settings.INSTAGRAM_PROVIDER_TIMEOUT_SECONDS,
        ),
    )
    target = result.get("canonical") if isinstance(result, dict) else None
    if not isinstance(target, str) or public_post_url(target) != target:
        raise InstagramShareUnresolved()
    return target


async def _run_worker(
    payload: dict[str, Any], *, timeout_seconds: float, share_timing: dict | None = None
) -> dict[str, Any] | None:
    """Run one provider call and kill its entire process group on timeout."""
    from .video_downloader import InstagramProviderTimeoutError

    with tempfile.NamedTemporaryFile(
        prefix="instagram-worker-", suffix=".json", dir=settings.TEMP_DIR, delete=False
    ) as result_file:
        result_path = Path(result_file.name)
    phase_path = result_path.with_suffix(".phase")
    pool = (
        load_configured_instagram_auth_pool()
        if payload.get("action") == "fast"
        else None
    )
    if pool is not None and pool.health()["configured"]:
        payload = {**payload, "auth_cooldowns": pool.export_cooldowns()}
    process: subprocess.Popen[bytes] | None = None
    try:
        process = subprocess.Popen(
            worker_command(),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env={
                **os.environ,
                "IG_WORKER_RESULT_PATH": str(result_path),
                "IG_WORKER_PHASE_PATH": str(phase_path),
            },
        )
        assert process.stdin is not None
        process.stdin.write(
            json.dumps({**payload, "_result_file": str(result_path)}).encode()
        )
        process.stdin.close()
        started = time.monotonic()
        metadata_deadline = started + max(
            0.01, settings.IG_PUBLIC_METADATA_TIMEOUT_SECONDS
        )
        operation_deadline = started + timeout_seconds
        metadata_pending = payload.get("action") == "public"
        while process.poll() is None:
            now = time.monotonic()
            if metadata_pending and phase_path.exists():
                metadata_pending = False
                operation_deadline = now + timeout_seconds
            if metadata_pending and now >= metadata_deadline:
                raise InstagramProviderTimeoutError(
                    "Instagram public metadata timed out"
                )
            if now >= operation_deadline:
                raise InstagramProviderTimeoutError(
                    f"Instagram provider timed out after {timeout_seconds:g} seconds"
                )
            await asyncio.sleep(0.02)
        if process.returncode != 0:
            raise DownloadError("Instagram worker exited unexpectedly")
        try:
            response = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError) as error:
            raise DownloadError(
                "Instagram worker returned an invalid result"
            ) from error
    finally:
        try:
            if process is not None:
                await terminate_process_group(process)
        finally:
            result_path.unlink(missing_ok=True)
            phase_path.unlink(missing_ok=True)
    if pool is not None:
        pool.import_cooldowns(response.get("auth_cooldowns", {}))
    if share_timing is not None:
        share_timing.update(response.get("share_timing", {}))
    if response.get("ok"):
        return response.get("result")
    raise decode_error(response)


def execute_payload(payload: dict[str, Any]) -> VideoInfo | None:
    from .video_downloader import VideoDownloader

    action = payload["action"]
    url = str(payload["url"])
    output_dir = Path(payload["output_dir"])
    if action in {"cobalt", "brightdata"}:
        from .instagram_public import download_public_post

        return download_public_post(action, url, output_dir)

    load_configured_instagram_auth_pool().import_cooldowns(
        payload.get("auth_cooldowns", {})
    )
    downloader = VideoDownloader()
    if action == "fast":
        return downloader.instagram_adapter.download_with_fast_method(url, output_dir)
    if action == "public":
        return downloader.instagram_adapter.download_with_public_ytdlp(url, output_dir)
    if action == "single":
        return downloader._download_with_single_account_sync(url, output_dir)
    if action == "direct_sources":
        from .instagram_direct_sources import extract_direct_sources
        account_data = dict(payload["account"])
        account_data["session_file"] = Path(account_data["session_file"])
        return extract_direct_sources(SimpleNamespace(**account_data), url, output_dir)
    if action in {"leased", "saved_session"}:
        account_data = dict(payload["account"])
        if account_data.get("session_file"):
            account_data["session_file"] = Path(account_data["session_file"])
        return downloader._download_with_leased_account_sync(
            SimpleNamespace(**account_data), url, output_dir,
            **({"saved_session_only": True} if action == "saved_session" else {}),
        )
    raise ValueError("Unsupported Instagram worker action")


def main() -> None:
    from contextlib import redirect_stdout

    payload: dict[str, Any] = {}
    share_timing: dict = {}
    try:
        payload = json.loads(sys.stdin.buffer.read())
        with redirect_stdout(sys.stderr):
            if payload.get("action") == "resolve_share":
                from .instagram_public import resolve_public_share

                result = {
                    "canonical": resolve_public_share(payload["url"], timing=share_timing)
                }
            else:
                result = encode_result(execute_payload(payload))
        response = {"ok": True, "result": result}
    except Exception as error:
        response = {
            "ok": False,
            "error_type": type(error).__name__,
            "message": str(error),
        }
        if isinstance(error, InstagramPublicRateLimit):
            response["retry_after_seconds"] = error.retry_after_seconds
            response["endpoint_timings"] = error.endpoint_timings
        if isinstance(error, InstagramFastExtractorError):
            response.update(
                error_type="InstagramFastExtractorError",
                endpoint_timings=error.endpoint_timings,
                budget_exhausted=error.budget_exhausted,
            )
    if share_timing:
        response["share_timing"] = share_timing
    if payload.get("action") == "fast":
        response["auth_cooldowns"] = (
            load_configured_instagram_auth_pool().export_cooldowns()
        )
    result_file = os.environ.get("IG_WORKER_RESULT_PATH") or payload.get("_result_file")
    if not result_file:
        raise RuntimeError("Missing Instagram worker result path")
    result_path = Path(result_file)
    result_path.write_text(json.dumps(response), encoding="utf-8")


if __name__ == "__main__":
    main()
