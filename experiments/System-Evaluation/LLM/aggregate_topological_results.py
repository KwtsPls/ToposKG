#!/usr/bin/env python3
"""Aggregate existing ToposKG scored outputs. No inference, no external packages.
F1: macro per-question set F1 or exact match. TCS/STC: reference-relative,
computed on B/C question pairs with at least one verifiable assertion in both.
"""
import argparse
import csv
import io
import json
import sys
import unicodedata
import zipfile
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote

csv.field_size_limit(sys.maxsize)
KEY = ('benchmark', 'provider', 'model', 'id')
SET_TYPES = {'set', 'list', 'entities'}
BOOL_TYPES = {'boolean', 'bool', 'ask'}
NUM_TYPES = {'number', 'numeric', 'count'}


def read_csv(path, filename):
    """Accept a ZIP, an extracted directory, or the individual CSV."""
    if path.is_dir():
        matches = sorted(path.rglob(filename))
        if not matches:
            raise ValueError(f'{path}: no {filename}')
        for p in matches:
            with p.open(encoding='utf-8-sig', newline='') as f:
                yield from csv.DictReader(f)
    elif zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            matches = sorted(n for n in z.namelist() if n.rsplit('/', 1)[-1] == filename)
            if not matches:
                raise ValueError(f'{path}: no {filename}')
            for n in matches:
                with z.open(n) as raw, io.TextIOWrapper(raw, encoding='utf-8-sig', newline='') as f:
                    yield from csv.DictReader(f)
    else:
        with path.open(encoding='utf-8-sig', newline='') as f:
            yield from csv.DictReader(f)


def canon(s):
    s = unquote(str(s)).strip().strip('<>')
    if s.startswith(('http://', 'https://')):
        s = s.rsplit('/', 1)[-1].rsplit('#', 1)[-1]
    return ' '.join(unicodedata.normalize('NFKC', s.replace('_', ' ')).casefold().split())


@lru_cache(maxsize=8192)
def as_set(value):
    try:
        items = json.loads(value)
    except (ValueError, TypeError):
        items = value.split('|')
    if not isinstance(items, list):
        items = [items]
    return frozenset(canon(x) for x in items if str(x).strip())


def norm_label(value, kind):
    if kind in SET_TYPES:
        # Preserve full identifiers for detecting reference-label differences.
        try:
            x = json.loads(value)
            if isinstance(x, list):
                return frozenset(str(t).strip() for t in x)
        except ValueError:
            pass
        return as_set(value)
    if kind in BOOL_TYPES:
        return {'yes': True, 'true': True, '1': True, 'no': False, 'false': False, '0': False}.get(canon(value), canon(value))
    if kind in NUM_TYPES:
        try:
            return float(value.replace(',', ''))
        except ValueError:
            pass
    return canon(value)


def f1(r, gold):
    # Reuse exact-match judgments (including aliases used in original scoring).
    exact = r[gold.replace('_gold', '_label_correct')]
    if r['response_status'] != 'ok' or exact == '':
        return None
    if r['answer_type'] not in SET_TYPES or float(exact) == 1:
        return float(exact)
    p, g = as_set(r['answer']), as_set(r[gold])
    return 2 * len(p & g) / (len(p) + len(g)) if p or g else 1.0


def pct(a, b):
    return round(100 * a / b, 6) if b else None


def diff(a, b):
    return round(b - a, 6) if a is not None and b is not None else None


def write_csv(path, rows):
    if not rows:
        return
    with path.open('w', encoding='utf-8', newline='') as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def question_key(r):
    return r['benchmark'], r['id']


def aggregate_f1(trials, allowed):
    settings = ('B', 'C') if all('A' not in p for p in trials.values()) else ('A', 'B', 'C')
    eligible = [p for q, p in trials.items() if q in allowed]
    common = []
    for p in eligible:
        if not all(s in p and p[s]['response_status'] == 'ok' for s in settings):
            continue
        if not all(f1(p[s], g) is not None for s in settings for g in ('original_gold', 'corrected_gold')):
            continue
        common.append(p)
    out = {'f1_eligible_questions': len(eligible), 'f1_common_questions': len(common)}
    for g in ('original_gold', 'corrected_gold'):
        prefix = 'f1_' + g.split('_')[0]
        for s in ('A', 'B', 'C'):
            out[f'{prefix}_{s}'] = pct(sum(f1(p[s], g) for p in common), len(common)) if s in settings else None
    for s in ('A', 'B', 'C'):
        out['completed_' + s] = sum(s in p and p[s]['response_status'] == 'ok' for p in eligible) if s in settings else None
    return out


