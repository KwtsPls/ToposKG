#!/usr/bin/env python3
"""Offline GS-QA spatial consistency auditor, sensitivity-enhanced v12 (no PostgreSQL).

Uses the GS-QA JSONL's answers/question_entities as an OBSERVED (incomplete)
feature inventory. Linked ToposKG geometries override source geometries.
Checks positive answer assertions and sound lower-bound counterexamples.
It DOES NOT assume the observed inventory is the whole source database.

Companion: 09_evaluate_gsqa_topology.py (provides optimized N-Triples geometry scan).
Requires shapely>=2; pyproj is optional for geodetic aggregation bounds.
"""
import argparse
import gzip
import csv
import hashlib
import importlib
import multiprocessing as mp
import os
import time
from functools import lru_cache
import json
import math
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

from shapely import wkt
from shapely.geometry.base import BaseGeometry
from shapely.prepared import prep
import nt_feature_ingest
try:
    from pyproj import Geod
except ImportError:
    Geod = None

# Use a normally registered, importable module so ProcessPoolExecutor can
# pickle scan_worker and import it in child processes (including spawn mode).
SCRIPT_DIR = str(Path(__file__).resolve().parent)
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)
legacy = importlib.import_module('09_evaluate_gsqa_topology')

# Per-process caches reuse parsed GEOS geometries across GS-QA questions.
# Avoid retaining extraordinarily large WKT literals indefinitely.
@lru_cache(maxsize=12000)
def _cached_geom(text):
    return legacy.parse_wkt(text)


def fast_parse_wkt(text):
    if not text:
        return None
    if not isinstance(text, str):
        text = str(text)
    if len(text) > 262144:
        return legacy.parse_wkt(text)
    return _cached_geom(text)


# A conservative parser: do not pretend arbitrary SQL can be executed locally.
TABLE_RE = re.compile(r'\bFROM\s+"?([a-z][\w]*)"?(?:\s+(?:AS\s+)?(\w+))?', re.I)
STR_FILTER = re.compile(r"\b(?:[a-z_][\w]*\.)?([a-z_][\w]*)\s*=\s*'((?:''|[^'])*)'", re.I)
NUMERIC_FILTER = re.compile(r"\b(?:[a-z_][\w]*\.)?([a-z_][\w]*)\s*=\s*(-?\d+(?:\.\d+)?)\b", re.I)
COUNT_RE = re.compile(r'\bCOUNT\s*\(', re.I)
SUM_RE = re.compile(r'\bSUM\s*\(', re.I)
ORDER_RE = re.compile(r'\bORDER\s+BY\b', re.I)
DISTINCT_RE = re.compile(r'\bDISTINCT\b', re.I)
GROUP_RE = re.compile(r'\b(?:JOIN|GROUP\s+BY|HAVING|UNION|EXCEPT|INTERSECT|OR|NOT|CASE|WHEN)\b', re.I)
UNSUPPORTED_WHERE = re.compile(r'\b(?:LIKE|ILIKE|IN|BETWEEN|IS|EXISTS|SIMILAR)\b|(?<![<>=!])(?:<=|>=|<>|!=|<|>)(?!=)', re.I)
AREA_RE = re.compile(r'\bST_Area\s*\(', re.I)
LENGTH_RE = re.compile(r'\bST_Length\s*\(', re.I)
MEASURE_RE = re.compile(r'\b(ST_Area|ST_Length)\s*\(', re.I)
GEOM_NAME = re.compile(r'(?i)\b(?:geometry|geom|wkt)\b')
KNOWN_TABLES = {'pois','lakes','parks','regions','roads','waterbodies','rivers','forests','mountains'}
GEOD = Geod(ellps='WGS84') if Geod else None

OUT_FIELDS = [
    'id','type','question','status','reason','evidence_scope','answer_fully_verified',
    'toposkg_supported','linked_anchors','linked_answer_entities','fallback_anchors',
    'source_baseline','topological_predicates','gold_rows','rows_checked',
    'supported_rows','violating_rows','unchecked_rows','catalog_table',
    'catalog_rows_examined','catalog_matches','observed_lower_bound',
    'gold_numeric','ranking_witness','link_uris','details_json','evaluation_ms','review_priority','review_flags','anchor_bbox_iou','anchor_area_ratio','missing_answer_witness',
    'nt_candidates_checked','nt_features_matching'
]


def records(path):
    with open(path, encoding='utf-8') as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


def get_table(sql):
    match = TABLE_RE.search(sql or '')
    return match.group(1).lower() if match else ''


def rows_from_question(record):
    """Emit (table, feature) from gold answer rows and annotated question anchors."""
    table = get_table(record.get('sql') or '')
    answers = record.get('answers')
    if isinstance(answers, list):
        for x in answers:
            if isinstance(x, dict) and (x.get('geometry') or x.get('geometry_wkt')) and table in KNOWN_TABLES:
                yield table, x
    raw = record.get('question_entities') or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = {}
    if not isinstance(raw, dict):
        return
    for outer in raw.values():
        if not isinstance(outer, dict):
            continue
        for name, node in outer.items():
            if name.lower() in ('poi','lake','park','region','road','river','forest','mountain','waterbody') and isinstance(node, dict):
                feat = dict(node)
                if not feat.get('geometry'):
                    feat['geometry'] = outer.get('geo_wkt') or outer.get('geometry')
                ntable = {'poi':'pois','lake':'lakes','park':'parks','region':'regions',
                          'road':'roads','river':'rivers','forest':'forests',
                          'mountain':'mountains','waterbody':'waterbodies'}[name.lower()]
                if feat.get('geometry'):
                    yield ntable, feat


def feat_key(table, row):
    osm = row.get('osm_id')
    if osm not in (None, ''):
        return f'{table}:osm:{osm}'
    local = row.get('id')
    if local not in (None, ''):
        return f'{table}:local:{local}'
    wd = row.get('wikidata')
    if wd:
        return f'{table}:wd:{wd}'
    src = str(row.get('geometry') or row.get('geometry_wkt') or row.get('geo_wkt') or '')
    label = str(row.get('name') or row.get('poi_name') or row.get('lake_name') or '')
    return table + ':hash:' + hashlib.blake2b((src+'\0'+label).encode(), digest_size=12).hexdigest()


def parsed_geom(row):
    text = row.get('geometry') or row.get('geometry_wkt') or row.get('geo_wkt')
    return fast_parse_wkt(text)


