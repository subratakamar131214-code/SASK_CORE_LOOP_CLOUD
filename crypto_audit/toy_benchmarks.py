"""In-memory educational crypto benchmarks (local-only, deterministic).

Everything here is intentionally weak and runs entirely in memory:

* classical ciphers (Caesar, Vigenere, repeating-key XOR) — round-trip checks;
* self-generated toy RSA moduli of at most 128 bits, factored with trial
  division, Pollard's rho, and Fermat's method;
* a 2-3 round substitution-permutation network (SPN) with avalanche measurement.

No network access, no external host, no stored keys, and no leaking of real
credentials. Any request for an RSA modulus larger than 128 bits raises
``ValueError`` — this module is a teaching aid, not a cryptography library.
"""

from __future__ import annotations

import hashlib
import math
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

MAX_RSA_BITS = 128
MIN_RSA_BITS = 16

_ALPHABET = "abcdefghijklmnopqrstuvwxyz"
_SMALL_PRIMES: Tuple[int, ...] = (
    2,
    3,
    5,
    7,
    11,
    13,
    17,
    19,
    23,
    29,
    31,
    37,
    41,
    43,
    47,
    53,
    59,
    61,
    67,
    71,
    73,
    79,
    83,
    89,
    97,
)


# ---------------------------------------------------------------------------
# Classical ciphers
# ---------------------------------------------------------------------------


def caesar(text: str, shift: int) -> str:
    """Shift ASCII letters of ``text`` by ``shift`` positions (case preserving)."""
    shift %= 26
    out: List[str] = []
    for char in text:
        if char.isalpha():
            base = ord("A") if char.isupper() else ord("a")
            out.append(chr(base + (ord(char) - base + shift) % 26))
        else:
            out.append(char)
    return "".join(out)


def vigenere(text: str, key: str) -> str:
    """Repeating-key Vigenere over ASCII letters; decrypt by negated key."""
    if not key:
        return text
    shifts = [ord(char.lower()) - ord("a") for char in key if char.isalpha()]
    if not shifts:
        return text
    out: List[str] = []
    index = 0
    for char in text:
        if char.isalpha():
            base = ord("A") if char.isupper() else ord("a")
            out.append(chr(base + (ord(char) - base + shifts[index % len(shifts)]) % 26))
            index += 1
        else:
            out.append(char)
    return "".join(out)


def vigenere_decrypt(text: str, key: str) -> str:
    negated = "".join(
        chr(ord("a") + (-(ord(char.lower()) - ord("a"))) % 26) for char in key
    )
    return vigenere(text, negated)


def xor_bytes(data: bytes, key: bytes) -> bytes:
    """Repeating-key XOR; an involution so the same call decrypts."""
    if not key:
        raise ValueError("xor key must be non-empty")
    return bytes(byte ^ key[index % len(key)] for index, byte in enumerate(data))


# ---------------------------------------------------------------------------
# Primality and deterministic toy key generation
# ---------------------------------------------------------------------------


def is_probable_prime(n: int) -> bool:
    """Deterministic Miller-Rabin for the <=128-bit range used here."""
    if n < 2:
        return False
    for prime in _SMALL_PRIMES:
        if n % prime == 0:
            return n == prime
    d = n - 1
    s = 0
    while d % 2 == 0:
        s += 1
        d //= 2
    for base in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 41):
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


def next_prime(value: int) -> int:
    candidate = max(2, int(value))
    if candidate <= 2:
        return 2
    if candidate % 2 == 0:
        candidate += 1
    while not is_probable_prime(candidate):
        candidate += 2
    return candidate


def _seeded_odd(seed: int) -> int:
    """Deterministic 64-bit odd integer derived from ``seed`` (no RNG module)."""
    digest = hashlib.blake2b(
        f"toy-rsa::{int(seed)}".encode("utf-8"), digest_size=8
    ).digest()
    return int.from_bytes(digest, "big") | 1


def _check_bits(bits: int) -> int:
    bits = int(bits)
    if bits > MAX_RSA_BITS:
        raise ValueError(
            f"refusing RSA modulus > {MAX_RSA_BITS} bits (requested {bits}); "
            "this module is an educational benchmark, not a key generator"
        )
    if bits < MIN_RSA_BITS:
        raise ValueError(f"RSA modulus must be at least {MIN_RSA_BITS} bits")
    return bits


