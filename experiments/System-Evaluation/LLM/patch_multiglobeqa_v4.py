#!/usr/bin/env python3
"""Offline conservative MultiGlobeQA partial benchmark repair and spatial overlay.
Python 3.10+, shapely, rdflib. No API, no changes to original KG snapshots.
Reference-derived answers are NOT independently adjudicated answers.
"""
import argparse
import csv
import gzip
import hashlib
import itertools
from urllib.parse import quote
import json
import logging
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import unquote

from rdflib.util import from_n3
from shapely import wkt

csv.field_size_limit(sys.maxsize)
LOG = logging.getLogger('multiglobeqa')
GEO = 'http://www.opengis.net/ont/geosparql#'
TOPOS = 'http://toposkg.di.uoa.gr/ontology/'
IRI = re.compile(r'^\s*<([^>]+)>\s+<([^>]+)>\s+<([^>]+)>\s*\.\s*(?:#.*)?$')
TRIPLE = re.compile(r'^\s*<([^>]+)>\s+<([^>]+)>\s+(.+?)\s*\.\s*$')
SCOPE = {('osmh3kg', 'C'), ('osmh3kg', 'E'), ('worldkg', 'C')}
RELATIONS = ('sfEquals', 'sfDisjoint', 'sfIntersects', 'sfTouches', 'sfCrosses', 'sfWithin', 'sfContains', 'sfOverlaps', 'sfCovers', 'sfCoveredBy')
INVERSE = {'sfWithin':'sfContains', 'sfContains':'sfWithin', 'sfCovers':'sfCoveredBy', 'sfCoveredBy':'sfCovers'}
METHOD = dict(zip(RELATIONS, ('equals','disjoint','intersects','touches','crosses','within','contains','overlaps','covers','covered_by')))
ROLES = 'abcd'


def op(p):
    return gzip.open(p, 'rt', encoding='utf-8') if str(p).endswith('.gz') else open(p, encoding='utf-8-sig')


def read_csv(p):
    with open(p, encoding='utf-8-sig', newline='') as f:
        r = csv.DictReader(f)
        if not r.fieldnames: raise ValueError(f'No CSV header: {p}')
        return list(r), r.fieldnames


def write_csv(p, rows, fields):
    with open(p, 'w', encoding='utf-8', newline='') as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction='ignore'); w.writeheader(); w.writerows(rows)