def build_catalog(jsonl, database, additional_csv=None, rebuild=False, additional_nt=None, ontology=None):
    # Cache identity prevents accidental reuse for a different benchmark dump.
    fingerprint=[]
    nt_sources = nt_feature_ingest.parse_input_sources(additional_nt or [])
    signature_paths = [jsonl]+list(additional_csv or [])+list(nt_sources)
    if nt_sources:
        signature_paths.append(ontology)
    for name in signature_paths:
        f=Path(name).resolve()
        st=f.stat()
        fingerprint.append([str(f),st.st_size,st.st_mtime_ns])
    fingerprint=json.dumps(["sensitivity-v13-nt",fingerprint,
                            sorted((str(p),mask) for p,mask in nt_sources.items())],
                           sort_keys=True)
    db = sqlite3.connect(database)
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA synchronous=NORMAL')
    db.execute('PRAGMA cache_size=-131072')
    db.execute('PRAGMA temp_store=MEMORY')
    db.execute('PRAGMA mmap_size=268435456')
    db.execute('''CREATE TABLE IF NOT EXISTS features (
        id INTEGER PRIMARY KEY, feature_key TEXT UNIQUE NOT NULL,
        table_name TEXT NOT NULL, geometry TEXT NOT NULL, attrs TEXT NOT NULL
    )''')
    db.execute('''CREATE VIRTUAL TABLE IF NOT EXISTS boxes USING rtree(
        id,minx,maxx,miny,maxy
    )''')
    db.execute('CREATE INDEX IF NOT EXISTS features_type ON features(table_name)')
    db.execute('CREATE TABLE IF NOT EXISTS catalog_meta (key TEXT PRIMARY KEY,value TEXT)')
    old=db.execute("SELECT value FROM catalog_meta WHERE key='fingerprint'").fetchone()
    if (old and old[0]!=fingerprint) or (old is None and db.execute('SELECT COUNT(*) FROM features').fetchone()[0]):
        print('Missing or changed input signature; rebuilding observed-feature cache',file=sys.stderr)
        rebuild=True
    if rebuild:
        db.execute('DELETE FROM boxes')
        db.execute('DELETE FROM features')
    have = db.execute('SELECT COUNT(*) FROM features').fetchone()[0]
    if have and not rebuild:
        print(f'Reusing observed-feature index ({have} records)', file=sys.stderr)
        return db
    total = inserted = duplicates = 0
    # Many identical OSM features recur in hundreds of GS-QA answer lists.
    # Deduplicate *before* costly WKT parsing or JSON serialization.
    seen = set()
    def ingest(table,row,already_parsed=None,fast_dedup=True):
        nonlocal total,inserted,duplicates
        total += 1
        key = feat_key(table,row)
        if fast_dedup and key in seen:
            duplicates += 1
            return False
        geom = already_parsed if already_parsed is not None else parsed_geom(row)
        if geom is None:
            return False
        if fast_dedup:
            seen.add(key)
        # Geometry lives in its own column: avoid duplicating huge polygon WKT
        # inside JSON attributes, reducing database size and disk I/O.
        attrs = {k: v for k, v in row.items()
                 if k not in ('geometry', 'geometry_wkt', 'geo_wkt', 'geom', 'wkt')}
        cur = db.execute('INSERT OR IGNORE INTO features(feature_key,table_name,geometry,attrs) VALUES(?,?,?,?)',
                         (key,table,geom.wkt,json.dumps(attrs,ensure_ascii=False)))
        if cur.rowcount:
            fid = cur.lastrowid
            a,b,c,d = geom.bounds
            db.execute('INSERT INTO boxes(id,minx,maxx,miny,maxy) VALUES(?,?,?,?,?)',(fid,a,c,b,d))
            inserted += 1
            if inserted % 5000 == 0:
                db.commit()
            return True
        duplicates += 1
        return False
    for n,record in enumerate(records(jsonl),1):
        for table,row in rows_from_question(record):
            ingest(table,row)
        if n%100==0:
            db.commit()
    if additional_csv:
        csv.field_size_limit(min(sys.maxsize,2**31-1))
        for path in additional_csv:
            with open(path,encoding='utf-8-sig',newline='') as f:
                for row in csv.DictReader(f):
                    table=(row.get('source_table') or row.get('table') or '').lower()
                    if table not in KNOWN_TABLES:
                        continue
                    meta=row.get('metadata_json')
                    if meta:
                        try:
                            obj=json.loads(meta)
                            if isinstance(obj,dict):
                                row=dict(obj,**row)
                        except ValueError:
                            pass
                    ingest(table,row)
    if additional_nt:
        if not ontology:
            raise ValueError('--ontology is required when using --extra-nt')
        # The NT reader uses the ontology to map original OSM tags and classes
        # to the same table names and attributes as the GS-QA JSONL catalog.
        # Keep deduplication on disk for millions of KG features.
        nt_feature_ingest.ingest_nt_to_catalog(
            additional_nt, ontology, database,
            lambda table,row,geom: ingest(table,row,geom,fast_dedup=False),
            legacy.parse_wkt,
        )
    db.execute("INSERT OR REPLACE INTO catalog_meta(key,value) VALUES('fingerprint',?)",(fingerprint,))
    db.commit()
    db.execute('PRAGMA optimize')
    db.commit()
    print(f'Observed-feature index: {inserted} unique geometries '
          f'({total} occurrences, {duplicates} duplicate records skipped)',file=sys.stderr)
    return db


# OSM attribute indexes are created once per observed-feature catalog.  They
# reduce the work of queries like amenity=cafe from all POIs to the matching
# amenity, even when the anchor is a state or the entire United States.
INDEXED_TAGS = ('amenity', 'tourism', 'leisure', 'highway',
                'waterway', 'water', 'natural', 'landuse')


def ensure_tag_indexes(db, enabled=True):
    if not enabled:
        return
    started = time.perf_counter()
    indexes = {name for (name,) in db.execute(
        "SELECT name FROM sqlite_master WHERE type='index'")}
    created = False
    for col in INDEXED_TAGS:
        name=f'gsqa_tag_{col}'
        if name not in indexes:
            db.execute(
                f"CREATE INDEX IF NOT EXISTS {name} ON features(" 
                f"table_name, lower(CAST(json_extract(attrs, '$.{col}') AS TEXT)))"
            )
            created = True
    if created:
        db.execute('ANALYZE')
        db.commit()
    print(f'Catalog tag indexes ready ({time.perf_counter()-started:.2f}s)',
          file=sys.stderr, flush=True)


def lookup_catalog(db, table, geom, restrictions=()):
    """Spatial / OSM-tag indexed candidates, with adaptive join ordering.

    For a small county, RTree first is best. For a whole state or country,
    scan the much smaller feature-type/tag index first instead of all RTree
    entries. Remaining bbox and attribute checks are exact, not approximate.
    """
    x1, y1, x2, y2 = geom.bounds
    # Large bounding boxes benefit from category-first scans, while a
    # geographically small question benefits from the RTree first.
    indexed = [(k.lower(), value.lower()) for k,value in restrictions
               if k.lower() in INDEXED_TAGS and value.isascii()]
    width, height = x2-x1, y2-y1
    large = (width >= 12 and height >= 8) or (
        bool(indexed) and width*height >= 3.0)
    params = [table]
    if large:
        best = indexed[0][0] if indexed else ''
        index = f'gsqa_tag_{best}' if best else 'features_type'
        # All catalogs built by this version have indexes; an older read-only
        # cache without the tag index still uses the existing features_type.
        if index != 'features_type':
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                              (index,)).fetchone():
                index = 'features_type'
        sql = (f'SELECT f.geometry, f.attrs FROM features AS f INDEXED BY {index} '
               'JOIN boxes AS b ON b.id=f.id WHERE f.table_name=? '
               'AND b.minx<=? AND b.maxx>=? AND b.miny<=? AND b.maxy>=?')
    else:
        sql = ('SELECT f.geometry, f.attrs FROM boxes AS b '
               'CROSS JOIN features AS f ON f.id=b.id '
               'WHERE f.table_name=? AND b.minx<=? AND b.maxx>=? '
               'AND b.miny<=? AND b.maxy>=?')
    params.extend([x2,x1,y2,y1])
    for col, val in indexed:
        # Use constant JSON path for SQLite expression-index recognition.
        sql += (f" AND lower(CAST(json_extract(f.attrs, '$.{col}') "
                f"AS TEXT))=?")
        params.append(val)
    for gw, attrs in db.execute(sql, params):
        row = json.loads(attrs)
        if not any(row.get(k) for k in ('geometry','geometry_wkt','geo_wkt','wkt')):
            row['geometry'] = gw
        yield gw, row


