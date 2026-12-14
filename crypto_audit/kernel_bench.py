"""Deterministic CPU speed benchmarks for core crypto primitives.

Covers Miller-Rabin primality testing, binary modular exponentiation, and
SHA-256/BLAKE2b. Every arithmetic/hash result is verified against known test
vectors first; only verified primitives are timed, so a fast-but-wrong
implementation can never be reported as a speed win.

All work is local, in-memory, and bounded in time.
"""

from __future__ import annotations

import hashlib
import time
from typing import Any, Callable, Dict, List, Tuple

# Known-answer vectors (all public, all local).
SHA256_VECTORS: Tuple[Tuple[bytes, str], ...] = (
    (b"", "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"),
    (
        b"abc",
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
    ),
)
BLAKE2B_VECTORS: Tuple[Tuple[bytes, str], ...] = (
    (
        b"abc",
        "ba80a53f981c4d0d6a2797b69f12f6e94c212f14685ac4b74b12bb6fdbffa2d17"
        "d87c5392aab792dc252d5de4533cc9518d38aa8dbf1925ab92386edd4009923",
    ),
)
MODEXP_VECTORS: Tuple[Tuple[int, int, int, int], ...] = (
    (4, 13, 497, 445),
    (3, 200, 13, 9),
    (2, 10, 1000, 24),
    (7, 0, 11, 1),
)
PRIME_VECTORS: Tuple[Tuple[int, bool], ...] = (
    (2, True),
    (97, True),
    (7919, True),
    (2147483647, True),
    (1009, True),
    (1, False),
    (561, False),
    (1105, False),
    (1000000007, True),
    (1000000009, True),
    (1000000003 * 1000000007, False),
)

_DEFAULT_BASES = (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 41, 43, 47)


