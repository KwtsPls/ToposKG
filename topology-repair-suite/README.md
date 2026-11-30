# ToposKG topology repair benchmark

This benchmark evaluates hierarchical topological repair of administrative geometries, separating **topological consistency** from **geographic fidelity**. It supports controlled missing-geometry and overlap experiments, as well as naturally occurring inconsistencies.

## 1. Data and prerequisites

Download the GAUL, GADM and us-atlas USA county knowledge graphs (N-Triples) from the [Harvard Dataverse repository](https://dataverse.harvard.edu/previewurl.xhtml?token=bd996232-2bd2-4e37-86e9-6fd4ee5851da).

Requirements:

- Python 3.10+ and the libraries in `requirements.txt` (Shapely/GEOS, RDFLib, NumPy and pyproj/PROJ).
- A Java 17+ environment and the ToposKG executable JAR.
- Linux with GNU `/usr/bin/time` for peak RSS measurements; sufficient disk space for generated N-Triples files. The reported experiments used 16 Java threads and a 64 GiB maximum Java heap; adjust to your hardware.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp config.example.json config.json
```

Edit `config.json` to point to the downloaded files and verify the configured RDF classes and predicates. Relative file paths are resolved from the working directory. To inspect an input's classes and predicates:

```bash
python3 generate_benchmark.py --inspect /path/to/GAUL_USA.nt
```

Keep `infer_state_from_atlas` disabled for GAUL and GADM so that their hierarchies are determined independently. If a parent cannot be resolved from source metadata, supply a dataset-specific `state_csv` with columns `entity,state` (state name or two-digit FIPS code), rather than using another KG to infer it. The example config assumes that EPSG:4326 literals in these files contain longitude followed by latitude; verify this assumption for your inputs.

## 2. Create the benchmark

To reproduce the seed-42 scenario design used in the reported experiments:

```bash
python3 -u generate_benchmark.py \
    --config config.json \
    --out benchmark \
    --seeds 42 \
    --overlap-rate 0.10 \
    --overlap-strength 0.05 \
    --epsilon 1e-9 \
    --fix-invalid-geometries \
    --skip-unrecoverable-geometries \
    --allow-dirty-controls \
    --workers 16
```

`--allow-dirty-controls` permits residual pre-existing inter-county overlaps in the normalized GAUL/us-atlas inputs.

The generator supports parallel GEOS processing and cached WKT serialization. `--no-wkt-cache` reduces memory usage at the cost of speed. RDF ingestion still uses RDFLib. The generator can also upgrade an older normalized benchmark in place without repeating geometry computation:

```bash
python3 -u generate_benchmark.py --upgrade-existing benchmark
```

Back up existing files before using the upgrade option.

## 3. Benchmark construction

### Data normalization and hierarchy

Each source is processed separately. County identifiers, names, state membership and available identity metadata (FIPS codes and Wikipedia links) are extracted. State membership is resolved using source-specific metadata, e.g. FIPS codes for us-atlas and administrative parent information for GAUL/GADM. State-qualified county keys are also constructed. The generator accepts county equivalents, including independent cities and territories present in the selected input; the retained scope may differ across sources.

Individual geometries must be valid, non-empty polygons or multipolygons. With the preprocessing options above, invalid geometries are repaired using Shapely `make_valid` (linework, then structure if available), then `buffer(0)` as a fallback. Unrecoverable geometries are excluded and logged rather than replaced with invented boundaries. Inter-county overlaps are audited, not repaired during this preprocessing.

A common hierarchy (USA → states/state equivalents → counties) is materialized using the benchmark namespace `urn:topology-benchmark:`. Each state geometry is the union of its retained original counties, and the national geometry is the union of the states, computed **before** introducing synthetic corruption. These synthetic parents provide fixed coverage constraints; they do not independently establish the completeness of official state boundaries. Excluded counties may remove territory from the evaluated partition.

The normalized RDF retains county IRIs, identity metadata and geometries, but uses the following classes and parent predicate:

| Element | IRI |
|---|---|
| Country | `urn:topology-benchmark:Country` |
| State | `urn:topology-benchmark:State` |
| County | `urn:topology-benchmark:County` |
| Child-to-parent relation | `urn:topology-benchmark:parent` |

All normalized geometries use CRS84 (longitude/latitude). State and country identity-mapping CSVs are generated for every KG, along with cross-KG identity mapping audits. **Counties are not used as mapped roots:** the Java algorithm copies the mapped root geometry from the truth KG, so mapping counties directly would bypass the experiment.

### Scenarios

| Scenario | GAUL | us-atlas | GADM |
|---|---|---|---|
| Uncorrupted normalized control | Yes | Yes | No |
| 10%, 25%, 50%, 60% missing geometries | Yes | Yes | No |
| Synthetic positive-area overlaps | Yes | Yes | No |
| Natural positive-area overlaps | No | No | Yes |

**Missing geometries (gaps).** For each seed, counties are shuffled deterministically and nested subsets of size 10%, 25%, 50% and 60% are chosen globally, rounded to the nearest integer. Selected county geometry literals are replaced with a CRS84 `POINT EMPTY` sentinel. Identities, parent links and geometry nodes remain present. No centroid or original polygon coordinates are provided through the placeholder. The original normalized county geometries are retained separately for scoring.

**Synthetic overlaps.** Approximately 10% of counties are selected for corruption, with a reproducible seed. For each successful selection, a same-state neighbour sharing a positive-length boundary is chosen. A buffer/intersection search adds part of the neighbour's territory to the selected polygon without removing it from the donor. The target patch area is 5% of the selected polygon's area, capped at 25% of the donor's area, measured in the coordinate plane. The original and corrupted geometries remain distinguishable in the scenario manifest. The number of affected counties may exceed the number selected because donors are affected too. The generator also records the original overlap audit; pre-existing overlaps are not synthetic corruptions.

**Natural overlaps.** GADM is evaluated after individual validity normalization without injecting artificial overlaps. This isolates repair of existing administrative intersections, including cross-state violations.

One seed produces 13 scenario files: two controls, eight missing-geometry scenarios, two synthetic-overlap scenarios and one natural-overlap scenario. Evaluating all methods yields 40 repair executions. Additional seeds replicate the ten synthetic-corruption scenarios, not the controls or GADM.

### Repair methods and use of references

- **Baseline:** mapped parents are fixed to their source reference geometries. Descendants are clipped to their parent, overlaps are allocated using deterministic area priority, and remaining gaps are assigned using shared boundary length or proximity. A single missing child can receive the remaining territory; multiple missing children receive provisional, approximately equal-area longitude bands without location anchors. This enforces partition constraints but cannot identify true missing boundaries from hierarchy alone.
- **Guided:** reference polygons are automatically linked using unique, non-conflicting IRIs, FIPS codes, Wikipedia URLs or normalized state-qualified identities. Contested and uncovered territory is allocated greedily using reference intersections, preserving exclusive input territory within the parent where possible. Unresolved regions and unmatched entities fall back to baseline heuristics.
- **Oracle:** same-source normalized polygons serve as guidance for GAUL/us-atlas. This is an upper-information control, not an independent accuracy experiment. GADM self-guidance uses its inconsistent original normalized geometries and is not an oracle.

| Target KG | External guidance | Evaluation reference |
|---|---|---|
| GAUL | us-atlas | Original normalized GAUL |
| us-atlas | GAUL | Original normalized us-atlas |
| GADM baseline / self-guided | None / GADM | GAUL and us-atlas separately |
| GADM guided by GAUL | GAUL | us-atlas |
| GADM guided by us-atlas | us-atlas | GAUL |

For synthetic experiments, the evaluation source is the original target KG. GADM has no known pristine original; cross-source agreement is a proxy, not verified geographic truth. Distinct source KGs are used for independent guidance; this does not establish that their underlying data provenance is statistically independent.

## 4. Evaluate the benchmark

```bash
python3 -u evaluate_benchmark.py \
    --benchmark benchmark \
    --out evaluation \
    --jar /path/to/toposkg.jar \
    --threads 16 \
    --heap 64g \
    --mode both \
    --guidance both \
    --root-scope auto \
    --skip-failed-groups

python3 summarize_results.py --evaluation evaluation
```

The evaluator executes the Java dispatcher and independently scores the outputs with Shapely. `--root-scope auto` fixes state anchors for GAUL/us-atlas and the national anchor for GADM, allowing correction of GADM's state-level overlaps. A state-anchored run cannot generally repair cross-state inconsistencies. The evaluator audits national and county-level consistency in either case. The Java numerical tolerance and the evaluator tolerance are taken from `benchmark/index.json` (1e-9 square degrees in the command above).

`--skip-failed-groups` enables robust group-level failure handling. JTS predicate exceptions are retried with robust overlays; when geometric repair still fails, the affected subtree is retained rather than dropped. Partial runs are explicitly reported and remaining violations are scored.

Useful options: `--mode baseline|informed|both`, `--guidance self|independent|both`, `--scenario gaul_missing_10_42`, `--method informed_us_atlas`, `--dry-run`, and `--timeout SECONDS` (0 means no timeout). `--score-only` scores existing repaired files without rerunning Java, but does not restore original runtime measurements. **Subset reruns overwrite the global summary CSVs**; use separate output directories and retain per-scenario CSVs/logs.

For example, the baseline command generated for GAUL with 10% missing geometries is:

```bash
java -Xmx64g -jar /path/to/toposkg.jar repair_topology \
    benchmark/sources/gaul.nt \
    benchmark/scenarios/gaul_missing_10_42/input.nt \
    benchmark/gaul2gaul_mappings.csv repaired.nt \
    urn:topology-benchmark:State urn:topology-benchmark:State \
    urn:topology-benchmark:parent 16 1e-9
```

For guided repair use `repair_topology_guidance` and insert `benchmark/sources/us_atlas.nt` (independent) or `benchmark/sources/gaul.nt` (oracle) before `16 1e-9`.

### Metrics and outputs

- Topology: positive-area county overlap pairs (including cross-state pairs), uncovered and overflow area, containment violations, valid/recovered geometries, and consistent parent groups. Ordinary boundary contact is not an overlap violation. Group success is tolerance-based, not exact equality.
- Geographic fidelity: mean per-county IoU (intersection area divided by union area), Dice, relative area error and symmetric difference. Overlays occur in the normalized coordinate plane; reported metric areas are computed after equal-area EPSG:6933 projection. Missing-geometry IoU is restricted to the removed counties.
- Adjacency: precision, recall and F1 over reference `touches` relations among matched counties, including point-only boundary contact. The evaluator uses the entire matched county graph, not just missing counties.
- Efficiency: Java wall-clock runtime and peak RSS from GNU time (Linux KiB), plus Java logs and skipped-group diagnostics.

`benchmark/` contains the normalized source KGs, preprocessing/overlap audits, mapping CSVs, `index.json`, and each scenario's `input.nt`, `scenario.json` and `corruption.csv`. `evaluation/` contains `runs.csv`, `topology_summary.csv`, `fidelity_summary.csv`, `seed_summary.csv`, `paired_comparison.csv` and per-scenario repair outputs, commands, Java logs and detailed metric CSVs. The seed summary computes mean/SD across seeds, not across counties; one seed has no between-seed SD.
