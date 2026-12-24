"""Instagram video downloading service using instagrapi."""
import asyncio
import json
import logging
import random
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import CancelledError as FutureCancelledError
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, nullcontext
from functools import partial
from pathlib import Path
from time import perf_counter
from typing import AsyncIterator, Optional, TypeVar
from urllib.parse import urlparse

from ..config.settings import settings
from ..utils.account_manager import get_account_manager
from . import instagram_isolated_worker
from .execution_limits import get_global_execution_semaphore, instagram_acquisition_gate
from .download_models import (
    AuthenticationError,
    DownloadError,
    InstagramMediaUnavailable,
    MediaItem,
    ProviderExecutionMetrics,
    VideoDownloadError,
    VideoInfo,
)
from .instagram_client import InstagramAuthError, InstagramClient, translate_session_errors
from .instagram_auth_pool import load_configured_instagram_auth_pool
from .instagram_fast_extractor import InstagramFastExtractor, InstagramFastExtractorError
from .instagram_provider_runtime import InstagramProviderRuntime
from .instagram_public import (
    download_public_post,
    public_post_url,
    public_share_url,
    resolve_public_share,
)
from .instagram_rate_limit import InstagramPublicRateLimit, public_instagram_request
from .job_states import FailureStage, classify_failure
from .media_normalizer import normalize_instagram_media
from .provider_adapters import (
    InstagramProviderAdapter,
    TwitterProviderAdapter,
    YouTubeShortsProviderAdapter,
)
from .twitter_downloader import TwitterDownloader
from .youtube_downloader import YouTubeShortsDownloader

logger = logging.getLogger(__name__)
T = TypeVar("T")


class InstagramProviderTimeoutError(DownloadError):
    """Raised when a blocking Instagram provider operation exceeds its budget."""


def is_transient_download_error(error: Exception) -> bool:
    text = str(error).lower()
    return any(
        token in text
        for token in (
            "timeout",
            "timed out",
            "temporary",
            "temporarily",
            "connection",
            "network",
        )
    )


class _SavedSessionInstagramClient(InstagramClient):
    """Use existing credentials without refreshing or creating a login session."""

    def login(self) -> bool:
        if not self._load_session_into_client():
            raise DownloadError("saved_session_unavailable")
        return self._is_session_valid()

    def _is_session_valid(self) -> bool:
        # The legacy validator collapses transport failures into False. Preserve
        # them here so only an explicit remote rejection can quarantine a lease.
        with translate_session_errors():
            self.client.get_timeline_feed()
        return True

    def _relogin(self) -> bool:
        return False

    def _perform_login(self) -> bool:
        return False


