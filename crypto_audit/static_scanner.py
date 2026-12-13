"""Local-only static crypto scanner (AST based, optional Bandit).

Detects weak RNG, ECB mode, MD5/SHA1 use, non-constant-time secret comparison,
disabled TLS verification, and accidental external network targeting. The
scanner only reads local files; it never resolves a host, opens a socket, or
touches a secret.

Bandit is optional. When ``use_bandit=True`` and the package is importable the
scanner runs it on the same local paths; if it is missing the report simply
records that gracefully.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import urllib.parse
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

HIGH = "HIGH"
MEDIUM = "MEDIUM"
LOW = "LOW"

SUSPICIOUS_NAMES = (
    "secret",
    "token",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "private_key",
    "signing_key",
    "nonce",
    "salt",
    "hmac",
    "signature",
    "digest",
    "mac",
)

NETWORK_DOTTED = frozenset(
    {
        "requests.get",
        "requests.post",
        "requests.put",
        "requests.patch",
        "requests.delete",
        "requests.request",
        "httpx.get",
        "httpx.post",
        "httpx.request",
        "urllib.request.urlopen",
        "urllib.urlopen",
        "socket.socket.connect",
    }
)

INSECURE_CIPHERS = frozenset({"DES", "DES3", "ARC4", "ARC2", "Blowfish"})
_SECRET_PLACEHOLDERS = (
    "changeme",
    "change-me",
    "placeholder",
    "example",
    "sample",
    "dummy",
    "todo",
    "fixme",
    "redacted",
    "your_",
    "<insert",
)
_MIN_SECRET_LENGTH = 8

_SKIP_PARTS = frozenset(
    {"__pycache__", ".venv", ".git", "ip_quarantine", "emergency_inbox", "node_modules"}
)
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})


@dataclass
class Finding:
    rule: str
    severity: str
    path: str
    line: int
    message: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return ""


def _looks_secret(name: str) -> bool:
    lowered = name.lower()
    return any(token in lowered for token in SUSPICIOUS_NAMES)


def _literal_str(node: ast.AST) -> Optional[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _secret_literal(node: ast.AST) -> Optional[str]:
    """Extract a non-trivial string/bytes literal assigned to a secret-like name."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Constant) and isinstance(node.value, bytes):
        return node.value.decode("latin-1", errors="replace")
    return None


def _is_external_host(url: str) -> bool:
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    if not host:
        return False
    if host in _LOCAL_HOSTS or host.startswith("127."):
        return False
    return True


class _Visitor(ast.NodeVisitor):
    def __init__(self, path: str) -> None:
        self.path = path
        self.findings: List[Finding] = []

    def _add(self, rule: str, severity: str, node: ast.AST, message: str) -> None:
        self.findings.append(
            Finding(
                rule=rule,
                severity=severity,
                path=self.path,
                line=int(getattr(node, "lineno", 0) or 0),
                message=message,
            )
        )

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.name == "random":
                self._add("weak_rng", HIGH, node, "the 'random' module is not cryptographically secure RNG")
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = node.module or ""
        if module == "random":
            self._add("weak_rng", HIGH, node, "import from 'random' is not cryptographically secure RNG")
        if module == "hashlib":
            for alias in node.names:
                if alias.name in ("md5", "sha1"):
                    self._add("weak_hash", MEDIUM, node, f"import of weak hash '{alias.name}'")
        if module.startswith(("Crypto.Cipher", "Cryptodome.Cipher")):
            for alias in node.names:
                if alias.name in INSECURE_CIPHERS:
                    self._add(
                        "insecure_cipher",
                        HIGH,
                        node,
                        f"import of insecure cipher '{alias.name}'",
                    )
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr == "MODE_ECB":
            self._add("ecb_mode", HIGH, node, "ECB mode leaks plaintext structure; use an AEAD mode")
        if node.attr == "CERT_NONE":
            self._add("disabled_tls", HIGH, node, "TLS certificate verification disabled (CERT_NONE)")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        dotted = _dotted(node.func)
        name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")

        if dotted in ("hashlib.md5", "hashlib.sha1") or name in ("md5", "sha1"):
            self._add("weak_hash", MEDIUM, node, f"weak hash '{name}' used for hashing")
        if dotted.startswith("random."):
            self._add("weak_rng", HIGH, node, f"insecure RNG call '{dotted}'")
        if name == "_create_unverified_context":
            self._add("disabled_tls", HIGH, node, "unverified TLS context created")
        if name in INSECURE_CIPHERS or any(
            dotted.endswith(f"{cipher}.new") for cipher in INSECURE_CIPHERS
        ):
            self._add(
                "insecure_cipher",
                HIGH,
                node,
                f"insecure cipher '{dotted or name}' used for encryption",
            )

        for keyword in node.keywords:
            if keyword.arg == "verify" and isinstance(keyword.value, ast.Constant) and keyword.value.value is False:
                self._add("disabled_tls", HIGH, node, "TLS verification disabled (verify=False)")
            if (
                keyword.arg == "check_hostname"
                and isinstance(keyword.value, ast.Constant)
                and keyword.value.value is False
            ):
                self._add("disabled_tls", HIGH, node, "TLS hostname checking disabled")

        if dotted in NETWORK_DOTTED or name in ("urlopen",):
            target = _literal_str(node.args[0]) if node.args else None
            if target and _is_external_host(target):
                self._add(
                    "external_network_target",
                    HIGH,
                    node,
                    f"network call to non-local host in local-only audit code: {target}",
                )
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            if not isinstance(target, (ast.Name, ast.Attribute)):
                continue
            name = _dotted(target)
            if not name:
                continue
            literal = _secret_literal(node.value)
            if literal is None:
                continue
            stripped = literal.strip()
            if len(stripped) < _MIN_SECRET_LENGTH:
                continue
            lowered_literal = stripped.lower()
            if any(token in lowered_literal for token in _SECRET_PLACEHOLDERS):
                continue
            lowered_name = name.lower()
            if (
                lowered_name == "iv"
                or lowered_name.endswith("_iv")
                or lowered_name.endswith("iv")
                and lowered_name[:-2].endswith("_")
                or "nonce" in lowered_name
            ):
                self._add(
                    "hardcoded_iv",
                    HIGH,
                    node,
                    f"hardcoded IV/nonce literal assigned to '{name}'",
                )
            elif _looks_secret(name):
                self._add(
                    "hardcoded_secret",
                    HIGH,
                    node,
                    f"hardcoded secret literal assigned to '{name}'",
                )
        self.generic_visit(node)

    def visit_Compare(self, node: ast.Compare) -> None:
        for operator, comparator in zip(node.ops, node.comparators):
            if not isinstance(operator, (ast.Eq, ast.NotEq)):
                continue
            left = node.left
            right = comparator
            left_name = _dotted(left) if isinstance(left, (ast.Name, ast.Attribute)) else ""
            right_name = _dotted(right) if isinstance(right, (ast.Name, ast.Attribute)) else ""
            if (left_name and _looks_secret(left_name) and not isinstance(right, ast.Constant)) or (
                right_name and _looks_secret(right_name) and not isinstance(left, ast.Constant)
            ):
                self._add(
                    "non_constant_time_compare",
                    MEDIUM,
                    node,
                    "secret-like value compared with '=='/'!='; use hmac.compare_digest",
                )
        self.generic_visit(node)


