#!/usr/bin/env python3
"""Keep the original GS-QA question ID and text from a JSONL file.

Output extension controls format: .csv (id,question), .jsonl, or .txt (TSV).
"""
import argparse
import csv
import json
from pathlib import Path


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('input_jsonl')
    p.add_argument('--out', default='gsqa_question_text.csv')
    p.add_argument('--unique', action='store_true', help='Deduplicate by question text, keeping the first ID')
    args = p.parse_args()
    suffix = Path(args.out).suffix.lower()
    if suffix not in ('.csv', '.jsonl', '.txt'):
        p.error('Output must have extension .csv, .jsonl, or .txt')
    seen, count = set(), 0
    with open(args.input_jsonl, encoding='utf-8-sig') as source, open(args.out, 'w', encoding='utf-8', newline='') as destination:
        writer = csv.DictWriter(destination, fieldnames=['id', 'question']) if suffix == '.csv' else None
        if writer:
            writer.writeheader()
        for lineno, line in enumerate(source, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                p.error(f'Invalid JSON on line {lineno}: {exc}')
            question = str(record.get('question') or '')
            if args.unique and question in seen:
                continue
            seen.add(question)
            row = {'id': record.get('id', ''), 'question': question}
            if writer:
                writer.writerow(row)
            elif suffix == '.jsonl':
                destination.write(json.dumps(row, ensure_ascii=False) + '\n')
            else:
                destination.write(str(row['id']).replace('\t', ' ') + '\t' + question.replace('\n', ' ').replace('\t', ' ') + '\n')
            count += 1
    print(f'Saved {count} questions to {args.out}')


if __name__ == '__main__':
    main()
