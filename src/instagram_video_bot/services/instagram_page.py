"""Read the requested post from Instagram's anonymous, server-rendered HTML."""

from __future__ import annotations

import json
import re
from html.parser import HTMLParser

_CDN = re.compile(
    r"https://(?:[a-z0-9-]+\.)*(?:cdninstagram\.com|fbcdn\.net)(?::443)?/[^\s\\]+",
    re.IGNORECASE | re.ASCII,
)
MAX_PAGE_BYTES = 4 * 1024 * 1024


def is_instagram_cdn_url(url: object) -> bool:
    return isinstance(url, str) and bool(_CDN.fullmatch(url))


def _media_nodes(root):
    """Walk query results, never arbitrary media-looking objects on the page."""
    stack = [root]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(reversed(node))
        elif isinstance(node, dict):
            stack.extend(reversed(node.values()))
            media = node
            for field in (
                "__bbox",
                "result",
                "data",
                "xig_polaris_media",
                "if_not_gated_logged_out",
            ):
                if not isinstance(media, dict):
                    break
                media = media.get(field)
            if isinstance(media, dict):
                yield media


def _complete(item: dict) -> bool:
    user = item.get("user")
    if isinstance(user, dict) and user.get("is_private"):
        return False
    if item.get("media_type") == 8:
        parts = item.get("carousel_media")
        return (
            isinstance(parts, list)
            and 1 <= len(parts) <= 20
            and type(item.get("carousel_media_count")) is int
            and item["carousel_media_count"] == len(parts)
            and all(
                isinstance(part, dict) and part.get("media_type") in (1, 2)
                for part in parts
            )
        )
    return (
        item.get("media_type") in (1, 2)
        and not item.get("carousel_media")
        and not item.get("carousel_media_count")
        and item.get("product_type") != "carousel_container"
    )


class _PostPage(HTMLParser):
    def __init__(self, shortcode: str):
        super().__init__()
        self.shortcode = shortcode
        self.item = None
        self.read_json = False

    def handle_starttag(self, tag, attrs):
        self.read_json = (
            tag == "script" and dict(attrs).get("type") == "application/json"
        )

    def handle_endtag(self, tag):
        self.read_json = False

    def handle_data(self, data):
        if (
            not self.read_json
            or self.item is not None
            or '"xig_polaris_media"' not in data
        ):
            return
        try:
            blob = json.loads(data)
        except (ValueError, RecursionError):
            return
        for item in _media_nodes(blob):
            if item.get("code") == self.shortcode and _complete(item):
                self.item = item
                return


def public_page_item(body: bytes, shortcode: str) -> dict:
    parser = _PostPage(shortcode)
    parser.feed(body.decode("utf-8"))
    parser.close()
    return parser.item or {}
