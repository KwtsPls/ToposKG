#!/usr/bin/env python3
import argparse, csv, json, logging, re
from pathlib import Path
from collections import defaultdict, Counter
from concurrent.futures import ThreadPoolExecutor
import numpy as np
import pyarrow.parquet as pq
import shapely as sh
from shapely.strtree import STRtree
from shapely.geometry import mapping

REGIONS = {'california':'california_full', 'illinois':'illinois_test'}

def read_entities(repo):
    entities = {}
    for region, subdir in REGIONS.items():
        path = repo/'llm'/subdir/'question-answer'/'adjacent_dataset.json'
        for qid, entries in json.loads(path.read_text(encoding='utf-8-sig')).items():
            for name, meta in entries.items():
                try:
                    lat, lng = float(meta['latitude']), float(meta['longitude'])
                    if not (-90 <= lat <= 90 and -180 <= lng <= 180): raise ValueError('invalid coordinates')
                except (ValueError, TypeError, KeyError) as exc:
                    logging.warning('%s/%s %s: %s', region, qid, name, exc); continue
                osm = str(meta.get('osm_id',''))
                key = (region, name, osm, lat, lng)
                if key not in entities:
                    entities[key] = dict(region=region,name=name,osm_id=osm,lat=lat,lng=lng,questions=set())
                entities[key]['questions'].add(str(qid))
    rows = list(entities.values())
    for i,e in enumerate(rows,1):
        e['entity_id']=i; e['questions']=';'.join(sorted(e['questions']))
    return rows

def osm_key(value):
    m = re.fullmatch(r'(?:https?://(?:www\.)?openstreetmap\.org/)?(node|way|relation)[/: ]?(\d+)', str(value).strip(), re.I)
    return (m[1].lower(), m[2]) if m else None

def source_keys(sources):
    return {k for s in (sources or []) if isinstance(s,dict) and str(s.get('dataset','')).lower() in ('openstreetmap','osm') and (k:=osm_key(s.get('record_id')))}

def scan(path, entities, batch_size, workers):
    points = sh.points([e['lng'] for e in entities], [e['lat'] for e in entities])
    tree = STRtree(points)
    pf = pq.ParquetFile(path)
    fields = pf.schema_arrow.names
    cols = ['id','geometry'] + [c for c in ('bbox','sources','names') if c in fields]
    if 'bbox' not in cols: logging.warning('%s: no bbox column; decoding all geometries',path)
    logging.info('%s: %d rows, %d row groups',path,pf.metadata.num_rows,pf.num_row_groups)
    def process(batch):
        def col(n): return batch.column(batch.schema.get_field_index(n))
        if 'bbox' in cols:
            b = col('bbox')
            x0,y0,x1,y1 = [b.field(n).to_numpy(zero_copy_only=False) for n in ('xmin','ymin','xmax','ymax')]
            good = np.isfinite(x0)&np.isfinite(y0)&np.isfinite(x1)&np.isfinite(y1)&(x0<=x1)&(y0<=y1)
            idx = np.flatnonzero(good)
            boxes = sh.box(x0[idx],y0[idx],x1[idx],y1[idx])
            pairs = tree.query(boxes)
            # Decode missing bbox rows too, so missing metadata does not hide a match.
            selected = np.union1d(idx[np.unique(pairs[0])], np.flatnonzero(~good))
        else: selected = np.arange(batch.num_rows)
        if not len(selected): return batch.num_rows,0,[]
        geoms = sh.from_wkb(col('geometry').take(selected).to_pylist(),on_invalid='ignore')
        valid = np.isin(sh.get_type_id(geoms),[3,6]) & sh.is_valid(geoms) & ~sh.is_empty(geoms)
        positions = np.flatnonzero(valid)
        pairs = tree.query(geoms[positions],predicate='covers')
        results=[]
        for j in np.unique(pairs[0]):
            pos = positions[j]; row = int(selected[pos])
            bid = col('id')[row].as_py()
            if bid is None: continue
            sources = col('sources')[row].as_py() if 'sources' in cols else None
            names = col('names')[row].as_py() if 'names' in cols else None
            hits = pairs[1][pairs[0]==j]
            results.append((str(bid),geoms[pos],sources,names,hits))
        return batch.num_rows,len(selected),results
    buildings={}; links=defaultdict(dict); total=decoded=0
    # Bounded waves: avoid executor.map eagerly loading the entire file.
    from itertools import islice
    batches=pf.iter_batches(batch_size=batch_size,columns=cols,use_threads=True)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while wave:=list(islice(batches,workers)):
            for n,d,results in pool.map(process,wave):
                total+=n; decoded+=d
                for bid,g,sources,names,hits in results:
                    buildings[bid]=(g,sources,names)
                    keys=source_keys(sources)
                    for i in hits:
                        e=entities[int(i)]; key=osm_key(e['osm_id'])
                        links[e['entity_id']][bid]='osm_id_and_covers' if key and key in keys else 'covers'
                logging.info('%s | scanned %d/%d | decoded %d | retained %d',path.name,total,pf.metadata.num_rows,decoded,len(buildings))
    return buildings,links

