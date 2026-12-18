"""Public throttling must survive the provider boundary without disabling accounts."""

import asyncio
import io
import json
from email.utils import formatdate
from types import SimpleNamespace

import pytest
import requests
from yt_dlp import YoutubeDL
from yt_dlp.networking.common import Response
from yt_dlp.networking.exceptions import HTTPError

from src.instagram_video_bot.services import instagram_isolated_worker as worker
from src.instagram_video_bot.services.download_models import DownloadError
from src.instagram_video_bot.services.instagram_client import InstagramClient
from src.instagram_video_bot.services.instagram_fast_extractor import (
    InstagramFastExtractor,
)
from src.instagram_video_bot.services.instagram_delivery_race import first_success
from src.instagram_video_bot.services import instagram_rate_limit as limits
from src.instagram_video_bot.services.instagram_rate_limit import (
    InstagramPublicRateLimit,
)
from src.instagram_video_bot.services.job_states import (
    FailureReason,
    FailureStage,
    classify_failure,
)


def test_extractor_anonymous_limit_without_http_status(monkeypatch, tmp_path):
    def limited(*args, **kwargs):
        raise RuntimeError(
            "You have exceeded the rate-limit for accessing posts anonymously"
        )

    monkeypatch.setattr(YoutubeDL, "extract_info", limited)
    with pytest.raises(DownloadError, match="rate limit") as caught:
        InstagramClient.download_public_ytdlp_media(
            "https://instagram.com/p/test/", tmp_path
        )
    assert caught.value.retry_after_seconds == 300


def test_retry_after_http_date_and_invalid_value(monkeypatch):
    monkeypatch.setattr(limits, "time", SimpleNamespace(time=lambda: 1000))
    assert (
        InstagramPublicRateLimit(formatdate(2000, usegmt=True)).retry_after_seconds
        == 1000
    )
    assert InstagramPublicRateLimit("unknown").retry_after_seconds == 300


@pytest.mark.asyncio
async def test_only_one_public_probe_after_cooldown_and_cancellation_releases_it(
    monkeypatch,
):
    now = 1000
    monkeypatch.setattr(limits, "time", SimpleNamespace(monotonic=lambda: now))
    with pytest.raises(InstagramPublicRateLimit):
        with limits.public_instagram_request():
            raise InstagramPublicRateLimit(60)

    now += 60
    with pytest.raises(asyncio.CancelledError):
        with limits.public_instagram_request():
            with pytest.raises(InstagramPublicRateLimit):
                with limits.public_instagram_request():
                    pytest.fail("second public probe reached Instagram")
            raise asyncio.CancelledError()
    with limits.public_instagram_request():
        pass


@pytest.mark.asyncio
async def test_race_keeps_rate_limit_even_if_other_branch_finishes_later():
    async def throttled():
        raise InstagramPublicRateLimit(123)

    async def local():
        await asyncio.sleep(0)
        raise DownloadError("race_public_owned")

    with pytest.raises(InstagramPublicRateLimit) as caught:
        await first_success({"direct": throttled(), "local": local()})
    assert caught.value.retry_after_seconds == 123


def test_real_extractor_429_reaches_parent_with_retry_after(monkeypatch, tmp_path):
    def throttled(self, request):
        response = Response(
            io.BytesIO(), "https://example.org/secret", {"Retry-After": "721"}, 429
        )
        raise HTTPError(response)

    monkeypatch.setattr(YoutubeDL, "urlopen", throttled)
    result = tmp_path / "result.json"
    payload = {
        "action": "public",
        "url": "https://www.instagram.com/reel/AbcD1234xyz/",
        "output_dir": str(tmp_path),
        "_result_file": str(result),
    }
    monkeypatch.setattr(
        worker.sys,
        "stdin",
        SimpleNamespace(buffer=io.BytesIO(json.dumps(payload).encode())),
    )
    worker.main()
    data = json.loads(result.read_text())
    assert not data["ok"]
    assert "secret" not in result.read_text()
    error = worker.decode_error(data)
    assert isinstance(error, DownloadError)
    assert error.retry_after_seconds == 721
    assert (
        classify_failure(error, stage=FailureStage.ACQUISITION).reason
        == FailureReason.PROVIDER_RATE_LIMITED
    )


@pytest.mark.parametrize("path", ["fast", "transfer"])
def test_public_http_limit_closes_response_and_stops_fallback(
    path, monkeypatch, tmp_path
):
    calls = []

    def throttled(*args, **kwargs):
        response = requests.Response()
        response.status_code = 429
        response.headers["Retry-After"] = "625"
        response.raw = io.BytesIO()
        calls.append(response)
        return response

    extractor = InstagramFastExtractor()
    monkeypatch.setattr(extractor.session, "request", throttled)
    monkeypatch.setattr(requests, "get", throttled)
    with pytest.raises(DownloadError, match="rate limit") as caught:
        if path == "fast":
            extractor.extract_and_download(
                "https://www.instagram.com/reel/Example/", tmp_path
            )
        else:
            InstagramClient._download_url_to_path(
                "https://example.org/video", tmp_path / "clip"
            )
    assert caught.value.retry_after_seconds == 625
    assert len(calls) == 1
    assert calls[0].raw.closed
    assert not list(tmp_path.iterdir())
