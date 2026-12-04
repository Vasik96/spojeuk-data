#!/usr/bin/env python3
"""cis_feeds.py: stáhne oficiální zdroje jízdních řádů a napíše specifikaci pro kompilátor jrutil-rs.

Zdroje (vše přímo od vydavatelů, nic z cizích buildů):
  - CIS JŘ (portal.cisjr.cz/pub): JDF linkové dopravy (JDF/JDF.zip), JDF drážní městské dopravy
    (draha/mestske/JDF.zip) a CZPTT vlaků (draha/celostatni/szdc/<rok>/: roční JR<rok>.zip + změnové zprávy)
  - KADR (číselníky Správy železnic: dopravci, linky, druhy vlaků, IDS, poznámky)
  - PID GTFS (data.pid.cz) a IDS JMK GTFS (kordis-jmk.cz): overlay pražských a brněnských linek
  - SR70 (seznam železničních stanic se souřadnicemi) z jrunify-ext-geodata

Kompilátor je jrutil-rs (Rust přepis JrUtil, https://github.com/Sap1k/jrutil-rs); dává stejná ID
(jdf:trip:<linka>:<verze>:<spoj>, czptt:…), na kterých stojí appka, web i build_shapes.py.

Použití:
  python cis_feeds.py gvd                                  # GVD_YEAR=… a EXTEND_DAYS=… (pro $GITHUB_ENV)
  python cis_feeds.py fetch --out SRC --geodata GEO [--czptt-cache DIR]
  python cis_feeds.py spec  --sources SRC --geodata GEO --osm OSM --out OUT [--shapes BIN GRAPH CACHE]
                            [--posts POLICY ROUTING_CACHE] > build.toml

Jen stdlib.
"""
import argparse, concurrent.futures, hashlib, http.client, json, os, re, shutil, sys, threading, time
import urllib.request, zipfile
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

USER_AGENT = "cis-feed-builder/1.0"
CISJR = "https://portal.cisjr.cz/pub"
JDF_EXPORTS = {                      # jméno exportu (předpona dávek v jrutil-rs) → URL
    "vld": f"{CISJR}/JDF/JDF.zip",   # veřejná linková doprava
    "drahy": f"{CISJR}/draha/mestske/JDF.zip",   # tramvaje, trolejbusy, metro, lanovky
}
CZPTT_BASE = f"{CISJR}/draha/celostatni/szdc"
REGIONAL = {"pid": "https://data.pid.cz/PID_GTFS.zip", "ids-jmk": "https://kordis-jmk.cz/gtfs/gtfs.zip"}
KADR_ENDPOINT = "https://provoz.spravazeleznic.cz/kadrws/ciselniky.asmx"
KADR_OPERATIONS = ("SeznamSpolecnosti", "SeznamDruhuVlaku", "SeznamKomercniDruhVlaku",
                   "SeznamLinky", "SeznamIDS", "SeznamPoznamkyKJR")
CONNECTIONS = 32       # změnové zprávy mají pod 1 kB, stahování je vázané na latenci, ne na šířku pásma
PRAGUE = ZoneInfo("Europe/Prague")
BRIDGE_DAYS = 7        # týden před změnou GVD se staví i prvních 7 dní nového


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ───────── GVD (jízdní řád platí od druhé neděle v prosinci) ─────────

def second_sunday_of_december(year):
    d = date(year, 12, 1)
    return d + timedelta(days=(6 - d.weekday()) % 7 + 7)


def gvd(today=None):
    """(rok GVD platného dnes v Praze, kolik dní příštího GVD stavět navíc)."""
    today = today or datetime.now(PRAGUE).date()
    change = second_sunday_of_december(today.year)
    year = today.year + 1 if today >= change else today.year
    extend = BRIDGE_DAYS if 0 < (change - today).days <= BRIDGE_DAYS else 0
    return year, extend


# ───────── stahování ─────────

