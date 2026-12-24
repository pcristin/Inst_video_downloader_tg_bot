"""Public Instagram providers, using only local response fixtures."""

import asyncio
import io
import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from PIL import Image
from pydantic import SecretStr

from src.instagram_video_bot.config.settings import Settings, settings
from src.instagram_video_bot.services import (
    instagram_brightdata as brightdata,
    instagram_isolated_worker as worker,
    instagram_public as public,
    video_downloader,
)
from src.instagram_video_bot.services.download_models import DownloadError
from src.instagram_video_bot.services.chaos_text import ChaosText
from src.instagram_video_bot.services.instagram_delivery_race import race_available
from src.instagram_video_bot.services.instagram_fast_extractor import (
    InstagramFastExtractor,
)
from src.instagram_video_bot.services.instagram_rate_limit import (
    InstagramPublicRateLimit,
)
from src.instagram_video_bot.services.job_states import (
    FailureReason,
    FailureStage,
    classify_failure,
)
from src.instagram_video_bot.services.state_store import StateStore
from src.instagram_video_bot.services.telegram_bot import TelegramBot
from src.instagram_video_bot.services.video_downloader import VideoDownloader

REEL = "https://www.instagram.com/reel/Ab_1-2/"
POST = "https://www.instagram.com/p/Ab_1-2/"
PHOTO = "https://scontent.test.fbcdn.net/img.jpg?sig=private"
VIDEO = "https://scontent.cdninstagram.com/clip.mp4?sig=private"
FAKE_MP4 = b"\x00\x00\x00\x20ftypisom"
API = "https://api.brightdata.com/datasets/v3"


@pytest.fixture
def http(monkeypatch):
    """Mock after request preparation so credentials and query strings are observable."""
    pending, seen = [], []

    def send(session, request, **kwargs):
        seen.append(request)
        assert not session.trust_env
        if (
            request.url.startswith((API, VIDEO, PHOTO))
            or "/share/" in request.url
            or (request.url == POST and settings.IG_PUBLIC_PAGE_FIRST)
        ):
            assert not kwargs["allow_redirects"]
        if not pending:
            pytest.fail("Unexpected HTTP request")
        status, body, headers = pending.pop(0)
        if isinstance(body, Exception):
            raise body
        response = requests.Response()
        response.url = request.url
        response.status_code = status
        response.elapsed = timedelta(milliseconds=127)
        response.headers.update(headers)
        payload = body if isinstance(body, bytes) else json.dumps(body).encode()
        response.raw = io.BytesIO(payload)
        return response

    def add(body, status=200, **headers):
        pending.append((status, body, headers))

    monkeypatch.setattr(requests.Session, "send", send)
    monkeypatch.setattr(settings, "BRIGHTDATA_API_KEY", SecretStr("mock-api-key"))
    monkeypatch.setattr(settings, "INSTAGRAM_PUBLIC_PROVIDER", "cobalt_brightdata")
    monkeypatch.setattr(settings, "INSTAGRAM_ISOLATED_WORKERS_ENABLED", False)
    monkeypatch.setattr(settings, "IG_FAST_MIN_DELAY_BETWEEN_DOWNLOADS", 0)
    monkeypatch.setattr(
        video_downloader, "get_account_manager", lambda: pytest.fail("Account access")
    )
    monkeypatch.setattr(
        video_downloader.InstagramProviderAdapter,
        "download_with_fast_method",
        lambda *args: pytest.fail("Unexpected legacy Instagram download"),
    )
    return SimpleNamespace(add=add, seen=seen)


@pytest.fixture
def photo():
    data = io.BytesIO()
    Image.new("RGB", (24, 32), "red").save(data, format="JPEG")
    return data.getvalue()


@pytest.fixture
def video_probe(monkeypatch):
    monkeypatch.setattr(
        public,
        "probe_video_metadata",
        lambda _: SimpleNamespace(width=32, height=24, duration=1.0),
    )


def test_brightdata_key_is_opt_in_and_redacted(tmp_path, monkeypatch):
    for name in (
        "BRIGHTDATA_API_KEY",
        "BRIGHTDATA_API_KEY_FILE",
        "INSTAGRAM_PUBLIC_PROVIDER",
    ):
        monkeypatch.delenv(name, raising=False)
    key = tmp_path / "key"
    key.write_text("mock-api-key\n")
    default = Settings(_env_file=None, BASE_DIR=tmp_path, BRIGHTDATA_API_KEY_FILE=key)
    assert default.INSTAGRAM_PUBLIC_PROVIDER == "legacy"
    assert default.BRIGHTDATA_API_KEY.get_secret_value() == "mock-api-key"
    assert "mock-api-key" not in repr(default)
    with pytest.raises(ValueError, match="Bright Data"):
        Settings(_env_file=None, INSTAGRAM_PUBLIC_PROVIDER="cobalt_brightdata")
    with pytest.raises(ValueError, match="Bright Data"):
        Settings(
            _env_file=None, BRIGHTDATA_API_KEY_FILE=key, BRIGHTDATA_API_KEY="other"
        )
    key.write_text("two\nlines")
    with pytest.raises(ValueError, match="Bright Data"):
        Settings(
            _env_file=None,
            INSTAGRAM_PUBLIC_PROVIDER="brightdata",
            BRIGHTDATA_API_KEY_FILE=key,
        )


@pytest.mark.parametrize(
    "path", ["share/p/Ab", "share/reel/Ab", "stories/name/123", "p/../x", "p/%20"]
)
def test_no_public_route_for_other_or_ambiguous_links(path):
    assert public.public_post_url("https://instagram.com/" + path) is None


def test_only_normalized_post_urls_reach_providers():
    assert (
        public.public_post_url("https://ddinstagram.com/user/p/Ab_1-2?token=0") == POST
    )
    assert (
        public.public_post_url("https://instagram.com/reels/Ab_1-2/#fragment") == REEL
    )
    assert public.public_post_url("https://elsewhere.test/p/Ab_1-2") is None
    assert public.public_post_url("https://name@instagram.com/p/Ab_1-2") is None


