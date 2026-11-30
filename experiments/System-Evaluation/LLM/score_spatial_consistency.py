#!/usr/bin/env python3
"""Offline, paired B/C spatial consistency evaluation. Standard library only.
See --help and spatial_consistency_README.md for scope and interpretation.
"""
import argparse
import csv
import io
import json
import re
import sys
import unicodedata
import zipfile
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import unquote

csv.field_size_limit(sys.maxsize)


def rows(path):
    with open(path, encoding='utf-8-sig', newline='') as f:
        yield from csv.DictReader(f)


def scored_rows(path):
    if path.is_file() and zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            for n in sorted(z.namelist()):
                if n.endswith('/per_question.csv') or n == 'per_question.csv':
                    with io.TextIOWrapper(z.open(n), encoding='utf-8-sig', newline='') as f:
                        yield from csv.DictReader(f)
    elif path.is_dir():
        for p in sorted(path.rglob('per_question.csv')):
            yield from rows(p)
    else:
        yield from rows(path)


def boolean(x):
    s = str(x).strip().lower()
    if s in ('true', 'yes', '1'): return True
    if s in ('false', 'no', '0'): return False
    return None


def array(x):
    try:
        v = json.loads(x) if isinstance(x, str) else x
        if isinstance(v, list) and all(isinstance(a, str) and a.strip() for a in v):
            return v
    except (ValueError, TypeError):
        pass
    return None


def name(x):
    return ' '.join(unicodedata.normalize('NFKC', unquote(str(x))).casefold().replace('_', ' ').split())


def identifier(x):
    return str(x).strip().strip('<>')


def tokens(x):
    s = identifier(x)
    out = {name(s)}
    if s.startswith(('http://', 'https://')):
        out.add(name(s.rsplit('/', 1)[-1].rsplit('#', 1)[-1]))
    return out


def choice(x):
    s = str(x).strip().lower()
    return s if re.fullmatch('[a-e]', s) else None


def options(path):
    out = defaultdict(dict)
    if not path: return out
    for r in rows(path):
        q, k = r['id'], r['option'].strip().lower()
        if k not in ('answer', 'a', 'b', 'c', 'd', 'e'): continue
        # None-of-the-above is logical, not a separate geographic assertion.
        v = boolean(r['reference_option_gold'])
        rel = r.get('relation', '').strip().lower()
        method = r.get('reference_method', '')
        if rel in ('none', 'direction', '', 'none of the above'): v = None
        entry = (v, boolean(r.get('original_option_gold')), method, rel)
        if k in out[q] and out[q][k] != entry:
            raise ValueError(f'Conflicting option checks: {q}:{k}')
        out[q][k] = entry
    return out


def relation(x):
    s = re.sub(r'[^a-z0-9]', '', re.split(r'[/#]', str(x))[-1].lower())
    aliases = {'within':'sfWithin','inside':'sfWithin','contains':'sfContains',
               'intersects':'sfIntersects','intersection':'sfIntersects','touches':'sfTouches',
               'adjacency':'sfTouches','adjacent':'sfTouches','adjacentto':'sfTouches',
               'overlaps':'sfOverlaps','overlap':'sfOverlaps','disjoint':'sfDisjoint',
               'equals':'sfEquals','crosses':'sfCrosses','covers':'sfCovers','coveredby':'sfCoveredBy',
               'administrativecontainment':'admin_part_of','hasupperadminunit':'admin_part_of',
               'adminpartof':'admin_part_of'}
    for v in list(aliases.values()): aliases[re.sub(r'[^a-z0-9]', '', v.lower())] = v
    return aliases.get(s)

INVERSE = {'sfWithin':'sfContains','sfContains':'sfWithin','sfCovers':'sfCoveredBy','sfCoveredBy':'sfCovers'}
SYMMETRIC = {'sfIntersects','sfTouches','sfOverlaps','sfDisjoint','sfEquals','sfCrosses'}


