"""Deterministic three-tier vault router (local-only, no network).

The router converts end-of-cycle outputs into normalised records, scores them on
four deterministic fields, classifies them into a tier, deduplicates by SHA-256
content hash, writes a Markdown artifact, and appends an audit record to
``research_vaults/vault_index.jsonl``.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping as _MappingABC
from collections.abc import Sequence as _SequenceABC
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

VAULT_SCHEMA = 1
VAULT_DIRNAME = "research_vaults"
INDEX_NAME = "vault_index.jsonl"

TIER_HIGH = "tier_1_high"
TIER_MEDIUM = "tier_2_medium"
TIER_LOW = "tier_3_low"
TIER_DIRS: Dict[str, str] = {
    TIER_HIGH: TIER_HIGH,
    TIER_MEDIUM: TIER_MEDIUM,
    TIER_LOW: TIER_LOW,
}
TIER_ORDER: Sequence[str] = (TIER_HIGH, TIER_MEDIUM, TIER_LOW)

VALID_KINDS = frozenset({"finding", "benchmark", "engineering_note"})
_SLUG_RE = re.compile(r"[^a-z0-9]+")


class VaultError(ValueError):
    """Raised when a write would escape the research vault."""


def _clamp_unit(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = default
    if number != number:  # NaN
        number = default
    return max(0.0, min(1.0, number))


def _slug(text: Any, limit: int = 48) -> str:
    cleaned = _SLUG_RE.sub("-", str(text or "").strip().lower()).strip("-")
    return (cleaned or "record")[:limit].strip("-") or "record"


def _canonical(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def classify_output(
    verification_passed: Any,
    reproducibility_score: Any,
    novelty_score: Any,
    engineering_readiness: Any,
) -> str:
    """Classify an output into a tier using only the four deterministic fields.

    * tier_1_high: verified with high reproducibility and engineering readiness.
    * tier_2_medium: verified OR a promising partial/engineering-ready result.
    * tier_3_low: everything else (preliminary, low-novelty, non-viable).
    """
    verified = bool(verification_passed)
    reproducibility = _clamp_unit(reproducibility_score)
    novelty = _clamp_unit(novelty_score)
    readiness = _clamp_unit(engineering_readiness)

    if verified and readiness >= 0.70 and reproducibility >= 0.70:
        return TIER_HIGH
    if (
        verified
        or (readiness >= 0.40 and novelty >= 0.30)
        or (reproducibility >= 0.60 and novelty >= 0.40)
    ):
        return TIER_MEDIUM
    return TIER_LOW


def _normalise(record: Mapping[str, Any]) -> Dict[str, Any]:
    kind = str(record.get("kind") or "finding").strip().lower()
    if kind not in VALID_KINDS:
        kind = "finding"
    title = str(record.get("title") or record.get("subject") or "Untitled record").strip()
    if not title:
        title = "Untitled record"
    summary = str(record.get("summary") or record.get("statement") or "").strip()
    provenance = str(record.get("provenance") or "[RESEARCH]").strip() or "[RESEARCH]"
    source = str(record.get("source") or "").strip()
    details = record.get("details") if isinstance(record.get("details"), _MappingABC) else {}
    scores = {
        "verification_passed": bool(record.get("verification_passed", False)),
        "reproducibility_score": _clamp_unit(record.get("reproducibility_score")),
        "novelty_score": _clamp_unit(record.get("novelty_score")),
        "engineering_readiness": _clamp_unit(record.get("engineering_readiness")),
    }
    tier = classify_output(
        scores["verification_passed"],
        scores["reproducibility_score"],
        scores["novelty_score"],
        scores["engineering_readiness"],
    )
    normalised: Dict[str, Any] = {
        "schema": VAULT_SCHEMA,
        "kind": kind,
        "title": title[:200],
        "summary": summary[:4000],
        "provenance": provenance,
        "source": source,
        "scores": scores,
        "details": dict(details),
        "tier": tier,
    }
    if "verification_coverage" in record:
        normalised["verification_coverage"] = str(record["verification_coverage"])
    if isinstance(record.get("bounds"), _MappingABC):
        normalised["bounds"] = dict(record["bounds"])
    if "precision_tier" in record:
        normalised["precision_tier"] = str(record["precision_tier"])
    normalised["hash"] = content_hash(normalised)
    return normalised


def content_hash(record: Mapping[str, Any]) -> str:
    """Return the SHA-256 content hash used for deduplication.

    Volatile fields (timestamps, paths, cycle numbers) are excluded so that the
    same content hashes identically across repeated runs.
    """
    payload = {
        "kind": record.get("kind"),
        "title": record.get("title"),
        "summary": record.get("summary"),
        "provenance": record.get("provenance"),
        "source": record.get("source"),
        "scores": record.get("scores"),
        "details": record.get("details"),
    }
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class VaultRouter:
    """Score, classify, deduplicate, and file outputs into the research vault."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root).resolve()
        self.base = (self.root / VAULT_DIRNAME).resolve()
        self.base.mkdir(parents=True, exist_ok=True)
        for tier in TIER_ORDER:
            (self.base / tier).mkdir(parents=True, exist_ok=True)
        self.index_path = self.base / INDEX_NAME
        self._seen: set[str] = set()
        self._paths: Dict[str, str] = {}
        self._load_index()

    # -- path guard --------------------------------------------------------

    def _guard(self, path: Path) -> Path:
        resolved = Path(path).resolve()
        if resolved != self.base and self.base not in resolved.parents:
            raise VaultError(f"refusing to write outside research vault: {path}")
        return resolved

    # -- index -------------------------------------------------------------

    def _load_index(self) -> None:
        if not self.index_path.is_file():
            return
        try:
            lines = self.index_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            digest = entry.get("hash")
            if isinstance(digest, str) and digest:
                self._seen.add(digest)
                path = entry.get("path")
                if isinstance(path, str) and path:
                    self._paths.setdefault(digest, path)

    def _append_index(self, entry: Mapping[str, Any]) -> None:
        target = self._guard(self.index_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True, default=str) + "\n")

    # -- artifact rendering -----------------------------------------------

    def _render_markdown(self, record: Mapping[str, Any]) -> str:
        scores = record["scores"]
        details_json = json.dumps(record.get("details") or {}, indent=2, sort_keys=True, default=str)
        return "\n".join(
            [
                f"# {record['title']}",
                "",
                f"- Tier: `{record['tier']}`",
                f"- Kind: `{record['kind']}`",
                f"- Provenance: {record['provenance']}",
                f"- Source: {record.get('source') or 'n/a'}",
                f"- SHA-256: `{record['hash']}`",
                "",
                "## Scores",
                f"- verification_passed: {scores['verification_passed']}",
                f"- reproducibility_score: {scores['reproducibility_score']:.3f}",
                f"- novelty_score: {scores['novelty_score']:.3f}",
                f"- engineering_readiness: {scores['engineering_readiness']:.3f}",
                "",
                "## Summary",
                record.get("summary") or "_no summary_",
                "",
                "## Details",
                "```json",
                details_json,
                "```",
                "",
            ]
        )

    def _artifact_name(self, record: Mapping[str, Any]) -> str:
        return f"{record['kind']}_{record['hash'][:16]}_{_slug(record['title'], 40)}.md"

    # -- routing -----------------------------------------------------------

    def route(
        self,
        output: Mapping[str, Any],
        *,
        cycle: int = 0,
    ) -> Dict[str, Any]:
        """Route one output, deduplicating by content hash."""
        record = _normalise(output)
        digest = record["hash"]
        deduplicated = digest in self._seen

        if deduplicated:
            path = self._paths.get(digest)
        else:
            artifact = self._guard(
                self.base / TIER_DIRS[record["tier"]] / self._artifact_name(record)
            )
            artifact.parent.mkdir(parents=True, exist_ok=True)
            artifact.write_text(self._render_markdown(record), encoding="utf-8")
            path = str(artifact)
            self._seen.add(digest)
            self._paths[digest] = path

        index_record = {
            "schema": VAULT_SCHEMA,
            "created_at": _utc_now(),
            "cycle": int(cycle),
            "tier": record["tier"],
            "kind": record["kind"],
            "title": record["title"],
            "hash": digest,
            "path": path,
            "provenance": record["provenance"],
            "scores": record["scores"],
            "deduplicated": deduplicated,
            "duplicate_of": digest if deduplicated else None,
        }
        self._append_index(index_record)
        return {
            "status": "deduplicated" if deduplicated else "filed",
            "tier": record["tier"],
            "kind": record["kind"],
            "title": record["title"],
            "hash": digest,
            "path": path,
            "record": index_record,
        }

    def route_cycle(
        self,
        *,
        cycle: int,
        details: Mapping[str, Any],
        success: bool = True,
        outputs: Optional[Sequence[Mapping[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Collect and route every eligible output for one completed cycle."""
        if outputs is None:
            outputs = collect_outputs(details, success=success, cycle=cycle)
        results = [self.route(output, cycle=cycle) for output in outputs]
        tiers = {tier: 0 for tier in TIER_ORDER}
        for result in results:
            tiers[result["tier"]] = tiers.get(result["tier"], 0) + 1
        filed = sum(1 for result in results if result["status"] == "filed")
        deduplicated = sum(1 for result in results if result["status"] == "deduplicated")
        return {
            "engine": "research_vaults",
            "schema": VAULT_SCHEMA,
            "cycle": int(cycle),
            "routed": len(results),
            "filed": filed,
            "deduplicated": deduplicated,
            "tiers": tiers,
            "vault_root": str(self.base),
            "index": str(self.index_path),
            "outputs": results,
        }

    # -- status ------------------------------------------------------------

    def status(self) -> Dict[str, Any]:
        return {
            "engine": "research_vaults",
            "schema": VAULT_SCHEMA,
            "vault_root": str(self.base),
            "index": str(self.index_path),
            "tiers": {tier: len(list((self.base / tier).glob("*.md"))) for tier in TIER_ORDER},
            "known_hashes": len(self._seen),
        }


# ---------------------------------------------------------------------------
# Cycle-output collection
# ---------------------------------------------------------------------------


def _finding(
    *,
    kind: str,
    title: str,
    summary: str,
    provenance: str,
    source: str = "",
    verification_passed: bool = False,
    reproducibility_score: float = 0.0,
    novelty_score: float = 0.0,
    engineering_readiness: float = 0.0,
    details: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    return {
        "kind": kind,
        "title": title,
        "summary": summary,
        "provenance": provenance,
        "source": source,
        "verification_passed": bool(verification_passed),
        "reproducibility_score": reproducibility_score,
        "novelty_score": novelty_score,
        "engineering_readiness": engineering_readiness,
        "details": dict(details or {}),
    }


def collect_outputs(
    details: Mapping[str, Any],
    *,
    success: bool = True,
    cycle: int = 0,
) -> List[Dict[str, Any]]:
    """Derive deterministic vault outputs from a cycle's ``details`` payload.

    Explicit lists (``vault_outputs``/``research_outputs``, ``findings``,
    ``benchmarks``, ``engineering_notes``) are honoured; known core telemetry
    (test report, zero-trust scan, curiosity sim probe, engineering plan) is
    turned into scored records automatically.
    """
    details = details or {}
    outputs: List[Dict[str, Any]] = []

    explicit = details.get("vault_outputs") or details.get("research_outputs")
    if isinstance(explicit, _SequenceABC):
        for item in explicit:
            if isinstance(item, _MappingABC):
                outputs.append(dict(item))

    for key in ("findings", "benchmarks", "engineering_notes"):
        bucket = details.get(key)
        if isinstance(bucket, _SequenceABC):
            default_kind = {
                "findings": "finding",
                "benchmarks": "benchmark",
                "engineering_notes": "engineering_note",
            }[key]
            for item in bucket:
                if isinstance(item, _MappingABC):
                    entry = dict(item)
                    entry.setdefault("kind", default_kind)
                    outputs.append(entry)

    test_report = details.get("test_report")
    if isinstance(test_report, Mapping):
        total = int(test_report.get("total") or 0)
        failed = int(test_report.get("failed") or 0)
        passed = bool(success) and (failed == 0 if total else False)
        outputs.append(
            _finding(
                kind="benchmark",
                title=f"Ancestral verification gate (cycle {cycle})",
                summary=(
                    f"total={total} failed={failed} "
                    f"overthinking_depth={test_report.get('overthinking_depth')}"
                ),
                provenance="[VERIFY]",
                source="verify.run_ancestral_gate",
                verification_passed=passed,
                reproducibility_score=1.0 if passed else 0.4,
                novelty_score=0.2,
                engineering_readiness=0.9 if passed else 0.3,
                details=dict(test_report),
            )
        )

    zero_trust = details.get("zero_trust")
    if isinstance(zero_trust, Mapping):
        zt_passed = bool(zero_trust.get("passed"))
        outputs.append(
            _finding(
                kind="finding",
                title=f"Zero-trust integrity scan (cycle {cycle})",
                summary=(
                    f"passed={zt_passed} integrity={zero_trust.get('integrity')} "
                    f"failures={len(zero_trust.get('failures') or [])}"
                ),
                provenance="[VERIFY]",
                source="verify.zero_trust",
                verification_passed=zt_passed,
                reproducibility_score=0.9 if zt_passed else 0.4,
                novelty_score=0.15,
                engineering_readiness=0.8 if zt_passed else 0.2,
                details=dict(zero_trust),
            )
        )

    curiosity = details.get("curiosity")
    if isinstance(curiosity, Mapping):
        engineering = curiosity.get("engineering")
        if isinstance(engineering, Mapping) and engineering.get("available", False):
            method_count = int(engineering.get("method_count") or 0)
            outputs.append(
                _finding(
                    kind="engineering_note",
                    title=(
                        f"Fiction-to-engineering plan: "
                        f"{engineering.get('concept') or 'cycle concept'}"
                    ),
                    summary=(
                        f"domain={engineering.get('domain')} "
                        f"methods={method_count} "
                        f"recommended={engineering.get('recommended_kind')}"
                    ),
                    provenance="[ENGINEERING-METHOD]",
                    source="telos_v2.analyze_concept",
                    verification_passed=False,
                    reproducibility_score=0.7 if engineering.get("plan_digest") else 0.5,
                    novelty_score=0.5,
                    engineering_readiness=min(1.0, 0.3 + 0.1 * method_count),
                    details={
                        "method_kinds": engineering.get("method_kinds"),
                        "constraint_ids": engineering.get("constraint_ids"),
                        "plan_digest": engineering.get("plan_digest"),
                        "quarantine_required": engineering.get("quarantine_required"),
                    },
                )
            )

        sim_probe = curiosity.get("sim_probe")
        if isinstance(sim_probe, Mapping) and not sim_probe.get("error"):
            deterministic = bool(sim_probe.get("deterministic"))
            ok = bool(sim_probe.get("ok")) and deterministic
            outputs.append(
                _finding(
                    kind="benchmark",
                    title=f"Deterministic sim replay (cycle {cycle})",
                    summary=(
                        f"ok={sim_probe.get('ok')} deterministic={deterministic} "
                        f"digest={str(sim_probe.get('digest'))[:12]}"
                    ),
                    provenance=str(sim_probe.get("provenance") or "[SIM-RULE]"),
                    source="sim_world.deterministic_probe",
                    verification_passed=ok,
                    reproducibility_score=1.0 if deterministic else 0.5,
                    novelty_score=0.3,
                    engineering_readiness=0.7 if ok else 0.3,
                    details={
                        "digest": sim_probe.get("digest"),
                        "replay_digest": sim_probe.get("replay_digest"),
                        "state_hash": sim_probe.get("state_hash"),
                    },
                )
            )

    pending_leap = details.get("pending_leap")
    if isinstance(pending_leap, Mapping) and pending_leap.get("folder"):
        outputs.append(
            _finding(
                kind="finding",
                title="Quarantined leap dossier requires operator review",
                summary=(
                    f"kind={pending_leap.get('kind')} folder={pending_leap.get('folder')} "
                    f"status={pending_leap.get('status')}"
                ),
                provenance="[QUARANTINE]",
                source="sask_v2.leaps",
                verification_passed=False,
                reproducibility_score=0.5,
                novelty_score=0.8,
                engineering_readiness=0.2,
                details={
                    "folder": pending_leap.get("folder"),
                    "sha256": pending_leap.get("sha256"),
                    "kind": pending_leap.get("kind"),
                },
            )
        )

    return outputs


def route_cycle_outputs(
    *,
    root: Path | str,
    cycle: int,
    details: Mapping[str, Any],
    success: bool = True,
    outputs: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Convenience helper used by the kernel end-of-cycle hook."""
    router = VaultRouter(root)
    return router.route_cycle(
        cycle=cycle, details=details, success=success, outputs=outputs
    )
