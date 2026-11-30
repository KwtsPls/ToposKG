#!/usr/bin/env python3
"""Run Java baseline/guided repair and independently evaluate its RDF output."""
import argparse
from collections import defaultdict
from functools import lru_cache
import logging
import os
import re
import signal
import math
from pathlib import Path
import statistics as stats
import subprocess
import time

import shapely as sh
from shapely.strtree import STRtree
from benchmark_common import *


@lru_cache(maxsize=5)
def cached(path):
    return read_normalized(path)


def g_of(rows, eid):
    return rows.get(eid, {}).get('geom')


def shape_status(g):
    if g is None or (g.geom_type == 'Point' and g.is_empty):
        return 'missing'
    if g.is_empty:
        return 'empty'
    if g.geom_type not in ('Polygon','MultiPolygon'):
        return 'nonpolygonal'
    if not g.is_valid:
        return 'invalid'
    return 'valid'


def pair_analysis(rows, ids, epsilon):
    ids = sorted(e for e in ids if usable(g_of(rows,e)))
    geoms = [g_of(rows,e) for e in ids]
    tree = STRtree(geoms)
    overlaps, touches = [], set()
    for i,g in enumerate(geoms):
        for j in tree.query(g,predicate='intersects'):
            j = int(j)
            if j <= i:
                continue
            h = geoms[j]
            if g.touches(h):
                touches.add((ids[i],ids[j]))
                continue
            inter = polygonal(g.intersection(h))
            if inter.area > epsilon:
                overlaps.append(dict(entity_a=ids[i],entity_b=ids[j],area_deg2=inter.area,area_km2=area_km2(inter)))
    return overlaps,touches


def topology(rows, expected, epsilon, phase):
    counties = [e for e,r in expected.items() if r['level']=='county']
    status = [shape_status(g_of(rows,e)) for e in counties]
    groups = defaultdict(list)
    for e,r in expected.items():
        if r['parent']:
            groups[r['parent']].append(e)
    results = []
    for parent,ids in sorted(groups.items()):
        p = g_of(rows,parent)
        valid = [g_of(rows,e) for e in ids if usable(g_of(rows,e))]
        row = dict(phase=phase,parent=parent,level=expected[parent]['level'],children=len(ids),unusable_children=len(ids)-len(valid),parent_valid=usable(p),passed=False)
        if not usable(p):
            results.append(row)
            continue
        u = union(valid)
        gap = polygonal(p.difference(u))
        overflow = polygonal(u.difference(p))
        # multiplicity-excess area (not pairwise area, which double-counts triple overlaps differently)
        duplicate = max(0.0,sum(g.area for g in valid)-u.area)
        pair_violations,_ = pair_analysis(rows,ids,epsilon)
        containment = sum(g.difference(p).area > epsilon for g in valid)
        row.update(gap_deg2=gap.area,gap_km2=area_km2(gap),overflow_deg2=overflow.area,overflow_km2=area_km2(overflow),
                   overlap_excess_deg2=duplicate,overlap_excess_km2=max(0.0,sum(area_km2(g) for g in valid)-area_km2(u)),
                   sibling_overlap_pairs=len(pair_violations),containment_violations=containment,
                   exact_parent_union=p.equals(u),passed=len(valid)==len(ids) and gap.area<=epsilon and overflow.area<=epsilon and duplicate<=epsilon and not pair_violations and containment==0)
        results.append(row)
    overlaps,touches = pair_analysis(rows,counties,epsilon)
    cross = sum(expected[r['entity_a']]['parent']!=expected[r['entity_b']]['parent'] for r in overlaps)
    summary = dict(phase=phase,counties=len(counties),county_valid=status.count('valid'),county_missing=status.count('missing'),county_empty=status.count('empty'),
                   county_invalid=status.count('invalid'),county_nonpolygonal=status.count('nonpolygonal'),county_overlap_pairs=len(overlaps),
                   county_cross_state_overlap_pairs=cross,county_pairwise_overlap_km2=sum(r['area_km2'] for r in overlaps),county_touch_pairs=len(touches),
                   groups=len(results),groups_passed=sum(r['passed'] for r in results),groups_exact_parent_union=sum(r.get('exact_parent_union',False) for r in results),
                   groups_unverifiable=sum(not r['parent_valid'] for r in results),missing_expected_entities=sum(e not in rows for e in expected),
                   unexpected_entities=len(set(rows)-set(expected)),hierarchy_changes=sum(e in rows and rows[e]['parent']!=r['parent'] for e,r in expected.items()))
    for level in ('root','state'):
        group = [r for r in results if r['level']==level]
        for key in ('gap_km2','overflow_km2','overlap_excess_deg2','overlap_excess_km2','sibling_overlap_pairs','containment_violations'):
            # Never mix root and state areas or silently assume unverifiable groups have zero area.
            summary[level+'_'+key] = sum(r[key] for r in group if key in r) if all(key in r for r in group) else None
    return summary,results,overlaps,touches


