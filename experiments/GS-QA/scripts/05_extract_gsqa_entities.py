#!/usr/bin/env python3
"""Extract unique GS-QA entities and question-to-entity mentions from JSONL.

Uses SQLite so large answer lists do not have to be held in memory.
Country is only filled when an explicit country field is present.
"""
import argparse
import csv
import hashlib
import json
import re
import sqlite3
import os
import tempfile

NAME_FIELDS = ('poi_name', 'region_name', 'lake_name', 'river_name',
               'road_name', 'park_name', 'name', 'display_name', 'label', 'title')
GEOM_FIELDS = ('geometry', 'geo_wkt', 'wkt')
COUNTRY_FIELDS = ('addr_country', 'country', 'country_code', 'iso3166_1', 'ISO3166-1')
SOURCE_FIELDS = ('source_kg', 'source', 'table', 'source_table')
COLUMNS = ('entity_key', 'name', 'local_id', 'source_table', 'osm_id',
           'osm_type', 'wikidata', 'wikipedia', 'country', 'country_source',
           'state', 'city', 'geometry_wkt', 'geometry_srid', 'longitude',
           'latitude', 'feature_type', 'category', 'subcategory',
           'website', 'source_kg', 'metadata_json')


def first(obj, fields):
    for field in fields:
        value = obj.get(field)
        if value is not None and value != '':
            return str(value)
    return ''


def looks_like_entity(obj):
    if not isinstance(obj, dict):
        return False
    has_identity = bool(first(obj, NAME_FIELDS) or first(obj, ('osm_id', 'wikidata')))
    has_geometry = bool(first(obj, GEOM_FIELDS))
    has_evidence = bool(has_geometry or first(obj, ('osm_id', 'wikidata', 'id')))
    return (has_identity and has_evidence) or (has_geometry and bool(first(obj, ('id',))))


def unpack_question_entity(obj):
    """Prefer nested instantiated entities over their question-template wrapper."""
    if not isinstance(obj, dict):
        return []
    nested = [(k, v) for k, v in obj.items()
              if isinstance(v, dict) and looks_like_entity(v)]
    if nested:
        result = []
        for kind, value in nested:
            merged = dict(obj)
            merged.pop(kind, None)
            merged.update(value)
            merged['_nested_kind'] = kind
            result.append(merged)
        return result
    return [obj] if looks_like_entity(obj) else []


def detect_source_table(obj):
    table = first(obj, SOURCE_FIELDS)
    if table:
        return table
    kind = first(obj, ('_nested_kind',))
    if kind:
        return kind
    for key in NAME_FIELDS:
        if key in obj and key.endswith('_name'):
            return key[:-5]
    return ''


def coordinates(wkt):
    match = re.match(r'^\s*POINT\s*(?:Z\s*)?\(\s*([-+\d.eE]+)\s+([-+\d.eE]+)', wkt, re.I)
    return (match.group(1), match.group(2)) if match else ('', '')


def normalize_id(value):
    return re.sub(r'\s+', ' ', value.strip().lower())


def record(obj):
    name = first(obj, NAME_FIELDS)
    geom = first(obj, GEOM_FIELDS)
    lon, lat = coordinates(geom)
    table = detect_source_table(obj)
    local_id = first(obj, ('id',))
    osm_id = first(obj, ('osm_id',))
    osm_type = first(obj, ('osm_type', 'osm_element_type', 'element_type'))
    wd = first(obj, ('wikidata',))
    country = first(obj, COUNTRY_FIELDS)
    country_source = next((key for key in COUNTRY_FIELDS if obj.get(key)), '')
    if osm_id:
        # Include known OSM element type; different elements can share numeric IDs.
        key = 'osm:' + (osm_type + ':' if osm_type else 'unknown:') + osm_id
    elif wd:
        key = 'wikidata:' + wd
    elif local_id:
        key = 'local:' + (table or 'unknown') + ':' + local_id
    else:
        # Prevent identical anonymous name/geometry records from duplicating.
        fingerprint = json.dumps([normalize_id(name), geom], ensure_ascii=False)
        key = 'anonymous:' + hashlib.sha256(fingerprint.encode()).hexdigest()[:24]
    category = first(obj, ('main_category',))
    subcategory = first(obj, ('sub_category',))
    if not category:
        for field in ('natural', 'waterway', 'leisure', 'tourism', 'amenity', 'landuse', 'boundary'):
            if obj.get(field):
                category, subcategory = field, str(obj[field])
                break
    result = {
        'entity_key': key,
        'name': name,
        'local_id': local_id,
        'source_table': table,
        'osm_id': osm_id,
        'osm_type': osm_type,
        'wikidata': wd,
        'wikipedia': first(obj, ('wikipedia',)),
        'country': country,
        'country_source': country_source,
        'state': first(obj, ('addr_state', 'state')),
        'city': first(obj, ('addr_city', 'city')),
        'geometry_wkt': geom,
        'geometry_srid': first(obj, ('srid', 'geometry_srid')) or ('4326' if geom else ''),
        'longitude': lon,
        'latitude': lat,
        'feature_type': first(obj, ('_nested_kind', 'type', 'feature_type')) or table,
        'category': category,
        'subcategory': subcategory,
        'website': first(obj, ('website', 'contact:website')),
        'source_kg': first(obj, ('source_kg',)) or ('OSM' if osm_id else ''),
        'metadata_json': json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)
    }
    return result


