#!/usr/bin/env python3
"""Select id,type,folder_type,question,answer_type from a GS-QA CSV."""
import argparse
import csv
import sys

limit = sys.maxsize
while True:
    try:
        csv.field_size_limit(limit)
        break
    except OverflowError:
        limit //= 10

COLUMNS = ['id', 'type', 'folder_type', 'question', 'answer_type']

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('input_csv')
    p.add_argument('output_csv')
    a = p.parse_args()
    with open(a.input_csv, newline='', encoding='utf-8-sig') as src, open(a.output_csv, 'w', newline='', encoding='utf-8') as dst:
        reader = csv.DictReader(src)
        if 'id' not in (reader.fieldnames or []) or 'question' not in reader.fieldnames:
            p.error('Input requires id and question columns')
        writer = csv.DictWriter(dst, fieldnames=COLUMNS)
        writer.writeheader()
        for row in reader:
            writer.writerow({c: row.get(c, '') for c in COLUMNS})
    print(f'Saved {a.output_csv}')

if __name__ == '__main__':
    main()
