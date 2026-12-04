"""One monitoring pass: poll RSS -> detect new videos -> archive -> notify. Safe to run repeatedly."""
from __future__ import annotations

import json
import logging
import os
import shutil
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import requests

from . import __version__, http
from .authorization import AuthorizationError, Authorizer
from .config import Config
from .downloader import download, probe
from .feed import Video, extract_channel_id, feed_url, parse_feed
from .notify import Notifier
from .state import State, utcnow
from .storage import archive_rel_path, make_storage

log = logging.getLogger(__name__)

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None


@dataclass
class RunReport:
    feed_ok: bool = False
    feed_entries: int = 0
    baseline: int = 0
    new: list = field(default_factory=list)
    archived: list = field(default_factory=list)
    metadata_only: list = field(default_factory=list)
    retrying: list = field(default_factory=list)
    failed: list = field(default_factory=list)
    unavailable: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    skipped_locked: bool = False

    @property
    def exit_code(self) -> int:
        return 0 if (self.feed_ok or self.skipped_locked) else 1


def _fmt_date(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).strftime("%d %B %Y, %H:%M UTC%z")
    except ValueError:
        return iso


class Monitor:
    def __init__(self, cfg: Config, session: requests.Session | None = None, notifier: Notifier | None = None):
        self.cfg = cfg
        self.session = session or http.make_session()
        self.notifier = notifier or Notifier(self.session)
        self.state: State | None = None
        self.report = RunReport()

    # ------------------------------------------------------------------ utils
    def _get(self, url, **kw):
        return http.get(self.session, url, retries=self.cfg.http_retries, timeout=self.cfg.http_timeout,
                        backoff=self.cfg.http_backoff, **kw)

    def event(self, event: str, subject: str, body: str, url: str = "", video_id: str = "") -> None:
        results = self.notifier.send(event, subject, body, url)
        path = self.cfg.path(self.cfg.events_log)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"time": utcnow(), "event": event, "video_id": video_id, "subject": subject,
                                "notified": results}, ensure_ascii=False) + "\n")

    @contextmanager
    def _lock(self):
        lock_path = self.cfg.path(self.cfg.state_db).with_suffix(".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(lock_path, "w")
        try:
            if fcntl:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    yield False
                    return
            yield True
        finally:
            fh.close()

    # ------------------------------------------------------------------ main
    def run(self) -> RunReport:
        with self._lock() as acquired:
            if not acquired:
                log.warning("Another monitoring run holds the lock; skipping this run.")
                self.report.skipped_locked = True
                return self.report
            self.state = State(self.cfg.path(self.cfg.state_db))
            try:
                self._run()
            finally:
                self.state.close()
        log.info("Run summary: %s", {k: (len(v) if isinstance(v, list) else v)
                                     for k, v in self.report.__dict__.items()})
        return self.report

    def _run(self) -> None:
        st = self.state
        try:
            videos = self.fetch_feed()
        except (http.TransientError, http.PermanentError) as e:
            self._feed_failed(e)
            return
        self._feed_recovered()
        self.report.feed_ok = True
        self.report.feed_entries = len(videos)
        by_id = {v.video_id: v for v in videos}

        # First run: record what already exists so we only alert on genuinely new uploads.
        if st.get_meta("initialized") is None:
            st.set_meta("initialized", utcnow())
            if self.cfg.first_run == "baseline":
                for v in videos:
                    st.insert_if_new(v, "baseline")
                self.report.baseline = len(videos)
                latest = videos[0].title if videos else "(none)"
                self.event("info", f"Monitoring started: {self.cfg.channel_name}",
                           f"Recorded {len(videos)} existing videos as a baseline (latest: {latest}).\n"
                           f"You'll be notified about every video published from now on.\n{self.cfg.channel_url}")
                return

        # Detect new uploads (oldest first so notifications arrive in publication order).
        for v in sorted(videos, key=lambda x: x.published):
            if st.insert_if_new(v, "new"):
                self.report.new.append(v.video_id)
                log.info("New video detected: %s (%s)", v.title, v.video_id)
                self.event("new_video", f"New video: {v.title}",
                           f"{self.cfg.channel_name} published a new video.\n\nTitle: {v.title}\n"
                           f"Published: {_fmt_date(v.published)}\nLink: {v.url}", v.url, v.video_id)
                st.update(v.video_id, notified_new=1)

        authorizer = Authorizer(self.cfg, self.session)
        for row in st.pending(self.cfg.max_attempts):
            self.process(row, by_id.get(row["video_id"]), authorizer)

        # Creators sometimes authorize a video after it is published: re-check recent metadata-only ones.
        if self.cfg.recheck_authorization_days > 0:
            since = (datetime.now(timezone.utc) - timedelta(days=self.cfg.recheck_authorization_days)
                     ).replace(microsecond=0).isoformat()
            for row in st.metadata_only_since(since):
                try:
                    if authorizer.lookup(row["video_id"]):
                        log.info("Authorization now available for %s; archiving video file", row["video_id"])
                        st.update(row["video_id"], status="retry", attempts=0)
                        self.process(st.get(row["video_id"]), by_id.get(row["video_id"]), authorizer)
                except (http.TransientError, http.PermanentError) as e:
                    log.warning("Authorization re-check for %s failed: %s", row["video_id"], e)

    # ------------------------------------------------------------------ feed
    def resolve_channel_id(self) -> str:
        if self.cfg.channel_id:
            return self.cfg.channel_id
        cached = self.state.get_meta("channel_id")
        if cached:
            return cached
        log.info("Resolving channel ID from %s", self.cfg.channel_url)
        cid = extract_channel_id(self._get(self.cfg.channel_url).text)
        self.state.set_meta("channel_id", cid)
        log.info("Channel ID resolved: %s", cid)
        return cid

    def fetch_feed(self) -> list[Video]:
        url = self.cfg.feed_url or feed_url(self.resolve_channel_id())
        log.info("Polling %s", url)
        videos = parse_feed(self._get(url).content)
        log.info("Feed returned %d entries", len(videos))
        return videos

    def _feed_failed(self, e: Exception) -> None:
        st = self.state
        n = int(st.get_meta("feed_failures", "0")) + 1
        st.set_meta("feed_failures", n)
        msg = f"{e.__class__.__name__}: {e}"
        self.report.errors.append(msg)
        log.error("Feed poll failed (%d consecutive): %s", n, msg)
        threshold = max(1, self.cfg.feed_failure_alert_after)
        # Alert once at the threshold, then about once a day (96 x 15 min) while it stays broken.
        if n == threshold or (n > threshold and (n - threshold) % 96 == 0):
            st.set_meta("feed_alerted", "1")
            self.event("failure", f"Monitoring problem: {self.cfg.channel_name}",
                       f"Could not read the channel's RSS feed for {n} consecutive checks.\n\nLast error: {msg}\n"
                       "The monitor keeps retrying every 15 minutes.", self.cfg.channel_url)

    def _feed_recovered(self) -> None:
        st = self.state
        if st.get_meta("feed_alerted") == "1":
            self.event("recovered", f"Monitoring recovered: {self.cfg.channel_name}",
                       f"The RSS feed is readable again after {st.get_meta('feed_failures')} failed checks.")
        st.set_meta("feed_failures", 0)
        st.set_meta("feed_alerted", 0)

    # ------------------------------------------------------------------ per-video
    def check_availability(self, video_url: str) -> str:
        """'available' | 'unavailable' (deleted) | 'restricted' (private/embedding off) | 'unknown'."""
        try:
            r = self._get(self.cfg.oembed_url.format(url=quote(video_url, safe="")), allow_status=(401, 403))
        except http.NotFound:
            return "unavailable"
        except (http.TransientError, http.PermanentError) as e:
            log.warning("Availability check failed for %s: %s", video_url, e)
            return "unknown"
        return "restricted" if r.status_code in (401, 403) else "available"

    def process(self, row, feed_video: Video | None, authorizer: Authorizer) -> None:
        st, vid = self.state, row["video_id"]
        attempts = row["attempts"] + 1
        title, url = row["title"], row["url"]
        published = datetime.fromisoformat(row["published"].replace("Z", "+00:00"))
        stage = self.cfg.path(self.cfg.staging_dir) / vid
        shutil.rmtree(stage, ignore_errors=True)
        try:
            # Shorts have /shorts/ links in the feed; oEmbed is most reliable with the canonical watch URL.
            availability = self.check_availability(f"https://www.youtube.com/watch?v={vid}")
            grant = None if availability == "unavailable" else authorizer.lookup(vid)

            rel = row["archive_path"]
            if not rel:
                rel = archive_rel_path(self.cfg, title, vid, published)
                if st.path_taken_by_other(rel, vid):
                    rel = archive_rel_path(self.cfg, title, vid, published, disambiguate=True)

            stage.mkdir(parents=True, exist_ok=True)
            file_info = None
            if grant:
                log.info("Creator-authorized source found for %s (%s); downloading", vid, grant.source)
                res = download(self.session, grant, stage, self.cfg)
                self._guard_ci_local_size(res.size)
                file_info = {"filename": res.path.name, "size_bytes": res.size, "sha256": res.sha256,
                             "content_type": res.content_type, "ffprobe": probe(res.path)}

            self._write_metadata(stage, row, feed_video, availability, grant, file_info)
            storage = make_storage(self.cfg)
            dest = storage.put_dir(stage, rel)

            if availability == "unavailable":
                status = "unavailable"
            else:
                status = "archived" if grant else "metadata_only"
            st.update(vid, status=status, attempts=attempts, last_error=None, archive_path=rel,
                      video_file=file_info["filename"] if file_info else None,
                      sha256=file_info["sha256"] if file_info else None)
            getattr(self.report, status).append(vid)

            if status == "archived":
                self.event("archived", f"Archived: {title}",
                           f"The original video file was archived from the creator-authorized source.\n\n"
                           f"Title: {title}\nPublished: {_fmt_date(row['published'])}\nYouTube: {url}\n"
                           f"File: {file_info['filename']} ({file_info['size_bytes'] / 1e6:.1f} MB)\n"
                           f"Saved to: {dest}", url, vid)
            elif status == "metadata_only":
                self.event("metadata_only", f"Metadata saved (no download authorization): {title}",
                           f"No creator authorization exists for this video, so the video file was NOT "
                           f"downloaded. Title, description, date and link were archived.\n\n"
                           f"YouTube: {url}\nSaved to: {dest}\n\nIf the creator grants permission, add the "
                           f"authorized download link for {vid} to config.yaml (authorization.grants) and it "
                           f"will be archived automatically on the next run.", url, vid)
            else:
                self.event("unavailable", f"Video unavailable: {title}",
                           f"This video appears to have been deleted or made private before it could be "
                           f"processed. Its metadata from the feed was saved.\n\nYouTube: {url}\n"
                           f"Saved to: {dest}", url, vid)
        except http.TransientError as e:
            self._fail(row, attempts, e, transient=True)
        except (http.PermanentError, AuthorizationError, OSError) as e:
            self._fail(row, attempts, e, transient=False)
        finally:
            shutil.rmtree(stage, ignore_errors=True)

    def _fail(self, row, attempts: int, e: Exception, transient: bool) -> None:
        vid, msg = row["video_id"], f"{e.__class__.__name__}: {e}"
        if transient and attempts < self.cfg.max_attempts:
            self.state.update(vid, status="retry", attempts=attempts, last_error=msg)
            self.report.retrying.append(vid)
            log.warning("Temporary failure for %s (attempt %d/%d), will retry next run: %s",
                        vid, attempts, self.cfg.max_attempts, msg)
            return
        self.state.update(vid, status="failed", attempts=attempts, last_error=msg)
        self.report.failed.append(vid)
        log.error("Processing failed for %s: %s", vid, msg)
        self.event("failure", f"Archival failed: {row['title']}",
                   f"Processing failed after {attempts} attempt(s) and will not be retried automatically.\n\n"
                   f"Error: {msg}\nYouTube: {row['url']}\n\nTo retry, run: "
                   f"python -m yt_archiver retry {vid}", row["url"], vid)

    def _guard_ci_local_size(self, size: int) -> None:
        if (self.cfg.storage == "local" and os.environ.get("GITHUB_ACTIONS") == "true"
                and size > self.cfg.max_local_video_mb_in_ci * 1e6):
            raise http.PermanentError(
                "Video files are too large to keep in the GitHub repository. Configure cloud storage "
                "(archive.storage: rclone + RCLONE_CONFIG/RCLONE_REMOTE secrets) to archive video files.")

    def _write_metadata(self, stage: Path, row, fv: Video | None, availability: str, grant, file_info) -> None:
        meta = {
            "video_id": row["video_id"],
            "title": row["title"],
            "description": row["description"],
            "published": row["published"],
            "updated": fv.updated if fv else None,
            "youtube_url": row["url"],
            "thumbnail_url": fv.thumbnail if fv else None,
            "channel": {"name": self.cfg.channel_name, "url": self.cfg.channel_url,
                        "id": (fv.channel_id if fv else None) or self.cfg.channel_id or self.state.get_meta("channel_id"),
                        "author": fv.author if fv else None},
            "availability_at_archive": availability,
            "first_detected": row["first_seen"],
            "archived_at": utcnow(),
            "video_file": file_info,
            "authorization": ({"source": grant.source, "url": grant.url, "license": grant.license,
                               "note": grant.note} if grant else None),
            "archiver": f"yt-archive-monitor {__version__}",
        }
        (stage / "metadata.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
        (stage / "description.txt").write_text(
            f"{row['title']}\n{row['url']}\nPublished: {row['published']}\n\n{row['description'] or ''}\n",
            encoding="utf-8")
