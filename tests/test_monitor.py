import hashlib
import json
from pathlib import Path

import pytest

from yt_archiver import http as yhttp
from yt_archiver.authorization import AuthorizationError, Authorizer, validate_source_url
from yt_archiver.config import Config, load_config
from yt_archiver.feed import extract_channel_id, parse_feed
from yt_archiver.monitor import Monitor
from yt_archiver.notify import Notifier
from yt_archiver.state import State
from yt_archiver.storage import archive_rel_path

from .conftest import CHANNEL_ID, entry, feed

V_OLD = entry("oldVideo001", "Old build log", "2026-11-20T10:00:00+00:00")
V_NEW = entry("newVideo001", "Building a Robot Arm: Part 3?", "2026-12-03T15:00:06+00:00",
              desc="Servos &amp; PID tuning.\nParts list below.")
V_NEW2 = entry("newVideo002", "Line follower v2", "2026-12-04T09:30:00+00:00")
VIDEO_BYTES = b"\x00\x00\x00\x18ftypmp42" + b"x" * 200_000


def file_notifier(tmp_path, extra=None):
    env = {"NOTIFY_FILE": str(tmp_path / "notifications.jsonl"), **(extra or {})}
    return Notifier(env=env)


def notes(tmp_path):
    p = tmp_path / "notifications.jsonl"
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


def run(cfg, tmp_path, extra_env=None):
    return Monitor(cfg, notifier=file_notifier(tmp_path, extra_env)).run()


# ---------------------------------------------------------------- RSS + metadata extraction
def test_parse_feed_extracts_metadata():
    vids = parse_feed(feed([V_NEW, V_OLD]))
    assert [v.video_id for v in vids] == ["newVideo001", "oldVideo001"]
    v = vids[0]
    assert v.title == "Building a Robot Arm: Part 3?"
    assert v.description == "Servos & PID tuning.\nParts list below."
    assert v.published == "2026-12-03T15:00:06+00:00"
    assert v.published_dt.year == 2026 and v.published_dt.month == 12
    assert v.url == "https://www.youtube.com/watch?v=newVideo001"
    assert v.channel_id == CHANNEL_ID
    assert v.thumbnail.endswith("/newVideo001/hqdefault.jpg")


def test_parse_feed_garbage_is_transient():
    with pytest.raises(yhttp.TransientError):
        parse_feed(b"<feed><entry>truncated")


def test_extract_channel_id_prefers_own_id():
    html = '<script>{"channelId":"UCotherotherotherother00","externalId":"' + CHANNEL_ID + '"}</script>'
    assert extract_channel_id(html) == CHANNEL_ID


def test_channel_id_resolved_and_cached(cfg, web, tmp_path):
    cfg.feed_url = ""
    # point derived feed URL at the fake server
    import yt_archiver.monitor as m
    orig = m.feed_url
    m.feed_url = lambda cid: f"{web.base}/feed.xml"
    try:
        web.feed = feed([V_OLD])
        run(cfg, tmp_path)
        run(cfg, tmp_path)
    finally:
        m.feed_url = orig
    assert web.requests.count("/channel") == 1
    assert State(cfg.path(cfg.state_db)).get_meta("channel_id") == CHANNEL_ID


# ---------------------------------------------------------------- detection + duplicates
def test_first_run_baseline_then_detects_new_upload(cfg, web, tmp_path):
    web.feed = feed([V_OLD])
    r1 = run(cfg, tmp_path)
    assert r1.feed_ok and r1.baseline == 1 and r1.new == []
    assert [n["event"] for n in notes(tmp_path)] == ["info"]

    web.feed = feed([V_NEW, V_OLD])
    r2 = run(cfg, tmp_path)
    assert r2.new == ["newVideo001"]
    assert r2.metadata_only == ["newVideo001"]
    new_note = [n for n in notes(tmp_path) if n["event"] == "new_video"][0]
    assert "Building a Robot Arm: Part 3?" in new_note["subject"]
    assert "03 December 2026" in new_note["body"]
    assert "https://www.youtube.com/watch?v=newVideo001" in new_note["body"]


