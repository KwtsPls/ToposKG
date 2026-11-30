#!/usr/bin/env python3
"""Evaluate original GS-QA SQL using verified ToposKG geometries when available.

Default (offline): check the *positive topological claims* implied by returned
feature rows. Aggregates, rankings, empty answers, and absence/completeness
claims are UNVERIFIABLE without a complete candidate universe.

Optional (--postgis-dsn): re-execute the original SQL against the ORIGINAL GS-QA
PostGIS database after replacing only mapped literal anchor geometries with
ToposKG geometries. This permits full-answer comparison, including aggregates.
A difference is a ToposKG-relative disagreement, not proof of a factual error.

Outputs one of: consistent, inconsistent, unverifiable, for every question.
"""

import argparse
import concurrent.futures as cf
import csv
import gzip
import json
import math
import os
import re
import sqlite3
import sys
import threading
from collections import Counter, defaultdict, deque
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

try:
    from shapely import wkt as shapely_wkt
except ImportError as exc:
    raise SystemExit('Required: pip install "shapely>=2"') from exc

GEO = 'http://www.opengis.net/ont/geosparql#'
HAS_GEOM = GEO + 'hasGeometry'
AS_WKT = GEO + 'asWKT'
OPERATORS = {
    'contains': 'contains', 'within': 'within', 'intersects': 'intersects',
    'touches': 'touches', 'overlaps': 'overlaps', 'crosses': 'crosses',
    'equals': 'equals', 'disjoint': 'disjoint', 'covers': 'covers',
    'coveredby': 'covered_by'
}
CALL_RE = re.compile(r'\bST_(' + '|'.join(OPERATORS) + r')\s*\(', re.I)
CONST_RE = re.compile(r"\bST_GeomFromText\s*\(\s*'((?:''|[^'])*)'\s*(?:,\s*(\d+)\s*)?\)", re.I | re.S)
GEOM_COL = re.compile(r'(?i)^(?:(\w+)\.)?(?:geometry|geom)$')
HEAD = re.compile(rb'^(\S+)\s+<([^>]+)>\s+')
IRI = re.compile(rb'^<([^>]+)>$')
NT_QUOTED = re.compile(rb'^"(?:\\.|[^"\\])*"', re.S)
AGGREGATE = re.compile(r'\b(?:COUNT|SUM|AVG|MIN|MAX)\s*\(', re.I)
ORDER = re.compile(r'\b(?:ORDER\s+BY|LIMIT|GROUP\s+BY|HAVING|DISTINCT)\b', re.I)
COMPLEX_SQL = re.compile(r'\b(?:JOIN|UNION|INTERSECT|EXCEPT|EXISTS|CASE|WHEN)\b', re.I)
SQL_COMMENT = re.compile(r'/\*.*?\*/|--[^\n]*', re.S)

CSV_FIELDS = [
    'id', 'type', 'question', 'status', 'reason', 'evaluation_mode',
    'independent_toposkg_evidence', 'geometry_sources', 'linked_anchors',
    'fallback_anchors', 'missing_linked_geometries', 'topological_predicates',
    'verified_answer_rows', 'violating_answer_rows', 'unchecked_answer_rows',
    'reference_answer_count', 'baseline_answer_count', 'reexecuted_answer_count',
    'gold_reproducible', 'changed_answer',
    'baseline_status', 'baseline_violating_rows',
    'link_uris', 'violations_json', 'warnings'
]


def parse_wkt(value):
    if not value:
        return None
    text = str(value).strip()
    if text.startswith('<'):
        end = text.find('>')
        if end < 0:
            return None
        crs = text[1:end]
        # Other CRSs require an explicit coordinate transform, not a silent guess.
        if crs not in (
            'http://www.opengis.net/def/crs/OGC/1.3/CRS84',
            'http://www.opengis.net/def/crs/EPSG/0/4326',
        ):
            return None
        text = text[end + 1:].strip()
    try:
        geom = shapely_wkt.loads(text)
        return geom if not geom.is_empty and geom.is_valid else None
    except Exception:
        return None


@lru_cache(maxsize=256)
def cached_anchor_wkt(value):
    return parse_wkt(value)


def norm_wkt(value):
    return re.sub(r'\s+', '', str(value or '')).upper()