@pytest.mark.asyncio
async def test_shared_post_and_reel_reach_fallback_across_metadata_cooldown(
    http, photo, video_probe, tmp_path
):
    # Two distinct share tokens, one fresh throttle and one active cooldown.
    first = "https://www.instagram.com/share/First_token/"
    second = "https://www.instagram.com/share/Second-token/"
    http.add(b"", 302, Location=POST + "?igsh=private")
    http.add({}, 429)
    http.add([{"photos": [PHOTO]}])
    http.add(photo)
    http.add(b"", 302, Location=REEL + "?igsh=private")
    http.add([{"video_url": VIDEO}])
    http.add(FAKE_MP4)

    downloader = VideoDownloader()
    for url, kind in [(first, "photo"), (second, "video")]:
        info = await downloader._acquire_instagram_media(
            url + "?sender=private#fragment", tmp_path
        )
        assert info.primary_media_type == kind
        assert info.instagram_success_path == "brightdata"
        metrics = downloader.last_provider_metrics
        assert metrics.instagram_fast_status == "rate_limited"
        assert metrics.instagram_fallback_attempted
        assert metrics.instagram_account_attempts == 0
    assert len(http.seen) == 7
    assert [http.seen[i].url for i in (0, 4)] == [first, second]
    assert parse_qs(urlsplit(http.seen[1].url).query) == {"url": [POST]}
    for i in (0, 1, 3, 4, 6):
        assert not {"Authorization", "Cookie"}.intersection(http.seen[i].headers)
    for i, target in [(2, POST), (5, REEL)]:
        assert http.seen[i].url.startswith(API + "/scrape?")
        assert json.loads(http.seen[i].body) == {"input": [{"url": target}]}


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["p/", "reel/"])
async def test_share_uses_redirect_target_not_token_and_can_finish_on_cobalt(
    prefix, http, photo, tmp_path
):
    http.add(b"", 302, Location="/user/p/Ab_1-2/?tracking=private")
    http.add({"media_id": "123"})
    http.add({"items": [{"image_versions2": {"candidates": [{"url": PHOTO}]}}]})
    http.add(photo)
    result = await VideoDownloader()._acquire_instagram_media(
        f"https://ddinstagram.com/share/{prefix}Short?private", tmp_path
    )
    assert result.instagram_success_path == "cobalt"
    assert http.seen[0].url == f"https://www.instagram.com/share/{prefix}Short/"
    assert parse_qs(urlsplit(http.seen[1].url).query) == {"url": [POST]}
    assert not any(r.url.startswith(API) for r in http.seen)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "location",
    [
        "https://evil.example/p/Other/",
        "https://user@www.instagram.com/p/Other/",
        "//evil.example/reel/Other/",
        "http://instagram.com/p/Other/",
        "/accounts/login/?next=/p/Other/",
        "/share/Another/",
        "/stories/name/123/",
        "/p/../Other/",
        "/../p/Other/",
        "/p/Short/",
        "",
    ],
)
async def test_untrusted_share_destination_stops_before_billing(
    http, tmp_path, location
):
    http.add(b"", 302, Location=location)
    with pytest.raises(DownloadError) as caught:
        await VideoDownloader()._acquire_instagram_media(
            "https://instagram.com/share/Short/", tmp_path
        )
    assert len(http.seen) == 1
    assert "Short" not in str(caught.value)
    failure = classify_failure(caught.value, stage=FailureStage.ACQUISITION)
    assert failure.reason.value == "share_unresolved"
    assert not failure.retryable
    for language in ("en", "ru"):
        message = ChaosText.failure(failure, language_code=language)
        assert "/p/" in message and "/reel/" in message


@pytest.mark.asyncio
async def test_share_service_failure_is_transient_and_never_billable(http, tmp_path):
    http.add(b"private text", 503)
    downloader = VideoDownloader()
    with pytest.raises(DownloadError) as caught:
        await downloader._acquire_instagram_media(
            "https://instagram.com/share/Short", tmp_path
        )
    failure = classify_failure(caught.value, stage=FailureStage.ACQUISITION)
    assert failure.reason == FailureReason.PROVIDER_UNAVAILABLE
    assert failure.retryable
    assert downloader.last_provider_metrics.failure_class == "provider_unavailable"
    assert len(http.seen) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 429])
async def test_share_throttle_pauses_redirects_without_submitting_a_token(
    http, tmp_path, status
):
    http.add(
        {"message": "Please wait a few minutes."}, status, **{"Retry-After": "120"}
    )
    for token in ("First", "Second"):
        with pytest.raises(InstagramPublicRateLimit) as caught:
            await VideoDownloader()._acquire_instagram_media(
                f"https://instagram.com/share/{token}/", tmp_path
            )
        assert 0 < caught.value.retry_after_seconds <= 120
    assert len(http.seen) == 1


@pytest.mark.asyncio
async def test_inline_twitter_username_share_does_not_trigger_instagram(
    http, tmp_path, monkeypatch
):
    link = SimpleNamespace(
        provider="twitter", original_url="https://x.com/share/status/123"
    )

    async def download(self, url, output_dir):
        return SimpleNamespace(title="Twitter result")

    monkeypatch.setattr(VideoDownloader, "download_video", download)
    result = await TelegramBot._download_inline_video_with_retries(None, link, tmp_path)
    assert result.title == "Twitter result"
    assert not http.seen


@pytest.mark.asyncio
async def test_inline_shared_post_does_not_repeat_paid_submission(
    http, monkeypatch, tmp_path
):
    monkeypatch.setattr(settings, "INSTAGRAM_PUBLIC_PROVIDER", "brightdata")
    monkeypatch.setattr(settings, "PROVIDER_TRANSIENT_RETRY_ATTEMPTS", 3)
    http.add(b"", 302, Location=POST)
    http.add(requests.Timeout("secret"))
    link = SimpleNamespace(
        provider="instagram", original_url="https://instagram.com/share/Short/"
    )
    with pytest.raises(DownloadError, match="timed out"):
        await TelegramBot._download_inline_video_with_retries(None, link, tmp_path)
    assert len(http.seen) == 2
    assert json.loads(http.seen[1].body) == {"input": [{"url": POST}]}


