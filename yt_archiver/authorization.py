"""Decides whether a video may be downloaded, and from where.

Policy: a video file is only ever fetched from a source the creator has explicitly authorized
(a grant you record in config.yaml after getting permission, or a manifest the creator publishes).
YouTube / Google video hosts are always refused - this tool never scrapes or rips from YouTube.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from urllib.parse import urlparse

import requests

from . import http
from .config import Config

log = logging.getLogger(__name__)

BLOCKED_HOST_SUFFIXES = (
    "youtube.com", "youtu.be", "youtube-nocookie.com", "googlevideo.com", "ytimg.com", "ggpht.com",
)


class AuthorizationError(http.PermanentError):
    pass


@dataclass
class Grant:
    video_id: str
    url: str
    source: str               # "config" | "manifest"
    sha256: str = ""
    filename: str = ""
    license: str = ""
    note: str = ""


def _host_blocked(host: str) -> bool:
    host = host.lower().rstrip(".")
    return any(host == s or host.endswith("." + s) for s in BLOCKED_HOST_SUFFIXES)


def validate_source_url(url: str, cfg: Config) -> None:
    p = urlparse(url)
    if p.scheme != "https" and not (cfg.allow_insecure_http and p.scheme == "http"):
        raise AuthorizationError(f"Authorized source must be https: {url}")
    if not p.hostname:
        raise AuthorizationError(f"Authorized source has no host: {url}")
    if _host_blocked(p.hostname):
        raise AuthorizationError(
            f"Refusing to download from YouTube/Google video host ({p.hostname}). "
            "Downloads must come from a source the creator provides.")
    if cfg.allowed_hosts and p.hostname.lower() not in [h.lower() for h in cfg.allowed_hosts]:
        raise AuthorizationError(f"Host {p.hostname} not in authorization.allowed_hosts")


class Authorizer:
    def __init__(self, cfg: Config, session: requests.Session):
        self.cfg = cfg
        self.session = session
        self._manifest: dict | None = None

    def _load_manifest(self) -> dict:
        if self._manifest is None:
            if not self.cfg.manifest_url:
                self._manifest = {}
            else:
                r = http.get(self.session, self.cfg.manifest_url, retries=self.cfg.http_retries,
                             timeout=self.cfg.http_timeout, backoff=self.cfg.http_backoff)
                try:
                    data = r.json()
                except ValueError as e:
                    raise http.TransientError(f"Authorization manifest is not valid JSON: {e}") from e
                self._manifest = data.get("videos", {}) if isinstance(data, dict) else {}
        return self._manifest

    def lookup(self, video_id: str) -> Grant | None:
        """Return a validated Grant, or None if the creator has not authorized this video."""
        entry, source = self.cfg.grants.get(video_id), "config"
        if entry is None:
            entry, source = self._load_manifest().get(video_id), "manifest"
        if entry is None:
            return None
        if isinstance(entry, str):
            entry = {"url": entry}
        url = entry.get("url", "")
        validate_source_url(url, self.cfg)
        return Grant(video_id=video_id, url=url, source=source, sha256=entry.get("sha256", ""),
                     filename=entry.get("filename", ""), license=entry.get("license", ""),
                     note=entry.get("note", ""))