def read_url(url, data=None, headers=None, attempts=4):
    for i in range(1, attempts + 1):
        try:
            req = urllib.request.Request(url, data=data, headers={"User-Agent": USER_AGENT, **(headers or {})})
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001 (síť: zkusit znovu)
            if i == attempts:
                raise SystemExit(f"{url}: {e}")
            log(f"  {url}: {e}, znovu za {2 ** i} s")
            time.sleep(2 ** i)


def download(url, dest, attempts=4):
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    for i in range(1, attempts + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=300) as r, open(tmp, "wb") as f:
                shutil.copyfileobj(r, f, 1 << 20)
            os.replace(tmp, dest)
            log(f"  {url} → {dest.name} ({dest.stat().st_size >> 20} MB)")
            return dest
        except Exception as e:  # noqa: BLE001
            if i == attempts:
                raise SystemExit(f"{url}: {e}")
            log(f"  {url}: {e}, znovu za {2 ** i} s")
            time.sleep(2 ** i)


def require_zip(path, members=()):
    try:
        with zipfile.ZipFile(path) as z:
            names = {n.casefold().rsplit("/", 1)[-1] for n in z.namelist()}
    except zipfile.BadZipFile:
        raise SystemExit(f"{path}: není platný ZIP")
    missing = [m for m in members if m not in names]
    if missing:
        raise SystemExit(f"{path}: chybí {missing}")


class _Hrefs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "a":
            self.hrefs += [v for k, v in attrs if k.lower() == "href" and v]


def listing(url):
    """Jména položek výpisu adresáře IIS (bez nadřazeného adresáře)."""
    p = _Hrefs()
    p.feed(read_url(url).decode("utf-8", "replace"))
    names = {h.rstrip("/").rsplit("/", 1)[-1] for h in p.hrefs}
    return sorted(n for n in names if n and n not in (".", "..", "pub"))


# ───────── CZPTT ─────────

