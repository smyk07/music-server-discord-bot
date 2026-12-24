# Music Server Discord Bot

Discord bot for a music community: weekly icon-change reminders, weekly album exchange and music link embeds.

## Features

- Weekly reminder to change the server icon, with `/seticon` for mods.
- Album exchange: `/exchange-submit`, `/exchange-withdraw`, `/exchange-review`, `/exchange-status`.
  - Submissions open Monday 12:00 AM, pairs formed Tuesday 12:00 AM (DMs with partner + album), reviews due Sunday 11:59 PM, posted Monday 12:00 AM (IST).
  - Odd submitter counts use a 3-way rotation; missed scheduled steps catch up after downtime.
- `/embed` - resolves album, track or artist links across Spotify, Apple Music and YouTube Music, showing cover, title, artists, year and all 3 links.
- `/exchange-simulate` - test commands for each exchange phase.
- Results and API responses cached in `data/links.db`.

> **Offline-friendly:** schedule state is tracked per week in local SQLite, so if the bot is asleep or offline at a scheduled time, missed reminders, pairing and review publishing run automatically once it's back online. No external database or always-on hosting required.

## Usage

<details>
<summary><strong>1. Prerequisites</strong></summary>

- Docker with Docker Compose.
- Discord bot application ([Developer Portal](https://discord.com/developers/applications)), invited with `bot` and `applications.commands` scopes.
- Spotify app Client ID/Secret ([Dashboard](https://developer.spotify.com/dashboard)).

</details>

<details>
<summary><strong>2. Configure <code>.env</code></strong></summary>

```bash
cp .example_env .env
```

Fill in:

```env
DISCORD_TOKEN=
REMINDER_CHANNEL_ID=
MOD_ROLE_ID=
EXCHANGE_ROLE_ID=
EXCHANGE_CHANNEL_ID=
SPOTIFY_CLIENT_ID=
SPOTIFY_CLIENT_SECRET=
TIMEZONE=Asia/Kolkata
REMINDER_DAY=3
REMINDER_HOUR=10
REMINDER_MINUTE=0
```

`REMINDER_DAY`: 0 = Monday … 6 = Sunday.
</details>

<details>
<summary><strong>3. Run</strong></summary>

```bash
docker compose up --build -d
```

Logs: `docker compose logs -f` · Stop: `docker compose down`

State persists in `./data` (`reminders.db`, `exchange.db`, `links.db`).
</details>
