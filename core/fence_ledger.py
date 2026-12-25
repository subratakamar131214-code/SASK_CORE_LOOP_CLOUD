"""Persistent Fence Ledger & Negative Cache for SASK v2.0-autonomy.

All ``boundary_or_no_go`` decisions are recorded in an append‑safe JSONL ledger
so that every downstream consumer can treat the fence as an active zero‑compute
anti‑repeat guard, a structured decomposer, and a claim‑level splitter rather
than an idle dead end.

The ledger lives at ``state/fence_ledger.jsonl`` (or beside the repo's
existing ``state/`` directory) and mirrors the project's telemetry style
(``cycle_telemetry.jsonl``).

Typical use:
    from core.fence_ledger import FenceLedger
    ledger = FenceLedger(repo_root=Path("."))
    entry = ledger.record_boundary(
        blocking_principle="conservation/thermodynamic law",
        signature_hash="<sha256 of normalized framing>",
        source_module="compiler/fiction_to_engineering.py",
        status="locked",
        value_tier="high",
        parent_wish_id="wish_abc123",
        linked_proxy_ids=["proxy_1","proxy_2"],
    )
    # Before re‑deriving a wish, check the negative cache:
    if ledger.check_negative_cache(signature_hash):
        # skip – identical dead‑end framing already recorded
        pass
    # One‑shot falsification audit may be invoked manually:
    #   ledger.audit_boundary(entry, auditor_func)
"""
from __future__ import annotations

import json
import hashlib
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

LEDGER_FILE_NAME = "fence_ledger.jsonl"
NEGATIVE_CACHE_COOLDOWN_SECONDS = 60  # simple in‑process guard; not persisted

__all__ = [
    "FenceLedger",
    "FenceEntry",
    "record_boundary",
    "check_negative_cache",
    "audit_boundary",
    "decompose_claim",
    "emit_branching_proxies",
]

# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


class FenceEntry(Dict[str, Any]):
    """Typed dict representing a single entry in the fence ledger.

    Fields derived from the specification:
        fence_id           : stable sha‑256 based identifier
        signature_hash     : hash of the normalized input + constraint set
        blocking_principle : exact law / bound / undecidability theorem
        source_module      : module that emitted the fence
        created_at_utc     : ISO‑8601 UTC timestamp
        status             : locked | watch | quarantined | reopened
        value_tier         : low | medium | high
        reopen_triggers    : list of strings that would cause watch->reopened
        parent_wish_id     : the wish that generated the fence
        linked_proxy_ids   : ids of realizable_proxy candidates that were
                            emitted alongside this fence
    """

    # default schema fields (others may be added later)
    REQUIRED: Tuple[str, ...] = (
        "fence_id",
        "signature_hash",
        "blocking_principle",
        "source_module",
        "created_at_utc",
        "status",
        "value_tier",
        "reopen_triggers",
        "parent_wish_id",
        "linked_proxy_ids",
    )

    def __init__(self, raw: Dict[str, Any]):
        super().__init__()
        # populate from raw input
        if isinstance(raw, Mapping):
            self.update(raw)
        # ensure required keys exist
        for k in self.REQUIRED:
            self.setdefault(k, "")
        # normalise types
        self["fence_id"] = str(self.get("fence_id", ""))
        self["signature_hash"] = str(self.get("signature_hash", ""))
        self["blocking_principle"] = str(self.get("blocking_principle", ""))
        self["source_module"] = str(self.get("source_module", ""))
        self["created_at_utc"] = str(self.get("created_at_utc", _utc_now()))
        self["status"] = str(self.get("status", "locked"))
        self["value_tier"] = str(self.get("value_tier", "low"))
        self["reopen_triggers"] = list(self.get("reopen_triggers", []))
        self["parent_wish_id"] = str(self.get("parent_wish_id", ""))
        self["linked_proxy_ids"] = list(self.get("linked_proxy_ids", []))


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# FenceLedger core class
# ---------------------------------------------------------------------------