class VideoDownloader:
    """Service for downloading Instagram videos using instagrapi."""

    _fast_circuit_loop = None
    _fast_auth_pool = None
    _fast_failures = 0
    _fast_retry_at = 0.0
    _fast_probe_running = False
    _throttle_lock = threading.Lock()
    _last_instagram_download_by_key: dict[str, float] = {}
    _shared_instagram_runtime = InstagramProviderRuntime()
    _instagram_provider_semaphore: asyncio.Semaphore | None = None
    _instagram_provider_semaphore_limit: int | None = None
    _instagram_provider_semaphore_loop: asyncio.AbstractEventLoop | None = None

    def __init__(
        self,
        instagram_runtime: InstagramProviderRuntime | None = None,
    ):
        """Initialize the video downloader."""
        self.instagram_runtime = instagram_runtime or self._shared_instagram_runtime
        self.min_delay_between_downloads = 10
        self.random_delay_range = (1.0, 3.0)
        self.fast_min_delay_between_downloads = max(
            0.0, float(settings.IG_FAST_MIN_DELAY_BETWEEN_DOWNLOADS)
        )
        self.fast_random_delay_range = (
            max(0.0, float(settings.IG_FAST_RANDOM_DELAY_MIN_SECONDS)),
            max(0.0, float(settings.IG_FAST_RANDOM_DELAY_MAX_SECONDS)),
        )
        fast_extractor = InstagramFastExtractor(
            timeout_connect=settings.IG_FAST_TIMEOUT_CONNECT,
            timeout_read=settings.IG_FAST_TIMEOUT_READ,
            metadata_timeout=(
                settings.IG_FAST_METADATA_TIMEOUT_CONNECT_SECONDS,
                settings.IG_FAST_METADATA_TIMEOUT_READ_SECONDS,
            ),
            total_budget_seconds=settings.IG_FAST_TOTAL_BUDGET_SECONDS,
        )
        self.instagram_adapter = InstagramProviderAdapter(fast_extractor)
        self.twitter_adapter = TwitterProviderAdapter(
            TwitterDownloader(proxy=settings.get_single_proxy())
        )
        self.youtube_adapter = YouTubeShortsProviderAdapter(
            YouTubeShortsDownloader()
        )
        self.last_account_health_event = None
        self.last_provider_metrics = ProviderExecutionMetrics(provider="unknown")

    @property
    def fast_extractor(self):
        """Compatibility accessor for tests and callers."""
        return self.instagram_adapter.fast_extractor

    @fast_extractor.setter
    def fast_extractor(self, value):
        self.instagram_adapter.fast_extractor = value

    @property
    def twitter_downloader(self):
        """Compatibility accessor for tests and callers."""
        return self.twitter_adapter.downloader

    @twitter_downloader.setter
    def twitter_downloader(self, value):
        self.twitter_adapter.downloader = value

    @property
    def youtube_downloader(self):
        """Compatibility accessor for tests and callers."""
        return self.youtube_adapter.downloader

    @youtube_downloader.setter
    def youtube_downloader(self, value):
        self.youtube_adapter.downloader = value

    @staticmethod
    def _redact_proxy(proxy: str) -> str:
        """Return proxy value with credentials removed for logging."""
        if "@" not in proxy:
            return proxy
        if "://" in proxy:
            scheme, remainder = proxy.split("://", 1)
            if "@" in remainder:
                _, host_part = remainder.split("@", 1)
                return f"{scheme}://***@{host_part}"
        _, host_part = proxy.split("@", 1)
        return f"***@{host_part}"

    def _build_single_account_client(self):
        """Compatibility wrapper for single-account client creation."""
        client = InstagramClient(
            username=settings.IG_USERNAME,
            password=settings.IG_PASSWORD,
            totp_secret=settings.TOTP_SECRET,
        )
        if not client.login():
            raise AuthenticationError("Failed to login to Instagram")
        return client

    def _build_leased_client(self, account, *, saved_session_only: bool = False):
        """Compatibility wrapper for leased-account client creation."""
        client_type = _SavedSessionInstagramClient if saved_session_only else InstagramClient
        client = client_type(
            username=account.username,
            password="" if saved_session_only else account.password,
            session_file=account.session_file,
            proxy=account.proxy,
            totp_secret=None if saved_session_only else account.totp_secret,
        )
        if not client.login():
            raise AuthenticationError("Failed to login to Instagram")
        return client

    def _record_instagram_account_attempt(self) -> None:
        """Record an Instagram account attempt and derived retry count."""
        self.last_provider_metrics.instagram_account_attempts += 1
        account_retries = max(0, self.last_provider_metrics.instagram_account_attempts - 1)
        self.last_provider_metrics.instagram_account_retries = account_retries
        self.last_provider_metrics.retry_count = account_retries

    async def download_video(self, url: str, output_dir: Path) -> VideoInfo:
        """Download media from supported providers."""
        if self._is_twitter_url(url):
            self.last_provider_metrics = ProviderExecutionMetrics(provider="twitter")
            return await self._download_twitter_media(url, output_dir)
        if self._is_twitter_domain_url(url):
            self.last_provider_metrics = ProviderExecutionMetrics(
                provider="twitter",
                failure_class="unsupported_url",
            )
            raise DownloadError("Unsupported Twitter/X URL")
        if self._is_youtube_shorts_url(url):
            self.last_provider_metrics = ProviderExecutionMetrics(provider="youtube")
            return await self._download_youtube_media(url, output_dir)
        if self._is_youtube_domain_url(url):
            self.last_provider_metrics = ProviderExecutionMetrics(
                provider="youtube",
                failure_class="unsupported_url",
            )
            raise DownloadError("Unsupported YouTube URL")

        self.last_provider_metrics = ProviderExecutionMetrics(provider="instagram")
        return await self._download_instagram_media(url, output_dir)

    async def _download_instagram_media(self, url: str, output_dir: Path) -> VideoInfo:
        """Bound acquisition separately from local media preparation."""
        try:
            async with asyncio.timeout(
                max(0.1, settings.INSTAGRAM_ACQUISITION_TIMEOUT_SECONDS)
            ):
                async with instagram_acquisition_gate():
                    result = await self._acquire_instagram_media(url, output_dir)
        except TimeoutError as error:
            self.last_provider_metrics.failure_class = "provider_timeout"
            raise InstagramProviderTimeoutError(
                "Instagram acquisition deadline exceeded"
            ) from error
        return await self._normalize_instagram_result(result)

    async def _acquire_instagram_media(self, url: str, output_dir: Path) -> VideoInfo:
        """Download Instagram media with fast-path and leased fallback."""
        self.last_provider_metrics = ProviderExecutionMetrics(provider="instagram")
        if settings.INSTAGRAM_PUBLIC_PROVIDER != "legacy":
            canonical = public_post_url(url)
            if not canonical and (share := public_share_url(url)):
                canonical = await self._resolve_public_share(share)
            if canonical:
                return await self._acquire_public_post(canonical, output_dir)
        lease_key = "instagram-fast"

        fast_error: Optional[Exception] = None
        is_story_url = self.instagram_adapter.is_story_url(url)
        auth_first = (
            settings.INSTAGRAM_AUTH_FIRST_ENABLED
            and settings.INSTAGRAM_ISOLATED_WORKERS_ENABLED
            and not is_story_url
            and get_account_manager() is not None
        )
        if auth_first:
            priority_result = await self._try_saved_session_first(url, output_dir)
            if priority_result is not None:
                return priority_result
        if is_story_url:
            self.last_provider_metrics.instagram_fast_status = "skipped"
        fast_allowed = settings.IG_FAST_METHOD_ENABLED and not is_story_url
        if fast_allowed and not self._allow_fast_attempt():
            self.last_provider_metrics.instagram_fast_status = "circuit_open"
            fast_allowed = False
        if fast_allowed:
            fast_started_at = perf_counter()
            try:
                await self._apply_instagram_throttle(
                    lease_key,
                    min_delay=self.fast_min_delay_between_downloads,
                    random_delay_range=self.fast_random_delay_range,
                )
                async with self._instagram_provider_slot():
                    fast_result = await self._run_instagram_operation(
                        lambda: self.instagram_adapter.download_with_fast_method(url, output_dir),
                        action="fast", url=url, output_dir=output_dir,
                    )
                self._record_fast_outcome(True)
                self.last_provider_metrics.failure_class = None
                self.last_provider_metrics.instagram_fast_status = "succeeded"
                self.last_provider_metrics.instagram_fast_duration_ms = int(
                    (perf_counter() - fast_started_at) * 1000
                )
                self.last_provider_metrics.instagram_fast_budget_exhausted = bool(
                    getattr(fast_result, "instagram_fast_budget_exhausted", False)
                )
                self.last_provider_metrics.instagram_fast_endpoint_timings_json = getattr(
                    fast_result, "instagram_fast_endpoint_timings_json", None
                )
                self.last_provider_metrics.instagram_success_path = (
                    getattr(fast_result, "instagram_success_path", None) or "fast"
                )
                return fast_result
            except asyncio.CancelledError:
                type(self)._fast_probe_running = False
                raise
            except InstagramPublicRateLimit as error:
                type(self)._fast_probe_running = False
                self.last_provider_metrics.instagram_fast_status = "rate_limited"
                fast_error = error
            except Exception as error:
                self._record_fast_outcome(False)
                fast_error = error
                self.last_provider_metrics.instagram_fast_status = "failed"
                self.last_provider_metrics.instagram_fast_duration_ms = int(
                    (perf_counter() - fast_started_at) * 1000
                )
                self.last_provider_metrics.instagram_fast_budget_exhausted = bool(
                    getattr(error, "budget_exhausted", False)
                )
                self.last_provider_metrics.instagram_fast_endpoint_timings_json = json.dumps(
                    getattr(error, "endpoint_timings", [])
                )
                self.last_provider_metrics.failure_class = "fast_path_failed"
                logger.warning(
                    "Fast extractor failed, falling back to legacy method",
                    extra={
                        "failure_class": "fast_path_failed",
                        "error_class": error.__class__.__name__,
                    },
                )

        if isinstance(fast_error, InstagramPublicRateLimit) and auth_first:
            raise fast_error
        if getattr(self, "race_public_owned", None) is not None and self.race_public_owned.is_set():
            raise DownloadError("race_public_owned")
        if getattr(self, "race_public_owned", None) is not None:
            self.race_public_owned.set()
        self.last_provider_metrics.instagram_fallback_attempted = True
        if not is_story_url and not isinstance(fast_error, InstagramPublicRateLimit):
            try:
                async with self._instagram_provider_slot():
                    public_result = await self._run_instagram_operation(
                        lambda: self.instagram_adapter.download_with_public_ytdlp(
                            url, output_dir
                        ),
                        action="public",
                        url=url,
                        output_dir=output_dir,
                    )
                if public_result:
                    self.last_provider_metrics.failure_class = None
                    fallback_path = getattr(
                        public_result, "instagram_fallback_path", "yt_dlp_public"
                    )
                    self.last_provider_metrics.instagram_success_path = "yt_dlp_public"
                    self.last_provider_metrics.instagram_fallback_path = fallback_path
                    self.last_provider_metrics.instagram_metadata_reused = bool(
                        getattr(public_result, "instagram_metadata_reused", False)
                    )
                    return public_result
            except InstagramPublicRateLimit as error:
                if auth_first:
                    raise
                fast_error = error
            except Exception as error:
                logger.info(
                    "Public yt-dlp recovery failed; falling back to account path",
                    extra={"error_class": error.__class__.__name__},
                )

        if auth_first:
            self._raise_final_download_error(None, fast_error)
        manager = get_account_manager()
        if isinstance(fast_error, InstagramPublicRateLimit) and not manager and not settings.IG_USERNAME:
            raise fast_error
        if manager:
            result = await self._download_with_account_leases(url, output_dir, fast_error)
        else:
            result = await self._download_with_single_account(url, output_dir, fast_error)
        return result

    async def _resolve_public_share(self, share: str) -> str:
        """Resolve the short URL before choosing a provider or leasing an account."""
        await self._apply_instagram_throttle(
            "instagram-share",
            min_delay=self.fast_min_delay_between_downloads,
            random_delay_range=self.fast_random_delay_range,
        )
        try:
            async with self._instagram_provider_slot():
                with public_instagram_request(share_redirect=True):
                    if settings.INSTAGRAM_ISOLATED_WORKERS_ENABLED:
                        return await instagram_isolated_worker.resolve_share_isolated(
                            share
                        )
                    return await self._run_instagram_sync(
                        partial(resolve_public_share, share)
                    )
        except DownloadError as error:
            if isinstance(error, InstagramPublicRateLimit):
                timings = json.dumps(error.endpoint_timings)
                self.last_provider_metrics.instagram_fast_endpoint_timings_json = timings
                logger.info("Instagram public endpoints %s", timings)
            failure = classify_failure(error, stage=FailureStage.ACQUISITION)
            self.last_provider_metrics.failure_class = failure.reason.value
            raise

    async def _acquire_public_post(self, url: str, output_dir: Path) -> VideoInfo:
        """Try the configured account-free providers in order, once each."""
        mode = settings.INSTAGRAM_PUBLIC_PROVIDER
        providers = ("cobalt", "brightdata") if mode == "cobalt_brightdata" else (mode,)
        metrics = self.last_provider_metrics
        output_dir.mkdir(parents=True, exist_ok=True)
        for index, provider in enumerate(providers):
            if provider == "cobalt":
                await self._apply_instagram_throttle(
                    "instagram-fast",
                    min_delay=self.fast_min_delay_between_downloads,
                    random_delay_range=self.fast_random_delay_range,
                )
            metrics.instagram_fallback_attempted = bool(index)
            started = perf_counter()
            attempt_dir = Path(tempfile.mkdtemp(prefix=f"{provider}-", dir=output_dir))
            succeeded = False
            try:
                async with self._instagram_provider_slot():
                    result = await self._run_instagram_operation(
                        partial(download_public_post, provider, url, attempt_dir),
                        action=provider,
                        url=url,
                        output_dir=attempt_dir,
                    )
                if not result or not result.media_items:
                    raise DownloadError("Instagram media unavailable")
                metrics.instagram_success_path = provider
                metrics.failure_class = None
                if index:
                    metrics.instagram_fallback_path = provider
                    result.instagram_fallback_path = provider
                if provider == "cobalt":
                    metrics.instagram_fast_status = "succeeded"
                    metrics.instagram_fast_endpoint_timings_json = (
                        result.instagram_fast_endpoint_timings_json
                    )
                succeeded = True
                return result
            except (DownloadError, InstagramFastExtractorError) as error:
                if provider == "cobalt":
                    metrics.instagram_fast_status = (
                        "rate_limited"
                        if isinstance(error, InstagramPublicRateLimit)
                        else "failed"
                    )
                    metrics.instagram_fast_budget_exhausted = getattr(
                        error, "budget_exhausted", False
                    )
                    metrics.instagram_fast_endpoint_timings_json = json.dumps(
                        getattr(error, "endpoint_timings", [])
                    )
                elif isinstance(error, InstagramPublicRateLimit):
                    # A paid API or CDN throttle must not replace the original
                    # Cobalt observations. Log just the additional events here.
                    previous = json.loads(metrics.instagram_fast_endpoint_timings_json or "[]")
                    metrics.instagram_fast_endpoint_timings_json = json.dumps(
                        previous + error.endpoint_timings
                    )
                    logger.info("Instagram public endpoints %s", json.dumps(error.endpoint_timings))
                logger.warning(
                    "Instagram %s attempt failed (%s)", provider, type(error).__name__
                )
                if isinstance(error, InstagramMediaUnavailable):
                    metrics.failure_class = "media_unavailable"
                    raise
                # A second metadata lookup cannot change our local upload ceiling.
                if "file is too large" in str(error):
                    metrics.failure_class = "file_too_large"
                    raise DownloadError("Media file is too large") from None
                if index + 1 == len(providers):
                    if isinstance(error, InstagramPublicRateLimit):
                        metrics.failure_class = "provider_rate_limited"
                        raise
                    if isinstance(
                        error, InstagramProviderTimeoutError
                    ) or "timed out" in str(error):
                        metrics.failure_class = "provider_timeout"
                        raise InstagramProviderTimeoutError(
                            "Instagram provider timed out"
                        ) from None
                    metrics.failure_class = "provider_unavailable"
                    raise DownloadError(
                        "Instagram provider temporarily unavailable"
                    ) from None
            finally:
                if provider == "cobalt":
                    metrics.instagram_fast_duration_ms = round(
                        (perf_counter() - started) * 1000
                    )
                    logger.info(
                        "Instagram public endpoints %s",
                        metrics.instagram_fast_endpoint_timings_json or "[]",
                    )
                if not succeeded:
                    shutil.rmtree(attempt_dir, ignore_errors=True)

    async def _try_saved_session_first(self, url: str, output_dir: Path) -> VideoInfo | None:
        """Try one immediate lease within a killable budget, preserving originals."""
        output_dir.mkdir(parents=True, exist_ok=True)
        attempt_dir = Path(tempfile.mkdtemp(prefix="auth-first-", dir=output_dir))
        succeeded = False
        try:
            async with asyncio.timeout(max(0.01, settings.INSTAGRAM_AUTH_FIRST_TIMEOUT_SECONDS)):
                result = await self._download_with_account_leases(
                    url, attempt_dir, None, priority_only=True,
                    reserved_account=getattr(self, "race_reserved_account", None),
                )
            succeeded = True
            return result
        except Exception as error:
            logger.info("Saved-session priority attempt unavailable; trying public paths",
                        extra={"error_class": type(error).__name__})
            return None
        finally:
            if not succeeded:
                shutil.rmtree(attempt_dir, ignore_errors=True)

    async def _normalize_instagram_result(self, video_info: VideoInfo) -> VideoInfo:
        """Normalize Instagram videos without blocking the event loop."""
        self.last_provider_metrics.provider_extraction_ms = (
            video_info.provider_extraction_ms
        )
        self.last_provider_metrics.provider_download_ms = (
            video_info.provider_download_ms
        )
        started = perf_counter()
        try:
            if settings.INSTAGRAM_ISOLATED_WORKERS_ENABLED:
                from .normalization_worker import normalize_media_isolated
                return await normalize_media_isolated(video_info)
            return await asyncio.to_thread(normalize_instagram_media, video_info)
        finally:
            self.last_provider_metrics.media_normalization_ms = int(
                (perf_counter() - started) * 1000
            )

    @classmethod
    def _allow_fast_attempt(cls) -> bool:
        loop = asyncio.get_running_loop()
        auth_pool = load_configured_instagram_auth_pool()
        if cls._fast_circuit_loop is not loop or cls._fast_auth_pool is not auth_pool:
            cls._fast_circuit_loop = loop
            cls._fast_auth_pool = auth_pool
            cls._fast_failures = 0
            cls._fast_retry_at = 0.0
            cls._fast_probe_running = False
        if cls._fast_failures < max(1, settings.IG_FAST_FAILURE_THRESHOLD):
            return True
        if time.monotonic() < cls._fast_retry_at or cls._fast_probe_running:
            return False
        cls._fast_probe_running = True
        return True

    @classmethod
    def _record_fast_outcome(cls, success: bool) -> None:
        cls._fast_probe_running = False
        if success:
            cls._fast_failures = 0
            cls._fast_retry_at = 0.0
        else:
            cls._fast_failures += 1
            if cls._fast_failures >= max(1, settings.IG_FAST_FAILURE_THRESHOLD):
                cls._fast_retry_at = time.monotonic() + max(
                    0, settings.IG_FAST_CIRCUIT_COOLDOWN_SECONDS
                )

    async def _download_with_account_leases(
        self, url: str, output_dir: Path, fast_error: Optional[Exception],
        *, priority_only: bool = False, direct_sources: bool = False,
        reserved_account=None,
    ) -> VideoInfo:
        """Download using a leased Instagram account for this job."""
        manager = get_account_manager()
        if not manager:
            self.last_provider_metrics.failure_class = "no_instagram_accounts"
            raise DownloadError("No Instagram accounts available")

        last_error: Optional[Exception] = None
        tried_accounts: set[str] = set()
        acquired_account = False
        available_accounts = manager.get_available_accounts()
        if priority_only:
            tried_accounts.update(
                account.username for account in available_accounts
                if not account.session_file or not Path(account.session_file).is_file()
            )
        max_attempts = 1 if priority_only else max(1, len(available_accounts))
        for attempt in range(max_attempts):
            if priority_only:
                account = reserved_account or manager.acquire_account(excluded_usernames=tried_accounts)
            else:
                account = await self._acquire_account_with_wait(manager, tried_accounts)
            if not account:
                break
            acquired_account = True
            tried_accounts.add(account.username)
            self._record_instagram_account_attempt()
            release_account_on_exit = True
            legacy_timeout_callbacks = {}
            if not settings.INSTAGRAM_ISOLATED_WORKERS_ENABLED:
                # Only a detached thread can outlive its account lease.
                legacy_timeout_callbacks = {
                    "on_timeout_finish": lambda account=account, manager=manager: manager.release_account(account),
                    "on_timeout_stale": lambda account=account, manager=manager: self._retire_stale_instagram_account(manager, account),
                    "on_cancel_stale": lambda account=account, manager=manager: self._retire_stale_instagram_account(
                        manager, account, reason="provider_cancelled_stale"
                    ),
                }
            try:
                await self._apply_instagram_throttle(account.username)
                async with self._instagram_provider_slot():
                    release_account_on_exit = False
                    result = await self._run_instagram_operation(
                        lambda account=account: self._download_with_leased_account_sync(
                            account,
                            url,
                            output_dir,
                        ),
                        action="direct_sources" if direct_sources else ("saved_session" if priority_only else "leased"),
                        url=url, output_dir=output_dir, account=account,
                        **legacy_timeout_callbacks,
                    )
                    release_account_on_exit = True
                manager.record_account_success(account)
                if not getattr(self.last_account_health_event, "should_alert_owner", False):
                    self.last_account_health_event = None
                self.last_provider_metrics.failure_class = None
                self.last_provider_metrics.instagram_success_path = "authenticated_first" if priority_only else "fallback"
                self.last_provider_metrics.instagram_fallback_path = getattr(
                    result, "instagram_fallback_path", None
                )
                self.last_provider_metrics.instagram_metadata_reused = bool(
                    getattr(result, "instagram_metadata_reused", False)
                )
                return result
            except (InstagramAuthError, AuthenticationError) as auth_error:
                release_account_on_exit = True
                last_error = auth_error
                self.last_provider_metrics.instagram_auth_failures += 1
                account_failure_reason = self._classify_instagram_account_failure(auth_error)
                self.last_provider_metrics.failure_class = (
                    account_failure_reason
                    if account_failure_reason in {"rate_limited", "account_suspended"}
                    else "auth_challenge"
                )
                logger.warning(
                    "Instagram account unavailable (%s)",
                    account_failure_reason,
                    extra={
                        "failure_class": self.last_provider_metrics.failure_class,
                        "attempt": attempt + 1,
                    },
                )
                event = manager.record_account_failure(account, account_failure_reason)
                if getattr(event, "should_alert_owner", False) or self.last_account_health_event is None:
                    self.last_account_health_event = event
            except Exception as error:
                if (
                    isinstance(error, InstagramProviderTimeoutError)
                    and settings.INSTAGRAM_ISOLATED_WORKERS_ENABLED
                ):
                    record_failure = getattr(manager, "record_account_failure", None)
                    if record_failure:
                        event = record_failure(account, "provider_timeout")
                        if getattr(event, "should_alert_owner", False):
                            self.last_account_health_event = event
                if isinstance(error, InstagramProviderTimeoutError) and not settings.INSTAGRAM_ISOLATED_WORKERS_ENABLED:
                    release_account_on_exit = False
                else:
                    release_account_on_exit = True
                if isinstance(error, DownloadError):
                    self.last_provider_metrics.failure_class = self._classify_instagram_fallback_error(error)
                    raise
                last_error = error
                self.last_provider_metrics.failure_class = "download_failed"
                raise DownloadError(f"Download failed: {str(error)}") from error
            finally:
                if reserved_account is None and (release_account_on_exit or settings.INSTAGRAM_ISOLATED_WORKERS_ENABLED):
                    manager.release_account(account)
        if isinstance(last_error, (InstagramAuthError, AuthenticationError)):
            raise DownloadError("Authentication failed after account rotation retry") from last_error
        if not acquired_account and not last_error:
            self.last_provider_metrics.failure_class = "no_instagram_accounts"
        self._raise_final_download_error(last_error, fast_error)

    async def _acquire_account_with_wait(self, manager, tried_accounts: set[str]):
        deadline = time.monotonic() + max(0.0, settings.INSTAGRAM_ACCOUNT_LEASE_WAIT_SECONDS)
        while True:
            account = manager.acquire_account(excluded_usernames=tried_accounts)
            if account:
                return account
            get_eligible_account_count = getattr(manager, "get_eligible_account_count", None)
            if get_eligible_account_count:
                if get_eligible_account_count(excluded_usernames=tried_accounts) == 0:
                    return None
            else:
                available_accounts = getattr(manager, "get_available_accounts", lambda: [])()
                if not any(account.username not in tried_accounts for account in available_accounts):
                    return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            next_ready = getattr(manager, "next_account_ready_in", lambda **_kwargs: None)(
                excluded_usernames=tried_accounts
            )
            if next_ready is not None and next_ready > remaining:
                return None
            await asyncio.sleep(min(next_ready, remaining) if next_ready else min(0.25, remaining))

    async def _download_with_single_account(
        self, url: str, output_dir: Path, fast_error: Optional[Exception]
    ) -> VideoInfo:
        """Download with the configured single Instagram account."""
        last_error: Optional[Exception] = None
        for attempt in range(2):
            self._record_instagram_account_attempt()
            try:
                await self._apply_instagram_throttle("__single__")
                async with self._instagram_provider_slot():
                    result = await self._run_instagram_operation(
                        lambda: self._download_with_single_account_sync(url, output_dir),
                        action="single", url=url, output_dir=output_dir,
                    )
                self.last_provider_metrics.failure_class = None
                self.last_provider_metrics.instagram_success_path = "fallback"
                self.last_provider_metrics.instagram_fallback_path = getattr(
                    result, "instagram_fallback_path", None
                )
                self.last_provider_metrics.instagram_metadata_reused = bool(
                    getattr(result, "instagram_metadata_reused", False)
                )
                return result
            except (InstagramAuthError, AuthenticationError) as auth_error:
                last_error = auth_error
                self.last_provider_metrics.instagram_auth_failures += 1
                self.last_provider_metrics.failure_class = "auth_challenge"
                logger.warning(
                    "Authentication-like failure during single-account download",
                    extra={"attempt": attempt + 1, "error": str(auth_error)},
                )
            except Exception as error:
                if isinstance(error, DownloadError):
                    self.last_provider_metrics.failure_class = self._classify_instagram_fallback_error(error)
                    raise
                last_error = error
                self.last_provider_metrics.failure_class = "download_failed"
                raise DownloadError(f"Download failed: {str(error)}") from error
        if isinstance(last_error, (InstagramAuthError, AuthenticationError)):
            raise DownloadError("Authentication failed after account rotation retry") from last_error
        self._raise_final_download_error(last_error, fast_error)

    async def _download_twitter_media(self, url: str, output_dir: Path) -> VideoInfo:
        """Download Twitter/X media using yt-dlp."""
        return await self._with_transient_retries(
            lambda: self.twitter_adapter.download(url, output_dir)
        )

    async def _download_youtube_media(self, url: str, output_dir: Path) -> VideoInfo:
        """Download YouTube Shorts media using yt-dlp."""
        return await self._with_transient_retries(
            lambda: self.youtube_adapter.download(url, output_dir)
        )

    async def _with_transient_retries(self, operation):
        attempts = max(1, settings.PROVIDER_TRANSIENT_RETRY_ATTEMPTS)
        last_error = None
        for attempt in range(attempts):
            try:
                return await operation()
            except DownloadError as error:
                last_error = error
                if not self._is_transient_download_error(error) or attempt == attempts - 1:
                    self.last_provider_metrics.failure_class = self._classify_download_error(error)
                    raise
                self.last_provider_metrics.retry_count += 1
                await asyncio.sleep(max(0.0, settings.PROVIDER_RETRY_BACKOFF_SECONDS) * (attempt + 1))
        assert last_error is not None
        raise last_error

    @staticmethod
    def _is_transient_download_error(error: Exception) -> bool:
        return is_transient_download_error(error)

    @staticmethod
    def _classify_instagram_account_failure(error: Exception) -> str:
        """Map auth-like Instagram errors to account quarantine reasons."""
        text = str(error).lower()
        if text == "account_suspended":
            return "account_suspended"
        if "manual verification" in text or "ufac" in text or "web bloks" in text:
            return "manual_verification"
        if "unknown step_name" in text or "challenge resolver" in text:
            return "unresolved_challenge"
        if "invalid username or password" in text:
            return "invalid_credentials"
        if "please wait" in text or ("rate" in text and "limit" in text):
            return "rate_limited"
        return "auth_challenge"

    @staticmethod
    def _classify_download_error(error: Exception) -> str:
        text = str(error).lower()
        if (
            "content_restricted" in text
            or "content isn't available to everyone" in text
            or "certain audiences" in text
            or "age-restricted" in text
            or "age restricted" in text
        ):
            return "content_restricted"
        if "unsupported" in text:
            return "unsupported_url"
        if "timeout" in text or "timed out" in text:
            return "provider_timeout"
        if (
            "connection" in text
            or "network" in text
            or "temporarily" in text
            or "temporary" in text
        ):
            return "transient_network"
        return "unknown"

    @classmethod
    def _classify_instagram_fallback_error(cls, error: Exception) -> str:
        failure_class = cls._classify_download_error(error)
        return "download_failed" if failure_class == "unknown" else failure_class

    @staticmethod
    def _is_twitter_url(url: str) -> bool:
        """Check if URL targets Twitter/X status routes."""
        return TwitterDownloader.is_supported_url(url)

    @staticmethod
    def _is_twitter_domain_url(url: str) -> bool:
        """Check if URL points to any Twitter/X host, regardless of path."""
        try:
            parsed = urlparse(url.strip())
        except Exception:
            return False
        host = (parsed.hostname or "").lower()
        return host in {
            "twitter.com",
            "www.twitter.com",
            "m.twitter.com",
            "mobile.twitter.com",
            "x.com",
            "www.x.com",
        }

    async def _apply_instagram_throttle(
        self,
        key: str,
        *,
        min_delay: float | None = None,
        random_delay_range: tuple[float, float] | None = None,
    ) -> None:
        """Apply a per-key delay before Instagram work."""
        effective_min_delay = self.min_delay_between_downloads if min_delay is None else max(0.0, min_delay)
        effective_jitter = self.random_delay_range if random_delay_range is None else random_delay_range
        sleep_for = 0.0
        with self._throttle_lock:
            last_download = self._last_instagram_download_by_key.get(key, 0.0)
            current_time = time.time()
            time_since_last = current_time - last_download
            if time_since_last < effective_min_delay:
                sleep_for = effective_min_delay - time_since_last
            self._last_instagram_download_by_key[key] = current_time + sleep_for

        if sleep_for > 0:
            logger.info("Instagram throttle delay %.1fs for key %s", sleep_for, key)
            await asyncio.sleep(sleep_for)

        if effective_jitter[1] > 0:
            jitter = random.uniform(*effective_jitter)
            logger.debug("Adding Instagram jitter delay: %.1fs", jitter)
            await asyncio.sleep(jitter)

    @classmethod
    @asynccontextmanager
    async def _instagram_provider_slot(cls) -> AsyncIterator[None]:
        semaphore = cls._get_instagram_provider_semaphore()
        async with semaphore:
            async with get_global_execution_semaphore():
                yield

    @classmethod
    def _get_instagram_provider_semaphore(cls) -> asyncio.Semaphore:
        limit = max(1, settings.INSTAGRAM_MAX_CONCURRENT_JOBS)
        loop = asyncio.get_running_loop()
        if (
            cls._instagram_provider_semaphore is None
            or cls._instagram_provider_semaphore_limit != limit
            or cls._instagram_provider_semaphore_loop is not loop
        ):
            cls._instagram_provider_semaphore = asyncio.Semaphore(limit)
            cls._instagram_provider_semaphore_limit = limit
            cls._instagram_provider_semaphore_loop = loop
        return cls._instagram_provider_semaphore

    @staticmethod
    def _raise_final_download_error(
        last_error: Optional[Exception], fast_error: Optional[Exception]
    ) -> None:
        if last_error:
            if fast_error:
                raise DownloadError(
                    f"Download failed: {str(last_error)} (fast_path_error={str(fast_error)})"
                )
            raise DownloadError(f"Download failed: {str(last_error)}")
        if fast_error:
            raise DownloadError(f"Download failed: fast_path_error={str(fast_error)}")
        raise DownloadError("Download failed")

    async def _run_instagram_operation(
        self,
        operation: Callable[[], VideoInfo | None],
        *,
        action: str,
        url: str,
        output_dir: Path,
        account=None,
        **timeout_callbacks,
    ) -> VideoInfo | None:
        payload: dict[str, object] = {
            "action": action,
            "url": url,
            "output_dir": str(output_dir),
        }
        if settings.INSTAGRAM_ISOLATED_WORKERS_ENABLED and account is not None:
            payload["account"] = {
                "username": account.username,
                "password": account.password,
                "session_file": str(account.session_file) if account.session_file else None,
                "proxy": account.proxy,
                "totp_secret": account.totp_secret,
            }
        public = action in {"fast", "public", "cobalt", "brightdata"}
        cooldown = (
            public_instagram_request(brightdata=action == "brightdata")
            if public
            else nullcontext()
        )
        try:
            with cooldown:
                if not settings.INSTAGRAM_ISOLATED_WORKERS_ENABLED:
                    return await self._run_instagram_sync(operation, **timeout_callbacks)
                return await instagram_isolated_worker.run_isolated_instagram_operation(
                    payload,
                    timeout_seconds=float(settings.INSTAGRAM_PROVIDER_TIMEOUT_SECONDS),
                )
        except InstagramPublicRateLimit:
            self.last_provider_metrics.failure_class = "provider_rate_limited"
            raise
        except InstagramProviderTimeoutError:
            self.last_provider_metrics.failure_class = "provider_timeout"
            raise
        except asyncio.CancelledError:
            self.last_provider_metrics.failure_class = "provider_cancelled"
            raise

    async def _run_instagram_sync(
        self,
        operation: Callable[[], T],
        *,
        on_timeout_finish: Callable[[], None] | None = None,
        on_timeout_stale: Callable[[], None] | None = None,
        on_cancel_stale: Callable[[], None] | None = None,
    ) -> T:
        """Run blocking Instagram provider code away from the Telegram event loop."""
        timeout_seconds = max(0.1, float(settings.INSTAGRAM_PROVIDER_TIMEOUT_SECONDS))
        loop = asyncio.get_running_loop()
        submission = self._submit_instagram_operation(operation)
        executor = submission.executor
        future = submission.future
        deadline = loop.time() + timeout_seconds
        resubmitted_after_recycle = False
        try:
            while True:
                if future.done():
                    try:
                        return future.result()
                    except FutureCancelledError:
                        if resubmitted_after_recycle or loop.time() >= deadline:
                            break
                        submission = self._submit_instagram_operation(operation)
                        executor = submission.executor
                        future = submission.future
                        resubmitted_after_recycle = True
                        continue
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(0.05, remaining))
        except asyncio.CancelledError:
            self._detach_instagram_future(
                future,
                executor=executor,
                on_timeout_finish=on_timeout_finish,
                on_timeout_stale=on_cancel_stale,
                recycle_on_stale=True,
            )
            self.last_provider_metrics.failure_class = "provider_cancelled"
            raise

        self._detach_instagram_future(
            future,
            executor=executor,
            on_timeout_finish=on_timeout_finish,
            on_timeout_stale=on_timeout_stale,
            recycle_on_stale=True,
        )

        self.last_provider_metrics.failure_class = "provider_timeout"
        raise InstagramProviderTimeoutError(
            f"Instagram provider timed out after {timeout_seconds:g} seconds"
        )

    def _submit_instagram_operation(self, operation: Callable[[], T]):
        return self.instagram_runtime.submit(
            operation,
            max_workers=settings.INSTAGRAM_MAX_CONCURRENT_JOBS,
        )

    @staticmethod
    def _get_detached_instagram_lease_seconds() -> float:
        configured_seconds = getattr(
            settings,
            "INSTAGRAM_DETACHED_WORKER_LEASE_SECONDS",
            settings.INSTAGRAM_PROVIDER_TIMEOUT_SECONDS,
        )
        return max(0.1, float(configured_seconds))

    def _detach_instagram_future(
        self,
        future,
        *,
        executor: ThreadPoolExecutor,
        on_timeout_finish: Callable[[], None] | None = None,
        on_timeout_stale: Callable[[], None] | None = None,
        recycle_on_stale: bool = False,
    ) -> None:
        cleanup_lock = threading.Lock()
        cleanup_done = False
        stale_timer: threading.Timer | None = None

        def run_cleanup(callback: Callable[[], None] | None) -> None:
            nonlocal cleanup_done
            with cleanup_lock:
                if cleanup_done:
                    return
                cleanup_done = True
            if callback:
                try:
                    callback()
                except Exception as error:
                    logger.warning("Timed-out Instagram worker cleanup failed: %s", error)

        def finish_cleanup() -> None:
            if stale_timer is not None:
                stale_timer.cancel()
            run_cleanup(on_timeout_finish)

        def stale_cleanup() -> None:
            if future.done():
                return
            logger.warning("Timed-out Instagram worker exceeded detached lease window")
            run_cleanup(on_timeout_stale or on_timeout_finish)
            self.instagram_runtime.retire(executor)

        if on_timeout_stale or recycle_on_stale:
            stale_timer = threading.Timer(self._get_detached_instagram_lease_seconds(), stale_cleanup)
            stale_timer.daemon = True
            stale_timer.start()

        if future.cancel():
            self._consume_late_instagram_result(future, on_timeout_finish=finish_cleanup)
        else:
            future.add_done_callback(
                lambda completed_future: self._consume_late_instagram_result(
                    completed_future,
                    on_timeout_finish=finish_cleanup,
                )
            )

    @staticmethod
    def _consume_late_instagram_result(
        future,
        *,
        on_timeout_finish: Callable[[], None] | None = None,
    ) -> None:
        try:
            future.result()
        except Exception as error:
            logger.debug("Timed-out Instagram worker finished with error: %s", error)
        finally:
            if on_timeout_finish:
                try:
                    on_timeout_finish()
                except Exception as error:
                    logger.warning("Timed-out Instagram worker cleanup failed: %s", error)

    @staticmethod
    def _retire_stale_instagram_account(
        manager, account, *, reason: str = "provider_timeout_stale"
    ) -> None:
        mark_unavailable = getattr(manager, "mark_account_unavailable", None)
        if mark_unavailable:
            mark_unavailable(account, reason)
        else:
            record_failure = getattr(manager, "record_account_failure", None)
            if record_failure:
                record_failure(account, reason)
        manager.release_account(account)

    @classmethod
    def shutdown_shared_instagram_runtime(cls) -> None:
        cls._shared_instagram_runtime.shutdown()

    def _download_with_leased_account_sync(self, account, url: str, output_dir: Path,
                                           *, saved_session_only: bool = False) -> VideoInfo:
        client = (self._build_leased_client(account, saved_session_only=True)
                  if saved_session_only else self._build_leased_client(account))
        return self.instagram_adapter.download_with_instagram_client(
            client=client,
            url=url,
            output_dir=output_dir,
            redact_proxy=self._redact_proxy,
        )

    def _download_with_single_account_sync(self, url: str, output_dir: Path) -> VideoInfo:
        client = self._build_single_account_client()
        return self.instagram_adapter.download_with_instagram_client(
            client=client,
            url=url,
            output_dir=output_dir,
            redact_proxy=self._redact_proxy,
        )

    @staticmethod
    def _is_youtube_shorts_url(url: str) -> bool:
        """Check if URL targets YouTube Shorts routes."""
        return YouTubeShortsDownloader.is_supported_url(url)

    @staticmethod
    def _is_youtube_domain_url(url: str) -> bool:
        """Check if URL points to YouTube regardless of path."""
        try:
            parsed = urlparse(url.strip())
        except Exception:
            return False
        return (parsed.hostname or "").lower() in {"youtube.com", "www.youtube.com", "m.youtube.com"}