def aggregate_consistency(pairs, population):
    # Same questions in both conditions; unknown-only answers do not receive 100%.
    def verified(r, s):
        return int(r['supported_' + s]) + int(r['contradicted_' + s])
    common = [r for r in pairs if verified(r, 'B') and verified(r, 'C')]
    out = {'spatial_population_questions': population, 'spatial_evaluated_pairs': len(pairs), 'spatial_common_verifiable_pairs': len(common)}
    for s in ('B', 'C'):
        sup = sum(int(r['supported_' + s]) for r in common)
        bad = sum(int(r['contradicted_' + s]) for r in common)
        unknown = sum(int(r['unknown_' + s]) for r in pairs)
        all_verified = sum(verified(r, s) for r in pairs)
        out.update({
            'tcs_' + s: pct(sup, sup + bad),
            'stc_' + s: pct(sum(int(r['contradicted_' + s]) == 0 for r in common), len(common)),
            'supported_' + s: sup, 'contradicted_' + s: bad,
            'verifiable_questions_' + s: sum(verified(r, s) > 0 for r in pairs),
            'verification_coverage_' + s: pct(all_verified, all_verified + unknown),
            'question_verification_coverage_' + s: pct(sum(verified(r, s) > 0 for r in pairs), population),
            'unknown_' + s: unknown,
            'omitted_' + s: sum(int(r['omitted_' + s]) for r in pairs),
            'tcs_all_evaluated_' + s: pct(sum(int(r['supported_' + s]) for r in pairs), all_verified),
        })
    out['delta_tcs_pp'] = diff(out['tcs_B'], out['tcs_C'])
    out['delta_stc_pp'] = diff(out['stc_B'], out['stc_C'])
    out['common_question_coverage'] = pct(len(common), population)
    return out


