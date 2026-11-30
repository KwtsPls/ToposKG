#!/usr/bin/env python3
"""Small end-to-end test: original-style question, ToposKG NT catalog, provenance audit.

Does not depend on either full external dataset.
"""
import csv
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / 'scripts'
ONTOLOGY = ROOT / 'ontology' / 'toposkg_ontology.ttl'
TOP = 'http://toposkg.di.uoa.gr/ontology/'
GEO = 'http://www.opengis.net/ont/geosparql#'
RDF = 'http://www.w3.org/1999/02/22-rdf-syntax-ns#'

with tempfile.TemporaryDirectory() as dirname:
    work = Path(dirname)
    record = {
        'id': 42,
        'type': 'intersects+count',
        'question': 'How many lakes intersect Test County?',
        'sql': "SELECT COUNT(*) FROM lakes WHERE ST_Intersects(lakes.geometry, ST_GeomFromText('POLYGON ((-101 39, -100 39, -100 40, -101 40, -101 39))',4326));",
        'answers': [{'count': 1}],
        'question_entities': {},
        'answer_type': 'count'
    }
    (work / 'questions.jsonl').write_text(json.dumps(record) + '\n')
    with (work / 'links.csv').open('w', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(['entity_key', 'toposkg_uri'])
    (work / 'features.nt').write_text(
        f'<https://example.org/lake/1> <{RDF}type> <{TOP}Lake> .\n'
        f'<https://example.org/lake/1> <{GEO}hasGeometry> <https://example.org/geometry/1> .\n'
        f'<https://example.org/geometry/1> <{GEO}asWKT> '
        '"POLYGON ((-100.9 39.1, -100.8 39.1, -100.8 39.2, -100.9 39.2, -100.9 39.1))"'
        f'^^<{GEO}wktLiteral> .\n'
    )
    subprocess.run([
        sys.executable, str(SCRIPTS / '10_evaluate_gsqa_offline.py'), str(work / 'questions.jsonl'),
        '--links', str(work / 'links.csv'), '--extra-nt', f'lakes:{work / "features.nt"}',
        '--ontology', str(ONTOLOGY), '--catalog-cache', str(work / 'features.sqlite'),
        '--geometry-cache', str(work / 'geo.sqlite'),
        '--question-workers', '1', '--workers', '1', '--log-every', '0',
        '--out', str(work / 'results.csv'), '--summary', str(work / 'summary.json'),
        '--type-summary', str(work / 'by_type.csv')
    ], check=True, stdout=subprocess.DEVNULL)
    rows = list(csv.DictReader((work / 'results.csv').open()))
    assert len(rows) == 1, rows
    assert int(rows[0]['nt_candidates_checked']) >= 1, rows
    assert int(rows[0]['nt_features_matching']) >= 1, rows
    subprocess.run([
        sys.executable, str(SCRIPTS / '11_audit_gsqa_catalog.py'), str(work / 'features.sqlite'),
        '--results', str(work / 'results.csv'), '--out', str(work / 'audit.json'), '--require-nt'
    ], check=True, stdout=subprocess.DEVNULL)
    assert json.loads((work / 'audit.json').read_text())['toposkg_nt_features'] >= 1
    print('Offline NT ingestion and per-question provenance smoke test passed.')
