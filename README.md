# Telegram Channel Copier

Copies new posts from a public Telegram channel into a channel where your bot
has posting permission. Posts are sent as new messages, not forwarded, so
Telegram does not add a “Forwarded from” header. Before publishing, the bot
removes the source channel's configured name, `@handle`, matching `t.me` links,
and promotional blocks that point to that channel.

## What it does

- Reads new posts from Telegram's public web preview every 60 seconds.
- Skips the existing backlog on first startup, then stores the last processed
  message ID in PostgreSQL to avoid replaying older posts after a restart.
- Preserves basic Telegram HTML formatting and regular job/application links.
- Removes the configured source channel identity and `ethio_job1` by default.
  Use `REMOVE_CHANNELS` to change the additional removal list.
- Supports optional keyword filtering and a plain-text footer.
- Copies a photo or video when the public preview exposes its media URL.
- Serves `GET /health` with `200 OK`; the health handler does not query the
  database.

## Requirements

- Python 3.11 or newer.
- A Telegram bot created through [@BotFather](https://t.me/BotFather).
- The bot added as an administrator in your destination channel with permission
  to post.
- A public source channel and a PostgreSQL database from Neon or Supabase.

## Configure locally

1. Copy `.env.example` to `.env`.
2. Set `BOT_TOKEN` and `DATABASE_URL`.
3. Adjust `SOURCE_CHANNEL`, filters, or footer if needed.
4. Install and run:

   ```bash
   python -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   python main.py
   ```

The first run records the latest visible source post and does not publish older
posts. Later posts are copied on the next polling cycle. To check health locally,
open `http://localhost:8080/health`.

## Configure the bot

1. Open [@BotFather](https://t.me/BotFather), create a bot with `/newbot`, and
   save the token as a secret. Never commit the token or paste it into source
   files.
2. Add the bot to the destination channel as an administrator and enable
   permission to post messages.
3. Start a private chat with the bot and send `/start`.
4. In the private chat, send `/settarget @channelusername`. For a private
   channel, send `/settarget -100...chat_id`.
5. The bot checks that you administer the selected channel and that it can post
   there, then stores the destination in PostgreSQL. Use `/target` to confirm it.
6. Set `SOURCE_CHANNEL` to the public source channel's name without `@`.

The target is selected in Telegram, not through `TARGET_CHANNEL`. Only a user
who is an administrator of the destination channel can set or view it. For
private channels, use the channel's numeric `-100...` ID. The bot must already
be an administrator with permission to post before `/settarget` can succeed.

## PostgreSQL

Create a PostgreSQL database in Neon or Supabase and copy its connection string
into `DATABASE_URL`. Use the provider's SSL-enabled connection string and keep
`DATABASE_SSL=require` for hosted databases. The bot creates a small
`channel_copy_state` table and stores the selected destination in
`channel_copy_settings`.

The `/health` handler is independent of PostgreSQL and performs no database
queries. The polling process itself requires a working `DATABASE_URL`.

## Deploy on Render

1. Create a **Web Service** connected to this repository.
2. Set the build command to:

   ```bash
   pip install -r requirements.txt
   ```

3. Set the start command to:

   ```bash
   python main.py
   ```

4. Add the environment variables from `.env.example` in Render's environment
   settings. Set `BOT_TOKEN` as a secret. Do not include quotes around values.
5. Set the health check path to `/health`. Render provides `PORT`; the app binds
   to it automatically.
6. Run only one instance of the service because it uses Telegram long polling.
7. Deploy the service, then DM the bot `/start` and use `/settarget` as described
   above. Confirm the Render health check is passing.

## UptimeRobot

1. Create an HTTP(s) monitor in UptimeRobot.
2. Use your Render service URL followed by `/health`, for example
   `https://YOUR-SERVICE.onrender.com/health`.
3. Set the check interval to 5 minutes. A healthy response is `200 OK` with the
   body `ok`; this check does not access PostgreSQL.

## Configuration reference

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `BOT_TOKEN` | Yes | — | Secret token from @BotFather |
| `SOURCE_CHANNEL` | No | `jobs_in_ethio` | Public source channel, without `@` |
| `DATABASE_URL` | Yes | — | PostgreSQL connection URL |
| `POLL_INTERVAL_SECONDS` | No | `60` | Delay between polling cycles; minimum 5 |
| `INCLUDE_KEYWORDS` | No | empty | Comma-separated, case-insensitive filter |
| `CUSTOM_FOOTER` | No | empty | Plain-text footer appended to posts |
| `REMOVE_CHANNELS` | No | source + `ethio_job1` | Comma-separated handles/names to remove |
| `DATABASE_SSL` | No | `require` for hosted DB | `require`, `prefer`, `allow`, or `disable` |
| `PORT` | No | `8080` | HTTP health server port |
| `LOG_LEVEL` | No | `INFO` | Python logging level |

`SOURCE_CHANNEL` is always included in cleanup, even when `REMOVE_CHANNELS` is
set. When `REMOVE_CHANNELS` is unset, `ethio_job1` is also removed as in the
original specification. Normal website and application links are retained.

## Important delivery behavior

Posts are checkpointed after publishing or filtering. Since Telegram and
PostgreSQL cannot share a transaction, a process crash in the brief interval
after Telegram accepts a post but before the database checkpoint is written may
retry that one post. The database prevents routine restarts from replaying the
older channel history.

The scraper only sees posts available in Telegram's public web preview. A
private/restricted channel, an unavailable preview, or media that Telegram does
not expose publicly cannot be copied by this service.

This service uses Telegram long polling for the admin commands. If this bot
token already has a webhook configured or is being used by another polling
process, resolve that conflict before starting this service.

## Tests

Run the unit tests with:

```bash
python -m unittest discover -s tests -v
```
