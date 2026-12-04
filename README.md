# YouTube archive monitor: Luke Does Robotics

This tool checks https://www.youtube.com/@lukedoesrobotics/videos every 15 minutes through the channel's RSS feed. It does the following:

- Detects each new upload and notifies you with the title, publication date and link.
- Saves each video's metadata to `YouTube Archive/Luke Does Robotics/<YYYY>/<Month>/<Video Title>/`.
- Downloads the original video file **only from a source the creator has authorized**. It never downloads from YouTube.

The monitor runs on **GitHub Actions**, so it does not depend on your computer. It keeps its state (a SQLite database of processed video IDs) in the repository, so a restart loses nothing.

```
GitHub Actions (cron */15)  ->  python -m yt_archiver run
   RSS feed --> new IDs? --> notify "new video"
                    |
                    +--> oEmbed check (deleted?) --> authorization lookup
                              | authorized: download original from the creator's link, verify size/sha256
                              | otherwise:  metadata only
                    +--> write metadata.json + description.txt --> storage (repo or rclone cloud)
                    +--> notify archived / metadata-only / unavailable / failure
   state/archive.db + logs/events.jsonl committed back to the repo
```

## Setup (about 10 minutes)

1. **Create a GitHub repository** and upload this folder's contents, including the hidden `.github/` folder.
   - A **public** repository gets unlimited free Actions minutes. The only things visible are public video metadata and the code. Your secrets stay hidden.
   - A **private** repository uses about 2,900 billed minutes a month at a 15-minute interval. That is more than the 2,000 free minutes on GitHub Free.
2. In the repository, go to **Settings → Actions → General → Workflow permissions** and choose **Read and write permissions**.
3. **Add notifications** under **Settings → Secrets and variables → Actions → New repository secret**. Pick one or more of these:

   | Channel | Secrets |
   |---|---|
   | Phone push (easiest) | `NTFY_URL` = `https://ntfy.sh/<long-random-topic>`, then subscribe to that topic in the ntfy app |
   | Email (Gmail needs an App Password) | `SMTP_HOST`=`smtp.gmail.com`, `SMTP_PORT`=`587`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_TO` |
   | Telegram | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` |
   | Discord / Slack | `DISCORD_WEBHOOK_URL` / `SLACK_WEBHOOK_URL` |

   GitHub also emails you when a scheduled run fails. Every feed outage makes the run fail, so you get a second failure signal.
4. Go to **Actions → YouTube channel monitor → Run workflow**.
   - The first run records the videos already on the channel as a baseline and sends a "Monitoring started" message.
   - From then on, only new uploads trigger alerts. To process existing videos too, set `first_run: process_all`.
5. Optionally, run the **Tests** workflow. It runs the test suite and does a live `check-feed` against the real RSS feed from GitHub's servers.

## Authorized downloads

YouTube's Terms of Service don't allow downloading videos from YouTube itself. That applies even to Creative Commons videos and even with the creator's personal OK, unless YouTube shows a download option. For that reason, this tool refuses any `youtube.com`, `youtu.be` or `googlevideo.com` URL and never tries to get around YouTube's restrictions.

A video file is archived only when the creator provides it through one of these routes:

- **A grant** recorded in `config.yaml`. Use this when the creator sends you a direct link to the original file, for example a Drive, Dropbox or website link, or a file host they control:
  ```yaml
  authorization:
    grants:
      2WOi7GH980g:
        url: "https://creator-site.example/originals/slip-gear.mp4"
        sha256: ""            # optional integrity check
        license: "Permission from Luke by email, 2026-12-05"
  ```
- **A manifest** the creator publishes: `{"videos": {"<id>": {"url": "...", "license": "..."}}}`. Put its URL in `authorization.manifest_url` or in the `AUTH_MANIFEST_URL` secret.

The tool keeps the original file byte for byte, with no re-encoding. If you add a grant after a video's metadata was saved, the video is picked up automatically for 14 days (`recheck_authorization_days`). For older videos, run `python -m yt_archiver retry <id>`.

### Where video files are stored

The repository is fine for metadata but not for video files. Before archiving actual video files, connect cloud storage through [rclone](https://rclone.org). It works with Google Drive, OneDrive, Dropbox, S3 and others.

1. On your computer, run `rclone config` and create a remote, for example `gdrive` for Google Drive.
2. Copy the contents of `rclone config file` into a secret named `RCLONE_CONFIG`. Set the `RCLONE_REMOTE` secret to `gdrive:`.
3. In `config.yaml`, set `archive.storage: rclone`.

If cloud storage isn't set up, files over 50 MB are refused with a clear failure notification instead of being committed to git.

## Reliability features

- **No duplicates.** Each video ID is the database's primary key and is inserted exactly once. The workflow's `concurrency` group and a file lock both prevent overlapping runs.
- **Retries.** Each request is retried 3 times with exponential backoff. A video that fails temporarily is retried on later runs, up to 8 attempts (about 2 hours). After that you get a failure notification.
- **Feed outages.** You're alerted after 3 consecutive failed checks, then about once a day while the outage continues. You get a "recovered" message when it ends.
- **Deleted or private videos.** These are detected through YouTube's public oEmbed endpoint. The tool records them as `unavailable`, saves their metadata and notifies you. They are not retried.
- **Logs.** The full log of every run is in the Actions tab. Notable events are kept in `logs/events.jsonl`. Local runs also write `logs/monitor.log`.
- **Keeps running.** If the repository has had no commits for 45 days, the tool commits a heartbeat file. This stops GitHub from pausing the schedule, which it does after 60 days without activity.
- **Timing.** GitHub's cron can start a few minutes late when its servers are busy. The next run always catches anything missed, because detection compares against the database, not against time windows.

## Commands

```
python -m yt_archiver run            # one monitoring pass
python -m yt_archiver check-feed     # print the live feed (changes nothing)
python -m yt_archiver status         # list processed videos and their status
python -m yt_archiver test-notify    # send a test message to every configured channel
python -m yt_archiver retry VIDEO_ID # re-queue a failed video
python -m pytest -q                  # 35 tests, offline (local fake YouTube/file host/webhooks)
```

## Archive layout

```
YouTube Archive/
  Luke Does Robotics/
    2026/
      December/
        Why This Robot Can Fire Without Reversing Its Motor/
          metadata.json      # id, title, description, published, links, availability, authorization, file sha256, ffprobe
          description.txt
          <original file>    # only when authorized
```

Year and month come from the publication time in `archive.timezone` (Asia/Kolkata by default). Characters that are invalid in file names are removed from titles. If two videos share a title within one month, the second one's folder gets its video ID added, as `[id]`.
