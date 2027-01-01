#!/usr/bin/env python3
"""Lazy progressive-disclosure loader for repo-local SASK skills.

Stdlib only. It validates ``skills/registry.json`` and the SKILL.md files, and
loads the body of only the matched skills on demand. It never performs network
calls, never imports wired modules, and is never called from the hot relay
loop. No skill bodies are cached in process.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
REGISTRY_RELATIVE = Path("skills") / "registry.json"
MAX_SKILL_LINES = 500
REQUIRED_FIELDS = (
    "id",
    "path",
    "description",
    "triggers",
    "wired_modules",
    "invoked_when",
    "max_lines",
    "read_only_guards",
    "requires_env",
    "boundary_tags",
)
SECRET_PATTERNS = (
    re.compile(r"ibk_[A-Za-z0-9]{8,}"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN (?:RSA |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"(?i)(?:password|app_password)\s*[:=]\s*['\"][^'\"\s]{6,}"),
)
FORBIDDEN_MARKERS = (
    ".100x/",
    "npx skills add",
    "npx skills find",
    "100x-engineer-skill",
    "curl http",
    "curl -s",
    "wget http",
    "pip install",
    "npm install",
    "auto-update marketplace",
)
EXPECTED_SKILL_IDS = (
    "multi-axis-frontier",
    "cross-formalism-translator",
    "paradox-boundary-auditor",
    "wish-fiction-friction-compiler",
    "anti-masking-surgical-guard",
    "rss-signal-hygiene",
    "inbox-gmail-forwarder",
    "ci-sync-release-gate",
    "spec-griller-surgical-diff",
    "invariant-first-tdd",
)


def _load_registry(repo_root: Path) -> Dict[str, Any]:
    path = repo_root / REGISTRY_RELATIVE
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("skills"), list):
        raise ValueError("skills/registry.json must contain a skills list")
    return payload


def _scan_text_forbidden(text: str) -> List[str]:
    lowered = text.lower()
    found = [marker for marker in FORBIDDEN_MARKERS if marker.lower() in lowered]
    for pattern in SECRET_PATTERNS:
        if pattern.search(text):
            found.append("secret_pattern:" + pattern.pattern[:24])
    return found


def check_skills(repo_root: Optional[Path | str] = None) -> Dict[str, Any]:
    """Validate the registry, all SKILL.md files, budgets, and hygiene."""
    root = Path(repo_root) if repo_root is not None else REPO_ROOT
    errors: List[str] = []
    skills_out: List[Dict[str, Any]] = []
    try:
        registry = _load_registry(root)
    except (OSError, ValueError, TypeError) as exc:
        return {
            "ok": False,
            "reason": "registry_invalid",
            "error": str(exc),
            "skill_count": 0,
        }
    registry_errors = _scan_text_forbidden(
        (root / REGISTRY_RELATIVE).read_text(encoding="utf-8")
    )
    for marker in registry_errors:
        errors.append(f"registry.json forbidden marker: {marker}")
    seen_ids: set = set()
    seen_paths: set = set()
    for index, entry in enumerate(registry.get("skills") or []):
        if not isinstance(entry, dict):
            errors.append(f"skills[{index}] is not an object")
            continue
        missing = [field for field in REQUIRED_FIELDS if field not in entry]
        if missing:
            errors.append(f"skills[{index}] missing fields: {missing}")
            continue
        skill_id = str(entry.get("id") or "").strip()
        if not skill_id:
            errors.append(f"skills[{index}] empty id")
            continue
        if skill_id in seen_ids:
            errors.append(f"duplicate skill id: {skill_id}")
        seen_ids.add(skill_id)
        rel_path = str(entry.get("path") or "").strip()
        if rel_path in seen_paths:
            errors.append(f"duplicate skill path: {rel_path}")
        seen_paths.add(rel_path)
        expected_path = f"skills/{skill_id}/SKILL.md"
        if rel_path != expected_path:
            errors.append(f"{skill_id} path must be {expected_path}, got {rel_path}")
        skill_path = root / rel_path
        max_lines = int(entry.get("max_lines") or MAX_SKILL_LINES)
        if max_lines > MAX_SKILL_LINES:
            errors.append(f"{skill_id} max_lines {max_lines} exceeds {MAX_SKILL_LINES}")
        if not skill_path.is_file():
            errors.append(f"{skill_id} missing file: {rel_path}")
            continue
        try:
            text = skill_path.read_text(encoding="utf-8")
        except OSError as exc:
            errors.append(f"{skill_id} unreadable: {exc}")
            continue
        line_count = len(text.splitlines())
        if line_count > MAX_SKILL_LINES:
            errors.append(f"{skill_id} has {line_count} lines (> {MAX_SKILL_LINES})")
        if line_count > max_lines:
            errors.append(f"{skill_id} has {line_count} lines (> declared {max_lines})")
        if not text.lstrip().startswith("---"):
            errors.append(f"{skill_id} missing YAML frontmatter")
        if f"id: {skill_id}" not in text:
            errors.append(f"{skill_id} frontmatter id mismatch")
        for marker in _scan_text_forbidden(text):
            errors.append(f"{skill_id} forbidden marker: {marker}")
        wired = entry.get("wired_modules") or []
        if not isinstance(wired, list) or not wired:
            errors.append(f"{skill_id} wired_modules must be a non-empty list")
        else:
            for module in wired:
                module_path = root / str(module)
                if not module_path.exists():
                    errors.append(f"{skill_id} wired module missing: {module}")
        for list_field in ("triggers", "boundary_tags"):
            values = entry.get(list_field)
            if not isinstance(values, list) or not values:
                errors.append(f"{skill_id} {list_field} must be a non-empty list")
        if not isinstance(entry.get("requires_env"), list):
            errors.append(f"{skill_id} requires_env must be a list")
        skills_out.append(
            {
                "id": skill_id,
                "path": rel_path,
                "line_count": line_count,
                "max_lines": max_lines,
            }
        )
    missing_expected = [sid for sid in EXPECTED_SKILL_IDS if sid not in seen_ids]
    if missing_expected:
        errors.append(f"missing expected skills: {missing_expected}")
    if len(seen_ids) < len(EXPECTED_SKILL_IDS):
        errors.append(f"skill count {len(seen_ids)} below {len(EXPECTED_SKILL_IDS)}")
    hot_loop = root / "scripts" / "relay_loop.py"
    if hot_loop.is_file():
        hot_text = hot_loop.read_text(encoding="utf-8", errors="replace")
        if "SKILL.md" in hot_text or "skills/registry.json" in hot_text:
            errors.append("relay_loop.py must not read skill bodies or registry in the hot loop")
    return {
        "ok": not errors,
        "engine": "skill_registry",
        "version": 1,
        "skill_count": len(seen_ids),
        "required_count": len(EXPECTED_SKILL_IDS),
        "max_lines_cap": MAX_SKILL_LINES,
        "lazy_progressive_disclosure": True,
        "skills": sorted(skills_out, key=lambda s: s["id"]),
        "errors": errors,
    }


def _entry_text(entry: Dict[str, Any]) -> str:
    parts: List[str] = [
        str(entry.get("id") or ""),
        str(entry.get("description") or ""),
        str(entry.get("invoked_when") or ""),
    ]
    for field in ("triggers", "wired_modules", "boundary_tags", "requires_env"):
        values = entry.get(field) or []
        if isinstance(values, list):
            parts.extend(str(v) for v in values)
    return " ".join(parts).lower()


def match_skills(
    query: str,
    *,
    repo_root: Optional[Path | str] = None,
    limit: int = 3,
) -> Dict[str, Any]:
    """Lazily load only the bodies of skills that match a tag or module."""
    root = Path(repo_root) if repo_root is not None else REPO_ROOT
    needle = str(query or "").strip().lower()
    if not needle:
        return {
            "ok": False,
            "reason": "empty_query",
            "matched_count": 0,
            "skills": [],
        }
    try:
        registry = _load_registry(root)
    except (OSError, ValueError, TypeError) as exc:
        return {"ok": False, "reason": "registry_invalid", "error": str(exc), "skills": []}
    scored: List[tuple] = []
    for entry in registry.get("skills") or []:
        if not isinstance(entry, dict):
            continue
        haystack = _entry_text(entry)
        if needle in haystack:
            exact = 1 if needle == str(entry.get("id") or "").lower() else 0
            module_hit = 1 if needle in [str(m).lower() for m in (entry.get("wired_modules") or [])] else 0
            trigger_hit = 1 if any(needle == str(t).lower() for t in (entry.get("triggers") or [])) else 0
            scored.append((-(exact * 4 + module_hit * 2 + trigger_hit), str(entry.get("id")), entry))
    scored.sort(key=lambda item: (item[0], item[1]))
    matched: List[Dict[str, Any]] = []
    for _score, _id, entry in scored[: max(1, int(limit))]:
        path = root / str(entry.get("path") or "")
        body = ""
        line_count = 0
        try:
            body = path.read_text(encoding="utf-8")
            line_count = len(body.splitlines())
        except OSError:
            body = ""
        matched.append(
            {
                "id": entry.get("id"),
                "path": entry.get("path"),
                "description": entry.get("description"),
                "triggers": entry.get("triggers"),
                "wired_modules": entry.get("wired_modules"),
                "invoked_when": entry.get("invoked_when"),
                "requires_env": entry.get("requires_env"),
                "boundary_tags": entry.get("boundary_tags"),
                "body_loaded": bool(body),
                "line_count": line_count,
                "content": body,
            }
        )
    return {
        "ok": True,
        "query": needle,
        "matched_count": len(scored),
        "returned_count": len(matched),
        "lazy_progressive_disclosure": True,
        "skills": matched,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="SASK repo-local skill registry")
    parser.add_argument("--check", action="store_true", help="validate registry and skills")
    parser.add_argument("--match", default=None, help="lazily load matching skill(s)")
    parser.add_argument("--limit", type=int, default=3, help="max skills returned by --match")
    parser.add_argument("--repo-root", default=str(REPO_ROOT))
    args = parser.parse_args(list(argv) if argv is not None else None)
    root = Path(args.repo_root)
    if args.match is not None:
        result = match_skills(args.match, repo_root=root, limit=args.limit)
    else:
        result = check_skills(root)
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
