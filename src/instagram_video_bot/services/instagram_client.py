"""Instagram client using instagrapi."""
import json
import logging
import os
import shutil
import tempfile
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Optional
from urllib.parse import urlparse

import requests
from instagrapi import Client
from instagrapi.exceptions import (
    AccountSuspended,
    BadPassword,
    ChallengeRequired,
    ClientError,
    FeedbackRequired,
    LoginRequired,
    PleaseWaitFewMinutes,
)

from ..config.settings import settings
from .instagram_rate_limit import InstagramPublicRateLimit

logger = logging.getLogger(__name__)


class InstagramAuthError(Exception):
    """Raised when Instagram authentication/challenge errors are detected."""


@contextmanager
def translate_session_errors():
    """Share explicit account rejections across the two saved-session paths."""
    try:
        yield
    except AccountSuspended as error:
        raise InstagramAuthError("account_suspended") from error
    except (PleaseWaitFewMinutes, FeedbackRequired) as error:
        raise InstagramAuthError("rate_limited") from error
    except (LoginRequired, ChallengeRequired) as error:
        raise InstagramAuthError("auth_challenge") from error
    except BadPassword as error:
        raise InstagramAuthError("invalid username or password") from error


@dataclass
class InstagramDownloadResult:
    """Structured result for authenticated Instagram downloads."""

    file_paths: list[Path]
    fallback_path: Literal[
        "raw_direct",
        "instagrapi_native",
        "yt_dlp",
        "yt_dlp_public",
        "album",
        "photo",
        "story",
    ]
    metadata: dict = field(default_factory=dict)
    metadata_reused: bool = False
    provider_extraction_ms: int | None = None
    provider_download_ms: int | None = None


@dataclass(frozen=True)
class PublicYtdlpSource:
    """Selected public visual source and its optional separate audio track."""

    visual_url: str
    extension: str
    is_video: bool
    audio_url: str | None = None
    audio_extension: str | None = None


