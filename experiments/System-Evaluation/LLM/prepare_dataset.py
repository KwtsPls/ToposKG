#!/usr/bin/env python3
"""Join frozen questions, repair/adjudication audit and paired KG evidence, offline.
Only complete, independently adjudicated, comparable pairs enter ready.jsonl.
All questions, including excluded ones, remain in audit.jsonl and coverage.json.
"""
import argparse
import hashlib
import json
import math
from collections import Counter
from pathlib import Path

from suite_core import read_jsonl, validate_dataset, correctness, normalize_evidence

BENCHMARKS = {'geoquestions1089', 'sparagraph', 'multiglobeqa'}
TYPES = {'boolean', 'entity', 'text', 'number', 'set'}


def indexed(path):
    result = {}
    for row in read_jsonl(path):
        rid = row.get('id')
        if not isinstance(rid, str) or not rid.strip() or rid in result:
            raise ValueError(f'{path}: missing, non-string or duplicate id {rid!r}')
        result[rid] = row
    return result


def write_jsonl(path, rows):
    with path.open('w', encoding='utf-8') as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + '\n')


def valid_gold(value, kind):
    if kind == 'boolean':
        return type(value) is bool
    if kind == 'number':
        return type(value) in (int, float) and math.isfinite(value)
    if kind == 'set':
        return isinstance(value, list) and all(isinstance(v, str) and v.strip() for v in value)
    return isinstance(value, str) and bool(value.strip())


def nonempty(x):
    return isinstance(x, str) and bool(x.strip())


