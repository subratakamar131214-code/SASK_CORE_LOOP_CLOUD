"""Tests that the vault/inbox wiring is automatic (no manual commands)."""

from __future__ import annotations

from pathlib import Path

from crypto_audit.emergency_inbox import EmergencyInbox
from telos_v2 import EpistemicCuriosityEngine, archive_cycle_outputs, emergency_inbox_header
from verify import VerificationRunner


def test_archive_cycle_outputs_packages_result(tmp_path: Path):
    result = archive_cycle_outputs(
        tmp_path,
        cycle=2,
        details={"test_report": {"total": 3, "failed": 0}},
        success=True,
    )
    assert result["available"] is True
    assert result["engine"] == "research_vaults"
    assert result["filed"] == 1
    assert (tmp_path / "research_vaults" / "vault_index.jsonl").is_file()


def test_engine_archive_cycle_hook(tmp_path: Path):
    engine = EpistemicCuriosityEngine(state_path=tmp_path / ".sask_curiosity.json")
    result = engine.archive_cycle(
        5,
        {
            "test_report": {"total": 2, "failed": 0},
            "zero_trust": {"passed": True, "integrity": "SEALED", "failures": []},
        },
        success=True,
    )
    assert result["available"] is True
    assert result["routed"] == 2
    vault = tmp_path / "research_vaults"
    assert any((vault / "tier_1_high").glob("*.md"))
    assert engine._last_archive is result


def test_archive_cycle_never_raises_on_bad_details(tmp_path: Path):
    result = archive_cycle_outputs(tmp_path, cycle=1, details={"test_report": "not-a-mapping"})
    assert result["available"] is True


def test_emergency_inbox_header_wired(tmp_path: Path):
    assert emergency_inbox_header(tmp_path) == ""
    EmergencyInbox(tmp_path).raise_alert(
        subject="hardcoded secret",
        reason="AWS key literal",
        module="crypto_audit",
        summary="HIGH hardcoded_secret",
    )
    header = emergency_inbox_header(tmp_path)
    assert "EMERGENCY INBOX" in header
    assert "PENDING_OPERATOR_REVIEW" in header


def _gate(paths):
    runner = VerificationRunner.__new__(VerificationRunner)
    return VerificationRunner.run_crypto_audit_gate(runner, paths=paths)


def test_verify_gate_passes_clean_tree(tmp_path: Path):
    (tmp_path / "clean.py").write_text(
        "import hashlib\nvalue = hashlib.sha256(b'x').hexdigest()\n", encoding="utf-8"
    )
    report = _gate([str(tmp_path)])
    assert report.failed_checks == 0
    assert report.total_checks >= 1
    assert report.details["high_findings"] == 0


def test_verify_gate_fails_high_findings(tmp_path: Path):
    (tmp_path / "weak.py").write_text("import random\n", encoding="utf-8")
    report = _gate([str(tmp_path)])
    assert report.failed_checks >= 1
    assert any("crypto-audit" in error for error in report.errors)


def test_verify_gate_passes_on_project_packages():
    # The real crypto_audit/ and research_vaults/ packages must be HIGH-clean.
    report = _gate(None)
    assert report.details["available"] is True
    assert report.failed_checks == 0, report.errors