def entity_keys(node):
    if not isinstance(node, dict):
        return []
    keys = []
    wd = node.get('wikidata') or node.get('wikidata_id') or ''
    if wd:
        value = str(wd).strip().rsplit('/', 1)[-1].upper()
        if re.fullmatch(r'Q\d+', value):
            keys.append('wikidata:' + value)
    osm = node.get('osm_id')
    if osm:
        kind = str(node.get('osm_type') or 'unknown').lower()
        keys.append('osm:' + kind + ':' + str(osm))
    return keys


def load_links(path):
    by_key = {}
    uris = set()
    with open(path, encoding='utf-8-sig', newline='') as f:
        rd = csv.DictReader(f)
        for r in rd:
            if r.get('usable_for_linked_geosparql', '1').strip() in ('0', 'false', 'False'):
                continue
            uri = (r.get('toposkg_uri') or '').strip().strip('<>')
            if not uri.startswith(('http://', 'https://')):
                continue
            keys = [r.get('entity_key', '').strip()]
            for field in ('wikidata', 'source_wikidata'):
                if r.get(field):
                    wd = r[field].strip().rsplit('/', 1)[-1].upper()
                    if re.fullmatch(r'Q\d+', wd):
                        keys.append('wikidata:' + wd)
            if r.get('osm_id'):
                keys.append('osm:' + (r.get('osm_type') or 'unknown') + ':' + r['osm_id'])
            for key in keys:
                if not key:
                    continue
                if key in by_key and by_key[key] != uri:
                    raise ValueError('Conflicting mappings for ' + key)
                by_key[key] = uri
            uris.add(uri)
    return by_key, uris


def load_source_wkt_index(path, links):
    """Only retain the small subset of source geometries with accepted links."""
    index = defaultdict(set)
    if not path:
        return index
    csv.field_size_limit(min(sys.maxsize, 2**31 - 1))
    with open(path, encoding='utf-8-sig', newline='') as f:
        for row in csv.DictReader(f):
            key = (row.get('entity_key') or '').strip()
            if key in links and row.get('geometry_wkt'):
                index[norm_wkt(row['geometry_wkt'])].add(links[key])
    return index


def scan_jobs(paths, chunk_mb):
    chunk = max(1, chunk_mb) * 1024 * 1024
    for base in paths:
        for file in ([base] if base.is_file() else sorted(base.rglob('*'))):
            if not file.is_file() or not (str(file).endswith('.nt') or str(file).endswith('.nt.gz')):
                continue
            size = file.stat().st_size
            if str(file).endswith('.gz'):
                yield (str(file), 0, -1)
            else:
                for start in range(0, size, chunk):
                    yield (str(file), start, min(start + chunk, size))


def iter_job_lines(job):
    path, start, end = job
    if end < 0:
        with gzip.open(path, 'rb') as f:
            for line in f:
                yield line
        return
    with open(path, 'rb', buffering=2**20) as f:
        if start:
            f.seek(start - 1)
            if f.read(1) != b'\n':
                f.readline()
        else:
            f.seek(0)
        while f.tell() < end:
            line = f.readline()
            if not line:
                break
            yield line


def token_to_str(token):
    if token.startswith(b'<') and token.endswith(b'>'):
        return token[1:-1].decode('utf-8', errors='replace')
    return token.decode('utf-8', errors='replace')


def read_nt_literal(data):
    m = NT_QUOTED.match(data.strip())
    if not m:
        return None
    raw = m.group(0)
    try:
        text = raw.decode('utf-8')
        # N-Triples allows \\UXXXXXXXX whereas JSON accepts only \\uXXXX.
        text = re.sub(r'\\U([a-fA-F0-9]{8})', lambda x: chr(int(x.group(1), 16)), text)
        return json.loads(text)
    except (ValueError, UnicodeError):
        return None


def scan_worker(args):
    job, mode, wanted = args
    result = defaultdict(set)
    hits = 0
    predicate = HAS_GEOM.encode() if mode == 'edges' else AS_WKT.encode()
    for line in iter_job_lines(job):
        if predicate not in line:
            continue
        m = HEAD.match(line)
        if not m or m.group(2) != predicate:
            continue
        sub = token_to_str(m.group(1))
        if sub not in wanted:
            continue
        raw = line[m.end():].lstrip()
        if mode == 'edges':
            obj = raw.split(None, 1)[0]
            if IRI.fullmatch(obj) or obj.startswith(b'_:'):
                result[sub].add(token_to_str(obj))
        else:
            lit = read_nt_literal(raw)
            if lit is not None:
                result[sub].add(lit)
        hits += 1
    return dict(result), hits


