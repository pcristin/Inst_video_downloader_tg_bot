"""Account-free Instagram providers with one bounded, credential-free CDN path."""

from __future__ import annotations

import json
import re
from pathlib import Path
from time import perf_counter
from urllib.parse import urlsplit

import requests
from PIL import Image

from ..config.settings import settings
from .download_models import DownloadError, MediaItem, VideoInfo
from .instagram_brightdata import resolve_brightdata_post
from .instagram_fast_extractor import ExtractedMedia, InstagramFastExtractor
from .instagram_rate_limit import InstagramPublicRateLimit
from .media_metadata import probe_video_metadata
from .request_parser import RequestParser
from .telegram_media_files import effective_upload_limit_bytes

_POST = re.compile(
    r"/(?:(?!(?:share|stories)/)[A-Za-z0-9_.]+/)?(p|reel|reels|tv)/([A-Za-z0-9_-]+)/?",
    re.IGNORECASE | re.ASCII,
)
_CDN = re.compile(
    r"https://(?:[a-z0-9-]+\.)*(?:cdninstagram\.com|fbcdn\.net)(?::443)?/[^\s\\]+",
    re.IGNORECASE | re.ASCII,
)


def public_post_url(url: str) -> str | None:
    """Only send the canonical Instagram route and shortcode to a provider."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if (
        parts.scheme not in ("http", "https")
        or parts.netloc.lower() not in RequestParser.INSTAGRAM_HOSTS
    ):
        return None
    match = _POST.fullmatch(parts.path)
    if not match:
        return None
    route = "p" if match[1].lower() == "p" else "reel"
    return f"https://www.instagram.com/{route}/{match[2]}/"


def is_instagram_cdn_url(url: object) -> bool:
    return isinstance(url, str) and bool(_CDN.fullmatch(url))


def _download_item(
    session, source: ExtractedMedia, path: Path, caption: str
) -> MediaItem:
    limit = effective_upload_limit_bytes(
        settings.TELEGRAM_LOCAL_MODE, settings.TELEGRAM_MAX_UPLOAD_BYTES
    )
    if settings.IG_PUBLIC_MAX_SOURCE_BYTES > 0:
        limit = min(limit, settings.IG_PUBLIC_MAX_SOURCE_BYTES)

    with session.get(
        source.url,
        stream=True,
        allow_redirects=False,
        timeout=(settings.IG_FAST_TIMEOUT_CONNECT, settings.IG_FAST_TIMEOUT_READ),
    ) as response:
        if response.status_code == 429:
            raise InstagramPublicRateLimit(response.headers.get("Retry-After"))
        if response.status_code != 200:
            raise DownloadError("Instagram media transfer failed")
        length = int(response.headers.get("Content-Length", 0))
        if length > limit:
            raise DownloadError("Media file is too large")
        size = 0
        with path.open("xb") as output:
            for chunk in response.iter_content(65536):
                size += len(chunk)
                if size > limit:
                    raise DownloadError("Media file is too large")
                output.write(chunk)
        if not size or (length and length != size):
            raise DownloadError("Incomplete Instagram media")

    item = MediaItem(path, source.media_type, caption=caption or None)
    if source.media_type == "video":
        with path.open("rb") as file:
            if file.read(8)[4:] != b"ftyp":
                raise DownloadError("Invalid Instagram video")
        metadata = probe_video_metadata(path)
        if not metadata.width or not metadata.height:
            raise DownloadError("Unplayable Instagram video")
        item.width, item.height, item.duration = (
            metadata.width,
            metadata.height,
            metadata.duration,
        )
    else:
        with Image.open(path, formats=["JPEG", "PNG", "WEBP"]) as image:
            item.width, item.height = image.size
            extension = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}[image.format]
            image.verify()
        item.file_path = path.rename(path.with_suffix(extension))
    return item


def download_public_post(provider: str, url: str, output_dir: Path) -> VideoInfo:
    """Run inside a provider worker. Never send account or API credentials to media URLs."""
    canonical = public_post_url(url)
    if not canonical:
        raise DownloadError("Unsupported Instagram post URL")
    shortcode = canonical.rstrip("/").rsplit("/", 1)[-1]
    started = perf_counter()
    timings = None
    try:
        if provider == "cobalt":
            extractor = InstagramFastExtractor(
                public_only=True,
                metadata_timeout=(
                    settings.IG_FAST_METADATA_TIMEOUT_CONNECT_SECONDS,
                    settings.IG_FAST_METADATA_TIMEOUT_READ_SECONDS,
                ),
            )
            with extractor.session:
                caption, sources = extractor.resolve_public_post(shortcode)
            timings = json.dumps(extractor.last_endpoint_timings)
        elif provider == "brightdata":
            caption, sources = resolve_brightdata_post(canonical)
        else:
            raise DownloadError("Unsupported Instagram provider")

        if not 1 <= len(sources) <= 20 or not all(
            is_instagram_cdn_url(s.url) for s in sources
        ):
            raise DownloadError("Invalid Instagram media sources")
        if "/reel/" in canonical and sources[0].media_type != "video":
            raise DownloadError("Missing Instagram Reel video")

        resolved = perf_counter()
        items = []
        with requests.Session() as session:
            session.trust_env = False
            session.headers.update(
                {"Referer": "https://www.instagram.com/", "Accept-Encoding": "identity"}
            )
            for index, source in enumerate(sources):
                suffix = ".mp4" if source.media_type == "video" else ".image"
                path = output_dir / f"instagram_{shortcode}_{index}{suffix}"
                items.append(_download_item(session, source, path, caption))
    except (requests.Timeout, TimeoutError):
        raise DownloadError("Instagram media timed out") from None
    except (
        requests.RequestException,
        OSError,
        ValueError,
        TypeError,
        Image.DecompressionBombError,
    ):
        raise DownloadError("Invalid Instagram media response") from None

    return VideoInfo(
        file_path=items[0].file_path,
        title=caption,
        description=caption,
        duration=items[0].duration,
        media_items=items,
        primary_media_type=items[0].media_type,
        instagram_success_path=provider,
        instagram_fast_endpoint_timings_json=timings,
        provider_extraction_ms=round((resolved - started) * 1000),
        provider_download_ms=round((perf_counter() - resolved) * 1000),
    )
