#!/usr/bin/env python3
"""Normalize three county KGs and generate reproducible missing/overlap scenarios."""
import argparse
from collections import Counter, defaultdict
import csv
import logging
import math
from pathlib import Path
import random
import os
import time
import shutil
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

import numpy as np

import shapely as sh
from shapely.strtree import STRtree
from shapely.errors import GEOSException
from rdflib import RDF, URIRef

from benchmark_common import *


def parallel_map(fn, items, workers):
    if workers == 1:
        return list(map(fn, items))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(fn, items))


# State lookups repeat for thousands of counties.
_original_state_code = state_code


@lru_cache(maxsize=4096)
def state_code(value):
    # GADM sometimes concatenates words in administrative names.
    if norm(value).replace(' ', '') == 'districtofcolumbia':
        return '11'
    return _original_state_code(value)


def parse_geometry(eid, values, assume_lonlat):
    """Same CRS/range/antimeridian checks as benchmark_common.geometry,
    but avoid constructing Python tuples for every polygon vertex."""
    if not values:
        return None
    if len(values) != 1:
        raise ValueError(f'{eid}: multiple geometry literals')
    text = str(values[0]).strip()
    crs = CRS
    if text.startswith('<'):
        crs, text = text[1:].split('>', 1)
    if crs != CRS and not (crs == EPSG and assume_lonlat):
        raise ValueError(f'{eid}: unsupported/ambiguous CRS {crs}; reproject or explicitly assert EPSG:4326 lon/lat')
    g = sh.from_wkt(text.strip())
    if not g.is_empty:
        x0, y0, x1, y1 = g.bounds
        if not (-180.000001 <= x0 <= x1 <= 180.000001 and -90.000001 <= y0 <= y1 <= 90.000001):
            raise ValueError(f'{eid}: unexpected lon/lat bounds {g.bounds}')
        if g.geom_type in ('Polygon', 'MultiPolygon'):
            rings = sh.get_rings(sh.get_parts(g))
            coords, indices = sh.get_coordinates(rings, return_index=True)
            if np.any((np.abs(np.diff(coords[:, 0])) > 180) & (indices[1:] == indices[:-1])):
                raise ValueError(f'{eid}: unsplit antimeridian segment; split/wrap before planar repair')
    return g


