#!/usr/bin/env python3
"""Smoke/regression tests for permissive GS-QA linker; no NT files needed."""
import importlib.util
from pathlib import Path
import tempfile
import csv
import subprocess
import sys

script = Path(__file__).resolve().parents[1] / 'scripts' / '08_link_gsqa_toposkg_v3.py'
spec = importlib.util.spec_from_file_location('gsqa_linker', script)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def rec(name, wd, klass, country='USA'):
    return {'names': {name}, 'wd': {wd} if wd else set(), 'osm': set(),
            'types': {mod.TOP + klass}, 'countries': {country},
            'parents': set(), 'geoms': set(), 'levels': set()}


def src(name, wd, state):
    return {'entity_key': f'src:{name}', 'name': name, 'wikidata': wd,
            'osm_id': '', 'osm_type': '', '_osm_type': '',
            '_state': mod.normalize(state), '_country': 'USA',
            '_names': mod.variants(name), '_natural': False,
            'source_table': 'regions', 'state': state, 'country': 'USA'}


def check_case(name, source_wd, state, wrong_state, correct_uri, wrong_uri):
    source = src(name, source_wd, state)
    records = {
        wrong_uri: rec(name, source_wd, 'AdminUnit_Level2'),
        correct_uri: rec(name, 'Q123456789', 'AdminUnit_Level2'),
    }
    parents = {}
    # Provide explicit full-name labels with state disambiguation.
    records[wrong_uri]['names'].add(name + ', ' + wrong_state + ', United States of America')
    records[correct_uri]['names'].add(name + ', ' + state + ', United States of America')
    links, cand, unresolved, counts = mod.choose_links(
        {source['entity_key']: source}, records, {}, parents, 50, 2.0, 80, 'balanced')
    assert len(cand) == 2, (name, cand)
    assert cand[0]['toposkg_uri'] == correct_uri, (name, cand)
    assert cand[1]['state_conflict'] == 1, (name, cand)
    assert cand[0]['text_similarity'] == 100
    assert all(x['toposkg_uri'] != wrong_uri for x in links)
    return len(links), cand


for name, wd, state, other in [
    ('St. Clair County', 'Q7771', 'Michigan', 'Alabama'),
    ('Gallatin County', 'Q7772', 'Montana', 'Illinois'),
    ('Blaine County', 'Q7773', 'Oklahoma', 'Nebraska'),
    ('Forsyth County', 'Q7774', 'North Carolina', 'Georgia'),
]:
    check_case(name, wd, state, other, f'http://example.org/{state.replace(" ", "_")}',
               f'http://example.org/{other.replace(" ", "_")}')

source = src('San Diego County', '', 'California')
records = {
    'urn:city': rec('San Diego City', '', 'AdminUnit_Level2'),
    'urn:county': rec('San Diego County', '', 'AdminUnit_Level2'),
}
for uri in records:
    records[uri]['names'].add('San Diego, California, United States of America')
links, cand, unresolved, stats = mod.choose_links(
    {source['entity_key']: source}, records, {}, {}, 50, 2.0, 80, 'balanced')
assert cand[0]['toposkg_uri'] == 'urn:county', cand
assert cand[1]['admin_level_conflict'] == 1, cand
assert all(row['toposkg_uri'] != 'urn:city' for row in links)

assert 'forsyth' in mod.variants('Forsyth County')
assert 'saint clair' in mod.variants('St. Clair County')
print('All 5 county disambiguation tests passed.')

# A reviewer should get every discovered same-named county, not just top five.
source = src('Washington County', '', '')
records = {f'urn:county:{i}': rec('Washington County', '', 'AdminUnit_Level2')
           for i in range(18)}
links, cand, unres, stats = mod.choose_links(
    {source['entity_key']: source}, records, {}, {}, 50, 2.0, 80, 'balanced')
assert len(cand) == 18, len(cand)
assert not links, 'Ambiguous name-only counties must not become automatic links'

# Matching Wikidata must not beat contradictory ToposKG geometry.
source = src('Lewis County', 'Q777', '')
records = {
    'urn:bad': rec('Lewis County', 'Q777', 'AdminUnit_Level2'),
    'urn:good': rec('Lewis County', 'Q888', 'AdminUnit_Level2')
}
spatial = {
    ('urn:bad', source['entity_key']): {'spatial_relation': 'polygons_disjoint',
                                      'distance_m': 3000000, 'spatial_bonus': -40},
    ('urn:good', source['entity_key']): {'spatial_relation': 'polygon_iou:0.9980',
                                       'distance_m': 100, 'spatial_bonus': 40}
}
links, cand, unres, stats = mod.choose_links(
    {source['entity_key']: source}, records, spatial, {}, 50, 2.0, 80, 'balanced')
assert cand[0]['toposkg_uri'] == 'urn:good', cand
assert cand[1]['spatial_conflict'] == 1, cand
print('Candidate breadth and geometry-veto tests passed.')
