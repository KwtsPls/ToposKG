# Topology repair benchmark results

## 1. Intersection repair

### Topological consistency

| Dataset | Method | Overlaps before | Overlaps after ↓ | Consistent groups ↑ |
|---|---|---:|---:|---:|
| GAUL | Baseline | 310 | 0 | 52/52 |
| GAUL | Oracle | 310 | 0 | 52/52 |
| GAUL | Guided (us-atlas) | 310 | 0 | 52/52 |
| us-atlas | Baseline | 323 | 0 | 55/55 |
| us-atlas | Oracle | 323 | 0 | 55/55 |
| us-atlas | Guided (GAUL) | 323 | 0 | 55/55 |
| GADM | Baseline | 3,809 | 0 | 52/52 |
| GADM | Self-guided | 3,809 | 0 | 51/52 |
| GADM | Guided (GAUL) † | 3,809 | 0 | 51/52 |
| GADM | Guided (us-atlas) | 3,809 | 0 | 52/52 |

Overlap counts denote county pairs with positive-area intersections above the evaluation tolerance (1e-9 square degrees), not boundary contact. Consistent groups include state-level county partitions and the national state partition. A group must have valid geometries, coverage, containment and no overlaps within tolerance. Zero county overlap pairs do not imply that every parent group passes all constraints.

### Faithfulness to original geometries (mean IoU, %)

| Dataset | Method | Selected | Affected | Unaffected | All |
|---|---|---:|---:|---:|---:|
| GAUL | Before repair | 95.285 | 97.447 | 100.000 | 99.529 |
| GAUL | Baseline | 97.225 | 96.706 | 100.000 | 99.392 |
| GAUL | Oracle | 100.000 | 100.000 | 100.000 | 100.000 |
| GAUL | Guided (us-atlas) | 99.707 | 99.654 | 99.998 | 99.934 |
| us-atlas | Before repair | 95.262 | 97.457 | 100.000 | 99.526 |
| us-atlas | Baseline | 97.173 | 96.543 | 100.000 | 99.356 |
| us-atlas | Oracle | 100.000 | 100.000 | 100.000 | 100.000 |
| us-atlas | Guided (GAUL) | 99.789 | 99.748 | 99.997 | 99.951 |

**Selected**: counties deliberately corrupted. **Affected**: selected counties and their donor neighbours as recorded in the corruption manifest. **Unaffected**: counties outside that set. **All**: all retained counties. The strata are defined by the corruption manifest; incidental intersections outside it are not necessarily represented in the affected stratum. IoU is averaged per county against the original normalized source. Rounded 100% does not always imply exact geometric equality. GADM is excluded here because no pristine original is available for the natural inconsistencies.

### Analysis

The baseline eliminates all 4,442 reported original county overlap pairs across the three overlap scenarios (310 + 323 + 3,809), while independently guided repairs of GAUL and us-atlas also achieve zero remaining overlap pairs. GADM's baseline removes its natural overlap violations, including 836 cross-state pairs in the archive. Nevertheless, full partition consistency requires more than overlap removal, as illustrated by the 51/52 consistent-group entries.

Baseline repair improves the IoU of the deliberately corrupted counties but slightly reduces affected-county IoU relative to the unrepaired input (GAUL: 97.447% → 96.706%; us-atlas: 97.457% → 96.543%). The likely reason is that overlap ownership is assigned heuristically, occasionally transferring correct territory to the wrong entity. Independent guidance improves affected-county IoU by 2.948 and 3.205 percentage points, respectively, compared with baseline repair, while retaining at least 99.997% IoU for unaffected counties. This demonstrates that topological correction and geographical correctness are distinct objectives.

## 2. Missing-geometry repair (gaps)

### Geographic reconstruction accuracy (mean IoU, %)

| Dataset | Missing | Removed counties | Baseline IoU † | Independent IoU | Oracle IoU |
|---|---:|---:|---:|---:|---:|
| GAUL | 10% | 314 | 39.52 | 97.60 | 100.00 |
| GAUL | 25% | 786 | 23.68 | 98.14 | 100.00 |
| GAUL | 50% | 1,572 | 11.76 | 97.55 | 100.00 |
| GAUL | 60% | 1,886 | 11.42 | 97.38 | 100.00 |
| us-atlas | 10% | 315 | 48.88 | 97.33 | 100.00 |
| us-atlas | 25% | 788 | 24.48 | 97.72 | 100.00 |
| us-atlas | 50% | 1,576 | 11.92 | 97.05 | 100.00 |
| us-atlas | 60% | 1,891 | 11.44 | 97.02 | 100.00 |

IoU is calculated only over removed county geometries, weighting each county equally. Independent guidance uses us-atlas for GAUL and GAUL for us-atlas. Oracle guidance uses the original normalized target KG itself. Oracle values are rounded.

