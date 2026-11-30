"""Shared normalized RDF schema and geometric utilities (Shapely 2.x)."""
import csv
import json
import logging
import re
import unicodedata
from pathlib import Path
from urllib.parse import unquote

import shapely as sh
from shapely.geometry import Polygon
from shapely.ops import transform
from pyproj import Transformer
from rdflib import Graph, URIRef, Literal, RDF

NS = 'urn:topology-benchmark:'
ROOT = NS + 'USA'
ROOT_CLASS = NS + 'Country'
STATE_CLASS = NS + 'State'
COUNTY_CLASS = NS + 'County'
PARENT = NS + 'parent'
KEY = NS + 'benchmarkKey'
FIPS = NS + 'hasFipsCode'
WIKI = 'http://yago-knowledge.org/resource/hasWikipediaUrl'
GEO = 'http://www.opengis.net/ont/geosparql#'
HAS = GEO + 'hasGeometry'
WKT = GEO + 'asWKT'
CRS = 'http://www.opengis.net/def/crs/OGC/1.3/CRS84'
EPSG = 'http://www.opengis.net/def/crs/EPSG/0/4326'
EMPTY = Polygon()
# Global equal-area projection; suitable for Alaska and Hawaii as well as CONUS.
PROJECT = Transformer.from_crs('OGC:CRS84', 'EPSG:6933', always_xy=True).transform
STATE_CODES = dict(zip(
    '01 02 04 05 06 08 09 10 11 12 13 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30 31 32 33 34 35 36 37 38 39 40 41 42 44 45 46 47 48 49 50 51 53 54 55 56 60 66 69 72 78'.split(),
    'Alabama|Alaska|Arizona|Arkansas|California|Colorado|Connecticut|Delaware|District of Columbia|Florida|Georgia|Hawaii|Idaho|Illinois|Indiana|Iowa|Kansas|Kentucky|Louisiana|Maine|Maryland|Massachusetts|Michigan|Minnesota|Mississippi|Missouri|Montana|Nebraska|Nevada|New Hampshire|New Jersey|New Mexico|New York|North Carolina|North Dakota|Ohio|Oklahoma|Oregon|Pennsylvania|Rhode Island|South Carolina|South Dakota|Tennessee|Texas|Utah|Vermont|Virginia|Washington|West Virginia|Wisconsin|Wyoming|American Samoa|Guam|Northern Mariana Islands|Puerto Rico|United States Virgin Islands'.split('|')))


def norm(s):
    s = unicodedata.normalize('NFKD', unquote(str(s))).casefold()
    return ' '.join(re.sub(r'[^a-z0-9]+', ' ', s).split())


def local(s):
    return unquote(str(s).rsplit('/', 1)[-1].rsplit('#', 1)[-1])


def state_code(value):
    value = str(value).strip()
    if value in STATE_CODES:
        return value
    name = norm(value)
    aliases = {'washington dc': '11', 'district of columbia': '11', 'virgin islands': '78', 'us virgin islands': '78'}
    return aliases.get(name) or next((k for k, v in STATE_CODES.items() if norm(v) == name), None)


def county_key(state, name):
    # Do not remove 'city': independent cities and counties can share names.
    name = norm(name)
    name = re.sub(r'\s+(county|parish|borough|census area|municipality)$', '', name)
    return f'county:{state}:{name}' if state and name else ''


def polygonal(g):
    if g.geom_type in ('Polygon', 'MultiPolygon'):
        return g
    if hasattr(g, 'geoms'):
        return sh.union_all([polygonal(p) for p in g.geoms])
    return EMPTY


def union(geoms):
    return polygonal(sh.union_all(list(geoms)))


def area_km2(g):
    if g is None or g.is_empty:
        return 0.0
    return abs(transform(PROJECT, g).area) / 1e6


