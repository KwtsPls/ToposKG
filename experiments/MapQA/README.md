# MapQA adjacency audit with Overture building footprints

Final local, database-free pipeline for the MapQA geometric adjacency audit. This directory contains only the two final Overture scripts; the earlier remote DuckDB and ToposKG-only experiments are not included. No raw third-party datasets or experimental outputs are bundled.

## Setup

Python 3.10+ recommended. From this directory:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pip install overturemaps  # only needed for downloading inputs
git clone https://github.com/knowledge-computing/MapQA-dataset.git
```

MapQA inputs (both CSV and JSON are required):

```
MapQA-dataset/llm/california_full/question-answer/adjacent_dataset.csv
MapQA-dataset/llm/california_full/question-answer/adjacent_dataset.json
MapQA-dataset/llm/illinois_test/question-answer/adjacent_dataset.csv
MapQA-dataset/llm/illinois_test/question-answer/adjacent_dataset.json
```

The CSV contains `ID,Question,Answer`; multiple answers are separated by semicolons. The JSON maps question IDs to entity names and metadata (`osm_id`, `latitude`, `longitude`). The full regional entity CSVs are not required. Expected question counts: California 250, Illinois 50.

## 1. Download building footprints

Use the official Overture CLI (https://github.com/OvertureMaps/overturemaps-py). If you already have the original Parquet files, reuse them rather than downloading a newer snapshot.

```bash
overturemaps download --bbox=-124.50,32.50,-114.00,42.10 --type=building -f geoparquet -o california_buildings.parquet
overturemaps download --bbox=-91.60,36.90,-87.00,42.60 --type=building -f geoparquet -o illinois_buildings.parquet
```

These are regional bounding boxes, not administrative boundaries. Confirm that all question coordinates fall inside the corresponding downloaded areas. GeoParquet geometry is expected to be WKB in WGS84 longitude/latitude order (CRS84 or equivalent). The linker does not reproject inputs. Required columns: `id`, `geometry`; optional: `bbox` (xmin/ymin/xmax/ymax), `sources`, `names`. Inspect the `geo` Parquet metadata if uncertain.

**Snapshot caveat:** the CLI commands above may download the current release. For exact replication use the original files and record their actual release, checksums and the MapQA commit. The historical release and commit used in the reported run were not supplied; do not assume the release from a previous remote-query experiment is the release of these local files. Consult `overturemaps download --help` for release selection in your installed CLI. The linker's `--release` flag records metadata only; it does not select a download.

## 2. Link MapQA entities to building footprints

```bash
python3 -u link_overture_local.py MapQA-dataset/ california_buildings.parquet illinois_buildings.parquet overture_results/ --threads 16 --batch-size 100000 2>&1 | tee linking.log
```

Optionally append `--release ACTUAL_RELEASE` before the pipe. The linker deduplicates question entities by region, name, OSM ID and coordinates, builds an STRtree over points, streams Parquet batches using PyArrow, filters by bounding boxes before decoding WKB, and uses Shapely's `covers` predicate. Invalid/nonpolygonal geometries are excluded. Typed OSM identifiers matching recognized source provenance plus containment take precedence; otherwise a unique containing building is selected. Bare numeric OSM IDs are not treated as typed identities. Ambiguous candidates are retained, and no nearest-building fallback is used. Batch logs show scan and decode counts.

Outputs: `entity_links.csv` (entity and chosen footprint/status), `candidates.csv` (all containing footprints), `buildings.geojson`, `buildings.nt` (GeoSPARQL), `statistics.csv`, `manifest.json`.

Previously reported linking counts (reference only, not rerun here):

| Region | Unique building proxy | Ambiguous | No containing building | Total |
|---|---:|---:|---:|---:|
| California | 497 | 1 | 68 | 566 |
| Illinois | 80 | 6 | 24 | 110 |
| Total | 577 | 7 | 92 | 676 |

## 3. Evaluate the original gold adjacency answers

```bash
python3 -u evaluate_mapqa_overture.py MapQA-dataset/ overture_results/ evaluation_results/ 2>&1 | tee evaluation.log
```

Default options: `--point-tolerance 0.5 --lookup-tolerance 0.5 --proxy-policy all --shared-building consistent`. Ambiguous containing buildings are resolved by shortest geodesic distance to their Shapely centroid (typed direct matches preferred; ties broken by building ID). Unmatched entities retain their original MapQA points. Missing/conflicting mappings, invalid geometries and unsupported question templates are unverifiable.

| Geometry pair | Positive adjacency criterion |
|---|---|
| Polygon–polygon | intersects (includes touches, overlap, containment and equality) |
| Polygon–point or point–polygon | polygon covers point (interior or boundary) |
| Point–point | WGS84 geodesic distance strictly less than 0.5 m |

Questions are inconsistent if any gold pair is inconsistent; otherwise unverifiable if any pair cannot be resolved or no answers exist; otherwise consistent. Only supplied gold answers are audited, not missing answers. The audit evaluates a strict geometric-contact interpretation, not MapQA's original proximity semantics. No polygon buffering or repair is applied.

Conservative sensitivity runs:

```bash
python3 evaluate_mapqa_overture.py MapQA-dataset/ overture_results/ evaluation_results_conservative/ --keep-ambiguous --shared-building unverifiable
python3 evaluate_mapqa_overture.py MapQA-dataset/ overture_results/ evaluation_results_direct/ --proxy-policy direct-only --keep-ambiguous --shared-building unverifiable
```

The direct-only run uses original points instead of ordinary building proxies; unresolved ambiguous rows remain unverifiable. The default counts shared footprint intersections as consistent, even for different amenities; the conservative run marks distinct entities sharing a footprint unverifiable.

Outputs: `questions.csv`, `pairs.csv` (with geometry mode, provenance, relationship, distance and resolution reasons), `consistent.csv`, `inconsistent.csv`, `unverifiable.csv`, `polygon_supported_inconsistencies.csv`, `shared_building_pairs.csv`, `statistics.csv`, `manifest.json`. Statistics distinguish question and pair denominators. Do not equate polygon-supported results with verified business-boundary facts: a building is a proxy, and the original MapQA definition of adjacency is different. Temporal changes between snapshots may also matter.