def direct_claim(row):
    """Only unambiguous direct two-entity Boolean templates; no compound/premise logic."""
    if row.get('ground_truth_type','').lower()!='boolean': return None
    t=row.get('base_template','').strip().lower()
    t=re.sub(r'\{\{\s*entity_([ab])\s*\}\}',r'@\1',t)
    t=re.sub(r'\s+',' ',t).rstrip(' ?.')
    if t == 'does the administrative boundary of @a fully contain the area of @b': return ('a','sfContains','b')
    # Keep the same OGC interpretation as the original topology audit.
    if t == 'does @a touch the boundary of @b': return ('a','sfTouches','b')
    if t.count('@a')!=1 or t.count('@b')!=1 or '{{' in t: return None
    m=re.fullmatch(r'(?:is|are|does|do) (@[ab]) (.+?) (@[ab])',t)
    if m:
        a,phrase,b=m.groups()
    else:
        m=re.fullmatch(r'(?:do|are) (@[ab]) and (@[ab]) (.+)',t)
        if not m: return None
        a,b,phrase=m.groups()
        # Coordinated subjects only for symmetric predicates.
        if phrase not in ('overlap spatially','overlap','intersect','intersect spatially','touch','touch each other','adjacent','adjacent to each other','disjoint','disjoint from each other','equal','spatially equal','share a boundary','share overlapping areas'): return None
    exact={
        'within':'sfWithin','inside':'sfWithin','inside of':'sfWithin','entirely within':'sfWithin','fully within':'sfWithin','completely within':'sfWithin','contained in':'sfWithin','contained within':'sfWithin','fully contained in':'sfWithin','fully contained within':'sfWithin',
        'contain':'sfContains','fully contain':'sfContains','completely contain':'sfContains','intersect':'sfIntersects','intersect with':'sfIntersects','intersecting':'sfIntersects','intersecting with':'sfIntersects',
        'touch':'sfTouches','touching':'sfTouches','adjacent to':'sfTouches','overlap':'sfOverlaps','overlapping':'sfOverlaps','cross':'sfCrosses','crossing':'sfCrosses','disjoint from':'sfDisjoint','equal to':'sfEquals','cover':'sfCovers','covered by':'sfCoveredBy',
        'overlap spatially':'sfOverlaps','intersect spatially':'sfIntersects','touch each other':'sfTouches','adjacent':'sfTouches','adjacent to each other':'sfTouches','disjoint':'sfDisjoint','disjoint from each other':'sfDisjoint','equal':'sfEquals','spatially equal':'sfEquals','share a boundary':'sfTouches','share overlapping areas':'sfOverlaps',
        'administratively a part of':'admin_part_of','administratively part of':'admin_part_of','an administrative subdivision of':'admin_part_of',
    }
    return (a[-1],exact[phrase],b[-1]) if phrase in exact else None


def multi_reference(claim_path, question_path, superlative, diag):
    out = {}
    if not claim_path: return out
    questions = {}
    for r in rows(question_path):
        q = r['question_id']
        if q in questions:
            diag['duplicate_multi_question_rows'] += 1
            continue
        questions[q] = r
    claims = defaultdict(list)
    for r in rows(claim_path): claims[r['question_id']].append(r)
    for q, rr in claims.items():
        row = questions.get(q)
        if not row or boolean(row.get('is_true_premise')) is not True: continue
        target = direct_claim(row)
        kind = 'direct_boolean_claim'
        if not target and superlative and row.get('ground_truth_type','').lower() == 'boolean':
            t = row.get('base_template','').strip().lower()
            if re.fullmatch(r'does the administrative border of \{\{entity_a\}\} fully contain the (?:shortest|longest|least populated|largest|westernmost|southernmost|northernmost|most elongated|most populated|easternmost|most compact|smallest) \{\{entity_b\}\} of \{\{entity_c\}\}\?', t):
                target = ('a','sfContains','b')
                kind = 'conditional_superlative'
        if not target: continue
        a, rel, b = target
        x, y = (identifier(row.get('entity_'+k+'_id','')) for k in (a,b))
        if not x or not y or x == y: continue
        values = set()
        for r in rr:
            if r.get('kg_source') != row.get('kg_source'): continue
            if r.get('verdict','').lower() not in ('consistent','inconsistent'): continue
            u,v = identifier(r['entity_a_id']),identifier(r['entity_b_id'])
            pred = relation(r['relation']); val = boolean(r['observed_value'])
            if val is None or not pred: continue
            if not r.get('evidence','').strip() and not r.get('topos_predicates','').strip(): continue
            method = r.get('evidence_method','').lower()
            if re.search(r'guess|infer.*country|assignment|gold|premise', method): continue
            if (u,v,pred) == (x,y,rel) or (u,v)==(y,x) and (INVERSE.get(pred)==rel or pred==rel and pred in SYMMETRIC):
                values.add(val)
        if len(values)==1: out[q] = (values.pop(),kind)
        elif len(values)>1: diag['conflicting_multi_claims'] += 1; out[q] = (None,'conflicting_claims')
    return out