def parallel_scan(jobs, mode, wanted, workers):
    result = defaultdict(set)
    if not wanted:
        return result
    work = ((job, mode, wanted) for job in jobs)
    if workers <= 1:
        iterator = map(scan_worker, work)
        for partial, _ in iterator:
            for key, values in partial.items():
                result[key].update(values)
    else:
        with cf.ProcessPoolExecutor(max_workers=workers) as pool:
            for partial, _ in pool.map(scan_worker, work, chunksize=1):
                for key, values in partial.items():
                    result[key].update(values)
    return result


def lookup_geometries(uris, paths, workers, chunk_mb, cache_path):
    """Two selective NT scans. Reuse geometries from disk cache on later runs."""
    geometries = defaultdict(list)
    needed = set(uris)
    if cache_path:
        con = sqlite3.connect(cache_path)
        con.execute('CREATE TABLE IF NOT EXISTS geometry (uri TEXT PRIMARY KEY, wkts TEXT NOT NULL)')
        for uri, values in con.execute('SELECT uri,wkts FROM geometry'):
            if uri in needed:
                geometries[uri].extend(json.loads(values))
                needed.discard(uri)
        con.close()
    if needed and not paths:
        raise ValueError('Missing --nt for uncached ToposKG geometries')
    if needed:
        jobs = list(scan_jobs(paths, chunk_mb))
        if not jobs:
            raise ValueError('No .nt or .nt.gz files found')
        print(f'Scanning {len(jobs)} NT segments (pass 1/2)', file=sys.stderr)
        edges = parallel_scan(jobs, 'edges', needed, workers)
        targets = set(needed)
        for values in edges.values():
            targets.update(values)
        print(f'Retrieving WKT for {len(targets)} geometry nodes (pass 2/2)', file=sys.stderr)
        wkts = parallel_scan(jobs, 'wkts', targets, workers)
        for uri in needed:
            nodes = set(edges.get(uri, ())) | {uri}
            for node in nodes:
                geometries[uri].extend(sorted(wkts.get(node, ())))
        if cache_path:
            con = sqlite3.connect(cache_path)
            con.executemany('INSERT OR REPLACE INTO geometry (uri,wkts) VALUES (?,?)',
                            ((uri, json.dumps(geometries[uri])) for uri in needed))
            con.commit()
            con.close()
    return dict(geometries)


def parentheses_content(sql, open_at):
    depth = 1
    in_string = False
    i = open_at + 1
    while i < len(sql):
        c = sql[i]
        if c == "'":
            if in_string and i + 1 < len(sql) and sql[i+1] == "'":
                i += 2
                continue
            in_string = not in_string
        elif not in_string:
            if c == '(':
                depth += 1
            if c == ')':
                depth -= 1
                if depth == 0:
                    return sql[open_at+1:i]
        i += 1
    return None


def split_args(s):
    parts = []
    depth = 0
    quoted = False
    start = 0
    i = 0
    while i < len(s):
        c = s[i]
        if c == "'":
            if quoted and i+1 < len(s) and s[i+1] == "'":
                i += 2
                continue
            quoted = not quoted
        elif not quoted:
            if c == '(':
                depth += 1
            elif c == ')':
                depth -= 1
            elif c == ',' and depth == 0:
                parts.append(s[start:i].strip())
                start = i+1
        i += 1
    parts.append(s[start:].strip())
    return parts


def remove_casts(s):
    s = s.strip()
    while re.search(r'::\s*(?:geometry|geography)\s*$', s, re.I):
        s = re.sub(r'::\s*(?:geometry|geography)\s*$', '', s, flags=re.I).strip()
    while s.startswith('(') and s.endswith(')'):
        inner = parentheses_content(s, 0)
        if inner is None or len(inner) != len(s)-2:
            break
        s = inner.strip()
    return s


def source_linked_uri(obj, by_key):
    for key in entity_keys(obj):
        if key in by_key:
            return by_key[key]
    return None


def source_nodes(question):
    raw = question.get('question_entities') or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = {}
    if isinstance(raw, dict):
        for val in raw.values():
            if isinstance(val, dict):
                yield val
                for nested in val.values():
                    if isinstance(nested, dict):
                        yield nested


