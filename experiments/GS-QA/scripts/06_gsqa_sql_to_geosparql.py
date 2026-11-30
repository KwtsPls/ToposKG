#!/usr/bin/env python3
"""Translate original GS-QA JSONL PostGIS queries to audited ToposKG GeoSPARQL.

Only a supported SQL subset is translated. Unsupported SQL is recorded as such,
never silently converted to a semantically different query.

Requirements: pip install rdflib
"""

import argparse
import csv
import json
import re
from collections import Counter
from pathlib import Path

from rdflib import Graph, Namespace
from rdflib.namespace import RDF

TOPOS = Namespace('http://toposkg.di.uoa.gr/ontology/')
GEO = Namespace('http://www.opengis.net/ont/geosparql#')
PREFIXES = '''PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
PREFIX geo: <http://www.opengis.net/ont/geosparql#>
PREFIX geof: <http://www.opengis.net/def/function/geosparql/>
PREFIX uom: <http://www.opengis.net/def/uom/OGC/1.0/>
PREFIX topos: <http://toposkg.di.uoa.gr/ontology/>
PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>'''

# Maps relational table membership to the closest available ToposKG class.
# WARNING: road, park and postal-code tables may not be covered by the KG.
TABLES = {
    'pois': ('POI', False),
    'lakes': ('Waterbody', True),
    'regions': ('AdministrativeUnit', True),
    'parks': ('ToposKGFeature', True),
    'roads': ('ToposKGFeature', True),
    'postal_codes': ('ToposKGFeature', True),
}

SPATIAL = {
    'st_contains': 'sfContains',
    'st_within': 'sfWithin',
    'st_intersects': 'sfIntersects',
    'st_touches': 'sfTouches',
    'st_overlaps': 'sfOverlaps',
    'st_crosses': 'sfCrosses',
    'st_disjoint': 'sfDisjoint',
    'st_equals': 'sfEquals',
}


class Unsupported(Exception):
    pass


def quoted(s):
    """Quote a string for SPARQL with JSON-compatible escaping."""
    return json.dumps(str(s), ensure_ascii=False)


def trim_parens(s):
    s = s.strip()
    while s.startswith('(') and s.endswith(')'):
        inner = s[1:-1]
        if balanced(inner):
            s = inner.strip()
        else:
            break
    return s


def balanced(s):
    depth = 0
    quoted_sql = False
    i = 0
    while i < len(s):
        c = s[i]
        if c == "'":
            if quoted_sql and i + 1 < len(s) and s[i+1] == "'":
                i += 2
                continue
            quoted_sql = not quoted_sql
        elif not quoted_sql:
            if c == '(':
                depth += 1
            elif c == ')':
                depth -= 1
                if depth < 0:
                    return False
        i += 1
    return depth == 0 and not quoted_sql


def top_level_split(s, sep=','):
    parts = []
    depth = 0
    start = 0
    in_string = False
    i = 0
    while i < len(s):
        c = s[i]
        if c == "'":
            if in_string and i + 1 < len(s) and s[i + 1] == "'":
                i += 2
                continue
            in_string = not in_string
        elif not in_string:
            if c == '(':
                depth += 1
            elif c == ')':
                depth -= 1
            elif depth == 0 and s.startswith(sep, i):
                parts.append(s[start:i].strip())
                i += len(sep)
                start = i
                continue
        i += 1
    parts.append(s[start:].strip())
    return parts


def top_level_keywords(s, keywords):
    """Find clause/boolean keywords, excluding nested functions and SQL literals."""
    found = []
    depth = 0
    in_string = False
    i = 0
    while i < len(s):
        c = s[i]
        if c == "'":
            if in_string and i + 1 < len(s) and s[i + 1] == "'":
                i += 2
                continue
            in_string = not in_string
        elif not in_string:
            if c == '(':
                depth += 1
            elif c == ')':
                depth -= 1
            if depth == 0:
                for kw in keywords:
                    if (s[i:i+len(kw)].upper() == kw and
                        (i == 0 or not (s[i-1].isalnum() or s[i-1] == '_')) and
                        (i+len(kw) == len(s) or not (s[i+len(kw)].isalnum() or s[i+len(kw)] == '_'))):
                        found.append((i, kw))
                        i += len(kw) - 1
                        break
        i += 1
    return found


