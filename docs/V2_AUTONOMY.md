# SASK v2.0 — Full-Lifecycle Autonomy Upgrade

Status: implemented on branch `v2.0-autonomy`; the v1.0 tree (`v1.0` branch) is
the frozen empirical baseline. No v1.0 kernel file is modified by this work:
`verify.py`, `scale_orchestrator.py`, `novelty_vault.py`, the sealed suites, and
`verify_integrity.json` are consumed read-only.

## 1. Design constraints and how they are met

| Constraint | Implementation |
| --- | --- |
| Zero paid spend | Local providers (Ollama HTTP) first, free-tier OpenAI-compatible endpoints next, offline distilled-rule provider last. Keys come from environment variables only. No paid SDK, no billing path. |
| Immutable kernel + out-of-band root | Zone policy + SHA-256 manifest + per-process audit hook + opt-in OS read-only seal. The supervisor is a separate process pinned to the manifest. |
| Public-safe IP quarantine | `ip_quarantine/` and `artifacts/private_candidates/` are git-ignored and writable only through a module-private `QuarantineWriter` capability. Knowledge is AES-256-GCM at rest, decrypted in memory only. A2UI messages carry hashes/scores, never artifact bodies. |
| No speculative bloat | Every module is exercised by `tests_v2/`; no module exists without a measurable behavior in the telemetry/digest surface. |

## 2. Architecture map

```
                     ┌──────────────────────────────────────────────┐
                     │ Out-of-band supervisor (separate process)    │
                     │ sask_v2/supervisor.py                        │
                     │ heartbeat · RSS · telemetry rotation ·       │
                     │ boot-loop rollback request · self-hash pin   │
                     └───────────────┬──────────────────────────────┘
                                     │ reads/writes state only
┌────────────────────────────────────┴─────────────────────────────────────┐
│ Immutable kernel (read-only to autonomous code)                          │
│ verify.py · scale_orchestrator.py · novelty_vault.py · sealed suites ·   │
│ sask_v2/boundary.py · sask_v2/supervisor.py · kernel_manifest.json       │
└───────────────────────────────┬──────────────────────────────────────────┘
                                │ read-only imports
┌───────────────────────────────┴──────────────────────────────────────────┐
│ Mutable outer ring (sask_v2/)                                            │
│                                                                          │
│  curriculum ──► oracles ──► abstraction ──► knowledge (encrypted)        │
│      ▲              │             │                ▲                     │
│      │              ▼             ▼                │                     │
│   feeds          repair ─────► compute ◄──────────┘                     │
│  (read-only)   (ring patches)  (provider mesh)                          │
│                                                                          │
│  evidence (bundles) · hud (read-only digest server)                      │
└───────────────────────────────┬──────────────────────────────────────────┘
                                │ capability-gated writes only
                     ┌──────────┴───────────┐
                     │ Private quarantine   │
                     │ ip_quarantine/       │
                     │ (git-ignored, sealed)│
                     └──────────────────────┘
```

Data flow per cycle: signals (counterexamples, transfers, frontier stalls) →
`curriculum` emits falsifiable goals → `oracles` synthesizes and runs a harness
→ `abstraction` generalizes successful rewrites → proven rules land in the
encrypted `knowledge` store → `compute` allocates slots and rotates providers →
`repair` heals mutable-ring adapters → verified discoveries are quarantined,
bundled by `evidence`, and surfaced by `hud`.

## 3. Boundary and permission table

| Zone | Paths | Who may write | Enforcement |
| --- | --- | --- | --- |
| Out-of-band supervisor | `sask_v2/supervisor.py`, `sask_v2/boundary.py` | Nobody at runtime; edited only by a maintainer, then re-pinned | Manifest hash pin (`check_pin`), audit hook, read-only zone resolution |
| Immutable kernel | `verify.py`, `scale_orchestrator.py`, `novelty_vault.py`, `verify_integrity.json`, `verify_holdout_suite.json`, `verify_golden_suite.json`, `sask_v2/boundary.py`, `sask_v2/supervisor.py` | Maintainer only, out of band | `Boundary.assert_mutable` denial, audit hook (`open`/`os.*`), `KernelGuard.seal_os` read-only bit / Windows read-only attribute, manifest drift detection |
| Mutable outer ring | `sask_v2/ring/`, `sask_v2/templates/`, `sask_v2/adapters/` | Repair engine and autonomous patches, after a regression probe | `Boundary.assert_mutable` allows only these prefixes; patch must compile and pass the caller's regression predicate before the atomic write |
| Private quarantine | `ip_quarantine/`, `artifacts/private_candidates/` | Only code holding a `QuarantineWriter` capability in the current thread | Capability token is module-private; audit hook rejects writes without an active capability; directories are git-ignored |
| Everything else | repo root, `docs/`, untracked UI stack | Normal development | Not writable through v2 APIs; `assert_mutable` reports it `unclassified` and denies |