def resolve_anchor(wkt, question, by_key, source_index):
    """Exact anchor WKT + vetted GS-QA identity; no name-only guesses."""
    norm = norm_wkt(wkt)
    indexed = source_index.get(norm, set())
    if len(indexed) == 1:
        return next(iter(indexed))
    found = set()
    raw = question.get('question_entities') or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = {}
    if isinstance(raw, dict):
        for outer in raw.values():
            if not isinstance(outer, dict):
                continue
            nodes = [outer] + [v for v in outer.values() if isinstance(v, dict)]
            # GS-QA frequently stores the WKT in the outer slot and the
            # Wikidata/OSM ID in the nested region/lake/poi record.
            wkts = [v.get('geo_wkt') or v.get('geometry') for v in nodes]
            if not any(value and norm_wkt(value) == norm for value in wkts):
                continue
            for node in nodes:
                uri = source_linked_uri(node, by_key)
                if uri:
                    found.add(uri)
    return next(iter(found)) if len(found) == 1 else None


def choose_wkt(wkts, original):
    """Pick same-dimensional valid geometry, preferring closest to original."""
    parsed = [g for w in wkts if (g := cached_anchor_wkt(w)) is not None]
    if not parsed:
        return None
    src = cached_anchor_wkt(original)
    if len(parsed) == 1 or src is None:
        return parsed[0]
    # Choosing a different geometry is not an identity/linking decision.
    matches = [g for g in parsed if g.geom_type == src.geom_type]
    pool = matches or parsed
    return min(pool, key=lambda g: (
        abs(g.area - src.area), g.centroid.distance(src.centroid)
    ))


def rewrite_sql(question, by_key, source_index, kg_wkts):
    sql = question.get('sql') or ''
    anchors = []
    uri_list = set()
    fallback = missing = linked = 0
    warnings = []
    for match in CONST_RE.finditer(sql):
        literal = match.group(1).replace("''", "'")
        srid = int(match.group(2)) if match.group(2) else None
        uri = resolve_anchor(literal, question, by_key, source_index)
        source = 'gsqa'
        geom = None
        if uri:
            uri_list.add(uri)
            if srid != 4326:
                warnings.append('unsupported_or_missing_srid:' + str(srid))
            else:
                geom = choose_wkt(kg_wkts.get(uri, ()), literal)
            if geom is None:
                source = 'missing_toposkg_geometry'
                missing += 1
                warnings.append('linked_geometry_missing:' + uri)
            else:
                source = 'toposkg'
                linked += 1
        else:
            fallback += 1
        if geom is None:
            geom = parse_wkt(literal)
        anchors.append({
            'original_wkt': literal, 'wkt': geom.wkt if geom is not None else literal,
            'source': source, 'uri': uri, 'srid': srid,
            'start': match.start(), 'end': match.end()
        })
    # Parameter substitution avoids quoting enormous WKT strings inside SQL.
    pos = 0
    pieces = []
    params = []
    for anchor in anchors:
        pieces.append(sql[pos:anchor['start']])
        srid_arg = (', ' + str(anchor['srid'])) if anchor['srid'] is not None else ''
        pieces.append('ST_GeomFromText(%s' + srid_arg + ')')
        params.append(anchor['wkt'])
        pos = anchor['end']
    pieces.append(sql[pos:])
    return ''.join(pieces), params, anchors, linked, fallback, missing, uri_list, warnings


def spatial_calls(sql):
    clean = SQL_COMMENT.sub(' ', sql)
    calls = []
    for m in CALL_RE.finditer(clean):
        opening = clean.find('(', m.start())
        content = parentheses_content(clean, opening)
        if content is None:
            calls.append((m.group(1).lower(), None))
            continue
        args = split_args(content)
        calls.append((m.group(1).lower(), args if len(args) == 2 else None))
    return calls


def eval_operand(expr, row, anchors):
    expr = remove_casts(expr)
    match = CONST_RE.fullmatch(expr)
    if match:
        wkt = match.group(1).replace("''", "'")
        matched = [a for a in anchors if norm_wkt(a['original_wkt']) == norm_wkt(wkt)]
        if len(matched) == 1:
            return cached_anchor_wkt(matched[0]['wkt']), matched[0]['source']
        return cached_anchor_wkt(wkt), 'gsqa'
    if GEOM_COL.fullmatch(expr):
        if not isinstance(row, dict):
            return None, 'missing_row'
        value = row.get('geometry') or row.get('geom') or row.get('wkt')
        if '__cached_geom' not in row:
            row['__cached_geom'] = parse_wkt(value)
        return row['__cached_geom'], 'answer'
    return None, 'unsupported_operand'


