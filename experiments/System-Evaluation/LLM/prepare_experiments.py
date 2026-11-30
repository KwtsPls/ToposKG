#!/usr/bin/env python3
"""Adapt current reconstruction directories to the common LLM runner, offline.
No API calls. Reference observations are not independent adjudications.
"""
import argparse, csv, gzip, hashlib, io, json, logging, re, sys, random
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import unquote
from suite_core import read_jsonl, normalize_evidence, correctness
from prepare_dataset import valid_gold, write_jsonl

csv.field_size_limit(sys.maxsize)
LOG=logging.getLogger('prepare')
GEO='http://www.opengis.net/ont/geosparql#'
TOPOS='http://toposkg.di.uoa.gr/ontology/'
REL={GEO+x for x in ('sfWithin','sfContains','sfTouches','sfOverlaps','sfIntersects','sfDisjoint','sfEquals','sfCovers','sfCoveredBy','sfCrosses')} | {TOPOS+'hasUpperAdminUnit'}
TRIPLE=re.compile(r'^\s*<([^>]+)>\s+<([^>]+)>\s+<([^>]+)>\s*\.\s*(?:#.*)?$')
SYN=re.compile(r'^urn:multiglobeqa:[^:]+:(osmh3kg|worldkg):(.+)$')

def table(path):
    with open(path,encoding='utf-8-sig',newline='') as f: return list(csv.DictReader(f))
def indexed(path):
    out={}
    for r in read_jsonl(path):
        k=str(r['id'])
        if k in out: raise ValueError(f'Duplicate {k} in {path}')
        out[k]=r
    return out

def label(u):
    return unquote(u.rsplit('/',1)[-1].rsplit('#',1)[-1]).replace('_',' ')

def boolean(v):
    if isinstance(v,bool): return v
    s=str(v).strip().lower()
    return True if s in ('true','yes','1') else False if s in ('false','no','0') else None

def facts(texts, prefix):
    return [{'id':f'{prefix}{i+1}','text':t} for i,t in enumerate(dict.fromkeys(texts)) if t]

def fact_text(s,p,o,names=None):
    names=names or {}
    return f'{names.get(s,label(s))} | {label(p)} | {names.get(o,label(o))}'

def read_iri_graph(paths, seeds, canonical=lambda x:x):
    idx=defaultdict(set); count=Counter()
    for path in dict.fromkeys(Path(p).resolve() for p in paths):
        if not path.is_file(): raise FileNotFoundError(path)
        op=gzip.open if str(path).endswith('.gz') else open
        with op(path,'rt',encoding='utf-8-sig') as f:
            for line in f:
                m=TRIPLE.match(line)
                if not m: continue
                s,p,o=m.groups()
                if p not in REL: continue
                a,b=canonical(s),canonical(o)
                if a not in seeds and b not in seeds: continue
                edge=(a,p,b)
                if a in seeds: idx[a].add(edge)
                if b in seeds: idx[b].add(edge)
                count[str(path)]+=1
        LOG.info('Reference/graph scan %s: %d incident facts',path,count[str(path)])
    return idx,dict(count)

def read_names(paths, wanted):
    """Read actual names for numeric ToposKG resources, without loading geometries."""
    names={}; ranks={}
    pattern=re.compile(r'^\s*<([^>]+)>\s+<([^>]+)>\s+("(?:\\.|[^"\\])*")(?:@([\w-]+)|\^\^<[^>]+>)?\s*\.')
    for path in dict.fromkeys(Path(p).resolve() for p in paths):
        op=gzip.open if str(path).endswith('.gz') else open
        with op(path,'rt',encoding='utf-8-sig') as f:
            for line in f:
                if not line.startswith('<'): continue
                end=line.find('>'); subject=line[1:end]
                if subject not in wanted: continue
                m=pattern.match(line)
                if not m: continue
                u,p,raw,lang=m.groups(); local=p.rsplit('/',1)[-1].rsplit('#',1)[-1]
                if local not in ('hasName','hasNameEn','hasFullName','label','name'): continue
                if lang and not lang.lower().startswith('en'): continue
                try: name=json.loads(raw)
                except ValueError: continue
                if not name.strip(): continue
                rank={'hasFullName':0,'hasNameEn':1,'label':2,'hasName':3,'name':4}[local]
                if u not in ranks or (rank,name)<(ranks[u],names[u]): names[u]=name; ranks[u]=rank
    return names