Enforcement is intentionally layered and honest:

1. **Cooperative policy** — all v2 writers call `assert_mutable` or
   `quarantine_writer`; there is no alternate write path in the package.
2. **Runtime audit hook** — `install_audit_hook(root)` raises
   `BoundaryViolation` (a `PermissionError`) for write-mode `open`, `os.remove`,
   `os.rmdir`, `os.mkdir`, `os.chmod`, `os.rename`, `os.replace`,
   `os.truncate`, `shutil.copyfile`, and `shutil.move` targeting kernel files or
   the quarantine. Hooks are per-process, so each autonomous Python process
   must install one at startup; `python -m sask_v2.supervisor --guard` does this
   for the supervisor itself.
3. **OS read-only seal** — `KernelGuard.seal_os()` clears write bits
   (POSIX) or sets the read-only attribute (Windows). This blocks writers in
   unrelated processes. It is opt-in (`freeze(harden=True)`), because it also
   blocks a maintainer running as the same OS user, who must `thaw_os()` first.
4. **Manifest drift** — `KernelGuard.freeze()` records SHA-256 digests;
   `drift()` and `assert_intact()` detect any out-of-band edit, and
   `check_pin()` refuses to start a supervisor whose source no longer matches.

**Limits (explicit):** a process running as the same OS user can always chmod,
kill, or replace its own files, and a Python process that never installs the
audit hook is not covered by it. True privilege separation requires launching
the supervisor (and ideally the worker) as a different OS user or service
account. The v2 layer provides defense in depth, not an adversary-proof jail
against the owning account.

## 4. Subsystems → modules → tests

| # | Subsystem | Module(s) | Tests |
| --- | --- | --- | --- |
| 1 | Self-regulating goal & curriculum engine | `sask_v2/curriculum.py` | `tests_v2/test_curriculum.py` |
| 2 | Verification synthesis & recursive meta-verification | `sask_v2/oracles.py` (static audit, harness synthesis, differential consensus, multi-axis promotion), bridging read-only to `verify.py` / `devil_advocate.py` | `tests_v2/test_oracles.py` |
| 3 | Abstraction synthesis & multi-encoding routing | `sask_v2/abstraction.py` | `tests_v2/test_abstraction.py` |
| 4 | Sandboxed self-modification, crash-to-patch repair, auto-rollback | `sask_v2/repair.py` + `sask_v2/boundary.py` | `tests_v2/test_repair.py`, `tests_v2/test_boundary.py` |
| 5 | Empirical ingestion & encrypted compounding knowledge | `sask_v2/feeds.py`, `sask_v2/knowledge.py` | `tests_v2/test_feeds.py`, `tests_v2/test_knowledge.py` |
| 6 | Compute meta-control, mesh failover, out-of-band supervisor | `sask_v2/compute.py`, `sask_v2/supervisor.py` | `tests_v2/test_compute.py`, `tests_v2/test_supervisor.py` |
| 7 | Filing-ready quarantine bundles & read-only observer digest | `sask_v2/evidence.py`, `sask_v2/hud.py` | `tests_v2/test_evidence_hud.py` |

Key end-to-end proofs in the suite:

- a sealed kernel file rejects a write from a **child process** (OS boundary);
- the audit hook blocks direct kernel and quarantine writes but allows an
  active `QuarantineWriter`;
- `KernelGuard` detects out-of-band edits and refuses to start a drifted
  supervisor;
- a loophole candidate (right signature, wrong behavior) is rejected by a
  synthesized harness; a candidate that diverges from solver consensus is not
  promoted; single-axis gains are rejected;
- repeated failing patches are blacklisted and never touch disk; a clean tree
  rolls back behind a recovery branch only when explicitly enabled;
- rate limits, deprecation, connection loss, and an all-providers-down case
  heal via rotation, backoff, retirement, and offline distillation;