def store(conn, obj, question_id, role, slot):
    if not looks_like_entity(obj):
        return
    data = record(obj)
    key = data['entity_key']
    old = conn.execute('SELECT * FROM entities WHERE entity_key=?', (key,)).fetchone()
    if old:
        old = dict(old)
        for col in COLUMNS:
            if col == 'metadata_json':
                continue
            if not old[col] and data[col]:
                old[col] = data[col]
        # Preserve source fields encountered in later occurrences.
        metadata = json.loads(old['metadata_json'])
        for field, value in obj.items():
            if field not in metadata or not metadata[field]:
                metadata[field] = value
        old['metadata_json'] = json.dumps(metadata, ensure_ascii=False, sort_keys=True, default=str)
        conn.execute('UPDATE entities SET ' + ','.join(c + '=?' for c in COLUMNS[1:]) +
                     ' WHERE entity_key=?', [old[c] for c in COLUMNS[1:]] + [key])
    else:
        conn.execute('INSERT INTO entities VALUES (' + ','.join('?' for _ in COLUMNS) + ')',
                     [data[c] for c in COLUMNS])
    conn.execute('INSERT OR IGNORE INTO mentions VALUES (?,?,?,?)',
                 (str(question_id), role, str(slot), key))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('input_jsonl', help='Original GS-QA questions JSONL')
    ap.add_argument('--out', default='gsqa_entities.csv')
    ap.add_argument('--mentions', default='gsqa_entity_mentions.csv')
    ap.add_argument('--exclude-answers', action='store_true', help='Only question-instantiated entities')
    args = ap.parse_args()

    fd, db_path = tempfile.mkstemp(prefix='gsqa_entities_', suffix='.sqlite')
    os.close(fd)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE entities (' + ','.join(c + ' TEXT' for c in COLUMNS) +
                 ', PRIMARY KEY (entity_key))')
    conn.execute('CREATE TABLE mentions (question_id TEXT, role TEXT, slot TEXT, entity_key TEXT, '
                 'PRIMARY KEY (question_id,role,slot,entity_key))')
    question_count = 0
    with open(args.input_jsonl, encoding='utf-8') as f:
        for line_no, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                question = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f'Invalid JSON on line {line_no}: {exc}') from exc
            question_count += 1
            question_id = question.get('id', f'line:{line_no}')
            for slot, val in (question.get('question_entities') or {}).items():
                for obj in unpack_question_entity(val):
                    store(conn, obj, question_id, 'question', slot)
            if not args.exclude_answers:
                for index, val in enumerate(question.get('answers') or []):
                    if isinstance(val, dict):
                        store(conn, val, question_id, 'answer', index)
            if question_count % 100 == 0:
                conn.commit()
    conn.commit()

    with open(args.out, 'w', encoding='utf-8', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(list(COLUMNS) + ['question_count', 'answer_count'])
        for row in conn.execute('''SELECT e.*, COUNT(DISTINCT m.question_id) AS question_count,
             COUNT(DISTINCT CASE WHEN m.role='answer' THEN m.question_id END) AS answer_count
             FROM entities e LEFT JOIN mentions m ON e.entity_key=m.entity_key
             GROUP BY e.entity_key ORDER BY e.entity_key'''):
            writer.writerow([row[c] for c in COLUMNS] + [row['question_count'], row['answer_count']])

    with open(args.mentions, 'w', encoding='utf-8', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(['question_id', 'role', 'slot', 'entity_key'])
        for row in conn.execute('SELECT * FROM mentions ORDER BY question_id, role, slot'):
            writer.writerow(tuple(row))

    entity_count = conn.execute('SELECT COUNT(*) FROM entities').fetchone()[0]
    mention_count = conn.execute('SELECT COUNT(*) FROM mentions').fetchone()[0]
    print(f'Questions: {question_count}, unique entities: {entity_count}, mentions: {mention_count}')
    print(f'Entities saved to: {args.out}')
    print(f'Mentions saved to: {args.mentions}')
    conn.close()
    os.unlink(db_path)


if __name__ == '__main__':
    main()
