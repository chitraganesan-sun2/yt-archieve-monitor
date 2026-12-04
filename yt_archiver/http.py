"""HTTP helpers with retry/backoff and a clear transient-vs-permanent error split."""
from __future__ import annotations

import logging
import time

import requests

log = logging.getLogger(__name__)

USER_AGENT = "yt-archive-monitor/1.0 (+https://github.com/)"

# Overridable in tests so retries don't actually sleep.
_sleep = time.sleep


class TransientError(Exception):
    """Temporary failure (network, 5xx, 429, truncated data). Safe to retry later."""


class PermanentError(Exception):
    """Failure that will not fix itself by retrying (4xx, bad config, bad data)."""


class NotFound(PermanentError):
    """HTTP 404/410 - resource deleted or never existed."""


def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.8"})
    return s


def get(session: requests.Session, url: str, *, retries: int = 3, timeout: float = 30,
        backoff: float = 2.0, stream: bool = False, allow_status: tuple[int, ...] = ()) -> requests.Response:
    """GET with retries. Raises NotFound / PermanentError / TransientError.

    Statuses listed in ``allow_status`` are returned to the caller instead of raising.
    """
    last: Exception | None = None
    for attempt in range(1, max(1, retries) + 1):
        try:
            r = session.get(url, timeout=timeout, stream=stream)
        except (requests.ConnectionError, requests.Timeout) as e:
            last = TransientError(f"GET {url} failed: {e.__class__.__name__}: {e}")
        else:
            if r.status_code in allow_status or r.status_code < 400:
                return r
            if r.status_code in (404, 410):
                raise NotFound(f"GET {url} -> HTTP {r.status_code}")
            if r.status_code in (408, 425, 429) or r.status_code >= 500:
                last = TransientError(f"GET {url} -> HTTP {r.status_code}")
            else:
                raise PermanentError(f"GET {url} -> HTTP {r.status_code}")
        if attempt < retries:
            delay = backoff * (2 ** (attempt - 1))
            log.warning("%s (attempt %d/%d, retrying in %.0fs)", last, attempt, retries, delay)
            _sleep(delay)
    assert last is not None
    raise last
