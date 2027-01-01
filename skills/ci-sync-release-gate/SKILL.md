---
id: ci-sync-release-gate
name: CI Sync Release Gate
description: Run local gates, secret hygiene, and solver environment checks, then push cleanly and verify GitHub Actions and InstaBox parity.
triggers: [ci, release gate, verify, secret hygiene, solver env, instabox sync, push]
wired_modules: [verify.py, scripts/secret_hygiene_check.py, scripts/check_solver_env.py]
boundary_tags: [free_tier_only, env_based_auth_only, no_secret_leak, physical_validation_required]
---

# CI Sync Release Gate

## When to use

Use before committing, pushing, or syncing InstaBox, and whenever a release
gate or workflow result must be confirmed.

## Workflow

1. Run local gates and require exit code 0 for each:
   - `python scripts/skill_registry.py --check`
   - `python verify.py`
   - `python -m pytest -q`
   - `python -m unittest discover -s tests_v2 -t .`
   - `python telos.py`
   - `python scripts/secret_hygiene_check.py`
   - `python solver_registry.py --check`
   - `python insider_defect_router.py --audit-quarantine`
   - `python scripts/inbox_gmail_forwarder.py --dry-run`
2. Stage only allowed changed files; restore runtime telemetry noise.
3. Commit and push to `origin/v2.0-autonomy` with no force-push.
4. Confirm both workflows succeed on the pushed SHA:
   `SASK v2.0-autonomy Verification Gate` and `SASK v2.0 Autonomy Suite`.
5. Sync `sask-loop-core-cloud` with env-based InstaBox auth only.
6. Run the InstaBox gates, including `python3 scripts/check_solver_env.py --storage`.
7. Confirm the live relay stays healthy and capture a fresh `cycle_telemetry.jsonl` heartbeat.

## Hard invariants

- Free-tier and deterministic open-source tooling only; no heavy provers in CI.
- Never print, echo, log, or commit raw secrets.
- Keep protected suites read-only; leave `state/verifier_manifest.sha256` untracked.
- Never delete, rename, or move files or `.sask_*.json` snapshots.
- Never force-push and never install external skill packs or secondary `100x` artifact directories.
- Do not kill active relay PIDs unless a clean reload is required and verified.

## Connected modules and output

- `verify.py`: golden, holdout, and integrity checks.
- `scripts/secret_hygiene_check.py`: secret-pattern scan.
- `scripts/check_solver_env.py`: solver environment and storage probe.

## Verification

Run the local gate list above; every command must exit 0.
