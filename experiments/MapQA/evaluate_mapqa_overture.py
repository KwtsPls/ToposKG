#!/usr/bin/env python3
import argparse,csv,json,logging,re,unicodedata,math
from collections import defaultdict,Counter
from pathlib import Path
from shapely.geometry import Point, shape
from pyproj import Geod

GEOD=Geod(ellps='WGS84')
QUESTION=re.compile(r'^What\s+.+?\s+(?:is\s+(?:right by|beside|next to|close to|adjacent to|near)|neighbors)\s+(.+?)\s*\??\s*$',re.I)


def norm(s):
    s=unicodedata.normalize('NFKD',s.casefold())
    s=''.join(c for c in s if not unicodedata.combining(c))
    return re.sub(r'\s+',' ',re.sub(r'[^\w\s]',' ',s)).strip()


def read_csv(path):
    with open(path,encoding='utf-8-sig',newline='') as f:
        return list(csv.DictReader(f))


def write_csv(path,rows,fields):
    with open(path,'w',encoding='utf-8',newline='') as f:
        w=csv.DictWriter(f,fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def point(lng,lat):
    x,y=float(lng),float(lat)
    if not (-180<=x<=180 and -90<=y<=90):
        raise ValueError('invalid coordinates')
    return Point(x,y)


def distance(a,b):
    return abs(GEOD.inv(a.x,a.y,b.x,b.y)[2])


def load_buildings(folder):
    buildings = {}
    data = json.loads((folder/'buildings.geojson').read_text(encoding='utf-8'))
    for f in data['features']:
        bid = str(f.get('properties', {}).get('overture_id') or f.get('id'))
        try:
            g = shape(f['geometry'])
            if g.geom_type not in ('Polygon','MultiPolygon') or g.is_empty or not g.is_valid:
                raise ValueError('invalid polygon')
            if bid in buildings and (buildings[bid] is None or not buildings[bid].equals(g)):
                raise ValueError('conflicting footprints')
            buildings[bid] = g
        except Exception as exc:
            logging.warning('Building %s: %s', bid, exc)
            buildings[bid] = None
    return buildings


def load_links(folder, region, buildings, candidates, resolve_ambiguous):
    index = defaultdict(list)
    for r in read_csv(folder/'entity_links.csv'):
        if r['region'] != region: continue
        p = point(r['lng'], r['lat'])
        status = r['status']
        bid = r['building_id']
        if status == 'ambiguous_building_proxy' and resolve_ambiguous:
            options = candidates.get(r['entity_id'], [])
            direct = [c for c in options if c['relation'] == 'osm_id_and_covers']
            options = direct or options
            ranked = []
            for c in options:
                g = buildings.get(c['building_id'])
                if g is None or not g.covers(p): continue
                ranked.append((distance(p,g.centroid), c['building_id']))
            if ranked:
                _, bid = min(ranked)
                status = 'centroid_building_proxy'
        index[norm(r['name'])].append((p, status, bid, r['osm_id']))
    return index


def resolve(name,metadata,index,tolerance,buildings,proxy_policy):
    e=dict(name=name,osm_id='',lat='',lng='',target='',geometry_uri='',source='',reason='',geometry=None)
    if not isinstance(metadata,dict):
        e['reason']='missing_question_entity'
        return e
    e.update(osm_id=str(metadata.get('osm_id','')),lat=metadata.get('latitude',''),lng=metadata.get('longitude',''))
    try: p=point(e['lng'],e['lat'])
    except (ValueError,TypeError):
        e['reason']='invalid_question_coordinates'; return e
    hits=[(status,bid,osm) for q,status,bid,osm in index.get(norm(name),[]) if distance(p,q)<tolerance and osm==e['osm_id']]
    keys={(status,bid) for status,bid,_ in hits}
    if len(keys)!=1:
        e['reason']='missing_linker_row' if not keys else 'conflicting_linker_rows'
        return e
    status,bid=next(iter(keys))
    if status=='ambiguous_building_proxy':
        e['reason']='ambiguous_building_proxy'; return e
    if status=='no_containing_building' or (proxy_policy=='direct-only' and status!='osm_id_and_covers'):
        e.update(geometry=p,source='mapqa_point',reason=status)
        return e
    if status not in ('osm_id_and_covers','unique_building_proxy','centroid_building_proxy'):
        e['reason']='unknown_link_status'; return e
    g=buildings.get(bid)
    e.update(target=bid,geometry_uri=f'https://overturemaps.org/id/{bid}/geometry',source=status)
    if g is None: e['reason']='missing_or_invalid_building'
    elif not g.covers(p): e['reason']='building_does_not_cover_point'
    else: e['geometry']=g
    return e


def metadata_for(entities,name):
    if name in entities: return entities[name]
    hits=[v for k,v in entities.items() if norm(k)==norm(name)]
    return hits[0] if len(hits)==1 else None


def read_questions(repo,links,tolerance,buildings,candidates,resolve_ambiguous,proxy_policy):
    questions=[]
    for region,subdir in [('california','california_full'),('illinois','illinois_test')]:
        folder=repo/'llm'/subdir/'question-answer'
        rows=read_csv(folder/'adjacent_dataset.csv')
        with open(folder/'adjacent_dataset.json',encoding='utf-8-sig') as f:
            metadata=json.load(f)
        index=load_links(links,region,buildings,candidates,resolve_ambiguous)
        seen=set()
        for r in rows:
            qid=str(r['ID']).strip()
            if qid in seen: raise ValueError(f'duplicate question ID {region}/{qid}')
            seen.add(qid)
            text,gold=r['Question'],r['Answer'] or ''
            entities=metadata.get(qid,{})
            if not isinstance(entities,dict): entities={}
            match=QUESTION.fullmatch(text.strip())
            anchor=match.group(1).strip().rstrip('?').strip() if match else ''
            a=resolve(anchor,metadata_for(entities,anchor),index,tolerance,buildings,proxy_policy)
            if not match: a['reason']='unsupported_question_template'
            bs=[resolve(n,metadata_for(entities,n),index,tolerance,buildings,proxy_policy) for n in (x.strip() for x in gold.split(';')) if n]
            questions.append(dict(region=region,question_id=qid,question=text,gold_answer=gold,anchor=a,answers=bs))
        logging.info('%s: loaded %d questions',region,len(rows))
    return questions


def compare(a,b,threshold,shared_policy):
    g,h=a['geometry'],b['geometry']
    if g is None or h is None:
        return 'unverifiable','','','','; '.join(e['reason'] for e in (a,b) if e['geometry'] is None)
    mode='-'.join('point' if x.geom_type=='Point' else 'polygon' for x in (g,h))
    if shared_policy=='unverifiable' and a['target'] and a['target']==b['target'] and (a['osm_id']!=b['osm_id'] or norm(a['name'])!=norm(b['name'])):
        return 'unverifiable',mode,'','','distinct_osm_ids_share_polygon_target'
    try:
        if mode=='point-point':
            d=distance(g,h); ok=d<threshold
            relation='coincident_within_tolerance' if ok else 'separate_points'
        else:
            d=''; ok=g.intersects(h)
            if g.equals(h): relation='sfEquals'
            elif g.touches(h): relation='sfTouches'
            elif g.within(h): relation='sfWithin'
            elif g.contains(h): relation='sfContains'
            elif g.overlaps(h): relation='sfOverlaps'
            elif ok: relation='sfIntersects'
            else: relation='sfDisjoint'
        return ('consistent' if ok else 'inconsistent'),mode,relation,d,''
    except Exception as exc:
        return 'unverifiable',mode,'','',str(exc)


def evaluate(questions,threshold,shared_policy):
    pairs,results=[],[]
    for q in questions:
        base={k:q[k] for k in ('region','question_id','question','gold_answer')}
        a=q['anchor']; counts=Counter(); modes=Counter(); poly_refuted=0
        for b in q['answers']:
            status,mode,relation,d,reason=compare(a,b,threshold,shared_policy)
            counts[status]+=1; modes[mode or 'unresolved']+=1
            poly_refuted+=int(status=='inconsistent' and 'polygon' in mode)
            row=dict(base,status=status,geometry_mode=mode,relation=relation,point_distance_m=d,reason=reason,
                     shared_building=bool(a['target'] and a['target']==b['target']),
                     proxy_used=any('proxy' in e['source'] for e in (a,b)),
                     geometry_evidence='+'.join(e['source'] or 'unresolved' for e in (a,b)))
            for prefix,e in [('anchor',a),('answer',b)]:
                for key in ('name','osm_id','lat','lng','target','geometry_uri','source','reason'):
                    row[f'{prefix}_{key}']=e[key]
            pairs.append(row)
        if counts['inconsistent']: status='inconsistent'
        elif counts['unverifiable'] or not q['answers']: status='unverifiable'
        else: status='consistent'
        n=len(q['answers']); poly=sum(v for k,v in modes.items() if 'polygon' in k)
        if not n: evidence='no_gold_answers'
        elif counts['unverifiable']: evidence='partial_or_unresolved'
        elif modes['point-point']==n: evidence='point_only'
        elif poly==n: evidence='polygon_all_pairs'
        else: evidence='mixed_polygon_and_point_only'
        results.append(dict(base,anchor_name=a['name'],status=status,evidence=evidence,answer_count=n,consistent_pairs=counts['consistent'],inconsistent_pairs=counts['inconsistent'],unverifiable_pairs=counts['unverifiable'],polygon_pairs=poly,polygon_inconsistent_pairs=poly_refuted))
        logging.info('[%s %s] %s | %s | %s | %s',q['region'],q['question_id'],status,evidence,dict(counts),q['question'])
    return pairs,results


def summary(results,pairs):
    rows=[]
    for region in ('california','illinois','all'):
        for level,records,group in [('question',results,'evidence'),('pair',pairs,'geometry_mode'),('pair_provenance',pairs,'geometry_evidence')]:
            subset=[r for r in records if region=='all' or r['region']==region]
            for category in ['all']+sorted({r[group] or 'unresolved' for r in subset}):
                selected=[r for r in subset if category=='all' or (r[group] or 'unresolved')==category]
                c=Counter(r['status'] for r in selected); n=len(selected)
                rows.append(dict(region=region,level=level,evidence=category,total=n,consistent=c['consistent'],inconsistent=c['inconsistent'],unverifiable=c['unverifiable'],inconsistent_percent=round(100*c['inconsistent']/n,2) if n else 0))
    return rows


def main():
    p=argparse.ArgumentParser(description='Audit MapQA gold adjacency answers')
    for arg in ('repo','linking_dir','output_dir'): p.add_argument(arg,type=Path)
    p.add_argument('--lookup-tolerance',type=float,default=.5,help='meters for matching JSON entities to linker rows')
    p.add_argument('--point-tolerance',type=float,default=.5,help='strict upper bound in meters for point-point consistency')
    p.add_argument('--keep-ambiguous',action='store_true',help='Do not resolve overlapping footprints by centroid')
    p.add_argument('--proxy-policy',choices=['all','direct-only'],default='all')
    p.add_argument('--shared-building',choices=['consistent','unverifiable'],default='consistent')
    args=p.parse_args()
    if not all(math.isfinite(x) and x>0 for x in (args.lookup_tolerance,args.point_tolerance)): p.error('Invalid tolerances')
    logging.basicConfig(level=logging.INFO,format='%(asctime)s | %(levelname)s | %(message)s')
    out=args.output_dir; out.mkdir(parents=True,exist_ok=True)
    buildings=load_buildings(args.linking_dir)
    candidates=defaultdict(list)
    for r in read_csv(args.linking_dir/'candidates.csv'):
        candidates[r['entity_id']].append(r)
    questions=read_questions(args.repo,args.linking_dir,args.lookup_tolerance,buildings,candidates,not args.keep_ambiguous,args.proxy_policy)
    pairs,results=evaluate(questions,args.point_tolerance,args.shared_building)
    (out/'manifest.json').write_text(json.dumps(dict(proxy_policy=args.proxy_policy,shared_building=args.shared_building,centroid_resolution=not args.keep_ambiguous,point_tolerance_m=args.point_tolerance,lookup_tolerance_m=args.lookup_tolerance,building_count=len(buildings)),indent=2))
    if not results or not pairs: raise ValueError('No questions or answer pairs loaded')
    write_csv(out/'pairs.csv',pairs,list(pairs[0]))
    write_csv(out/'questions.csv',results,list(results[0]))
    for status in ('consistent','inconsistent','unverifiable'):
        write_csv(out/f'{status}.csv',[r for r in results if r['status']==status],list(results[0]))
    write_csv(out/'polygon_supported_inconsistencies.csv',[r for r in results if r['polygon_inconsistent_pairs']],list(results[0]))
    write_csv(out/'shared_building_pairs.csv',[r for r in pairs if r['shared_building']],list(pairs[0]))
    stats=summary(results,pairs)
    write_csv(out/'statistics.csv',stats,list(stats[0]))
    for r in stats:
        if r['level']=='question' and r['evidence']=='all': logging.info('%s',r)


if __name__=='__main__': main()
