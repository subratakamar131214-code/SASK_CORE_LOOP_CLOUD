"""Tests for the public-repo/token secret-hygiene guardrail."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
for extra in (ROOT, SCRIPTS):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import secret_hygiene_check as hygiene  # noqa: E402

FAKE_TOKENS = {
    "ibk": "ibk_abc123DEF456ghi789",
    "ghp": "ghp_abc123DEF456ghi789jkl012",
    "github_pat": "github_pat_11ABCDEFG_abc123DEF456ghi789",
}


class TestSecretHygiene(unittest.TestCase):
    def test_scan_text_finds_only_prefixes(self) -> None:
        text = f"a={FAKE_TOKENS['ibk']}\nb={FAKE_TOKENS['ghp']}\nc={FAKE_TOKENS['github_pat']}\n"
        findings = hygiene.scan_text(text)
        self.assertEqual([line for line, _ in findings], [1, 2, 3])
        self.assertEqual([prefix for _, prefix in findings], ["ibk_", "ghp_", "github_pat_"])
        rendered = hygiene.format_findings(
            [{"path": "x.py", "line": line, "prefix": prefix} for line, prefix in findings]
        )
        for token in FAKE_TOKENS.values():
            self.assertNotIn(token, rendered)
        self.assertIn("ibk_***", rendered)

    def test_clean_repo_has_no_findings(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "app.py").write_text("print('hello')\n", encoding="utf-8")
            self.assertEqual(hygiene.scan_repository(root), [])

    def test_tracked_file_and_telemetry_log_are_scanned(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "config.py").write_text(f"KEY = '{FAKE_TOKENS['ghp']}'\n", encoding="utf-8")
            findings = hygiene.scan_repository(root)
            self.assertEqual(findings, [{"path": "config.py", "line": 1, "prefix": "ghp_"}])

            # Telemetry log is scanned even when not tracked.
            (root / "config.py").write_text("print('ok')\n", encoding="utf-8")
            log = root / "cycle_telemetry.jsonl"
            log.write_text(
                '{"record_type": "event"}\n{"note": "' + FAKE_TOKENS["ibk"] + '"}\n',
                encoding="utf-8",
            )
            findings = hygiene.scan_repository(root)
            self.assertEqual(
                findings,
                [{"path": "cycle_telemetry.jsonl", "line": 2, "prefix": "ibk_"}],
            )
            self.assertEqual(hygiene.main(["--root", str(root)]), 1)

    def test_test_directories_are_skipped_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "tests").mkdir()
            (root / "tests" / "test_fixture.py").write_text(
                f"FAKE = '{FAKE_TOKENS['ibk']}'\n", encoding="utf-8"
            )
            (root / "tests_v2").mkdir()
            (root / "tests_v2" / "test_fixture.py").write_text(
                f"FAKE = '{FAKE_TOKENS['github_pat']}'\n", encoding="utf-8"
            )
            self.assertEqual(hygiene.scan_repository(root), [])
            included = hygiene.scan_repository(root, include_tests=True)
            self.assertEqual(len(included), 2)

    def test_sask_snapshots_are_scanned_even_when_untracked(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            snapshot = root / ".sask_demo.json"
            snapshot.write_text(
                '{"note": "' + FAKE_TOKENS["ghp"] + '"}',
                encoding="utf-8",
            )
            findings = hygiene.scan_repository(root)
            self.assertEqual(
                findings,
                [{"path": ".sask_demo.json", "line": 1, "prefix": "ghp_"}],
            )
            snapshot.write_text('{"note": "clean"}', encoding="utf-8")
            self.assertEqual(hygiene.scan_repository(root), [])

    def test_current_repository_passes_guardrail(self) -> None:
        findings = hygiene.scan_repository(ROOT)
        self.assertEqual(findings, [], hygiene.format_findings(findings))
        for snapshot in sorted(ROOT.glob(".sask_*.json")):
            self.assertEqual(
                hygiene.scan_file(snapshot),
                [],
                f"raw token prefix in snapshot {snapshot.name}",
            )


if __name__ == "__main__":
    unittest.main()
