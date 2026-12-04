"""Command line:  python -m yt_archiver <command> [--config config.yaml]

  run            one monitoring pass (what the 15-minute schedule calls)
  check-feed     fetch + parse the RSS feed and print it (changes nothing)
  status         show the processed-videos database
  test-notify    send a test message to every configured notification channel
  retry VIDEO_ID put a failed video back in the queue
"""
from __future__ import annotations

import argparse
import logging
import logging.handlers
import sys

from . import http
from .config import load_config
from .feed import extract_channel_id, feed_url, parse_feed
from .monitor import Monitor
from .notify import Notifier
from .state import State


def setup_logging(cfg) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)
    path = cfg.path(cfg.run_log)
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = logging.handlers.RotatingFileHandler(path, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="yt_archiver")
    p.add_argument("--config", default="config.yaml")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("check-feed")
    sub.add_parser("status")
    sub.add_parser("test-notify")
    r = sub.add_parser("retry")
    r.add_argument("video_id")
    args = p.parse_args(argv)

    cfg = load_config(args.config)
    setup_logging(cfg)

    if args.cmd == "run":
        return Monitor(cfg).run().exit_code

    if args.cmd == "check-feed":
        s = http.make_session()
        url = cfg.feed_url
        if not url:
            cid = cfg.channel_id or extract_channel_id(http.get(s, cfg.channel_url).text)
            print(f"Channel ID: {cid}")
            url = feed_url(cid)
        print(f"Feed: {url}\n")
        for v in parse_feed(http.get(s, url).content):
            print(f"{v.published}  {v.video_id}  {v.title}\n    {v.url}")
        return 0

    if args.cmd == "status":
        st = State(cfg.path(cfg.state_db))
        print("Counts:", st.counts())
        for row in st.all():
            print(f"{row['published'][:10]}  {row['status']:<13} {row['video_id']}  {row['title'][:60]}"
                  + (f"   [{row['last_error']}]" if row["last_error"] else ""))
        return 0

    if args.cmd == "test-notify":
        n = Notifier()
        if not n.backends():
            print("No notification backends configured (see README).")
            return 1
        res = n.send("info", "Test notification: YouTube archive monitor",
                     f"If you can read this, notifications for {cfg.channel_name} are working.", cfg.channel_url)
        print(res)
        return 0 if all(res.values()) else 1

    if args.cmd == "retry":
        st = State(cfg.path(cfg.state_db))
        if not st.get(args.video_id):
            print("Unknown video id")
            return 1
        st.update(args.video_id, status="retry", attempts=0, last_error=None)
        print(f"{args.video_id} queued for the next run")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
