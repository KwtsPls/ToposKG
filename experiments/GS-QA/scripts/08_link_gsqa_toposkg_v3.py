#!/usr/bin/env python3
"""GS-QA -> ToposKG high-recall candidate discovery, text-first scoring (v3).

The high-recall *candidate list* is deliberately more permissive than accepted links.
Wrong-state, wrong-level, and geometrically conflicting candidates are included
for review but never automatically linked. Streaming parallel N-Triples scanning.
"""
import argparse
import csv
import gzip
import json
import math
import os
import re
import sys
import tempfile
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

try:
    from unidecode import unidecode
except ImportError:
    unidecode = None

try:
    from rapidfuzz.fuzz import ratio as fuzzy_ratio
except ImportError:
    fuzzy_ratio = None

TOP = 'http://toposkg.di.uoa.gr/ontology/'
GEO = 'http://www.opengis.net/ont/geosparql#'
RDF_TYPE = 'http://www.w3.org/1999/02/22-rdf-syntax-ns#type'
NAMES = {
    'http://www.w3.org/2000/01/rdf-schema#label',
    'http://www.w3.org/2004/02/skos/core#prefLabel',
    'http://www.w3.org/2004/02/skos/core#altLabel',
    'http://xmlns.com/foaf/0.1/name',
    'http://schema.org/name', 'https://schema.org/name',
    TOP + 'hasFullName',
}
SAME_AS = {
    'http://www.w3.org/2002/07/owl#sameAs',
    'http://www.w3.org/2004/02/skos/core#exactMatch',
    'http://schema.org/sameAs', 'https://schema.org/sameAs',
}
WIKIDATA_PROPS = {TOP + 'hasWikidataLink'} | SAME_AS
OSM_PROPS = SAME_AS | {TOP + x for x in ('hasOsmId', 'hasOSMId', 'hasOSMID', 'osmId')}
COUNTRY_PROPS = {TOP + x for x in ('hasIs_inCountry', 'hasIs_inCountry_code', 'inCountry')}
PARENT = TOP + 'hasUpperAdminUnit'
HAS_GEOM = GEO + 'hasGeometry'
AS_WKT = GEO + 'asWKT'
OSM_RE = re.compile(r'(?:openstreetmap\.org|osm\.org)/(node|way|relation)/(\d+)', re.I)
WD_RE = re.compile(r'(?<!\w)(Q[1-9]\d*)(?!\w)', re.I)
ESCAPES = re.compile(r'\\(U[0-9a-fA-F]{8}|u[0-9a-fA-F]{4}|[tbnrf"\\])')
ESC_MAP = {'t': '\t', 'b': '\b', 'n': '\n', 'r': '\r', 'f': '\f', '"': '"', '\\': '\\'}

STATE = dict(zip(
    'AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC'.split(),
    'Alabama|Alaska|Arizona|Arkansas|California|Colorado|Connecticut|Delaware|Florida|Georgia|Hawaii|Idaho|Illinois|Indiana|Iowa|Kansas|Kentucky|Louisiana|Maine|Maryland|Massachusetts|Michigan|Minnesota|Mississippi|Missouri|Montana|Nebraska|Nevada|New Hampshire|New Jersey|New Mexico|New York|North Carolina|North Dakota|Ohio|Oklahoma|Oregon|Pennsylvania|Rhode Island|South Carolina|South Dakota|Tennessee|Texas|Utah|Vermont|Virginia|Washington|West Virginia|Wisconsin|Wyoming|District of Columbia'.split('|')
))


def normalize(s):
    s = str(s or '').strip()
    if unidecode:
        s = unidecode(s)
    else:
        s = ''.join(c for c in unicodedata.normalize('NFKD', s) if not unicodedata.combining(c))
    s = s.casefold().replace('&', ' and ')
    s = re.sub(r'\b(st|ste)\.?\s+', 'saint ', s)
    return ' '.join(re.findall(r'[^\W_]+', s, re.UNICODE))


def variants(name):
    raw = str(name or '').strip()
    if not raw:
        return set()
    vals = {normalize(raw)}
    if '|' in raw:
        vals.update(normalize(x) for x in raw.split('|'))
    # Variants are *candidate discovery* only, not sufficient for confirmed linking.
    vals.add(normalize(re.sub(r'\s*\([^)]*\)\s*', ' ', raw)))
    if ',' in raw:
        vals.add(normalize(raw.split(',', 1)[0]))
    vals.add(normalize(re.sub(r'^(city|town|county|municipality|village) of\s+', '', raw, flags=re.I)))
    # 'Forsyth County' -> 'forsyth', 'County of Forsyth' -> 'forsyth'.
    # This is useful for discovering alternate county labels, NOT sufficient
    # for auto-linking a county to a city with the same base name.
    for value in list(vals):
        value = re.sub(r'\s+(county|parish|borough|census area)$', '', value)
        if len(value) >= 4 and value not in GENERIC:
            vals.add(value)
    return {x for x in vals if x}



# Exclude generic geographic words from fuzzy candidate blocking.
GENERIC = {'county', 'city', 'town', 'village', 'state', 'district',
           'municipality', 'province', 'region', 'new', 'north', 'south',
           'east', 'west', 'upper', 'lower', 'the', 'and', 'united',
           'states', 'america', 'of'}


def anchor_tokens(name):
    toks = [t for t in normalize(name).split() if len(t) >= 4 and t not in GENERIC]
    if not toks:
        toks = [t for t in normalize(name).split() if len(t) >= 4]
    return toks


def trigrams(text):
    compact = normalize(text).replace(' ', '_')
    return {compact[i:i + 3] for i in range(max(0, len(compact) - 2))}


def build_text_blocks(names):
    tokens = defaultdict(set)
    grams = defaultdict(set)
    for name in names:
        for token in anchor_tokens(name):
            tokens[token].add(name)
        for gram in trigrams(name):
            grams[gram].add(name)
    return {
        'tokens': {k: tuple(sorted(v)) for k, v in tokens.items()},
        'trigrams': {k: tuple(sorted(v)) for k, v in grams.items()}
    }