def shape_metrics(g, ref):
    if not usable(ref):
        return None
    a = area_km2(ref)
    if a <= 0:
        return None
    if not usable(g):
        return dict(iou=0.0,dice=0.0,relative_area_error=1.0,symmetric_difference_km2=a,reference_area_km2=a,intersection_km2=0.0,union_km2=a,exact=False)
    if g.equals(ref):
        return dict(iou=1.0,dice=1.0,relative_area_error=0.0,symmetric_difference_km2=0.0,reference_area_km2=a,intersection_km2=a,union_km2=a,exact=True)
    # Overlay in original coordinates, then measure on equal-area projection.
    inter = area_km2(polygonal(g.intersection(ref)))
    un = area_km2(polygonal(g.union(ref)))
    sym = area_km2(polygonal(g.symmetric_difference(ref)))
    b = area_km2(g)
    return dict(iou=min(1.0,max(0.0,inter/un)) if un else 0.0,dice=min(1.0,max(0.0,2*inter/(a+b))),relative_area_error=abs(b-a)/a,
                symmetric_difference_km2=sym,reference_area_km2=a,intersection_km2=inter,union_km2=un,exact=False)


def safe_metrics(g, ref, e):
    try:
        return shape_metrics(g,ref)
    except Exception as exc:
        logging.error('Metric failure for %s: %s',e,exc)
        return None


def fidelity(before, after, expected, reference, scenario):
    target = {e:r for e,r in expected.items() if r['level']=='county'}
    ref_counties = {e:r for e,r in reference.items() if r['level']=='county'}
    matches = match_rows(target,ref_counties)
    selected,affected = set(scenario['selected']),set(scenario['affected'])
    per = []
    for e in sorted(target):
        ref_id = matches.get(e)
        b,a = g_of(before,e),g_of(after,e)
        row = dict(entity=e,reference_entity=ref_id or '',selected=e in selected,affected=e in affected,before_status=shape_status(b),after_status=shape_status(a),
                   matched=bool(ref_id),recovered=shape_status(b) in ('missing','empty') and usable(a),
                   changed=usable(a) and (not usable(b) or not b.equals(a)))
        if ref_id:
            r = g_of(reference,ref_id)
            for prefix,g in [('before',b),('after',a)]:
                m = safe_metrics(g,r,e)
                if m is not None:
                    row.update({prefix+'_'+k:v for k,v in m.items()})
        if usable(b):
            m = safe_metrics(a,b,e)
            if m is not None:
                row['input_output_iou'] = m['iou']
                row['input_output_symmetric_difference_km2'] = m['symmetric_difference_km2']
        if 'before_iou' in row and 'after_iou' in row:
            row['delta_iou']=row['after_iou']-row['before_iou']
        per.append(row)
    summaries=[]
    strata = {'all':lambda r:True,'selected':lambda r:r['selected'],'affected':lambda r:r['affected'],'unaffected':lambda r:not r['affected'],
              'unmodified_input':lambda r:not r['selected']}
    for label,filter_fn in strata.items():
        rs = [r for r in per if filter_fn(r)]
        scored = [r for r in rs if 'delta_iou' in r]
        row = dict(stratum=label,n=len(rs),matched=sum(r['matched'] for r in rs),scored=len(scored),
                   metric_failures=sum(r['matched'] for r in rs)-len(scored),recovered=sum(r['recovered'] for r in rs),changed=sum(r['changed'] for r in rs),
                   after_valid=sum(r['after_status']=='valid' for r in rs))
        if scored:
            for prefix in ('before','after'):
                for metric in ('iou','dice','relative_area_error','symmetric_difference_km2'):
                    vals=[r[prefix+'_'+metric] for r in scored]
                    row[prefix+'_mean_'+metric]=stats.mean(vals)
                    row[prefix+'_median_'+metric]=stats.median(vals)
                row[prefix+'_micro_iou']=sum(r[prefix+'_intersection_km2'] for r in scored)/sum(r[prefix+'_union_km2'] for r in scored)
                row[prefix+'_exact_count']=sum(r[prefix+'_exact'] for r in scored)
            row['mean_delta_iou']=stats.mean(r['delta_iou'] for r in scored)
            row['improved']=sum(r['delta_iou']>1e-9 for r in scored)
            row['worsened']=sum(r['delta_iou']< -1e-9 for r in scored)
        retained=[r for r in rs if 'input_output_iou' in r]
        if retained:
            row['mean_input_output_iou']=stats.mean(r['input_output_iou'] for r in retained)
            row['input_output_total_symmetric_difference_km2']=sum(r['input_output_symmetric_difference_km2'] for r in retained)
        summaries.append(row)
    return per,summaries,matches


