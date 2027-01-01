---
id: cross-formalism-translator
name: Cross-Formalism Translator
description: Translate obligations across solver formalisms while keeping constraints, units, and mismatch vetoes intact.
triggers: [translate, cross-formalism, formalisms, constraint retention, solver obligation, mismatch veto]
wired_modules: [solver_factory.py, solver_registry.py]
boundary_tags: [translation_semantic_mismatch, dropped_constraints, spec_drift, physical_validation_required]
---

# Cross-Formalism Translator

## When to use

Use when an obligation names `source_formalism` and `target_formalism`, or when
a backend change could drop a constraint or change meaning.

## Workflow

1. Call `solver_factory.translate_obligation(obligation, source, target)`.
2. Inspect `constraint_retention_ok` and `dropped_constraints`.
3. Treat any dropped constraint as a veto: `translation_semantic_mismatch`.
4. Carry `unit_signature`, `spec_drift`, and `physical_validation_required`.
5. Route through `solver_factory.route_obligation` so the cross-translation hook applies.
6. Use `solver_registry.translate_obligation` as the facade entry point.
7. Use `solver_factory.non_dual_bridge` (facade `solver_registry.non_dual_bridge`)
   to unify compatible constraints into equivalence/quotient classes. Record
   `non_dual_bridge_id`, both formalism provenances, `unit_signature`, `spec_drift`,
   and `translation_semantic_mismatch` vetoes; keep incompatible formalisms listed.

## Hard invariants

- Never silently drop a constraint; list it in `dropped_constraints`.
- A lossy translation must return `boundary_status: vetoed`.
- Never weaken translation vetoes to make a test or cycle pass.
- Preserve `spec_drift` and `unit_signature` across formalisms.
- Keep physical claims tagged with `physical_validation_required: true`.
- Do not add heavy provers or external packs.

## Connected modules and output

- `solver_factory.py`: `TRANSLATION_FORMALISMS`, `translate_obligation`, routing hook.
- `solver_registry.py`: facade `translate_obligation`.

Output fields: `ok`, `source_formalism`, `target_formalism`,
`translated_constraints`, `dropped_constraints`, `constraint_retention_ok`,
`translation_semantic_mismatch`, `vetoes`, `unit_signature`, `boundary_status`.

## Verification

Run `python -m unittest tests.test_v2_autonomy_controls.TestFrontierPeakCompilerForwarder.test_cross_formalism_translation_vetoes`.
