#!/usr/bin/env python3
"""Run Llama/gpt-oss through any OpenAI-compatible LOCAL or third-party server.

Does not use OPENAI_API_KEY and rejects api.openai.com endpoints.
No requests unless --execute is set.
"""
import argparse
import hashlib
import json
import re
import os
import math
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

from suite_core import (SYSTEM, estimate_cost, estimate_input_tokens,
                        read_jsonl, task_prompt, tasks_for, validate_dataset,
                        write_jsonl_append)


RETRYABLE_HTTP = {429, 502, 503, 504}
MAX_RETRY_DELAY = 300.0


def retry_arguments(ap):
    ap.add_argument("--max-retries", type=int, default=8,
                    help="Additional attempts per transient HTTP failure; 0 disables retries")
    ap.add_argument("--retry-delay", type=float, default=15.0,
                    help="Initial exponential backoff in seconds")
    ap.add_argument("--request-delay", type=float, default=2.0,
                    help="Minimum pause between consecutive questions in seconds")


def validate_retry_arguments(args):
    if args.max_retries < 0 or any(not math.isfinite(v) or v < 0
                                   for v in (args.retry_delay, args.request_delay)):
        sys.exit("Retry count and delays must be finite and nonnegative")


def status_code(exc):
    code = getattr(exc, "status_code", None)
    if code is None:
        code = getattr(getattr(exc, "response", None), "status_code", None)
    return code


def retryable(exc):
    # Explicit credit/quota exhaustion is not a temporary rate limit.
    body = getattr(exc, "body", None)
    message = (str(body) + " " + str(exc)).lower()
    permanent = ("insufficient_quota", "insufficient credits", "insufficient_credits",
                 "billing_hard_limit", "credit balance", "spending limit",
                 "quota_exceeded", "payment required")
    return status_code(exc) in RETRYABLE_HTTP and not any(x in message for x in permanent)


def server_retry_after(exc):
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    value = headers.get("Retry-After") or headers.get("retry-after")
    if value is not None:
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            try:
                from email.utils import parsedate_to_datetime
                seconds = parsedate_to_datetime(value).timestamp() - time.time()
            except (TypeError, ValueError, OverflowError, OSError):
                return 0.0
        if math.isfinite(seconds):
            return max(0.0, seconds)
    return 0.0


def call_with_retries(call, args, label, state):
    # SDK retries stay disabled, so only this loop controls retries.
    state["attempts"] = 0
    state["retry_exhausted"] = False
    for attempt in range(args.max_retries + 1):
        state["attempts"] += 1
        try:
            return call()
        except Exception as exc:
            if not retryable(exc):
                raise
            if attempt >= args.max_retries:
                state["retry_exhausted"] = True
                raise
            # Bound the exponential delay, but never shorten a server's Retry-After.
            delay = min(MAX_RETRY_DELAY, args.retry_delay * 2.0 ** min(attempt, 60))
            delay = max(delay, server_retry_after(exc))
            print(f"{label} HTTP {status_code(exc)}; retry {attempt + 1}/{args.max_retries} in {delay:.1f}s", file=sys.stderr, flush=True)
            time.sleep(delay)


TERMINAL = {"ok", "unverifiable", "parse_error"}


