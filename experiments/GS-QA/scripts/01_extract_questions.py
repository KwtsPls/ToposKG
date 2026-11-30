#!/usr/bin/env python3
"""Extract every original GS-QA benchmark/**/question.json into CSV and JSONL."""
import argparse, csv, json
from collections import Counter
from pathlib import Path

def main():
    p=argparse.ArgumentParser()
    p.add_argument('--repo',default='GS-QA',help='Cloned MajidSas/GS-QA repository')
    p.add_argument('--out',default='gsqa_questions.csv')
    p.add_argument('--jsonl',default='gsqa_questions.jsonl')
    a=p.parse_args()
    root=Path(a.repo)/'benchmark'
    if not root.is_dir(): p.error(f'Not found: {root}; clone https://github.com/MajidSas/GS-QA first')
    files=sorted(root.rglob('question.json'))
    if not files: p.error(f'No question.json files found in {root}')
    rows=[]; ids=set(); template_counts=Counter()
    for f in files:
        try:
            data=json.loads(f.read_text(encoding='utf-8-sig'))
            if not isinstance(data,dict): raise ValueError('Expected JSON object')
        except (ValueError,OSError) as e:
            print(f'[WARN] Skipping {f}: {e}'); continue
        rel=f.relative_to(root)
        qid=str(data.get('id') or rel.parent.as_posix())
        if qid in ids: print(f'[WARN] Duplicate id {qid}: {f} (kept separately by path)')
        ids.add(qid)
        typ=str(data.get('type') or rel.parts[0])
        template_counts[typ]+=1
        rows.append(dict(id=qid,type=typ,folder_type=rel.parts[0],question=str(data.get('question','')),
                         sql=str(data.get('sql','')),answer_type=str(data.get('answer_type','')),
                         answers=json.dumps(data.get('answers',[]),ensure_ascii=False),
                         question_entities=json.dumps(data.get('question_entities',[]),ensure_ascii=False),
                         source_file=rel.as_posix(),raw_json=json.dumps(data,ensure_ascii=False)))
    cols=['id','type','folder_type','question','sql','answer_type','answers','question_entities','source_file','raw_json']
    with open(a.out,'w',newline='',encoding='utf-8') as o:
        w=csv.DictWriter(o,fieldnames=cols);w.writeheader();w.writerows(rows)
    with open(a.jsonl,'w',encoding='utf-8') as o:
        for row in rows:o.write(row['raw_json']+'\n')
    print(f'Questions={len(rows)}; types={len(template_counts)}; unique_ids={len(ids)}')
    for t,n in sorted(template_counts.items()):print(f'  {t}: {n}')
    print(f'Saved: {a.out}, {a.jsonl}')
    if len(rows)!=2800:print('[WARN] Expected 2800 questions in the published original benchmark; inspect checkout and counts')
if __name__=='__main__':main()
