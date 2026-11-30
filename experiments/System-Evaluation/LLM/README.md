# ToposKG: downstream GeoQA experiments

Reproducibility scripts for the LLM experiments on GeoQuestions1089, SpaRAGraph and MultiGlobeQA. The three benchmarks use different interventions; no complete reconstruction of MultiGlobeQA's source KGs is required.

## 1. Data and environment

The benchmark-specific external data are provided in the [Harvard Dataverse repository](https://dataverse.harvard.edu/previewurl.xhtml?token=bd996232-2bd2-4e37-86e9-6fd4ee5851da). This is the author-provided preview link; replace it with a persistent DOI/public dataset link when available. Download and unpack the relevant data locally. The paths in this README are **illustrative local names**, not a verified listing of the Dataverse archive. If an archive already contains a generated reconstruction, preparation or scoring directory, skip the corresponding generation step and use the supplied directory directly. Keep the input snapshots and question IDs fixed for paired comparisons.

Requirements: Python 3.10+ and a POSIX shell (the commands below use Bash). Shapely and RDFLib are needed for the two spatial patch scripts; the OpenAI SDK is used for both hosted API runners. Preparation and scoring do not require API access.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
mkdir -p prepared results scored
```

Set paths (replace these with the actual locations of the downloaded files):

```bash
GQ="$PWD/data/geoquestions1089"
SPA="$PWD/data/sparagraph"
MG="$PWD/data/multiglobeqa"
```

An example input layout is:

```text
data/
  geoquestions1089/
    GeoQuestions1089.json
    GeoQuestions1089_answers.json
    original_yago2geo.nt (download from here: https://yago2geo.di.uoa.gr/)
    repaired_yago2geo.nt
    results/                  # evaluation.csv, actual_<id>.json
  sparagraph/
    CSZ.nt
    toposkg_usa.nt
    toposkg_entity_metadata.nt
    mappings.nt
    topological_questions.csv
    sparagraph_verified_inconsistencies.csv
    audit_results/               # question_results.csv; optional atomic_checks.csv
  multiglobeqa/
    topology_questions.csv
    entities.csv
    question_entities.csv
    countries.nt
    country_status.csv
    osmh3kg/                     # entity_uri_mapping.csv, entity_geometries.nt
    worldkg/                     # same format
    osmh3kg_country/             # osmh3kg_entity_triples.csv, osmh3kg_country_matches.csv
    worldkg_country/             # worldkg_entity_triples.csv, worldkg_country_matches.csv
    joint/                       # mappings.nt, mappings1.nt and supporting NT files
    by_country/                  # <country>/mappings.nt and selection.txt
    evaluation/                  # claim_evaluation.csv, question_evaluation.csv,
                                 # verified_inconsistencies.csv, etc.
```

The scripts start from the saved topology audits, geometries and materializations. They do not regenerate those upstream audits from the raw global data, re-create all source KGs, or rerun GoST/SPARQL. Use the corresponding archived audit outputs. This package does not include large data, credentials, or model predictions.

## 2. Experimental design

| Mode | GeoQuestions1089 | SpaRAGraph | MultiGlobeQA |
|---|---|---|---|
| A | LLM only | Not run | LLM only |
| B | Original KG evidence | Original pair triples | Original geometry-derived relations and native entity facts |
| C | Reconstructed KG evidence | Partially repaired pair triples | B evidence plus ToposKG spatial facts |

Questions are unchanged across modes. Original and corrected labels are retained separately; unavailable reference information is not treated as false. The retrieval layer uses annotated question entities or query constants (oracle entity linking), rather than a full native GeoQA engine. Mode D is a legacy alias for C and is not part of the main experiments.

## 3. Construct the paired benchmark inputs (offline)

### 3.1 GeoQuestions1089

`reconstruct_geoquestions1089.py` uses saved evaluator results to construct paired original/recomputed answers. It does not construct the repaired YAGO2geo KG itself. The saved `evaluation.csv` must contain successful evaluations and the corresponding `actual_<id>.json` files must hold the SPARQL JSON results. Use the original and reconstructed KG snapshots from the associated data release.

```bash
python reconstruct_geoquestions1089.py \
  --questions "$GQ/GeoQuestions1089.json" \
  --answers "$GQ/GeoQuestions1089_answers.json" \
  --results-dir "$GQ/evaluation" \
  --out-dir "$GQ/reconstructed"
```

Use a new/empty output directory. Optionally specify the exact previously evaluated question selection with `--subset FILE`. The main downstream artifact is `answer_pairs.jsonl`.

### 3.2 SpaRAGraph

The original CSZ graph is the baseline. The final patch script preserves original cardinal directions and unresolved facts. It changes adjacency only for reference-supported entity pairs when `--adjacency-only` is supplied. Combined adjacency/direction predicates are decomposed as needed, retaining the original direction. ZIPs are excluded by default. Unresolved options retain original labels, and valid original answers are not replaced with empty answers.

```bash
python patch_sparagraph_v2.py \
  --csz "$SPA/CSZ.nt" \
  --reference-kg "$SPA/toposkg_usa.nt" \
  --entities "$SPA/toposkg_entity_metadata.nt" \
  --mappings "$SPA/mappings.nt" \
  --questions "$SPA/topological_questions.csv" \
  --audit-results "$SPA/audit_results" \
  --verified "$SPA/sparagraph_verified_inconsistencies.csv" \
  --adjacency-only \
  --out-dir "$SPA/patched_v2"
```

The `--entities` argument is repeatable. Supply additional county/state metadata or a verified `--entity-links FILE` (columns `source_entity,topos_entity`) if needed. Append `--links-only` for an identifier-mapping preflight. Unknown relations are preserved; never infer disjointness merely from missing triples. Removing `--adjacency-only` enables additional supported topological corrections and constitutes a different configuration.

Outputs: `CSZ_repaired.nt`, `CSZ_repaired_augmented.nt`, `answer_pairs.jsonl`, `option_checks.csv`, `original_questions.csv`, `repaired_questions.csv`, `summary.json` and linking diagnostics. Supplemental predicates in the augmented graph are not guaranteed to be understood by native SpaRAGraph composition. The LLM adapter uses the recorded pair triples, not a live endpoint. Inspect the number of changed answers, link coverage and `empty_corrected_answers` in the summary.

### 3.3 MultiGlobeQA

The scope is OSMH3KG C/E and WorldKG C. The final script deduplicates selected question IDs (first occurrence), accepts synthetic `urn:multiglobeqa:...` IRIs, and retains native KG triples. It prepares the original facts and candidate reference labels; it is **not** necessary to obtain a nonzero repaired relation overlay because the subsequent experiment augments the original evidence with ToposKG. Neither original Parquet dataset is rewritten.

```bash
python patch_multiglobeqa_v4.py \
  --questions "$MG/topology_questions.csv" \
  --entities "$MG/entities.csv" \
  --question-entities "$MG/question_entities.csv" \
  --osmh3kg-dir "$MG/osmh3kg" \
  --worldkg-dir "$MG/worldkg" \
  --osmh3kg-country-dir "$MG/osmh3kg_country" \
  --worldkg-country-dir "$MG/worldkg_country" \
  --countries "$MG/countries.nt" \
  --country-status "$MG/country_status.csv" \
  --by-country "$MG/by_country" \
  --joint-dir "$MG/joint" \
  --evaluation-dir "$MG/evaluation" \
  --out-dir "$MG/patched_v4" \
  --allow-audit-replacement
```

Append `--schema-only` for a preflight, then remove it to generate all outputs. The two URI mapping CSVs use `source_kg,entity_id,source_subject,synthetic_uri`. The extraction CSVs use `entity_id,subject_uri,predicate,object`. Country inference alone is not geometric proof of administrative containment. Do not enable `--trust-entity-country-mappings` unless the provenance has been independently checked; do not blindly invert gold Boolean labels (`--trust-verified-binary` is not used in the main configuration).

The main artifacts consumed downstream are `questions.jsonl`, `repairs.jsonl`, `answer_pairs.jsonl`, `original_questions.csv` and `evidence.jsonl`. The previously observed run had 8,384 unique selected rows (42 duplicates removed) and complete identifier coverage, but zero relation overrides. That is why the LLM comparison is defined as augmentation, not a repaired full KG comparison.

## 4. Prepare the LLM inputs (offline)

Run the dataset-specific adapter. Each command produces `ready.jsonl`, `audit.jsonl` and `coverage.json`. Review the actual question counts, reference-label counts, original/repaired evidence coverage and `changed_evidence` before enabling paid inference.

```bash
python prepare_experiments.py \
  --benchmark geoquestions1089 \
  --reconstruction-dir "$GQ/reconstructed" \
  --original-nt "$GQ/original_yago2geo.nt" \
  --repaired-nt "$GQ/repaired_yago2geo.nt" \
  --out-dir prepared/geoquestions1089

python prepare_experiments.py \
  --benchmark sparagraph \
  --reconstruction-dir "$SPA/patched_v2" \
  --out-dir prepared/sparagraph

python prepare_experiments.py \
  --benchmark multiglobeqa \
  --reconstruction-dir "$MG/patched_v4" \
  --entities "$MG/entities.csv" \
  --countries "$MG/countries.nt" \
  --joint-dir "$MG/joint" \
  --by-country "$MG/by_country" \
  --evaluation-dir "$MG/evaluation" \
  --out-dir prepared/multiglobeqa
```

**Retrieval details.** GeoQuestions1089 scans incident materialized topology and administrative relations around query resource constants; it does not execute SPARQL or use returned gold rows as context. Repeat `--original-nt`/`--repaired-nt` for shards. `--entity-seeds mapped.jsonl` can provide independently checked mappings (`id`, `original_entities`, `corrected_entities`). Alternatively, supply `--paired-evidence evidence.jsonl` with `id`, `original_evidence`, `corrected_evidence` from an independently checked retriever. The included `extract_kg_evidence.py` is an optional paired SPARQL-endpoint helper; use `--help` and supply already mapped entities. The historic GeoQuestions1089 B condition had zero retrieved evidence: document this rather than claiming a full original-KG baseline. If improving retrieval, prepare a new cohort and rerun comparable modes.

SpaRAGraph uses original/repaired option-pair triples, preserving unsupported options. MultiGlobeQA keeps original v4 evidence and appends materialized ToposKG pair and incident relations; it recognizes synthetic URNs. Raw materializations are read from `joint/mappings.nt`, `joint/mappings1.nt` and per-country mappings (or repeat `--reference-nt FILE`). `--evaluation-dir` supplies reference scoring labels; it does not put gold/verdict fields in model prompts. The exploratory `--include-audit-observations` option uses question-conditioned audit observations as additional evidence and must be reported separately from the main retrieval experiment. Do not silently mix these conditions. MultiGlobeQA excludes multimodal and false/unknown-premise questions from the ready text cohort.

Defaults: `--max-base 24 --max-extra 12`; maximum extra facts apply to MultiGlobeQA C. For a reproducible pilot, add `--sample 10 --seed 2026` and write to a **different** prepared directory. Freeze the resulting ready files and their SHA-256 hashes for all models. Independently adjudicated labels may optionally be provided with `--adjudications FILE` (JSONL fields `id`, `adjudicated_gold`, `adjudication_source`).

## 5. Configure API access

Only hosted inference requires keys. Copy the example and edit the two placeholder values locally:

```bash
cp api_keys.env.example api_keys.env
chmod 600 api_keys.env
nano api_keys.env
source api_keys.env
```

```bash
# api_keys.env (local file, not tracked by Git)
export OPENAI_API_KEY='YOUR_OPENAI_API_KEY'
export OPENROUTER_API_KEY='YOUR_OPENROUTER_API_KEY'
```

OpenAI uses the Responses API; OpenRouter uses the compatible chat completions API. The runners default to dry-run mode; `--execute` explicitly authorizes paid requests. Prices are USD per million tokens, supplied by the user for local accounting. Confirm actual prices, exact model IDs and pinned provider endpoints in the relevant account. The model IDs below are the experiment identifiers; this release does not establish that they remain accessible. `--max-usd` is optional; when omitted, there is no local monetary cap. Normal API charges and account/provider limits still apply.

## 6. Run inference

### 6.1 Original prompts — OpenAI

For each dataset and each of the three OpenAI model identifiers (`gpt-5-mini`, `gpt-6-luna`, `gpt-6.1-terra`), run a separate output file. Example for GPT-5 mini, using the previously supplied accounting rates (verify before paid execution):

```bash
MODEL=gpt-5-mini
INPUT_RATE=0.25
OUTPUT_RATE=2.00
DATASET=geoquestions1089
SETTINGS=A,B,C                       # B,C for sparagraph

python run_openai.py \
  --data "prepared/$DATASET/ready.jsonl" \
  --models "$MODEL" \
  --price-input "$INPUT_RATE" --price-output "$OUTPUT_RATE" \
  --settings "$SETTINGS" \
  --out "results/${DATASET}_${MODEL}.jsonl" \
  --reasoning-effort low --max-output-tokens 1024 \
  --max-retries 8 --retry-delay 15 --request-delay 2 \
  --limit 0
```

Review the dry run, then append `--execute --verify-models`. Change `MODEL`, `INPUT_RATE`, `OUTPUT_RATE`, `DATASET` and `SETTINGS` for the other experiments. `--verify-models` checks access before inference; `--check-access` can perform a metadata-only check. Optionally add `--max-usd N` (positive dollar cap). The SDK's internal retries are disabled in favor of the runner's retry logic; compression avoids the older Brotli incompatibility.

### 6.2 OpenRouter — open-weight models

The following commands use the original model and provider choices. The numeric rates are the historical example accounting rates, not a live price quote. Run as dry runs first; append `--execute` to authorize API calls. Set `DATASET` to each benchmark and `SETTINGS=B,C` for SpaRAGraph, `A,B,C` otherwise.

```bash
DATASET=geoquestions1089
SETTINGS=A,B,C

python run_open_model.py \
  --data "prepared/$DATASET/ready.jsonl" \
  --base-url https://openrouter.ai/api/v1 \
  --model meta-llama/llama-3.3-70b-instruct \
  --provider-slug deepinfra/turbo \
  --price-input 0.10 --price-output 0.32 \
  --settings "$SETTINGS" \
  --out "results/${DATASET}_llama.jsonl" \
  --max-output-tokens 1024 \
  --max-retries 8 --retry-delay 15 --request-delay 2 --limit 0

python run_open_model.py \
  --data "prepared/$DATASET/ready.jsonl" \
  --base-url https://openrouter.ai/api/v1 \
  --model mistralai/ministral-14b-2512 \
  --provider-slug mistral/zdr \
  --price-input 0.20 --price-output 0.20 \
  --settings "$SETTINGS" \
  --out "results/${DATASET}_ministral.jsonl" \
  --max-output-tokens 1024 \
  --max-retries 8 --retry-delay 15 --request-delay 2 --limit 0
```

Provider pinning disables fallback routing, which reduces uncontrolled inference variation. Confirm provider slugs are still supported. Do not change providers mid-run under the same output file.

### 6.3 GeoQuestions1089 — optimized GeoSPARQL-oriented prompts

`run_openai_geoquery.py` is the final specialized runner for a **separate follow-up experiment**. Its `geoquery-v1` prompt instructs the model to internally perform entity resolution, SELECT DISTINCT/ASK-style reasoning, spatial predicate direction, joins, filtering and aggregation; it outputs the same structured answer format, not a SPARQL program. It is not a query-execution engine. This profile was introduced after the original results, so do not claim that earlier results were produced with it.

```bash
MODEL=gpt-5-mini                     # repeat for the other OpenAI model IDs
INPUT_RATE=0.25
OUTPUT_RATE=2.00
mkdir -p results_geoquery

python run_openai_geoquery.py \
  --data prepared/geoquestions1089/ready.jsonl \
  --models "$MODEL" \
  --price-input "$INPUT_RATE" --price-output "$OUTPUT_RATE" \
  --settings A,B,C \
  --out "results_geoquery/geoquestions1089_${MODEL}.jsonl" \
  --prompt-profile geoquery-v1 \
  --reasoning-effort medium --max-output-tokens 8192 \
  --max-retries 8 --retry-delay 15 --request-delay 2 --limit 0 \
  --preview-prompts "results_geoquery/${MODEL}_prompts.jsonl"
```

This produces a prompt preview only. To run inference, remove `--preview-prompts` and its path and append `--execute --verify-models`. Do not reuse the original prompt's result filenames. To isolate the prompt effect from reasoning effort and output budget, run an additional controlled `--prompt-profile legacy` comparison with identical settings in a separate directory. Do not combine old and optimized results for the same model/question/mode in one scoring run. A comparison with previously run open-weight models also differs in prompting and generation parameters; disclose that distinction.

### 6.4 Failure handling and resumption

`--limit 0` processes all pending requests. Invalid, empty or incomplete structured responses are recorded as `unverifiable` and execution continues. Retrying them is opt-in (`--retry-unverifiable`). Temporary rate limits and selected gateway errors use exponential backoff and respect `Retry-After`; exhausted retries are logged as API failures, not false spatial assertions. Authentication, quota or potentially ambiguous connection failures can still stop the run. Rerun the same command against the same ready file and output to resume. Never change input hashes, model/provider, prompt profile or experimental configuration within a result file. Save run configuration, versions and response completion rates; API models can be nondeterministic.

## 7. Evaluate the original LLM experiments (offline)

### 7.1 Score model answers

Run the following loop after all desired inference jobs have completed. It scores each benchmark independently, reading the actual prepared question manifest and the JSONL prediction files. The prefix-based glob matches the result naming convention above; exclude any unrelated runs from `results/`. Do not include prompt previews.

```bash
for DATASET in geoquestions1089 sparagraph multiglobeqa; do
  python score_results.py \
    --data "prepared/$DATASET/ready.jsonl" \
    --results results/"${DATASET}"_*.jsonl \
    --out-dir "scored/$DATASET"
done
```

Outputs: `per_question.csv`, `summary.csv`, `paired_effects.csv`, `audit.json`. These include original and corrected-label exact correctness, reference-grounded correctness, independently adjudicated correctness when supplied, completion and evidence coverage, and paired comparisons. These are the per-question tables consumed by the two spatial scoring scripts below. The successful-answer paired metrics are not failure-inclusive; report completion and intended sample sizes alongside them.

If only the original `scored.zip` is available, the next steps accept the ZIP directly. There is no need to rerun inference.

### 7.2 Score spatial consistency

```bash
python score_spatial_consistency.py \
  --scored scored \
  --sparagraph-dir "$SPA/patched_v2" \
  --multiglobeqa-dir "$MG/patched_v4" \
  --multiglobeqa-evaluation-dir "$MG/evaluation" \
  --conditional-superlatives \
  --out-dir scored_consistency
```

Inputs are the **reconstruction/audit directories**, not `prepared/`: GeoQuestions1089 uses saved reference-answer sets; SpaRAGraph reads `option_checks.csv`; MultiGlobeQA reads `original_questions.csv` and `claim_evaluation.csv`. The conditional flag treats the original selected superlative entity as given for the containment check; those results are separate from unconditional/direct checks. Optional `--aliases FILE` supplies independently verified GeoQuestions1089 aliases (`benchmark,id,alias,entity`). Unknown entities/relations are not counted as contradictions. Outputs: `claim_details.csv`, `per_pair.csv`, `consistency_summary.csv`, `coverage.json`.

### 7.3 Aggregate F1, TCS and STC for the reviewer tables

```bash
python aggregate_topological_results.py \
  --scored scored \
  --scored-consistency scored_consistency \
  --out-dir final_tables
```

Both input flags accept a directory or the corresponding ZIP (`scored.zip`, `scored_consistency.zip`). Outputs include CSV and Markdown versions of:

| Table | Contents |
|---|---|
| `combined_results` | Main F1 (A/B/C), TCS/STC (B/C), changes and coverage |
| `known_inconsistencies` | Archive-derived known-inconsistency subset |
| `conditional_superlatives` | MultiGlobeQA conditional containment results |
| `including_conditional` | Direct and conditional results pooled |
| `by_spatial_unit` | Breakdown by type of check |

`known_inconsistent_ids.csv` and `aggregation_notes.json` document the subset and denominators.

**Metrics.** F1 is the macro average of per-question set F1 (for set answers) or exact match (other types), over the common successful A/B/C question IDs (B/C for SpaRAGraph). Both original- and corrected-label F1 are exported. Topological Consistency Score (TCS) is `100 * supported / (supported + contradicted)` over claims on common verifiable B/C questions. Strict Topological Consistency (STC) is the proportion of those questions with no known contradiction. Unknown claims are excluded from TCS and reported through coverage. Missing positive facts are tracked separately (omissions, not contradictions). With no verified claims, TCS/STC are undefined. Delta scores are percentage-point changes C minus B. Conditional superlatives are excluded from the main spatial metrics, not the main F1. See `aggregation_notes.json` for the exact definitions and restrictions.

ToposKG is the reference authority for these spatial scores, not an independent geographic adjudicator. F1 and spatial scores have different denominators. Do not interpret omission-free or contradiction-free outputs as complete proof of geographic truth. The known-inconsistency subset only includes cases recoverable from the supplied scored archives; it is not the full audit population. For complete reproducibility, report actual successful/failed response counts, common-question coverage, retrieval coverage and question/claim denominators.

### 7.4 Score the GeoQuestions1089 prompt follow-up separately

```bash
python score_results.py \
  --data prepared/geoquestions1089/ready.jsonl \
  --results results_geoquery/geoquestions1089_*.jsonl \
  --out-dir scored_geoquery/geoquestions1089

python score_spatial_consistency.py \
  --scored scored_geoquery --out-dir scored_consistency_geoquery

python aggregate_topological_results.py \
  --scored scored_geoquery \
  --scored-consistency scored_consistency_geoquery \
  --out-dir final_tables_geoquery
```

Use the separate outputs for comparing the optimized profile with the original profile. Do not pass duplicate successful trials from both prompt profiles into the same scoring call.