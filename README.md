# StockExample

Dockerized Telegram bot template featuring Business / Secretary mode, a persistent auto-reply engine, timers, dynamic media, payments, inline queries, role-based contextual menus, and live configuration via `.env`.

---

## 🚀 Key Features

### 👤 User Features
- **Business / Secretary Mode**: Link a Telegram Business account to reply automatically in private chats using configured rules.
- **Authorized Secretary Users**: Telegram IDs listed in `SECRETARY_ALLOWED_USERS` can connect their account to secretary mode and manage their own rules and variables; administrators in `ADMIN_IDS` are always authorized.
- **Auto-Reply Engine**: Dynamic rules managed directly from Telegram.
- **Media & Caption Replies**: Photos, documents, videos, audio, local files, HTTP(S) URLs, and Telegram `file_id`s.
- **Custom Variables**: `$user`, `$first_name`, `$last_name`, `$username`, `$full_name`, `$id`, `$language`, plus custom text and media variables.
- **Conversation Handler**: Interactive multi-step survey flow via `/feedback`.
- **Inline Queries**: Trigger inline results from any chat via `@BotUsername query`.
- **Job Queue / Timers**: User timers with duration syntax such as `/timer 10s`, `/timer 30m`, `/timer 1d`.
- **Payments**: Telegram test payment invoice flow via `/buy`.
- **Dynamic Files**: In-memory file generation and delivery via `/dynamic`.
- **Media Groups & Formatting**: Photo albums via `/album` and MarkdownV2 examples via `/format`.

### Auto-Reply Engine
Base command:

```text
/setreply <keyword> # <response> [# <mode>] [# <delay>]
```

