#!/usr/bin/env python3
"""Adjudicate v3 GS-QA/ToposKG candidates without guessing missing KG resources.

Outputs separate identity-supporting mappings from geometry-only proxies.
Candidates must contain the columns emitted by 08_link_gsqa_toposkg_v3.py.
"""
import argparse
import csv
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

csv.field_size_limit(min(sys.maxsize, 2**31 - 1))

LINK_FIELDS = [
    'entity_key', 'name', 'source_wikidata', 'osm_id', 'toposkg_uri',
    'toposkg_wikidata', 'status', 'evidence', 'geometry_quality',
    'polygon_iou', 'distance_m', 'toposkg_names', 'parent_labels',
    'toposkg_classes', 'review_note', 'candidate_count',
    'usable_for_linked_geosparql', 'safe_for_sameas', 'identity_basis',
    'wikidata_conflict', 'geometry_review_required', 'source_candidate_rank'
]


def save_csv(path, rows, fields):
    with open(path, 'w', encoding='utf-8', newline='') as f:
        writer = csv.DictWriter(f, fields, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(rows)


def iou(row):
    val = (row.get('spatial_relation') or '').strip()
    if val.startswith('polygon_iou:'):
        try:
            return float(val.split(':', 1)[1])
        except ValueError:
            pass
    return None


def no(row, key):
    return (row.get(key) or '').strip() in ('1', 'true', 'True')


def review(row):
    overlap = iou(row)
    name = row.get('name_match', '')
    wd_match = no(row, 'wikidata_match')
    wd_conflict = no(row, 'wikidata_conflict')
    level_conflict = no(row, 'admin_level_conflict')
    state_conflict = no(row, 'state_conflict')
    geo_conflict = no(row, 'spatial_conflict')
    if level_conflict or state_conflict:
        return 'reject_identity_type_or_state', 'Administrative type/state conflict'
    if geo_conflict:
        return 'reject_spatially_incompatible', 'Candidate geometry is disjoint or clearly distant'
    if name not in ('exact', 'alias'):
        return 'review_name_only', 'Text match does not establish identity'
    if wd_match:
        return 'accept_identifier', 'Matching Wikidata ID and name; assess geometry separately'
    if overlap is not None and overlap >= 0.65:
        if wd_conflict:
            return 'accept_geometry_wikidata_conflict', 'Strong overlapping geometry and name; Wikidata contradiction retained'
        return 'accept_geometry_name', 'Name and significant polygon overlap'
    if overlap is not None and overlap >= 0.20:
        return 'review_partial_overlap', 'Partial overlap insufficient without identifier agreement'
    if overlap is not None:
        return 'reject_non_equivalent_geometry', 'Overlap too small for identity'
    return 'review_unverified_text', 'No usable identifier or sufficiently strong geometry evidence'


def linkrow(r, source_count, category, reason):
    overlap = iou(r)
    wd = no(r, 'wikidata_match')
    wd_conflict = no(r, 'wikidata_conflict')
    if overlap is None:
        geo_quality = 'not_comparable'
    elif overlap >= 0.8:
        geo_quality = 'high_agreement'
    elif overlap >= 0.5:
        geo_quality = 'moderate_agreement'
    else:
        geo_quality = 'large_geometry_difference'
    quality_issue = (overlap is not None and overlap < 0.5) or overlap is None
    safe_sameas = int(wd and not wd_conflict and (overlap is None or overlap >= 0.5))
    return {
        'entity_key': r['entity_key'], 'name': r['name'],
        'source_wikidata': r.get('source_wikidata', ''), 'osm_id': '',
        'toposkg_uri': r['toposkg_uri'],
        'toposkg_wikidata': r.get('toposkg_wikidata', ''),
        'status': category, 'evidence': r.get('evidence', ''),
        'geometry_quality': geo_quality,
        'polygon_iou': '' if overlap is None else f'{overlap:.4f}',
        'distance_m': r.get('distance_m', ''),
        'toposkg_names': r.get('toposkg_names', ''),
        'parent_labels': r.get('parent_labels', ''),
        'toposkg_classes': r.get('classes', ''),
        'review_note': reason, 'candidate_count': source_count,
        'usable_for_linked_geosparql': '1',
        'safe_for_sameas': str(safe_sameas),
        'identity_basis': 'wikidata_and_name' if wd else 'geometry_name',
        'wikidata_conflict': r.get('wikidata_conflict', '0'),
        'geometry_review_required': str(int(quality_issue)),
        'source_candidate_rank': r.get('rank', '')
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('candidates_csv')
    p.add_argument('--out-dir', default='gsqa_v3_cleaned')
    p.add_argument('--previous', help='Optional prior usable-links CSV for recovery statistics')
    args = p.parse_args()
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    with open(args.candidates_csv, encoding='utf-8-sig', newline='') as f:
        reader = csv.DictReader(f)
        required = {'entity_key', 'toposkg_uri', 'decision', 'spatial_relation',
                    'name_match', 'wikidata_match', 'admin_level_conflict'}
        missing = required - set(reader.fieldnames or [])
        if missing:
            p.error('Missing columns: ' + ', '.join(sorted(missing)))
        all_rows = list(reader)
    groups = defaultdict(list)
    for r in all_rows:
        groups[r['entity_key']].append(r)
    accepted, proxies, unresolved, audited = [], [], [], []
    summary = Counter()
    for key, rows in groups.items():
        rows.sort(key=lambda r: int(r.get('rank') or 99999))
        decisions = [(r, *review(r)) for r in rows]
        # Prefer identifiers and high-overlap names; DO NOT guess a nearby county for a city.
        candidates = [item for item in decisions if item[1].startswith('accept_')]
        candidates.sort(key=lambda item: (
            not no(item[0], 'wikidata_match'),
            -(iou(item[0]) if iou(item[0]) is not None else -1),
            -float(item[0].get('score') or 0)
        ))
        selection = candidates[0] if candidates else None
        if selection:
            r, label, note = selection
            # Prevent duplicate Wikidata match from suppressing a clear type conflict
            accepted.append(linkrow(r, len(rows), label, note))
            summary[label] += 1
        else:
            # Special Henry County VA case: GAUL label "Henry (City)" apparently
            # refers to a county/city combination. Spatial proxy only, not sameAs.
            proxy = None
            if key == 'wikidata:Q505841':
                proxy = next((r for r in rows if r['toposkg_uri'].endswith('/gaul_usa_122881')
                              and iou(r) is not None and iou(r) >= .99), None)
            if proxy:
                tmp = linkrow(proxy, len(rows), 'geometry_proxy_not_identity',
                    'Census county/city combination label, not verified identical to Henry County; geometry-only sensitivity analysis')
                tmp['safe_for_sameas'] = '0'
                proxies.append(tmp)
            top = rows[0]
            unresolved.append({
                'entity_key': key, 'name': top.get('name', ''),
                'source_wikidata': top.get('source_wikidata', ''),
                'candidate_count': len(rows),
                'top_candidate_uri': top.get('toposkg_uri', ''),
                'top_candidate_name': top.get('toposkg_names', ''),
                'top_candidate_state': top.get('parent_labels', ''),
                'top_candidate_iou': '' if iou(top) is None else f'{iou(top):.4f}',
                'top_candidate_note': decisions[0][2],
                'status': 'geometry_proxy_available' if proxy else 'unresolved',
                'next_step': 'Scan additional OSM/GAUL administrative levels for the correct city or county; do not convert contained-in relations to identity'
            })
        for r, status, note in decisions:
            rr = dict(r)
            if selection and r['toposkg_uri'] == selection[0]['toposkg_uri']:
                rr['audit_decision'] = 'selected'
                rr['audit_reason'] = selection[2]
            elif any(p['entity_key']==key and p['toposkg_uri']==r['toposkg_uri'] for p in proxies):
                rr['audit_decision'] = 'geometry_proxy_only'
                rr['audit_reason'] = 'High overlap but likely county/city combination, not exact identity'
            else:
                rr['audit_decision'] = status if status.startswith('reject') else 'not_selected_' + status
                rr['audit_reason'] = note
            audited.append(rr)
    # Identity mappings (main experiment); optional geometry proxy is a separate sensitivity run.
    save_csv(out / 'usable_links.csv', accepted, LINK_FIELDS)
    save_csv(out / 'strict_high_agreement_links.csv', [x for x in accepted
             if x['polygon_iou'] and float(x['polygon_iou']) >= .8], LINK_FIELDS)
    save_csv(out / 'extended_geometry_links.csv', accepted + proxies, LINK_FIELDS)
    save_csv(out / 'geometry_proxies.csv', proxies, LINK_FIELDS)
    save_csv(out / 'unresolved.csv', unresolved, list(unresolved[0]) if unresolved else [
        'entity_key', 'name', 'status'])
    save_csv(out / 'candidates_audited.csv', audited, list(audited[0]) if audited else ['entity_key'])
    # Two-field map for scripts that need a minimal join.
    save_csv(out / 'minimal_mappings.csv', accepted,
             ['entity_key', 'toposkg_uri'])
    if args.previous:
        with open(args.previous, encoding='utf-8-sig', newline='') as f:
            previous = {r['entity_key']:r['toposkg_uri'] for r in csv.DictReader(f)}
        new = [r for r in accepted if r['entity_key'] not in previous]
        changed = [r for r in accepted if r['entity_key'] in previous
                   and r['toposkg_uri'] != previous[r['entity_key']]]
        save_csv(out / 'newly_recovered_links.csv', new, LINK_FIELDS)
    else:
        previous, new, changed = {}, [], []
    report = {
        'input_candidates': len(all_rows),
        'unique_entities': len(groups),
        'accepted_identity_candidates': len(accepted),
        'new_geometry_only_proxies': len(proxies),
        'compared_previous_links': len(previous),
        'new_over_previous': len(new),
        'changed_existing_links': len(changed),
        'unresolved_identity': len(unresolved),
        'strong_geometric_agreement_iou_0_8': sum(
            float(x['polygon_iou']) >= .8 for x in accepted if x['polygon_iou']),
        'moderate_geometric_agreement_iou_0_5_to_0_8': sum(
            .5 <= float(x['polygon_iou']) < .8 for x in accepted if x['polygon_iou']),
        'low_geometric_agreement_below_0_5': sum(
            float(x['polygon_iou']) < .5 for x in accepted if x['polygon_iou']),
        'no_comparable_polygon_iou': sum(not x['polygon_iou'] for x in accepted),
        'wikidata_matches': sum(x['identity_basis']=='wikidata_and_name' for x in accepted),
        'wikidata_conflicts': sum(x['wikidata_conflict']=='1' for x in accepted),
        'accepted_by_rule': dict(summary),
        'review_note': 'Candidate-file adjudication only; no full ToposKG NT data was supplied for additional discovery.'
    }
    (out/'summary.json').write_text(json.dumps(report, indent=2), encoding='utf8')
    print(json.dumps(report,indent=2))


if __name__ == '__main__':
    main()
