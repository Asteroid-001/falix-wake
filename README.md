# falix-wake

Headless wake helper for the Falix Minecraft server **asteroid-mc** (server id `3638132`).
It replaces the Windows PowerShell / WinForms / Edge UI Automation tray app with:

- official **Falix Public API v2** for real server state and power requests;
- a pure-Python **Minecraft Server List Ping** probe for service readiness and player count;
- **GitHub Actions** scheduling, so it runs while the local PC is off.

No browser UI, PowerShell, WinForms or local Edge session is required. No passwords or tokens are stored in this repository.

## Files

- `wake.py` — headless helper (Python 3 standard library only).
- `.github/workflows/wake.yml` — runs every 5 minutes and can also be started manually.

## Repository secret

Create a Falix API key at https://client.falixnodes.net/tools/api-keys (the key starts with `flx_live_`). The verified key uses the **Manage servers** preset with scopes:

- `servers:read` — read console/status and queue status;
- `servers:power` — send start/restart signal;
- `servers:command`, `servers:console` — included by the preset, not used by this script.

Add it to this repository: **Settings → Secrets and variables → Actions → New repository secret**, name `FALIX_API_KEY`. Never commit the key value.

## How it decides

1. `GET /servers/3638132/console/status` and `/console/queue-status`.
2. Falix `running` + a successful Minecraft `1.20.1` status response → already awake, no action.
3. Falix `starting` / `stopping` / queued / running-not-ready → report and wait; never spam another power signal.
4. Falix `offline` / `stopped` → send `POST /servers/3638132/power` with `{ "signal": "start" }` (or `restart` when manually selected).
5. HTTP 202 accepted → done, or with `wait_seconds > 0` poll up to that many seconds until Minecraft answers.
6. HTTP 403 `verification_required` → write the short-lived Falix verification link to the log and Job Summary.

## IMPORTANT: Falix free-plan verification

On the current free plan, both API `start` and `restart` for a sleeping server return:

    HTTP 403 verification_required
    Starting a free-plan server requires a quick verification.
    Open error.action_url, complete it, then retry within 5 minutes.

The verification page is https://falixnodes.net/s/... and embeds a **Cloudflare Turnstile** check. It is intentionally an account-owner browser action. **GitHub Actions cannot complete this captcha unattended**, so a fully hands-off cold start on the free plan is gated by Falix. This is a Falix policy/API limitation, not a missing feature in this script.

When verification is not required (premium or changed policy), the scheduled workflow wakes the server fully unattended.

## Manual wake when verification is required

1. GitHub → **Actions → Falix wake → Run workflow**. Set `wait_seconds` to `300` for a hands-free retry loop after you click the link.
2. Open the running job log and copy the `VERIFY_LINK` URL (also shown in the Job Summary after the run ends for a single-pass run).
3. Open it on phone/PC within 5 minutes and click **Start the server** on the Falix Quick Start page. The quick page itself sends the start command; keep it open until it reports ready.
4. The waiting workflow retries `POST power` every 10 seconds; once Falix accepts it and the Minecraft probe answers, the job reports `AWAKE`. If you used a scheduled single-pass run instead, the next 5-minute run will report the server as awake.

## Local testing

    $env:FALIX_API_KEY = [IO.File]::ReadAllText("path\to\falix_api_key.txt").Trim()
    python wake.py --dry-run
    python wake.py                      # one status/start pass
    python wake.py --wait-seconds 300   # retry after manual verification

Local test output on 2026-12-25 (UTC): compile OK; sleeping server reported `Falix state=offline`; dry-run took no action; real single pass returned `VERIFICATION_REQUIRED` with an action URL; after clicking **Start the server** on the Quick Start page the Falix panel started booting.

## Cost and limits

- Public repository standard GitHub-hosted runners: free for this lightweight job. Private repositories consume the 2,000 free minutes/month; a 5-minute cron 24/7 is larger than that allowance.
- Scheduled jobs can be delayed by several minutes; GitHub minimum cron interval is 5 minutes.
- GitHub disables scheduled workflows after 60 days without repository activity; a manual run or commit reactivates them.
- The Falix free server still sleeps when empty; this helper triggers and verifies wake-up, it does not keep the server 24/7 online.
- API rate limit on this key: 60 requests/minute. One scheduled check uses 2 GETs and at most 1 POST.

## Rollback

Disable the workflow from the Actions tab (or delete `.github/workflows/wake.yml`), then revoke the API key at https://client.falixnodes.net/tools/api-keys. The original local tray helper is untouched in `C:\Users\Lecoo\FalixWake`.