class FenceLedger:
    """Append‑safe JSONL ledger for boundary_or_no_go decisions.

    The ledger file is created lazily under ``state/fence_ledger.jsonl``
    relative to ``repo_root``.  All writes go through a threading lock so that
    concurrent engineer/wish_engine processes can safely append.

    Behaviour:
        * record_boundary – write a new entry and return its fence_id
        * check_negative_cache – hash‑lookup to avoid re‑deriving a dead‑end
        * audit_boundary – run a single bounded auditor; on success lock the
          entry, on failure fix the framing and re‑emit as a realizable_proxy
        * decompose_claim – split a high‑value fence into immutable parent +
          mutable sub‑claims
        * emit_branching_proxies – when a fence is locked, emit several
          realizable_proxy candidates ranked by an optimisation axis
    """

    def __init__(self, repo_root: Optional[Path | str] = None, dry_run: bool = False) -> None:
        self.repo_root = Path(repo_root) if repo_root else Path.cwd()
        self.dry_run = bool(dry_run)
        self.ledger_path = self.repo_root / "state" / LEDGER_FILE_NAME
        self.lock = threading.Lock()
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        # In‑process negative‑cache: set of signature_hashes seen in this run
        self._negative_cache: set[str] = set()

    # ------------------------------------------------------------------
    # Negative‑cache helpers
    # ------------------------------------------------------------------

    def _cache_add(self, sig: str) -> None:
        self._negative_cache.add(sig)

    def _cache_has(self, sig: str) -> bool:
        return sig in self._negative_cache

    # ------------------------------------------------------------------
    # 1. Record a new boundary_or_no_go decision
    # ------------------------------------------------------------------

    def entries(self) -> List[FenceEntry]:
        """Return all ledger entries (read‑only)."""
        result: List[FenceEntry] = []
        if not self.ledger_path.exists():
            return result
        try:
            for line in self.ledger_path.open("r", encoding="utf-8"):
                line = line.strip()
                if not line:
                    continue
                result.append(FenceEntry(json.loads(line)))
        except Exception:
            pass
        return result

    def all_entries(self) -> List[FenceEntry]:
        return self.entries()

    def record_boundary(
        self,
        *,
        blocking_principle: str,
        signature_hash: str,
        source_module: str,
        status: str = "locked",
        value_tier: str = "low",
        reopen_triggers: Optional[Sequence[str]] = None,
        parent_wish_id: str = "",
        linked_proxy_ids: Optional[Sequence[str]] = None,
        outcome_kind: str = "",
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> FenceEntry:
        """Append a fence entry and return the populated ``FenceEntry``.

        The entry receives a stable ``fence_id`` derived from the hash of its
        core fields so that the negative‑cache lookup is deterministic.
        """
        # compute fence_id = sha256 of canonical fields
        canonical = json.dumps(
            {
                "blocking_principle": blocking_principle,
                "signature_hash": signature_hash,
                "source_module": source_module,
                "status": status,
                "value_tier": value_tier,
            },
            sort_keys=True,
            default=str,
        )
        fence_id = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]

        entry_dict: Dict[str, Any] = {
            "fence_id": fence_id,
            "signature_hash": signature_hash,
            "blocking_principle": blocking_principle,
            "source_module": source_module,
            "created_at_utc": _utc_now(),
            "status": status,
            "value_tier": value_tier,
            "reopen_triggers": reopen_triggers if reopen_triggers is not None else [],
            "parent_wish_id": parent_wish_id,
            "linked_proxy_ids": linked_proxy_ids if linked_proxy_ids is not None else [],
        }
        if outcome_kind:
            entry_dict["outcome_kind"] = str(outcome_kind)
        if metadata:
            entry_dict["metadata"] = dict(metadata)

        entry = FenceEntry(entry_dict)

        with self.lock:
            self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
            if not self.dry_run:
                with self.ledger_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, sort_keys=True, default=str) + "\n")
            # add to in‑process negative cache even in dry‑run
            self._cache_add(signature_hash)

        return entry

    # ------------------------------------------------------------------
    # 1b. Route compute outcomes (unsat / timeout / unknown) into the fence
    # ------------------------------------------------------------------

    def record_compute_outcome(
        self,
        result: Mapping[str, Any],
        *,
        source_module: str = "engines/compute",
        parent_wish_id: str = "",
        domain: str = "",
        signature_hash: Optional[str] = None,
        spec: Optional[Mapping[str, Any]] = None,
    ) -> Optional[FenceEntry]:
        """Record a non-success compute outcome as a constraint or watch entry.

        ``unsat`` becomes a locked constraint, ``timeout`` becomes a negative
        cache (``watch``), and ``unknown`` becomes a dormant ``watch`` trigger.
        """
        status = str(result.get("status") or "").strip().lower()
        verdict = str(result.get("verdict") or "").strip().lower()
        outcome = status if status in ("unsat", "timeout", "unknown") else (
            verdict if verdict in ("unsat", "timeout", "unknown") else ""
        )
        if not outcome:
            return None
        engine = str(result.get("engine") or "compute")
        family = str(result.get("family") or "")
        if signature_hash is None:
            material = {
                "engine": engine,
                "family": family,
                "outcome": outcome,
                "domain": domain,
                "spec": dict(spec or result.get("inputs") or {}),
                "reason": result.get("reason"),
            }
            signature_hash = hashlib.sha256(
                json.dumps(material, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()

        if outcome == "unsat":
            fence_status = "locked"
            outcome_kind = "constraint"
            blocking_principle = f"unsat constraint from {engine}"
            value_tier = "medium"
            reopen_triggers: List[str] = [
                "new_oracle_or_micro_engine",
                "model_upgrade",
                "human_assumption_relaxation",
            ]
        elif outcome == "timeout":
            fence_status = "watch"
            outcome_kind = "negative_cache"
            blocking_principle = f"timeout from {engine}"
            value_tier = "low"
            reopen_triggers = [
                "timeout_retry",
                "new_oracle_or_micro_engine",
                "model_upgrade",
                "corroborated_telemetry_shift",
                "human_assumption_relaxation",
            ]
        else:
            fence_status = "watch"
            outcome_kind = "watch"
            blocking_principle = f"unknown outcome from {engine}"
            value_tier = "low"
            reopen_triggers = [
                "new_oracle_or_micro_engine",
                "model_upgrade",
                "corroborated_telemetry_shift",
                "human_assumption_relaxation",
            ]

        metadata = {
            "compute_outcome": outcome,
            "compute_status": status,
            "compute_verdict": verdict,
            "engine": engine,
            "family": family,
            "domain": domain,
            "reason": result.get("reason"),
            "outcome_kind": outcome_kind,
        }
        entry = self.record_boundary(
            blocking_principle=blocking_principle,
            signature_hash=signature_hash,
            source_module=source_module,
            status=fence_status,
            value_tier=value_tier,
            reopen_triggers=reopen_triggers,
            parent_wish_id=parent_wish_id,
            linked_proxy_ids=[],
            outcome_kind=outcome_kind,
            metadata=metadata,
        )
        try:
            telemetry_path = self.repo_root / "cycle_telemetry.jsonl"
            telemetry_path.parent.mkdir(parents=True, exist_ok=True)
            event = {
                "record_type": "compute_outcome_fenced",
                "fence_id": entry["fence_id"],
                "signature_hash": signature_hash,
                "outcome": outcome,
                "outcome_kind": outcome_kind,
                "fence_status": fence_status,
                "engine": engine,
                "family": family,
                "domain": domain,
                "source_module": source_module,
                "ts": _utc_now(),
            }
            with telemetry_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(event, default=str) + "\n")
        except Exception:
            pass
        return entry

    def route_compute_outcome(self, result: Mapping[str, Any], **kwargs: Any) -> Optional[FenceEntry]:
        return self.record_compute_outcome(result, **kwargs)

    def record_unsat(self, result: Mapping[str, Any], **kwargs: Any) -> Optional[FenceEntry]:
        payload = dict(result)
        payload["status"] = "unsat"
        return self.record_compute_outcome(payload, **kwargs)

    def record_timeout(self, result: Mapping[str, Any], **kwargs: Any) -> Optional[FenceEntry]:
        payload = dict(result)
        payload["status"] = "timeout"
        return self.record_compute_outcome(payload, **kwargs)

    def record_unknown(self, result: Mapping[str, Any], **kwargs: Any) -> Optional[FenceEntry]:
        payload = dict(result)
        payload["status"] = "unknown"
        return self.record_compute_outcome(payload, **kwargs)

    # ------------------------------------------------------------------
    # 1c. Route unpatched / non-reproducible security findings
    # ------------------------------------------------------------------

    def record_security_outcome(
        self,
        finding: Mapping[str, Any],
        *,
        source_module: str = "engines/security",
        parent_wish_id: str = "",
        signature_hash: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> Optional[FenceEntry]:
        """Record an unpatched or non-reproducible security finding.

        Non-reproducible findings become negative caches; unpatched findings
        become dormant ``watch`` triggers with reopen conditions for rescans
        and retests.
        """
        if not isinstance(finding, Mapping):
            return None
        try:
            from engines.security.base import redact_secrets  # type: ignore[import]

            safe = redact_secrets(dict(finding))
        except Exception:
            safe = {
                "finding_id": finding.get("finding_id"),
                "adapter": finding.get("adapter"),
                "severity": finding.get("severity"),
                "status": finding.get("status"),
            }
        adapter = str(safe.get("adapter") or "security")
        finding_id = str(safe.get("finding_id") or "")
        reproducible = safe.get("reproducible")
        non_reproducible = reproducible is False
        if not finding_id:
            finding_id = hashlib.sha256(
                json.dumps(
                    {
                        "title": safe.get("title"),
                        "target": safe.get("target"),
                        "location": safe.get("location"),
                        "adapter": adapter,
                    },
                    sort_keys=True,
                    default=str,
                ).encode("utf-8")
            ).hexdigest()[:16]
        if signature_hash is None:
            material = {
                "kind": "security_finding",
                "finding_id": finding_id,
                "adapter": adapter,
                "target": safe.get("target"),
                "location": safe.get("location"),
                "unpatched": bool(safe.get("status") not in ("patched", "verified", "fixed")),
            }
            signature_hash = hashlib.sha256(
                json.dumps(material, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()

        if non_reproducible:
            outcome_kind = "negative_cache"
            fence_status = "watch"
            blocking_principle = f"non-reproducible security finding from {adapter}"
            reopen_triggers: List[str] = [
                "reproduced_finding",
                "new_evidence",
                "rescan",
                "retest",
                "new_oracle_or_micro_engine",
                "model_upgrade",
            ]
            value_tier = "low"
        else:
            outcome_kind = "watch"
            fence_status = "watch"
            blocking_principle = f"unpatched security finding from {adapter}"
            reopen_triggers = [
                "patched",
                "rescan",
                "retest",
                "new_oracle_or_micro_engine",
                "model_upgrade",
                "corroborated_telemetry_shift",
            ]
            value_tier = str(safe.get("severity") or "low")
            if value_tier not in ("low", "medium", "high"):
                value_tier = "high" if str(safe.get("severity")) in ("critical", "high") else "low"

        entry_metadata: Dict[str, Any] = {
            "security_finding": True,
            "finding_id": finding_id,
            "adapter": adapter,
            "severity": safe.get("severity"),
            "reachability": safe.get("reachability"),
            "reproducible": reproducible,
            "finding_status": safe.get("status"),
            "outcome_kind": outcome_kind,
        }
        if metadata:
            entry_metadata.update(dict(metadata))
        entry = self.record_boundary(
            blocking_principle=blocking_principle,
            signature_hash=signature_hash,
            source_module=source_module,
            status=fence_status,
            value_tier=value_tier,
            reopen_triggers=reopen_triggers,
            parent_wish_id=parent_wish_id,
            linked_proxy_ids=[],
            outcome_kind=outcome_kind,
            metadata=entry_metadata,
        )
        try:
            telemetry_path = self.repo_root / "cycle_telemetry.jsonl"
            telemetry_path.parent.mkdir(parents=True, exist_ok=True)
            event = {
                "record_type": "security_finding_fenced",
                "fence_id": entry["fence_id"],
                "signature_hash": signature_hash,
                "finding_id": finding_id,
                "adapter": adapter,
                "severity": safe.get("severity"),
                "reproducible": reproducible,
                "outcome_kind": outcome_kind,
                "fence_status": fence_status,
                "source_module": source_module,
                "ts": _utc_now(),
            }
            with telemetry_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(event, default=str) + "\n")
        except Exception:
            pass
        return entry

    record_finding = record_security_outcome

    # ------------------------------------------------------------------
    # 2. Negative‑cache lookup – guard against re‑deriving dead‑end framings
    # ------------------------------------------------------------------

    def check_negative_cache(self, signature_hash: str) -> bool:
        """Return ``True`` if this exact ``signature_hash`` was already recorded.

        This is the anti‑repeat guard asked for in the specification: before
        ``wish_engine.py`` or ``engineer.py`` expands a new wish/task, the
        hash is compared against ``fence_ledger.jsonl`` (and the in‑process
        cache).  If a hit occurs we log a ``fence_cache_hit`` event to
        ``cycle_telemetry.jsonl`` and skip the re‑derivation.
        """
        cache_hit = self._cache_has(signature_hash)
        # also check the persistent file for robustness across runs
        if not cache_hit and self.ledger_path.exists():
            try:
                for line in self.ledger_path.open("r", encoding="utf-8"):
                    entry = json.loads(line)
                    if entry.get("signature_hash") == signature_hash:
                        cache_hit = True
                        break
            except Exception:
                pass
        if cache_hit:
            # log telemetry event – minimal overhead
            try:
                telemetry_path = self.repo_root / "cycle_telemetry.jsonl"
                telemetry_path.parent.mkdir(parents=True, exist_ok=True)
                entry = {"record_type": "fence_cache_hit", "signature_hash": signature_hash, "ts": _utc_now()}
                with telemetry_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, default=str) + "\n")
            except Exception:
                pass
        return cache_hit

    # ------------------------------------------------------------------
    # 3. One‑shot falsification audit
    # ------------------------------------------------------------------

    def audit_boundary(
        self,
        entry: FenceEntry,
        auditor,
        *,
        dry_run: bool = False,
    ) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """Run a single bounded audit against the fence entry.

        * ``auditor`` is a callable ``(entry) -> Tuple[bool, str]`` that
          returns ``(True, "confirmed")`` if the wall holds, or
          ``(False, reason)`` if the framing is likely a compiler error.
        * On success the entry status is locked (no further change) and
          ``audit_verdict: confirmed`` is recorded.
        * On failure we return the fix information so the caller can re‑emit
          the framing as a ``realizable_proxy``.
        """
        if dry_run:
            # In dry‑run we just pretend the audit passes.
            return True, {"audit_verdict": "confirmed", "note": "dry-run"}

        verdict, detail = auditor(entry)
        if verdict:
            # lock the entry
            with self.lock:
                # rewrite the entry with final status
                entry["status"] = "locked"
                # locate and replace the line in the file
                self._replace_entry(entry)
            # also record telemetry
            try:
                telemetry_path = self.repo_root / "cycle_telemetry.jsonl"
                telemetry_path.parent.mkdir(parents=True, exist_ok=True)
                audit_event = {
                    "record_type": "fence_audit",
                    "fence_id": entry["fence_id"],
                    "audit_verdict": "confirmed",
                    "ts": _utc_now(),
                }
                with telemetry_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(audit_event, default=str) + "\n")
            except Exception:
                pass
            return True, {"audit_verdict": "confirmed", "detail": detail}
        else:
            # framing likely a compiler bug – do NOT lock; return the reason
            # so the caller can fix and re‑emit as a realizable_proxy
            try:
                telemetry_path = self.repo_root / "cycle_telemetry.jsonl"
                telemetry_path.parent.mkdir(parents=True, exist_ok=True)
                audit_event = {
                    "record_type": "fence_audit",
                    "fence_id": entry["fence_id"],
                    "audit_verdict": "compiler_bug",
                    "detail": detail,
                    "ts": _utc_now(),
                }
                with telemetry_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(audit_event, default=str) + "\n")
            except Exception:
                pass
            return False, {"audit_verdict": "compiler_bug", "detail": detail}

    def _replace_entry(self, entry: FenceEntry) -> None:
        """Replace the existing line for *entry* in the ledger file."""
        if not self.ledger_path.exists():
            return
        lines = self.ledger_path.read_text(encoding="utf-8").splitlines()
        new_lines: List[str] = []
        for line in lines:
            try:
                e = json.loads(line)
                if e.get("fence_id") == entry["fence_id"]:
                    # replace with updated entry
                    new_lines.append(json.dumps(entry, sort_keys=True, default=str))
                    continue
            except Exception:
                pass
            new_lines.append(line)
        # write back atomically via tmp file
        tmp = self.ledger_path.with_name(f".{self.ledger_path.name}.tmp.{os.getpid()}")
        tmp.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
        tmp.replace(self.ledger_path)

    # ------------------------------------------------------------------
    # 4. Claim‑level decomposition
    # ------------------------------------------------------------------

    def decompose_claim(
        self,
        entry: FenceEntry,
        *,
        sub_claims: Sequence[Dict[str, Any]],
    ) -> List[FenceEntry]:
        """Split a high‑value fence into an immutable parent + mutable sub‑claims.

        The original ``entry`` remains locked in the ledger (its ``status`` stays
        ``locked``).  New entries are created for each separable, realizable
        sub‑claim; each new entry carries ``parent_wish_id`` pointing to the
        original fence ``fence_id`` and ``linked_proxy_ids`` that may be
        generated from the sub‑claim.

        Returns a list of the newly created ``FenceEntry`` objects.
        """
        created: List[FenceEntry] = []
        for i, sub in enumerate(sub_claims):
            sub_hash = hashlib.sha256(
                json.dumps(sub, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()[:32]
            new_entry = self.record_boundary(
                blocking_principle=entry["blocking_principle"],
                signature_hash=sub_hash,
                source_module=entry["source_module"],
                status="watch",  # sub‑claims start watch‑able
                value_tier=sub.get("value_tier", "low"),
                reopen_triggers=list(entry.get("reopen_triggers", [])),
                parent_wish_id=entry["fence_id"],
                linked_proxy_ids=sub.get("linked_proxy_ids", []),
            )
            created.append(new_entry)
        # telemetry
        try:
            telemetry_path = self.repo_root / "cycle_telemetry.jsonl"
            telemetry_path.parent.mkdir(parents=True, exist_ok=True)
            ev = {
                "record_type": "claim_decomposed",
                "parent_fence_id": entry["fence_id"],
                "sub_claim_count": len(created),
                "ts": _utc_now(),
            }
            with telemetry_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(ev, default=str) + "\n")
        except Exception:
            pass
        return created

    # ------------------------------------------------------------------
    # 5. Emit branching proxies (multiple trade‑off ranked candidates)
    # ------------------------------------------------------------------

    def emit_branching_proxies(
        self,
        entry: FenceEntry,
        *,
        proxy_kinds: Sequence[str] = ("algorithmic", "simulation", "proxy_analog", "bounded_prototype"),
        score_axis: str = "composite",  # hypothetical scoring key in proxy dicts
    ) -> List[Dict[str, Any]]:
        """Produce several ``realizable_proxy`` candidates ranked by an optimisation axis.

        The specification requests that the compiler emit *multiple* trade‑off‑ranked
        candidate proxies rather than claiming a single "closest" approximation.
        This method assembles a plausible set of candidates keyed by an optimisation
        axis (e.g. ``lowest_cost``, ``smallest_footprint``, ``strictest_proof``,
        ``fastest_sim``).  The actual scoring values are placeholders – downstream
        code (``qd_archive.py`` or the existing value‑first scoring rules) will
        re‑rank them.

        Returns a list of proxy dicts, each containing at minimum:
            * ``method_id`` – identifier from the compiler
            * ``kind`` – one of ``proxy_kinds``
            * ``name`` – human readable
            * ``optimization_axis`` – the axis string passed here
            * ``score`` – placeholder (0.0) to be overridden by the caller
        """
        proxies: List[Dict[str, Any]] = []
        for i, kind in enumerate(proxy_kinds):
            proxy: Dict[str, Any] = {
                "method_id": f"proxy_{entry['fence_id']}_{kind}_{i}",
                "kind": kind,
                "name": f"{kind} proxy for {entry['blocking_principle']}",
                "optimization_axis": score_axis,
                "score": 0.0,  # to be filled by caller / qd_archive
                "parent_fence_id": entry["fence_id"],
                "linked_to_fence": True,
            }
            proxies.append(proxy)
        # log that branching proxies were emitted
        try:
            telemetry_path = self.repo_root / "cycle_telemetry.jsonl"
            telemetry_path.parent.mkdir(parents=True, exist_ok=True)
            ev = {
                "record_type": "branching_proxy_emitted",
                "fence_id": entry["fence_id"],
                "proxy_count": len(proxies),
                "axis": score_axis,
                "ts": _utc_now(),
            }
            with telemetry_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(ev, default=str) + "\n")
        except Exception:
            pass
        return proxies

    # ------------------------------------------------------------------
    # 6. Watch → reopen lane (dormant wake‑up)
    # ------------------------------------------------------------------

    def check_wakeup(
        self,
        entry: FenceEntry,
        *,
        current_state: Mapping[str, Any],
    ) -> bool:
        """Determine whether a ``watch``‑status fence may be reopened.

        Only transition ``watch`` -> ``reopened`` when a matching state change
        actually occurred.  ``current_state`` may contain fields such as
        ``new_oracle_or_micro_engine``, ``model_upgrade``,
        ``corroborated_telemetry_shift``, ``human_assumption_relaxation``.

        Returns ``True`` if a trigger matches and the entry status is updated
        to ``reopened``; ``False`` otherwise (entry stays ``watch``).
        """
        triggers = entry.get("reopen_triggers", [])
        if not triggers:
            return False

        matched = False
        for trig in triggers:
            val = current_state.get(trig)
            if val is not None:
                matched = True
                break

        if matched and entry.get("status") == "watch":
            with self.lock:
                entry["status"] = "reopened"
                self._replace_entry(entry)
            # telemetry
            try:
                telemetry_path = self.repo_root / "cycle_telemetry.jsonl"
                telemetry_path.parent.mkdir(parents=True, exist_ok=True)
                ev = {
                    "record_type": "watch_triggered",
                    "fence_id": entry["fence_id"],
                    "trigger": [t for t in triggers if current_state.get(t) is not None][0],
                    "ts": _utc_now(),
                }
                with telemetry_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(ev, default=str) + "\n")
            except Exception:
                pass
            return True
        return False

    # ------------------------------------------------------------------
    # 7. Quarantine & emergency escalation routing helpers
    # ------------------------------------------------------------------

    def route_to_quarantine(
        self,
        entry: FenceEntry,
        *,
        kind: str = "ambiguous",
    ) -> str:
        """Record that a fence should be routed to ``ip_quarantine/pending_leaps/``.

        Returns the path written (for downstream runner awareness).
        """
        # Determine folder name based on kind
        kind_map = {
            "ambiguous": "ambiguous_wall",
            "safety_budget": "safety_budget",
            "all_exhausted": "all_proxy_exhausted",
        }
        folder = kind_map.get(kind, "unknown_kind")
        target_path = self.repo_root / "ip_quarantine" / "pending_leaps" / entry["fence_id"]
        target_path.parent.mkdir(parents=True, exist_ok=True)
        # write a minimal dossier
        dossier = {
            "fence_id": entry["fence_id"],
            "blocking_principle": entry["blocking_principle"],
            "kind": kind,
            "status": entry["status"],
            "created_at_utc": entry["created_at_utc"],
        }
        with open(target_path, "w", encoding="utf-8") as fh:
            json.dump(dossier, fh, indent=2, default=str)
        # telemetry
        try:
            telemetry_path = self.repo_root / "cycle_telemetry.jsonl"
            telemetry_path.parent.mkdir(parents=True, exist_ok=True)
            ev = {
                "record_type": "quarantine_routed",
                "fence_id": entry["fence_id"],
                "quarantine_kind": kind,
                "ts": _utc_now(),
            }
            with telemetry_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(ev, default=str) + "\n")
        except Exception:
            pass
        return str(target_path)

    def route_to_emergency_inbox(
        self,
        entry: FenceEntry,
        *,
        reason: str = "high_value_borderline",
    ) -> str:
        """Route a high‑value borderline block to ``emergency_inbox/``.

        Returns the path written.
        """
        target = self.repo_root / "emergency_inbox" / f"fence_{entry['fence_id']}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        dossier = {
            "fence_id": entry["fence_id"],
            "blocking_principle": entry["blocking_principle"],
            "reason": reason,
            "status": entry["status"],
            "created_at_utc": entry["created_at_utc"],
        }
        with open(target_path := str(target), "w", encoding="utf-8") as fh:
            json.dump(dossier, fh, indent=2, default=str)
        # telemetry
        try:
            telemetry_path = self.repo_root / "cycle_telemetry.jsonl"
            telemetry_path.parent.mkdir(parents=True, exist_ok=True)
            ev = {
                "record_type": "emergency_escalated",
                "fence_id": entry["fence_id"],
                "reason": reason,
                "ts": _utc_now(),
            }
            with telemetry_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(ev, default=str) + "\n")
        except Exception:
            pass
        return target_path


