# Querying ToposKG

This document provides GeoSPARQL query templates for experimenting with ToposKG. Users can execute them on the public endpoint \[unavailable\] or on their own local instances of the GeoKG.

## SPARQL prefixes

Prepend the following prefixes to the query you wish to execute:

```sparql
PREFIX topos: <http://toposkg.di.uoa.gr/ontology/>
PREFIX geo:   <http://www.opengis.net/ont/geosparql#>
PREFIX geof:  <http://www.opengis.net/def/function/geosparql/>
PREFIX uom:   <http://www.opengis.net/def/uom/OGC/1.0/>
PREFIX rdf:   <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
PREFIX rdfs:  <http://www.w3.org/2000/01/rdf-schema#>
PREFIX xsd:   <http://www.w3.org/2001/XMLSchema#>
PREFIX skos:  <http://www.w3.org/2004/02/skos/core#>
```

## Introductory Queries

### Query 1: Retrieve features with names and geometries

```sparql
SELECT ?feature ?name ?geometry
WHERE {
   ?feature rdf:type topos:ToposKGFeature ;
        topos:hasName ?name;
        geo:hasGeometry ?geometry .

  ?geometry geo:asWKT ?wkt .
}
LIMIT 100
```

### Query 2: Points of Interest with geometry

```sparql
SELECT ?adminUnit ?name ?wkt
WHERE {
  ?adminUnit rdf:type topos:POI ;
             topos:hasName ?name ;
             geo:hasGeometry ?geometry .
  ?geometry geo:asWKT ?wkt .
}
LIMIT 100
```

### Query 3: Select level-0/country units ordered by their names

```sparql
SELECT DISTINCT ?name
WHERE {
  ?country rdf:type topos:AdminUnit_Level0 ;
           topos:hasName ?name ;
           geo:hasGeometry ?geometry .

  ?geometry geo:asWKT ?wkt .
}
ORDER BY ?name
LIMIT 20
```

### Query 4: Mountains with thematic information

```sparql
SELECT ?mountain ?name ?country ?level ?desc
WHERE {
  ?mountain rdf:type topos:Mountain ;
            topos:hasName ?name ;
            geo:hasGeometry ?geometry .
  ?mountain topos:inCountry ?country . 
  ?mountain topos:hasLevel ?level .
  ?mountain topos:hasDescription ?desc .

  ?geometry geo:asWKT ?wkt .
}
LIMIT 100
```

### Query 5: Seas with MRGID identifiers

```sparql
SELECT ?sea ?name ?mrgid ?wkt
WHERE {
  ?sea rdf:type topos:Sea ;
       topos:hasName ?name ;
       geo:hasGeometry ?geometry .
  ?sea topos:hasMRGID ?mrgid .
  
  ?geometry geo:asWKT ?wkt .
}
LIMIT 5
```

### Query 6: Administrative hierarchy

```sparql
SELECT ?lowerUnit ?lowerName ?upperUnit ?upperName
WHERE {
  ?lowerUnit rdf:type topos:AdminstrativeUnit ;
             topos:hasName ?lowerName ;
             topos:hasUpperAdminUnit ?upperUnit .

  ?upperUnit topos:hasName ?upperName .
}
ORDER BY ?upperName ?lowerName
LIMIT 100
```

### Query 7: Mountain hierarchy

```sparql
SELECT ?mountain ?mountainName ?upperMountain ?upperMountainName
WHERE {
  ?mountain rdf:type topos:Mountain ;
            topos:hasName ?mountainName ;
            topos:hasUpperMountain ?upperMountain .

  ?upperMountain topos:hasName ?upperMountainName .
}
```

### Query 8: Largest Level 1 Administrative units in Greece by area

```sparql
SELECT DISTINCT ?feature ?name
WHERE {
  ?feature rdf:type topos:AdminUnit_Level1 ;
           topos:hasName ?name ;
           topos:hasArea ?area ;
           geo:hasGeometry ?g_level1 .
    ?g_level1 geo:asWKT ?wkt_level1.

  ?feature_0 rdf:type topos:AdminUnit_Level0 ;
           geo:hasGeometry ?g_level0 .
    ?g_level0 geo:asWKT ?wkt_level0.
    
    FILTER(regex(str(?feature_0),"grc") && regex(str(?feature),"grc"))
    FILTER(geof:sfWithin(?wkt_level1,?wkt_level0))
}
ORDER BY DESC(?area)
```

### Query 9: Polygonal geometries only

```sparql
SELECT ?feature ?name ?wkt
WHERE {
 ?feature rdf:type topos:ToposKGFeature ;
          topos:hasName ?name ;
          geo:hasGeometry ?g .

 ?g geo:asWKT ?wkt .

 FILTER(
   regex(STR(?wkt),"POLYGON") ||
   regex(STR(?wkt),"MULTIPOLYGON")
 )
}
LIMIT  10
```

### Query 10: Features inside a bounding box