- a hung worker is killed from a stale heartbeat; telemetry rotation and
  boot-loop rollback requests work without human input;
- quarantine bundles are hash-consistent and their A2UI copies contain no raw
  artifact; the HUD serves GET/HEAD only and returns 405 for every mutating
  method.

## 5. Runbook

All commands assume the repository root and the local venv.

```bash
# full v2 suite (104 tests)
.venv/Scripts/python.exe -m sask_v2.selftest

# freeze the kernel manifest; add harden=True to also seal files read-only
.venv/Scripts/python.exe -c "from sask_v2.boundary import KernelGuard; g=KernelGuard('.'); print(g.freeze()); print(g.describe())"

# restore owner write access after harden=True
.venv/Scripts/python.exe -c "from sask_v2.boundary import KernelGuard; print(KernelGuard('.').thaw_os())"

# pin check / one tick / continuous supervisor
.venv/Scripts/python.exe -c "from sask_v2.supervisor import check_pin; print(check_pin('.'))"
.venv/Scripts/python.exe -m sask_v2.supervisor --root . --once --skip-pin
.venv/Scripts/python.exe -m sask_v2.supervisor --root . --guard --interval 5 --allow-rollback --tag v1.0

# read-only observer HUD on http://127.0.0.1:8420/
.venv/Scripts/python.exe -m sask_v2.hud --port 8420
```

Operational notes:

- **Vault key.** Set `SASK_VAULT_KEY` (at least 16 characters) in the process
  environment or CI secret. Without it the knowledge store is an in-memory
  scratch pad and never reports a durable save. A wrong key leaves the store
  `locked` and it refuses to overwrite the existing blob.
- **Provider keys.** Supply free-tier keys through environment variables read
  at call time (for example the `env_key` chosen when constructing an
  `OpenAICompatProvider`). No key is written to disk or logged. With no
  network or keys, the mesh degrades to the offline distilled provider.
- **Rollback.** `rollback_to_tag(..., allow=True)` requires a clean worktree,
  verifies the tag, creates `sask-pre-rollback-<epoch>`, and only then performs
  `git reset --hard`. The supervisor only attempts this with
  `--allow-rollback`.
- **Feeds.** Only HTTPS URLs on the allowlist are fetched. Cached payloads are
  content-addressed under the private quarantine; delete
  `ip_quarantine/datasets/index.json` to force re-download.
- **Manifest discipline.** `sask_v2/kernel_manifest.json` is written only by a
  maintainer freeze. Re-freeze after any intentional kernel or supervisor
  change, otherwise `check_pin` and `assert_intact` will report drift.
- **Process sessions.** Spawn workers with `start_new_session=True` on POSIX.
  `_kill_tree` signals a process group only when the worker pid leads it, so a
  worker that shares the runner's group can never cause the supervisor to kill
  the CI job itself.

## 5.1 Continuous integration

`.github/workflows/v2_autonomy.yml` runs on pushes and pull requests targeting
`v2.0-autonomy` (plus manual dispatch). It installs only `cryptography`, then
byte-compiles `sask_v2`/`tests_v2` and runs `python -m sask_v2.selftest`
followed by a direct `tests_v2` discovery run on `ubuntu-latest`. It does not
trigger on `main`, so the v1.0 baseline workflows are unchanged.

## 5.2 InstaBox solver environment (PEP 668 drift guard)

InstaBox runs a PEP 668 managed Python 3.13.5 with pip 25.1.1. Installed solver
packages are pinned in `state/instabox_solver_env.json`. The read-only check:

```bash
python3 scripts/check_solver_env.py --storage
```

Emits `ok`, `version_drift`, or `missing_package`. Routine heartbeats never
reinstall. One-command recovery when drift or a missing package is reported:

```bash
python3 -m pip install --user --break-system-packages --no-cache-dir z3-solver==5.5.0.0 sympy==1.14.0 pint==0.26.2
```

Signal seeding across active backends:

```bash
python3 scripts/seed_signal_tasks.py
```

### Coverage ratio definition (`coverage: 0.7838`)

`domain_variant_coverage.ratio` from `solver_registry.snapshot()` is
`len(covered) / len(required)`:

- **Denominator (`required`)** = the unique `(domain, variant)` pairs declared
  by all 13 backends in the registry, including unavailable and quarantined
  backends (37 pairs).
- **Numerator (`covered`)** = the unique `(domain, variant)` pairs declared by
  backends that are currently `available` and `gate_eligible`.