def markdown(path, rows):
    cols = [('benchmark', 'Dataset'), ('model', 'Model'), ('f1_common_questions', 'N F1'),
            ('f1_original_A', 'F1 A'), ('f1_original_B', 'F1 B'), ('f1_original_C', 'F1 C'),
            ('spatial_common_verifiable_pairs', 'N spatial'), ('tcs_B', 'TCS B'), ('tcs_C', 'TCS C'),
            ('delta_tcs_pp', 'ΔTCS (pp)'), ('stc_B', 'STC B'), ('stc_C', 'STC C')]
    def cell(x):
        if x is None: return '—'
        if isinstance(x, float): return f'{x:.2f}'
        return str(x).replace('|', '\\|')
    with path.open('w', encoding='utf-8') as f:
        f.write('| ' + ' | '.join(v for _, v in cols) + ' |\n')
        f.write('| ' + ' | '.join(['---', '---'] + ['---:'] * (len(cols)-2)) + ' |\n')
        for r in rows:
            f.write('| ' + ' | '.join(cell(r[k]) for k, _ in cols) + ' |\n')
        f.write('\nAll scores are percentages. F1 uses original benchmark labels; corrected-label F1 is in the CSV. N F1 and N spatial are distinct populations.\n')


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--scored', type=Path, required=True)
    ap.add_argument('--scored-consistency', '--consistency', dest='consistency', type=Path, required=True)
    ap.add_argument('--out-dir', type=Path, required=True)
    args = ap.parse_args()
    trials = defaultdict(lambda: defaultdict(dict))
    known = set()
    known_sources = defaultdict(set)
    for r in read_csv(args.scored, 'per_question.csv'):
        if r['setting'] not in ('A', 'B', 'C'): continue
        b, p, m, q = (r[k] for k in KEY)
        if r['setting'] in trials[b,p,m][q]:
            raise ValueError(f'Duplicate scored row: {b,p,m,q,r["setting"]}')
        trials[b,p,m][q][r['setting']] = r
        if r['reference_source'] and r['reference_gold'] != '' and r['original_gold'] != '':
            if norm_label(r['original_gold'], r['answer_type']) != norm_label(r['reference_gold'], r['answer_type']):
                known.add((b,q)); known_sources[b,q].add('complete_reference_disagreement')
    pairs = defaultdict(list)
    seen = set()
    for r in read_csv(args.consistency, 'per_pair.csv'):
        b,p,m,q = (r[k] for k in KEY)
        k = (b,p,m,q)
        if k in seen:
            raise ValueError(f'Duplicate consistency pair: {k}')
        seen.add(k)
        t = trials.get((b,p,m), {}).get(q, {})
        if not all(s in t and t[s]['response_status'] == 'ok' for s in ('B','C')):
            raise ValueError(f'Consistency archive does not match successful scored B/C trials: {k}')
        pairs[b,p,m].append(r)
        if int(r['original_error_units']) > 0:
            known.add((b,q)); known_sources[b,q].add('atomic_original_error')
    # For checkbox questions, a known positive option absent from the original
    # labels also constitutes an inconsistency. Optional atomic detail file.
    try:
        detail = list(read_csv(args.consistency, 'claim_details.csv')) if args.consistency.is_dir() or zipfile.is_zipfile(args.consistency) else []
    except ValueError:
        detail = []
    for r in detail:
        if r['unit_type'] != 'option_claim' or not {r['status_B'], r['status_C']} & {'supported','omitted'}:
            continue
        b,p,m,q = (r[k] for k in KEY)
        t = trials.get((b,p,m),{}).get(q,{}).get('B')
        if t and t['answer_type'] in SET_TYPES and t['original_gold'] != '' and r['unit'] not in as_set(t['original_gold']):
            known.add((b,q)); known_sources[b,q].add('known_positive_option_missing')
    main_rows, known_rows, conditional_rows, combined_rows, breakdown = [], [], [], [], []
    for (b,p,m), t in sorted(trials.items()):
        all_ids = set(t)
        bad_ids = {q for q in t if (b,q) in known}
        rr = pairs[b,p,m]
        direct = [r for r in rr if r['unit_type'] != 'conditional_superlative']
        cond = [r for r in rr if r['unit_type'] == 'conditional_superlative']
        def row(scope, ids, selected):
            return dict(benchmark=b, provider=p, model=m, scope=scope,
                        **aggregate_f1(t, ids),
                        **aggregate_consistency([r for r in selected if r['id'] in ids], len(ids)))
        main_rows.append(row('all_questions_direct_spatial', all_ids, direct))
        known_rows.append(row('known_inconsistent_direct_spatial', bad_ids, direct))
        combined_rows.append(row('all_including_conditional', all_ids, rr))
        if cond:
            cond_ids = {r['id'] for r in cond}
            conditional_rows.append(row('conditional_superlative', cond_ids, cond))
            conditional_rows.append(row('conditional_superlative_known_inconsistent', cond_ids & bad_ids, cond))
        for unit in sorted({r['unit_type'] for r in rr}):
            sub = [r for r in rr if r['unit_type'] == unit]
            breakdown.append(row(unit, {r['id'] for r in sub}, sub))
    args.out_dir.mkdir(parents=True, exist_ok=True)
    for name, rows in [('combined_results',main_rows), ('known_inconsistencies',known_rows), ('conditional_superlatives',conditional_rows), ('including_conditional',combined_rows), ('by_spatial_unit',breakdown)]:
        write_csv(args.out_dir/(name+'.csv'), rows)
        if rows: markdown(args.out_dir/(name+'.md'), rows)
    write_csv(args.out_dir/'known_inconsistent_ids.csv', [dict(benchmark=b,id=q,source=';'.join(sorted(known_sources[b,q]))) for b,q in sorted(known)])
    report = {'model_dataset_groups':len(trials), 'input_spatial_pairs':len(seen),
              'known_inconsistent_question_counts':dict(Counter(b for b,q in known)),
              'notes':[
                  'All scores in percent; deltas in percentage points. No API calls.',
                  'F1 macro per question: set F1, exact match otherwise; common successful A/B/C IDs (B/C for SpaRAGraph), both labels available. Exact-match flags retain prior aliases; partial set overlap uses archive strings and suite normalization without any unavailable custom alias dictionary.',
                  'Primary TCS micro-averages supported/(supported+contradicted) over pairs with at least one verifiable claim in BOTH conditions; STC counts such questions with zero known contradictions. Unknown claims do not establish truth.',
                  'Claim coverage uses all evaluated pairs, not only the common-verifiable subset. Omissions are not contradictions. F1 and consistency denominators differ and are recorded.',
                  'Primary table excludes conditional superlatives from spatial metrics, not F1. Separate conditional and inclusive tables are supplied.',
                  'Known inconsistent subset uses complete reference disagreements, original-error units, and detected missing supported checkbox options. It is a conservative archive-derived subset, not the full original audit population.',
                  'Reference-result membership and option/Boolean checks retain assumptions of the input scorer; ToposKG agreement is not independent geographic truth.',
                  'SpaRAGraph has no A runs. GeoQuestions1089 B had no retrieved evidence in the supplied scored data.' ]}
    (args.out_dir/'aggregation_notes.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
    print(json.dumps(report,indent=2))
    print(f'Wrote tables to {args.out_dir}')


if __name__ == '__main__':
    main()