def czptt_inventory(year):
    """[(relativní cesta, URL, druh)] jednoho roku GVD: roční archiv + změnové zprávy po měsících."""
    year_url = f"{CZPTT_BASE}/{year}/"
    names = listing(year_url)
    annual = [n for n in names if n.casefold() == f"jr{year}.zip"]   # bývá JR2026.zip i JR2027.ZIP
    if len(annual) != 1:
        raise SystemExit(f"{year_url}: roční archiv JR{year}.zip chybí nebo je víckrát: {annual}")
    out = [(f"{year}/annual/{annual[0]}", urljoin(year_url, quote(annual[0])), "annual_zip")]
    months = [n for n in names if re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", n)]

    def month(m):
        murl = urljoin(year_url, m + "/")
        return [(f"{year}/changes/{m}/{n}", urljoin(murl, quote(n)), "monthly_gzip")
                for n in listing(murl) if n.casefold().endswith((".xml.zip", ".xml.gz"))]

    with concurrent.futures.ThreadPoolExecutor(8) as ex:
        for objs in ex.map(month, months):
            out += objs
    return sorted(out)


class Downloader:
    """Stahuje přes trvalá spojení (jedno na vlákno); s cache stahuje jen objekty, které ještě nemá.

    Objekty CZPTT se publikují jednou a nikdy nepřepisují, takže cache podle relativní cesty stačí.
    """

    def __init__(self, dest: Path, cache: Path | None):
        self.dest, self.cache = dest, cache
        self.local = threading.local()
        self.cached = 0
        self.lock = threading.Lock()

    def _conn(self, host):
        c = getattr(self.local, "conn", None)
        if c is None or self.local.host != host:
            if c is not None:
                c.close()
            c = http.client.HTTPSConnection(host, timeout=120)
            self.local.conn, self.local.host = c, host
        return c

    def _get(self, url):
        u = urlsplit(url)
        for i in range(1, 6):
            c = self._conn(u.hostname)
            try:
                c.request("GET", u.path, headers={"User-Agent": USER_AGENT})
                r = c.getresponse()
                body = r.read()
                if r.status == 200:
                    return body
                err = f"HTTP {r.status}"
            except (OSError, http.client.HTTPException) as e:
                err = str(e)
                c.close()
                self.local.conn = None
            if i == 5:
                raise SystemExit(f"{url}: {err}")
            time.sleep(i)

    def fetch(self, item):
        rel, url, kind = item
        dest = self.dest / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        cached = self.cache / rel if self.cache else None
        if cached and cached.is_file():
            shutil.copyfile(cached, dest)
            with self.lock:
                self.cached += 1
        else:
            body = self._get(url)
            dest.write_bytes(body)
            if cached:
                cached.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(dest, cached)
        data = dest.read_bytes()
        magic = b"PK\x03\x04" if kind == "annual_zip" else b"\x1f\x8b"
        if not data.startswith(magic):
            if cached:
                cached.unlink(missing_ok=True)
            raise SystemExit(f"{url}: neočekávaný obsah (chybí {'ZIP' if kind == 'annual_zip' else 'gzip'} hlavička)")
        return {"relative_path": rel, "url": url, "kind": kind,
                "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def kadr_catalog(dest: Path):
    """Číselníky KADR (SOAP Správy železnic) → kadr/catalog.json ve tvaru, který čte jrutil-rs."""
    dest.mkdir(parents=True, exist_ok=True)
    resp = {}
    for op in KADR_OPERATIONS:
        params = ("<jenAktualnePlatne>false</jenAktualnePlatne>" if op == "SeznamSpolecnosti"
                  else "<jenAktulnePlatne>false</jenAktulnePlatne>" if op == "SeznamDruhuVlaku" else "")  # sic, překlep je v API
        env = ('<?xml version="1.0" encoding="utf-8"?>'
               '<soap:Envelope xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
               'xmlns:xsd="http://www.w3.org/2001/XMLSchema" xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
               f'<soap:Body><{op} xmlns="http://provoz.szdc.cz/kadr">{params}</{op}></soap:Body></soap:Envelope>').encode()
        resp[op] = read_url(KADR_ENDPOINT, data=env, headers={
            "Content-Type": "text/xml; charset=utf-8", "SOAPAction": f'"http://provoz.szdc.cz/kadr/{op}"'})

    def rows(op):
        out = []
        for el in ElementTree.fromstring(resp[op]).iter():
            v = dict(el.attrib)
            v.update({c.tag.rsplit("}", 1)[-1]: (c.text or "").strip() for c in el if c.text})
            if {"Kod", "EvCisloEU", "KodTAF"} & v.keys():
                out.append(v)
        return out

    def first(v, *names):
        return next((v[n] for n in names if v.get(n)), None)

    def day(v, *names):
        raw = first(v, *names)
        return raw[:10] if raw else None

    catalog = {
        "schema_version": 1,
        "lines": sorted(({"code": v["Kod"], "abbreviation": first(v, "Zkratka"), "name": first(v, "Nazev") or "",
                          "mark": first(v, "Znacka") or v["Kod"], "valid_from": day(v, "PlatnostOd"),
                          "valid_to": day(v, "PlatnostDo")} for v in rows("SeznamLinky")), key=lambda x: x["code"]),
        "companies": sorted(({"code": first(v, "EvCisloEU", "Kod") or "", "name": first(v, "ObchodNazev", "Nazev") or "",
                              "url": first(v, "WWW")} for v in rows("SeznamSpolecnosti")), key=lambda x: x["code"]),
        "ids": sorted(({"code": v["Kod"], "abbreviation": first(v, "Zkratka") or v["Kod"], "name": first(v, "Nazev") or "",
                        "note": first(v, "Poznamka"), "valid_from": day(v, "PlatnostOd"),
                        "valid_to": day(v, "PlatnostDo")} for v in rows("SeznamIDS")), key=lambda x: x["code"]),
        "train_types": sorted(({"code": v["KodTAF"], "abbreviation": first(v, "Zkratka") or v["KodTAF"]}
                               for v in rows("SeznamDruhuVlaku")), key=lambda x: x["code"]),
        "commercial_train_types": sorted(({"code": v["KodTAF"], "abbreviation": first(v, "Kod") or v["KodTAF"]}
                                          for v in rows("SeznamKomercniDruhVlaku")), key=lambda x: x["code"]),
        "central_notes": sorted(({"code": v["Kod"], "name": first(v, "Nazev") or v["Kod"], "text": first(v, "Text"),
                                  "valid_from": day(v, "PlatnostOd"), "valid_to": day(v, "PlatnostDo")}
                                 for v in rows("SeznamPoznamkyKJR")), key=lambda x: x["code"]),
    }
    if not catalog["lines"] or not catalog["companies"]:
        raise SystemExit("KADR: prázdný číselník linek nebo dopravců, změnilo se API?")
    path = dest / "catalog.json"
    path.write_text(json.dumps(catalog, ensure_ascii=False, indent=1), encoding="utf-8")
    log(f"  KADR: {len(catalog['lines'])} linek, {len(catalog['companies'])} dopravců")
    return path


def fetch_czptt(dest: Path, geodata: Path, cache: Path | None):
    year, extend = gvd()
    years = [year, year + 1] if extend else [year]
    inventory = [x for y in years for x in czptt_inventory(y)]
    log(f"CZPTT {years}: {len(inventory)} objektů")
    dl = Downloader(dest, cache)
    records = {}
    # Portál může během stahování přidat zprávy; dokud inventář roste, dostahovat (max. 3 průchody).
    for attempt in range(3):
        todo = [x for x in inventory if x[0] not in records]
        with concurrent.futures.ThreadPoolExecutor(CONNECTIONS) as ex:
            for i, rec in enumerate(ex.map(dl.fetch, todo), 1):
                records[rec["relative_path"]] = rec
                if i % 5000 == 0:
                    log(f"  {i}/{len(todo)} ({dl.cached} z cache)")
        later = [x for y in years for x in czptt_inventory(y)]
        if {x[0] for x in later} <= records.keys():
            break
        inventory = later
    log(f"  staženo {len(records)} objektů, z cache {dl.cached}")
    if cache:   # z cache pryč, co už na portálu není (starší roky, stažené zprávy)
        keep = set(records)
        for p in sorted(cache.rglob("*"), reverse=True):
            rel = p.relative_to(cache).as_posix()
            if p.is_file() and rel not in keep:
                p.unlink()
            elif p.is_dir() and not any(p.iterdir()):
                p.rmdir()

    kadr = kadr_catalog(dest / "kadr")
    sr70 = dest / "sr70" / "SR70.csv"
    sr70.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(geodata / "rail" / "SR70.csv", sr70)
    aux = [{"relative_path": p.relative_to(dest).as_posix(), "bytes": p.stat().st_size,
            "sha256": hashlib.sha256(p.read_bytes()).hexdigest()} for p in (kadr, sr70)]
    manifest = {"schema_version": 1, "timetable_year": year, "source_base_url": CZPTT_BASE,
                "objects": [records[k] for k in sorted(records)], "auxiliary": aux}
    (dest / "sources.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return year, extend


def cmd_fetch(a):
    src = Path(a.out)
    geodata = Path(a.geodata)
    started = datetime.now(PRAGUE)
    log("JDF:")
    for name, url in JDF_EXPORTS.items():
        require_zip(download(url, src / "jdf" / f"{name}.zip"))
    log("Regionální GTFS:")
    for name, url in REGIONAL.items():
        require_zip(download(url, src / "regional" / f"{name}.zip"),
                    ["agency.txt", "routes.txt", "trips.txt", "stops.txt", "stop_times.txt"])
    year, extend = fetch_czptt(src / "czptt", geodata, Path(a.czptt_cache) if a.czptt_cache else None)
    info = {"retrieved_at": started.isoformat(timespec="seconds"), "reference_date": started.date().isoformat(),
            "gvd_year": year, "extend_days": extend, "jdf": JDF_EXPORTS, "regional": REGIONAL,
            "czptt": CZPTT_BASE, "kadr": KADR_ENDPOINT}
    (src / "fetch.json").write_text(json.dumps(info, indent=1), encoding="utf-8")
    log(json.dumps(info))


# ───────── specifikace pro jrutil build ─────────

def toml(v):
    if isinstance(v, int):
        return str(v)
    return json.dumps(Path(v).resolve().as_posix() if isinstance(v, Path) else v, ensure_ascii=False)


def table(header, **entries):
    return [header, *(f"{k} = {toml(v)}" for k, v in entries.items() if v is not None), ""]


def cmd_spec(a):
    src, geo, osm, out = Path(a.sources), Path(a.geodata), Path(a.osm), Path(a.out)
    info = json.loads((src / "fetch.json").read_text(encoding="utf-8"))
    year, extend = info["gvd_year"], info["extend_days"] or None
    shapes = None
    if a.shapes:
        shapes = dict(companion=Path(a.shapes[0]), graph=Path(a.shapes[1]), cache=Path(a.shapes[2]))
    registry = geo / "registry"
    lines = table("[czptt]", snapshot=src / "czptt", osm=osm / "railway-locations.osm.pbf",
                  timetable_year=year, extend_days=extend, output=out / "czptt")
    if shapes:
        lines += table("[czptt.shapes]", **shapes)
    # čísla vlaků IDS JMK jako klíče celostátních vlaků (jrutil-rs OVL-R132)
    lines += table("[[czptt.train_keys]]", profile="ids-jmk", feed=src / "regional" / "ids-jmk.zip")
    lines += table("[jdf]", catalogues=geo / "other", gazetteer=geo / "gazetteer",
                   osm=osm / "jdf-post-candidates.osm.pbf",
                   registry=registry if (registry / "stops.csv").is_file() else None,
                   route_rules=geo / "routes", timetable_year=year, extend_days=extend,
                   reference_date=info["reference_date"], output=out / "jdf",
                   registry_candidates=out / "stop-candidates.csv" if (registry / "stops.csv").is_file() else None)
    for name in JDF_EXPORTS:
        lines += table("[[jdf.exports]]", name=name, archive=src / "jdf" / f"{name}.zip")
    if a.posts:
        lines += table("[jdf.posts]", routing=osm / "jdf-transit-routing-base.osm.pbf", policy=Path(a.posts[0]),
                       reports=out / "posts-reports", cache=Path(a.posts[1]))
    lines += table("[jdf.overlay]", reports=out / "overlay-reports")
    lines += table("[[jdf.overlay.sources]]", profile="pid", feed=src / "regional" / "pid.zip",
                   overrides=geo / "overlay" / "pid-stop-overrides.csv")
    lines += table("[[jdf.overlay.sources]]", profile="ids-jmk", feed=src / "regional" / "ids-jmk.zip")
    if shapes:
        lines += table("[jdf.shapes]", **shapes)
    lines += table("[jdf.filtered]", rules=geo / "filtered-jdf" / "rules-v1.json", output=out / "jdf-filtered")
    sys.stdout.write("\n".join(lines).rstrip("\n") + "\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("gvd")
    f = sub.add_parser("fetch")
    f.add_argument("--out", required=True)
    f.add_argument("--geodata", required=True)
    f.add_argument("--czptt-cache")
    s = sub.add_parser("spec")
    s.add_argument("--sources", required=True)
    s.add_argument("--geodata", required=True)
    s.add_argument("--osm", required=True, help="adresář s railway-locations / jdf-post-candidates / … .osm.pbf")
    s.add_argument("--out", required=True)
    s.add_argument("--shapes", nargs=3, metavar=("COMPANION", "GRAPH", "CACHE"))
    s.add_argument("--posts", nargs=2, metavar=("POLICY", "ROUTING_CACHE"))
    a = ap.parse_args()
    if a.cmd == "gvd":
        year, extend = gvd()
        print(f"GVD_YEAR={year}\nEXTEND_DAYS={extend}")
    elif a.cmd == "fetch":
        cmd_fetch(a)
    else:
        cmd_spec(a)


if __name__ == "__main__":
    main()