def test_duplicate_detection_across_runs(cfg, web, tmp_path):
    cfg.first_run = "process_all"
    web.feed = feed([V_NEW, V_OLD])
    r1 = run(cfg, tmp_path)
    assert sorted(r1.new) == ["newVideo001", "oldVideo001"]
    for _ in range(3):
        r = run(cfg, tmp_path)
        assert r.new == [] and r.metadata_only == [] and r.archived == []
    events = [n["event"] for n in notes(tmp_path)]
    assert events.count("new_video") == 2 and events.count("metadata_only") == 2
    # Video leaving the feed and coming back must not be re-processed either
    web.feed = feed([V_NEW2]); run(cfg, tmp_path)
    web.feed = feed([V_NEW2, V_NEW]); r = run(cfg, tmp_path)
    assert r.new == []


def test_multiple_new_videos_notified_in_publication_order(cfg, web, tmp_path):
    web.feed = feed([V_OLD]); run(cfg, tmp_path)
    web.feed = feed([V_NEW2, V_NEW, V_OLD]); r = run(cfg, tmp_path)
    assert r.new == ["newVideo001", "newVideo002"]


# ---------------------------------------------------------------- storage layout + metadata
def test_folder_structure_and_metadata_files(cfg, web, tmp_path):
    web.feed = feed([V_OLD]); run(cfg, tmp_path)
    web.feed = feed([V_NEW, V_OLD]); run(cfg, tmp_path)
    folder = tmp_path / "archive/YouTube Archive/Luke Does Robotics/2026/December/Building a Robot Arm Part 3"
    assert folder.is_dir(), list((tmp_path / "archive").rglob("*"))
    meta = json.loads((folder / "metadata.json").read_text())
    assert meta["video_id"] == "newVideo001"
    assert meta["title"] == "Building a Robot Arm: Part 3?"
    assert meta["description"].startswith("Servos & PID")
    assert meta["published"] == "2026-12-03T15:00:06+00:00"
    assert meta["youtube_url"].endswith("newVideo001")
    assert meta["video_file"] is None and meta["authorization"] is None
    assert (folder / "description.txt").exists()
    assert not list(folder.glob("*.mp4"))  # no authorization -> no download


def test_month_folder_uses_configured_timezone():
    from datetime import datetime
    c = Config(base_dir=Path("."), timezone="Asia/Kolkata")
    dt = datetime.fromisoformat("2026-11-30T20:00:00+00:00")  # = 1 Dec 01:30 IST
    assert archive_rel_path(c, "T", "id", dt).endswith("2026/December/T")
    c.timezone = "UTC"
    assert archive_rel_path(c, "T", "id", dt).endswith("2026/November/T")


def test_same_title_same_month_gets_disambiguated(cfg, web, tmp_path):
    a = entry("sameTitle01", "Weekly update", "2026-12-01T10:00:00+00:00")
    b = entry("sameTitle02", "Weekly update", "2026-12-08T10:00:00+00:00")
    cfg.first_run = "process_all"
    web.feed = feed([b, a]); run(cfg, tmp_path)
    month = tmp_path / "archive/YouTube Archive/Luke Does Robotics/2026/December"
    assert sorted(p.name for p in month.iterdir()) == ["Weekly update", "Weekly update [sameTitle02]"]


# ---------------------------------------------------------------- authorized downloading
def test_authorized_download_via_config_grant(cfg, web, tmp_path):
    web.files["/originals/arm3.mp4"] = (VIDEO_BYTES, "video/mp4")
    cfg.grants = {"newVideo001": {"url": f"{web.base}/originals/arm3.mp4",
                                  "sha256": hashlib.sha256(VIDEO_BYTES).hexdigest(),
                                  "license": "Permission by email 2026-12-04"}}
    web.feed = feed([V_OLD]); run(cfg, tmp_path)
    web.feed = feed([V_NEW, V_OLD]); r = run(cfg, tmp_path)
    assert r.archived == ["newVideo001"]
    folder = tmp_path / "archive/YouTube Archive/Luke Does Robotics/2026/December/Building a Robot Arm Part 3"
    assert (folder / "arm3.mp4").read_bytes() == VIDEO_BYTES        # byte-identical original
    meta = json.loads((folder / "metadata.json").read_text())
    assert meta["video_file"]["sha256"] == hashlib.sha256(VIDEO_BYTES).hexdigest()
    assert meta["authorization"]["license"] == "Permission by email 2026-12-04"
    archived = [n for n in notes(tmp_path) if n["event"] == "archived"]
    assert len(archived) == 1 and "arm3.mp4" in archived[0]["body"]
    assert not list(tmp_path.rglob("*.part"))


