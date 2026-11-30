#!/usr/bin/env python3
"""Exact PostGIS validity and geometry-type inventory for configured GS-QA tables.
Configuration JSON: {"tables":[{"table":"public.parks","id":"id","geometry":"geometry"}, ...]}
Uses PostGIS as reference; does NOT infer a topology violation from a geometry being valid/invalid alone.
"""
import argparse,csv,json,re,os
from collections import Counter
ID=re.compile(r'^[a-zA-Z_][a-zA-Z_0-9]*$')
def quoted(name):
    parts=name.split('.')
    if len(parts)>2 or not all(ID.fullmatch(p) for p in parts):raise ValueError(f'Unsafe SQL identifier: {name}')
    return '.'.join('"'+p+'"' for p in parts)
def main():
    p=argparse.ArgumentParser();p.add_argument('--dsn',default=os.getenv('GSQA_DSN',''));p.add_argument('--config',required=True);p.add_argument('--out',default='gsqa_geometry_audit.csv');p.add_argument('--summary',default='gsqa_geometry_summary.csv');p.add_argument('--limit',type=int,default=0,help='Limit emitted invalid geometry examples only; 0=all');a=p.parse_args()
    if not a.dsn:p.error('Set --dsn or GSQA_DSN')
    import psycopg
    cfg=json.load(open(a.config,encoding='utf-8'))
    totals=[]
    with psycopg.connect(a.dsn) as conn,open(a.out,'w',newline='',encoding='utf-8') as file:
        w=csv.writer(file);w.writerow(['table','entity_id','srid','geometry_type','validity_reason'])
        for item in cfg['tables']:
            table=quoted(item['table']);col=quoted(item.get('geometry','geometry'));pk=quoted(item.get('id','id'))
            with conn.cursor() as cur:
                cur.execute(f'''SELECT count(*),count(*) FILTER(WHERE {col} IS NULL),count(*) FILTER(WHERE {col} IS NOT NULL AND NOT ST_IsValid({col})),count(*) FILTER(WHERE {col} IS NOT NULL AND ST_IsEmpty({col})) FROM {table}''')
                n,nul,invalid,empty=cur.fetchone()
                totals.append([item['table'],n,nul,invalid,empty]);print(f'{item["table"]}: total={n}, null={nul}, invalid={invalid}, empty={empty}',flush=True)
            if invalid:
                q=f'SELECT {pk}::text,ST_SRID({col}),GeometryType({col}),ST_IsValidReason({col}) FROM {table} WHERE {col} IS NOT NULL AND NOT ST_IsValid({col})'
                if a.limit>0:q+=f' LIMIT {int(a.limit)}'
                with conn.cursor(name='stream_invalid_'+str(len(totals))) as cur:
                    cur.itersize=500;cur.execute(q)
                    for eid,srid,typ,reason in cur:w.writerow([item['table'],eid,srid,typ,reason])
    with open(a.summary,'w',newline='',encoding='utf-8') as f:
        w=csv.writer(f);w.writerow(['table','total','null_geometry','invalid_geometry','empty_geometry']);w.writerows(totals)
    print(f'Saved {a.out} and {a.summary}')
if __name__=='__main__':main()
