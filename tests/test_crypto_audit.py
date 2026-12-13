"""Tests for the local-only crypto_audit package."""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

from crypto_audit import (
    emergency_inbox,
    formal_verifier,
    kernel_bench,
    static_scanner,
    toy_benchmarks,
)


def _rules(source: str) -> set:
    return {finding.rule for finding in static_scanner.scan_source("sample.py", source)}


def _findings(source: str):
    return static_scanner.scan_source("sample.py", source)


# -- static scanner ---------------------------------------------------------


def test_detects_weak_rng():
    assert "weak_rng" in _rules("import random\nvalue = random.random()\n")
    assert "weak_rng" in _rules("from random import randint\n")


def test_detects_ecb_and_disabled_tls():
    assert "ecb_mode" in _rules("mode = AES.MODE_ECB\n")
    findings = _findings(
        "import requests\nrequests.get('http://localhost:8000/x', verify=False)\n"
    )
    assert any(item.rule == "disabled_tls" for item in findings)


def test_detects_weak_hashes():
    assert "weak_hash" in _rules("import hashlib\nhashlib.md5(b'x')\n")
    assert "weak_hash" in _rules("from hashlib import sha1\n")


def test_detects_hardcoded_secrets_and_ivs():
    assert "hardcoded_secret" in _rules('API_TOKEN = "sk_live_0123456789abcdef"\n')
    assert "hardcoded_iv" in _rules('initialization_iv = "0011223344556677"\n')
    # Short/placeholder values must not be treated as hardcoded secrets.
    assert "hardcoded_secret" not in _rules('API_TOKEN = "changeme-please"\n')


def test_detects_insecure_ciphers():
    assert "insecure_cipher" in _rules("from Crypto.Cipher import DES\n")
    assert "insecure_cipher" in _rules("from Crypto.Cipher import ARC4\n")


def test_detects_non_constant_time_compare():
    assert "non_constant_time_compare" in _rules(
        "def check(digest, expected):\n    return digest == expected\n"
    )


def test_clean_source_has_no_findings():
    clean = (
        "import hmac\n"
        "import hashlib\n"
        "import secrets\n"
        "\n"
        "def verify(a, b):\n"
        "    return hmac.compare_digest(a, b)\n"
        "\n"
        "def digest(data):\n"
        "    return hashlib.sha256(data).hexdigest()\n"
    )
    assert static_scanner.scan_source("clean.py", clean) == []


def test_scan_report_counts(tmp_path: Path):
    (tmp_path / "clean.py").write_text("value = 1\n", encoding="utf-8")
    (tmp_path / "weak.py").write_text("import random\n", encoding="utf-8")
    report = static_scanner.scan([tmp_path])
    assert report["files_scanned"] == 2
    assert report["counts"][static_scanner.HIGH] >= 1
    assert "crypto static scan" in static_scanner.format_report(report)


# -- toy benchmarks ---------------------------------------------------------


def test_rsa_bits_cap_rejects_oversized_keys():
    with pytest.raises(ValueError):
        toy_benchmarks.generate_rsa_modulus(129)
    with pytest.raises(ValueError):
        toy_benchmarks.generate_rsa_modulus(256)


def test_rsa_toy_benchmark_factors_all_methods():
    result = toy_benchmarks.run_rsa_benchmark(bits=48, seed=3)
    assert result["ok"] is True
    assert set(result["methods_verified"]) == {
        "trial_division",
        "pollard_rho",
        "fermat",
    }
    assert result["bits"] <= toy_benchmarks.MAX_RSA_BITS


def test_classical_roundtrips_and_spn():
    classical = toy_benchmarks.run_classical_benchmark()
    assert classical["caesar_roundtrip"]
    assert classical["vigenere_roundtrip"]
    assert classical["xor_roundtrip"]

    spn = toy_benchmarks.run_spn_benchmark(rounds=3)
    assert spn["roundtrip"] is True
    assert 0.0 < spn["avalanche_bits"] <= 16.0


def test_run_all_ok():
    assert toy_benchmarks.run_all(bits=48)["ok"] is True


# -- kernel benchmarks ------------------------------------------------------


def test_kernel_known_vectors_and_timings():
    report = kernel_bench.run_all(iterations=50)
    assert report["ok"] is True
    assert report["verified"]["miller_rabin"]["ok"]
    assert report["verified"]["mod_pow"]["ok"]
    assert report["verified"]["hashes"]["ok"]
    for timing in report["timings"].values():
        assert timing["ops_per_second"] > 0


def test_kernel_primitives_match_reference():
    assert kernel_bench.mod_pow(4, 13, 497) == 445
    assert kernel_bench.miller_rabin(1000000007) is True
    assert kernel_bench.miller_rabin(1009 * 1013) is False
    assert kernel_bench.sha256_hex(b"abc").startswith("ba7816bf")


# -- formal verifier --------------------------------------------------------


def test_state_machine_valid_and_invalid():
    states = ("idle", "handshake", "established", "closed")
    transitions = [
        ("idle", "connect", "handshake"),
        ("handshake", "accept", "established"),
        ("established", "close", "closed"),
    ]
    good = formal_verifier.verify_state_machine(
        states, transitions, initial="idle", terminal=("closed",)
    )
    assert good["ok"] is True

    bad = formal_verifier.verify_state_machine(
        states + ("ghost",), transitions, initial="idle"
    )
    assert bad["ok"] is False
    assert any(item["kind"] == "unreachable" for item in bad["violations"])


