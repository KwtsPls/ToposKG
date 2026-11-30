#!/usr/bin/env python3
"""Test generation and evaluator on tiny rectangles; optional real Java execution."""
import argparse
import subprocess
import sys
import tempfile
from pathlib import Path

from shapely.geometry import box
from rdflib import Graph, URIRef, Literal, RDF
from benchmark_common import *


def fixture(folder, name, natural=False):
    graph=Graph()
    ns='http://example.org/'+name+'/'
    cls=ns+'County'; namep=ns+'name'; fipsp=ns+'hasFipsCode'
    for state, xbase in [('01',-88),('04',-83)]:
        for j in range(5):
            e=URIRef(ns+state+'_'+str(j))
            node=URIRef(str(e)+'/geometry')
            x=xbase+j
            g=box(x,33,x+1+(0.1 if natural and j==1 else 0),34)
            graph.add((e,RDF.type,URIRef(cls)))
            graph.add((e,URIRef(namep),Literal('County '+str(j))))
            graph.add((e,URIRef(fipsp),Literal(state+str(j+1).zfill(3))))
            graph.add((e,URIRef(HAS),node))
            graph.add((node,URIRef(WKT),Literal(f'<{EPSG}> {g.wkt}',datatype=URIRef(GEO+'wktLiteral'))))
    path=folder/(name+'.nt')
    graph.serialize(destination=str(path),format='nt')
    return dict(file=str(path),county_class=cls,name_predicate=namep,fips_predicate=fipsp,assume_epsg4326_lonlat=True)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--jar','--classpath',dest='jar',help='Optional: test actual Java baseline/informed on fixture')
    args=p.parse_args()
    scripts=Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory() as tmp:
        folder=Path(tmp)
        config={name:fixture(folder,name,name=='gadm') for name in ('gaul','us_atlas','gadm')}
        dump(folder/'config.json',config)
        root=folder/'benchmark'
        subprocess.run([sys.executable,str(scripts/'generate_benchmark.py'),'--config',str(folder/'config.json'),'--out',str(root),'--seeds','42'],check=True)
        index=load(root/'index.json')
        assert len(index['scenarios'])==13
        assert index['source_info']['gadm']['original_overlap_pairs']==2
        for s in index['scenarios']:
            if s['kind'].startswith('missing'):
                rows=read_normalized(root/s['input'])
                assert sum(r['geom'] is not None and r['geom'].geom_type=='Point' and r['geom'].is_empty for r in rows.values())==len(s['selected'])
            if s['kind']=='overlap':
                assert len(s['selected'])==1
        uncached=folder/'uncached'
        subprocess.run([sys.executable,str(scripts/'generate_benchmark.py'),'--config',str(folder/'config.json'),'--out',str(uncached),'--seeds','42','--no-wkt-cache'],check=True)
        for scenario in index['scenarios']:
            assert (root/scenario['input']).read_bytes()==(uncached/scenario['input']).read_bytes()
        # Verify per-KG mappings and exact dispatcher argument order.
        from evaluate_benchmark import command_for, plans
        from types import SimpleNamespace
        opts=SimpleNamespace(java='java',jar='fixture.jar',heap='2g',threads=2,root_scope='auto',skip_failed_groups=False)
        sample=next(s for s in index['scenarios'] if s['id']=='gaul_missing_50_42')
        import csv
        with (root/sample['mappings']).open() as f:
            mappings=list(csv.DictReader(f))
        assert len(mappings)==2 and all(r['source_entity']==r['target_entity'] and ':state:' in r['source_entity'] for r in mappings)
        cmd,scope=command_for(opts,root,sample,folder/'out.nt','gaul',index['epsilon'])
        assert scope=='state' and cmd[4]=='repair_topology_guidance' and cmd[5]==str(root/sample['clean'])
        assert cmd[9:12]==[STATE_CLASS,STATE_CLASS,PARENT] and cmd[12]==str(root/sample['clean']) and cmd[13:]==['2','1e-09']
        assert list(plans(sample,'both','both'))==[('baseline',None,['gaul']),('informed_self_gaul','gaul',['gaul']),('informed_us_atlas','us_atlas',['gaul'])]
        # Simulate an old missing-WKT scenario and upgrade it twice.
        path=root/sample['input']
        path.write_text(''.join(line for line in path.read_text().splitlines(keepends=True) if 'POINT EMPTY' not in line))
        for _ in range(2):
            subprocess.run([sys.executable,str(scripts/'generate_benchmark.py'),'--upgrade-existing',str(root)],check=True)
        assert sum(r['geom'] is not None and r['geom'].geom_type=='Point' and r['geom'].is_empty for r in read_normalized(path).values())==5
        # Oracle output tests scoring, not the repair algorithm. It must score IoU=1.
        scenario=next(s for s in index['scenarios'] if s['id']=='gaul_missing_50_42')
        from evaluate_benchmark import evaluate
        top,score=evaluate(root,scenario,root/scenario['clean'],folder/'oracle',['gaul'],index['epsilon'])
        selected=next(r for r in score if r['stratum']=='selected')
        assert selected['n']==5 and selected['recovered']==5
        assert selected['before_mean_iou']==0 and selected['after_mean_iou']==1
        assert top['before_county_missing']==5 and top['after_county_missing']==0
        assert top['after_county_overlap_pairs']==0
        assert top['after_groups_passed']==top['after_groups']
        print('PASS: 13 generated scenarios, GADM natural overlap audit, missing counts, oracle IoU/topology evaluation.')
        # Exercise the CLI and paired summaries using oracle files (NOT Java repairs).
        import shutil
        score_dir=folder/'score_only'
        for method in ('baseline','informed_us_atlas'):
            dest=score_dir/scenario['id']/method/'repaired.nt'
            dest.parent.mkdir(parents=True)
            shutil.copyfile(root/scenario['clean'],dest)
        subprocess.run([sys.executable,str(scripts/'evaluate_benchmark.py'),'--benchmark',str(root),'--out',str(score_dir),'--score-only','--scenario',scenario['id']],check=True)
        subprocess.run([sys.executable,str(scripts/'summarize_results.py'),'--evaluation',str(score_dir)],check=True)
        import csv
        with (score_dir/'paired_comparison.csv').open() as f:
            paired=next(r for r in csv.DictReader(f) if r['stratum']=='selected')
        assert float(paired['informed_minus_baseline_iou'])==0
        print('PASS: score-only orchestration and paired comparison on oracle fixture.')
        if args.jar:
            subprocess.run([sys.executable,str(scripts/'evaluate_benchmark.py'),'--benchmark',str(root),'--out',str(folder/'java'),'--jar',args.jar,'--heap','2g','--threads','2','--scenario',scenario['id']],check=True)
            import csv
            with (folder/'java'/'runs.csv').open() as f:
                assert all(r['status']=='ok' for r in csv.DictReader(f))
            with (folder/'java'/'fidelity_summary.csv').open() as f:
                guided=next(r for r in csv.DictReader(f) if r['method'].startswith('informed') and r['stratum']=='selected')
                assert abs(float(guided['after_mean_iou'])-1)<1e-8
            print('PASS: Java baseline and informed fixture; informed exact guide recovered held-out rectangles.')


if __name__=='__main__':
    main()
