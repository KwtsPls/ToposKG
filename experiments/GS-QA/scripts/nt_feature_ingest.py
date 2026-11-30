#!/usr/bin/env python3
"""Streaming ToposKG N-Triples -> GS-QA feature catalog adapter.

Three bounded-memory file passes (discovery, feature metadata, geometry literals)
make this independent of NT triple ordering and avoid loading whole KGs into RAM.
Only ontology-backed categories/OSM tags are indexed.  Not an RDF reasoner.
"""
import gzip
import json
import re
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path

from rdflib import Graph, Literal, URIRef
from rdflib.namespace import RDF, RDFS

TOP = 'http://toposkg.di.uoa.gr/ontology/'
GEO = 'http://www.opengis.net/ont/geosparql#'
RDF_TYPE = str(RDF.type)
HAS_GEOMETRY = GEO + 'hasGeometry'
AS_WKT = GEO + 'asWKT'
WIKIDATA = TOP + 'hasWikidataLink'
SOURCE_ID = TOP + 'hasSourceId'
SOURCE = TOP + 'hasSource'
NAME = TOP + 'hasName'
FULL_NAME = TOP + 'hasFullName'
RDFS_LABEL = str(RDFS.label)

TABLES = ('pois','lakes','parks','regions','roads','waterbodies','rivers','forests','mountains')
BITS = {name: 1 << i for i, name in enumerate(TABLES)}
ALL_BITS = sum(BITS.values())
HEAD = re.compile(rb'^(<[^>]+>|_:[^ ]+)\s+<([^>]+)>\s+')
QUOTED = re.compile(rb'^"(?:\\.|[^"\\])*"',re.S)
URL_OSM = re.compile(r'openstreetmap\.org/(?:node|way|relation)/(\d+)')
COUNT_BATCH = 15000


def list_nt_files(path):
    path = Path(path).expanduser().resolve()
    if path.is_file() and (path.name.endswith(('.nt','.nt.gz','.ntriples','.ntriples.gz'))):
        return [path]
    if path.is_dir():
        files = (p for p in path.rglob('*') if p.is_file())
        return sorted(p for p in files if p.name.endswith(('.nt','.nt.gz','.ntriples','.ntriples.gz')))
    raise ValueError(f'Not a valid NT file/directory: {path}')


def parse_input_sources(specifications):
    """Return {absolute_path: desired_table_mask}. One source can serve many tables."""
    sources={}
    for spec in specifications:
        table, sep, path = spec.partition(':')
        table=table.lower().strip()
        if not sep or (table != 'auto' and table not in BITS):
            raise ValueError('Expected TABLE:PATH (TABLE is auto or one of: '+', '.join(TABLES)+')')
        files=list_nt_files(path)
        if not files:
            raise ValueError(f'No .nt or .nt.gz files in {path}')
        mask = ALL_BITS if table == 'auto' else BITS[table]
        for p in files:
            sources[p] = sources.get(p, 0) | mask
    return sources


def nt_lines(path):
    opener=gzip.open if str(path).endswith('.gz') else open
    with opener(path,'rb',buffering=1024*1024) if opener is open else opener(path,'rb') as handle:
        yield from handle


def triples(path, predicates=None):
    for line in nt_lines(path):
        if not line or line.startswith(b'#'):
            continue
        m=HEAD.match(line)
        if m is None:
            continue
        pred=m.group(2).decode('utf-8','replace')
        if predicates is not None and pred not in predicates:
            continue
        subj=m.group(1).decode('utf-8','replace')
        if subj.startswith('<'):
            subj=subj[1:-1]
        raw=line[m.end():].strip()
        if not raw:
            continue
        if raw.startswith(b'<'):
            end=raw.find(b'>')
            if end < 0: continue
            val=raw[1:end].decode('utf-8','replace')
            yield subj,pred,val,True
        elif raw.startswith(b'_'):
            val=raw.split(None,1)[0].decode('utf-8','replace')
            yield subj,pred,val,True
        elif raw.startswith(b'"'):
            quoted=QUOTED.match(raw)
            if quoted is None: continue
            try:
                # JSON's decoder handles N-Triples escapes except \\UXXXXXXXX.
                token=quoted.group(0).decode('utf-8')
                token=re.sub(r'\\U([0-9a-fA-F]{8})', lambda x: chr(int(x.group(1),16)),token)
                val=json.loads(token)
            except (UnicodeError, ValueError):
                continue
            yield subj,pred,val,False