def write_csv(path,rows,fields):
    with path.open('w',newline='',encoding='utf-8') as f:
        w=csv.DictWriter(f,fieldnames=fields); w.writeheader(); w.writerows(rows)

def main():
    p=argparse.ArgumentParser(); p.add_argument('repo',type=Path); p.add_argument('california',type=Path); p.add_argument('illinois',type=Path); p.add_argument('output',type=Path)
    p.add_argument('--threads',type=int,default=4); p.add_argument('--batch-size',type=int,default=100000); p.add_argument('--release',default='unknown')
    a=p.parse_args(); logging.basicConfig(level=logging.INFO,format='%(asctime)s | %(levelname)s | %(message)s')
    if min(a.threads,a.batch_size)<1: p.error('threads and batch size must be positive')
    a.output.mkdir(parents=True,exist_ok=True); entities=read_entities(a.repo)
    if not entities: raise ValueError('No valid question entities')
    buildings={}; hits={}
    for region,path in [('california',a.california),('illinois',a.illinois)]:
        subset=[e for e in entities if e['region']==region]
        b,h=scan(path,subset,a.batch_size,a.threads); buildings.update(b); hits.update(h)
    links=[]; candidates=[]; stats=Counter()
    for e in entities:
        h=hits.get(e['entity_id'],{}); direct=[bid for bid,r in h.items() if r=='osm_id_and_covers']; chosen=''
        if len(direct)==1: status='osm_id_and_covers'; chosen=direct[0]
        elif len(direct)>1: status='ambiguous_building_proxy'
        elif len(h)==1: status='unique_building_proxy'; chosen=next(iter(h))
        elif h: status='ambiguous_building_proxy'
        else: status='no_containing_building'
        links.append(dict(**e,status=status,building_id=chosen,candidate_count=len(h)))
        for bid,r in sorted(h.items()): candidates.append(dict(entity_id=e['entity_id'],building_id=bid,relation=r,status=status))
        stats[e['region'],status]+=1
        logging.info('%s | %s | %s | %s',e['region'],e['name'],status,chosen)
    write_csv(a.output/'entity_links.csv',links,['entity_id','region','name','osm_id','lat','lng','questions','status','building_id','candidate_count'])
    write_csv(a.output/'candidates.csv',candidates,['entity_id','building_id','relation','status'])
    write_csv(a.output/'statistics.csv',[dict(region=r,status=s,count=n) for (r,s),n in sorted(stats.items())],['region','status','count'])
    with (a.output/'buildings.geojson').open('w') as f:
        json.dump(dict(type='FeatureCollection',features=[dict(type='Feature',id=bid,geometry=mapping(g),properties=dict(overture_id=bid,sources=s,names=n)) for bid,(g,s,n) in buildings.items()]),f,default=str)
    with (a.output/'buildings.nt').open('w') as f:
        geo='http://www.opengis.net/ont/geosparql#'
        for bid,(g,s,n) in buildings.items():
            uri=f'<https://overturemaps.org/id/{bid}>'; gid=f'<https://overturemaps.org/id/{bid}/geometry>'
            f.write(f'{uri} <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> <{geo}Feature> .\n{uri} <{geo}hasGeometry> {gid} .\n{gid} <{geo}asWKT> "<http://www.opengis.net/def/crs/OGC/1.3/CRS84> {sh.to_wkt(g,rounding_precision=-1)}"^^<{geo}wktLiteral> .\n')
    (a.output/'manifest.json').write_text(json.dumps(dict(release=a.release,california=str(a.california),illinois=str(a.illinois),entities=len(entities),buildings=len(buildings),policy='typed OSM source ID plus containment, otherwise unique containing building proxy; no nearest fallback'),indent=2))
    logging.info('Finished: %d entities, %d buildings',len(entities),len(buildings))

if __name__=='__main__': main()
