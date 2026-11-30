"""Conjecture-to-falsification gate with isolated subprocess evaluation.

Candidates are executed in a fresh interpreter and their own process session, so
a runaway candidate can be killed without touching the parent process group.
Promotion requires a measurable held-out gain with zero invariant regressions.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sask_v2 import supervisor

MARKER = "@@SASK_RESULT@@"
_OUTPUT_LIMIT = 200_000


@dataclass
class Hypothesis:
    statement: str
    expected_mechanism: str
    falsification_test: str
    confidence: float = 0.0
    domain: str = "general"
    metadata: Dict[str, Any] = field(default_factory=dict)

    def validate(self) -> Tuple[bool, str]:
        for name in ("statement", "expected_mechanism", "falsification_test"):
            if len(str(getattr(self, name)).strip()) < 12:
                return False, f"{name} is missing or too short"
        return True, "ok"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "statement": self.statement,
            "expected_mechanism": self.expected_mechanism,
            "falsification_test": self.falsification_test,
            "confidence": round(float(self.confidence), 6),
            "domain": self.domain,
            "metadata": dict(self.metadata),
        }


@dataclass
class Budget:
    max_seconds: float = 30.0
    max_tokens: int = 16_000

    def estimate_tokens(self, text: str) -> int:
        return max(1, len(text) // 4)

    def allows(self, source: str, timeout: float) -> Tuple[bool, str]:
        if timeout > self.max_seconds:
            return False, "time_budget_exceeded"
        if self.estimate_tokens(source) > self.max_tokens:
            return False, "token_budget_exceeded"
        return True, "ok"


@dataclass
class SandboxResult:
    ok: bool
    payload: Any = None
    stdout: str = ""
    stderr: str = ""
    error: str = ""
    duration_seconds: float = 0.0


def _spawn_kwargs() -> Dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}


def _truncate(text: str) -> str:
    return text[-_OUTPUT_LIMIT:]


def run_sandbox(
    source: str,
    *,
    timeout: float = 10.0,
    stdin_data: Optional[str] = None,
    budget: Optional[Budget] = None,
) -> SandboxResult:
    """Execute ``source`` as ``__main__`` in an isolated interpreter."""
    gate = budget or Budget()
    allowed, reason = gate.allows(source, timeout)
    if not allowed:
        return SandboxResult(ok=False, error=reason)
    env = {
        "PATH": os.environ.get("PATH", ""),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONHASHSEED": "0",
    }
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="sask-sandbox-") as raw:
        script = Path(raw) / "candidate.py"
        script.write_text(source, encoding="utf-8")
        proc = subprocess.Popen(
            [sys.executable, "-I", str(script)],
            cwd=raw,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **_spawn_kwargs(),
        )
        try:
            out, err = proc.communicate(input=stdin_data, timeout=max(0.1, timeout))
        except subprocess.TimeoutExpired:
            supervisor._kill_tree(proc.pid)
            try:
                out, err = proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                out, err = proc.communicate()
            return SandboxResult(
                ok=False,
                stdout=_truncate(out or ""),
                stderr=_truncate(err or ""),
                error="timeout",
                duration_seconds=round(time.monotonic() - started, 4),
            )
    stdout = _truncate(out or "")
    stderr = _truncate(err or "")
    payload: Any = None
    parse_error = ""
    for line in reversed(stdout.splitlines()):
        if line.startswith(MARKER):
            try:
                payload = json.loads(line[len(MARKER) :])
            except ValueError:
                parse_error = "bad_result_payload"
            break
    else:
        parse_error = "missing_result_marker"
    return SandboxResult(
        ok=parse_error == "" and proc.returncode == 0,
        payload=payload,
        stdout=stdout,
        stderr=stderr,
        error=("" if proc.returncode == 0 else f"exit_{proc.returncode}")
        or parse_error,
        duration_seconds=round(time.monotonic() - started, 4),
    )


_CASE_HARNESS = """

