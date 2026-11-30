#!/usr/bin/env python3
"""Evaluate fixed GeoQA and Hamzei SPARQL on the repaired GraphDB KG only.
The official gold answers are a reference baseline, not old engine predictions.
Python 3.9+, standard library only. The existing topological audit determines
question IDs, inconsistency labels and corrected gold answers. No LLM calls.
"""
import argparse
import collections
import csv
import decimal
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import hashlib
import io
import time
import signal
import math
from urllib import request, parse, error

# Audit CSV fields may contain very large serialized answer sets.
limit = sys.maxsize
while True:
    try:
        csv.field_size_limit(limit)
        break
    except OverflowError:
        limit //= 10

PREFIXES = '''PREFIX geo: <http://www.opengis.net/ont/geosparql#>
PREFIX geof: <http://www.opengis.net/def/function/geosparql/>
PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>
PREFIX yago: <http://yago-knowledge.org/resource/>
PREFIX y2geor: <http://kr.di.uoa.gr/yago2geo/resource/>
PREFIX y2geoo: <http://kr.di.uoa.gr/yago2geo/ontology/>
PREFIX strdf: <http://strdf.di.uoa.gr/ontology#>
PREFIX uom: <http://www.opengis.net/def/uom/OGC/1.0/>
PREFIX owl: <http://www.w3.org/2002/07/owl#>
'''
XSD = 'http://www.w3.org/2001/XMLSchema#'
BOOLEAN = XSD + 'boolean'
NUMERIC = {XSD + x for x in ('integer','int','long','short','byte','nonNegativeInteger','nonPositiveInteger','positiveInteger','negativeInteger','unsignedInt','unsignedLong','unsignedShort','unsignedByte','decimal','float','double')}

def load_questions(path):
    with open(path, encoding='utf-8-sig') as f: data=json.load(f)
    if isinstance(data,dict):
        if 'questions' in data and isinstance(data['questions'],list): data=data['questions']
        else:
            return [(str(i),v) for i,v in data.items() if isinstance(v,dict) and ('Query' in v or 'query' in v)]
    if isinstance(data,list):
        return [(str(item.get('id',item.get('ID',i))),item) for i,item in enumerate(data) if isinstance(item,dict)]
    raise ValueError('Questions must be a JSON object keyed by question ID or a list of question objects')

def load_answers(path):
    with open(path,encoding='utf-8-sig') as f: return json.load(f)

def lookup_gold(data, qid):
    if isinstance(data,dict):
        if qid in data: return data[qid]
        for k in ('answers','Answers','results','Results'):
            if k in data: return lookup_gold(data[k], qid)
    if isinstance(data,list):
        for row in data:
            if isinstance(row,dict) and str(row.get('id',row.get('ID',row.get('QuestionID',''))))==qid:
                return row
    raise KeyError(f'No gold answer for ID {qid}')

def get_qtype(query):
    without_prefix = re.sub(r'(?i)\b(?:PREFIX\s+[\w-]*:\s*|BASE\s*)<[^>]*>', '', query)
    m=re.search(r'\b(ASK|SELECT|CONSTRUCT|DESCRIBE)\b',without_prefix,re.I)
    return m.group(1).upper() if m else 'UNKNOWN'

def add_prefixes(query):
    existing=set(re.findall(r'(?i)\bPREFIX\s+([\w-]+):',query))
    wanted=[]
    for line in PREFIXES.splitlines():
        prefix=re.search(r'PREFIX\s+([\w-]+):',line).group(1)
        if prefix not in existing: wanted.append(line)
    return '\n'.join(wanted)+'\n'+query