def adjacency_metrics(before_edges,after_edges,ref_edges,matches):
    inverse={r:e for e,r in matches.items()}
    gold={tuple(sorted((inverse[a],inverse[b]))) for a,b in ref_edges if a in inverse and b in inverse}
    result={}
    for phase,edges in [('before',before_edges),('after',after_edges)]:
        predicted={pair for pair in edges if all(e in matches for e in pair)}
        tp=len(predicted & gold); fp=len(predicted-gold); fn=len(gold-predicted)
        result.update({phase+'_adj_tp':tp,phase+'_adj_fp':fp,phase+'_adj_fn':fn,
                       phase+'_adj_precision':tp/(tp+fp) if tp+fp else None,
                       phase+'_adj_recall':tp/(tp+fn) if tp+fn else None,
                       phase+'_adj_f1':2*tp/(2*tp+fp+fn) if 2*tp+fp+fn else None})
    return result


@lru_cache(maxsize=3)
def ref_edges(path,epsilon):
    rows=cached(path)
    return pair_analysis(rows,[e for e,r in rows.items() if r['level']=='county'],epsilon)[1]


def evaluate(root,scenario,repaired,folder,reference_names,epsilon,guide=None):
    before=cached(str(root/scenario['input']))
    expected=cached(str(root/scenario['clean']))
    after=read_normalized(repaired)
    b,bg,bp,be=topology(before,expected,epsilon,'before')
    a,ag,ap,ae=topology(after,expected,epsilon,'after')
    folder.mkdir(parents=True,exist_ok=True)
    csv_write(folder/'topology.csv',[b,a])
    csv_write(folder/'groups.csv',bg+ag)
    csv_write(folder/'overlap_pairs.csv',[dict(phase='before',**r) for r in bp]+[dict(phase='after',**r) for r in ap],['phase','entity_a','entity_b','area_deg2','area_km2'])
    summary=[]
    for name in reference_names:
        path=str(root/'sources'/f'{name}.nt')
        reference=cached(path)
        per,rows,matches=fidelity(before,after,expected,reference,scenario)
        adjacency=adjacency_metrics(be,ae,ref_edges(path,epsilon),matches)
        csv_write(folder/f'fidelity_{name}_entities.csv',per)
        csv_write(folder/f'fidelity_{name}_summary.csv',rows)
        csv_write(folder/f'adjacency_{name}.csv',[adjacency])
        for r in rows:
            summary.append(dict(reference=name,reference_role=('same_source_oracle' if guide==name else 'held_out_original') if name==scenario['source'] and name!='gadm' else 'independent_proxy',**r,**(adjacency if r['stratum']=='all' else {})))
    combined_topology={f'{phase}_{key}':value for phase,row in [('before',b),('after',a)] for key,value in row.items() if key!='phase'}
    before_pairs={(r['entity_a'],r['entity_b']) for r in bp}
    after_pairs={(r['entity_a'],r['entity_b']) for r in ap}
    combined_topology.update(overlap_pairs_resolved=len(before_pairs-after_pairs),
                             overlap_pairs_introduced=len(after_pairs-before_pairs),
                             overlap_pair_removal_rate=len(before_pairs-after_pairs)/len(before_pairs) if before_pairs else None)
    return combined_topology,summary