def generate_rsa_modulus(bits: int = 48, seed: int = 0) -> Dict[str, int]:
    """Self-generate a toy RSA modulus of ``bits`` bits (max 128).

    ``p`` and ``q`` are deliberately close together so Fermat's method is a
    fair, fast benchmark; this is *not* how real RSA primes are chosen.
    """
    bits = _check_bits(bits)
    half = max(5, bits // 2)
    mask = (1 << half) - 1
    p = next_prime((_seeded_odd(seed) & mask) | (1 << (half - 1)) | 1)
    delta = 2 + (int(seed) % 997)
    q = next_prime(p + delta)
    modulus = p * q
    return {"p": p, "q": q, "n": modulus, "bits": modulus.bit_length()}


# ---------------------------------------------------------------------------
# Factoring methods
# ---------------------------------------------------------------------------


def trial_division(n: int, limit: int = 500_000) -> Optional[int]:
    """Return the smallest factor of ``n`` found within ``limit`` trial steps."""
    if n < 4:
        return None
    if n % 2 == 0:
        return 2
    bound = min(limit, math.isqrt(n))
    factor = 3
    while factor <= bound:
        if n % factor == 0:
            return factor
        factor += 2
    return None


def pollard_rho(n: int, max_iterations: int = 2_000_000) -> Optional[int]:
    """Deterministic Pollard's rho (fixed ``c``/``x0``, Brent-style gcd checks)."""
    if n % 2 == 0:
        return 2
    if is_probable_prime(n):
        return None
    c = 1
    x = 2
    y = 2
    divisor = 1
    steps = 0
    while divisor == 1 and steps < max_iterations:
        x = (x * x + c) % n
        y = (y * y + c) % n
        y = (y * y + c) % n
        divisor = math.gcd(abs(x - y), n)
        steps += 1
    return divisor if 1 < divisor < n else None


def fermat_factor(n: int, max_iterations: int = 2_000_000) -> Optional[int]:
    """Fermat factorisation, best when ``n``'s factors are close together."""
    if n < 4 or n % 2 == 0:
        return 2 if n % 2 == 0 and n >= 4 else None
    a = math.isqrt(n)
    if a * a < n:
        a += 1
    for _ in range(max_iterations):
        b2 = a * a - n
        b = math.isqrt(b2)
        if b * b == b2:
            factor = a - b
            if 1 < factor < n:
                return factor
        a += 1
    return None


_METHODS = {
    "trial_division": trial_division,
    "pollard_rho": pollard_rho,
    "fermat": fermat_factor,
}


def factor_modulus(n: int, method: str = "pollard_rho", **kwargs: Any) -> Optional[int]:
    """Factor ``n`` with one of ``trial_division``, ``pollard_rho``, ``fermat``."""
    if method not in _METHODS:
        raise ValueError(f"unknown factoring method '{method}'")
    return _METHODS[method](int(n), **kwargs)


# ---------------------------------------------------------------------------
# Toy substitution-permutation network
# ---------------------------------------------------------------------------

_SBOX = (0xC, 0x5, 0x6, 0xB, 0x9, 0x0, 0xA, 0xD, 0x3, 0xE, 0xF, 0x8, 0x4, 0x7, 0x1, 0x2)
_SBOX_INV: Tuple[int, ...] = tuple(_SBOX.index(i) for i in range(16))


def _sbox_layer(value: int, box: Sequence[int]) -> int:
    out = 0
    for shift in range(0, 16, 4):
        nibble = (value >> shift) & 0xF
        out |= box[nibble] << shift
    return out


def _permute(value: int) -> int:
    # Rotate the four nibbles left by one position (invertible).
    return ((value << 4) | (value >> 12)) & 0xFFFF


def _inv_permute(value: int) -> int:
    return ((value >> 4) | (value << 12)) & 0xFFFF


def _round_keys(key: int, rounds: int) -> List[int]:
    keys = [key & 0xFFFF]
    for round_index in range(1, rounds):
        previous = keys[-1]
        rotated = ((previous << 1) | (previous >> 15)) & 0xFFFF
        keys.append(rotated ^ ((round_index * 0x1111) & 0xFFFF))
    return keys


def spn_encrypt(block: int, key: int, rounds: int = 3) -> int:
    """Encrypt a 16-bit block with a toy SPN (2-3 rounds)."""
    rounds = max(2, min(3, int(rounds)))
    state = block & 0xFFFF
    keys = _round_keys(key, rounds)
    for round_index in range(rounds):
        state ^= keys[round_index]
        state = _sbox_layer(state, _SBOX)
        if round_index < rounds - 1:
            state = _permute(state)
    return state


def spn_decrypt(block: int, key: int, rounds: int = 3) -> int:
    """Invert :func:`spn_encrypt`."""
    rounds = max(2, min(3, int(rounds)))
    state = block & 0xFFFF
    keys = _round_keys(key, rounds)
    for round_index in reversed(range(rounds)):
        if round_index < rounds - 1:
            state = _inv_permute(state)
        state = _sbox_layer(state, _SBOX_INV)
        state ^= keys[round_index]
    return state


def avalanche(rounds: int = 3, key: int = 0x1A2B, block: int = 0x1234) -> float:
    """Average output-bit difference when one plaintext bit is flipped."""
    baseline = spn_encrypt(block, key, rounds)
    total = 0
    for bit in range(16):
        flipped = spn_encrypt(block ^ (1 << bit), key, rounds)
        total += bin(baseline ^ flipped).count("1")
    return round(total / 16.0, 4)


# ---------------------------------------------------------------------------
# Benchmark suites
# ---------------------------------------------------------------------------


def run_classical_benchmark() -> Dict[str, Any]:
    plaintext = "Attack at dawn, defend at dusk."
    caesar_cipher = caesar(plaintext, 3)
    vigenere_cipher = vigenere(plaintext, "sask")
    payload = b"local-only deterministic test vector"
    xored = xor_bytes(payload, b"k3y")

    return {
        "engine": "toy_classical",
        "caesar_roundtrip": caesar(caesar_cipher, -3) == plaintext,
        "vigenere_roundtrip": vigenere_decrypt(vigenere_cipher, "sask") == plaintext,
        "xor_roundtrip": xor_bytes(xored, b"k3y") == payload,
        "samples": {
            "caesar": caesar_cipher,
            "vigenere": vigenere_cipher,
        },
    }


def run_rsa_benchmark(bits: int = 48, seed: int = 0) -> Dict[str, Any]:
    """Factor a self-generated toy modulus with all three methods."""
    key = generate_rsa_modulus(bits, seed=seed)
    n = key["n"]
    weak = 101 * next_prime(1 << (max(MIN_RSA_BITS, bits) // 2))

    results: Dict[str, Any] = {}
    for method in ("trial_division", "pollard_rho", "fermat"):
        target = weak if method == "trial_division" else n
        started = time.perf_counter()
        factor = factor_modulus(target, method)
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 4)
        verified = bool(factor and factor not in (1, target) and target % factor == 0)
        results[method] = {
            "target_bits": target.bit_length(),
            "factor": factor,
            "cofactor": (target // factor) if verified else None,
            "verified": verified,
            "elapsed_ms": elapsed_ms,
        }

    successes = [name for name, row in results.items() if row["verified"]]
    return {
        "engine": "toy_rsa",
        "bits": key["bits"],
        "max_bits": MAX_RSA_BITS,
        "modulus": n,
        "results": results,
        "ok": len(successes) == 3,
        "methods_verified": successes,
    }


def run_spn_benchmark(rounds: int = 3) -> Dict[str, Any]:
    key = 0x1A2B
    block = 0x1234
    ciphertext = spn_encrypt(block, key, rounds)
    return {
        "engine": "toy_spn",
        "rounds": rounds,
        "plaintext": block,
        "ciphertext": ciphertext,
        "roundtrip": spn_decrypt(ciphertext, key, rounds) == block,
        "avalanche_bits": avalanche(rounds, key, block),
        "ok": spn_decrypt(ciphertext, key, rounds) == block,
    }


def run_all(bits: int = 48, seed: int = 0) -> Dict[str, Any]:
    """Run the full toy benchmark suite (classical + RSA + SPN)."""
    classical = run_classical_benchmark()
    rsa = run_rsa_benchmark(bits=bits, seed=seed)
    spn = run_spn_benchmark(rounds=3)
    ok = bool(
        classical["caesar_roundtrip"]
        and classical["vigenere_roundtrip"]
        and classical["xor_roundtrip"]
        and rsa["ok"]
        and spn["ok"]
    )
    return {
        "engine": "toy_benchmarks",
        "ok": ok,
        "classical": classical,
        "rsa": rsa,
        "spn": spn,
    }