def parse_clauses(sql):
    sql = re.sub(r'/\*.*?\*/|--[^\n]*', ' ', sql, flags=re.S).strip().rstrip(';')
    m = re.match(r'^SELECT\s+(.*?)\s+FROM\s+(.+)$', sql, re.S | re.I)
    if not m:
        raise Unsupported('SQL must have SELECT ... FROM ...')
    select, tail = m.groups()
    kws = ['WHERE', 'GROUP BY', 'HAVING', 'ORDER BY', 'LIMIT', 'OFFSET']
    found = top_level_keywords(tail, kws)
    clauses = {'SELECT': select.strip(), 'FROM': tail[:found[0][0]].strip() if found else tail.strip()}
    for n, (pos, kw) in enumerate(found):
        stop = found[n+1][0] if n+1 < len(found) else len(tail)
        if kw in clauses:
            raise Unsupported('Repeated SQL clause: ' + kw)
        clauses[kw] = tail[pos+len(kw):stop].strip()
    if 'HAVING' in clauses or 'OFFSET' in clauses:
        raise Unsupported('HAVING/OFFSET not supported')
    return clauses


def parse_call(expr):
    match = re.match(r'^([A-Za-z_]\w*)\s*\((.*)\)$', expr.strip(), re.S)
    if match and balanced(match.group(2)):
        return match.group(1).lower(), top_level_split(match.group(2))
    return None, []


def parse_links(path):
    result = {}
    if not path:
        return result
    with open(path, newline='', encoding='utf-8-sig') as f:
        for row in csv.DictReader(f):
            uri = (row.get('toposkg_uri') or row.get('target') or '').strip().strip('<>')
            if not re.fullmatch(r'https?://[^\s<>]+', uri):
                continue
            if str(row.get('usable_for_linked_geosparql', '1')).strip().lower() in ('0', 'false'):
                continue
            identifiers = []
            if row.get('osm_id'):
                identifiers.append(('osm_id', str(row['osm_id']).strip()))
            for k in ('wikidata', 'source_wikidata'):
                if row.get(k):
                    wd = str(row[k]).strip().rsplit('/', 1)[-1].upper()
                    if re.fullmatch(r'Q\d+', wd):
                        identifiers.append(('wikidata', wd))
            key = str(row.get('entity_key') or '')
            if key.lower().startswith('wikidata:'):
                wd = key.split(':', 1)[1].upper()
                if re.fullmatch(r'Q\d+', wd):
                    identifiers.append(('wikidata', wd))
            for identifier in identifiers:
                if identifier in result and result[identifier] != uri:
                    raise ValueError(f'Conflicting entity mappings for {identifier}')
                result[identifier] = uri
    return result


