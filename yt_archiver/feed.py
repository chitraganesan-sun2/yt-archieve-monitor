"""YouTube RSS (Atom) feed fetching, parsing and channel-ID resolution."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from datetime import datetime

from .http import PermanentError, TransientError

NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
    "media": "http://search.yahoo.com/mrss/",
}

CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")


@dataclass
class Video:
    video_id: str
    title: str
    description: str
    published: str          # ISO-8601 with offset, as given by YouTube
    updated: str
    url: str
    channel_id: str
    author: str
    thumbnail: str

    @property
    def published_dt(self) -> datetime:
        return datetime.fromisoformat(self.published.replace("Z", "+00:00"))

    def to_dict(self) -> dict:
        return asdict(self)


def feed_url(channel_id: str) -> str:
    return f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"


def _text(el, path: str) -> str:
    found = el.find(path, NS)
    return (found.text or "").strip() if found is not None and found.text else ""


def parse_feed(xml_bytes: bytes) -> list[Video]:
    """Parse a YouTube channel Atom feed into Video records (newest first, as served)."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as e:
        # A truncated/garbled response is usually a transport hiccup.
        raise TransientError(f"Feed is not valid XML: {e}") from e
    if root.tag != f"{{{NS['atom']}}}feed":
        raise PermanentError(f"Unexpected feed root element: {root.tag}")

    videos: list[Video] = []
    for entry in root.findall("atom:entry", NS):
        vid = _text(entry, "yt:videoId")
        if not vid:
            continue
        link = entry.find("atom:link[@rel='alternate']", NS)
        url = link.get("href") if link is not None else f"https://www.youtube.com/watch?v={vid}"
        thumb = entry.find("media:group/media:thumbnail", NS)
        videos.append(Video(
            video_id=vid,
            title=_text(entry, "atom:title") or _text(entry, "media:group/media:title"),
            description=_text(entry, "media:group/media:description"),
            published=_text(entry, "atom:published"),
            updated=_text(entry, "atom:updated"),
            url=url,
            channel_id=_text(entry, "yt:channelId"),
            author=_text(entry, "atom:author/atom:name"),
            thumbnail=thumb.get("url", "") if thumb is not None else "",
        ))
    return videos


_ID_PATTERNS = [
    re.compile(r'"externalId"\s*:\s*"(UC[A-Za-z0-9_-]{22})"'),
    re.compile(r'<link[^>]+rel="canonical"[^>]+href="https://www\.youtube\.com/channel/(UC[A-Za-z0-9_-]{22})"'),
    re.compile(r'<meta[^>]+itemprop="(?:identifier|channelId)"[^>]+content="(UC[A-Za-z0-9_-]{22})"'),
    re.compile(r'feeds/videos\.xml\?channel_id=(UC[A-Za-z0-9_-]{22})'),
]


def extract_channel_id(html: str) -> str:
    """Find the channel's own ID in a channel page (handle URL). Ignores IDs of other channels."""
    for pat in _ID_PATTERNS:
        m = pat.search(html)
        if m:
            return m.group(1)
    raise PermanentError("Could not find channel ID in channel page; set channel.channel_id in config.yaml")
