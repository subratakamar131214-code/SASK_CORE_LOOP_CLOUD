"""Conjecture-to-falsification gate: sandbox isolation, held-out scoring, rollback."""

from __future__ import annotations

import os
import sys
import unittest

from sask_v2 import falsification
from sask_v2.falsification import (
    Budget,
    Hypothesis,
    decide,
    evaluate_sources,
    run_cases,
    run_sandbox,
)


class HypothesisTest(unittest.TestCase):
    def test_valid_hypothesis(self):
        hypo = Hypothesis(
            statement="Raising abstraction depth improves held-out transfer.",
            expected_mechanism="Deeper abstractions expose reusable invariants.",
            falsification_test="Reject if held-out gain stays below 0.02.",
            confidence=0.8,
        )
        ok, reason = hypo.validate()
        self.assertTrue(ok, reason)
        self.assertEqual(hypo.to_dict()["confidence"], 0.8)

    def test_short_fields_are_rejected(self):
        hypo = Hypothesis(statement="x", expected_mechanism="y", falsification_test="z")
        ok, reason = hypo.validate()
        self.assertFalse(ok)
        self.assertIn("too short", reason)


class SandboxTest(unittest.TestCase):
    def test_marker_payload_is_parsed(self):
        source = (
            "import json\n"
            "print('@@SASK_RESULT@@' + json.dumps({'ok': True, 'value': 3}))\n"
        )
        result = run_sandbox(source, timeout=30)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.payload, {"ok": True, "value": 3})

    def test_nonzero_exit_is_reported(self):
        result = run_sandbox("raise SystemExit(3)\n", timeout=30)
        self.assertFalse(result.ok)
        self.assertEqual(result.error, "exit_3")

    def test_timeout_kills_child(self):
        result = run_sandbox("import time\ntime.sleep(30)\n", timeout=1.0)
        self.assertFalse(result.ok)
        self.assertEqual(result.error, "timeout")
        self.assertLess(result.duration_seconds, 25.0)

    def test_missing_marker_is_reported(self):
        result = run_sandbox("print('hello')\n", timeout=30)
        self.assertFalse(result.ok)
        self.assertEqual(result.error, "missing_result_marker")

    def test_token_budget_blocks_before_spawn(self):
        budget = Budget(max_seconds=30, max_tokens=1)
        result = run_sandbox("print('x' * 500)\n", timeout=5, budget=budget)
        self.assertFalse(result.ok)
        self.assertEqual(result.error, "token_budget_exceeded")

    def test_time_budget_blocks_before_spawn(self):
        budget = Budget(max_seconds=5, max_tokens=10_000)
        result = run_sandbox("print('ok')\n", timeout=30, budget=budget)
        self.assertFalse(result.ok)
        self.assertEqual(result.error, "time_budget_exceeded")

    @unittest.skipUnless(os.name != "nt", "POSIX session isolation only")
    def test_child_runs_in_its_own_session(self):
        source = (
            "import os, json\n"
            "print('@@SASK_RESULT@@' + json.dumps({'sid': os.getsid(0), 'pid': os.getpid()}))\n"
        )
        result = run_sandbox(source, timeout=30)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.payload["sid"], result.payload["pid"])


CANDIDATE = "def solve(x):\n    return x + 1\n"
BASELINE = "def solve(x):\n    return x\n"
CASES = [
    {"args": [1], "expect": 2},
    {"args": [5], "expect": 6, "invariant": True},
]


class HeldOutGateTest(unittest.TestCase):
    def test_promote_on_true_gain(self):
        evaluated = evaluate_sources(CANDIDATE, BASELINE, CASES, timeout=30)
        self.assertEqual(evaluated["delta"], 1.0)
        self.assertTrue(evaluated["invariants_ok"])
        decision = decide(evaluated)
        self.assertEqual(decision["action"], "promote")
        self.assertTrue(decision["retain_in_archive"])

    def test_insufficient_gain_rolls_back(self):
        neutral_cases = [{"args": [1], "expect": 1}, {"args": [5], "expect": 5}]
        evaluated = evaluate_sources(BASELINE, BASELINE, neutral_cases, timeout=30)
        decision = decide(evaluated, min_gain=0.02)
        self.assertEqual(decision["action"], "rollback")
        self.assertEqual(decision["reason"], "insufficient_gain")

    def test_invariant_regression_rolls_back_and_drops_archive(self):
        candidate = "def solve(x):\n    return x\n"
        cases = [{"args": [1], "expect": 2, "invariant": True}]
        evaluated = evaluate_sources(candidate, BASELINE, cases, timeout=30)
        self.assertFalse(evaluated["invariants_ok"])
        decision = decide(evaluated)
        self.assertEqual(decision["action"], "rollback")
        self.assertEqual(decision["reason"], "invariant_regression")
        self.assertFalse(decision["retain_in_archive"])

    def test_syntax_error_candidate_cannot_promote(self):
        evaluated = evaluate_sources("def solve(:\n", BASELINE, CASES, timeout=30)
        self.assertNotEqual(evaluated["candidate_error"], "")
        decision = decide(evaluated)
        self.assertEqual(decision["action"], "rollback")

    def test_run_cases_reports_partial_scores(self):
        cases = [{"args": [1], "expect": 2}, {"args": [2], "expect": 99}]
        result = run_cases(CANDIDATE, cases, timeout=30)
        self.assertTrue(result["ok"])
        self.assertEqual(result["passed"], 1)
        self.assertEqual(result["score"], 0.5)


if __name__ == "__main__":
    unittest.main()
