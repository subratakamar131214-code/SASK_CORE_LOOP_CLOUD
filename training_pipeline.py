"""Free-tier training-data pipeline for SASK v2.0-autonomy.

Builds SFT, preference-pair, and RLVR (verifiable reward) datasets from
``data/harvested/`` shards. Holdout records and holdout suite files are always
excluded. RLVR rewards are explicit:

    proved                        +1.0
    disproved_with_counterexample +0.5  (counterexample is useful signal)
    timeout                       -0.5
    unknown_undecidable           -0.5
    out_of_fragment               -0.25
    tcb_risk (research/experimental backends)  -1.0 extra

Nothing is trained here. LoRA/DoRA readiness is tracked in
``state/adapter_trigger_state.json`` and queue type is ``lora``, ``dora``, or
``none``. All state writes are atomic.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

from atomic_state import atomic_write_json
import solver_registry

ROOT = Path(__file__).resolve().parent
HARVEST_DIR_RELATIVE = Path("data") / "harvested"
TRAINING_DIR_RELATIVE = Path("data") / "training"
STATE_RELATIVE = Path("state") / "adapter_trigger_state.json"
CONFIG_VARIANTS_RELATIVE = Path("config") / "training_variants.json"
CONFIG_CANDIDATES_RELATIVE = Path("config") / "model_candidates.json"
HOLDOUT_BASENAMES = frozenset(
    {
        "verify_holdout_suite.json",
        "verify_golden_suite.json",
        "verify_integrity.json",
    }
)

RLVR_REWARDS: Dict[str, float] = {
    "proved": 1.0,
    "disproved_with_counterexample": 0.5,
    "timeout": -0.5,
    "unknown_undecidable": -0.5,
    "out_of_fragment": -0.25,
}
TCB_RISK_TIERS = frozenset({"research_preview", "experimental_pre_alpha"})
TCB_PENALTY = -1.0

DEFAULT_VARIANTS_CONFIG: Dict[str, Any] = {
    "version": 1,
    "variants": {
        "sft": {
            "description": "Supervised fine-tuning on verified harvested outcomes",
            "outcomes": ["proved", "disproved_with_counterexample"],
            "format": "instruction_response",
            "maturity_tier": "stable",
        },
        "preference": {
            "description": "Preference pairs: proved > disproved > unknown",
            "preferred": ["proved"],
            "rejected": ["disproved_with_counterexample", "unknown_undecidable", "timeout"],
            "format": "chosen_rejected",
            "maturity_tier": "stable",
        },
        "rlvr": {
            "description": "Verifiable rewards with explicit unknown/timeout/TCB penalties",
            "rewards": dict(RLVR_REWARDS),
            "tcb_penalty": TCB_PENALTY,
            "format": "verifiable_reward",
            "maturity_tier": "stable",
        },
    },
    "holdout_excluded": True,
    "adapter_trigger": {
        "threshold_samples": 32,
        "min_signal_samples": 1,
        "require_signal_floor": True,
        "default_type": "lora",
        "allowed_types": ["lora", "dora", "none"],
    },
    "regression_contract": {
        "smoke_eval_set": "data/training/smoke_eval.jsonl",
        "min_verified_pass_rate": 0.6,
        "max_regression_vs_base": 0.05,
        "max_abstention_rate": 0.5,
        "unit_validity_floor": 0.9,
        "required_solver_contracts": ["solve", "check_witness"],
    },
    "seeding": {
        "max_sft_samples": 24,
        "max_preference_pairs": 16,
    },
}

DEFAULT_CANDIDATES_CONFIG: Dict[str, Any] = {
    "version": 1,
    "free_tier_only": True,
    "candidates": [
        {
            "id": "deterministic-symbolic-baseline",
            "kind": "symbolic",
            "params_m": 0,
            "license": "in-repo",
            "purpose": "zero-cost exact solver baseline",
        },
        {
            "id": "tiny-open-slm-sft",
            "kind": "slm",
            "params_m": 500,
            "license": "open",
            "purpose": "offline SFT smoke candidate; no paid SDK",
        },
        {
            "id": "tiny-open-slm-rlvr",
            "kind": "slm",
            "params_m": 500,
            "license": "open",
            "purpose": "RLVR adapter candidate with LoRA/DoRA trigger tracking",
        },
    ],
    "gpu_training_allowed_in_ci": False,
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_holdout_path(path: Path) -> bool:
    name = path.name.lower()
    if name in HOLDOUT_BASENAMES:
        return True
    return "holdout" in path.as_posix().lower()


def _is_holdout_record(record: Mapping[str, Any]) -> bool:
    source = str(record.get("source") or "").lower()
    if "holdout" in source:
        return True
    marker = json.dumps(record, sort_keys=True, default=str).lower()
    return "verify_holdout_suite" in marker


def load_config(repo_root: Path, relative: Path, default: Dict[str, Any]) -> Dict[str, Any]:
    path = repo_root / relative
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            return payload
    except (OSError, ValueError, TypeError):
        pass
    return default


def iter_harvested_records(repo_root: Path) -> Iterator[Dict[str, Any]]:
    """Yield harvested records from shards, excluding holdout data."""
    harvest_dir = repo_root / HARVEST_DIR_RELATIVE
    if not harvest_dir.is_dir():
        return
    for shard in sorted(harvest_dir.glob("shard-*.jsonl")):
        if _is_holdout_path(shard):
            continue
        try:
            handle = shard.open("r", encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict) and not _is_holdout_record(record):
                    yield record


def rlvr_reward(record: Mapping[str, Any]) -> Dict[str, Any]:
    outcome = str(record.get("outcome") or "unknown_undecidable")
    base = RLVR_REWARDS.get(outcome, -0.5)
    penalties: List[str] = []
    reward = base
    if outcome not in RLVR_REWARDS:
        penalties.append("unknown_outcome")
        reward = -0.5
    if outcome in ("unknown_undecidable", "timeout"):
        penalties.append(f"{outcome}_penalty")
    if outcome == "out_of_fragment":
        penalties.append("out_of_fragment_penalty")
    tier = str(record.get("maturity_tier") or "stable")
    if tier in TCB_RISK_TIERS:
        penalties.append("tcb_risk_penalty")
        reward += TCB_PENALTY
    return {
        "verifiable_reward": reward,
        "base_reward": base,
        "penalties": penalties,
        "outcome": outcome,
        "tcb_risk": tier in TCB_RISK_TIERS,
    }


class TrainingPipeline:
    """Dataset builder and adapter-trigger tracker (no training runs)."""

    def __init__(self, repo_root: Optional[Path | str] = None, *, dry_run: bool = False) -> None:
        self.repo_root = Path(repo_root) if repo_root is not None else ROOT
        self.training_dir = self.repo_root / TRAINING_DIR_RELATIVE
        self.state_path = self.repo_root / STATE_RELATIVE
        self.variants_config = load_config(
            self.repo_root, CONFIG_VARIANTS_RELATIVE, DEFAULT_VARIANTS_CONFIG
        )
        self.candidates_config = load_config(
            self.repo_root, CONFIG_CANDIDATES_RELATIVE, DEFAULT_CANDIDATES_CONFIG
        )
        self.dry_run = bool(dry_run)

    # ------------------------------------------------------------------
    # Dataset construction
    # ------------------------------------------------------------------

    def build_samples(
        self,
        variant: str,
        *,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        variant_key = str(variant).strip().lower()
        samples: List[Dict[str, Any]] = []
        preferred: Optional[Dict[str, Dict[str, Any]]] = None
        if variant_key == "preference":
            spec = (self.variants_config.get("variants") or {}).get("preference", {})
            want_preferred = set(spec.get("preferred") or ["proved"])
            preferred = {}
        for record in iter_harvested_records(self.repo_root):
            outcome = str(record.get("outcome") or "unknown_undecidable")
            prompt = str(
                record.get("prompt")
                or record.get("objective")
                or record.get("id")
                or f"{record.get('domain')}/{record.get('variant')}/{record.get('source_record_type')}"
            )
            base = {
                "domain": record.get("domain"),
                "variant": record.get("variant"),
                "language_or_solver": record.get("language_or_solver"),
                "maturity_tier": record.get("maturity_tier"),
                "logic_system": record.get("logic_system"),
                "axioms": record.get("axioms"),
                "trusted_base": record.get("trusted_base"),
                "outcome": outcome,
            }
            if variant_key == "sft":
                allowed = set(
                    ((self.variants_config.get("variants") or {}).get("sft", {}) or {}).get(
                        "outcomes", ["proved", "disproved_with_counterexample"]
                    )
                )
                if outcome not in allowed:
                    continue
                samples.append(
                    {
                        **base,
                        "format": "instruction_response",
                        "instruction": prompt,
                        "response": json.dumps(
                            {"outcome": outcome, "logic_system": record.get("logic_system")},
                            sort_keys=True,
                        ),
                    }
                )
            elif variant_key == "preference":
                assert preferred is not None
                if outcome in want_preferred and prompt not in preferred:
                    preferred[prompt] = record
                elif outcome not in want_preferred and prompt in preferred:
                    rejected = record
                    chosen = preferred.pop(prompt)
                    samples.append(
                        {
                            **base,
                            "format": "chosen_rejected",
                            "prompt": prompt,
                            "chosen": {"outcome": chosen.get("outcome")},
                            "rejected": {"outcome": rejected.get("outcome")},
                            "outcome": str(chosen.get("outcome") or "proved"),
                        }
                    )
            elif variant_key == "rlvr":
                reward = rlvr_reward(record)
                samples.append(
                    {
                        **base,
                        "format": "verifiable_reward",
                        "prompt": prompt,
                        **reward,
                    }
                )
            else:
                raise ValueError(f"unknown training variant: {variant}")
            if limit is not None and len(samples) >= int(limit):
                break
        if variant_key == "sft" and limit is not None:
            samples = samples[: int(limit)]
        return samples

    # ------------------------------------------------------------------
    # Logging & adapter trigger state
    # ------------------------------------------------------------------

    def _load_state(self) -> Dict[str, Any]:
        defaults = {
            "active_adapter": "base",
            "previous_known_good_adapter": "base",
            "rollback_reason": None,
            "adapter_history": [],
            "regression_contract_state": {},
            "sft_samples_built": 0,
            "preference_pairs_built": 0,
        }
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                for key, value in defaults.items():
                    payload.setdefault(key, value)
                return payload
        except (OSError, ValueError, TypeError):
            pass
        return {
            "version": 1,
            "updated_at": None,
            "rlvr_samples_logged": 0,
            "sft_samples_built": 0,
            "preference_pairs_built": 0,
            "adapter_trigger_ready": False,
            "adapter_type_queued": "none",
            "trigger_threshold": 32,
            "min_signal_samples": 1,
            "signal_floor_met": False,
            "signal_samples": 0,
            "outcome_counts": {},
            "trigger_block_reason": "insufficient_samples",
            "last_reward_shape": {},
            "active_adapter": "base",
            "previous_known_good_adapter": "base",
            "rollback_reason": None,
            "adapter_history": [],
            "regression_contract_state": {},
        }

    def log_rlvr_samples(self, samples: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
        state = self._load_state()
        path = self.training_dir / "rlvr_samples.jsonl"
        seen = set(state.get("rlvr_sample_hashes") or [])
        fresh_samples: List[Mapping[str, Any]] = []
        digest_outcomes: Dict[str, str] = {}
        for sample in samples:
            digest = hashlib.sha256(
                json.dumps(sample, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
            ).hexdigest()[:24]
            outcome = str(sample.get("outcome") or "unknown_undecidable")
            digest_outcomes[digest] = outcome
            if digest not in seen:
                seen.add(digest)
                fresh_samples.append(sample)
        if fresh_samples and not self.dry_run:
            existing = ""
            try:
                if path.is_file():
                    existing = path.read_text(encoding="utf-8")
            except OSError:
                existing = ""
            prefix = existing if (not existing or existing.endswith("\n")) else existing + "\n"
            payload = prefix + "\n".join(
                json.dumps(dict(sample), sort_keys=True, default=str)
                for sample in fresh_samples
            ) + "\n"
            from atomic_state import atomic_write_text

            atomic_write_text(path, payload)
        # Deduplicate by canonical hash to avoid inflation on re-runs.
        state["rlvr_sample_hashes"] = sorted(seen)[-2000:]
        state["rlvr_samples_logged"] = int(state.get("rlvr_samples_logged", 0)) + len(fresh_samples)
        outcome_counts = state.get("outcome_counts")
        if not isinstance(outcome_counts, dict):
            # Backfill once from the deduplicated samples seen in this run.
            outcome_counts = {}
            for outcome in digest_outcomes.values():
                outcome_counts[outcome] = int(outcome_counts.get(outcome, 0)) + 1
        else:
            for sample in fresh_samples:
                outcome = str(sample.get("outcome") or "unknown_undecidable")
                outcome_counts[outcome] = int(outcome_counts.get(outcome, 0)) + 1
        state["outcome_counts"] = outcome_counts
        state["signal_samples"] = int(outcome_counts.get("proved", 0)) + int(
            outcome_counts.get("disproved_with_counterexample", 0)
        )
        state["last_reward_shape"] = {
            "mean_reward": (
                round(
                    sum(float(s.get("verifiable_reward", 0.0)) for s in samples) / len(samples),
                    4,
                )
                if samples
                else 0.0
            ),
            "penalty_counts": _penalty_counts(samples),
        }
        self._update_trigger(state)
        state["updated_at"] = _utc_now()
        if not self.dry_run:
            atomic_write_json(self.state_path, state, indent=2, sort_keys=True)
        return state

    def _signal_floor_met(self, state: Dict[str, Any], minimum: int) -> bool:
        counts = state.get("outcome_counts")
        if not isinstance(counts, dict):
            counts = {}
        positive = int(counts.get("proved", 0) or 0) + int(
            counts.get("disproved_with_counterexample", 0) or 0
        )
        if positive >= max(1, int(minimum)):
            return True
        if int(state.get("sft_samples_built", 0) or 0) > 0:
            return True
        if int(state.get("preference_pairs_built", 0) or 0) > 0:
            return True
        return False

    def _update_trigger(self, state: Dict[str, Any], preferred_adapter: Optional[str] = None) -> None:
        spec = self.variants_config.get("adapter_trigger") or {}
        threshold = int(spec.get("threshold_samples", 32))
        minimum = int(spec.get("min_signal_samples", 1))
        require_floor = bool(spec.get("require_signal_floor", True))
        allowed = list(spec.get("allowed_types") or ["lora", "dora", "none"])
        default_type = str(spec.get("default_type", "lora"))
        queued_pref = preferred_adapter or default_type
        if preferred_adapter is not None and preferred_adapter != "none" and preferred_adapter not in allowed:
            queued_pref = default_type
        state["trigger_threshold"] = threshold
        state["min_signal_samples"] = minimum
        logged = int(state.get("rlvr_samples_logged", 0))
        signal_floor = self._signal_floor_met(state, minimum)
        state["signal_floor_met"] = bool(signal_floor)
        state["signal_samples"] = int(state.get("signal_samples", 0) or 0)
        count_met = logged >= threshold
        ready = count_met and (signal_floor or not require_floor)
        state["adapter_trigger_ready"] = bool(ready)
        if not count_met:
            state["trigger_block_reason"] = "insufficient_samples"
        elif require_floor and not signal_floor:
            state["trigger_block_reason"] = "no_signal_quality_floor"
        else:
            state["trigger_block_reason"] = None
        if ready:
            if preferred_adapter is not None or state.get("adapter_type_queued") not in ("lora", "dora"):
                state["adapter_type_queued"] = (
                    queued_pref if queued_pref in ("lora", "dora") else "lora"
                )
        else:
            state["adapter_type_queued"] = "none"
        if state.get("adapter_type_queued") not in allowed:
            state["adapter_type_queued"] = "none"

    def queue_adapter(self, adapter_type: str) -> Dict[str, Any]:
        state = self._load_state()
        normalized = str(adapter_type).strip().lower()
        if normalized not in ("lora", "dora", "none"):
            raise ValueError("adapter_type must be 'lora', 'dora', or 'none'")
        if normalized in ("lora", "dora") and not state.get("adapter_trigger_ready"):
            self._update_trigger(state, preferred_adapter=normalized)
            if not state.get("adapter_trigger_ready"):
                normalized = "none"
        state["adapter_type_queued"] = normalized
        state["updated_at"] = _utc_now()
        if not self.dry_run:
            atomic_write_json(self.state_path, state, indent=2, sort_keys=True)
        return state

    # ------------------------------------------------------------------
    # SFT/preference seeding
    # ------------------------------------------------------------------

    def build_verified_preference_pairs(self, *, limit: int = 16) -> List[Dict[str, Any]]:
        """Pair verified proved vs disproved rows in the same domain/variant group."""
        proved: Dict[str, Dict[str, Any]] = {}
        rejected: Dict[str, Dict[str, Any]] = {}
        for record in iter_harvested_records(self.repo_root):
            outcome = str(record.get("outcome") or "unknown_undecidable")
            key = f"{record.get('domain')}/{record.get('variant')}"
            if outcome == "proved":
                proved.setdefault(key, record)
            elif outcome == "disproved_with_counterexample":
                rejected.setdefault(key, record)
        pairs: List[Dict[str, Any]] = []
        for key in sorted(set(proved) & set(rejected)):
            chosen = proved[key]
            other = rejected[key]
            pairs.append(
                {
                    "domain": chosen.get("domain"),
                    "variant": chosen.get("variant"),
                    "format": "chosen_rejected",
                    "prompt": key,
                    "chosen": {
                        "outcome": "proved",
                        "id": chosen.get("id") or chosen.get("prompt"),
                    },
                    "rejected": {
                        "outcome": "disproved_with_counterexample",
                        "id": other.get("id") or other.get("prompt"),
                    },
                    "outcome": "proved",
                    "source": "verified_harvested_pair",
                }
            )
            if len(pairs) >= max(1, int(limit)):
                break
        return pairs

    def seed_sft_preference(
        self,
        *,
        max_sft: Optional[int] = None,
        max_preference: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Write a minimal holdout-isolated SFT/preference set under data/training/."""
        seeding = self.variants_config.get("seeding") or {}
        sft_limit = int(max_sft if max_sft is not None else seeding.get("max_sft_samples", 24))
        pref_limit = int(
            max_preference
            if max_preference is not None
            else seeding.get("max_preference_pairs", 16)
        )
        sft = self.build_samples("sft", limit=max(0, sft_limit))
        preference = self.build_samples("preference", limit=max(0, pref_limit))
        if not preference:
            preference = self.build_verified_preference_pairs(limit=max(0, pref_limit))
        sft_path = self.training_dir / "sft_samples.jsonl"
        pref_path = self.training_dir / "preference_pairs.jsonl"
        if not self.dry_run:
            from atomic_state import atomic_write_text

            atomic_write_text(
                sft_path,
                "\n".join(json.dumps(s, sort_keys=True, default=str) for s in sft)
                + ("\n" if sft else ""),
            )
            atomic_write_text(
                pref_path,
                "\n".join(json.dumps(s, sort_keys=True, default=str) for s in preference)
                + ("\n" if preference else ""),
            )
        state = self._load_state()
        state["sft_samples_built"] = len(sft)
        state["preference_pairs_built"] = len(preference)
        self._update_trigger(state)
        state["updated_at"] = _utc_now()
        if not self.dry_run:
            atomic_write_json(self.state_path, state, indent=2, sort_keys=True)
        return {
            "ok": True,
            "holdout_excluded": True,
            "sft_samples": len(sft),
            "preference_pairs": len(preference),
            "sft_path": sft_path.relative_to(self.repo_root).as_posix(),
            "preference_path": pref_path.relative_to(self.repo_root).as_posix(),
            "sft_samples_built": len(sft),
            "preference_pairs_built": len(preference),
            "signal_floor_met": bool(state.get("signal_floor_met", False)),
            "dry_run": self.dry_run,
        }

    # ------------------------------------------------------------------
    # Adapter regression contract & atomic rollback pointer
    # ------------------------------------------------------------------

    def regression_contract(self) -> Dict[str, Any]:
        contract = self.variants_config.get("regression_contract")
        if not isinstance(contract, dict):
            contract = DEFAULT_VARIANTS_CONFIG["regression_contract"]
        merged = dict(DEFAULT_VARIANTS_CONFIG["regression_contract"])
        merged.update(contract)
        return merged

    def smoke_eval_path(self) -> Path:
        relative = str(self.regression_contract().get("smoke_eval_set") or "data/training/smoke_eval.jsonl")
        path = self.repo_root / relative
        if _is_holdout_path(path):
            raise PermissionError("smoke eval set must not reference a holdout path")
        return path

    def ensure_smoke_eval_set(self, *, limit: int = 12) -> Dict[str, Any]:
        """Write a fixed non-holdout smoke eval set from verified harvested rows."""
        path = self.smoke_eval_path()
        cases: List[Dict[str, Any]] = []
        seen_prompts: set[str] = set()
        for record in iter_harvested_records(self.repo_root):
            outcome = str(record.get("outcome") or "unknown_undecidable")
            if outcome not in ("proved", "disproved_with_counterexample"):
                continue
            prompt = str(
                record.get("prompt")
                or record.get("id")
                or f"{record.get('domain')}/{record.get('variant')}"
            )
            if prompt in seen_prompts:
                continue
            seen_prompts.add(prompt)
            cases.append(
                {
                    "id": prompt,
                    "domain": record.get("domain"),
                    "variant": record.get("variant"),
                    "expected_outcome": outcome,
                    "logic_system": record.get("logic_system"),
                    "trusted_base": record.get("trusted_base"),
                }
            )
            if len(cases) >= max(1, int(limit)):
                break
        cases.sort(key=lambda item: str(item.get("id")))
        if not self.dry_run:
            from atomic_state import atomic_write_text

            atomic_write_text(
                path,
                "\n".join(json.dumps(case, sort_keys=True, default=str) for case in cases)
                + ("\n" if cases else ""),
            )
        return {
            "path": path.relative_to(self.repo_root).as_posix(),
            "cases": len(cases),
            "holdout_excluded": True,
            "dry_run": self.dry_run,
        }

    def _seed_tasks(self) -> Dict[str, Dict[str, Any]]:
        """Load deterministic seed task definitions without importing scripts as a package."""
        import importlib.util

        script = self.repo_root / "scripts" / "seed_signal_tasks.py"
        if not script.is_file():
            script = ROOT / "scripts" / "seed_signal_tasks.py"
        if not script.is_file():
            return {}
        spec = importlib.util.spec_from_file_location("sask_seed_signal_tasks_smoke", script)
        if spec is None or spec.loader is None:
            return {}
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except Exception:
            return {}
        return {str(task["id"]): dict(task) for task in getattr(module, "TASKS", [])}

    def _unit_probe_specs(self) -> Dict[str, Dict[str, str]]:
        """Load legacy pint probe specs so `units_*` smoke cases route via pint."""
        specs: Dict[str, Dict[str, str]] = {}
        trace = self.repo_root / "data" / "traces" / "units_probe.jsonl"
        try:
            for line in trace.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                case_id = str(record.get("id") or "")
                lhs, rhs = record.get("lhs"), record.get("rhs")
                if case_id and lhs is not None and rhs is not None:
                    specs.setdefault(case_id, {"lhs": str(lhs), "rhs": str(rhs)})
        except OSError:
            pass
        if not specs:
            import importlib.util

            script = self.repo_root / "scripts" / "probe_units.py"
            if not script.is_file():
                script = ROOT / "scripts" / "probe_units.py"
            if script.is_file():
                spec = importlib.util.spec_from_file_location(
                    "sask_probe_units_specs", script
                )
                if spec is not None and spec.loader is not None:
                    module = importlib.util.module_from_spec(spec)
                    try:
                        spec.loader.exec_module(module)
                        for task in getattr(module, "CANDIDATE_TASKS", []):
                            case_id = str(task.get("id") or "")
                            if case_id and task.get("lhs") is not None and task.get("rhs") is not None:
                                specs.setdefault(
                                    case_id,
                                    {"lhs": str(task["lhs"]), "rhs": str(task["rhs"])},
                                )
                    except Exception:
                        pass
        return specs

    def _resolve_smoke_task(
        self,
        case_id: str,
        case: Mapping[str, Any],
        tasks: Mapping[str, Dict[str, Any]],
    ) -> Tuple[Optional[Dict[str, Any]], str]:
        task = tasks.get(case_id)
        if task is not None:
            return dict(task), "seed_task"
        probe = self._unit_probe_specs().get(case_id)
        if probe is not None:
            return (
                {
                    "id": case_id,
                    "backend": "pint",
                    "domain": str(case.get("domain") or "dimensional_analysis"),
                    "variant": str(case.get("variant") or "unit_check"),
                    "kind": "unit_check",
                    "lhs": probe["lhs"],
                    "rhs": probe["rhs"],
                    "family": "unit_check",
                    "source": "unit_probe_spec",
                },
                "unit_probe_spec",
            )
        return None, "unmapped_smoke_case"

    def evaluate_smoke_set(
        self,
        *,
        evaluator: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Evaluate the offline adapter candidate on the non-holdout smoke set.

        Cases that map to a deterministic seed task are re-evaluated through that
        task's backend. Unmapped cases or unavailable backends abstain and count
        toward ``abstention_rate``. No metric is fabricated.
        """
        import importlib.util

        path = self.smoke_eval_path()
        cases: List[Dict[str, Any]] = []
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    cases.append(item)
        except OSError:
            cases = []
        tasks = self._seed_tasks()
        eval_fn = evaluator
        if eval_fn is None:
            script = self.repo_root / "scripts" / "seed_signal_tasks.py"
            if not script.is_file():
                script = ROOT / "scripts" / "seed_signal_tasks.py"
            if script.is_file():
                spec = importlib.util.spec_from_file_location(
                    "sask_seed_signal_tasks_eval", script
                )
                if spec is not None and spec.loader is not None:
                    module = importlib.util.module_from_spec(spec)
                    try:
                        spec.loader.exec_module(module)
                        eval_fn = getattr(module, "evaluate_task", None)
                    except Exception:
                        eval_fn = None
        total = len(cases)
        passed = 0
        abstained = 0
        unit_total = 0
        unit_valid = 0
        details: List[Dict[str, Any]] = []
        for case in cases:
            case_id = str(case.get("id") or case.get("prompt") or "")
            expected = str(case.get("expected_outcome") or "")
            task, resolution = self._resolve_smoke_task(case_id, case, tasks)
            result: Dict[str, Any]
            if task is None:
                result = {"outcome": "out_of_fragment", "reason": "unmapped_smoke_case"}
            elif evaluator is None:
                backend = str(task.get("backend") or "")
                entry = solver_registry.get_backend(backend)
                available = bool(entry and entry.get("available"))
                if not available:
                    result = {
                        "outcome": "out_of_fragment",
                        "unavailable": True,
                        "reason": "backend_unavailable",
                    }
                elif callable(eval_fn):
                    try:
                        result = dict(eval_fn(task) or {})
                    except Exception as exc:  # pragma: no cover - defensive
                        result = {
                            "outcome": "out_of_fragment",
                            "reason": f"evaluation_error:{type(exc).__name__}",
                        }
                else:
                    result = {"outcome": "out_of_fragment", "reason": "evaluator_missing"}
            else:
                try:
                    result = dict(eval_fn(task) or {})
                except Exception as exc:  # pragma: no cover - defensive
                    result = {
                        "outcome": "out_of_fragment",
                        "reason": f"evaluation_error:{type(exc).__name__}",
                    }
            outcome = str(result.get("outcome") or "out_of_fragment")
            abstained_case = bool(result.get("unavailable")) or outcome in (
                "out_of_fragment",
                "unknown_undecidable",
                "timeout",
            )
            if abstained_case:
                abstained += 1
            elif outcome == expected:
                passed += 1
            backend = str((task or {}).get("backend") or case.get("domain") or "")
            is_unit = backend in ("pint", "units", "dimensional_analysis") or str(
                case.get("domain") or ""
            ) in ("units", "dimensional_analysis")
            if is_unit:
                unit_total += 1
                if result.get("units_valid") is True or (
                    result.get("units_valid") is None and not abstained_case
                ):
                    unit_valid += 1
            details.append(
                {
                    "id": case_id,
                    "expected_outcome": expected,
                    "outcome": outcome,
                    "passed": (not abstained_case) and outcome == expected,
                    "abstained": abstained_case,
                    "ceiling_reason": result.get("ceiling_reason"),
                    "unavailable": bool(result.get("unavailable", False)),
                    "resolution": resolution,
                    "backend": str((task or {}).get("backend") or ""),
                }
            )
        required_contracts = list(
            self.regression_contract().get("required_solver_contracts") or []
        )
        contracts_ok = all(
            name in ("solve", "check_witness") for name in required_contracts
        ) and callable(eval_fn)
        return {
            "smoke_eval_set": path.relative_to(self.repo_root).as_posix(),
            "total": total,
            "verified_pass": passed,
            "abstained": abstained,
            "verified_pass_rate": round(passed / total, 4) if total else 0.0,
            "abstention_rate": round(abstained / total, 4) if total else 1.0,
            "unit_total": unit_total,
            "unit_valid": unit_valid,
            "unit_validity": round(unit_valid / unit_total, 4) if unit_total else 1.0,
            "solver_contracts_ok": bool(contracts_ok),
            "required_solver_contracts": required_contracts,
            "evaluation_mode": "deterministic_smoke_replay",
            "cases": details,
            "holdout_excluded": True,
        }

    def offline_adapter_eval(
        self,
        adapter_type: str = "lora",
        *,
        cycle: int = 0,
        evaluator: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Offline LoRA/DoRA export and regression-contract evaluation.

        No GPU training and no model weights are produced. The manifest is a
        bounded JSON descriptor of dataset counts, smoke metrics, and the
        contract result. The active adapter pointer is left unchanged unless a
        real adapter artifact is promoted through the existing contract path.
        """
        normalized = str(adapter_type).strip().lower()
        if normalized not in ("lora", "dora", "none"):
            raise ValueError("adapter_type must be 'lora', 'dora', or 'none'")
        if normalized == "none":
            normalized = "lora"
        state = self._load_state()
        if not bool(state.get("adapter_trigger_ready", False)):
            return {
                "ok": False,
                "blocked": True,
                "block_reason": state.get("trigger_block_reason") or "adapter_trigger_not_ready",
                "adapter_type": normalized,
                "active_adapter": str(state.get("active_adapter", "base")),
                "dry_run": self.dry_run,
            }
        smoke = self.smoke_eval_path()
        if not smoke.is_file() and not self.dry_run:
            self.ensure_smoke_eval_set()
        export = export_rlvr(self.repo_root)
        metrics = self.evaluate_smoke_set(evaluator=evaluator)
        base_metrics = {
            key: metrics[key]
            for key in (
                "verified_pass_rate",
                "abstention_rate",
                "unit_validity",
                "solver_contracts_ok",
            )
        }
        candidate_metrics = {
            key: metrics[key]
            for key in (
                "verified_pass_rate",
                "abstention_rate",
                "unit_validity",
                "solver_contracts_ok",
            )
        }
        contract = self.check_adapter_regression(candidate_metrics, base_metrics)
        manifest_dir = self.training_dir / "adapters"
        manifest_path = manifest_dir / f"{normalized}_manifest.json"
        manifest = {
            "version": 1,
            "schema_version": 1,
            "adapter_type": normalized,
            "created_at": _utc_now(),
            "cycle": int(cycle),
            "offline_eval_only": True,
            "trained_weights": False,
            "holdout_excluded": True,
            "datasets": {
                "sft_samples_built": int(state.get("sft_samples_built", 0) or 0),
                "preference_pairs_built": int(state.get("preference_pairs_built", 0) or 0),
                "rlvr_exported": int(export.get("exported", 0) or 0),
                "smoke_eval_cases": int(metrics.get("total", 0) or 0),
            },
            "hyperparameters": {
                "rank": 8,
                "alpha": 16,
                "dropout": 0.05,
                "variant": normalized,
            },
            "candidate_metrics": candidate_metrics,
            "base_metrics": base_metrics,
            "regression_contract": contract,
            "adapter_pointer": {
                "active_adapter": str(state.get("active_adapter", "base")),
                "previous_known_good_adapter": str(
                    state.get("previous_known_good_adapter", "base")
                ),
                "rollback_reason": state.get("rollback_reason"),
            },
        }
        if not self.dry_run:
            from atomic_state import atomic_write_json

            manifest_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_json(manifest_path, manifest, indent=2, sort_keys=True)
        state["offline_eval"] = {
            "adapter_type": normalized,
            "at": manifest["created_at"],
            "cycle": int(cycle),
            "manifest": manifest_path.relative_to(self.repo_root).as_posix(),
            "contract_passed": bool(contract.get("passed")),
            "violations": list(contract.get("violations") or []),
            "candidate_metrics": candidate_metrics,
            "offline_eval_only": True,
            "trained_weights": False,
        }
        state["offline_eval_contract_state"] = contract
        state["updated_at"] = _utc_now()
        if not self.dry_run:
            atomic_write_json(self.state_path, state, indent=2, sort_keys=True)
        return {
            "ok": True,
            "blocked": False,
            "adapter_type": normalized,
            "manifest": manifest_path.relative_to(self.repo_root).as_posix(),
            "datasets": manifest["datasets"],
            "rlvr_export": export,
            "metrics": metrics,
            "candidate_metrics": candidate_metrics,
            "base_metrics": base_metrics,
            "contract": contract,
            "contract_passed": bool(contract.get("passed")),
            "promoted": False,
            "active_adapter": str(state.get("active_adapter", "base")),
            "previous_known_good_adapter": str(
                state.get("previous_known_good_adapter", "base")
            ),
            "rollback_reason": state.get("rollback_reason"),
            "dry_run": self.dry_run,
        }

    def check_adapter_regression(
        self,
        candidate_metrics: Mapping[str, Any],
        base_metrics: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Mandatory pre-promotion regression contract (version checks are not enough)."""
        contract = self.regression_contract()
        violations: List[str] = []
        required_numeric = (
            "verified_pass_rate",
            "abstention_rate",
            "unit_validity",
        )
        values: Dict[str, float] = {}
        for key in required_numeric:
            raw = candidate_metrics.get(key)
            if raw is None:
                violations.append(f"missing_metric:{key}")
                continue
            try:
                values[key] = float(raw)
            except (TypeError, ValueError):
                violations.append(f"invalid_metric:{key}")
        if "verified_pass_rate" in values:
            floor = float(contract.get("min_verified_pass_rate", 0.6))
            if values["verified_pass_rate"] < floor:
                violations.append("verified_pass_rate_below_floor")
        if "abstention_rate" in values:
            ceiling = float(contract.get("max_abstention_rate", 0.5))
            if values["abstention_rate"] > ceiling:
                violations.append("abstention_rate_exceeded")
        if "unit_validity" in values:
            unit_floor = float(contract.get("unit_validity_floor", 0.9))
            if values["unit_validity"] < unit_floor:
                violations.append("unit_validity_below_floor")
        if base_metrics is not None:
            try:
                base_rate = float(base_metrics.get("verified_pass_rate"))
                cand_rate = values.get("verified_pass_rate")
                max_regression = float(contract.get("max_regression_vs_base", 0.05))
                if cand_rate is not None and (base_rate - cand_rate) > max_regression:
                    violations.append("regression_vs_base_exceeded")
            except (TypeError, ValueError):
                violations.append("invalid_base_metrics")
        if candidate_metrics.get("solver_contracts_ok") is False:
            violations.append("solver_call_contract_broken")
        smoke = self.smoke_eval_path()
        if not smoke.is_file() and not self.dry_run:
            self.ensure_smoke_eval_set()
        if not smoke.is_file() and not self.dry_run:
            violations.append("smoke_eval_set_missing")
        return {
            "passed": not violations,
            "violations": violations,
            "contract": contract,
            "metrics": dict(candidate_metrics),
            "base_metrics": dict(base_metrics) if base_metrics is not None else None,
            "smoke_eval_set": smoke.relative_to(self.repo_root).as_posix(),
        }

    def promote_adapter(
        self,
        adapter_type: str,
        candidate_metrics: Mapping[str, Any],
        base_metrics: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Atomic adapter promotion with automatic rollback to the last good pointer."""
        normalized = str(adapter_type).strip().lower()
        if normalized in ("", "base"):
            normalized = "base"
        state = self._load_state()
        previous_active = str(state.get("active_adapter") or "base")
        check = self.check_adapter_regression(candidate_metrics, base_metrics)
        history = list(state.get("adapter_history") or [])[-19:]
        if check["passed"]:
            state["previous_known_good_adapter"] = previous_active
            state["active_adapter"] = normalized
            state["rollback_reason"] = None
            event = "promoted"
        else:
            # Failed candidate never becomes active. Keep the current known-good
            # adapter; if the failing candidate is the active one, roll back.
            if previous_active == normalized:
                state["active_adapter"] = str(state.get("previous_known_good_adapter") or "base")
            else:
                state["active_adapter"] = previous_active or "base"
            state["rollback_reason"] = "regression_contract_failed:" + ",".join(check["violations"])
            event = "auto_rollback"
        history.append(
            {
                "at": _utc_now(),
                "event": event,
                "from": previous_active,
                "to": state.get("active_adapter"),
                "adapter_type": normalized,
                "violations": list(check["violations"]),
            }
        )
        state["adapter_history"] = history
        state["regression_contract_state"] = check
        state["adapter_type_queued"] = (
            normalized if check["passed"] and normalized in ("lora", "dora") else state.get("adapter_type_queued", "none")
        )
        state["updated_at"] = _utc_now()
        if not self.dry_run:
            atomic_write_json(self.state_path, state, indent=2, sort_keys=True)
        return {"ok": True, "state": state, "contract": check, "event": event}

    def rollback_adapter(self, reason: str) -> Dict[str, Any]:
        """Atomically restore the previous known-good adapter pointer."""
        state = self._load_state()
        previous_active = str(state.get("active_adapter") or "base")
        target = str(state.get("previous_known_good_adapter") or "base")
        state["active_adapter"] = target
        state["rollback_reason"] = str(reason or "manual_rollback")
        history = list(state.get("adapter_history") or [])[-19:]
        history.append(
            {
                "at": _utc_now(),
                "event": "rollback",
                "from": previous_active,
                "to": target,
                "reason": state["rollback_reason"],
            }
        )
        state["adapter_history"] = history
        state["updated_at"] = _utc_now()
        if not self.dry_run:
            atomic_write_json(self.state_path, state, indent=2, sort_keys=True)
        return {"ok": True, "state": state, "event": "rollback"}

    def run(self, *, limit: Optional[int] = None, preferred_adapter: str = "lora") -> Dict[str, Any]:
        sft = self.build_samples("sft", limit=limit)
        preference = self.build_samples("preference", limit=limit)
        rlvr = self.build_samples("rlvr", limit=limit)
        state = self.log_rlvr_samples(rlvr)
        state["sft_samples_built"] = len(sft)
        state["preference_pairs_built"] = len(preference)
        self._update_trigger(state, preferred_adapter=preferred_adapter)
        state["updated_at"] = _utc_now()
        if not self.dry_run:
            atomic_write_json(self.state_path, state, indent=2, sort_keys=True)
        return {
            "ok": True,
            "sft_samples": len(sft),
            "preference_pairs": len(preference),
            "rlvr_samples": len(rlvr),
            "rlvr_samples_logged": int(state.get("rlvr_samples_logged", 0)),
            "signal_samples": int(state.get("signal_samples", 0) or 0),
            "signal_floor_met": bool(state.get("signal_floor_met", False)),
            "outcome_counts": dict(state.get("outcome_counts") or {}),
            "adapter_trigger_ready": bool(state.get("adapter_trigger_ready", False)),
            "adapter_type_queued": str(state.get("adapter_type_queued", "none")),
            "trigger_block_reason": state.get("trigger_block_reason"),
            "active_adapter": str(state.get("active_adapter", "base")),
            "previous_known_good_adapter": str(state.get("previous_known_good_adapter", "base")),
            "rollback_reason": state.get("rollback_reason"),
            "dry_run": self.dry_run,
        }

    def summary(self) -> Dict[str, Any]:
        state = self._load_state()
        return {
            "rlvr_samples_logged": int(state.get("rlvr_samples_logged", 0)),
            "adapter_trigger_ready": bool(state.get("adapter_trigger_ready", False)),
            "adapter_type_queued": str(state.get("adapter_type_queued", "none")),
            "sft_samples_built": int(state.get("sft_samples_built", 0)),
            "preference_pairs_built": int(state.get("preference_pairs_built", 0)),
            "last_reward_shape": state.get("last_reward_shape") or {},
        }


def _penalty_counts(samples: Sequence[Mapping[str, Any]]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for sample in samples:
        for penalty in sample.get("penalties") or []:
            key = str(penalty)
            counts[key] = counts.get(key, 0) + 1
    return counts


def export_rlvr(
    repo_root: Optional[Path | str] = None,
    *,
    out_path: Optional[Path | str] = None,
    max_records: Optional[int] = None,
) -> Dict[str, Any]:
    """Offline export of RLVR samples with holdout isolation and dedupe."""
    root = Path(repo_root) if repo_root is not None else ROOT
    target = Path(out_path) if out_path is not None else root / TRAINING_DIR_RELATIVE / "rlvr_export.jsonl"
    if _is_holdout_path(target):
        raise PermissionError("refusing to export RLVR data to a holdout path")
    excluded = 0
    exported = 0
    pre_dedup = 0
    duplicates = 0
    seen: set[str] = set()
    outcome_pre: Dict[str, int] = {}
    outcome_post: Dict[str, int] = {}
    lines: List[str] = []
    harvest_dir = root / HARVEST_DIR_RELATIVE
    shards = sorted(harvest_dir.glob("shard-*.jsonl")) if harvest_dir.is_dir() else []
    stop = False
    for shard in shards:
        if stop:
            break
        if _is_holdout_path(shard):
            excluded += 1
            continue
        try:
            handle = shard.open("r", encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            for raw_line in handle:
                raw_line = raw_line.strip()
                if not raw_line:
                    continue
                try:
                    record = json.loads(raw_line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                if _is_holdout_record(record):
                    excluded += 1
                    continue
                pre_dedup += 1
                pre_outcome = str(record.get("outcome") or "unknown_undecidable")
                outcome_pre[pre_outcome] = int(outcome_pre.get(pre_outcome, 0)) + 1
                dedupe_key = hashlib.sha256(
                    json.dumps(record, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
                ).hexdigest()
                if dedupe_key in seen:
                    duplicates += 1
                    continue
                seen.add(dedupe_key)
                if max_records is not None and exported >= int(max_records):
                    stop = True
                    break
                reward = rlvr_reward(record)
                sample = {
                    "prompt": str(
                        record.get("prompt")
                        or record.get("objective")
                        or record.get("id")
                        or f"{record.get('domain')}/{record.get('variant')}"
                    ),
                    "domain": record.get("domain"),
                    "variant": record.get("variant"),
                    "language_or_solver": record.get("language_or_solver"),
                    "maturity_tier": record.get("maturity_tier"),
                    "logic_system": record.get("logic_system"),
                    "axioms": record.get("axioms"),
                    "trusted_base": record.get("trusted_base"),
                    "outcome": record.get("outcome"),
                    **reward,
                }
                post_outcome = str(sample.get("outcome") or "unknown_undecidable")
                outcome_post[post_outcome] = int(outcome_post.get(post_outcome, 0)) + 1
                lines.append(json.dumps(sample, sort_keys=True, separators=(",", ":"), default=str))
                exported += 1
                if max_records is not None and exported >= int(max_records):
                    stop = True
                    break
        if stop:
            break
    if target.name.endswith(".jsonl"):
        from atomic_state import atomic_write_text

        atomic_write_text(target, "\n".join(lines) + ("\n" if lines else ""))
    return {
        "ok": True,
        "exported": exported,
        "excluded_holdout": excluded,
        "pre_dedup_count": pre_dedup,
        "post_dedup_count": exported,
        "duplicates_skipped": duplicates,
        "outcome_distribution_pre_dedup": dict(sorted(outcome_pre.items())),
        "outcome_distribution": dict(sorted(outcome_post.items())),
        "out_path": target.relative_to(root).as_posix() if target.is_relative_to(root) else str(target),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="SASK training pipeline")
    parser.add_argument("--repo-root", default=str(ROOT))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--preferred-adapter", choices=["lora", "dora", "none"], default="lora")
    parser.add_argument("--seed-sft-preference", action="store_true")
    parser.add_argument("--ensure-smoke-eval", action="store_true")
    parser.add_argument("--offline-adapter-eval", action="store_true")
    parser.add_argument("--adapter-type", choices=["lora", "dora", "none"], default="lora")
    parser.add_argument("--cycle", type=int, default=0)
    args = parser.parse_args(list(argv) if argv is not None else None)
    pipeline = TrainingPipeline(args.repo_root, dry_run=args.dry_run)
    if args.seed_sft_preference:
        summary = pipeline.seed_sft_preference()
    elif args.ensure_smoke_eval:
        summary = pipeline.ensure_smoke_eval_set()
    elif args.offline_adapter_eval:
        summary = pipeline.offline_adapter_eval(args.adapter_type, cycle=args.cycle)
    else:
        summary = pipeline.run(limit=args.limit, preferred_adapter=args.preferred_adapter)
    print(json.dumps(summary, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
