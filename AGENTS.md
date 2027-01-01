# SASK Agent Pointers

Repo-local skills live in `skills/<skill_id>/SKILL.md` with metadata in
`skills/registry.json`. They are loaded lazily on demand only. Do not load
skill bodies inside `scripts/relay_loop.py` or any hot loop.

- Validate: `python scripts/skill_registry.py --check`
- Match a tag or module: `python scripts/skill_registry.py --match <tag_or_module>`

Trigger map:

| Tag or module | Skill |
| --- | --- |
| frontier / multi-axis / frontier_axes.py | `skills/multi-axis-frontier/SKILL.md` |
| translate / cross-formalism / solver_factory.py | `skills/cross-formalism-translator/SKILL.md` |
| paradox / boundary / report_linter.py | `skills/paradox-boundary-auditor/SKILL.md` |
| wish / fiction / friction / peak_compiler.py | `skills/wish-fiction-friction-compiler/SKILL.md` |
| anti-masking / rollback / surgical_solver_upgrade.py | `skills/anti-masking-surgical-guard/SKILL.md` |
| rss / memory / ledger / cycle_telemetry.py | `skills/rss-signal-hygiene/SKILL.md` |
| gmail / inbox / alerts | `skills/inbox-gmail-forwarder/SKILL.md` |
| ci / verify / secret hygiene / instabox sync | `skills/ci-sync-release-gate/SKILL.md` |
| spec / assumptions / surgical diff | `skills/spec-griller-surgical-diff/SKILL.md` |
| tdd / invariant / tests | `skills/invariant-first-tdd/SKILL.md` |

Hard rules: no external skill packs, no `.100x/` artifacts, no secret leaks,
no deletion or rename of existing files, and keep protected suites read-only.
