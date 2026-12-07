# TG Podcast Bot

Telegram bot that publishes podcast episodes from an RSS feed into a channel. For each episode, the bot posts a full-size cover with the caption, followed by the audio with the same cover as its player thumbnail.

## What the bot does

- Fetches RSS by URL.
- Extracts title, description, cover image, and MP3 enclosure.
- Sends a full-size cover with the episode caption, followed by the audio.
- Keeps the cover as the audio player's thumbnail as well.
- Tracks `last_published_id` in `config.json` to avoid duplicates.
- Supports a full backfill mode (`/process_all_podcast`) with a configurable delay between posts.
- If MP3 is too big for Telegram, it can transcode to fit the limit (optional).
- If transcoding was used, it can append the original MP3 link in the same message.

## Requirements

- Python 3.10+
- ffmpeg (only if you enable transcoding or thumbnails)

## Setup

1. Create a bot with @BotFather and get the token.
2. Add the bot to your channel as an administrator with post rights.
3. Copy `config.json.example` to `config.json`.
4. Fill in the config values.

## Install (macOS/Linux)

```
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### fish shell

```
python3 -m venv .venv
source .venv/bin/activate.fish
pip install -r requirements.txt
```

Note: The bot uses PTB JobQueue for automatic checks. If you install packages manually,
make sure `python-telegram-bot[job-queue]` is included.

## Run

```
python main.py
```

Optional: set a custom config path:

```
CONFIG_PATH=/path/to/config.json python main.py
```

## Commands

- `/myid` — returns your Telegram user ID.
- `/new_podcast` — publishes new episodes since `last_published_id`.
- `/process_all_podcast` — starts background publishing of all episodes (oldest → newest) with delay between posts.
- `/reset_process_all` — clears `process_all_last_id` so `/process_all_podcast` starts from the beginning.
- `/add_admin <user_id>` — adds a user ID to admin list (admin-only).
- `/remove_admin <user_id>` — removes a user ID from admin list (admin-only).
- `/update_config ключ:значение` — updates any config field (admin-only). Values can be JSON (numbers, booleans, arrays). String fields (`bot_token`, `rss_url`, `last_published_id`, `process_all_last_id`, `language`, `audio_send_mode`) are always stored as text, so a numeric episode ID stays a string; a JSON string in quotes is unwrapped. `language` and `audio_send_mode` accept only their supported values. Changes to `auto_check_*` take effect immediately.
- `/set_language en|ru` — switches bot language (admin-only).
- `/help` — shows available commands for your role.

## Config reference

Example in `config.json.example`.

Required:
- `bot_token` — token from @BotFather.
- `channel` — channel username (e.g. `@my_channel`) or numeric ID.
- `admin_ids` — list of Telegram user IDs allowed to run commands.
- `rss_url` — RSS feed URL.

State:
- `last_published_id` — last posted entry ID (bot updates this automatically).
- `process_all_last_id` — last entry processed by `/process_all_podcast` (used for resume).

Optional:
- `language` — `ru` or `en`.
- `auto_check_enabled` — `true/false` to enable automatic checks. Can be switched without a restart.
- `auto_check_interval_seconds` — interval for automatic checks (default: 86400). Applied immediately via `/update_config`; when edited in the file directly, the new interval is picked up at the next scheduled check.
- `max_items_per_run` — limit for `/new_podcast` only.
- `max_upload_mb` — Telegram upload size limit (default 45 MB).
- `max_source_mb` — maximum size to download for transcoding.
- `transcode_enabled` — `true/false` to enable MP3 transcoding.
- `send_original_link` — append original MP3 link when transcoding is used.
- `process_all_delay_seconds` — delay between posts in `/process_all_podcast` mode.
- `max_thumb_source_mb` — maximum cover image size to download for the audio thumbnail (default 15 MB); larger covers are posted without a thumbnail.
- `audio_send_mode` — `auto` (send by URL, fall back to upload), `url`, or `upload`.

## How posting works

1. Bot reads RSS (with a network timeout) and extracts the audio URL, description, and cover. If every episode has a publication date, episodes are ordered by date; otherwise the feed order is used as is (newest first is assumed).
2. It posts the full-size cover with the episode caption. If this fails, the caption stays on the audio message.
3. It tries to send audio by URL directly and uses the cover as the player thumbnail.
4. If Telegram cannot fetch the URL, it downloads and uploads the file.
5. If the file is too large and `transcode_enabled=true`, it transcodes to fit.
6. If still too large, the bot posts a fallback with a link.

Publication runs are serialized, so the automatic check and manual publishing commands cannot publish the same batch concurrently. Progress is saved after every successfully published episode.

Episodes without a supported audio enclosure are skipped permanently (logged and reported to the admin) so they cannot block later episodes; an episode fixed in the feed afterwards is not picked up again. Any other publishing error stops the run, and the next run retries the same episode.

If Telegram does not answer in time (an ambiguous network error), the cover message is kept and the episode is not marked as published: check the channel before rerunning, since Telegram may have accepted the audio.

## Tests

```
.venv/bin/python -m unittest discover -v
```

## Troubleshooting

- Bot doesn’t respond: message the bot in a private chat and make sure your ID is in `admin_ids`.
- `JSONDecodeError`: check commas in `config.json`.
- `Failed to get http url content`: fallback download is used automatically.
- `Request Entity Too Large (413)`: enable transcoding or reduce bitrate.
- `Timed out`: check the channel before running the command again; Telegram may have accepted the message even if the response timed out.

## Notes

- Bot uses polling (no webhooks).
- The bot reads `config.json` on each command, so you can edit settings without restarting (except `bot_token`).