def property_map(ontology):
    """Read topos:osmKey/osmValue directly from the supplied ontology."""
    g=Graph()
    g.parse(str(ontology),format='turtle')
    props={}
    osm_key=URIRef(TOP+'osmKey')
    osm_value=URIRef(TOP+'osmValue')
    for p,k in g.subject_objects(osm_key):
        if not isinstance(p,URIRef) or not isinstance(k,Literal):
            continue
        v=next(g.objects(p,osm_value),None)
        props[str(p)]=(str(k),str(v) if v is not None else None)
    # Use all subclasses in the supplied ontology, not just manually enumerated names.
    subclass={}
    for c,parent in g.subject_objects(RDFS.subClassOf):
        if isinstance(c,URIRef) and isinstance(parent,URIRef):
            subclass.setdefault(str(c),set()).add(str(parent))
    class_tags={}
    for c,tag in g.subject_objects(URIRef(TOP+'osmTag')):
        if not isinstance(c,URIRef) or not isinstance(tag,Literal):
            continue
        txt=str(tag)
        if '=' in txt:
            k,v=txt.split('=',1)
            if v and v != '*' and k in ('water','waterway','natural','leisure','landuse','highway','amenity','tourism'):
                class_tags[str(c)]=(k,v)
    return props,subclass,class_tags


def ancestor_of(cls,target,subclasses):
    stack=[cls]
    seen=set()
    while stack:
        item=stack.pop()
        if item==target:return True
        if item in seen:continue
        seen.add(item)
        stack.extend(subclasses.get(item,()))
    return False


def type_bits(cls,subclasses):
    mask=0
    if ancestor_of(cls,TOP+'AdministrativeUnit',subclasses):
        mask|=BITS['regions']
    if ancestor_of(cls,TOP+'Lake',subclasses) or ancestor_of(cls,TOP+'Reservoir',subclasses) or ancestor_of(cls,TOP+'Pond',subclasses):
        mask|=BITS['lakes']
    if ancestor_of(cls,TOP+'Waterbody',subclasses):
        mask|=BITS['waterbodies']
    if ancestor_of(cls,TOP+'River',subclasses) or ancestor_of(cls,TOP+'Stream',subclasses):
        mask|=BITS['rivers']
    if ancestor_of(cls,TOP+'Forest',subclasses):
        mask|=BITS['forests']
    if ancestor_of(cls,TOP+'Mountain',subclasses):
        mask|=BITS['mountains']
    if ancestor_of(cls,TOP+'POI',subclasses):
        mask|=BITS['pois']
    return mask


def tag_bits(key,value):
    v=str(value).lower()
    if key=='highway':return BITS['roads']
    if key=='waterway':return BITS['roads']|BITS['rivers']
    if key=='water':
        return (BITS['lakes']|BITS['waterbodies']) if v in ('lake','reservoir','pond','oxbow','lagoon','basin') else BITS['waterbodies']
    if key=='natural':
        if v=='water':return BITS['waterbodies']
        if v in ('wood','forest'):return BITS['forests']
    if key=='landuse' and v=='forest':return BITS['forests']
    if key=='leisure' and v in ('park','garden','nature_reserve'):return BITS['parks']
    if key in ('amenity','tourism'):return BITS['pois']
    return 0