```sparql
SELECT ?feature ?name ?wkt
WHERE {
 ?feature rdf:type topos:ToposKGFeature ;
          topos:hasName ?name ;
          geo:hasGeometry ?g .

 ?g geo:asWKT ?wkt .

 BIND(
 "POLYGON((19 34,29 34,29 42,19 42,19 34))"
 ^^geo:wktLiteral AS ?bbox
 )

 FILTER(geof:sfWithin(?wkt, ?bbox))
}
LIMIT 100
```

### Query 11: Level 2 administrative units near mountains

```sparql
SELECT ?feature ?name ?mname (geof:distance(?wkt,?mwkt) as ?distance)
WHERE {
 ?feature rdf:type topos:AdminUnit_Level2 ;
          topos:hasName ?name ;
          geo:hasGeometry ?g .

 ?g geo:asWKT ?wkt .

 ?m rdf:type topos:Mountain ;
          topos:hasName ?mname ;
          geo:hasGeometry ?mg .

 ?mg geo:asWKT ?mwkt .	

    FILTER(?distance < 200)
}
LIMIT 100
```

### Query 12: Water bodies intersecting administrative units

```sparql
SELECT ?adminName ?waterName
WHERE {

 ?admin rdf:type topos:AdminstrativeUnit ;
        topos:hasName ?adminName ;
        geo:hasGeometry ?ag .

 ?water rdf:type topos:Waterbody ;
        topos:hasName ?waterName ;
        geo:hasGeometry ?wg .

 ?ag geo:asWKT ?awkt .
 ?wg geo:asWKT ?wwkt .

 FILTER( geof:sfIntersects(?awkt, ?wwkt) )
}
LIMIT 10
```

### Query 13: Forests contained in administrative units

```sparql
SELECT ?adminName ?forestName
WHERE {

 ?admin rdf:type topos:AdminstrativeUnit ;
        topos:hasName ?adminName ;
        geo:hasGeometry ?ag .

 ?forest rdf:type topos:Forest ;
         topos:hasName ?forestName ;
         geo:hasGeometry ?fg .

 ?ag geo:asWKT ?awkt .
 ?fg geo:asWKT ?fwkt .

 FILTER( geof:sfWithin(?fwkt, ?awkt) )
}
LIMIT 5
```

### Query 14: Wikidata-linked entities with geometry

```sparql
SELECT ?feature ?name ?wikidata ?wkt
WHERE {
 ?feature rdf:type topos:ToposKGFeature ;
          topos:hasName ?name ;
          topos:hasWikidataLink ?wikidata ;
          geo:hasGeometry ?g .

 ?g geo:asWKT ?wkt .
}
LIMIT 100
```

### Query 15: Administrative units containing forests near water bodies

```sparql
SELECT ?admin ?adminName ?forest ?forestName ?water ?waterName ?distance
WHERE {
  ?admin rdf:type topos:AdminstrativeUnit ;
         topos:hasName ?adminName ;
         geo:hasGeometry ?adminGeom .

  ?forest rdf:type topos:Forest ;
          topos:hasName ?forestName ;
          geo:hasGeometry ?forestGeom .

  ?water rdf:type topos:Waterbody ;
         topos:hasName ?waterName ;
         geo:hasGeometry ?waterGeom .

  ?adminGeom geo:asWKT ?adminWKT .
  ?forestGeom geo:asWKT ?forestWKT .
  ?waterGeom geo:asWKT ?waterWKT .

  FILTER(geof:sfWithin(?forestWKT, ?adminWKT))
  FILTER(geof:sfIntersects(?waterWKT, ?adminWKT))

  BIND(geof:distance(?forestWKT, ?waterWKT, uom:metre) AS ?distance)

  FILTER(?distance <= 10000)
}
LIMIT 100
```

The following thematic query suites illustrate additional use cases.

## Administrative governance and territorial analysis

### Query 16: Retrieve the administrative hierarchy of a country

```sparql
SELECT ?country ?countryName ?region ?regionName ?local ?localName
WHERE {
  VALUES ?targetCountryName { "Greece" }

  ?country rdf:type/rdfs:subClassOf* topos:AdminUnit_Level0 ;
           topos:hasName ?countryName .

  ?region rdf:type/rdfs:subClassOf* topos:AdminUnit_Level1 ;
          topos:hasName ?regionName ;
          topos:hasUpperAdminUnit ?country .

  ?local rdf:type/rdfs:subClassOf* topos:AdminUnit_Level2 ;
         topos:hasName ?localName ;
         topos:hasUpperAdminUnit ?region .

  FILTER(STR(?countryName) = ?targetCountryName)
}
ORDER BY ?regionName ?localName
```

### Query 17: Find the largest administrative units inside a country

```sparql
SELECT ?unit ?name ?area
WHERE {
  VALUES ?targetCountryName { "Greece" }

  ?country rdf:type/rdfs:subClassOf* topos:AdminUnit_Level0 ;
           topos:hasName ?countryName .

  ?unit rdf:type/rdfs:subClassOf* topos:AdministrativeUnit ;
        topos:hasUpperAdminUnit+ ?country ;
        topos:hasName ?name ;
        topos:hasArea ?area .

  FILTER(STR(?countryName) = ?targetCountryName)
}
ORDER BY DESC(xsd:double(?area))
LIMIT 20
```

