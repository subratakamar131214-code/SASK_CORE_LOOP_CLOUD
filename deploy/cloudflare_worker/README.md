# SASK Cloudflare Worker — Watchdog (free tier, zero billing risk)

This Cloudflare Worker (free tier) provides heartbeat/status/control/dispatch endpoints
for the InstaBox autonomy loop. No database costs, no compute costs beyond free-tier
limits, and no credit card required.

## Setup

1. Install Wrangler (`npm install -g wrangler` or `pip install cloudflare-wrangler`).
2. `wrangler secret put WATCHDOG_TOKEN` — the Bearer token for `/control` and `/dispatch`.
3. `wrangler secret put GH_DISPATCH_TOKEN` — the GitHub PAT with `workflow:` scope for dispatching the wake workflow.
4. Run `wrangler publish` — this creates the worker and automatically provisions the KV namespace `SASK_STATE` bound in code.

### KV (SASK_STATE)

The KV namespace stores:
- `control:paused` — boolean flag. Set via `POST /control {"paused": true|false}`.
- `state:last_heartbeat` — timestamp of the last heartbeat received. Updated via `POST /heartbeat`.
- `state:status` — free-form status object; also set by `/heartbeat`.

## Routes

| Route | Method | Auth | Description |
|-------|--------|------|-------------|
| `/heartbeat` | POST | none | Record a heartbeat; body may be any JSON. Updates `last_heartbeat` and `status`. |
| `/status` | GET | none | Read current `{paused, last_heartbeat, state}`. |
| `/control` | POST | `Bearer WATCHDOG_TOKEN` | Set `{"paused": true|false}`. |
| `/dispatch` | POST | `Bearer WATCHDOG_TOKEN` | Trigger the GitHub workflow dispatch (`GH_DISPATCH_TOKEN`, repo: `GH_REPO`, ref: `GH_REF`). |

## Scheduled Trigger

The worker has a `scheduled()` handler (`*/30 * * * *`) that runs every 30 minutes.
When the `paused` flag is `false` and the last heartbeat is older than 90 minutes,
it dispatches the GitHub Actions workflow `wake-instabox.yml` via `GH_DISPATCH_TOKEN`.

## Zero Billing / No Credit Card Notes

- Cloudflare free tier includes: 100,000 KB KV reads/writes per day, 1 GB network egress,
  and 30 seconds wall time per request. This worker uses < 1 KB reads/writes per cycle,
  well within free limits.
- No durable objects, queues, or images are used. There is no scenario where charges
  accrue beyond the free tier.
- **Never** add a credit card to any free service. This worker runs entirely within
  Cloudflare's free tier limits; there is zero billing or debt risk.

## GitHub side

The workflow `wake-instabox.yml` (`.github/workflows/`) must be present in the repo.
It reads `INSTABOX_HOST`, `INSTABOX_PORT`, and `INSTABOX_SSH_KEY` environment variables
and runs `deploy/instabox/run_session.sh` over SSH.
