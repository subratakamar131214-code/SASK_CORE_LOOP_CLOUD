"""Security adapter registry and Attack -> Triage -> Patch -> Verify pipeline."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .base import (
    REACHABILITY,
    SEVERITIES,
    STATUS_REJECTED,
    STATUS_SKIPPED,
    STATUS_SUCCESS,
    SecurityAdapter,
    SecurityResult,
    redact_secrets,
    validate_scope,
)
from .decepticon_adapter import DecepticonAdapter
from .shannon_adapter import ShannonAdapter
from .strix_adapter import StrixAdapter

__all__ = [
    "SecurityRegistry",
    "AdapterCollection",
    "SecurityCatalog",
    "default_security_adapters",
]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def default_security_adapters(**common: Any) -> List[SecurityAdapter]:
    return [
        DecepticonAdapter(**common),
        ShannonAdapter(**common),
        StrixAdapter(**common),
    ]


class AdapterCollection(list):
    """List of adapters that also supports lookup by name or role."""

    def _match(self, key: str) -> Optional[SecurityAdapter]:
        target = str(key).lower()
        for adapter in self:
            if adapter.name.lower() == target or adapter.role.lower() == target:
                return adapter
        return None

    def __contains__(self, item: Any) -> bool:
        if isinstance(item, str):
            return self._match(item) is not None
        return super().__contains__(item)

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str):
            adapter = self._match(key)
            if adapter is None:
                raise KeyError(key)
            return adapter
        return super().__getitem__(key)

    def get(self, key: str, default: Any = None) -> Any:
        adapter = self._match(str(key))
        return adapter if adapter is not None else default

    def keys(self) -> List[str]:
        return [adapter.name for adapter in self]

    def by_role(self, role: str) -> Optional[SecurityAdapter]:
        target = str(role).lower()
        for adapter in self:
            if adapter.role.lower() == target:
                return adapter
        return None


class SecurityCatalog(list):
    """Catalog list with name/role lookup."""

    def _match(self, key: str) -> Optional[Dict[str, Any]]:
        target = str(key).lower()
        for entry in self:
            if str(entry.get("name", "")).lower() == target or str(entry.get("role", "")).lower() == target:
                return entry
        return None

    def __contains__(self, item: Any) -> bool:
        if isinstance(item, str):
            return self._match(item) is not None
        return super().__contains__(item)

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str):
            entry = self._match(key)
            if entry is None:
                raise KeyError(key)
            return entry
        return super().__getitem__(key)

    def get(self, key: str, default: Any = None) -> Any:
        entry = self._match(str(key))
        return entry if entry is not None else default


def _finding_key(finding: Mapping[str, Any]) -> str:
    return str(
        finding.get("finding_id")
        or hashlib.sha256(
            json.dumps(
                {
                    "title": finding.get("title"),
                    "target": finding.get("target"),
                    "location": finding.get("location"),
                    "cwe": finding.get("cwe"),
                },
                sort_keys=True,
                default=str,
            ).encode("utf-8")
        ).hexdigest()[:16]
    )


class SecurityRegistry:
    """Discovers security adapters and runs the gated self-hardening loop."""

    def __init__(
        self,
        repo_root: Optional[Path | str] = None,
        *,
        adapters: Optional[Iterable[SecurityAdapter]] = None,
        provisioner: Any = None,
        fence_ledger: Any = None,
        telemetry_path: Optional[Path | str] = None,
        telemetry: bool = True,
        dry_run: bool = False,
        allowed_targets: Optional[Sequence[str]] = None,
    ) -> None:
        self.repo_root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[2]
        self.provisioner = provisioner
        self.fence_ledger = fence_ledger
        self.telemetry_path = (
            Path(telemetry_path) if telemetry_path is not None
            else self.repo_root / "cycle_telemetry.jsonl"
        )
        self.telemetry_enabled = bool(telemetry)
        self.dry_run = bool(dry_run)
        self.allowed_targets = [str(t) for t in (allowed_targets or [])]
        self._adapters: Dict[str, SecurityAdapter] = {}
        self._order: List[str] = []
        common = {
            "provisioner": provisioner,
            "repo_root": self.repo_root,
            "telemetry_path": self.telemetry_path,
            "telemetry": telemetry,
            "dry_run": dry_run,
            "allowed_targets": self.allowed_targets or None,
        }
        for adapter in (adapters if adapters is not None else default_security_adapters(**common)):
            self.register(adapter)

    # -- registration & discovery ----------------------------------------

    def register(self, adapter: SecurityAdapter) -> None:
        name = str(getattr(adapter, "name", "") or type(adapter).__name__)
        self._adapters[name] = adapter
        if name not in self._order:
            self._order.append(name)

    def unregister(self, name: str) -> bool:
        if name in self._adapters:
            del self._adapters[name]
            if name in self._order:
                self._order.remove(name)
            return True
        return False

    def _ordered(self) -> List[SecurityAdapter]:
        return [self._adapters[name] for name in self._order if name in self._adapters]

    def discover(self) -> AdapterCollection:
        return AdapterCollection(self._ordered())

    def adapters(self) -> AdapterCollection:
        return self.discover()

    def list_adapters(self) -> List[str]:
        return list(self._order)

    def available_adapters(self) -> AdapterCollection:
        return AdapterCollection([a for a in self._ordered() if a.is_available()])

    def unavailable_adapters(self) -> AdapterCollection:
        return AdapterCollection([a for a in self._ordered() if not a.is_available()])

    def get(self, name_or_role: str) -> Optional[SecurityAdapter]:
        target = str(name_or_role).lower()
        for adapter in self._ordered():
            if adapter.name.lower() == target or adapter.role.lower() == target:
                return adapter
        return None

    def catalog(self) -> SecurityCatalog:
        return SecurityCatalog([adapter.describe() for adapter in self._ordered()])

    def status(self) -> Dict[str, Any]:
        catalog = list(self.catalog())
        available = [entry for entry in catalog if entry.get("available")]
        unavailable = [entry for entry in catalog if not entry.get("available")]
        gated: List[Dict[str, Any]] = []
        for entry in unavailable:
            dependency = (entry.get("required_binaries") or [entry.get("name")])[0]
            gated.append(
                {
                    "adapter": entry.get("name"),
                    "role": entry.get("role"),
                    "dependency": dependency,
                    "status": STATUS_SKIPPED,
                    "queue": "gated_system",
                    "availability_reason": entry.get("availability_reason"),
                }
            )
        return {
            "available": available,
            "unavailable": unavailable,
            "available_names": [e["name"] for e in available],
            "unavailable_names": [e["name"] for e in unavailable],
            "catalog": catalog,
            "gated_system_queue": gated,
        }

    # -- telemetry --------------------------------------------------------

    def log_event(self, record_type: str, payload: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        event: Dict[str, Any] = {"record_type": record_type, "ts": _utc_now()}
        event.update(redact_secrets(dict(payload or {})))
        event["redacted"] = True
        if self.dry_run or not self.telemetry_enabled:
            return event
        try:
            self.telemetry_path.parent.mkdir(parents=True, exist_ok=True)
            with self.telemetry_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
        except OSError:
            return None
        return event

    def _scope_with_allowlist(self, scope: Any) -> Dict[str, Any]:
        if isinstance(scope, Mapping):
            data = dict(scope)
        elif isinstance(scope, str):
            data = {"targets": [scope]}
        elif isinstance(scope, (list, tuple, set)):
            data = {"targets": [str(item) for item in scope]}
        else:
            data = {}
        if self.allowed_targets:
            existing = data.get("allowed_targets")
            combined: List[str] = list(self.allowed_targets)
            if isinstance(existing, str):
                combined.append(existing)
            elif isinstance(existing, (list, tuple, set)):
                combined.extend(str(item) for item in existing)
            data["allowed_targets"] = combined
        return data

    def validate_scope(self, scope: Any) -> Dict[str, Any]:
        return validate_scope(
            self._scope_with_allowlist(scope),
            self.allowed_targets,
            require_allowlist=False,
            require_isolation=False,
            repo_root=self.repo_root,
        )

    # -- execution --------------------------------------------------------

    def run_scoped(self, adapter_name: str, scope: Any, **kwargs: Any) -> SecurityResult:
        adapter = self.get(adapter_name)
        if adapter is None:
            return SecurityResult(
                ok=False,
                adapter=str(adapter_name),
                status=STATUS_SKIPPED,
                skipped=True,
                reason="unknown_adapter",
                outputs={"available_adapters": self.list_adapters()},
                dry_run=self.dry_run,
            )
        data = self._scope_with_allowlist(scope)
        return adapter.run_scoped(data, **kwargs)

    run = run_scoped

    def triage_findings(
        self,
        findings: Sequence[Mapping[str, Any]],
        *,
        triage_findings: Sequence[Mapping[str, Any]] = (),
    ) -> List[Dict[str, Any]]:
        """Deduplicate and normalize findings by severity and reachability."""
        merged: Dict[str, Dict[str, Any]] = {}
        for raw in list(findings) + list(triage_findings):
            if not isinstance(raw, Mapping):
                continue
            item = redact_secrets(dict(raw))
            key = _finding_key(item)
            item["finding_id"] = key
            existing = merged.get(key)
            if existing is None:
                merged[key] = item
                continue
            # Prefer higher severity and explicit reproducibility.
            existing_rank = SEVERITIES.index(item.get("severity")) if item.get("severity") in SEVERITIES else len(SEVERITIES)
            other_rank = SEVERITIES.index(existing.get("severity")) if existing.get("severity") in SEVERITIES else len(SEVERITIES)
            if existing_rank < other_rank:
                item["severity"] = existing.get("severity")
            if existing.get("reproducible") is not None and item.get("reproducible") is None:
                item["reproducible"] = existing.get("reproducible")
            if existing.get("reachability") in ("reachable", "likely") and item.get("reachability") in ("unknown", "unreachable", None):
                item["reachability"] = existing.get("reachability")
            merged[key] = item
        severity_order = {name: idx for idx, name in enumerate(SEVERITIES)}
        triaged = list(merged.values())
        for item in triaged:
            if item.get("severity") not in SEVERITIES:
                item["severity"] = "unknown"
            if item.get("reachability") not in REACHABILITY:
                item["reachability"] = "unknown"
            item["triaged"] = True
        triaged.sort(
            key=lambda f: (
                severity_order.get(str(f.get("severity")), len(SEVERITIES)),
                0 if f.get("reachability") in ("reachable", "likely") else 1,
                str(f.get("finding_id")),
            )
        )
        return triaged

    def hardening_pass(
        self,
        scope: Any,
        *,
        verify_func: Optional[Any] = None,
        attack: bool = True,
        triage: bool = True,
        patch: bool = True,
        verify: bool = True,
        parent_wish_id: str = "",
        **kwargs: Any,
    ) -> SecurityResult:
        """Run the gated Attack -> Triage -> Patch -> Verify self-hardening pass."""
        data = self._scope_with_allowlist(scope)
        validation = self.validate_scope(data)
        if not validation["ok"]:
            result = SecurityResult(
                ok=False,
                adapter="security_registry",
                role="self_hardening",
                status=STATUS_REJECTED,
                reason="scope_rejected",
                scope=redact_secrets(data),
                outputs={"violations": validation["violations"], "allowed_targets": validation["allowed_targets"]},
                provenance={"engine": "security_registry", "action": "rejected", "scope": redact_secrets(data)},
                dry_run=self.dry_run,
            )
            self.log_event(
                "security_hardening_rejected",
                {
                    "violations": validation["violations"],
                    "targets": validation.get("targets"),
                    "dry_run": self.dry_run,
                },
            )
            return result

        adapter_results: Dict[str, Any] = {}
        findings: List[Dict[str, Any]] = []
        triage_findings: List[Dict[str, Any]] = []

        if attack:
            attacker = self.get("red_team")
            if attacker is not None:
                attack_result = attacker.run_scoped(data, **kwargs)
                adapter_results[attacker.name] = _summarize(attack_result)
                findings.extend(attack_result.get("findings") or [])
            else:
                adapter_results["decepticon"] = {"status": STATUS_SKIPPED, "reason": "adapter_missing"}

        if triage:
            triager = self.get("vuln_discovery")
            if triager is not None:
                triage_result = triager.run_scoped(data, **kwargs)
                adapter_results[triager.name] = _summarize(triage_result)
                triage_findings.extend(triage_result.get("findings") or [])
            else:
                adapter_results["shannon"] = {"status": STATUS_SKIPPED, "reason": "adapter_missing"}

        triaged = self.triage_findings(findings, triage_findings=triage_findings)

        patches: List[Dict[str, Any]] = []
        verified_patches: List[Dict[str, Any]] = []
        unpatched: List[Dict[str, Any]] = []
        remediator = self.get("remediation")

        if patch and triaged:
            if remediator is not None:
                draft_scope = dict(data)
                draft_scope["findings"] = triaged
                draft_scope["operation"] = "draft"
                if not draft_scope.get("targets") and triaged:
                    draft_scope["targets"] = [str(triaged[0].get("target") or self.repo_root)]
                draft_result = remediator.run_scoped(draft_scope, **kwargs)
                adapter_results[remediator.name + ":draft"] = _summarize(draft_result)
                patches.extend(draft_result.get("patches") or [])
            else:
                adapter_results["strix:draft"] = {"status": STATUS_SKIPPED, "reason": "adapter_missing"}

        patched_finding_ids = {str(p.get("finding_id")) for p in patches if p.get("finding_id")}

        if verify and patches and remediator is not None:
            verify_scope = dict(data)
            verify_scope["patches"] = patches
            verify_scope["operation"] = "verify"
            if not verify_scope.get("targets"):
                verify_scope["targets"] = [str(patches[0].get("target") or self.repo_root)]
            verify_result = remediator.run_scoped(verify_scope, **kwargs)
            adapter_results[remediator.name + ":verify"] = _summarize(verify_result)
            strix_patches = {str(p.get("patch_id")): p for p in (verify_result.get("patches") or [])}
            strix_verified_ids = {
                str(p.get("finding_id"))
                for p in (verify_result.get("verified_patches") or [])
                if p.get("finding_id")
            }
            for patch in patches:
                normalized = dict(strix_patches.get(str(patch.get("patch_id")), patch))
                verdict: Dict[str, Any] = {
                    "ok": bool(normalized.get("status") == "verified"),
                    "verified": bool(normalized.get("status") == "verified"),
                    "reason": (normalized.get("verification") or {}).get("reason") or normalized.get("status"),
                    "adapter": "strix",
                }
                if verify_func is not None:
                    try:
                        hook = verify_func(normalized, finding=_finding_for(normalized, triaged))
                        if isinstance(hook, Mapping):
                            verdict["verify_py"] = redact_secrets(dict(hook))
                            if not hook.get("ok", False):
                                verdict["ok"] = False
                                verdict["verified"] = False
                                verdict["reason"] = str(hook.get("reason") or "verify_hook_failed")
                    except Exception as exc:  # noqa: BLE001
                        verdict["ok"] = False
                        verdict["verified"] = False
                        verdict["reason"] = f"verify_hook_error:{type(exc).__name__}"
                verified = bool(verdict["ok"] and (normalized.get("finding_id") in strix_verified_ids or normalized.get("status") == "verified"))
                normalized["status"] = "verified" if verified else "failed_verification"
                normalized["verification"] = redact_secrets(dict(normalized.get("verification") or {}, **verdict))
                if verified:
                    verified_patches.append(normalized)
                else:
                    unpatched.append(
                        {
                            "finding_id": normalized.get("finding_id"),
                            "patch_id": normalized.get("patch_id"),
                            "reason": verdict.get("reason") or "verification_failed",
                            "patch": normalized,
                        }
                    )
            verified_fids = {str(v.get("finding_id")) for v in verified_patches}
            patches = [
                dict(
                    p,
                    status="verified" if str(p.get("finding_id")) in verified_fids else "failed_verification",
                )
                for p in patches
            ]
        elif patches and not verify:
            for patch in patches:
                unpatched.append(
                    {"finding_id": patch.get("finding_id"), "patch_id": patch.get("patch_id"), "reason": "not_verified", "patch": patch}
                )

        # Any finding without a verified patch is routed to the fence ledger.
        unpatched_finding_ids: set[str] = set()
        for finding in triaged:
            fid = str(finding.get("finding_id"))
            if finding.get("reproducible") is False:
                unpatched_finding_ids.add(fid)
                unpatched.append({"finding_id": fid, "reason": "non_reproducible", "finding": finding})
            elif fid not in patched_finding_ids or fid not in {str(p.get("finding_id")) for p in verified_patches}:
                if not any(item.get("finding_id") == fid for item in unpatched):
                    unpatched.append({"finding_id": fid, "reason": "unpatched", "finding": finding})
                unpatched_finding_ids.add(fid)

        fenced: List[Dict[str, Any]] = []
        for finding in triaged:
            fid = str(finding.get("finding_id"))
            if fid not in unpatched_finding_ids and finding.get("reproducible") is not False:
                continue
            if self.fence_ledger is None or not hasattr(self.fence_ledger, "record_security_outcome"):
                continue
            try:
                entry = self.fence_ledger.record_security_outcome(
                    finding,
                    source_module="engines/security/registry.py",
                    parent_wish_id=parent_wish_id,
                )
                if entry is not None:
                    fenced.append(
                        {
                            "finding_id": fid,
                            "fence_id": entry.get("fence_id"),
                            "status": entry.get("status"),
                            "outcome_kind": entry.get("outcome_kind"),
                        }
                    )
            except Exception:  # noqa: BLE001
                continue

        ok = True
        reason = "hardening_pass_completed"
        result = SecurityResult(
            ok=ok,
            adapter="security_registry",
            role="self_hardening",
            status=STATUS_SUCCESS,
            reason=reason,
            target=(validation.get("targets") or [None])[0],
            scope=redact_secrets(data),
            findings=triaged,
            patches=patches,
            verified_patches=verified_patches,
            unpatched=unpatched,
            fenced=fenced,
            outputs={
                "adapters": adapter_results,
                "finding_count": len(triaged),
                "patch_count": len(patches),
                "verified_count": len(verified_patches),
                "unpatched_count": len(unpatched),
                "fenced_count": len(fenced),
                "gated_dependencies": [
                    entry for entry in self.status().get("gated_system_queue", [])
                ],
            },
            provenance={
                "engine": "security_registry",
                "action": "self_hardening_pass",
                "targets": validation.get("targets"),
                "allowed_targets": validation.get("allowed_targets"),
                "adapters": adapter_results,
                "inputs": redact_secrets(data),
                "outputs": {"finding_count": len(triaged), "verified_count": len(verified_patches)},
                "verify_backed": bool(verify_func is not None),
            },
            dry_run=self.dry_run,
        )
        self.log_event(
            "security_hardening_pass",
            {
                "status": result.get("status"),
                "ok": True,
                "targets": validation.get("targets"),
                "adapters": adapter_results,
                "findings": [
                    {
                        "finding_id": f.get("finding_id"),
                        "adapter": f.get("adapter"),
                        "severity": f.get("severity"),
                        "reachability": f.get("reachability"),
                        "reproducible": f.get("reproducible"),
                        "status": f.get("status"),
                    }
                    for f in triaged
                ],
                "verified_patches": [p.get("patch_id") for p in verified_patches],
                "unpatched": [u.get("finding_id") for u in unpatched],
                "fenced": fenced,
                "gated_dependencies": result.outputs.get("gated_dependencies"),
                "dry_run": self.dry_run,
            },
        )
        return result

    run_hardening_pass = hardening_pass


def _summarize(result: SecurityResult) -> Dict[str, Any]:
    return {
        "adapter": result.get("adapter"),
        "role": result.get("role"),
        "status": result.get("status"),
        "ok": bool(result.get("ok")),
        "reason": result.get("reason"),
        "skipped": bool(result.get("skipped")),
        "finding_count": len(result.get("findings") or []),
        "patch_count": len(result.get("patches") or []),
        "verified_count": len(result.get("verified_patches") or []),
        "fenced_count": len(result.get("fenced") or []),
        "provisioning": (result.get("outputs") or {}).get("provisioning"),
    }


def _finding_for(patch: Mapping[str, Any], findings: Sequence[Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
    fid = str(patch.get("finding_id") or "")
    for finding in findings:
        if str(finding.get("finding_id")) == fid:
            return finding
    return None