So `0.7838` is `29 / 37`, measured on InstaBox where all 7 active backends
(`stdlib_exact`, `z3-solver`, `sympy`, `egraph_engine`, `pint`, `python-sat`,
`ortools`) are installed. A local environment without the optional packages
reports `available=4` and `22 / 37 = 0.5946`. The ratio is not divided by the
available-backend count.

## 5.3 Baked working set, ceilings, and organic signal accounting

No external cold store is used. `working_set.py` keeps one bounded working set
in `state/baked_working_set.json` plus an in-process registry. Capabilities are
materialized as ephemeral scratch slots for one task/cycle, executed, and
destroyed immediately after use; unpromoted payloads are never written to
disk. Promotion is frequency-gated (`hit_count >= promotion_min_hits` inside a
rolling cycle window), bounded by `capacity_bytes` and `max_slots`, and guarded
by a semantic-preservation contract comparing `spec_hash`, `unit_signature`
(pint when available), `axiom_set_hash`, `logic_system`, constraints, and
`translation_parity.py`. Drifted or parity-mismatched candidates are
quarantined and never baked. Idle or capacity eviction drops raw payloads and
keeps only a small content-addressed digest for an anti-thrash cooldown. The
adapter rollback pointer (`active_adapter`, `previous_known_good_adapter`,
`rollback_reason`) is mirrored read-only from `state/adapter_trigger_state.json`
and never mutated by working-set operations.

`ceiling_contract.py` attaches an explicit `ceiling_reason`
(`compute_budget`, `memory_cap`, `missing_backend`, `boundary_status`,
`physical_validation_required`) whenever a task hits a boundary. Hardware,
unit/physics, and unmodeled outputs keep `physical_validation_required: true`.
No completion is fabricated and no human escalation is emitted.

The harvester separates `signal_origin` into `organic`, `dry_run`, and `seed`
records. `signal_monitor` remains the backward-compatible overall monitor;
`organic_signal_monitor`, `dry_run_signal_monitor`, and `seed_signal_monitor`
track each origin separately so seeded or dry-run relay cycles cannot inflate
organic signal rates.

Demand-triggered SAT / CP-SAT execution on InstaBox:

```bash
python3 scripts/run_sat_cp_sat.py --cycle 1
```

Optional `python-sat` / `ortools` pins live under `optional_packages` in
`state/instabox_solver_env.json`. Missing optional packages stay honest
(`missing_backend`) and do not fail the required solver drift status;
installed versions are checked against their pins. `solver_factory.reconcile_gaps`
marks fulfilled optional-package gaps `resolved` in place with an audit reason
while preserving the historical escalation counter.

Offline LoRA/DoRA readiness export and evaluation (no GPU training, no model
weights):

```bash
python3 training_pipeline.py --offline-adapter-eval --adapter-type lora
```

The manifest under `data/training/adapters/` records dataset counts, smoke
metrics against `data/training/smoke_eval.jsonl`, and the regression contract
result. The active adapter pointer only changes through the existing
contract-gated promotion path.

## 5.4 Falsifiable opportunistic shadow lane

`shadow_lane.py` evaluates candidate patches, heuristics, or adapters without
touching shared state first. It is bounded and counterexample-checked:

- **Headroom gate:** runs only when `storage_pressure_warning=false`,
  `quota_backoff_warning=false`, `rss_mb_peak` is below budget, no
  `repeat_failure_signature` is unaddressed, and the rolling shadow quota
  (`<=10%` of cycles) has budget, with a capped wall-clock timeout.
- **Isolated sandbox:** each baseline and candidate trial runs in a fresh
  temporary copy. Pre/post SHA-256 snapshots cover `state/`,
  `data/training/smoke_eval.jsonl`, `verify_golden_suite.json`, and
  `verify_holdout_suite.json` inside the sandbox and on the shared root.
- **Hard vetoes:** protected-file touches (`verify.py`, `telos.py`,
  `solver_registry.py`, secret hygiene, sealed suites, kernel manifest,
  `state/`, `smoke_eval.jsonl`), assertion weakening, Goodhart patterns,
  failed verify/telos/solver/secret checks, translation mismatch, holdout
  contamination, counterexample flips without a verified witness, and a
  `unit_validity` drop below floor.