def stage_open(path):
    db=sqlite3.connect(path)
    db.execute('PRAGMA journal_mode=OFF')
    db.execute('PRAGMA synchronous=OFF')
    db.execute('PRAGMA cache_size=-131072')
    db.execute('PRAGMA temp_store=MEMORY')
    db.execute('CREATE TABLE candidates(uri TEXT PRIMARY KEY,bits INTEGER NOT NULL) WITHOUT ROWID')
    db.execute('CREATE TABLE edges(uri TEXT NOT NULL,geo TEXT NOT NULL,PRIMARY KEY(uri,geo)) WITHOUT ROWID')
    db.execute('CREATE INDEX edge_geo ON edges(geo)')
    db.execute('CREATE TABLE attrs(uri TEXT,key TEXT,value TEXT,PRIMARY KEY(uri,key)) WITHOUT ROWID')
    return db


def discover(db,sources,props,subclasses):
    print('[NT ingestion] pass 1/3: discovering relevant features',file=sys.stderr,flush=True)
    allowed=set(props)|{RDF_TYPE}
    pending={}
    type_cache={}
    def flush():
        if not pending:return
        db.executemany('INSERT INTO candidates(uri,bits) VALUES(?,?) ON CONFLICT(uri) DO UPDATE SET bits=(bits | excluded.bits)',pending.items())
        db.commit()
        pending.clear()
    for path, mask in sources.items():
        t=time.perf_counter()
        for sub,pred,val,_ in triples(path,allowed):
            if pred == RDF_TYPE:
                bits=type_cache.get(val)
                if bits is None:
                    bits=type_bits(val,subclasses)
                    type_cache[val]=bits
            else:
                bits=0
            if pred in props:
                key, fixed=props[pred]
                bits=tag_bits(key,fixed if fixed is not None else val)
            bits &= mask
            if bits:
                pending[sub]=pending.get(sub,0)|bits
                if len(pending)>=COUNT_BATCH:flush()
        flush()
        print(f'  {path.name}: {time.perf_counter()-t:.1f}s',file=sys.stderr,flush=True)
    count=db.execute('SELECT count(*) FROM candidates').fetchone()[0]
    print(f'[NT ingestion] candidates discovered: {count}',file=sys.stderr,flush=True)
    return count


def capture_metadata(db,sources,props,class_tags):
    print('[NT ingestion] pass 2/3: collecting geometry links and OSM attributes',file=sys.stderr,flush=True)
    wanted={RDF_TYPE,HAS_GEOMETRY, WIKIDATA, SOURCE, SOURCE_ID, NAME, FULL_NAME, RDFS_LABEL}|set(props)
    cand_count=db.execute('SELECT count(*) FROM candidates').fetchone()[0]
    keep_set=set(row[0] for row in db.execute('SELECT uri FROM candidates')) if cand_count<=2500000 else None
    known= (lambda s: s in keep_set) if keep_set is not None else (lambda s: db.execute('SELECT 1 FROM candidates WHERE uri=?',(s,)).fetchone() is not None)
    edges=[];attrs=[];defaults=[]
    def flush():
        if defaults:
            # Class-derived tags are fallbacks. Explicit OSM predicates win.
            db.executemany('INSERT OR IGNORE INTO attrs(uri,key,value) VALUES(?,?,?)',defaults)
            defaults.clear()
        if edges:
            db.executemany('INSERT OR IGNORE INTO edges(uri,geo) VALUES(?,?)',edges)
            edges.clear()
        if attrs:
            db.executemany('INSERT OR REPLACE INTO attrs(uri,key,value) VALUES(?,?,?)',attrs)
            attrs.clear()
        db.commit()
    for path in sources:
        t=time.perf_counter()
        for sub,pred,val,_ in triples(path,wanted):
            if not known(sub):continue
            if pred == HAS_GEOMETRY:
                edges.append((sub,val))
            elif pred == RDF_TYPE and val in class_tags:
                key,value=class_tags[val]
                defaults.append((sub,key,value))
            elif pred in props:
                k,fixed=props[pred]
                if k in ('amenity','tourism','leisure','highway','waterway','water','natural','landuse','name','place','boundary','admin_level'):
                    attrs.append((sub,k,fixed if fixed is not None else val))
            elif pred in (NAME,FULL_NAME,RDFS_LABEL):
                attrs.append((sub,'name',val))
            elif pred==WIKIDATA:
                attrs.append((sub,'wikidata',val))
            elif pred==SOURCE_ID:
                attrs.append((sub,'source_id',val))
            elif pred==SOURCE:
                attrs.append((sub,'source',val))
            if len(edges)+len(attrs)+len(defaults)>=COUNT_BATCH:flush()
        flush()
        print(f'  {path.name}: {time.perf_counter()-t:.1f}s',file=sys.stderr,flush=True)
    total=db.execute('SELECT count(*) FROM edges').fetchone()[0]
    print(f'[NT ingestion] geometry links: {total}',file=sys.stderr,flush=True)
    return total