def is_result_enumeration(sql):
    # Ranking, aggregate, and projection computations require the whole table.
    sql = SQL_COMMENT.sub(' ', sql)
    select = re.split(r'\bFROM\b', sql, maxsplit=1, flags=re.I)[0]
    if AGGREGATE.search(select) or ORDER.search(sql) or COMPLEX_SQL.search(sql):
        return False
    if re.search(r'\b(?:ST_Area|ST_Length|ST_Intersection|ST_Difference)\s*\(', select, re.I):
        return False
    return True


def text_or_dict_answer_count(answer):
    if isinstance(answer, list):
        return len(answer)
    return 0 if answer is None else 1


def audit_positive(question, anchors):
    """Check *returned rows* only; does not prove the answer set is exhaustive."""
    calls = spatial_calls(question.get('sql') or '')
    operators = sorted(set(op for op, _ in calls))
    answers = question.get('answers')
    if not calls:
        return 'unverifiable', 'no_explicit_binary_topological_predicate', 0, 0, 0, [], operators
    if not isinstance(answers, list) or not answers:
        return 'unverifiable', 'empty_or_nonlist_answers_need_complete_database', 0, 0, 0, [], operators
    if not is_result_enumeration(question.get('sql') or ''):
        return 'unverifiable', 'aggregate_or_ranking_requires_complete_candidate_universe', 0, 0, len(answers), [], operators
    if re.search(r'\b(?:OR|NOT)\b', SQL_COMMENT.sub(' ', question.get('sql') or ''), re.I):
        return 'unverifiable', 'boolean_sql_logic_not_supported_offline', 0, 0, len(answers), [], operators
    if not all(isinstance(r, dict) and (r.get('geometry') or r.get('geom') or r.get('wkt')) for r in answers):
        return 'unverifiable', 'missing_answer_row_geometries', 0, 0, len(answers), [], operators
    checked = violations = unchecked = 0
    examples = []
    for row_no, row in enumerate(answers):
        bad = False
        valid = True
        for op, args in calls:
            if not args:
                valid = False
                break
            g1, _ = eval_operand(args[0], row, anchors)
            g2, _ = eval_operand(args[1], row, anchors)
            if g1 is None or g2 is None:
                valid = False
                break
            try:
                if not bool(getattr(g1, OPERATORS[op])(g2)):
                    bad = True
                    if len(examples) < 20:
                        examples.append({'row': row_no, 'osm_id': row.get('osm_id'),
                                         'id': row.get('id'), 'predicate': 'ST_' + op})
            except Exception:
                valid = False
                break
        if not valid:
            unchecked += 1
        elif bad:
            violations += 1
        else:
            checked += 1
    if violations:
        return 'inconsistent', 'returned_entity_violates_sql_topological_predicate', checked, violations, unchecked, examples, operators
    if unchecked:
        return 'unverifiable', 'some_returned_entities_could_not_be_checked', checked, violations, unchecked, examples, operators
    return 'consistent', 'all_returned_entities_satisfy_predicates_completeness_unchecked', checked, 0, 0, examples, operators


def clean_row_signature(row):
    if not isinstance(row, dict):
        return ('scalar', normalize_scalar(row))
    for col in ('osm_id', 'id', 'wikidata'):
        if row.get(col) is not None:
            return ('id', col, str(row[col]))
    for col in ('poi_name', 'lake_name', 'river_name', 'region_name', 'name'):
        if row.get(col):
            return ('name', str(row[col]).strip().casefold())
    if len(row) == 1:
        key, value = next(iter(row.items()))
        return ('scalar', normalize_scalar(value))
    # No reliable row identity: cannot assert full result equivalence.
    return None


def normalize_scalar(value):
    if isinstance(value, bool):
        return ('bool', str(value))
    try:
        if isinstance(value, (int, float, str, Decimal)) and str(value).strip():
            numeric = float(value)
            if math.isfinite(numeric):
                return ('number', numeric)
    except (ValueError, TypeError, OverflowError):
        pass
    return ('text', str(value).strip())


