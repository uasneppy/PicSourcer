<div align="center">

# PicSourcer

**Automatic artist credit for Telegram channels, powered by Fluffle reverse-image search.**

[![Python](https://img.shields.io/badge/python-3.11%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![python-telegram-bot](https://img.shields.io/badge/python--telegram--bot-21.10%2B-26A5E4?style=for-the-badge&logo=telegram&logoColor=white)](https://python-telegram-bot.org/)
[![aiohttp](https://img.shields.io/badge/aiohttp-3.11%2B-2C5BB4?style=for-the-badge&logo=aiohttp&logoColor=white)](https://docs.aiohttp.org/)
[![Fluffle](https://img.shields.io/badge/powered%20by-Fluffle-F28C28?style=for-the-badge)](https://fluffle.xyz)
[![Docker](https://img.shields.io/badge/Docker-ready-2496ED?style=for-the-badge&logo=docker&logoColor=white)](Dockerfile)
[![Last commit](https://img.shields.io/github/last-commit/uasneppy/PicSourcer?style=for-the-badge)](https://github.com/uasneppy/PicSourcer/commits/main)

[Quick start](#-getting-started) · [Commands](#commands) · [Configuration](#-configuration) · [FAQ](#-troubleshooting--faq)

</div>

---

PicSourcer is a Telegram bot for channel owners who repost art and want to credit the artist properly. Add it to your channel as an admin and it watches for new photo posts. For each one it reverse-searches the image with [Fluffle](https://fluffle.xyz), picks the most reliable match, and edits the post's caption to add a link to the original, credited to the artist when Fluffle knows who that is. You don't have to search for sources or paste links by hand.

> [!NOTE]
> Inside Telegram the bot calls itself **Source Bot**: that name appears in its log output (`SourceBot`), its class name, and its help text.

## Table of contents

- [✨ Features](#-features)
- [🧭 How it works](#-how-it-works)
- [🧰 Tech stack](#-tech-stack)
- [🚀 Getting started](#-getting-started)
- [🔧 Configuration](#-configuration)
- [🎮 Usage](#-usage)
- [🌐 Supported platforms](#-supported-platforms)
- [📂 Project structure](#-project-structure)
- [🩺 Troubleshooting & FAQ](#-troubleshooting--faq)
- [🙏 Credits](#-credits)

## ✨ Features

**🔍 Automatic sourcing**
- Picks up new photos and image documents in the channels it monitors
- Searches verified local matches first, then Fluffle, then any enabled fallback providers
- Adds a clickable artist credit or source link under the existing caption

**🎯 Careful attribution**
- Automatically credits an exact or independently corroborated match with trustworthy artist evidence, such as valid e621 artist tags or a registered artist’s publication
- Keeps uploader names and visual similarities as evidence for review
- Prefers an original publication when the source URL can be linked to a verified artist account

**🤝 Leaves your edits alone**
- Ignores posts published before the bot started
- Records sourced posts in the SQLite database (`attribution.sqlite3`) to avoid applying a second credit; an existing `edited_posts.json` is imported once
- Skips a caption update when the bot has already received a manual edit for that post
- If no confident match is found, the post is left unchanged

**📡 Channel management**
- Add and remove channels from Telegram; the list is saved to `monitored_channels.json`
- Before a channel is added, the bot checks that it has the **Edit messages** right there
- Stop or resume a single channel, or pause and resume everything at once
- `/list_channels` shows each channel's title, ID and 🟢/🔴 status

**🔒 Access control**
- Only the Telegram account configured in `ADMIN_ID` can issue commands, and only in a private chat with the bot

**🛡️ Fluffle-friendly networking**
- Sends one request at a time, at least 2 seconds apart, as Fluffle's one-concurrent-request rule requires
- Makes up to 3 attempts, waiting 2 s and then 4 s, on HTTP 429, 500 and 503 responses, timeouts and network errors
- Shrinks images to at most 2048 px on the longest edge by default, to stay under Fluffle's 4 MiB / 16 MP limits
- Sends a User-Agent that identifies your app, which Fluffle requires

**📦 Deployment options**
- Run it directly, as a **systemd** service (installer script included), or in **Docker**

## 🧭 How it works

### The sourcing pipeline

The bot checks verified Telegram file IDs and exact image fingerprints before making network requests. It searches Fluffle first, FuzzySearch and SauceNAO together when enabled, then e621 IQDB and optional Google Web Detection. Each stage stops once the accumulated evidence supports an automatic credit. Downloads are limited to 20 MB (the Bot API limit) and 40 megapixels (`PICSOURCER_MAX_IMAGE_PIXELS`), and the image is encoded once as a JPEG for the providers. Posts that can never be searched (too large, not a readable image) are recorded as skipped.

If no provider can verify an artist, the bot can still append a Fluffle `exact` match as a source link such as **on Bluesky**. A `tossUp` match is only linked when another provider matched the same post; otherwise it goes to review. Links are only published for allowlisted hosts (e621/e926, Fur Affinity, X/Twitter, Bluesky, DeviantArt, Inkbunny, Weasyl, Furry Network, pixiv, SoFurry). If there is no usable source link, the bot collects matching evidence for private review. It can use local OCR to look for signatures around image edges and compare perceptual hashes with previously verified images. A miss is retried after 24 hours and seven days. Weak leads (OCR handles, similar verified images, Google full-image pages, IQDB near matches, an unconfirmed `tossUp`) are kept and merged across those retries, and a post that still has any lead when the retries run out goes to review with a notification. A transient remote failure (timeout, network error, HTTP 408/429/5xx, Telegram error) is retried after 2, 5 and 15 minutes first. The bot's own provider pacing (`rate_limited` in the log) does not trigger these quick retries when other providers answered, so paid calls (Google Vision, the SauceNAO quota) are not repeated; the post follows the normal 24-hour schedule instead. One queued e621 IQDB search waits for its slot (IQDB allows one search a minute) instead of failing at once. A post whose processing crashes three times is closed: it goes to review if it holds evidence or a decided source, otherwise it is recorded as skipped (`internal_error`). A failed caption edit caused by flood control or a network error is retried with backoff (1 min to 6 h); a deleted post is dropped without a notification. Manual edits cancel outstanding work for the post. Each post's caption, entities and inline keyboard are stored when it arrives, so a delayed result can still be applied after a restart; the edit keeps the post's inline keyboard. If the bot could not reach Telegram for more than about 23 hours (offline, or running without network), captions stored before that gap are not reused (Telegram may have dropped an owner's edit), and those results go to review instead. Each retry round confirms Telegram is reachable with a `getMe` call; the gap is checked at startup, when contact returns, and again right before each stored-caption edit.

An edited caption retains its existing text and appends a bold source link such as **by ArtistName** or **on Fur Affinity**.

### Authentication and channel management

```mermaid
sequenceDiagram
    actor Admin
    participant Bot as PicSourcer bot
    participant TG as Telegram Bot API
    participant Store as monitored_channels.json
    Admin->>Bot: /add_channel -100...
    Bot->>TG: getChatMember(channel, bot)
    TG-->>Bot: can_edit_messages = true
    Bot->>Store: save channel ID
    Bot-->>Admin: Channel added to the monitoring list
    Admin->>Bot: /stop, /resume, /pause
    Note over Bot: Stopped channels and the pause state<br/>are saved in attribution.sqlite3 and survive restarts
```

## 🧰 Tech stack

| Layer | Technology |
| --- | --- |
| Language | Python 3.11+ ([`pyproject.toml`](pyproject.toml)); the Docker image uses 3.12 |
| Telegram | [python-telegram-bot](https://python-telegram-bot.org/) ≥ 21.10 (asyncio, long polling) |
| HTTP | [aiohttp](https://docs.aiohttp.org/) ≥ 3.11.12, used for Fluffle requests and Telegram file downloads |
| Images | [Pillow](https://python-pillow.org/) ≥ 11.1, used to convert to RGB, resize and re-encode as JPEG |
| Configuration | [python-dotenv](https://github.com/theskumar/python-dotenv) ≥ 1.0.1, which loads `.env` automatically |
| Reverse search | [Fluffle](https://fluffle.xyz) HTTP API (`/v1/search`) |
| Deployment | Docker (`python:3.12-slim`), systemd, Replit config (`.replit`) |

## 🚀 Getting started

### Prerequisites

- A machine that stays online, such as a VPS or cloud server (Debian/Ubuntu steps below), or any host with Docker
- **Python 3.11+** and **git**
- A **bot token** from [@BotFather](https://t.me/BotFather). That is the only Telegram credential you need: there is no `api_id`/`api_hash` and no user-account session.
- A Telegram **channel** where you can add admins
- No Fluffle API key: the API is public, and you only need to identify yourself with a User-Agent

### 1. Create the bot and add it to your channel

1. Send `/newbot` to [@BotFather](https://t.me/BotFather) and copy the token it gives you.
2. Add the bot to your channel as an **administrator** with the **Edit messages of others** right (`can_edit_messages` in the Bot API).
3. Find the channel ID. It starts with `-100`, and the bot suggests forwarding a channel post to [@userinfobot](https://t.me/userinfobot) to get it.

### 2. Install (Debian / Ubuntu)

```bash
sudo apt update && sudo apt install -y git python3 python3-venv
git clone https://github.com/uasneppy/PicSourcer.git
cd PicSourcer
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### 3. Configure

Create a `.env` file in the project folder. The bot loads it automatically.

```dotenv
# Required
TELEGRAM_BOT_TOKEN=123456789:replace-with-your-bot-token
ADMIN_ID=123456789

# Writable directory for monitored channels, reviews, and logs.
DATA_DIR=./data

# Identify your app to Fluffle (quote any value that contains spaces)
FLUFFLE_USER_AGENT="MyChannelSourcer/1.0 (by your-name on Telegram)"

# Optional tuning (see the Configuration section)
# LOG_LEVEL=INFO
# FLUFFLE_INCLUDE_NSFW=true
# FLUFFLE_ACCEPTED_MATCHES=exact,tossUp
# FLUFFLE_PLATFORMS="e621,Fur Affinity,Twitter"
```

> [!IMPORTANT]
> **Set `ADMIN_ID` to your numeric Telegram user ID.** Use your personal user ID rather than a username or channel ID. Restart the foreground bot after editing `.env`. For systemd, rerun the installer to copy the new configuration. If the ID is missing or invalid, private commands are disabled and monitoring continues for configured channels.

### 4. Run

<details open>
<summary><b>Option A: in the foreground</b> (for testing)</summary>

```bash
source venv/bin/activate
python bot.py
```

Run it from the project folder. With `DATA_DIR=./data`, the bot stores its runtime files under `./data`.

</details>

<details>
<summary><b>Option B: as a systemd service</b> (recommended for servers)</summary>

```bash
sudo bash install_service.sh
```

The installer checks `TELEGRAM_BOT_TOKEN` and `ADMIN_ID` before switching the service to a new release. It installs a copy of the application under `/opt/picsourcer` and builds dependencies in the release's virtual environment as the dedicated `picsourcer` user. The service reads a root-owned configuration copy from `/etc/picsourcer/picsourcer.env` and writes runtime state only under `/var/lib/picsourcer`.

For a migration from the previous checkout-based service, back up the old data directory and `edited_posts.json`. To carry this state over, stop the service during the migration, copy state files into `/var/lib/picsourcer`, and make the state files writable by the `picsourcer` user. The installer leaves existing files in that directory in place.

```bash
sudo systemctl status telegram_bot
sudo systemctl restart telegram_bot
sudo journalctl -u telegram_bot -f
```

Rerun the installer to publish code or configuration changes from the checkout.

</details>

<details>
<summary><b>Option C: with Docker</b></summary>

The image includes Tesseract with English language data and the provider benchmark CLI. Set `PICSOURCER_OCR=1` to enable local OCR. Pass the bot token, `ADMIN_ID`, and any provider credentials through your runtime `.env` file.

```bash
docker build -t picsourcer .
docker run -d --name picsourcer \
  --env-file .env \
  -e DATA_DIR=/data \
  -v picsourcer-data:/data \
  --restart unless-stopped \
  picsourcer
```

> [!WARNING]
> `docker run --env-file` keeps quotes as part of the value, so leave values **unquoted** in the file you pass to Docker.

Keep `/data` mounted to retain channels, verified attributions, reviews, and logs across container replacements.

</details>

## 🔧 Configuration

Settings are read from environment variables in [`config.py`](config.py). A `.env` file in the project folder is loaded automatically, but variables already set in the environment take precedence over it.

| Variable | Required | Default | Description |
| --- | :---: | --- | --- |
| `TELEGRAM_BOT_TOKEN` | ✅ | *(empty)* | Bot token from @BotFather. |
| `ADMIN_ID` | ✅ | *(empty)* | Numeric Telegram user ID allowed to use commands in a private chat. |
| `DATA_DIR` | – | `/data` | Writable directory for all runtime state. Set it to `./data` for foreground use. The systemd service uses `/var/lib/picsourcer`. |
| `MONITORED_CHANNELS` | – | *(empty)* | Comma-separated starting list of channel IDs. Only used when `$DATA_DIR/monitored_channels.json` does not exist. An empty or whitespace-only file means no channels (and channels can be added). If the file has other content that is not a JSON list, no channels are monitored, an error is logged, `/list_channels` reports it, and `/add_channel`/`/delete_channel` are refused until the file is fixed. |
| `LOG_LEVEL` | – | `DEBUG` | Python logging level, in any letter case: `DEBUG`, `INFO`, `WARNING` (or `WARN`), `ERROR`. An unknown value falls back to `DEBUG` with a warning. |
| `FLUFFLE_API_URL` | – | `https://api.fluffle.xyz/v1/search` | Fluffle search endpoint. |
| `FLUFFLE_USER_AGENT` | recommended | `PicSourcer/2.0 (by uasneppy on GitHub)` | The User-Agent Fluffle requires. Use the format `appName/version (by yourName on somePlatform)`. |
| `FLUFFLE_INCLUDE_NSFW` | – | `true` | Whether to include adult results. Boolean: `1`/`true`/`yes`/`on` or `0`/`false`/`no`/`off`, in any letter case. Most furry art and **all** Twitter/Bluesky results need it, because Fluffle marks every Twitter/Bluesky image as explicit. |
| `FLUFFLE_LIMIT` | – | `32` | How many candidate results Fluffle returns. Values outside 8–32 are clamped to that range. |
| `FLUFFLE_PLATFORMS` | – | *(empty = all)* | Comma-separated list of platforms to search. See [Supported platforms](#-supported-platforms). |
| `FLUFFLE_ACCEPTED_MATCHES` | – | `exact,tossUp` | Fluffle confidence tiers eligible for automatic source links. Only `exact` is linked on its own; `tossUp` needs another provider's match on the same post, otherwise it goes to review. Automatic artist credits from Fluffle also require `exact` and sufficient artist evidence. |
| `FLUFFLE_TIMEOUT` | – | `30` | Timeout in seconds for each Fluffle request. |
| `FLUFFLE_MAX_DIMENSION` | – | `2048` | Images are shrunk to this many pixels on the longest edge before upload. |
| `PICSOURCER_E621_METADATA` | – | on | Live e621 artist-tag lookup for e621 matches (boolean). When off, Fluffle e621 matches only get bare source links. |
| `PICSOURCER_MAX_IMAGE_PIXELS` | – | `40000000` | Largest image (width × height) the bot downloads and decodes; larger posts are skipped. One limit for the download check, the provider upload preparation and the fingerprint/OCR decode. Range 1,000,000–178,000,000; higher values need more memory per decode. |
| `PICSOURCER_LOG_FILE` | – | `$DATA_DIR/logs/bot.log` | Log file path; `none`, `off` or `0` logs to the console only. |

<details>
<summary><b>Settings that are set in code</b></summary>

| Setting | Location | Value |
| --- | --- | --- |
| Max photo download size | `config.py`, `MAX_FILE_SIZE` | 20 MB |
| Minimum gap between Fluffle requests | `image_search.py`, `_MIN_SEARCH_INTERVAL` | 2.0 s |
| Fluffle retries | `image_search.py`, `_query_fluffle` | 3 attempts on 429/500/503, timeouts and network errors; 2 s → 4 s backoff; other errors (e.g. 400) are not retried |
| Longest wait for a provider's rate-limit slot | `image_search.py`, `MAX_RATE_WAIT`; `providers.py`, `PROVIDER_MAX_WAIT` | 20 s (100 s for e621 IQDB); a longer wait fails at once with `rate_limited` and no request is sent |
| Confidence tier order | `config.py`, `MATCH_ORDER` | `exact` > `tossUp` > `alternative` > `unlikely` |
| Platform tie-break order | `config.py`, `PLATFORM_PRIORITY` | see [Supported platforms](#-supported-platforms) |
| e621 tags ignored as artist names | `config.py`, `META_ARTIST_TAGS` | `unknown_artist`, `anonymous_artist`, `avoid_posting`, `third-party_edit`, `sound_warning`, `epilepsy_warning`, `ai_generated`, `stable_diffusion`, `novelai`, `conditional_dnp`, `unknown_artist_signature` and others |
| Caption length cap | `bot.py`, `apply_source` | 1,024 UTF-16 code units (Telegram's count; most emoji count as 2) including the credit. Posts whose credit will not fit keep their original caption and are listed in `/review_source`. |

</details>

### Files written at runtime

| Path | Contents |
| --- | --- |
| `$DATA_DIR/monitored_channels.json` | JSON list of monitored channel IDs |
| `$DATA_DIR/edited_posts.json` | Legacy list of sourced or manually edited posts; imported once into `attribution.sqlite3` and no longer written |
| `$DATA_DIR/logs/bot.log` | Rotating log (10 MB per file, 5 backups), also printed to the console |
| `$DATA_DIR/attribution.sqlite3` | Verified sources, artist accounts, pending reviews, retry times, caption snapshots, edited posts, and the `/pause` and `/stop` state |

### Diagnostic logs

Set `LOG_LEVEL=DEBUG` to trace an image from its Telegram post ID through download, provider requests, and caption updates. Debug logs include HTTP statuses, request and rate-limit wait times, result counts by match tier, attribution decisions, OCR outcomes, and delayed retry state. Provider URLs, raw response bodies, and credentials are omitted from these diagnostics.

For Docker Compose, set `LOG_LEVEL: DEBUG` under the bot service's `environment:` if it currently sets `INFO` there. That setting takes precedence over `.env`. Recreate the bot container and collect its logs:

```sh
docker compose up -d --force-recreate bot
docker compose logs --since 30m --no-color bot > picsourcer-debug.txt
```

Use a few fresh posts to capture failures. The logs include channel and post IDs, so redact those if the channel is private.

### Optional providers and review

`PICSOURCER_PROVIDERS` is a comma-separated opt-in list. Leave it empty for Fluffle-only network search. Enable only services whose upload and account terms you accept.

| Entry | Destination | Credentials |
| --- | --- | --- |
| `FuzzySearch` | `api-next.fuzzysearch.net` | `FUZZYSEARCH_API_KEY` |
| `SauceNAO` | `saucenao.com` | `SAUCENAO_API_KEY` |
| `e621 IQDB` | `e621.net` | Anonymous by default, with paced requests |
| `e621 metadata` | `e621.net` | Anonymous, for artist tags and publication links on exact matches |
| `Google` | `vision.googleapis.com` | `GOOGLE_VISION_API_KEY` |

`PICSOURCER_OCR=1` enables local signature extraction when the `tesseract` executable and language data are installed. Extracted handles and URLs are review leads. Similar images from the verified cache are also review leads. The SQLite database at `$DATA_DIR/attribution.sqlite3` retains verified images, artist accounts and aliases, pending reviews, and retry times. Keep this file with the bot’s other runtime state.

Use these commands in your private chat with the bot from the account configured in `ADMIN_ID`:

- `/review_source [POST_ID]` lists pending reviews or shows the evidence and current image ID for a specific post.
- `/verify_source POST_ID IMAGE_ID HTTPS_URL Artist Name` records a verified attribution for the image ID reported by `/review_source`. The reply says whether the caption was updated. A temporary Telegram failure, `/pause` or `/stop` leaves the edit queued and it is applied automatically; if the bot has no usable stored copy of the caption (for example a post queued by an older release), the caption is not changed and the reply says so. Future reposts of that verified image can reuse the attribution.
- `/artist_account Artist Name | Alias | HTTPS_ACCOUNT_URL` registers a verified account and alias. Publication URL checks currently support X/Twitter status links and Bluesky post links under a registered account.
- Set `PICSOURCER_REVIEW_CHAT_ID` to the same ID as `ADMIN_ID` to receive optional review notifications.

### Provider benchmark

Use `benchmark.py` before enabling an experimental provider for routine use. Prepare a JSON manifest containing at least 200 distinct images from the intended channel mix, including at least 100 previous misses. Label the known artists and verified original publication URLs where available. Each entry looks like:

```json
{
  "image": "images/example.jpg",
  "previous_miss": true,
  "artists": ["Verified artist"],
  "original_urls": ["https://example.org/art/example"]
}
```

Run the benchmark with the same manifest for each provider:

```sh
venv/bin/python benchmark.py sample.json \
  --provider FuzzySearch --provider SauceNAO --provider 'e621 IQDB' \
  --report benchmark-results.json
```

The benchmark has no Telegram connection. Each explicitly selected remote provider receives the sample images. Use the report to compare coverage, recoveries over Fluffle, original publication rates, incorrect automatic credits, failures and latency. It reports source links without artist names separately from artist credits and keeps unresolved and unlabeled images visible. The staged report uses production attribution logic, available artist account data in read-only mode, and the configured e621 metadata setting. It bypasses the image cache to measure providers. The 99% threshold uses a one-sided 95% lower confidence bound and remains unjudged until there are at least 100 adjudicated automatic credits and no unlabeled credits. Use `--price PROVIDER USD_PER_REQUEST FREE_MONTHLY_REQUESTS` and `--monthly-images` to add a cost estimate. For a paid last-resort provider, use the expected monthly fallback volume when estimating costs.

To compare FuzzySearch’s local index, use the [official CLI](https://github.com/Syfaro/fuzzysearch-cli) with its downloaded database and the same sample:

```sh
fuzzysearch-cli match-images --database-path /path/to/dump.gz /absolute/sample/images per-file /tmp/fuzzy-results.csv
venv/bin/python benchmark.py sample.json --local-fuzzy-csv /tmp/fuzzy-results.csv --report local-comparison.json
```

The CSV supplies candidate URLs. Review and label those URLs before treating them as verified artist credits. This comparison also queries Fluffle for the baseline.

## 🎮 Usage

### Commands

The bot silently ignores commands from other accounts and commands sent outside your private chat.

| Command | What it does |
| --- | --- |
| `/start` | Shows a welcome message and a short list of commands. |
| `/add_channel <channel_id>` | Checks that the ID is `-100` followed by digits and that the bot can edit messages in the channel, then starts monitoring it. |
| `/delete_channel <channel_id>` | Removes a channel from the monitoring list. |
| `/list_channels` | Lists monitored channels with their title, ID and status. |
| `/stop <channel_id>` | Stops editing posts in one monitored channel. |
| `/resume <channel_id>` | Resumes a channel stopped with `/stop`. |
| `/pause [on\|off]` | Pauses or resumes processing for all channels; without an argument it toggles. |
| `/help` | Shows the command reference. |

### Typical flow

1. **Open a private chat.** Send `/start` from the account configured in `ADMIN_ID`.
2. **Add a channel.** Send `/add_channel -100XXXXXXXXXX`. The bot confirms once it has checked its admin rights.
3. **Post as usual.** Publish a photo in the channel. Shortly afterwards the caption gets a source link, if Fluffle finds a confident match.
4. **Manage channels.** Use `/list_channels` to check status, `/stop` and `/resume` for individual channels, and `/delete_channel` to remove one.
5. **Pause everything.** Send `/pause on` (or `/pause`) to stop processing in every channel, and `/pause off` (or `/pause` again) to resume.

### Channel status icons

| Icon | Status | Meaning |
| :---: | --- | --- |
| 🟢 | **Active** | The bot is sourcing new photo posts in this channel. |
| 🔴 | **Stopped** | The channel was stopped with `/stop`, so its posts aren't edited. |

> [!NOTE]
> The `/stop` and `/pause` states are saved and survive restarts.

## 🌐 Supported platforms

The bot can link to any platform Fluffle indexes. These eight have display names and a tie-break rank in [`config.py`](config.py):

| Rank | Platform | `FLUFFLE_PLATFORMS` value |
| :---: | --- | --- |
| 1 | e621 | `e621` |
| 2 | Fur Affinity | `Fur Affinity` |
| 3 | Weasyl | `Weasyl` |
| 4 | Inkbunny | `Inkbunny` |
| 5 | Furry Network | `Furry Network` |
| 6 | DeviantArt | `DeviantArt` |
| 7 | Twitter (X) | `Twitter` |
| 8 | Bluesky | `Bluesky` |

When two accepted results share the same confidence tier, the higher-ranked platform wins, and Fluffle's score decides the rest. A platform Fluffle adds later is still linked, but under its raw name and ranked last. Fluffle treats platform names case-insensitively ([API docs](https://fluffle.xyz/api/)), and an invalid name makes the request fail with HTTP 400.

## 📂 Project structure

```text
PicSourcer/
├── bot.py                   # Entry point: SourceBot class, commands, channel-post pipeline, caption editing
├── image_search.py          # Fluffle client: pacing, retries, result ranking, artist-credit cleanup
├── config.py                # Environment config, Fluffle tuning, platform tables, channel list storage
├── utils.py                 # Downloads Telegram photos within the size limit
├── logger.py                # "SourceBot" logger: console output plus rotating bot.log
├── requirements.txt         # pip dependencies
├── pyproject.toml           # Project metadata (picsourcer 2.0.0, Python >= 3.11)
├── Dockerfile               # python:3.12-slim image that runs `python bot.py`
├── .dockerignore            # Keeps .env, venv, logs and caches out of the image
├── .gitignore               # Keeps .env, Telethon sessions, cookie exports, logs and runtime data out of git
├── telegram_bot.service     # systemd unit for the unprivileged picsourcer service
├── install_service.sh       # Installs, enables and starts the systemd service
├── monitored_channels.json  # Empty placeholder; the live list is kept in $DATA_DIR
└── .replit                  # Replit workspace config
```

## 🩺 Troubleshooting & FAQ

| Symptom | Likely cause and fix |
| --- | --- |
| `PermissionError` or `Read-only file system` for `/data` at startup | The default `DATA_DIR` isn't writable. Set `DATA_DIR=./data` (or another writable path). |
| Crash in `logger.py` at startup (`TypeError` or `AttributeError`) | Older releases required an uppercase `LOG_LEVEL`. Current releases accept any case and fall back to `DEBUG` for an unknown value. |
| `/add_channel` replies *Invalid channel ID format* | Channel IDs are `-100` followed by digits. |
| `/add_channel` says the bot *lacks editing permissions* | Give the bot the **Edit messages of others** admin right in that channel. |
| `/add_channel` replies *Channel not found* or *Failed to add channel* | The ID is wrong, or the bot hasn't been added to the channel as an admin. |
| The bot stays silent in your private chat | Check that `ADMIN_ID` matches your numeric Telegram user ID and restart the bot after changing it. |
| Photo posts never get a source | Work through this checklist:<br/>• the channel shows 🟢 in `/list_channels`<br/>• `/pause` isn't switched on<br/>• Telegram identified the attachment as a photo or image document<br/>• it was posted after the bot started<br/>• `FLUFFLE_INCLUDE_NSFW=true`<br/>• `FLUFFLE_ACCEPTED_MATCHES` isn't too strict<br/>Then set `LOG_LEVEL=DEBUG` and look in the log for `No source found for message`. |
| Log shows `Fluffle search failed (http_400)` | Check `FLUFFLE_PLATFORMS` for typos, and for literal quotes if you use Docker's `--env-file`. |
| Log shows `Fluffle rate-limited (429)` | The bot already retries. Make sure only one copy of the bot is running against Fluffle. |
| A post I edited by hand never got a source | This is intended: posts edited by hand are skipped and remembered in `attribution.sqlite3`. |

<details>
<summary><b>Frequently asked questions</b></summary>

**Does it change old posts?**
No. Only posts published after the bot starts are processed.

**What happens if no source is found?**
Nothing. The post stays exactly as it was.

**Who is the "by …" name?**
Whatever Fluffle lists as credits. On e621 these come from the artist tags. On other platforms it's usually the account that uploaded the image, which isn't always the artist.

**Is my caption formatting kept?**
The bot keeps the caption text and its Telegram entities, including hidden links and formatting, then appends the source credit. If the result exceeds Telegram's caption limit, the caption remains as written.

**What about albums or images sent as files?**
Telegram delivers each image in an album as a separate message. Photos and documents with an image MIME type can each get a source link.

**Can several people manage the bot?**
Only the Telegram account configured in `ADMIN_ID` can manage the bot.

**Do I need a Fluffle account or API key?**
No. Fluffle only asks for an identifiable User-Agent and one request at a time, and the bot handles both.

</details>

### Known limitations

- Telegram offers no conditional caption update. An edit made after the bot submits its request can race that update.

- The bot uses Fluffle's `/v1/search` endpoint, which Fluffle now calls legacy and doesn't recommend for new projects.

Need more help? [Open an issue](https://github.com/uasneppy/PicSourcer/issues).

## 🧪 Tests

```bash
pip install -r requirements-dev.txt
pytest
```

The suite uses fakes only: no network, no real tokens, and it ignores your `.env`, so it is safe to run next to a live bot.

## 🙏 Credits

- **[Fluffle](https://fluffle.xyz)** provides the reverse-image search for furry art that does the matching. Please follow its usage policy: set an identifiable `FLUFFLE_USER_AGENT` and send one request at a time.
- **[python-telegram-bot](https://python-telegram-bot.org/)**, **[aiohttp](https://docs.aiohttp.org/)**, **[Pillow](https://python-pillow.org/)** and **[python-dotenv](https://github.com/theskumar/python-dotenv)** are the libraries the bot is built on.

<div align="center">

<sub>Credit the artists whose work you share. 🎨</sub>

</div>
