---
id: spec-griller-surgical-diff
name: Spec Griller and Surgical Diff
description: Distilled single-file spec grilling: surface hidden assumptions and edge cases, then make the smallest surgical diff that satisfies the spec.
triggers: [spec, grill, assumptions, edge case, surgical diff, requirements]
wired_modules: [compiler/peak_compiler.py, scripts/surgical_solver_upgrade.py, report_linter.py]
boundary_tags: [minimal_surgical_diff, honest_boundaries, physical_validation_required]
---

# Spec Griller and Surgical Diff

## When to use

Use before editing when a request is broad, ambiguous, or touches shared
compiler, solver, or reporting contracts.

## Workflow

1. Restate the exact goal, paths, formats, and non-goals in one sentence.
2. Grill the spec: list hidden assumptions, edge cases, failure modes, and
   sources of nondeterminism.
3. Ask only when a wrong guess would waste large work; otherwise choose the
   smallest version that meets the goal and state the choice.
4. Locate the smallest set of existing files to change; prefer edits over new files.
5. Apply the smallest surgical diff that satisfies the spec.
6. Check the diff against the exact requirements (names, paths, schemas).
7. Run the smallest covering check, then stop.

## Hard invariants

- No external packs, no external test CLI, no secondary `100x` artifact directories.
- Never delete, rename, or move files, directories, or `.sask_*.json` snapshots.
- Keep protected suites read-only and never weaken assertions.
- Preserve honest boundaries and `physical_validation_required` where applicable.
- Do not claim behavior you did not observe; a build or mock is not a live run.
- Keep changes backward compatible on top of the current baseline.

## Connected modules and output

- `compiler/peak_compiler.py`: peak artifact schema and deterministic scoring.
- `scripts/surgical_solver_upgrade.py`: allowlisted surgical upgrades.
- `report_linter.py`: forbidden-claim and honest-boundary checks.

## Verification

Run the smallest covering test or `python verify.py` for schema changes.