@pytest.mark.asyncio
async def test_isolated_share_lookup_returns_only_a_validated_target(monkeypatch):
    # Exercise the real subprocess protocol with the network replaced in the child.
    script = """
import io, requests
from src.instagram_video_bot.services import instagram_isolated_worker
def send(session, req, **kwargs):
    assert not session.trust_env and not kwargs['allow_redirects']
    assert not {'Authorization', 'Cookie'}.intersection(req.headers)
    response = requests.Response()
    response.status_code = 302
    response.raw = io.BytesIO()
    response.headers['Location'] = (
        '/reel/Ab_1-2/?igsh=private' if req.url.endswith('/First/') else '/accounts/login/'
    )
    return response
requests.Session.send = send
instagram_isolated_worker.main()
"""
    monkeypatch.setattr(
        worker, "worker_command", lambda: [worker.sys.executable, "-c", script]
    )
    monkeypatch.setattr(settings, "INSTAGRAM_ISOLATED_WORKERS_ENABLED", True)
    downloader = VideoDownloader()
    assert (
        await downloader._resolve_public_share("https://instagram.com/share/First/")
        == REEL
    )
    (hit,) = json.loads(
        downloader.last_provider_metrics.instagram_fast_endpoint_timings_json
    )
    assert (hit["name"], hit["status"], hit["http_status"]) == ("share", "hit", 302)
    downloader = VideoDownloader()
    with pytest.raises(DownloadError) as caught:
        await downloader._resolve_public_share("https://instagram.com/share/Second/")
    failure = classify_failure(caught.value, stage=FailureStage.ACQUISITION)
    assert failure.reason.value == "share_unresolved"
    assert "Second" not in str(caught.value)
    data = downloader.last_provider_metrics.instagram_fast_endpoint_timings_json
    (event,) = json.loads(data)
    assert event["http_status"] == 302 and event["status"] == "login_required"
    assert "private" not in data and "Second" not in data


@pytest.mark.asyncio
async def test_cobalt_uses_mobile_metadata_without_cookies_accounts_or_paid_calls(
    http, video_probe, monkeypatch, tmp_path
):
    monkeypatch.setattr(settings, "INSTAGRAM_ISOLATED_WORKERS_ENABLED", True)
    assert not race_available(REEL, object())
    monkeypatch.setattr(settings, "INSTAGRAM_ISOLATED_WORKERS_ENABLED", False)
    http.add({"media_id": "123_456"})
    http.add(
        {
            "items": [
                {
                    "caption": {"text": "✨ original caption"},
                    "video_versions": [
                        {
                            "url": "https://scontent.cdninstagram.com/low.mp4",
                            "width": 8,
                            "height": 8,
                        },
                        {"url": VIDEO, "width": 32, "height": 24},
                    ],
                }
            ]
        }
    )
    http.add(FAKE_MP4)
    downloader = VideoDownloader()
    info = await downloader._acquire_instagram_media(REEL + "?igsh=private", tmp_path)
    assert info.instagram_success_path == "cobalt"
    assert info.description == "✨ original caption"
    assert info.file_path.read_bytes() == FAKE_MP4
    assert info.media_items[0].width == 32
    assert len(http.seen) == 3
    assert parse_qs(urlsplit(http.seen[0].url).query) == {"url": [POST]}
    assert http.seen[1].url.endswith("/media/123_456/info/")
    assert http.seen[2].url == VIDEO
    assert all(
        not {"Authorization", "Cookie"}.intersection(r.headers) for r in http.seen
    )
    assert downloader.last_provider_metrics.instagram_account_attempts == 0


def test_worker_cobalt_embed_handles_escaping_unicode_and_order(
    http, photo, video_probe, tmp_path
):
    caption = 'Café "привет" 🎵\nnext'
    data = {
        "gql_data": {
            "xdt_shortcode_media": {
                "edge_media_to_caption": {"edges": [{"node": {"text": caption}}]},
                "edge_sidecar_to_children": {
                    "edges": [
                        {"node": {"display_url": PHOTO}},
                        {"node": {"is_video": True, "video_url": VIDEO}},
                    ]
                },
            }
        }
    }
    http.add({})
    embed = json.dumps(
        {"contextJSON": json.dumps(data, ensure_ascii=False)}, ensure_ascii=False
    )
    http.add(("<script>" + embed + "</script>").encode())
    http.add(photo)
    http.add(FAKE_MP4)
    info = worker.execute_payload(
        {"action": "cobalt", "url": POST, "output_dir": str(tmp_path)}
    )
    assert info.title == caption
    assert [i.media_type for i in info.media_items] == ["photo", "video"]
    assert info.media_items[0].file_path.read_bytes() == photo
    assert json.loads(info.instagram_fast_endpoint_timings_json)[-1]["name"] == "embed"


def test_graphql_recovery_does_not_return_a_video_cover(http, video_probe, tmp_path):
    http.add({"media_id": "123"})
    http.add(
        {
            "items": [
                {"media_type": 2, "image_versions2": {"candidates": [{"url": PHOTO}]}}
            ]
        }
    )
    http.add(b"<html></html>")
    http.add(b"<html></html>")
    http.add({"data": {"xdt_shortcode_media": {"video_url": VIDEO}}})
    http.add(FAKE_MP4)
    info = public.download_public_post("cobalt", REEL, tmp_path)
    assert info.primary_media_type == "video"
    assert http.seen[-2].url == "https://www.instagram.com/graphql/query"
    assert http.seen[-1].url == VIDEO


def test_incomplete_carousel_is_a_miss():
    extractor = InstagramFastExtractor(public_only=True)
    assert not extractor._parse_mobile_item(
        {"carousel_media": [{"video_versions": [{"url": VIDEO}]}, {}]}
    )[1]
    assert not extractor._parse_embed_or_graphql_data(
        {
            "shortcode_media": {
                "edge_sidecar_to_children": {
                    "edges": [
                        {"node": {"display_url": PHOTO}},
                        {"node": {"is_video": True, "display_url": PHOTO}},
                    ]
                },
            }
        }
    )[1]


