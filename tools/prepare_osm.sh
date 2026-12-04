#!/usr/bin/env bash
# prepare_osm.sh OUT_DIR [REGION...]
#
# Stáhne výřezy OSM z Geofabriku a vyrobí z nich čtyři výtahy, které čte kompilátor jrutil-rs
# (stejné filtry jako Oběhy, osm_snapshot.py):
#   railway-locations.osm.pbf         stanice a zastávky vlaků (souřadnice bodů CZPTT)
#   jdf-post-candidates.osm.pbf       zastávkové sloupky a nástupiště (poloha autobusových zastávek)
#   jdf-transit-routing-base.osm.pbf  silnice a tramvajové tratě (odhad sloupků, [jdf.posts])
#   route-shapes.osm.pbf              silnice, železnice a přívozy (trasy spojů, companion MOTIS)
# Každý region se filtruje zvlášť a výsledky se sloučí (výsledek je stejný jako filtr nad sloučeným
# celkem, jen bez 4GB mezisouboru). Hotové výtahy se znovu nestaví, když už v OUT_DIR jsou.
# Potřebuje osmium-tool.
set -euo pipefail

OUT=${1:?OUT_DIR}; shift
REGIONS=("$@")
if [ ${#REGIONS[@]} -eq 0 ]; then
  # Česko a sousední regiony, kam zajíždějí přeshraniční linky (jako Oběhy)
  REGIONS=(czech-republic austria germany/bayern germany/sachsen slovakia
           poland/dolnoslaskie poland/opolskie poland/slaskie)
fi

declare -A FILTERS OMIT
FILTERS[railway-locations]="n/railway=station,halt,stop"
OMIT[railway-locations]=1
FILTERS[jdf-post-candidates]="n/highway=bus_stop n/public_transport=platform,pole,station n/railway=tram_stop n/amenity=bus_station"
OMIT[jdf-post-candidates]=1
ROADS="motorway,motorway_link,trunk,trunk_link,primary,primary_link,secondary,secondary_link,tertiary,tertiary_link,unclassified,residential,living_street,service,road,busway"
FILTERS[jdf-transit-routing-base]="w/highway=$ROADS w/railway=tram w/construction n/barrier=* r/type=restriction"
OMIT[jdf-transit-routing-base]=0
FILTERS[route-shapes]="w/highway=$ROADS,bus_guideway w/railway=rail,light_rail,narrow_gauge,tram,subway,funicular,monorail,construction w/route=ferry n/barrier=* r/type=restriction"
OMIT[route-shapes]=0

mkdir -p "$OUT/regions"
todo=()
for name in "${!FILTERS[@]}"; do
  [ -s "$OUT/$name.osm.pbf" ] && echo "$name: hotovo z cache" || todo+=("$name")
done
[ ${#todo[@]} -eq 0 ] && exit 0

for region in "${REGIONS[@]}"; do
  safe=${region//\//--}
  pbf="$OUT/regions/$safe.osm.pbf"
  if [ ! -s "$pbf" ]; then   # už stažený výřez (ruční běh) se použije
    echo "stahuji $region"
    curl -fsSL --retry 4 --retry-delay 10 -o "$pbf.part" "https://download.geofabrik.de/europe/$region-latest.osm.pbf"
    mv "$pbf.part" "$pbf"
  fi
  for name in "${todo[@]}"; do
    args=(tags-filter --overwrite -o "$OUT/regions/$safe.$name.osm.pbf")
    [ "${OMIT[$name]}" = 1 ] && args+=(--omit-referenced)
    # shellcheck disable=SC2206
    osmium "${args[@]}" "$pbf" ${FILTERS[$name]}
  done
  rm -f "$pbf"   # celý výřez už není potřeba (šetří disk)
done

for name in "${todo[@]}"; do
  parts=()
  for region in "${REGIONS[@]}"; do parts+=("$OUT/regions/${region//\//--}.$name.osm.pbf"); done
  osmium merge --overwrite -o "$OUT/$name.osm.pbf" "${parts[@]}"
  echo "$name: $(du -h "$OUT/$name.osm.pbf" | cut -f1)"
done
rm -rf "$OUT/regions"