def compare_answers(gold, actual, rel_tol=1e-5, abs_tol=1e-5):
    if not isinstance(gold, list):
        gold = [gold]
    if not isinstance(actual, list):
        actual = [actual]
    if len(gold) != len(actual):
        return False, 'different_row_count'
    gold_sign = [clean_row_signature(r) for r in gold]
    actual_sign = [clean_row_signature(r) for r in actual]
    if None in gold_sign or None in actual_sign:
        return None, 'incomparable_row_identifiers'
    def all_numbers(vals):
        return all(x[0] == 'scalar' and x[1][0] == 'number' for x in vals)
    if all_numbers(gold_sign) and all_numbers(actual_sign):
        a = sorted(x[1][1] for x in gold_sign)
        b = sorted(x[1][1] for x in actual_sign)
        return all(math.isclose(x, y, rel_tol=rel_tol, abs_tol=abs_tol)
                   for x, y in zip(a, b)), 'numeric_comparison'
    return Counter(gold_sign) == Counter(actual_sign), 'multiset_identity_comparison'


_db_local = threading.local()


def get_db_connection(dsn):
    """One persistent read-only PostGIS connection per evaluation thread."""
    db = getattr(_db_local, 'conn', None)
    if db is None or db.closed:
        try:
            import psycopg2
        except ImportError as exc:
            raise RuntimeError('Install psycopg2-binary to use --postgis-dsn') from exc
        db = psycopg2.connect(dsn)
        db.set_session(readonly=True, autocommit=False)
        _db_local.conn = db
    return db


def postgis_execute(dsn, sql, params, max_rows, timeout_ms):
    """Read-only SQL, bounded streamed result IDs (no huge geometry materialization)."""
    if not re.match(r'^\s*SELECT\b', sql, re.I):
        raise ValueError('Only SELECT statements are allowed')
    if ';' in sql.rstrip().rstrip(';'):
        raise ValueError('Multiple statements not permitted')
    db = get_db_connection(dsn)
    try:
        with db.cursor() as cur:
            cur.execute("SELECT set_config('statement_timeout', %s, true)",
                        (str(timeout_ms),))
            cur.execute(sql, params)
            if cur.description is None:
                raise ValueError('Query returned no result columns')
            cols = [x.name for x in cur.description]
            signatures = []
            while len(signatures) <= max_rows:
                batch = cur.fetchmany(min(1024, max_rows + 1 - len(signatures)))
                if not batch:
                    break
                for values in batch:
                    row = dict(zip(cols, values))
                    signatures.append(clean_row_signature(row))
                if len(signatures) > max_rows:
                    raise ValueError('Result too large; increase --max-rows')
            return signatures
    except Exception:
        db.rollback()
        raise
    finally:
        db.rollback()


def compare_with_signatures(gold, actual_signatures, rel_tol, abs_tol):
    if not isinstance(gold, list):
        gold = [gold]
    if len(gold) != len(actual_signatures):
        return False, 'different_row_count'
    gold_sign = [clean_row_signature(r) for r in gold]
    if None in gold_sign or None in actual_signatures:
        return None, 'incomparable_row_identifiers'
    # A GS-QA label cannot safely be compared with a PostGIS integer ID.
    # Treat heterogeneous identifiers as unverified, not incorrect.
    gold_kinds = {x[:2] if x[0] == 'id' else x[0] for x in gold_sign}
    actual_kinds = {x[:2] if x[0] == 'id' else x[0] for x in actual_signatures}
    if gold_kinds != actual_kinds:
        return None, 'incompatible_result_identity_schemas'
    def all_numbers(values):
        return all(x[0] == 'scalar' and x[1][0] == 'number' for x in values)
    if all_numbers(gold_sign) and all_numbers(actual_signatures):
        left = sorted(x[1][1] for x in gold_sign)
        right = sorted(x[1][1] for x in actual_signatures)
        same = all(math.isclose(x, y, rel_tol=rel_tol, abs_tol=abs_tol)
                   for x, y in zip(left, right))
        return same, 'numeric_comparison'
    return Counter(gold_sign) == Counter(actual_signatures), 'multiset_identity_comparison'