def inspect_sql(sql):
    calls=legacy.spatial_calls(sql)
    table=get_table(sql)
    clean=legacy.SQL_COMMENT.sub(' ',sql)
    select=re.split(r'\bFROM\b',clean,maxsplit=1,flags=re.I)[0]
    aggreg='count' if COUNT_RE.search(select) else 'sum' if SUM_RE.search(select) else 'ranking' if ORDER_RE.search(clean) and re.search(r'\bLIMIT\s+\d+',clean,re.I) else 'rows'
    measure='area' if AREA_RE.search(select if aggreg=='sum' else clean) else 'length' if LENGTH_RE.search(select if aggreg=='sum' else clean) else ''
    restrictions=[]
    for col,val in STR_FILTER.findall(clean):
        restrictions.append((col,val.replace("''", "'")))
    # Numeric equality filters also affect counts, so we must not ignore them.
    for col,val in NUMERIC_FILTER.findall(clean):
        restrictions.append((col,val))
    where=re.split(r'\bWHERE\b',clean,maxsplit=1,flags=re.I)
    where=where[1].split(';',1)[0] if len(where)>1 else ''
    # Reject unsupported conditional SQL rather than counting irrelevant features.
    if UNSUPPORTED_WHERE.search(where):
        return calls,table,aggreg,measure,restrictions,'unsupported_where_comparison'
    if GROUP_RE.search(clean) or DISTINCT_RE.search(select):
        return calls,table,aggreg,measure,restrictions,'complex_sql'
    if not calls:
        return calls,table,aggreg,measure,restrictions,'no_spatial_predicate'
    if any(args is None or len(args)!=2 for _,args in calls):
        return calls,table,aggreg,measure,restrictions,'unsupported_spatial_arguments'
    if not table:
        return calls,table,aggreg,measure,restrictions,'no_base_table'
    if aggreg=='sum':
        # Only a direct un-clipped SUM(ST_Area/Length(geom)) can be used as a lower bound.
        if not measure or re.search(r'\bST_Intersection\s*\(',select,re.I):
            return calls,table,aggreg,measure,restrictions,'unsupported_sum_expression'
    return calls,table,aggreg,measure,restrictions,''


def checks_equalities(row,restrictions):
    for name,value in restrictions:
        actual=row.get(name)
        if actual is None or str(actual).casefold()!=value.casefold():
            return False
    return True


def select_geom(obj,kg_wkts,links,source_index=None,unsafe_uris=None):
    """Prefer mapped ToposKG geometry for any linked entity (not just the anchor)."""
    uri=legacy.source_linked_uri(obj,links)
    src=parsed_geom(obj)
    # Catalog entities loaded directly from ToposKG NT already carry their
    # authoritative KG URI and WKT. They must count as KG evidence even when
    # no separate GS-QA <-> ToposKG mapping exists for this feature.
    if isinstance(obj,dict) and obj.get('toposkg_uri') and src is not None:
        return src, obj['toposkg_uri']
    # Geometry-repaired links with incompatible Wikidata IDs cannot be used
    # as unconditional identity matches. Only substitute when the exact GS-QA
    # geometry appears in the verified source-to-resource geometry index.
    if uri and unsafe_uris and uri in unsafe_uris:
        verified=(source_index or {}).get(legacy.norm_wkt(src.wkt if src else ''),set())
        if uri not in verified:
            uri=None
    if uri:
        candidate=legacy.choose_wkt(kg_wkts.get(uri,()), src.wkt if src else '')
        if candidate is not None:
            return candidate,uri
    return src,None


# Precompute and reuse the GEOS prepared spatial indexes across questions
# hitting the same county/state. Keep large WKT geometries in a SMALL
# bounded cache to avoid high RSS in many worker processes.
@lru_cache(maxsize=384)
def _prepared_small_wkt(text):
    geom=fast_parse_wkt(text)
    return (geom,prep(geom)) if geom is not None else (None,None)


@lru_cache(maxsize=24)
def _prepared_large_wkt(text):
    geom=fast_parse_wkt(text)
    return (geom,prep(geom)) if geom is not None else (None,None)


def prepared_anchor_wkt(text):
    if len(text)>262144:
        return _prepared_large_wkt(text)
    return _prepared_small_wkt(text)


# Each plan is compiled ONCE per question; its anchor is prepared for rapid
# spatial testing against hundreds or thousands of candidate geometries.
# The inverse transformations are topologically exact (not approximations).
INVERT = {
    'contains': 'within', 'within': 'contains',
    'intersects': 'intersects', 'disjoint': 'disjoint',
    'touches': 'touches', 'overlaps': 'overlaps',
    'crosses': 'crosses', 'equals': 'equals',
    'covers': 'covered_by', 'coveredby': 'covers',
}


def compile_predicates(calls, anchors):
    by_original = defaultdict(list)
    for a in anchors:
        by_original[legacy.norm_wkt(a['original_wkt'])].append(a['wkt'])
    plan=[]
    for operator, args in calls:
        if len(args)!=2:
            return None
        operands=[]
        for expr in args:
            clean=legacy.remove_casts(expr)
            if legacy.GEOM_COL.fullmatch(clean):
                operands.append(('feature',None))
            else:
                match=legacy.CONST_RE.fullmatch(clean)
                if not match:
                    return None
                original=match.group(1).replace("''", "'")
                matches=by_original.get(legacy.norm_wkt(original),[])
                wkt_text=matches[0] if len(matches)==1 else original
                geometry,prepared=prepared_anchor_wkt(wkt_text)
                if geometry is None:
                    return None
                operands.append(('anchor',(geometry,prepared)))
        if [x[0] for x in operands] not in (["feature","anchor"],
                                              ["anchor","feature"]):
            return None
        anchor,prepared=next(x[1] for x in operands if x[0]=='anchor')
        feature_left=operands[0][0]=='feature'
        method=INVERT[operator] if feature_left else legacy.OPERATORS[operator]
        # Shapely's prepared objects have no covered_by or equals method.
        function=getattr(prepared,method,None)
        plan.append((function, anchor, operator, feature_left))
    return plan