# ---------------------------------------------------------------------------
# Module‑level convenience helpers (matching the project's import style)
# ---------------------------------------------------------------------------


def record_boundary(
    repo_root: Optional[Path | str] = None,
    *,
    blocking_principle: str,
    signature_hash: str,
    source_module: str,
    status: str = "locked",
    value_tier: str = "low",
    reopen_triggers: Optional[Sequence[str]] = None,
    parent_wish_id: str = "",
    linked_proxy_ids: Optional[Sequence[str]] = None,
) -> FenceEntry:
    """One‑line helper to record a fence from anywhere in the codebase.

    Usage::
        from core.fence_ledger import record_boundary
        entry = record_boundary(
            repo_root=".",
            blocking_principle="conservation/thermodynamic law",
            signature_hash="<computed‑sha256>",
            source_module="compiler/fiction_to_engineering.py",
        )
    """
    ledger = FenceLedger(repo_root=repo_root)
    return ledger.record_boundary(
        blocking_principle=blocking_principle,
        signature_hash=signature_hash,
        source_module=source_module,
        status=status,
        value_tier=value_tier,
        reopen_triggers=reopen_triggers,
        parent_wish_id=parent_wish_id,
        linked_proxy_ids=linked_proxy_ids,
    )


def check_negative_cache(signature_hash: str, repo_root: Optional[Path | str] = None) -> bool:
    """Quick negative‑cache probe.

    Returns ``True`` if the hash is already in the ledger (and the in‑process
    cache for the current process).
    """
    ledger = FenceLedger(repo_root=repo_root)
    return ledger.check_negative_cache(signature_hash)