def gost_rewrite(java, cp, classname, query, timeout, supply_prefixes=True):
    command=[java,'-cp',cp,classname,query]
    proc=subprocess.run(command,capture_output=True,text=True,timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f'GoST exited {proc.returncode}: {proc.stderr.strip()[:1500]} {proc.stdout.strip()[:400]}')
    result=proc.stdout.strip()
    if not result: raise RuntimeError('GoST returned empty stdout')
    # Keep the query section if diagnostics were printed before it.
    match=re.search(r'(?im)^\s*(?:PREFIX\b|BASE\b|SELECT\b|ASK\b|CONSTRUCT\b|DESCRIBE\b)',result)
    if not match: raise RuntimeError('GoST stdout does not contain an identifiable SPARQL query: '+result[:500])
    result=result[match.start():].strip()
    if get_qtype(result)=='UNKNOWN': raise RuntimeError('GoST output contains no recognizable query form')
    return add_prefixes(result) if supply_prefixes else result

class QueryTimeout(Exception):
    """The endpoint execution exceeded its wall-clock budget."""


def endpoint_query(endpoint, sparql, timeout, method, headers, retries):
    # Linux/POSIX main thread: a single deadline covers HTTP, response reading,
    # JSON parsing, retries and retry delays. Socket timeouts alone do not.
    timeout = min(timeout, 600.0)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('Endpoint timeout must be positive and finite')
    def on_timeout(signum, frame):
        raise QueryTimeout(f'Query exceeded {timeout:g} seconds')
    previous = signal.signal(signal.SIGALRM, on_timeout)
    try:
        signal.setitimer(signal.ITIMER_REAL, timeout)
        return _endpoint_query(endpoint, sparql, timeout, method, headers, retries)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _endpoint_query(endpoint, sparql, timeout, method, headers, retries):
    payload=parse.urlencode({'query':sparql}).encode('utf-8')
    base_headers={'Accept':'application/sparql-results+json, application/json;q=0.9'}
    base_headers.update(headers)
    for attempt in range(retries+1):
        try:
            if method=='GET':
                url=endpoint+('&' if '?' in endpoint else '?')+payload.decode()
                req=request.Request(url,headers=base_headers)
            else:
                req=request.Request(endpoint,data=payload,headers={**base_headers,'Content-Type':'application/x-www-form-urlencoded; charset=utf-8'},method='POST')
            with request.urlopen(req,timeout=timeout) as rsp:
                raw=rsp.read()
                try: return json.loads(raw)
                except json.JSONDecodeError as exc: raise ValueError('Endpoint response is not SPARQL JSON: '+raw[:350].decode('utf-8','replace')) from exc
        except (error.HTTPError,error.URLError,TimeoutError) as exc:
            if isinstance(exc, TimeoutError) or isinstance(getattr(exc, 'reason', None), TimeoutError):
                raise QueryTimeout(f'Endpoint timed out (limit {timeout:g} seconds)') from exc
            if attempt==retries: raise RuntimeError(str(exc)) from exc
            time.sleep(min(2**attempt,10))

# Answer sets: compare complete rows, ignoring variable names and duplicates.
# Official TSV gold lacks RDF datatypes. Use lexical normalization for ALL
# endpoints and references on those questions; otherwise retain RDF types.
def lexical(value):
    value = str(value).strip()
    if not value:
        return ('unbound',)
    if value.startswith('<') and value.endswith('>'):
        value = value[1:-1]
    if re.fullmatch(r'https?://\S+', value):
        return ('uri', value)
    if value.lower() in ('true', 'false'):
        return ('boolean', value.lower())
    try:
        n = decimal.Decimal(value)
        if n.is_finite():
            return ('numeric', n)  # Decimal equality, no context rounding
    except decimal.InvalidOperation:
        pass
    return ('literal', value)


def boolean_row(value):
    if isinstance(value, bool):
        return (('boolean', str(value).lower()),)
    value = str(value).strip().lower()
    if value not in ('true', 'false', '1', '0'):
        raise ValueError('Invalid boolean: ' + value)
    return (('boolean', 'true' if value in ('true', '1') else 'false'),)


