# Delta Auto Monitor — Render-ready Production Build

This project is a **Render Background Worker** that monitors active Delta Exchange orders and reports/cancels them when the configured TP condition is reached.

## What was fixed

The previous deployment logs showed two configuration errors:

1. **Delta API 401 — `ip_not_whitelisted_for_api_key`**
   - The code now detects this exact error.
   - It prints the Render outbound public IP at startup.
   - It gives a direct instruction to add that IP to the Delta API key whitelist.
   - It backs off for 5 minutes instead of repeating the same error every 15 seconds.
   - This cannot be bypassed in code: Delta must allow the deployment's source IP.

2. **Telegram HTTP 404 — `Not Found`**
   - The bot token is validated with `getMe` at startup.
   - An invalid token is clearly reported as `Invalid TELEGRAM_BOT_TOKEN`.
   - Telegram is disabled rather than generating repeated 404 warnings.

3. **Render port-scan messages**
   - This app is configured as a `worker`, not a web service.
   - It intentionally does **not** open an HTTP port.
   - The included `render.yaml` uses a Background Worker configuration.

## Safety

`DRY_RUN=true` is the default. In dry-run mode the bot detects the TP condition and sends an alert, but does **not** cancel the order.

Only change `DRY_RUN=false` after confirming the API key, order schema, TP behavior, and alerts are correct.

## Render deployment

### Option 1 — Blueprint (recommended)

1. Put this repository on GitHub.
2. In Render, create a new Blueprint and select the repository.
3. Render will read `render.yaml` and create the Background Worker.
4. Enter these secret environment variables:

```text
DELTA_API_KEY
DELTA_API_SECRET
TELEGRAM_BOT_TOKEN
TELEGRAM_CHAT_ID
```

`TELEGRAM_*` may be left empty if Telegram alerts/control are not required.

### Option 2 — Manual Background Worker

Create **New → Background Worker**, not Web Service.

Build command:

```text
pip install -r requirements.txt
```

Start command:

```text
python delta_monitor.py
```

Do not add a web-server/port requirement. This process is a continuous worker.

## Delta API IP whitelist — important

If the Delta API key has IP whitelisting enabled, the allowed IP must be the **Render deployment's outbound public IP**, not the phone's IP and not necessarily your home broadband IP.

At startup the worker logs something similar to:

```text
Render outbound public IP appears to be: x.x.x.x
If Delta IP whitelist is enabled, whitelist this deployment egress IP.
```

Add that IP to the Delta API key's whitelist if Delta requires it.

### Important about dynamic Render egress

The IP shown by the worker may change depending on the Render service/network plan. If Delta requires a permanently fixed source IP, use a deployment/network setup that provides stable egress IPs and whitelist those addresses. Do not repeatedly change the Delta key to your phone's IP.

## Telegram setup

1. Create the bot with BotFather.
2. Copy the bot token into `TELEGRAM_BOT_TOKEN`.
3. Open the bot and send `/start`.
4. Set the correct numeric chat ID in `TELEGRAM_CHAT_ID`.
5. The worker validates the token at startup.

Supported commands:

- `/status`
- `/pause`
- `/resume`
- `/help`

Only the configured `TELEGRAM_CHAT_ID` is accepted.

## Local testing

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
set -a; source .env; set +a
python delta_monitor.py
```

On Windows PowerShell, set the environment variables normally before starting the script.

## Environment variables

| Variable | Default | Purpose |
|---|---:|---|
| `DELTA_API_KEY` | required | Delta public API key |
| `DELTA_API_SECRET` | required | Delta API secret |
| `DELTA_BASE_URL` | India endpoint | Delta API base URL |
| `TELEGRAM_BOT_TOKEN` | empty | Telegram bot token |
| `TELEGRAM_CHAT_ID` | empty | Telegram destination/control chat |
| `DRY_RUN` | `true` | Prevent live cancellation until deliberately disabled |
| `POLL_SECONDS` | `15` | Order polling interval |
| `REQUEST_TIMEOUT_SECONDS` | `20` | HTTP request timeout |
| `TELEGRAM_POLL_SECONDS` | `3` | Telegram command polling interval |
| `API_ERROR_BACKOFF_SECONDS` | `300` | Retry delay after Delta API errors |
| `TELEGRAM_ERROR_BACKOFF_SECONDS` | `300` | Reserved Telegram error cooldown |
| `SHOW_EGRESS_IP` | `true` | Log deployment public IP at startup |
| `EGRESS_IP_URL` | ipify | Public IP lookup endpoint |
| `LOG_LEVEL` | `INFO` | Python logging level |

## Security

- Never commit `.env` or real API keys.
- Keep API keys in Render Environment Variables.
- Start with `DRY_RUN=true`.
- Give the Delta API key only the permissions actually needed.
- If IP whitelisting is enabled, whitelist the deployment egress IP required by Delta.

## If the worker still shows Delta 401

Look for these lines in Render logs:

```text
Render outbound public IP appears to be: ...
Delta API IP whitelist blocked the Render server.
```

That means the code is running correctly but Delta is rejecting the source IP. The fix is in the Delta API key/network configuration, not in the Python request loop.