def test_authorized_download_via_creator_manifest(cfg, web, tmp_path):
    web.files["/dl/line.mov"] = (VIDEO_BYTES, "video/quicktime")
    web.manifest = {"videos": {"newVideo002": {"url": f"{web.base}/dl/line.mov", "license": "CC BY 4.0"}}}
    cfg.manifest_url = f"{web.base}/manifest.json"
    web.feed = feed([V_OLD]); run(cfg, tmp_path)
    web.feed = feed([V_NEW2, V_NEW, V_OLD]); r = run(cfg, tmp_path)
    assert r.archived == ["newVideo002"] and r.metadata_only == ["newVideo001"]


def test_authorization_granted_later_is_picked_up(cfg, web, tmp_path):
    web.feed = feed([V_OLD]); run(cfg, tmp_path)
    web.feed = feed([V_NEW, V_OLD]); r = run(cfg, tmp_path)
    assert r.metadata_only == ["newVideo001"]
    web.files["/late.mp4"] = (VIDEO_BYTES, "video/mp4")
    cfg.grants = {"newVideo001": f"{web.base}/late.mp4"}
    r = run(cfg, tmp_path)
    assert r.archived == ["newVideo001"]


@pytest.mark.parametrize("url", [
    "https://www.youtube.com/watch?v=abc", "https://rr3---sn-abc.googlevideo.com/videoplayback?x",
    "https://youtu.be/abc", "ftp://example.com/x.mp4", "http://example.com/x.mp4"])
def test_youtube_and_insecure_sources_are_refused(url):
    with pytest.raises(AuthorizationError):
        validate_source_url(url, Config(base_dir=Path(".")))


def test_grant_pointing_at_youtube_fails_and_reports(cfg, web, tmp_path):
    cfg.grants = {"newVideo001": "https://www.youtube.com/watch?v=newVideo001"}
    web.feed = feed([V_OLD]); run(cfg, tmp_path)
    web.feed = feed([V_NEW, V_OLD]); r = run(cfg, tmp_path)
    assert r.failed == ["newVideo001"]
    fail = [n for n in notes(tmp_path) if n["event"] == "failure"][0]
    assert "Refusing to download from YouTube" in fail["body"]


def test_html_page_instead_of_file_is_rejected(cfg, web, tmp_path):
    web.files["/share/page"] = (b"<html>login</html>", "text/html")
    cfg.grants = {"newVideo001": f"{web.base}/share/page"}
    web.feed = feed([V_OLD]); run(cfg, tmp_path)
    web.feed = feed([V_NEW, V_OLD]); r = run(cfg, tmp_path)
    assert r.failed == ["newVideo001"]


# ---------------------------------------------------------------- reliability
def test_transient_download_failure_retried_then_succeeds(cfg, web, tmp_path):
    cfg.http_retries = 1                       # force failure to carry over to the next run
    web.files["/flaky.mp4"] = (VIDEO_BYTES, "video/mp4")
    web.flaky["/flaky.mp4"] = 1
    cfg.grants = {"newVideo001": f"{web.base}/flaky.mp4"}
    web.feed = feed([V_OLD]); run(cfg, tmp_path)
    web.feed = feed([V_NEW, V_OLD])
    r1 = run(cfg, tmp_path)
    assert r1.retrying == ["newVideo001"] and r1.archived == []
    r2 = run(cfg, tmp_path)
    assert r2.archived == ["newVideo001"]
    assert not [n for n in notes(tmp_path) if n["event"] == "failure"]