def evaluate(question, by_key, source_index, kg_wkts, args):
    sql, params, anchors, linked, fallback, missing, uris, warnings = rewrite_sql(
        question, by_key, source_index, kg_wkts)
    outcome, reason, verified, violating, unchecked, examples, ops = audit_positive(question, anchors)
    mode = 'returned_assertions'
    actual_count = ''
    baseline_count = ''
    gold_reproducible = ''
    changed = ''
    # Compare the exact same topological claims using the original GS-QA WKT.
    baseline_anchors = [dict(a, wkt=a['original_wkt'], source='gsqa') for a in anchors]
    base_status, _, _, base_bad, _, _, _ = audit_positive(question, baseline_anchors)
    if not ops:
        outcome = 'unverifiable'
        reason = 'no_supported_topological_predicate'
    elif missing:
        # Preserve GS-QA fallback for exploratory checks but don't claim it
        # independently validates a linked feature whose KG geometry was absent.
        outcome = 'unverifiable'
        reason = 'toposkg_geometry_missing_for_linked_anchor'
    if args.postgis_dsn and ops and not missing:
        mode = 'postgis_full_result'
        try:
            # Validate the unmodified GS-QA SQL against the original answers
            # before attributing a disagreement to ToposKG geometries.
            if not args.skip_baseline_check:
                baseline_params = [a['original_wkt'] for a in anchors]
                baseline = postgis_execute(args.postgis_dsn, sql, baseline_params,
                                           args.max_rows, args.timeout_ms)
                baseline_count = len(baseline)
                matches_gold, baseline_how = compare_with_signatures(
                    question.get('answers'), baseline, args.rel_tol, args.abs_tol)
                gold_reproducible = ('yes' if matches_gold else
                                     'no' if matches_gold is False else 'unknown')
            else:
                matches_gold = True
                gold_reproducible = 'not_checked'

            if matches_gold is not True:
                outcome = 'unverifiable'
                reason = 'original_gsqa_reference_not_reproducible:' + baseline_how
            else:
                actual = postgis_execute(args.postgis_dsn, sql, params,
                                         args.max_rows, args.timeout_ms)
                actual_count = len(actual)
                agrees, how = compare_with_signatures(
                    question.get('answers'), actual, args.rel_tol, args.abs_tol)
                if agrees is None:
                    outcome, reason = 'unverifiable', how
                else:
                    outcome = 'consistent' if agrees else 'inconsistent'
                    reason = 'full_result_' + how
                    changed = 0 if agrees else 1
        except Exception as exc:
            outcome = 'unverifiable'
            reason = 'postgis_error:' + str(exc)[:200]
            warnings.append('postgis_execution_failed')
    # If not a linked check, the matching geometry is derived from GS-QA itself.
    independent = bool(linked) and not bool(missing)
    sources = sorted(set(a['source'] for a in anchors))
    return {
        'id': question.get('id'), 'type': question.get('type', ''),
        'question': question.get('question', ''), 'status': outcome,
        'reason': reason, 'evaluation_mode': mode,
        'independent_toposkg_evidence': int(independent),
        'geometry_sources': '|'.join(sources),
        'linked_anchors': linked, 'fallback_anchors': fallback,
        'missing_linked_geometries': missing,
        'topological_predicates': '|'.join(ops),
        'verified_answer_rows': verified, 'violating_answer_rows': violating,
        'unchecked_answer_rows': unchecked,
        'reference_answer_count': text_or_dict_answer_count(question.get('answers')),
        'baseline_answer_count': baseline_count,
        'reexecuted_answer_count': actual_count,
        'gold_reproducible': gold_reproducible, 'changed_answer': changed,
        'baseline_status': base_status, 'baseline_violating_rows': base_bad,
        'link_uris': '|'.join(sorted(uris)),
        'violations_json': json.dumps(examples, ensure_ascii=False),
        'warnings': '|'.join(sorted(set(warnings)))
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('questions_jsonl', help='ORIGINAL GS-QA JSONL (SQL, answers, question_entities)')
    p.add_argument('--links', required=True, help='gsqa_toposkg_usable_links.csv')
    p.add_argument('--nt', nargs='+', type=Path, help='ToposKG .nt files or directories')
    p.add_argument('--entities', help='Optional GS-QA entities CSV, improves WKT-to-link resolution')
    p.add_argument('--ids-csv', help='Optional id,question CSV restricting the evaluated question set')
    p.add_argument('--geometry-cache', default='gsqa_toposkg_geom_cache.sqlite')
    p.add_argument('--refresh-cache', action='store_true', help='Discard stale local WKT cache')
    p.add_argument('--workers', type=int, default=8, help='Parallel NT scan processes')
    p.add_argument('--chunk-mb', type=int, default=512, help='Uncompressed NT segment size')
    p.add_argument('--postgis-dsn', help='Optional DSN for original GS-QA PostGIS (enables full QA checks)')
    p.add_argument('--max-rows', type=int, default=100000)
    p.add_argument('--timeout-ms', type=int, default=60000)
    p.add_argument('--db-workers', type=int, default=4, help='Parallel PostGIS sessions')
    p.add_argument('--skip-baseline-check', action='store_true',
                   help='Skip original SQL reproduction check (not advised for paper results)')
    p.add_argument('--rel-tol', type=float, default=1e-5)
    p.add_argument('--abs-tol', type=float, default=1e-5)
    p.add_argument('--out', default='gsqa_topology_evaluation.csv')
    p.add_argument('--summary', default='gsqa_topology_evaluation_summary.json')
    p.add_argument('--type-summary', default='gsqa_topology_by_template.csv')
    args = p.parse_args()
    if args.refresh_cache and args.geometry_cache:
        Path(args.geometry_cache).unlink(missing_ok=True)
    ids = None
    if args.ids_csv:
        with open(args.ids_csv, encoding='utf-8-sig', newline='') as f:
            ids = {str(row['id']).strip() for row in csv.DictReader(f)}
    by_key, uris = load_links(args.links)
    source_index = load_source_wkt_index(args.entities, by_key)
    print(f'Loaded {len(uris)} linked ToposKG URIs', file=sys.stderr)
    kg_wkts = lookup_geometries(uris, args.nt or [], args.workers,
                                 args.chunk_mb, args.geometry_cache)
    found = sum(bool(kg_wkts.get(uri)) for uri in uris)
    print(f'Retrieved geometries for {found}/{len(uris)} ToposKG resources', file=sys.stderr)
    stats = Counter()
    by_type = Counter()
    total = 0

    def record_results(results, writer):
        nonlocal total
        writer.writerow(results)
        stats[results['status']] += 1
        by_type[(str(results['type']), results['independent_toposkg_evidence'],
                 results['status'])] += 1
        stats['mode_' + results['evaluation_mode']] += 1
        stats['linked_question' if results['independent_toposkg_evidence'] else 'source_only_question'] += 1
        stats['reason_' + results['reason']] += 1
        total += 1
        if total % 100 == 0:
            print(f'Processed {total} questions', file=sys.stderr)

    def records(path):
        with open(path, encoding='utf-8') as file:
            for line in file:
                if line.strip():
                    record = json.loads(line)
                    if ids is None or str(record.get('id', '')).strip() in ids:
                        yield record

    with open(args.out, 'w', encoding='utf-8', newline='') as dst:
        writer = csv.DictWriter(dst, fieldnames=CSV_FIELDS)
        writer.writeheader()
        tasks = records(args.questions_jsonl)
        if args.postgis_dsn and args.db_workers > 1:
            # Bounded queue: does not materialize a large JSONL or all its answers.
            with cf.ThreadPoolExecutor(max_workers=args.db_workers) as executor:
                pending = deque()
                for question in tasks:
                    pending.append(executor.submit(
                        evaluate, question, by_key, source_index, kg_wkts, args))
                    if len(pending) >= args.db_workers * 2:
                        record_results(pending.popleft().result(), writer)
                while pending:
                    record_results(pending.popleft().result(), writer)
        else:
            for question in tasks:
                record_results(evaluate(question, by_key, source_index, kg_wkts, args), writer)
    with open(args.type_summary, 'w', encoding='utf-8', newline='') as f:
        w = csv.writer(f)
        w.writerow(['type', 'independent_toposkg_evidence', 'consistent',
                    'inconsistent', 'unverifiable', 'total'])
        keys = sorted({(typ, independent) for typ, independent, _ in by_type})
        for typ, independent in keys:
            values = [by_type[(typ, independent, status)]
                      for status in ('consistent', 'inconsistent', 'unverifiable')]
            w.writerow([typ, independent] + values + [sum(values)])

    report = {
        'questions': total, 'linked_resources': len(uris),
        'linked_resources_with_wkt': found,
        'counts': dict(stats),
        'interpretation': (
            'returned_assertions: consistent means all returned rows satisfy sampled topology; '
            'NOT complete answer correctness. postgis_full_result: compares the original '
            'GS-QA answer with SQL re-executed using linked ToposKG anchors '
            'only if the source SQL reproduces the published answer. '
            'Unlinked anchors use original GS-QA WKT; source-only results are not '
            'independent ToposKG verification.'
        )
    }
    Path(args.summary).write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({'questions': total,
                      'consistent': stats['consistent'], 'inconsistent': stats['inconsistent'],
                      'unverifiable': stats['unverifiable']}, indent=2))
    print('Saved:', args.out, args.summary, args.type_summary)


if __name__ == '__main__':
    main()