Available modes:
- `contains` — Reply when the incoming message contains the keyword (default).
- `match` — Reply only on an exact match.
- `first` — Reply to a user's first message (evaluated with priority before `match`/`contains`; resets automatically after 24 hours of inactivity or manually via `/resetfirst`).
- `time:<duration>` — Send a periodic inactivity message; e.g. `time:1d`, `time:12h`, `time:30m`, `time:1d2h30m` *(Note: in Telegram Business / Secretary mode, Telegram restricts follow-ups to ~24 hours after the user's last message; intervals `> 1d` will return `Business_peer_usage_missing` / `Peer_id_invalid` unless the user started the bot directly)*.

Optional delays with `d, h, m, s` (e.g. `3s`, `1m`, `# delay:30s`):
- Delays up to 5 seconds: `asyncio.sleep` with an interactive typing/upload chat action.
- Delays over 5 seconds: scheduled via `JobQueue` and persisted to disk (`pending_delays.json`).
- Active timers and pending delayed replies survive bot restarts.

Available media variables:
- `$media`, `$photo`, `$file`, `$document`, `$video`, `$audio`.
- Local paths such as `./data/bot_logo.jpg`, HTTP(S) URLs, or Telegram `file_id`s.
- Capture media directly by replying to a photo, document, or video with `/setvar <name>`.
- Photos and documents received in direct **user-bot** chats are stored under `data/<user_id>/` (media in **user-to-user** Telegram Business / Secretary chats are not saved to disk).
- Automatic fallback from media to text if Telegram rejects a media attachment.

### ⚙️ Role-Based Contextual Menus & Admin Panel
- **Contextual Telegram `/` Command Menu**: Scoped automatically per role via `BotCommandScopeDefault` (Users) and `BotCommandScopeChat` (Secretary users & Admins).
- **In-Chat Contextual Menu (`/start`, `/menu`, `/help`)**: Divided hub for Admins (`Admin Section`, `Secretary Section`, `User Section`), dedicated Secretary menu for authorized users, and standard User menu for everyone else.
- `/resetfirst [user_id|all]` — Reset the first-message tracker (stored in `data/first_seen.json` + `user_data`).
- `/stats` — Display log and user statistics with inline download buttons.
- `/log [bot|err|txt|users|op]` — Download specific log or data files.
- `/ip` — Show the server's public IP address.
- `/users` — List registered users from `data/data.txt`.
- `/config` — Inspect and edit `.env` metadata and settings live.
- `/secretary` — Manage personal pause state (`/secretary pause`) and, for admins, the global toggle and allowed users (`/secretary toggle`, `/secretary add <id>`, `/secretary del <id>`).
- `/broadcast` — Announcements.

### 🛡️ Reliability & Architecture
- State persistence with `PicklePersistence` (`data/bot_persistence`).
- Persistent files are resolved relative to the project and stored in the mounted `data/` directory, independent of the shell's current directory.
- JSON persistence for auto-replies (`autoreplies.json`), first-seen tracking (`first_seen.json`), pending delays (`pending_delays.json`), variables (`variables.json`), secretary pause state (`secretary_state.json`), and business connections (`business_connections.json`).
- Automatic synchronization of Telegram profile short/extended descriptions (`setMyShortDescription` / `setMyDescription`).
- Graceful handling of `SIGTERM`, `SIGINT`, `SIGHUP`, `SIGQUIT`, and `SIGABRT`.
- Pre-downloading of URL media bytes to prevent Telegram HTTP fetch failures.
- Docker `HEALTHCHECK` powered by `data/.heartbeat` (updated every 15 seconds).

---

## 🪵 Logging Architecture

| Target | Level | File | Rotation / Retention | Description |
|---|:---:|---|:---:|---|
| Console / Docker | `INFO+` | stdout | Managed by Docker | Output via `docker compose logs -f` |
| Operational Log | `INFO+` | `data/bot.log` | 5 MB × 3 backups | Commands, events, and startup/stop |
| Error Log | `ERROR+` | `data/errors.log` | 2 MB × 3 backups | Exceptions and stack traces |
| Historical Log | - | `data/log.txt` | Append-only | User events and server status |
| Users Database | - | `data/data.txt` | Unique records | Registered users list |
| Structured Log | - | `data/operations_log.jsonl` | Append-only | JSONL event stream |

### 🛡️ Transient Network Filter
Temporary network glitches (`httpx.ReadError`, `NetworkError`, `TimedOut`, 502/504) are logged as warnings instead of polluting `errors.log`, keeping `errors.log` reserved for application bugs and critical failures.

---

## 📦 Project Structure

```text
StockExample_bot/
├── bot.py                  # Entrypoint, polling, healthcheck heartbeat, and lifecycle
├── config.py               # Runtime configuration and direct .env persistence
├── Dockerfile              # Docker image definition + HEALTHCHECK
├── docker-compose.yml      # Container, volumes (.env + data), signals, and healthcheck
├── requirements.txt        # Python dependencies
├── .env                    # Local environment configuration
├── .env.example            # Configuration template
├── README.md               # Documentation
├── handlers/
│   ├── admin.py            # Admin commands, stats, logs, config panel, broadcast
│   ├── autoreply.py        # Auto-reply engine, first-seen tracking, variables, timed jobs
│   ├── basic.py            # /start, /menu, /help, media echo, dynamic files, formatting
│   ├── business.py         # Telegram Business / Secretary mode and /secretary command
│   ├── conversation.py     # Multi-step /feedback conversation handler
│   ├── inline.py           # Inline query handler
│   └── payment.py          # Payment test commands
├── utils/
│   ├── __init__.py
│   ├── logger.py           # Console/file rotating loggers and transient network filter
│   ├── menus.py            # Role-based contextual menus and scoped Telegram commands
│   ├── time_parser.py      # Duration formula parser (d, h, m, s)
│   └── variables.py        # Variable resolution and media download/alias helpers
└── data/                   # Persistent volume (logs, persistence, rules, variables, .heartbeat)
```

---

## ⚙️ Environment Configuration (`.env`)

Copy `.env.example` to `.env`:

```env
BOT_TOKEN=123456789:ABCdefGhIJKlmNoPQRsTUVwxyZ
ADMIN_IDS=187836627,123456789
BOT_NAME=StockExample
BOT_VERSION=v2026.11.14
BOT_DESCRIPTION="Sample bot for managing Telegram content and features."
OWNER=@viduxsh
CHANGELOG=v2026.11.14 - Initial release
PAYMENT_PROVIDER_TOKEN=
SECRETARY_ALLOWED_USERS=111111111,222222222
SECRETARY_ENABLED=true
```

| Variable | Description |
|---|---|
| `BOT_TOKEN` | Telegram bot token from `@BotFather` |
| `ADMIN_IDS` | Comma-separated numeric Telegram user IDs for administrators |
| `BOT_NAME` | Display name shown in bot responses and Telegram profile |
| `BOT_VERSION` | Bot version string |
| `BOT_DESCRIPTION` | Base bot description |
| `OWNER` | Owner Telegram username |
| `CHANGELOG` | Release notes (supports `\n`) |
| `PAYMENT_PROVIDER_TOKEN` | Optional Telegram payment provider token |
| `SECRETARY_ALLOWED_USERS` | Comma-separated Telegram IDs authorized for secretary mode; editable via `/config`, `/secretary add`, or `/secretary del` |
| `SECRETARY_ENABLED` | Enable or disable secretary mode globally (`true`/`false`); editable via `/config` or `/secretary toggle` |

`BOT_TOKEN`, `ADMIN_IDS`, and `PAYMENT_PROVIDER_TOKEN` are sensitive/startup settings: edit them directly in `.env` and restart the bot. The inline **Settings (.env)** button in the admin section opens the live editor for bot metadata and secretary settings; successful changes are written to `.env` before being applied in memory.

---

## 🤖 Telegram Commands

### User
- `/start` — Welcome message and role-based contextual menu.
- `/menu` — Open the contextual menu.
- `/help` — Role-aware command documentation.
- `/feedback` — Interactive conversation survey.
- `/timer <duration>` — Create a timer.
- `/buy` — Start the test payment flow.
- `/dynamic` — Generate and send a dynamic file.
- `/album` — Send a sample photo album.
- `/format` — MarkdownV2 formatting showcase.

### Secretary & Admin
- `/secretary`, `/setreply`, `/delreply`, `/listreplies`, `/setvar`, `/listvar`, `/deletevar`, `/resetfirst`
- `/stats`, `/log`, `/getlog`, `/ip`, `/users` (Admin only)
- `/config`, `/broadcast` (Admin only)

---

## 🐳 Docker Deployment & Management

### Start / Rebuild
```bash
docker compose up -d --build
```

### Logs
```bash
docker compose logs -f telegram-bot
```

### Status & Healthcheck
```bash
docker compose ps
docker compose down
```

### Hot-Reload via SIGHUP
```bash
docker kill -s SIGHUP stockexamplebot_container
```

`SIGHUP` flushes persisted bot state before replacing the process; `.env` is reloaded on startup, including values changed outside the running bot. Container restarts are handled by Docker's `restart: unless-stopped` policy.

> [!NOTE]
> `data/` and `.env` are mounted as persistent volumes. Updates and rebuilds preserve state, rules, timers, and registered users.

---

## 📋 Roadmap

- [ ] /
