"""Archive layout and storage backends (local folder or any rclone remote, e.g. Google Drive)."""
from __future__ import annotations

import logging
import shutil
import subprocess
from datetime import datetime
from pathlib import PurePosixPath, Path
from zoneinfo import ZoneInfo

from . import http
from .config import Config
from .downloader import safe_name

log = logging.getLogger(__name__)

MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August",
          "September", "October", "November", "December"]


def archive_rel_path(cfg: Config, title: str, video_id: str, published: datetime,
                     disambiguate: bool = False) -> str:
    """YouTube Archive/<Channel>/<YYYY>/<Month>/<Video Title>  (POSIX-style relative path)."""
    local = published.astimezone(ZoneInfo(cfg.timezone))
    folder = safe_name(title, video_id)
    if disambiguate:
        folder = f"{folder} [{video_id}]"
    return str(PurePosixPath(safe_name(cfg.root_folder, "YouTube Archive"),
                             safe_name(cfg.channel_name, "Channel"),
                             f"{local.year:04d}", MONTHS[local.month - 1], folder))


class LocalStorage:
    def __init__(self, root: Path):
        self.root = root

    def describe(self, rel: str) -> str:
        return str(self.root / rel)

    def put_dir(self, src: Path, rel: str) -> str:
        dest = self.root / rel
        dest.mkdir(parents=True, exist_ok=True)
        for item in src.iterdir():
            shutil.copy2(item, dest / item.name)
        return str(dest)


class RcloneStorage:
    def __init__(self, remote: str):
        if not remote:
            raise http.PermanentError("archive.storage is 'rclone' but no rclone_remote / RCLONE_REMOTE is set")
        if not shutil.which("rclone"):
            raise http.PermanentError("rclone is not installed")
        self.remote = remote if remote.endswith((":", "/")) else remote + "/"

    def describe(self, rel: str) -> str:
        return self.remote + rel

    def put_dir(self, src: Path, rel: str) -> str:
        dest = self.remote + rel
        proc = subprocess.run(["rclone", "copy", str(src), dest, "--retries", "3", "--low-level-retries", "10"],
                              capture_output=True, text=True)
        if proc.returncode != 0:
            raise http.TransientError(f"rclone copy to {dest} failed: {proc.stderr.strip()[-500:]}")
        return dest


def make_storage(cfg: Config):
    if cfg.storage == "rclone":
        return RcloneStorage(cfg.rclone_remote)
    return LocalStorage(cfg.path(cfg.local_root))
