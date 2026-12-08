# VPS Telegram Bot

A Telegram bot for user registration, referrals, support, admin moderation, and **admin-reviewed VPS requests**.

## Important: VPS creation mode

The old third-party panel endpoint from the supplied script is not verified and is no longer called. The bot does **not** automatically create cloud servers.

The current workflow is:
1. A user submits a VPS request from **Request VPS**.
2. An admin reviews it with \`/requests\`.
3. The admin can approve or reject the request.
4. If a server has been arranged separately, the admin records its server ID and HTTPS login page with \`/assign\`.
5. The user sees the request and assigned server metadata in **My VPS**.

This project does not collect or store VPS passwords, provider API keys, or other account secrets. The bot cannot verify that a manually entered server ID actually exists; admins must verify server details with the hosting provider. No cloud resources are provisioned by Render.

## Features

- \`/start\` registration and referral links
- VPS request submission and status tracking
- My VPS, profile, referrals, and leaderboard menus
- Force-join checks for configured channels/groups
- Admin commands: \`/stats\`, \`/users\`, \`/referrals\`, \`/requests\`, \`/approve\`, \`/reject\`, \`/assign\`, \`/broadcast\`, \`/ban\`, \`/unban\`, \`/create\`, \`/lock\`, \`/unlock\`
- Flask \`/\` and \`/health\` endpoints
- SQLAlchemy storage with PostgreSQL support; SQLite is a local fallback
- Startup cleanup removes legacy password fields from existing user records

## Security

The earlier supplied Python file contained a Telegram bot token in plain text. Treat it as compromised: revoke it through BotFather and have an account owner/guardian manage the replacement token. Never put bot tokens or database passwords in source code or GitHub.

The previous version also stored VPS passwords in the database and displayed them in Telegram. This version removes legacy password fields at startup and no longer asks users for VPS passwords. If a password was exposed in Telegram messages or logs, change it directly with the hosting provider.

## Render deployment

1. Create a Render Web Service from this repository, or use the Blueprint from \`render.yaml\`.
2. Set \`BOT_TOKEN\` in Render Environment.
3. Set \`ADMIN_IDS\` to the numeric Telegram user ID(s) allowed to administer the bot.
4. Set \`BOT_USERNAME\` to the bot username without \`@\`.
5. Set \`DATABASE_URL\` to a durable PostgreSQL connection string.
6. Optionally configure group/support/force-join variables.
7. Deploy and open \`https://YOUR-SERVICE.onrender.com/health\`.

A healthy response reports \`status: ok\`, bot configuration, admin configuration, and database connectivity. It does not test a hosting provider or confirm that a VPS exists.

### Environment variables

| Variable | Required | Purpose |
|---|---:|---|
| \`BOT_TOKEN\` | Yes | Telegram bot token; secret |
| \`ADMIN_IDS\` | Yes | Comma-separated numeric Telegram admin IDs |
| \`DATABASE_URL\` | Recommended | Durable PostgreSQL URL |
| \`BOT_USERNAME\` | Recommended | Username used for referral links |
| \`GROUP_ID\` | No | Group receiving new request notifications |
| \`SUPPORT_URL\` | No | Support contact URL |
| \`FORCE_JOIN_CHANNEL_IDS\` | No | Numeric channel IDs to verify |
| \`FORCE_JOIN_GROUP_IDS\` | No | Numeric group IDs to verify |
| \`FORCE_JOIN_LINKS\` | No | Invite/public links shown on join screen |
| \`REFERRALS_REQUIRED\` | No | Referrals required to submit a request (default 10) |
| \`PORT\` | No | HTTP port; supplied by Render |

### Admin commands

- \`/requests\` — list pending requests
- \`/approve USER_ID REQUEST_ID\` — mark a request approved for manual handling; this does not create a server
- \`/reject USER_ID REQUEST_ID [reason]\` — reject a request
- \`/assign USER_ID REQUEST_ID SERVER_ID HTTPS_LOGIN_URL [validity]\` — record manually arranged server metadata; no password is accepted or stored
- \`/create USER_ID\` — create a pending request for a user
- \`/stats\`, \`/users\`, \`/referrals\`, \`/broadcast\`, \`/ban\`, \`/unban\`, \`/lock\`, \`/unlock\`

Example command format (replace the placeholders with real values):
\`\`\`
/approve 123456789 ABCD1234
/assign 123456789 ABCD1234 srv-001 https://provider.example.com/login 30 days
\`\`\`

### Force join

\`FORCE_JOIN_CHANNEL_IDS\` and \`FORCE_JOIN_GROUP_IDS\` must contain numeric Telegram chat IDs, not invite URLs. Add the bot with the required permissions to each channel/group so Telegram can check membership. Put the corresponding invite/public URLs in \`FORCE_JOIN_LINKS\`, comma-separated. If no membership IDs are configured, force join is disabled.

### Uptime monitoring

Create an HTTP monitor for \`https://YOUR-SERVICE.onrender.com/health\`. Monitoring pings do not guarantee 24/7 uptime.

## Local run

\`\`\`bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
# Set environment variables, then:
python main.py
\`\`\`

## Hosting limitations

Render hosts the bot application; it does not provide the VPS resources requested by users. Use a legitimate hosting provider's normal account and manual provisioning process separately. Render Free services may sleep/restart, and their local filesystem is ephemeral; use durable PostgreSQL for user/request records. This setup is suitable for testing and hobby use, not guaranteed production uptime.


## Hosting control plane (Phase 1)

The private control-plane API is available under `/api/v1`. It provides worker registration,
worker heartbeats, a deployment-job queue, and deployment metadata. It does **not** execute
customer code. A hardened worker runtime, upload validation, isolation, and resource enforcement
must be installed before enabling customer deployments.

Set `MANAGER_API_KEY` to a long random secret (at least 32 characters) in the hosting
environment. Never commit the real value. Manager endpoints require
`Authorization: Bearer YOUR_MANAGER_API_KEY`. Worker registration returns a one-time
worker token; store it as a secret on that worker. Worker endpoints require
`Authorization: Bearer WORKER_TOKEN`.

### Control-plane endpoints

- `GET /api/v1/manager/overview` — worker, deployment and queued-job counts (manager key).
- `POST /api/v1/workers/register` — register a worker (manager key). JSON: `name`,
  `runtimes` (python/node), `cpu_limit`, `memory_mb`.
- `POST /api/v1/workers/heartbeat` — worker liveness update (worker token).
- `GET /api/v1/worker/jobs` — claim the next queued job for that worker (worker token).
- `POST /api/v1/worker/jobs/JOB_ID/result` — report job completion/failure (worker token).
- `POST /api/v1/deployments` — queue deployment metadata for an online compatible worker
  (manager key). JSON: `owner_id`, `name`, `runtime`, `source_type`, `source_ref`.
- `GET /api/v1/deployments` — list deployments; optional `owner_id` filter (manager key).

Only HTTPS GitHub repository URLs are accepted as GitHub sources. Telegram file references
are stored as metadata. The current API queues metadata only: do not treat a queued job as a
running bot. Worker execution will be added only with per-customer isolation, strict CPU/RAM
limits, filesystem boundaries, and safe network policy.
