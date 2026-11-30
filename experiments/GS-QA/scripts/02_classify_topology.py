#!/usr/bin/env python3
"""Conservative, auditable *candidate* classification of original GS-QA questions."""
import argparse,csv,re,sys

# Original GS-QA may contain large serialized answer/SQL fields.
_field_limit = sys.maxsize
while True:
    try:
        csv.field_size_limit(_field_limit)
        break
    except OverflowError:
        _field_limit //= 10
from collections import Counter
OPS={
 'topological':['ST_Contains','ST_Within','ST_Covers','ST_CoveredBy','ST_Intersects','ST_Disjoint','ST_Touches','ST_Overlaps','ST_Crosses','ST_Equals','ST_Relate'],
 'metric':['ST_DWithin','ST_Distance','ST_Area','ST_Length','ST_Perimeter','ST_Buffer'],
 'directional':['ST_Azimuth','ST_Bearing'],
 'geometry':['ST_Intersection','ST_Difference','ST_Union','ST_Centroid','ST_Transform']}
TEXT=re.compile(r'\b(adjacent|touch(?:es|ing)?|border(?:s|ing)?|neighbor(?:s|ing)?|inside|within|contain(?:s|ed|ing)?|intersect(?:s|ion|ing)?|overlap(?:s|ping)?|cross(?:es|ing)?|near(?:est|by)?|distance|north|south|east|west)\b',re.I)
def strip_sql_literals_and_comments(sql):
    # Avoid matching predicate names inside literals or SQL comments.
    return re.sub(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|--[^\n]*|/\*[\s\S]*?\*/",' ',sql)
def main():
    ap=argparse.ArgumentParser();ap.add_argument('questions_csv');ap.add_argument('--out',default='gsqa_classified.csv');ap.add_argument('--summary',default='gsqa_template_summary.csv');args=ap.parse_args()
    with open(args.questions_csv,encoding='utf-8-sig',newline='') as f: rows=list(csv.DictReader(f))
    if not rows: ap.error('Empty input')
    for r in rows:
        clean=strip_sql_literals_and_comments(r.get('sql',''))
        found={kind:sorted(set(op for op in ops if re.search(r'(?i)\b'+re.escape(op)+r'\s*\(',clean))) for kind,ops in OPS.items()}
        matches=sorted(set(m.group(0).lower() for m in TEXT.finditer(r.get('question',''))))
        r['topological_operators']='|'.join(found['topological'])
        r['metric_operators']='|'.join(found['metric'])
        r['directional_operators']='|'.join(found['directional'])
        r['geometry_operators']='|'.join(found['geometry'])
        r['spatial_question_terms']='|'.join(matches)
        r['is_explicit_topological_sql']=int(bool(found['topological']))
        r['is_topology_review_candidate']=int(bool(found['topological']) or bool(set(matches)&{'adjacent','touch','touches','touching','border','borders','bordering','neighbor','neighbors','neighboring','inside','within','contain','contains','contained','containing','intersect','intersects','intersection','intersecting','overlap','overlaps','overlapping','cross','crosses','crossing'}))
        r['review_note']='semantic_manual_review_required' if r['is_topology_review_candidate'] else 'not_flagged_by_simple_rules'
    with open(args.out,'w',encoding='utf-8',newline='') as f:
        w=csv.DictWriter(f,fieldnames=list(rows[0]));w.writeheader();w.writerows(rows)
    agg={}
    for r in rows:
        key=(r.get('type') or r.get('folder_type') or '')
        a=agg.setdefault(key,Counter());a['total']+=1;a['topological_sql']+=int(r['is_explicit_topological_sql']);a['review_candidates']+=int(r['is_topology_review_candidate'])
    with open(args.summary,'w',encoding='utf-8',newline='') as f:
        w=csv.writer(f);w.writerow(['template','total','topological_sql','review_candidates'])
        for typ,c in sorted(agg.items()):w.writerow([typ,c['total'],c['topological_sql'],c['review_candidates']])
    print(f'Questions={len(rows)}; explicit_topological={sum(int(r["is_explicit_topological_sql"]) for r in rows)}; review_candidates={sum(int(r["is_topology_review_candidate"]) for r in rows)}')
    print(f'Saved {args.out} and {args.summary}')
if __name__=='__main__':main()