def geometry(graph, entity, direct=None, assume_lonlat=False):
    if direct:
        values = list(graph.objects(entity, URIRef(direct)))
    else:
        values = [v for node in graph.objects(entity, URIRef(HAS)) for v in graph.objects(node, URIRef(WKT))]
    if not values:
        return None
    if len(values) != 1:
        raise ValueError(f'{entity}: multiple geometry literals')
    text = str(values[0]).strip()
    crs = CRS
    if text.startswith('<'):
        crs, text = text[1:].split('>', 1)
    if crs != CRS and not (crs == EPSG and assume_lonlat):
        raise ValueError(f'{entity}: unsupported/ambiguous CRS {crs}; reproject or explicitly assert EPSG:4326 lon/lat')
    g = sh.from_wkt(text.strip())
    if not g.is_empty:
        x0, y0, x1, y1 = g.bounds
        if not (-180.000001 <= x0 <= x1 <= 180.000001 and -90.000001 <= y0 <= y1 <= 90.000001):
            raise ValueError(f'{entity}: unexpected lon/lat bounds {g.bounds}')
        if g.geom_type in ('Polygon','MultiPolygon'):
            for part in ([g] if g.geom_type=='Polygon' else g.geoms):
                for ring in [part.exterior,*part.interiors]:
                    coords=list(ring.coords)
                    if any(abs(a[0]-b[0])>180 for a,b in zip(coords,coords[1:])):
                        raise ValueError(f'{entity}: unsplit antimeridian segment; split/wrap before planar repair')
    return g


def load_graph(path):
    logging.info('Reading %s', path)
    graph = Graph()
    graph.parse(str(path), format='nt')
    return graph


def read_normalized(path):
    graph = load_graph(path)
    rows = {}
    for cls, level in [(ROOT_CLASS, 'root'), (STATE_CLASS, 'state'), (COUNTY_CLASS, 'county')]:
        for e in graph.subjects(RDF.type, URIRef(cls)):
            rows[str(e)] = dict(id=str(e), level=level, geom=geometry(graph, e),
                                parent=str(graph.value(e, URIRef(PARENT)) or ''),
                                key=str(graph.value(e, URIRef(KEY)) or ''),
                                fips=str(graph.value(e, URIRef(FIPS)) or ''),
                                wiki=str(graph.value(e, URIRef(WIKI)) or ''))
    return rows


def write_kg(path, rows, overrides=None):
    overrides = overrides or {}
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', encoding='utf-8') as f:
        def triple(s, p, o):
            f.write(f'{URIRef(s).n3()} {URIRef(p).n3()} {o.n3()} .\n')
        for e, row in sorted(rows.items()):
            triple(e, str(RDF.type), URIRef({'root': ROOT_CLASS, 'state': STATE_CLASS, 'county': COUNTY_CLASS}[row['level']]))
            for p, val in [(KEY, row.get('key')), (FIPS, row.get('fips'))]:
                if val:
                    triple(e, p, Literal(val))
            if row.get('wiki'):
                triple(e, WIKI, URIRef(row['wiki']))
            if row.get('parent'):
                triple(e, PARENT, URIRef(row['parent']))
            # Keep geometry node/link even if WKT is deleted. Entity identity survives.
            node = e + '/benchmarkGeometry'
            triple(e, HAS, URIRef(node))
            g = overrides.get(e, row['geom'])
            if g is not None:
                triple(node, WKT, Literal(f'<{CRS}> {sh.to_wkt(g, rounding_precision=-1, trim=True)}', datatype=URIRef(GEO+'wktLiteral')))


def csv_write(path, rows, fields=None):
    rows = list(rows)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = fields or sorted({key for row in rows for key in row})
    with path.open('w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def dump(path, data):
    Path(path).write_text(json.dumps(data, indent=2, allow_nan=False)+'\n', encoding='utf-8')


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def identity_keys(row):
    keys = {'iri:' + row['id']}
    if row.get('fips') and re.fullmatch(r'\d{5}', row['fips']):
        keys.add('fips:' + row['fips'])
    if row.get('key'):
        keys.add('qualified:' + row['key'].lower())
    wiki = row.get('wiki', '')
    if wiki.startswith(('https://en.wikipedia.org/wiki/', 'http://en.wikipedia.org/wiki/')):
        keys.add('wiki:' + wiki.split('/wiki/', 1)[1].replace(' ', '_'))
    return keys


def match_rows(target, ref):
    """Same conservative identity policy as Java. Unique evidence, one-to-one."""
    from collections import defaultdict, Counter
    inverted = defaultdict(set)
    for e, row in ref.items():
        for key in identity_keys(row):
            inverted[key].add(e)
    matches = {}
    for e, row in target.items():
        hits = set()
        for key in identity_keys(row):
            if len(inverted[key]) == 1:
                hits.update(inverted[key])
        if len(hits) == 1:
            r = next(iter(hits))
            if ref[r]['level'] == row['level']:
                matches[e] = r
    counts = Counter(matches.values())
    return {e: r for e, r in matches.items() if counts[r] == 1}


def usable(g):
    return g is not None and not g.is_empty and g.is_valid and g.geom_type in ('Polygon', 'MultiPolygon')
