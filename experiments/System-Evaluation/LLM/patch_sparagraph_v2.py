#!/usr/bin/env python3
"""Adjacency-aware partial patch of SpaRAGraph; preserve original directions and all benchmark answers. Python 3.10+, shapely, rdflib.
No inference, no network. Geometry/reference results are not independent gold.
"""
import argparse
import csv
import gzip
import json
import logging
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote

from rdflib.util import from_n3
from shapely import wkt

csv.field_size_limit(sys.maxsize)
GEO = 'http://www.opengis.net/ont/geosparql#'
SPATEX = 'http://spatex.org/'
IRI = re.compile(r'^\s*<([^>]+)>\s+<([^>]+)>\s+<([^>]+)>\s*\.\s*(?:#.*)?$')
TRIPLE = re.compile(r'^\s*<([^>]+)>\s+<([^>]+)>\s+(.+?)\s*\.\s*$')
STATES = dict(zip('01 02 04 05 06 08 09 10 11 12 13 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30 31 32 33 34 35 36 37 38 39 40 41 42 44 45 46 47 48 49 50 51 53 54 55 56 60 66 69 72 78'.split(), 'Alabama|Alaska|Arizona|Arkansas|California|Colorado|Connecticut|Delaware|District of Columbia|Florida|Georgia|Hawaii|Idaho|Illinois|Indiana|Iowa|Kansas|Kentucky|Louisiana|Maine|Maryland|Massachusetts|Michigan|Minnesota|Mississippi|Missouri|Montana|Nebraska|Nevada|New Hampshire|New Jersey|New Mexico|New York|North Carolina|North Dakota|Ohio|Oklahoma|Oregon|Pennsylvania|Rhode Island|South Carolina|South Dakota|Tennessee|Texas|Utah|Vermont|Virginia|Washington|West Virginia|Wisconsin|Wyoming|American Samoa|Guam|Northern Mariana Islands|Puerto Rico|Virgin Islands'.split('|')))
REL = {'within':'inside','contains':'contains','intersects':'intersects_with','adjacency':'touches','touches':'touches','overlaps':'overlaps','disjoint':'disjoint'}
REF_REL = {'sfWithin':'within','sfContains':'contains','sfIntersects':'intersects','sfTouches':'touches','sfOverlaps':'overlaps','sfDisjoint':'disjoint','sfEquals':'equals','sfCovers':'covers','sfCoveredBy':'coveredby'}
INVERSE = {'within':'contains','contains':'within','covers':'coveredby','coveredby':'covers'}


def op(path):
    return gzip.open(path,'rt',encoding='utf-8') if str(path).endswith('.gz') else open(path,encoding='utf-8')


def read_csv(path):
    with open(path,encoding='utf-8-sig',newline='') as f:
        return list(csv.DictReader(f))


def write_csv(path, rows, fields=None):
    fields = fields or list(dict.fromkeys(k for row in rows for k in row))
    with open(path,'w',encoding='utf-8',newline='') as f:
        wr = csv.DictWriter(f,fieldnames=fields,extrasaction='ignore')
        wr.writeheader(); wr.writerows(rows)


def write_jsonl(path, rows):
    with open(path,'w',encoding='utf-8') as f:
        for row in rows:
            f.write(json.dumps(row,ensure_ascii=False)+'\n')


def local(uri):
    return unquote(re.split(r'[/#]',uri.rstrip('/'))[-1]).replace('_',' ')


def norm(s):
    s = unicodedata.normalize('NFKD', s.casefold())
    s = ''.join(c for c in s if not unicodedata.combining(c))
    s = ' '.join(re.sub(r'[^\w]+|_', ' ', s).split())
    return re.sub(r'\bst\b', 'saint', s)


COUNTY_SUFFIX = (' county', ' parish', ' borough', ' census area', ' municipality',
                 ' city', ' city and borough', ' county equivalent')
STATE_CODES = {norm(name): code for code, name in STATES.items()}


def entity_key(name):
    n = norm(name)
    z = re.fullmatch(r'(?:zip(?:\s*code)?|zcta)\s*(\d{5})', n)
    if z: return ('zip', z[1])
    n = re.sub(r' (?:united states of america|united states|usa)$', '', n)
    for code, state in sorted(STATES.items(), key=lambda x: -len(x[1])):
        st = norm(state)
        if n in (st, 'the state of '+st, 'state of '+st, st+' state'):
            return ('state', code)
        if n.endswith(' '+st):
            base = n[:-len(st)].strip()
            if base.endswith(COUNTY_SUFFIX):
                return ('county', code, base)
    return None


def county_keys(code, name):
    n = norm(name)
    if not n or code not in STATES: return set()
    full = n if n.endswith(COUNTY_SUFFIX) else n+' county'
    return {('county', code, full)}


def metadata(paths, restrict=None):
    attrs, parents, geolink = defaultdict(lambda: defaultdict(set)), defaultdict(set), defaultdict(set)
    wanted = {'name','fullname','namelsad','statefp','countyfp','geoid','zcta5ce','mtfcc','adminlevel','osmlevel','label'}
    if isinstance(paths, (str, Path)):
        paths = [paths]
    for path in dict.fromkeys(paths):
        logging.info('Reading entity metadata: %s', path)
        with op(path) as f:
            for line in f:
                m = TRIPLE.match(line)
                if not m: continue
                s,p,o = m.groups()
                if restrict is not None and s not in restrict: continue
                prop = local(p).lower().replace(' ','')
                if p == GEO+'hasGeometry' and o.startswith('<') and o.endswith('>'):
                    geolink[s].add(o[1:-1]); continue
                if prop == 'hasupperadminunit' and o.startswith('<') and o.endswith('>'):
                    parents[s].add(o[1:-1]); continue
                if p == 'http://www.w3.org/1999/02/22-rdf-syntax-ns#type' and o.startswith('<'):
                    attrs[s]['type'].add(local(o[1:-1])); continue
                if prop.startswith('has'): prop = prop[3:]
                prop = re.sub(r'\d{2}$','',prop)
                if prop in wanted and o.startswith('"'):
                    attrs[s][prop].add(term_value(o))
    return attrs, parents, geolink


