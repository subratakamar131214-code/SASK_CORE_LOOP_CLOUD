"""Physical-boundary and rubric-redefinition escalation gate.

High-confidence leaps that leave the software-only evidence envelope are never
forced through ``verify.py``. They are packaged as a self-contained dossier in
the private quarantine and surfaced through an A2UI alert for a human protocol.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from sask_v2.boundary import quarantine_writer

SCHEMA_VERSION = 1
PENDING_DIR = "pending_leaps"
DEFAULT_CONFIDENCE = 0.72

PHYSICAL_TERMS = (
    "hardware",
    "physical",
    "apparatus",
    "sensor",
    "measurement",
    "wet-lab",
    "laboratory",
    "fabrication",
    "wafer",
    "calibration",
    "empirical",
    "bench experiment",
    "lab experiment",
)
RUBRIC_TERMS = (
    "redefine the criterion",
    "redefine the evaluation",
    "evaluation criterion",
    "rubric",
    "grading",
    "benchmark definition",
    "metric definition",
    "locked criterion",
)


def _utc_stamp(now: Optional[datetime] = None) -> str:
    moment = now or datetime.now(timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _slug(text: str, limit: int = 40) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")
    return (cleaned[:limit].rstrip("-") or "leap")


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


@dataclass
class LeapDecision:
    triggered: bool
    kind: Optional[str]
    confidence: float
    reason: str
    matched_terms: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "triggered": self.triggered,
            "kind": self.kind,
            "confidence": round(float(self.confidence), 6),
            "reason": self.reason,
            "matched_terms": list(self.matched_terms),
        }


def detect(
    text: str,
    confidence: float,
    *,
    threshold: float = DEFAULT_CONFIDENCE,
    rubric_redefinition: bool = False,
) -> LeapDecision:
    lowered = str(text or "").lower()
    physical = [term for term in PHYSICAL_TERMS if term in lowered]
    rubric = [term for term in RUBRIC_TERMS if term in lowered]
    value = max(0.0, min(1.0, float(confidence)))
    if value < threshold:
        return LeapDecision(False, None, value, "below_confidence_threshold", [])
    if rubric_redefinition or rubric:
        return LeapDecision(
            True,
            "rubric_redefinition",
            value,
            "evaluation_criterion_redefinition",
            rubric or ["rubric_redefinition_flag"],
        )
    if physical:
        return LeapDecision(
            True, "physical", value, "physical_world_prediction", physical
        )
    return LeapDecision(False, None, value, "no_boundary_match", [])


def render_protocol(statement: str, kind: str) -> str:
    """Deterministic, human-executable protocol skeleton for a pending leap."""
    summary = " ".join(str(statement).split())[:400]
    if kind == "physical":
        steps = (
            "1. Assemble the apparatus named in the hypothesis and record its version.",
            "2. Calibrate instruments against a known reference and log zero offsets.",
            "3. Run the predicted intervention and a matched control in randomized order.",
            "4. Measure the quantity in the formal derivation and record raw samples.",
            "5. Compare the measured effect against the predicted threshold; publish the raw data.",
            "6. If the effect is absent at the stated power, mark the hypothesis falsified.",
        )
    else:
        steps = (
            "1. Freeze the current evaluation rubric and archive the exact wording.",
            "2. Draft the proposed criterion change with explicit acceptance thresholds.",
            "3. Recruit independent reviewers blind to the proposal author.",
            "4. Score the same held-out sample under both rubrics and report disagreements.",
            "5. Adopt the change only on documented reviewer consensus; otherwise retain the lock.",
        )
    return f"Protocol for: {summary}\n\n{steps}\n"


def _render_markdown(
    *,
    title: str,
    statement: str,
    expected_mechanism: str,
    derivation: str,
    falsification: str,
    protocol: str,
    kind: str,
    confidence: float,
    digest: str,
    created_at: str,
) -> str:
    return (
        f"# {title}\n\n"
        f"- kind: {kind}\n"
        f"- confidence: {confidence:.3f}\n"
        f"- digest: {digest}\n"
        f"- created_at: {created_at}\n\n"
        f"## Hypothesis\n\n{statement}\n\n"
        f"## Expected mechanism\n\n{expected_mechanism}\n\n"
        f"## Formal derivation / sandbox results\n\n{derivation}\n\n"
        f"## Falsification criteria\n\n{falsification}\n\n"
        f"## Human-executable test or rubric review\n\n{protocol}\n"
    )


def _a2ui_messages(digest: str, kind: str, confidence: float) -> List[Dict[str, Any]]:
    try:
        from novelty_vault import build_a2ui_messages  # type: ignore[import]
    except Exception:
        return []
    entry = {
        "artifact_sha256": digest,
        "novelty_score": confidence,
        "risk_score": 0.12 if kind == "physical" else 0.45,
        "verification": {
            "passed": True,
            "reason_code": "LEAP_PENDING_HUMAN_PROTOCOL",
            "duration_ms": 0,
            "tiers": {"sandbox": True},
        },
    }
    return build_a2ui_messages(entry)


def _existing_dossier(root: Path, digest: str) -> Optional[str]:
    base = root / PENDING_DIR
    if not base.is_dir():
        return None
    for alert_path in sorted(base.glob("*/alert.json"), reverse=True)[:200]:
        try:
            payload = json.loads(alert_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if payload.get("artifact_sha256") == digest:
            return alert_path.parent.name
    return None


def package_dossier(
    *,
    root: Path | str,
    statement: str,
    expected_mechanism: str,
    derivation: str,
    falsification_criteria: str,
    protocol: str,
    kind: str,
    confidence: float,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Write an immutable leap dossier beneath ``<root>/pending_leaps``."""
    if kind not in ("physical", "rubric_redefinition"):
        raise ValueError(f"unsupported leap kind: {kind}")
    fields = {
        "statement": statement,
        "expected_mechanism": expected_mechanism,
        "derivation": derivation,
        "falsification_criteria": falsification_criteria,
        "protocol": protocol,
    }
    for name, value in fields.items():
        if len(str(value or "").strip()) < 20:
            raise ValueError(f"dossier field '{name}' is missing or too short")
    base = (Path(root) / "ip_quarantine").resolve()
    digest = _digest({**fields, "kind": kind})
    existing = _existing_dossier(base, digest)
    relative_root = f"ip_quarantine/{PENDING_DIR}"
    if existing:
        folder = existing
        return {
            "status": "duplicate",
            "folder": folder,
            "path": f"{relative_root}/{folder}",
            "sha256": digest,
            "kind": kind,
            "confidence": round(max(0.0, min(1.0, float(confidence))), 6),
            "a2ui_count": 0,
            "alert": {
                "record_type": "sask_pending_leap",
                "artifact_sha256": digest,
                "kind": kind,
                "folder": folder,
                "status": "duplicate",
            },
            "a2ui": [],
        }
    created_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    folder = f"{_utc_stamp(now)}_{_slug(statement)}"
    title = "Pending physical-boundary leap" if kind == "physical" else "Pending rubric redefinition"
    dossier = _render_markdown(
        title=title,
        statement=statement,
        expected_mechanism=expected_mechanism,
        derivation=derivation,
        falsification=falsification_criteria,
        protocol=protocol,
        kind=kind,
        confidence=float(confidence),
        digest=digest,
        created_at=created_at,
    )
    alert = {
        "schema": SCHEMA_VERSION,
        "record_type": "sask_pending_leap",
        "artifact_sha256": digest,
        "kind": kind,
        "confidence": round(max(0.0, min(1.0, float(confidence))), 6),
        "folder": folder,
        "created_at": created_at,
        "review_action": "sask.human_protocol_review",
        "status": "pending",
    }
    messages = _a2ui_messages(digest, kind, float(confidence))
    parts = (PENDING_DIR, folder)
    writer = quarantine_writer(base)
    with writer:
        writer.write_text(*parts, "hypothesis.md", text=dossier)
        writer.write_text(*parts, "derivation.md", text=derivation)
        writer.write_text(*parts, "falsification.md", text=falsification_criteria)
        writer.write_text(*parts, "protocol.md", text=protocol)
        writer.write_text(
            *parts, "alert.json", text=json.dumps(alert, indent=2, sort_keys=True)
        )
        for message in messages:
            writer.append_line(*parts, "a2ui.jsonl", record=message)
    return {
        "status": "packaged",
        "folder": folder,
        "path": f"{relative_root}/{folder}",
        "sha256": digest,
        "kind": kind,
        "confidence": alert["confidence"],
        "a2ui_count": len(messages),
        "alert": alert,
        "a2ui": messages,
    }