@pytest.mark.parametrize("status", [401, 403, 429])
@pytest.mark.asyncio
async def test_cobalt_cooldown_falls_back_without_leaking_credentials_or_replaying_query(
    http, video_probe, tmp_path, status
):
    http.add(
        {"message": "Please wait a few minutes before you try again."},
        status,
        **{"Retry-After": "70"},
    )
    for _ in range(2):
        http.add([{"url": REEL, "description": "Caption", "video_url": VIDEO}])
        http.add(FAKE_MP4)
    downloader = VideoDownloader()
    for _ in range(2):
        result = await downloader._acquire_instagram_media(
            REEL + "?secret=private", tmp_path
        )
        assert result.title == "Caption"
        metrics = downloader.last_provider_metrics
        assert metrics.instagram_success_path == "brightdata"
        assert metrics.instagram_fast_status == "rate_limited"
        assert metrics.instagram_fallback_path == "brightdata"
        assert metrics.failure_class is None
    assert len(http.seen) == 5
    for request in http.seen[1::2]:
        assert request.url.startswith(API + "/scrape?")
        assert parse_qs(urlsplit(request.url).query)["dataset_id"] == [
            "gd_lyclm20il4r5helnj"
        ]
        assert request.headers["Authorization"] == "Bearer mock-api-key"
        assert json.loads(request.body) == {"input": [{"url": REEL}]}
    for request in http.seen[2::2]:
        assert request.url == VIDEO
        assert "Authorization" not in request.headers
        assert "Cookie" not in request.headers


def test_brightdata_snapshot_reuses_one_paid_submission(
    http, photo, video_probe, tmp_path, monkeypatch
):
    waits = []
    monkeypatch.setattr(
        brightdata, "time", SimpleNamespace(monotonic=lambda: 10, sleep=waits.append)
    )
    http.add({"snapshot_id": "sd_1234"}, 202, **{"Retry-After": "2"})
    http.add({"status": "running"})
    http.add({"status": "ready"})
    http.add(
        [
            {
                "description": "Album",
                "post_content": [
                    {"type": "Video", "index": 1, "url": VIDEO},
                    {"type": "Photo", "index": 0, "url": PHOTO},
                ],
            }
        ]
    )
    http.add(photo)
    http.add(FAKE_MP4)
    info = worker.execute_payload(
        {"action": "brightdata", "url": POST, "output_dir": str(tmp_path)}
    )
    assert waits == [2, 10]
    assert [request.method for request in http.seen].count("POST") == 1
    assert "gd_lk5ns7kz21pck8jpis" in http.seen[0].url
    assert http.seen[1].url == API + "/progress/sd_1234"
    assert http.seen[3].url == API + "/snapshot/sd_1234?format=json"
    assert [i.media_type for i in info.media_items] == ["photo", "video"]
    assert all(i.caption == "Album" for i in info.media_items)


def test_snapshot_deadline_does_not_resubmit_or_wait_past_timeout(http, monkeypatch):
    monkeypatch.setattr(settings, "BRIGHTDATA_TIMEOUT_SECONDS", 2)
    http.add({"snapshot_id": "sd_123"}, 202, **{"Retry-After": "60"})
    with pytest.raises(DownloadError, match="timed out"):
        brightdata.resolve_brightdata_post(POST)
    assert len(http.seen) == 1


def test_api_redirect_cannot_forward_brightdata_key(http):
    http.add({}, 307, Location="https://elsewhere.test/api")
    with pytest.raises(DownloadError, match="HTTP 307"):
        brightdata.resolve_brightdata_post(POST)
    assert len(http.seen) == 1


def test_worker_distinguishes_brightdata_api_quota_from_instagram():
    error = worker.decode_error(
        {"error_type": "BrightDataRateLimit", "retry_after_seconds": 62}
    )
    assert isinstance(error, InstagramPublicRateLimit)
    assert error.provider == "Bright Data"
    assert error.retry_after_seconds == 62


def test_ordinary_login_required_is_not_a_throttle(http, tmp_path, photo):
    http.add({"message": "login_required"}, 401)
    data = {"shortcode_media": {"display_url": PHOTO}}
    http.add(json.dumps({"contextJSON": data}).encode())
    http.add(photo)
    assert (
        public.download_public_post("cobalt", POST, tmp_path).primary_media_type
        == "photo"
    )


@pytest.mark.parametrize(
    "source",
    [
        "http://scontent.fbcdn.net/photo.jpg",
        "https://example.org/photo.jpg",
        "https://cdninstagram.com.evil.test/v",
        "https://127.0.0.1/private",
        "https://attacker@cdninstagram.com/x",
        "https://scontent.fbcdn.net:8080/a.jpg",
        "https://evil.test\\@scontent.fbcdn.net/a.jpg",
    ],
)
def test_untrusted_url_never_fetched(http, tmp_path, source):
    http.add([{"photos": [source]}])
    with pytest.raises(DownloadError):
        public.download_public_post("brightdata", POST, tmp_path)
    assert len(http.seen) == 1


@pytest.mark.parametrize(
    "response",
    [
        [{"error": "no access"}],
        [{"url": POST + "other/", "photos": [PHOTO]}],
        [{"photos": [PHOTO], "videos": [VIDEO]}],
        [{"post_content": [{"type": "Photo", "url": PHOTO}, {}]}],
        [],
        b"not JSON",
    ],
)
def test_invalid_records_fail_closed(response, http, tmp_path):
    http.add(response)
    with pytest.raises(DownloadError):
        public.download_public_post("brightdata", POST, tmp_path)
    assert len(http.seen) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "reason", "retryable"),
    [
        ("dead_page", FailureReason.MEDIA_UNAVAILABLE, False),
        ("unknown", FailureReason.PROVIDER_UNAVAILABLE, True),
    ],
)
async def test_reel_error_after_cobalt_throttle_is_classified_by_provider_code(
    http, tmp_path, code, reason, retryable
):
    http.add({"message": "Please wait a few minutes before you try again."}, 401)
    http.add([{"input": {"url": REEL}, "error_code": code, "error": "private text"}])
    downloader = VideoDownloader()
    with pytest.raises(DownloadError) as caught:
        await downloader.download_video(REEL, tmp_path)
    failure = classify_failure(caught.value, stage=FailureStage.ACQUISITION)
    assert failure.reason == reason
    assert failure.retryable is retryable
    assert downloader.last_provider_metrics.failure_class == reason.value
    assert downloader.last_provider_metrics.instagram_fallback_attempted
    assert len(http.seen) == 2
    assert "private text" not in str(caught.value)
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_isolated_dead_page_survives_worker_boundary(http, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "INSTAGRAM_PUBLIC_PROVIDER", "brightdata")
    monkeypatch.setattr(settings, "INSTAGRAM_ISOLATED_WORKERS_ENABLED", True)
    http.add([{"error_code": "dead_page", "error": "Post isn't available"}])

    async def run_worker(payload, **kwargs):
        try:
            return worker.execute_payload(payload)
        except DownloadError as exc:
            raise worker.decode_error(
                {"error_type": type(exc).__name__, "message": str(exc)}
            ) from None

    monkeypatch.setattr(worker, "run_isolated_instagram_operation", run_worker)
    downloader = VideoDownloader()
    with pytest.raises(DownloadError) as caught:
        await downloader.download_video(REEL, tmp_path)
    assert (
        classify_failure(caught.value, stage=FailureStage.ACQUISITION).reason
        == FailureReason.MEDIA_UNAVAILABLE
    )
    assert downloader.last_provider_metrics.failure_class == "media_unavailable"
    assert len(http.seen) == 1