class Translator:
    def __init__(self, ontology, record, links=None, use_linked_anchors=False):
        self.g = ontology
        self.record = record
        self.links = links or {}
        self.use_linked_anchors = use_linked_anchors
        self.triples = []
        self.filters = []
        self.binds = []
        self.notes = []
        self.tables = {}
        self.properties = {}
        self.wkt_cache = {}
        for prop in self.g.subjects(TOPOS.osmKey, None):
            key = next(self.g.objects(prop, TOPOS.osmKey), None)
            if key and str(key) not in self.properties:
                self.properties[str(key)] = str(prop).split('/')[-1]

    def note(self, s):
        if s not in self.notes:
            self.notes.append(s)

    def table_setup(self, from_sql):
        if re.search(r'\bJOIN\b|\bON\b|\bSELECT\b', from_sql, re.I):
            raise Unsupported('Joins/subqueries need an explicit translation rule')
        for item in top_level_split(from_sql):
            m = re.fullmatch(r'(?i)([a-z_]\w*)(?:\s+(?:AS\s+)?([a-z_]\w*))?', item)
            if not m:
                raise Unsupported('Unsupported FROM table expression: ' + item[:100])
            table, alias = m.group(1).lower(), (m.group(2) or m.group(1)).lower()
            if table not in TABLES:
                raise Unsupported('Unmapped GS-QA table: ' + table)
            if alias in self.tables:
                raise Unsupported('Repeated table alias: ' + alias)
            self.tables[alias] = table
            cls, caveat = TABLES[table]
            if (TOPOS[cls], RDF.type, None) not in self.g:
                raise Unsupported('Ontology lacks class topos:' + cls)
            self.triples.append(f'?{alias} a topos:{cls} .')
            self.triples.append(f'?{alias} geo:hasGeometry/geo:asWKT ?{alias}Wkt .')
            if caveat:
                self.note('table_scope_unverified:' + table)
        if not self.tables:
            raise Unsupported('No supported FROM table')

    def alias_column(self, item):
        m = re.fullmatch(r'(?i)(?:(\w+)\.)?(\w+)', item.strip())
        if not m:
            return None, None
        alias, col = m.groups()
        alias = alias.lower() if alias else None
        if not alias:
            if len(self.tables) != 1:
                raise Unsupported('Ambiguous column without table alias: ' + item)
            alias = next(iter(self.tables))
        if alias not in self.tables:
            raise Unsupported('Unknown table alias: ' + alias)
        return alias, col.lower()

    def property_for_column(self, column):
        # Core geometry/identity keys are not simple OSM attribute properties.
        if column == 'name' or column.endswith('_name'):
            return 'hasName'
        if column in ('osm_id', 'id', 'geometry', 'geom'):
            raise Unsupported('Cannot map relational identifier/geometry as an OSM tag: ' + column)
        # OSM field name corresponds to topos:osmKey in supplied ontology.
        for guess in (column, column.replace('_', ':')):
            if guess in self.properties:
                return self.properties[guess]
        # A narrow fallback for the ontology's non-OSM core properties.
        if column == 'area' and (TOPOS.hasArea, None, None) in self.g:
            return 'hasArea'
        raise Unsupported('Missing ontology property for SQL column: ' + column)

    def attr_var(self, expression):
        alias, col = self.alias_column(expression)
        if not col:
            raise Unsupported('Unrecognized SQL column expression: ' + expression[:120])
        if col in ('geometry', 'geom'):
            return f'?{alias}Wkt'
        prop = self.property_for_column(col)
        variable = f'?{alias}_{col}'
        triple = f'?{alias} topos:{prop} {variable} .'
        if triple not in self.triples:
            self.triples.append(triple)
        return variable

    def optional_name(self, alias):
        if (TOPOS.hasName, None, None) in self.g:
            self.triples.append(f'OPTIONAL {{ ?{alias} topos:hasName ?name . }}')

    def anchor_uri(self, wkt):
        if not self.use_linked_anchors:
            return None
        entities = self.record.get('question_entities') or {}
        if isinstance(entities, str):
            entities = json.loads(entities)
        if not isinstance(entities, dict):
            return None
        for entity in entities.values():
            if not isinstance(entity, dict):
                continue
            candidate = str(entity.get('geo_wkt') or entity.get('geometry') or '').strip()
            if re.sub(r'\s+', '', candidate).upper() != re.sub(r'\s+', '', wkt).upper():
                continue
            poi = entity.get('poi') or entity.get('region') or entity.get('lake') or entity
            for k in ('osm_id', 'wikidata'):
                val = (poi.get(k) if isinstance(poi, dict) else None) or entity.get(k)
                if val and (k, str(val)) in self.links:
                    return self.links[(k, str(val))]
        self.note('literal_anchor_fallback:linked_entity_not_found')
        return None

    def geometry(self, expr):
        expr = trim_parens(expr.strip())
        expr = re.sub(r'(?i)::\s*(geography|geometry)\s*$', '', expr).strip()
        alias, col = self.alias_column(expr)
        if col in ('geometry', 'geom'):
            return f'?{alias}Wkt'
        func, args = parse_call(expr)
        if func == 'st_geomfromtext' and len(args) in (1, 2):
            m = re.fullmatch(r"'((?:''|[^'])*)'", args[0].strip(), re.S)
            if not m:
                raise Unsupported('ST_GeomFromText requires a quoted WKT literal')
            wkt = m.group(1).replace("''", "'")
            if len(args) == 2 and args[1].strip() != '4326':
                raise Unsupported('Geometry constant uses SRID other than 4326')
            if not re.match(r'(?i)^\s*(POINT|LINESTRING|POLYGON|MULTI\w+|GEOMETRYCOLLECTION)\s*\(', wkt):
                raise Unsupported('Invalid or unsupported WKT constant')
            uri = self.anchor_uri(wkt)
            if uri:
                if wkt not in self.wkt_cache:
                    var = f'?anchorWkt{len(self.wkt_cache)}'
                    self.wkt_cache[wkt] = var
                    self.triples.append(f'<{uri}> geo:hasGeometry/geo:asWKT {var} .')
                    self.note('linked_anchor_geometry_may_differ_from_original_sql')
                return self.wkt_cache[wkt]
            return quoted(wkt) + '^^geo:wktLiteral'
        raise Unsupported('Unsupported SQL geometry: ' + expr[:130])

    def metric(self, expr):
        """Translate a supported numeric SQL expression to a SPARQL expression."""
        expr = trim_parens(expr.strip())
        # Support arithmetic outside function calls, for area unit conversion.
        for sep in ('/', '*', '+'):
            parts = top_level_split(expr, sep)
            if len(parts) > 1:
                return (' ' + sep + ' ').join(self.metric(p) for p in parts)
        if re.fullmatch(r'-?\d+(?:\.\d+)?', expr):
            return expr
        fn, args = parse_call(expr)
        if fn in ('st_area', 'st_length', 'st_perimeter') and len(args) == 1:
            if not re.search(r'::\s*geography', args[0], re.I):
                raise Unsupported(fn + ' without geography cast has different coordinate units')
            name = {'st_area': 'metricArea', 'st_length': 'metricLength', 'st_perimeter': 'metricPerimeter'}[fn]
            self.note('requires_geosparql_1_1_metric_functions')
            return f'geof:{name}({self.geometry(args[0])})'
        if fn == 'st_distance' and len(args) == 2:
            if not any(re.search(r'::\s*geography', x, re.I) for x in args):
                raise Unsupported('ST_Distance(geometry) degree-based units not supported')
            self.note('geography_distance_engine_dependent')
            return f'geof:distance({self.geometry(args[0])}, {self.geometry(args[1])}, uom:metre)'
        raise Unsupported('Unsupported numeric SQL expression: ' + expr[:130])

    def condition(self, c):
        c = trim_parens(c.strip())
        if not c:
            return
        # Do not silently flatten OR, NOT, or nested boolean expressions.
        if top_level_keywords(c, ['OR', 'NOT']):
            raise Unsupported('OR/NOT need a separate semantic rule: ' + c[:120])
        clauses = top_level_keywords(c, ['AND'])
        if clauses:
            start = 0
            for pos, keyword in clauses:
                self.condition(c[start:pos])
                start = pos + len(keyword)
            self.condition(c[start:])
            return
        fn, args = parse_call(c)
        if fn in SPATIAL and len(args) == 2:
            self.filters.append(f'geof:{SPATIAL[fn]}({self.geometry(args[0])}, {self.geometry(args[1])})')
            return
        if fn == 'st_dwithin' and len(args) == 3:
            if not any(re.search(r'::\s*geography', x, re.I) for x in args[:2]):
                raise Unsupported('ST_DWithin geometry-unit semantics need separate handling')
            self.filters.append(f'(geof:distance({self.geometry(args[0])}, {self.geometry(args[1])}, uom:metre) <= {self.metric(args[2])})')
            self.note('geography_distance_engine_dependent')
            return
        m = re.fullmatch(r"(?i)(?:(\w+)\.)?(\w+)\s*(=|!=|<>|>=|<=|>|<)\s*'((?:''|[^'])*)'", c, re.S)
        if m:
            alias, col, op, value = m.groups()
            var = self.attr_var((alias + '.' if alias else '') + col)
            self.filters.append(f'(STR({var}) {"!=" if op == "<>" else op} {quoted(value.replace(chr(39)*2, chr(39)))})')
            return
        m = re.fullmatch(r'(?i)((?:\w+\.)?\w+)\s*(=|!=|<>|>=|<=|>|<)\s*(-?\d+(?:\.\d+)?)', c)
        if m:
            var = self.attr_var(m.group(1))
            self.filters.append(f'(xsd:double({var}) {"!=" if m.group(2) == "<>" else m.group(2)} {m.group(3)})')
            return
        m = re.fullmatch(r"(?i)((?:\w+\.)?\w+)\s+(I?LIKE)\s+'((?:''|[^'])*)'", c, re.S)
        if m:
            var = self.attr_var(m.group(1))
            pattern = re.escape(m.group(3).replace("''", "'")).replace('%', '.*').replace('_', '.')
            flag = ', "i"' if m.group(2).upper() == 'ILIKE' else ''
            self.filters.append(f'REGEX(STR({var}), {quoted("^" + pattern + "$")}{flag})')
            return
        m = re.fullmatch(r'(?i)(st_distance\s*\(.*\))\s*(=|>=|<=|>|<)\s*(-?\d+(?:\.\d+)?)', c, re.S)
        if m:
            self.filters.append(f'({self.metric(m.group(1))} {m.group(2)} {m.group(3)})')
            return
        raise Unsupported('Unsupported WHERE condition: ' + c[:150])

    def projection(self, select_sql):
        distinct = bool(re.match(r'^DISTINCT\b', select_sql, re.I))
        if distinct:
            select_sql = re.sub(r'^DISTINCT\s+', '', select_sql, flags=re.I)
        parts = top_level_split(select_sql)
        if len(parts) != 1:
            raise Unsupported('Multiple SELECT expressions need an explicit rule')
        expr = re.sub(r'(?i)\s+AS\s+\w+\s*$', '', parts[0].strip())
        fn, args = parse_call(expr)
        alias = next(iter(self.tables))
        if expr == '*' or re.fullmatch(r'(?i)\w+\.\*', expr):
            if len(self.tables) != 1 and expr == '*':
                raise Unsupported('SELECT * from multiple tables cannot be represented as one RDF feature row')
            if '.' in expr:
                alias = expr.split('.')[0].lower()
            if alias not in self.tables:
                raise Unsupported('Unknown SELECT * table')
            self.optional_name(alias)
            self.note('projection_changed:sql_row_to_rdf_feature_name_wkt')
            return f'SELECT DISTINCT ?{alias} ?name ?{alias}Wkt'
        if fn == 'count' and len(args) == 1:
            if len(self.tables) != 1:
                raise Unsupported('COUNT(*) with multiple tables needs row-multiplicity handling')
            if args[0].strip() != '*':
                raise Unsupported('COUNT(column) not yet supported')
            return f'SELECT (COUNT(DISTINCT ?{alias}) AS ?count)'
        if fn in ('sum', 'avg', 'min', 'max') and len(args) == 1:
            if len(self.tables) != 1:
                raise Unsupported('Aggregate with multiple tables needs join/multiplicity handling')
            expression = self.metric(args[0])
            self.binds.append(f'BIND({expression} AS ?metricValue)')
            return f'SELECT ({fn.upper()}(?metricValue) AS ?{fn})'
        if fn in ('st_area', 'st_length', 'st_distance'):
            expression = self.metric(expr)
            self.binds.append(f'BIND({expression} AS ?value)')
            return 'SELECT ?value'
        if re.fullmatch(r'(?i)(?:\w+\.)?(\w+_name|name)', expr):
            var = self.attr_var(expr)
            return f'SELECT {"DISTINCT " if distinct else ""}{var}'
        if re.fullmatch(r'(?i)(?:\w+\.)?(geom|geometry)', expr):
            return f'SELECT {self.geometry(expr)}'
        raise Unsupported('Unsupported SELECT expression: ' + expr[:140])

    def make_query(self, sql):
        c = parse_clauses(sql)
        self.table_setup(c['FROM'])
        if c.get('WHERE'):
            self.condition(c['WHERE'])
        select = self.projection(c['SELECT'])
        if 'GROUP BY' in c:
            raise Unsupported('GROUP BY not yet supported')
        order = ''
        if 'ORDER BY' in c:
            order_expr = c['ORDER BY'].strip()
            m = re.fullmatch(r'(?is)(.+?)\s+(ASC|DESC)', order_expr)
            expr, direction = (m.group(1), m.group(2).upper()) if m else (order_expr, 'ASC')
            try:
                value = self.metric(expr)
            except Unsupported:
                # Simple ORDER BY a name/column.
                value = self.attr_var(expr)
            self.binds.append(f'BIND({value} AS ?sortValue)')
            order = f'ORDER BY {direction}(?sortValue)'
        limit = ''
        if 'LIMIT' in c:
            if not re.fullmatch(r'\d+', c['LIMIT']):
                raise Unsupported('LIMIT must be an integer')
            limit = f'LIMIT {c["LIMIT"]}'
        filters = ['FILTER(' + expr + ')' for expr in self.filters]
        parts = self.triples + self.binds + filters
        query = PREFIXES + '\n\n' + select + '\nWHERE {\n  ' + '\n  '.join(parts) + '\n}'
        if order:
            query += '\n' + order
        if limit:
            query += '\n' + limit
        return query + '\n'


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('questions_jsonl', help='Original GS-QA .jsonl with SQL')
    p.add_argument('--ontology', required=True, help='ToposKG ontology Turtle')
    p.add_argument('--out', default='gsqa_geosparql.jsonl')
    p.add_argument('--summary', default='gsqa_sql_conversion_summary.csv')
    p.add_argument('--rq-dir', help='Optional directory for individual .rq queries')
    p.add_argument('--links', help='Optional verified mapping CSV (osm_id/toposkg_uri or wikidata/toposkg_uri)')
    p.add_argument('--use-linked-anchors', action='store_true',
                   help='Use mapped ToposKG anchor geometries when WKT matches question_entities')
    args = p.parse_args()
    if args.use_linked_anchors and not args.links:
        p.error('--use-linked-anchors requires --links')
    ontology = Graph().parse(args.ontology, format='turtle')
    links = parse_links(args.links)
    stats = Counter()
    types = {}
    if args.rq_dir:
        Path(args.rq_dir).mkdir(parents=True, exist_ok=True)
    with open(args.questions_jsonl, encoding='utf-8') as inp, open(args.out, 'w', encoding='utf-8') as out:
        for line_number, line in enumerate(inp, 1):
            if not line.strip():
                continue
            item = json.loads(line)
            typ = str(item.get('type') or '')
            ident = item.get('id', line_number)
            entry = {
                'id': ident, 'type': typ, 'question': item.get('question'),
                'sql': item.get('sql'), 'translation_status': None,
                'notes': [], 'error': None, 'geosparql': None,
            }
            try:
                t = Translator(ontology, item, links, args.use_linked_anchors)
                entry['geosparql'] = t.make_query(item.get('sql') or '')
                entry['notes'] = t.notes
                entry['translation_status'] = ('translated_with_caveats' if t.notes else 'translated')
                if args.rq_dir:
                    fname = re.sub(r'[^\w.-]', '_', str(ident)) + '.rq'
                    (Path(args.rq_dir) / fname).write_text(entry['geosparql'], encoding='utf-8')
            except Unsupported as e:
                entry['translation_status'] = 'unsupported'
                entry['error'] = str(e)
                entry['geosparql'] = None
            except (TypeError, ValueError, KeyError) as e:
                entry['translation_status'] = 'error'
                entry['error'] = str(e)
                entry['geosparql'] = None
            out.write(json.dumps(entry, ensure_ascii=False) + '\n')
            stats[entry['translation_status']] += 1
            key = (typ, entry['translation_status'])
            types[key] = types.get(key, 0) + 1
    with open(args.summary, 'w', encoding='utf-8', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(['type', 'status', 'count'])
        for (typ, status), count in sorted(types.items()):
            writer.writerow([typ, status, count])
    print('Questions:', sum(stats.values()))
    for status, n in stats.items():
        print(status + ':', n)
    print('Saved:', args.out, args.summary)


if __name__ == '__main__':
    main()