def term(obj, text_mode):
    if not isinstance(obj, dict) or 'type' not in obj or 'value' not in obj:
        raise ValueError('Invalid RDF binding')
    typ, val = obj['type'], str(obj['value'])
    if typ in ('uri', 'iri'):
        return ('uri', val)
    if typ == 'bnode':
        raise ValueError('Blank-node identities cannot be compared across KGs')
    if typ not in ('literal', 'typed-literal'):
        raise ValueError('Unsupported RDF term type: ' + typ)
    dt = obj.get('datatype', '')
    lang = (obj.get('xml:lang') or obj.get('lang') or '').lower()
    if dt == BOOLEAN:
        return boolean_row(val)[0]
    if dt in NUMERIC:
        n = decimal.Decimal(val)
        if n.is_finite():
            return ('numeric', n)
    if text_mode:
        return lexical(val)
    if lang:
        return ('lang', lang, val)
    if dt in ('', XSD + 'string'):
        return ('literal', val)
    return ('typed', dt, val)


def result_set(raw, text_mode=False, qtype=None):
    if not isinstance(raw, dict):
        raise ValueError('Expected SPARQL JSON object')
    if 'boolean' in raw:
        if qtype == 'SELECT' or not isinstance(raw['boolean'], bool):
            raise ValueError('Unexpected or malformed ASK response')
        return {boolean_row(raw['boolean'])}
    if qtype == 'ASK':
        raise ValueError('Expected ASK response')
    variables = raw.get('head', {}).get('vars')
    bindings = raw.get('results', {}).get('bindings')
    if not isinstance(variables, list) or not isinstance(bindings, list):
        raise ValueError('Missing SPARQL head.vars or results.bindings')
    if not all(isinstance(v, str) for v in variables) or len(set(variables)) != len(variables):
        raise ValueError('Invalid projected variables')
    rows = set()
    for row in bindings:
        if not isinstance(row, dict) or set(row) - set(variables):
            raise ValueError('Invalid SPARQL binding row')
        rows.add(tuple(term(row[v], text_mode) if v in row else ('unbound',)
                       for v in variables))
    return rows


def unwrap_gold(raw):
    if isinstance(raw, dict) and 'boolean' not in raw and not (
            isinstance(raw.get('results'), dict) and 'bindings' in raw['results']):
        for key in ('Answer', 'answer', 'Answers', 'answers', 'Result', 'result', 'Results'):
            if key in raw:
                return unwrap_gold(raw[key])
    if isinstance(raw, str) and raw.strip().startswith(('{', '[')):
        try:
            return unwrap_gold(json.loads(raw))
        except json.JSONDecodeError:
            pass
    return raw


def gold_set(raw, qtype):
    raw = unwrap_gold(raw)
    if isinstance(raw, str):
        if qtype == 'ASK' and raw.strip().lower() in ('true', 'false', '1', '0'):
            return {boolean_row(raw)}, True
        rows = list(csv.reader(io.StringIO(raw), delimiter='\t', quotechar='"'))
        if not rows or not rows[0] or any(not v.strip() for v in rows[0]):
            raise ValueError('Invalid TSV gold header')
        if qtype == 'ASK':
            if len(rows) != 2 or len(rows[1]) != 1:
                raise ValueError('Invalid ASK gold table')
            return {boolean_row(rows[1][0])}, True
        width = len(rows[0])
        if any(len(row) != width for row in rows[1:]):
            raise ValueError('Ragged TSV gold table')
        return {tuple(lexical(v) for v in row) for row in rows[1:]}, True
    if qtype == 'ASK' and isinstance(raw, (bool, int)) and raw in (0, 1):
        return {boolean_row(raw)}, False
    if isinstance(raw, dict) and ('boolean' in raw or 'results' in raw):
        if 'head' in raw or 'boolean' in raw:
            return result_set(raw, qtype=qtype), False
        raw = raw['results']['bindings']
    if isinstance(raw, dict) and 'bindings' in raw:
        raw = raw['bindings']
    if isinstance(raw, list) and qtype == 'SELECT':
        if not raw:
            return set(), False
        if not all(isinstance(row, dict) for row in raw):
            raise ValueError('Invalid gold bindings list')
        # Without head.vars, only single-column bindings are unambiguous.
        variables = list(dict.fromkeys(k for row in raw for k in row))
        if len(variables) != 1:
            raise ValueError('Gold bindings without head.vars have ambiguous column order')
        return result_set({'head': {'vars': variables}, 'results': {'bindings': raw}}), False
    raise ValueError('Unsupported gold representation')