@pytest.mark.asyncio
async def test_inline_dead_page_explains_unavailable_media_without_retry(
    http, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "INSTAGRAM_PUBLIC_PROVIDER", "brightdata")
    monkeypatch.setattr(settings, "INLINE_STORAGE_CHAT_ID", -100)
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")
    store = StateStore(tmp_path / "state.db")
    store.create_inline_session(
        session_token="missing",
        user_id=1001,
        original_url=REEL,
        normalized_url=REEL,
        provider="instagram",
        provider_label="Instagram",
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=15),
    )
    store.attach_inline_message("missing", inline_message_id="inline-msg")
    http.add(
        [{"input": {"url": REEL}, "error_code": "dead_page", "error": "private text"}]
    )
    edits = []

    async def edit_message_text(**kwargs):
        edits.append(kwargs)

    await TelegramBot(state_store=store)._deliver_inline_session(
        SimpleNamespace(bot=SimpleNamespace(edit_message_text=edit_message_text)),
        session_token="missing",
        one_time_payment_id=None,
    )
    session = store.get_inline_session("missing")
    assert session["failure_class"] == "media_unavailable"
    assert not session["failure_retryable"]
    assert edits[-1]["reply_markup"] is None
    assert "unavailable" in edits[-1]["text"].lower()
    assert "private text" not in edits[-1]["text"]
    assert len(http.seen) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["redirect", "html", "oversized", "timeout"])
async def test_failed_album_is_removed_and_secrets_not_logged(
    failure, http, photo, monkeypatch, tmp_path, caplog
):
    monkeypatch.setattr(settings, "INSTAGRAM_PUBLIC_PROVIDER", "brightdata")
    http.add([{"photos": [PHOTO, PHOTO]}])
    http.add(photo)
    if failure == "redirect":
        http.add(b"", 302, Location="https://example.test/redirect")
    if failure == "oversized":
        monkeypatch.setattr(settings, "IG_PUBLIC_MAX_SOURCE_BYTES", len(photo))
        http.add(photo + b"no")
    if failure == "html":
        http.add(b"<html>login</html>")
    if failure == "timeout":
        http.add(requests.Timeout("mock-api-key private"))
    with pytest.raises(DownloadError) as error:
        await VideoDownloader()._acquire_instagram_media(POST, tmp_path)
    assert not list(tmp_path.iterdir())
    assert len(http.seen) == 3
    assert "mock-api-key" not in caplog.text + str(error.value)
    assert "private" not in caplog.text + str(error.value)


@pytest.mark.asyncio
async def test_brightdata_cooldown_does_not_block_cobalt(
    http, photo, monkeypatch, tmp_path
):
    monkeypatch.setattr(settings, "INSTAGRAM_PUBLIC_PROVIDER", "brightdata")
    http.add({}, 429)
    for _ in range(2):
        with pytest.raises(InstagramPublicRateLimit):
            await VideoDownloader()._acquire_instagram_media(POST, tmp_path)
    assert len(http.seen) == 1
    monkeypatch.setattr(settings, "INSTAGRAM_PUBLIC_PROVIDER", "cobalt")
    http.add({"media_id": "123"})
    http.add({"items": [{"image_versions2": {"candidates": [{"url": PHOTO}]}}]})
    http.add(photo)
    info = await VideoDownloader().download_video(POST, tmp_path)
    assert info.primary_media_type == "photo"


@pytest.mark.asyncio
async def test_oversized_source_does_not_trigger_billable_fallback(
    http, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "IG_PUBLIC_MAX_SOURCE_BYTES", 100)
    http.add({"media_id": "123"})
    http.add({"items": [{"video_versions": [{"url": VIDEO}]}]})
    http.add(b"", **{"Content-Length": "101"})
    with pytest.raises(DownloadError, match="file is too large"):
        await VideoDownloader().download_video(REEL, tmp_path)
    assert len(http.seen) == 3
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_no_automatic_inline_resubmission(http, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "INSTAGRAM_PUBLIC_PROVIDER", "brightdata")
    monkeypatch.setattr(settings, "PROVIDER_TRANSIENT_RETRY_ATTEMPTS", 3)
    http.add(b"failed", 500)
    link = SimpleNamespace(provider="instagram", original_url=REEL)
    with pytest.raises(DownloadError):
        await TelegramBot._download_inline_video_with_retries(None, link, tmp_path)
    assert len(http.seen) == 1


