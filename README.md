# spojeuk-data
data pro spojeuk projekt

## Odkud data jsou

Všechno se staví v GitHub Actions přímo z oficiálních zdrojů, žádná data z cizích buildů:

| Workflow | Co dělá | Release |
|---|---|---|
| `feeds.yml` (denně) | stáhne CIS JŘ ([portal.cisjr.cz/pub](https://portal.cisjr.cz/pub/): JDF + CZPTT), číselníky KADR, PID a IDS JMK GTFS a OSM a přeloží je kompilátorem [jrutil-rs](https://github.com/Sap1k/jrutil-rs) (Rust přepis [JrUtil](https://gitlab.com/dvdkon/jrutil)); souřadnice a stálá ID zastávek z [jrunify-ext-geodata](https://github.com/Sap1k/jrunify-ext-geodata) | `feeds` |
| `region-gtfs.yml` (po `feeds`) | doplní PID, zmenší na oblast, postaví hotovou databázi pro appku a web | `gtfs` |
| `shapes.yml` (týdně) | tvary tras autobusů (+ ruční úpravy `tools/shape_overrides.json`) | `shapes` |
| `train-shapes.yml` (ručně) | tvary tras vlaků (jinak se staví v `region-gtfs.yml`) | `shapes` |

Appka i web stahují jen releasy `gtfs` a `shapes` z tohoto repozitáře.

Ruční běh stahování zdrojů: `python3 tools/cis_feeds.py fetch --out src --geodata <jrunify-ext-geodata>`,
OSM výtahy: `bash tools/prepare_osm.sh osm` (potřebuje osmium-tool).