def keys_from_metadata(attrs, parents):
    """Build aliases from Census identifiers and GAUL names/state ancestry."""
    result = defaultdict(set)
    def get(a,k):
        v=a.get(k,set()); return next(iter(v)) if len(v)==1 else ''
    def labels(a):
        return a.get('name',set()) | a.get('fullname',set()) | a.get('namelsad',set()) | a.get('label',set())
    def level(a,n):
        return any(re.search(r'(?i)admin\s*unit\s*level\s*'+str(n)+r'$', x) for x in a.get('type',set())) or get(a,'adminlevel')==str(n)
    state_nodes = defaultdict(set)
    for s,a in attrs.items():
        state,county,geoid,zipc,mtfcc = [get(a,k) for k in ('statefp','countyfp','geoid','zcta5ce','mtfcc')]
        state=state.zfill(2) if state.isdigit() else state
        if not state and not zipc and (mtfcc=='G4020' or (not mtfcc and county.isdigit())) and re.fullmatch(r'\d{5}',geoid): state=geoid[:2]
        if not state and mtfcc=='G4000' and re.fullmatch(r'\d{2}',geoid): state=geoid
        if zipc or mtfcc=='G6350':
            z=zipc or geoid
            if re.fullmatch(r'\d{5}',z): result[s].add(('zip',z))
            continue
        is_county = mtfcc=='G4020' or (not mtfcc and state in STATES and ((county.isdigit() and (not geoid or geoid==state+county.zfill(3))) or (len(geoid)==5 and geoid.isdigit() and geoid.startswith(state) and bool(a.get('namelsad')) and any(norm(n).endswith(COUNTY_SUFFIX) for n in a['namelsad']))))
        is_state = mtfcc=='G4000' or (not mtfcc and state in STATES and not county and geoid==state)
        if is_county and state in STATES:
            if re.fullmatch(r'\d{5}',geoid) and geoid.startswith(state): result[s].add(('fips',geoid))
            elif county.isdigit() and len(county)<=3: result[s].add(('fips',state+county.zfill(3)))
            # NAMELSAD captures parish/borough/city etc. Prefer it over bare NAME.
            for name in a.get('namelsad',set()) or a.get('name',set()): result[s].update(county_keys(state,name))
        elif is_state and state in STATES:
            result[s].add(('state',state)); state_nodes[s].add(state)
        elif ('gaul_' in s.lower() or level(a,1)) and not is_county:
            for name in labels(a):
                first=norm(name.split(',')[0])
                if first in STATE_CODES and (level(a,1) or ('gaul_' in s.lower() and len(name.split(','))==2 and norm(name.split(',')[1]) in ('united states of america','united states','usa'))):
                    state_nodes[s].add(STATE_CODES[first])
            if len(state_nodes[s])==1: result[s].add(('state',next(iter(state_nodes[s]))))
    for s,a in attrs.items():
        if any(k[0] in ('zip','state','county') for k in result[s]): continue
        # GAUL ADM2: FullName is commonly "Pope, Illinois, United States of America".
        # Require a county-level class or GAUL URI plus state-parent/full-name evidence.
        if not ('gaul_' in s.lower() or level(a,2)): continue
        if level(a,0) or level(a,1) or any(level(a,n) for n in range(3,9)): continue
        codes={c for parent in parents.get(s,()) for c in state_nodes.get(parent,())}
        full_names=[]
        for name in a.get('fullname',set()):
            parts=[norm(x) for x in name.split(',')]
            if len(parts)==3 and parts[1] in STATE_CODES and parts[2] in ('united states of america','united states','usa'):
                codes.add(STATE_CODES[parts[1]]); full_names.append(parts[0])
        if len(codes)!=1: continue
        code=next(iter(codes))
        for name in set(full_names)|a.get('name',set()):
            result[s].update(county_keys(code,name))
    # Generic URI-like or natural-language labels in the original SpaTex graph.
    for s,a in attrs.items():
        if result[s]: continue
        if get(a,'mtfcc') or get(a,'geoid'): continue
        for name in labels(a):
            key=entity_key(name)
            if key: result[s].add(key)
    return result


def term_value(raw):
    v = from_n3(raw)
    return str(v)


def reference_index(paths, allow_zip, diagnostics=False):
    attrs, parents, geolink = metadata(paths)
    names=defaultdict(set)
    for node,keys in keys_from_metadata(attrs,parents).items():
        for key in keys:
            if key[0]!='zip' or allow_zip: names[key].add(node)
    if not diagnostics:
        return names,geolink
    subjects_by_type=defaultdict(set)
    for key,subjects in names.items(): subjects_by_type[key[0]].update(subjects)
    diag={'metadata_subjects':len(attrs), 'geometry_links':len(geolink),
          'property_subject_counts':dict(Counter(k for a in attrs.values() for k in a)),
          'reference_keys_by_type':dict(Counter(k[0] for k in names)),
          'reference_entities_by_type':{k:len(v) for k,v in subjects_by_type.items()},
          'reference_examples':{kind:[{'key':list(k),'entities':sorted(v)[:3]} for k,v in list((x for x in names.items() if x[0][0]==kind))[:5]] for kind in sorted(subjects_by_type)}}
    return names,geolink,diag


DIRECTIONS = ('north','northeast','east','southeast','south','southwest','west','northwest')
OPPOSITE = dict(zip(DIRECTIONS, DIRECTIONS[4:]+DIRECTIONS[:4]))


def direction_predicate(predicate):
    n = norm(local(predicate))
    # Supports original SpaTex long names and short adj_east / adj_NE names.
    short = {'n':'north','ne':'northeast','e':'east','se':'southeast','s':'south','sw':'southwest','w':'west','nw':'northwest'}
    m = re.fullmatch(r'(adjacent to and |adjacent |adj |cardinal |direction )?([a-z]+)(?: of)?', n)
    if not m: return None
    d = short.get(m[2],m[2])
    if d not in DIRECTIONS: return None
    return (bool(m[1] and m[1].startswith('adj')), d)


def adjacency_predicate(predicate):
    d=direction_predicate(predicate)
    return bool(d and d[0]) or norm(local(predicate)) in ('adjacent','adjacent to','adj','touches','sftouches')


def directions_for(index,a,b):
    result=set()
    for p in index.get((a,b),()):
        d=direction_predicate(p)
        if d: result.add(d[1])
    for p in index.get((b,a),()):
        d=direction_predicate(p)
        if d: result.add(OPPOSITE[d[1]])
    return result


def pair_index(edges):
    index=defaultdict(set)
    for a,p,b in edges: index[a,b].add(p)
    return index


def load_graph(path):
    edges = set(); nodes = set(); preds = Counter()
    with op(path) as f:
        for line in f:
            m = IRI.match(line)
            if not m: continue
            s,p,o = m.groups(); preds[p] += 1
            if not p.startswith(SPATEX): continue
            nodes.update((s,o))
            if local(p) in ('inside','contains','intersects with') or adjacency_predicate(p) or direction_predicate(p):
                edges.add((s,p,o))
    return edges,nodes,preds


def reference_nodes(path):
    nodes = set()
    with op(path) as f:
        for line in f:
            m = IRI.match(line)
            if m and m[2].startswith(GEO) and m[2].removeprefix(GEO) in REF_REL:
                nodes.update((m[1],m[3]))
    return nodes