@pytest.mark.asyncio
async def test_cancellation_removes_owned_files_without_starting_paid_fallback(
    http, monkeypatch, tmp_path
):
    async def cancel(payload, **kwargs):
        assert payload["action"] == "cobalt"
        assert "account" not in payload
        Path(payload["output_dir"], "partial").write_bytes(b"x")
        raise asyncio.CancelledError

    monkeypatch.setattr(settings, "INSTAGRAM_ISOLATED_WORKERS_ENABLED", True)
    monkeypatch.setattr(worker, "run_isolated_instagram_operation", cancel)
    existing = tmp_path / "keep"
    existing.touch()
    with pytest.raises(asyncio.CancelledError):
        await VideoDownloader().download_video(POST, tmp_path)
    assert list(tmp_path.iterdir()) == [existing]


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg required"
)
@pytest.mark.asyncio
async def test_brightdata_video_through_real_normalization(http, tmp_path, monkeypatch):
    source = tmp_path / "source.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=s=32x24:d=1",
            "-f",
            "lavfi",
            "-i",
            "sine=duration=1",
            "-c:v",
            "mpeg4",
            "-c:a",
            "aac",
            str(source),
        ],
        check=True,
    )
    monkeypatch.setattr(settings, "INSTAGRAM_PUBLIC_PROVIDER", "brightdata")
    http.add([{"description": "Reel", "video_url": VIDEO}])
    http.add(source.read_bytes())
    result = await VideoDownloader().download_video(REEL, tmp_path)
    assert result.title == "Reel"
    assert result.file_path.name.endswith(".ios.mp4")
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-xerror",
            "-i",
            str(result.file_path),
            "-map",
            "0:v",
            "-map",
            "0:a",
            "-f",
            "null",
            "-",
        ],
        check=True,
    )


@pytest.mark.asyncio
async def test_endpoint_throttle_then_local_cooldown_survive_fallback(
    http, photo, tmp_path, caplog
):
    caplog.set_level("INFO", logger=video_downloader.__name__)
    http.add({"message": "Please wait a few minutes. private"}, 401)
    for _ in range(2):
        http.add([{"photos": [PHOTO]}])
        http.add(photo)
    downloader = VideoDownloader()
    for expected in ("rate_limited", "cooldown"):
        info = await downloader._acquire_instagram_media(POST, tmp_path)
        assert info.instagram_success_path == "brightdata"
        metrics = downloader.last_provider_metrics
        events = json.loads(metrics.instagram_fast_endpoint_timings_json)
        assert len(events) == 1
        event = events[0]
        assert event["status"] == expected
        assert 0 < event["retry_after_seconds"] <= 300
        if expected == "rate_limited":
            assert event["name"] == "media_id"
            assert event["http_status"] == 401
        else:
            assert event["name"] == "cobalt"
            assert "http_status" not in event and event["duration_ms"] == 0
        assert expected in caplog.text
    assert len(http.seen) == 5
    assert "private" not in caplog.text and POST not in caplog.text


@pytest.mark.asyncio
async def test_worker_retains_login_and_graphql_throttle(tmp_path, monkeypatch, caplog):
    script = """
import io, requests
from src.instagram_video_bot.services import instagram_isolated_worker as worker
responses=iter([(403, b'{"message":"login_required"}'),(200,b'empty'),(200,b'html'),
                (429,b'private')])
def send(self, req, **kwargs):
    status, body=next(responses)
    r=requests.Response()
    r.status_code=status
    r.url=req.url
    r.raw=io.BytesIO(body)
    r.headers['Retry-After']='91'
    return r
requests.Session.send=send
worker.main()
"""
    monkeypatch.setattr(
        worker, "worker_command", lambda: [worker.sys.executable, "-c", script]
    )
    monkeypatch.setattr(settings, "INSTAGRAM_ISOLATED_WORKERS_ENABLED", True)
    monkeypatch.setattr(settings, "INSTAGRAM_PUBLIC_PROVIDER", "cobalt")
    caplog.set_level("INFO", logger=video_downloader.__name__)
    downloader = VideoDownloader()
    with pytest.raises(InstagramPublicRateLimit) as caught:
        await downloader._acquire_instagram_media(POST, tmp_path)
    assert caught.value.retry_after_seconds == 91
    events = json.loads(
        downloader.last_provider_metrics.instagram_fast_endpoint_timings_json
    )
    assert [(e["name"], e["status"], e["http_status"]) for e in events] == [
        ("media_id", "login_required", 403),
        ("embed", "miss", 200),
        ("post", "miss", 200),
        ("graphql", "rate_limited", 429),
    ]
    assert events[-1]["retry_after_seconds"] == 91
    assert "login_required" in caplog.text and "graphql" in caplog.text
    assert "private" not in str(events) + caplog.text and POST not in caplog.text


@pytest.mark.asyncio
async def test_cdn_throttle_preserves_metadata_steps(http, tmp_path):
    http.add({"media_id": "123"})
    http.add({"items": [{"video_versions": [{"url": VIDEO}]}]})
    http.add(b"", 429)
    http.add([{"video_url": VIDEO}])
    http.add(b"", 429)
    downloader = VideoDownloader()
    with pytest.raises(InstagramPublicRateLimit):
        await downloader._acquire_instagram_media(REEL, tmp_path)
    data = downloader.last_provider_metrics.instagram_fast_endpoint_timings_json
    stages = json.loads(data)
    assert [e["name"] for e in stages] == ["media_id", "mobile_info", "cdn", "cdn"]
    assert [e["duration_ms"] for e in stages[-2:]] == [127, 127]
    assert "private" not in data


def page_html(*items):
    # A page can embed many query results, including unrelated recommendations.
    blocks = []
    for item in items:
        media = {"xig_polaris_media": {"if_not_gated_logged_out": item}}
        blob = {"require": [["item", [], [{"__bbox": {"result": {"data": media}}}]]]}
        blocks.append(
            '<script type="application/json" data-sjs>' + json.dumps(blob) + "</script>"
        )
    return "".join(blocks).encode()


def page_item(**fields):
    return {
        "code": "Ab_1-2",
        "media_type": 1,
        "image_versions2": {"candidates": [{"url": PHOTO}]},
        **fields,
    }