def plans(scenario,mode,guidance='independent'):
    source=scenario['source']
    refs=['gaul','us_atlas'] if source=='gadm' else [source]
    if mode in ('baseline','both'):
        yield 'baseline',None,refs
    if mode not in ('informed','both'):
        return
    if guidance in ('self','both'):
        # For GADM the same-source reference is dirty, not an oracle.
        yield 'informed_self_'+source,source,refs
    if guidance in ('independent','both'):
        if source=='gadm':
            yield 'informed_gaul','gaul',['us_atlas']
            yield 'informed_us_atlas','us_atlas',['gaul']
        else:
            guide='us_atlas' if source=='gaul' else 'gaul'
            yield 'informed_'+guide,guide,refs


def repair_status(logfile):
    # Old JARs lack this marker; preserve their historic status but make it explicit.
    result = dict(java_repair_status='unknown', skipped_groups=None, skipped_descendants=None)
    if logfile.is_file():
        with logfile.open(encoding='utf-8', errors='replace') as log:
            for line in log:
                match = re.search(r'REPAIR_STATUS status=(COMPLETE|PARTIAL) skippedGroups=(\d+) skippedDescendants=(\d+)', line)
                if match:
                    result = dict(java_repair_status=match[1].lower(), skipped_groups=int(match[2]), skipped_descendants=int(match[3]))
    return result