### Query 18: Retrieve country identifiers for data integration

```sparql
SELECT ?country ?name ?iso3 ?wikidata
WHERE {
  ?country rdf:type/rdfs:subClassOf* topos:AdminUnit_Level0 ;
           topos:hasName ?name .

  OPTIONAL { ?country topos:hasISO3Code ?iso3 . }
  OPTIONAL { ?country topos:hasWikidataLink ?wikidata . }
}
ORDER BY ?name
```

## Environmental and physical-geography analysis

### Query 19: Find natural features inside a given administrative area

```sparql
SELECT ?feature ?name ?class ?classLabel
WHERE {
  VALUES ?targetAreaName { "Thessaly" }

  ?area rdf:type/rdfs:subClassOf* topos:AdministrativeUnit ;
        topos:hasName ?areaName ;
        geo:hasGeometry/geo:asWKT ?areaWKT .

  ?feature rdf:type ?class ;
           topos:hasName ?name ;
           geo:hasGeometry/geo:asWKT ?featureWKT .

  ?class rdfs:subClassOf* topos:Natural .

  FILTER(STR(?areaName) = ?targetAreaName)
  FILTER(geof:sfWithin(?featureWKT, ?areaWKT))
}
ORDER BY ?classLabel ?name
```

### Query 20: Retrieve mountains and their broader mountain ranges

```sparql
SELECT ?mountain ?mountainName ?range ?rangeName ?country 
            ?continent ?mountainLevel
WHERE {
  ?mountain rdf:type/rdfs:subClassOf* topos:Mountain ;
            topos:hasName ?mountainName .

  OPTIONAL { ?mountain topos:hasUpperMountain ?range . }
  OPTIONAL { ?range topos:hasName ?rangeName . }
  OPTIONAL { ?mountain topos:inCountry ?country . }
  OPTIONAL { ?mountain topos:inContinent ?continent . }
  OPTIONAL { ?mountain topos:hasMountainLevel ?mountainLevel . }
}
ORDER BY ?continent ?country ?rangeName ?mountainName
```

### Query 21: Find water bodies that intersect forests

```sparql
SELECT ?water ?waterName ?waterType ?forest ?forestName
WHERE {
  ?water rdf:type topos:Waterbody ;
         topos:hasName ?waterName ;
         geo:hasGeometry/geo:asWKT ?waterWKT .

  ?forest rdf:type topos:Forest ;
          topos:hasName ?forestName ;
          geo:hasGeometry/geo:asWKT ?forestWKT .

  FILTER(geof:sfIntersects(?waterWKT, ?forestWKT))
}
ORDER BY ?forestName ?waterName
LIMIT 10
```

## Urban services, accessibility, tourism, and everyday POI discovery

### Query 22: Find food and drink places with cuisine, diet, and opening-hour metadata

```sparql
SELECT ?poi ?name ?typeLabel ?cuisine ?vegetarian ?vegan ?openingHours
WHERE {
  VALUES ?targetAreaName { "Albania" }
  VALUES ?targetType {
    topos:Restaurant
    topos:Fast_food
    topos:Cafe
    topos:Bar
    topos:Pub
  }

  ?area rdf:type/rdfs:subClassOf* topos:AdminstrativeUnit ;
        topos:hasName ?areaName ;
        geo:hasGeometry/geo:asWKT ?areaWKT .

  ?poi rdf:type/rdfs:subClassOf* ?targetType ;
       topos:hasName ?name ;
       geo:hasGeometry/geo:asWKT ?poiWKT .

  ?targetType skos:prefLabel ?typeLabel .

  OPTIONAL { ?poi topos:hasCuisine ?cuisine . }
  OPTIONAL { ?poi topos:hasDietVegetarian ?vegetarian . }
  OPTIONAL { ?poi topos:hasDietVegan ?vegan . }
  OPTIONAL { ?poi topos:hasOpeningHours ?openingHours . }

  FILTER(STR(?areaName) = ?targetAreaName)
  FILTER(geof:sfWithin(?poiWKT, ?areaWKT))
}
Limit 5
```

### Query 23: Count educational and cultural POIs by administrative unit and type

```sparql
SELECT ?admin ?adminName ?typeLabel (COUNT(DISTINCT ?poi) AS ?poiCount)
WHERE {
  VALUES ?targetType {
    topos:School
    topos:University
    topos:Library
    topos:Theatre
    topos:Cinema
    topos:Community_centre
  }

  ?admin rdf:type/rdfs:subClassOf* topos:AdminUnit_Level2 ;
         topos:hasName ?adminName ;
         geo:hasGeometry/geo:asWKT ?adminWKT .

  ?poi rdf:type/rdfs:subClassOf* ?targetType ;
       geo:hasGeometry/geo:asWKT ?poiWKT .

  ?targetType skos:prefLabel ?typeLabel .

  FILTER(geof:sfWithin(?poiWKT, ?adminWKT))
}
GROUP BY ?admin ?adminName ?typeLabel
ORDER BY ?adminName DESC(?poiCount)
```
