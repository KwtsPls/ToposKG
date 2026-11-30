import json
import unittest
from pathlib import Path
from copy import deepcopy
from prepare_dataset import indexed, prepare
from suite_core import tasks_for, task_prompt

class PreparationTests(unittest.TestCase):
    def setUp(self):
        p=Path(__file__).parent/'example_input'
        self.q=indexed(p/'questions.jsonl'); self.r=indexed(p/'repairs.jsonl'); self.e=indexed(p/'evidence.jsonl')
        self.m=json.loads((p/'manifest.json').read_text())
    def test_residual_errors_and_false_gold(self):
        ready,audit=prepare(self.q,self.r,self.e,self.m)
        self.assertEqual(len(ready),2)
        self.assertEqual(len(audit),3)
        self.assertIs(ready[0]['adjudicated_gold'],False)
        self.assertTrue(ready[1]['residual_repair_error'])
        self.assertFalse(audit[1]['ready'])
    def test_premise_excluded(self):
        self.q['fake-001']['is_true_premise']=False
        ready,audit=prepare(self.q,self.r,self.e,self.m)
        self.assertEqual(len(ready),1)
        self.assertIn('false_or_unverified_premise_requires_native_scorer',audit[0]['reasons'])
    def test_oracle_excluded(self):
        self.e['fake-001']['oracle']=True
        ready,audit=prepare(self.q,self.r,self.e,self.m)
        self.assertEqual(len(ready),1)
    def test_extra_id_rejected(self):
        self.r['extra']={}
        with self.assertRaises(ValueError): prepare(self.q,self.r,self.e,self.m)
    def test_same_question_no_gold_prompt(self):
        ready,_=prepare(self.q,self.r,self.e,self.m)
        ts=list(tasks_for(ready,['A','B','C']))
        self.assertEqual(len(ts),6)
        self.assertEqual(ts[0]['question'],ts[2]['question'])
        self.assertNotIn('adjudicated_gold',task_prompt(ts[2]))

if __name__=='__main__': unittest.main(verbosity=2)