def command_for(args,root,scenario,repaired,guide,epsilon):
    scope=args.root_scope
    if scope=='auto':
        # State anchors for controlled corruption; country anchor for GADM,
        # allowing state boundaries themselves to be repaired.
        scope='country' if scenario['source']=='gadm' else 'state'
    if scope=='state':
        mapping=scenario['mappings']
        cls=scenario.get('state_class',STATE_CLASS)
        if mapping=='root_mappings.csv':
            raise ValueError('Old benchmark: run generate_benchmark.py --upgrade-existing first')
    else:
        mapping=scenario.get('country_mappings','root_mappings.csv')
        cls=scenario.get('country_class',ROOT_CLASS)
    truth=root/scenario['clean']
    cmd=[args.java,'-Xmx'+args.heap]
    if args.skip_failed_groups:
        cmd.append('-Dtopos.repair.skipFailedGroups=true')
    cmd += ['-jar',str(Path(args.jar).resolve()),
         'repair_topology_guidance' if guide else 'repair_topology',
         str(truth),str(root/scenario['input']),str(root/mapping),str(repaired),
         cls,cls,scenario.get('parent_predicate',PARENT)]
    if guide:
        cmd.append(str(root/'sources'/f'{guide}.nt'))
    cmd.extend([str(args.threads),str(epsilon)])
    return cmd,scope


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--benchmark',required=True)
    p.add_argument('--out',default='evaluation')
    p.add_argument('--mode',choices=['baseline','informed','both'],default='both')
    p.add_argument('--jar','--classpath',dest='jar',help='Executable project JAR (java -jar); --classpath is a legacy alias for a JAR path')
    p.add_argument('--guidance',choices=['self','independent','both'],default='independent',help='Same-source oracle, independent reference, or both')
    p.add_argument('--root-scope',choices=['auto','state','country'],default='auto',help='auto: state anchors for GAUL/us-atlas, country anchor for GADM')
    p.add_argument('--dry-run',action='store_true',help='Print Java commands without running or scoring')
    p.add_argument('--java',default='java')
    p.add_argument('--heap',default='64g')
    p.add_argument('--threads',type=int,default=16)
    p.add_argument('--timeout',type=float,default=0,help='Per-run timeout in seconds; 0 = unlimited')
    p.add_argument('--scenario',action='append',help='Only run these exact scenario IDs (repeatable)')
    p.add_argument('--method',action='append',help='Only run these exact method names (repeatable)')
    p.add_argument('--skip-failed-groups',action='store_true',help='Allow the updated Java class to retain unrecoverable subtrees unchanged')
    p.add_argument('--score-only',action='store_true',help='Score existing output files under --out/<scenario>/<method>/repaired.nt')
    args=p.parse_args()
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
    if not args.jar and not args.score_only:
        p.error('--jar is required unless --score-only')
    if args.dry_run and args.score_only:
        p.error('--dry-run and --score-only are mutually exclusive')
    if args.threads<1 or args.timeout<0:
        p.error('invalid threads or timeout')
    root=Path(args.benchmark).resolve(); out=Path(args.out).resolve()
    out.mkdir(parents=True,exist_ok=True)
    index=load(root/'index.json'); epsilon=index['epsilon']
    scenarios=[s for s in index['scenarios'] if not args.scenario or s['id'] in args.scenario]
    if not scenarios:
        p.error('no scenarios selected')
    run_rows=[]; topology_rows=[]; fidelity_rows=[]
    for scenario in scenarios:
        for method,guide,refs in plans(scenario,args.mode,args.guidance):
            if args.method and method not in args.method:
                continue
            if args.dry_run:
                import shlex
                cmd,_=command_for(args,root,scenario,out/scenario['id']/method/'repaired.nt',guide,epsilon)
                print(shlex.join(cmd))
                continue
            folder=out/scenario['id']/method
            folder.mkdir(parents=True,exist_ok=True)
            repaired=folder/'repaired.nt'
            status=dict(scenario=scenario['id'],source=scenario['source'],kind=scenario['kind'],seed=scenario['seed'],method=method,guide=guide or '',status='pending')
            scope=args.root_scope if args.root_scope!='auto' else ('country' if scenario['source']=='gadm' else 'state')
            status.update(root_scope=scope,guidance_kind=('none' if not guide else ('self_dirty' if guide==scenario['source']=='gadm' else ('oracle' if guide==scenario['source'] else 'independent'))))
            try:
                if guide:
                    source_counties={e:r for e,r in cached(str(root/scenario['clean'])).items() if r['level']=='county'}
                    guide_counties={e:r for e,r in cached(str(root/'sources'/f'{guide}.nt')).items() if r['level']=='county'}
                    # Report expected identity coverage; actual Java matches are logged by Java.
                    count=len(match_rows(source_counties,guide_counties))
                    status.update(guide_identity_matched_counties=count,guide_identity_match_rate=count/len(source_counties))
                if not args.score_only:
                    if repaired.exists():
                        repaired.unlink()
                    (folder/'max_rss_kb.txt').unlink(missing_ok=True)
                    cmd,_=command_for(args,root,scenario,repaired,guide,epsilon)
                    if Path('/usr/bin/time').exists():
                        cmd=['/usr/bin/time','-f','%M','-o',str(folder/'max_rss_kb.txt')]+cmd
                    dump(folder/'command.json',cmd)
                    logging.info('RUN %s %s',scenario['id'],method)
                    start=time.monotonic()
                    try:
                        with (folder/'java.log').open('w') as log:
                            # No shell: preserve IRIs, paths and classpath exactly.
                            proc=subprocess.Popen(cmd,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
                            try:
                                proc.wait(timeout=args.timeout or None)
                            except subprocess.TimeoutExpired:
                                os.killpg(proc.pid,signal.SIGKILL)
                                proc.wait()
                                raise
                        status['return_code']=proc.returncode
                    finally:
                        status['wall_seconds']=time.monotonic()-start
                    rss=folder/'max_rss_kb.txt'
                    if rss.exists():
                        val=rss.read_text().strip().splitlines()[-1] if rss.stat().st_size else ''
                        if val.isdigit():
                            status['max_rss_kb']=int(val)
                    if proc.returncode!=0:
                        raise RuntimeError(f'Java exited {proc.returncode}; see {folder}/java.log')
                if not repaired.is_file() or not repaired.stat().st_size:
                    raise FileNotFoundError(repaired)
                status.update(repair_status(folder/'java.log'))
                t, f=evaluate(root,scenario,repaired,folder,refs,epsilon,guide)
                status['status']='partial' if status['java_repair_status']=='partial' else 'ok'
                topology_rows.append(dict(**status,**t))
                fidelity_rows.extend(dict(**status,**r) for r in f)
            except subprocess.TimeoutExpired as exc:
                status.update(status='timeout',error=str(exc))
                logging.error('%s %s timed out',scenario['id'],method)
            except Exception as exc:
                status.update(status='failed',error=str(exc))
                logging.exception('Failed %s %s',scenario['id'],method)
            run_rows.append(status)
            # Checkpoint every run, including failures. Do not drop failed runs from denominator.
            csv_write(out/'runs.csv',run_rows)
            if topology_rows:
                csv_write(out/'topology_summary.csv',topology_rows)
            if fidelity_rows:
                csv_write(out/'fidelity_summary.csv',fidelity_rows)
    if args.dry_run:
        return
    logging.info('Finished %d complete/legacy, %d partial, %d attempted runs; see %s/runs.csv',sum(r['status']=='ok' for r in run_rows),sum(r['status']=='partial' for r in run_rows),len(run_rows),out)


if __name__=='__main__':
    main()