def read_geometries(graph, entities, cfg, workers, name):
    # RDFLib lookups stay on the main thread; GEOS work runs on workers.
    direct = cfg.get('wkt_predicate')
    direct = URIRef(direct) if direct else None
    has, wkt = URIRef(HAS), URIRef(WKT)
    assume = cfg.get('assume_epsg4326_lonlat', False)
    def decode(job):
        e, values = job
        return parse_geometry(str(e), values, assume)
    results = {}
    batch_size = max(64, workers * 8)
    logging.info('%s: decoding %d county geometries', name, len(entities))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for start in range(0, len(entities), batch_size):
            batch = entities[start:start+batch_size]
            jobs = [(e, list(graph.objects(e, direct)) if direct else
                     [v for node in graph.objects(e, has) for v in graph.objects(node, wkt)]) for e in batch]
            results.update(zip(batch, pool.map(decode, jobs)))
            if start == 0 or (start // batch_size) % 8 == 0 or start + batch_size >= len(entities):
                logging.info('%s: decoded %d/%d counties', name, len(results), len(entities))
    return results


def get(graph, e, predicate):
    return str(graph.value(e, URIRef(predicate)) or '') if predicate else ''


def repair_invalid_polygon(g):
    """Try independent validity repairs on the original input, never on failed output."""
    attempts = [
        ('make_valid_linework', lambda: sh.make_valid(g)),
        ('make_valid_structure', lambda: sh.make_valid(g, method='structure', keep_collapsed=False)),
        ('buffer_0', lambda: g.buffer(0)),
    ]
    errors = []
    for method, repair in attempts:
        try:
            result = polygonal(repair())
            if usable(result) and math.isfinite(result.area) and result.area > 0:
                return result, method, errors
            errors.append(f'{method}: empty, invalid or non-polygonal result')
        except (GEOSException, ValueError, TypeError, NotImplementedError) as exc:
            errors.append(f'{method}: {type(exc).__name__}: {exc}')
    return None, '', errors


def normalize_source(name, cfg, state_reference=None, fix_invalid=False, validity_audit=None, skip_unrecoverable=False, workers=1):
    started = time.perf_counter()
    graph = load_graph(cfg['file'])
    classes = cfg['county_class']
    if isinstance(classes, str):
        classes = [classes]
    entities = sorted({e for cls in classes for e in graph.subjects(RDF.type, URIRef(cls))}, key=str)
    if not entities:
        raise ValueError(f'{name}: no selected counties; run inspect and configure county_class')
    logging.info('%s: RDF loaded in %.1fs; %d selected counties', name, time.perf_counter()-started, len(entities))
    geometries = read_geometries(graph, entities, cfg, workers, name)
    state_map = {}
    if cfg.get('state_csv'):
        with open(cfg['state_csv'], newline='', encoding='utf-8-sig') as f:
            state_map = {r['entity']: r['state'] for r in csv.DictReader(f)}
    by_id = defaultdict(set)
    if cfg.get('parent_id_predicate'):
        for s, o in graph.subject_objects(URIRef(cfg['parent_id_predicate'])):
            by_id[str(o)].add(s)
    ref_codes = sorted(state_reference or {})
    ref_geoms = [state_reference[c] for c in ref_codes] if state_reference else []
    ref_tree = STRtree(ref_geoms) if ref_geoms else None
    rows, issues = {}, []
    for i, e in enumerate(entities, 1):
        if i % 250 == 0 or i == len(entities):
            logging.info('%s: normalizing county %d/%d', name, i, len(entities))
        eid = str(e)
        g = geometries.pop(e)
        if g is None or g.is_empty or g.geom_type not in ('Polygon', 'MultiPolygon'):
            kind = 'missing' if g is None else ('empty' if g.is_empty else g.geom_type)
            if skip_unrecoverable:
                issues.append(dict(entity=eid, name=get(graph, e, cfg.get('name_predicate')),
                                   reason=f'unrecoverable_geometry: {kind}'))
                logging.warning('%s: excluding %s (%s)', name, eid, kind)
                continue
            raise ValueError(f'{name}: {kind} input county {eid}; fix selection/source before generation')
        if not g.is_valid:
            reason = sh.is_valid_reason(g)
            if not fix_invalid:
                raise ValueError(f'{name}: invalid polygon {eid}: {reason}; '
                                 'use --fix-invalid-geometries to explicitly normalize invalid polygons')
            original_type, original_area = g.geom_type, g.area
            logging.warning('%s: repairing invalid county %s (%s)', name, eid, reason)
            g, method, errors = repair_invalid_polygon(g)
            for error in errors:
                logging.warning('%s: %s: %s', name, eid, error)
            change = (abs(g.area - original_area) / original_area
                      if g is not None and original_area > 0 else None)
            if validity_audit is not None:
                validity_audit.append(dict(entity=eid, reason=reason,
                    original_type=original_type, repaired_type=g.geom_type if g is not None else '',
                    original_area_deg2=original_area, repaired_area_deg2=g.area if g is not None else None,
                    relative_area_change=change, method=method,
                    status='repaired' if g is not None else ('excluded' if skip_unrecoverable else 'failed'),
                    failed_attempts=' | '.join(errors)))
            if g is None:
                if skip_unrecoverable:
                    issues.append(dict(entity=eid, name=get(graph, e, cfg.get('name_predicate')),
                                       reason=f'unrecoverable_geometry: {reason}'))
                    logging.warning('%s: excluding unrecoverable county %s (%s)', name, eid, reason)
                    continue
                raise ValueError(f'{name}: all validity repairs failed for {eid}: {reason}; '
                                 + ' | '.join(errors))
            logging.warning('%s: normalized invalid county %s via %s; %s -> %s, area %.12g -> %.12g deg2',
                            name, eid, method, original_type, g.geom_type, original_area, g.area)
        fips = get(graph, e, cfg.get('fips_predicate'))
        if fips and not (len(fips) == 5 and fips.isdigit()):
            raise ValueError(f'{name}: invalid FIPS {fips} for {eid}')
        county = get(graph, e, cfg.get('name_predicate'))
        wiki = get(graph, e, cfg.get('wiki_predicate', WIKI))
        if wiki and not wiki.startswith(('http://', 'https://')):
            wiki = ''
        if not county:
            county = local(e).split(',')[0].replace('_', ' ')
        # The us-atlas name field omits county type. Retain 'city' if encoded by its URI/description.
        desc = norm(get(graph, e, cfg.get('description_predicate')))
        uri_county = norm(local(e).split(',')[0])
        if (desc in ('city', 'independent city') or uri_county.endswith(' city')) and not norm(county).endswith(' city'):
            county += ' city'
        state, method = None, ''
        if eid in state_map:
            state, method = state_code(state_map[eid]), 'state_csv'
            if not state:
                raise ValueError(f'Invalid explicit state for {eid}: {state_map[eid]}')
        if not state and fips:
            state, method = state_code(fips[:2]), 'fips'
        if not state and cfg.get('state_predicate'):
            state, method = state_code(get(graph, e, cfg['state_predicate'])), 'state_predicate'
        if not state and cfg.get('parent_predicate'):
            raw = graph.value(e, URIRef(cfg['parent_predicate']))
            if raw is not None:
                parent = raw if isinstance(raw, URIRef) else None
                matches = by_id.get(str(raw), set())
                if parent is None and len(matches) == 1:
                    parent = next(iter(matches))
                state = state_code(get(graph, parent, cfg.get('parent_name_predicate') or cfg.get('name_predicate')) if parent else raw)
                state = state or state_code(local(parent if parent else raw))
                method = 'parent'
        if not state and ',' in local(e):
            state, method = state_code(local(e).rsplit(',', 1)[1]), 'uri'
        if not state and wiki and ',' in local(wiki):
            state, method = state_code(local(wiki).rsplit(',', 1)[1]), 'wikipedia'
        if not state and ref_tree is not None and cfg.get('infer_state_from_atlas', False):
            candidates = [(g.intersection(ref_geoms[int(i)]).area, ref_codes[int(i)]) for i in ref_tree.query(g)]
            candidates.sort(reverse=True)
            if candidates and candidates[0][0] / g.area > 0.5 and (len(candidates) == 1 or candidates[0][0] > candidates[1][0]):
                state, method = candidates[0][1], 'atlas_majority_area'
        if not state:
            issues.append(dict(entity=eid, name=county, reason='unresolved_state'))
            continue
        if fips and state != fips[:2]:
            raise ValueError(f'{name}: conflicting FIPS/state for {eid}')
        if cfg.get('exclude_states') and state in cfg['exclude_states']:
            issues.append(dict(entity=eid, name=county, reason='explicit_state_exclusion'))
            continue
        if eid.startswith(NS):
            raise ValueError(f'{name}: entity collides with benchmark namespace {eid}')
        rows[eid] = dict(id=eid, level='county', parent=NS+'state:'+state, geom=g,
                         key=county_key(state, county), fips=fips, wiki=wiki,
                         state=state, state_method=method, name=county)
    unresolved = [r for r in issues if r['reason'] == 'unresolved_state']
    if unresolved and not cfg.get('allow_unresolved_states', False):
        raise ValueError(f'{name}: {len(unresolved)} unresolved states (examples {unresolved[:5]}); supply state_csv or enable atlas inference')
    if not rows:
        raise ValueError(f'{name}: no counties after normalization')
    states = defaultdict(list)
    for r in rows.values():
        states[r['state']].append(r['geom'])
    graph.close()
    del graph
    logging.info('%s: unioning %d states using %d workers', name, len(states), workers)
    def make_state(item):
        code, parts = item
        t = time.perf_counter()
        result = union(parts)
        logging.info('%s: state %s union complete (%d counties, %.1fs)', name, code, len(parts), time.perf_counter()-t)
        return code, result
    for code, geom in parallel_map(make_state, sorted(states.items()), workers):
        eid = NS+'state:'+code
        rows[eid] = dict(id=eid, level='state', parent=ROOT, geom=geom, key='state:'+code)
    logging.info('%s: unioning national geometry (single GEOS operation)', name)
    rows[ROOT] = dict(id=ROOT, level='root', parent='', geom=union(r['geom'] for r in rows.values() if r['level']=='state'), key='country:usa')
    logging.info('%s: counties=%d states=%d state methods=%s excluded=%d', name, sum(r['level']=='county' for r in rows.values()), len(states), Counter(r.get('state_method') for r in rows.values() if r['level']=='county'), len(issues))
    return rows, issues


class CountyIndex:
    def __init__(self, rows):
        self.counties = sorted(e for e, r in rows.items() if r['level']=='county')
        self.geoms = [rows[e]['geom'] for e in self.counties]
        self.parents = [rows[e]['parent'] for e in self.counties]
        self.tree = STRtree(self.geoms)
        self.neighbor_cache = {}

    def neighbors(self, i):
        g = self.geoms[i]
        return sorted(int(j) for j in self.tree.query(g, predicate='touches')
                      if j != i and self.parents[j] == self.parents[i]
                      and g.boundary.intersection(self.geoms[j].boundary).length > 0)


def positive_pairs(rows, epsilon, workers=1, index=None):
    index = index or CountyIndex(rows)
    counties, geoms, tree = index.counties, index.geoms, index.tree
    logging.info('Auditing %d counties for positive-area intersections', len(counties))
    def check(i):
        g = geoms[i]
        result = []
        for j in tree.query(g, predicate='intersects'):
            j = int(j)
            if j <= i:
                continue
            # Boundary-only contacts have zero area: avoid expensive overlay.
            if not g.relate_pattern(geoms[j], 'T********'):
                continue
            a = g.intersection(geoms[j]).area
            if a > epsilon:
                result.append((counties[i], counties[j], a))
        return result
    pairs = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for i, result in enumerate(pool.map(check, range(len(counties))), 1):
            pairs.extend(result)
            if i % 250 == 0 or i == len(counties):
                logging.info('Overlap audit %d/%d counties; %d pairs so far', i, len(counties), len(pairs))
    return pairs


def make_overlap(rows, rate, seed, strength, epsilon, workers=1, index=None):
    """Same seeded selection and buffer binary search; independent candidates run in parallel."""
    index = index or CountyIndex(rows)
    counties, geoms = index.counties, index.geoms
    rng = random.Random(seed)
    indices = list(range(len(counties)))
    rng.shuffle(indices)
    count = max(1, int(math.floor(rate*len(counties)+0.5)))
    overrides, detail = {}, []
    def corrupt(job):
        i, neighbors = job
        e, g = counties[i], geoms[i]
        for j in neighbors:
            donor = geoms[j]
            goal = min(strength*g.area, 0.25*donor.area)
            if goal <= epsilon:
                continue
            lo, hi = 0.0, max(donor.bounds[2]-donor.bounds[0], donor.bounds[3]-donor.bounds[1])*2
            patch = EMPTY
            for _ in range(22):
                mid = (lo+hi)/2
                patch = polygonal(donor.intersection(g.buffer(mid)))
                if abs(patch.area-goal) <= max(epsilon*0.1,goal*0.01):
                    break
                if patch.area < goal:
                    lo = mid
                else:
                    hi = mid
            broken = polygonal(g.union(patch))
            actual = broken.intersection(donor).area
            if not usable(broken) or actual <= epsilon:
                continue
            added = broken.difference(g).area
            return e, broken, dict(entity=e, donor=counties[j], overlap_deg2=actual,
                               added_area_deg2=added, relative_added_area=added/g.area)
        return None
    logging.info('Overlap corruption seed=%d: target=%d counties, workers=%d', seed, count, workers)
    # Preserve random-number consumption and successful-candidate order.
    # Batches avoid computing expensive corruption for every county when only 10% are needed.
    with ThreadPoolExecutor(max_workers=workers) as pool:
        start = 0
        while start < len(indices) and len(overrides) < count:
            batch_size = min(max(workers*2, 1), count-len(overrides))
            batch = indices[start:start+batch_size]
            start += len(batch)
            unseen = [i for i in batch if i not in index.neighbor_cache]
            index.neighbor_cache.update(zip(unseen, pool.map(index.neighbors, unseen)))
            jobs = []
            for i in batch:
                neighbors = index.neighbor_cache[i].copy()
                rng.shuffle(neighbors)
                jobs.append((i, neighbors))
            for result in pool.map(corrupt, jobs):
                if result is None:
                    continue
                e, broken, info = result
                overrides[e] = broken
                detail.append(info)
            logging.info('Overlap seed=%d: %d/%d successful; %d candidates examined', seed, len(overrides), count, start)
    if len(overrides) != count:
        raise ValueError(f'Only {len(overrides)}/{count} counties can be corrupted with this adjacency/epsilon; reduce --overlap-rate')
    return overrides, detail


class ScenarioWriter:
    """Cache the exact normalized NT bytes; only changed WKT gets serialized again."""
    def __init__(self, source, rows, cache=True):
        self.source = Path(source)
        self.rows = rows
        self.records = None
        if cache:
            nodes = {URIRef(e+'/benchmarkGeometry').n3().encode(): e for e in rows}
            predicate = URIRef(WKT).n3().encode()
            self.records = []
            with self.source.open('rb') as f:
                for line in f:
                    # Inspect only the subject and predicate, not the potentially massive WKT.
                    end = line.find(b'>') + 1
                    entity = nodes.get(line[:end])
                    if entity is not None and line[end+1:end+1+len(predicate)] == predicate:
                        self.records.append((entity, line))
                    else:
                        self.records.append((None, line))
            logging.info('Cached %s: %.1f MiB normalized RDF', self.source.name, self.source.stat().st_size/2**20)

    def write(self, path, overrides):
        # POINT EMPTY is an explicit, location-free missing-geometry sentinel.
        overrides = {e: sh.from_wkt("POINT EMPTY") if g is None else g for e, g in overrides.items()}
        if not overrides:
            shutil.copyfile(self.source, path)
            return
        if self.records is None:
            write_kg(path, self.rows, overrides)
            return
        replacement = {}
        for e, g in overrides.items():
            node = URIRef(e+'/benchmarkGeometry').n3()
            lit = Literal(f'<{CRS}> {sh.to_wkt(g, rounding_precision=-1, trim=True)}', datatype=URIRef(GEO+'wktLiteral')).n3()
            replacement[e] = f'{node} {URIRef(WKT).n3()} {lit} .\n'.encode('utf-8')
        with Path(path).open('wb', buffering=2**20) as f:
            f.writelines(replacement.get(e, line) for e, line in self.records)


def identity_mapping_path(name, scope='state'):
    stem = 'us_atlas' if name == 'us_atlas' else name
    suffix = '_country' if scope == 'country' else ''
    return f'{stem}2{stem}{suffix}_mappings.csv'


def write_identity_mappings(out, name, states):
    if not states or len(set(states)) != len(states):
        raise ValueError(f'{name}: missing or duplicate state identities')
    csv_write(out/identity_mapping_path(name),
              (dict(source_entity=e, target_entity=e) for e in sorted(states)),
              ['source_entity', 'target_entity'])
    csv_write(out/identity_mapping_path(name, 'country'),
              [dict(source_entity=ROOT, target_entity=ROOT)],
              ['source_entity', 'target_entity'])


def upgrade_existing(root):
    """Upgrade older normalized benchmarks in place; no overlays or WKT decoding."""
    index_path = root/'index.json'
    index = load(index_path)
    for name in ('gaul', 'us_atlas', 'gadm'):
        with (root/'sources'/f'{name}_entities.csv').open(newline='', encoding='utf-8') as f:
            states = [r['id'] for r in csv.DictReader(f) if r['level']=='state']
        write_identity_mappings(root, name, states)
    predicate = URIRef(WKT).n3().encode()
    link = URIRef(HAS).n3().encode()
    lit = Literal(f'<{CRS}> POINT EMPTY', datatype=URIRef(GEO+'wktLiteral')).n3().encode()
    for scenario in index['scenarios']:
        name = scenario['source']
        scenario.update(root_truth=f'sources/{name}.nt', mappings=identity_mapping_path(name),
                        country_mappings=identity_mapping_path(name, 'country'),
                        state_class=STATE_CLASS, country_class=ROOT_CLASS, parent_predicate=PARENT)
        path = root/scenario['input']
        if scenario['kind'].startswith('missing'):
            entities = {URIRef(e).n3().encode(): URIRef(e+'/benchmarkGeometry').n3().encode()
                        for e in scenario['selected']}
            nodes = set(entities.values())
            seen, linked = set(), set()
            # Verify expected geometry links and replace existing selected WKT if needed.
            temp = path.with_name(path.name+'.upgrade.tmp')
            try:
                with path.open('rb') as src, temp.open('wb', buffering=2**20) as dst:
                    for line in src:
                        end = line.find(b'>') + 1
                        subject = line[:end]
                        if subject in entities and line[end+1:end+1+len(link)] == link:
                            if line.split(None, 3)[2] == entities[subject]:
                                linked.add(subject)
                        if subject in nodes and line[end+1:end+1+len(predicate)] == predicate:
                            if subject in seen:
                                raise ValueError(f'{path}: duplicate selected WKT {subject!r}')
                            seen.add(subject)
                            dst.write(subject+b' '+predicate+b' '+lit+b' .\n')
                        else:
                            dst.write(line)
                    if linked != set(entities):
                        raise ValueError(f'{path}: expected benchmark geometry links missing')
                    for node in sorted(nodes-seen):
                        dst.write(node+b' '+predicate+b' '+lit+b' .\n')
                os.replace(temp, path)
            finally:
                temp.unlink(missing_ok=True)
        dump(path.parent/'scenario.json', scenario)
        logging.info('Upgraded %s', scenario['id'])
    index['missing_geometry_placeholder'] = 'POINT EMPTY'
    tmp = index_path.with_suffix('.json.tmp')
    dump(tmp, index)
    os.replace(tmp, index_path)


def inspect(path):
    graph = load_graph(path)
    print('RDF classes:')
    for cls, n in Counter(str(o) for o in graph.objects(None, RDF.type)).most_common():
        print(n, cls)
    print('\nPredicates:')
    for pred, n in Counter(str(p) for _, p, _ in graph).most_common():
        print(n, pred)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--inspect', metavar='KG.nt')
    parser.add_argument('--workers', '--threads', type=int, default=min(16, os.cpu_count() or 1), help='GEOS worker threads (default up to 16)')
    parser.add_argument('--no-wkt-cache', action='store_true', help='Trade speed for memory: reserialize scenario RDF instead of caching normalized bytes')
    parser.add_argument('--config')
    parser.add_argument('--upgrade-existing', metavar='BENCHMARK_DIR', help='Add placeholders and identity mappings to an existing generated benchmark without recomputing geometry')
    parser.add_argument('--out', default='benchmark')
    parser.add_argument('--seeds', default='42,43,44')
    parser.add_argument('--overlap-rate', type=float, default=.10)
    parser.add_argument('--overlap-strength', type=float, default=.05)
    parser.add_argument('--epsilon', type=float, default=1e-9)
    parser.add_argument('--allow-dirty-controls', action='store_true')
    parser.add_argument('--fix-invalid-geometries', action='store_true',
                        help='Explicitly normalize invalid source polygons with make_valid before corruption; audit all changes')
    parser.add_argument('--skip-unrecoverable-geometries', action='store_true',
                        help='Exclude counties with no usable polygon from all scenarios and parent unions; audit exclusions')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    if args.workers < 1:
        parser.error('--workers must be >= 1')
    if args.inspect:
        inspect(args.inspect)
        return
    if args.upgrade_existing:
        upgrade_existing(Path(args.upgrade_existing).resolve())
        return
    if not args.config:
        parser.error('--config required')
    if not 0 < args.overlap_rate <= 1 or not 0 < args.overlap_strength <= 1 or args.epsilon < 0:
        parser.error('invalid corruption parameters')
    cfg = load(args.config)
    # Resolve paths relative to the JSON file for reproducibility.
    for c in cfg.values():
        for key in ('file', 'state_csv'):
            if c.get(key):
                c[key] = str((Path(args.config).resolve().parent / c[key]).resolve())
    out = Path(args.out).resolve()
    if (out/'index.json').exists():
        raise FileExistsError(f'{out}/index.json exists; use a fresh output directory')
    out.mkdir(parents=True, exist_ok=True)
    normalized = {}
    original_pairs = {}
    source_info = {}
    state_reference = None
    for name in ('us_atlas', 'gaul', 'gadm'):
        validity_audit = []
        try:
            rows, issues = normalize_source(name, cfg[name], state_reference,
                                            args.fix_invalid_geometries, validity_audit, args.skip_unrecoverable_geometries, args.workers)
        finally:
            csv_write(out/'sources'/f'{name}_validity_repairs.csv', validity_audit,
                      ['entity','reason','original_type','repaired_type','original_area_deg2',
                       'repaired_area_deg2','relative_area_change','method','status','failed_attempts'])
        logging.info('%s: invalid polygons normalized=%d; unrecoverable counties excluded=%d', name, sum(r['status']=='repaired' for r in validity_audit), sum(r['reason'].startswith('unrecoverable_geometry:') for r in issues))
        if name == 'us_atlas':
            state_reference = {e.rsplit(':',1)[1]: r['geom'] for e,r in rows.items() if r['level']=='state'}
        normalized[name] = rows
        logging.info('%s: serializing normalized RDF', name)
        write_kg(out/'sources'/f'{name}.nt', rows)
        write_kg(out/'roots'/f'{name}.nt', {ROOT: rows[ROOT]})
        csv_write(out/'sources'/f'{name}_entities.csv', ({k:v for k,v in r.items() if k!='geom'} for r in rows.values()))
        csv_write(out/'sources'/f'{name}_excluded.csv', issues, ['entity','name','reason'])
        pairs = positive_pairs(rows, args.epsilon, args.workers)
        original_pairs[name] = pairs
        csv_write(out/'sources'/f'{name}_original_overlaps.csv', (dict(entity_a=a,entity_b=b,area_deg2=v) for a,b,v in pairs), ['entity_a','entity_b','area_deg2'])
        logging.info('%s: original positive-area county pairs=%d',name,len(pairs))
        if name != 'gadm' and pairs and not args.allow_dirty_controls:
            raise ValueError(f'{name}: {len(pairs)} positive-area pairs > epsilon; inspect audit before overriding --allow-dirty-controls')
        source_info[name] = dict(counties=sum(r['level']=='county' for r in rows.values()), states=sum(r['level']=='state' for r in rows.values()), excluded=len(issues), original_overlap_pairs=len(pairs), validity_repairs=sum(r['status']=='repaired' for r in validity_audit), unrecoverable_excluded=sum(r['reason'].startswith('unrecoverable_geometry:') for r in issues))
    csv_write(out/'root_mappings.csv', [dict(source=ROOT,target=ROOT)], ['source','target'])
    for name, rows in normalized.items():
        write_identity_mappings(out, name, sorted(e for e,r in rows.items() if r['level']=='state'))
    for name, rows in normalized.items():
        for ref, other in normalized.items():
            if name == ref:
                continue
            matches = match_rows(rows, other)
            csv_write(out/'sources'/f'{name}_to_{ref}.csv', (dict(target=e,reference=r,level=rows[e]['level']) for e,r in sorted(matches.items())), ['target','reference','level'])
            logging.info('Identity matches %s -> %s: %d counties', name,ref,sum(rows[e]['level']=='county' for e in matches))
    scenarios = []
    def emit(name, kind, seed, overrides, affected, details, rate=None):
        sid = f'{name}_{kind}' + (f'_{seed}' if seed is not None else '')
        folder = out/'scenarios'/sid
        folder.mkdir(parents=True, exist_ok=True)
        rows = normalized[name]
        started = time.perf_counter()
        writer.write(folder/'input.nt', overrides)
        manifest = dict(id=sid, source=name, kind=kind, seed=seed, rate=rate,
                        selected=sorted(overrides), affected=sorted(affected),
                        input=str((folder/'input.nt').relative_to(out)),
                        root_truth=f'sources/{name}.nt', clean=f'sources/{name}.nt',
                        mappings=identity_mapping_path(name),
                        country_mappings=identity_mapping_path(name, 'country'),
                        state_class=STATE_CLASS, country_class=ROOT_CLASS, parent_predicate=PARENT)
        dump(folder/'scenario.json', manifest)
        csv_write(folder/'corruption.csv', details, None if details else ['entity'])
        scenarios.append(manifest)
        logging.info('Generated %s (%d altered counties, %.1fs)',sid,len(overrides), time.perf_counter()-started)
    seeds = [int(s) for s in args.seeds.split(',')]
    if len(set(seeds)) != len(seeds):
        raise ValueError('Duplicate seeds')
    for name in ('gaul','us_atlas'):
        rows = normalized[name]
        writer = ScenarioWriter(out/'sources'/f'{name}.nt', rows, not args.no_wkt_cache)
        index = CountyIndex(rows)
        counties = index.counties
        emit(name,'control',None,{},set(),[])
        for seed in seeds:
            ordered = counties.copy()
            random.Random(seed).shuffle(ordered)
            for pct in (10,25,50,60):
                n = int(math.floor(len(counties)*pct/100+0.5))
                chosen = ordered[:n]
                emit(name,f'missing_{pct}',seed,{e:None for e in chosen},set(chosen),[dict(entity=e) for e in chosen],pct/100)
            overrides, detail = make_overlap(rows,args.overlap_rate,seed,args.overlap_strength,args.epsilon,args.workers,index)
            affected = set(overrides) | {r['donor'] for r in detail}
            emit(name,'overlap',seed,overrides,affected,detail,args.overlap_rate)
        del writer, index
    writer = ScenarioWriter(out/'sources/gadm.nt', normalized['gadm'], False)
    gadm_pairs = original_pairs['gadm']
    emit('gadm','natural_overlap',None,{}, {e for a,b,_ in gadm_pairs for e in (a,b)},
         [dict(entity=a,donor=b,overlap_deg2=v) for a,b,v in gadm_pairs])
    dump(out/'index.json',dict(missing_geometry_placeholder='POINT EMPTY',epsilon=args.epsilon,workers=args.workers,fix_invalid_geometries=args.fix_invalid_geometries,skip_unrecoverable_geometries=args.skip_unrecoverable_geometries,seeds=seeds,overlap_rate=args.overlap_rate,overlap_strength=args.overlap_strength,source_info=source_info,scenarios=scenarios))
    logging.info('Done: %d scenarios in %s', len(scenarios),out)


if __name__ == '__main__':
    main()
