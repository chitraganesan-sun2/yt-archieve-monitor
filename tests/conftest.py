"""Test harness: a local HTTP server that impersonates the YouTube feed, oEmbed, a creator's
file host, a manifest and a webhook receiver - so the full pipeline runs end to end offline."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import pytest

from yt_archiver import http as yhttp
from yt_archiver.config import Config

CHANNEL_ID = "UCabcdefghijklmnopqrstuv"


def entry(vid, title, published, desc="A description.\nSecond line."):
    return f"""
 <entry>
  <id>yt:video:{vid}</id>
  <yt:videoId>{vid}</yt:videoId>
  <yt:channelId>{CHANNEL_ID}</yt:channelId>
  <title>{title}</title>
  <link rel="alternate" href="https://www.youtube.com/watch?v={vid}"/>
  <author><name>Luke Does Robotics</name><uri>https://www.youtube.com/channel/{CHANNEL_ID}</uri></author>
  <published>{published}</published>
  <updated>{published}</updated>
  <media:group>
   <media:title>{title}</media:title>
   <media:content url="https://www.youtube.com/v/{vid}?version=3" type="application/x-shockwave-flash" width="640" height="390"/>
   <media:thumbnail url="https://i1.ytimg.com/vi/{vid}/hqdefault.jpg" width="480" height="360"/>
   <media:description>{desc}</media:description>
   <media:community><media:starRating count="5" average="5.00" min="1" max="5"/><media:statistics views="10"/></media:community>
  </media:group>
 </entry>"""


def feed(entries):
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns:media="http://search.yahoo.com/mrss/" xmlns="http://www.w3.org/2005/Atom">
 <link rel="self" href="http://www.youtube.com/feeds/videos.xml?channel_id={CHANNEL_ID}"/>
 <id>yt:channel:{CHANNEL_ID[2:]}</id>
 <yt:channelId>{CHANNEL_ID[2:]}</yt:channelId>
 <title>Luke Does Robotics</title>
 <author><name>Luke Does Robotics</name><uri>https://www.youtube.com/channel/{CHANNEL_ID}</uri></author>
 <published>2023-01-01T00:00:00+00:00</published>
 {''.join(entries)}
</feed>""".encode()


class FakeWeb:
    def __init__(self):
        self.feed = feed([])
        self.feed_status = 200
        self.feed_fail_times = 0          # return 503 this many times, then succeed
        self.oembed = {}                  # video_id -> status
        self.files = {}                   # path -> (bytes, content_type)
        self.flaky = {}                   # path -> remaining failures
        self.manifest = {"videos": {}}
        self.webhook_posts = []
        self.channel_page = (f'<html><link rel="canonical" href="https://www.youtube.com/channel/{CHANNEL_ID}">'
                             f'<script>{{"externalId":"{CHANNEL_ID}","x":"UCzzzzzzzzzzzzzzzzzzzzzz"}}</script></html>')
        self.requests = []


@pytest.fixture
def web():
    state = FakeWeb()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body=b"", ctype="text/plain", headers=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            state.requests.append(u.path)
            if u.path == "/feed.xml":
                if state.feed_fail_times > 0:
                    state.feed_fail_times -= 1
                    return self._send(503)
                return self._send(state.feed_status, state.feed if state.feed_status == 200 else b"",
                                  "application/atom+xml")
            if u.path == "/channel":
                return self._send(200, state.channel_page.encode(), "text/html")
            if u.path == "/oembed":
                vurl = unquote(parse_qs(u.query)["url"][0])
                vid = parse_qs(urlparse(vurl).query)["v"][0]
                code = state.oembed.get(vid, 200)
                return self._send(code, b'{"title":"x"}' if code == 200 else b"", "application/json")
            if u.path == "/manifest.json":
                return self._send(200, json.dumps(state.manifest).encode(), "application/json")
            if u.path in state.flaky and state.flaky[u.path] > 0:
                state.flaky[u.path] -= 1
                return self._send(503)
            if u.path in state.files:
                body, ctype = state.files[u.path]
                return self._send(200, body, ctype)
            return self._send(404)

        def do_POST(self):
            n = int(self.headers.get("Content-Length", 0))
            state.webhook_posts.append({"path": self.path, "body": self.rfile.read(n),
                                        "headers": dict(self.headers)})
            self._send(204)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    state.base = f"http://127.0.0.1:{srv.server_address[1]}"
    yield state
    srv.shutdown()


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(yhttp, "_sleep", lambda s: None)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)


@pytest.fixture
def cfg(tmp_path: Path, web) -> Config:
    c = Config(base_dir=tmp_path)
    c.feed_url = f"{web.base}/feed.xml"
    c.channel_url = f"{web.base}/channel"
    c.oembed_url = f"{web.base}/oembed?url={{url}}"
    c.allow_insecure_http = True       # local test server only
    c.http_backoff = 0
    c.max_attempts = 3
    return c