class InstagramClient:
    """Instagram client wrapper using instagrapi."""

    def __init__(
        self,
        username: str,
        password: str,
        session_file: Optional[Path] = None,
        proxy: Optional[str] = None,
        totp_secret: Optional[str] = None,
    ):
        self.username = username
        self.password = password
        self.proxy = proxy
        self.totp_secret = totp_secret
        self.session_file = (
            session_file or settings.BASE_DIR / "sessions" / f"{username}.json"
        )
        self.client = Client()
        self._session_settings: Optional[dict] = None
        self.last_failure_class: Optional[str] = None
        self.last_failure_reason: Optional[str] = None
        self._setup_proxy()

    def _redact_proxy(self, proxy: Optional[str]) -> str:
        """Return proxy value with credentials removed for logging."""
        if not proxy:
            return "none"
        if "@" not in proxy:
            return proxy
        scheme_sep = "://"
        if scheme_sep in proxy:
            scheme, remainder = proxy.split(scheme_sep, 1)
            if "@" in remainder:
                _, host_part = remainder.split("@", 1)
                return f"{scheme}://***@{host_part}"
        _, host_part = proxy.split("@", 1)
        return f"***@{host_part}"

    @staticmethod
    def _classify_instagram_error(error: Exception) -> str:
        """Classify Instagram-related failures for recovery decisions."""
        error_str = str(error).lower()
        if isinstance(error, ChallengeRequired) or "challenge_required" in error_str:
            return "auth_challenge"
        if isinstance(error, LoginRequired) or "login_required" in error_str:
            return "auth_challenge"
        if "login required" in error_str:
            return "auth_challenge"
        if (
            "manual verification" in error_str
            or "checkpoint" in error_str
            or "ufac" in error_str
            or "web bloks" in error_str
        ):
            return "auth_challenge"
        if (
            "content isn't available to everyone" in error_str
            or "certain audiences" in error_str
            or "age-restricted" in error_str
            or "age restricted" in error_str
        ):
            return "content_restricted"
        if "401" in error_str or "403" in error_str or "unauthorized" in error_str:
            return "auth_challenge"
        if isinstance(error, PleaseWaitFewMinutes) or "please wait" in error_str:
            return "rate_limit"
        if "rate" in error_str and "limit" in error_str:
            return "rate_limit"
        return "download_failed"

    def _is_auth_error(self, error: Exception) -> bool:
        """Whether this error should trigger auth recovery/rotation."""
        return self._classify_instagram_error(error) == "auth_challenge"

    def _record_failure(self, error: Exception | str) -> str:
        """Store the most specific recent provider failure for callers."""
        if isinstance(error, Exception):
            reason = str(error)
            failure_class = self._classify_instagram_error(error)
        else:
            reason = error
            failure_class = self._classify_instagram_error(Exception(error))
        self.last_failure_class = failure_class
        self.last_failure_reason = reason
        return failure_class

    def _setup_proxy(self) -> None:
        """Configure proxy if available."""
        proxy_to_use = None

        if self.proxy:
            proxy_to_use = self.proxy
        elif settings.get_single_proxy():
            proxy_to_use = settings.get_single_proxy()

        if proxy_to_use:
            self.client.set_proxy(proxy_to_use)
            logger.info(
                "Proxy configured",
                extra={"proxy": self._redact_proxy(proxy_to_use)},
            )

    def login(self) -> bool:
        """Login to Instagram with session persistence."""
        try:
            session = self._load_session_into_client()
            if session:
                if self._is_session_valid():
                    logger.info("Session is valid")
                    return True
                logger.info("Stored session is no longer valid, refreshing login")

            logger.info(f"Logging in as {self.username}")
            success = self._perform_login()
            if success:
                logger.info(f"Login successful, session saved to {self.session_file}")
                return True

        except AccountSuspended as error:
            raise InstagramAuthError("account_suspended") from error
        except BadPassword:
            logger.error("Invalid username or password")
        except ChallengeRequired as e:
            logger.error(f"Instagram challenge required: {e}")
        except FeedbackRequired as e:
            logger.error(f"Instagram feedback required: {e}")
        except PleaseWaitFewMinutes as e:
            logger.error(f"Rate limited: {e}")
        except Exception as e:
            logger.error(f"Login failed: {e}")

        return False

    def download_media(self, url: str, output_dir: Path) -> Optional[InstagramDownloadResult]:
        """Download media by URL, including authenticated story/post handling."""
        if "/stories/" in url.lower():
            return self._download_story_media(url, output_dir)
        return self._download_post_media(url, output_dir)

    @staticmethod
    def download_public_ytdlp_media(
        url: str, output_dir: Path
    ) -> Optional[InstagramDownloadResult]:
        """Recover all public media atomically without account credentials."""
        staging_dir: Path | None = None
        succeeded = False
        try:
            from yt_dlp import YoutubeDL

            class PublicYoutubeDL(YoutubeDL):
                def urlopen(self, request):
                    # Intercept 429 before yt-dlp drops the headers or tries
                    # another endpoint for a non-fatal metadata request.
                    from yt_dlp.networking.exceptions import HTTPError

                    try:
                        return super().urlopen(request)
                    except HTTPError as error:
                        if error.status != 429:
                            raise
                        retry_after = error.response.headers.get("Retry-After")
                        error.close()
                        raise InstagramPublicRateLimit(retry_after) from None

            extraction_started = time.monotonic()
            with PublicYoutubeDL(
                {
                    "socket_timeout": settings.IG_PUBLIC_METADATA_TIMEOUT_SECONDS,
                    "retries": 0,
                    "extractor_retries": 0,
                    "quiet": True,
                    "skip_download": True,
                    "ignoreerrors": False,
                    "ignore_no_formats_error": True,
                    "noplaylist": False,
                }
            ) as ydl:
                info = ydl.extract_info(url, download=False)

            extraction_ms = int((time.monotonic() - extraction_started) * 1000)
            phase_path = os.environ.get("IG_WORKER_PHASE_PATH")
            if phase_path:
                Path(phase_path).write_text("transfer", encoding="utf-8")
            download_started = time.monotonic()
            if not isinstance(info, dict):
                return None

            entries = info.get("entries")
            if entries is None:
                entries = [info]

            # Validate every expected item before transfer; a missing source must
            # trigger the authenticated fallback, never a successful partial album.
            sources: list[PublicYtdlpSource] = []
            for entry in entries:
                if not isinstance(entry, dict):
                    return None
                source = InstagramClient._public_ytdlp_source(entry)
                if source is None:
                    return None
                sources.append(source)
            if not sources:
                return None

            output_dir.mkdir(parents=True, exist_ok=True)
            staging_dir = Path(tempfile.mkdtemp(prefix="public-", dir=output_dir))
            file_paths: list[Path] = []
            for index, source in enumerate(sources, start=1):
                output_extension = "mp4" if source.audio_url else source.extension
                file_path = staging_dir / f"public_{index}.{output_extension}"
                if not InstagramClient._download_public_source(source, file_path):
                    return None
                file_paths.append(file_path)

            if not file_paths:
                return None

            succeeded = True
            return InstagramDownloadResult(
                file_paths=file_paths,
                fallback_path="yt_dlp_public",
                metadata={"title": info.get("title") or ""},
                metadata_reused=True,
                provider_extraction_ms=extraction_ms,
                provider_download_ms=int((time.monotonic() - download_started) * 1000),
            )
        except InstagramPublicRateLimit:
            raise
        except Exception as error:
            if "exceeded the rate-limit for accessing posts anonymously" in str(error):
                raise InstagramPublicRateLimit() from None
            logger.info(
                "Public yt-dlp extraction failed",
                extra={"error_class": error.__class__.__name__},
            )
            return None
        finally:
            if staging_dir is not None and not succeeded:
                shutil.rmtree(staging_dir, ignore_errors=True)

    @staticmethod
    def _download_url_to_path(url: str, path: Path) -> None:
        response = requests.get(
            url,
            timeout=settings.IG_FALLBACK_YTDLP_TIMEOUT_SECONDS,
            stream=True,
        )
        max_bytes = settings.TELEGRAM_MAX_UPLOAD_BYTES
        if settings.IG_PUBLIC_MAX_SOURCE_BYTES > 0:
            max_bytes = min(max_bytes, settings.IG_PUBLIC_MAX_SOURCE_BYTES)
        try:
            if getattr(response, "status_code", None) == 429:
                raise InstagramPublicRateLimit(response.headers.get("Retry-After"))
            response.raise_for_status()
            content_length = response.headers.get("Content-Length")
            if content_length:
                try:
                    declared_bytes = int(content_length)
                except ValueError:
                    declared_bytes = None
                if declared_bytes is not None and declared_bytes > max_bytes:
                    raise RuntimeError(
                        f"public media exceeds the {max_bytes}-byte download limit"
                    )

            downloaded_bytes = 0
            with path.open("wb") as output:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if not chunk:
                        continue
                    downloaded_bytes += len(chunk)
                    if downloaded_bytes > max_bytes:
                        raise RuntimeError(
                            f"public media exceeds the {max_bytes}-byte download limit"
                        )
                    output.write(chunk)

            if downloaded_bytes <= 0:
                raise RuntimeError("public media download produced an empty file")
        except Exception:
            path.unlink(missing_ok=True)
            raise
        finally:
            response.close()

    @staticmethod
    def _merge_public_tracks(
        video_path: Path,
        audio_path: Path,
        output_path: Path,
    ) -> bool:
        result = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-y",
                "-i",
                str(video_path),
                "-i",
                str(audio_path),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(output_path),
            ],
            capture_output=True,
            text=True,
            timeout=settings.IG_FALLBACK_YTDLP_TIMEOUT_SECONDS,
            check=False,
        )
        return (
            result.returncode == 0
            and output_path.exists()
            and output_path.stat().st_size > 0
        )

    @staticmethod
    def _download_public_source(
        source: PublicYtdlpSource,
        output_path: Path,
    ) -> bool:
        if source.audio_url is None:
            succeeded = False
            try:
                InstagramClient._download_url_to_path(source.visual_url, output_path)
                succeeded = (
                    not source.is_video
                    or InstagramClient._public_output_has_av_streams(output_path)
                )
                return succeeded
            finally:
                if not succeeded:
                    output_path.unlink(missing_ok=True)

        video_path = output_path.with_name(
            f".{output_path.stem}.video.{source.extension}"
        )
        audio_path = output_path.with_name(
            f".{output_path.stem}.audio.{source.audio_extension or 'm4a'}"
        )
        succeeded = False
        try:
            InstagramClient._download_url_to_path(source.visual_url, video_path)
            InstagramClient._download_url_to_path(source.audio_url, audio_path)
            succeeded = InstagramClient._merge_public_tracks(
                video_path,
                audio_path,
                output_path,
            ) and InstagramClient._public_output_has_av_streams(output_path)
            return succeeded
        finally:
            video_path.unlink(missing_ok=True)
            audio_path.unlink(missing_ok=True)
            if not succeeded:
                output_path.unlink(missing_ok=True)

    @staticmethod
    def _public_output_has_av_streams(path: Path) -> bool:
        try:
            result = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_entries",
                    "stream=codec_type",
                    "-of",
                    "json",
                    str(path),
                ],
                capture_output=True,
                text=True,
                timeout=settings.IG_FALLBACK_YTDLP_TIMEOUT_SECONDS,
                check=False,
            )
            if result.returncode != 0:
                return False
            payload = json.loads(result.stdout)
            stream_types = {
                stream.get("codec_type")
                for stream in payload.get("streams") or []
                if isinstance(stream, dict)
            }
            return {"video", "audio"}.issubset(stream_types)
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            return False

    @staticmethod
    def _download_public_ytdlp_media(
        url: str, output_dir: Path
    ) -> Optional[InstagramDownloadResult]:
        """Compatibility wrapper for public yt-dlp recovery."""
        return InstagramClient.download_public_ytdlp_media(url, output_dir)

    @staticmethod
    def _is_public_aac_format(media_format: dict) -> bool:
        codec = str(media_format.get("acodec") or "").lower()
        return codec == "aac" or codec.startswith("mp4a.")

    @staticmethod
    def _public_compatibility_rank(media_format: dict, has_aac_track: bool) -> int:
        """Prefer remuxable H.264/AAC only after resolution and FPS match."""
        if not settings.IG_PUBLIC_PREFER_COMPATIBLE_FORMATS:
            return 0
        codec = str(media_format.get("vcodec") or "").lower()
        if not (codec == "h264" or codec.startswith(("avc1", "avc3"))):
            return 0
        if media_format.get("ext") != "mp4":
            return 0
        if InstagramClient._is_public_aac_format(media_format):
            return 2
        if media_format.get("acodec") == "none" and has_aac_track:
            return 1
        return 0

    @staticmethod
    def _public_ytdlp_source(entry: dict) -> Optional[PublicYtdlpSource]:
        """Select the best visual source and pair separate audio when required."""
        formats = [
            media_format
            for media_format in entry.get("formats") or []
            if isinstance(media_format, dict) and media_format.get("url")
        ]
        video_formats = [
            media_format
            for media_format in formats
            if media_format.get("vcodec") != "none"
        ]
        if video_formats:
            audio_formats = [
                media_format
                for media_format in formats
                if media_format.get("vcodec") == "none"
                and media_format.get("acodec") not in (None, "none")
            ]
            has_aac_track = any(
                InstagramClient._is_public_aac_format(f) for f in audio_formats
            )
            max_height = max(0, settings.IG_PUBLIC_MAX_HEIGHT)
            max_bytes = max(0, settings.IG_PUBLIC_MAX_SOURCE_BYTES)
            video_formats = [
                f
                for f in video_formats
                if (not max_height or (f.get("height") or 0) <= max_height)
                and (
                    not max_bytes
                    or not (f.get("filesize") or f.get("filesize_approx"))
                    or (f.get("filesize") or f.get("filesize_approx")) <= max_bytes
                )
            ]
            if not video_formats:
                return None
            prefer_smaller = settings.IG_PUBLIC_PREFER_SMALLER_FORMATS
            size_direction = -1 if prefer_smaller else 1
            unknown_size = float("inf") if prefer_smaller else 0
            selected = max(
                video_formats,
                key=lambda media_format: (
                    media_format.get("height") or 0,
                    media_format.get("width") or 0,
                    media_format.get("fps") or 0,
                    InstagramClient._public_compatibility_rank(
                        media_format, has_aac_track
                    ),
                    media_format.get("acodec") not in (None, "none")
                    and media_format.get("ext") == "mp4",
                    size_direction
                    * (
                        media_format.get("filesize")
                        or media_format.get("filesize_approx")
                        or unknown_size
                    ),
                    size_direction * (media_format.get("tbr") or unknown_size),
                ),
            )
            audio_url = None
            audio_extension = None
            if selected.get("acodec") == "none":
                if audio_formats:
                    selected_audio = max(
                        audio_formats,
                        key=lambda media_format: (
                            settings.IG_PUBLIC_PREFER_COMPATIBLE_FORMATS
                            and InstagramClient._is_public_aac_format(media_format),
                            media_format.get("abr") or media_format.get("tbr") or 0,
                            media_format.get("filesize") or 0,
                        ),
                    )
                    audio_url = str(selected_audio["url"])
                    audio_extension = selected_audio.get("ext") or "m4a"
                else:
                    return None
        else:
            thumbnails = [
                thumbnail
                for thumbnail in entry.get("thumbnails") or []
                if isinstance(thumbnail, dict) and thumbnail.get("url")
            ]
            if not thumbnails:
                return None
            selected = max(
                thumbnails,
                key=lambda thumbnail: (
                    (thumbnail.get("width") or 0) * (thumbnail.get("height") or 0),
                    thumbnail.get("width") or 0,
                    thumbnail.get("height") or 0,
                ),
            )
            audio_url = None
            audio_extension = None

        visual_url = str(selected["url"])
        extension = selected.get("ext") or Path(urlparse(visual_url).path).suffix.lstrip(".")
        return PublicYtdlpSource(
            visual_url=visual_url,
            extension=extension or "bin",
            is_video=bool(video_formats),
            audio_url=audio_url,
            audio_extension=audio_extension,
        )

    def _download_post_media(
        self, url: str, output_dir: Path
    ) -> Optional[InstagramDownloadResult]:
        """Download a regular post, preserving photo posts and carousel albums."""
        self.last_failure_class = None
        self.last_failure_reason = None

        try:
            media_pk = int(self.client.media_pk_from_url(url))
            output_dir.mkdir(parents=True, exist_ok=True)
            raw_item = self._get_media_dict_raw(media_pk) or {}
            metadata = self._metadata_from_raw_item(raw_item)
            media_type = self._safe_int(raw_item.get("media_type"))

            if media_type == 8 or raw_item.get("carousel_media"):
                album_paths = self._download_album_media(media_pk, raw_item, output_dir)
                if album_paths:
                    return InstagramDownloadResult(
                        file_paths=album_paths,
                        fallback_path="album",
                        metadata=metadata,
                        metadata_reused=bool(metadata),
                    )
                return None

            if media_type == 1:
                photo_path = self._download_photo_media(media_pk, raw_item, output_dir)
                if photo_path:
                    return InstagramDownloadResult(
                        file_paths=[photo_path],
                        fallback_path="photo",
                        metadata=metadata,
                        metadata_reused=bool(metadata),
                    )
                return None

            return self.download_video(
                url, output_dir, media_pk=media_pk, raw_item=raw_item
            )

        except InstagramAuthError:
            raise
        except Exception as error:
            logger.error(f"Post media download failed: {error}")
            self._record_failure(error)
            if self._is_auth_error(error):
                raise InstagramAuthError(str(error)) from error
            return None

    def _download_album_media(
        self,
        media_pk: int,
        raw_item: dict,
        output_dir: Path,
    ) -> Optional[list[Path]]:
        """Download all resources from a carousel post."""
        try:
            paths = self.client.album_download(media_pk, folder=output_dir)
            if paths:
                logger.info(f"Album downloaded: {paths}")
                return paths
        except Exception as album_error:
            if self._is_auth_error(album_error):
                logger.warning("Session expired during album download, attempting re-login...")
                if not self._relogin():
                    raise InstagramAuthError(str(album_error)) from album_error
                try:
                    paths = self.client.album_download(media_pk, folder=output_dir)
                    if paths:
                        logger.info(f"Album downloaded after re-login: {paths}")
                        return paths
                except Exception as retry_error:
                    if self._is_auth_error(retry_error):
                        raise InstagramAuthError(str(retry_error)) from retry_error
                    logger.warning(f"Album download retry failed: {retry_error}")
            else:
                logger.warning(f"Album download failed: {album_error}")

        return self._download_album_from_raw_item(media_pk, raw_item, output_dir)

    def _download_photo_media(
        self,
        media_pk: int,
        raw_item: dict,
        output_dir: Path,
    ) -> Optional[Path]:
        """Download a single photo post."""
        try:
            photo_path = self.client.photo_download(media_pk, folder=output_dir)
            if photo_path and photo_path.exists():
                logger.info(f"Photo downloaded: {photo_path}")
                return photo_path
        except Exception as photo_error:
            if self._is_auth_error(photo_error):
                logger.warning("Session expired during photo download, attempting re-login...")
                if not self._relogin():
                    raise InstagramAuthError(str(photo_error)) from photo_error
                try:
                    photo_path = self.client.photo_download(media_pk, folder=output_dir)
                    if photo_path and photo_path.exists():
                        logger.info(f"Photo downloaded after re-login: {photo_path}")
                        return photo_path
                except Exception as retry_error:
                    if self._is_auth_error(retry_error):
                        raise InstagramAuthError(str(retry_error)) from retry_error
                    logger.warning(f"Photo download retry failed: {retry_error}")
            else:
                logger.warning(f"Photo download failed: {photo_error}")

        image_url = self._pick_image_url(raw_item)
        if not image_url:
            return None
        try:
            return self.client.photo_download_by_url(
                image_url,
                f"photo_{media_pk}",
                output_dir,
            )
        except Exception as raw_error:
            logger.warning(f"Raw photo URL download failed: {raw_error}")
            self._record_failure(raw_error)
            return None

    def _download_album_from_raw_item(
        self,
        media_pk: int,
        raw_item: dict,
        output_dir: Path,
    ) -> Optional[list[Path]]:
        """Download carousel resources from raw mobile API payload."""
        carousel = raw_item.get("carousel_media")
        if not isinstance(carousel, list) or not carousel:
            return None

        paths: list[Path] = []
        for index, resource in enumerate(carousel, start=1):
            if not isinstance(resource, dict):
                continue
            try:
                video_url = self._pick_video_url(resource)
                if video_url:
                    path = self.client.video_download_by_url(
                        video_url,
                        f"album_{media_pk}_{index}",
                        output_dir,
                    )
                else:
                    image_url = self._pick_image_url(resource)
                    if not image_url:
                        continue
                    path = self.client.photo_download_by_url(
                        image_url,
                        f"album_{media_pk}_{index}",
                        output_dir,
                    )
                if path and path.exists():
                    paths.append(path)
            except Exception as raw_error:
                logger.warning(f"Raw carousel item {index} download failed: {raw_error}")

        if paths:
            logger.info(f"Album downloaded from raw item: {paths}")
            return paths
        return None

    def _download_story_media(
        self, url: str, output_dir: Path
    ) -> Optional[InstagramDownloadResult]:
        """Download Instagram story media using authenticated instagrapi APIs."""
        output_dir.mkdir(parents=True, exist_ok=True)
        try:
            story_path = self.client.story_download_by_url(url, folder=output_dir)
            if story_path and story_path.exists():
                logger.info(f"Story downloaded: {story_path}")
                return InstagramDownloadResult(
                    file_paths=[story_path], fallback_path="story"
                )
        except Exception as story_error:
            failure_class = self._classify_instagram_error(story_error)
            if self._is_auth_error(story_error):
                logger.warning("Session expired during story download, attempting re-login...")
                if not self._relogin():
                    raise InstagramAuthError(str(story_error)) from story_error
                try:
                    story_path = self.client.story_download_by_url(url, folder=output_dir)
                    if story_path and story_path.exists():
                        logger.info(f"Story downloaded after re-login: {story_path}")
                        return InstagramDownloadResult(
                            file_paths=[story_path], fallback_path="story"
                        )
                except Exception as retry_error:
                    if self._is_auth_error(retry_error):
                        raise InstagramAuthError(str(retry_error)) from retry_error
                    logger.warning(f"Story download retry failed: {retry_error}")

            logger.warning(
                "Story download by URL failed",
                extra={
                    "username": self.username,
                    "proxy": self._redact_proxy(self.proxy),
                    "failure_class": failure_class,
                    "error": str(story_error),
                },
            )

        try:
            story_pk = self.client.story_pk_from_url(url)
            if story_pk:
                story_path = self.client.story_download(story_pk, folder=output_dir)
                if story_path and story_path.exists():
                    logger.info(f"Story downloaded by story_pk: {story_path}")
                    return InstagramDownloadResult(
                        file_paths=[story_path], fallback_path="story"
                    )
        except Exception as pk_error:
            if self._is_auth_error(pk_error):
                raise InstagramAuthError(str(pk_error)) from pk_error
            logger.warning(f"Story download by story_pk failed: {pk_error}")

        return None

    def download_video(
        self,
        url: str,
        output_dir: Path,
        *,
        media_pk: int | None = None,
        raw_item: dict | None = None,
    ) -> Optional[InstagramDownloadResult]:
        """Download video using raw direct URL, then native APIs, then yt-dlp."""
        self.last_failure_class = None
        self.last_failure_reason = None
        try:
            if media_pk is None:
                media_pk = int(self.client.media_pk_from_url(url))
            logger.info(f"Extracted media PK: {media_pk}")
            output_dir.mkdir(parents=True, exist_ok=True)

            if raw_item is None:
                raw_item = self._get_media_dict_raw(media_pk) or {}
            metadata = self._metadata_from_raw_item(raw_item)

            video_url = self._pick_video_url(raw_item) if raw_item else None
            if video_url:
                video_path = self._download_video_manually(video_url, media_pk, output_dir)
                if video_path:
                    logger.info(
                        "Video downloaded via raw direct URL",
                        extra={
                            "username": self.username,
                            "proxy": self._redact_proxy(self.proxy),
                            "failure_class": "none",
                        },
                    )
                    return InstagramDownloadResult(
                        file_paths=[video_path],
                        fallback_path="raw_direct",
                        metadata=metadata,
                        metadata_reused=True,
                    )

            video_path = self._download_video_native(media_pk, output_dir)
            if video_path:
                return InstagramDownloadResult(
                    file_paths=[video_path],
                    fallback_path="instagrapi_native",
                    metadata=metadata,
                    metadata_reused=bool(metadata),
                )

            video_path = self._download_with_ytdlp_first(url, media_pk, output_dir)
            if video_path:
                logger.info(f"Video downloaded via yt-dlp fallback: {video_path}")
                return InstagramDownloadResult(
                    file_paths=[video_path],
                    fallback_path="yt_dlp",
                    metadata=metadata,
                    metadata_reused=bool(metadata),
                )
            if self.last_failure_class == "auth_challenge":
                self.last_failure_class = None
                self.last_failure_reason = None

            logger.error("All download methods failed")
            return None

        except InstagramAuthError:
            raise
        except Exception as e:
            logger.error(f"Video download failed: {e}")
            self._record_failure(e)
            if self._is_auth_error(e):
                raise InstagramAuthError(str(e)) from e
            return None

    def _download_video_native(self, media_pk: int, output_dir: Path) -> Optional[Path]:
        """Download video through instagrapi native APIs with relogin handling."""
        try:
            video_path = self.client.video_download(media_pk)
            if video_path and video_path.exists():
                import shutil

                final_path = output_dir / video_path.name
                if video_path != final_path:
                    shutil.move(str(video_path), str(final_path))
                logger.info(f"Video downloaded: {final_path}")
                return final_path
        except Exception as download_error:
            failure_class = self._classify_instagram_error(download_error)
            self._record_failure(download_error)

            if self._is_auth_error(download_error):
                logger.warning("Session expired during download, attempting re-login...")
                if not self._relogin():
                    raise InstagramAuthError(str(download_error)) from download_error
                try:
                    video_path = self.client.video_download(media_pk, folder=output_dir)
                    if video_path and video_path.exists():
                        logger.info(f"Video downloaded after re-login: {video_path}")
                        return video_path
                except Exception as retry_error:
                    if self._is_auth_error(retry_error):
                        raise InstagramAuthError(str(retry_error)) from retry_error
                    logger.warning(f"Download retry failed after re-login: {retry_error}")

            logger.warning(
                "Standard video download failed",
                extra={
                    "username": self.username,
                    "proxy": self._redact_proxy(self.proxy),
                    "failure_class": failure_class,
                },
            )

        return None

    def _get_media_dict_raw(self, media_pk: int) -> Optional[dict]:
        """Get raw media dictionary from API, bypassing Pydantic validation."""
        try:
            endpoint = f"media/{media_pk}/info/"
            data = self.client.private_request(endpoint)

            if isinstance(data, dict) and data.get('message') == 'login_required':
                logger.warning("Session expired during raw media fetch, attempting re-login...")
                if self._relogin():
                    data = self.client.private_request(endpoint)
                else:
                    raise InstagramAuthError("login_required")

            if isinstance(data, dict) and 'items' in data:
                items = data.get('items', [])
                if items:
                    return items[0]
            return None
        except AccountSuspended as error:
            raise InstagramAuthError("account_suspended") from error
        except AttributeError as e:
            logger.warning(f"Raw media dict unavailable: {e}")
            return None
        except Exception as e:
            logger.warning(f"Failed to get raw media dict: {e}")
            if self._is_auth_error(e):
                raise InstagramAuthError(str(e)) from e
            return None

    @staticmethod
    def _safe_int(value) -> Optional[int]:
        """Convert an Instagram payload value to int when possible."""
        try:
            if value is None:
                return None
            return int(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _safe_float(value) -> Optional[float]:
        """Convert an Instagram payload value to float when possible."""
        try:
            if value is None:
                return None
            return float(value)
        except (TypeError, ValueError):
            return None

    def _metadata_from_raw_item(self, raw_item: dict) -> dict:
        """Extract reusable media metadata from a raw mobile API item."""
        if not isinstance(raw_item, dict) or not raw_item:
            return {}

        metadata: dict = {}
        caption = raw_item.get("caption")
        if isinstance(caption, dict):
            metadata["title"] = caption.get("text") or ""
        elif isinstance(caption, str):
            metadata["title"] = caption
        elif raw_item.get("caption_text") is not None:
            metadata["title"] = str(raw_item.get("caption_text") or "")

        duration = None
        for duration_key in (
            "video_duration",
            "duration",
            "playback_duration_secs",
        ):
            if raw_item.get(duration_key) is not None:
                duration = self._safe_float(raw_item.get(duration_key))
                break
        if duration is not None:
            metadata["duration"] = duration

        user = raw_item.get("user")
        if isinstance(user, dict):
            metadata["user"] = user.get("username") or user.get("pk") or "unknown"
        elif user is not None:
            metadata["user"] = str(user)

        pk = self._safe_int(raw_item.get("pk") or raw_item.get("id"))
        if pk is not None:
            metadata["pk"] = pk

        return metadata

    @staticmethod
    def _pick_video_url(item: dict) -> Optional[str]:
        """Pick the best direct video URL from a raw media item."""
        video_versions = item.get("video_versions")
        if isinstance(video_versions, list) and video_versions:
            candidates = [
                candidate
                for candidate in video_versions
                if isinstance(candidate, dict) and candidate.get("url")
            ]
            if candidates:
                best = max(
                    candidates,
                    key=lambda candidate: int(candidate.get("width") or 0)
                    * int(candidate.get("height") or 0),
                )
                return str(best["url"])
        video_url = item.get("video_url")
        if video_url:
            return str(video_url)
        return None

    @staticmethod
    def _pick_image_url(item: dict) -> Optional[str]:
        """Pick the best direct image URL from a raw media item."""
        image_versions = item.get("image_versions2")
        if isinstance(image_versions, dict):
            candidates = image_versions.get("candidates")
            if isinstance(candidates, list) and candidates:
                parsed_candidates = [
                    candidate
                    for candidate in candidates
                    if isinstance(candidate, dict) and candidate.get("url")
                ]
                if parsed_candidates:
                    best = max(
                        parsed_candidates,
                        key=lambda candidate: int(candidate.get("width") or 0)
                        * int(candidate.get("height") or 0),
                    )
                    return str(best["url"])
        thumbnail_url = item.get("thumbnail_url")
        if thumbnail_url:
            return str(thumbnail_url)
        return None

    def get_media_info(self, url: str) -> Optional[dict]:
        """Get media information for video/reel content."""
        try:
            media_pk = int(self.client.media_pk_from_url(url))
            fallback_info = {
                'title': '',
                'duration': 0,
                'user': 'unknown',
                'pk': media_pk
            }

            # Try different methods in order of preference
            # 1. Try the standard media_info first
            try:
                media_info = self.client.media_info(media_pk)
                return {
                    'title': media_info.caption_text or '',
                    'duration': getattr(media_info, 'video_duration', 0),
                    'user': media_info.user.username,
                    'pk': media_pk
                }
            except Exception as validation_error:
                if self._is_auth_error(validation_error):
                    logger.warning("Session expired, attempting re-login...")
                    if self._relogin():
                        # Retry after successful re-login
                        try:
                            media_info = self.client.media_info(media_pk)
                            return {
                                'title': media_info.caption_text or '',
                                'duration': getattr(media_info, 'video_duration', 0),
                                'user': media_info.user.username,
                                'pk': media_pk
                            }
                        except Exception:
                            pass  # Continue to fallbacks
                    else:
                        raise InstagramAuthError(str(validation_error)) from validation_error

                logger.warning(f"Standard media_info failed (likely Pydantic validation): {validation_error}")

            # 2. Try mobile API directly
            try:
                media_info = self.client.media_info_v1(media_pk)
                return {
                    'title': media_info.caption_text or '',
                    'duration': getattr(media_info, 'video_duration', 0),
                    'user': media_info.user.username,
                    'pk': media_pk
                }
            except Exception as v1_error:
                if self._is_auth_error(v1_error):
                    raise InstagramAuthError(str(v1_error)) from v1_error
                logger.warning(f"Mobile API media_info failed: {v1_error}")

            # 3. Last resort: Use oEmbed for basic info (with validation fix)
            try:
                oembed_data = self._get_oembed_safe(url)
                if oembed_data:
                    return {
                        'title': oembed_data.get('title', ''),
                        'duration': 0,
                        'user': oembed_data.get('author_name', 'unknown'),
                        'pk': media_pk
                    }
            except Exception as oembed_error:
                logger.warning(f"oEmbed fallback failed: {oembed_error}")

            # 4. Final fallback - minimal info for download attempt
            logger.info("Using minimal fallback info")
            return fallback_info
        except InstagramAuthError:
            raise
        except Exception as e:
            logger.error(f"Failed to get media info: {e}")
            return None

    def _relogin(self) -> bool:
        """Attempt to re-login when session expires."""
        try:
            logger.info("Attempting to re-login due to session expiration...")
            session = self._load_session_into_client()
            if not session and self._session_settings:
                self._apply_session_to_client(self._session_settings)

            success = self._perform_login()
            if success:
                logger.info("Re-login successful, session refreshed")
                return True

            logger.error("Re-login failed")
            return False

        except Exception as e:
            logger.error(f"Re-login failed: {e}")
            return False

    def _get_oembed_safe(self, url: str) -> Optional[dict]:
        """Get oEmbed data with safe handling of missing fields."""
        try:
            # Make direct API call to avoid Pydantic validation
            endpoint = f"oembed/?url={url}"
            data = self.client.private_request(endpoint)

            if isinstance(data, dict):
                # Return raw dictionary, letting caller handle missing fields
                return data
            else:
                logger.warning(f"Unexpected oEmbed response format: {type(data)}")
                return None

        except Exception as e:
            logger.warning(f"Safe oEmbed request failed: {e}")
            return None

    def _download_without_metadata(self, media_pk: int, output_dir: Path) -> Optional[Path]:
        """Try to download by constructing direct video URLs or using external tools."""
        try:
            # First, try constructing common Instagram video URL patterns
            # These are educated guesses based on Instagram's CDN structure
            possible_urls = [
                f"https://scontent.cdninstagram.com/v/t50.{media_pk}.mp4",
                f"https://scontent-ams4-1.cdninstagram.com/v/t50.{media_pk}.mp4",
                f"https://instagram.fams4-1.fna.fbcdn.net/v/t50.{media_pk}.mp4",
            ]

            for i, test_url in enumerate(possible_urls):
                try:
                    logger.info(f"Trying constructed URL {i+1}/{len(possible_urls)}: {test_url[:80]}...")
                    video_path = self._download_video_manually(test_url, media_pk, output_dir)
                    if video_path and video_path.exists() and video_path.stat().st_size > 1000:  # At least 1KB
                        return video_path
                except Exception:
                    continue

            # If constructed URLs don't work, try yt-dlp as external fallback
            logger.info("Trying external download with yt-dlp...")
            video_path = self._download_with_ytdlp(media_pk, output_dir)
            if video_path:
                return video_path

            logger.warning("No download methods worked")
            return None

        except Exception as e:
            logger.warning(f"Download without metadata failed: {e}")
            return None

    def _download_with_ytdlp_first(self, url: str, media_pk: int, output_dir: Path) -> Optional[Path]:
        """Try downloading with yt-dlp using the original URL."""
        try:
            import subprocess

            logger.info(f"Trying yt-dlp download from original URL: {url}")

            # Use yt-dlp to download directly
            output_file = output_dir / f"video_{media_pk}.mp4"

            cmd = [
                sys.executable,
                "-m",
                "yt_dlp",
                "--no-warnings",
                "-o", str(output_file),
                "--no-playlist",
                "--format", "best[ext=mp4]/best",
                "--quiet",
                "--user-agent", self.client.user_agent,
                url
            ]

            # Add proxy if available
            if self.proxy:
                cmd.extend(["--proxy", self.proxy])

            # Add cookies if available
            if hasattr(self.client, 'cookie_jar') and self.client.cookie_jar:
                cookie_string = "; ".join([f"{k}={v}" for k, v in self.client.cookie_jar.items()])
                cmd.extend(["--add-header", f"Cookie: {cookie_string}"])

            # Run yt-dlp
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=settings.IG_FALLBACK_YTDLP_TIMEOUT_SECONDS,
            )

            if result.returncode == 0 and output_file.exists() and output_file.stat().st_size > 1000:
                logger.info(f"yt-dlp successfully downloaded video: {output_file}")
                return output_file
            else:
                if result.stderr:
                    self._record_failure("yt-dlp download failed")
                    logger.warning(
                        "yt-dlp download failed",
                        extra={"return_code": result.returncode},
                    )
                if output_file.exists():
                    output_file.unlink()
                return None

        except subprocess.TimeoutExpired:
            logger.warning("yt-dlp timed out")
            return None
        except FileNotFoundError:
            logger.warning("yt-dlp not installed")
            return None
        except Exception as e:
            logger.warning(f"yt-dlp download failed: {e}")
            return None

    def _download_with_ytdlp(self, media_pk: int, output_dir: Path) -> Optional[Path]:
        """Try downloading with yt-dlp as a final fallback."""
        try:
            import subprocess
            import json

            # Construct Instagram URL from media PK
            # We need to reverse-engineer the shortcode from PK
            # This is a simplified approach - in reality, the conversion is more complex
            instagram_url = f"https://www.instagram.com/p/{self._pk_to_shortcode(media_pk)}/"

            logger.info(f"Trying yt-dlp download from: {instagram_url}")

            # Use yt-dlp to download
            output_template = str(output_dir / f"video_{media_pk}.%(ext)s")

            cmd = [
                sys.executable,
                "-m",
                "yt_dlp",
                "--no-warnings",
                "--extract-flat",
                "--print", "url",
                instagram_url
            ]

            # First, try to get the direct URL
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)

            if result.returncode == 0 and result.stdout.strip():
                video_url = result.stdout.strip()
                # Ensure video_url is a string and safely slice it
                if isinstance(video_url, str) and video_url:
                    logger.info(f"yt-dlp found video URL: {video_url[:100]}...")
                    # Download the video manually using the URL
                    return self._download_video_manually(video_url, media_pk, output_dir)
                else:
                    logger.warning(f"Invalid video URL from yt-dlp: {type(video_url)}")
                    return None
            else:
                logger.warning(
                    "yt-dlp URL extraction failed",
                    extra={"return_code": result.returncode},
                )
                return None

        except subprocess.TimeoutExpired:
            logger.warning("yt-dlp timed out")
            return None
        except ImportError:
            logger.warning("subprocess not available")
            return None
        except FileNotFoundError:
            logger.warning("yt-dlp not installed")
            return None
        except Exception as e:
            logger.warning(f"yt-dlp download failed: {e}")
            return None

    def _pk_to_shortcode(self, media_pk: int) -> str:
        """Convert media PK to Instagram shortcode (simplified version)."""
        # This is a simplified base64-like conversion
        # The actual Instagram algorithm is more complex
        import string

        # Ensure media_pk is an integer
        try:
            media_pk = int(media_pk)
        except (ValueError, TypeError):
            logger.warning(f"Invalid media_pk type: {type(media_pk)}, value: {media_pk}")
            return 'A'

        if media_pk <= 0:
            return 'A'

        alphabet = string.ascii_letters + string.digits + '-_'
        shortcode = ''

        while media_pk > 0:
            remainder = media_pk % 64
            shortcode = alphabet[remainder] + shortcode
            media_pk = media_pk // 64

        return shortcode or 'A'

    def _download_video_manually(self, video_url: str, media_pk: int, output_dir: Path) -> Optional[Path]:
        """Download video manually using requests, bypassing instagrapi."""
        try:
            import requests

            output_dir.mkdir(parents=True, exist_ok=True)
            output_file = output_dir / f"video_{media_pk}.mp4"

            logger.info(f"Manually downloading video from: {video_url[:100]}...")

            # Use the same headers and session as the Instagram client
            headers = {
                'User-Agent': self.client.user_agent,
                'Accept': '*/*',
                'Accept-Language': 'en-US,en;q=0.9',
                'Accept-Encoding': 'gzip, deflate, br',
                'Connection': 'keep-alive',
                'Origin': 'https://www.instagram.com',
                'Referer': 'https://www.instagram.com/',
                'Sec-Fetch-Dest': 'video',
                'Sec-Fetch-Mode': 'no-cors',
                'Sec-Fetch-Site': 'same-origin',
            }

            # Add cookies from Instagram session
            if hasattr(self.client, 'cookie_jar'):
                headers['Cookie'] = '; '.join([f'{k}={v}' for k, v in self.client.cookie_jar.items()])

            # Use requests with proper proxy and headers
            response = requests.get(video_url, headers=headers, stream=True, timeout=30, 
                                  proxies={'http': self.proxy, 'https': self.proxy} if self.proxy else None)

            response.raise_for_status()

            # Check if we got video content
            content_type = response.headers.get('content-type', '')
            if not content_type.startswith('video/'):
                logger.warning(f"Unexpected content type: {content_type}")

            # Download the video
            with open(output_file, 'wb') as f:
                for chunk in response.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)

            # Verify the download
            if output_file.exists() and output_file.stat().st_size > 1000:  # At least 1KB
                logger.info(f"Successfully downloaded video: {output_file}")
                return output_file
            else:
                logger.warning("Downloaded file is too small or doesn't exist")
                if output_file.exists():
                    output_file.unlink()
                return None

        except Exception as e:
            logger.warning(f"Manual video download failed: {e}")
            if 'output_file' in locals() and output_file.exists():
                try:
                    output_file.unlink()
                except:
                    pass
            return None 

    def _load_session_into_client(self) -> Optional[dict]:
        """Load and apply stored session settings."""
        if not self.session_file.exists():
            return None

        try:
            session = self.client.load_settings(self.session_file)
        except Exception as exc:
            logger.warning(f"Failed to load session settings: {exc}")
            return None

        if not session:
            return None

        self._apply_session_to_client(session)
        self._session_settings = session
        return session

    def _apply_session_to_client(self, session: dict) -> None:
        """Apply stored session details to the current client instance."""
        try:
            self.client.set_settings(session)
        except Exception as exc:
            logger.warning(f"Failed to apply settings directly: {exc}")
            self.client.settings = session

        uuids = session.get("uuids")
        if uuids:
            try:
                self.client.set_uuids(uuids)
            except Exception as exc:
                logger.debug(f"Failed to set UUIDs via helper: {exc}")
                self.client.uuid = uuids.get("uuid")

        device_settings = session.get("device_settings")
        if device_settings:
            if hasattr(self.client, "set_device"):
                try:
                    self.client.set_device(device_settings)
                except Exception:
                    self.client.device_settings = device_settings
            else:
                self.client.device_settings = device_settings

        authorization = session.get("authorization_data")
        if authorization:
            self.client.authorization_data = authorization

    def _persist_session(self) -> None:
        """Persist the current client session to disk."""
        try:
            settings_data = self.client.get_settings()
            self._session_settings = settings_data
            self.session_file.parent.mkdir(parents=True, exist_ok=True)
            self.client.dump_settings(self.session_file)
        except Exception as exc:
            logger.warning(f"Failed to persist session settings: {exc}")

    def _perform_login(self) -> bool:
        """Execute login sequence and persist session."""
        verification_code = self._generate_two_factor_code()

        success = self.client.login(
            self.username,
            self.password,
            verification_code=verification_code,
        )

        if success:
            self._persist_session()
            return True

        return False

    def _is_session_valid(self) -> bool:
        """Check whether the currently loaded session is still valid."""
        try:
            self.client.get_timeline_feed()
            return True
        except AccountSuspended:
            raise
        except LoginRequired:
            return False
        except PleaseWaitFewMinutes as exc:
            logger.error(f"Rate limited while validating session: {exc}")
            raise
        except ClientError as exc:
            logger.warning(f"Session validation returned client error: {exc}")
            return False
        except Exception as exc:
            logger.warning(f"Session validation failed: {exc}")
            return False

    def _generate_two_factor_code(self) -> Optional[str]:
        """Generate a TOTP code if a secret is configured."""
        if not self.totp_secret or not self.totp_secret.strip():
            return None

        try:
            import pyotp

            totp = pyotp.TOTP(self.totp_secret.strip())
            code = totp.now()
            logger.info("Using TOTP for 2FA")
            return code
        except Exception as exc:
            logger.warning(f"Failed to generate TOTP code: {exc}")
            return None
