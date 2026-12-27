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
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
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
    args = parser.parse_args(list(argv) if argv is not None else None)
    summary = TrainingPipeline(args.repo_root, dry_run=args.dry_run).run(
        limit=args.limit, preferred_adapter=args.preferred_adapter
    )
    print(json.dumps(summary, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