def dump(p, x):
    p.write_text(json.dumps(x, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')


def jsonl(p, rows):
    with p.open('w', encoding='utf-8') as f:
        for r in rows: f.write(json.dumps(r, ensure_ascii=False, allow_nan=False)+'\n')


def norm(x): return re.sub(r'[^a-z0-9]', '', str(x).lower())
def uri(x): return str(x or '').strip().removeprefix('<').removesuffix('>')
def kg(x):
    value = str(x or '').strip().lower()
    aliases = {'osm_h3kg':'osmh3kg', 'osm-h3kg':'osmh3kg', 'osm h3kg':'osmh3kg',
               'world_kg':'worldkg', 'world-kg':'worldkg', 'world kg':'worldkg'}
    return aliases.get(value, value)


def valid_uri(value):
    # Accept absolute RDF IRIs, including urn: identifiers; never invent a namespace.
    return bool(re.fullmatch(r'[A-Za-z][A-Za-z0-9+.-]*:[^\s<>"{}|^`\\]+', value))



def col(fields, aliases, explicit=None, required=True):
    if explicit:
        if explicit not in fields: raise ValueError(f'Column {explicit!r} absent from {fields}')
        return explicit
    d = {norm(f): f for f in fields}
    for a in aliases:
        if norm(a) in d: return d[norm(a)]
    if required: raise ValueError(f'Cannot identify {aliases[0]} column; found {fields}. Use --columns JSON.')
    return None


def boolean(x):
    if isinstance(x, bool): return x
    if str(x).strip().lower() in ('true','yes','1'): return True
    if str(x).strip().lower() in ('false','no','0'): return False
    return None


def hashfile(p):
    h=hashlib.sha256()
    with open(p,'rb') as f:
        for chunk in iter(lambda:f.read(1<<20), b''): h.update(chunk)
    return h.hexdigest()


def question_id(r): return (r.get('question_id') or r.get('id') or '').strip()


def unique_rows(rows, key, label):
    """Keep the first row per key, logging duplicate/conflicting records."""
    d = {}
    duplicates = 0
    conflicts = 0
    missing = 0
    for r in rows:
        k = key(r)
        if not k:
            missing += 1
            LOG.warning('Skipping missing key in %s', label)
            continue
        if k in d:
            duplicates += 1
            if d[k] != r:
                conflicts += 1
                LOG.warning('Skipping conflicting duplicate %s: %s (keeping first)', label, k)
            else:
                LOG.warning('Skipping duplicate %s: %s', label, k)
            continue
        d[k] = r
    LOG.info('%s: %d unique entries, %d duplicates skipped (%d conflicting), %d missing keys skipped',
             label, len(d), duplicates, conflicts, missing)
    return d


def map_uris(directory, source, config, diagnostics):
    p=directory/'entity_uri_mapping.csv'; rows, fields=read_csv(p)
    c=config.get(source+'_uri_mapping', config.get('uri_mapping', {}))
    idcol=col(fields, ['entity_id','original_entity_id','source_entity_id','source_id','kg_entity_id','original_id','kg_id','id'], c.get('entity_id'))
    uricol=col(fields, ['synthetic_uri','entity_uri','generated_uri','rdf_uri','toposkg_uri','mapped_uri','new_uri','resource_uri','uri','subject_uri','topos_uri','geometry_entity_uri','generated_entity_uri','new_entity_uri','nt_uri','subject','source_uri'], c.get('uri'))
    out=defaultdict(set)
    rejected=Counter(); examples=defaultdict(list)
    sources=Counter(); schemes=Counter()
    for r in rows:
        raw_source=(r.get('source_kg') or '').strip()
        sources[raw_source]+=1
        eid=(r.get(idcol) or '').strip(); raw_uri=r.get(uricol) or ''; u=uri(raw_uri)
        scheme=re.match(r'^([A-Za-z][A-Za-z0-9+.-]*):',u)
        schemes[scheme.group(1).lower() if scheme else '<none>']+=1
        reason=None
        if raw_source and kg(raw_source)!=source: reason='source_kg_mismatch'
        elif not eid: reason='missing_entity_id'
        elif not u: reason='missing_uri'
        elif not valid_uri(u): reason='invalid_or_relative_uri'
        if reason:
            rejected[reason]+=1
            if len(examples[reason])<5:
                examples[reason].append({'source_kg':raw_source,'entity_id':eid,'raw_uri':raw_uri[:300]})
            continue
        out[eid].add(u)
    reverse=defaultdict(set)
    for eid,us in out.items():
        for u in us: reverse[u].add(eid)
    good={eid:next(iter(us)) for eid,us in out.items() if len(us)==1 and len(reverse[next(iter(us))])==1}
    diagnostics[source+'_uri_mapping']={'columns':fields,'id_column':idcol,'uri_column':uricol,
        'input_rows':len(rows),'source_kg_values':dict(sources),'uri_schemes':dict(schemes),
        'rejected_rows':dict(rejected),'rejected_examples':dict(examples),
        'unique':len(good),'ambiguous_or_collision':len(out)-len(good),
        'examples':list(good.items())[:5]}
    LOG.info('%s URI mapping: %d rows, %d unique, rejected=%s',source,len(rows),len(good),dict(rejected))
    return good


def load_country_extract(directory, source, ids, out):
    """Read native extracted triples without inventing RDF predicate semantics."""
    facts=defaultdict(list); metadata={}; source_subjects=defaultdict(set)
    diagnostics={'provided':bool(directory),'input_triples':0,'selected_triples':0}
    if directory is None: return facts,metadata,source_subjects,diagnostics
    p=directory/(source+'_entity_triples.csv')
    m=directory/(source+'_country_matches.csv')
    rows,fields=read_csv(p)
    required={'entity_id','subject_uri','predicate','object'}
    if not required<=set(fields): raise ValueError(f'{p}: missing {required-set(fields)}')
    diagnostics['input_triples']=len(rows)
    selected=[]
    for r in rows:
        eid=r['entity_id'].strip()
        if eid not in ids: continue
        facts[eid].append(r); selected.append(r)
    # Country assignments are descriptive metadata, not verified containment.
    if m.is_file():
        rr,ff=read_csv(m)
        for r in rr:
            eid=r.get('entity_id','').strip(); subject=uri(r.get('subject_uri'))
            if eid not in ids: continue
            metadata.setdefault(eid,r)
            if subject: source_subjects[eid].add(subject)
        diagnostics['country_matches_rows']=len(rr)
    write_csv(out/(source+'_original_entity_triples.csv'),selected,fields)
    write_csv(out/(source+'_repaired_entity_triples.csv'),selected,fields)
    diagnostics.update({'selected_triples':len(selected),'entities_with_triples':len(facts),'required_entities':len(ids),
                        'triples_sha256':hashfile(p),'columns':fields})
    LOG.info('%s country extract: %d triples for %d entities',source,len(selected),len(facts))
    return facts,metadata,source_subjects,diagnostics


def observed_geometry_subjects(path):
    """Actual feature identifiers, not arbitrary suffix matches or country guesses."""
    found=set()
    with op(path) as f:
        for line in f:
            m=IRI.match(line)
            if m and m[2] in (GEO+'hasGeometry',GEO+'hasDefaultGeometry','http://www.worldkg.org/schema/spatialObject'):
                found.add(m[1])
    return found


def recover_uris(directory, source, ids, mapped, source_subjects, facts, diag, config):
    """Recover explicit identities; give unmatched native data a source-local ID only."""
    p=directory/'entity_uri_mapping.csv'; rows,fields=read_csv(p)
    c=config.get(source+'_uri_mapping',config.get('uri_mapping',{}))
    idcol=col(fields,['entity_id','original_entity_id','source_entity_id','source_id','kg_entity_id','original_id','kg_id','id'],c.get('entity_id'))
    ucol=col(fields,['synthetic_uri','entity_uri','generated_uri','rdf_uri','toposkg_uri','mapped_uri','new_uri','resource_uri','uri','subject_uri','topos_uri','geometry_entity_uri','generated_entity_uri','new_entity_uri','nt_uri','subject','source_uri'],c.get('uri'))
    subjects=observed_geometry_subjects(geometry_file(directory))
    # Only expand a relative synthetic identifier if it uniquely matches an observed
    # feature URI by its complete final URI segment, not a partial numeric suffix.
    tails=defaultdict(set)
    for u in subjects:
        if valid_uri(u): tails[unquote(re.split(r'[/#:]',u)[-1])].add(u)
    candidates=defaultdict(set)
    for r in rows:
        eid=r.get(idcol,'').strip()
        if eid not in ids or (r.get('source_kg') and kg(r['source_kg'])!=source): continue
        raw=uri(r.get(ucol))
        if raw in subjects and valid_uri(raw): candidates[eid].add(raw)
        elif raw and not valid_uri(raw): candidates[eid].update(tails.get(unquote(raw),()))
        native=uri(r.get('source_subject'))
        if native in subjects and valid_uri(native): candidates[eid].add(native)
    for eid,ss in source_subjects.items():
        candidates[eid].update(u for u in ss if u in subjects and valid_uri(u))
    reverse=defaultdict(set)
    for eid,u in mapped.items(): reverse[u].add(eid)
    for eid,us in candidates.items():
        for u in us: reverse[u].add(eid)
    methods=Counter(); local_only=set(); result=dict(mapped)
    for eid in sorted(ids):
        if eid in result: continue
        us=candidates.get(eid,set())
        if len(us)==1 and len(reverse[next(iter(us))])==1:
            result[eid]=next(iter(us)); methods['observed_geometry_uri']+=1
        elif eid in facts:
            u='urn:multiglobeqa:local:'+source+':'+quote(eid,safe='')
            result[eid]=u; local_only.add(u); methods['native_only_no_reference_link']+=1
    diag.update({'observed_geometry_subjects':len(subjects),'recovery_methods':dict(methods),
                 'reference_linked_question_ids':sum(e in result and result[e] not in local_only for e in ids),
                 'native_only_question_ids':len(local_only)})
    return result,local_only


def fallback_geometries(facts, mapping, geometries, epsg_xy=False):
    counts=Counter()
    for eid,rows in facts.items():
        u=mapping.get(eid)
        if not u or u in geometries: continue
        raw={r['object'].strip() for r in rows if norm(r['predicate']) in ('geometryaswkt','aswkt','geowkt') or r['predicate'].endswith('#asWKT')}
        if not raw: continue
        # A 12000-character string may be truncated by the earlier extractor.
        if len(raw)!=1 or any(len(v)>=12000 for v in raw): counts['multiple_or_possibly_truncated']+=1; continue
        value=next(iter(raw)); crs=re.match(r'^\s*<([^>]+)>\s*(.*)$',value,re.S)
        if crs:
            if crs[1] not in ('http://www.opengis.net/def/crs/OGC/1.3/CRS84','http://www.opengis.net/def/crs/OGC/0/CRS84') and not (epsg_xy and crs[1].rstrip('/').endswith('/4326')):
                counts['unsupported_crs']+=1; continue
            value=crs[2]
        try:
            g=wkt.loads(value)
            if g.is_empty or not g.is_valid: raise ValueError('invalid')
            x1,y1,x2,y2=g.bounds
            if not (-180<=x1<=x2<=180 and -90<=y1<=y2<=90) or x2-x1>180: raise ValueError('bounds')
            geometries[u]=g; counts['loaded']+=1
        except Exception: counts['invalid_wkt']+=1
    return dict(counts)


def native_context(facts, entity_ids, limit):
    """Deterministic round-robin context; no labels from benchmark or audit."""
    preferred={'name':0,'nameen':1,'type':2,'adminlevel':3,'population':4,'wikidata':5}
    groups=[]
    for eid in sorted(set(entity_ids)):
        vals=set()
        for r in facts.get(eid,[]):
            p=r['predicate']; value=r['object']
            if not value or len(value)>500 or 'geometry' in norm(p) or 'wkt' in norm(p): continue
            # Native relation facts are exported, but avoid conflicting spatial context
            # that the geometry overlay has not been able to normalize.
            if norm(p) not in preferred and norm(p) not in ('officialname','altname','shortname','boundary','bordertype','place','geometrysubclassof'): continue
            vals.add((r['subject_uri'],p,value))
        groups.append(sorted(vals,key=lambda x:(preferred.get(norm(x[1]),10),x)))
    out=[]
    for rr in itertools.zip_longest(*groups):
        for v in rr:
            if v is not None:
                out.append({'id':f'ctx{len(out)+1}','text':' | '.join(v)})
                if len(out)>=limit: return out
    return out


def geometry_file(directory):
    p=directory/'entity_geometries.nt'
    if not p.is_file() and (directory/'entity_geometries.nt.gz').is_file(): p=directory/'entity_geometries.nt.gz'
    if not p.is_file(): raise FileNotFoundError(p)
    return p


def geometry_index(p, wanted, epsg_xy=False):
    links=defaultdict(set); vals=defaultdict(set)
    # First pass finds geometry resources, including WorldKG spatialObject.
    with op(p) as f:
        for line in f:
            m=IRI.match(line)
            if m and m[1] in wanted and m[2] in (GEO+'hasGeometry','http://www.worldkg.org/schema/spatialObject',GEO+'hasDefaultGeometry'):
                links[m[1]].add(m[3])
    geo_nodes=set(wanted)|{g for gs in links.values() for g in gs}
    with op(p) as f:
        for line in f:
            if 'asWKT' not in line: continue
            m=TRIPLE.match(line)
            if m and m[1] in geo_nodes and m[2]==GEO+'asWKT':
                try:
                    raw=str(from_n3(m[3])); vals[m[1]].add(raw)
                except Exception: pass
    geometries={}; issues=Counter()
    for u in wanted:
        vv=set(vals.get(u,()))
        for g in links.get(u,()): vv.update(vals.get(g,()))
        if len(vv)!=1: issues['missing_or_multiple_wkt']+=1; continue
        raw=next(iter(vv)); crs=re.match(r'^\s*<([^>]+)>\s*(.*)$',raw,re.S)
        if crs:
            # GeoSPARQL EPSG:4326 has latitude-longitude axis order. Do not guess.
            if crs[1] not in ('http://www.opengis.net/def/crs/OGC/1.3/CRS84','http://www.opengis.net/def/crs/OGC/0/CRS84') and not (epsg_xy and crs[1].rstrip('/').endswith('/4326')):
                issues['unsupported_explicit_crs']+=1; continue
            raw=crs[2]
        try:
            g=wkt.loads(raw)
            if g.is_empty or not g.is_valid: issues['invalid_or_empty_geometry']+=1; continue
            if g.has_z: issues['z_ignored']+=1
            x1,y1,x2,y2=g.bounds
            if not (-180<=x1<=x2<=180 and -90<=y1<=y2<=90): issues['out_of_wgs84_bounds']+=1; continue
            if x2-x1>180: issues['possible_antimeridian']+=1; continue
            geometries[u]=g
        except Exception: issues['wkt_parse_error']+=1
    return geometries, dict(issues)


def pair_geometry(a,b):
    if a is None or b is None: return {}
    out={}
    for rel in RELATIONS:
        try:
            if rel=='sfCoveredBy' and not hasattr(a,'covered_by'): v=b.covers(a)
            else: v=getattr(a,METHOD[rel])(b)
            out[rel]=bool(v)
        except Exception: pass
    return out


def implied(positive):
    """Only sound implications, no closed-world assumption. Conflicts omitted."""
    v=defaultdict(set)
    def add(r,x): v[r].add(x)
    for r in positive:
        add(r,True)
        if r in RELATIONS and r!='sfDisjoint': add('sfIntersects',True); add('sfDisjoint',False)
        if r=='sfDisjoint':
            for rr in RELATIONS:
                if rr!='sfDisjoint': add(rr,False)
        if r=='sfEquals':
            for rr in ('sfWithin','sfContains','sfCovers','sfCoveredBy'): add(rr,True)
            for rr in ('sfTouches','sfCrosses','sfOverlaps'): add(rr,False)
        if r in ('sfWithin','sfContains'):
            add('sfCoveredBy' if r=='sfWithin' else 'sfCovers',True)
            for rr in ('sfTouches','sfCrosses','sfOverlaps'): add(rr,False)
        if r=='sfTouches':
            for rr in ('sfWithin','sfContains','sfEquals','sfCrosses','sfOverlaps'): add(rr,False)
        if r in ('sfOverlaps','sfCrosses'):
            for rr in ('sfWithin','sfContains','sfEquals','sfTouches'): add(rr,False)
        if r=='sfOverlaps':
            for rr in ('sfCovers','sfCoveredBy','sfCrosses'): add(rr,False)
        if r=='sfCrosses': add('sfOverlaps',False)
    if any(len(x)>1 for x in v.values()): return {}, True
    return {r:next(iter(x)) for r,x in v.items()}, False


def scan_reference(paths, wanted_pairs):
    facts=defaultdict(set); provenance=defaultdict(set); counts={}
    for p in paths:
        n=0
        with op(p) as f:
            for line in f:
                m=IRI.match(line)
                if not m: continue
                a,pred,b=m.groups()
                if a==b or ((a,b) not in wanted_pairs and (b,a) not in wanted_pairs): continue
                if pred.startswith(GEO) and pred[len(GEO):] in RELATIONS:
                    r=pred[len(GEO):]; facts[a,b].add(r); facts[b,a].add(INVERSE.get(r,r)); provenance[a,b].add(str(p)); provenance[b,a].add(str(p)); n+=1
                elif pred==TOPOS+'hasUpperAdminUnit':
                    facts[a,b].add('admin_part_of'); provenance[a,b].add(str(p)); n+=1
        counts[str(p)]=n; LOG.info('Reference file %s: %d relevant triples',p,n)
    return facts,provenance,counts


def direct_claim(row):
    """Only unambiguous direct two-entity Boolean templates; no compound/premise logic."""
    if row.get('ground_truth_type','').lower()!='boolean': return None
    t=row.get('base_template','').strip().lower()
    t=re.sub(r'\{\{\s*entity_([ab])\s*\}\}',r'@\1',t)
    t=re.sub(r'\s+',' ',t).rstrip(' ?.')
    if t == 'does the administrative boundary of @a fully contain the area of @b': return ('a','sfContains','b')
    if t.count('@a')!=1 or t.count('@b')!=1 or '{{' in t: return None
    m=re.fullmatch(r'(?:is|are|does|do) (@[ab]) (.+?) (@[ab])',t)
    if m:
        a,phrase,b=m.groups()
    else:
        m=re.fullmatch(r'(?:do|are) (@[ab]) and (@[ab]) (.+)',t)
        if not m: return None
        a,b,phrase=m.groups()
        # Coordinated subjects only for symmetric predicates.
        if phrase not in ('overlap spatially','overlap','intersect','intersect spatially','touch','touch each other','adjacent','adjacent to each other','disjoint','disjoint from each other','equal','spatially equal','share a boundary','share overlapping areas'): return None
    exact={
        'within':'sfWithin','inside':'sfWithin','inside of':'sfWithin','entirely within':'sfWithin','fully within':'sfWithin','completely within':'sfWithin','contained in':'sfWithin','contained within':'sfWithin','fully contained in':'sfWithin','fully contained within':'sfWithin',
        'contain':'sfContains','fully contain':'sfContains','completely contain':'sfContains','intersect':'sfIntersects','intersect with':'sfIntersects','intersecting':'sfIntersects','intersecting with':'sfIntersects',
        'touch':'sfTouches','touching':'sfTouches','adjacent to':'sfTouches','overlap':'sfOverlaps','overlapping':'sfOverlaps','cross':'sfCrosses','crossing':'sfCrosses','disjoint from':'sfDisjoint','equal to':'sfEquals','cover':'sfCovers','covered by':'sfCoveredBy',
        'overlap spatially':'sfOverlaps','intersect spatially':'sfIntersects','touch each other':'sfTouches','adjacent':'sfTouches','adjacent to each other':'sfTouches','disjoint':'sfDisjoint','disjoint from each other':'sfDisjoint','equal':'sfEquals','spatially equal':'sfEquals','share a boundary':'sfTouches','share overlapping areas':'sfOverlaps',
        'administratively a part of':'admin_part_of','administratively part of':'admin_part_of','an administrative subdivision of':'admin_part_of',
    }
    return (a[-1],exact[phrase],b[-1]) if phrase in exact else None


def normalize_answer(raw, typ):
    """Native raw label is always retained; only common safe types normalized."""
    if typ=='boolean':
        value=boolean(raw)
        return ('boolean',value) if value is not None else ('native',raw)
    if typ in ('count','integer'):
        try: return 'number',int(raw)
        except (ValueError,TypeError): return 'native',raw
    if typ in ('entity','name','text','string','relation','topological_relation','direction') and str(raw).strip(): return 'text',str(raw)
    if typ in ('set','list','entity_list'):
        try:
            x=json.loads(raw)
            if isinstance(x,list) and all(isinstance(i,str) for i in x): return 'set',x
        except (TypeError,ValueError): pass
    return 'native',raw


def load_audit(p, config, tag, row_to_id, diag):
    rows, fields=read_csv(p); c=config.get(tag,{})
    idcol=col(fields,['question_id','question_uuid','id','question_row_id'],c.get('question_id'))
    status=col(fields,['status','verdict','evaluation_status','question_status','claim_status','result','classification'],c.get('status'),False)
    corrected=col(fields,['corrected_ground_truth','corrected_gold','corrected_answer','repaired_ground_truth','repaired_answer'],c.get('corrected_gold'),False)
    out=defaultdict(list)
    for r in rows:
        q=r[idcol].strip(); q=row_to_id.get(q,q)
        if q: out[q].append(r)
    diag[tag]={'columns':fields,'id_column':idcol,'status_column':status,'corrected_gold_column':corrected,'rows':len(rows),'distinct_questions':len(out),'statuses':dict(Counter(r.get(status,'') for r in rows)) if status else {}}
    return out,status,corrected


def audit_claim_value(rows, direct, role_ids, role_uris, cols):
    """Only exact relation/operand matches with explicit observed Boolean.
    Does not use a question verdict as a replacement answer.
    """
    if not direct or not all(cols.values()): return None
    ar,rel,br=direct
    a={role_ids.get(ar),role_uris.get(ar)}-{None,''}; b={role_ids.get(br),role_uris.get(br)}-{None,''}
    aliases={norm(r):r for r in (*RELATIONS,'admin_part_of')}
    aliases.update({'within':'sfWithin','inside':'sfWithin','contains':'sfContains','intersects':'sfIntersects','intersection':'sfIntersects','touches':'sfTouches','adjacency':'sfTouches','adjacent':'sfTouches','adjacentto':'sfTouches','overlaps':'sfOverlaps','overlap':'sfOverlaps','disjoint':'sfDisjoint','equals':'sfEquals','crosses':'sfCrosses','covers':'sfCovers','coveredby':'sfCoveredBy','administrativecontainment':'admin_part_of','hasupperadminunit':'admin_part_of'})
    values=set()
    for row in rows:
        if row.get('verdict','').strip().lower() not in ('','consistent','inconsistent'): continue
        x=uri(row[cols['subject']]); y=uri(row[cols['object']]); rr=uri(row[cols['relation']]); rr=aliases.get(norm(re.split(r'[/#]',rr)[-1])); val=boolean(row[cols['value']])
        if val is None or rr is None: continue
        if x in a and y in b and rr==rel: values.add(val)
        elif x in b and y in a and INVERSE.get(rr,rr)==rel and rr!='admin_part_of': values.add(val)
    return next(iter(values)) if len(values)==1 else None


def add_path(paths,p):
    if p is not None and p.is_file() and p.resolve() not in {x.resolve() for x in paths}: paths.append(p)


def evidence(items, label, max_facts):
    # Same ranking and truncation for both conditions. No answer or audit information.
    out=[]
    for i,(a,b,r,v) in enumerate(items[:max_facts]):
        out.append({'id':f'{label}{i+1}','text':f'{a} | {r} | {b} | {str(v).lower()}'})
    return out


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    for key in ('questions','entities','question-entities','worldkg-dir','osmh3kg-dir','joint-dir','evaluation-dir','out-dir'):
        ap.add_argument('--'+key,type=Path,required=True)
    for key in ('countries','country-status','by-country','worldkg-parquet','osmh3kg-parquet','columns','osmh3kg-country-dir','worldkg-country-dir'):
        ap.add_argument('--'+key,type=Path)
    ap.add_argument('--mappings',type=Path,action='append',default=[])
    ap.add_argument('--max-facts',type=int,default=16)
    ap.add_argument('--max-native-facts',type=int,default=8,help='Additional identical native metadata facts per question; 0 disables')
    ap.add_argument('--schema-only',action='store_true')
    ap.add_argument('--epsg4326-xy',action='store_true',help='Treat explicitly tagged EPSG:4326 WKT as longitude-latitude, only if verified for the local extractor')
    ap.add_argument('--trust-entity-country-mappings',action='store_true',help='Include entity_country_mappings.nt only if independently confirmed to be materialized geometry relationships, not inferred assignments')
    ap.add_argument('--country-entity-links',type=Path,help='Optional verified CSV source_kg,entity_id,reference_uri for exact country polygon correspondences; never inferred from entity country assignment')
    ap.add_argument('--allow-audit-replacement',action='store_true',help='Accept an exact matching explicit claim truth or complete corrected answer in verified audit files; never infer one from status alone')
    ap.add_argument('--trust-verified-binary',action='store_true',help='If the verified CSV truly contains independently confirmed incorrect full answers, invert the remaining unambiguous direct true-premise Boolean labels. Label-only correction; does not change KG evidence.')
    args=ap.parse_args(); out=args.out_dir; out.mkdir(parents=True,exist_ok=True)
    if args.max_native_facts<0: ap.error('--max-native-facts must be nonnegative')
    if args.max_facts<1: ap.error('--max-facts must be positive')
    if args.questions.resolve() in {(out/'original_questions.csv').resolve(),(out/'repaired_questions.csv').resolve()}: ap.error('Output cannot overwrite input questions')
    config=json.loads(args.columns.read_text()) if args.columns else {}; diag={}
    rows,fields=read_csv(args.questions)
    required={'question_id','kg_source','sfid','question','ground_truth','ground_truth_type','is_true_premise'}
    if not required<=set(fields): ap.error('Missing question columns: '+str(required-set(fields)))
    selected=[r for r in rows if (kg(r['kg_source']),r['sfid'].strip().upper()) in SCOPE]
    questions=unique_rows(selected,question_id,'questions')
    # All exports and counts must use the same deduplicated question population.
    diag['selected_before_deduplication'] = len(selected)
    diag['duplicate_question_rows_skipped'] = sum(bool(question_id(r)) for r in selected) - len(questions)
    diag['missing_question_ids_skipped'] = sum(not question_id(r) for r in selected)
    selected = list(questions.values())
    if not questions: ap.error('No questions in OSMH3KG C/E or WorldKG C')
    qr, qfields=read_csv(args.question_entities); er,efields=read_csv(args.entities)
    entity_rows=unique_rows(er,lambda r:(kg(r['source_kg']),r['entity_id'].strip()),'entities')
    roles=defaultdict(dict); role_conflicts=set(); row_to_id={}
    for r in qr:
        q=question_id(r)
        if r.get('question_row_id') and q:
            old=row_to_id.setdefault(r['question_row_id'],q)
            if old!=q: raise ValueError('Conflicting question_row_id: '+r['question_row_id'])
        if q not in questions: continue
        if kg(r['kg_source'])!=kg(questions[q]['kg_source']): raise ValueError('KG mismatch for '+q)
        role=r.get('entity_role','').strip().lower().removeprefix('entity_'); eid=r.get('entity_id','').strip()
        if role in ROLES and len(role)==1 and eid:
            if role in roles[q] and roles[q][role]!=eid: role_conflicts.add(q)
            roles[q][role]=eid
    for q,r in questions.items():
        for role in ROLES:
            eid=r.get('entity_'+role+'_id','').strip()
            if eid:
                if role in roles[q] and roles[q][role]!=eid: role_conflicts.add(q)
                else: roles[q][role]=eid
    for source,directory in [('osmh3kg',args.osmh3kg_dir),('worldkg',args.worldkg_dir)]:
        _, header=read_csv(directory/'entity_uri_mapping.csv'); diag[source+'_uri_header']=header
    for filename in ('claim_evaluation.csv','question_evaluation.csv','verified_inconsistencies.csv'):
        _, header=read_csv(args.evaluation_dir/filename); diag[filename+'_header']=header
    dump(out/'schema_diagnostics.json',diag)
    uris={s:map_uris(d,s,config,diag) for s,d in [('osmh3kg',args.osmh3kg_dir),('worldkg',args.worldkg_dir)]}
    claims,claimstatus,_=load_audit(args.evaluation_dir/'claim_evaluation.csv',config,'claim_evaluation',row_to_id,diag)
    cf=diag['claim_evaluation']['columns']; cc=config.get('claim_evaluation',{})
    claimcols={k:col(cf,aliases,cc.get(k),False) for k,aliases in {
        'subject':['subject_entity_id','subject_id','entity_a_id','source_entity_id','entity_1_id','subject_uri','subject','entity_a','entity1_id'],
        'object':['object_entity_id','object_id','entity_b_id','target_entity_id','entity_2_id','object_uri','object','entity_b','entity2_id'],
        'relation':['claim_relation','relation','predicate','topological_relation','expected_relation'],
        'value':['reference_truth','reference_value','reference_relation_holds','observed_truth','reference_holds','observed_value','actual_truth','actual_value','reference_result']}.items()}
    diag['claim_operand_columns']=claimcols
    audits,auditstatus,_=load_audit(args.evaluation_dir/'question_evaluation.csv',config,'question_evaluation',row_to_id,diag)
    verified,verifiedstatus,verifiedcorrected=load_audit(args.evaluation_dir/'verified_inconsistencies.csv',config,'verified_inconsistencies',row_to_id,diag)
    diag.update({'selected_questions':len(questions),'scope_counts':dict(Counter(r['kg_source']+':'+r['sfid'] for r in selected)), 'verified_in_scope':len(set(verified)&set(questions)), 'role_conflicts':len(role_conflicts),'entities_csv_columns':efields,'question_entities_csv_columns':qfields})
    diag['verified_candidate_templates']=dict(Counter((questions[q].get('base_template') or '<missing>') for q in set(verified)&set(questions)))
    diag['native_answer_types']=dict(Counter(r['ground_truth_type'] for r in selected))
    diag['unique_question_audit_statuses']=dict(Counter(
        next(iter(st)) if len(st)==1 else ('conflicting_duplicate_verdict' if st else 'missing_verdict')
        for q in questions
        for st in [{r.get(auditstatus,'').strip() for r in audits.get(q,[]) if auditstatus and r.get(auditstatus,'').strip()}]))
    native={}; local_only={}; extract_hashes={}
    for source in ('osmh3kg','worldkg'):
        ids={eid for q,row in questions.items() if kg(row['kg_source'])==source for eid in roles[q].values()}
        directory=getattr(args,source+'_dir'); country_dir=getattr(args,source+'_country_dir')
        native[source],metadata,subjects,info=load_country_extract(country_dir,source,ids,out)
        diag[source+'_country_extract']=info
        if info.get('triples_sha256'): extract_hashes[source]=info['triples_sha256']
        md=diag[source+'_uri_mapping']
        uris[source],local_only[source]=recover_uris(directory,source,ids,uris[source],subjects,native[source],md,config)
        matched=ids & set(uris[source])
        md['required_question_entity_ids']=len(ids)
        md['matched_question_entity_ids']=len(matched)
        md['unmatched_id_examples']=sorted(ids-matched)[:10]
    diag['mapping_preflight_passed']=all(diag[s+'_uri_mapping']['reference_linked_question_ids']>0 for s in ('osmh3kg','worldkg') if any(kg(r['kg_source'])==s for r in selected))
    dump(out/'schema_diagnostics.json',diag); LOG.info('Schema diagnostics: %s',out/'schema_diagnostics.json')
    if args.schema_only: return
    if not diag['mapping_preflight_passed']:
        LOG.warning('At least one KG has no reference URI links; native-only evidence and exact audited label corrections can still be exported. No reference links will be invented.')
    wanted=defaultdict(set); source_pairs=set(); name_by_uri=defaultdict(set)
    shared_uri=set(uris['osmh3kg'].values()) & set(uris['worldkg'].values())
    if shared_uri:
        diag['cross_source_uri_collisions']=len(shared_uri)
        LOG.warning('%d shared extracted URIs across sources; omitting reference overrides on these URIs to avoid cross-source leakage',len(shared_uri))
    for q,r in questions.items():
        if q in role_conflicts: continue
        s=kg(r['kg_source']); resolved=[]
        for role,eid in roles[q].items():
            u=uris[s].get(eid)
            if not u: continue
            wanted[s].add(u); resolved.append(u)
            name=entity_rows.get((s,eid),{}).get('name') or r.get('entity_'+role+'_name') or eid
            name_by_uri[s,u].add(name)
        for a,b in itertools.combinations(sorted(set(resolved)),2): source_pairs.add((s,a,b))
    LOG.info('Selected %d questions; %d distinct URI pairs',len(questions),len(source_pairs))
    # Original geometry is taken only from each source's original extraction, never from joint ToposKG files.
    geoms={}
    for s,d in [('osmh3kg',args.osmh3kg_dir),('worldkg',args.worldkg_dir)]:
        geoms[s],issues=geometry_index(geometry_file(d),wanted[s],args.epsg4326_xy)
        before=len(geoms[s]); fallback=fallback_geometries(native[s],uris[s],geoms[s],args.epsg4326_xy)
        diag[s+'_geometry']={'wanted':len(wanted[s]),'loaded_from_nt':before,'loaded':len(geoms[s]),'issues':issues,'csv_fallback':fallback}
    refpaths=[]
    for name in ('mappings.nt','mappings1.nt') + (('entity_country_mappings.nt',) if args.trust_entity_country_mappings else ()):
        add_path(refpaths,args.joint_dir/name)
    for p in args.mappings: add_path(refpaths,p)
    if args.countries: add_path(refpaths,args.countries)
    if args.by_country:
        # Explicitly successful country runs only when status file is supplied.
        if args.country_status:
            st,_=read_csv(args.country_status); diag['country_status']=dict(Counter(r.get('status','') for r in st))
            successful={r.get('country') for r in st if r.get('status','').lower()=='success'}
            for name in sorted(x for x in successful if x): add_path(refpaths,args.by_country/name/'mappings.nt')
        else:
            for p in sorted(args.by_country.glob('*/mappings.nt')): add_path(refpaths,p)
    if not refpaths: LOG.warning('No reference mapping files found; exporting native evidence only')
    # Optional, explicitly verified identity crosswalk to authoritative country geometries.
    country_geoms={}; country_links={}
    if args.country_entity_links:
        if not args.countries: ap.error('--country-entity-links requires --countries')
        rr,ff=read_csv(args.country_entity_links)
        if not {'source_kg','entity_id','reference_uri'}<=set(ff): ap.error('Country links require source_kg,entity_id,reference_uri')
        choices=defaultdict(set)
        for r in rr:
            ss=kg(r['source_kg']); u=uris.get(ss,{}).get(r['entity_id'].strip()); v=uri(r['reference_uri'])
            if u and v: choices[ss,u].add(v)
        country_links={k:next(iter(v)) for k,v in choices.items() if len(v)==1}
        country_geoms,issues=geometry_index(args.countries,set(country_links.values()),args.epsg4326_xy)
        country_geoms={u:g for u,g in country_geoms.items() if g.geom_type in ('Polygon','MultiPolygon')}
        diag['country_geometry_links']={'unique':len(country_links),'polygons_loaded':len(country_geoms),'issues':issues}
    # A single URI assigned to multiple sources is safe only for source-local facts; do not join IDs across KGs.
    wanted_pairs={(a,b) for _,a,b in source_pairs}|{(b,a) for _,a,b in source_pairs}
    refs,provenance,counts=scan_reference(refpaths,wanted_pairs); diag['reference_files']=counts
    ref_pairs_count=sum(bool(v) for v in refs.values())
    ref_entities={u for pair,values in refs.items() if values for u in pair}
    for source in ('osmh3kg','worldkg'):
        diag[source+'_uri_mapping']['entities_in_relevant_reference_pairs']=len(wanted[source]&ref_entities)
    original={}; corrected={}; reference_values={}; overrides=[]; conflicts=[]
    for i,(s,a,b) in enumerate(sorted(source_pairs),1):
        for x,y in ((a,b),(b,a)):
            key=(s,x,y); base=pair_geometry(geoms[s].get(x),geoms[s].get(y)); original[key]=base
            patch,bad=implied(refs.get((x,y),set()) if x not in shared_uri and y not in shared_uri and x not in local_only[s] and y not in local_only[s] else set())
            if bad:
                conflicts.append({'kg_source':s,'subject':x,'object':y,'reference_relations':sorted(refs[x,y])}); patch={}
            # A reference country polygon can replace a country point representation.
            # This is geometric containment only, never administrative membership.
            gx=country_geoms.get(country_links.get((s,x))); gy=country_geoms.get(country_links.get((s,y)))
            methods=set(provenance[x,y]); predicates=set(refs[x,y])
            if gx is not None or gy is not None:
                computed=pair_geometry(gx if gx is not None else geoms[s].get(x),gy if gy is not None else geoms[s].get(y))
                if computed:
                    clash={r for r,v in computed.items() if r in patch and patch[r]!=v}
                    if clash:
                        conflicts.append({'kg_source':s,'subject':x,'object':y,'reference_relations':sorted(predicates),'geometry_conflicts':sorted(clash)})
                        patch={}
                    elif not bad:
                        patch.update(computed); methods.add(str(args.countries)); predicates.add('computed_with_verified_country_polygon')
            reference_values[key]=patch
            corrected[key]={**base,**patch}
            for r,v in patch.items():
                if base.get(r)!=v:
                    overrides.append({'kg_source':s,'subject':x,'predicate':GEO+r if r in RELATIONS else TOPOS+'hasUpperAdminUnit','object':y,'original_value':base.get(r),'corrected_value':v,'operation':'ADD_FACT' if r not in base else 'OVERRIDE','reference_relations':json.dumps(sorted(predicates)),'reference_files':json.dumps(sorted(methods))})
        if i%5000==0: LOG.info('Spatial pairs %d/%d',i,len(source_pairs))
    write_csv(out/'relation_overrides.csv',overrides,['kg_source','subject','predicate','object','original_value','corrected_value','operation','reference_relations','reference_files'])
    jsonl(out/'reference_conflicts.jsonl',conflicts)
    # An overlay of positive relation additions and contradicted positive derived facts, not edits to native source tables.
    for filename,positive in [('additions.nt',True),('deletions.nt',False)]:
        with (out/filename).open('w',encoding='utf-8') as f:
            for r in overrides:
                if (positive and r['corrected_value'] is True) or (not positive and r['original_value'] is True and r['corrected_value'] is False):
                    f.write('<{subject}> <{predicate}> <{object}> .\n'.format(**r))
    # Complete materialized relation views for the bounded evaluation pairs.
    # False statements stay in CSV, not positive RDF triples.
    for name,layer in [('original_relations',original),('repaired_relations',corrected)]:
        allfacts=[]
        for (source,a,b),vals in sorted(layer.items()):
            for r,v in sorted(vals.items()):
                pred=GEO+r if r in RELATIONS else TOPOS+'hasUpperAdminUnit'
                allfacts.append({'kg_source':source,'subject':a,'predicate':pred,'object':b,'value':v})
        write_csv(out/(name+'.csv'),allfacts,['kg_source','subject','predicate','object','value'])
        for source in ('osmh3kg','worldkg'):
            with (out/(source+'_'+name+'.nt')).open('w',encoding='utf-8') as f:
                for r in allfacts:
                    if r['kg_source']==source and r['value'] is True: f.write('<{subject}> <{predicate}> <{object}> .\n'.format(**r))
    qout=[]; rout=[]; pairs=[]; evout=[]; repaired=[]; auditout=[]; changed=[]
    geometry_hashes={s:hashfile(geometry_file(d)) for s,d in [('osmh3kg',args.osmh3kg_dir),('worldkg',args.worldkg_dir)]}
    orig_id='original-extract-'+hashlib.sha256(json.dumps({'geometry':geometry_hashes,'native':extract_hashes},sort_keys=True).encode()).hexdigest()[:12]
    repaired_id='topology-overlay-'+hashlib.sha256((orig_id+hashfile(out/'relation_overrides.csv')).encode()).hexdigest()[:12]
    retriever='annotated-entity-pairs-v2'; rc=f'max_facts={args.max_facts};max_native_facts={args.max_native_facts};all_relations;source_geometry_baseline;reference_overlay;shared_native_context'
    def label(s,u):
        names=sorted(name_by_uri[s,u]); return ((names[0] if names else u)+' ['+u+']')[:180]
    for i,(q,row) in enumerate(questions.items(),1):
        s=kg(row['kg_source']); old_raw=row['ground_truth']; new_raw=old_raw; typ=row['ground_truth_type'].lower(); premise=boolean(row['is_true_premise']); atype,old=normalize_answer(old_raw,typ); new=old
        reason='not_verified_inconsistent'; ref_value=None; direct=direct_claim(row); is_verified=q in verified
        us={r:uris[s].get(e) for r,e in roles[q].items()} if q not in role_conflicts else {}
        all_mapped=bool(us) and len(us)>=2 and all(us.values())
        if q in role_conflicts: reason='conflicting_question_entity_ids'
        elif premise is not True: reason='false_or_unknown_premise_preserved'
        elif is_verified:
            reason='verified_but_no_complete_replacement'
            if direct and all(us.get(r) for r in (direct[0],direct[2])) and isinstance(old,bool):
                a,r,b=direct; u,v=us[a],us[b]; ref_value=reference_values.get((s,u,v),{}).get(r)
                if type(ref_value) is bool:
                    new=ref_value; new_raw=str(new).lower(); reason='direct_boolean_reference' if new!=old else 'reference_agrees_with_original'
            if reason=='verified_but_no_complete_replacement' and args.allow_audit_replacement and direct and isinstance(old,bool):
                av=audit_claim_value(claims.get(q,[]),direct,roles[q],us,claimcols)
                if type(av) is bool:
                    new=av; new_raw=str(av).lower(); reason='explicit_verified_claim_value'
            if reason=='verified_but_no_complete_replacement' and args.allow_audit_replacement and verifiedcorrected:
                values={r.get(verifiedcorrected,'').strip() for r in verified[q] if r.get(verifiedcorrected,'').strip()}
                if len(values)==1:
                    candidate=next(iter(values)); ct,cv=normalize_answer(candidate,typ)
                    if ct==atype and cv is not None and cv!='' and ct!='native':
                        new=cv; new_raw=candidate; reason='explicit_verified_audit_replacement'
            if reason=='verified_but_no_complete_replacement' and args.trust_verified_binary and direct and isinstance(old,bool):
                new=not old; new_raw=str(new).lower(); reason='trusted_verified_binary_label_only'
        if new is None or new=='' or new==[]:
            # Never invent a replacement for a legitimately missing or empty native label.
            new=old; new_raw=old_raw
        changed_label=(new!=old)
        row_new=dict(row); row_new['ground_truth']=new_raw; repaired.append(row_new)
        ast=[x.get(auditstatus,'') for x in audits.get(q,[])] if auditstatus else []
        cst=[x.get(claimstatus,'') for x in claims.get(q,[])] if claimstatus else []
        pa={'id':q,'kg_source':s,'sfid':row['sfid'],'question':row['question'],'original_gold':old,'corrected_gold':new,'original_gold_raw':old_raw,'corrected_gold_raw':new_raw,'ground_truth_type':typ,'is_true_premise':premise,'verified_inconsistency':is_verified,'changed':changed_label,'repair_reason':reason,'audit_statuses':ast,'claim_statuses':cst,'adjudication_status':'pending','adjudicated_gold':None}
        pairs.append(pa)
        if changed_label: changed.append(pa)
        qout.append({'id':q,'question':row['question'],'answer_type':atype,'original_gold':old,'kg_source':s,'sfid':row['sfid'],'is_true_premise':premise,'is_multimodal':boolean(row.get('is_multimodal','False')),'entity_ids':list(roles[q].values()),'native_answer_type':typ,'native_gold':old_raw})
        rout.append({'id':q,'mapping_status':'verified' if all_mapped else 'pending','repair_status':'complete' if reason in ('direct_boolean_reference','reference_agrees_with_original','explicit_verified_audit_replacement','explicit_verified_claim_value','trusted_verified_binary_label_only') else 'partial','corrected_gold':new,'corrected_is_true_premise':premise,'adjudication_status':'pending','adjudicated_gold':None,'adjudication_source':'','repair_reason':reason,'verified_inconsistency':is_verified})
        # Evidence selection does not use gold, claim evaluation, verified status, or the target relation.
        # Stable pair and predicate order; both versions use same rank and budget.
        ur=sorted({u for u in us.values() if u}); olditems=[]; newitems=[]
        for a,b in itertools.combinations(ur,2):
            for x,y in ((a,b),(b,a)):
                k=(s,x,y)
                for rel in ((*RELATIONS,'admin_part_of') if x==a else ('admin_part_of',)):
                    if rel in original.get(k,{}): olditems.append((label(s,x),label(s,y),rel,original[k][rel]))
                    if rel in corrected.get(k,{}): newitems.append((label(s,x),label(s,y),rel,corrected[k][rel]))
        oe=evidence(olditems,'o',args.max_facts); ne=evidence(newitems,'r',args.max_facts)
        context=native_context(native[s],roles[q].values(),args.max_native_facts) if args.max_native_facts and q not in role_conflicts else []
        oe+=context; ne+=context
        different=[x['text'] for x in oe]!=[x['text'] for x in ne]
        evout.append({'id':q,'original_kg':orig_id,'corrected_kg':repaired_id,'retrieval_method':retriever,'retrieval_config':rc,'oracle':True,'oracle_entity_annotations':True,'original_retrieval_status':'ok' if oe else 'empty','corrected_retrieval_status':'ok' if ne else 'empty','original_evidence':oe,'corrected_evidence':ne})
        auditout.append({'id':q,'kg_source':s,'sfid':row['sfid'],'reason':reason,'verified_inconsistency':is_verified,'changed':changed_label,'mapped_entities':sum(bool(u) for u in us.values()),'question_entities':len(roles[q]),'original_evidence':len(oe),'corrected_evidence':len(ne),'evidence_changed':different,'reference_direct_value':ref_value,'original_answer_missing':old_raw.strip()=='','text_llm_candidate':premise is True and boolean(row.get('is_multimodal','False')) is False and atype!='native' and old is not None,'original_status':json.dumps(ast),'claim_statuses':json.dumps(cst)})
        LOG.info('[%d/%d] %s %s changed=%s evidence=%d/%d',i,len(questions),q,reason,changed_label,len(oe),len(ne))
    write_csv(out/'original_questions.csv',selected,fields); write_csv(out/'repaired_questions.csv',repaired,fields)
    write_csv(out/'changed_questions.csv',changed,['id','kg_source','sfid','question','original_gold_raw','corrected_gold_raw','repair_reason'])
    write_csv(out/'question_audit.csv',auditout,list(auditout[0]))
    for filename,data in [('questions.jsonl',qout),('repairs.jsonl',rout),('answer_pairs.jsonl',pairs),('evidence.jsonl',evout)]: jsonl(out/filename,data)
    dump(out/'schema_diagnostics.json',diag)
    manifest={'benchmark':'multiglobeqa','benchmark_version':'selection-'+hashfile(out/'original_questions.csv')[:16],'original_kg':orig_id,'repaired_kg':repaired_id,'retriever':retriever,'retrieval_config':rc,'oracle_entity_annotations':True,'original_evidence_type':'computed from source geometry extracts, not native retrieval','source_parquet_paths':{'osmh3kg':str(args.osmh3kg_parquet) if args.osmh3kg_parquet else None,'worldkg':str(args.worldkg_parquet) if args.worldkg_parquet else None},'source_parquet_read':False,'reference_paths':[str(p) for p in refpaths],'reference_geometry_file':str(args.countries) if args.countries else None,'input_geometry_sha256':geometry_hashes,'native_extraction_sha256':extract_hashes,'native_context_is_shared':True,'epsg4326_xy':args.epsg4326_xy,'entity_country_mappings_trusted':args.trust_entity_country_mappings,'trusted_verified_binary_labels':args.trust_verified_binary,'reference_file_sha256':{str(p):hashfile(p) for p in refpaths},'overlay_sha256':hashfile(out/'relation_overrides.csv')}
    dump(out/'manifest.json',manifest)
    summary={'input_questions':len(rows),'selected_before_deduplication':diag['selected_before_deduplication'],'duplicate_question_rows_skipped':diag['duplicate_question_rows_skipped'],'missing_question_ids_skipped':diag['missing_question_ids_skipped'],'selected':len(selected),'original_rows':len(selected),'repaired_rows':len(repaired),'changed_answers':len(changed),'verified_candidates_in_scope':len(set(verified)&set(questions)),'verified_candidates_changed':sum(r['verified_inconsistency'] for r in changed),'reference_directed_pairs_with_facts':ref_pairs_count,'mapping_preflight_passed':diag['mapping_preflight_passed'],'reference_linked_question_ids':{s:diag[s+'_uri_mapping']['reference_linked_question_ids'] for s in ('osmh3kg','worldkg')},'native_only_question_ids':{s:len(local_only[s]) for s in ('osmh3kg','worldkg')},'source_pairs':len(source_pairs),'relation_overrides':len(overrides),'reference_conflicts':len(conflicts),'paired_nonempty_evidence':sum(bool(r['original_evidence'] and r['corrected_evidence']) for r in auditout),'changed_evidence':sum(r['evidence_changed'] for r in auditout),'changed_answers_and_evidence':sum(r['changed'] and r['evidence_changed'] for r in auditout),'original_missing_answers_preserved':sum(r['original_answer_missing'] for r in auditout),'new_empty_raw_answers':sum(bool(a['ground_truth'].strip()) and not b['ground_truth'].strip() for a,b in zip(selected,repaired)),'reasons':dict(Counter(r['reason'] for r in auditout)),'scope_counts':diag['scope_counts'],'text_llm_candidates':sum(r['text_llm_candidate'] for r in auditout),'notes':['All selected questions preserved. No fabricated answers for native false premises.','Explicit reference mapping facts are not independent geographic adjudication.','Source Parquet files are not rewritten or scanned. No complete KG reconstruction.','Only selected annotated entity pairs are in the overlay. No assumption that absent materialized relations are false.','Evidence uses original geometries, not native KG retrieval. No claim or gold labels used to retrieve evidence.']}
    dump(out/'summary.json',summary); print(json.dumps(summary,indent=2))
    if summary['new_empty_raw_answers'] or len(selected)!=len(repaired): raise RuntimeError('Output invariant failed')
    if not overrides: LOG.warning('No spatial overrides found. Output is a no-op overlay; review mapping diagnostics.')
    if not changed: LOG.warning('No benchmark answers changed; review verified candidates and template coverage.')


if __name__=='__main__':
    logging.basicConfig(level=logging.INFO,format='%(asctime)s | %(levelname)s | %(message)s')
    main()
