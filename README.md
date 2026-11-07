# [StockExample_bot](https://github.com/viduxsh/StockExample_bot)

[![LICENSE](https://img.shields.io/badge/license-MIT-lightgrey.svg)](https://github.com/viduxsh/StockExample_bot/blob/main/LICENSE)

# Telegram Bot Template Setup

This guide will walk you through setting up and running your Telegram Bot using Docker.

## Prerequisites
- [Docker](https://docs.docker.com/get-docker/) installed.
- [Docker Compose](https://docs.docker.com/compose/install/) installed.
- A Telegram Bot Token from [@BotFather](https://t.me/BotFather).

## Installation Steps

1. **Clone or copy the project files** to your desired directory.

2. **Configure Environment Variables**:
   - Copy the `.env.example` file and rename it to `.env`:
     ```bash
     cp .env.example .env
     ```
   - Open the `.env` file and replace `your_bot_token_here` with the token you got from BotFather.
   - You can also set `ADMIN_IDS` (comma separated Telegram user IDs) to receive automatic startup and shutdown notifications from the bot.

3. **Build and Run the Docker Container**:
   - Open a terminal in the project directory.
   - Run the following command to start the bot in the background:
     ```bash
     docker-compose up -d --build
     ```

4. **Check Logs (Optional)**:
   - To verify that the bot is running properly, you can check the logs using:
     ```bash
     docker-compose logs -f
     ```

5. **Stop the Bot**:
   - To stop the bot, use:
     ```bash
     docker-compose down
     ```

## 🌟 Features

This bot is a template that includes several advanced features of the Telegram Bot API:

- **Business / Secretary Mode**: Attach the bot to your personal Telegram Premium account. It will automatically reply on your behalf in private chats based on your auto-reply rules. Messages sent by the account owner are silently skipped (no "send to self" error).

- **Auto-replies Engine**: Create dynamic auto-reply rules directly from Telegram:
  ```
  /setreply <keyword> # <response> [# <mode>] [# <delay>]
  ```
  - **Supported modes:**
    - `contains` — replies if the keyword is contained in the message (default)
    - `match` — replies only on an exact match
    - `first` — replies to each user's first message; resets after 24 hours of inactivity
    - `time:<duration>` — sends periodic messages using the `d,h,m,s` formula
      - E.g. `time:1d`, `time:12h`, `time:30m`, `time:1d2h30m`
      - ♻️ **The periodic job survives bot restarts** (reloaded from `autoreplies.json` on startup)

  - **Optional delay** — `d,h,m,s` formula, e.g. `3s`, `1m`, `# delay:30s`:
    - Delay ≤5s: uses `asyncio.sleep` with an interactive typing indicator (`TYPING`, `UPLOAD_PHOTO`, etc.)
    - Delay >5s: scheduled with **JobQueue** and **persisted to disk** in `pending_delays.json`
    - ♻️ **Persistence across restarts:** Delayed messages survive bot restarts and are automatically restored or delivered at startup.

- **Replies with Media and Captions**:
  Add media variables at the beginning of the reply; the remaining text becomes the caption:
  ```
  /setreply photo # $media look at this lovely photo from $user # contains
  ```
  - `$media` — uses any media sent by the user (photo, document, video, audio, etc.)
  - `$photo`, `$file`, `$document`, `$video`, `$audio` — type-specific variants
  - Supports local files (`./data/logo.jpg`), URLs (`https://...`), and Telegram `file_id`s
  - Automatically falls back to plain text if sending the media fails

- **Custom Variables & Media System** — use placeholders in auto-replies:
  - **System variables:** `$user` (→ `@username` or name), `$first_name`, `$last_name`, `$username`, `$full_name`, `$id`, `$language`
  - **Media variables:** Set a variable pointing to a file or `file_id` and use it in replies:
    - Text: `/setvar shop_name My Store`
    - Local file/URL: `/setvar logo ./data/logo.png`
    - **Capture media directly:** Reply to a photo/file/video with `/setvar <name>` (or send it with `/setvar <name>` as the caption). The file is automatically downloaded and saved to `data/<user_id>/<name>.<ext>`.
    - All photos/documents received from users (in regular chats or business mode) are stored in their respective `data/<user_id>/` folders.
    - Use in a reply: `/setreply info # $logo Here is the store information for you, $user!`

- **Conversation Handler**: Interactive flows (e.g. a feedback survey with `/feedback`).

- **Inline Queries**: Use the bot in any chat by typing `@BotUsername query`.

- **Job Queue / Timer**: Use the `d,h,m,s` formula for user timers (`/timer 10s`, `/timer 30m`, `/timer 1d`).

- **Payments**: Payment example using Stripe Test (`/buy`).

- **On-the-fly File Generation**: Create and send dynamic files (`/dynamic`).

- **Media Groups & Formatting**: Photo albums (`/album`) and MarkdownV2 (`/format`).

- **Admin Commands**: `/resetfirst` (resets the 24-hour inactivity tracker), `/stats` (log information), automatic error handling.

- **Advanced Multi-Tier Logging**: Professional logging architecture aligned with the `mytestbot` project standard:
  - `bot.log` — All INFO+ operational events with automatic rotation (5 MB × 3 backups).
  - `errors.log` — Only actual errors and unhandled exceptions (2 MB × 3 backups).
  - `log.txt` — Chronological historical log in `mytestbot` format (`<user>| <action> | date:...` and `Server| Online/Offline`).
  - `data.txt` — Permanent database of unique registered users.
  - `operations_log.jsonl` — Structured log in JSON Lines format for programmatic analysis.
  - Download all log files directly in chat using `/stats`, `/log`, or the interactive buttons.

---

## 🪵 Logging System Architecture

The bot implements a multi-tier logging system centrally managed by `utils/logger.py`:

| Target | Level | File Path | Rotation / Retention | Description |
|---|:---:|---|:---:|---|
| **Console / Docker** | `INFO+` | Standard Output (`stdout`) | Managed by Docker | Real-time output visible with `docker compose logs -f` |
| **Operational Log** | `INFO+` | `data/bot.log` | 5 MB × 3 files | Application events, commands, startup, and shutdown |
| **Error Log** | `ERROR+` | `data/errors.log` | 2 MB × 3 files | Unhandled exceptions and stack traces (filtered to remove network noise) |
| **Historical Log** | - | `data/log.txt` | Append-only | `mytestbot`-format audit log for event history and server status |
| **Registered Users** | - | `data/data.txt` | Unique entries | User database of all registered users |
| **Structured Log** | - | `data/operations_log.jsonl` | Append-only | Detailed log in JSONL format for parsing and statistics |

### 🛡️ Transient Network Error Filter (`TransientNetworkFilter`)
Telegram bots using long polling periodically experience normal network disconnections (`httpx.ReadError`, `Bad Gateway`, `NetworkError`, `Timed out`, `ConnectError`). The filter catches these events:
- They are downgraded or silenced without cluttering `errors.log`.
- `errors.log` contains only actual application bugs and critical exceptions.

### 📥 Log Download and Management for Administrators
- **/stats**: Shows the size and line count of all log files, the total number of registered users, and an **interactive inline keyboard** with buttons to download any file with one tap.
- **/log [bot|err|txt|users|op]**: Sends the requested file directly as a document attachment (or opens the selection menu if no argument is provided).
- **/ip**: Shows the server's external public IP address.
- **/users**: Shows the list and total number of users registered in `data.txt`.

## 🛑 Graceful Shutdown and Restart Handling (POSIX Signals & Docker)

The bot implements robust, advanced container and process lifecycle management, ensuring clean closure of network connections, atomic saving of all persistent data (`PicklePersistence`, `pending_delays.json`, `variables.json`), and real-time notifications to all administrators configured in `ADMIN_IDS`.

### 📡 Managed POSIX Signals

| Signal | Value | Bot Behavior | Typical Source |
|---|:---:|---|---|
| **`SIGTERM`** | 15 | **Graceful Shutdown**: stops long polling, waits for active jobs, flushes `bot_persistence` to disk, sends `🛑 Bot offline (SIGTERM).` to admins, and exits cleanly (code 0). | `docker stop`, `docker-compose down`, `docker restart` |
| **`SIGINT`** | 2 | **Graceful Shutdown**: same as SIGTERM, with the notification `🛑 Bot offline (SIGINT).`. | Interactive keyboard interrupt (`Ctrl+C`) |
| **`SIGHUP`** | 1 | **Graceful Restart**: saves the state, sends `🔄 Bot restarting (SIGHUP)` to admins, and immediately reloads the bot via `os.execv` (or restarts the container). On startup, it sends `🚀 Bot online.`. | `docker kill -s SIGHUP <container>` or `kill -1 <pid>` |
| **`SIGQUIT`** | 3 | **Graceful Shutdown**: controlled shutdown with the notification `🛑 Bot offline (SIGQUIT).`. | `Ctrl+\` in a terminal or `kill -3 <pid>` |
| **`SIGABRT`** | 6 | **Graceful Shutdown**: catches the abort signal and performs an emergency flush. | System abort signal |

> [!NOTE]
> Signal detection is dynamic and cross-platform: in **Linux/Docker**, all POSIX signals (`SIGTERM`, `SIGINT`, `SIGHUP`, `SIGQUIT`, `SIGABRT`) are active; on **Windows**, supported native signals are registered without raising `AttributeError`.

---

### 🐳 Docker and Docker Compose Configuration

The `docker-compose.yml` file and `Dockerfile` are optimized for signal and lifecycle management:

1. **`init: true`** (in `docker-compose.yml`):
   - Enables Docker's lightweight init system (`tini`) as **PID 1**.
   - Ensures immediate forwarding of signals (`SIGTERM`, `SIGINT`, `SIGHUP`, `SIGQUIT`) to the bot's Python process.
   - Prevents zombie process accumulation inside the container.

2. **`stop_signal: SIGTERM` & `STOPSIGNAL SIGTERM`**:
   - Explicitly defines `SIGTERM` as the standard stop signal in both the image (`Dockerfile`) and the Compose service.

3. **`stop_grace_period: 30s`**:
   - Extends Docker's grace period from 10 to 30 seconds before a forced `SIGKILL` is sent.
   - This allows in-progress network calls (the Telegram long-polling timeout is set to 30 seconds) and shutdown notifications to administrators to complete without being interrupted.

4. **`restart: unless-stopped`**:
   - Keeps the bot running, automatically restarting it if the host machine restarts, an unexpected crash occurs, or a controlled restart is initiated.

---

### ⚡ Telegram Commands for Administrators

Administrators listed in `ADMIN_IDS` can control the bot's status directly from chat:

- **`/restart`**:
  - Saves the in-memory state.
  - Sends a restart notification to admins.
  - Reloads the Python process (and container).
  - Once startup is complete, sends the `🚀 Bot online.` notification.
- **`/shutdown`**:
  - Saves the state to disk and gracefully shuts down the process, closing all sessions.

---

### 💻 Practical Terminal Examples

```bash
# Graceful shutdown with docker compose (SIGTERM with a 30s grace period)
docker-compose down

# Gracefully restart the container (SIGTERM followed by a new startup)
docker-compose restart

# Immediately hot-reload via SIGHUP (without recreating the container)
docker kill -s SIGHUP stockexamplebot_container

# Stop via SIGTERM
docker kill -s SIGTERM stockexamplebot_container
```

---

## ♻️ Bot Restart and Persistence Notes
Saved data is stored in the `data/` directory (mounted as a local Docker volume):

| Feature | Survives bot restart? | How is it handled? |
|---|:---:|---|
| **`time` rules (periodic)** | ✅ **Yes** | Reloaded from `autoreplies.json` and rescheduled in JobQueue on each restart |
| **Pending delayed messages** | ✅ **Yes** | Persisted in `pending_delays.json`; expired messages are sent immediately at startup and future ones are rescheduled |
| **Custom variables** | ✅ **Yes** | Persisted in `variables.json` |
| **Auto-reply rules (`contains`, `match`)** | ✅ **Yes** | Persisted in `autoreplies.json` |
| **"First seen" state (`first` mode)** | ⚠️ Reset | Kept in memory (cleared on restart or after 24 hours of inactivity) |

## 🔄 Updating the Bot

When you modify the source code (e.g. adding new handlers) or modify the dependencies in `requirements.txt`, **you must rebuild the Docker image**.

Here is the correct procedure to update the bot in production or locally:

1. Stop the current bot and rebuild the image:
   ```bash
   docker-compose down
   docker-compose up -d --build
   ```
2. Any data saved by the bot (like `messages.txt` in the `data/` folder) will **not** be lost, because it is mapped to a local volume.