def check_compiled(geom, plan):
    if geom is None or plan is None:
        return None
    try:
        for function,anchor,operator,feature_left in plan:
            if function is not None:
                matched=function(geom)
            elif feature_left:
                # A feature relation can be evaluated directly when the
                # inverse has no prepared implementation (e.g. covers).
                matched=getattr(geom,legacy.OPERATORS[operator])(anchor)
            else:
                matched=getattr(anchor,legacy.OPERATORS[operator])(geom)
            if not matched:
                return False
        return True
    except Exception:
        return None


# More sensitive auditing adds *new witnesses*, not a preference for any label.
# BBox checks are cheap triage signals, not evidence that the benchmark answer is false.
STRONG_CONTAINMENT_RE = re.compile(
    r'\b(?:entirely|completely|fully)\s+(?:within|inside|contained\s+(?:in|within|by))\b',
    re.I
)


def anchor_shape_diagnostics(anchors, threshold=0.85):
    flags = []
    lowest_bbox_iou = None
    lowest_area_ratio = None
    for a in anchors:
        if not a.get('uri') or a.get('source') == 'gsqa':
            continue
        old = fast_parse_wkt(a.get('original_wkt'))
        new = fast_parse_wkt(a.get('wkt'))
        if old is None or new is None or old.is_empty or new.is_empty:
            continue
        if old.geom_type not in ('Polygon', 'MultiPolygon') or new.geom_type not in ('Polygon', 'MultiPolygon'):
            continue
        x0,y0,x1,y1 = old.bounds
        X0,Y0,X1,Y1 = new.bounds
        w = max(0, min(x1,X1)-max(x0,X0))
        h = max(0, min(y1,Y1)-max(y0,Y0))
        inter = w*h
        area_a = max(0,x1-x0)*max(0,y1-y0)
        area_b = max(0,X1-X0)*max(0,Y1-Y0)
        union = area_a+area_b-inter
        bbox_iou = inter/union if union else 1.0
        large = max(old.area,new.area)
        small = min(old.area,new.area)
        area_ratio = small/large if large else 1.0
        lowest_bbox_iou = bbox_iou if lowest_bbox_iou is None else min(lowest_bbox_iou,bbox_iou)
        lowest_area_ratio = area_ratio if lowest_area_ratio is None else min(lowest_area_ratio,area_ratio)
        if bbox_iou < threshold or area_ratio < threshold:
            flags.append('boundary_shape_disagreement')
    return sorted(set(flags)),lowest_bbox_iou,lowest_area_ratio


def has_complete_rowset_sql(sql):
    # A plain SELECT * over one table with a WHERE predicate, without any
    # LIMIT/OFFSET/DISTINCT/aggregate, is intended to return its complete set.
    head = re.split(r'\bFROM\b',sql,maxsplit=1,flags=re.I)[0]
    return (bool(re.search(r'\bSELECT\s+(?:[a-z_][\w]*\.)?\*\s*$',head,re.I))
            and not re.search(r'\b(?:LIMIT|OFFSET|FETCH|DISTINCT|GROUP\s+BY|HAVING|ORDER\s+BY)\b',sql,re.I))


def feature_identity(row):
    # Only stable identifiers; local IDs are scoped to a PostGIS table, but
    # this comparison always occurs inside one source table.
    if row.get('osm_id') not in (None,''):
        return ('osm',str(row['osm_id']))
    if row.get('id') not in (None,''):
        return ('local',str(row['id']))
    return None


def qualifies_strong_containment(geom, anchors):
    if geom is None:
        return None
    targets = [fast_parse_wkt(a['wkt']) for a in anchors if a.get('uri') and a.get('wkt')]
    if not targets:
        return None
    try:
        return all(geom.covered_by(target) for target in targets if target is not None)
    except Exception:
        return None


def source_anchor(anchors):
    return [dict(x,wkt=x['original_wkt'],source='gsqa') for x in anchors]


def gold_numeric(answer):
    rows=answer if isinstance(answer,list) else [answer]
    if len(rows)!=1:
        return None
    x=rows[0]
    if isinstance(x,dict):
        for key in ('count','area','length','total','sum','avg','value'):
            if key in x:
                x=x[key];break
        else:
            if len(x)==1:
                x=next(iter(x.values()))
            else:
                return None
    try:
        val=float(x)
        return val if math.isfinite(val) else None
    except (ValueError,TypeError):
        return None


def measure_shape(geom,kind,geographic):
    if not kind:
        return None
    if geographic:
        if GEOD is None:
            return None
        try:
            # pyproj.Geod.geometry_area_perimeter handles Polygon/MultiPolygon;
            # geometry_length handles curves and polygon boundaries.
            if kind=='area': return abs(GEOD.geometry_area_perimeter(geom)[0])
            return GEOD.geometry_length(geom)
        except (TypeError,ValueError):
            return None
    return geom.area if kind=='area' else geom.length


def ranking_metric(sql):
    m=ORDER_RE.search(sql)
    if not m:
        return '',False
    tail=sql[m.end():]
    # E.g. ORDER BY ST_Area(lakes.geometry::geography) DESC LIMIT 1
    m=MEASURE_RE.search(tail)
    if not m:
        return '',False
    return ('area' if m.group(1).lower()=='st_area' else 'length'),bool(re.search(r'::\s*geography',tail,re.I))


def metric_context(sql):
    # Only support simple SUM(ST_Area(geometry::geography)) / constant,
    # SUM(ST_Length(geometry::geography)) / constant.
    sel=re.split(r'\bFROM\b',sql,maxsplit=1,flags=re.I)[0]
    m=SUM_RE.search(sel)
    if not m: return None,None
    j=sel.find('(',m.start())
    content=legacy.parentheses_content(sel,j)
    if not content: return None,None
    g=MEASURE_RE.search(content)
    if not g: return None,None
    kind='area' if g.group(1).lower()=='st_area' else 'length'
    if 'ST_Intersection' in content or re.search(r'\b(?:DISTINCT|\+|\-|\*)\b',content,re.I):
        return None,None
    # Metric depends on the SQL cast and units; if no cast it uses planar CRS units.
    geographic=bool(re.search(r'::\s*geography',content,re.I))
    if not geographic and re.search(r'\bST_Transform\b',content,re.I):
        return None,None
    divisor=1.0
    after=sel[j+len(content)+2:]
    mm=re.match(r'\s*/\s*(\d+(?:\.\d+)?)',after)
    if mm: divisor=float(mm.group(1))
    return (kind,geographic,divisor),content


