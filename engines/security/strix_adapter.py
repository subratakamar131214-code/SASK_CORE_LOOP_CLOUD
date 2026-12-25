"""Strix adapter: patch drafting, regression/retest verification, hardening."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence

from .base import (
    STATUS_FAIL,
    STATUS_SUCCESS,
    SecurityAdapter,
    SecurityResult,
    make_patch,
)

__all__ = ["StrixAdapter"]


class StrixAdapter(SecurityAdapter):
    name = "strix"
    role = "remediation"
    description = "Automated patch drafting, retest verification, and system hardening."
    binary_names = ("strix",)
    capabilities = ("patch_drafting", "remediation", "retest", "hardening")
    requires_allowlist = False
    requires_isolation = False

    def _execute_scoped(self, scope: Dict[str, Any], **kwargs: Any) -> SecurityResult:
        gate = self.validate_scope(scope)
        if not gate["ok"]:
            return SecurityResult(
                ok=False,
                adapter=self.name,
                role=self.role,
                status="scope_rejected",
                reason="scope_rejected",
                outputs={"violations": gate["violations"]},
            )
        operation = str(scope.get("operation") or scope.get("op") or "draft").strip().lower()
        if operation in ("verify", "retest", "post_fix_verify"):
            return self._verify_patches(scope, gate["targets"])
        return self._draft_patches(scope, gate["targets"])

    def _timeout(self, scope: Mapping[str, Any]) -> float:
        raw_timeout = scope.get("max_duration_s", scope.get("timeout_s", self.timeout_s))
        try:
            return max(0.1, min(float(raw_timeout), float(self.timeout_s) * 4.0))
        except (TypeError, ValueError):
            return self.timeout_s

    def _run_request(self, verb: str, request: Mapping[str, Any], timeout_s: float) -> Dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="sask-strix-") as raw:
            request_path = Path(raw) / "request.json"
            request_path.write_text(json.dumps(dict(request), default=str), encoding="utf-8")
            payload = self._invoke(
                [verb, "--request", str(request_path), "--format", "json"],
                timeout_s=timeout_s,
            )
        return payload

    def _draft_patches(self, scope: Dict[str, Any], targets: Sequence[str]) -> SecurityResult:
        findings = [dict(item) for item in (scope.get("findings") or []) if isinstance(item, Mapping)]
        request = {
            "targets": list(targets),
            "findings": findings,
            "mode": "draft",
            "constraints": {"no_test_tampering": True, "sandboxed": True},
        }
        payload = self._run_request("draft", request, self._timeout(scope))
        if payload.get("timed_out"):
            return SecurityResult(
                ok=False,
                adapter=self.name,
                role=self.role,
                status="timeout",
                reason="timeout",
                target=targets[0],
                outputs={"targets": list(targets)},
            )
        if not payload.get("ok"):
            return SecurityResult(
                ok=False,
                adapter=self.name,
                role=self.role,
                status=STATUS_FAIL,
                reason="strix_draft_failed",
                target=targets[0],
                outputs={
                    "targets": list(targets),
                    "returncode": payload.get("returncode"),
                    "stderr": str(payload.get("stderr") or "")[:200],
                },
            )
        parsed = self._parse_json(payload.get("stdout"))
        raw_patches: Any = []
        if isinstance(parsed, Mapping):
            raw_patches = parsed.get("patches", parsed.get("patch", []))
            if isinstance(raw_patches, Mapping):
                raw_patches = [raw_patches]
        elif isinstance(parsed, list):
            raw_patches = parsed
        if not isinstance(raw_patches, list):
            raw_patches = []
        patches: List[Dict[str, Any]] = []
        for item in raw_patches:
            if not isinstance(item, Mapping):
                continue
            patches.append(
                make_patch(
                    self.name,
                    finding_id=str(item.get("finding_id") or item.get("finding") or ""),
                    target=str(item.get("target") or item.get("file") or targets[0]),
                    path=str(item.get("path") or item.get("file") or ""),
                    diff=str(item.get("diff") or item.get("patch") or ""),
                    description=str(item.get("description") or item.get("summary") or ""),
                    status=str(item.get("status") or "proposed"),
                    verification=item.get("verification") if isinstance(item.get("verification"), Mapping) else None,
                    metadata={
                        "source_adapter": self.name,
                        "finder": item.get("finder"),
                        "raw_kind": item.get("kind"),
                    },
                )
            )
        return SecurityResult(
            ok=True,
            adapter=self.name,
            role=self.role,
            status=STATUS_SUCCESS,
            reason="completed",
            target=targets[0],
            patches=patches,
            outputs={
                "targets": list(targets),
                "patch_count": len(patches),
                "finding_count": len(findings),
            },
            provenance={
                "adapter": self.name,
                "role": self.role,
                "action": "patch_draft",
                "targets": list(targets),
            },
        )

    def _verify_patches(self, scope: Dict[str, Any], targets: Sequence[str]) -> SecurityResult:
        patches = [dict(item) for item in (scope.get("patches") or []) if isinstance(item, Mapping)]
        request = {
            "targets": list(targets),
            "patches": patches,
            "mode": "verify",
            "constraints": {"no_test_tampering": True, "sandboxed": True},
        }
        payload = self._run_request("verify", request, self._timeout(scope))
        if payload.get("timed_out"):
            return SecurityResult(
                ok=False,
                adapter=self.name,
                role=self.role,
                status="timeout",
                reason="timeout",
                target=targets[0],
                outputs={"targets": list(targets)},
            )
        if not payload.get("ok"):
            return SecurityResult(
                ok=False,
                adapter=self.name,
                role=self.role,
                status=STATUS_FAIL,
                reason="strix_verify_failed",
                target=targets[0],
                outputs={
                    "targets": list(targets),
                    "returncode": payload.get("returncode"),
                    "stderr": str(payload.get("stderr") or "")[:200],
                },
            )
        parsed = self._parse_json(payload.get("stdout"))
        raw_results: Any = []
        if isinstance(parsed, Mapping):
            raw_results = parsed.get("results", parsed.get("patches", parsed.get("verifications", [])))
            if isinstance(raw_results, Mapping):
                raw_results = [dict(v, patch_id=k) if isinstance(v, Mapping) else {"patch_id": k, "verified": v} for k, v in raw_results.items()]
        elif isinstance(parsed, list):
            raw_results = parsed
        if not isinstance(raw_results, list):
            raw_results = []

        by_patch = {str(p.get("patch_id")): p for p in patches if p.get("patch_id")}
        verified_patches: List[Dict[str, Any]] = []
        unpatched: List[Dict[str, Any]] = []
        normalized_results: List[Dict[str, Any]] = []
        for item in raw_results:
            if not isinstance(item, Mapping):
                continue
            patch_id = str(item.get("patch_id") or item.get("id") or "")
            verified = bool(item.get("verified", item.get("ok", item.get("passed", False))))
            retest = bool(item.get("retest", item.get("regression_ok", verified)))
            verification = {
                "verified": verified,
                "retest": retest,
                "checks": item.get("checks"),
                "reason": item.get("reason"),
                "adapter": self.name,
            }
            base_patch = dict(by_patch.get(patch_id, {}))
            normalized = make_patch(
                self.name,
                patch_id=patch_id or None,
                finding_id=str(item.get("finding_id") or base_patch.get("finding_id") or ""),
                target=str(item.get("target") or base_patch.get("target") or ""),
                path=str(item.get("path") or base_patch.get("path") or ""),
                diff=str(item.get("diff") or base_patch.get("diff") or ""),
                description=str(item.get("description") or base_patch.get("description") or ""),
                status="verified" if verified and retest else "failed_verification",
                verification=verification,
                metadata={"source_adapter": self.name},
            )
            normalized_results.append(normalized)
            if verified and retest:
                verified_patches.append(normalized)
            else:
                unpatched.append(
                    {
                        "finding_id": normalized.get("finding_id"),
                        "patch_id": normalized.get("patch_id"),
                        "reason": "verification_failed",
                        "verification": verification,
                    }
                )

        return SecurityResult(
            ok=True,
            adapter=self.name,
            role=self.role,
            status=STATUS_SUCCESS,
            reason="completed",
            target=targets[0],
            patches=normalized_results,
            verified_patches=verified_patches,
            unpatched=unpatched,
            outputs={
                "targets": list(targets),
                "verified_count": len(verified_patches),
                "failed_count": len(unpatched),
            },
            provenance={
                "adapter": self.name,
                "role": self.role,
                "action": "patch_verify",
                "targets": list(targets),
            },
        )

    # -- direct helpers ---------------------------------------------------

    def draft_patches(
        self,
        findings: Sequence[Mapping[str, Any]],
        scope: Optional[Mapping[str, Any]] = None,
        **kwargs: Any,
    ) -> SecurityResult:
        merged = dict(scope or {})
        merged["findings"] = [dict(item) for item in findings]
        merged["operation"] = "draft"
        if not merged.get("targets"):
            targets: List[str] = []
            for finding in findings:
                target = str(finding.get("target") or "")
                if target and target not in targets:
                    targets.append(target)
            merged["targets"] = targets or [str(self.repo_root)]
        return self.run_scoped(merged, **kwargs)

    def verify_patches(
        self,
        patches: Sequence[Mapping[str, Any]],
        scope: Optional[Mapping[str, Any]] = None,
        **kwargs: Any,
    ) -> SecurityResult:
        merged = dict(scope or {})
        merged["patches"] = [dict(item) for item in patches]
        merged["operation"] = "verify"
        if not merged.get("targets"):
            targets: List[str] = []
            for patch in patches:
                target = str(patch.get("target") or "")
                if target and target not in targets:
                    targets.append(target)
            merged["targets"] = targets or [str(self.repo_root)]
        return self.run_scoped(merged, **kwargs)

    draft_patch = draft_patches
    verify_patch = verify_patches