def relevant_nodes(idx):
    return {u for edges in idx.values() for a,p,b in edges for u in (a,b)}

def neighbor(idx, ids, names=None):
    ids=set(ids); edges=set().union(*(idx.get(x,set()) for x in ids)) if ids else set()
    return [fact_text(a,p,b,names) for a,p,b in sorted(edges,key=lambda e:(not(e[0] in ids and e[2] in ids),e))]

def base(qid,bench,question,kind,old,new,oe,ce,reference=None,refsource='',**meta):
    return dict(id=qid,benchmark=bench,question=question,answer_type=kind,original_gold=old,corrected_gold=new,
                reference_gold=reference,reference_source=refsource if reference is not None else '',
                adjudicated_gold=None,adjudication_source='',original_evidence=oe,corrected_evidence=ce,
                correction_status='unverifiable' if reference is None else ('unchanged' if correctness(old,reference,kind)==1 else 'changed'),**meta)

def parse_gq(raw,kind):
    if isinstance(raw,dict):
        if 'boolean' in raw: return 'boolean',boolean(raw['boolean'])
        if 'results' in raw:
            vs=raw.get('head',{}).get('vars',[])
            if len(vs)!=1: raise ValueError('multi-column SELECT unsupported')
            v=vs[0]; vals=[x[v]['value'] for x in raw['results']['bindings'] if v in x]
            return 'set',vals
    if kind=='ASK' and boolean(raw) is not None: return 'boolean',boolean(raw)
    if not isinstance(raw,str): raise ValueError('unsupported original gold representation')
    rows=list(csv.reader(io.StringIO(raw),delimiter='\t'))
    if not rows or len(rows[0])!=1 or any(len(x)!=1 for x in rows): raise ValueError('multi-column or malformed TSV')
    if kind=='ASK':
        if len(rows)!=2: raise ValueError('malformed ASK TSV')
        return 'boolean',boolean(rows[1][0])
    vals=[]
    for x in rows[1:]:
        v=x[0].strip()
        if not v: raise ValueError('unbound result')
        if v.startswith('<') and v.endswith('>'): v=v[1:-1]
        vals.append(v)
    return 'set',vals

def query_seeds(query):
    # Entity constants only; no result bindings. Require resource namespace.
    if not query: return set()
    prefixes=dict(re.findall(r'(?i)\bPREFIX\s+([\w-]*):\s*<([^>]+)>',query))
    clean=re.sub(r'(?i)\bPREFIX\s+[\w-]*:\s*<[^>]+>',' ',query)
    # Remove literal strings so they cannot be interpreted as entity names.
    clean=re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'',' ',clean)
    out=set(re.findall(r'<([^>\s]+)>',clean))
    clean=re.sub(r'<[^>]+>',' ',clean)
    for pref,local in re.findall(r'(?<![\w:/])([\w-]*):([\w%~.\-\u0080-\uffff]+)',clean):
        if pref in prefixes: out.add(prefixes[pref]+local.rstrip('.'))
    return {x for x in out if '/resource/' in x and not x.endswith('/resource/')}

