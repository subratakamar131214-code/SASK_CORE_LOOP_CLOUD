---
id: rss-signal-hygiene
name: RSS and Signal Hygiene
description: Attribute RSS peaks, bound the telemetry ledger and harvest window in place, and keep organic signal free of non-solver noise.
triggers: [rss, memory, rss_creep, ledger, compact, harvest window, organic signal, log_sizes]
wired_modules: [cycle_telemetry.py, scripts/relay_loop.py]
boundary_tags: [bounded_ledger_max_bytes, bounded_harvest_max_records, attribution_required, physical_validation_required]
---

# RSS and Signal Hygiene

## When to use

Use when `rss_mb_peak` nears the baseline tolerance (`200.0 + 16.0` MB), when
the ledger or `log_sizes` grows, or when organic signal looks polluted.

## Workflow

1. Attribute the peak with `cycle_telemetry.attribute_rss_driver(records)`.
   Check `attribution_status`, `driver`, `root_cause`, and `mitigation`.
2. Apply `compact_ledger_bounded_plus_bounded_harvest_window`:
   keep `max_ledger_lines` and byte bound `max_ledger_bytes`, and bound
   `data_harvester` records and stream bytes per pass.
3. Compact in place with `maybe_compact_ledger(path)` or
   `compact_ledger_bounded(path, max_lines, max_bytes)`.
4. Read only the bounded ledger tail (`_ledger_records`, `_recent_cycle_records`).
5. Re-measure `rss_mb_peak` across fresh cycles against the tolerance.
6. Close `rss_creep` only when verified back inside tolerance with attribution.
7. Keep organic signal separate from non-solver record types.

## Hard invariants

- Never delete the ledger, state snapshots, or any existing file; compact in place.
- Never change `max_ledger_lines` to weaken invariants; add byte bounds instead.
- Unattributed peaks stay flagged as `regression_without_attribution`.
- Do not kill or disrupt active relay PIDs unless a clean reload is required and verified.
- Never fabricate RSS or signal measurements.
- Keep the relay hot loop free of skill-body loads.

## Connected modules and output

- `cycle_telemetry.py`: `attribute_rss_driver`, `rss_regression_check`,
  `memory_and_signal_invariants`, `compact_ledger_bounded`, `maybe_compact_ledger`.
- `data_harvester.py`: bounded `Harvester` defaults and tail stream reads.
- `scripts/relay_loop.py`: per-cycle compaction and invariant summary.

Output fields: `ok`, `regressed`, `attributed`, `attribution_status`,
`driver`, `root_cause`, `mitigation`, `peak_mb`, `latest_mb`, `delta_mb`.

## Verification

Run `python -m unittest tests.test_v2_autonomy_controls.TestFrontierPeakCompilerForwarder.test_rss_creep_attribution_and_mitigation` and `python verify.py`.