def alias_table(path):
    out = defaultdict(lambda: defaultdict(set))
    if path:
        for r in rows(path):
            out[(r['benchmark'],r['id'])][name(r['alias'])].add(identifier(r['entity']))
    return out


def set_reference(gold, original, alias):
    # Only reference and original result IDs are eligible for closed-result membership checks.
    # Unmatched model names are UNKNOWN, not automatically false geographic assertions.
    g, o = array(gold), array(original)
    if g is None or o is None: return None
    g, o = set(map(identifier,g)), set(map(identifier,o))
    # Literal-valued SELECT (area, distance, numeric results) is not entity membership.
    if not g|o or not all(x.startswith(('http://','https://','urn:')) for x in g|o): return None
    universe = g | o
    index = defaultdict(set)
    for x in universe:
        for t in tokens(x): index[t].add(x)
    for t, ids in alias.items(): index[t].update(ids)
    return g,o,index


def membership(pred, ref):
    vals = array(pred)
    if vals is None: return None
    g,o,index = ref
    supported,contradicted,unknown = set(),set(),set()
    for raw in vals:
        raw = identifier(raw)
        cand = {raw} if raw in g|o else set(index.get(name(raw),set()))
        if len(cand)!=1:
            unknown.add(name(raw)); continue
        x = next(iter(cand))
        if x in g: supported.add(x)
        elif x in o: contradicted.add(x)
        else: unknown.add(name(raw))
    return supported,contradicted,unknown,g-supported


def option_prediction(row, opts):
    kind = row['answer_type']
    if kind=='boolean':
        p = boolean(row['answer']); v = opts.get('answer',(None,))[0]
        if p is None: return None
        if v is None: return set(),set(),{'answer'},set()
        return ({'answer'} if p==v else set(), {'answer'} if p!=v else set(), set(), set())
    if kind=='set':
        a = array(row['answer'])
        if a is None: return None
        selected = {choice(x) for x in a}
        if None in selected or any(k not in opts for k in selected): return None
        if len(selected)>1 and any(opts[k][3]=='none' for k in selected): return None
    else:
        c = choice(row['answer'])
        if c is None or c not in opts: return None
        selected = {c}
    # A radio answer asserts only the selected option; it does not deny all alternatives.
    # Checkbox omissions are recorded separately, not called false assertions.
    s,c,u = set(),set(),set()
    for k in selected:
        v,_,_,rel = opts.get(k,(None,None,'',''))
        if rel == 'none':
            # A 'none' answer is contradicted if any ordinary option is known true.
            if any(x[0] is True for x in opts.values() if x[3]!='none'): c.add(k)
            elif all(x[0] is not None for x in opts.values() if x[3]!='none') and any(x[3]!='none' for x in opts.values()): s.add(k)
            else: u.add(k)
        elif v is True: s.add(k)
        elif v is False: c.add(k)
        else: u.add(k)
    missed = {k for k,x in opts.items() if x[0] is True and x[3]!='none'}-selected if kind=='set' else set()
    return s,c,u,missed


def bool_prediction(row, v):
    p = boolean(row['answer'])
    if p is None: return None
    return ({'answer'} if p==v else set(), {'answer'} if p!=v else set(), set(), set())


