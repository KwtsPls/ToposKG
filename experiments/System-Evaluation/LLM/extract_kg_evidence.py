#!/usr/bin/env python3
"""Optional bounded SPARQL extraction of mapped-entity topological evidence.

This extracts only relations between *already linked* question entities; it is
NOT a complete retriever for arbitrary multi-hop or answer-enumeration QA.
It never generates gold labels. Use the same relation budget for both endpoints.
"""
import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path

from suite_core import read_jsonl, validate_dataset, write_jsonl_append

GEO = "http://www.opengis.net/ont/geosparql#"
DEFAULT_PREDICATES = [GEO + x for x in (
    "sfWithin", "sfContains", "sfTouches", "sfOverlaps", "sfIntersects",
    "sfDisjoint", "sfEquals", "sfCovers", "sfCoveredBy", "sfCrosses")]
DEFAULT_PREDICATES += ["http://toposkg.di.uoa.gr/ontology/hasUpperAdminUnit"]


def iri(v):
    s = str(v).strip().strip("<>")
    parsed = urllib.parse.urlparse(s)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or any(c in s for c in '<>"{}\\ \n'):
        raise ValueError(f"Invalid full entity/predicate IRI: {v!r}")
    return f"<{s}>"


def query_pairs(entities, preds, max_rows):
    all_iris = " ".join(iri(x) for x in entities)
    all_pred = ", ".join(iri(x) for x in preds)
    return ("SELECT DISTINCT ?s ?p ?o WHERE { "
            f"VALUES ?s {{ {all_iris} }} VALUES ?o {{ {all_iris} }} "
            "?s ?p ?o . FILTER(?s != ?o) "
            f"FILTER(?p IN ({all_pred})) "
            f"}} LIMIT {max_rows}")


def sparql(endpoint, query, timeout, user, password):
    data = urllib.parse.urlencode({"query": query}).encode("utf-8")
    req = urllib.request.Request(endpoint, data=data, method="POST",
                                 headers={"Accept": "application/sparql-results+json",
                                          "Content-Type": "application/x-www-form-urlencoded"})
    if user:
        import base64
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        req.add_header("Authorization", f"Basic {token}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        result = json.load(resp)
    bindings = result.get("results", {}).get("bindings", [])
    facts = set()
    for b in bindings:
        facts.add((b["s"]["value"], b["p"]["value"], b["o"]["value"]))
    return sorted(facts)


def shorten(uri):
    return urllib.parse.unquote(uri.split("#")[-1].rsplit("/", 1)[-1]).replace("_", " ")


def facts_to_evidence(triples, prefix, max_facts):
    # Contains both human-readable local names and original URIs for audit.
    return [{"id": f"{prefix}-{i+1}",
             "text": f"{shorten(s)} --{shorten(p)}--> {shorten(o)} | <{s}> <{p}> <{o}>"}
            for i, (s, p, o) in enumerate(triples[:max_facts])]


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--original-endpoint", required=True)
    ap.add_argument("--corrected-endpoint", required=True)
    ap.add_argument("--predicates-file", help="Optional JSON array of full predicate IRIs")
    ap.add_argument("--max-rows", type=int, default=80)
    ap.add_argument("--max-evidence", type=int, default=16)
    ap.add_argument("--timeout", type=int, default=75)
    ap.add_argument("--execute", action="store_true")
    args = ap.parse_args()
    if args.max_rows < 1 or args.max_evidence < 1 or args.timeout < 1:
        sys.exit("Invalid SPARQL limits")
    rows = read_jsonl(args.data)
    validate_dataset(rows)
    preds = (json.loads(Path(args.predicates_file).read_text(encoding="utf-8"))
             if args.predicates_file else DEFAULT_PREDICATES)
    if not preds or not isinstance(preds, list):
        sys.exit("Predicate list must be a nonempty JSON array")
    for pred in preds:
        iri(pred)
    if args.original_endpoint.rstrip("/") == args.corrected_endpoint.rstrip("/"):
        sys.exit("Original and corrected endpoints must be different")
    for field in ("original-endpoint", "corrected-endpoint"):
        endpoint = getattr(args, field.replace("-", "_"))
        if urllib.parse.urlparse(endpoint).scheme not in {"http", "https"}:
            sys.exit("Endpoints must use http/https")
    print(f"Questions={len(rows)}; relations={len(preds)}; max-rows/query={args.max_rows}")
    missing = sum(not x.get("original_entities") or not x.get("corrected_entities") for x in rows)
    print(f"Questions with missing mapped entity IDs (at least one KG): {missing}")
    if not args.execute:
        print("DRY RUN: no KG requests made. Add --execute to query your endpoints.")
        return
    if Path(args.out).exists():
        sys.exit("--out already exists; refusing to overwrite source or append duplicate IDs")
    kg_user, kg_password = os.getenv("KG_USER", ""), os.getenv("KG_PASSWORD", "")
    for n, r in enumerate(rows, 1):
        out = dict(r)
        for label, endpoint in (("original", args.original_endpoint),
                                ("corrected", args.corrected_endpoint)):
            entities = r.get(f"{label}_entities", [])
            if not entities:
                out[f"{label}_evidence"] = []
                continue
            if not isinstance(entities, list):
                raise ValueError(f"{r['id']}: {label}_entities must be an array of full IRIs")
            for entity in entities:
                iri(entity)
            if len(entities) < 2:
                out[f"{label}_evidence"] = []
                continue
            q = query_pairs(entities, preds, args.max_rows)
            triples = sparql(endpoint, q, args.timeout, kg_user, kg_password)
            out[f"{label}_evidence"] = facts_to_evidence(triples, label, args.max_evidence)
            out[f"{label}_kg_relations_fetched"] = len(triples)
        write_jsonl_append(args.out, out)
        print(f"[{n}/{len(rows)}] {r['id']} "
              f"original={len(out.get('original_evidence', []))} "
              f"corrected={len(out.get('corrected_evidence', []))}", flush=True)
    print(f"Prepared {args.out}. Inspect evidence and entity mappings before paid LLM calls.")


if __name__ == "__main__":
    main()
