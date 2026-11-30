package gr.uoa.di.ai;

import gr.uoa.di.ai.connectors.DirectoryParsing;
import gr.uoa.di.ai.connectors.Osm2GAULConnector;
import gr.uoa.di.ai.connectors.SimpleOsmEntityLinker;
import gr.uoa.di.ai.transformers.GeometryAggregator;
import gr.uoa.di.ai.transformers.TopologyRepair;
import gr.uoa.di.ai.transformers.IntersectionConnector;
import gr.uoa.di.ai.transformers.Nt2Csv;
import gr.uoa.di.ai.validators.*;
import org.locationtech.jts.io.ParseException;

import java.io.IOException;
import java.nio.file.Path;

public class Manager {
    public static void main(String[] args) {
        switch (args[0]) {
            case "create" -> {
                GAULParser gaulParser = new GAULParser();
                gaulParser.parse(args[1],
                        args[2], Integer.parseInt(args[3]));
            }
            case "gadm" -> {
                GadmParser gadmParser = new GadmParser();
                gadmParser.parse2ndLevel(args[1],args[2]);
            }
            case "osm" -> {
                OSMParser osmParser = new OSMParser();
                osmParser.parse(args[1], args[2], args[3]);
            }
            case "water" -> {
                OSMParser osmParser = new OSMParser();
                osmParser.parseWater(args[1], args[2], args[3]);
            }
            case "poi" -> {
                OSMParser osmParser = new OSMParser();
                osmParser.parsePoi(args[1], args[2], args[3]);
            }
            case "forest" -> {
                OSMParser osmParser = new OSMParser();
                osmParser.parseForest(args[1], args[2], args[3]);
            }
            case "fix" -> {
                GeometryAggregator aggregator = new GeometryAggregator(args[1],
                        args[2], args[3]);
                try {
                    aggregator.aggregateOnUpperLevel();
                } catch (IOException | ParseException e) {
                    e.printStackTrace();
                }
            }
            case "fix_level" -> {
                GeometryAggregator aggregator = new GeometryAggregator(args[1],
                        args[2], args[3]);
                try {
                    aggregator.aggregateOnLevelOne();
                } catch (IOException | ParseException e) {
                    e.printStackTrace();
                }
            }
            /**
             * Repair descendant administrative geometries using mapped ground-truth roots.
             * args[1] = ground-truth .nt
             * args[2] = target .nt
             * args[3] = root mappings CSV (source,target)
             * args[4] = output .nt
             * args[5] = ground-truth entry class URI
             * args[6] = target entry class URI
             * args[7] = target isPartOf predicate URI
             * args[8] = threads (optional)
             * args[9] = area tolerance (optional)
             * args[10] = direct target WKT predicate (optional; default GeoSPARQL)
             * args[11] = target entity ID predicate (optional; default direct URI parent links)
             */
            case "repair_topology" -> {
                if (args.length < 8 || args.length > 12) {
                    throw new IllegalArgumentException(
                            "Usage: repair_topology <truth.nt> <target.nt> <mapping.csv> " +
                                    "<out.nt> <truthClass> <targetClass> <isPartOfPredicate> " +
                                    "[threads] [epsilon] [targetWktPredicate] [parentIdPredicate]");
                }
                int threads = args.length > 8
                        ? Integer.parseInt(args[8])
                        : Runtime.getRuntime().availableProcessors();
                double epsilon = args.length > 9 ? Double.parseDouble(args[9]) : 1e-9;
                TopologyRepair repair = new TopologyRepair(
                        args[1], args[2], args[3], args[4],
                        args[5], args[6], args[7], threads, epsilon,
                        args.length > 10 ? args[10] : null,
                        args.length > 11 ? args[11] : null);
                try {
                    repair.repair();
                } catch (Exception e) {
                    throw new RuntimeException("Topological repair failed", e);
                }
            }
            case "repair_topology_guidance" -> {
                if (args.length < 9 || args.length > 13) {
                    throw new IllegalArgumentException(
                            "Usage: repair_topology_guidance <truth.nt> <target.nt> <mapping.csv> " +
                                    "<out.nt> <truthClass> <targetClass> <isPartOfPredicate> <reference.nt> " +
                                    "[threads] [epsilon] [targetWktPredicate] [parentIdPredicate]");
                }

                int threads = args.length > 9
                        ? Integer.parseInt(args[9])
                        : Runtime.getRuntime().availableProcessors();

                double epsilon = args.length > 10
                        ? Double.parseDouble(args[10]) : 1e-9;

                TopologyRepair repair = new TopologyRepair(
                        args[1], args[2], args[3], args[4],
                        args[5], args[6], args[7], threads, epsilon,
                        args.length > 11 ? args[11] : null,
                        args.length > 12 ? args[12] : null);

                try {
                    repair.withGuidance(args[8]);
                    repair.repair();
                } catch (Exception e) {
                    throw new RuntimeException("Topological repair failed", e);
                }
            }
            case "validate_level" -> {
                LevelValidator levelValidator = new LevelValidator();
                try {
                    levelValidator.validate(args[1], args[2]);
                } catch (IOException e) {
                    e.printStackTrace();
                }
            }
            case "validate_neighbor" -> {
                NeighborsValidator neighborsValidator = new NeighborsValidator();
                try {
                    neighborsValidator.validate(args[1], args[2], args[3]);
                } catch (IOException e) {
                    e.printStackTrace();
                }
            }
            case "validate_triples" -> {
                try {
                    TripleValidator.fix_triples(args[1],args[2]);
                } catch (IOException e) {
                    e.printStackTrace();
                }
            }
            case "validate_iris" -> {
                try {
                    RdfIriInplaceFixer.fixInPlace(Path.of(args[1]),false,false,false);
                } catch (Exception e) {
                    throw new RuntimeException(e);
                }
            }
            case "count_invalid_geom" -> {
                Path inputDir = Path.of(args[1]);
                int mode = Integer.parseInt(args[2]);

                try {
                    InvalidGeometryCounter.countInvalidGeometries(
                            inputDir,
                            mode,
                            Path.of("invalid_geometries_per_country.csv"),
                            Path.of("invalid_geometries_total.csv")
                    );
                } catch (IOException e) {
                    throw new RuntimeException(e);
                }
            }
            /*** 1st step in the OSM integration pipeline
             * args[1] = wikidata uri for country
             * args[2] = osm input file
             * args[3] = wikidata hierarchy file
             * args[4] = .csv file with gaul->osm level mappings
             * args[5] = output file
             ***/
            case "osm_hierarchy" ->{
                OSMCollectBoundaries osmCollectBoundaries = new OSMCollectBoundaries(args[1],args[2],args[3],args[4],args[5]);
                osmCollectBoundaries.collect();
            }
            case "osm_collect_missing" -> {
                OSMMissingCollector osmMissingCollector = new OSMMissingCollector(args[1], args[2], args[3], args[4], args[5]);
                osmMissingCollector.collect();
            }
            /*** Part of the OSM pipeline. Discover missing upperAdminUnits relationships based on intersections
             * args[1] = osm input file
             * args[2] = materialized mapping file
             * args[3] = output file
             ***/
            case "rank_intersections" ->{
                IntersectionConnector intersectionConnector = new IntersectionConnector(args[1]);
                intersectionConnector.connectUpperAdminUnits(args[2],args[3]);
            }
            case "prepare_for_linking" ->{
                if(args[1].equals("OSM")){
                    try {
                        Nt2Csv.prepareOSM(args[2],args[3],args[4]);
                    } catch (IOException e) {
                        e.printStackTrace();
                    }
                }
                else if(args[1].equals("GAUL")){
                    try {
                        Nt2Csv.prepareGAUL(args[2],args[3],args[4]);
                    } catch (IOException e) {
                        e.printStackTrace();
                    }
                }
                else if(args[1].equals("General")){
                    try {
                        Nt2Csv.prepareGeneral(args[2],args[3]);
                    } catch (IOException e) {
                        e.printStackTrace();
                    }
                }
            }
            case "connection" ->{
                DirectoryParsing parser = new DirectoryParsing(args[1],args[2]);
                parser.process();
            }
            case "relink" ->{
                Path countryLinkingDir = Path.of(args[1]);
                Path newOsmNtFile = Path.of(args[2]);
                Path outputDir = Path.of(args[3]);

                SimpleOsmEntityLinker linker = new SimpleOsmEntityLinker();
                try {
                    SimpleOsmEntityLinker.RelinkReport report =
                            linker.relink(countryLinkingDir, newOsmNtFile, outputDir);
                } catch (IOException e) {
                    throw new RuntimeException(e);
                }
            }
            case "geoquestions" ->{
                OSMGeoQ201Parser parser = new OSMGeoQ201Parser();
                parser.parse(args[1], args[2], args[3]);
            }
        }
    }
}
