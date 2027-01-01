---
id: inbox-gmail-forwarder
name: Inbox Gmail Forwarder
description: Forward unified alerts with canonical dedup, bounded send caps, backoff, env-only SMTP secrets, and spool fallback when secrets are missing.
triggers: [gmail, inbox, forwarder, alerts, smtp, spool, dedup]
wired_modules: [scripts/inbox_gmail_forwarder.py, insider_defect_router.py, scripts/relay_loop.py]
boundary_tags: [env_based_auth_only, secret_redaction, configure_gmail_sender_secrets, physical_validation_required]
---

# Inbox Gmail Forwarder

## When to use

Use when open defects, human tasks, quarantine items, solver gaps, or queue
alerts need forwarding, or when a dry-run check is required.

## Workflow

1. Run `python scripts/inbox_gmail_forwarder.py --dry-run` to inspect alerts.
   Dry-run never mutates cursor or spool files.
2. For live runs, set env vars only:
   `GMAIL_SMTP_USER`, `GMAIL_APP_PASSWORD`, `ALERT_EMAIL_TO`.
3. Call `run_forwarder(repo_root, dry_run=...)`; dedup uses canonical
   fingerprints in `state/gmail_forwarder_cursor.json`.
4. Respect `max_per_cycle` send caps and exponential backoff on transient errors.
5. Without secrets, the forwarder records
   `requires_real_human_task: configure_gmail_sender_secrets` and spools to
   `state/gmail_outbox_spool.jsonl`, then exits 0.
6. Keep hooks non-blocking in `scripts/relay_loop.py` and
   `insider_defect_router.run_cycle`.

## Hard invariants

- Never print, echo, log, or commit raw secrets.
- Env-based auth only; never hardcode credentials.
- Dry-run is non-mutating.
- Never delete or rename cursor, spool, or state files.
- Redact secrets from all outputs and error messages.
- Do not load skill bodies inside `scripts/relay_loop.py`.

## Connected modules and output

- `scripts/inbox_gmail_forwarder.py`: `collect_alerts`, `alert_fingerprint`,
  `run_forwarder`, CLI `--dry-run`.
- `insider_defect_router.py`: alert sources and non-blocking hook.
- `scripts/relay_loop.py`: per-cycle forwarder hook.

Output fields: `ok`, `alerts_collected`, `new_alerts`, `deduplicated`,
`sent`, `failed`, `spooled`, `backoff_active`, `requires_real_human_task`.

## Verification

Run `python scripts/inbox_gmail_forwarder.py --dry-run` and
`python -m unittest tests.test_v2_autonomy_controls.TestFrontierPeakCompilerForwarder.test_gmail_forwarder_dedup_caps_spool_and_no_secret_leak`.