def scan_source(path: Path | str, text: str) -> List[Finding]:
    path_str = str(path)
    try:
        tree = ast.parse(text, filename=path_str)
    except SyntaxError as exc:
        return [
            Finding(
                rule="parse_error",
                severity=LOW,
                path=path_str,
                line=int(exc.lineno or 0),
                message=f"could not parse: {exc.msg}",
            )
        ]
    visitor = _Visitor(path_str)
    visitor.visit(tree)
    return visitor.findings


def scan_file(path: Path | str) -> List[Finding]:
    target = Path(path)
    try:
        text = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return scan_source(target, text)


def _iter_python_files(paths: Iterable[Path | str]) -> List[Path]:
    files: List[Path] = []
    seen: set[str] = set()
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            candidates = path.rglob("*.py")
        else:
            candidates = [path]
        for candidate in candidates:
            if any(part in _SKIP_PARTS for part in candidate.parts):
                continue
            resolved = str(candidate.resolve())
            if resolved in seen:
                continue
            seen.add(resolved)
            if candidate.suffix == ".py":
                files.append(candidate)
    return sorted(files)


def _run_bandit(files: Sequence[Path]) -> Dict[str, Any]:
    if not files:
        return {"available": False, "reason": "no files"}
    try:
        import bandit  # noqa: F401  (import check only)
    except Exception:
        return {"available": False, "reason": "bandit not installed"}
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "bandit", "-q", "-f", "json", *map(str, files)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        payload = json.loads(proc.stdout or "{}")
        results = [
            {
                "rule": item.get("test_id"),
                "severity": str(item.get("issue_severity", "LOW")).upper(),
                "path": item.get("filename"),
                "line": item.get("line_number"),
                "message": item.get("issue_text"),
            }
            for item in (payload.get("results") or [])
        ]
        return {"available": True, "count": len(results), "results": results}
    except Exception as exc:  # pragma: no cover - optional tool must never be fatal
        return {"available": True, "error": f"{type(exc).__name__}: {exc}"}


def scan(
    paths: Iterable[Path | str],
    *,
    use_bandit: bool = False,
) -> Dict[str, Any]:
    """Scan local paths and return findings plus severity counts (local-only)."""
    files = _iter_python_files(paths)
    findings: List[Finding] = []
    for file in files:
        findings.extend(scan_file(file))
    counts = {HIGH: 0, MEDIUM: 0, LOW: 0}
    for finding in findings:
        counts[finding.severity] = counts.get(finding.severity, 0) + 1
    report: Dict[str, Any] = {
        "available": True,
        "files_scanned": len(files),
        "findings": [finding.to_dict() for finding in findings],
        "counts": counts,
        "bandit": _run_bandit(files) if use_bandit else {"available": False, "reason": "not requested"},
    }
    return report


def format_report(report: Dict[str, Any], limit: int = 20) -> str:
    counts = report.get("counts") or {}
    lines = [
        f"crypto static scan: {report.get('files_scanned', 0)} file(s) "
        f"HIGH={counts.get(HIGH, 0)} MEDIUM={counts.get(MEDIUM, 0)} LOW={counts.get(LOW, 0)}"
    ]
    for finding in (report.get("findings") or [])[:limit]:
        lines.append(
            f"  [{finding.get('severity')}] {finding.get('rule')} "
            f"{finding.get('path')}:{finding.get('line')} — {finding.get('message')}"
        )
    return "\n".join(lines)