def run_question(q,links,kg_wkts,source_index,db,args,unsafe_uris):
    sql=q.get('sql') or ''
    calls,table,aggregation,measure,filters,error=inspect_sql(sql)
    rewritten,params,anchors,linked,fallback,missing,uris,warnings=legacy.rewrite_sql(
        q,links,source_index,kg_wkts)
    # Guard against treating conflicting Wikidata links as owl:sameAs.
    for a in anchors:
        if a['uri'] in unsafe_uris:
            verified=source_index.get(legacy.norm_wkt(a['original_wkt']),set())
            if a['uri'] not in verified:
                a['source']='gsqa'
                a['wkt']=a['original_wkt']
                uris.discard(a['uri'])
                a['uri']=None
                linked-=1
                fallback+=1
                warnings.append('quarantined_wikidata_link_without_source_geometry')
    source=source_anchor(anchors)
    prepared_plan=compile_predicates(calls,anchors)
    baseline_plan=compile_predicates(calls,source)
    result={k:'' for k in OUT_FIELDS}
    result.update(id=q.get('id'),type=q.get('type',''),question=q.get('question',''),
                  status='unverifiable',reason=error or 'not_enough_evidence',
                  evidence_scope='none',answer_fully_verified=0,
                  toposkg_supported=int(linked>0),linked_anchors=linked,
                  linked_answer_entities=0,fallback_anchors=fallback,
                  source_baseline='',topological_predicates='|'.join(sorted(set(op for op,_ in calls))),
                  gold_rows=len(q['answers']) if isinstance(q.get('answers'),list) else 0,
                  rows_checked=0,supported_rows=0,violating_rows=0,unchecked_rows=0,
                  catalog_table=table,catalog_rows_examined=0,catalog_matches=0,
                  nt_candidates_checked=0,nt_features_matching=0,
                  link_uris='|'.join(sorted(uris)))
    result.update(review_priority='none',review_flags='',anchor_bbox_iou='',anchor_area_ratio='',missing_answer_witness='')
    review_flags=set()
    if args.sensitivity == 'high':
        triage, bbox_iou, area_ratio = anchor_shape_diagnostics(anchors,args.boundary_diagnostic_threshold)
        review_flags.update(triage)
        result['anchor_bbox_iou'] = round(bbox_iou,5) if bbox_iou is not None else ''
        result['anchor_area_ratio'] = round(area_ratio,5) if area_ratio is not None else ''
    detail={'warnings':warnings,'unsupported':error,'aggregation':aggregation,
            'geometry_fallback':fallback,'missing_linked_geometries':missing,
            'linked_spatial_assertion_examples':[]}
    if error:
        result['details_json']=json.dumps(detail,ensure_ascii=False)
        return result
    # Every binary spatial operator must have exactly one feature operand and
    # an explicit anchor; no incorrect automatic assumptions for spatial joins.
    for op,ops in calls:
        if not any(legacy.GEOM_COL.fullmatch(legacy.remove_casts(a)) for a in ops):
            detail['unsupported']='no_feature_geometry_operand'
            result['reason']='no_feature_geometry_operand'
            result['details_json']=json.dumps(detail)
            return result
        if not any(legacy.CONST_RE.fullmatch(legacy.remove_casts(a)) for a in ops):
            detail['unsupported']='no_wkt_anchor_operand'
            result['reason']='no_wkt_anchor_operand'
            result['details_json']=json.dumps(detail)
            return result
    answers=q.get('answers') if isinstance(q.get('answers'),list) else []
    goldrows=[row for row in answers if isinstance(row,dict) and parsed_geom(row) is not None]
    # Validate the actual gold answer features, even when SQL has ORDER BY, MAX etc.
    if goldrows:
        successes=failures=unchecked=baseline_bad=0
        examples=[]
        for row in goldrows:
            geom,uri=select_geom(row,kg_wkts,links,source_index,unsafe_uris)
            result['linked_answer_entities']+=int(uri is not None)
            if uri: uris.add(uri)
            verdict=check_compiled(geom,prepared_plan)
            base=check_compiled(parsed_geom(row),baseline_plan)
            baseline_bad+=int(base is False)
            if verdict is True:
                successes+=1
            elif verdict is False:
                failures+=1
                if len(examples)<12:
                    examples.append({'id':row.get('id'),'osm_id':row.get('osm_id'),
                                     'name':next((v for k,v in row.items() if k.endswith('_name')),None),
                                     'source_relation':base,'toposkg_relation':False,
                                     'toposkg_row_uri':uri})
            else:
                unchecked+=1
        result.update(rows_checked=successes+failures,supported_rows=successes,
                      violating_rows=failures,unchecked_rows=unchecked,
                      source_baseline='failed' if baseline_bad else 'passed')
        detail['linked_spatial_assertion_examples']=examples
        if args.sensitivity == 'high' and STRONG_CONTAINMENT_RE.search(q.get('question') or '') and linked > 0:
            semantic_bad=[]
            for row in goldrows:
                geom, _ = select_geom(row,kg_wkts,links,source_index,unsafe_uris)
                is_inside = qualifies_strong_containment(geom,anchors)
                if is_inside is False:
                    semantic_bad.append({'osm_id':row.get('osm_id'),'id':row.get('id')})
            if semantic_bad:
                review_flags.add('explicit_containment_language_contradicted')
                detail['semantic_containment_witnesses']=semantic_bad[:5]
                result.update(status='inconsistent',reason='gold_feature_violates_explicit_full_containment',
                              evidence_scope='explicit_semantic_necessary_condition')
        if failures:
            result.update(status='inconsistent',reason='gold_answer_feature_violates_spatial_predicate',
                          evidence_scope='necessary_condition')
        elif successes and not unchecked:
            result.update(status='consistent',reason='all_returned_entities_satisfy_spatial_predicate',
                          evidence_scope='returned_assertions_only')
        elif unchecked:
            result.update(status='unverifiable',reason='cannot_check_all_returned_features',
                          evidence_scope='returned_assertions_only')
        if result['status']=='inconsistent':
            result['review_flags']='|'.join(sorted(review_flags))
            result['review_priority']='high'
            result['link_uris']='|'.join(sorted(uris))
            result['toposkg_supported']=int(bool(linked or result['linked_answer_entities']))
            result['details_json']=json.dumps(detail,ensure_ascii=False)
            return result
    # Replay the spatial WHERE filter over every observed feature in all the
    # original GS-QA question JSONL records, with SQLite RTree bbox pruning.
    anchor_geoms=[fast_parse_wkt(a['wkt']) for a in anchors]
    valid_anchors=[g for g in anchor_geoms if g is not None]
    observed=[]
    new_answer_witness=None
    gold_ids = {x for row in goldrows if (x:=feature_identity(row)) is not None}
    check_complete_rows = (args.sensitivity == 'high' and aggregation=='rows'
                           and has_complete_rowset_sql(sql) and bool(gold_ids)
                           and (linked > 0 or result['linked_answer_entities'] > 0))
    early_limit=None
    if aggregation=='count' and not args.no_early_stop:
        _gold=gold_numeric(q.get('answers'))
        if _gold is not None and _gold >= 0:
            early_limit=math.floor(_gold)+1
    stopped_early=False
    if valid_anchors and db:
        visited=set()
        for anchor_geom in valid_anchors:
            for geo_txt,row in lookup_catalog(db,table,anchor_geom,filters):
                key=feat_key(table,row)
                if key in visited: continue
                visited.add(key)
                if not checks_equalities(row,filters): continue
                is_nt = row.get('catalog_origin') == 'toposkg_nt'
                if is_nt:
                    result['nt_candidates_checked'] += 1
                # NT features already have their own geometry and resource URI.
                # Previously these were not recognized as ToposKG evidence
                # unless they independently matched a GS-QA link.
                geom,uri=select_geom(row,kg_wkts,links,source_index,unsafe_uris)
                if is_nt:
                    uri = row.get('toposkg_uri') or uri
                if uri and len(uris) < 64:
                    uris.add(uri)
                result['catalog_rows_examined']+=1
                if geom is None: continue
                qualifies=check_compiled(geom,prepared_plan)
                if qualifies is True:
                    if is_nt:
                        result['nt_features_matching'] += 1
                    observed.append((geom,row,uri))
                    if check_complete_rows and new_answer_witness is None:
                        identity=feature_identity(row)
                        if identity is not None and identity not in gold_ids:
                            # A feature evidenced in another GS-QA record now
                            # satisfies this question's WHERE predicate but is
                            # absent from its complete SELECT * answer list.
                            base=check_compiled(parsed_geom(row),baseline_plan)
                            new_answer_witness={
                                'identity_kind':identity[0], 'identity':identity[1],
                                'source_predicate':base, 'toposkg_predicate':True,
                                'toposkg_entity_uri':uri,
                                'link_replaced_anchor':bool(linked),
                                'osm_name':next((v for k,v in row.items() if k.endswith('_name')),None),
                            }
                            # Complete rowsets need only one counterexample.
                            # No gold rows are fabricated from the observed pool.
                            break
                    if early_limit is not None and len(observed)>=early_limit:
                        stopped_early=True
                        break
            if stopped_early:
                break
    detail['catalog_scan_early_stopped']=stopped_early
    detail['nt_candidates_checked'] = result['nt_candidates_checked']
    detail['nt_features_matching'] = result['nt_features_matching']
    if new_answer_witness:
        detail['missing_answer_witness']=new_answer_witness
        result['missing_answer_witness']=json.dumps(new_answer_witness,ensure_ascii=False)
        # High sensitivity checks omitted results only for complete SELECT *
        # SQL and only with a mapped ToposKG anchor/answer geometry.
        result.update(status='inconsistent',reason='observed_qualifying_feature_missing_from_gold',
                      evidence_scope='observed_rowset_counterexample')
    result['catalog_matches']=len(observed)
    result['link_uris']='|'.join(sorted(uris))
    result['toposkg_supported']=int(bool(linked or result['linked_answer_entities'] or any(x[2] for x in observed)))
    # A negative completeness result is only sound if a known matching feature
    # contradicts a gold upper bound (COUNT or SUM of nonnegative measures).
    if aggregation=='count':
        gold=gold_numeric(q.get('answers'))
        result['gold_numeric']=gold if gold is not None else ''
        result['observed_lower_bound']=len(observed)
        if gold is not None and len(observed)>gold:
            result.update(status='inconsistent',reason='observed_count_exceeds_published_count',
                          evidence_scope='lower_bound_counterexample')
        elif not goldrows:
            result.update(status='unverifiable',reason='count_needs_complete_feature_inventory',
                          evidence_scope='observed_lower_bound')
    elif aggregation=='sum':
        gold=gold_numeric(q.get('answers'))
        result['gold_numeric']=gold if gold is not None else ''
        config,expression=metric_context(sql)
        if config and gold is not None:
            kind,geographic,divisor=config
            values=[measure_shape(g,kind,geographic) for g,_,_ in observed]
            if values and all(v is not None and math.isfinite(v) for v in values):
                lower=sum(values)/divisor
                result['observed_lower_bound']=round(lower,8)
                if lower>gold+max(args.abs_tol,abs(gold)*args.rel_tol):
                    result.update(status='inconsistent',reason='observed_sum_exceeds_published_total',
                                  evidence_scope='lower_bound_counterexample')
                elif not goldrows:
                    result.update(status='unverifiable',reason='sum_needs_complete_feature_inventory',
                                  evidence_scope='observed_lower_bound')
            elif not goldrows:
                result['reason']='unable_to_reconstruct_sum_metric_units'
        elif not goldrows:
            result['reason']='unsupported_sum_expression_or_gold_numeric'
    elif aggregation=='ranking' and goldrows:
        kind,geographic=ranking_metric(sql)
        if kind and re.search(r'\bDESC\b',sql,re.I):
            gold_geometry,_=select_geom(goldrows[0],kg_wkts,links,source_index,unsafe_uris)
            gold_value=measure_shape(gold_geometry,kind,geographic) if gold_geometry is not None else None
            if gold_value is not None:
                best=None
                for geo,row,uri in observed:
                    value=measure_shape(geo,kind,geographic)
                    if value is None: continue
                    if value>gold_value+max(args.abs_tol,abs(gold_value)*args.rel_tol):
                        if best is None or value>best['value']:
                            best={'id':row.get('id'),'osm_id':row.get('osm_id'),
                                  'value':round(value,5),'gold_value':round(gold_value,5),
                                  'name':next((v for k,v in row.items() if k.endswith('_name')),None)}
                if best:
                    result.update(status='inconsistent',reason='observed_higher_ranked_feature',
                                  evidence_scope='ranking_counterexample',ranking_witness=json.dumps(best))
    elif not goldrows and not result['reason']:
        result['reason']='no_geometries_in_published_answer'
    if result['status']=='consistent':
        # We have checked spatial membership, NOT full aggregate or ranking truth.
        result['answer_fully_verified']=0
        if args.sensitivity == 'high' and aggregation in ('count','sum','ranking'):
            review_flags.add('answer_completeness_not_established')
    result['review_flags']='|'.join(sorted(review_flags))
    if result['status']=='inconsistent':
        result['review_priority']='high'
    elif review_flags:
        result['review_priority']='review'
    result['details_json']=json.dumps(detail,ensure_ascii=False)
    return result