def scores(pred, ref):
    if ref is None:
        return None
    if pred is None:  # failed/missing query: zero end-to-end credit
        return dict(precision=0.0, recall=0.0, f1=0.0, exact=0,
                    tp=0, fp=0, fn=len(ref), executed=False)
    tp, fp, fn = len(pred & ref), len(pred - ref), len(ref - pred)
    precision = tp / (tp + fp) if tp + fp else float(not ref)
    recall = tp / (tp + fn) if tp + fn else float(not pred)
    f1 = 2 * tp / (2 * tp + fp + fn) if tp + fp + fn else 1.0
    return dict(precision=precision, recall=recall, f1=f1, exact=int(pred == ref),
                tp=tp, fp=fp, fn=fn, executed=True)


def serial(rows):
    return None if rows is None else sorted(rows, key=repr)


def changes(before, after, gold, corrected):
    if any(x is None for x in (before, after, corrected)):
        return None, None
    added, deleted = after - before, before - after
    parts = {'correct_added': added & corrected,
             'incorrect_removed': deleted - corrected,
             'correct_removed': deleted & corrected,
             'incorrect_added': added - corrected}
    if gold is not None:
        parts['newly_required_recovered'] = added & (corrected - gold)
        parts['obsolete_gold_removed'] = deleted & (gold - corrected)
        parts['newly_required_lost'] = deleted & (corrected - gold)
        parts['obsolete_gold_added'] = added & (gold - corrected)
    counts = {k: len(v) for k, v in parts.items()}
    counts['added_total'] = len(added)
    counts['deleted_total'] = len(deleted)
    counts['net_error_reduction'] = (counts['correct_added'] + counts['incorrect_removed']
                                     - counts['correct_removed'] - counts['incorrect_added'])
    counts['net_correct_answers'] = counts['correct_added'] - counts['correct_removed']
    counts['prediction_changed'] = int(before != after)
    counts['wrong_to_exact'] = int(before != corrected and after == corrected)
    counts['exact_to_wrong'] = int(before == corrected and after != corrected)
    counts['f1_improved'] = int(scores(after, corrected)['f1'] > scores(before, corrected)['f1'])
    counts['f1_regressed'] = int(scores(after, corrected)['f1'] < scores(before, corrected)['f1'])
    return counts, {k: serial(v) for k, v in parts.items()}


def load_json(path):
    with open(path, encoding='utf-8-sig') as f:
        return json.load(f)


def load_engine(path):
    data = load_json(path)
    if not isinstance(data, dict):
        raise ValueError(f'{path}: expected JSON mapping of question IDs to SPARQL strings')
    return {str(k): v for k, v in data.items()}


def json_write(path, value):
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
    os.replace(tmp, path)


def audit_questions(args):
    with (Path(args.audit_dir) / 'evaluation.csv').open(encoding='utf-8-sig', newline='') as f:
        audit = {}
        for row in csv.DictReader(f):
            qid = str(row['id'])
            if qid in audit:
                raise ValueError('Duplicate audit ID: ' + qid)
            audit[qid] = row
    if args.questions:
        items = load_questions(args.questions)
        selected = {str(qid): item for qid, item in items}
        missing = set(selected) - set(audit)
        if missing:
            logging.warning('%d question IDs absent from topological audit; excluded', len(missing))
        selected = {qid: item for qid, item in selected.items() if qid in audit}
    else:
        selected = {qid: {} for qid in audit}
    if not selected:
        raise ValueError('No selected questions')
    return [(qid, item, audit.get(qid, {})) for qid, item in selected.items()]