def gq(args):
    d=args.reconstruction_dir; pairs=read_jsonl(d/'answer_pairs.jsonl')
    # Optional explicit per-question verified seeds for nonstandard queries.
    seedmap=indexed(args.entity_seeds) if args.entity_seeds else {}
    seedpairs={}
    for p in pairs:
        qid=str(p['id']); seed=seedmap.get(qid,{})
        seedpairs[qid]=(set(seed.get('original_entities',query_seeds(p.get('original_query')))),set(seed.get('corrected_entities',query_seeds(p.get('rewritten_query')))))
    if bool(args.original_nt)!=bool(args.repaired_nt): raise ValueError('Supply both --original-nt and --repaired-nt')
    if args.original_nt and set(map(Path.resolve,args.original_nt))==set(map(Path.resolve,args.repaired_nt)): raise ValueError('Use distinct original/repaired snapshots')
    oi,oc=read_iri_graph(args.original_nt, set().union(*(x[0] for x in seedpairs.values()))) if args.original_nt else ({},{})
    ni,nc=read_iri_graph(args.repaired_nt, set().union(*(x[1] for x in seedpairs.values()))) if args.repaired_nt else ({},{})
    old_names=read_names(args.original_nt,relevant_nodes(oi)) if args.original_nt else {}
    new_names=read_names(args.repaired_nt,relevant_nodes(ni)) if args.repaired_nt else {}
    supplied=indexed(args.paired_evidence) if args.paired_evidence else {}
    for p in pairs:
        qid=str(p['id']); a,b=seedpairs[qid]; query=p.get('original_query','') or ''
        kind='ASK' if re.search(r'(?i)\bASK\b',query) else 'SELECT'
        reason=''
        try:
            t,old=parse_gq(p['original_gold_raw'],kind); t2,new=parse_gq(p['corrected_gold_raw'],kind)
            if t!=t2: raise ValueError('answer type mismatch')
        except (ValueError,KeyError,TypeError) as e: t,old,new='native',None,None; reason=str(e)
        # Scalar numeric count: only explicit COUNT query and singleton numeric result.
        if t=='set' and re.search(r'(?i)\bCOUNT\s*\(',query) and len(old)==len(new)==1:
            try: old,new=int(old[0]),int(new[0]); t='number'
            except ValueError: pass
        ev=supplied.get(qid,{})
        oe=normalize_evidence(ev.get('original_evidence',facts(neighbor(oi,a,old_names),'o')))
        ce=normalize_evidence(ev.get('corrected_evidence',facts(neighbor(ni,b,new_names),'r')))
        yield base(qid,'geoquestions1089',p['question'],t,old,new,oe,ce,new,'reconstructed SPARQL result (not independent)',loader_note=reason,oracle_entity_linking=True,original_entities=sorted(a),corrected_entities=sorted(b))
    LOG.info('GeoQuestions graph scan counts: %s / %s',oc,nc)

def spa(args):
    d=args.reconstruction_dir; checks=defaultdict(list)
    for c in table(d/'option_checks.csv'): checks[c['id']].append(c)
    for p in read_jsonl(d/'answer_pairs.jsonl'):
        qid=str(p['id']); old,new=p['original_gold'],p['corrected_gold']; kind=p['answer_type']
        ev=[]
        for col,prefix in [('original_pair_triples','o'),('repaired_pair_triples','r')]:
            texts=[]
            for c in checks[qid]:
                for triple in json.loads(c.get(col) or '[]'):
                    if len(triple)==3: texts.append(fact_text(*triple))
            ev.append(facts(sorted(set(texts)),prefix))
        # Only completely supported answer sets are reference labels, not every partial repair.
        ref=new if p.get('fully_reference_supported') is True else None
        yield base(qid,'sparagraph',p['question'],kind,old,new,*ev,ref,'complete reference-supported option checks',oracle_entity_linking=True,audit_status=p.get('audit_status'),partial_option_reference=p.get('reference_option_gold',{}))

def source_key(s,eid): return f'{s}:{eid}'

def norm(x): return re.sub(r'[^a-z0-9]', '', str(x).lower())
def uri(x): return str(x or '').strip().removeprefix('<').removesuffix('>')
RELATIONS=tuple(p[len(GEO):] for p in sorted(REL) if p.startswith(GEO))
INVERSE={'sfWithin':'sfContains','sfContains':'sfWithin','sfCovers':'sfCoveredBy','sfCoveredBy':'sfCovers'}

def direct_claim(row):
    """Only unambiguous direct two-entity Boolean templates; no compound/premise logic."""
    if row.get('ground_truth_type','').lower()!='boolean': return None
    t=row.get('base_template','').strip().lower()
    t=re.sub(r'\{\{\s*entity_([ab])\s*\}\}',r'@\1',t)
    t=re.sub(r'\s+',' ',t).rstrip(' ?.')
    if t == 'does the administrative boundary of @a fully contain the area of @b': return ('a','sfContains','b')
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


