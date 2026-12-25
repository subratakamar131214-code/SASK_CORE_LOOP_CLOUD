"""Decepticon adapter: isolated red-team / attack-surface simulation.

Runs only against explicitly allowlisted targets with isolation enforced.  The
adapter never passes user-controlled flags, never uses a shell, strips secret
environment variables, and redacts evidence before returning or logging it.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping

from .base import (
    STATUS_FAIL,
    STATUS_SUCCESS,
    SecurityAdapter,
    SecurityResult,
    make_finding,
)

__all__ = ["DecepticonAdapter"]


class DecepticonAdapter(SecurityAdapter):
    name = "decepticon"
    role = "red_team"
    description = "Authorized isolated red-team and attack-surface simulation."
    binary_names = ("decepticon",)
    capabilities = ("red_team", "attack_surface", "simulation", "sandbox")
    requires_allowlist = True
    requires_isolation = True

    def _execute_scoped(self, scope: Dict[str, Any], **kwargs: Any) -> SecurityResult:
        # Re-check isolation and allowlist immediately before any execution.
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
        target_list: List[str] = list(gate["targets"])
        raw_timeout = scope.get("max_duration_s", scope.get("timeout_s", self.timeout_s))
        try:
            timeout_s = max(0.1, min(float(raw_timeout), float(self.timeout_s) * 4.0))
        except (TypeError, ValueError):
            timeout_s = self.timeout_s

        findings: List[Dict[str, Any]] = []
        runs: List[Dict[str, Any]] = []
        errors: List[str] = []
        for target in target_list:
            payload = self._invoke(
                [
                    "simulate",
                    "--target",
                    target,
                    "--sandbox",
                    "isolated",
                    "--network-isolation",
                    "none",
                    "--format",
                    "json",
                ],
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
                errors.append(str(payload.get("stderr") or payload.get("stdout") or "decepticon_failed")[:200])
                continue
            parsed = self._parse_json(payload.get("stdout"))
            raw_findings: Any = []
            if isinstance(parsed, Mapping):
                raw_findings = parsed.get("findings", parsed.get("attack_surface", parsed.get("issues", [])))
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
                        title=str(item.get("title") or item.get("name") or "attack surface finding"),
                        severity=item.get("severity", item.get("risk", "medium")),
                        kind=str(item.get("kind") or "attack_surface"),
                        target=str(item.get("target") or target),
                        location=str(item.get("location") or item.get("endpoint") or item.get("path") or ""),
                        reachability=item.get("reachability", item.get("reachable", "reachable")),
                        cwe=str(item.get("cwe") or ""),
                        evidence=item.get("evidence", item.get("detail", "")),
                        reproducible=item.get("reproducible"),
                        status=str(item.get("status") or "open"),
                        metadata={
                            **(dict(item.get("metadata")) if isinstance(item.get("metadata"), Mapping) else {}),
                            "source_adapter": self.name,
                            "roe": "isolated",
                            "raw_kind": item.get("kind"),
                        },
                    )
                )

        ok = bool(runs) and all(run["ok"] for run in runs)
        return SecurityResult(
            ok=ok,
            adapter=self.name,
            role=self.role,
            status=STATUS_SUCCESS if ok else STATUS_FAIL,
            reason="completed" if ok else "decepticon_run_failed",
            target=target_list[0],
            findings=findings,
            outputs={
                "targets": target_list,
                "runs": runs,
                "finding_count": len(findings),
                "isolation": {"network": "none", "sandbox": "isolated"},
                "errors": errors,
            },
            provenance={
                "adapter": self.name,
                "role": self.role,
                "action": "attack_simulation",
                "targets": target_list,
            },
        )
