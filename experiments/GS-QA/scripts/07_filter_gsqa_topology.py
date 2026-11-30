#!/usr/bin/env python3
"""Filter converted GS-QA JSONL for topology-relevant ToposKG questions.

Defaults to natural-feature and administrative-unit topology. Use --mode all
for every explicit topological predicate, including POI-in-region questions.
Works with output from 06_gsqa_sql_to_geosparql.py and original GS-QA JSONL.
"""

import argparse
import csv
import json
import re
from collections import Counter

TOPO_OPS = (
    'Contains', 'Within', 'Intersects', 'Touches', 'Overlaps',
    'Crosses', 'Disjoint', 'Equals', 'Covers', 'CoveredBy', 'Relate',
    'Intersection', 'Difference'  # Geometry overlay is also topology-dependent
)

SQL_TOPO = re.compile(
    r'\bST_(' + '|'.join(TOPO_OPS) + r')\s*\(', re.I
)
SPARQL_TOPO = re.compile(
    r'\b(?:geof:sf(?:Contains|Within|Intersects|Touches|Overlaps|'
    r'Crosses|Disjoint|Equals)|geo:sf(?:Contains|Within|Intersects|'
    r'Touches|Overlaps|Crosses|Disjoint|Equals))\b', re.I
)
TABLES = re.compile(r'\b(?:FROM|JOIN)\s+([a-z_][a-z_0-9]*)\b', re.I)
WATERWORDS = re.compile(
    r'\b(?:lake|lakes|reservoir|reservoirs|river|rivers|stream|streams|'
    r'canal|canals|waterbody|waterbodies|sea|seas|ocean|oceans)\b', re.I
)
LANDWORDS = re.compile(r'\b(?:forest|forests|mountain|mountains)\b', re.I)
WATER_TAG = re.compile(
    r"\b(?:waterway|water|natural)\s*(?:=|ILIKE|LIKE)\s*'"
    r"(?:river|stream|canal|lake|reservoir|water|sea)'", re.I
)


def without_sql_literals(sql):
    """Remove SQL strings/comments to avoid matching operators inside them."""
    return re.sub(
        r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|--[^\n]*|/\*[\s\S]*?\*/",
        ' ', sql
    )


def classify(record):
    sql = record.get('sql') or ''
    sparql = record.get('geosparql') or ''
    question = record.get('question') or ''
    clean = without_sql_literals(sql)

    sql_ops = {m.group(1).lower() for m in SQL_TOPO.finditer(clean)}
    sparql_ops = {m.group(0).split(':')[-1].lower() for m in SPARQL_TOPO.finditer(sparql)}
    operators = sorted(sql_ops | sparql_ops)
    if not operators:
        return None  # Distance, direction, and metric-only questions excluded

    tables = {m.group(1).lower() for m in TABLES.finditer(clean)}
    natural = bool(
        tables & {'lakes', 'rivers', 'waterbodies', 'seas', 'forests', 'mountains'}
        or WATER_TAG.search(sql)
        or re.search(r'\btopos:(?:Waterbody|Sea|Forest|Mountain)\b', sparql, re.I)
    )
    natural_text = bool(WATERWORDS.search(question) or LANDWORDS.search(question))
    admin = bool(
        'regions' in tables
        or re.search(r'\btopos:AdministrativeUnit\b|\btopos:hasUpperAdminUnit\b', sparql, re.I)
    )

    if natural:
        category = 'natural_feature_topology'
        reason = 'natural-feature source table, tag or ToposKG class'
    elif natural_text and tables != {'pois'}:
        # SQL may use generic tables or may be unsupported by the converter.
        category = 'natural_feature_candidate'
        reason = 'natural feature mentioned in question (needs entity verification)'
    elif admin and ('regions' in tables or 'hasUpperAdminUnit' in sparql):
        category = 'administrative_topology'
        reason = 'administrative-unit spatial relationship'
    else:
        category = 'other_topology'
        reason = 'spatial topological predicate (possibly POI or generic feature)'

    return category, reason, '|'.join(operators)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('input_jsonl', help='Converted GS-QA JSONL')
    p.add_argument('--out', default='gsqa_toposkg_topology.jsonl')
    p.add_argument('--csv', default='gsqa_toposkg_topology.csv')
    p.add_argument('--summary', default='gsqa_topology_summary.csv')
    p.add_argument('--mode', choices=['toposkg', 'all'], default='toposkg',
                   help='toposkg: natural and administrative; all: every topological predicate')
    p.add_argument('--translated-only', action='store_true',
                   help='Keep only successfully converted GeoSPARQL records')
    args = p.parse_args()

    counts = Counter()
    columns = [
        'id', 'type', 'question', 'topology_category',
        'topological_operators', 'selection_reason', 'translation_status'
    ]
    with open(args.input_jsonl, encoding='utf-8') as inp, \
         open(args.out, 'w', encoding='utf-8') as out, \
         open(args.csv, 'w', encoding='utf-8', newline='') as csv_out:
        writer = csv.DictWriter(csv_out, fieldnames=columns)
        writer.writeheader()
        for line_number, line in enumerate(inp, 1):
            if not line.strip():
                continue
            counts['input'] += 1
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                p.error(f'Invalid JSON at line {line_number}: {exc}')

            result = classify(record)
            if not result:
                counts['no_topological_operator'] += 1
                continue
            category, reason, operators = result
            counts['topology_predicate'] += 1
            counts['candidate_' + category] += 1

            if args.mode == 'toposkg' and category == 'other_topology':
                counts['outside_toposkg_focus'] += 1
                continue
            status = record.get('translation_status') or ''
            if args.translated_only and status not in (
                'translated', 'translated_with_caveats'
            ):
                counts['not_translated'] += 1
                continue

            record['topology_category'] = category
            record['topological_operators'] = operators
            record['selection_reason'] = reason
            out.write(json.dumps(record, ensure_ascii=False) + '\n')
            writer.writerow({col: record.get(col, '') for col in columns})
            counts['selected'] += 1
            counts['selected_' + category] += 1
            counts['status_' + (status or 'unknown')] += 1

    with open(args.summary, 'w', encoding='utf-8', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(['metric', 'count'])
        writer.writerows(sorted(counts.items()))

    print(f"Input: {counts['input']}; topological: {counts['topology_predicate']}; "
          f"selected: {counts['selected']}")
    print('Saved:', args.out, args.csv, args.summary)


if __name__ == '__main__':
    main()
