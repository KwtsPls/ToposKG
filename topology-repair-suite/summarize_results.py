#!/usr/bin/env python3
"""Seed-level mean/SD and paired baseline-vs-guided comparison (same reference/entities)."""
import argparse
from collections import defaultdict
import csv
from pathlib import Path
import statistics as st
from benchmark_common import csv_write


def read(path):
    with Path(path).open(newline='',encoding='utf-8') as f:
        return list(csv.DictReader(f))


def number(r,k):
    v=r.get(k,'')
    return float(v) if v not in ('',None) else None


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--evaluation',required=True)
    args=p.parse_args(); folder=Path(args.evaluation)
    runs=read(folder/'runs.csv')
    if not (folder/'fidelity_summary.csv').exists():
        raise SystemExit('No successful fidelity runs; inspect runs.csv')
    fidelity=read(folder/'fidelity_summary.csv')
    top=read(folder/'topology_summary.csv')
    # Seed is the unit of replication; report SD across runs, not across counties.
    keys=('source','kind','method','reference','stratum')
    groups=defaultdict(list)
    for r in fidelity:
        groups[tuple(r[k] for k in keys)].append(r)
    summaries=[]
    for group,rows in sorted(groups.items()):
        out=dict(zip(keys,group)); out['scored_runs']=len(rows)
        out['successful_runs']=sum(r.get('status')=='ok' for r in rows)
        out['partial_runs']=sum(r.get('status')=='partial' for r in rows)
        out['attempted_runs']=sum(all(r[k]==out[k] for k in ('source','kind','method')) for r in runs)
        for k in ('after_mean_iou','after_micro_iou','after_median_iou','after_mean_dice','after_mean_relative_area_error','after_mean_symmetric_difference_km2','mean_delta_iou','after_adj_f1','mean_input_output_iou','wall_seconds','max_rss_kb'):
            vals=[number(r,k) for r in rows if number(r,k) is not None]
            if vals:
                out[k+'_seed_mean']=st.mean(vals)
                out[k+'_seed_sd']=st.stdev(vals) if len(vals)>1 else None
        summaries.append(out)
    csv_write(folder/'seed_summary.csv',summaries)
    baseline={(r['scenario'],r['reference'],r['stratum']):r for r in fidelity if r['method']=='baseline'}
    topology={(r['scenario'],r['method']):r for r in top}
    paired=[]
    for guided in fidelity:
        if not guided['method'].startswith('informed'):
            continue
        sid=guided['scenario']; ref=guided['reference']; stratum=guided['stratum']
        base=baseline.get((sid,ref,stratum))
        if base is None:
            continue
        def entities(method):
            return {r['entity']:r for r in read(folder/sid/method/f'fidelity_{ref}_entities.csv')}
        b=entities('baseline'); g=entities(guided['method'])
        def in_stratum(r):
            if stratum=='selected': return r['selected']=='True'
            if stratum=='affected': return r['affected']=='True'
            if stratum=='unaffected': return r['affected']=='False'
            if stratum=='unmodified_input': return r['selected']=='False'
            return True
        common=[e for e in sorted(b.keys() & g.keys()) if in_stratum(b[e]) and b[e]['reference_entity']==g[e]['reference_entity'] and b[e].get('after_iou','')!='' and g[e].get('after_iou','')!='']
        d=[float(g[e]['after_iou'])-float(b[e]['after_iou']) for e in common]
        tbase=topology[(sid,'baseline')]; tguide=topology[(sid,guided['method'])]
        row={k:guided[k] for k in ('scenario','source','kind','seed','method','guide','reference','stratum')}
        row.update(baseline_status=base.get('status',''), informed_status=guided.get('status',''), common_scored=len(common),baseline_mean_iou=st.mean(float(b[e]['after_iou']) for e in common) if common else None,
                   informed_mean_iou=st.mean(float(g[e]['after_iou']) for e in common) if common else None,
                   informed_minus_baseline_iou=st.mean(d) if d else None,improved=sum(x>1e-9 for x in d),worsened=sum(x< -1e-9 for x in d),
                   baseline_overlap_pairs=tbase['after_county_overlap_pairs'],informed_overlap_pairs=tguide['after_county_overlap_pairs'],
                   baseline_groups_passed=tbase['after_groups_passed'],informed_groups_passed=tguide['after_groups_passed'],
                   baseline_wall_seconds=tbase.get('wall_seconds',''),informed_wall_seconds=tguide.get('wall_seconds',''))
        paired.append(row)
    csv_write(folder/'paired_comparison.csv',paired)
    print(f'Wrote {len(summaries)} seed-summary rows and {len(paired)} paired rows')


if __name__=='__main__':
    main()
