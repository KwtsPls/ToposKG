#!/usr/bin/env python3
"""Score paired ToposKG GeoQA experiments against original, repaired, and adjudicated gold.

Factual correctness NEVER falls back to ToposKG-derived corrected labels.
Citation validity is reported separately from semantic evidence entailment.
"""
import argparse
import hashlib
import json
import random
import statistics
from collections import defaultdict
from pathlib import Path

from suite_core import (correctness, f1_set, read_jsonl, validate_dataset,
                        write_csv)


def group_of(q):
    declared = str(q.get("correction_status", "")).strip().lower()
    if declared in {"changed", "inconsistent", "corrected", "affected"}:
        return "changed"
    if declared in {"unchanged", "consistent", "unaffected"}:
        return "unchanged"
    if declared in {"unverifiable", "unverified", "unmatched"}:
        return "unverifiable"
    if q.get("original_gold") is not None and q.get("corrected_gold") is not None:
        kind = str(q.get("answer_type", "text")).lower()
        aliases = q.get("answer_aliases", {})
        eq = correctness(q["original_gold"], q["corrected_gold"], kind, aliases)
        return "unchanged" if eq == 1.0 else "changed"
    return "unclassified"


def ci_bootstrap(deltas, seed=2026, replications=4000):
    if not deltas:
        return (None, None)
    if len(deltas) == 1:
        return (None, None)
    rng = random.Random(seed)
    n = len(deltas)
    vals = sorted(sum(deltas[rng.randrange(n)] for _ in range(n)) / n
                  for _ in range(replications))
    return vals[int(0.025 * (replications - 1))], vals[int(0.975 * (replications - 1))]