def shared_entities(nodes, names, geolink, mapped_nodes, allow_zip, source_path):
    source_attrs, source_parents, _ = metadata(source_path, nodes)
    keys_by_node = keys_from_metadata(source_attrs,source_parents)
    ref_keys=defaultdict(set)
    for key, subjects in names.items():
        for node in subjects: ref_keys[node].add(key)
    shared=nodes & (mapped_nodes | set(geolink) | set(ref_keys))
    audit = []
    for node in sorted(nodes):
        keys=keys_by_node[node]
        key=entity_key(local(node))
        if key: keys.add(key)
        if node in shared: keys.update(ref_keys[node])
        types={k[0] for k in keys if k[0]!='fips'}
        if not types and any(k[0]=='fips' for k in keys): types={'county'}
        candidates=set(); method=''; target=''
        if len(types)>1: status='conflicting_entity_type'
        elif node in shared:
            candidates={node}; method='exact_uri'; target=node; status='linked'
        else:
            for kinds, label in (({'fips'},'census_fips'),({'county','state','zip'},'normalized_name_or_census_id')):
                sets=[names[k] for k in keys if k[0] in kinds and names.get(k)]
                if not sets: continue
                candidates=set.intersection(*sets)
                method=label
                if not candidates: status='conflicting_keys'; break
                if len(candidates)==1: target=next(iter(candidates)); status='linked'
                else:
                    # Prefer the unique representation actually used by the materialization.
                    materialized=candidates & mapped_nodes
                    if len(materialized)==1:
                        target=next(iter(materialized)); status='linked'; method+='_unique_materialized'
                    else: status='ambiguous'
                break
            else: status='missing_reference_entity'
        if 'zip' in types and not allow_zip and status in ('linked','missing_reference_entity'):
            status='zip_out_of_scope'
        elif target and not types:
            status='unknown_entity_type'
        audit.append({'source_entity':node,'topos_entity':target,'status':status,'method':method,'candidates':json.dumps(sorted(candidates)),'keys':json.dumps(sorted(keys))})
    # The graph reverse index requires one-to-one links. Do not silently overwrite collisions.
    by_target=defaultdict(list)
    for row in audit:
        if row['status']=='linked': by_target[row['topos_entity']].append(row)
    for rows in by_target.values():
        if len(rows)>1:
            exact=[r for r in rows if r['method']=='exact_uri']
            for r in rows:
                if len(exact)!=1 or r is not exact[0]: r['status']='target_collision'
    links={r['source_entity']:r['topos_entity'] for r in audit if r['status']=='linked'}
    source_by_key=defaultdict(set)
    for node in nodes:
        keys=set(keys_by_node[node])
        if node in links: keys.update(ref_keys[links[node]])
        for key in keys: source_by_key[key].add(node)
    return links,audit,source_by_key,shared


def load_geometry(paths, links, geolink):
    wanted={g for t in links.values() for g in geolink.get(t,())}
    values=defaultdict(set)
    if isinstance(paths,(str,Path)): paths=[paths]
    for path in dict.fromkeys(paths):
        with op(path) as f:
            for line in f:
                if GEO+'asWKT' not in line: continue
                m=TRIPLE.match(line)
                if m and m[1] in wanted and m[2]==GEO+'asWKT': values[m[1]].add(term_value(m[3]))
    result={}
    for t in links.values():
        ws={v for g in geolink.get(t,()) for v in values.get(g,())}
        if len(ws)==1: result[t]=next(iter(ws))
    return result


def load_reference(path, reverse):
    refs=defaultdict(set)
    with op(path) as f:
        for line in f:
            m=IRI.match(line)
            if not m: continue
            a,p,b=m.groups(); rel=REF_REL.get(p.removeprefix(GEO)) if p.startswith(GEO) else None
            if rel and a in reverse and b in reverse and a!=b:
                s,o=reverse[a],reverse[b]
                refs[s,o].add(rel); refs[o,s].add(INVERSE.get(rel,rel))
    return refs


def ref_values(relations):
    """Three-valued implications; contradictory facts invalidate the pair."""
    vals={k:None for k in ('within','contains','intersects','touches','overlaps','disjoint')}
    evidence=defaultdict(set)
    def put(k,v): evidence[k].add(v)
    for r in relations:
        if r in vals: put(r,True)
        if r=='disjoint':
            for k in ('within','contains','intersects','touches','overlaps'): put(k,False)
        else:
            put('intersects',True); put('disjoint',False)
        if r in ('within','contains','equals','overlaps','touches'):
            for k in ('within','contains','overlaps','touches'):
                if r=='equals': put(k,k in ('within','contains'))
                elif k!=r and not (r in ('within','contains') and k in ('within','contains')): put(k,False)
        # Covers is not assumed equivalent to contains in materialized data.
    if any(len(v)>1 for v in evidence.values()): return vals,True
    for k,v in evidence.items(): vals[k]=next(iter(v))
    return vals,False


class Reference:
    def __init__(self,links,raw,refs):
        self.links,self.raw,self.refs=links,raw,refs
    @lru_cache(maxsize=4096)
    def geom(self,t):
        text=self.raw.get(t,'').strip()
        if not text: return None
        if text.startswith('<'):
            crs,_,text=text.partition('>'); text=text.strip()
            if crs[1:] not in ('http://www.opengis.net/def/crs/OGC/1.3/CRS84','http://www.opengis.net/def/crs/EPSG/0/4326','http://www.opengis.net/def/crs/EPSG/0/4326/'): return None
        try:
            g=wkt.loads(text)
            if g.is_empty or not g.is_valid or g.geom_type not in ('Polygon','MultiPolygon'): return None
            # ToposKG stores WGS84 XY; reject geometries outside plausible bounds.
            x1,y1,x2,y2=g.bounds
            if not (-180<=x1<=x2<=180 and -90<=y1<=y2<=90): return None
            return g
        except Exception: return None
    @lru_cache(maxsize=250000)
    def check(self,a,b):
        unknown={k:None for k in ('within','contains','intersects','touches','overlaps','disjoint')}
        if a not in self.links or b not in self.links or a==b: return unknown,'unmapped_or_same_entity'
        vals,conflict=ref_values(self.refs.get((a,b),set()))
        if conflict: return unknown,'conflicting_materialization'
        ga,gb=self.geom(self.links[a]),self.geom(self.links[b])
        if ga is not None and gb is not None:
            try:
                computed={k:bool(getattr(ga,k)(gb)) for k in vals}
                if any(v is not None and computed[k]!=v for k,v in vals.items()): return unknown,'geometry_materialization_conflict'
                return computed,'wkt'
            except Exception: pass
        return vals,'materialized' if any(v is not None for v in vals.values()) else 'unknown'