- **Paired Pareto gate:** runs `K >= 2` paired trials and compares medians and
  interquartile ranges on `median_latency_ms`, `rss_mb_peak`,
  `organic_signal_rate_window`, `abstention_ratio`, and
  `disk_growth_bytes`. Promotion needs at least one materially clear,
  non-overlapping gain and zero regression on every other axis. Ties, noise
  overlap, missing witnesses, and vetoes discard the candidate.
- **Burn and cooldown:** rejected candidates leave only a compact digest and
  reason in `state/shadow_lane.json`; a cooldown digest prevents immediate
  retries. Adapter rollback pointers are mirrored read-only from
  `state/adapter_trigger_state.json`.
- **Sweep rotation:** sweeps rotate across the latency/RSS stage, the
  highest-abstention discovery family, and the latest refuted counterexample.
  Any remaining `blind_spot_status` is one of `untested_regime`,
  `noise_bound`, or `boundary_status`.

## 5.5 Minimal ephemeral micro-solvers

`micro_solver.py` covers bounded, concrete obligations that hit a `coqc` /
`lean` / `isabelle` or other missing-backend gap without downloading heavy
external provers. Supported bounded kinds are exact rational identities,
linear equations and finite-domain exhaust checks.

- **Sandboxed synthesis and execution:** a small stdlib-only Python checker is
  synthesized deterministically, written into an isolated temporary scratch
  directory, executed once with a timeout, CPU/memory caps and a sanitized
  environment, then deleted. The source is never persisted unless the
  capability is later promoted.
- **Verifiable artifact on every run:** accepted results carry a concrete
  witness, a counterexample, a complete finite-domain exhaust record, or a
  cross-check against active `translation_parity.py` evaluators. The parent
  process re-checks the artifact independently.
- **Anti-cheating self-audit:** static checks reject hardcoded expected
  outputs, dropped constraints, trivial assertions, forbidden tags and
  network/file-access imports. Runtime mismatches against independent checks or
  active backends are quarantined.
- **Burn-after-use vs. baked promotion:** verified hits go through
  `working_set.py` and enter `state/baked_working_set.json` only after `N`
  verified hits, semantic-drift checks and paired smoke/parity checks. The
  capability tracks `hit_count`, `counterexample_regressions` and `parity_ok`.
  Eviction leaves only a digest for anti-thrash cooldown and never mutates the
  adapter rollback pointer.
- **Honest boundaries and gaps:** results emit `micro_solver_bounded`,
  `witness_checked`, `boundary_status` and `physical_validation_required` where
  applicable; they never claim `kernel_proved` or `100%_proved`.
  `state/solver_gaps.json` records `micro_solver_fallback_used: true` and keeps
  `coqc` / `lean` / `isabelle` marked unprovisioned. The heavy-install
  escalation counter increments only when a task explicitly requires a
  kernel-checked proof beyond micro-solver bounds.

`scripts/seed_signal_tasks.py` invokes the micro-solver fallback when a task's
declared backend is unavailable.

## 5.6 Unified bounded facade and surgical solver upgrader

`solver_factory.route_obligation` (also exposed as `solver_registry.route_obligation`
and `solver_registry.solve`) is the single backward-compatible facade for active
backends, ephemeral micro-solvers, and registered heavy-solver slots.

- **Active and heavy slots:** active backends are `stdlib_exact`, `z3-solver`,
  `sympy`, `egraph_engine`, `pint`, `python-sat`, and `ortools`. Registered heavy
  slots cover `coqc`/`rocq`, `lean`/`lean4`, `isabelle`, and allowlisted
  simulators (`ngspice`, `iverilog`, `verilator`). Simulator slots stay off
  until `ENABLE_SIMULATOR_SLOTS=1` and the binary is provisioned on InstaBox or
  a sidecar; GitHub CI never downloads heavy tools.
- **Maximal bounded `k`:** `compute_bounded_dimensions` caps runtime capacity by
  wall-clock timeout, `rss_mb_peak` budget, solver memory, disk/inode headroom,
  and the configured hard cap. It reports `max_bounded_k`, `effective_k`,
  `binding_cap`, and explicit `ceiling_reason`; literal infinite axes are never
  claimed.
- **Scoped verdicts:** every routed result carries `logic_system`, `axioms`,
  `unit_signature`, constraint-retention checks, `spec_drift`,
  `translation_semantic_mismatch`, counterexample non-regression, and
  `boundary_status`. Spec drift, unit mismatch, ambiguity, parity mismatch,
  dropped constraints, counterexample regressions, and forbidden assurance tags
  veto acceptance.