def parse_response(result):
    """Validate the answer schema, including empty or incomplete completions."""
    raw = ""
    finish_reason = None
    choices = getattr(result, "choices", None) or []
    try:
        if not choices:
            raise ValueError("response has no choices")
        choice = choices[0]
        finish_reason = getattr(choice, "finish_reason", None)
        raw = getattr(getattr(choice, "message", None), "content", None) or ""
        if finish_reason not in (None, "stop"):
            raise ValueError(f"completion finish_reason: {finish_reason}")
        if not isinstance(raw, str):
            raise ValueError("response content is not text")
        text = raw.strip()
        # Some open models wrap otherwise valid JSON in a Markdown fence.
        fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, flags=re.I | re.S)
        if fenced:
            text = fenced.group(1)
        obj = json.loads(text)
        if (not isinstance(obj, dict) or set(obj) != {"answer", "evidence_ids"}
                or not isinstance(obj["answer"], str) or not obj["answer"].strip()
                or not isinstance(obj["evidence_ids"], list)
                or not all(isinstance(x, str) for x in obj["evidence_ids"])):
            raise ValueError("invalid schema or blank answer")
        return obj, raw, finish_reason
    except (ValueError, TypeError) as exc:
        return {"answer": "", "evidence_ids": [], "parse_error": str(exc)}, raw, finish_reason


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data", required=True)
    ap.add_argument("--out", default="results_open_model.jsonl")
    ap.add_argument("--base-url", default="http://localhost:8000/v1",
                    help="vLLM local address or your third-party host's OpenAI-compatible /v1 endpoint")
    ap.add_argument("--model", default="meta-llama/Llama-3.3-70B-Instruct")
    ap.add_argument("--settings", default="A,B,C")
    ap.add_argument("--limit", type=int, default=5, help="Total new requests, 0 for all")
    ap.add_argument("--max-evidence", type=int, default=36)
    ap.add_argument("--max-output-tokens", type=int, default=1024)
    ap.add_argument("--allow-no-intervention", action="store_true", help="Allow explicitly intentional no-op KG comparison")
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--retry-unverifiable", action="store_true", help="Retry invalid/empty responses; default is to skip them on resume")
    ap.add_argument("--max-usd", type=float, help="Optional local dollar cap; omit for no spending limit")
    ap.add_argument("--price-input", type=float, help="Provider price per 1M input tokens (USD)")
    ap.add_argument("--price-output", type=float, help="Provider price per 1M output tokens (USD)")
    ap.add_argument("--provider-slug", help="Pin one OpenRouter provider; disable fallback routing")
    retry_arguments(ap)
    args = ap.parse_args()
    validate_retry_arguments(args)

    uri = urlparse(args.base_url)
    if uri.scheme not in {"http", "https"} or not uri.hostname:
        sys.exit("Invalid --base-url")
    router = uri.hostname == "openrouter.ai"
    if router and args.base_url.rstrip("/") != "https://openrouter.ai/api/v1":
        sys.exit("Use https://openrouter.ai/api/v1 for OpenRouter")
    if args.provider_slug and not router:
        sys.exit("--provider-slug is only supported for OpenRouter")
    if uri.hostname == "api.openai.com" or uri.hostname.endswith(".openai.com"):
        sys.exit("Refusing an OpenAI API endpoint for open-model inference")
    if args.limit < 0 or args.max_output_tokens < 64 or args.max_evidence < 0:
        sys.exit("Invalid limits")
    if args.max_usd is not None and (not math.isfinite(args.max_usd) or args.max_usd <= 0):
        sys.exit("--max-usd must be positive and finite when supplied")
    rates_valid = all(v is not None and math.isfinite(v) and v >= 0
                      for v in (args.price_input, args.price_output))
    if (args.price_input is not None or args.price_output is not None) and not rates_valid:
        sys.exit("Supply both nonnegative finite pricing rates")
    settings = [s.strip().upper() for s in args.settings.split(",") if s.strip()]
    if not settings or any(s not in {"A", "B", "C", "D"} for s in settings):
        sys.exit("--settings must contain A,B,C,D")
    rows = read_jsonl(args.data)
    for warning in validate_dataset(rows)[:15]:
        print("DATA WARNING:", warning, file=sys.stderr)
    digest = hashlib.sha256(Path(args.data).read_bytes()).hexdigest()
    tasks = list(tasks_for(rows, settings, max_evidence=args.max_evidence))
    if any(len(q.get(field, [])) > args.max_evidence for q in rows for field in ("original_evidence", "corrected_evidence")):
        sys.exit("Evidence exceeds --max-evidence; increase the runner budget rather than silently dropping facts")
    if "B" in settings and any(x in settings for x in ("C", "D")):
        changed = sum([x["text"][:500] for x in q.get("original_evidence", [])] != [x["text"][:500] for x in q.get("corrected_evidence", [])] for q in rows)
        print(f"KG intervention coverage: {changed}/{len(rows)} questions have different evidence")
        if not changed and args.execute and not args.allow_no_intervention:
            sys.exit("ABORT: B and C have identical evidence; no intervention. Inspect preparation coverage.")
    completed = set()
    prior_cost = 0.0
    skipped_unverifiable = set()
    if Path(args.out).exists():
        for r in read_jsonl(args.out):
            if r.get("provider") != "open_model":
                sys.exit("Choose a separate --out for open-model results")
            if r.get("input_sha256") != digest:
                sys.exit("Existing result file uses a different dataset")
            if r.get("base_url") and r["base_url"] != args.base_url:
                sys.exit("Existing result file uses a different endpoint")
            if r.get("status") in TERMINAL and r.get("requested_provider") != args.provider_slug:
                sys.exit("Existing result file uses different provider routing")
            if r.get("status") in TERMINAL and (r.get("max_output_tokens") != args.max_output_tokens or r.get("max_evidence") != args.max_evidence):
                sys.exit("Existing results use different decoding/evidence settings")
            prior_cost += float(r.get("estimated_usd", 0) or 0)
            key = (r.get("model"), r.get("setting"), str(r.get("id")))
            if r.get("status") == "ok":
                completed.add(key)
            elif r.get("status") in {"unverifiable", "parse_error"}:
                skipped_unverifiable.add(key)
    if not args.retry_unverifiable:
        completed.update(skipped_unverifiable)
        if skipped_unverifiable:
            print(f"Resume: skipping {len(skipped_unverifiable)} previously unverifiable trials")
    plan = [t for t in tasks if (args.model, t["setting"], t["id"]) not in completed]
    if args.limit:
        plan = plan[:args.limit]
    digest = hashlib.sha256(Path(args.data).read_bytes()).hexdigest()
    print(f"Questions={len(rows)}; pending={len(plan)}; model={args.model}; endpoint={args.base_url}")
    print(f"Input SHA-256: {digest}")
    if router and not args.provider_slug:
        print("WARNING: choose and pin one OpenRouter provider before paid execution")
    if rates_valid:
        estimate = sum(estimate_cost(estimate_input_tokens(SYSTEM,task_prompt(t)),args.max_output_tokens,args.price_input,args.price_output) for t in plan)
        print(f"Estimated conservative cost for pending requests: ${estimate:.6f} (excludes fees)")
    if not args.execute:
        print("DRY RUN: no inference requests made. Add --execute after verifying your endpoint/provider costs.")
        return
    if not plan:
        print("No pending work")
        return
    kg_tasks = [t for t in plan if t["setting"] in {"B", "C", "D"}]
    if kg_tasks and not any(t["evidence_available"] for t in kg_tasks):
        sys.exit("ABORT: all KG arms lack evidence; inspect prepared input")
    if not any(q.get("adjudication_source") and q.get("adjudicated_gold") is not None for q in rows):
        print("NOTICE: independent factual accuracy unavailable; benchmark and reference-grounded metrics only")
    local = uri.hostname in {"localhost", "127.0.0.1", "::1"}
    if not local and uri.scheme != "https":
        sys.exit("Remote inference must use https")
    if not local:
        if not rates_valid:
            sys.exit("Paid remote inference requires --price-input RATE --price-output RATE for cost reporting")
        upper = sum(estimate_cost(estimate_input_tokens(SYSTEM, task_prompt(t)),
                                  args.max_output_tokens, args.price_input, args.price_output)
                    for t in plan)
        if args.max_usd is not None and prior_cost + upper > args.max_usd + 1e-9:
            sys.exit(f"Remote estimated upper cost ${prior_cost+upper:.4f} exceeds --max-usd ${args.max_usd:.4f}")
        print(f"Remote endpoint estimated conservative cost<=${upper:.5f}; verify provider prices manually")
    try:
        from openai import OpenAI
    except ImportError as exc:
        sys.exit("Install dependency: pip install openai")
    # Local vLLM accepts any key; hosted providers typically require OPEN_MODEL_API_KEY.
    if router and not args.provider_slug:
        sys.exit("OpenRouter paid execution requires --provider-slug to pin routing")
    token = os.environ.get("OPENROUTER_API_KEY" if router else "OPEN_MODEL_API_KEY")
    if not local and not token:
        sys.exit("Missing remote provider API key")
    token = token or "local-not-secret"
    client = OpenAI(base_url=args.base_url, api_key=token, timeout=180.0, max_retries=0,
                    default_headers={"Accept-Encoding": "gzip, deflate"})
    print("INFERENCE AUTHORIZED: provider may bill independently of OpenAI credits")

    if args.max_usd is None:
        print("NOTICE: no local spending cap; provider charges still apply")
    total_cost = prior_cost
    unverifiable_count = 0
    api_failure_count = 0
    for i, t in enumerate(plan, 1):
        if not local and args.max_usd is not None:
            reserve = estimate_cost(estimate_input_tokens(SYSTEM, task_prompt(t)),
                                    args.max_output_tokens, args.price_input, args.price_output)
            if total_cost + reserve > args.max_usd + 1e-9:
                print("STOP: remaining budget insufficient for next request", file=sys.stderr)
                break
        if i > 1 and args.request_delay:
            time.sleep(args.request_delay)
        started = time.monotonic()
        retry_state = {}
        try:
            result = call_with_retries(lambda: client.chat.completions.create(
                model=args.model,
                messages=[{"role": "system", "content": SYSTEM},
                          {"role": "user", "content": task_prompt(t)}],
                temperature=0,
                max_tokens=args.max_output_tokens,
                **({"extra_body":{"provider":{"only":[args.provider_slug],"allow_fallbacks":False,"data_collection":"deny"}}} if router else {}),
            ), args, f"[{i}/{len(plan)}] {t['setting']} {t['id']}", retry_state)
            answer, raw_output, finish_reason = parse_response(result)
            usage = getattr(result, "usage", None)
            estimated_usd = (estimate_cost(getattr(usage, "prompt_tokens", 0) or 0,
                                           getattr(usage, "completion_tokens", 0) or 0,
                                           args.price_input, args.price_output)
                             if not local else 0.0)
            total_cost += estimated_usd
            record = {
                "estimated_usd": round(estimated_usd, 9),
                "provider": "open_model", "model": args.model,
                "id": t["id"], "benchmark": t["benchmark"], "setting": t["setting"],
                "question": t["question"], "answer": answer["answer"],
                "evidence_ids": answer["evidence_ids"],
                "allowed_evidence_ids": [e["id"] for e in t["evidence"]],
                "evidence_available": t["evidence_available"],
                "evidence_count": len(t["evidence"]),
                "status": "ok" if "parse_error" not in answer else "unverifiable",
                "parse_error": answer.get("parse_error", ""),
                "input_tokens": getattr(usage, "prompt_tokens", 0) if usage else 0,
                "output_tokens": getattr(usage, "completion_tokens", 0) if usage else 0,
                "duration_seconds": round(time.monotonic() - started, 2),
                "input_sha256": digest, "base_url": args.base_url, "max_output_tokens": args.max_output_tokens, "max_evidence": args.max_evidence,
                "requested_provider": args.provider_slug,
                "actual_provider": getattr(result,"provider",None),
                "actual_model": getattr(result,"model",None),
                "provider_reported_cost": getattr(usage,"cost",None) if usage else None,
            }
        except Exception as exc:
            record = {"provider": "open_model", "model": args.model,
                      "id": t["id"], "setting": t["setting"],
                      "status": "error", "error": f"{type(exc).__name__}: {exc}", "input_sha256": digest, "base_url": args.base_url}
            record.update(http_status=status_code(exc), api_attempts=retry_state.get("attempts", 0),
                          retry_exhausted=retry_state.get("retry_exhausted", False))
            write_jsonl_append(args.out, record)
            api_failure_count += 1
            print(f"[{i}/{len(plan)}] ERROR: {exc}", file=sys.stderr, flush=True)
            if record["retry_exhausted"]:
                print("Retry limit exhausted; recording API failure and continuing", file=sys.stderr, flush=True)
                continue
            print("Stopping on non-retryable error; inspect before resuming", file=sys.stderr)
            break
        record["api_attempts"] = retry_state.get("attempts", 0)
        if record["status"] == "unverifiable":
            record["raw_output"] = raw_output
            record["finish_reason"] = finish_reason
        write_jsonl_append(args.out, record)
        print(f"[{i}/{len(plan)}] {args.model} {t['setting']} {t['id']} "
              f"{record['status']} in={record['input_tokens']} out={record['output_tokens']} "
              f"cumulative<=${total_cost:.5f}", flush=True)
        if record["status"] == "unverifiable":
            unverifiable_count += 1
            print(f"WARNING: {t['id']} ({t['setting']}): {record['parse_error']}; continuing", file=sys.stderr)
    print(f"New unverifiable responses: {unverifiable_count}")
    print(f"New API failures: {api_failure_count}")
    print(f"Recorded estimated cost for this output file: ${total_cost:.5f}")


if __name__ == "__main__":
    main()
