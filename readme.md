# BookSailor v2.0

A Discord bot powered by Browserless RPA and Transmission RPC that lets users search for audiobooks, queue downloads automatically, and track live download progress in Discord.

## Features

- **Book Search (`/request-book`)**: Searches AudiobookBay via Browserless and presents an interactive dropdown (up to 25 results) with per-message isolated search sessions so multiple users can search concurrently.
- **Direct Download (`/direct-download`)**: Accepts an AudiobookBay book URL and extracts the metadata and magnet/torrent link in a single Browserless call before queuing it in Transmission.
- **Live Download Progress (`/downloads` & Auto-Updating Embeds)**:
  - Posts a progress embed when a download begins and updates it in place with a progress bar, percentage, status, downloaded/total size, speed, ETA, and peer counts.
  - Mentions the requesting user in the channel and DMs the bot owner when a download completes, with total size and elapsed time.
  - Sends deduplicated stalled and Transmission error alerts (and automatically clears stalled alerts if downloading resumes).
  - Tracks torrents by ID and hash so magnet link metadata resolution does not break notifications.

## Architecture

- **[scripts/bot.py](scripts/bot.py)** — Discord bot entry point and startup Browserless connectivity check.
- **[scripts/rpa.py](scripts/rpa.py)** — Stateless Browserless v2 Puppeteer automation for login, search, metadata extraction, and magnet/torrent lookup.
- **[scripts/transmission.py](scripts/transmission.py)** — Transmission RPC client and `TorrentSnapshot` status reader.
- **[scripts/download_tracker.py](scripts/download_tracker.py)** — Download lifecycle tracking, stalled/error/completion event evaluation, progress formatting, and TTL search session store.
- **[scripts/default_commands.py](scripts/default_commands.py)** — Discord slash commands (`/request-book`, `/direct-download`, `/downloads`), component handlers, and background progress monitor.

## Prerequisites

- A Discord Bot token ([Discord Developer Portal](https://discord.com/developers/applications))
- A running **Browserless v2** instance (e.g., `ghcr.io/browserless/chromium`)
- A running **Transmission** instance with RPC enabled
- Python 3.13+ (or Docker)

## Configuration

Copy `.env.example` to `.env` and fill in your values:

```bash
cp .env.example .env
```

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `DISCORD_TOKEN` | Yes | — | Discord bot token |
| `USERNAME` | Yes | — | AudiobookBay username |
| `PASSWORD` | Yes | — | AudiobookBay password |
| `DOWNLOAD_DIR` | No | — | Local download directory path |
| `BROWSERLESS_URL` | Yes | `http://localhost:3000` | Base URL for your Browserless v2 container |
| `BROWSERLESS_BASE_URL` | No | — | Alternative name for `BROWSERLESS_URL` |
| `BROWSERLESS_TOKEN` | No | — | Browserless API token (if authentication is enabled) |
| `BROWSERLESS_FUNCTION_URL` | No | — | Exact Browserless function endpoint override |
| `TRANSMISSION_HOST` | Yes | `localhost` | Transmission RPC hostname or container name |
| `TRANSMISSION_PORT` | No | `9091` | Transmission RPC port |
| `TRANSMISSION_USERNAME` | No | `user` | Transmission RPC username |
| `TRANSMISSION_PASS` | Yes | — | Transmission RPC password |
| `TRANSMISSION_DOWNLOAD` | No | `/downloads` | Target download directory in Transmission |
| `AUDIOBOOKBAY_BASE_URL` | No | `https://audiobookbay.lu` | Base URL used for search and relative torrent links |
| `ACCEPTED_BOOK_DOMAINS` | No | — | Comma-separated extra domains allowed for `/direct-download` |
| `DOWNLOAD_POLL_INTERVAL_SECONDS` | No | `30` | Poll interval in seconds for active downloads (minimum `10`) |
| `STALLED_ALERT_MINUTES` | No | `10` | Minutes without progress before sending a stalled alert |

## Running

### Docker

```bash
docker build -t booksailor .
docker run --env-file .env booksailor
```

Prebuilt images are also published to Docker Hub as `donkevlar/booksailor:latest`.

### Local Python

```bash
pip install -r scripts/requirements.txt
python scripts/bot.py
```

On startup, the bot verifies connectivity to your Browserless instance before connecting to Discord.

## Slash Commands

| Command | Description |
| --- | --- |
| `/request-book book:<title>` | Search AudiobookBay and select a book from the dropdown to download |
| `/direct-download url:<url>` | Download a book directly from an accepted AudiobookBay URL |
| `/downloads` | View live progress, speed, ETA, and peers for all active downloads |

## Testing

Run the unit test suite:

```bash
python -m unittest discover -s tests -v
```