- **Surgical upgrader:** `scripts/surgical_solver_upgrade.py` targets one
  allowlisted component or itself. It snapshots hashes, validates the candidate
  syntax and required symbols, runs shadow checks (`verify.py`, `telos.py`,
  `solver_registry.py --check`, translation parity, and counterexample checks),
  applies atomically, and restores the previous known-good bytes on any veto or
  post-apply regression. Demand and opportunistic improvement requests enter
  `state/solver_gaps.json` only when headroom and allowlists pass, and heavy
  provisioning requests are rejected inside GitHub CI runners.

## 5.7 Insider defect router, report linter, and memory invariants

`insider_defect_router.py` observes runtime, state, telemetry, and report
defects each bounded cycle with no external LLM calls.

- **Capture:** bad/inflated closure headers, buried caveats, stale or
  contradictory messages, repeated solved items, clock/shift noise,
  `spec_drift`, `translation_semantic_mismatch`, dropped constraints, unit
  mismatches, counterexample regressions, and `rss_mb_peak` creep (with top
  driver module attribution).
- **Dedupe and regression lock:** each defect gets a canonical fingerprint
  (`canonical_fingerprint`) that strips timestamps and numbers. Repeated
  active defects are suppressed; already-solved repeats are suppressed. New
  faults append deterministic check specs to `state/insider_regressions.json`
  without touching protected suites.
- **Live surgical updates:** `DefectRouter.observe(..., apply_surgical=True)`
  routes faults to the surgical upgrader, including self-updates. Allowlisted
  targets now also include `insider_defect_router`, `report_linter`, and
  `cycle_telemetry`, whose rule markers (`ROUTER_RULES`, `LINTER_RULES`,
  `MEMORY_INVARIANTS`) update in place. Shadow vetoes, schema rejects, and
  post-apply regressions roll back atomically.
- **Anti-over-scrubbing:** genuine caveats and warnings are quarantined in
  place with their text preserved, never silently deleted. `report_linter.py`
  strips solved items, green gates, and clock-only notes but keeps caveats,
  boundary statuses, and anomalies; `filter_open_items` applies the same rule to
  open feedback/watch/blocker lists.
- **Human-task boundary:** blockers that cannot be fixed by code, tests, or
  solvers (physical hardware validation, external accounts/billing/secrets,
  legal/policy decisions, real-world actions) are classified
  `requires_real_human_task` with the exact action needed.
- **Memory invariants:** `cycle_telemetry.py` bounds per-record steps
  (`max_steps_per_record`) and compacts the JSONL ledger to the newest
  `max_ledger_lines` records atomically in place (never deleting or renaming the
  file). `ledger_invariants` reports the current bounds.
- **Capability routes:** `solver_registry.OBLIGATION_CAPABILITY_ROUTES` wires all
  six `python-sat`/`ortools` obligation keys to their real backends with a
  bounded micro-solver fallback when the package is absent, and both heavy
  proof keys to explicit unprovisioned-heavy-slot fallback metadata
  (`unprovisioned_heavy_slot: true`, `external_prover_provisioned: false`,
  `boundary_status: missing_backend`). `solver_factory.reconcile_gaps` annotates
  routed fallback gaps, and `DefectRouter.reconcile_closed` clears stale open
  `missing_backend` defects once the gap is resolved or routed.
- **Quarantine audit:** `insider_defect_router.py --audit-quarantine` runs a
  deterministic fixture plus a live/captured stream check proving caveats,
  warnings, and `spec_drift`/`translation_semantic_mismatch` anomalies are
  quarantined or kept in open defects and preserved by both tools, never
  silently dropped or converted into `missing_backend` routing entries.
- **Anti-masking reconciliation guard:** `solver_factory.reconcile_gaps` and
  `DefectRouter.reconcile_closed` only close a gap when the backend is verified
  in the runtime or a parity/counterexample check passed. Heavy routed fallbacks
  must carry explicit `unprovisioned_heavy_slot`, `external_prover_provisioned`,
  `boundary_status`, and `fallback_route` metadata; stale or ambiguous entries
  stay open and are reported under `blocked_closures`.