# Each worker opens its own read-only SQLite connection. Questions are passed
# as byte offsets rather than huge answer-list dictionaries over IPC.
_WORKER = {}


def _init_question_worker(jsonl, catalog_cache, links, wkts, source_index,
                          unsafe_uris, eval_args, sqlite_cache_mb):
    db = sqlite3.connect(f'file:{Path(catalog_cache).resolve().as_posix()}?mode=ro',
                         uri=True, timeout=60)
    db.execute('PRAGMA query_only=ON')
    db.execute(f'PRAGMA cache_size=-{sqlite_cache_mb * 1024}')
    db.execute('PRAGMA mmap_size=268435456')
    _WORKER.update(file=open(jsonl,'rb'), db=db, links=links, wkts=wkts,
                   source_index=source_index, unsafe_uris=unsafe_uris,
                   eval_args=eval_args)


def _run_question_offset(offset):
    file = _WORKER['file']
    file.seek(offset)
    q = json.loads(file.readline())
    started = time.perf_counter()
    result = run_question(q, _WORKER['links'], _WORKER['wkts'],
                          _WORKER['source_index'], _WORKER['db'],
                          _WORKER['eval_args'], _WORKER['unsafe_uris'])
    result['evaluation_ms'] = round((time.perf_counter() - started) * 1000, 2)
    return result


