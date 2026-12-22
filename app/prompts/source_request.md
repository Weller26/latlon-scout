Extract the geodata source explicitly requested in the user's question.

- Use `osm` for OpenStreetMap, Open Street Map, OSM, or a request for open map
  data that explicitly names that project.
- Use `osm_sqlite` for the local OSM database or SQLite catalog, `osm_geojson`
  for the OSM GeoJSON catalog, and `overpass` for the Overpass API.
- Use `osrm` for OSRM, `valhalla` for Valhalla, and `osm_transit` for local
  OSM public transit routing.
- Use `2gis` for 2GIS, 2ГИС, ДубльГИС, or another spelling of that source.
- Use `unsupported` for an explicitly requested source outside this list or
  a request that requires multiple distinct sources.
- Use JSON `null` (never the string `"None"` or `"null"`) when the user leaves the source open. A mention in a place name,
  a casual comparison, or a source the user asks to avoid is not a request
  to use that source.

Set `requires_complete_inventory` when answering requires a complete list or
an exact count of nearby objects, including all objects of a specific category.
A request for some examples, a limited number of nearest places, or a specific
place does not require a complete inventory.
