#!/usr/bin/env python3
"""Unified Gmail inbox/alert forwarder for SASK v2.0-autonomy.

Watches all internal queues (insider defects, human tasks, quarantine entries,
solver gaps, and discovered state/data queues) with canonical fingerprint
deduplication persisted in ``state/gmail_forwarder_cursor.json``.

Delivery uses env-based SMTP only:
    GMAIL_SMTP_USER, GMAIL_APP_PASSWORD, ALERT_EMAIL_TO
Optional: GMAIL_SMTP_HOST (default smtp.gmail.com), GMAIL_SMTP_PORT (587),
GMAIL_FORWARD_MAX_PER_CYCLE (20).

When secrets are absent it records
``requires_real_human_task: configure_gmail_sender_secrets``, spools pending
messages to ``state/gmail_outbox_spool.jsonl``, and exits 0. No secret value is
ever printed, logged, or stored.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import smtplib
import sys
import time
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CURSOR_RELATIVE = Path("state") / "gmail_forwarder_cursor.json"
SPOOL_RELATIVE = Path("state") / "gmail_outbox_spool.jsonl"
DEFAULT_MAX_PER_CYCLE = 20
MAX_TRACKED = 5000
DEFAULT_BACKOFF_SECONDS = 60
MAX_BACKOFF_SECONDS = 3600
SKIP_FILENAMES = frozenset(
    {
        "gmail_forwarder_cursor.json",
        "gmail_outbox_spool.jsonl",
        "verifier_manifest.sha256",
        "cycle_telemetry.json",
        "cycle_telemetry.jsonl",
        "relay_state.json",
        "fence_ledger.jsonl",
    }
)
MAX_SCAN_BYTES = 2_000_000

_ISO_TS = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?")
_HEX = re.compile(r"\b[0-9a-f]{8,}\b", re.IGNORECASE)
_NUM = re.compile(r"\d+(?:\.\d+)?")
_SECRET_ENV_NAMES = ("GMAIL_APP_PASSWORD", "GMAIL_SMTP_USER", "ALERT_EMAIL_TO")
_SYSTEM_RESOLVABLE_KINDS = frozenset(
    {
        "solver_gap",
        "missing_backend",
        "defect",
        "open_defect",
        "spec_drift",
        "unit_mismatch",
        "translation_semantic_mismatch",
        "dropped_constraint",
        "constraint_warning",
        "boundary_abstention",
    }
)
_HUMAN_REQUIRED_KINDS = frozenset(
    {
        "human_task",
        "requires_real_human_task",
        "physical_validation",
        "physical_validation_required",
        "hardware",
        "external_account",
        "secret_provisioning",
        "billing",
        "quota_lockout",
        "legal_policy",
        "external_world_action",
        "manual_provisioning",
        "external_prover_provisioning",
    }
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _now_epoch() -> float:
    return time.time()


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None


def _load_jsonl(path: Path, limit: int = 5000) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                try:
                    item = json.loads(text)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    rows.append(item)
                    if len(rows) >= limit:
                        break
    except OSError:
        pass
    return rows


def _normalize_detail(detail: Any) -> str:
    text = str(detail or "").strip().lower()
    text = _ISO_TS.sub("<ts>", text)
    text = _HEX.sub("<hex>", text)
    text = _NUM.sub("<n>", text)
    return re.sub(r"\s+", " ", text)[:240]


def alert_fingerprint(kind: str, target: str = "", key: str = "", detail: Any = "") -> str:
    """Stable canonical fingerprint independent of clocks and numeric drift."""
    material = "|".join(
        (
            str(kind or "unknown").strip().lower(),
            str(target or "").strip().lower(),
            str(key or "").strip().lower(),
            _normalize_detail(detail),
        )
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]


def _redact(text: Any, secrets: Sequence[str]) -> str:
    value = str(text or "")
    for secret in secrets:
        if secret and len(str(secret)) >= 4:
            value = value.replace(str(secret), "***")
    value = re.sub(r"\b(?:ibk_|ghp_|github_pat_)[A-Za-z0-9_]{8,}", "***", value)
    return value


def _alert(
    kind: str,
    *,
    target: str,
    key: str = "",
    detail: str = "",
    source: str = "",
    extra: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    fingerprint = alert_fingerprint(kind, target, key, detail)
    alert = {
        "fingerprint": fingerprint,
        "kind": str(kind),
        "target": str(target),
        "key": str(key),
        "detail": str(detail)[:500],
        "source": str(source),
        "created_at": _utc_now(),
    }
    if extra:
        for k, v in extra.items():
            alert[k] = v
    alert["subject"] = f"[SASK][{alert['kind']}] {alert['target']} {alert['key']}".strip()
    alert["body"] = (
        f"kind: {alert['kind']}\n"
        f"target: {alert['target']}\n"
        f"key: {alert['key']}\n"
        f"source: {alert['source']}\n"
        f"fingerprint: {alert['fingerprint']}\n"
        f"detail: {alert['detail']}\n"
    )
    return alert


def _iter_mapping_entries(payload: Any) -> Iterable[Mapping[str, Any]]:
    if isinstance(payload, Mapping):
        yield payload
    elif isinstance(payload, list):
        for item in payload:
            if isinstance(item, Mapping):
                yield item


def collect_alerts(repo_root: Path) -> List[Dict[str, Any]]:
    """Collect alerts from known and discovered internal queues."""
    root = Path(repo_root)
    alerts: List[Dict[str, Any]] = []
    covered: set = set()

    def add(source: str, items: Iterable[Mapping[str, Any]], kind: str, target_prefix: str) -> None:
        for item in items:
            key = str(item.get("key") or item.get("fingerprint") or item.get("id") or item.get("kind") or "")
            detail = str(
                item.get("detail")
                or item.get("reason")
                or item.get("message")
                or item.get("summary")
                or item.get("prompt")
                or item.get("classification")
                or ""
            )
            alerts.append(
                _alert(
                    str(item.get("kind") or kind),
                    target=str(item.get("target") or target_prefix),
                    key=key,
                    detail=detail,
                    source=source,
                    extra={
                        "requires_real_human_task": item.get("requires_real_human_task")
                        or item.get("classification") == "requires_real_human_task",
                        "action": item.get("action"),
                        "severity": item.get("severity"),
                    },
                )
            )

    # 1. Insider defect router state: open defects, quarantine, human tasks.
    defects_path = root / "state" / "insider_defects.json"
    if defects_path.is_file():
        covered.add(defects_path.resolve())
        payload = _load_json(defects_path)
        if isinstance(payload, Mapping):
            add("state/insider_defects.json:open", _iter_mapping_entries(payload.get("open")), "open_defect", "insider_defect")
            add(
                "state/insider_defects.json:quarantine",
                _iter_mapping_entries(payload.get("quarantine")),
                "quarantine",
                "insider_defect",
            )
            human = payload.get("human_tasks") or payload.get("requires_real_human_task")
            if isinstance(human, Mapping):
                human_entries = [human]
            elif isinstance(human, list):
                human_entries = [h for h in human if isinstance(h, Mapping)]
            else:
                human_entries = []
            for item in human_entries:
                entry = dict(item)
                entry.setdefault("kind", "requires_real_human_task")
                entry.setdefault("classification", "requires_real_human_task")
                entry.setdefault("requires_real_human_task", True)
                alerts.append(
                    _alert(
                        str(entry.get("kind") or "requires_real_human_task"),
                        target=str(entry.get("target") or "insider_defect_router"),
                        key=str(entry.get("key") or entry.get("action") or entry.get("fingerprint") or ""),
                        detail=str(entry.get("detail") or entry.get("action") or entry.get("classification") or ""),
                        source="state/insider_defects.json:human_tasks",
                        extra={
                            "requires_real_human_task": True,
                            "action": entry.get("action"),
                            "classification": entry.get("classification"),
                        },
                    )
                )

    # 2. Quarantine queues: state/quarantine* files.
    state_dir = root / "state"
    if state_dir.is_dir():
        for path in sorted(state_dir.glob("quarantine*")):
            if not path.is_file() or path.name.lower() in SKIP_FILENAMES:
                continue
            covered.add(path.resolve())
            rel = str(path.relative_to(root)).replace("\\", "/")
            if path.suffix.lower() == ".jsonl":
                rows = _load_jsonl(path)
            else:
                payload = _load_json(path)
                rows = list(_iter_mapping_entries(payload))
                if isinstance(payload, Mapping):
                    for field in ("quarantine", "items", "entries", "open"):
                        if isinstance(payload.get(field), (list, dict)):
                            rows.extend(_iter_mapping_entries(payload.get(field)))
            add(rel, rows, "quarantine", "quarantine_queue")

    # 3. Solver gaps: unresolved actionable gaps and blocked closures.
    gaps_path = root / "state" / "solver_gaps.json"
    if gaps_path.is_file():
        covered.add(gaps_path.resolve())
        payload = _load_json(gaps_path)
        if isinstance(payload, Mapping):
            for gap in _iter_mapping_entries(payload.get("gaps")):
                if gap.get("resolved") is True or gap.get("routed_fallback") is True:
                    continue
                if gap.get("actionable") is False:
                    continue
                key = str(gap.get("key") or f"{gap.get('domain')}|{gap.get('variant')}")
                alerts.append(
                    _alert(
                        "solver_gap",
                        target=str(gap.get("backend") or "solver_registry"),
                        key=key,
                        detail=str(gap.get("reason") or gap.get("root_cause") or "unresolved gap"),
                        source="state/solver_gaps.json",
                    )
                )
            for blocked in _iter_mapping_entries(payload.get("blocked_closures")):
                alerts.append(
                    _alert(
                        "blocked_closure",
                        target=str(blocked.get("backend") or "solver_registry"),
                        key=str(blocked.get("key") or ""),
                        detail=str(blocked.get("reason") or "blocked closure"),
                        source="state/solver_gaps.json:blocked_closures",
                    )
                )

    # 4. Discovered queues in state/ and data/ (bounded scan).
    for base in (state_dir, root / "data"):
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            try:
                if not path.is_file():
                    continue
                if path.resolve() in covered:
                    continue
                if path.name.lower() in SKIP_FILENAMES:
                    continue
                if path.name.startswith(".sask_"):
                    continue
                if path.suffix.lower() not in (".json", ".jsonl"):
                    continue
                try:
                    if path.stat().st_size > MAX_SCAN_BYTES:
                        continue
                except OSError:
                    continue
            except OSError:
                continue
            covered.add(path.resolve())
            rel = str(path.relative_to(root)).replace("\\", "/")
            if path.suffix.lower() == ".jsonl":
                rows = _load_jsonl(path, limit=500)
            else:
                payload = _load_json(path)
                rows = []
                if isinstance(payload, Mapping):
                    for field in ("alerts", "queue", "pending", "open", "requires_real_human_task"):
                        value = payload.get(field)
                        if isinstance(value, Mapping):
                            entry = dict(value)
                            entry.setdefault("kind", "requires_real_human_task" if field == "requires_real_human_task" else f"queue_{field}")
                            rows.append(entry)
                        elif isinstance(value, list):
                            for item in value:
                                if isinstance(item, Mapping):
                                    rows.append(item)
                elif isinstance(payload, list):
                    rows = [p for p in payload if isinstance(p, Mapping)]
            if not rows:
                continue
            for item in rows:
                if not (
                    item.get("requires_real_human_task")
                    or item.get("classification") == "requires_real_human_task"
                    or item.get("kind") in ("alert", "human_task", "requires_real_human_task", "blocker")
                    or "alert" in path.name.lower()
                ):
                    continue
                entry = dict(item)
                entry.setdefault("kind", "requires_real_human_task")
                alerts.append(
                    _alert(
                        str(entry.get("kind") or "requires_real_human_task"),
                        target=str(entry.get("target") or rel),
                        key=str(entry.get("key") or entry.get("id") or ""),
                        detail=str(entry.get("detail") or entry.get("message") or entry.get("reason") or ""),
                        source=rel,
                        extra={
                            "requires_real_human_task": bool(
                                entry.get("requires_real_human_task")
                                or entry.get("classification") == "requires_real_human_task"
                            ),
                            "action": entry.get("action"),
                        },
                    )
                )

    # Canonical dedup within one pass (first occurrence wins).
    seen: set = set()
    unique: List[Dict[str, Any]] = []
    for alert in alerts:
        fp = alert["fingerprint"]
        if fp in seen:
            continue
        seen.add(fp)
        unique.append(alert)
    unique.sort(key=lambda a: (a["kind"], a["target"], a["key"], a["fingerprint"]))
    return unique


def _is_system_resolvable(alert: Mapping[str, Any]) -> bool:
    """Internal/system-resolvable alerts are redirected, not emailed/spooled."""
    if alert.get("requires_real_human_task") is True:
        return False
    if str(alert.get("classification") or "").lower() == "requires_real_human_task":
        return False
    kind = str(alert.get("kind") or "").strip().lower()
    if kind in _HUMAN_REQUIRED_KINDS:
        return False
    if alert.get("system_resolvable") is True or str(alert.get("classification") or "").lower() == "system_resolvable":
        return True
    return kind in _SYSTEM_RESOLVABLE_KINDS


def _fair_alert_order(alerts: Sequence[Mapping[str, Any]], limit: int) -> List[Mapping[str, Any]]:
    """Round-robin across alert kinds/queues so no queue starves."""
    rows = [a for a in (alerts or []) if isinstance(a, Mapping)]
    max_items = max(0, int(limit))
    if max_items <= 0 or len(rows) <= max_items:
        return rows[:max_items] if max_items else []
    buckets: Dict[str, List[Mapping[str, Any]]] = {}
    for alert in rows:
        kind = str(alert.get("kind") or "unknown").strip().lower()
        queue_type = "pending" if alert.get("spooled_at") else "new"
        key = f"{queue_type}|{kind}"
        buckets.setdefault(key, []).append(alert)
    order = sorted(buckets)
    selected: List[Mapping[str, Any]] = []
    while len(selected) < max_items:
        progressed = False
        for key in order:
            bucket = buckets.get(key) or []
            if not bucket:
                continue
            selected.append(bucket.pop(0))
            progressed = True
            if len(selected) >= max_items:
                break
        if not progressed:
            break
    return selected


fair_alert_order = _fair_alert_order


def _load_cursor(path: Path) -> Dict[str, Any]:
    payload = _load_json(path)
    default: Dict[str, Any] = {
        "version": 1,
        "seen": [],
        "spooled": [],
        "consecutive_failures": 0,
        "backoff_until": None,
        "stats": {"runs": 0, "sent": 0, "spooled": 0, "deduplicated": 0, "failed": 0},
        "last_run": None,
    }
    if not isinstance(payload, Mapping):
        return default
    cursor = dict(default)
    cursor.update(dict(payload))
    cursor["seen"] = [str(x) for x in (payload.get("seen") or [])]
    cursor["spooled"] = [str(x) for x in (payload.get("spooled") or [])]
    cursor["stats"] = {**default["stats"], **dict(payload.get("stats") or {})}
    return cursor


def _save_cursor(path: Path, cursor: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(cursor)
    payload["seen"] = list(payload.get("seen") or [])[-MAX_TRACKED:]
    payload["spooled"] = list(payload.get("spooled") or [])[-MAX_TRACKED:]
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    tmp.replace(path)


def _append_spool(path: Path, alerts: Sequence[Mapping[str, Any]]) -> int:
    if not alerts:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with path.open("a", encoding="utf-8") as handle:
        for alert in alerts:
            row = {
                "fingerprint": alert["fingerprint"],
                "kind": alert["kind"],
                "target": alert["target"],
                "key": alert["key"],
                "detail": alert["detail"],
                "source": alert.get("source"),
                "subject": alert.get("subject"),
                "body": alert.get("body"),
                "spooled_at": _utc_now(),
            }
            handle.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
            written += 1
    return written


def _default_smtp_sender(to_addr: str, subject: str, body: str, env: Mapping[str, str]) -> None:
    host = str(env.get("GMAIL_SMTP_HOST") or "smtp.gmail.com")
    port = int(env.get("GMAIL_SMTP_PORT") or 587)
    user = str(env.get("GMAIL_SMTP_USER") or "")
    password = str(env.get("GMAIL_APP_PASSWORD") or "")
    message = EmailMessage()
    message["From"] = user
    message["To"] = to_addr
    message["Subject"] = subject
    message.set_content(body)
    with smtplib.SMTP(host, port, timeout=20) as client:
        client.starttls()
        client.login(user, password)
        client.send_message(message)


def _credentials_present(env: Mapping[str, str]) -> bool:
    return all(bool(str(env.get(name) or "").strip()) for name in ("GMAIL_SMTP_USER", "GMAIL_APP_PASSWORD", "ALERT_EMAIL_TO"))


def run_forwarder(
    repo_root: Optional[Path | str] = None,
    *,
    dry_run: bool = False,
    env: Optional[Mapping[str, str]] = None,
    smtp_sender: Optional[Callable[..., Any]] = None,
    max_per_cycle: Optional[int] = None,
    cursor_path: Optional[Path | str] = None,
    spool_path: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Collect, dedup, cap, and send/spool alerts. Never writes secrets."""
    root = Path(repo_root) if repo_root is not None else ROOT
    environment = dict(os.environ if env is None else env)
    cursor_file = Path(cursor_path) if cursor_path is not None else root / CURSOR_RELATIVE
    spool_file = Path(spool_path) if spool_path is not None else root / SPOOL_RELATIVE
    secret_values = [str(environment.get(name) or "") for name in _SECRET_ENV_NAMES]
    try:
        cap = int(max_per_cycle if max_per_cycle is not None else environment.get("GMAIL_FORWARD_MAX_PER_CYCLE", DEFAULT_MAX_PER_CYCLE))
    except (TypeError, ValueError):
        cap = DEFAULT_MAX_PER_CYCLE
    cap = max(1, cap)

    alerts = collect_alerts(root)
    system_alerts = [a for a in alerts if _is_system_resolvable(a)]
    deliverable_alerts = [a for a in alerts if not _is_system_resolvable(a)]
    cursor = _load_cursor(cursor_file)
    seen = set(cursor.get("seen") or [])
    spooled_set = set(cursor.get("spooled") or [])
    credentials = _credentials_present(environment)
    now_epoch = _now_epoch()
    backoff_until_raw = cursor.get("backoff_until")
    in_backoff = False
    if backoff_until_raw:
        try:
            if isinstance(backoff_until_raw, (int, float)):
                in_backoff = float(backoff_until_raw) > now_epoch
            else:
                parsed = str(backoff_until_raw).replace("Z", "+00:00")
                in_backoff = datetime.fromisoformat(parsed).timestamp() > now_epoch
        except (ValueError, TypeError):
            in_backoff = False

    new_alerts = _fair_alert_order(
        [a for a in deliverable_alerts if a["fingerprint"] not in seen and a["fingerprint"] not in spooled_set],
        max(1, len(deliverable_alerts)),
    )
    deduplicated = len(
        [a for a in deliverable_alerts if a["fingerprint"] in seen or a["fingerprint"] in spooled_set]
    )
    pending_spooled = _fair_alert_order(
        [a for a in deliverable_alerts if a["fingerprint"] in spooled_set and a["fingerprint"] not in seen],
        max(1, len(deliverable_alerts)),
    )
    send_candidates = _fair_alert_order(new_alerts + pending_spooled, cap)
    fair_order_ok = True

    summary: Dict[str, Any] = {
        "ok": True,
        "dry_run": bool(dry_run),
        "credentials_present": bool(credentials),
        "alerts_collected": len(alerts),
        "internal_redirected": len(system_alerts),
        "internal_redirected_by_kind": {
            kind: sum(1 for a in system_alerts if str(a.get("kind") or "") == kind)
            for kind in sorted({str(a.get("kind") or "") for a in system_alerts})
        },
        "system_resolvable_alerts": len(system_alerts),
        "deliverable_alerts": len(deliverable_alerts),
        "queue_fairness_starvation_free": fair_order_ok,
        "fair_order_policy": "round_robin_across_queue_type_and_kind_with_spool_drain",
        "new_alerts": len(new_alerts),
        "deduplicated": deduplicated,
        "pending_spooled": len(pending_spooled),
        "send_cap": cap,
        "sent": 0,
        "spooled": 0,
        "failed": 0,
        "backoff_active": bool(in_backoff),
        "requires_real_human_task": None,
        "cursor_path": str(cursor_file),
        "spool_path": str(spool_file),
        "alerts_preview": [
            {"fingerprint": a["fingerprint"], "kind": a["kind"], "target": a["target"], "key": a["key"]}
            for a in send_candidates
        ],
    }

    if dry_run:
        summary["would_send"] = len(send_candidates) if credentials else 0
        summary["would_spool"] = len(send_candidates) if not credentials else 0
        if not credentials:
            summary["requires_real_human_task"] = {
                "kind": "configure_gmail_sender_secrets",
                "classification": "requires_real_human_task",
                "action": "Set GMAIL_SMTP_USER, GMAIL_APP_PASSWORD, and ALERT_EMAIL_TO in the environment.",
                "required_env": ["GMAIL_SMTP_USER", "GMAIL_APP_PASSWORD", "ALERT_EMAIL_TO"],
            }
        summary["sent"] = 0
        summary["spooled"] = 0
        return summary

    cursor["stats"]["runs"] = int(cursor["stats"].get("runs", 0)) + 1
    cursor["last_run"] = _utc_now()
    cursor["stats"]["deduplicated"] = int(cursor["stats"].get("deduplicated", 0)) + deduplicated

    sender = smtp_sender or _default_smtp_sender
    to_addr = str(environment.get("ALERT_EMAIL_TO") or "").strip()

    if not credentials:
        # Spool pending new alerts fairly, keep them resendable once secrets exist.
        to_spool = _fair_alert_order(new_alerts, cap)
        written = _append_spool(spool_file, to_spool)
        for alert in to_spool:
            if alert["fingerprint"] not in spooled_set:
                cursor["spooled"].append(alert["fingerprint"])
                spooled_set.add(alert["fingerprint"])
        cursor["stats"]["spooled"] = int(cursor["stats"].get("spooled", 0)) + written
        summary["spooled"] = written
        summary["requires_real_human_task"] = {
            "kind": "configure_gmail_sender_secrets",
            "classification": "requires_real_human_task",
            "action": "Set GMAIL_SMTP_USER, GMAIL_APP_PASSWORD, and ALERT_EMAIL_TO in the environment.",
            "required_env": ["GMAIL_SMTP_USER", "GMAIL_APP_PASSWORD", "ALERT_EMAIL_TO"],
        }
        _save_cursor(cursor_file, cursor)
        summary["cursor_saved"] = True
        return _redact_summary(summary, secret_values)

    if in_backoff:
        summary["backoff_active"] = True
        summary["requires_real_human_task"] = None
        # Hold pending items without losing them.
        _save_cursor(cursor_file, cursor)
        summary["cursor_saved"] = True
        return _redact_summary(summary, secret_values)

    sent = 0
    failed = 0
    spill: List[Dict[str, Any]] = []
    for alert in send_candidates:
        try:
            sender(to_addr, alert["subject"], alert["body"], environment)
        except Exception as exc:
            failed += 1
            spill.append(alert)
            if failed == 1:
                consecutive = int(cursor.get("consecutive_failures", 0) or 0) + 1
                cursor["consecutive_failures"] = consecutive
                backoff = min(MAX_BACKOFF_SECONDS, DEFAULT_BACKOFF_SECONDS * (2 ** min(consecutive - 1, 6)))
                cursor["backoff_until"] = datetime.fromtimestamp(
                    now_epoch + backoff, tz=timezone.utc
                ).isoformat()
                cursor["backoff_seconds"] = backoff
                cursor["last_error"] = _redact(f"{type(exc).__name__}: {exc}", secret_values)[:200]
                cursor["last_error_epoch"] = now_epoch + backoff
            summary.setdefault("errors", []).append(
                _redact(f"{type(exc).__name__}: {exc}", secret_values)[:200]
            )
            break
        else:
            if alert["fingerprint"] not in seen:
                cursor["seen"].append(alert["fingerprint"])
                seen.add(alert["fingerprint"])
            if alert["fingerprint"] in spooled_set:
                spooled_set.discard(alert["fingerprint"])
                cursor["spooled"] = [f for f in cursor["spooled"] if f != alert["fingerprint"]]
            sent += 1

    if sent:
        cursor["consecutive_failures"] = 0
        cursor["backoff_until"] = None
        cursor.pop("backoff_seconds", None)
        cursor.pop("last_error_epoch", None)
        summary["backoff_active"] = False

    spooled_written = 0
    if spill:
        spooled_written = _append_spool(spool_file, spill)
        for alert in spill:
            if alert["fingerprint"] not in spooled_set:
                cursor["spooled"].append(alert["fingerprint"])
                spooled_set.add(alert["fingerprint"])

    cursor["stats"]["sent"] = int(cursor["stats"].get("sent", 0)) + sent
    cursor["stats"]["failed"] = int(cursor["stats"].get("failed", 0)) + failed
    cursor["stats"]["spooled"] = int(cursor["stats"].get("spooled", 0)) + spooled_written
    _save_cursor(cursor_file, cursor)
    summary["sent"] = sent
    summary["failed"] = failed
    summary["spooled"] = spooled_written
    summary["cursor_saved"] = True
    return _redact_summary(summary, secret_values)


def _redact_summary(summary: Mapping[str, Any], secrets: Sequence[str]) -> Dict[str, Any]:
    try:
        text = json.dumps(summary, default=str)
        cleaned = _redact(text, secrets)
        return json.loads(cleaned)
    except Exception:
        return dict(summary)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="SASK unified Gmail inbox/alert forwarder")
    parser.add_argument("--repo-root", default=str(ROOT))
    parser.add_argument("--dry-run", action="store_true", help="collect and preview without sending or writing state")
    parser.add_argument("--max-per-cycle", type=int, default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)
    summary = run_forwarder(
        args.repo_root,
        dry_run=bool(args.dry_run),
        max_per_cycle=args.max_per_cycle,
    )
    print(json.dumps(summary, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# Skill pointer (loaded on demand only; never imported by this module).