### Adjacency reconstruction and geometry preservation (%)

| Dataset | Missing | Baseline F1 | Independent F1 | Oracle F1 | Unaffected IoU (independent) |
|---|---:|---:|---:|---:|---:|
| GAUL | 10% | 84.46 | 94.57 | 100.00 | 99.909 |
| GAUL | 25% | 62.14 | 88.71 | 100.00 | 99.805 |
| GAUL | 50% | 32.49 | 83.17 | 100.00 | 99.631 |
| GAUL | 60% | 23.11 | 83.13 | 100.00 | 99.554 |
| us-atlas | 10% | 83.31 | 96.52 | 99.96 | 99.930 |
| us-atlas | 25% | 59.66 | 92.64 | 99.96 | 99.821 |
| us-atlas | 50% | 30.70 | 89.45 | 99.97 | 99.619 |
| us-atlas | 60% | 21.12 | 88.97 | 99.97 | 99.533 |

Adjacency F1 evaluates boundary-contact (`sfTouches`-equivalent) relations over the entire matched county graph, not solely the removed counties. Unaffected IoU is calculated over counties whose geometries were not removed.

### Analysis

The reported geographic reconstruction results exhibit a clear advantage for external guidance: mean missing-county IoU remains between 97.02% and 98.14% across all removal rates, including when 60% of the geometries are absent. Oracle guidance provides an upper-information reference, approaching perfect recovery, but is not evidence of independent geographical accuracy. In either case, hierarchy and parent coverage alone do not identify which entity owns a missing territory. The baseline uses a provisional equal-area partition when multiple siblings are missing, which explains why recovering valid polygons does not necessarily recover true boundaries.

At 60% removal, independent guidance improves adjacency F1 from 23.11% to 83.13% for GAUL (+60.02 percentage points), and from 21.12% to 88.97% for us-atlas (+67.85 points). It preserves more than 99.5% mean IoU on unaffected geometries at every removal rate. 

## 3. Computational cost

### Intersection repair

| Dataset | Method | Runtime (s) | Peak RAM (GiB) |
|---|---|---:|---:|
| GAUL | Baseline | 34.64 | 13.45 |
| GAUL | Oracle | 123.22 | 15.58 |
| GAUL | Guided (us-atlas) | 116.11 | 10.95 |
| us-atlas | Baseline | 1.84 | 1.61 |
| us-atlas | Oracle | 2.34 | 1.89 |
| us-atlas | Guided (GAUL) | 11.38 | 4.19 |
| GADM | Baseline | 301.07 | 7.57 |
| GADM | Self-guided | 657.10 | 7.93 |
| GADM | Guided (GAUL) * | 502.45 | 4.86 |
| GADM | Guided (us-atlas) | 643.98 | 6.66 |

\* Earlier partial execution; not a verified cost measurement for the updated GADM topology result marked †. Wall-clock time covers Java execution, excluding Python-side benchmark evaluation. Peak RAM is Java command peak RSS as measured by GNU time on Linux (KiB converted to GiB), not the heap limit or the full Python+Java pipeline footprint.

### Missing-geometry repair

| Dataset | Missing | Baseline (s) | Independent (s) | Oracle (s) |
|---|---:|---:|---:|---:|
| GAUL | 10% | 38.0 | 301.2 | 46.9 |
| GAUL | 25% | 50.8 | 253.8 | 45.4 |
| GAUL | 50% | 96.8 | 193.6 | 43.4 |
| GAUL | 60% | 111.3 | 188.1 | 44.1 |
| us-atlas | 10% | 1.7 | 17.0 | 2.4 |
| us-atlas | 25% | 2.7 | 32.3 | 2.0 |
| us-atlas | 50% | 4.4 | 65.2 | 2.9 |
| us-atlas | 60% | 4.7 | 87.3 | 2.5 |

Gap runtimes are Java-internal elapsed times recovered from the logs, rather than external wall-clock measurements; they should not be directly equated with the intersection timings. The commands use 16 Java threads and a 64 GiB maximum heap.

### Analysis

Reference-guided intersection repair incurs extra geometric overlay and reference-loading costs, while achieving higher affected-county fidelity. Baseline missing-geometry repair becomes slower as the removal fraction grows, especially on GAUL, whereas oracle gap timings remain relatively stable because known reference boundaries can resolve the missing areas directly. Independent guidance is more expensive than baseline in all reported gap cases, but its runtime does not increase monotonically for GAUL. Polygon complexity, boundary discrepancies, number of missing entities, and geometric operations all influence the workload. These are single-run measurements, not a formal scalability study or statistically replicated timing comparison.