def references(qid, item, audit, official, audit_dir):
    query = item.get('Query', item.get('query', '')) or audit.get('original_query', '')
    qtype = get_qtype(query) if query else audit.get('query_type', '')
    g = r = None
    text_mode = False
    errors = []
    try:
        if qtype not in ('ASK', 'SELECT'):
            raise ValueError('Unknown gold query form: ' + qtype)
        g, text_mode = gold_set(lookup_gold(official, qid), qtype)
    except Exception as exc:
        errors.append('official: ' + str(exc))
    status = audit.get('status', 'UNAUDITED').upper()
    # Trust only successfully audited reference queries, never fabricate gold.
    if status in ('MATCH', 'INCONSISTENT'):
        try:
            if g is None:
                raise ValueError('Official answer unavailable; common normalization unknown')
            raw = load_json(Path(audit_dir) / f'actual_{qid}.json')
            r = result_set(raw, text_mode, qtype)
        except Exception as exc:
            errors.append('corrected: ' + str(exc))
    if g is not None and r is not None and (g != r) != (status == 'INCONSISTENT'):
        errors.append('Audit label disagrees with normalized reference comparison')
    return g, r, text_mode, status, '; '.join(errors)


def prepare_query(args, engine, query):
    if not isinstance(query, str) or not query.strip():
        return None, 'MISSING_QUERY', 'No generated SPARQL for question'
    qtype = get_qtype(query)
    if qtype not in ('ASK', 'SELECT'):
        return None, 'UNSUPPORTED_QUERY', 'Only SELECT and ASK supported'
    try:
        supplied = add_prefixes(query) if engine == 'GeoQA' else query
        rewritten = gost_rewrite(args.java, args.gost, args.gost_class,
                                 supplied, args.gost_timeout, engine == 'GeoQA')
        if get_qtype(rewritten) != qtype:
            raise ValueError('GoST changed query form')
        return rewritten, 'OK', ''
    except Exception as exc:
        return None, 'GOST_ERROR', str(exc)


def run_endpoint(args, query, endpoint, cache_file, text_mode, headers):
    if not endpoint:
        return None, 'NOT_RUN', ''
    start = time.monotonic()
    try:
        if args.resume and cache_file.exists():
            raw = load_json(cache_file)
        else:
            raw = endpoint_query(endpoint, query, args.endpoint_timeout,
                                 args.method, headers, args.retries)
            json_write(cache_file, raw)
    except QueryTimeout as exc:
        return None, 'QUERY_TIMEOUT', str(exc)[:1800]
    except Exception as exc:
        return None, 'QUERY_ERROR', str(exc)[:1800]
    try:
        result = result_set(raw, text_mode, get_qtype(query))
        logging.debug('Endpoint run took %.3fs', time.monotonic() - start)
        return result, 'OK', ''
    except Exception as exc:
        # Do not keep invalid responses in the successful-resume cache.
        cache_file.unlink(missing_ok=True)
        return None, 'RESULT_FORMAT_ERROR', str(exc)[:1800]


def cache_path(cache, args, engine, qid, query, endpoint, kg):
    # Cache identity includes exact rewritten query and endpoint. The user must
    # use a fresh output directory if a repository changes at the same URL.
    digest = hashlib.sha256(json.dumps([engine, qid, query, endpoint, kg, args.method],
                                      ensure_ascii=False).encode()).hexdigest()
    return cache / (digest + '.json')


def write_csv(path, rows):
    fields = list(dict.fromkeys(k for row in rows for k in row))
    tmp = path.with_name(path.name + '.tmp')
    with tmp.open('w', encoding='utf-8', newline='') as f:
        if fields:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerows(rows)
    os.replace(tmp, path)


def score_summary(rows, key, successful_only=False):
    values = [r['scores'][key] for r in rows if r['scores'].get(key) is not None
              and (not successful_only or r['repaired_status'] == 'OK')]
    n = len(values)
    if not n:
        return {'n': 0}
    tp, fp, fn = (sum(v[k] for v in values) for k in ('tp', 'fp', 'fn'))
    return {'n': n, 'executed': sum(v['executed'] for v in values),
            **{'macro_' + k: sum(v[k] for v in values) / n
               for k in ('precision', 'recall', 'f1', 'exact')},
            'tp': tp, 'fp': fp, 'fn': fn,
            'micro_f1': 2 * tp / (2 * tp + fp + fn) if tp + fp + fn else
                        float(all(v['executed'] for v in values))}


