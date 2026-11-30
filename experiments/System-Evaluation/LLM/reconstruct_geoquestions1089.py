#!/usr/bin/env python3
"""Reconstruct a paired GeoQuestions1089 subset from saved evaluator outputs.
Standard library only. No KG queries or API calls. Results are candidate gold.
"""
import argparse
import csv
import sys
import io
import json
import logging
import re
from collections import Counter
from pathlib import Path

csv.field_size_limit(sys.maxsize)


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def write_json(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def index(items, name):
    result = {}
    for qid, item in items:
        qid = str(qid).strip()
        if not qid or qid in result:
            raise ValueError(f'{name}: empty or duplicate ID {qid!r}')
        result[qid] = item
    return result


def load_questions(path):
    data = read_json(path)
    if isinstance(data, dict) and isinstance(data.get('questions'), list):
        data = data['questions']
    if isinstance(data, list):
        # Same fallback indexing as evaluate_geoquestions1089.py (zero-based).
        return index(((q.get('id', q.get('ID', i)), q) for i, q in enumerate(data)), str(path))
    if isinstance(data, dict):
        return index(data.items(), str(path))
    raise ValueError('Expected questions keyed by ID or a list of question objects')


def load_table(path):
    if path.suffix.lower() == '.jsonl':
        rows = [json.loads(line) for line in path.read_text(encoding='utf-8-sig').splitlines() if line.strip()]
    elif path.suffix.lower() == '.json':
        data = read_json(path)
        if isinstance(data, dict) and isinstance(data.get('questions'), list):
            data = data['questions']
        if isinstance(data, dict):
            return index(data.items(), str(path))
        rows = data
    else:
        with path.open(encoding='utf-8-sig', newline='') as f:
            rows = list(csv.DictReader(f))
    return index(((r.get('id', r.get('ID', '')), r) for r in rows), str(path))


def lookup_gold(data, qid):
    if isinstance(data, dict):
        if qid in data:
            return data[qid]
        for key in ('answers', 'Answers', 'results', 'Results'):
            if key in data:
                try:
                    return lookup_gold(data[key], qid)
                except KeyError:
                    pass
    elif isinstance(data, list):
        for row in data:
            if str(row.get('id', row.get('ID', row.get('QuestionID', '')))) == qid:
                return row
    raise KeyError(f'No original gold for {qid}')


def gold_payload(gold):
    if isinstance(gold, dict) and 'boolean' not in gold and 'bindings' not in gold and not isinstance(gold.get('results'), dict):
        for key in ('Answer', 'answer', 'Answers', 'answers', 'Result', 'result', 'Results'):
            if key in gold:
                return gold_payload(gold[key])
    if isinstance(gold, str) and gold.strip().startswith(('{', '[')):
        try:
            return gold_payload(json.loads(gold))
        except json.JSONDecodeError:
            pass
    return gold


def query_type(query):
    # Strip leading SPARQL declarations (including multiple on the same line).
    query = re.sub(r'(?im)(?:^|\s)(?:PREFIX\s+[^\s:]*:\s*<[^>]+>|BASE\s*<[^>]+>)', ' ', query)
    query = re.sub(r'(?m)^\s*#.*$', '', query)
    m = re.search(r'\b(ASK|SELECT|CONSTRUCT|DESCRIBE)\b', query, re.I)
    return m.group(1).upper() if m else ''


def validate_actual(actual, kind):
    if not isinstance(actual, dict):
        raise ValueError('Result must be a SPARQL JSON object')
    if kind == 'ASK':
        if type(actual.get('boolean')) is not bool or 'results' in actual:
            raise ValueError('Invalid ASK result (expected JSON boolean)')
        return 1
    if kind != 'SELECT' or 'boolean' in actual:
        raise ValueError(f'Unsupported or mismatched query type {kind}')
    vars_ = actual.get('head', {}).get('vars')
    rows = actual.get('results', {}).get('bindings')
    if not isinstance(vars_, list) or not vars_ or not all(isinstance(v, str) and v for v in vars_) or len(set(vars_)) != len(vars_):
        raise ValueError('Invalid SELECT head.vars')
    if not isinstance(rows, list):
        raise ValueError('Missing SELECT results.bindings')
    for row in rows:
        if not isinstance(row, dict) or set(row) - set(vars_):
            raise ValueError('Invalid SELECT row variables')
        for term in row.values():
            if not isinstance(term, dict) or term.get('type') not in ('uri', 'iri', 'literal', 'typed-literal', 'bnode') or not isinstance(term.get('value'), str):
                raise ValueError('Invalid RDF term in SELECT result')
    return len(rows)


def as_native_answer(actual, original, kind):
    """Keep legacy TSV answer format when original uses it; also save lossless JSON."""
    original = gold_payload(original)
    if not isinstance(original, str):
        return actual
    if kind == 'ASK':
        val = str(actual['boolean']).lower()
        if original.strip().lower() in ('true', 'false', '0', '1'):
            return val
        rows = list(csv.reader(io.StringIO(original), delimiter='\t'))
        if not rows or len(rows[0]) != 1:
            raise ValueError('Invalid original ASK TSV header')
        header = rows[0]
        values = [[val]]
    else:
        rows = list(csv.reader(io.StringIO(original), delimiter='\t'))
        if not rows or not rows[0]:
            raise ValueError('Missing original SELECT TSV header')
        header = rows[0]
        vars_ = actual['head']['vars']
        if len(header) != len(vars_):
            raise ValueError('Original and repaired result column counts differ')
        # When all column names match, align by name; otherwise use original
        # evaluator's positional convention (GoST may rename variables).
        if set(header) == set(vars_):
            vars_ = header
        values = [[row[v]['value'] if v in row else '' for v in vars_]
                  for row in actual['results']['bindings']]
    buf = io.StringIO(newline='')
    writer = csv.writer(buf, delimiter='\t', lineterminator='\r\n')
    writer.writerow(header)
    writer.writerows(values)
    return buf.getvalue()


def status_name(value):
    value = str(value).strip().upper()
    return {'CONSISTENT': 'MATCH', 'CHANGED': 'INCONSISTENT', 'UNCHANGED': 'MATCH'}.get(value, value)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--questions', type=Path, required=True, help='Original GeoQuestions1089.json (full or subset)')
    ap.add_argument('--answers', type=Path, required=True, help='Original GeoQuestions1089_answers.json')
    ap.add_argument('--results-dir', type=Path, required=True, help='Directory containing evaluation.csv and actual_ID.json')
    ap.add_argument('--evaluation', type=Path, help='Override evaluation.csv with CSV or results.jsonl')
    ap.add_argument('--subset', type=Path, help='Optional exact selected IDs (CSV/JSON/JSONL); otherwise use all evaluation IDs')
    ap.add_argument('--out-dir', type=Path, required=True, help='New or empty output directory')
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(levelname)s | %(message)s')
    questions = load_questions(args.questions)
    original_gold = read_json(args.answers)
    evaluations = load_table(args.evaluation or args.results_dir / 'evaluation.csv')
    selected = load_table(args.subset) if args.subset else evaluations
    if not selected:
        ap.error('Selected subset is empty')
    if args.out_dir.exists() and (not args.out_dir.is_dir() or any(args.out_dir.iterdir())):
        ap.error('--out-dir must be new or empty (no input files are overwritten)')
    oq, oa, rq, ra, raw, rewritten = {}, {}, {}, {}, {}, {}
    audit = []
    for i, (qid, subset_row) in enumerate(selected.items(), 1):
        row = evaluations.get(qid, {})
        status = status_name(row.get('status', 'MISSING_EVALUATION'))
        record = {'id': qid, 'status': status, 'included': False, 'actual_rows': '',
                  'reason': '', 'question': '', 'adjudication_status': 'pending'}
        try:
            if not re.fullmatch(r'[A-Za-z0-9_.-]+', qid) or qid in ('.', '..'):
                raise ValueError('Unsafe question ID for actual result filename')
            q = questions[qid]
            text = q.get('Question', q.get('question', ''))
            query = q.get('Query', q.get('query', ''))
            record['question'] = text
            if not text or not query:
                raise ValueError('Missing question or SPARQL query')
            # Guard against shifted IDs and stale results, not just matching filenames.
            for source in (subset_row, row):
                other = source.get('question', source.get('Question', ''))
                if other and other.strip() != text.strip():
                    raise ValueError('Question text does not match the selected ID')
                other_query = source.get('original_query', source.get('query', source.get('Query', '')))
                if other_query and other_query.strip() != query.strip():
                    raise ValueError('Original query does not match the selected ID')
            if status not in ('MATCH', 'INCONSISTENT'):
                raise ValueError('Evaluation did not complete successfully')
            gold = lookup_gold(original_gold, qid)
            kind = query_type(query)
            reported = str(row.get('query_type', '')).upper()
            if reported and reported != kind:
                raise ValueError('Query type disagrees with evaluation')
            actual = read_json(args.results_dir / f'actual_{qid}.json')
            nrows = validate_actual(actual, kind)
            native = as_native_answer(actual, gold, kind)
            # Preserve original question objects; store the executed GoST query separately.
            oq[qid] = q
            oa[qid] = gold_payload(gold)
            rq[qid] = q
            ra[qid] = native
            raw[qid] = actual
            if row.get('rewritten_query'):
                rewritten[qid] = row['rewritten_query']
            record.update(included=True, actual_rows=nrows)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            record['reason'] = str(exc)
        audit.append(record)
        logging.info('[%d/%d] ID=%s %s %s', i, len(selected), qid, status,
                     'INCLUDED' if record['included'] else 'EXCLUDED: ' + record['reason'])
    out = args.out_dir
    for folder, qs, ans in [('original', oq, oa), ('repaired', rq, ra)]:
        dest = out / folder
        dest.mkdir(parents=True, exist_ok=True)
        write_json(dest / 'GeoQuestions1089.json', qs)
        write_json(dest / 'GeoQuestions1089_answers.json', ans)
    write_json(out / 'repaired' / 'answers_sparql_json.json', raw)
    write_json(out / 'repaired' / 'executed_queries.json', rewritten)
    with (out / 'audit.csv').open('w', encoding='utf-8', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=list(audit[0]))
        writer.writeheader()
        writer.writerows(audit)
    with (out / 'answer_pairs.jsonl').open('w', encoding='utf-8') as f:
        for rec in audit:
            if rec['included']:
                qid = rec['id']
                pair = {'id': qid, 'question': rec['question'], 'evaluation_status': rec['status'],
                        'original_query': oq[qid].get('Query', oq[qid].get('query')),
                        'rewritten_query': rewritten.get(qid), 'original_gold_raw': oa[qid],
                        'corrected_gold_raw': raw[qid], 'adjudication_status': 'pending',
                        'adjudicated_gold': None}
                f.write(json.dumps(pair, ensure_ascii=False) + '\n')
    summary = {'selected': len(selected), 'included': len(rq), 'excluded': len(selected)-len(rq),
               'included_by_status': dict(Counter(r['status'] for r in audit if r['included'])),
               'excluded_by_status': dict(Counter(r['status'] for r in audit if not r['included'])),
               'note': 'Statuses are inherited from earlier evaluation, not independently reverified. Corrected answers are recomputed KG outputs, not independent geographic truth.'}
    write_json(out / 'summary.json', summary)
    print(json.dumps(summary, indent=2))
    if len(rq) != len(selected):
        raise SystemExit(2)  # Outputs are usable, but incomplete; check audit.csv.


if __name__ == '__main__':
    main()