@pytest.mark.asyncio
async def test_page_first_resolves_matching_media_in_order_without_billing(
    monkeypatch, http, tmp_path, photo, video_probe
):
    monkeypatch.setattr(settings, "IG_PUBLIC_PAGE_FIRST", True)
    item = page_item(
        media_type=8,
        caption={"text": "Album ☀"},
        carousel_media_count=2,
        carousel_media=[
            page_item(media_type=2, video_versions=[{"url": VIDEO}]),
            page_item(),
        ],
    )
    http.add(page_html(page_item(code="Other"), item))
    http.add(FAKE_MP4)
    http.add(photo)
    dl = VideoDownloader()
    result = await dl._acquire_instagram_media(POST + "?igsh=private", tmp_path)
    assert result.description == "Album ☀"
    assert [m.media_type for m in result.media_items] == ["video", "photo"]
    assert [r.url for r in http.seen] == [POST, VIDEO, PHOTO]
    assert all(
        not {"Cookie", "Authorization"}.intersection(r.headers) for r in http.seen
    )
    assert result.instagram_success_path == "cobalt"
    assert not dl.last_provider_metrics.instagram_fallback_attempted
    (step,) = json.loads(dl.last_provider_metrics.instagram_fast_endpoint_timings_json)
    assert (step["name"], step["status"], step["http_status"]) == ("page", "hit", 200)


@pytest.mark.parametrize(
    "item",
    [
        None,
        page_item(code="wrong"),
        page_item(media_type=2),
        page_item(media_type=8, carousel_media_count=3, carousel_media=[page_item()]),
        page_item(media_type=8, carousel_media=[]),
        page_item(media_type=8, carousel_media=[page_item(), page_item(media_type=2)]),
        page_item(
            media_type=2, video_versions=[{"url": "https://evil.example/video.mp4"}]
        ),
        page_item(media_type=2, video_versions=[{"width": "oversized", "url": VIDEO}]),
        page_item(media_type=3),
        page_item(media_type=1),
    ],
)
@pytest.mark.asyncio
async def test_page_miss_preserves_mobile_lookup(
    monkeypatch, http, video_probe, tmp_path, item
):
    monkeypatch.setattr(settings, "IG_PUBLIC_PAGE_FIRST", True)
    http.add(page_html(item))
    http.add({"media_id": "123"})
    http.add({"items": [{"video_versions": [{"url": VIDEO}]}]})
    http.add(FAKE_MP4)
    dl = VideoDownloader()
    result = await dl._acquire_instagram_media(REEL, tmp_path)
    assert result.instagram_success_path == "cobalt"
    assert result.primary_media_type == "video"
    assert http.seen[0].url == POST
    assert http.seen[1].url.startswith("https://i.instagram.com/api/v1/oembed/")
    assert http.seen[3].url == VIDEO
    assert len(http.seen) == 4


@pytest.mark.asyncio
async def test_page_login_redirect_recorded_and_not_followed(
    monkeypatch, http, photo, tmp_path
):
    monkeypatch.setattr(settings, "IG_PUBLIC_PAGE_FIRST", True)
    http.add(b"", 302, Location="https://www.instagram.com/accounts/login/?next=secret")
    http.add({"message": "Please wait a few minutes."}, 401)
    http.add([{"photos": [PHOTO]}])
    http.add(photo)
    dl = VideoDownloader()
    await dl._acquire_instagram_media(POST, tmp_path)
    data = dl.last_provider_metrics.instagram_fast_endpoint_timings_json
    assert [e["status"] for e in json.loads(data)] == ["login_required", "rate_limited"]
    assert "secret" not in data
    assert len(http.seen) == 4


@pytest.mark.asyncio
async def test_page_throttle_stops_all_public_requests_before_fallback(
    monkeypatch, http, photo, tmp_path
):
    monkeypatch.setattr(settings, "IG_PUBLIC_PAGE_FIRST", True)
    http.add({"message": "Please wait."}, 403, **{"Retry-After": "44"})
    http.add([{"photos": [PHOTO]}])
    http.add(photo)
    dl = VideoDownloader()
    await dl._acquire_instagram_media(POST, tmp_path)
    assert http.seen[0].url == POST and http.seen[1].url.startswith(API)
    (event,) = json.loads(dl.last_provider_metrics.instagram_fast_endpoint_timings_json)
    assert (event["name"], event["status"], event["retry_after_seconds"]) == (
        "page",
        "rate_limited",
        44,
    )


@pytest.mark.asyncio
async def test_brightdata_only_never_visits_page(monkeypatch, http, photo, tmp_path):
    monkeypatch.setattr(settings, "IG_PUBLIC_PAGE_FIRST", True)
    monkeypatch.setattr(settings, "INSTAGRAM_PUBLIC_PROVIDER", "brightdata")
    http.add([{"photos": [PHOTO]}])
    http.add(photo)
    await VideoDownloader()._acquire_instagram_media(POST, tmp_path)
    assert http.seen[0].url.startswith(API) and len(http.seen) == 2


@pytest.mark.asyncio
async def test_share_throttle_and_skip_keep_their_origin(http, tmp_path):
    http.add({}, 429)
    for expected in ("rate_limited", "cooldown"):
        dl = VideoDownloader()
        with pytest.raises(InstagramPublicRateLimit):
            await dl._acquire_instagram_media(
                "https://www.instagram.com/share/Private/", tmp_path
            )
        (timing,) = json.loads(
            dl.last_provider_metrics.instagram_fast_endpoint_timings_json
        )
        assert (timing["name"], timing["status"]) == ("share", expected)
        assert timing["duration_ms"] == (127 if expected == "rate_limited" else 0)
        assert timing.get("http_status") == (
            429 if expected == "rate_limited" else None
        )


@pytest.mark.asyncio
async def test_public_page_limits_error_body_and_does_not_reuse_private_media(
    monkeypatch, http, photo, tmp_path
):
    from src.instagram_video_bot.services import instagram_fast_extractor as fast

    monkeypatch.setattr(settings, "IG_PUBLIC_PAGE_FIRST", True)
    monkeypatch.setattr(fast, "MAX_PAGE_BYTES", 512)
    for body, status, reason in [
        (
            b'{"message":"login_required","padding":"' + b"a" * 513 + b'"}',
            401,
            "too_large",
        ),
        (b"x" * 513, 200, "too_large"),
        (b"<html>Denied</html>", 403, "access_denied"),
        (b"", 401, "access_denied"),
        (page_html(page_item(user={"is_private": True})), 200, "miss"),
        (page_html(page_item(carousel_media_count=3)), 200, "miss"),
    ]:
        http.add(body, status)
        http.add({"media_id": "234"})
        http.add({"items": [page_item()]})
        http.add(photo)
        dl = VideoDownloader()
        result = await dl._acquire_instagram_media(POST, tmp_path)
        first, *_ = json.loads(result.instagram_fast_endpoint_timings_json)
        assert first["status"] == reason


