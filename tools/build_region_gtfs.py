#!/usr/bin/env python3
"""
Zmenší GTFS na oblast: nechá jen spoje, které se dotknou BBOX (celé, se všemi zastávkami),
a k nim jen potřebné zastávky, linky, dopravce a kalendáře. Bez shapes.txt a transfers.txt.
Appka (GtfsImporter) čte přesně tyhle soubory, takže na její straně se nic nemění.

  python build_region_gtfs.py IN.(zip|tar) OUT.zip --lat 50.45 50.85 --lon 13.75 14.40
  python build_region_gtfs.py czptt.tar czptt-region.zip --lat 50.10 51.10 --lon 12.90 14.60
Stejné rozsahy jako BBOX_* / RAIL_BBOX_* v Config.kt.
"""
import argparse, csv, io, math, os, sys, tarfile, tempfile, zipfile
from collections import Counter, defaultdict

# ── zastávky ":unspecified" ──
# jrutil-rs dá spoj na "<zastávka>:unspecified" (souřadnice rodiče), když neumí odhadnout sloupek. Na mapě to
# je druhá ikona vedle skutečného sloupku (např. Ústí n.L.,Hlavní nádraží: linka 85 od Vaňova zvlášť, i když staví
# na stejném místě jako ostatní). Volání se proto přesunou na skutečný sloupek:
#   - sloupky zastávky tvoří jedno místo (do PLACE_M, stejně jako StopMap v appce / stops.js na webu)
#     → nejpoužívanější z nich;
#   - víc míst → sloupek, kde staví stejný proud (předchozí a další zastávka), jinak stejná linka a směr;
#     jen když jeden sloupek jasně převažuje (MAJORITY), jinak volání zůstane, jak je.
UNSPEC = ":unspecified"
PLACE_M = 10.0
MAJORITY = 0.75


def dist_m(a, b):
    k = math.cos(math.radians(a[0]))
    return math.hypot((b[1] - a[1]) * 111320.0 * k, (b[0] - a[0]) * 110540.0)


def trip_groups(rows_iter, ti, keep):
    """stop_times po spojích (jen spoje z keep); řádky jednoho spoje jdou za sebou (jrutil-rs je tak píše), jinak chyba."""
    cur, buf, done = None, [], set()
    for x in rows_iter:
        t = x[ti]
        if t not in keep:
            continue
        if t != cur:
            if buf:
                yield cur, buf
                done.add(cur)
            if t in done:
                raise SystemExit(f"stop_times.txt: řádky spoje {t} nejdou za sebou")
            cur, buf = t, []
        buf.append(x)
    if buf:
        yield cur, buf


