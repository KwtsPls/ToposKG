#!/usr/bin/env python3
"""Audit whether v13+ actually indexed and used ToposKG NT features.

Runs on the existing SQLite catalog without scanning any NT files.
Optional --results reads the instrumented v13 evaluator CSV.
"""
import argparse
import csv
import json
import sqlite3
from collections import Counter
from pathlib import Path


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('catalog', help='Existing gsqa_observed_features.sqlite')
    p.add_argument('--results', help='CSV produced by audited script 10')
    p.add_argument('--out', default='gsqa_nt_ingestion_audit.json')
    p.add_argument('--require-nt', action='store_true', help='Nonzero exit if no NT records were indexed')
    args = p.parse_args()
    con = sqlite3.connect(f'file:{Path(args.catalog).resolve().as_posix()}?mode=ro', uri=True)
    con.execute('PRAGMA query_only=ON')
    tables = {x[0] for x in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'features' not in tables:
        p.error('No features table in catalog')
    origin = "CASE WHEN json_extract(attrs, '$.catalog_origin')='toposkg_nt' THEN 'ToposKG_NT' ELSE 'GSQA_or_CSV' END"
    by_table = []
    for table_name, provenance, n in con.execute(
        f'SELECT table_name, {origin}, COUNT(*) FROM features GROUP BY table_name, {origin} ORDER BY table_name, {origin}'
    ):
        by_table.append(dict(table=table_name, origin=provenance, records=n))
    total = sum(row['records'] for row in by_table)
    nt_count = sum(row['records'] for row in by_table if row['origin']=='ToposKG_NT')
    print(f'Catalog: {total:,} features, of which {nt_count:,} have ToposKG NT provenance')
    print('Table                  GS-QA/CSV        ToposKG NT')
    names=sorted(set(x['table'] for x in by_table))
    counts={(x['table'],x['origin']):x['records'] for x in by_table}
    for t in names:
        print(f'{t:<23}{counts.get((t,"GSQA_or_CSV"),0):>12,}{counts.get((t,"ToposKG_NT"),0):>18,}')
    meta={}
    if 'catalog_meta' in tables:
        row=con.execute("SELECT value FROM catalog_meta WHERE key='fingerprint'").fetchone()
        if row:
            try:meta['fingerprint']=json.loads(row[0])
            except (ValueError,TypeError):meta['fingerprint']=row[0]
    report={'catalog':str(Path(args.catalog).resolve()), 'all_features':total,
            'toposkg_nt_features':nt_count,'by_table_and_origin':by_table,
            'catalog_meta':meta}
    con.close()
    if args.results:
        by_type=Counter()
        usage=Counter()
        rows=0
        with open(args.results,encoding='utf-8-sig',newline='') as fh:
            reader=csv.DictReader(fh)
            if 'nt_features_matching' not in (reader.fieldnames or []):
                print('WARNING: This results CSV lacks NT usage fields; rerun audited script 10.')
            else:
                for r in reader:
                    rows+=1
                    checked=int(r.get('nt_candidates_checked') or 0)
                    matched=int(r.get('nt_features_matching') or 0)
                    usage['total_nt_candidates_examined']+=checked
                    usage['total_nt_features_matching']+=matched
                    if checked:usage['questions_examining_nt_features']+=1
                    if matched:
                        usage['questions_matching_nt_features']+=1
                        usage['matching_nt_status_'+r.get('status','')]+=1
                        by_type[(r.get('type') or '',r.get('status') or '')]+=1
        report['question_usage']={'questions_with_usage_fields':rows,**usage}
        report['nt_matches_by_type_status']=[{'type':k[0],'status':k[1],'questions':v} for k,v in sorted(by_type.items())]
        if rows:
            print(f"NT considered in {usage['questions_examining_nt_features']}/{rows} questions; "
                  f"NT qualified in {usage['questions_matching_nt_features']}/{rows} questions")
            print('Statuses with NT matches:',
                  {k.removeprefix('matching_nt_status_'):v for k,v in usage.items() if k.startswith('matching_nt_status_')})
    Path(args.out).write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding='utf-8')
    print('Audit written:',args.out)
    if args.require_nt and nt_count==0:
        raise SystemExit('ERROR: no ToposKG NT records indexed; check NT types, geometry links, and input paths')

if __name__=='__main__':
    main()
