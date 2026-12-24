"""Bright Data's Instagram collect-by-URL API. One submission per attempt."""

from __future__ import annotations

import json
import re
import time
from typing import Any
from urllib.parse import urlsplit

import requests

from ..config.settings import settings
from .download_models import DownloadError, InstagramMediaUnavailable
from .instagram_fast_extractor import ExtractedMedia
from .instagram_rate_limit import BrightDataRateLimit

_API = "https://api.brightdata.com/datasets/v3"
_DATASETS = {"reel": "gd_lyclm20il4r5helnj", "p": "gd_lk5ns7kz21pck8jpis"}
_MAX_RESPONSE = 4 * 1024 * 1024


def _request(session, method, path, deadline, **kwargs):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    with session.request(
        method,
        _API + path,
        timeout=(min(5, remaining), remaining),
        allow_redirects=False,
        stream=True,
        **kwargs,
    ) as response:
        if response.status_code == 429:
            raise BrightDataRateLimit.from_response("brightdata", response)
        if response.status_code not in (200, 202):
            raise DownloadError(f"Bright Data returned HTTP {response.status_code}")
        body = bytearray()
        for chunk in response.iter_content(65536):
            if time.monotonic() >= deadline:
                raise TimeoutError
            if len(body) + len(chunk) > _MAX_RESPONSE:
                raise DownloadError("Bright Data response too large")
            body.extend(chunk)
        return (
            response.status_code,
            json.loads(body),
            response.headers.get("Retry-After"),
        )


def _collect(session, url: str, dataset: str, deadline: float):
    status, data, delay = _request(
        session,
        "POST",
        "/scrape",
        deadline,
        params={"dataset_id": dataset, "format": "json", "include_errors": "true"},
        json={"input": [{"url": url}]},
    )
    if status == 200:
        return data

    # Long-running synchronous requests are converted to snapshots. Reuse the
    # job ID instead of submitting another potentially billable collection.
    snapshot = data.get("snapshot_id") if isinstance(data, dict) else None
    if not isinstance(snapshot, str) or not re.fullmatch(
        r"sd_[A-Za-z0-9_-]+", snapshot
    ):
        raise DownloadError("Invalid Bright Data snapshot")
    while True:
        wait = max(1, int(delay)) if delay and delay.isdecimal() else 10
        if time.monotonic() + wait >= deadline:
            raise TimeoutError
        time.sleep(wait)
        _, progress, delay = _request(session, "GET", f"/progress/{snapshot}", deadline)
        state = progress.get("status") if isinstance(progress, dict) else None
        if state == "ready":
            _, records, _ = _request(
                session,
                "GET",
                f"/snapshot/{snapshot}",
                deadline,
                params={"format": "json"},
            )
            return records
        if state not in ("starting", "pending", "running", "building"):
            raise DownloadError("Bright Data snapshot failed")


def _post_media(record: dict[str, Any]) -> list[ExtractedMedia]:
    content = record.get("post_content")
    if content:
        if not isinstance(content, list) or not all(
            isinstance(v, dict) for v in content
        ):
            raise ValueError
        if any("index" in v for v in content):
            content = sorted(content, key=lambda v: int(v["index"]))
        items = []
        for node in content:
            kind = str(node.get("type")).lower()
            if kind == "video":
                items.append(ExtractedMedia(node["url"], "video"))
            elif kind in ("photo", "image"):
                items.append(ExtractedMedia(node["url"], "photo"))
            else:
                raise ValueError
        return items

    # Separate photo and video lists cannot establish mixed carousel order.
    videos = record.get("videos")
    photos = record.get("photos")
    if videos and photos:
        raise ValueError
    urls = videos or photos
    if isinstance(urls, list) and urls:
        return [ExtractedMedia(url, "video" if videos else "photo") for url in urls]
    raise ValueError


def resolve_brightdata_post(url: str) -> tuple[str, list[ExtractedMedia]]:
    """Fetch one canonical post. Never return the API session to the CDN client."""
    key = settings.BRIGHTDATA_API_KEY
    if not key:
        raise DownloadError("Bright Data key unavailable")
    route, shortcode = urlsplit(url).path.strip("/").split("/")
    deadline = time.monotonic() + settings.BRIGHTDATA_TIMEOUT_SECONDS
    try:
        with requests.Session() as session:
            session.trust_env = False
            session.headers["Authorization"] = f"Bearer {key.get_secret_value()}"
            records = _collect(session, url, _DATASETS[route], deadline)
        if not isinstance(records, list) or len(records) != 1:
            raise ValueError
        record = records[0]
        # A completed collection can contain a per-URL error. Never forward
        # provider text, which can contain the original link or account data.
        if isinstance(record, dict) and record.get("error_code") == "dead_page":
            raise InstagramMediaUnavailable()
        if (
            not isinstance(record, dict)
            or record.get("error")
            or record.get("error_code")
        ):
            raise ValueError
        if record.get("shortcode") and record["shortcode"] != shortcode:
            raise ValueError
        if (
            record.get("url")
            and urlsplit(record["url"]).path.rstrip("/").split("/")[-1] != shortcode
        ):
            raise ValueError
        caption = record.get("description") or ""
        if not isinstance(caption, str):
            raise ValueError
        if route == "p" and record.get("post_content"):
            return caption, _post_media(record)
        if record.get("video_url"):
            return caption, [ExtractedMedia(record["video_url"], "video")]
        if route == "reel":
            raise ValueError
        return caption, _post_media(record)
    except (requests.Timeout, TimeoutError):
        raise DownloadError("Bright Data timed out") from None
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError):
        # Neither exception text nor provider responses are safe to expose.
        raise DownloadError("Bright Data returned no usable media") from None
