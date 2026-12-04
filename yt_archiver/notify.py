"""Notifications. Every backend is optional and configured via environment variables (secrets).

  NTFY_URL              e.g. https://ntfy.sh/your-private-topic  (free phone push via the ntfy app)
  DISCORD_WEBHOOK_URL   Discord channel webhook
  SLACK_WEBHOOK_URL     Slack incoming webhook
  TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID
  SMTP_HOST, SMTP_PORT (587), SMTP_USER, SMTP_PASSWORD, SMTP_FROM, SMTP_TO   (email)
  NOTIFY_FILE           append JSON lines to a file (local testing)
"""
from __future__ import annotations

import json
import logging
import os
import smtplib
from datetime import datetime, timezone
from email.message import EmailMessage

import requests

log = logging.getLogger(__name__)

TAGS = {"new_video": "tv", "archived": "white_check_mark", "metadata_only": "page_facing_up",
        "failure": "warning", "unavailable": "no_entry", "info": "information_source", "recovered": "ok"}


class Notifier:
    def __init__(self, session: requests.Session | None = None, env: dict | None = None):
        self.session = session or requests.Session()
        self.env = dict(os.environ if env is None else env)
        self.sent: list[dict] = []

    def backends(self) -> list[str]:
        e = self.env
        names = []
        if e.get("NTFY_URL"): names.append("ntfy")
        if e.get("DISCORD_WEBHOOK_URL"): names.append("discord")
        if e.get("SLACK_WEBHOOK_URL"): names.append("slack")
        if e.get("TELEGRAM_BOT_TOKEN") and e.get("TELEGRAM_CHAT_ID"): names.append("telegram")
        if e.get("SMTP_HOST") and e.get("SMTP_TO"): names.append("email")
        if e.get("NOTIFY_FILE"): names.append("file")
        return names

    def send(self, event: str, subject: str, body: str, url: str = "") -> dict:
        """Send to every configured backend. Never raises; returns {backend: ok}."""
        msg = {"event": event, "subject": subject, "body": body, "url": url,
               "time": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        results = {}
        for name in self.backends():
            try:
                getattr(self, f"_{name}")(msg)
                results[name] = True
            except Exception as e:  # a broken channel must never break monitoring
                log.error("Notification via %s failed: %s", name, e)
                results[name] = False
        if not results:
            log.warning("No notification backend configured; message: %s - %s", subject, body)
        msg["results"] = results
        self.sent.append(msg)
        return results

    # ---- backends ---------------------------------------------------------
    def _post(self, url, **kw):
        r = self.session.post(url, timeout=20, **kw)
        r.raise_for_status()

    def _ntfy(self, m):
        headers = {"Title": m["subject"].encode("utf-8"), "Tags": TAGS.get(m["event"], "bell")}
        if m["url"]:
            headers["Click"] = m["url"]
        if m["event"] in ("failure", "unavailable"):
            headers["Priority"] = "high"
        if self.env.get("NTFY_TOKEN"):
            headers["Authorization"] = f"Bearer {self.env['NTFY_TOKEN']}"
        self._post(self.env["NTFY_URL"], data=m["body"].encode("utf-8"), headers=headers)

    def _discord(self, m):
        self._post(self.env["DISCORD_WEBHOOK_URL"], json={"content": f"**{m['subject']}**\n{m['body']}"[:1990]})

    def _slack(self, m):
        self._post(self.env["SLACK_WEBHOOK_URL"], json={"text": f"*{m['subject']}*\n{m['body']}"})

    def _telegram(self, m):
        self._post(f"https://api.telegram.org/bot{self.env['TELEGRAM_BOT_TOKEN']}/sendMessage",
                   json={"chat_id": self.env["TELEGRAM_CHAT_ID"], "text": f"{m['subject']}\n\n{m['body']}"[:4000],
                         "disable_web_page_preview": False})

    def _email(self, m):
        e = self.env
        em = EmailMessage()
        em["Subject"] = m["subject"]
        em["From"] = e.get("SMTP_FROM") or e.get("SMTP_USER") or "yt-archive-monitor@localhost"
        em["To"] = e["SMTP_TO"]
        em.set_content(m["body"])
        port = int(e.get("SMTP_PORT", "587"))
        cls = smtplib.SMTP_SSL if port == 465 else smtplib.SMTP
        with cls(e["SMTP_HOST"], port, timeout=30) as s:
            if port != 465 and e.get("SMTP_STARTTLS", "1") != "0":
                s.starttls()
            if e.get("SMTP_USER"):
                s.login(e["SMTP_USER"], e.get("SMTP_PASSWORD", ""))
            s.send_message(em)

    def _file(self, m):
        with open(self.env["NOTIFY_FILE"], "a", encoding="utf-8") as f:
            f.write(json.dumps({k: m[k] for k in ("event", "subject", "body", "url", "time")}) + "\n")
