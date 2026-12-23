"""Verified-Skill Indexer.

Indexes ``verify.py``-passing modules and functions so ``mutate.py`` and
``engineer.py`` can retrieve and compose proven artifacts before generating new
code. Only artifacts marked as verified are indexed.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _tokens(text: str) -> set:
    return set(re.findall(r"[a-z0-9_]+", str(text or "").lower()))


class VerifiedSkillIndexer:
    """Deterministic in-memory/JSON index of verified skills."""

    def __init__(self, state_path: Optional[Path] = None) -> None:
        self.state_path = Path(state_path) if state_path else None
        self.skills: Dict[str, Dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self.state_path or not self.state_path.is_file():
            return
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.skills = dict(payload.get("skills") or {})
        except (OSError, ValueError):
            return

    def save(self) -> None:
        if not self.state_path:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
            tmp.write_text(
                json.dumps(
                    {"skills": self.skills, "updated_at": _utc_now()},
                    indent=2,
                    sort_keys=True,
                ),
                encoding="utf-8",
            )
            tmp.replace(self.state_path)
        except OSError:
            return

    def index_source(
        self,
        module: str,
        source: str,
        *,
        verify_passed: bool,
        path: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Parse Python source and index functions/classes if verification passed."""
        if not verify_passed:
            return []
        try:
            tree = ast.parse(source)
        except SyntaxError:
            return []
        digest = hashlib.sha256(source.encode("utf-8")).hexdigest()[:16]
        indexed: List[Dict[str, Any]] = []
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                kind = "function"
            elif isinstance(node, ast.ClassDef):
                kind = "class"
            else:
                continue
            name = node.name
            if name.startswith("_"):
                continue
            skill_id = f"{module}:{name}"
            docstring = ast.get_docstring(node) or ""
            args = []
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                args = [a.arg for a in node.args.args]
            entry = {
                "skill_id": skill_id,
                "module": module,
                "name": name,
                "kind": kind,
                "line": int(getattr(node, "lineno", 0)),
                "args": args,
                "doc": docstring[:200],
                "source_hash": digest,
                "path": path,
                "verified": True,
                "tokens": sorted(_tokens(name + " " + docstring))[:32],
                "indexed_at": _utc_now(),
            }
            self.skills[skill_id] = entry
            indexed.append(entry)
        return indexed

    def index_file(self, path: Path | str, *, verify_passed: bool) -> List[Dict[str, Any]]:
        file_path = Path(path)
        if not file_path.is_file():
            return []
        try:
            source = file_path.read_text(encoding="utf-8")
        except OSError:
            return []
        return self.index_source(
            file_path.stem,
            source,
            verify_passed=verify_passed,
            path=str(file_path),
        )

    def index_repo(self, root: Path | str, *, verified_modules: Optional[Sequence[str]] = None) -> int:
        """Index top-level *.py modules (optionally only the listed names)."""
        base = Path(root)
        count = 0
        for candidate in sorted(base.glob("*.py")):
            if candidate.name == "verify.py":
                continue
            if verified_modules is not None and candidate.stem not in verified_modules:
                continue
            self.index_file(candidate, verify_passed=True)
            count += 1
        return count

    def retrieve(self, query: str, *, limit: int = 5) -> List[Dict[str, Any]]:
        """Retrieve verified skills by deterministic token overlap."""
        q = _tokens(query)
        if not q:
            return []
        scored = []
        for entry in self.skills.values():
            if not entry.get("verified"):
                continue
            tokens = set(entry.get("tokens") or [])
            overlap = len(q & tokens)
            if overlap == 0 and entry["name"].lower() not in str(query).lower():
                continue
            score = overlap + (2 if entry["name"].lower() in str(query).lower() else 0)
            scored.append((score, entry["skill_id"], entry))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [dict(item[2]) for item in scored[: max(0, int(limit))]]

    def compose(self, skill_ids: Iterable[str]) -> Dict[str, Any]:
        """Compose a reuse plan for previously verified skills."""
        selected = []
        missing = []
        for skill_id in skill_ids:
            entry = self.skills.get(skill_id)
            if entry and entry.get("verified"):
                selected.append(entry["skill_id"])
            else:
                missing.append(skill_id)
        return {
            "skills": selected,
            "missing": missing,
            "complete": not missing,
            "deterministic": True,
        }

    def status(self) -> Dict[str, Any]:
        return {
            "available": True,
            "engine": "verified_skill_indexer",
            "skill_count": len(self.skills),
            "verified_count": sum(1 for s in self.skills.values() if s.get("verified")),
        }