if __name__ == "__main__":
    import json as _sask_json
    import sys as _sask_sys

    _cases = _sask_json.loads(_sask_sys.stdin.read() or "[]")
    _results = []
    for _case in _cases:
        try:
            _value = solve(*list(_case.get("args") or []))
            _results.append(
                {"ok": bool(_value == _case.get("expect")), "value": _value}
            )
        except Exception as _exc:  # noqa: BLE001 - surfaced as a failed case
            _results.append({"ok": False, "error": type(_exc).__name__})
    print("@@SASK_RESULT@@" + _sask_json.dumps(_results, default=str))
"""


def _validate_cases(cases: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    clean: List[Dict[str, Any]] = []
    for case in cases or []:
        if not isinstance(case, dict):
            raise ValueError("every held-out case must be a mapping")
        args = case.get("args", [])
        if not isinstance(args, list):
            raise ValueError("case args must be a list")
        clean.append(
            {
                "args": args,
                "expect": case.get("expect"),
                "invariant": bool(case.get("invariant", False)),
            }
        )
    return clean


def run_cases(
    source: str,
    cases: Sequence[Dict[str, Any]],
    *,
    timeout: float = 10.0,
    budget: Optional[Budget] = None,
) -> Dict[str, Any]:
    clean = _validate_cases(cases)
    harness = source.rstrip() + "\n" + _CASE_HARNESS
    result = run_sandbox(
        harness,
        timeout=timeout,
        stdin_data=json.dumps(clean, default=str),
        budget=budget,
    )
    if not result.ok:
        return {
            "ok": False,
            "error": result.error,
            "score": 0.0,
            "passed": 0,
            "total": len(clean),
            "invariants_ok": False,
            "results": [],
        }
    rows = result.payload if isinstance(result.payload, list) else []
    passed = sum(1 for row in rows if isinstance(row, dict) and row.get("ok"))
    total = len(clean) or 1
    invariant_failures = [
        index
        for index, case in enumerate(clean)
        if case["invariant"]
        and not (index < len(rows) and isinstance(rows[index], dict) and rows[index].get("ok"))
    ]
    return {
        "ok": True,
        "error": "",
        "score": round(passed / total, 6),
        "passed": passed,
        "total": len(clean),
        "invariants_ok": not invariant_failures,
        "invariant_failures": invariant_failures,
        "results": rows,
    }


def evaluate_sources(
    candidate_source: str,
    baseline_source: str,
    cases: Sequence[Dict[str, Any]],
    *,
    timeout: float = 10.0,
    budget: Optional[Budget] = None,
) -> Dict[str, Any]:
    candidate = run_cases(candidate_source, cases, timeout=timeout, budget=budget)
    if baseline_source.strip():
        baseline = run_cases(baseline_source, cases, timeout=timeout, budget=budget)
        baseline_score = float(baseline.get("score") or 0.0)
        baseline_error = baseline.get("error", "")
    else:
        baseline_score = 0.0
        baseline_error = ""
    candidate_score = float(candidate.get("score") or 0.0)
    return {
        "candidate_score": candidate_score,
        "baseline_score": baseline_score,
        "delta": round(candidate_score - baseline_score, 6),
        "invariants_ok": bool(candidate.get("invariants_ok")),
        "candidate_error": candidate.get("error", ""),
        "baseline_error": baseline_error,
        "passed": candidate.get("passed", 0),
        "total": candidate.get("total", 0),
    }


def decide(evaluated: Dict[str, Any], *, min_gain: float = 0.02) -> Dict[str, Any]:
    score = float(evaluated.get("candidate_score") or 0.0)
    baseline = float(evaluated.get("baseline_score") or 0.0)
    delta = float(evaluated.get("delta", score - baseline))
    invariants_ok = bool(evaluated.get("invariants_ok"))
    if not invariants_ok:
        return {
            "action": "rollback",
            "reason": "invariant_regression",
            "delta": round(delta, 6),
            "retain_in_archive": False,
        }
    if evaluated.get("candidate_error"):
        return {
            "action": "rollback",
            "reason": str(evaluated.get("candidate_error")),
            "delta": round(delta, 6),
            "retain_in_archive": score > 0.0,
        }
    if delta < min_gain:
        return {
            "action": "rollback",
            "reason": "insufficient_gain",
            "delta": round(delta, 6),
            "retain_in_archive": score > 0.0,
        }
    return {
        "action": "promote",
        "reason": "held_out_gain",
        "delta": round(delta, 6),
        "retain_in_archive": True,
    }