class _FakeExpr:
    """Tiny symbolic expression supporting the operators formal_verifier uses."""

    def __init__(self, label) -> None:
        self.label = str(label)

    def __add__(self, other):
        return _FakeExpr(f"({self.label} + {other})")

    def __eq__(self, other):
        return _FakeExpr(f"({self.label} == {other})")

    def __ne__(self, other):
        return _FakeExpr(f"({self.label} != {other})")

    def __hash__(self) -> int:
        return id(self)

    def __str__(self) -> str:
        return self.label


class _FakeSolver:
    def __init__(self) -> None:
        self.constraints = []

    def add(self, constraint) -> None:
        self.constraints.append(constraint)

    def check(self):
        return _FakeZ3.unsat


class _FakeZ3(types.ModuleType):
    """Minimal stand-in for z3 so the enabled path is testable without the wheel."""

    unsat = "unsat"

    def __init__(self) -> None:
        super().__init__("z3")

    def BitVec(self, name, bits):
        return _FakeExpr(name)

    def BitVecVal(self, value, bits):
        return value

    def ULT(self, left, right):
        return _FakeExpr(f"ult({left}, {right})")

    def Implies(self, left, right):
        return _FakeExpr(f"implies({left}, {right})")

    def Not(self, value):
        return _FakeExpr(f"not({value})")

    def Solver(self):
        return _FakeSolver()


class _BrokenZ3(types.ModuleType):
    """Simulates an incompatible z3 build that raises on use."""

    def __init__(self) -> None:
        super().__init__("z3")

    def BitVec(self, *args, **kwargs):
        raise RuntimeError("incompatible z3 build")


def test_z3_enabled_path_with_test_double(monkeypatch):
    monkeypatch.setitem(sys.modules, "z3", _FakeZ3())
    assert formal_verifier.z3_available() is True

    result = formal_verifier.verify_with_z3(bits=8)
    assert result["available"] is True
    assert result["checked"] is True
    assert result["valid"] is True
    assert result["engine"] == "z3"
    assert result["verdict"] == "unsat"

    combined = formal_verifier.verify_all(["a", "b"], [("a", "go", "b")], initial="a")
    assert combined["ok"] is True


def test_z3_missing_falls_back_to_state_machine(monkeypatch):
    # ``None`` in sys.modules makes ``import z3`` raise ImportError.
    monkeypatch.setitem(sys.modules, "z3", None)
    assert formal_verifier.z3_available() is False

    result = formal_verifier.verify_with_z3(bits=8)
    assert result["available"] is False
    assert result["checked"] is False
    assert "not installed" in result["reason"]

    machine = formal_verifier.verify_state_machine(
        ["a", "b"], [("a", "go", "b")], initial="a", terminal=("b",)
    )
    assert machine["ok"] is True
    assert machine["engine"] == "state_machine"

    combined = formal_verifier.verify_all(["a"], [], initial="a")
    assert combined["ok"] is True


def test_broken_z3_degrades_without_raising(monkeypatch):
    monkeypatch.setitem(sys.modules, "z3", _BrokenZ3())
    result = formal_verifier.verify_with_z3(bits=8)
    assert result["available"] is True
    assert result["checked"] is False
    assert "incompatible z3 build" in result["reason"]


@pytest.mark.skipif(
    not formal_verifier.z3_available(), reason="z3-solver not installed"
)
def test_real_z3_proves_invariant_when_installed():
    result = formal_verifier.verify_with_z3(bits=16)
    assert result["available"] is True
    assert result["checked"] is True
    assert result["valid"] is True
    assert result["verdict"] == "unsat"


# -- emergency inbox --------------------------------------------------------


def test_inbox_queues_deduplicates_and_resolves(tmp_path: Path):
    inbox = emergency_inbox.EmergencyInbox(tmp_path)
    first = inbox.raise_alert(
        subject="weak rng",
        reason="random used for tokens",
        module="crypto_audit",
        summary="HIGH weak_rng finding",
    )
    assert first["status"] == "pending_operator_review"
    assert Path(first["path"]).is_file()
    assert "PENDING_OPERATOR_REVIEW" in Path(first["path"]).read_text(encoding="utf-8")
    assert inbox.cycle_header()
    assert inbox.status()["pending"] == 1

    duplicate = inbox.raise_alert(
        subject="weak rng",
        reason="random used for tokens",
        module="crypto_audit",
        summary="HIGH weak_rng finding",
    )
    assert duplicate["status"] == "deduplicated"
    assert inbox.status()["pending"] == 1

    resolved = inbox.resolve(first["id"], "approve")
    assert resolved["resolved"] is True
    assert inbox.status()["pending"] == 0


def test_route_high_findings_only_queues_high(tmp_path: Path):
    findings = [
        {"rule": "weak_rng", "severity": "HIGH", "path": "a.py", "line": 3, "message": "x"},
        {"rule": "weak_hash", "severity": "MEDIUM", "path": "a.py", "line": 4, "message": "y"},
    ]
    routed = emergency_inbox.route_high_findings(tmp_path, findings)
    assert len(routed) == 1
    assert len(emergency_inbox.EmergencyInbox(tmp_path).pending()) == 1


def test_inbox_refuses_escape(tmp_path: Path):
    inbox = emergency_inbox.EmergencyInbox(tmp_path)
    with pytest.raises(emergency_inbox.InboxError):
        inbox._guard(tmp_path / "outside" / "alert.md")