def repair_graph(args, edges, preds, links, ref, out):
    # All existing non-directional pairs plus all mapped reference pairs.
    # No benchmark questions or gold answers are involved in this step.
    pair_set={tuple(sorted((a,b))) for a,b in ref.refs}
    if args.check_existing_geometries:
        pair_set.update(tuple(sorted((a,b))) for a,p,b in edges if a in links and b in links and a!=b and ref.links[a] in ref.raw and ref.links[b] in ref.raw)
    ref.patch_pairs=pair_set
    old_index=pair_index(edges)
    native_adj=defaultdict(set); native_dir=defaultdict(set)
    generic_adj={p for p in preds if p.startswith(SPATEX) and adjacency_predicate(p) and not direction_predicate(p)}
    for p in preds:
        if not p.startswith(SPATEX): continue
        d=direction_predicate(p)
        if d: (native_adj if d[0] else native_dir)[d[1]].add(p)
    supplemental=set()
    namespaces={local(p):p for p in preds if p.startswith(SPATEX) and local(p) in ('inside','contains','intersects with')}
    # Fail closed if the source graph uses another vocabulary.
    if not namespaces and not args.adjacency_only: logging.warning('No recognized non-directional predicates; only adjacency repairs can be applied')
    added=set(); deleted=set(); ledger=[]; counters=Counter(); direction_flags=[]
    directional_by_pair=defaultdict(list)
    for t in edges:
        if adjacency_predicate(t[1]):
            directional_by_pair[tuple(sorted((t[0],t[2])))].append(t)
    for i,(a,b) in enumerate(sorted(pair_set),1):
        values,method=ref.check(a,b)
        counters[method]+=1
        touch=values['touches']
        def edit(triple,operation,reason):
            x,p,y=triple
            if operation=='ADD':
                if triple in edges or triple in added: return
                added.add(triple)
            else:
                if triple not in edges or triple in deleted: return
                deleted.add(triple)
            ledger.append({'subject':x,'predicate':p,'object':y,'operation':operation,'reference_subject':links[x],'reference_object':links[y],'method':method,'intersection_policy':args.intersection_policy,'relation_values':json.dumps(values),'reason':reason})
        if touch is False:
            for x,p,y in directional_by_pair.get((a,b),()):
                edit((x,p,y),'DELETE','reference_refutes_adjacency')
                d=direction_predicate(p)
                if d:
                    # Retain direction independently. Do not invent a native composition predicate.
                    if len(native_dir[d[1]])==1:
                        edit((x,next(iter(native_dir[d[1]])),y),'ADD','preserve_original_direction')
                    else:
                        supplemental.add((x,SPATEX+d[1],y))
                direction_flags.append({'subject':x,'predicate':p,'object':y,'reference_method':method,'reason':'adjacency_removed; original_direction_preserved_separately'})
        elif touch is True:
            for x,y in ((a,b),(b,a)):
                directions=directions_for(old_index,x,y)
                if any(adjacency_predicate(p) for p in old_index.get((x,y),())): continue
                candidates=set().union(*(native_adj[d] for d in directions)) if directions else set()
                if len(directions)==1 and len(candidates)==1:
                    edit((x,next(iter(candidates)),y),'ADD','reference_confirms_adjacency_original_direction')
                elif len(generic_adj)==1:
                    edit((x,next(iter(generic_adj)),y),'ADD','reference_confirms_adjacency')
                else:
                    # Pure touching is known even if no original direction is available.
                    supplemental.add((x,GEO+'sfTouches',y))
                    direction_flags.append({'subject':x,'predicate':GEO+'sfTouches','object':y,'reference_method':method,'reason':'touch_confirmed; no_unique_native_directional_predicate'})
        if args.adjacency_only: continue
        for x,y,rev in ((a,b,False),(b,a,True)):
            for label,relation in (('inside','within'),('contains','contains'),('intersects with','intersects')):
                p=namespaces.get(label)
                if not p: continue
                rel=INVERSE.get(relation,relation) if rev else relation
                value=values[rel]
                if label=='intersects with' and args.intersection_policy=='conservative':
                    value=True if values['overlaps'] is True else (False if values['disjoint'] is True else None)
                if label=='intersects with' and args.intersection_policy=='native':
                    # SpaTex's generic overlap relation is not OGC sfIntersects.
                    if values['within'] is True or values['contains'] is True or values['disjoint'] is True or values['touches'] is True:
                        value=False
                    elif values['overlaps'] is True:
                        value=True
                    else: value=None
                triple=(x,p,y)
                if value is True and triple not in edges: added.add(triple); operation='ADD'
                elif value is False and triple in edges: deleted.add(triple); operation='DELETE'
                else: continue
                ledger.append({'subject':x,'predicate':p,'object':y,'operation':operation,'reference_subject':links[x],'reference_object':links[y],'method':method,'intersection_policy':args.intersection_policy,'relation_values':json.dumps({k:values[INVERSE.get(k,k)] if rev else v for k,v in values.items()}),'reason':'non_directional_reference_patch'})
        if i%10000==0: logging.info('KG pairs %d/%d',i,len(pair_set))
    def nt(t): return '<%s> <%s> <%s> .\n'%t
    with op(args.csz) as inp, (out/'CSZ_repaired.nt').open('w',encoding='utf-8') as dest:
        for line in inp:
            m=IRI.match(line)
            if m and m.groups() in deleted: continue
            dest.write(line if line.endswith('\n') else line+'\n')
        for t in sorted(added): dest.write(nt(t))
    for file,triples in [('additions.nt',added),('deletions.nt',deleted)]:
        (out/file).write_text(''.join(nt(t) for t in sorted(triples)),encoding='utf-8')
    (out/'supplemental_relations.nt').write_text(''.join(nt(t) for t in sorted(supplemental)),encoding='utf-8')
    # Augmented graph is for generic KG/LLM retrieval; native graph retains original predicate vocabulary.
    import shutil
    shutil.copyfile(out/'CSZ_repaired.nt',out/'CSZ_repaired_augmented.nt')
    with (out/'CSZ_repaired_augmented.nt').open('a',encoding='utf-8') as f:
        for t in sorted(supplemental): f.write(nt(t))
    ref.supplemental=supplemental
    write_csv(out/'repair_log.csv',ledger,['subject','predicate','object','operation','reference_subject','reference_object','method','intersection_policy','relation_values','reason'])
    write_csv(out/'directional_flags.csv',direction_flags,['subject','predicate','object','reference_method','reason'])
    return (edges-deleted)|added,{'directional_flags':len(direction_flags),'pairs':len(pair_set),'added':len(added),'deleted':len(deleted),'reference_methods':dict(counters),'adjacency_edges_deleted':sum(adjacency_predicate(p) for a,p,b in deleted),'adjacency_edges_added':sum(adjacency_predicate(p) for a,p,b in added),'supplemental_relations':len(supplemental),'directional_edges_preserved':sum(bool(direction_predicate(p)) for a,p,b in edges-deleted),'original_spatial_edges':len(edges),'retained_spatial_edges':len(edges-deleted),'repaired_spatial_edges':len((edges-deleted)|added)}


