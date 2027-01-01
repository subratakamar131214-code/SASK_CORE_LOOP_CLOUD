---
id: paradox-boundary-auditor
name: Paradox and Boundary Auditor
description: Classify paradox and boundary cases with honest status, ceiling reason, missing axioms, and a minimal witness.
triggers: [paradox, boundary, undecidable, ceiling reason, missing axioms, minimal witness]
wired_modules: [frontier_axes.py, solver_factory.py, report_linter.py, insider_defect_router.py]
boundary_tags: [boundary_status, ceiling_reason, missing_axioms, paradox_class, minimal_witness, physical_validation_required]
---

# Paradox and Boundary Auditor

## When to use

Use when a claim, report, or obligation touches self-reference, undecidability,
physical measurement limits, resource caps, or out-of-scope conditions.

## Workflow

1. Call `frontier_axes.stress_test_paradox(case, text, axioms, resource_capped, physical)`.
2. Record `paradox_class`, `boundary_status`, `ceiling_reason`, and `missing_axioms`.
3. Attach the `minimal_witness` when a boundary is hit.
4. Keep `resolved: false` unless a real proof or measurement exists.
5. Route report output through `report_linter` and `insider_defect_router`.
6. Tag physical/boundary cases with `physical_validation_required: true` when applicable.
7. For `unrepresentable` or `out_of_scope`, run the bounded 4-step ladder in
   `insider_defect_router.escalate_boundary_case`: re-encode, lift/quotient,
   sandboxed schema/DSL probe, then honest abstention with minimal witness and
   routing. Never clear a boundary without verified solver/translation evidence;
   `report_linter.boundary_closure_decision` rejects unverified closure.
8. Track open gaps with `frontier_axes.run_ineffability_self_upgrade`: proposals
   carry `schema_growth_proposal_id`, `target_module`,
   `proposed_primitive_or_axis`, and `rollback_pointer`; sandbox checks gate
   additive upgrades only. Keep `ineffability_horizon_gap > 0` and
   `ineffability_achieved=false`. Unavoidable paradoxes abstain honestly.
9. Roll back self-upgrades on regression or after the 3-attempt circuit breaker.

## Hard invariants

- Never emit `100%_proved`, `kernel_proved`, `physically_proven_without_testing`,
  `achieved_absolute`, `ineffable_solved`, or `ineffable_achieved`.
- Never claim literal infinite compute or metaphysical closure.
- Preserve `boundary_status`, `ceiling_reason`, `missing_axioms`, `paradox_class`, and minimal witnesses.
- Keep protected suites read-only and never delete or rename files.
- Do not mask an undecidable case as proved or as a missing backend.

## Connected modules and output

- `frontier_axes.py`: `PARADOX_CASES`, `stress_test_paradox`,
  `run_ineffability_self_upgrade`, `ineffability_frontier_snapshot`.
- `solver_factory.py`: obligation boundary tags.
- `report_linter.py`: forbidden-claim checks.
- `insider_defect_router.py`: defect routing and human-task classification.

Output fields: `case`, `paradox_class`, `ceiling_reason`, `missing_axioms`,
`applied_axioms`, `boundary_status`, `minimal_witness`, `resolved`,
`physical_validation_required`, `formal_proof_claimed`.

## Verification

Run `python -m unittest tests.test_v2_autonomy_controls.TestFrontierPeakCompilerForwarder.test_paradox_and_boundary_stress_tagging`.