- **Rollback circuit breaker:** `scripts/surgical_solver_upgrade.py` records a
  per-fingerprint consecutive rollback count (`schema_rejected`, `shadow_veto`,
  `post_apply_regression_rolled_back`). After 3 consecutive failures the router
  quarantines the fingerprint with its `rollback_reason` instead of retrying or
  clearing it silently.
- **Organic signal accuracy:** `data_harvester.py` classifies non-solver
  runtime telemetry (`fence_cache_hit`, `fence_audit`, `recovery_gap`, ...) as
  origin `telemetry`, so it never counts as organic abstention. Per-origin
  outcome windows are rebuilt from harvested shards, clearing stale noisy
  windows without rewriting shard files.
- **Multi-axis frontier registry:** `frontier_axes.py` exposes an extensible
  domain/axis registry (math, physics, theoretical frameworks, materials,
  chemistry, biology, imagination, cognition/semantics, meta-theories,
  paradoxes, algorithms, systems architecture, wishing) plus auto-discovered
  domains from goals/telemetry. It generates deterministic hypotheses and
  structural cross-domain connections, prunes redundant/circular/low-yield
  working-set candidates in place (audit only, no deletion), and stress-tests
  paradoxes with `paradox_class`, `ceiling_reason`, `missing_axioms`, and a
  minimal witness. `solver_registry.snapshot()` includes `frontier_axes`.
- **Cross-formalism translation:** `solver_factory.translate_obligation`
  (also exposed through `solver_registry.translate_obligation`) translates
  constraints deterministically across `sympy`, `egraph_engine`, `z3-solver`,
  `python-sat`, `ortools`, and `micro_solver`, carrying `source_formalism`,
  `target_formalism`, `constraint_retention_ok`, `unit_signature`, `spec_drift`,
  and `translation_semantic_mismatch` vetoes. Lossy translations drop only the
  unrepresentable constraints and mark the result `vetoed`.
- **Peak wish/fiction/friction compiler:** `compiler/peak_compiler.py`
  generates deterministic `wish`, `fiction`, and `friction` artifacts scored on
  `novelty`, `constructive_value`, and `realizability`. Every artifact carries
  `source_mode`, `nearest_realizable_variant`, `unit_signature`,
  `boundary_status`, `ceiling_reason`, and `physical_validation_required` where
  physical/lab validation applies. `engineer.py` runs frontier expansion and
  the peak compiler each cycle and routes disagreements/regressions to
  `insider_defect_router.route_compiler_disagreements`.
- **Unified Gmail forwarder:** `scripts/inbox_gmail_forwarder.py` watches
  `state/insider_defects.json`, `state/quarantine*`, `state/solver_gaps.json`,
  human tasks, and discovered `state/`/`data/` queues. It dedups by canonical
  fingerprint in `state/gmail_forwarder_cursor.json`, enforces bounded
  per-cycle send caps and transient-error backoff, and uses env-only SMTP
  (`GMAIL_SMTP_USER`, `GMAIL_APP_PASSWORD`, `ALERT_EMAIL_TO`). Without secrets
  it records `requires_real_human_task: configure_gmail_sender_secrets`, spools
  to `state/gmail_outbox_spool.jsonl`, and exits 0. Non-blocking hooks live in
  `scripts/relay_loop.py` and `insider_defect_router.run_cycle`.
- **RSS creep attribution:** `cycle_telemetry.attribute_rss_driver` attributes
  RSS peaks from per-step deltas, explicit drivers, or correlated counter
  deltas (e.g. `harvested_records`), and returns a concrete mitigation plan
  (`compact_ledger_bounded_plus_bounded_harvest_window`, step caps). Unattributed
  peaks stay flagged as `regression_without_attribution`.

## 6. Public-safety invariants

- `ip_quarantine/`, `artifacts/private_candidates/`, and `sask_v2/state/` are
  git-ignored.
- Quarantined artifacts, decrypted vault state, evidence bundles, and keys
  never enter the public repository or stdout.
- A2UI novelty alerts contain only SHA-256 digests, scores, tier counts, and
  timings.
- The HUD serves a digest document, not files; unknown paths return 404 and all
  mutating verbs return 405 with `Cache-Control: no-store` and a deny-all CSP.

## 7. Repo-local skills (lazy progressive disclosure)

- `skills/registry.json` lists 10 single-purpose skills and their metadata;
  each body lives in `skills/<skill_id>/SKILL.md` (<= 500 lines, target <= 250).