def row_id(row):
    if row.get('source_file') and row.get('source_row'):
        return Path(row['source_file']).name+':'+str(row['source_row']).strip()
    return None


def query_text(row): return (row.get('query') or row.get('question') or '').strip()


def answer_text(row): return str(row.get('truth',row.get('answer',''))).strip()


def match_rows(rows):
    ids={}; queries=defaultdict(list)
    for r in rows:
        key=row_id(r)
        if key:
            if key in ids: raise ValueError('Duplicate source ID: '+key)
            ids[key]=r
        if query_text(r): queries[(query_text(r),answer_text(r).lower())].append(r)
    def lookup(r):
        key=row_id(r); match=ids.get(key) if key else None
        if match:
            if query_text(match)!=query_text(r) or answer_text(match).lower()!=answer_text(r).lower(): raise ValueError('ID/query/truth mismatch: '+key)
            return match
        if key and ids: return None
        candidates=queries.get((query_text(r),answer_text(r).lower()),[])
        return candidates[0] if len(candidates)==1 else None
    return lookup


def relation_spec(text):
    n=norm(text)
    if n in ('none of the above','none of above','none'): return ('none',None)
    d=re.search(r'\b(northeast|northwest|southeast|southwest|north|south|east|west)(?: of)?$',n)
    if re.search(r'\b(?:adjacent|touch|touches|touching)\b',n): return ('touches',d[1] if d else None)
    if d: return ('direction',d[1])
    if re.search(r'\b(?:inside|within|contained in)\b',n): return ('within',None)
    if re.search(r'\bcontain(?:s)?\b',n): return ('contains',None)
    if re.search(r'\bintersect(?:s|ing)?\b',n): return ('intersects',None)
    if re.search(r'\boverlap(?:s|ping)?\b',n): return ('overlaps',None)
    if re.search(r'\bdisjoint\b',n): return ('disjoint',None)
    return (None,None)


# Match the fixed benchmark templates, not arbitrary spatial text.
REL_PATTERN = r'adjacent to and (?:northeast|northwest|southeast|southwest|north|south|east|west) of|adjacent to|inside of|inside|within|contained in|intersect(?:s)? with|intersect(?:s)?|contain(?:s)?|touch(?:es)?|overlap(?:s)?|disjoint from|(?:northeast|northwest|southeast|southwest|north|south|east|west) of'


def parse_question(q,typ):
    text=re.sub(r'^\s*query:\s*','',q,flags=re.I).strip()
    if typ in ('checkbox','radio'):
        parts=re.split(r'\bOptions:\s*',text,maxsplit=1,flags=re.I)
        if len(parts)!=2: return None
        head,tail=parts
        opts=re.split(r'(?:^|\s)([a-e])\.\s+',tail.strip(),flags=re.I)
        if len(opts)<3: return None
        options={opts[i].lower():opts[i+1].strip().rstrip('.') for i in range(1,len(opts)-1,2)}
        if len(options)!=(len(opts)-1)//2: return None
        if typ=='checkbox':
            m=re.search(r'select all options that\s+(?:are\s+)?('+REL_PATTERN+r')\s+(.+?)\?',head,re.I)
            if m: return {k:(v,m[2].strip(),relation_spec(m[1])) for k,v in options.items() if relation_spec(v)[0]!='none'}, [k for k,v in options.items() if relation_spec(v)[0]=='none'], options
        else:
            m=re.search(r'relationship of (.+?) in relation to (.+?) in terms of geography',head,re.I)
            if m: return {k:(m[1].strip(),m[2].strip(),relation_spec(v)) for k,v in options.items() if relation_spec(v)[0]!='none'}, [k for k,v in options.items() if relation_spec(v)[0]=='none'],options
        return None
    m=re.fullmatch(r'(?:is|does|are) (.+?) ('+REL_PATTERN+r') (.+)',text.rstrip('?'),re.I)
    if m: return {'answer':(m[1].strip(),m[3].strip(),relation_spec(m[2]))},[],{'answer':m[1]}
    return None


def parse_gold(s,typ):
    if typ=='yesno':
        if s.lower() in ('yes','true','1'): return True
        if s.lower() in ('no','false','0'): return False
        raise ValueError('Unsupported Boolean truth: '+s)
    parts=[p.strip().lower() for p in s.split(',') if p.strip()]
    if not parts or not all(re.fullmatch('[a-e]',p) for p in parts) or (typ=='radio' and len(parts)!=1):
        raise ValueError('Empty or invalid choice truth: '+s)
    return parts[0] if typ=='radio' else sorted(set(parts))


def format_gold(value,typ,old):
    if typ=='yesno':
        if old.lower() in ('yes','no'): return 'yes' if value else 'no'
        if old.lower() in ('1','0'): return '1' if value else '0'
        return str(value).lower()
    return value if typ=='radio' else ','.join(value)


def supported_option(ref,old_index,a,b,spec,allow_nonadj,policy):
    relation,direction=spec
    if not a or not b: return None,'unlinked_original_label'
    if relation=='direction': return None,'original_direction_label'
    if tuple(sorted((a,b))) not in ref.patch_pairs: return None,'outside_reference_scope_original_label'
    vals,method=ref.check(a,b)
    if relation=='touches':
        touch=vals['touches']
        if touch is False: return False,method+':adjacency_refuted'
        if touch is True:
            if not direction: return True,method+':adjacency_confirmed'
            directions=directions_for(old_index,a,b)
            if direction in directions: return True,method+':adjacency_and_original_direction'
            if len(directions)==1: return False,method+':different_original_direction'
            return None,'direction_not_available_original_label'
        return None,'adjacency_unknown_original_label'
    if not allow_nonadj or relation not in vals: return None,'original_label'
    value=vals[relation]
    if relation=='intersects' and policy=='conservative':
        value=True if vals['overlaps'] is True else (False if vals['disjoint'] is True else None)
    elif relation=='intersects' and policy=='native':
        value=False if any(vals[k] is True for k in ('within','contains','disjoint','touches')) else (True if vals['overlaps'] is True else None)
    return value,method if value is not None else 'reference_unknown_original_label'


