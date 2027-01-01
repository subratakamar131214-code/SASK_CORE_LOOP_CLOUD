---
id: invariant-first-tdd
name: Invariant-First TDD
description: Write deterministic invariant-first checks for new behavior, then run the smallest covering gate while keeping rollback and quarantine invariants intact.
triggers: [tdd, invariant, tests, regression, quarantine parity, rollback]
wired_modules: [tests/test_v2_autonomy_controls.py, verify.py, insider_defect_router.py]
boundary_tags: [deterministic_tests, no_external_cli, physical_validation_required]
---

# Invariant-First TDD

## When to use

Use when a change adds behavior, fixes a defect, or alters routing, telemetry,
or compiler contracts that need deterministic tests.

## Workflow

1. Name the invariant before writing code: the exact observable contract.
2. Write a deterministic test in `tests/test_v2_autonomy_controls.py` that
   fails before the change and covers the invariant.
3. Keep tests offline, deterministic, and env-based; no external test CLI.
4. Apply the smallest implementation that makes the invariant hold.
5. Run the focused test first, then the smallest full gate if needed.
6. Preserve non-regression checks for frontier axes, inbox forwarder,
   `reconcile_closed`, live quarantine parity, and the rollback circuit breaker.

## Test patterns

- Use `tempfile.TemporaryDirectory()` roots, never the repo tree.
- Never print or assert raw secrets; test redaction and absence instead.
- Test forbidden closure tags are absent from serialized output.
- Test bounded working sets, audit-only pruning, and no file deletion.
- Test attribution and mitigation fields for RSS checks.
- Test `physical_validation_required: true` on physical/matter-vision outputs.

## Hard invariants

- Never skip tests, weaken assertions, or hide errors to make a gate pass.
- Never install external test CLIs or create secondary `100x` artifact directories.
- Keep `verify_golden_suite.json`, `verify_holdout_suite.json`, and
  `verify_integrity.json` read-only.
- Never delete, rename, or move files or `.sask_*.json` snapshots.
- Restore runtime telemetry noise before staging a commit.

## Connected modules and output

- `tests/test_v2_autonomy_controls.py`: autonomy control tests.
- `verify.py`: golden, holdout, and integrity gates.
- `insider_defect_router.py`: defect routing and quarantine invariants.

## Verification

Run `python -m pytest -q tests/test_v2_autonomy_controls.py` or the focused test class, then `python verify.py` when the change touches gate-covered code.