def prepare(questions, repairs, evidence, manifest):
    for name, table in [('repairs', repairs), ('evidence', evidence)]:
        if set(table) - set(questions):
            raise ValueError(f'{name}: unknown question IDs: {sorted(set(table)-set(questions))[:10]}')
    for k in ('benchmark', 'benchmark_version', 'original_kg', 'repaired_kg', 'retriever', 'retrieval_config'):
        if not nonempty(manifest.get(k)):
            raise ValueError(f'manifest requires {k}')
    bench = manifest['benchmark']
    if bench not in BENCHMARKS or manifest['original_kg'] == manifest['repaired_kg']:
        raise ValueError('Invalid benchmark or identical snapshot identifiers')
    if not questions:
        raise ValueError('No questions')
    ready, audit = [], []
    for rid, q in questions.items():
        a, e = repairs.get(rid, {}), evidence.get(rid, {})
        reasons = []
        kind = q.get('answer_type')
        if not nonempty(q.get('question')):
            raise ValueError(f'{rid}: missing question')
        if q.get('benchmark', bench) != bench:
            raise ValueError(f'{rid}: benchmark differs from manifest')
        if kind not in TYPES:
            reasons.append('unsupported_answer_type')
        if not valid_gold(q.get('original_gold'), kind):
            reasons.append('missing_or_invalid_original_gold')
        if bench == 'multiglobeqa':
            if (q.get('kg_source'), q.get('sfid')) not in {('osmh3kg','C'), ('osmh3kg','E'), ('worldkg','C')}:
                reasons.append('outside_multiglobeqa_scope')
            if q.get('is_true_premise') is not True or a.get('corrected_is_true_premise') is not True:
                reasons.append('false_or_unverified_premise_requires_native_scorer')
            if q.get('is_multimodal') is not False:
                reasons.append('multimodal_or_unknown_modality')
        if not a:
            reasons.append('missing_repair_record')
        if a.get('mapping_status') != 'verified':
            reasons.append('mapping_not_verified')
        if a.get('repair_status') != 'complete':
            reasons.append('repair_not_complete')
        if a.get('adjudication_status') != 'verified' or not nonempty(a.get('adjudication_source')):
            reasons.append('independent_adjudication_missing')
        for field in ('corrected_gold', 'adjudicated_gold'):
            if not valid_gold(a.get(field), kind):
                reasons.append('missing_or_invalid_' + field)
        aliases = q.get('answer_aliases', {})
        if not isinstance(aliases, dict) or not all(isinstance(k,str) and isinstance(v,str) for k,v in aliases.items()):
            raise ValueError(f'{rid}: invalid answer_aliases')
        # Keep residual factual errors in the cohort: do not condition eligibility on repair success.
        valid_pair = valid_gold(q.get('original_gold'), kind) and valid_gold(a.get('corrected_gold'), kind) and kind in TYPES
        change = 'unverifiable'
        if valid_pair:
            change = 'unchanged' if correctness(q['original_gold'], a['corrected_gold'], kind, aliases) == 1 else 'changed'
        residual = None
        factual_change = change
        if valid_pair and valid_gold(a.get('adjudicated_gold'), kind):
            residual = correctness(a['corrected_gold'], a['adjudicated_gold'], kind, aliases) != 1
            factual_change = 'unchanged' if correctness(q['original_gold'], a['adjudicated_gold'], kind, aliases) == 1 else 'changed'
        if a.get('corrected_question') not in (None, '', q['question']):
            reasons.append('question_rewritten_not_comparable')
        ev = {}
        for prefix in ('original', 'corrected'):
            field = prefix + '_evidence'
            ev[field] = normalize_evidence(e.get(field, []))
            if e.get(prefix + '_retrieval_status') != 'ok' or not ev[field]:
                reasons.append(prefix + '_evidence_missing_or_failed')
            if e.get(prefix + '_kg') != manifest['original_kg' if prefix=='original' else 'repaired_kg']:
                reasons.append(prefix + '_snapshot_mismatch')
        if e.get('retrieval_config') != manifest['retrieval_config']:
            reasons.append('retrieval_config_mismatch')
        if not nonempty(e.get('retrieval_method')) or e.get('retrieval_method') != manifest['retriever']:
            reasons.append('retrieval_method_mismatch')
        if e.get('oracle') is not False:
            reasons.append('oracle_or_unknown_retrieval')
        # The inference runner would silently truncate above these defaults.
        for prefix, items in ev.items():
            if len(items) > 16 or any(len(x['text']) > 500 for x in items):
                reasons.append(prefix + '_exceeds_default_prompt_budget')
        out = {'id':rid, 'benchmark':bench, 'question':q['question'], 'answer_type':kind,
               'original_gold':q.get('original_gold'), 'corrected_gold':a.get('corrected_gold'),
               'adjudicated_gold':a.get('adjudicated_gold'), 'adjudication_source':a.get('adjudication_source',''),
               'correction_status':factual_change if not reasons else 'unverifiable',
               'residual_repair_error':residual,
               'answer_aliases':aliases, **ev}
        # Keep metadata in ready records for audit, never in prompts.
        for key in ('kg_source','sfid','ground_truth_type','tid','entity_ids','is_true_premise','is_multimodal'):
            if key in q:
                out[key] = q[key]
        audit.append({'id':rid, 'benchmark':bench, 'ready':not reasons,
                      'candidate_label_change':change, 'factual_label_change':factual_change,
                      'residual_repair_error':residual, 'reasons':reasons,
                      'question_record':q, 'repair_record':a, 'evidence_record':e})
        if not reasons:
            ready.append(out)
    if ready:
        validate_dataset(ready)
    return ready, audit


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    for name in ('questions','repairs','evidence','manifest','out-dir'):
        ap.add_argument('--'+name,required=True)
    args=ap.parse_args()
    manifest=json.loads(Path(args.manifest).read_text(encoding='utf-8'))
    ready,audit=prepare(indexed(args.questions),indexed(args.repairs),indexed(args.evidence),manifest)
    out=Path(args.out_dir); out.mkdir(parents=True,exist_ok=True)
    write_jsonl(out/'ready.jsonl',ready); write_jsonl(out/'audit.jsonl',audit)
    summary={'benchmark':manifest['benchmark'],'n_selected':len(audit),'n_ready':len(ready),
             'n_excluded':len(audit)-len(ready),
             'n_ready_residual_repair_errors':sum(q['residual_repair_error'] is True for q in ready),'ready_groups':dict(Counter(q['correction_status'] for q in ready)),
             'exclusion_reasons_nonexclusive':dict(Counter(reason for q in audit for reason in q['reasons'])),
             'input_sha256':{name:hashlib.sha256(Path(getattr(args,name)).read_bytes()).hexdigest() for name in ('questions','repairs','evidence','manifest')},
             'ready_sha256':hashlib.sha256((out/'ready.jsonl').read_bytes()).hexdigest(),
             'note':'Schema and provenance declarations checked, not geographic truth or leakage. Exclusions are nonexclusive.'}
    (out/'coverage.json').write_text(json.dumps(summary,indent=2)+'\n')
    print(json.dumps(summary,indent=2))
    if not ready:
        raise SystemExit('No evaluation-ready questions; see audit.jsonl. No inference performed.')

if __name__=='__main__':
    main()