def _effective_tables(mask,geom,attrs):
    """Prevent polygon rivers from being counted as GS-QA linear roads."""
    is_linear=geom.geom_type in ('LineString','MultiLineString')
    is_poly=geom.geom_type in ('Polygon','MultiPolygon')
    out=[]
    for table in TABLES:
        if not mask & BITS[table]:continue
        if table in ('roads','rivers') and not is_linear:continue
        if table=='lakes' and not is_poly:continue
        if table in ('regions','parks','forests') and not is_poly:continue
        if table=='pois' and geom.geom_type not in ('Point','MultiPoint'):continue
        out.append(table)
    # Waterbodies can be polygon or line; their type must still be available.
    return out


def import_wkts(db,sources,ingest,parse_wkt):
    print('[NT ingestion] pass 3/3: streaming selected WKT into the spatial index',file=sys.stderr,flush=True)
    n=db.execute('SELECT count(DISTINCT geo) FROM edges').fetchone()[0]
    have_set=set(row[0] for row in db.execute('SELECT DISTINCT geo FROM edges')) if n<=1500000 else None
    known=(lambda s:s in have_set) if have_set is not None else (lambda s:db.execute('SELECT 1 FROM edges WHERE geo=?',(s,)).fetchone() is not None)
    inspected=inserted=0
    for path in sources:
        t=time.perf_counter()
        for sub,pred,val,_ in triples(path,{AS_WKT}):
            if not known(sub):continue
            geom=parse_wkt(val)
            if geom is None:continue
            inspected+=1
            for uri,mask in db.execute('SELECT c.uri,c.bits FROM edges e JOIN candidates c ON c.uri=e.uri WHERE e.geo=?',(sub,)):
                attrs=dict(db.execute('SELECT key,value FROM attrs WHERE uri=?',(uri,)))
                tables=_effective_tables(mask,geom,attrs)
                if not tables:continue
                row=dict(attrs)
                row['id']=uri # stable KG subject; never claim it is an OSM ID
                row['toposkg_uri']=uri
                row['source_kg']='ToposKG'
                row['catalog_origin']='toposkg_nt'
                if 'osm_id' not in row:
                    src=row.get('source_id','')
                    source=row.get('source','').lower()
                    if src.isdecimal() and ('osm' in source or 'openstreetmap' in source):
                        row['osm_id']=src
                if not row.get('osm_id'):
                    m=URL_OSM.search(uri)
                    if m:row['osm_id']=m.group(1)
                for table in tables:
                    before=ingest(table,row,geom)
                    if before:inserted+=1
            if inspected % 25000==0:
                print(f'  {inspected:,} geometry literals, {inserted:,} new catalog entries',file=sys.stderr,flush=True)
        print(f'  {path.name}: {time.perf_counter()-t:.1f}s',file=sys.stderr,flush=True)
    print(f'[NT ingestion] {inspected:,} geometry literals; {inserted:,} inserted records',file=sys.stderr,flush=True)
    return inserted


def ingest_nt_to_catalog(specifications,ontology,cache_path,ingest,parse_wkt):
    sources=parse_input_sources(specifications)
    props,subclasses,class_tags=property_map(ontology)
    temp=Path(str(cache_path)+'.nt-stage.sqlite')
    temp.unlink(missing_ok=True)
    db=stage_open(temp)
    try:
        if discover(db,sources,props,subclasses):
            if capture_metadata(db,sources,props,class_tags):
                import_wkts(db,sources,ingest,parse_wkt)
    finally:
        db.close()
        temp.unlink(missing_ok=True)
    return sources
