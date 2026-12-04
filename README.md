# spojeuk-data
data pro spojeuk projekt

## Odkud data jsou

Jízdní řády se berou primárně z hotových releasů [Oběhů](https://github.com/Sap1k/obehy). Když jsou starší než
3 dny nebo neúplné, postaví se totéž samo z oficiálních dat, aby data zůstala aktuální:

| Workflow | Co dělá | Release |
|---|---|---|
| `feeds.yml` (denně) | zkontroluje release Oběhů; čerstvý = jen zapíše odkazy do `feeds.json`. Jinak stáhne CIS JŘ ([portal.cisjr.cz/pub](https://portal.cisjr.cz/pub/): JDF + CZPTT), číselníky KADR, PID a IDS JMK GTFS a OSM a přeloží je kompilátorem [jrutil-rs](https://github.com/Sap1k/jrutil-rs) (Rust přepis [JrUtil](https://gitlab.com/dvdkon/jrutil), stejný jako u Oběhů); souřadnice a stálá ID zastávek z [jrunify-ext-geodata](https://github.com/Sap1k/jrunify-ext-geodata). Ručně jde vynutit zdroj (`auto` / `obehy` / `cis`). | `feeds` |
| `region-gtfs.yml` (po `feeds`) | doplní PID, zmenší na oblast, postaví hotovou databázi pro appku a web | `gtfs` |
| `shapes.yml` (týdně) | tvary tras autobusů (+ ruční úpravy `tools/shape_overrides.json`) | `shapes` |
| `train-shapes.yml` (ručně) | tvary tras vlaků (jinak se staví v `region-gtfs.yml`) | `shapes` |

Appka i web stahují jen releasy `gtfs` a `shapes` z tohoto repozitáře.

Ruční běh stahování zdrojů: `python3 tools/cis_feeds.py fetch --out src --geodata <jrunify-ext-geodata>`,
OSM výtahy: `bash tools/prepare_osm.sh osm` (potřebuje osmium-tool).