def unspecified_remapper(zf, st_header, keep, stop_rows, si_cols, coord, parent):
    """Funkce (trip_id, řádky spoje) → řádky s volání na ":unspecified" přesunutými na sloupek, nebo None
    (feed žádné takové zastávky JDF nemá, třeba vlaky)."""
    posts = defaultdict(list)            # rodič → skutečné sloupky se souřadnicemi
    for x in stop_rows:
        sid = x[si_cols["stop_id"]]
        p = parent.get(sid)
        if p and not sid.endswith(UNSPEC) and sid in coord:
            posts[p].append(sid)
    # jen autobusy a MHD (jdf:); vlaky (czptt:) mají nástupiště podle kolejí a zůstávají, jak jsou
    cand = {parent[s] for s in parent if s.startswith("jdf:") and s.endswith(UNSPEC) and posts.get(parent[s])}
    if not cand:
        return None
    one_place = {p for p in cand if all(dist_m(coord[a], coord[b]) <= PLACE_M for a in posts[p] for b in posts[p])}

    h, r = rows(zf, "trips.txt")
    ti, ri = h.index("trip_id"), h.index("route_id")
    di = h.index("direction_id") if "direction_id" in h else None
    line = {x[ti]: (x[ri], x[di] if di is not None else "") for x in r if x[ti] in keep}

    ti, si, qi = st_header.index("trip_id"), st_header.index("stop_id"), st_header.index("stop_sequence")
    par = lambda s: parent.get(s) or s

    def calls(grp):
        """(řádek, rodič, rodič předchozí, rodič další) v pořadí jízdy."""
        grp = sorted(grp, key=lambda x: int(x[qi]))
        ps = [par(x[si]) for x in grp]
        for k, x in enumerate(grp):
            yield x, ps[k], ps[k - 1] if k else "", ps[k + 1] if k + 1 < len(ps) else ""

    used, stream, by_line = defaultdict(Counter), defaultdict(Counter), defaultdict(Counter)
    _, r = rows(zf, "stop_times.txt")
    for tid, grp in trip_groups(r, ti, keep):
        for x, p, prev, nxt in calls(grp):
            s = x[si]
            if p in cand and not s.endswith(UNSPEC):
                used[p][s] += 1
                stream[(p, prev, nxt)][s] += 1
                by_line[(*line[tid], p)][s] += 1

    def winner(c):
        if not c:
            return None
        (s, n), = c.most_common(1)
        return s if n >= MAJORITY * sum(c.values()) else None

    single = {p: max(posts[p], key=lambda s: (used[p][s], s)) for p in one_place}
    stats = Counter()

    def remap(tid, grp):
        out = []
        for x, p, prev, nxt in calls(grp):
            if x[si].endswith(UNSPEC) and p in cand:
                to = single.get(p) or winner(stream[(p, prev, nxt)]) or winner(by_line[(*line[tid], p)])
                stats["přesunuto" if to else "ponecháno"] += 1
                if to:
                    x = list(x); x[si] = to
            out.append(x)
        return out

    remap.stats = stats
    return remap


