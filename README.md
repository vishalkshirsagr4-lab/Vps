# VPS Telegram Bot

Telegram VPS account bot based on the supplied Python script, packaged for Render Free.

## Features

- `/start` registration and referral links
- Create VPS through the configured panel API
- My VPS, profile, referrals and leaderboard menus
- Force-join checks for configured channels/groups
- Admin commands: `/stats`, `/users`, `/referrals`, `/broadcast`, `/ban`, `/unban`, `/create`, `/lock`, `/unlock`
- Flask `/` and `/health` endpoints for Render and UptimeRobot
- SQLAlchemy storage with PostgreSQL support; SQLite is only a local fallback
- Secrets and settings are read from environment variables

## Important security step

The previously supplied Python file contained a Telegram bot token in plain text. Treat that token as compromised: revoke it in BotFather and create a new token. Never put the replacement token in source code or GitHub. Set it only in Render's Environment settings.

## Deploy on Render Free

1. Push this repository to GitHub (already connected if you create the Render service from this repo).
2. In Render, choose **New → Blueprint** and select this repository. Render reads `render.yaml`.
3. Set `BOT_TOKEN` to the newly generated token.
4. Set `BOT_USERNAME` to the bot username without `@`.
5. Set `DATABASE_URL` to a durable external PostgreSQL connection string. Do not rely on the local SQLite fallback on Render: the free service filesystem is ephemeral.
6. Set `ADMIN_IDS`, `PANEL_URL`, and optional group/support/force-join variables.
7. Deploy and open `https://YOUR-SERVICE.onrender.com/health`. A healthy response has `status: ok`.

### Force join configuration

`FORCE_JOIN_CHANNEL_IDS` and `FORCE_JOIN_GROUP_IDS` must contain numeric Telegram chat IDs (usually `-100...`), not invite URLs. Add the bot as an administrator to each required channel/group so Telegram allows it to check membership. Put the corresponding public or invite URLs in `FORCE_JOIN_LINKS`, comma-separated. If no membership IDs are configured, force join is disabled.

### UptimeRobot

1. Create an HTTP(s) monitor.
2. Set the URL to `https://YOUR-SERVICE.onrender.com/health`.
3. Use the free plan's default 5-minute check interval.

This can reduce idle spin-downs, but it does **not** guarantee 24/7 availability. Render Free services can still restart and may cold-start. UptimeRobot is monitoring/periodic traffic, not an uptime guarantee.

## Environment variables

| Variable | Required | Purpose |
|---|---:|---|
| `BOT_TOKEN` | Yes | Telegram bot token (secret) |
| `ADMIN_IDS` | Yes | Comma-separated Telegram admin user IDs |
| `PANEL_URL` | Yes | Existing VPS panel API endpoint |
| `DATABASE_URL` | Strongly recommended | Durable PostgreSQL database URL |
| `BOT_USERNAME` | Recommended | Bot username used in referral links |
| `GROUP_ID` | No | Group for VPS creation notifications |
| `SUPPORT_URL` | No | Support contact URL |
| `FORCE_JOIN_CHANNEL_IDS` | No | Numeric channel IDs to verify |
| `FORCE_JOIN_GROUP_IDS` | No | Numeric group IDs to verify |
| `FORCE_JOIN_LINKS` | No | Join links shown to users |
| `REFERRALS_REQUIRED` | No | Referrals needed for normal users (default 10) |
| `VPS_RAM`, `VPS_DISK`, `VPS_CPU`, `VPS_DAYS` | No | VPS resource defaults |

## VPS panel API compatibility

The bot calls the configured panel endpoint with a POST JSON request containing `username`, `password`, `ram`, `disk`, `cpu`, and `days`. The endpoint must support this request format and return JSON with `status: success` plus the VPS fields. If your existing panel only accepts GET query parameters, its API contract must be confirmed and the request method adjusted to match it; do not assume a successful deploy means VPS creation is working.

## Local run

```bash
python -m venv .venv
# Windows: .venv\\Scripts\\activate
# Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
# Set environment variables from .env.example, then:
python main.py
```

The HTTP health endpoint listens on `PORT` (default `10000`).

## Known free-tier limits

- Render Free web services can spin down after 15 minutes without inbound traffic and may take time to wake.
- Render Free has no persistent disk. Local SQLite data can be lost on restart, redeploy or spin-down.
- Use an external durable PostgreSQL database and keep a backup plan for user/VPS records.
- A Render Free deployment is suitable for testing/hobby use, not guaranteed production uptime.
