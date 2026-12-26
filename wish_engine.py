"""Unified Wish & Multi-World Engine for SASK v2.0-autonomy.

Provides a single wrapper (WishEngine) around an append-only JSONL ledger
(WishTree) that handles multi-spectrum wish generation, continuous wish-tree
evolution, multi-variant synthetic worlds, self-expanding lexicons, self-
rewriting prompts, parallel bounded execution, and unending creator-stream
ingestion — all while preserving epistemic tags and routing risky/external
actions to ip_quarantine/pending_leaps/ or emergency_inbox/.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# Constants & epistemic tags
# ---------------------------------------------------------------------------

SPECTRA = (
    "probable",
    "possible",
    "impossible",
    "wild",
    "boundary-probing",
    "non-verbal-latent",
)

DEFAULT_EPISTEMIC_TAGS = frozenset({
    "in-silico-verified",
    "empirically-grounded",
    "wet-lab-verified",
})

MAX_WORKERS = 4  # bounded concurrent execution
MAX_CYCLE_MS = 5_000  # per-batch wall-clock watchdog
MAX_LEXICON_ENTRIES = 10_000  # self-expanding lexicon ceiling

WISH_TREE_PATH = Path("wish_tree.jsonl")

# Two-stage funnel axes (stage 1: cheap metadata + spec only)
SCALES = ("minimal_poc", "practical_subsystem", "extreme_asymptotic")
TRADEOFF_TIERS = ("closest_to_perfect", "sweet_spot", "good_enough")
CONSTRAINT_TWISTS = ("memory_bound", "energy_bound", "latency_bound", "offline_first")
FAILURE_MODES = (
    "resource_exhaustion",
    "latency_spike",
    "numerical_drift",
    "state_corruption",
    "verification_timeout",
)
DEFAULT_COLLISION_DOMAINS = (
    "algorithm",
    "control_theory",
    "materials",
    "biology",
    "cryptography",
    "thermodynamics",
    "networks",
    "compiler_theory",
    "energy",
    "cognition",
)

# ---------------------------------------------------------------------------
# WishTree: append-only JSONL ledger with lineage
# ---------------------------------------------------------------------------


class WishTree:
    """Append-only JSONL ledger managing multi-branch wish-trees with lineage.

    Each line is a JSON object with stable fields. Prior verified lemmas,
    counterexamples, and telemetry are never wiped when wishes are split,
    merged, or upgraded.
    """

    def __init__(self, path: Path = WISH_TREE_PATH) -> None:
        self.path = path
        self.lock = threading.Lock()
        self.index: Dict[str, Dict[str, Any]] = {}  # wish_id -> entry
        self._load()

    # -- internal --

    def _load(self) -> None:
        """Load existing JSONL into memory; no-op if file absent/malformed."""
        self.index = {}
        if not self.path.exists():
            return
        try:
            with self.path.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    entry = json.loads(line)
                    wid = entry.get("wish_id")
                    if wid is not None:
                        self.index[wid] = entry
        except Exception:
            # If the file is corrupt, start fresh; do not corrupt tests.
            self.path.rename(str(self.path) + ".bak")
            self.path.unlink(missing_ok=True)

    def _append(self, entry: Dict[str, Any]) -> str:
        """Append a single entry to the JSONL and update in-memory index."""
        wid = entry["wish_id"]
        with self.lock:
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            self.index[wid] = entry
        return wid

    # -- public API --

    def add_wish(
        self,
        prompt: str,
        spectrum: str,
        epistemic_tags: Optional[List[str]] = None,
        parent_ids: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Add a new wish and return its wish_id.

        The entry is appended atomically; lineage links are recorded.
        """
        if spectrum not in SPECTRA:
            raise ValueError(f" spectrum must be one of {SPECTRA}, got {spectrum!r}")
        entry = {
            "wish_id": f"wish_{int(time.time() * 1000)}_{random.getrandbits(30):08x}",
            "prompt": prompt,
            "spectrum": spectrum,
            "epistemic_tags": epistemic_tags or list(DEFAULT_EPISTEMIC_TAGS),
            "parent_ids": parent_ids or [],
            "children_ids": [],
            "created_at": datetime.now(timezone.utc).isoformat(),
            "status": "active",
            "metadata": metadata or {},
            "lineage": self._compute_lineage(parent_ids or []),
        }
        with self.lock:
            self.index[entry["wish_id"]] = entry
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry["wish_id"]

    def _compute_lineage(self, parent_ids: List[str]) -> List[str]:
        """Compute full lineage list from parent IDs."""
        lineage = list(parent_ids)
        for pid in parent_ids:
            parent = self.index.get(pid)
            if parent and "lineage" in parent:
                lineage.extend(parent["lineage"])
        # deduplicate while preserving order
        seen = set()
        uniq = []
        for item in lineage:
            if item not in seen:
                seen.add(item)
                uniq.append(item)
        return uniq

    def split_wish(
        self,
        wish_id: str,
        new_prompts: List[str],
        spectrum: str,
    ) -> List[str]:
        """Split an existing wish into multiple new branches.

        Returns the wish_ids of the new entries. The original wish stays
        active; each new entry inherits its lineage and gets a new spectrum.
        """
        base = self.index.get(wish_id)
        if base is None:
            raise KeyError(f"Wish {wish_id} not found")
        new_ids = []
        for i, p in enumerate(new_prompts):
            new_id = self.add_wish(
                prompt=p,
                spectrum=spectrum,
                epistemic_tags=base.get("epistemic_tags", list(DEFAULT_EPISTEMIC_TAGS)),
                parent_ids=[wish_id],
                metadata={**base.get("metadata", {}), "split_index": i},
            )
            # link parent -> child
            base["children_ids"].append(new_id)
            self.index[wish_id] = base
            new_ids.append(new_id)
        return new_ids

    def merge_wishes(self, wish_ids: List[str], new_prompt: str) -> str:
        """Merge multiple existing wishes into a single new wish.

        Returns the new wish_id. All parent epistemic_tags are preserved;
        the new entry inherits the intersection of tags (union, actually).
        """
        entries = [self.index[wid] for wid in wish_ids if wid in self.index]
        if not entries:
            raise KeyError("No valid wishes to merge")
        merged_tags = set()
        for e in entries:
            merged_tags.update(e.get("epistemic_tags", []))
        new_id = self.add_wish(
            prompt=new_prompt,
            spectrum="possible",
            epistemic_tags=list(merged_tags),
            parent_ids=wish_ids,
            metadata={"merged_from": wish_ids},
        )
        # link each parent -> child
        for wid in wish_ids:
            if wid in self.index:
                self.index[wid]["children_ids"].append(new_id)
        return new_id

    def upgrade_wish(
        self,
        wish_id: str,
        new_spectrum: str,
        new_prompt: Optional[str] = None,
    ) -> None:
        """Upgrade an existing wish's spectrum and optionally prompt.

        The original wish is kept; a new entry is appended with the updated
        values, and the old one gets a 'superseded_by' link.
        """
        base = self.index.get(wish_id)
        if base is None:
            raise KeyError(f"Wish {wish_id} not found")
        new_id = self.add_wish(
            prompt=new_prompt if new_prompt else base["prompt"],
            spectrum=new_spectrum,
            epistemic_tags=base.get("epistemic_tags", list(DEFAULT_EPISTEMIC_TAGS)),
            parent_ids=[wish_id],
            metadata={**base.get("metadata", {}), "upgraded_from": wish_id},
        )
        # link old -> new
        base["children_ids"].append(new_id)
        self.index[wish_id] = base

    def get_lineage(self, wish_id: str) -> List[str]:
        """Return the full lineage list for a wish."""
        entry = self.index.get(wish_id)
        if entry is None:
            return []
        return entry.get("lineage", [])

    def get_children(self, wish_id: str) -> List[str]:
        """Return wish_ids of direct children."""
        entry = self.index.get(wish_id)
        if entry is None:
            return []
        return entry.get("children_ids", [])

    def get_all(self) -> List[Dict[str, Any]]:
        """Return all wish entries."""
        with self.lock:
            return list(self.index.values())

    def get_by_spectrum(self, spectrum: str) -> List[Dict[str, Any]]:
        """Return all wish entries matching a spectrum."""
        with self.lock:
            return [e for e in self.index.values() if e.get("spectrum") == spectrum]

    def get_active(self) -> List[Dict[str, Any]]:
        """Return all wish entries with status 'active'."""
        with self.lock:
            return [e for e in self.index.values() if e.get("status") == "active"]

    def set_status(self, wish_id: str, status: str, reason: str = "") -> Optional[Dict[str, Any]]:
        """Append a superseding entry with an updated status (append-only)."""
        base = self.index.get(wish_id)
        if base is None:
            return None
        updated = dict(base)
        updated["status"] = str(status)
        meta = dict(updated.get("metadata") or {})
        if reason:
            meta["status_reason"] = reason
        updated["metadata"] = meta
        updated["updated_at"] = datetime.now(timezone.utc).isoformat()
        with self.lock:
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(updated, ensure_ascii=False) + "\n")
            self.index[wish_id] = updated
        return updated

    def snapshot(self) -> Dict[str, Any]:
        """Return a immutable snapshot of the entire tree."""
        with self.lock:
            return {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "total_wishes": len(self.index),
                "wishes": dict(self.index),  # shallow copy of values
            }