def audit_claim_value(rows, direct, role_ids, role_uris, cols):
    """Only exact relation/operand matches with explicit observed Boolean.
    Does not use a question verdict as a replacement answer.
    """
    if not direct or not all(cols.values()): return None
    ar,rel,br=direct
    a={role_ids.get(ar),role_uris.get(ar)}-{None,''}; b={role_ids.get(br),role_uris.get(br)}-{None,''}
    aliases={norm(r):r for r in (*RELATIONS,'admin_part_of')}
    aliases.update({'within':'sfWithin','inside':'sfWithin','contains':'sfContains','intersects':'sfIntersects','intersection':'sfIntersects','touches':'sfTouches','adjacency':'sfTouches','adjacent':'sfTouches','adjacentto':'sfTouches','overlaps':'sfOverlaps','overlap':'sfOverlaps','disjoint':'sfDisjoint','equals':'sfEquals','crosses':'sfCrosses','covers':'sfCovers','coveredby':'sfCoveredBy','administrativecontainment':'admin_part_of','hasupperadminunit':'admin_part_of'})
    values=set()
    for row in rows:
        if row.get('verdict','').strip().lower() not in ('','consistent','inconsistent'): continue
        x=uri(row[cols['subject']]); y=uri(row[cols['object']]); rr=uri(row[cols['relation']]); rr=aliases.get(norm(re.split(r'[/#]',rr)[-1])); val=boolean(row[cols['value']])
        if val is None or rr is None: continue
        if x in a and y in b and rr==rel: values.add(val)
        elif x in b and y in a and INVERSE.get(rr,rr)==rel and rr!='admin_part_of': values.add(val)
    return next(iter(values)) if len(values)==1 else None



