@echo off
rem Regenerate OSM-derived map assets (run from project root).
rem The city comes from %ZEROGIGA_CITY% (default kyoto); paths, bboxes and the pbf are read from
rem scripts/cities/<city>.json, so the commands below need no city-specific arguments.
rem   1. map tiles   : make_pmtiles.py  -> master_pmtiles (MASTER, e.g. data/master/kyoto.pmtiles) + .json manifest
rem                    --install writes assets.pmtiles from the master, minus the layers/keys/ids no style uses
rem                    (optimize_tiles.py; the master keeps everything)
rem   2. walk graph  : osm_csr.py       -> assets.walk_graph (downloads osm_pbf if missing)
rem   3. places DB   : osm_sqlite.py    -> master_places_db (SQLite MASTER, e.g. data/master/kyoto_places.db)
rem                    and assets.places (KPL1 binary for the app, places_bin.py; reads the same pbf as step 2)
rem                    --atp: chain stores come from AllThePlaces (cached in data/master/atp/), not OSM
rem                    chain_spiders.py: chains not in AllThePlaces, from official sites (data/master/spiders/).
rem                    Kyoto-only; it does nothing for a city whose config has "chain_spiders": false.
rem
rem  - Run update_data.py first: step 2 takes its bbox from the latest GTFS folders of the city's feeds
rem    (walk_bbox_feeds; stops + 1km).
rem  - Add --download to osm_csr.py to refresh the pbf (otherwise the old pbf is reused).
rem  - Step 1 uses map_bbox (for Kyoto the same as the places DB: Kyoto city and around).
rem  - Step 1 pins no build date: it searches the newest Protomaps daily build. Use --build YYYYMMDD to pin one.
rem  - After changing the tiles, bump pmtilesLocalName in lib/core/city_config.dart.
rem  - The places binary is read straight from the asset bundle (no local copy), so there is nothing to bump.
python ./scripts/make_pmtiles.py --maxzoom 13 --minzoom 8 --install || exit /b 1
python ./scripts/osm_csr.py || exit /b 1
python ./scripts/chain_spiders.py || exit /b 1
python ./scripts/osm_sqlite.py --atp --wikidata || exit /b 1
rem Map glyphs. Kanji = only those used in map labels / places / stop names (~3x smaller than JIS X 0208).
rem After changing glyphs, bump _localDirName in lib/core/basemap.dart.
rem  a) Regenerate from the font (needs NotoSansCJK + pillow numpy scipy fonttools):
rem python ./scripts/gen_glyphs.py NotoSansCJK-Regular.ttc "Noto Sans Regular" assets/map/local/glyphs --charset data --extra assets/map/kyoto.pmtiles assets/map/kyoto_places.bin assets/gtfs/timetable.bin
rem  b) Or thin out the existing PBFs (stdlib only; dropped glyphs cannot be restored without a)):
rem python ./scripts/subset_glyphs.py "assets/map/local/glyphs/Noto Sans Regular" --charset data --extra assets/map/kyoto.pmtiles assets/map/kyoto_places.bin assets/gtfs/timetable.bin
rem  (replace kyoto with the city's asset names for another city)
rem Map sprites (needs git; rarely changes):
rem powershell -ExecutionPolicy Bypass -File ./scripts/fetch_map_sprites.ps1
