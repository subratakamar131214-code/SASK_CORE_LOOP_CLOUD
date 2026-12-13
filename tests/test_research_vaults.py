"""Tests for the automatic three-tier research vault router."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from research_vaults import (
    INDEX_NAME,
    TIER_HIGH,
    TIER_LOW,
    TIER_MEDIUM,
    VaultRouter,
    classify_output,
    collect_outputs,
    content_hash,
    route_cycle_outputs,
)


def test_classify_output_tiers():
    assert classify_output(True, 0.95, 0.9, 0.95) == TIER_HIGH
    assert classify_output(True, 0.5, 0.2, 0.5) == TIER_MEDIUM
    assert classify_output(False, 0.9, 0.95, 0.9) == TIER_MEDIUM
    assert classify_output(False, 0.1, 0.1, 0.1) == TIER_LOW


def test_content_hash_ignores_volatile_fields():
    base = {
        "kind": "finding",
        "title": "Stable result",
        "summary": "same",
        "provenance": "[RESEARCH]",
        "source": "unit",
        "scores": {"verification_passed": True},
        "details": {"a": 1},
    }
    noisy = dict(base, created_at="2026-01-01", cycle=7, path="/tmp/x.md")
    assert content_hash(base) == content_hash(noisy)


def test_router_files_markdown_and_index(tmp_path: Path):
    router = VaultRouter(tmp_path)
    output = {
        "kind": "benchmark",
        "title": "Toy RSA factoring speedup",
        "summary": "Pollard rho factors a 48-bit toy modulus",
        "verification_passed": True,
        "reproducibility_score": 0.95,
        "novelty_score": 0.8,
        "engineering_readiness": 0.9,
    }
    result = router.route(output, cycle=1)
    assert result["status"] == "filed"
    assert result["tier"] == TIER_HIGH

    artifact = Path(result["path"])
    assert artifact.is_file()
    assert artifact.parent == tmp_path / "research_vaults" / TIER_HIGH
    text = artifact.read_text(encoding="utf-8")
    assert "Toy RSA factoring speedup" in text
    assert "SHA-256" in text

    index = tmp_path / "research_vaults" / INDEX_NAME
    lines = [line for line in index.read_text(encoding="utf-8").splitlines() if line]
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["hash"] == result["hash"]
    assert entry["tier"] == TIER_HIGH


def test_router_deduplicates_by_hash(tmp_path: Path):
    router = VaultRouter(tmp_path)
    output = {
        "kind": "finding",
        "title": "Deduped",
        "summary": "identical content",
        "verification_passed": False,
        "novelty_score": 0.1,
        "engineering_readiness": 0.1,
    }
    first = router.route(output, cycle=1)
    second = router.route(dict(output), cycle=2)
    assert first["status"] == "filed"
    assert second["status"] == "deduplicated"
    assert second["path"] == first["path"]

    tier_dir = tmp_path / "research_vaults" / TIER_LOW
    assert len(list(tier_dir.glob("*.md"))) == 1


def test_collect_outputs_from_cycle_telemetry():
    details = {
        "test_report": {"total": 3, "failed": 0, "overthinking_depth": 2},
        "zero_trust": {"passed": True, "integrity": "SEALED", "failures": []},
    }
    outputs = collect_outputs(details, success=True, cycle=4)
    assert len(outputs) == 2
    kinds = {item["kind"] for item in outputs}
    assert kinds == {"benchmark", "finding"}
    assert all(item["verification_passed"] for item in outputs)


def test_route_cycle_outputs_helper(tmp_path: Path):
    result = route_cycle_outputs(
        root=tmp_path,
        cycle=9,
        details={"test_report": {"total": 2, "failed": 0}},
        success=True,
    )
    assert result["routed"] == 1
    assert result["filed"] == 1
    assert result["tiers"][TIER_HIGH] == 1


def test_router_refuses_escape(tmp_path: Path):
    router = VaultRouter(tmp_path)
    with pytest.raises(Exception):
        router._guard(tmp_path / "elsewhere" / "note.md")