def audit_boundary(
    entry: FenceEntry,
    auditor,
    *,
    dry_run: bool = False,
    repo_root: Optional[Path | str] = None,
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """Run a one‑shot falsification audit.

    Returns ``(locked, audit_info)`` as documented in ``FenceLedger.audit_boundary``.
    """
    ledger = FenceLedger(repo_root=repo_root)
    return ledger.audit_boundary(entry, auditor, dry_run=dry_run)


def decompose_claim(
    entry: FenceEntry,
    *,
    sub_claims: Sequence[Dict[str, Any]],
    repo_root: Optional[Path | str] = None,
) -> List[FenceEntry]:
    """Split a high‑value fence into immutable parent + mutable sub‑claims."""
    ledger = FenceLedger(repo_root=repo_root)
    return ledger.decompose_claim(entry, sub_claims=sub_claims)


def emit_branching_proxies(
    entry: FenceEntry,
    *,
    repo_root: Optional[Path | str] = None,
    **kwargs: Any,
) -> List[Dict[str, Any]]:
    """Emit several realizable_proxy candidates ranked by an optimisation axis."""
    ledger = FenceLedger(repo_root=repo_root)
    return ledger.emit_branching_proxies(entry, **kwargs)


def check_wakeup(
    entry: FenceEntry,
    *,
    current_state: Mapping[str, Any],
    repo_root: Optional[Path | str] = None,
) -> bool:
    """Check whether a watch fence may be reopened based on current state."""
    ledger = FenceLedger(repo_root=repo_root)
    return ledger.check_wakeup(entry, current_state=current_state)


def route_to_quarantine(
    entry: FenceEntry,
    *,
    kind: str = "ambiguous",
    repo_root: Optional[Path | str] = None,
) -> str:
    """Route a fence to ip_quarantine/pending_leaps/."""
    ledger = FenceLedger(repo_root=repo_root)
    return ledger.route_to_quarantine(entry, kind=kind)


def route_to_emergency_inbox(
    entry: FenceEntry,
    *,
    reason: str = "high_value_borderline",
    repo_root: Optional[Path | str] = None,
) -> str:
    """Route a high‑value borderline block to emergency_inbox/."""
    ledger = FenceLedger(repo_root=repo_root)
    return ledger.route_to_emergency_inbox(entry, reason=reason)


def record_compute_outcome(
    result: Mapping[str, Any],
    *,
    repo_root: Optional[Path | str] = None,
    source_module: str = "engines/compute",
    parent_wish_id: str = "",
    domain: str = "",
    signature_hash: Optional[str] = None,
    spec: Optional[Mapping[str, Any]] = None,
) -> Optional[FenceEntry]:
    """Module-level helper to route unsat/timeout/unknown compute outcomes."""
    ledger = FenceLedger(repo_root=repo_root)
    return ledger.record_compute_outcome(
        result,
        source_module=source_module,
        parent_wish_id=parent_wish_id,
        domain=domain,
        signature_hash=signature_hash,
        spec=spec,
    )


# ---------------------------------------------------------------------------
# End of core/fence_ledger.py
# ---------------------------------------------------------------------------
