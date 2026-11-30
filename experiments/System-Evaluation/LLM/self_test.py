#!/usr/bin/env python3
"""Run offline unit checks. Uses no API keys, credits, or network."""
import unittest

from suite_core import (as_answer, correctness, f1_set, json_answer,
                        read_jsonl, task_prompt, tasks_for, validate_dataset)


class SuiteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.questions = read_jsonl("example_synthetic.jsonl")

    def test_inputs(self):
        self.assertEqual(validate_dataset(self.questions), [])

    def test_spa_skips_a(self):
        tasks = list(tasks_for(self.questions, ["A", "B", "C", "D"]))
        self.assertEqual(len(tasks), 11)
        self.assertFalse(any(t["benchmark"] == "sparagraph" and t["setting"] == "A" for t in tasks))

    def test_gold_not_in_prompt(self):
        task = next(tasks_for(self.questions, ["C"]))
        prompt = task_prompt(task)
        self.assertNotIn("adjudication_source", prompt)
        self.assertNotIn("corrected_gold", prompt)
        self.assertNotIn("original_gold", prompt)

    def test_factual_and_label_can_disagree(self):
        q = self.questions[0]
        self.assertEqual(correctness("yes", q["original_gold"], "boolean"), 1)
        self.assertEqual(correctness("yes", q["adjudicated_gold"], "boolean"), 0)
        self.assertEqual(correctness("no", q["adjudicated_gold"], "boolean"), 1)

    def test_set_metrics_and_ids(self):
        self.assertAlmostEqual(f1_set('["A", "B"]', ["A", "C"], "set"), .5)
        self.assertEqual(as_answer("true", "boolean"), True)
        self.assertEqual(as_answer("false", "boolean"), False)
        self.assertEqual(as_answer("[\"foo\"]", "set"), {"foo"})

    def test_local_json_fallback(self):
        got = json_answer('```json\n{"answer":"yes","evidence_ids":["e1"]}\n```')
        self.assertEqual(got, {"answer": "yes", "evidence_ids": ["e1"]})


if __name__ == "__main__":
    unittest.main(verbosity=2)
