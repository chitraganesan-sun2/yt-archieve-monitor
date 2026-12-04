"""Byte-for-byte download of an authorized original file, with integrity checks."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse

import requests

from . import http
from .authorization import Grant
from .config import Config

log = logging.getLogger(__name__)

_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_name(name: str, fallback: str, max_len: int = 120) -> str:
    """Make a string safe as a file/folder name on Windows, macOS, Linux and cloud drives."""
    name = _BAD.sub(" ", name or "")
    name = re.sub(r"\s+", " ", name).strip().rstrip(". ")
    if len(name) > max_len:
        name = name[:max_len].rstrip(". ")
    if not name or name.upper() in {"CON", "PRN", "AUX", "NUL"}:
        name = fallback
    return name


@dataclass
class DownloadResult:
    path: Path
    size: int
    sha256: str
    content_type: str


def _filename_for(grant: Grant, resp: requests.Response) -> str:
    if grant.filename:
        return safe_name(grant.filename, f"{grant.video_id}.mp4")
    cd = resp.headers.get("Content-Disposition", "")
    m = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)\"?", cd)
    if m:
        return safe_name(unquote(m.group(1)), f"{grant.video_id}.mp4")
    base = os.path.basename(unquote(urlparse(resp.url or grant.url).path))
    if base and "." in base:
        return safe_name(base, f"{grant.video_id}.mp4")
    return f"{grant.video_id}.mp4"


def download(session: requests.Session, grant: Grant, dest_dir: Path, cfg: Config,
             chunk_size: int = 1 << 20) -> DownloadResult:
    resp = http.get(session, grant.url, retries=cfg.http_retries, timeout=cfg.http_timeout,
                    backoff=cfg.http_backoff, stream=True)
    ctype = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
    if ctype in ("text/html", "application/xhtml+xml"):
        resp.close()
        raise http.PermanentError(
            f"Authorized source returned a web page, not a video file ({grant.url}). "
            "The link probably needs to be a direct-download link.")
    dest_dir.mkdir(parents=True, exist_ok=True)
    final = dest_dir / _filename_for(grant, resp)
    part = final.with_name(final.name + ".part")
    h, size = hashlib.sha256(), 0
    try:
        with open(part, "wb") as f:
            for chunk in resp.iter_content(chunk_size):
                if chunk:
                    f.write(chunk)
                    h.update(chunk)
                    size += len(chunk)
    except (requests.exceptions.ChunkedEncodingError, requests.ConnectionError, requests.Timeout) as e:
        part.unlink(missing_ok=True)
        raise http.TransientError(f"Download interrupted: {e}") from e
    finally:
        resp.close()

    expected_len = resp.headers.get("Content-Length")
    if expected_len and resp.headers.get("Content-Encoding") in (None, "", "identity") and int(expected_len) != size:
        part.unlink(missing_ok=True)
        raise http.TransientError(f"Incomplete download: got {size} of {expected_len} bytes")
    digest = h.hexdigest()
    if grant.sha256 and grant.sha256.lower() != digest:
        part.unlink(missing_ok=True)
        raise http.TransientError(f"Checksum mismatch: expected {grant.sha256}, got {digest}")
    if size == 0:
        part.unlink(missing_ok=True)
        raise http.TransientError("Downloaded file is empty")
    part.replace(final)
    log.info("Downloaded %s (%d bytes, sha256=%s)", final.name, size, digest)
    return DownloadResult(path=final, size=size, sha256=digest, content_type=ctype)


def probe(path: Path) -> dict | None:
    """Technical stream info via ffprobe, if installed (records resolution/codec of the original)."""
    if not shutil.which("ffprobe"):
        return None
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format",
                              "-show_streams", str(path)], capture_output=True, text=True, timeout=120)
        return json.loads(out.stdout) if out.returncode == 0 and out.stdout else None
    except (subprocess.SubprocessError, ValueError):
        return None
