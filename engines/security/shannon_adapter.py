"""Shannon adapter: vulnerability discovery and triage normalization."""

from __future__ import annotations

from typing import Any, Dict, List, Mapping

from .base import (
    STATUS_FAIL,
    STATUS_SUCCESS,
    SecurityAdapter,
    SecurityResult,
    make_finding,
)

__all__ = ["ShannonAdapter"]


class ShannonAdapter(SecurityAdapter):
    name = "shannon"
    role = "vuln_discovery"
    description = "Vulnerability discovery and triage across code, configs, and dependencies."
    binary_names = ("shannon",)
    capabilities = ("vulnerability_discovery", "_triage", "dependency_scan", "config_scan")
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
        targets: List[str] = list(gate["targets"])
        raw_timeout = scope.get("max_duration_s", scope.get("timeout_s", self.timeout_s))
        try:
            timeout_s = max(0.1, min(float(raw_timeout), float(self.timeout_s) * 4.0))
        except (TypeError, ValueError):
            timeout_s = self.timeout_s

        findings: List[Dict[str, Any]] = []
        runs: List[Dict[str, Any]] = []
        errors: List[str] = []
        for target in targets:
            payload = self._invoke(
                ["analyze", "--path", target, "--format", "json"],
                timeout_s=timeout_s,
            )
            run: Dict[str, Any] = {
                "target": target,
                "returncode": payload.get("returncode"),
                "timed_out": bool(payload.get("timed_out")),
                "ok": bool(payload.get("ok")) and not payload.get("timed_out"),
            }
            runs.append(run)
            if payload.get("timed_out"):
                errors.append(f"timeout:{target}")
                continue
            if not run["ok"]:
                errors.append(str(payload.get("stderr") or payload.get("stdout") or "shannon_failed")[:200])
                continue
            parsed = self._parse_json(payload.get("stdout"))
            raw_findings: Any = []
            if isinstance(parsed, Mapping):
                raw_findings = parsed.get(
                    "findings",
                    parsed.get("vulnerabilities", parsed.get("issues", [])),
                )
                if isinstance(raw_findings, Mapping):
                    raw_findings = [raw_findings]
            elif isinstance(parsed, list):
                raw_findings = parsed
            if not isinstance(raw_findings, list):
                raw_findings = []
            for item in raw_findings:
                if not isinstance(item, Mapping):
                    continue
                findings.append(
                    make_finding(
                        self.name,
                        title=str(item.get("title") or item.get("name") or item.get("summary") or "vulnerability"),
                        severity=item.get("severity", item.get("cvss", item.get("risk", "medium"))),
                        kind=str(item.get("kind") or item.get("category") or "vulnerability"),
                        target=str(item.get("target") or item.get("file") or target),
                        location=str(item.get("location") or item.get("path") or item.get("file") or ""),
                        reachability=item.get("reachability", item.get("reachable", "unknown")),
                        cwe=str(item.get("cwe") or item.get("cwe_id") or ""),
                        evidence=item.get("evidence", item.get("snippet", item.get("detail", ""))),
                        reproducible=item.get("reproducible"),
                        status=str(item.get("status") or "open"),
                        metadata={
                            **(dict(item.get("metadata")) if isinstance(item.get("metadata"), Mapping) else {}),
                            "source_adapter": self.name,
                            "confidence": item.get("confidence"),
                            "dependency": item.get("dependency"),
                            "raw_kind": item.get("kind") or item.get("category"),
                        },
                    )
                )

        ok = bool(runs) and all(run["ok"] for run in runs)
        return SecurityResult(
            ok=ok,
            adapter=self.name,
            role=self.role,
            status=STATUS_SUCCESS if ok else STATUS_FAIL,
            reason="completed" if ok else "shannon_run_failed",
            target=targets[0],
            findings=findings,
            outputs={
                "targets": targets,
                "runs": runs,
                "finding_count": len(findings),
                "errors": errors,
            },
            provenance={
                "adapter": self.name,
                "role": self.role,
                "action": "vulnerability_scan",
                "targets": targets,
            },
        )