def test_in_run_http_retry(cfg, web, tmp_path):
    cfg.http_retries = 3
    web.files["/f.mp4"] = (VIDEO_BYTES, "video/mp4")
    web.flaky["/f.mp4"] = 2
    cfg.grants = {"newVideo001": f"{web.base}/f.mp4"}
    web.feed = feed([V_OLD]); run(cfg, tmp_path)
    web.feed = feed([V_NEW, V_OLD]); r = run(cfg, tmp_path)
    assert r.archived == ["newVideo001"]


def test_gives_up_after_max_attempts_and_reports(cfg, web, tmp_path):
    cfg.http_retries = 1
    web.files["/dead.mp4"] = (VIDEO_BYTES, "video/mp4")
    web.flaky["/dead.mp4"] = 99
    cfg.grants = {"newVideo001": f"{web.base}/dead.mp4"}
    web.feed = feed([V_OLD]); run(cfg, tmp_path)
    web.feed = feed([V_NEW, V_OLD])
    results = [run(cfg, tmp_path) for _ in range(5)]
    assert results[0].retrying == results[1].retrying == ["newVideo001"]
    assert results[2].failed == ["newVideo001"]
    assert results[3].failed == [] and results[3].retrying == []   # not retried forever
    fails = [n for n in notes(tmp_path) if n["event"] == "failure"]
    assert len(fails) == 1 and "HTTP 503" in fails[0]["body"]


def test_checksum_mismatch_is_retried(cfg, web, tmp_path):
    web.files["/c.mp4"] = (VIDEO_BYTES, "video/mp4")
    cfg.grants = {"newVideo001": {"url": f"{web.base}/c.mp4", "sha256": "0" * 64}}
    web.feed = feed([V_OLD]); run(cfg, tmp_path)
    web.feed = feed([V_NEW, V_OLD]); r = run(cfg, tmp_path)
    assert r.retrying == ["newVideo001"]
    row = State(cfg.path(cfg.state_db)).get("newVideo001")
    assert "Checksum mismatch" in row["last_error"]


def test_deleted_video_handled(cfg, web, tmp_path):
    web.oembed["newVideo001"] = 404
    web.feed = feed([V_OLD]); run(cfg, tmp_path)
    web.feed = feed([V_NEW, V_OLD]); r = run(cfg, tmp_path)
    assert r.unavailable == ["newVideo001"]
    assert [n["event"] for n in notes(tmp_path)][-1] == "unavailable"
    assert run(cfg, tmp_path).unavailable == []     # not re-processed


def test_private_or_embed_disabled_still_archives_metadata(cfg, web, tmp_path):
    web.oembed["newVideo001"] = 401
    web.feed = feed([V_OLD]); run(cfg, tmp_path)
    web.feed = feed([V_NEW, V_OLD]); r = run(cfg, tmp_path)
    assert r.metadata_only == ["newVideo001"]


def test_feed_outage_alerts_once_then_recovers(cfg, web, tmp_path):
    web.feed = feed([V_OLD]); run(cfg, tmp_path)
    web.feed_fail_times = 10 ** 6
    reports = [run(cfg, tmp_path) for _ in range(5)]
    assert all(r.exit_code == 1 for r in reports)
    assert [n["event"] for n in notes(tmp_path)].count("failure") == 1
    web.feed_fail_times = 0
    web.feed = feed([V_NEW, V_OLD])
    r = run(cfg, tmp_path)
    assert r.exit_code == 0 and r.new == ["newVideo001"]
    assert "recovered" in [n["event"] for n in notes(tmp_path)]


def test_transient_feed_error_retried_within_run(cfg, web, tmp_path):
    web.feed = feed([V_OLD]); web.feed_fail_times = 2
    r = run(cfg, tmp_path)
    assert r.feed_ok