def matched_source_names(text, names, blocks, text_mode, cutoff):
    """Return normalized GS-QA names supported by a ToposKG label."""
    options = variants(text)
    found = set(options & names)
    if text_mode != 'fuzzy' or found:
        return found
    token_blocks = blocks.get('tokens', {})
    gram_blocks = blocks.get('trigrams', {})
    for option in options:
        targets = set()
        for token in anchor_tokens(option):
            targets.update(token_blocks.get(token, ()))
        # Trigram fallback catches small spelling mistakes, without an all-pairs search.
        grams = trigrams(option)
        if grams:
            counts = Counter()
            # Rare grams first, bounded to limit work on very common geographic names.
            rare = sorted(grams, key=lambda g: len(gram_blocks.get(g, ())))[:8]
            for gram in rare:
                for target in gram_blocks.get(gram, ()):
                    counts[target] += 1
            targets.update(n for n, hits in counts.items() if hits >= 2)
        for target in targets:
            if target not in found and abs(len(option) - len(target)) <= max(4, len(option) // 3):
                if fuzzy_ratio(option, target) >= cutoff:
                    found.add(target)
    return found


def infer_state(name):
    """Extract a state from a qualified source name (e.g. Geneva (town), New York)."""
    parts = [p.strip() for p in str(name or '').split(',')]
    states = {normalize(v) for v in STATE.values()}
    for part in parts[1:]:
        v = state_name(part)
        if v in states:
            return v
    return ''


def text_similarity(row, rec, min_similarity=80):
    """Compare names and multilingual aliases; returns (label, similarity)."""
    raw_name = normalize(row.get('name', ''))
    source = row['_names']
    exact_labels = {normalize(n) for n in rec['names']}
    normalized_kg = set().union(*(variants(n) for n in rec['names'])) if rec['names'] else set()
    if raw_name and raw_name in exact_labels:
        return 'exact', 100.0
    if source & normalized_kg:
        return 'alias', 100.0
    if not source or not normalized_kg or fuzzy_ratio is None:
        return '', 0.0
    sim = max(fuzzy_ratio(a, b) for a in source for b in normalized_kg)
    return ('fuzzy' if sim >= min_similarity else ''), float(sim)


def candidate_state(rec, parent_labels):
    """Find explicit U.S. state clues, not speculative inferred ancestry."""
    state_set = {normalize(v) for v in STATE.values()}
    values = {normalize(v) for v in rec['names']}
    for p in rec['parents']:
        values.update(normalize(v) for v in parent_labels.get(p, ()))
    result = set()
    for name in values:
        # Full names: 'Lewis, New York, United States of America'
        for part in name.split(','):
            normalized = normalize(part)
            if normalized in state_set:
                result.add(normalized)
        if name in state_set:
            result.add(name)
    # 'normalize' eliminates commas: handle direct raw names separately
    for raw in rec['names']:
        for part in raw.split(',')[1:]:
            normalized = state_name(part)
            if normalized in state_set:
                result.add(normalized)
    return result

def country_code(value):
    s = normalize(value)
    if s in {'us', 'usa', 'united states', 'united states of america'}:
        return 'USA'
    if s in {'uk', 'gb', 'gbr', 'united kingdom', 'great britain'}:
        return 'GBR'
    return s.upper()


def state_name(value):
    raw = str(value or '').strip()
    return normalize(STATE.get(raw.upper(), raw))


def is_name(p):
    return p in NAMES or p.startswith(TOP + 'hasName')


def unescape_nt(value):
    def unesc(m):
        token = m.group(1)
        if token.startswith(('u', 'U')):
            try:
                return chr(int(token[1:], 16))
            except ValueError:
                return m.group(0)
        return ESC_MAP.get(token, m.group(0))
    return ESCAPES.sub(unesc, value)


def decode_obj(raw):
    if raw.startswith(b'<') and raw.endswith(b'>'):
        return raw[1:-1].decode('utf-8', 'replace')
    if raw.startswith(b'_:'):
        return raw.decode('utf-8', 'replace')
    if raw.startswith(b'"'):
        # The literal's closing quote is the last unescaped quote preceding @lang / ^^datatype.
        m = re.match(rb'^"((?:\\.|[^"\\])*)"(?:@[A-Za-z0-9-]+|\^\^<[^>]+>)?$', raw, re.S)
        if m:
            return unescape_nt(m.group(1).decode('utf-8', 'replace'))
    return raw.decode('utf-8', 'replace')


def nt_fields(line):
    """Parse only the header of each triple; do not copy giant WKT strings."""
    if not line.startswith(b'<'):
        return None
    a = line.find(b'> ')
    if a < 0 or line[a + 2:a + 3] != b'<':
        return None
    b = line.find(b'> ', a + 3)
    if b < 0:
        return None
    return line[1:a], line[a + 3:b], b + 2


def nt_object(line, start):
    raw = line[start:].rstrip(b'\r\n ')
    if not raw.endswith(b'.'):
        return b''
    return raw[:-1].rstrip()


NAME_BYTES = {p.encode('utf-8') for p in NAMES}
WD_BYTES = {p.encode('utf-8') for p in WIKIDATA_PROPS}
OSM_BYTES = {p.encode('utf-8') for p in OSM_PROPS}
TOP_NAME_BYTES = (TOP + 'hasName').encode('utf-8')
AS_WKT_BYTES = AS_WKT.encode('utf-8')


def is_name_bytes(pred):
    return pred in NAME_BYTES or pred.startswith(TOP_NAME_BYTES)


def source_rows(csv_paths, include_natural=False, default_country=''):
    rows, excluded = {}, Counter()
    for path in csv_paths:
        with open(path, newline='', encoding='utf-8-sig') as f:
            reader = csv.DictReader(f)
            for i, row in enumerate(reader, 2):
                kind = ' '.join(str(row.get(k) or '') for k in
                                ('source_table', 'feature_type', 'category', 'subcategory')).lower()
                if any(re.search(r'\b' + x + r'\b', kind) for x in
                       ('poi', 'pois', 'restaurant', 'hospital', 'attraction', 'museum',
                        'amenity', 'tourism', 'cafe', 'road', 'street')):
                    excluded['poi_or_other'] += 1
                    continue
                natural = any(x in kind for x in ('lake', 'river', 'stream', 'reservoir',
                                                 'waterbody', 'forest', 'mountain', 'canal'))
                if natural and not include_natural:
                    excluded['natural_disabled'] += 1
                    continue
                name = (row.get('name') or '').strip()
                wd = (row.get('wikidata') or '').strip().upper()
                if not wd:
                    m = re.search(r'(?:^|:)Q[1-9]\d+$', (row.get('entity_key') or ''), re.I)
                    if m:
                        wd = m.group(0).rsplit(':', 1)[-1].upper()
                osm = (row.get('osm_id') or '').strip()
                if not (name or wd or osm):
                    excluded['no_identity'] += 1
                    continue
                key = (row.get('entity_key') or '').strip() or f'{Path(path).name}:{i}'
                if key in rows:
                    for k, v in row.items():
                        if v and not rows[key].get(k):
                            rows[key][k] = v
                    continue
                row = {k: row.get(k, '') for k in (
                    'entity_key', 'name', 'source_table', 'feature_type',
                    'category', 'subcategory', 'osm_id', 'osm_type', 'wikidata',
                    'country', 'state', 'geometry_wkt', 'geometry_srid')}
                row['entity_key'] = key
                row['_natural'] = natural
                row['wikidata'] = wd
                row['_country'] = country_code(row.get('country') or default_country)
                row['_country_source'] = 'csv' if row.get('country') else ('default' if default_country else '')
                row['_state'] = state_name(row.get('state')) or infer_state(name)
                row['_names'] = variants(name)
                row['_osm_type'] = (row.get('osm_type') or '').lower().strip()
                rows[key] = row
    return rows, excluded


def apply_state_hints(rows, path):
    """Use only unambiguous previously recovered state hints, without overwriting CSV states."""
    valid_states = {normalize(x) for x in STATE.values()}
    applied = 0
    ambiguous = 0
    with open(path, newline='', encoding='utf-8-sig') as f:
        for row in csv.DictReader(f):
            key = (row.get('entity_key') or '').strip()
            if key not in rows or rows[key]['_state']:
                continue
            raw = (row.get('state_hints') or '').strip()
            if not raw:
                continue
            if '|' in raw:
                ambiguous += 1
                continue
            state = state_name(raw)
            if state in valid_states:
                rows[key]['_state'] = state
                rows[key]['_state_hint_source'] = 'previous_question_context'
                applied += 1
    print(f'State hints: applied={applied}, ambiguous_skipped={ambiguous}', flush=True)
    return applied


def external_ids(predicate, value):
    wd, osm = set(), set()
    if predicate in WIKIDATA_PROPS:
        m = WD_RE.search(value)
        if m:
            wd.add(m.group(1).upper())
    if predicate in OSM_PROPS:
        m = OSM_RE.search(value)
        if m:
            osm.add((m.group(1).lower(), m.group(2)))
        elif predicate not in SAME_AS and value.strip().isdigit():
            osm.add(('', value.strip()))
    return wd, osm


def targets_index(rows):
    names, wd, osm = set(), set(), set()
    for r in rows.values():
        names.update(r['_names'])
        if WD_RE.fullmatch((r.get('wikidata') or '').strip()):
            wd.add(r['wikidata'].upper().strip())
        if r.get('osm_id'):
            osm.add(str(r['osm_id']).strip())
    return names, wd, osm


# Every worker receives its own read-only sets; only output files are written.
PARAMS = {}


def init_worker(config):
    global PARAMS
    PARAMS = config
    PARAMS['subjects_bytes'] = {s.encode('utf-8') for s in config.get('subjects', ())}
    PARAMS['parents_bytes'] = {s.encode('utf-8') for s in config.get('parents', ())}
    PARAMS['geo_bytes'] = {s.encode('utf-8') for s in config.get('geo_targets', ())}


def iter_chunk(path, start, end):
    if path.endswith('.gz'):
        stream = gzip.open(path, 'rb')
        with stream:
            for line in stream:
                yield line
        return
    with open(path, 'rb', buffering=2 * 1024 * 1024) as f:
        if start:
            f.seek(start - 1)
            f.readline()   # skip incomplete first line (if any)
        while True:
            pos = f.tell()
            if end is not None and pos >= end:
                break
            line = f.readline()
            if not line:
                break
            yield line


def scan_job(task):
    stage, job_id, path, start, end, folder = task
    output = Path(folder) / f'{stage}_{job_id:06d}.jsonl'
    names = PARAMS.get('names', set())
    wd_targets = PARAMS.get('wd', set())
    osm_targets = PARAMS.get('osm', set())
    subjects = PARAMS.get('subjects', set())
    geo_targets = PARAMS.get('geo_targets', {})
    parents = PARAMS.get('parents', set())
    matched = set()
    text_mode = PARAMS.get('text_mode', 'exact')
    blocks = PARAMS.get('text_blocks', {})
    fuzzy_cutoff = PARAMS.get('fuzzy_cutoff', 90)
    n_lines, n_out = 0, 0
    with output.open('w', encoding='utf-8') as out:
        for line in iter_chunk(path, start, end):
            n_lines += 1
            hit = nt_fields(line)
            if not hit:
                continue
            sub_bytes, pred_bytes, obj_start = hit
            if stage == 1:
                if is_name_bytes(pred_bytes):
                    value = decode_obj(nt_object(line, obj_start))
                    if matched_source_names(value, names, blocks, text_mode, fuzzy_cutoff):
                        matched.add(sub_bytes.decode('utf-8', 'replace'))
                elif pred_bytes in WD_BYTES or pred_bytes in OSM_BYTES:
                    pred = pred_bytes.decode('utf-8', 'replace')
                    val = decode_obj(nt_object(line, obj_start))
                    wids, oids = external_ids(pred, val)
                    if wids & wd_targets or any(oid in osm_targets for _, oid in oids):
                        matched.add(sub_bytes.decode('utf-8', 'replace'))
            elif stage == 2:
                if sub_bytes not in PARAMS['subjects_bytes']:
                    continue
                subj = sub_bytes.decode('utf-8', 'replace')
                pred = pred_bytes.decode('utf-8', 'replace')
                cat = ''
                if is_name(pred):
                    cat = 'name'
                elif pred == RDF_TYPE:
                    cat = 'type'
                elif pred in COUNTRY_PROPS:
                    cat = 'country'
                elif pred == PARENT:
                    cat = 'parent'
                elif pred == HAS_GEOM:
                    cat = 'geom'
                elif pred == AS_WKT:
                    cat = 'geom_self'
                elif pred == TOP + 'hasOSMLevel':
                    cat = 'level'
                elif pred in WIKIDATA_PROPS or pred in OSM_PROPS:
                    cat = 'id'
                if cat:
                    value = '' if cat == 'geom_self' else decode_obj(nt_object(line, obj_start))
                    out.write(json.dumps([subj, cat, pred, value], ensure_ascii=False) + '\n')
                    n_out += 1
            elif stage == 3:
                parent_hit = sub_bytes in PARAMS['parents_bytes'] and is_name_bytes(pred_bytes)
                geom_hit = sub_bytes in PARAMS['geo_bytes'] and pred_bytes == AS_WKT_BYTES
                if not (parent_hit or geom_hit):
                    continue
                subj = sub_bytes.decode('utf-8', 'replace')
                if parent_hit:
                    out.write(json.dumps(['parent', subj, decode_obj(nt_object(line, obj_start))],
                                         ensure_ascii=False) + '\n')
                    n_out += 1
                if geom_hit:
                    spatial_info = evaluate_geometry(nt_object(line, obj_start), geo_targets[subj])
                    for key, payload in spatial_info.items():
                        out.write(json.dumps(['spatial', key, payload]) + '\n')
                        n_out += 1
    if stage == 1:
        with output.open('w', encoding='utf-8') as out:
            for s in sorted(matched):
                out.write(json.dumps(s, ensure_ascii=False) + '\n')
        n_out = len(matched)
    return str(output), n_lines, n_out


def geometry_shape(wkt):
    from shapely import wkt as shapely_wkt
    s = wkt.strip()
    if s.startswith('<') and '>' in s:
        s = s[s.find('>') + 1:].strip()
    return shapely_wkt.loads(s)


def distance_m(p1, p2):
    lon1, lat1 = p1
    lon2, lat2 = p2
    a, b = math.radians(lat1), math.radians(lat2)
    x = math.sin((b - a) / 2) ** 2
    x += math.cos(a) * math.cos(b) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 12742000 * math.asin(min(1, math.sqrt(max(0, x))))


def evaluate_geometry(raw, target_list):
    result = {}
    try:
        from shapely.geometry import Point
        candidate = geometry_shape(decode_obj(raw))
        if candidate.is_empty:
            return result
        pt = candidate.representative_point()
        lonlat = (pt.x, pt.y)
    except Exception:
        return result
    for entity in target_list:
        key = entity['entity_key']
        srid = str(entity.get('geometry_srid') or '4326').strip()
        if srid not in {'4326', 'EPSG:4326'}:
            continue
        wkt = entity.get('geometry_wkt') or ''
        if not wkt:
            continue
        try:
            reference = geometry_shape(wkt)
            if reference.is_empty:
                continue
            rp = reference.representative_point()
            d = round(distance_m(lonlat, (rp.x, rp.y)))
            relation, bonus = 'far', -15
            if reference.geom_type == 'Point':
                if candidate.geom_type in {'Polygon', 'MultiPolygon'} and candidate.covers(reference):
                    relation, bonus = 'point_inside', 12
                elif d <= 500:
                    relation, bonus = 'point_near_500m', 30
                elif d <= 2000:
                    relation, bonus = 'point_near_2km', 20
                elif d <= 15000:
                    relation, bonus = 'point_near_15km', 8
            elif reference.geom_type in {'Polygon', 'MultiPolygon'} and candidate.geom_type in {'Polygon', 'MultiPolygon'}:
                if candidate.intersects(reference):
                    inter = candidate.intersection(reference).area
                    denom = candidate.area + reference.area - inter
                    iou = inter / denom if denom > 0 else 0
                    relation = f'polygon_iou:{iou:.4f}'
                    bonus = 40 if iou >= 0.7 else (28 if iou >= 0.3 else 0)
                else:
                    relation, bonus = 'polygons_disjoint', -40
            result[key] = {'_subject': entity['_subject'], 'spatial_relation': relation,
                           'distance_m': d, 'spatial_bonus': bonus}
        except Exception:
            continue
    return result


def nt_jobs(paths, folder, chunk_mb, stage):
    size = max(32, chunk_mb) * 1024 * 1024
    tasks = []
    for path in paths:
        total = os.stat(path).st_size
        if path.endswith('.gz'):
            tasks.append((stage, len(tasks), path, 0, None, folder))
            continue
        for start in range(0, total, size):
            tasks.append((stage, len(tasks), path, start, min(total, start + size), folder))
    return tasks


def run_scan(paths, folder, stage, config, workers, chunk_mb):
    jobs = nt_jobs(paths, folder, chunk_mb, stage)
    print(f'Pass {stage}: {len(jobs)} chunks; {workers} workers', flush=True)
    files = []
    total_lines, total_hits = 0, 0
    if workers == 1:
        init_worker(config)
        results = map(scan_job, jobs)
        for path, n, hits in results:
            files.append(path)
            total_lines += n
            total_hits += hits
    else:
        with ProcessPoolExecutor(max_workers=workers, initializer=init_worker,
                                 initargs=(config,)) as pool:
            for path, n, hits in pool.map(scan_job, jobs, chunksize=1):
                files.append(path)
                total_lines += n
                total_hits += hits
    print(f'  scanned={total_lines:,} triples; emitted={total_hits:,}', flush=True)
    return files


def file_records(files):
    for file in files:
        with open(file, encoding='utf-8') as f:
            for line in f:
                yield json.loads(line)


def candidate_records(files):
    records = defaultdict(lambda: {'names': set(), 'types': set(), 'countries': set(),
                                   'parents': set(), 'geoms': set(), 'wd': set(),
                                   'osm': set(), 'levels': set()})
    for subject, cat, pred, val in file_records(files):
        r = records[subject]
        if cat == 'name':
            r['names'].add(val)
        elif cat == 'type':
            r['types'].add(val)
        elif cat == 'country':
            r['countries'].add(country_code(val))
        elif cat == 'parent':
            r['parents'].add(val)
        elif cat == 'geom':
            r['geoms'].add(val)
        elif cat == 'geom_self':
            r['geoms'].add(subject)
        elif cat == 'level':
            r['levels'].add(val)
        elif cat == 'id':
            wd, osm = external_ids(pred, val)
            r['wd'].update(wd)
            r['osm'].update(osm)
    return records


def class_ok(row, rec):
    classes = {t.rsplit('/', 1)[-1] for t in rec['types']}
    if 'POI' in classes:
        return False
    admin = bool(classes & {'AdministrativeUnit', 'AdminstrativeUnit'}) or any(x.startswith('AdminUnit_Level') for x in classes)
    natural = bool(classes & {'Waterbody', 'Lake', 'River', 'Stream', 'Reservoir',
                               'Canal', 'Forest', 'Mountain', 'Pond', 'Sea', 'Natural'})
    return natural if row['_natural'] else admin


def admin_level_compatibility(row, rec):
    """Prevent city/county confusion; preserve incompatible rows for review."""
    src = normalize(row.get('name', ''))
    classes = {t.rsplit('/', 1)[-1].lower() for t in rec['types']}
    names = {normalize(n) for n in rec['names']}
    levels = {re.search(r'adminunit_level(\d+)', c).group(1)
              for c in classes if re.search(r'adminunit_level(\d+)', c)}
    source_county = bool(re.search(r'\b(county|parish|borough)\b', src))
    target_county = any(re.search(r'\b(county|parish|borough)\b', n) for n in names)
    if source_county and levels and '2' not in levels and not target_county:
        return 'county_vs_other_level', -75, True
    if source_county and any('city' in n.split() for n in names) and not target_county:
        return 'county_vs_city_name', -80, True
    if source_county and not target_county and levels and '2' in levels:
        return 'county_level2_alias', 0, False
    if source_county and target_county:
        return 'county_agreement', 15, False
    return '', 0, False


def pair_evidence(row, rec, parent_labels, name_weight=2.0, min_text_sim=80):
    wd = row.get('wikidata', '').strip().upper()
    osm = str(row.get('osm_id') or '').strip()
    typ = row['_osm_type']
    wd_match = bool(wd and wd in rec['wd'])
    wd_conflict = bool(wd and rec['wd'] and not wd_match)
    osm_match = bool(osm and any(oid == osm and (not typ or typ == ot or not ot)
                                 for ot, oid in rec['osm']))
    name_match, similarity = text_similarity(row, rec, min_text_sim)
    if not (wd_match or osm_match or name_match):
        return None

    cstates = candidate_state(rec, parent_labels)
    state_agrees = bool(row['_state'] and row['_state'] in cstates)
    state_conflict = bool(row['_state'] and cstates and not state_agrees)
    country_conflict = bool(row['_country'] and rec['countries'] and
                            row['_country'] not in rec['countries'])
    country_agrees = bool(row['_country'] and row['_country'] in rec['countries'])
    level_note, level_bonus, level_conflict = admin_level_compatibility(row, rec)

    # Text is deliberately dominant in DISCOVERY/RANKING. Fuzzy similarity is
    # continuous, so 80-point aliases still surface in the candidate list.
    base = {'exact': 70, 'alias': 65, 'fuzzy': 0}.get(name_match, 0)
    if name_match == 'fuzzy':
        base = 60 * (similarity / 100.0) ** 2
    score = name_weight * base + (65 if wd_match else 0) + (65 if osm_match else 0)
    score += 45 if state_agrees else (-95 if state_conflict else 0)
    score += 15 if country_agrees else (-100 if country_conflict else 0)
    score -= 22 if wd_conflict else 0
    score += level_bonus
    return {
        'score': round(score, 2), 'wd_match': wd_match,
        'wd_conflict': wd_conflict, 'osm_match': osm_match,
        'name_match': name_match, 'text_similarity': round(similarity, 1),
        'state_agrees': state_agrees, 'state_conflict': state_conflict,
        'country_agrees': country_agrees, 'country_conflict': country_conflict,
        'level_note': level_note, 'level_conflict': level_conflict,
        'target_state_candidates': '|'.join(sorted(cstates)),
    }


def choose_links(rows, records, spatial, parent_labels, limit=50,
                 name_weight=2.0, min_text_sim=80, accept_mode='balanced'):
    by_name = defaultdict(set)
    by_wd = defaultdict(set)
    by_osm = defaultdict(set)
    fuzzy_blocks = defaultdict(set)
    for subj, rec in records.items():
        for n in rec['names']:
            for v in variants(n):
                by_name[v].add(subj)
                for token in anchor_tokens(v):
                    fuzzy_blocks[token].add(subj)
        for wd in rec['wd']:
            by_wd[wd].add(subj)
        for _, oid in rec['osm']:
            by_osm[oid].add(subj)

    links, candidates, unresolved = [], [], []
    stats = Counter()
    for key, r in rows.items():
        possible = set()
        for n in r['_names']:
            possible.update(by_name.get(n, ()))
            if fuzzy_ratio is not None:
                for token in anchor_tokens(n):
                    possible.update(fuzzy_blocks.get(token, ()))
        if r.get('wikidata'):
            possible.update(by_wd.get(r['wikidata'].upper(), ()))
        if r.get('osm_id'):
            possible.update(by_osm.get(str(r['osm_id']), ()))

        ranked = []
        for subj in possible:
            rec = records[subj]
            if not class_ok(r, rec):
                continue
            ev = pair_evidence(r, rec, parent_labels, name_weight, min_text_sim)
            if ev is None:
                continue
            sp = spatial.get((subj, key), {})
            ev['score'] = round(ev['score'] + sp.get('spatial_bonus', 0), 2)
            ev.update(sp)
            rel = ev.get('spatial_relation', '')
            if rel == 'polygons_disjoint':
                ev['spatial_conflict'] = True
            elif rel.startswith('polygon_iou:'):
                ev['spatial_conflict'] = float(rel.split(':', 1)[1]) < 0.02
            elif rel == 'far' and ev.get('distance_m', 0) > 100000:
                ev['spatial_conflict'] = True
            else:
                ev['spatial_conflict'] = False
            ev['blocking_conflict'] = bool(ev['spatial_conflict'] or ev['state_conflict']
                                           or ev['country_conflict'] or ev['level_conflict'])
            # Even conflicting candidates remain available for later manual review.
            ranked.append((ev['score'], subj, ev))

        # Geographically and type-compatible candidates rank ahead of conflicts;
        # among safe candidates name-heavy score dominates Wikidata.
        ranked.sort(key=lambda x: (x[2]['blocking_conflict'], -x[0], x[1]))
        eligible = [item for item in ranked if not item[2]['blocking_conflict']]
        selected = eligible[0] if eligible else None
        runner_up = eligible[1][0] if len(eligible) > 1 else -999
        top_score, gap = 0, 0
        decision = 'unmatched'
        if selected:
            top_score, subj, ev = selected
            gap = round(top_score - runner_up, 2)
            strong_text = ev['name_match'] in {'exact', 'alias'} or (
                ev['name_match'] == 'fuzzy' and ev['text_similarity'] >= 94)
            exact_id = ev['wd_match'] or ev['osm_match']
            strong_geo = (ev.get('spatial_relation', '').startswith('polygon_iou:')
                          and float(ev['spatial_relation'].split(':', 1)[1]) >= 0.5)
            has_context = ev['state_agrees'] or strong_geo
            unique = gap >= (10 if accept_mode == 'balanced' else 15)
            # Relax acceptance for text+administrative context, but never auto
            # accept a name-only county across unknown U.S. states.
            if accept_mode == 'balanced':
                verified = unique and (
                    (strong_text and has_context) or
                    (exact_id and (strong_text or has_context) and not ev['wd_conflict']) or
                    (strong_text and strong_geo)
                )
                # No confident name-only county link if an ID is contradictory.
                if ev['wd_conflict'] and not strong_geo:
                    verified = False
            else:
                verified = unique and not ev['wd_conflict'] and (
                    (exact_id and (strong_text or has_context)) or
                    (strong_text and has_context))
            decision = ('linked' if verified else 'ambiguous' if not unique else 'review')
            if verified:
                method = ('osm_id' if ev['osm_match'] else
                          'wikidata' if ev['wd_match'] and not ev['wd_conflict'] else
                          'name_geometry' if strong_geo else 'name_admin_text')
                links.append({
                    'entity_key': key, 'name': r.get('name', ''),
                    'osm_id': r.get('osm_id', ''), 'wikidata': r.get('wikidata', ''),
                    'country': r.get('country', '') or r['_country'],
                    'toposkg_uri': subj, 'linking_method': method,
                    'score': top_score, 'status': 'linked',
                    'name_match': ev['name_match'], 'text_similarity': ev['text_similarity'],
                    'state_match': int(ev['state_agrees']),
                    'spatial_relation': ev.get('spatial_relation', ''),
                    'state_hint_source': r.get('_state_hint_source', ''),
                    'link_tier': ('geometry_supported' if strong_geo else
                                  'identifier_supported' if exact_id and not ev['wd_conflict'] else
                                  'text_context_only')
                })
        elif ranked:
            decision = 'conflicting_candidates'

        for rank, (score, subj, ev) in enumerate(ranked[:limit], 1):
            rec = records[subj]
            why = []
            if ev['wd_match']: why.append('wikidata_match')
            if ev['osm_match']: why.append('osm_match')
            if ev['name_match']: why.append(ev['name_match'] + '_text')
            if ev['state_agrees']: why.append('state_match')
            if ev['state_conflict']: why.append('wrong_state')
            if ev['spatial_conflict']: why.append('geometry_conflict')
            if ev['level_conflict']: why.append('wrong_admin_level')
            if ev['wd_conflict']: why.append('wikidata_mismatch')
            candidates.append({
                'entity_key': key, 'name': r.get('name', ''),
                'source_wikidata': r.get('wikidata', ''),
                'source_state': r.get('state', '') or r['_state'],
                'toposkg_uri': subj, 'toposkg_names': '|'.join(sorted(rec['names'])),
                'toposkg_wikidata': '|'.join(sorted(rec['wd'])),
                'classes': '|'.join(sorted(x.rsplit('/', 1)[-1] for x in rec['types'])),
                'countries': '|'.join(sorted(rec['countries'])),
                'parent_labels': '|'.join(sorted({n for p in rec['parents']
                                                 for n in parent_labels.get(p, ())})),
                'score': score, 'rank': rank,
                'decision': decision if selected and subj == selected[1] else 'alternative',
                'wikidata_match': int(ev['wd_match']),
                'wikidata_conflict': int(ev['wd_conflict']),
                'osm_match': int(ev['osm_match']),
                'name_match': ev['name_match'], 'text_similarity': ev['text_similarity'],
                'country_match': int(ev['country_agrees']),
                'state_match': int(ev['state_agrees']),
                'state_conflict': int(ev['state_conflict']),
                'spatial_conflict': int(ev['spatial_conflict']),
                'spatial_relation': ev.get('spatial_relation', ''),
                'distance_m': ev.get('distance_m', ''),
                'target_state_candidates': ev['target_state_candidates'],
                'admin_level_note': ev['level_note'],
                'admin_level_conflict': int(ev['level_conflict']),
                'blocking_conflict': int(ev['blocking_conflict']),
                'evidence': '|'.join(why),
                'state_hint_source': r.get('_state_hint_source', ''),
            })
        if decision != 'linked':
            unresolved.append({
                'entity_key': key, 'name': r.get('name', ''),
                'source_table': r.get('source_table', ''),
                'country': r.get('country', ''),
                'state': r.get('state', '') or r['_state'],
                'status': decision, 'candidate_count': len(ranked),
                'best_score': top_score, 'margin': gap
            })
        stats[decision] += 1
    return links, candidates, unresolved, stats


def save_csv(path, fields, data):
    with open(path, 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction='ignore')
        w.writeheader()
        w.writerows(data)


def save_mentions_coverage(files, source_rows_by_key, links, output):
    """Coverage of eligible *non-POI* mentions, not full QA verifiability."""
    linked = {r['entity_key'] for r in links}
    counts = defaultdict(lambda: Counter())
    seen = set()
    for path in files:
        with open(path, newline='', encoding='utf-8-sig') as f:
            for mention in csv.DictReader(f):
                key = mention.get('entity_key', '')
                if key not in source_rows_by_key:
                    continue
                qid = mention.get('question_id', '')
                role = mention.get('role', '')
                ident = (qid, role, key)
                if ident in seen:
                    continue
                seen.add(ident)
                counts[qid][role + '_eligible'] += 1
                if key in linked:
                    counts[qid][role + '_linked'] += 1
    fields = ['question_id', 'question_eligible', 'question_linked',
              'answer_eligible', 'answer_linked']
    save_csv(output, fields, [
        dict(question_id=qid, **{field: c.get(field, 0) for field in fields[1:]})
        for qid, c in sorted(counts.items())
    ])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument('--entities', nargs='+', required=True, help='GS-QA entity CSV files')
    ap.add_argument('--nt', nargs='+', required=True, help='ToposKG .nt files or directories (recursive)')
    ap.add_argument('--prefer-all', action='store_true',
                    help='When Country_all.nt and Country_LEVEL.nt coexist, scan only Country_all.nt')
    ap.add_argument('--out-dir', default='gsqa_linking')
    ap.add_argument('--workers', type=int, default=min(8, os.cpu_count() or 1))
    ap.add_argument('--chunk-mb', type=int, default=512, help='Chunk size for uncompressed .nt')
    ap.add_argument('--include-natural', action='store_true', help='Also match lakes, rivers, forests, etc.')
    ap.add_argument('--default-country', default='', help='Optional dataset-level country hint (e.g., USA)')
    ap.add_argument('--text-mode', choices=['exact', 'fuzzy'], default='fuzzy',
                    help='Use normalized exact aliases or token-blocked fuzzy text matching')
    ap.add_argument('--fuzzy-cutoff', type=int, default=80,
                    help='Minimum RapidFuzz ratio for blocking candidates (0-100)')
    ap.add_argument('--geometry', choices=['none', 'spatial'], default='spatial',
                    help='Spatial verification costs one additional NT scan')
    ap.add_argument('--max-candidates', type=int, default=50,
                    help='Maximum review candidates per entity; 0 keeps all')
    ap.add_argument('--name-weight', type=float, default=2.0,
                    help='Multiplier on textual scores (default: 2.0)')
    ap.add_argument('--min-text-sim', type=int, default=80,
                    help='Minimum fuzzy name similarity for candidate ranking')
    ap.add_argument('--accept-mode', choices=['balanced', 'strict'], default='balanced',
                    help='Balanced allows strong text + state/geometry; strict needs strong evidence')
    ap.add_argument('--skip-parent-context', action='store_true',
                    help='Skip extra scan for parent labels (use with --geometry none for two passes)')
    ap.add_argument('--state-hints', default='',
                    help='Optional relinking recovery queue CSV with entity_key,state_hints')
    ap.add_argument('--mentions', nargs='*', default=[],
                    help='Optional GS-QA mentions CSV(s), for question-level linking coverage')
    args = ap.parse_args()

    paths = []
    for item in args.nt:
        p = Path(item)
        if p.is_dir():
            paths += [str(q.resolve()) for q in p.rglob('*')
                      if q.name.endswith(('.nt', '.nt.gz'))]
        elif p.name.endswith(('.nt', '.nt.gz')):
            paths.append(str(p.resolve()))
        else:
            ap.error(f'Not an N-Triples input: {p}')
    paths = sorted(set(paths))
    if args.prefer_all:
        all_files = set()
        for p in paths:
            m = re.match(r'^(.*)_all\.nt(?:\.gz)?$', p, re.I)
            if m:
                all_files.add(m.group(1))
        old_count = len(paths)
        paths = [p for p in paths if not (
            (m := re.match(r'^(.*)_\d+\.nt(?:\.gz)?$', p, re.I))
            and m.group(1) in all_files
        )]
        print(f'--prefer-all skipped {old_count - len(paths)} split files', flush=True)
    if not paths:
        ap.error('No .nt or .nt.gz files found')
    if args.geometry == 'spatial':
        try:
            import shapely  # noqa: F401
        except ImportError:
            ap.error('Spatial matching requires: pip install shapely (or use --geometry none)')
    if args.text_mode == 'fuzzy' and fuzzy_ratio is None:
        ap.error('Fuzzy text matching needs: pip install rapidfuzz (or use --text-mode exact)')
    if not 0 <= args.fuzzy_cutoff <= 100:
        ap.error('--fuzzy-cutoff must be between 0 and 100')
    if not 0 <= args.min_text_sim <= 100:
        ap.error('--min-text-sim must be between 0 and 100')
    if args.name_weight <= 0:
        ap.error('--name-weight must be positive')
    if args.max_candidates < 0:
        ap.error('--max-candidates must be >= 0')
    if args.workers < 1:
        ap.error('--workers must be >= 1')
    csv.field_size_limit(min(sys.maxsize, 2**31 - 1))
    rows, excluded = source_rows(args.entities, args.include_natural, args.default_country)
    if args.state_hints:
        apply_state_hints(rows, args.state_hints)
    print(f'Loaded {len(rows):,} source entities; skipped {sum(excluded.values()):,}', flush=True)
    print(f'ToposKG inputs: {len(paths)} files, {sum(os.stat(p).st_size for p in paths) / 1e9:.2f} GB')
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    if not rows:
        print('No eligible entities (sample files may contain only POIs).')
        return
    names, wd, osm = targets_index(rows)
    with tempfile.TemporaryDirectory(prefix='gsqa_link_', dir=str(out)) as tmp:
        first = run_scan(paths, tmp, 1, {
            'names': names, 'wd': wd, 'osm': osm,
            'text_mode': args.text_mode,
            'fuzzy_cutoff': args.fuzzy_cutoff,
            'text_blocks': build_text_blocks(names) if args.text_mode == 'fuzzy' else {}
        },
                         args.workers, args.chunk_mb)
        subjects = set(file_records(first))
        print(f'Candidate subjects: {len(subjects):,}', flush=True)
        if not subjects:
            print('No ToposKG candidates found; check predicates and source names.')
            records = {}
        else:
            second = run_scan(paths, tmp, 2, {'subjects': subjects},
                              args.workers, args.chunk_mb)
            records = candidate_records(second)
        print(f'Subjects with metadata: {len(records):,}', flush=True)

        # Third pass discovers parent names and evaluates geometry on a short list only.
        parents = set() if args.skip_parent_context else {p for rec in records.values() for p in rec['parents']}
        geo_targets = defaultdict(list)
        targets_by_name, targets_by_wd, targets_by_osm = defaultdict(set), defaultdict(set), defaultdict(set)
        for key, r in rows.items():
            for name in r['_names']:
                targets_by_name[name].add(key)
            if r.get('wikidata'):
                targets_by_wd[r['wikidata'].upper()].add(key)
            if r.get('osm_id'):
                targets_by_osm[str(r['osm_id'])].add(key)
        source_text_blocks = build_text_blocks(names) if args.text_mode == 'fuzzy' else {}
        for subj, rec in records.items():
            if not rec['geoms']:
                continue
            possible = set()
            for name in rec['names']:
                for v in variants(name):
                    possible.update(targets_by_name.get(v, ()))
                if args.text_mode == 'fuzzy':
                    for src in matched_source_names(name, names,
                                                    source_text_blocks,
                                                    args.text_mode,
                                                    args.fuzzy_cutoff):
                        possible.update(targets_by_name.get(src, ()))
            for wid in rec['wd']:
                possible.update(targets_by_wd.get(wid, ()))
            for _, oid in rec['osm']:
                possible.update(targets_by_osm.get(oid, ()))
            for key in possible:
                r = rows[key]
                if not class_ok(r, rec) or not r.get('geometry_wkt'):
                    continue
                for geom in rec['geoms']:
                    geo_targets[geom].append({
                        'entity_key': key, '_subject': subj,
                        'geometry_wkt': r.get('geometry_wkt', ''),
                        'geometry_srid': r.get('geometry_srid', '')
                    })
        # Parent labels help verify state-level administrative context.
        parent_labels, spatial = defaultdict(set), {}
        if parents or (args.geometry == 'spatial' and geo_targets):
            third = run_scan(paths, tmp, 3,
                             {'parents': parents, 'geo_targets': geo_targets if args.geometry == 'spatial' else {}},
                             args.workers, args.chunk_mb)
            for kind, id_, data in file_records(third):
                if kind == 'parent':
                    parent_labels[id_].add(data)
                elif kind == 'spatial':
                    # Geometry node is mapped to its linked source subject.
                    pair = (data['_subject'], id_)
                    if data.get('spatial_bonus', -999) > spatial.get(pair, {}).get('spatial_bonus', -999):
                        spatial[pair] = data
        links, candidates, unresolved, stats = choose_links(
            rows, records, spatial, parent_labels,
            args.max_candidates if args.max_candidates else 10**12,
            args.name_weight, args.min_text_sim, args.accept_mode
        )
    link_fields = ['entity_key', 'name', 'osm_id', 'wikidata', 'country', 'toposkg_uri',
                   'linking_method', 'score', 'status', 'name_match', 'text_similarity',
                   'state_match', 'spatial_relation', 'state_hint_source', 'link_tier']
    cand_fields = ['entity_key', 'name', 'source_wikidata', 'source_state',
                   'toposkg_uri', 'toposkg_names', 'toposkg_wikidata',
                   'classes', 'countries', 'parent_labels', 'score', 'rank', 'decision',
                   'wikidata_match', 'wikidata_conflict', 'osm_match', 'name_match',
                   'text_similarity', 'country_match', 'state_match', 'state_conflict',
                   'spatial_conflict', 'spatial_relation', 'distance_m',
                   'target_state_candidates', 'admin_level_note',
                   'admin_level_conflict', 'blocking_conflict', 'evidence',
                   'state_hint_source']
    unmatched_fields = ['entity_key', 'name', 'source_table', 'country', 'state',
                        'status', 'candidate_count', 'best_score', 'margin']
    save_csv(out / 'links.csv', link_fields, links)
    save_csv(out / 'candidates.csv', cand_fields, candidates)
    save_csv(out / 'unresolved.csv', unmatched_fields, unresolved)
    if args.mentions:
        save_mentions_coverage(args.mentions, rows, links, out / 'question_coverage.csv')
    report = {'eligible_entities': len(rows), 'excluded': dict(excluded),
              'toposkg_candidate_subjects': len(records), 'outcomes': dict(stats),
              'geometry_mode': args.geometry, 'text_mode': args.text_mode,
              'fuzzy_cutoff': args.fuzzy_cutoff, 'nt_files': len(paths),
              'name_weight': args.name_weight, 'min_text_sim': args.min_text_sim,
              'max_candidates': args.max_candidates, 'accept_mode': args.accept_mode,
              'review_candidates_emitted': len(candidates)}
    (out / 'summary.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    print('Results:', json.dumps(report, indent=2), flush=True)
    print(f'Saved mappings and review files in {out}', flush=True)


if __name__ == '__main__':
    main()