@pytest.mark.asyncio
async def test_public_page_worker_uses_own_environment_without_secrets(
    monkeypatch, tmp_path, photo
):
    monkeypatch.setattr(settings, "INSTAGRAM_ISOLATED_WORKERS_ENABLED", True)
    monkeypatch.setattr(settings, "INSTAGRAM_PUBLIC_PROVIDER", "cobalt")
    monkeypatch.setenv("IG_PUBLIC_PAGE_FIRST", "true")
    script = f"""
import io,requests
from src.instagram_video_bot.services import instagram_isolated_worker as worker
def send(self,request,**kwargs):
    assert not self.trust_env and not kwargs['allow_redirects']
    assert not {{'Authorization','Cookie'}}.intersection(request.headers)
    r=requests.Response()
    r.url=request.url
    r.status_code=200
    r.raw=io.BytesIO({{{POST!r}:{page_html(page_item())!r},{PHOTO!r}:{photo!r}}}[r.url])
    return r
requests.Session.send=send
worker.main()
"""
    monkeypatch.setattr(
        worker, "worker_command", lambda: [worker.sys.executable, "-c", script]
    )
    dl = VideoDownloader()
    result = await dl._acquire_instagram_media(POST, tmp_path)
    assert result.file_path.read_bytes() == photo
    (step,) = json.loads(dl.last_provider_metrics.instagram_fast_endpoint_timings_json)
    assert (step["name"], step["status"]) == ("page", "hit")


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [None, True, 1.0])
async def test_page_requires_explicit_integer_album_count(
    count, monkeypatch, http, tmp_path, photo
):
    monkeypatch.setattr(settings, "IG_PUBLIC_PAGE_FIRST", True)
    item = page_item(media_type=8, carousel_media=[page_item()])
    if count is not None:
        item["carousel_media_count"] = count
    http.add(page_html(item))
    http.add({"media_id": "123"})
    http.add({"items": [page_item()]})
    http.add(photo)
    result = await VideoDownloader()._acquire_instagram_media(POST, tmp_path)
    stages = json.loads(result.instagram_fast_endpoint_timings_json)
    assert stages[0]["status"] == "miss" and stages[-1]["name"] == "mobile_info"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["brightdata", "cobalt_brightdata"])
async def test_paid_throttle_and_local_skip_preserve_prior_steps(
    mode, http, monkeypatch, tmp_path, caplog
):
    monkeypatch.setattr(settings, "INSTAGRAM_PUBLIC_PROVIDER", mode)
    caplog.set_level("INFO", logger=video_downloader.__name__)
    if mode == "cobalt_brightdata":
        http.add({}, 429)
    http.add({"private": "hidden"}, 429, **{"Retry-After": "120"})
    for status in ("rate_limited", "cooldown"):
        dl = VideoDownloader()
        with pytest.raises(InstagramPublicRateLimit) as exc:
            await dl._acquire_instagram_media(POST, tmp_path)
        events = json.loads(
            dl.last_provider_metrics.instagram_fast_endpoint_timings_json
        )
        assert len(events) == (2 if mode == "cobalt_brightdata" else 1)
        assert events[-1]["name"] == "brightdata"
        assert events[-1]["status"] == status
        if status == "rate_limited":
            assert events[-1]["http_status"] == 429 and events[-1]["duration_ms"] == 127
            assert events[-1]["retry_after_seconds"] == 120
        else:
            assert events[-1]["duration_ms"] == 0 and "http_status" not in events[-1]
        assert exc.value.endpoint_timings[-1] == events[-1]
    assert '"name": "brightdata"' in caplog.text and "hidden" not in caplog.text


@pytest.mark.parametrize(
    "status,location,outcome",
    [
        (302, "https://invalid.example/p/Other/", "unresolved"),
        (302, "/accounts/login/?private=1", "login_required"),
        (200, "", "unresolved"),
        (403, "", "access_denied"),
        (503, "", "http_error"),
    ],
)
@pytest.mark.asyncio
async def test_share_error_observation(
    http, tmp_path, caplog, status, location, outcome
):
    caplog.set_level("INFO", logger=video_downloader.__name__)
    http.add(b"", status, Location=location)
    dl = VideoDownloader()
    with pytest.raises(DownloadError):
        await dl._acquire_instagram_media(
            "https://instagram.com/share/Private/", tmp_path
        )
    data = dl.last_provider_metrics.instagram_fast_endpoint_timings_json
    (event,) = json.loads(data)
    assert event == {
        "name": "share",
        "status": outcome,
        "duration_ms": 127,
        "http_status": status,
    }
    assert outcome in caplog.text
    assert "private" not in (data + caplog.text).lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["cobalt", "cobalt_brightdata", "brightdata"])
async def test_redirect_timing_survives_provider_steps(
    mode, http, photo, monkeypatch, tmp_path, caplog
):
    monkeypatch.setattr(settings, "INSTAGRAM_PUBLIC_PROVIDER", mode)
    caplog.set_level("INFO", logger=video_downloader.__name__)
    http.add(b"", 302, Location=POST + "?private")
    if mode == "cobalt":
        http.add({"media_id": "123"})
        http.add({"items": [page_item()]})
    elif mode == "cobalt_brightdata":
        http.add({}, 429)
        http.add([{"photos": [PHOTO]}])
    else:
        http.add([{"photos": [PHOTO]}])
    http.add(photo)
    dl = VideoDownloader()
    await dl._acquire_instagram_media("https://instagram.com/share/Private/", tmp_path)
    data = dl.last_provider_metrics.instagram_fast_endpoint_timings_json
    share, *events = json.loads(data)
    assert share == {
        "name": "share",
        "status": "hit",
        "duration_ms": 127,
        "http_status": 302,
    }
    assert [event["name"] for event in events] == {
        "cobalt": ["media_id", "mobile_info"],
        "cobalt_brightdata": ["media_id"],
        "brightdata": [],
    }[mode]
    assert caplog.text.count('"name": "share"') == 1
    assert "private" not in (data + caplog.text).lower()