def rows(zf, name):
    if name not in zf.namelist():
        return None, iter(())
    f = io.TextIOWrapper(zf.open(name), encoding="utf-8-sig", newline="")
    r = csv.reader(f)
    return next(r), r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src"); ap.add_argument("out")
    ap.add_argument("--lat", nargs=2, type=float, required=True)
    ap.add_argument("--lon", nargs=2, type=float, required=True)
    ap.add_argument("--from-date", help="YYYYMMDD; starší dny a spoje, které už nejedou, se zahodí (výchozí: včera)")
    a = ap.parse_args()
    from datetime import date, timedelta
    from_date = a.from_date or (date.today() - timedelta(days=1)).strftime("%Y%m%d")

    with tempfile.TemporaryDirectory() as tmp:
        src = a.src
        if src.endswith(".tar"):
            with tarfile.open(src) as t:
                m = next(x for x in t.getmembers() if x.name.endswith("gtfs.zip"))
                t.extract(m, tmp); src = os.path.join(tmp, m.name)
        zf = zipfile.ZipFile(src)

        # zastávky v oblasti (vlastní souřadnice, jinak rodič), stejně jako v appce
        h, r = rows(zf, "stops.txt")
        i = {k: n for n, k in enumerate(h)}
        stop_rows, coord, parent = [], {}, {}
        for x in r:
            stop_rows.append(x)
            sid = x[i["stop_id"]]
            parent[sid] = x[i["parent_station"]] if "parent_station" in i else ""
            try: coord[sid] = (float(x[i["stop_lat"]]), float(x[i["stop_lon"]]))
            except ValueError: pass
        def inreg(sid):
            c = coord.get(sid) or coord.get(parent.get(sid, ""))
            return bool(c) and a.lat[0] <= c[0] <= a.lat[1] and a.lon[0] <= c[1] <= a.lon[1]
        region = {s for s in parent if inreg(s)}

        # živé služby: jedou ještě někdy od from_date (rozsah v calendar.txt nebo datum v calendar_dates.txt)
        alive = set()
        h, r = rows(zf, "calendar.txt")
        if h is not None:
            k, e = h.index("service_id"), h.index("end_date")
            alive |= {x[k] for x in r if x[e] >= from_date}
        h, r = rows(zf, "calendar_dates.txt")
        if h is not None:
            k, d, t = h.index("service_id"), h.index("date"), h.index("exception_type")
            alive |= {x[k] for x in r if x[d] >= from_date and x[t] == "1"}

        h, r = rows(zf, "trips.txt"); ti0, sv0 = h.index("trip_id"), h.index("service_id")
        candidate = {x[ti0] for x in r if x[sv0] in alive}

        # 1. průchod: které živé spoje se oblasti dotknou
        h, r = rows(zf, "stop_times.txt")
        ti, si = h.index("trip_id"), h.index("stop_id")
        keep = {x[ti] for x in r if x[ti] in candidate and x[si] in region}

        # 2. průchod: jejich stop_times + použité zastávky
        out = zipfile.ZipFile(a.out, "w", zipfile.ZIP_DEFLATED, compresslevel=9)
        def writer(name, header):
            buf = io.StringIO(); w = csv.writer(buf, lineterminator="\n"); w.writerow(header)
            return buf, w
        remap_unspecified = unspecified_remapper(zf, h, keep, stop_rows, i, coord, parent)
        used_stops = set()
        buf, w = writer("stop_times.txt", h)
        _, r = rows(zf, "stop_times.txt")
        if remap_unspecified is None:
            for x in r:
                if x[ti] in keep:
                    w.writerow(x); used_stops.add(x[si])
        else:
            for tid, grp in trip_groups(r, ti, keep):
                for x in remap_unspecified(tid, grp):
                    w.writerow(x); used_stops.add(x[si])
        out.writestr("stop_times.txt", buf.getvalue())

        # trips
        h, r = rows(zf, "trips.txt"); ti2 = h.index("trip_id"); ri = h.index("route_id"); sv = h.index("service_id")
        buf, w = writer("trips.txt", h)
        routes, services = set(), set()
        for x in r:
            if x[ti2] in keep:
                w.writerow(x); routes.add(x[ri]); services.add(x[sv])
        out.writestr("trips.txt", buf.getvalue())

        # stops (+ rodiče)
        need = set(used_stops)
        for s in list(used_stops):
            if parent.get(s): need.add(parent[s])
        h, r = rows(zf, "stops.txt"); buf, w = writer("stops.txt", h)
        for x in stop_rows:
            if x[i["stop_id"]] in need: w.writerow(x)
        out.writestr("stops.txt", buf.getvalue())

        # routes, agency, calendar, calendar_dates
        h, r = rows(zf, "routes.txt"); ri2 = h.index("route_id"); buf, w = writer("routes.txt", h)
        agencies = set(); ai = h.index("agency_id") if "agency_id" in h else None
        for x in r:
            if x[ri2] in routes:
                w.writerow(x)
                if ai is not None: agencies.add(x[ai])
        out.writestr("routes.txt", buf.getvalue())

        h, r = rows(zf, "agency.txt"); buf, w = writer("agency.txt", h)
        gi = h.index("agency_id") if "agency_id" in h else None
        for x in r:
            if gi is None or x[gi] in agencies: w.writerow(x)
        out.writestr("agency.txt", buf.getvalue())

        for name in ("calendar.txt", "calendar_dates.txt"):
            h, r = rows(zf, name)
            if h is None: continue
            k = h.index("service_id"); buf, w = writer(name, h)
            di = h.index("date") if name == "calendar_dates.txt" else None
            for x in r:
                if x[k] in services and (di is None or x[di] >= from_date): w.writerow(x)
            out.writestr(name, buf.getvalue())
        out.close()
    if remap_unspecified is not None:
        print(f"volání na {UNSPEC}: {dict(remap_unspecified.stats)}", file=sys.stderr)
    print(f"od {from_date}, spojů: {len(keep)}, zastávek: {len(need)}, {os.path.getsize(a.out)//1024} kB", file=sys.stderr)


if __name__ == "__main__":
    main()
