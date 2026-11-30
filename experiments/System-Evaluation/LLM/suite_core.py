#!/usr/bin/env python3
"""Shared, dependency-free I/O, prompting, budgets, and scoring for ToposKG QA."""
from __future__ import annotations

import csv
import json
import re
import unicodedata
from pathlib import Path
from urllib.parse import unquote

SETTINGS = {
    "A": ("question", None),
    "B": ("question", "original_evidence"),
    "C": ("question", "corrected_evidence"),
    "D": ("question", "corrected_evidence"),
}

# USD / 1M tokens, Standard processing; verified Nov 27, 2026.
# Re-verify https://developers.openai.com/api/docs/pricing before running.
OPENAI_PRICES = {
    "gpt-6-luna": (0.10, 0.50),
    "gpt-6.1-terra": (1.00, 5.00),
    "gpt-6.2-sol": (2.00, 10.00),
}

SYSTEM = (
    "Answer the geospatial question using the supplied evidence when present. "
    "Do not assume any KG fact is true merely because it is supplied. "
    "If evidence is absent or insufficient, use your best knowledge and do not fabricate citations. "
    "Return ONLY JSON with fields answer (string) and evidence_ids (array of IDs). "
    "Keep the answer short. For yes/no questions use 'yes' or 'no'. For multiple-choice questions return the option letter(s), not the option text. "
    "For questions with multiple answers, use a JSON-encoded array as the answer string. "
    "Cite only supplied evidence IDs actually relevant to the answer. "
    "Do not mention benchmark labels or evaluation metadata."
)

ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "answer": {"type": "string"},
        "evidence_ids": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["answer", "evidence_ids"],
    "additionalProperties": False,
}


def read_jsonl(path):
    rows = []
    with open(path, encoding="utf-8") as fp:
        for line_no, line in enumerate(fp, 1):
            if line.strip():
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError as ex:
                    raise ValueError(f"{path}:{line_no}: invalid JSON: {ex}") from ex
                if not isinstance(obj, dict):
                    raise ValueError(f"{path}:{line_no}: expected an object")
                rows.append(obj)
    return rows


def write_jsonl_append(path, record):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fp:
        fp.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        fp.flush()


def normalize_evidence(value):
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("Evidence must be a list")
    facts = []
    for i, fact in enumerate(value):
        if isinstance(fact, str):
            facts.append({"id": f"fact-{i+1}", "text": fact})
        elif isinstance(fact, dict) and str(fact.get("text", "")).strip():
            facts.append({"id": str(fact.get("id", f"fact-{i+1}")), "text": str(fact["text"])})
        else:
            raise ValueError("Each evidence item must be a nonempty string or {id,text}")
    ids = [x["id"] for x in facts]
    if len(ids) != len(set(ids)):
        raise ValueError("Evidence IDs must be distinct within each condition")
    return facts


def validate_dataset(rows):
    if not rows:
        raise ValueError("Input dataset is empty")
    ids = set()
    warnings = []
    for i, r in enumerate(rows, 1):
        rid = str(r.get("id", "")).strip()
        q = str(r.get("question", "")).strip()
        if not rid or not q:
            raise ValueError(f"Line {i}: requires nonempty id and question")
        if rid in ids:
            raise ValueError(f"Duplicate question id: {rid}")
        ids.add(rid)
        bench = str(r.get("benchmark", "geoquestions1089")).lower()
        if bench not in {"geoquestions1089", "sparagraph", "multiglobeqa"}:
            raise ValueError(f"{rid}: benchmark must be geoquestions1089, sparagraph or multiglobeqa")
        for field in ("original_evidence", "corrected_evidence"):
            normalize_evidence(r.get(field, []))
        if r.get("adjudicated_gold") is not None and not str(r.get("adjudication_source", "")).strip():
            raise ValueError(f"{rid}: adjudicated_gold requires independent adjudication_source")
        if r.get("adjudication_source") and "toposkg" in str(r["adjudication_source"]).lower():
            warnings.append(f"{rid}: check independence of adjudication_source={r['adjudication_source']}")
        if r.get("original_gold") is None or r.get("corrected_gold") is None:
            warnings.append(f"{rid}: some benchmark-label metrics unavailable (missing original/corrected gold)")
        status = str(r.get("correction_status", "")).lower()
        if status in {"changed", "inconsistent", "corrected", "affected"}:
            if r.get("original_evidence") == r.get("corrected_evidence"):
                warnings.append(f"{rid}: changed status but identical original/repaired evidence")
    return warnings


