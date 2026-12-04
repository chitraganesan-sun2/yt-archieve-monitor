"""Configuration loading (config.yaml + environment variables for secrets)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass
class Config:
    base_dir: Path
    # channel
    channel_name: str = "Luke Does Robotics"
    channel_url: str = "https://www.youtube.com/@lukedoesrobotics/videos"
    channel_id: str = ""
    feed_url: str = ""                 # override (tests); normally derived from channel_id
    # archive
    root_folder: str = "YouTube Archive"
    timezone: str = "Asia/Kolkata"     # used to pick year/month folder from publication time
    storage: str = "local"             # local | rclone
    local_root: str = "archive"
    rclone_remote: str = ""            # e.g. "gdrive:" or "gdrive:Backups"
    staging_dir: str = ".staging"
    # monitor
    first_run: str = "baseline"        # baseline | process_all
    max_attempts: int = 8              # across runs, per video
    http_retries: int = 3              # within a run, per request
    http_timeout: float = 30
    http_backoff: float = 2.0
    feed_failure_alert_after: int = 3  # consecutive failed polls before alerting
    recheck_authorization_days: int = 14
    oembed_url: str = "https://www.youtube.com/oembed?format=json&url={url}"
    max_local_video_mb_in_ci: int = 50
    # authorization
    manifest_url: str = ""
    grants: dict = field(default_factory=dict)
    allowed_hosts: list = field(default_factory=list)
    allow_insecure_http: bool = False
    # paths
    state_db: str = "state/archive.db"
    events_log: str = "logs/events.jsonl"
    run_log: str = "logs/monitor.log"

    def path(self, rel: str) -> Path:
        p = Path(rel)
        return p if p.is_absolute() else self.base_dir / p


_SECTIONS = {
    "channel": {"name": "channel_name", "url": "channel_url", "channel_id": "channel_id", "feed_url": "feed_url"},
    "archive": {"root_folder": "root_folder", "timezone": "timezone", "storage": "storage",
                "local_root": "local_root", "rclone_remote": "rclone_remote", "staging_dir": "staging_dir"},
    "monitor": {k: k for k in ("first_run", "max_attempts", "http_retries", "http_timeout", "http_backoff",
                               "feed_failure_alert_after", "recheck_authorization_days", "oembed_url",
                               "max_local_video_mb_in_ci")},
    "authorization": {k: k for k in ("manifest_url", "grants", "allowed_hosts", "allow_insecure_http")},
    "paths": {k: k for k in ("state_db", "events_log", "run_log")},
}


def load_config(path: str | os.PathLike = "config.yaml") -> Config:
    path = Path(path).resolve()
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    cfg = Config(base_dir=path.parent)
    for section, mapping in _SECTIONS.items():
        for key, attr in mapping.items():
            val = (data.get(section) or {}).get(key)
            if val is not None:
                setattr(cfg, attr, val)
    cfg.grants = cfg.grants or {}
    cfg.allowed_hosts = cfg.allowed_hosts or []
    # Environment overrides (handy for secrets / CI)
    cfg.manifest_url = os.environ.get("AUTH_MANIFEST_URL", cfg.manifest_url)
    cfg.rclone_remote = os.environ.get("RCLONE_REMOTE", cfg.rclone_remote)
    if cfg.storage not in ("local", "rclone"):
        raise ValueError(f"archive.storage must be 'local' or 'rclone', got {cfg.storage!r}")
    if cfg.first_run not in ("baseline", "process_all"):
        raise ValueError("monitor.first_run must be 'baseline' or 'process_all'")
    return cfg
