import csv, json, tempfile, unittest
from pathlib import Path
from types import SimpleNamespace
from prepare_experiments import gq, spa, multi, GEO
from suite_core import tasks_for, task_prompt

def jl(p, rows):
    p.write_text(''.join(json.dumps(r)+'\n' for r in rows))
def tc(p, rows):
    with p.open('w',newline='') as f:
        w=csv.DictWriter(f,fieldnames=list(rows[0])); w.writeheader(); w.writerows(rows)

class Adapters(unittest.TestCase):
    def setUp(self): self.tmp=tempfile.TemporaryDirectory(); self.d=Path(self.tmp.name)
    def tearDown(self): self.tmp.cleanup()
    def test_gq(self):
        a,b='http://yago.example/resource/A','http://yago.example/resource/B'
        q=f'ASK {{ <{a}> <{GEO}sfTouches> <{b}> }}'
        jl(self.d/'answer_pairs.jsonl',[dict(id='1',question='Does A touch B?',original_query=q,rewritten_query=q,original_gold_raw='false',corrected_gold_raw={'boolean':True})])
        old=self.d/'old.nt'; new=self.d/'new.nt'; old.write_text(f'<{a}> <{GEO}sfDisjoint> <{b}> .\n'); new.write_text(f'<{a}> <{GEO}sfTouches> <{b}> .\n')
        r=next(gq(SimpleNamespace(reconstruction_dir=self.d,entity_seeds=None,original_nt=[old],repaired_nt=[new],paired_evidence=None)))
        self.assertIs(r['original_gold'],False); self.assertIs(r['reference_gold'],True); self.assertNotEqual(r['original_evidence'],r['corrected_evidence'])
    def test_spa(self):
        jl(self.d/'answer_pairs.jsonl',[dict(id='1',question='Choose a or b',answer_type='set',original_gold=['a'],corrected_gold=['b'],fully_reference_supported=False,reference_option_gold={'b':True})])
        tc(self.d/'option_checks.csv',[dict(id='1',original_pair_triples=json.dumps([['http://spatex.org/A','http://spatex.org/adjacent_to_and_east','http://spatex.org/B']]),repaired_pair_triples='[]')])
        r=next(spa(SimpleNamespace(reconstruction_dir=self.d)))
        self.assertEqual(r['corrected_gold'],['b']); self.assertIsNone(r['reference_gold']); self.assertEqual(len(r['original_evidence']),1)
    def test_multi(self):
        q=dict(id='1',question='Do A and B overlap?',answer_type='boolean',original_gold=False,kg_source='osmh3kg',sfid='C',is_true_premise=True,is_multimodal=False,entity_ids=['1','2'],native_answer_type='boolean')
        jl(self.d/'questions.jsonl',[q]); jl(self.d/'repairs.jsonl',[dict(id='1',corrected_gold=True,repair_reason='explicit_verified_claim_value')]); jl(self.d/'answer_pairs.jsonl',[dict(id='1',verified_inconsistency=True)]); jl(self.d/'evidence.jsonl',[dict(id='1',original_evidence=[dict(id='o1',text='Original fact')],corrected_evidence=[])])
        tc(self.d/'original_questions.csv',[dict(question_id='1',ground_truth_type='boolean',base_template='Do {{entity_A}} and {{entity_B}} overlap spatially?',entity_a_id='1',entity_b_id='2')]); p=self.d/'mappings.nt'; p.write_text(f'<urn:multiglobeqa:grc:osmh3kg:1> <{GEO}sfOverlaps> <urn:multiglobeqa:_no:osmh3kg:2> .\n')
        r=next(multi(SimpleNamespace(reconstruction_dir=self.d,entities=None,reference_nt=[p],joint_dir=None,by_country=None,evaluation_dir=None,include_audit_observations=False,max_extra=12)))
        self.assertEqual(r['corrected_evidence'][0],r['original_evidence'][0]); self.assertEqual(len(r['corrected_evidence']),2); self.assertIs(r['reference_gold'],True)
        tasks=list(tasks_for([r],['A','B','C'])); self.assertEqual(tasks[1]['question'],tasks[2]['question']); self.assertNotIn('reference_gold',task_prompt(tasks[2]))
if __name__=='__main__': unittest.main(verbosity=2)
