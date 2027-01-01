---
id: multi-axis-frontier
name: Multi-Axis Frontier Expansion
description: Operate the extensible domain and axis registry with bounded discovery, cross-connection, and audit-only pruning.
triggers: [frontier, multi-axis, domain discovery, breadth, depth, emergent axis, cross-domain connection]
wired_modules: [frontier_axes.py, telos.py, engineer.py, solver_registry.py]
boundary_tags: [physical_validation_required, additive_prune_quarantine_only_no_deletion, no_heavy_provers]
---

# Multi-Axis Frontier Expansion

## When to use

Use when a cycle or prompt needs new non-math domains, breadth or depth axes,
cross-domain hypotheses, or bounded pruning of frontier candidates.

## Workflow

1. Load the registry with `frontier_axes.FrontierAxisRegistry(repo_root)`.
2. Discover new domains from explicit markers or record `domain` fields.
3. Generate deterministic hypotheses with `hypotheses(limit)`.
4. Connect domains through shared structural motifs with `cross_connect(limit)`.
5. Prune duplicate, circular, or low-yield candidates with `prune(candidates, min_score)`.
6. Persist audit only through `persist_audit(summary)`; never delete files.
7. Keep the registry extensible; never freeze the axis list.
8. Run `run_frontier_expansion(..., commit_self_upgrade=True)` so the bounded
   ineffability self-upgrade hunts open gaps, applies only additive sandboxed
   proposals, and shifts `ineffability_horizon_gap > 0` without closure.
9. Read `equitability` (`domain_quota_gini_or_entropy`,
   `formalism_bridge_symmetry_ok`, `queue_fairness_starvation_free`,
   `equitability_score`) and emit seed-independent `pre_verbal_candidates`.

## Hard invariants

- Pruning is audit-only: `additive_prune_quarantine_only_no_deletion`.
- Never delete, rename, or move files, directories, or `.sask_*.json` snapshots.
- Keep `verify_golden_suite.json`, `verify_holdout_suite.json`, and `verify_integrity.json` read-only.
- Mark physical domains with `physical_validation_required: true`.
- Keep `ineffability_achieved=false` and `absolute_achieved=false`; keep
  formal logic isolated in `frontier_axes.py`/`solver_factory.py`.
- Do not invoke or download heavy provers or simulators.
- Formal math and logic stay in their own modules; do not leak them into other layers.

## Connected modules and output

- `frontier_axes.py`: `FrontierAxisRegistry`, `run_frontier_expansion`, `stress_test_paradox`.
- `telos.py`: `discover_frontier_axes`, `frontier_axis_snapshot`.
- `engineer.py`: `_run_frontier_and_compiler` records frontier metrics.
- `solver_registry.py`: `domain_axis_registry`, `snapshot()["frontier_axes"]`.

Summary fields: `ok`, `domain_count`, `axis_count`, `hypotheses`,
`connection_count`, `pruned_count`, `audit_policy`, `generated_at`.

## Verification

Run `python -m unittest tests.test_v2_autonomy_controls.TestFrontierPeakCompilerForwarder.test_multi_axis_discovery_cross_connections_and_pruning` and `python solver_registry.py --check`.