def _question_offsets(path, ids):
    with open(path, 'rb') as f:
        while True:
            offset = f.tell()
            line = f.readline()
            if not line:
                break
            if not line.strip():
                continue
            if ids is None:
                yield offset
            else:
                # Only 2,800 GS-QA lines: decode once in the coordinator
                # without sending huge answers over the process queue.
                record = json.loads(line)
                if str(record.get('id', '')).strip() in ids:
                    yield offset


def log_question(row, completed, expected, counts, elapsed, text_limit=60):
    """Coordinator-only logging: no interleaved output from workers."""
    progress = f'{completed}/{expected}' if expected is not None else str(completed)
    question = ' '.join(str(row.get('question') or '').split())
    if text_limit > 0 and len(question) > text_limit:
        question = question[:max(0, text_limit - 3)] + '...'
    if text_limit <= 0:
        question = ''

    details = (
        f"id={row['id']} type={row['type']} status={row['status']} "
        f"reason={row['reason']} | KG={row['toposkg_supported']} "
        f"linked={row['linked_anchors']}+{row['linked_answer_entities']} "
        f"fallback={row['fallback_anchors']} | "
        f"gold={row['gold_rows']} checked={row['rows_checked']} "
        f"valid={row['supported_rows']} violations={row['violating_rows']} "
        f"catalog_matches={row['catalog_matches']} NT_checked={row['nt_candidates_checked']} NT_matched={row['nt_features_matching']} review={row['review_priority']} | "
        f"question={row['evaluation_ms']}ms | "
        f"C={counts['consistent']} I={counts['inconsistent']} "
        f"U={counts['unverifiable']} | {completed / max(elapsed, 1e-6):.2f} q/s"
    )
    if question:
        details += f" | {question}"
    print(f'[{progress}] {details}', file=sys.stderr, flush=True)


