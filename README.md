# Qwen limits for Hermes

A [Hermes](https://hermes-agent.nousresearch.com) desktop plugin that shows your **Qwen Plus subscription quota** in the status bar: the weekly agent allowance used, a countdown to the weekly reset, and any available reset cards.

The chip stays live **without keeping the Qwen app open** — the backend refreshes the Qwen web session on its own.

> **Platform: Windows only.** The plugin reads the local Qwen desktop app session under `%APPDATA%\Qwen`. macOS/Linux are not supported by this version.

## What it shows

- `Qwen 27% · 6d 21h` — percent of the weekly quota used + time until reset.
- Colour shifts green → yellow → red as you spend the allowance.
- Click the chip to force a refresh; otherwise it polls every 2 minutes.

![Qwen limits in the Hermes status bar](screenshots/qwen-limits.png)

Qwen Plus exposes a **single weekly pool** (one `remainingPercent`, one weekly `resetAt`) — there is no 5-hour sub-window like some other providers. The whole weekly allowance can be spent in a day.

## Requirements

- Windows
- Hermes `>= 0.22.5` (desktop app)
- The **Qwen desktop app** installed and signed in with an active **Qwen Plus** subscription

No API key is needed — the plugin reuses the session you already have in the Qwen app.

## Install

```bash
hermes plugins install degin/hermes-qwen-limits --enable
```

Then in the desktop app: **Capabilities → Plugins**, enable *Qwen limits*, and restart the gateway so the backend loads (`hermes gateway restart`). The status-bar chip appears once enabled.

Pin a specific commit with `--ref <40-char SHA>` if you prefer.

## How it works

1. Reads the Qwen `refresh_token` cookie from `%APPDATA%\Qwen\Network\Cookies` (SQLite, opened read-only/immutable).
2. Mints a short-lived web access JWT via `https://auth.qwen.ai/api/v2/auths/refresh`.
3. Queries `https://sg-entitlement.qwen.com/api/entitlement/agent/usage` for the weekly quota.
4. Sends **only** the used percentage and reset timestamps to the status-bar UI.

The access JWT lives ~15 minutes; the backend re-mints it from the refresh cookie as needed, so the chip works even when the Qwen app and browser tab are closed.

## Privacy & security

This plugin touches your local Qwen session, so here is exactly what it does:

- **Reads your local Qwen session cookie** (`refresh_token`) from the Qwen app's cookie store, to keep the quota fresh without the app running.
- **Network calls go only to Qwen's own endpoints**: `auth.qwen.ai` (session refresh) and `sg-entitlement.qwen.com` (quota). No third-party servers, no analytics, no telemetry.
- **Tokens stay in the backend process memory.** They are never written to disk by the plugin, never passed to the renderer, and never enter chat or logs. Only `used_percent` and reset times leave the backend.
- The plugin reads no `.env` and requires no environment secrets (`requires_env: []`).
- Requests bypass system proxy settings (the Qwen endpoints reject proxied/automated traffic with a WAF challenge).

Sign-in and any captcha are handled by you in the Qwen app — the plugin never automates login.

## Limitations

- **Windows only** (Qwen app session paths are Windows-specific).
- Depends on Qwen's private web API (`auth.qwen.ai`, `sg-entitlement.qwen.com`) and a pinned frontend version header; these may change and require an update.
- Shows the weekly agent quota only.

## License

MIT — see [LICENSE](LICENSE).