def write(path, data, fields):
    with open(path,'w',encoding='utf-8',newline='') as f:
        w = csv.DictWriter(f,fieldnames=fields); w.writeheader(); w.writerows(data)


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--scored',required=True,type=Path,help='scored.zip, scored directory, or per_question.csv')
    ap.add_argument('--out-dir',required=True,type=Path)
    ap.add_argument('--sparagraph-dir',type=Path,help='patched_v2 directory containing option_checks.csv')
    ap.add_argument('--multiglobeqa-dir',type=Path,help='patched_v4 directory containing original_questions.csv')
    ap.add_argument('--multiglobeqa-evaluation-dir',type=Path,help='evaluation directory containing claim_evaluation.csv')
    ap.add_argument('--conditional-superlatives',action='store_true',help='Score exact A/B containment with explicitly identified selected B; separate conditional results')
    ap.add_argument('--aliases',type=Path,help='Optional verified CSV: benchmark,id,alias,entity (GeoQuestions1089 entity aliases)')
    args=ap.parse_args()
    if bool(args.multiglobeqa_dir)!=bool(args.multiglobeqa_evaluation_dir): ap.error('Supply both MultiGlobeQA directories or neither')
    diag=Counter(); opts=options(args.sparagraph_dir/'option_checks.csv' if args.sparagraph_dir else None)
    multi=multi_reference(args.multiglobeqa_evaluation_dir/'claim_evaluation.csv' if args.multiglobeqa_evaluation_dir else None,args.multiglobeqa_dir/'original_questions.csv' if args.multiglobeqa_dir else None,args.conditional_superlatives,diag)
    aliases=alias_table(args.aliases)
    pairs=defaultdict(dict)
    for r in scored_rows(args.scored):
        if r['setting'] not in ('B','C'): continue
        key=tuple(r[k] for k in ('benchmark','provider','model','id'))
        if r['setting'] in pairs[key]: raise ValueError(f'Duplicate trial {key} {r["setting"]}')
        pairs[key][r['setting']]=r
    detail=[]; claim_details=[]; skipped=Counter(); groups=defaultdict(Counter)
    for (dataset,provider,model,q), p in sorted(pairs.items()):
        if set(p)!= {'B','C'}: skipped[dataset,'missing_pair']+=1; continue
        b,c=p['B'],p['C']
        if any(r['response_status']!='ok' for r in (b,c)): skipped[dataset,'unsuccessful_pair']+=1; continue
        if any(b[k]!=c[k] for k in ('answer_type','original_gold','reference_gold')): raise ValueError(f'Incompatible pair labels: {dataset} {q}')
        kind=b['answer_type']; gold=b['reference_gold']; original=b['original_gold']; source=b.get('reference_source','')
        category=''; propagation=set()
        if dataset=='sparagraph' and q in opts:
            op=opts[q]
            if not any(x[0] is not None for x in op.values()): skipped[dataset,'no_supported_option']+=1; continue
            f=lambda r:option_prediction(r,op)
            category='option_claim'
            propagation={k for k,x in op.items() if x[0] is False and x[1] is True}
            if kind=='boolean' and 'answer' in op and op['answer'][0] is not None and op['answer'][1] is not None and op['answer'][0]!=op['answer'][1]: propagation={'answer'}
        elif dataset=='multiglobeqa' and q in multi and multi[q][0] is None:
            skipped[dataset,'conflicting_claims']+=1; continue
        elif kind=='boolean' and (dataset=='multiglobeqa' and q in multi or source and boolean(gold) is not None):
            v,category=multi.get(q,(boolean(gold),'boolean_reference_answer')) if dataset=='multiglobeqa' else (boolean(gold),'boolean_reference_answer')
            if v is None: skipped[dataset,'no_reference']+=1; continue
            if source and boolean(gold) is not None and boolean(gold)!=v:
                skipped[dataset,'archive_audit_conflict']+=1; continue
            f=lambda r:bool_prediction(r,v)
            if boolean(original) is not None and boolean(original)!=v: propagation={'answer'}
        elif dataset=='geoquestions1089' and kind=='set' and source and gold!='':
            ref=set_reference(gold,original,aliases.get((dataset,q),{}))
            if ref is None: skipped[dataset,'invalid_reference_set']+=1; continue
            f=lambda r:membership(r['answer'],ref)
            category='reference_result_membership'; propagation=ref[1]-ref[0]
        else:
            skipped[dataset,'unsupported_or_no_atomic_reference']+=1; continue
        x,y=f(b),f(c)
        if x is None or y is None: skipped[dataset,'unparseable_answer_pair']+=1; continue
        sb,cb,ub,mb=x; sc,cc,uc,mc=y
        # Counts are per model/question assertion, not unique global geographical facts.
        d=dict(benchmark=dataset,provider=provider,model=model,id=q,unit_type=category,
               paired_questions=1, original_evidence_available_B=int(boolean(b.get('evidence_available')) is True),
               supported_B=len(sb),supported_C=len(sc),contradicted_B=len(cb),contradicted_C=len(cc),
               unknown_B=len(ub),unknown_C=len(uc),omitted_B=len(mb),omitted_C=len(mc),
               contradictions_removed=len(cb-cc),contradictions_added=len(cc-cb),
               original_error_units=len(propagation),propagated_B=len(cb&propagation),propagated_C=len(cc&propagation),
               positive_reference_units=(len(ref[0]) if category=='reference_result_membership' else len({k for k,x in op.items() if x[0] is True and x[3]!='none'}) if category=='option_claim' and kind=='set' else 0),
               recovered_positive_B=(len(ref[0])-len(mb) if category=='reference_result_membership' else len({k for k,x in op.items() if x[0] is True and x[3]!='none'})-len(mb) if category=='option_claim' and kind=='set' else 0),
               recovered_positive_C=(len(ref[0])-len(mc) if category=='reference_result_membership' else len({k for k,x in op.items() if x[0] is True and x[3]!='none'})-len(mc) if category=='option_claim' and kind=='set' else 0))
        detail.append(d)
        # Retain atomic diagnostics for checking a claim or answer member by hand.
        for unit in sorted(sb|cb|ub|mb|sc|cc|uc|mc):
            def status(s,c,u,m):
                return 'supported' if unit in s else 'contradicted' if unit in c else 'unknown' if unit in u else 'omitted' if unit in m else 'not_asserted'
            claim_details.append(dict(benchmark=dataset,provider=provider,model=model,id=q,unit_type=category,unit=unit,original_error=unit in propagation,status_B=status(sb,cb,ub,mb),status_C=status(sc,cc,uc,mc)))
        counts={k:v for k,v in d.items() if isinstance(v,int)}
        for group in ((dataset,provider,model,category),(dataset,'ALL','ALL',category)):
            groups[group].update(counts)
    summary=[]
    for (dataset,provider,model,category), d in sorted(groups.items()):
        r=dict(benchmark=dataset,provider=provider,model=model,unit_type=category,**d)
        r['net_contradictions_removed']=d['contradicted_B']-d['contradicted_C']
        for s in ('B','C'):
            n=d['supported_'+s]+d['contradicted_'+s]
            r['contradiction_rate_'+s]=d['contradicted_'+s]/n if n else ''
            r['claim_precision_'+s]=d['supported_'+s]/n if n else ''
            r['verification_coverage_'+s]=n/(n+d['unknown_'+s]) if n+d['unknown_'+s] else ''
            r['propagation_rate_'+s]=d['propagated_'+s]/d['original_error_units'] if d['original_error_units'] else ''
            r['positive_recall_'+s]=d['recovered_positive_'+s]/d['positive_reference_units'] if d['positive_reference_units'] else ''
        summary.append(r)
    args.out_dir.mkdir(parents=True,exist_ok=True)
    write(args.out_dir/'per_pair.csv',detail,list(detail[0]) if detail else ['benchmark','provider','model','id','unit_type'])
    write(args.out_dir/'claim_details.csv',claim_details,['benchmark','provider','model','id','unit_type','unit','original_error','status_B','status_C'])
    write(args.out_dir/'consistency_summary.csv',summary,list(summary[0]) if summary else ['benchmark','provider','model','unit_type'])
    report={'supplemental_spa_questions':len(opts),'supplemental_multi_questions':len(multi),'paired_trials_scored':len(detail),'skipped':[{'benchmark':a,'reason':b,'count':n} for (a,b),n in sorted(skipped.items())],'diagnostics':dict(diag),'notes':['Reference-relative evaluation, not independent geographic truth.','No fuzzy entity matching; unresolved predictions are unknown.','GeoQuestions1089 membership uses original and reconstructed result sets, not independently verified atomic predicates.','Counts and unsupported compound answers excluded.','Radio unselected alternatives are not negative assertions.','Rates use supported+contradicted assertions; report unknown and omissions alongside rates.']}
    (args.out_dir/'coverage.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
    for r in summary:
        if r['model']=='ALL': print(r['benchmark'],r['unit_type'], 'pairs=',r['paired_questions'],'contradictions',r['contradicted_B'],'->',r['contradicted_C'],'unknown',r['unknown_B'],'->',r['unknown_C'],'omissions',r['omitted_B'],'->',r['omitted_C'])

if __name__=='__main__': main()