def prepare_questions(args,ref,source_by_key,old_edges,new_edges,out):
    selected=read_csv(args.questions)
    audit_path=args.audit_results/'question_results.csv' if args.audit_results.is_dir() else args.audit_results
    audits=read_csv(audit_path); verified=read_csv(args.verified)
    audit_lookup=match_rows(audits); verified_lookup=match_rows(verified)
    if not selected: raise ValueError('Selected questions are empty')
    def uri(name):
        key=entity_key(name); ss=source_by_key.get(key,set())
        return next(iter(ss)) if len(ss)==1 else None
    old_index=pair_index(old_edges); new_index=pair_index(new_edges | getattr(ref,'supplemental',set()))
    def evidence(idx,a,b):
        return [[x,p,y] for x,y in ((a,b),(b,a)) for p in sorted(idx.get((x,y),()))]
    original_rows=[]; repaired_rows=[]; changed_rows=[]; pairs=[]; coverage=[]; checks=[]
    qrows=[]; rrows=[]; atomic_q=[]; atomic_r=[]; seen=set(); matched=set()
    for i,row in enumerate(selected,1):
        ar=audit_lookup(row) or {}; vr=verified_lookup(row)
        qid=row_id(row) or row_id(ar) or 'selected:'+str(i)
        if qid in seen: raise ValueError('Duplicate question ID '+qid)
        seen.add(qid)
        q=query_text(row); truth=answer_text(row); status=ar.get('status','missing_audit')
        if vr:
            matched.add(row_id(vr) or query_text(vr))
            if status!='gold_inconsistent': raise ValueError('Verified row does not match earlier inconsistency: '+qid)
        final='confirmed_inconsistent' if vr else ('unverifiable' if status=='gold_inconsistent' else status)
        typ=(row.get('source_type') or ar.get('source_type') or row.get('type') or '').lower()
        if typ in ('yes_no','yes/no','boolean','yes-no'): typ='yesno'
        if typ not in ('checkbox','radio','yesno'): typ='checkbox' if 'select all options' in q.lower() else ('radio' if 'select exactly one' in q.lower() else 'yesno')
        # Fail rather than silently export invalid original gold. False is a valid answer.
        try: original=parse_gold(truth,typ)
        except ValueError as e: raise ValueError(f'{qid}: {e}') from e
        corrected=original; parsed=parse_question(q,typ); reference={}; details={}; ids=set(); final_flags={}; provenance={}; reason='original_retained_unsupported_template'
        if parsed:
            claims,none,options=parsed
            if len(none)>1: raise ValueError(f'{qid}: multiple none-of-the-above options')
            if typ!='yesno' and not set([original] if typ=='radio' else original)<=set(options): raise ValueError(f'{qid}: original option absent from question')
            original_flags={k:(original if typ=='yesno' else (k==original if typ=='radio' else k in original)) for k in options}
            final_flags=dict(original_flags); provenance={k:'original_label' for k in options}
            for k,(name,target,spec) in claims.items():
                a,b=uri(name),uri(target); ids.update(x for x in (a,b) if x)
                # Apply newly supported adjacency changes independently of the old audit shortlist;
                # retain previous manually approved non-adjacency corrections unless adjacency-only.
                v,method=supported_option(ref,old_index,a,b,spec,not args.adjacency_only and bool(vr),args.intersection_policy)
                # In radio questions, a refuted adjacency may leave a trusted plain
                # direction as the appropriate alternative. This is not an independent
                # topological verification of that direction.
                if typ=='radio' and spec[0]=='direction' and a and b and tuple(sorted((a,b))) in ref.patch_pairs:
                    vals,dm=ref.check(a,b)
                    directions=directions_for(old_index,a,b)
                    if vals['touches'] is False and directions=={spec[1]}:
                        final_flags[k]=True; provenance[k]=dm+':original_direction_after_adjacency_removal'
                details[k]=(a,b,name,target,spec,method)
                if v is not None:
                    reference[k]=v; final_flags[k]=v; provenance[k]=method
            if none and reference:
                n=none[0]; final_flags[n]=not any(final_flags[k] for k in claims)
                provenance[n]='hybrid_none_complement'
                if all(k in reference for k in claims): reference[n]=not any(reference[k] for k in claims)
            if typ=='checkbox':
                candidate=sorted(k for k,v in final_flags.items() if v)
                if candidate: corrected=candidate
                else:
                    # Malformed/no-none template: preserve original label, flag instead of inventing a choice.
                    reason='unresolved_empty_candidate_original_retained'
            elif typ=='radio':
                candidates=[k for k,v in final_flags.items() if v]
                # Prefer a confirmed combined relation over the corresponding
                # less-specific plain direction for a 'best describes' radio question.
                confirmed_combined=[k for k in candidates if reference.get(k) is True and k in details and details[k][4][0]=='touches' and details[k][4][1]]
                if len(confirmed_combined)==1 and original in details and details[original][4][0]=='direction' and details[original][4][1]==details[confirmed_combined[0]][4][1]:
                    corrected=confirmed_combined[0]
                elif len(candidates)==1: corrected=candidates[0]
                elif original in candidates: corrected=original
                else: reason='unresolved_radio_conflict_original_retained'
            else: corrected=final_flags['answer']
            if not reason.startswith('unresolved'):
                reason=('partially_repaired' if corrected!=original else 'original_retained') if reference else 'original_retained_no_reference'
            # Final labels must describe the actual exported answer, including unresolved fallback.
            proposed_flags=dict(final_flags)
            final_flags={k:(corrected if typ=='yesno' else (k==corrected if typ=='radio' else k in corrected)) for k in options}
            for k in final_flags:
                if proposed_flags[k]!=final_flags[k]: provenance[k]='original_label_or_radio_selection_fallback'
            for k,name in options.items():
                a,b,subject,target,spec,method=details.get(k,(None,None,name,'',('none',None),'none_of_above_logic'))
                checks.append({'id':qid,'option':k,'option_text':name,'target':target,'relation':spec[0],'direction':spec[1],'source_entity':a or '', 'target_entity':b or '', 'original_option_gold':original_flags[k],'reference_option_gold':reference.get(k,''),'repaired_option_gold':final_flags[k],'reference_method':method,'answer_provenance':provenance[k],'audit_status':final,'changed':final_flags[k]!=original_flags[k],'original_pair_triples':json.dumps(evidence(old_index,a,b)),'repaired_pair_triples':json.dumps(evidence(new_index,a,b))})
                if k in details and k in reference and final_flags[k]==reference[k] and spec[0] is not None:
                    aid=qid+':'+k
                    verb={'within':'is inside','contains':'contains','intersects':'intersects','touches':'is adjacent to','overlaps':'overlaps','disjoint':'is disjoint from'}.get(spec[0])
                    if spec[0]=='touches' and spec[1]: verb='is adjacent to and '+spec[1]+' of'
                    if verb:
                        atomic_q.append({'id':aid,'parent_id':qid,'question':f'Is the following geographic statement true? {subject} {verb} {target}.','answer_type':'boolean','original_gold':original_flags[k],'entity_ids':[a,b]})
                        atomic_r.append({'id':aid,'mapping_status':'verified','repair_status':'complete','corrected_gold':reference[k],'adjudication_status':'pending','adjudicated_gold':None,'reference_method':method,'parent_audit_status':final})
        if not parsed:
            if typ=='yesno': final_flags={'answer':original}
            else:
                # Extract labels even when a question's relation template is unrecognized.
                parts=re.split(r'\bOptions:\s*',q,maxsplit=1,flags=re.I)
                letters=re.findall(r'(?:^|\s)([a-e])\.\s+',parts[1],flags=re.I) if len(parts)==2 else []
                keys=list(dict.fromkeys(k.lower() for k in letters))
                keys=list(dict.fromkeys(keys+([original] if typ=='radio' else original)))
                final_flags={k:(k==original if typ=='radio' else k in original) for k in keys}
            provenance={k:'original_label_unsupported_template' for k in final_flags}
        if corrected is None or corrected==[] or corrected=='': raise AssertionError(f'{qid}: empty corrected answer')
        changed=corrected!=original; new_truth=format_gold(corrected,typ,truth) if changed else truth
        base={**row,'id':qid,'query':q,'truth':truth,'source_type':typ}
        original_rows.append(base); repaired_rows.append({**base,'truth':new_truth})
        if changed: changed_rows.append({**base,'original_truth':truth,'repaired_truth':new_truth,'repair_status':reason})
        fully_known=bool(parsed and final_flags and set(reference)==set(final_flags) and all(reference[k]==v for k,v in final_flags.items()))
        atype={'yesno':'boolean','checkbox':'set','radio':'text'}[typ]
        pair={'id':qid,'question':q,'answer_type':atype,'original_gold':original,'corrected_gold':corrected,'original_truth_raw':truth,'repaired_truth_raw':new_truth,'reference_option_gold':reference,'repaired_option_gold':final_flags,'option_provenance':provenance,'audit_status':final,'repair_status':reason,'fully_reference_supported':fully_known,'entity_ids':sorted(ids),'adjudication_status':'pending','adjudicated_gold':None}
        pairs.append(pair)
        coverage.append({'id':qid,'question':q,'original_truth':truth,'repaired_truth':new_truth,'audit_status':status,'final_audit_status':final,'changed':changed,'fully_reference_supported':fully_known,'reference_options':len(reference),'reason':reason})
        qrows.append({'id':qid,'question':q,'answer_type':atype,'original_gold':original,'entity_ids':sorted(ids)})
        rrows.append({'id':qid,'mapping_status':'verified' if fully_known else 'pending','repair_status':'complete' if fully_known else 'partial','corrected_gold':corrected,'adjudication_status':'pending','adjudicated_gold':None,'reference_option_gold':reference,'repaired_option_gold':final_flags,'option_provenance':provenance,'audit_status':final})
        logging.info('[%d/%d] %s | %s | %s -> %s | %s',i,len(selected),qid,final,truth,new_truth,reason)
    if len(matched)!=len(verified): logging.warning('Matched %d/%d verified rows',len(matched),len(verified))
    write_csv(out/'original_questions.csv',original_rows); write_csv(out/'repaired_questions.csv',repaired_rows)
    write_csv(out/'changed_questions.csv',changed_rows,list(dict.fromkeys([*original_rows[0],'original_truth','repaired_truth','repair_status'])))
    write_csv(out/'question_audit.csv',coverage)
    write_csv(out/'option_checks.csv',checks,['id','option','option_text','target','relation','direction','source_entity','target_entity','original_option_gold','reference_option_gold','repaired_option_gold','reference_method','answer_provenance','audit_status','changed','original_pair_triples','repaired_pair_triples'])
    for name,rows in [('answer_pairs',pairs),('questions',qrows),('repairs',rrows),('atomic_questions',atomic_q),('atomic_repairs',atomic_r)]: write_jsonl(out/(name+'.jsonl'),rows)
    for folder,rows in [('original',original_rows),('repaired',repaired_rows)]:
        dest=out/folder; dest.mkdir(exist_ok=True)
        for typ in ('checkbox','yesno','radio'):
            write_csv(dest/f'queries_{typ}.csv',[r for r in rows if r['source_type']==typ],['query','truth'])
    return {'selected':len(selected),'original_rows':len(original_rows),'repaired_rows':len(repaired_rows),'empty_corrected_answers':sum(r['corrected_gold'] is None or r['corrected_gold']==[] or r['corrected_gold']=='' for r in rrows),'changed_rows':len(changed_rows),'unchanged_rows':len(selected)-len(changed_rows),'verified_rows_matched':len(matched),'fully_reference_supported':sum(p['fully_reference_supported'] for p in pairs),'atomic_pairs':len(atomic_q),'atomic_changed':sum(q['original_gold']!=r['corrected_gold'] for q,r in zip(atomic_q,atomic_r)),'final_audit_status':dict(Counter(r['final_audit_status'] for r in coverage)),'reconstruction_status':dict(Counter(r['reason'] for r in coverage))}


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    for arg in ('csz','reference-kg','mappings','out-dir'):
        ap.add_argument('--'+arg,required=True,type=Path)
    for arg in ('questions','audit-results','verified'):
        ap.add_argument('--'+arg,type=Path)
    ap.add_argument('--entities','--entity-metadata',action='append',type=Path,default=[],help='Entity metadata N-Triples; repeat for Census and GAUL files')
    ap.add_argument('--entity-links', type=Path, help='Optional manually verified CSV with source_entity,topos_entity columns')
    ap.add_argument('--audit-link-columns', action='append', default=[], metavar='SOURCE_COLUMN,REFERENCE_COLUMN', help='Reuse explicit, already verified entity URI pairs from atomic_checks.csv; repeat for each endpoint')
    ap.add_argument('--atomic-checks', type=Path, help='Override path to atomic_checks.csv')
    ap.add_argument('--check-existing-geometries', action='store_true', help='Also inspect existing KG edges with both reference geometries, even without materialized relation')
    ap.add_argument('--adjacency-only',action='store_true',help='Do not apply earlier non-directional containment/intersection repairs')
    ap.add_argument('--links-only',action='store_true',help='Export and inspect links without changing the graph')
    ap.add_argument('--allow-zcta',action='store_true',help='Opt in only if ZCTA geometry vintage and semantics are validated')
    ap.add_argument('--intersection-policy',choices=('conservative','native','ogc'),default='conservative')
    args=ap.parse_args(); out=args.out_dir; out.mkdir(parents=True,exist_ok=True)
    if not args.links_only and not all((args.questions,args.audit_results,args.verified)):
        ap.error('--questions, --audit-results and --verified are required for reconstruction')
    if not args.links_only:
        for i,row in enumerate(read_csv(args.questions),1):
            q=query_text(row); typ=(row.get('source_type') or row.get('type') or '').lower()
            if typ not in ('checkbox','radio','yesno'):
                typ='checkbox' if 'select all options' in q.lower() else ('radio' if 'select exactly one' in q.lower() else 'yesno')
            try: parse_gold(answer_text(row),typ)
            except ValueError as exc: ap.error(f'Invalid original gold at input row {i}: {exc}')
    if args.csz.resolve() in {(out/'CSZ_repaired.nt').resolve(),(out/'CSZ_repaired_augmented.nt').resolve()}: ap.error('Output cannot overwrite input KG')
    logging.info('Reading original KG')
    edges,nodes,preds=load_graph(args.csz)
    logging.info('Found %d entity URIs and %d spatial edges',len(nodes),len(edges))
    if not nodes: ap.error('No SpaTex spatial vocabulary recognized in CSZ.nt')
    # Include ZIP metadata in the lookup even if ZIP geometries are excluded.
    paths=list(dict.fromkeys(p.resolve() for p in [args.reference_kg,*args.entities]))
    names,geolink,metadata_diag=reference_index(paths,True,diagnostics=True)
    mapped_nodes=reference_nodes(args.mappings)
    logging.info('Metadata index: %s',json.dumps(metadata_diag['reference_entities_by_type']))
    metadata_diag['metadata_files']=[str(p) for p in paths]
    metadata_diag['materialized_entities_by_type']={kind:len({node for k,v in names.items() if k[0]==kind for node in v if node in mapped_nodes}) for kind in ('state','county','zip','fips')}
    metadata_diag['source_examples']=[{'uri':n,'key':entity_key(local(n))} for n in sorted(nodes) if (entity_key(local(n)) or ('',))[0] in ('state','county')][:12]
    if not any(k[0] in ('state','county','fips') for k in names):
        logging.warning('No county/state reference keys. Check that --entities includes county/state Census or GAUL metadata, not only ZCTAs.')
    (out/'link_diagnostics.json').write_text(json.dumps(metadata_diag,indent=2,ensure_ascii=False),encoding='utf-8')
    links,link_audit,source_by_key,shared=shared_entities(nodes,names,geolink,mapped_nodes,args.allow_zcta,args.csz)
    if args.entity_links or args.audit_link_columns:
        explicit=[]
        if args.entity_links: explicit.extend(read_csv(args.entity_links))
        if args.audit_link_columns:
            audit_file=args.atomic_checks or (args.audit_results/'atomic_checks.csv' if args.audit_results and args.audit_results.is_dir() else None)
            if audit_file is None: ap.error('Provide --atomic-checks when audit directory is unavailable')
            atomic=read_csv(audit_file)
            for spec in args.audit_link_columns:
                fields=spec.split(',')
                if len(fields)!=2 or not atomic or not all(k in atomic[0] for k in fields):
                    raise ValueError('Unknown atomic URI columns: '+spec+'; available: '+str(list(atomic[0]) if atomic else []))
                explicit.extend({'source_entity':r[fields[0]],'topos_entity':r[fields[1]]} for r in atomic)
        manual={}; targets=set(); seen_pairs=set()
        for row in explicit:
            a=row['source_entity'].strip().strip('<>'); b=row['topos_entity'].strip().strip('<>')
            if not a or not b or (a,b) in seen_pairs: continue
            seen_pairs.add((a,b))
            if a not in nodes or b not in (mapped_nodes | set(geolink)):
                raise ValueError('Manual link not found in source/reference: '+a+' -> '+b)
            if a in manual or b in targets: raise ValueError('Duplicate manual source or target: '+a+' -> '+b)
            manual[a]=b; targets.add(b)
        by_source={row['source_entity']:row for row in link_audit}
        for a,b in manual.items():
            if not args.allow_zcta and ((entity_key(local(a)) or ('',))[0]=='zip' or by_source[a]['status']=='zip_out_of_scope'):
                continue
            for x,t in list(links.items()):
                if t==b and x!=a:
                    del links[x]; by_source[x]['status']='target_collision_manual'
            links[a]=b; by_source[a].update(status='linked',method='manual_verified',topos_entity=b,candidates=json.dumps([b]))
            for key, ids in names.items():
                if b in ids: source_by_key[key].add(a)
    write_csv(out/'entity_links.csv',link_audit)
    logging.info('Exact shared URIs: %d/%d; total linked in repair scope: %d',len(shared),len(nodes),len(links))
    logging.info('Materialization URI overlap: %d/%d',len(nodes & mapped_nodes),len(mapped_nodes))
    counts=dict(Counter(r['status'] for r in link_audit))
    methods=dict(Counter(r['method'] for r in link_audit if r['status']=='linked'))
    link_summary={'source_entities':len(nodes),'linked_in_scope':len(links),'linked_to_materialization':sum(t in mapped_nodes for t in links.values()),'status':counts,'methods':methods,'exact_uri_overlap':len(shared),'reference_entities_by_type':metadata_diag['reference_entities_by_type'],'materialized_entities_by_type':metadata_diag['materialized_entities_by_type'],'zip_identity_matches':sum(r['status']=='zip_out_of_scope' and bool(r['topos_entity']) for r in link_audit)}
    (out/'link_summary.json').write_text(json.dumps(link_summary,indent=2),encoding='utf-8')
    logging.info('Link summary: %s',json.dumps(link_summary))
    if args.links_only: return
    if not links: logging.warning('No linked entities: exporting unchanged graph and benchmark, with zero verified patches. Inspect diagnostics.')
    refs=load_reference(args.mappings,{t:s for s,t in links.items()})
    raw=load_geometry(paths,links,geolink)
    logging.info('Loaded %d directed reference pairs and %d WKT geometries',len(refs),len(raw))
    ref=Reference(links,raw,refs)
    new_edges,kg_summary=repair_graph(args,edges,preds,links,ref,out)
    q_summary=prepare_questions(args,ref,source_by_key,edges,new_edges,out)
    summary={'kg':kg_summary,'questions':q_summary,'entity_link_status':dict(Counter(r['status'] for r in link_audit)),'entity_identity':'exact_uri_then_metadata','link_methods':methods,'linked_to_materialization':link_summary['linked_to_materialization'],'shared_entity_uris':len(shared),'materialization_uri_overlap':len(nodes & mapped_nodes),'materialization_entity_uris':len(mapped_nodes),'intersection_policy':args.intersection_policy,'allow_zcta':args.allow_zcta,'notes':['Reference WKT assumed WGS84 XY. Original directions trusted; adjacency updated only in reference-supported pairs. No direction recomputation. Supplemental relations retained in augmented graph.','Partial gold retains unverified original labels; reference-derived answers are not independently adjudicated.','CSZ_repaired.nt uses recognized original predicate vocabulary; CSZ_repaired_augmented.nt includes supplemental direction/touch facts for generic retrieval. Native composition of supplemental predicates is not established.','No benchmark gold answers were used to patch the graph.']}
    (out/'summary.json').write_text(json.dumps(summary,indent=2),encoding='utf-8')
    print(json.dumps(summary,indent=2))
    if not kg_summary['added'] and not kg_summary['deleted'] and not kg_summary['supplemental_relations'] and not q_summary['changed_rows']:
        logging.warning('No supported graph or answer edits were found. Outputs are preserved baselines, not a successful repair.')

if __name__=='__main__':
    logging.basicConfig(level=logging.INFO,format='%(asctime)s | %(levelname)s | %(message)s')
    main()