def test_concurrent_run_is_skipped(cfg, web, tmp_path):
    import fcntl
    web.feed = feed([V_OLD])
    lock = cfg.path(cfg.state_db).with_suffix(".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        r = run(cfg, tmp_path)
    assert r.skipped_locked and r.exit_code == 0


def test_large_file_refused_for_git_storage_in_ci(cfg, web, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    cfg.max_local_video_mb_in_ci = 0
    web.files["/big.mp4"] = (VIDEO_BYTES, "video/mp4")
    cfg.grants = {"newVideo001": f"{web.base}/big.mp4"}
    web.feed = feed([V_OLD]); run(cfg, tmp_path)
    web.feed = feed([V_NEW, V_OLD]); r = run(cfg, tmp_path)
    assert r.failed == ["newVideo001"]
    assert "rclone" in [n for n in notes(tmp_path) if n["event"] == "failure"][0]["body"]


# ---------------------------------------------------------------- notifications
def test_notification_backends_deliver(web, tmp_path):
    env = {"NTFY_URL": f"{web.base}/ntfy/topic", "DISCORD_WEBHOOK_URL": f"{web.base}/discord",
           "SLACK_WEBHOOK_URL": f"{web.base}/slack", "NOTIFY_FILE": str(tmp_path / "n.jsonl")}
    n = Notifier(env=env)
    res = n.send("new_video", "New video: Robot Arm", "Published: 03 Dec\nLink: https://youtu.be/x",
                 "https://www.youtube.com/watch?v=x")
    assert res == {"ntfy": True, "discord": True, "slack": True, "file": True}
    by_path = {p["path"]: p for p in web.webhook_posts}
    assert by_path["/ntfy/topic"]["headers"]["Title"] == "New video: Robot Arm"
    assert by_path["/ntfy/topic"]["headers"]["Click"] == "https://www.youtube.com/watch?v=x"
    assert b"Robot Arm" in by_path["/discord"]["body"]
    assert json.loads(by_path["/slack"]["body"])["text"].startswith("*New video")


def test_broken_notification_channel_does_not_break_monitoring(cfg, web, tmp_path):
    web.feed = feed([V_OLD])
    r = run(cfg, tmp_path, {"DISCORD_WEBHOOK_URL": "http://127.0.0.1:9/nope"})
    assert r.feed_ok
    log = (tmp_path / "logs/events.jsonl").read_text()
    assert '"discord": false' in log and '"file": true' in log


def test_load_config_file(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text((Path(__file__).parent.parent / "config.yaml").read_text())
    c = load_config(p)
    assert c.channel_name == "Luke Does Robotics" and c.storage == "local" and c.grants == {}


# ---------------------------------------------------------------- real feed captured 2026-12-04
REAL = (Path(__file__).parent / "fixtures/real_feed_2026-12-04.xml").read_bytes()


def test_real_feed_parses_shorts_and_regular_videos():
    vids = parse_feed(REAL)
    assert [v.video_id for v in vids] == ["2WOi7GH980g", "d3z9JOmKHk8", "dRFonS8U46o"]
    assert vids[0].title == "Why This Robot Can Fire Without Reversing Its Motor"
    assert vids[0].url == "https://www.youtube.com/shorts/2WOi7GH980g"
    assert vids[0].published == "2026-12-03T21:00:20+00:00"
    assert vids[0].description.startswith("This robot fires and reloads")
    assert vids[0].channel_id == "UC6fV8liRSA8cYi6DcJK4d8A"
    assert vids[2].url == "https://www.youtube.com/watch?v=dRFonS8U46o"


def test_real_feed_end_to_end_new_upload(cfg, web, tmp_path):
    web.feed = REAL
    assert run(cfg, tmp_path).baseline == 3
    # simulate Luke publishing a new Short on top of the real feed
    new = entry("lukeNEW0001", "How Does a Slip Gear Work?", "2026-12-04T21:00:00+00:00")
    web.feed = REAL.replace(b"<entry>", new.encode() + b"\n <entry>", 1)
    r = run(cfg, tmp_path)
    assert r.new == ["lukeNEW0001"] and r.metadata_only == ["lukeNEW0001"]
    # 21:00 UTC on 4 Dec = 5 Dec 02:30 IST -> still December 2026
    assert (tmp_path / "archive/YouTube Archive/Luke Does Robotics/2026/December/How Does a Slip Gear Work").is_dir()
    assert run(cfg, tmp_path).new == []
