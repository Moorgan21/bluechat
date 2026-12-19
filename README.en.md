# 💬 Blue Chat

[فارسی](README.md) | **English**

![GitHub License](https://img.shields.io/github/license/Moorgan21/bluechat?color=007bff)
![Python Version](https://img.shields.io/badge/python-3.12-blue.svg?logo=python&logoColor=white)
![Docker Compatible](https://img.shields.io/badge/docker-compatible-cyan.svg?logo=docker&logoColor=white)
![Architecture](https://img.shields.io/badge/architecture-Async--Worker-orange)
![Monitoring](https://img.shields.io/badge/monitoring-Prometheus%20%26%20Grafana-green?logo=grafana&logoColor=white)

An anonymous chat bot for Telegram. Users are matched at random or by filters, and can also talk in small group rooms. Reports are judged by AI.

> **Live instance:** [@Blue_chat2bot](https://t.me/Blue_chat2bot)

> **Note:** The bot's interface, messages, and AI prompts are in Persian (Farsi), and the location data covers Iran.

## Contents

- [Features](#features)
- [Tech stack](#tech-stack)
- [Getting started](#getting-started)
- [Configuration](#configuration)
- [Testing](#testing)
- [Monitoring](#monitoring)
- [Scaling](#scaling)
- [Architecture](#architecture)
- [Project structure](#project-structure)
- [License](#license)

## Features

### Anonymous one-to-one chat

- **Random matching:** connect to an anonymous partner with one tap.
- **Filtered search:** by gender, age range, province, city, and distance (5, 10, 20, 50 km, or closest available). The distance filter requires a shared location.
- **Chat requests:** send a request from someone's public profile. The sender's identity is hidden until the recipient opens it. Requests expire after 5 minutes with a refund, and each user can have at most 5 pending.
- **Secure chat:** each user can stop their own messages from being forwarded or saved (Telegram's `protect_content`).
- **Delete and edit:** reply `del` or `حذف` to your own message to delete it on both sides. Edits to text messages are relayed to the partner.
- **Ending a chat:** requires confirmation, and is not possible in the first 10 seconds.
- **History cleanup:** after a chat ends, both users have 2 minutes to agree on a two-sided wipe or to report the conversation. After that, the server's stored text of the chat is deleted automatically (messages in Telegram are not touched).

### Group chat rooms

- Permanent rooms for 2 to 5 members, with a gender preference and a unique ID.
- Join by preferred gender. If no room has space, you wait in a queue for up to 2 minutes and are refunded on timeout.
- Messages are relayed to all members, with delete, edit, and secure mode support.
- Room status lists members, roles, profile links, and presence.
- The owner can close or reopen the room, remove members, delete any message, delete the room, and wipe its history.
- Members can step out temporarily (keeping membership) or leave for good. A room with only its owner left is deleted.
- A user can be in either a one-to-one chat or a room (or a queue for one), never both.

### Profiles and discovery

- Public profile with display name, bio, gender, age, province, city, and photo.
- Online status and last seen.
- Inline keyboards covering all 31 provinces of Iran and their cities.
- Block and unblock from any public profile, plus a silent mode.
- **People nearby:** PostGIS radius search (5, 10, 20, 50 km), up to 50 results sorted by most recently online, 20 per page. Locations older than 30 days are ignored.

### Anonymous and direct messages

- **Anonymous notes** through a personal link, with replies.
- **Direct messages** that show the sender's identity.
- The recipient can permanently block a sender.

### Coins

Every new user starts with 10 coins. All transactions are recorded in the database.

| Action | Coins |
|---|---|
| Invite a friend who completes their profile | +5 |
| File a report that is upheld | +5 |
| Search by a specific gender ("any" is free) | −2 |
| Send a chat request | −2 |
| Send a direct message | −1 |
| Join a room | −3 |
| Create a room | −20 |

Coins are refunded when a paid search is cancelled or times out, a chat ends with fewer than 3 messages, a chat request is rejected or expires, or a room queue is cancelled or times out.

### Moderation and safety

- **Profile photos** are checked by Google Gemini before being saved. If the check fails, the photo is rejected.
- **Profile reports** are judged by Gemini. An upheld report bans the reported user immediately.
- **Chat and message reports** are judged by DeepSeek. To report a single message, reply to it with `report` or `گزارش`.
- A dismissed report earns the reporter a warning. **5 warnings mean an automatic ban.**
- A ban takes effect at once: it ends the active chat or removes the user from their room, and blocks all further commands, messages, and buttons.
- **Anti-spam:** Redis sliding-window limits (12 messages in 5 s, 30 in 30 s, 8 commands or button presses in 10 s), followed by a 60 s block.
- Input is sanitized and length-limited, and user data is HTML-escaped.

### Commands

| Command | Description |
|---|---|
| `/start` | Start the bot or open the main menu |
| `/stop` | End the current chat or leave the queue |
| `/next` | End the current chat and find a new partner |
| `/room` | Show your room, or create or join one |
| `/settings` | Personal settings |
| `/silent` | Toggle silent mode on your public profile |
| `/cancel` | Cancel a profile edit |
| `/help` | Help |

## Tech stack

| Layer | Tool |
|---|---|
| Language | Python 3.12 |
| Bot framework | python-telegram-bot 21 (async) |
| Database | PostgreSQL 16 + PostGIS |
| ORM | SQLAlchemy (async) + asyncpg |
| Queues and real-time state | Redis 7 |
| Image moderation and profile reports | Google Gemini |
| Chat report judging | DeepSeek |
| Monitoring | Prometheus + Grafana |
| Deployment | Docker Compose |

## Getting started

### Prerequisites

- Docker and Docker Compose
- A bot token from [@BotFather](https://t.me/BotFather)
- A [Google Gemini](https://aistudio.google.com) API key
- A [DeepSeek](https://platform.deepseek.com) API key

### Run

```bash
git clone https://github.com/Moorgan21/bluechat.git
cd bluechat

cp .env.example .env    # then fill in your values

docker compose up -d --build
```

The bot creates the PostGIS extension and tables on startup. `schema.sql` is available if you prefer to set up the database manually.

Before deploying to a public server:

- Change `GF_SERVER_ROOT_URL` in `docker-compose.yml` to your own domain.
- Set a strong `GRAFANA_PASSWORD`.
- Replace the default PostgreSQL password in `docker-compose.yml` (it appears in several services).

## Configuration

| Variable | Default | Description |
|---|---|---|
| `BOT_TOKEN` | required | Token from BotFather |
| `BOT_USERNAME` | required | Bot username, without `@` |
| `GEMINI_API_KEY` | required | Photo moderation and profile reports |
| `DEEPSEEK_API_KEY` | required | Chat report judging |
| `GEMINI_RPM` | `100` | Max Gemini requests per minute |
| `DATABASE_URL` | set by Compose | Primary PostgreSQL URL (`postgresql+asyncpg://…`) |
| `READ_DATABASE_URL` | primary | Optional read replica |
| `REDIS_URL` | set by Compose | Redis URL |
| `DB_POOL_SIZE` | `20` | Database connection pool size |
| `DB_MAX_OVERFLOW` | `40` | Extra connections above the pool size |
| `WEBHOOK_URL` | empty | Full webhook URL. If empty, the bot uses polling |
| `WEBHOOK_SECRET` | empty | Random secret for webhook requests |
| `WEBHOOK_PORT` | `8080` | Port the bot listens on inside the container |
| `GRAFANA_PASSWORD` | `admin` | Grafana admin password |

Optional anti-spam settings:

| Variable | Default |
|---|---|
| `SPAM_MSG_LIMIT` / `SPAM_MSG_WINDOW` | `12` / `5` s |
| `SPAM_FLOOD_LIMIT` / `SPAM_FLOOD_WINDOW` | `30` / `30` s |
| `SPAM_CMD_LIMIT` / `SPAM_CMD_WINDOW` | `8` / `10` s |
| `SPAM_BLOCK_DURATION` | `60` s |

In webhook mode, point an HTTPS reverse proxy at `127.0.0.1:9000`, which Compose maps to port 8080 in the container.

## Testing

Tests run against a separate database and Redis index. The test session refuses to start unless `DATABASE_URL` contains `_test` and `REDIS_URL` ends in `/15`.

With the Compose stack running:

```bash
# Create the test database (once)
docker compose exec postgres createdb -U bluechat bluechat_test

# Initialize it and run the tests
docker compose exec -T bot sh -c '
  export DATABASE_URL=postgresql+asyncpg://bluechat:bluechat@postgres:5432/bluechat_test
  export REDIS_URL=redis://redis:6379/15
  pip install -q -r requirements-dev.txt &&
  python -c "import asyncio, db; asyncio.run(db.init_db())" &&
  python -m pytest -v
'
```

## Monitoring

```
bot, worker (:8081) ─┐
node-exporter ───────┤
postgres-exporter ───┼──► Prometheus ──► Grafana
redis-exporter ──────┘
```

Grafana listens on `127.0.0.1:3000` and is configured to be served under `/grafana/` behind a reverse proxy (not included). Log in as `admin` with `GRAFANA_PASSWORD`. The **Blue Chat Bot** dashboard is provisioned automatically and covers live status, users, AI activity, traffic, anti-spam, chat rooms, and infrastructure.

Bot metrics:

| Metric | Type | Description |
|---|---|---|
| `bot_active_chats` | Gauge | Chats in progress |
| `bot_waiting_users` | Gauge | Users in the matching queue |
| `bot_ai_queue_size` | Gauge | AI jobs waiting |
| `bot_messages_relayed_total` | Counter | Messages relayed in one-to-one chats |
| `bot_chats_started_total` | Counter | Chats started |
| `bot_chats_ended_total` | Counter | Chats ended |
| `bot_ai_jobs_processed_total` | Counter | AI jobs processed |
| `bot_spam_blocks_total` | Counter | Spam blocks, by `kind` |
| `bot_rooms_created_total` | Counter | Rooms created |
| `bot_room_joins_total` | Counter | Successful room joins |
| `bot_room_messages_relayed_total` | Counter | Messages relayed in rooms |
| `bot_room_auto_deleted_total` | Counter | Rooms deleted automatically |

User, coin, warning, and ban statistics come from custom PostgreSQL queries in `pg_custom_queries.yml`.

## Scaling

- **Webhook mode** avoids polling overhead.
- **Async I/O** throughout.
- **Separate AI worker:** report jobs are queued in Redis and processed by `worker.py`.
- **Atomic matching:** a single Lua script finds a partner or joins the queue, avoiding race conditions.
- **Gemini rate limiter:** a token bucket controlled by `GEMINI_RPM`.
- **Connection pooling and read replica** support.

The main throughput limit is Telegram's own broadcast limit of about 30 messages per second. Telegram offers [paid broadcasts](https://core.telegram.org/bots/faq) of up to 1,000 messages per second to bots with at least 100,000 Stars and 100,000 monthly active users, at 0.1 Stars per message above the free limit.

## Architecture

```
                 Telegram Bot API
                   ▲          ▲
                   │          │
          ┌────────┴───┐  ┌───┴──────────┐
          │ bot        │  │ worker       │
          │ (main.py)  │  │ (worker.py)  │──► Gemini / DeepSeek
          └──┬──────┬──┘  └──┬───────┬───┘
             │      │        │       │
             │   ┌──▼────────▼──┐    │
             │   │    Redis     │    │
             │   │ state, queue │    │
             │   └──────────────┘    │
          ┌──▼───────────────────────▼───┐
          │     PostgreSQL + PostGIS     │
          └──────────────────────────────┘
```

The bot also calls Gemini directly to check profile photos on upload.

## Project structure

```
bluechat/
├── main.py                 # Entry point, routing, scheduled jobs
├── worker.py               # AI worker process
├── db/                     # Connections, ORM models, queries
├── handlers/
│   ├── chat/               # Matching, relay, session, extras
│   ├── chatroom/           # Creation, matching, relay, membership, moderation
│   ├── profile.py          # Profile and onboarding
│   ├── public_profile.py   # Public profiles and chat requests
│   ├── anon_note.py        # Anonymous and direct messages
│   ├── search.py           # Filtered search
│   ├── nearby.py           # People nearby
│   ├── coins.py            # Coins and referrals
│   ├── report.py           # Reports
│   ├── settings.py         # User settings
│   └── menu.py             # Main menu and help
├── redis_client.py         # Redis operations
├── keyboards.py            # Inline and reply keyboards
├── judge.py                # Chat report judging (DeepSeek)
├── profile_judge.py        # Profile report judging (Gemini)
├── moderation.py           # Profile photo check (Gemini)
├── gemini_limiter.py       # Gemini rate limiter
├── verdict_notify.py       # Verdict notifications
├── ban_enforcement.py      # Immediate ban effects
├── spam_guard.py           # Anti-spam
├── security.py             # Input sanitizing and escaping
├── metrics.py              # Prometheus metrics
├── tests/                  # pytest suite
├── grafana/                # Dashboard and provisioning
├── iran_cities.json        # Provinces and cities
├── schema.sql              # Database schema
└── docker-compose.yml
```

## License

Copyright (C) 2026 Dariush Lashani

Released under the [GNU Affero General Public License v3.0](LICENSE).
