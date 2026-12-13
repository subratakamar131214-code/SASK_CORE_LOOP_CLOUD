"""Local-only operator emergency queue for SASK.

When a ``HIGH``-severity audit alert or any permission-gated action occurs, an
entry is written to ``emergency_inbox/<timestamp>_<id>.md`` with status
``PENDING_OPERATOR_REVIEW`` and explicit ``APPROVE`` / ``REJECT`` / ``DEFER``
instructions. Entries are deduplicated by content hash so the same alert is not
queued repeatedly.

This module is local-only: it never opens a network socket and never reads or
writes secrets. The inbox directory is gitignored so operator queues are not
committed.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

STATUS_PENDING = "PENDING_OPERATOR_REVIEW"
STATUS_APPROVED = "APPROVED"
STATUS_REJECTED = "REJECTED"
STATUS_DEFERRED = "DEFERRED"
VALID_DECISIONS = {
    "approve": STATUS_APPROVED,
    "reject": STATUS_REJECTED,
    "defer": STATUS_DEFERRED,
}
INBOX_DIRNAME = "emergency_inbox"
_SLUG_RE = re.compile(r"[^a-z0-9]+")


class InboxError(ValueError):
    """Raised when a write would escape the emergency inbox."""


def _slug(text: Any, limit: int = 40) -> str:
    cleaned = _SLUG_RE.sub("-", str(text or "").strip().lower()).strip("-")
    return (cleaned or "alert")[:limit].strip("-") or "alert"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _stamp(moment: Optional[datetime] = None) -> str:
    value = moment or datetime.now(timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _entry_hash(entry: Mapping[str, Any]) -> str:
    payload = {
        "severity": entry.get("severity"),
        "trigger_reason": entry.get("trigger_reason"),
        "affected_module": entry.get("affected_module"),
        "summary": entry.get("summary"),
        "required_action": entry.get("required_action"),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class EmergencyInbox:
    """File-backed operator review queue restricted to ``emergency_inbox/``."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root).resolve()
        self.base = (self.root / INBOX_DIRNAME).resolve()
        self.base.mkdir(parents=True, exist_ok=True)

    # -- path guard --------------------------------------------------------

    def _guard(self, path: Path) -> Path:
        resolved = Path(path).resolve()
        if resolved != self.base and self.base not in resolved.parents:
            raise InboxError(f"refusing to write outside emergency inbox: {path}")
        return resolved

    # -- write -------------------------------------------------------------

    def raise_alert(
        self,
        *,
        subject: str,
        reason: str,
        module: str = "",
        summary: str = "",
        severity: str = "HIGH",
        required_action: str = "approve",
        details: Optional[Mapping[str, Any]] = None,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Queue one alert for operator review; deduplicates pending entries."""
        entry = {
            "severity": str(severity or "HIGH").upper(),
            "trigger_reason": str(reason or "").strip() or "unspecified trigger",
            "affected_module": str(module or "").strip() or "unknown",
            "summary": str(summary or subject or "").strip(),
            "required_action": str(required_action or "approve").strip().lower(),
        }
        digest = _entry_hash(entry)

        existing = self._find_pending_by_hash(digest)
        if existing is not None:
            return {
                "status": "deduplicated",
                "queue_status": STATUS_PENDING,
                "path": str(existing),
                "content_hash": digest,
                "message": "an identical alert is already pending operator review",
            }

        moment = now or datetime.now(timezone.utc)
        identifier = f"{_slug(subject, 32)}-{digest[:8]}"
        filename = f"{_stamp(moment)}_{identifier}.md"
        target = self._guard(self.base / filename)
        target.parent.mkdir(parents=True, exist_ok=True)

        lines = [
            f"# EMERGENCY INBOX — {subject}",
            "",
            f"- status: {STATUS_PENDING}",
            f"- severity: {entry['severity']}",
            f"- timestamp: {moment.astimezone(timezone.utc).isoformat()}",
            f"- id: {identifier}",
            f"- content_hash: {digest}",
            f"- trigger_reason: {entry['trigger_reason']}",
            f"- affected_module: {entry['affected_module']}",
            f"- required_action: {entry['required_action']}",
            f"- resolved_at: ",
            "",
            "## Summary",
            entry["summary"] or "_no summary provided_",
            "",
            "## Details",
            "```json",
            json.dumps(dict(details or {}), indent=2, sort_keys=True, default=str),
            "```",
            "",
            "## Operator instructions",
            "This item is PENDING_OPERATOR_REVIEW. The loop will not act on it "
            "until you decide.",
            "",
            "- APPROVE: reply `approve <id>` (or run "
            f"`python -m crypto_audit.cli --decide {identifier} approve`) to "
            "permit the action once.",
            "- REJECT: reply `reject <id>` (or `--decide {identifier} reject`) to "
            "deny and keep the action blocked.",
            "- DEFER: reply `defer <id>` (or "
            f"`--decide {identifier} defer`) to keep "
            "the item queued for later review.",
            "",
        ]
        target.write_text("\n".join(lines), encoding="utf-8")
        return {
            "status": "pending_operator_review",
            "queue_status": STATUS_PENDING,
            "path": str(target),
            "id": identifier,
            "content_hash": digest,
            "severity": entry["severity"],
            "required_action": entry["required_action"],
        }

    # -- read --------------------------------------------------------------

    @staticmethod
    def _parse(path: Path) -> Dict[str, Any]:
        entry: Dict[str, Any] = {"path": str(path), "filename": path.name}
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return entry
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped.startswith("- "):
                continue
            key, _, value = stripped[2:].partition(":")
            key = key.strip()
            value = value.strip()
            if key:
                entry[key] = value
        entry["pending"] = entry.get("status") == STATUS_PENDING
        return entry

    def items(self) -> List[Dict[str, Any]]:
        rows = [self._parse(path) for path in sorted(self.base.glob("*.md"))]
        return rows

    def pending(self) -> List[Dict[str, Any]]:
        return [row for row in self.items() if row.get("pending")]

    def _find_pending_by_hash(self, digest: str) -> Optional[Path]:
        for row in self.pending():
            if row.get("content_hash") == digest:
                path = row.get("path")
                if path:
                    return Path(path)
        return None

    # -- resolve -----------------------------------------------------------

    def resolve(self, identifier: str, decision: str) -> Dict[str, Any]:
        """Mark a queued item APPROVED/REJECTED/DEFERRED."""
        key = str(decision or "").strip().lower()
        if key not in VALID_DECISIONS:
            raise InboxError(f"unknown decision '{decision}' (use approve/reject/defer)")
        target_status = VALID_DECISIONS[key]
        for path in sorted(self.base.glob(f"*_{identifier}.md")):
            text = path.read_text(encoding="utf-8")
            resolved_at = _utc_now()
            updated = re.sub(
                r"^- status:.*$", f"- status: {target_status}", text, flags=re.MULTILINE
            )
            updated = re.sub(
                r"^- resolved_at:.*$",
                f"- resolved_at: {resolved_at}",
                updated,
                flags=re.MULTILINE,
            )
            self._guard(path).write_text(updated, encoding="utf-8")
            return {
                "resolved": True,
                "id": identifier,
                "status": target_status,
                "path": str(path),
                "resolved_at": resolved_at,
            }
        return {"resolved": False, "id": identifier, "reason": "not_found"}

    # -- surfacing ---------------------------------------------------------

    def cycle_header(self) -> str:
        """One-line header for the top of cycle logs ('' when the queue is empty)."""
        pending = self.pending()
        if not pending:
            return ""
        severities = sorted({str(row.get("severity") or "?") for row in pending})
        return (
            f"EMERGENCY INBOX: {len(pending)} item(s) {STATUS_PENDING} "
            f"[severity: {', '.join(severities)}] — operate emergency_inbox/ "
            "APPROVE/REJECT/DEFER before acting"
        )

    def status(self) -> Dict[str, Any]:
        items = self.items()
        pending = [row for row in items if row.get("pending")]
        return {
            "engine": "emergency_inbox",
            "inbox_root": str(self.base),
            "pending": len(pending),
            "total": len(items),
            "items": [
                {
                    "id": row.get("id"),
                    "status": row.get("status"),
                    "severity": row.get("severity"),
                    "trigger_reason": row.get("trigger_reason"),
                    "affected_module": row.get("affected_module"),
                }
                for row in pending
            ],
        }

    def format_status(self, limit: int = 5) -> str:
        pending = self.pending()
        if not pending:
            return f"EMERGENCY INBOX: clear ({len(self.items())} historical item(s))"
        lines = [
            f"EMERGENCY INBOX: {len(pending)} PENDING_OPERATOR_REVIEW",
            f"  (queue: {self.base})",
        ]
        for row in pending[: max(1, limit)]:
            lines.append(
                f"  - [{row.get('severity')}] {row.get('id')}: "
                f"{row.get('trigger_reason')} ({row.get('affected_module')})"
            )
        if len(pending) > limit:
            lines.append(f"  ... {len(pending) - limit} more")
        return "\n".join(lines)


def raise_alert(root: Path | str, **kwargs: Any) -> Dict[str, Any]:
    """Module-level convenience wrapper around :meth:`EmergencyInbox.raise_alert`."""
    return EmergencyInbox(root).raise_alert(**kwargs)


def route_high_findings(
    root: Path | str,
    findings: List[Mapping[str, Any]],
    *,
    module: str = "crypto_audit",
) -> List[Dict[str, Any]]:
    """Queue every ``HIGH``-severity scan finding for operator review."""
    inbox = EmergencyInbox(root)
    routed: List[Dict[str, Any]] = []
    for finding in findings or []:
        if str(finding.get("severity", "")).upper() != "HIGH":
            continue
        routed.append(
            inbox.raise_alert(
                subject=str(finding.get("rule") or "high-severity finding"),
                reason=str(finding.get("message") or finding.get("rule") or "HIGH finding"),
                module=str(finding.get("path") or module),
                summary=(
                    f"{finding.get('rule')} at {finding.get('path')}:"
                    f"{finding.get('line')} — {finding.get('message')}"
                ),
                severity="HIGH",
                required_action="approve",
                details=dict(finding),
            )
        )
    return routed