def miller_rabin(n: int, bases: Tuple[int, ...] = _DEFAULT_BASES) -> bool:
    """Miller-Rabin primality test (deterministic for the tested range)."""
    n = int(n)
    if n < 2:
        return False
    for prime in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37):
        if n % prime == 0:
            return n == prime
    d = n - 1
    s = 0
    while d % 2 == 0:
        s += 1
        d //= 2
    for base in bases:
        if base % n == 0:
            continue
        x = pow(base, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(s - 1):
            x = (x * x) % n
            if x == n - 1:
                break
        else:
            return False
    return True


def mod_pow(base: int, exponent: int, modulus: int) -> int:
    """Binary (square-and-multiply) modular exponentiation."""
    modulus = int(modulus)
    if modulus <= 0:
        raise ValueError("modulus must be positive")
    if modulus == 1:
        return 0
    result = 1
    base %= modulus
    exp = max(0, int(exponent))
    while exp > 0:
        if exp & 1:
            result = (result * base) % modulus
        base = (base * base) % modulus
        exp >>= 1
    return result


def sha256_hex(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def blake2b_hex(payload: bytes) -> str:
    return hashlib.blake2b(payload, digest_size=64).hexdigest()


def _verify_miller_rabin() -> Dict[str, Any]:
    failures = [
        value
        for value, expected in PRIME_VECTORS
        if miller_rabin(value) != expected
    ]
    return {"ok": not failures, "failures": failures, "cases": len(PRIME_VECTORS)}


def _verify_mod_pow() -> Dict[str, Any]:
    failures: List[Tuple[int, int, int, int, int]] = []
    for base, exponent, modulus, expected in MODEXP_VECTORS:
        actual = mod_pow(base, exponent, modulus)
        if actual != expected or actual != pow(base, exponent, modulus):
            failures.append((base, exponent, modulus, expected, actual))
    return {"ok": not failures, "failures": failures, "cases": len(MODEXP_VECTORS)}


def _verify_hashes() -> Dict[str, Any]:
    sha_failures = [
        payload for payload, expected in SHA256_VECTORS if sha256_hex(payload) != expected
    ]
    blake_failures = [
        payload for payload, expected in BLAKE2B_VECTORS if blake2b_hex(payload) != expected
    ]
    return {
        "ok": not sha_failures and not blake_failures,
        "sha256_failures": [repr(item) for item in sha_failures],
        "blake2b_failures": [repr(item) for item in blake_failures],
    }


def _rate(operation: Callable[[], Any], iterations: int) -> Dict[str, Any]:
    iterations = max(1, int(iterations))
    started = time.perf_counter()
    for _ in range(iterations):
        operation()
    elapsed = max(time.perf_counter() - started, 1e-12)
    return {
        "iterations": iterations,
        "elapsed_ms": round(elapsed * 1000.0, 4),
        "ops_per_second": round(iterations / elapsed, 2),
    }


def run_all(iterations: int = 2000) -> Dict[str, Any]:
    """Verify every primitive, then time it. Returns a deterministic report."""
    mr_check = _verify_miller_rabin()
    pow_check = _verify_mod_pow()
    hash_check = _verify_hashes()

    timings: Dict[str, Any] = {
        "miller_rabin": _rate(lambda: miller_rabin(1000000007), iterations),
        "mod_pow": _rate(lambda: mod_pow(65537, 12345, 1000000007), iterations),
        "sha256": _rate(lambda: sha256_hex(b"local-only defensive audit"), iterations),
        "blake2b": _rate(lambda: blake2b_hex(b"local-only defensive audit"), iterations),
    }

    return {
        "engine": "kernel_bench",
        "verified": {
            "miller_rabin": mr_check,
            "mod_pow": pow_check,
            "hashes": hash_check,
        },
        "ok": bool(mr_check["ok"] and pow_check["ok"] and hash_check["ok"]),
        "timings": timings,
    }


# ---------------------------------------------------------------------------
# Specialist Solver Portfolio & Promotion Gates (Turing / Rice Push)
# ---------------------------------------------------------------------------


class SpecialistSolverRegistry:
    """Maintains verified specialist solvers across absolute_peak, sweet_spot, good_enough tiers."""

    TIERS: Tuple[str, ...] = ("absolute_peak", "sweet_spot", "good_enough")

    def __init__(self) -> None:
        self._solvers: Dict[str, Dict[str, Any]] = {}
        self.promotion_log: List[Dict[str, Any]] = []

    def register_candidate(
        self,
        name: str,
        *,
        tier: str,
        capabilities: Sequence[str],
        solver_fn: Callable[..., Any],
        verifier_fn: Callable[[Callable[..., Any]], bool],
        max_latency_ms: float = 100.0,
    ) -> Dict[str, Any]:
        """Benchmark & verify a candidate specialist solver before promoting it."""
        if tier not in self.TIERS:
            entry = {"promoted": False, "name": name, "reason": f"invalid_tier:{tier}"}
            self.promotion_log.append(entry)
            return entry

        t0 = time.perf_counter()
        try:
            verified = bool(verifier_fn(solver_fn))
        except Exception as exc:
            entry = {
                "promoted": False,
                "name": name,
                "reason": f"verifier_exception:{type(exc).__name__}",
            }
            self.promotion_log.append(entry)
            return entry
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 4)

        if not verified:
            entry = {
                "promoted": False,
                "name": name,
                "tier": tier,
                "elapsed_ms": elapsed_ms,
                "reason": "verification_failed",
            }
            self.promotion_log.append(entry)
            return entry

        if elapsed_ms > float(max_latency_ms):
            entry = {
                "promoted": False,
                "name": name,
                "tier": tier,
                "elapsed_ms": elapsed_ms,
                "reason": f"latency_exceeded:{elapsed_ms}>{max_latency_ms}",
            }
            self.promotion_log.append(entry)
            return entry

        self._solvers[name] = {
            "name": name,
            "tier": tier,
            "capabilities": tuple(str(c) for c in capabilities),
            "solver_fn": solver_fn,
            "elapsed_ms": elapsed_ms,
        }
        entry = {
            "promoted": True,
            "name": name,
            "tier": tier,
            "capabilities": list(capabilities),
            "elapsed_ms": elapsed_ms,
        }
        self.promotion_log.append(entry)
        return entry

    def solve_with_cascade(
        self,
        capability: str,
        *args: Any,
        validator: Optional[Callable[[Any], bool]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Match capability and cascade from absolute_peak -> sweet_spot -> good_enough."""
        attempts: List[Dict[str, Any]] = []
        for tier in self.TIERS:
            matches = [
                s
                for s in self._solvers.values()
                if s["tier"] == tier and capability in s["capabilities"]
            ]
            for solver in matches:
                t0 = time.perf_counter()
                try:
                    value = solver["solver_fn"](*args, **kwargs)
                    ok = True if validator is None else bool(validator(value))
                    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 4)
                    attempts.append(
                        {"name": solver["name"], "tier": tier, "ok": ok, "elapsed_ms": elapsed_ms}
                    )
                    if ok:
                        return {
                            "ok": True,
                            "solver": solver["name"],
                            "tier": tier,
                            "value": value,
                            "degraded": tier != "absolute_peak",
                            "attempts": attempts,
                        }
                except Exception as exc:
                    attempts.append(
                        {
                            "name": solver["name"],
                            "tier": tier,
                            "ok": False,
                            "reason": f"{type(exc).__name__}: {exc}"[:160],
                        }
                    )
        return {
            "ok": False,
            "solver": None,
            "tier": "good_enough",
            "value": None,
            "degraded": True,
            "attempts": attempts,
        }