def mean_or_none(seq):
    vals = [float(x) for x in seq if x is not None]
    return round(statistics.mean(vals), 5) if vals else None


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data", required=True)
    ap.add_argument("--results", required=True, nargs="+", help="One or more runner output JSONL files")
    ap.add_argument("--out-dir", default="scored")
    args = ap.parse_args()

    questions = read_jsonl(args.data)
    validate_dataset(questions)
    by_id = {str(q["id"]): q for q in questions}
    digest = hashlib.sha256(Path(args.data).read_bytes()).hexdigest()
    all_results = []
    for path in args.results:
        for r in read_jsonl(path):
            if r.get("input_sha256") and r["input_sha256"] != digest:
                raise ValueError(f"{path} input hash differs from {args.data}; never compare different inputs")
            all_results.append(r)
    if not all_results:
        raise ValueError("No results")

    # Successful retry replaces earlier error/parse_error; no two successes allowed.
    attempt_rows = {}
    for r in all_results:
        key = (r.get("provider"), r.get("model"), str(r.get("id")), r.get("setting"))
        prev = attempt_rows.get(key)
        if prev is not None and prev.get("status") == "ok" and r.get("status") == "ok":
            raise ValueError(f"Two successful answers for the same trial: {key}")
        if prev is None or prev.get("status") != "ok":
            attempt_rows[key] = r
    scored = []
    for r in attempt_rows.values():
        rid = str(r.get("id"))
        if rid not in by_id:
            raise ValueError(f"Result id {rid!r} does not exist in dataset")
        q = by_id[rid]
        kind = str(q.get("answer_type", "text")).lower()
        aliases = q.get("answer_aliases", {})
        if not isinstance(aliases, dict):
            raise ValueError(f"{rid}: answer_aliases should be a mapping")
        ok = r.get("status") == "ok"
        pred = r.get("answer", "") if ok else ""
        factual_gold = q.get("adjudicated_gold") if q.get("adjudication_source") else None
        reference_gold = q.get("reference_gold") if q.get("reference_source") else None
        ids = [str(x) for x in r.get("evidence_ids", [])]
        allowed = set(str(x) for x in r.get("allowed_evidence_ids", []))
        valid_cites = sum(x in allowed for x in ids)
        status = group_of(q)
        scored.append({
            "provider": r.get("provider", "?"), "model": r.get("model", "?"),
            "benchmark": q.get("benchmark", "geoquestions1089"),
            "id": rid, "setting": r.get("setting"), "group": status,
            "response_status": r.get("status"), "answer_type": kind,
            "answer": pred, "original_gold": q.get("original_gold"),
            "corrected_gold": q.get("corrected_gold"),
            "adjudicated_gold": factual_gold,
            "reference_gold": reference_gold,
            "reference_source": q.get("reference_source", ""),
            "reference_correct": correctness(pred, reference_gold, kind, aliases) if ok else None,
            "adjudication_source": q.get("adjudication_source", ""),
            "original_label_correct": correctness(pred, q.get("original_gold"), kind, aliases) if ok else None,
            "corrected_label_correct": correctness(pred, q.get("corrected_gold"), kind, aliases) if ok else None,
            "factual_correct": correctness(pred, factual_gold, kind, aliases) if ok else None,
            "benchmark_penalty": (float(correctness(pred, factual_gold, kind, aliases) == 1.0
                                      and correctness(pred, q.get("original_gold"), kind, aliases) == 0.0)
                                  if ok and factual_gold is not None and q.get("original_gold") is not None
                                  else None),
            "set_f1_factual": f1_set(pred, factual_gold, kind, aliases) if ok else None,
            "used_evidence": bool(ids), "citation_count": len(ids),
            "citation_valid_count": valid_cites,
            "invalid_evidence_ids": [x for x in ids if x not in allowed],
            "citation_validity": valid_cites / len(ids) if ids else None,
            "evidence_available": bool(r.get("evidence_available")),
            "evidence_count": r.get("evidence_count", 0),
            "estimated_usd": r.get("estimated_usd"),
            "input_tokens": r.get("input_tokens"), "output_tokens": r.get("output_tokens"),
        })

    output = Path(args.out_dir)
    write_csv(output / "per_question.csv", scored)
    groups = defaultdict(list)
    for r in scored:
        k = (r["provider"], r["model"], r["benchmark"], r["setting"], r["group"])
        groups[k].append(r)
        total_key = (r["provider"], r["model"], r["benchmark"], r["setting"], "all")
        groups[total_key].append(r)
    summary = []
    for (provider, model, bench, setting, subset), records in sorted(groups.items()):
        completed = [r for r in records if r["response_status"] == "ok"]
        factual = [r for r in completed if r["factual_correct"] is not None]
        citing = [r for r in completed if r["citation_count"]]
        eligible = sum((str(q.get("benchmark", "geoquestions1089")).lower() == bench
                        and (setting != "A" or bench != "sparagraph")
                        and (subset == "all" or group_of(q) == subset))
                       for q in questions)
        summary.append({
            "n_total_eligible": eligible,
            "provider": provider, "model": model, "benchmark": bench,
            "setting": setting, "group": subset,
            "n_requested": len(records), "n_completed": len(completed),
            "n_factually_adjudicated": len(factual),
            "factual_accuracy": mean_or_none(r["factual_correct"] for r in factual),
            "n_reference_scored": sum(r["reference_correct"] is not None for r in completed),
            "reference_grounded_accuracy": mean_or_none(r["reference_correct"] for r in completed),
            "reference_recovery_rate": mean_or_none(r["reference_correct"] for r in completed if r["group"] == "changed"),
            "original_benchmark_penalty_rate": mean_or_none(r["benchmark_penalty"] for r in factual),
            "original_label_accuracy": mean_or_none(r["original_label_correct"] for r in completed),
            "corrected_label_accuracy": mean_or_none(r["corrected_label_correct"] for r in completed),
            "factual_set_f1": mean_or_none(r["set_f1_factual"] for r in factual),
            "evidence_coverage": mean_or_none(int(r["evidence_available"]) for r in completed),
            "answer_cites_evidence_rate": mean_or_none(int(bool(r["citation_count"]))
                                                       for r in completed if r["evidence_available"]),
            "citation_id_validity": (round(sum(r["citation_valid_count"] for r in citing)
                                          / sum(r["citation_count"] for r in citing), 5)
                                     if citing else None),
            "note": "Valid citation IDs do NOT demonstrate factual entailment.",
        })
    write_csv(output / "summary.csv", summary)

    # Use same question IDs and same independent factual gold for paired contrasts.
    indexed = defaultdict(dict)
    for r in scored:
        if r["response_status"] != "ok":
            continue
        indexed[(r["provider"], r["model"], r["benchmark"], r["group"], r["id"])][r["setting"]] = r
    pair_summaries = []
    comparisons = [("A", "B"), ("B", "C"), ("B", "D"), ("D", "C")]
    keys = {(prov, model, bench) for prov, model, bench, _, _ in indexed}
    for prov, model, bench in sorted(keys):
        for subset in ("all", "changed", "unchanged", "unverifiable", "unclassified"):
            by_question = {}
            for (p, m, b, g, qid), pair in indexed.items():
                if (p, m, b) == (prov, model, bench) and (subset == "all" or g == subset):
                    by_question[qid] = pair
            for before, after in comparisons:
                for metric in ("original_label_correct", "corrected_label_correct", "reference_correct", "factual_correct"):
                    valid = [(d[before][metric], d[after][metric]) for d in by_question.values()
                             if before in d and after in d and d[before][metric] is not None and d[after][metric] is not None]
                    if not valid:
                        continue
                    rescued = sum(a == 0 and b == 1 for a, b in valid)
                    regressed = sum(a == 1 and b == 0 for a, b in valid)
                    delta = [b - a for a, b in valid]
                    ci_lo, ci_hi = ci_bootstrap(delta, replications=1000)
                    pair_summaries.append({
                        "provider": prov, "model": model, "benchmark": bench,
                        "metric": metric, "group": subset, "before": before, "after": after,
                        "n_paired": len(valid), "rescued": rescued, "regressed": regressed,
                        "rescue_rate": round(rescued / len(valid), 5),
                        "regression_rate": round(regressed / len(valid), 5),
                        "net_gain_pp": round(100 * sum(delta) / len(valid), 3),
                        "bootstrap_95ci_low_pp": None if ci_lo is None else round(100 * ci_lo, 3),
                        "bootstrap_95ci_high_pp": None if ci_hi is None else round(100 * ci_hi, 3),
                    })
    write_csv(output / "paired_effects.csv", pair_summaries)
    totals = {"n_questions": len(questions), "n_responses": len(scored),
              "n_independently_adjudicated": sum(bool(q.get("adjudication_source"))
                      and q.get("adjudicated_gold") is not None for q in questions),
              "n_reference_labels": sum(bool(q.get("reference_source")) and q.get("reference_gold") is not None for q in questions),
              "n_changed": sum(group_of(q) == "changed" for q in questions),
              "n_unchanged": sum(group_of(q) == "unchanged" for q in questions),
              "n_unverifiable": sum(group_of(q) == "unverifiable" for q in questions),
              "warnings": ["No corrected benchmark label is automatically considered factual ground truth.",
                           "Evidence citation validity is not semantic evidence consistency.",
                           "Paired effects use a fixed gold per metric on the intersection of successful arms. Reference-grounded scores are not independent factual accuracy."]}
    output.mkdir(parents=True, exist_ok=True)
    (output / "audit.json").write_text(json.dumps(totals, indent=2), encoding="utf-8")
    print(json.dumps(totals, indent=2))
    print(f"Wrote {output / 'per_question.csv'}, summary.csv, paired_effects.csv, audit.json")
    if not totals["n_independently_adjudicated"]:
        print("WARNING: no independent adjudication supplied; factual metrics are unavailable")


if __name__ == "__main__":
    main()