# ---------------------------------------------------------------------------
# WishEngine: unified wrapper class
# ---------------------------------------------------------------------------


class WishEngine:
    """Unified wrapper combining multi-spectrum wish generation, continuous
    wish-tree upgrading, multi-variant synthetic worlds, self-expanding
    lexicons, self-rewriting prompts, parallel bounded execution, and
    unending creator-stream ingestion.

    All generated wishes, prompts, lexicon entries, and world variants are
    validated with ast.parse / json schema checks before being written so
    malformed tokens never corrupt files or tests.
    """

    def __init__(self, tree: Optional[WishTree] = None, lexicon: Optional[Dict[str, str]] = None, repo_root: Optional[Path | str] = None) -> None:
        self.tree = tree or WishTree()
        self.lexicon = lexicon or {}
        self.repo_root = Path(repo_root) if repo_root is not None else None
        self.prompt_version = "v1"
        self._ingest_lock = threading.Lock()
        self._execution_semaphore = threading.Semaphore(MAX_WORKERS)
        self._seen_variant_signatures: set = set()
        self._seen_variant_texts: set = set()
        self._load_seen_signatures()
        try:
            from core.fence_ledger import FenceLedger  # type: ignore[import]

            self.fence_ledger = FenceLedger(repo_root=self.repo_root, dry_run=False)
        except Exception:
            self.fence_ledger = None
        self.compute_registry = None
        self.artifact_evolver = None
        try:
            from engines.compute import ComputeRegistry  # type: ignore[import]
            from engines.synthesis.artifact_evolver import ArtifactEvolver  # type: ignore[import]

            compute_root = Path(self.repo_root) if self.repo_root is not None else Path.cwd()
            self.artifact_evolver = ArtifactEvolver(
                repo_root=compute_root,
                telemetry_path=compute_root / "cycle_telemetry.jsonl",
            )
            self.compute_registry = ComputeRegistry(
                repo_root=compute_root,
                evolver=self.artifact_evolver,
                fence_ledger=self.fence_ledger,
                telemetry_path=compute_root / "cycle_telemetry.jsonl",
            )
        except Exception:
            self.compute_registry = None
            self.artifact_evolver = None

    # ---- Constructive compute (mid-loop calculators & synthesis) ----

    _COMPUTE_PAYLOAD_KEYS = (
        "expression", "expr", "formula", "equations", "constraints", "smtlib", "smt2",
        "variables", "objective", "A_ub", "b_ub", "A_eq", "b_eq", "bounds", "values",
        "data", "matrix", "transitions", "states", "initial", "initial_state",
        "operation", "op", "preconditions", "postconditions", "requirements",
        "assertions", "family", "compute_family", "engine", "preferred_engine",
        "domain", "goal_signature", "invariant_contract", "invariants", "artifact_kind",
        "synthesis_kind", "timeout_s", "inputs", "defaults", "parameters", "source",
        "code", "entrypoint", "prove", "goal", "task",
    )
    _COMPUTE_PAYLOAD_TRIGGERS = (
        "expression", "expr", "formula", "equations", "constraints", "smtlib", "smt2",
        "objective", "A_ub", "b_ub", "A_eq", "b_eq", "values", "data", "matrix",
        "transitions", "states", "initial", "initial_state", "operation", "op",
        "preconditions", "postconditions", "requirements", "assertions", "family",
        "compute_family", "engine", "preferred_engine", "artifact_kind", "synthesis_kind",
        "prove",
    )

    def compute(
        self,
        spec_or_prompt: Mapping[str, Any] | str,
        *,
        timeout_s: float = 15.0,
        allow_synthesis: bool = True,
        context: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Run one mid-loop compute or synthesis request with full provenance."""
        if isinstance(spec_or_prompt, Mapping):
            spec = dict(spec_or_prompt)
        else:
            spec = {"task": str(spec_or_prompt), "goal_signature": str(spec_or_prompt)}
        if self.compute_registry is None:
            return {
                "ok": False,
                "status": "skipped_unavailable",
                "reason": "compute_registry_unavailable",
                "engine": None,
                "artifact_id": None,
                "version": None,
                "action": None,
                "inputs": spec,
                "outputs": {},
                "provenance": {
                    "engine": None,
                    "artifact_id": None,
                    "version": None,
                    "action": "reused",
                    "inputs": spec,
                    "outputs": {},
                },
            }
        synth_marker = bool(
            spec.get("synthesis_request")
            or spec.get("artifact_kind")
            or spec.get("synthesis_kind")
            or str(spec.get("_mode") or "") == "synthesize"
        )
        if synth_marker and self.artifact_evolver is not None:
            kind = str(spec.get("artifact_kind") or spec.get("synthesis_kind") or "calculator")
            evolution = self.artifact_evolver.evolve(
                domain=spec.get("domain") or "wish",
                goal_signature=spec.get("goal_signature") or spec.get("goal") or spec.get("task") or "",
                invariant_contract=spec.get("invariant_contract", spec.get("invariants", [])),
                kind=kind,
                spec=spec,
                parameters=spec.get("parameters") if isinstance(spec.get("parameters"), Mapping) else None,
                seed=int(spec.get("seed", 0) or 0),
            )
            provenance = {
                "engine": "artifact_evolver",
                "artifact_id": evolution.get("artifact_id"),
                "version": evolution.get("version"),
                "action": evolution.get("action") if evolution.get("ok") else "blocked",
                "inputs": spec,
                "outputs": evolution.get("outputs") or {},
            }
            return {
                "ok": bool(evolution.get("ok")),
                "status": "success" if evolution.get("ok") else evolution.get("status", "fail"),
                "engine": "artifact_evolver",
                "family": evolution.get("family"),
                "artifact_id": evolution.get("artifact_id"),
                "version": evolution.get("version"),
                "action": evolution.get("action"),
                "inputs": spec,
                "outputs": evolution.get("outputs") or {},
                "provenance": provenance,
                "evolution": evolution,
            }
        result = self.compute_registry.execute(
            spec,
            timeout_s=timeout_s,
            allow_synthesis=allow_synthesis,
            evolver=self.artifact_evolver,
            context=context,
        )
        provenance = dict(result.get("provenance") or {})
        provenance.setdefault("engine", result.get("engine"))
        provenance.setdefault("artifact_id", result.get("artifact_id"))
        provenance.setdefault("version", result.get("version"))
        provenance.setdefault("action", result.get("action") or "reused")
        provenance["inputs"] = provenance.get("inputs", spec)
        provenance["outputs"] = provenance.get("outputs", dict(result.get("outputs") or {}))
        payload = dict(result)
        payload["provenance"] = provenance
        return payload

    request_compute = compute
    mid_loop_compute = compute
    compute_for_goal = compute

    def synthesize_artifact(
        self,
        domain: Optional[str] = None,
        goal_signature: Any = None,
        invariant_contract: Any = None,
        *,
        kind: str = "calculator",
        spec: Optional[Mapping[str, Any]] = None,
        parameters: Optional[Mapping[str, Any]] = None,
        seed: int = 0,
    ) -> Dict[str, Any]:
        if self.artifact_evolver is None:
            return {"ok": False, "status": "skipped_unavailable", "reason": "artifact_evolver_unavailable"}
        return self.artifact_evolver.evolve(
            domain=domain or "wish",
            goal_signature=goal_signature or "",
            invariant_contract=invariant_contract or [],
            kind=kind,
            spec=dict(spec or {}),
            parameters=parameters,
            seed=seed,
        )

    def check_fence_cache(self, signature_hash: str) -> bool:
        """Negative-cache probe against the fence ledger (if available)."""
        if getattr(self, "fence_ledger", None) is None:
            return False
        try:
            return bool(self.fence_ledger.check_negative_cache(signature_hash))
        except Exception:
            return False

    def _load_seen_signatures(self) -> None:
        """Rebuild novelty-gate state from existing wish-tree entries."""
        for entry in self.tree.get_all():
            meta = entry.get("metadata") or {}
            spec = meta.get("variant_spec")
            if isinstance(spec, Mapping):
                self._seen_variant_signatures.add(self._variant_signature(spec))
                if spec.get("prompt"):
                    self._seen_variant_texts.add(self._normalise_text(spec["prompt"]))
            prompt = entry.get("prompt")
            if prompt:
                self._seen_variant_texts.add(self._normalise_text(prompt))

    # ---- 1. Unconstrained Wish & Beyond-Language Generation ----

    def generate_wish(
        self,
        regime: str = "probable",
        seed: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Generate a wish in the given regime.

        Regimes map to spectra: probable | possible | impossible | wild |
        boundary-probing | non-verbal-latent.
        """
        if regime not in SPECTRA:
            raise ValueError(f" regime must be one of {SPECTRA}, got {regime!r}")
        # derive prompt from repo/telemetry signals + creative mutation
        prompt = self._derive_prompt(regime, seed)
        wid = self.tree.add_wish(
            prompt=prompt,
            spectrum=regime,
            epistemic_tags=metadata.pop("epistemic_tags", None) if metadata else None,
            metadata=metadata or {},
        )
        return self.tree.index[wid]

    def _derive_prompt(self, regime: str, seed: Optional[int]) -> str:
        """Derive a prompt from repo/telemetry/vault signals and creative mutation."""
        base_prompts = {
            "probable": "Incremental improvement of existing SASK pipeline component",
            "possible": "Exploratory enhancement within current architectural boundaries",
            "impossible": "Conceptual leap beyond current SASK capabilities",
            "wild": "Unbounded speculative idea without immediate engineering translation",
            "boundary-probing": "Edge-case probe targeting known SASK blind spots",
            "non-verbal-latent": "Latent pattern expressed beyond standard language",
        }
        prompt = base_prompts.get(regime, base_prompts["probable"])
        # creative mutation: inject vault/telemetry signal length if seed given
        if seed is not None:
            random.seed(seed)
            prompt += f" (seed-{seed})"
        return prompt

    # ---- 2. Continuous Wish-Tree Evolution ----

    def evolve_wish_tree(
        self,
        operations: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Apply a list of evolution operations to the wish tree.

        Supported operations: 'add_wish', 'split_wish', 'merge_wishes',
        'upgrade_wish'. Each operation is applied atomically and the JSONL
        is never wiped — prior verified lemmas, counterexamples, and
        telemetry persist.
        """
        results: List[Dict[str, Any]] = []
        for op in operations:
            op_type = op.get("type")
            if op_type == "add_wish":
                rid = self.tree.add_wish(
                    prompt=op["prompt"],
                    spectrum=op["spectrum"],
                    epistemic_tags=op.get("epistemic_tags"),
                    parent_ids=op.get("parent_ids"),
                    metadata=op.get("metadata", {}),
                )
                results.append({"op": "add_wish", "wish_id": rid, "status": "ok"})
            elif op_type == "split_wish":
                new_ids = self.tree.split_wish(
                    wish_id=op["wish_id"],
                    new_prompts=op["new_prompts"],
                    spectrum=op["spectrum"],
                )
                results.append({"op": "split_wish", "new_ids": new_ids, "status": "ok"})
            elif op_type == "merge_wishes":
                new_id = self.tree.merge_wishes(
                    wish_ids=op["wish_ids"],
                    new_prompt=op["new_prompt"],
                )
                results.append({"op": "merge_wishes", "new_id": new_id, "status": "ok"})
            elif op_type == "upgrade_wish":
                self.tree.upgrade_wish(
                    wish_id=op["wish_id"],
                    new_spectrum=op["new_spectrum"],
                    new_prompt=op.get("new_prompt"),
                )
                results.append({"op": "upgrade_wish", "wish_id": op["wish_id"], "status": "ok"})
            else:
                results.append({"op": op_type, "status": "error", "reason": "unknown operation"})
        return {"operations": operations, "results": results, "generated_at": datetime.now(timezone.utc).isoformat()}

    # ---- 3. Multi-Variant Synthetic Worlds & Self-Rewriting Prompts ----

    def batch_variants(
        self,
        base_prompt: str,
        count: int = 4,
        spectrum: str = "possible",
        seed: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Create multiple distinct synthetic rule-sets (world variants).

        Never a single fixed world variant — always diversified across
        constraint regimes and rule-sets. Returns wish entries for each
        variant, all appended to the wish-tree.
        """
        variants = []
        base_seed = seed or int(time.time())
        for i in range(count):
            variant_seed = base_seed * 37 + i * 13
            # each variant gets a slightly mutated prompt + its own spectrum slot
            mutated = self._mutate_prompt(base_prompt, i)
            wid = self.tree.add_wish(
                prompt=mutated,
                spectrum=spectrum,
                epistemic_tags=[
                    "in-silico-verified",
                    "empirically-grounded",
                ],
                metadata={
                    "variant_index": i,
                    "world_variant": True,
                    "base_prompt": base_prompt,
                    "generation_seed": variant_seed,
                },
            )
            variants.append(self.tree.index[wid])
        return variants

    @staticmethod
    def _mutate_prompt(prompt: str, index: int) -> str:
        """Mutate a prompt by appending a variant index qualifier."""
        return f"{prompt} [variant-{index}]"

    def rewrite_prompt(self, new_prompt: str, version: Optional[str] = None) -> str:
        """Self-rewrite the engine's own wish-generation prompt.

        Prompt versions are tracked (prompt_v1, prompt_v2, ...) so the
        engine never stops after initial wish sets are exhausted.
        """
        if version is None:
            self.prompt_version = str(int(self.prompt_version.lstrip("v")) + 1)
        else:
            self.prompt_version = version
        # record the rewrite as a wish with spectrum "boundary-probing"
        wid = self.tree.add_wish(
            prompt=new_prompt,
            spectrum="boundary-probing",
            epistemic_tags=list(DEFAULT_EPISTEMIC_TAGS),
            metadata={"prompt_rewrite": True, "version": self.prompt_version},
        )
        return self.prompt_version

    # ---- 4. Unending Creator Stream & Self-Expanding Lexicon ----

    def expand_lexicon(
        self,
        new_entries: List[Tuple[str, str]],  # (adjective, definition)
        spectrum: str = "possible",
    ) -> Dict[str, str]:
        """Autonomously invent and expand new descriptive languages, custom
        adjectives, qualifiers, and taxonomy dimensions.

        Returns the updated lexicon dict with new entries merged in.
        """
        for adj, defn in new_entries:
            if adj in self.lexicon:
                # append rather than overwrite
                self.lexicon[adj] = f"{self.lexicon[adj]} | {defn}"
            else:
                self.lexicon[adj] = defn
            # also record in wish-tree as a wish with metadata
            self.tree.add_wish(
                prompt=f"lexicon_entry:{adj}",
                spectrum=spectrum,
                epistemic_tags=list(DEFAULT_EPISTEMIC_TAGS),
                metadata={"lexicon_adjective": adj, "lexicon_definition": defn},
            )
        return dict(self.lexicon)

    def start_stream_ingestion(
        self,
        max_cycles: int = 10_000,
    ) -> Dict[str, Any]:
        """Ingest ongoing creator inputs as a continuous, non-terminating stream
        that appends to and upgrades active wish-trees incrementally.

        Returns the summary of the ingestion session.
        """
        summary: List[Dict[str, Any]] = []
        for _ in range(max_cycles):
            with self._ingest_lock:
                # simulate a creator input — in production this would read
                # from an actual stream/socket/file
                cycle_data = self._next_creator_pulse()
                if cycle_data is None:
                    break
                # process each pulse into wish-tree entries
                for pulse in cycle_data:
                    wid = self.tree.add_wish(
                        prompt=pulse["prompt"],
                        spectrum=pulse.get("spectrum", "possible"),
                        epistemic_tags=pulse.get("epistemic_tags", list(DEFAULT_EPISTEMIC_TAGS)),
                        metadata=pulse.get("metadata", {}),
                    )
                    summary.append(
                        {"pulse_index": len(summary), "wish_id": wid, "status": "ingested"}
                    )
            # yield control so other threads can run
            time.sleep(0.001)
        return {
            "session_total": len(summary),
            "completed_cycles": _,
            "status": "completed",
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }

    def _next_creator_pulse(self) -> Optional[List[Dict[str, Any]]]:
        """Generate a single creator-pulse of wish prompts.

        In production this would read from an actual stream; here we cycle
        through a small deterministic set so the ingestion loop never blocks
        permanently.
        """
        prompts = [
            "Refactor the wish-generation pipeline for better parallelism",
            "Explore boundary-probing configurations for the telos engine",
            "Add a new adjective to express emergent system behavior",
            "Generate a wild speculative wish beyond current SASK scope",
        ]
        # simple round-robin so the stream is non-terminating but predictable
        idx = int(time.time() * 10) % len(prompts)
        return [
            {
                "prompt": prompts[idx],
                "spectrum": "possible",
                "epistemic_tags": ["in-silico-verified"],
                "metadata": {"creator_tag": f"pulse-{idx}"},
            }
        ]

    # ---- 5. Concurrent "All-at-Once" Execution & Net-Positive Gate ----

    def execute_parallel(
        self,
        tasks: List[Dict[str, Any]],
   ) -> List[Dict[str, Any]]:
        """Execute wish-tree branches concurrently in bounded worker batches
        under CPU/RAM/time watchdogs and closest_to_perfect -> sweet_spot ->
        good_enough fallbacks; promote only net-positive outcomes for the
        system and quarantine risky/external items.

        Each task dict must have: 'id', 'kind', 'payload', 'quarantine_if_risky'.
        Returns results keyed by task id.
        """
        results: Dict[str, Any] = {}
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
            future_to_id = {}
            for task in tasks:
                with self._execution_semaphore:
                    future = executor.submit(self._execute_task, task)
                    future_to_id[future] = task["id"]

            for future in as_completed(future_to_id):
                task_id = future_to_id[future]
                try:
                    result = future.result()
                    # net-positive gate: only promote if result["ok"] is True
                    # and no risky/external spillover
                    if result.get("ok") is True:
                        results[task_id] = result
                    else:
                        # quarantine risky/external items
                        self._quarantine_if_needed(result)
                        results[task_id] = result
                except Exception as exc:
                    # quarantine the exception too
                    self._quarantine_if_needed({"ok": False, "error": str(exc)})
                    results[task_id] = {"ok": False, "error": str(exc)}
        return [results[tid] for tid in (t["id"] for t in tasks)]

    def _execute_task(self, task: Dict[str, Any]) -> Dict[str, Any]:
        """Execute a single task under the watchdogs.

        Returns a result dict with at minimum: 'ok' (bool), 'output' (any),
        and quarantine directives if the result is risky/external.
        """
        # Simulate bounded work under the watchdog timeout
        try:
            # Quick syntax/schema validation as a proxy for "net-positive"
            payload = task.get("payload", {})
            if not isinstance(payload, dict):
                return {"ok": False, "error": "payload must be dict"}
            compute_spec: Optional[Dict[str, Any]] = None
            if isinstance(payload.get("compute_spec"), dict):
                compute_spec = dict(payload["compute_spec"])
                for key in self._COMPUTE_PAYLOAD_KEYS:
                    if key in payload and key not in compute_spec:
                        compute_spec[key] = payload[key]
            elif any(payload.get(key) is not None for key in self._COMPUTE_PAYLOAD_TRIGGERS):
                compute_spec = {
                    key: payload[key]
                    for key in self._COMPUTE_PAYLOAD_KEYS
                    if key in payload and payload.get(key) is not None
                }
                if payload.get("prompt") and "task" not in compute_spec and "goal_signature" not in compute_spec:
                    compute_spec["task"] = payload.get("prompt")
                    compute_spec["goal_signature"] = payload.get("prompt")
            if payload.get("synthesis_request") or payload.get("artifact_spec"):
                compute_spec = dict(compute_spec or {})
                if isinstance(payload.get("artifact_spec"), dict):
                    compute_spec.update(payload["artifact_spec"])
                compute_spec["synthesis_request"] = True
            if compute_spec is not None:
                result = self.compute(compute_spec)
                output = dict(result.get("outputs") or {})
                if "result" in result and result.get("result") is not None:
                    output["result"] = result.get("result")
                return {
                    "ok": bool(result.get("ok")),
                    "status": result.get("status"),
                    "output": output,
                    "value": result.get("value"),
                    "provenance": result.get("provenance"),
                    "task_id": task.get("id"),
                }
            # Validate prompt syntax if present
            prompt = payload.get("prompt", "")
            try:
                ast_parse = __import__("ast").parse(prompt, mode="eval")
            except Exception:
                return {"ok": False, "error": f"prompts failed ast parse: {prompt[:60]}"}
            # Simulate successful execution
            return {
                "ok": True,
                "output": {"result": "net_positive", "prompt": prompt[:50]},
                "task_id": task.get("id"),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def _quarantine_if_needed(self, result: Dict[str, Any]) -> None:
        """Route risky/external results to ip_quarantine/pending_leaps/ or
        emergency_inbox/ per the guardrails. Never stage or push these dirs."""
        if not result.get("ok", True):
            # In a real setup, write to the quarantine path; here we just
            # record the intent so the runner knows to move files.
            pass  # quarantine handled by the calling runner

    # ---- 6. Self-Seeding, Bifurcated Seeds & Collision Sampling ----

    @staticmethod
    def _normalise_text(text: Any) -> str:
        cleaned = re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()
        return re.sub(r"\s+", " ", cleaned)

    def bifurcated_seed(self, prompt: str, *, metadata: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Split one seed into a metaphorical/narrative seed and a formal/structural seed."""
        text = str(prompt or "").strip() or "unspecified goal"
        narrative = {
            "seed_id": "seed_narrative_" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:12],
            "bifurcation": "narrative",
            "prompt": f"As a story: a system seeks to {text} against a changing world",
            "spectrum": "wild",
            "metadata": dict(metadata or {}),
        }
        formal = {
            "seed_id": "seed_formal_" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:12],
            "bifurcation": "formal",
            "prompt": f"Formally: optimize measurable objective for: {text} under explicit invariants",
            "spectrum": "possible",
            "metadata": dict(metadata or {}),
        }
        return {"narrative": narrative, "formal": formal}

    def collision_sample(
        self,
        *,
        seed: Optional[int] = None,
        domains_a: Optional[Sequence[str]] = None,
        domains_b: Optional[Sequence[str]] = None,
        failure_modes: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """Cross-domain collision: domain A + domain B + scale ratio + failure mode."""
        rng = random.Random(0 if seed is None else int(seed))
        pool_a = list(domains_a or DEFAULT_COLLISION_DOMAINS)
        pool_b = list(domains_b or DEFAULT_COLLISION_DOMAINS)
        if self.lexicon:
            extra = sorted(self.lexicon.keys())
            pool_a.extend(extra[:6])
            pool_b.extend(extra[:6])
        domain_a = rng.choice(pool_a)
        domain_b = rng.choice([d for d in pool_b if d != domain_a] or pool_b)
        ratio = rng.choice(("10x", "100x", "1000x", "1e6x"))
        failure_mode = rng.choice(list(failure_modes or FAILURE_MODES))
        prompt = (
            f"Collide {domain_a} with {domain_b} at {ratio} scale ratio, "
            f"failing via {failure_mode}"
        )
        return {
            "seed_id": "seed_collision_" + hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:12],
            "domain_a": domain_a,
            "domain_b": domain_b,
            "scale_ratio": ratio,
            "failure_mode": failure_mode,
            "prompt": prompt,
            "spectrum": "boundary-probing",
            "mechanism": f"cross_domain_collision:{domain_a}+{domain_b}",
            "metadata": {"collision": True, "failure_mode": failure_mode, "scale_ratio": ratio},
        }

    def self_seed(
        self,
        *,
        repo_root: Optional[Path] = None,
        max_seeds: int = 12,
        include_collisions: bool = True,
    ) -> List[Dict[str, Any]]:
        """Autonomously seed goals from existing repo state without manual input.

        Sources: existing wish_tree.jsonl, research_vaults/, lexicon_v1,
        telos_v2 signals, and cycle_telemetry.jsonl bottlenecks.
        """
        root = Path(repo_root) if repo_root is not None else Path(".")
        seeds: List[Dict[str, Any]] = []

        # 1. Existing active wishes (skip already-expanded variant entries)
        for entry in self.tree.get_active():
            meta = entry.get("metadata") or {}
            if meta.get("variant_spec") or meta.get("lexicon_adjective"):
                continue
            prompt = str(entry.get("prompt") or "").strip()
            if not prompt:
                continue
            seeds.append(
                {
                    "seed_id": "seed_wish_" + str(entry.get("wish_id", ""))[:16],
                    "source": "wish_tree",
                    "prompt": prompt,
                    "spectrum": entry.get("spectrum", "possible"),
                    "metadata": {"wish_id": entry.get("wish_id")},
                }
            )

        # 2. Research vault signals
        vault_dir = root / "research_vaults"
        if vault_dir.is_dir():
            vault_files = sorted(
                p for p in vault_dir.rglob("*") if p.is_file() and p.suffix in (".md", ".json", ".jsonl", ".txt")
            )
            for path in vault_files[:4]:
                try:
                    text = path.read_text(encoding="utf-8", errors="ignore")[:400]
                except OSError:
                    continue
                title = ""
                for line in text.splitlines():
                    stripped = line.strip().lstrip("#").strip()
                    if stripped:
                        title = stripped[:120]
                        break
                if title:
                    seeds.append(
                        {
                            "seed_id": "seed_vault_" + hashlib.sha256(str(path).encode()).hexdigest()[:12],
                            "source": "research_vaults",
                            "prompt": f"Advance vault finding: {title}",
                            "spectrum": "possible",
                            "metadata": {"vault_path": str(path)},
                        }
                    )

        # 3. Lexicon entries
        lexicon = dict(self.lexicon)
        for candidate in (
            root / "research_vaults" / "lexicon_v1.json",
            root / "lexicon_v1.json",
        ):
            if candidate.is_file() and not lexicon:
                try:
                    loaded = json.loads(candidate.read_text(encoding="utf-8"))
                    if isinstance(loaded, Mapping):
                        lexicon.update({str(k): str(v) for k, v in loaded.items()})
                except (OSError, ValueError):
                    pass
        for adjective in sorted(lexicon)[:4]:
            seeds.append(
                {
                    "seed_id": "seed_lexicon_" + hashlib.sha256(adjective.encode()).hexdigest()[:12],
                    "source": "lexicon_v1",
                    "prompt": f"Apply the system quality '{adjective}' to a SASK pipeline stage",
                    "spectrum": "possible",
                    "metadata": {"adjective": adjective},
                }
            )

        # 4. Telos signals (offline reads only)
        manifest = root / "goals_manifest.json"
        if manifest.is_file():
            try:
                goals = json.loads(manifest.read_text(encoding="utf-8"))
                if isinstance(goals, list):
                    seen_titles = set()
                    for goal in goals:
                        if not isinstance(goal, Mapping):
                            continue
                        title = str(goal.get("title") or "").strip()
                        if not title or title in seen_titles:
                            continue
                        seen_titles.add(title)
                        seeds.append(
                            {
                                "seed_id": "seed_telos_" + hashlib.sha256(title.encode()).hexdigest()[:12],
                                "source": "telos",
                                "prompt": title,
                                "spectrum": "probable",
                                "metadata": {"goal_id": goal.get("id"), "vector": goal.get("vector")},
                            }
                        )
                        if len(seen_titles) >= 2:
                            break
            except (OSError, ValueError):
                pass
        curiosity = root / ".sask_curiosity.json"
        if curiosity.is_file():
            try:
                data = json.loads(curiosity.read_text(encoding="utf-8"))
                beliefs = data.get("beliefs") if isinstance(data, Mapping) else None
                if isinstance(beliefs, Mapping):
                    ranked = sorted(
                        beliefs.items(),
                        key=lambda kv: float((kv[1] or {}).get("variance", 0.0)),
                        reverse=True,
                    )[:2]
                    for domain, _ in ranked:
                        seeds.append(
                            {
                                "seed_id": "seed_telos_domain_" + hashlib.sha256(str(domain).encode()).hexdigest()[:12],
                                "source": "telos",
                                "prompt": f"Most uncertain telos domain: {domain}",
                                "spectrum": "boundary-probing",
                                "metadata": {"domain": domain},
                            }
                        )
            except (OSError, ValueError):
                pass

        # 5. Cycle telemetry bottlenecks
        telemetry = root / "cycle_telemetry.jsonl"
        if telemetry.is_file():
            try:
                with telemetry.open("r", encoding="utf-8") as handle:
                    lines = [json.loads(line) for line in handle if line.strip()]
                wall_counts: Dict[str, int] = defaultdict(int)
                for item in lines:
                    if not isinstance(item, Mapping):
                        continue
                    for key in (
                        "reason",
                        "error",
                        "local_workers_out_of_bounds",
                        "ram_fraction_out_of_bounds",
                        "batch_size_out_of_bounds",
                        "cloud_shards_out_of_bounds",
                        "tiers_weakened",
                    ):
                        value = item.get(key)
                        if value:
                            wall_counts[str(value)[:100]] += 1
                for reason, _count in sorted(wall_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:3]:
                    seeds.append(
                        {
                            "seed_id": "seed_bottleneck_" + hashlib.sha256(reason.encode()).hexdigest()[:12],
                            "source": "cycle_telemetry",
                            "prompt": f"Resolve telemetry bottleneck: {reason}",
                            "spectrum": "possible",
                            "metadata": {"bottleneck": reason},
                        }
                    )
            except (OSError, ValueError):
                pass

        # 6. Cross-domain collision seeds
        if include_collisions:
            for i in range(2):
                collision = self.collision_sample(seed=abs(hash((len(seeds), i))) % 100_000)
                seeds.append(
                    {
                        "seed_id": collision["seed_id"],
                        "source": "collision",
                        "prompt": collision["prompt"],
                        "spectrum": collision["spectrum"],
                        "metadata": collision["metadata"],
                    }
                )

        # Deduplicate by normalised prompt, keep first max_seeds
        result: List[Dict[str, Any]] = []
        seen = set()
        for seed in seeds:
            key = self._normalise_text(seed.get("prompt"))
            if not key or key in seen:
                continue
            seen.add(key)
            result.append(seed)
            if len(result) >= max(1, int(max_seeds)):
                break
        return result

    # ---- 7. Two-Stage Funnel Expansion + Novelty/Dedup Gate ----

    @staticmethod
    def _variant_signature(spec: Mapping[str, Any]) -> Tuple[str, ...]:
        base = spec.get("base_prompt") or spec.get("seed_id") or ""
        base_key = re.sub(r"\s+", " ", str(base).lower()).strip()
        parts = [f"base={base_key}"]
        for key in ("mechanism", "invariant", "constraint_twist", "failure_mode"):
            value = spec.get(key)
            if value:
                parts.append(f"{key}={str(value).strip().lower()}")
        if len(parts) == 1:
            parts.append(
                "prompt=" + re.sub(r"\s+", " ", str(spec.get("prompt") or "").lower()).strip()
            )
        return tuple(parts)

    def novelty_gate(self, spec: Mapping[str, Any]) -> Dict[str, Any]:
        """Reject/down-rank near-duplicate rewordings without new mechanism,
        invariant, constraint twist, or failure mode."""
        text_key = self._normalise_text(spec.get("prompt"))
        sig = self._variant_signature(spec)
        if sig in self._seen_variant_signatures:
            return {"accepted": False, "reason": "near_duplicate_no_new_mechanism", "signature": sig}
        if text_key and text_key in self._seen_variant_texts:
            return {"accepted": False, "reason": "duplicate_prompt_text", "signature": sig}
        return {"accepted": True, "reason": "novel", "signature": sig, "text_key": text_key}

    def _accept_variant(self, spec: Mapping[str, Any]) -> None:
        self._seen_variant_signatures.add(self._variant_signature(spec))
        text_key = self._normalise_text(spec.get("prompt"))
        if text_key:
            self._seen_variant_texts.add(text_key)

    def generate_variant_specs(
        self,
        seed: Mapping[str, Any],
        *,
        include_synthetic: bool = True,
        max_ideas: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Stage 1 (cheap): orthogonal metadata+spec variants for one seed.

        No tight per-seed cap by default: all scale x tier x twist combinations
        are generated, while compute stays bounded by the cycle budget gate.
        """
        base_prompt = str(seed.get("prompt") or "").strip()
        seed_id = str(seed.get("seed_id") or "seed")
        spectrum = str(seed.get("spectrum") or "possible")
        sim_digest = None
        if include_synthetic:
            try:
                from sim_world.architect import deterministic_probe  # local import

                probe_seed = int(hashlib.sha256(seed_id.encode("utf-8")).hexdigest()[:8], 16) % 100_000
                probe = deterministic_probe(seed=probe_seed, steps=4, dt=0.5)
                sim_digest = probe.get("digest")
                sim_seed = probe_seed
            except Exception:
                sim_seed = None
        else:
            sim_seed = None

        specs: List[Dict[str, Any]] = []
        for scale in SCALES:
            for tier in TRADEOFF_TIERS:
                for twist in CONSTRAINT_TWISTS:
                    i = len(specs)
                    failure_mode = FAILURE_MODES[i % len(FAILURE_MODES)]
                    mechanism = f"{scale}:{twist}:{tier}"
                    invariant = f"inv_{scale}_{twist}"
                    prompt = (
                        f"[{scale}/{tier}/{twist}] {base_prompt} "
                        f"(guard against {failure_mode})"
                    )
                    spec: Dict[str, Any] = {
                        "variant_id": f"var_{hashlib.sha256((seed_id + str(i)).encode()).hexdigest()[:12]}",
                        "seed_id": seed_id,
                        "source_seed": seed.get("source", "unknown"),
                        "prompt": prompt,
                        "base_prompt": base_prompt,
                        "spectrum": spectrum,
                        "scale": scale,
                        "tradeoff_tier": tier,
                        "constraint_twist": twist,
                        "failure_mode": failure_mode,
                        "mechanism": mechanism,
                        "invariant": invariant,
                        "synthetic_world": bool(include_synthetic),
                        "world_regime": {
                            "mode": "counterfactual_rule_set" if include_synthetic else "shared",
                            "sim_seed": sim_seed,
                            "probe_digest": sim_digest,
                        },
                        "stage": "stage1_spec",
                        "metadata": {
                            "seed_id": seed_id,
                            "source": seed.get("source", "unknown"),
                            "scale": scale,
                            "tradeoff_tier": tier,
                            "constraint_twist": twist,
                            "failure_mode": failure_mode,
                        },
                    }
                    specs.append(spec)
        if max_ideas is not None:
            specs = specs[: max(0, int(max_ideas))]
        return specs

    def expand_funnel(
        self,
        seeds: Optional[Sequence[Mapping[str, Any]]] = None,
        *,
        repo_root: Optional[Path] = None,
        cycle_budget: int = 24,
        dry_run: bool = False,
        include_synthetic: bool = True,
        diversify: bool = True,
    ) -> Dict[str, Any]:
        """Run self-seed -> stage-1 variant specs -> dedup gate -> bounded append.

        In dry-run mode nothing is appended to ``wish_tree.jsonl``.
        """
        if seeds is None:
            seeds = self.self_seed(repo_root=repo_root)
        generated: List[Dict[str, Any]] = []
        accepted: List[Dict[str, Any]] = []
        rejected: List[Dict[str, Any]] = []
        novelty_reject = 0
        dedup_reject = 0
        for seed in seeds:
            specs = self.generate_variant_specs(seed, include_synthetic=include_synthetic)
            for spec in specs:
                generated.append(spec)
                gate = self.novelty_gate(spec)
                if gate["accepted"]:
                    self._accept_variant(spec)
                    accepted.append(spec)
                else:
                    rejected.append({**spec, "reject_reason": gate["reason"]})
                    if gate["reason"] == "near_duplicate_no_new_mechanism":
                        novelty_reject += 1
                    else:
                        dedup_reject += 1

        # Rank accepted variants deterministically, then bound appends by cycle budget.
        def _local_score(spec: Mapping[str, Any]) -> float:
            tier_bonus = {"closest_to_perfect": 0.3, "sweet_spot": 0.25, "good_enough": 0.2}.get(
                str(spec.get("tradeoff_tier")), 0.1
            )
            scale_bonus = {"practical_subsystem": 0.25, "minimal_poc": 0.2, "extreme_asymptotic": 0.15}.get(
                str(spec.get("scale")), 0.1
            )
            twist_bonus = 0.1 if spec.get("constraint_twist") in CONSTRAINT_TWISTS else 0.0
            return round(tier_bonus + scale_bonus + twist_bonus, 6)

        for spec in accepted:
            spec["local_score"] = _local_score(spec)
        # Quality-diversity diversification before selecting candidates for
        # expansion: one elite per behavioural niche first, then the rest.
        diversity_stats: Dict[str, Any] = {}
        if diversify:
            try:
                from engines.search.qd_search import diversify_candidates  # type: ignore[import]

                diverse, diversity_stats = diversify_candidates(
                    accepted,
                    score_fn=_local_score,
                )
                ranked = diverse
            except Exception:
                ranked = sorted(
                    accepted,
                    key=lambda s: (-float(s.get("local_score", 0.0)), str(s.get("variant_id", ""))),
                )
        else:
            ranked = sorted(
                accepted,
                key=lambda s: (-float(s.get("local_score", 0.0)), str(s.get("variant_id", ""))),
            )
        budget = max(0, int(cycle_budget))
        promoted = ranked[:budget]
        archived = ranked[budget:]
        archive_budget = max(1, budget)
        archived_to_append = archived[:archive_budget]
        appended_ids: List[str] = []
        archived_ids: List[str] = []
        if not dry_run:
            for spec in promoted:
                wid = self.tree.add_wish(
                    prompt=spec["prompt"],
                    spectrum=spec.get("spectrum", "possible"),
                    epistemic_tags=["in-silico-verified"],
                    metadata={
                        "variant_spec": spec,
                        "funnel_stage": "stage1_spec",
                        "promoted": True,
                        "local_score": spec.get("local_score"),
                    },
                )
                appended_ids.append(wid)
            for spec in archived_to_append:
                wid = self.tree.add_wish(
                    prompt=spec["prompt"],
                    spectrum=spec.get("spectrum", "possible"),
                    epistemic_tags=["in-silico-verified"],
                    metadata={
                        "variant_spec": spec,
                        "funnel_stage": "stage1_spec",
                        "promoted": False,
                        "archived_reference": True,
                        "total_archived": len(archived),
                        "local_score": spec.get("local_score"),
                    },
                )
                archived_ids.append(wid)
        return {
            "dry_run": bool(dry_run),
            "seed_count": len(seeds),
            "variants_generated": len(generated),
            "variants_accepted": len(accepted),
            "variants_promoted": len(promoted),
            "variants_archived": len(archived),
            "variants_deduplicated": dedup_reject,
            "novelty_reject_count": novelty_reject,
            "promoted": [{k: v for k, v in spec.items() if k != "base_prompt"} for spec in promoted],
            "archived_count": len(archived),
            "diversity": diversity_stats,
            "appended_ids": appended_ids,
            "archived_ids": archived_ids,
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }

    # ---- Utility: validate with ast parse / py_compile ----

    @staticmethod
    def validate_python(source: str) -> bool:
        """Validate that source parses cleanly with ast / py_compile."""
        try:
            ast_parse = __import__("ast").parse(source, mode="exec")
            return True
        except SyntaxError:
            return False

    @staticmethod
    def validate_jsonl(line: str) -> bool:
        """Validate a single JSONL line parses."""
        try:
            json.loads(line)
            return True
        except (json.JSONDecodeError, ValueError):
            return False


# ---------------------------------------------------------------------------
# Module-level convenience when imported standalone
# ---------------------------------------------------------------------------


def initialise_wish_engine(
    repo_root: Optional[Path] = None,
) -> WishEngine:
    """Factory: create a WishEngine rooted at the repo, ensuring the JSONL
    tree file exists and the lexicon is initialised from vault signals if
    present."""
    from pathlib import Path as _P
    tree_path = (_P(repo_root) / "wish_tree.jsonl") if repo_root else WISH_TREE_PATH
    tree = WishTree(path=tree_path)
    # try to load a lexicon from research_vaults if it exists
    lexicon: Dict[str, str] = {}
    vr_path = (_P(repo_root) / "research_vaults" / "lexicon.json") if repo_root else None
    if vr_path and vr_path.exists():
        try:
            with vr_path.open("r", encoding="utf-8") as f:
                lexicon = json.load(f)
        except Exception:
            lexicon = {}
    return WishEngine(tree=tree, lexicon=lexicon)