def summarize(records):
    result = []
    for engine in ('GeoQA', 'Hamzei'):
        for scope in ('ALL', 'INCONSISTENT', 'MATCH'):
            rows = [r for r in records if r['engine'] == engine and
                    (scope == 'ALL' or r['audit_status'] == scope)]
            comparable = [r for r in rows if r['gold_relative_changes'] is not None]
            totals = collections.Counter()
            reference_all = collections.Counter()
            reference_successful = collections.Counter()
            for r in rows:
                reference_all.update({k: v for k, v in r['reference_changes'].items()
                                      if k in ('new_required', 'obsolete', 'unchanged')})
            for r in comparable:
                totals.update(r['gold_relative_changes'])
                reference_successful.update(r['reference_changes'])
            keys = ('repaired_vs_gold', 'repaired_vs_corrected')
            metrics = {k: score_summary(rows, k) for k in keys}
            successful_metrics = {k: score_summary(rows, k, True) for k in keys}
            result.append({
                'engine': engine, 'scope': scope, 'selected': len(rows),
                'audit_counts': dict(collections.Counter(r['audit_status'] for r in rows)),
                'corrected_reference_available': sum(r['corrected'] is not None for r in rows),
                'reference_warning_count': sum(bool(r['reference_error']) for r in rows),
                'repaired_status': dict(collections.Counter(r['repaired_status'] for r in rows)),
                'metrics': metrics, 'successful_metrics': successful_metrics,
                'gold_relative_comparable_questions': len(comparable),
                'gold_relative_information_changes': dict(totals) if comparable else None,
                'reference_changes_all': dict(reference_all),
                'reference_changes_successful': dict(reference_successful),
                'new_required_recovery_rate': (totals['correct_added'] / reference_successful['new_required']
                                               if reference_successful['new_required'] else None),
                'obsolete_removal_rate': (totals['incorrect_removed'] / reference_successful['obsolete']
                                          if reference_successful['obsolete'] else None),
                'baseline_note': 'Official gold is the comparison baseline, not measured original engine output. Information changes use successful runs with both references.'})
    return result


