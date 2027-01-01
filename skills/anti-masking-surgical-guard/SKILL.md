---
id: anti-masking-surgical-guard
name: Anti-Masking Surgical Guard
description: Keep fixes surgical and unmasked while preserving rollback pointers, quarantine parity, and reconcile-closed integrity.
triggers: [anti-masking, surgical, rollback pointer, quarantine parity, reconcile closed, masking]
wired_modules: [insider_defect_router.py, scripts/surgical_solver_upgrade.py, report_linter.py]
boundary_tags: [no_masking, quarantine_parity, rollback_pointers, reconcile_closed]
---

# Anti-Masking Surgical Guard

## When to use

Use before any fix that touches solver routing, defect classification, or
reporting, or when a failure could be hidden by a fallback or reclassification.

## Workflow

1. Reproduce the defect and record a minimal witness before editing.
2. Prefer the smallest edit to existing files; use the allowlist in
   `scripts/surgical_solver_upgrade.py` for targeted upgrades.
3. Preserve friction-to-nearest-realizable-alternative and
   wish-to-nearest-feasible-variant.
4. Keep ephemeral-to-baked hygiene and atomic rollback pointers:
   `active_adapter`, `previous_known_good_adapter`, `rollback_reason`.
5. Keep live quarantine parity: `0` misclassification into `missing_backend`.
6. Confirm `reconcile_closed` only closes genuinely resolved defects.
7. Re-run the smallest covering test after the guard is in place.
8. Reject closure tags `ineffable_solved`, `ineffable_achieved`, and
   `achieved_absolute` alongside the existing forbidden tags.
9. Fail closed on pre-verbal promotions without a valid post-hoc witness;
   quarantine with `blocked_reason=missing_post_hoc_witness`.
10. On regression or circuit-breaker trip, roll back through
   `active_adapter` / `previous_known_good_adapter` / `rollback_reason`.

## Hard invariants

- Never mask a failure as a missing backend or a resolved defect.
- Never delete, rename, or move files, directories, or `.sask_*.json` snapshots.
- Never modify protected suites; never force-push.
- Keep autonomous defect kinds out of `requires_real_human_task`.
- Preserve rollback pointers on every promotion, eviction, or swap.
- Do not disable or relax a veto to pass a gate.

## Connected modules and output

- `insider_defect_router.py`: defect capture, routing, `reconcile_closed`,
  `route_compiler_disagreements`.
- `scripts/surgical_solver_upgrade.py`: bounded allowlist and verification.
- `report_linter.py`: forbidden claims and honesty checks.

Output fields: `captured_count`, `routed_count`, `quarantined_count`,
`human_task_count`, `reconciled`, and rollback pointer fields in state.

## Verification

Run `python insider_defect_router.py --audit-quarantine` and
`python -m unittest tests.test_v2_autonomy_controls.TestBakedWorkingSet.test_rollback_pointer_preserved_on_eviction_and_swap`.