def print_final_statistics(counts, evidence, reasons, by_type, total, elapsed):
    print('\n=== GS-QA question statistics ===', file=sys.stderr)
    print(f'Total: {total} | Time: {elapsed:.2f}s | '
          f'Average: {total / max(elapsed, 1e-6):.2f} q/s', file=sys.stderr)
    for status in ('consistent', 'inconsistent', 'unverifiable'):
        count = counts[status]
        percentage = 100.0 * count / max(total, 1)
        kg = evidence[(status, 1)]
        print(f'  {status:<13}: {count:>5} ({percentage:5.1f}%) '
              f'| with ToposKG evidence: {kg}', file=sys.stderr)
    print('Most common reasons:', file=sys.stderr)
    for reason, n in reasons.most_common(6):
        print(f'  {n:>5}  {reason}', file=sys.stderr)
    print('By question type (C / I / U):', file=sys.stderr)
    types = sorted({type_name for type_name, _, _ in by_type})
    for typ in types:
        vals = [sum(by_type[(typ, kg, status)] for kg in (0, 1))
                for status in ('consistent', 'inconsistent', 'unverifiable')]
        kg_count = sum(by_type[(typ, 1, status)]
                       for status in ('consistent', 'inconsistent', 'unverifiable'))
        print(f'  {typ:<25} {sum(vals):>4} | '
              f'{vals[0]:>3} / {vals[1]:>3} / {vals[2]:>3} | '
              f'KG={kg_count}', file=sys.stderr)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('questions_jsonl')
    p.add_argument('--links',required=True)
    p.add_argument('--nt',nargs='+',type=Path)
    p.add_argument('--entities',help='Source entity CSV for WKT -> ToposKG linkage')
    p.add_argument('--ids-csv',help='Questions subset CSV with id column')
    p.add_argument('--extra-features',nargs='+',help='Optional GS-QA features CSV; builds a larger feature inventory')
    p.add_argument('--extra-nt', action='append', metavar='TABLE:PATH',
                   help='Read ToposKG N-Triples as additional catalog features. '
                        'TABLE is auto, pois, lakes, parks, regions, roads, '
                        'waterbodies, rivers, forests, or mountains. Repeatable.')
    p.add_argument('--ontology', default='toposkg_ontology.ttl',
                   help='ToposKG ontology TTL (required for --extra-nt OSM tag mapping)')
    p.add_argument('--catalog-cache',default='gsqa_observed_features.sqlite')
    p.add_argument('--geometry-cache',default='gsqa_toposkg_geom_cache.sqlite')
    p.add_argument('--rebuild-catalog',action='store_true')
    p.add_argument('--sensitivity', choices=('conservative','high'), default='high',
                   help='High: check complete SELECT * answer omissions, explicit full-containment wording, and geometry diagnostics; conservative: v11 classification rules')
    p.add_argument('--boundary-diagnostic-threshold',type=float,default=0.85,
                   help='Bounding-box IoU or relative area below this marks boundary disagreement for review; never automatically implies an incorrect answer')
    p.add_argument('--no-early-stop', action='store_true',
                   help='Exhaustively count observed features even when gold count is exceeded')
    p.add_argument('--no-tag-indexes', action='store_true',
                   help='Skip one-time SQLite indexes on OSM tag attributes')
    p.add_argument('--refresh-geometry-cache',action='store_true')
    p.add_argument('--workers',type=int,default=8,help='Workers for initial NT scans')
    p.add_argument('--question-workers',type=int,default=min(8,os.cpu_count() or 1),help='Parallel evaluation workers, default 8')
    p.add_argument('--sqlite-cache-mb',type=int,default=64,help='SQLite page cache per evaluation worker')
    p.add_argument('--batch-size',type=int,default=1,help='Question offsets per worker queue batch (1 balances uneven-cost questions)')
    p.add_argument('--preserve-order',action='store_true',
                   help='Write results in JSONL order (otherwise log results as they finish)')
    p.add_argument('--log-every',type=int,default=1,help='Log every N completed questions (default: 1; 0 disables per-question logs)')
    p.add_argument('--log-text-chars',type=int,default=60,help='Maximum question-text characters per log line (0 hides question text)')
    p.add_argument('--chunk-mb',type=int,default=512)
    p.add_argument('--rel-tol',type=float,default=1e-5)
    p.add_argument('--abs-tol',type=float,default=1e-5)
    p.add_argument('--out',default='gsqa_offline_topology.csv')
    p.add_argument('--summary',default='gsqa_offline_topology_summary.json')
    p.add_argument('--type-summary',default='gsqa_offline_by_template.csv')
    args=p.parse_args()
    if args.log_every < 0:
        p.error('--log-every must be 0 or greater')
    if args.log_text_chars < 0:
        p.error('--log-text-chars must be 0 or greater')
    total_started = time.perf_counter()
    if args.refresh_geometry_cache:
        Path(args.geometry_cache).unlink(missing_ok=True)
    by_key,uris=legacy.load_links(args.links)
    unsafe_uris=set()
    with open(args.links,encoding='utf-8-sig',newline='') as f:
        for row in csv.DictReader(f):
            if row.get('safe_for_sameas','1').strip().lower() in ('0','false'):
                unsafe_uris.add((row.get('toposkg_uri') or '').strip('<> '))
    source_index=legacy.load_source_wkt_index(args.entities,by_key)
    if unsafe_uris and not args.entities:
        print(f'WARNING: {len(unsafe_uris)} flagged links require --entities for safe WKT matching',file=sys.stderr)
    print(f'Loaded {len(uris)} ToposKG linked resources',file=sys.stderr)
    kg_wkts=legacy.lookup_geometries(uris,args.nt or [],args.workers,args.chunk_mb,args.geometry_cache)
    print(f'Found ToposKG WKT for {sum(bool(kg_wkts.get(u)) for u in uris)}/{len(uris)}',file=sys.stderr)
    nt_seconds = time.perf_counter()-total_started
    if args.extra_nt:
        if not Path(args.ontology).is_file():
            p.error(f'Ontology not found: {args.ontology}')
        try:
            nt_feature_ingest.parse_input_sources(args.extra_nt)
        except ValueError as e:
            p.error(str(e))
    db=build_catalog(args.questions_jsonl,args.catalog_cache,args.extra_features,
                     args.rebuild_catalog,args.extra_nt,args.ontology)
    ensure_tag_indexes(db, not args.no_tag_indexes)
    catalog_seconds = time.perf_counter()-total_started-nt_seconds
    print(f'Preparation: NT {nt_seconds:.2f}s; observed feature index {catalog_seconds:.2f}s',file=sys.stderr)
    ids=None
    if args.ids_csv:
        with open(args.ids_csv,encoding='utf-8-sig',newline='') as f:
            ids={str(r['id']).strip() for r in csv.DictReader(f)}
    expected = len(ids) if ids is not None else None
    total=0
    counts=Counter()
    review_priorities=Counter()
    review_reasons=Counter()
    reasons=Counter()
    evidence=Counter()
    by_type=Counter()
    nt_usage=Counter()
    # Close parent writer connection before child processes connect read-only.
    db.close()
    nworkers = max(1, args.question_workers)
    started = time.perf_counter()
    with open(args.out,'w',encoding='utf-8',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=OUT_FIELDS)
        writer.writeheader()
        if nworkers == 1:
            local_db = sqlite3.connect(args.catalog_cache)
            local_db.execute('PRAGMA query_only=ON')
            local_db.execute(f'PRAGMA cache_size=-{args.sqlite_cache_mb*1024}')
            def results():
                for q in records(args.questions_jsonl):
                    if ids is not None and str(q.get('id','')).strip() not in ids:
                        continue
                    question_started = time.perf_counter()
                    row = run_question(q,by_key,kg_wkts,source_index,local_db,args,unsafe_uris)
                    row['evaluation_ms'] = round((time.perf_counter() - question_started) * 1000, 2)
                    yield row
            iterator = results()
            pool = None
        else:
            # Use fork on Linux; spawn on platforms where fork is unavailable.
            ctx = mp.get_context('fork' if 'fork' in mp.get_all_start_methods() else 'spawn')
            pool = ctx.Pool(processes=nworkers, initializer=_init_question_worker,
                            initargs=(str(Path(args.questions_jsonl).resolve()),
                                      str(Path(args.catalog_cache).resolve()),
                                      by_key, kg_wkts, source_index, unsafe_uris,
                                      args, max(1,args.sqlite_cache_mb)))
            run_map=pool.imap if args.preserve_order else pool.imap_unordered
            iterator = run_map(_run_question_offset,
                               _question_offsets(args.questions_jsonl,ids),
                               chunksize=max(1,args.batch_size))
        try:
            for row in iterator:
                writer.writerow(row)
                total+=1
                counts[row['status']]+=1
                reasons[row['reason']]+=1
                review_priorities[row.get('review_priority') or 'none']+=1
                review_reasons.update(x for x in (row.get('review_flags') or '').split('|') if x)
                evidence[(row['status'],row['toposkg_supported'])]+=1
                by_type[(row['type'],row['toposkg_supported'],row['status'])]+=1
                if int(row['nt_candidates_checked']):
                    nt_usage['questions_with_nt_candidates'] += 1
                if int(row['nt_features_matching']):
                    nt_usage['questions_with_nt_matches'] += 1
                    nt_usage['nt_matches_total'] += int(row['nt_features_matching'])
                    nt_usage['matched_'+row['status']] += 1
                if args.log_every and total % args.log_every == 0:
                    elapsed = time.perf_counter() - started
                    log_question(row, total, expected, counts, elapsed, args.log_text_chars)
        except BaseException:
            if pool is not None:
                pool.terminate()
                pool.join()
                pool = None
            raise
        finally:
            if pool is not None:
                pool.close()
                pool.join()
            else:
                if nworkers == 1:
                    local_db.close()
    elapsed_evaluation = time.perf_counter() - started
    print_final_statistics(counts, evidence, reasons, by_type, total, elapsed_evaluation)
    print('Review priorities:',dict(review_priorities),file=sys.stderr)
    print('Review flags:',dict(review_reasons),file=sys.stderr)
    print('NT catalog question usage:',dict(nt_usage),file=sys.stderr)
    with open(args.type_summary,'w',encoding='utf-8',newline='') as f:
        writer=csv.writer(f)
        writer.writerow(['type','toposkg_supported','consistent','inconsistent','unverifiable','total'])
        for typ,kg in sorted({(x,y) for x,y,_ in by_type}):
            vals=[by_type[(typ,kg,s)] for s in ('consistent','inconsistent','unverifiable')]
            writer.writerow([typ,kg,*vals,sum(vals)])
    report={'evaluation_workers':nworkers, 'prepared_geometries':True,
            'adaptive_catalog_query':True, 'tag_indexes':not args.no_tag_indexes,
            'early_stop_on_count_contradiction':not args.no_early_stop,
            'sensitivity':args.sensitivity,'boundary_diagnostic_threshold':args.boundary_diagnostic_threshold,
            'extra_nt_sources':list(args.extra_nt or []),
            'result_order':'input' if args.preserve_order else 'completion',
            'elapsed_nt_seconds':round(nt_seconds,2),
            'elapsed_catalog_seconds':round(catalog_seconds,2),
            'elapsed_evaluation_seconds':round(time.perf_counter()-started,2),
            'elapsed_total_seconds':round(time.perf_counter()-total_started,2),
            'questions':total,'statuses':dict(counts),'reasons':dict(reasons),
            'review_priorities':dict(review_priorities),'review_flags':dict(review_reasons),
            'toposkg_evidence':{f'{status}_kg_{ind}':n for (status,ind),n in evidence.items()},
            'nt_question_usage': dict(nt_usage),
            'caveat':'High sensitivity does not force inconsistent labels. Boundary shape disagreement and answer completeness warnings are diagnostics only. Consistent=returned spatial assertions validated; does not prove ranking or total answer completeness. Observed index is not guaranteed complete. Inconsistent can be a necessary-condition or lower-bound counterexample. Source-only evidence is not independent validation.'}
    Path(args.summary).write_text(json.dumps(report,indent=2),encoding='utf-8')
    print(json.dumps(report,indent=2))
    print('Saved',args.out,args.summary,args.type_summary)

if __name__=='__main__':
    main()