def tasks_for(rows, settings, max_evidence=36, max_chars_per_fact=500):
    for r in rows:
        for setting in settings:
            if setting not in SETTINGS:
                raise ValueError(f"Invalid setting {setting}")
            # SpaRAGraph specifically needs B,C; D is optional ablation.
            if str(r.get("benchmark", "geoquestions1089")).lower() == "sparagraph" and setting == "A":
                continue
            q_field, ev_field = SETTINGS[setting]
            question = str(r.get(q_field) or r["question"]).strip()
            evidence_all = normalize_evidence(r.get(ev_field, [])) if ev_field else []
            evidence = [{"id": x["id"], "text": x["text"][:max_chars_per_fact]}
                        for x in evidence_all[:max_evidence]]
            yield {
                "id": str(r["id"]),
                "benchmark": str(r.get("benchmark", "geoquestions1089")).lower(),
                "setting": setting,
                "question": question,
                "answer_type": str(r.get("answer_type", "text")).lower(),
                "evidence": evidence,
                "evidence_available": bool(evidence),
                "evidence_original_count": len(evidence_all),
                "question_changed": question != str(r["question"]).strip(),
            }


def task_prompt(t):
    context = "\n".join(f"[{e['id']}] {e['text']}" for e in t["evidence"]) or "(none)"
    return (f"Question: {t['question']}\n"
            f"Expected answer type: {t['answer_type']}\n"
            f"Spatial evidence (unverified KG assertions, not gold labels):\n{context}\n"
            "Output JSON only.")


def json_answer(message):
    if isinstance(message, dict):
        obj = message
    else:
        text = str(message).strip()
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            # Some local model servers wrap valid JSON in Markdown.
            m = re.search(r"\{.*\}", text, flags=re.DOTALL)
            if not m:
                return {"answer": "", "evidence_ids": [], "parse_error": text[:300]}
            try:
                obj = json.loads(m.group(0))
            except json.JSONDecodeError:
                return {"answer": "", "evidence_ids": [], "parse_error": text[:300]}
    if not isinstance(obj, dict) or "answer" not in obj:
        return {"answer": "", "evidence_ids": [], "parse_error": "missing answer"}
    ans = obj["answer"]
    if isinstance(ans, (list, dict)):
        ans = json.dumps(ans, ensure_ascii=False)
    return {"answer": str(ans),
            "evidence_ids": [str(x) for x in obj.get("evidence_ids", [])]
            if isinstance(obj.get("evidence_ids", []), list) else []}


def estimate_input_tokens(system, prompt):
    # Deliberately conservative preflight bound; model tokenizers may differ.
    return len((system + prompt).encode("utf-8")) + 512


def estimate_cost(input_tokens, output_tokens, input_rate, output_rate):
    return (input_tokens * input_rate + output_tokens * output_rate) / 1_000_000


def canon_string(s, aliases=None):
    s = unquote(str(s)).strip().strip('<>')
    if s.startswith(("http://", "https://")):
        s = s.rsplit("/", 1)[-1].rsplit("#", 1)[-1]
    s = s.replace("_", " ")
    s = unicodedata.normalize("NFKC", s).casefold()
    s = " ".join(s.split())
    if aliases:
        # Keys and values can be original strings, names, or IRI local names.
        mapping = {canon_string(k): canon_string(v) for k, v in aliases.items()}
        return mapping.get(s, s)
    return s


def as_answer(value, answer_type, aliases=None):
    if value is None:
        return None
    if answer_type in ("boolean", "bool", "ask"):
        if isinstance(value, bool):
            return value
        s = canon_string(value)
        if s in {"yes", "true", "1"}:
            return True
        if s in {"no", "false", "0"}:
            return False
        return None
    if answer_type in ("number", "numeric", "count"):
        try:
            return float(str(value).strip().replace(",", ""))
        except (ValueError, TypeError):
            return None
    if answer_type in ("set", "list", "entities"):
        if isinstance(value, list):
            values = value
        elif isinstance(value, str):
            try:
                values = json.loads(value)
            except json.JSONDecodeError:
                values = [x.strip() for x in value.split("|")]
        else:
            values = [value]
        if not isinstance(values, list):
            values = [values]
        return set(canon_string(x, aliases) for x in values if str(x).strip())
    if isinstance(value, list):
        return tuple(canon_string(x, aliases) for x in value)
    return canon_string(value, aliases)


def correctness(prediction, reference, answer_type, aliases=None):
    if reference is None:
        return None
    p = as_answer(prediction, answer_type, aliases)
    g = as_answer(reference, answer_type, aliases)
    if p is None or g is None:
        return 0.0
    return float(p == g)


def f1_set(prediction, reference, answer_type, aliases=None):
    if reference is None or answer_type not in {"set", "list", "entities"}:
        return None
    p = as_answer(prediction, answer_type, aliases)
    g = as_answer(reference, answer_type, aliases)
    if not isinstance(p, set) or not isinstance(g, set):
        return 0.0
    if not p and not g:
        return 1.0
    if not p or not g:
        return 0.0
    tp = len(p & g)
    precision, recall = tp / len(p), tp / len(g)
    return 2 * precision * recall / (precision + recall) if tp else 0.0


def write_csv(path, rows):
    if not rows:
        return
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = list(dict.fromkeys(k for r in rows for k in r))
    with open(path, "w", encoding="utf-8", newline="") as fp:
        w = csv.DictWriter(fp, fieldnames=fields)
        w.writeheader()
        for row in rows:
            w.writerow({k: json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v
                        for k, v in row.items()})