- `scripts/skill_registry.py --check` validates IDs, paths, line budgets,
  wired modules, forbidden markers, and zero secret patterns.
- `scripts/skill_registry.py --match <tag_or_module>` lazily loads only the
  matched skill body. Skill bodies are never loaded in `scripts/relay_loop.py`.
- No external skill packs, no `.100x/` artifacts, and no network calls in
  skill loading.
- Transcendental peak compiler: `compiler/peak_compiler.py` now adds non-math
  horizon reframing (matter-vision, structural-state, materials-cognition,
  ecological-systemic), emergent axes, multi-order depth chains,
  `transcendence_score`, prior merge lineage, acyclic connectivity links, and
  bounded audit-only working-set pruning (`additive_prune_quarantine_only_no_deletion`).
- Bounded RSS mitigation: `cycle_telemetry` adds `max_ledger_bytes` in-place
  tail compaction and bounded ledger tail reads; `data_harvester` bounds
  `max_records`, stream bytes, and window shards.

## 8. Regulative horizon, non-dual bridge, and ineffability ladder

- **Regulative absolute horizon:** `horizon_mode=regulative_absolute_asymptotic`
  and a strictly positive non-closing `horizon_gap` flow through `frontier_axes`,
  `compiler/peak_compiler.py`, `telos.py`, `engineer.py`, and `solver_registry.py`.
  Closure tags such as `100%_proved`, `kernel_proved`,
  `physically_proven_without_testing`, and `achieved_absolute` stay forbidden.
- **Non-dual bridge:** `solver_factory.non_dual_bridge` (facade in
  `solver_registry`) unifies compatible constraints into equivalence/quotient
  classes with `non_dual_bridge_id`, source/target provenance, `unit_signature`,
  `spec_drift`, and mismatch vetoes across `sympy`, `egraph_engine`, `z3-solver`,
  `python-sat`, `ortools`, and `micro_solver`.
- **Dual tension pairing:** peak compiler artifacts carry
  `non_dual_tension_pair` linking wish/friction/fiction modes without closure.
- **Ineffability ladder:** `insider_defect_router.escalate_boundary_case` runs a
  bounded 4-step ladder (re-encode, lift/quotient, sandboxed schema/DSL probe,
  honest abstention with minimal witness and routing). `report_linter` and
  `reconcile_closed` reject clearing `unrepresentable`/`out_of_scope` without
  verified solver/translation evidence.

## 9. Ineffability horizon, witness gate, and equitability

- **Paired horizon:** `horizon_mode=regulative_absolute_and_ineffability_horizon`
  carries both a strictly positive `horizon_gap` and a strictly positive
  `ineffability_horizon_gap`, with `ineffability_achieved=false` and
  `ineffability_self_upgrade_enabled=true`. The prior mode stays recorded as
  `regulative_horizon_mode=regulative_absolute_asymptotic`.
- **Boundary-to-schema self-upgrade:** `frontier_axes.run_ineffability_self_upgrade`
  tracks open `boundary_status`/`ceiling_reason`/`minimal_witness` records in a
  bounded state file, synthesizes sandboxed proposals
  (`schema_growth_proposal_id`, `target_module`, `proposed_primitive_or_axis`,
  `rollback_pointer`), applies only additive verified upgrades, abstains on
  unavoidable paradoxes, and shifts the gap onward. Regression or a 3-attempt
  trip rolls back through `active_adapter`/`previous_known_good_adapter`.
- **Pre-verbal witness gate:** `frontier_axes.pre_verbal_candidates` and
  `compiler/peak_compiler.py` emit seed-independent `pre_verbal_candidate`
  items with `promotable=false`. Promotion requires `post_hoc_explanation`,
  valid `witness_type`, `witness_payload`, `constraint_retention_ok=true`, and
  `translation_semantic_mismatch=false`; invalid items fail closed with
  `blocked_reason=missing_post_hoc_witness` and quarantine.
- **Equitability:** `frontier_axes.equitability_metrics` reports bounded
  `domain_quota_gini_or_entropy`, `formalism_bridge_symmetry_ok`,
  `queue_fairness_starvation_free`, and `equitability_score`. Defect routing
  and the Gmail forwarder use round-robin fairness; system-resolvable alerts
  redirect internally while human-required alerts spool/send fairly.
- **Forbidden tags:** `ineffable_solved` and `ineffable_achieved` are forbidden
  in addition to the existing closure tags.