def multi(args):
    d=args.reconstruction_dir; questions=indexed(d/'questions.jsonl'); repairs=indexed(d/'repairs.jsonl'); evidence=indexed(d/'evidence.jsonl'); pairs=indexed(d/'answer_pairs.jsonl')
    native_questions={r['question_id']:r for r in reversed(table(d/'original_questions.csv'))}
    seeds=set(); names={}
    for q in questions.values():
        for eid in q.get('entity_ids',[]): seeds.add(source_key(q['kg_source'],eid))
    if args.entities:
        for r in table(args.entities): names[source_key(r['source_kg'],r['entity_id'])]=f"{r['name']} [{r['entity_id']}]"
    def canonical(u):
        m=SYN.fullmatch(u)
        if m:
            key=source_key(m[1],unquote(m[2]))
            if key in seeds: return key
        return u
    paths=list(args.reference_nt or [])
    if args.joint_dir:
        # entity_country_mappings.nt may be inferred, never automatically trust it.
        paths += [args.joint_dir/x for x in ('mappings.nt','mappings1.nt') if (args.joint_dir/x).is_file()]
    if args.by_country: paths+=sorted(args.by_country.glob('*/mappings.nt'))
    if not paths and not args.include_audit_observations: raise ValueError('MultiGlobeQA requires reference mappings (--joint-dir, --by-country, or --reference-nt) or explicitly exploratory --include-audit-observations')
    idx,counts=read_iri_graph(paths,seeds,canonical) if paths else ({},{})
    if getattr(args,'countries',None): names.update(read_names([args.countries],relevant_nodes(idx)-seeds))
    observations=defaultdict(set); claims=defaultdict(list)
    # Audit observations used for scoring, not prompts by default.
    if args.evaluation_dir:
        for r in table(args.evaluation_dir/'claim_evaluation.csv'):
            claims[r['question_id']].append(r)
            if not args.include_audit_observations: continue
            a=source_key(r['kg_source'],r['entity_a_id']); b=source_key(r['kg_source'],r['entity_b_id'])
            val=boolean(r['observed_value']); rel=r['relation'].strip(); method=r.get('evidence_method','').lower()
            # Explicit evidence-backed observations only; not country assignments or gold-derived claims.
            if a not in seeds or b not in seeds or val is None or not rel or not r.get('evidence','').strip(): continue
            if not r.get('topos_predicates','').strip() and not re.search(r'topos|materializ|reference',method): continue
            if re.search(r'guess|infer.*country|assignment|gold|premise',method): continue
            observations[a,b,rel].add(val)
    audit_idx=defaultdict(set)
    for (a,b,r),v in observations.items():
        if len(v)==1:
            fact=f'{names.get(a,a)} | {r} | {names.get(b,b)} | {str(next(iter(v))).lower()}'
            audit_idx[a].add((b,fact)); audit_idx[b].add((a,fact))
    LOG.info('Multi reference scan: %s; audit-derived observation triples=%d',counts,sum(len(v)==1 for v in observations.values()))
    for qid,q in questions.items():
        r=repairs[qid]; p=pairs[qid]; e=evidence[qid]; old=q['original_gold']; new=r['corrected_gold']; kind=q['answer_type']
        # Version 4 did not normalize native set_enumeration; accept only JSON string arrays.
        if kind=='native' and q.get('native_answer_type')=='set_enumeration':
            try:
                x=json.loads(q['native_gold']); y=json.loads(p['corrected_gold_raw'])
                if valid_gold(x,'set') and valid_gold(y,'set'): kind,old,new='set',x,y
            except (ValueError,TypeError): pass
        oe=normalize_evidence(e['original_evidence']); ids={source_key(q['kg_source'],x) for x in q.get('entity_ids',[])}
        extra=neighbor(idx,ids,names)
        if args.include_audit_observations:
            extra+=sorted({f for a in ids for b,f in audit_idx.get(a,()) if b in ids})
        # No reordering/dropping original facts. Additional facts have a separate budget.
        extra=[t for t in dict.fromkeys(extra) if t not in {x['text'] for x in oe}][:args.max_extra]
        ce=oe+facts(extra,'topos-extra-')
        # Only v4's explicit whole-answer supported observations count as reference labels;
        # no flipping all audit mismatches or treating unsupported answers as facts.
        ref=None
        native=native_questions.get(qid,{})
        role_ids={x:native.get('entity_'+x+'_id','') for x in 'abcd'}
        if kind=='boolean' and q['is_true_premise'] is True:
            ref=audit_claim_value(claims.get(qid,[]),direct_claim(native),role_ids,{}, {'subject':'entity_a_id','object':'entity_b_id','relation':'relation','value':'observed_value'})
        if ref is None and r.get('repair_reason') in ('direct_boolean_reference','reference_agrees_with_original','explicit_verified_claim_value','explicit_verified_audit_replacement') and valid_gold(new,kind): ref=new
        yield base(qid,'multiglobeqa',q['question'],kind,old,new,oe,ce,ref,'explicit complete reference observation from previous audit',kg_source=q['kg_source'],sfid=q['sfid'],is_true_premise=q['is_true_premise'],is_multimodal=q['is_multimodal'],oracle_entity_linking=True,audit_derived_augmentation=args.include_audit_observations,reference_extra_facts=len(extra),verified_inconsistency=p.get('verified_inconsistency',False))

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--benchmark',choices=['geoquestions1089','sparagraph','multiglobeqa'],required=True)
    ap.add_argument('--reconstruction-dir',type=Path,required=True); ap.add_argument('--out-dir',type=Path,required=True)
    for key in ('original-nt','repaired-nt','reference-nt'): ap.add_argument('--'+key,type=Path,action='append',default=[])
    for key in ('entity-seeds','paired-evidence','entities','joint-dir','by-country','evaluation-dir','adjudications','countries'): ap.add_argument('--'+key,type=Path)
    ap.add_argument('--include-audit-observations',action='store_true',help='Exploratory, question-conditioned prior audit evidence; not independent retrieval')
    ap.add_argument('--max-base',type=int,default=24); ap.add_argument('--max-extra',type=int,default=12)
    ap.add_argument('--sample',type=int,default=0,help='Seeded sample of ready questions, not requests'); ap.add_argument('--seed',type=int,default=2026)
    args=ap.parse_args(); logging.basicConfig(level=logging.INFO,format='%(levelname)s | %(message)s')
    if min(args.max_base,args.max_extra)<1 or args.sample<0: ap.error('Invalid limits')
    if args.include_audit_observations and not args.evaluation_dir: ap.error('--include-audit-observations requires --evaluation-dir')
    if args.out_dir.resolve()==args.reconstruction_dir.resolve(): ap.error('Use a separate output directory')
    adj=indexed(args.adjudications) if args.adjudications else {}; ready=[]; audit=[]
    for r in {'geoquestions1089':gq,'sparagraph':spa,'multiglobeqa':multi}[args.benchmark](args):
        kind=r['answer_type']; reasons=[]; qid=r['id']; a=adj.get(qid,{})
        if valid_gold(a.get('adjudicated_gold'),kind) and str(a.get('adjudication_source','')).strip():
            r['adjudicated_gold']=a['adjudicated_gold']; r['adjudication_source']=a['adjudication_source']
        if not valid_gold(r['original_gold'],kind) or not valid_gold(r['corrected_gold'],kind) or kind not in ('boolean','number','text','entity','set'): reasons.append('unsupported_or_missing_gold')
        if args.benchmark=='multiglobeqa':
            if r['is_true_premise'] is not True: reasons.append('false_or_unknown_premise')
            if r['is_multimodal'] is not False: reasons.append('multimodal_or_unknown')
        oe=r['original_evidence'][:args.max_base]; ce=r['corrected_evidence'][:args.max_base] if args.benchmark!='multiglobeqa' else oe+[x for x in r['corrected_evidence'] if x['id'].startswith('topos-extra-')][:args.max_extra]
        r['original_evidence']=oe; r['corrected_evidence']=ce
        different=[x['text'] for x in oe]!=[x['text'] for x in ce]
        audit.append(dict(id=qid,eligible=not reasons,reasons=reasons,original_facts=len(oe),corrected_facts=len(ce),evidence_changed=different,reference_label=r['reference_gold'] is not None,independent_label=r['adjudicated_gold'] is not None,loader_note=r.get('loader_note','')))
        if not reasons: ready.append(r)
    args.out_dir.mkdir(parents=True,exist_ok=True)
    if len({r['id'] for r in ready})!=len(ready): raise ValueError('duplicate ready IDs')
    if args.sample and len(ready)>args.sample:
        indices=set(random.Random(args.seed).sample(range(len(ready)),args.sample)); ready=[r for i,r in enumerate(ready) if i in indices]
    write_jsonl(args.out_dir/'ready.jsonl',ready); write_jsonl(args.out_dir/'audit.jsonl',audit)
    selected={r['id'] for r in ready}; ar=[r for r in audit if r['id'] in selected]
    summary=dict(benchmark=args.benchmark,input_questions=len(audit),eligible_before_sampling=sum(r['eligible'] for r in audit),ready=len(ready),excluded_reasons=dict(Counter(x for r in audit for x in r['reasons'])),paired_nonempty_evidence=sum(bool(r['original_facts'] and r['corrected_facts']) for r in ar),changed_evidence=sum(r['evidence_changed'] for r in ar),reference_labels=sum(r['reference_label'] for r in ar),independent_labels=sum(r['independent_label'] for r in ar),max_base=args.max_base,max_extra=args.max_extra,oracle_entity_linking=True,audit_derived_augmentation=args.include_audit_observations,ready_sha256=hashlib.sha256((args.out_dir/'ready.jsonl').read_bytes()).hexdigest())
    (args.out_dir/'coverage.json').write_text(json.dumps(summary,indent=2)+'\n'); print(json.dumps(summary,indent=2))
    if not ready: raise SystemExit('No eligible rows; see audit.jsonl')
    if not summary['changed_evidence']: LOG.warning('No changed evidence; do not interpret B vs C as intervention')
if __name__=='__main__': main()