def export(out, records):
    flat = []
    for r in records:
        row = {k: v for k, v in r.items() if k not in (
            'scores', 'gold_relative_changes', 'change_details', 'reference_changes',
            'gold', 'corrected', 'repaired_answers')}
        for key, metrics in r['scores'].items():
            if metrics is not None:
                row.update({key + '_' + k: v for k, v in metrics.items()})
        if r['gold_relative_changes'] is not None:
            row.update(r['gold_relative_changes'])
        row.update({'reference_' + k: v for k, v in r['reference_changes'].items()})
        flat.append(row)
    write_csv(out / 'evaluation.csv', flat)
    write_csv(out / 'inconsistencies.csv', [r for r in flat if r['audit_status'] == 'INCONSISTENT'])
    write_csv(out / 'errors.csv', [r for r in flat if r['reference_error'] or r['repaired_status'] != 'OK'])
    summary = summarize(records)
    json_write(out / 'summary.json', summary)
    table = []
    for s in summary:
        row = {k: s[k] for k in ('engine', 'scope', 'selected', 'corrected_reference_available',
                                 'reference_warning_count', 'gold_relative_comparable_questions')}
        for section in ('metrics', 'successful_metrics'):
            for comparison, metrics in s[section].items():
                row.update({section + '_' + comparison + '_' + k: v for k, v in metrics.items()})
        row.update(s['gold_relative_information_changes'] or {})
        row.update({'all_reference_' + k: v for k, v in s['reference_changes_all'].items()})
        row.update({'successful_reference_' + k: v for k, v in s['reference_changes_successful'].items()})
        row['query_timeout_count'] = s['repaired_status'].get('QUERY_TIMEOUT', 0)
        row['new_required_recovery_rate'] = s['new_required_recovery_rate']
        row['obsolete_removal_rate'] = s['obsolete_removal_rate']
        table.append(row)
    write_csv(out / 'summary.csv', table)
    return summary


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--questions', help='Previously selected topological question JSON; default: IDs in audit evaluation.csv')
    ap.add_argument('--answers', required=True, help='Official GeoQuestions1089_answers.json')
    ap.add_argument('--audit-dir', required=True, help='Previous audit output (evaluation.csv and actual_<id>.json)')
    ap.add_argument('--geoqa', required=True, help='GeoQA generated query JSON')
    ap.add_argument('--hamzei', required=True, help='Hamzei generated query JSON')
    ap.add_argument('--endpoint', '--repaired-endpoint', dest='endpoint', required=True)
    ap.add_argument('--gost', required=True)
    ap.add_argument('--gost-class', default='gr.uoa.di.ai.Transpiler')
    ap.add_argument('--java', default='java')
    ap.add_argument('--out-dir', default='geoqa_engine_eval')
    ap.add_argument('--method', choices=('POST', 'GET'), default='POST')
    ap.add_argument('--header', action='append', default=[], help='HTTP header for repaired endpoint')
    ap.add_argument('--endpoint-timeout', type=float, default=600,
                    help='Total wall-clock seconds per endpoint query, including retries (maximum 600)')
    ap.add_argument('--gost-timeout', type=float, default=60)
    ap.add_argument('--retries', type=int, default=1)
    ap.add_argument('--delay', type=float, default=0)
    ap.add_argument('--limit', type=int, default=0, help='Smoke test: first N audited questions')
    ap.add_argument('--resume', action='store_true', help='Reuse successful raw endpoint responses from this output directory')
    args = ap.parse_args()
    if args.limit < 0 or args.retries < 0 or args.delay < 0:
        ap.error('limit, retries and delay must be nonnegative')
    if not math.isfinite(args.endpoint_timeout) or args.endpoint_timeout <= 0:
        ap.error('endpoint-timeout must be positive and finite')
    if args.endpoint_timeout > 600:
        logging.warning('Capping endpoint-timeout at 600 seconds')
        args.endpoint_timeout = 600.0
    headers = {}
    for h in args.header:
        if ':' not in h:
            ap.error('Header must be Name: Value')
        key, value = h.split(':', 1)
        headers[key.strip()] = value.strip()
    selected = audit_questions(args)
    if args.limit:
        selected = selected[:args.limit]
    official = load_json(args.answers)
    engines = {'GeoQA': load_engine(args.geoqa), 'Hamzei': load_engine(args.hamzei)}
    out = Path(args.out_dir)
    if out.resolve() == Path(args.audit_dir).resolve():
        ap.error('Output directory must differ from audit directory')
    out.mkdir(parents=True, exist_ok=True)
    cache = out / 'raw_cache'
    cache.mkdir(exist_ok=True)
    # A manifest protects resume from accidentally using responses from a different configuration.
    manifest = {'endpoint': args.endpoint, 'baseline': 'official_gold',
                'gost': str(Path(args.gost).resolve()), 'gost_class': args.gost_class,
                'method': args.method, 'headers_sha256': hashlib.sha256(json.dumps(headers, sort_keys=True).encode()).hexdigest()}
    manifest_path = out / 'run_config.json'
    if args.resume and manifest_path.exists() and load_json(manifest_path) != manifest:
        ap.error('Resume configuration changed; use a new --out-dir or omit --resume')
    if not args.resume:
        for old in cache.glob('*.json'):
            old.unlink()
    json_write(manifest_path, manifest)
    records = []
    logs = out / 'results.jsonl'
    logging.info('Selected %d audited question IDs; %d engine/question pairs', len(selected), 2 * len(selected))
    with logs.open('w', encoding='utf-8') as log:
        for idx, (qid, item, audit) in enumerate(selected, 1):
            g, r, text_mode, status, ref_error = references(qid, item, audit, official, args.audit_dir)
            if ref_error:
                logging.warning('ID=%s reference: %s', qid, ref_error)
            for engine, queries in engines.items():
                start = time.monotonic()
                query = queries.get(qid)
                logging.info('[%d/%d] %s ID=%s audit=%s', idx, len(selected), engine, qid, status)
                rewritten, prep_status, prep_error = prepare_query(args, engine, query)
                if rewritten is None:
                    after, run_status, run_error = None, prep_status, prep_error
                else:
                    path = cache_path(cache, args, engine, qid, rewritten, args.endpoint, 'repaired')
                    after, run_status, run_error = run_endpoint(args, rewritten, args.endpoint, path, text_mode, headers)
                metrics = {'repaired_vs_gold': scores(after, g),
                           'repaired_vs_corrected': scores(after, r)}
                # Compare against official gold, never claim it is engine output.
                relative, details = changes(g, after, g, r)
                if relative is not None:
                    # These names denote gold-relative changes, not temporal engine deltas.
                    for k in ('prediction_changed', 'wrong_to_exact', 'exact_to_wrong', 'f1_improved', 'f1_regressed'):
                        relative.pop(k, None)
                    relative['differs_from_gold'] = int(after != g)
                    relative['exact_corrected'] = int(after == r)
                    relative['questions_with_correct_additions'] = int(relative['correct_added'] > 0)
                    relative['questions_with_incorrect_removals'] = int(relative['incorrect_removed'] > 0)
                    relative['questions_with_either_correction'] = int(relative['correct_added'] > 0 or relative['incorrect_removed'] > 0)
                reference_changes = {} if g is None or r is None else {
                    'new_required': len(r - g), 'obsolete': len(g - r), 'unchanged': len(g & r)}
                rec = {'engine': engine, 'id': qid,
                       'question': item.get('Question', item.get('question', '')) or audit.get('question', ''),
                       'audit_status': status, 'reference_error': ref_error,
                       'reference_changed': None if g is None or r is None else g != r,
                       'normalization': 'lexical' if text_mode else 'RDF terms',
                       'repaired_status': run_status, 'repaired_error': run_error,
                       'generated_query': query, 'rewritten_query': rewritten,
                       'gold': serial(g), 'corrected': serial(r),
                       'repaired_answers': serial(after), 'scores': metrics, 'gold_relative_changes': relative,
                       'change_details': details, 'reference_changes': reference_changes,
                       'elapsed_seconds': round(time.monotonic() - start, 3)}
                records.append(rec)
                log.write(json.dumps(rec, ensure_ascii=False, default=str) + '\n')
                log.flush()
                f1 = metrics.get('repaired_vs_corrected')
                logging.info('%s ID=%s repaired=%s gold_F1=%s corrected_F1=%s gold_relative_net=%s',
                             engine, qid, run_status,
                             round(metrics['repaired_vs_gold']['f1'], 4) if metrics['repaired_vs_gold'] else 'NA',
                             round(f1['f1'], 4) if f1 else 'NA',
                             relative['net_error_reduction'] if relative is not None else 'NA')
                if run_error:
                    logging.warning('ID=%s %s %s', qid, engine, run_error[:300])
                if args.delay:
                    time.sleep(args.delay)
            # Preserve useful summaries on interruption without waiting for all questions.
            if idx % 10 == 0 or idx == len(selected):
                export(out, records)
    summary = export(out, records)
    for s in summary:
        print(f"{s['engine']:7s} {s['scope']:12s} selected={s['selected']} "
              f"comparable={s['gold_relative_comparable_questions']} "
              f"gold_F1={s['metrics']['repaired_vs_gold'].get('macro_f1', 'NA')} "
              f"corrected_F1={s['metrics']['repaired_vs_corrected'].get('macro_f1', 'NA')} "
              f"changes={s['gold_relative_information_changes']}")
    print('Results:', out.resolve())


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    main()
