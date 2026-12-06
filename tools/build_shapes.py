#!/usr/bin/env python3
"""build_shapes.py: z jdf.tar (release "feeds", jrutil-rs) vyrobí malý shapes.sqlite s přesnými trasami spojů.

Vstup:  --full      jdf.tar          (obsahuje gtfs.zip s shapes.txt, ~1,1 GB)
        --filtered  jdf-filtered.tar (gtfs.zip, ze kterého appka staví jízdní řády, bez tvarů)
Výstup: --out shapes.sqlite  + --meta shapes.json (verze, počty, sha256)

Schéma:  shape(id, pts BLOB)  a  trip_shape(gid TEXT = GTFS trip_id, shape INTEGER)
pts = zlib( varint(počet) + zigzag-varint delty lat/lon v mikrostupních ), viz ShapeStore.kt.
Tvary se NEořezávají na oblast: uloží se každý tvar, který potřebuje některý spoj
z filtrovaného feedu.
Jen stdlib. Čte po řádcích, paměť v řádu desítek MB.
"""
import argparse, csv, hashlib, io, json, math, os, sqlite3, sys, tarfile, time, zipfile, zlib
from datetime import datetime, timezone
import re
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pid_lines import PID_IDS_CODE, pid_lines_from_tar, route_line


EPS_M = 3.0                           # zjednodušení tvaru (Douglas-Peucker)


_TRIP = re.compile(r"^jdf:trip:([^:]+):(\d{6})(:det)?(?::|$)")


def trip_group(tid):
    m = _TRIP.match(tid)
    return (m.group(1), m.group(2) + (" výluka" if m.group(3) else "")) if m else ("?", "?")


def report_unshaped(wanted, in_full, trip_shape, kept, full_groups, log, top=15):
    reasons = {}
    for t in wanted:
        s = trip_shape.get(t)
        if s is not None and s in kept:
            continue
        reasons[t] = ("není v plném feedu" if t not in in_full
                     else "v plném feedu bez shape_id" if s is None
                     else "tvar chybí v shapes.txt nebo má méně než 2 body")
    log(f"Spojů BEZ tvaru: {len(reasons)} z {len(wanted)}")
    for r, n in Counter(reasons.values()).most_common():
        log(f"  {n:6d}  {r}")
    groups = Counter((*trip_group(t), r) for t, r in reasons.items())
    log("Nejčastější (linka, verze, důvod) + kolik spojů té verze má plný feed:")
    for (line, ver, r), n in groups.most_common(top):
        log(f"  linka {line} verze {ver}: {n} spojů bez tvaru ({r}); plný feed má této verze {full_groups.get((line, ver), 0)}")


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def extract_gtfs(tar_path, dest):
    with tarfile.open(tar_path, "r:") as tf:
        for m in tf:
            if m.isfile() and m.name.endswith("gtfs.zip"):
                with tf.extractfile(m) as src, open(dest, "wb") as out:
                    while chunk := src.read(1 << 20):
                        out.write(chunk)
                return dest
    raise SystemExit(f"{tar_path}: gtfs.zip nenalezen")


def rows(z, name):
    r = csv.reader(io.TextIOWrapper(z.open(name), "utf-8-sig", newline=""))
    ix = {h: i for i, h in enumerate(next(r))}
    return ix, r


def simplify(pts, eps):
    n = len(pts)
    if n < 3:
        return pts
    kx = 111320.0 * math.cos(math.radians(pts[0][0]))
    ky = 110540.0
    xy = [(p[1] * kx, p[0] * ky) for p in pts]
    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    e2 = eps * eps
    while stack:
        a, b = stack.pop()
        ax, ay = xy[a]
        dx, dy = xy[b][0] - ax, xy[b][1] - ay
        l2 = dx * dx + dy * dy
        dmax, idx = 0.0, -1
        for i in range(a + 1, b):
            px, py = xy[i]
            if l2 == 0:
                d2 = (px - ax) ** 2 + (py - ay) ** 2
            else:
                t = ((px - ax) * dx + (py - ay) * dy) / l2
                t = 0.0 if t < 0 else 1.0 if t > 1 else t
                qx, qy = ax + t * dx - px, ay + t * dy - py
                d2 = qx * qx + qy * qy
            if d2 > dmax:
                dmax, idx = d2, i
        if idx >= 0 and dmax > e2:
            keep[idx] = True
            stack.append((a, idx))
            stack.append((idx, b))
    return [p for p, k in zip(pts, keep) if k]


def _varint(n, out):
    while n > 0x7F:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)


def _zz(v):
    return v << 1 if v >= 0 else ((-v) << 1) - 1


def encode(pts):
    out = bytearray()
    _varint(len(pts), out)
    pla = plo = 0
    for la, lo in pts:
        a, o = round(la * 1e6), round(lo * 1e6)
        _varint(_zz(a - pla), out)
        _varint(_zz(o - plo), out)
        pla, plo = a, o
    return zlib.compress(bytes(out), 9)


def decode(blob):
    raw = zlib.decompress(blob)
    p = 0

    def varint():
        nonlocal p
        r = s = 0
        while True:
            b = raw[p]
            p += 1
            r |= (b & 0x7F) << s
            if not b & 0x80:
                return r
            s += 7

    n = varint()
    la = lo = 0
    out = []
    for _ in range(n):
        d = varint(); la += (d >> 1) ^ -(d & 1)
        d = varint(); lo += (d >> 1) ^ -(d & 1)
        out.append((la / 1e6, lo / 1e6))
    return out

def parse_pt(p):
    if isinstance(p, str):
        la, lo = (float(x) for x in p.replace(";", ",").split(","))
    else:
        la, lo = float(p[0]), float(p[1])
    return la, lo


def dist_m(a, b):
    kx = 111320.0 * math.cos(math.radians(a[0]))
    return math.hypot((a[1] - b[1]) * kx, (a[0] - b[0]) * 110540.0)


def load_overrides(path):
    """Vrací (seznam aktivních overrides, sha256 souboru)."""
    if not path or not os.path.exists(path):
        return [], ""
    raw = open(path, "rb").read()
    try:
        data = json.loads(raw.decode("utf-8-sig"))
        ovs = [o for o in data.get("overrides", []) if o.get("enabled", True)]
        for o in ovs:
            if not o.get("match"):
                raise ValueError(f"override bez 'match': {o.get('comment', o)}")
            extra = set(o["match"]) - {"lines", "routes", "trip_ids", "shape_ids"}
            if extra:
                raise ValueError(f"neznámé klíče v match {sorted(extra)}: {o.get('comment', o)}")
            if ("splice" in o) == ("replace" in o):
                raise ValueError(f"override musí mít právě jedno z 'splice'/'replace': {o.get('comment', o)}")
            # neznámý klíč (třeba "via" omylem vedle "splice" místo uvnitř) by se tiše ignoroval => rovná čára
            extra = set(o) - {"comment", "enabled", "match", "splice", "replace", "tolerance_m"}
            if extra:
                raise ValueError(f"neznámé klíče {sorted(extra)} (via patří dovnitř splice): {o.get('comment', o)}")
            if "splice" in o:
                s = o["splice"]
                extra = set(s) - {"from", "to", "via"}
                if extra:
                    raise ValueError(f"neznámé klíče ve splice {sorted(extra)}: {o.get('comment', o)}")
                parse_pt(s["from"]); parse_pt(s["to"])
                [parse_pt(p) for p in s.get("via", [])]
            else:
                if len(o["replace"]) < 2:
                    raise ValueError("replace potřebuje aspoň 2 body")
                [parse_pt(p) for p in o["replace"]]
    except (ValueError, KeyError, TypeError) as e:
        raise SystemExit(f"{path}: neplatný overrides soubor: {e}")
    return ovs, hashlib.sha256(raw).hexdigest()


def _matches(o, tid, sid, line, route):
    m = o["match"]
    conds = []
    if "lines" in m:
        conds.append(line in {str(x) for x in m["lines"]})
    if "routes" in m:
        # šestimístné číslo linky CIS ("595901") nebo celé route_id ("jdf:route:595901")
        conds.append(route in {str(x) for x in m["routes"]} or route_line(route) in {str(x) for x in m["routes"]})
    if "trip_ids" in m:
        conds.append(tid in set(m["trip_ids"]))
    if "shape_ids" in m:
        conds.append(sid in {str(x) for x in m["shape_ids"]})
    return bool(conds) and all(conds)


def _project(pts, p, start=0, min_t=0.0):
    """Nejbližší bod na LOMENÉ ČÁŘE (ne jen na vrcholu): (vzdálenost m, index úsečky, t 0..1, bod).
    Hledá od úsečky `start`; v úsečce `start` jen za parametrem `min_t`."""
    kx = 111320.0 * math.cos(math.radians(p[0]))
    ky = 110540.0
    px, py = p[1] * kx, p[0] * ky
    best = None
    for k in range(start, len(pts) - 1):
        ax, ay = pts[k][1] * kx, pts[k][0] * ky
        dx, dy = pts[k + 1][1] * kx - ax, pts[k + 1][0] * ky - ay
        l2 = dx * dx + dy * dy
        t = 0.0 if l2 == 0 else ((px - ax) * dx + (py - ay) * dy) / l2
        t = max(min_t if k == start else 0.0, min(1.0, t))
        d = math.hypot(ax + t * dx - px, ay + t * dy - py)
        if best is None or d < best[0]:
            q = (pts[k][0] + t * (pts[k + 1][0] - pts[k][0]), pts[k][1] + t * (pts[k + 1][1] - pts[k][1]))
            best = (d, k, t, q)
    return best


def _apply_one(o, pts):
    if "replace" in o:
        # celá trasa nahrazena; směr se otočí podle spoje (stačí zadat jeden směr) a konce původního tvaru
        # musí být u konců náhrady, jinak by "lines": ["901"] přepsalo i jiné 901 po republice
        new = [parse_pt(p) for p in o["replace"]]
        tol = float(o.get("tolerance_m", 500))
        fwd = max(dist_m(pts[0], new[0]), dist_m(pts[-1], new[-1]))
        rev = max(dist_m(pts[0], new[-1]), dist_m(pts[-1], new[0]))
        if min(fwd, rev) > tol:
            return None
        return new if fwd <= rev else new[::-1]
    s = o["splice"]
    tol = float(o.get("tolerance_m", 80))
    frm, to = parse_pt(s["from"]), parse_pt(s["to"])
    via = [parse_pt(p) for p in s.get("via", [])]
    # from/to se přichytí na nejbližší bod na úsečce trasy (ne na nejbližší vrchol:
    # trasa má na rovinkách vrcholy daleko od sebe), odtud vede rovná čára přes via k bodu to
    a = _project(pts, frm)
    if a is None or a[0] > tol:
        return None
    b = _project(pts, to, start=a[1], min_t=a[2])
    if b is None or b[0] > tol or (b[1], b[2]) <= (a[1], a[2]):
        return None
    return pts[:a[1] + 1] + [a[3]] + via + [b[3]] + pts[b[1] + 1:]


def apply_overrides(ovs, kept, trip_shape, trip_line, trip_route):
    groups = {}
    for tid, sid in trip_shape.items():
        if sid not in kept:
            continue
        idxs = tuple(n for n, o in enumerate(ovs)
                     if _matches(o, tid, sid, trip_line.get(tid, ""), trip_route.get(tid, "")))
        if idxs:
            groups.setdefault((sid, idxs), []).append(tid)
    hit = [0] * len(ovs)
    kept, trip_shape = dict(kept), dict(trip_shape)
    orig = dict(kept)
    for (sid, idxs), tids in groups.items():
        pts = orig[sid]
        for n in idxs:
            res = _apply_one(ovs[n], pts)
            if res is not None:
                pts = res
                hit[n] += len(tids)
        if pts is orig[sid]:
            continue
        key = f"{sid}#ovr{'-'.join(map(str, idxs))}"   # fork, ať se nezmění ostatní spoje se stejným tvarem
        kept[key] = pts
        for t in tids:
            trip_shape[t] = key
    for n, o in enumerate(ovs):
        name = o.get("comment", f"#{n}")
        if hit[n]:
            log(f"Override '{name}': použit na {hit[n]} spojů")
        else:
            log(f"VAROVÁNÍ: override '{name}' se nepoužil (nic nesedí, změnilo se číslování nebo jsou body mimo tvar?)")
    return kept, trip_shape


def synthesize_missing_shapes(zf, trip_route, trip_shape, kept, log):
    """Tvar z polohy zastávek pro spoje, které by jinak zůstaly bez trasy.

    Týká se metra a linek s písmenem v čísle (X9, A/B/C, S/R...): v GTFS často nemají shape_id nebo odkazují na
    tvar, který v shapes.txt není, a appka pak trasu nemá z čeho nakreslit (OSRM po silnici pro metro nedává
    smysl). Tvar se sestaví z pořadí zastávek spoje (přímé spojnice) a spoje se stejnou posloupností zastávek
    ho sdílejí. Běžné autobusy a tramvaje (čistě číselné linky) se nemění, ty řeší appka po silnici sama.
    """
    ix, r = rows(zf, "routes.txt")
    rshort, rtype = {}, {}
    for row in r:
        rid = row[ix["route_id"]]
        rshort[rid] = row[ix["route_short_name"]].strip() if "route_short_name" in ix else ""
        rtype[rid] = row[ix["route_type"]].strip() if "route_type" in ix else ""

    def special(rid):
        sn = rshort.get(rid, "")
        rt = rtype.get(rid, "")
        # metro; lanovky (GTFS 5/6/7, rozšířené 1300-1499 a 1700-1799, JDF lanová dráha = 1701)
        cable = rt in ("5", "6", "7") or (rt.isdigit() and (1300 <= int(rt) < 1500 or 1700 <= int(rt) < 1800))
        return rt in ("1", "400", "401", "402") or cable or (sn != "" and not sn.isdigit())

    missing = {t for t, rid in trip_route.items()
               if special(rid) and (t not in trip_shape or trip_shape[t] not in kept)}
    if not missing:
        log("Spoje metra / lanovek / písmenných linek bez tvaru: 0")
        return
    log(f"Spoje metra / lanovek / písmenných linek bez tvaru: {len(missing)}, skládám je ze zastávek")

    ix, r = rows(zf, "stops.txt")
    c_id, c_la, c_lo = ix["stop_id"], ix["stop_lat"], ix["stop_lon"]
    coords = {}
    for row in r:
        try:
            coords[row[c_id]] = (float(row[c_la]), float(row[c_lo]))
        except ValueError:
            pass

    ix, r = rows(zf, "stop_times.txt")
    c_t, c_s, c_q = ix["trip_id"], ix["stop_id"], ix["stop_sequence"]
    acc = {}
    for row in r:
        t = row[c_t]
        if t in missing:
            acc.setdefault(t, []).append((int(row[c_q]), row[c_s]))

    made, by_line, no_stops = {}, Counter(), 0
    for t, seq in acc.items():
        seq.sort()
        sig = tuple(sid for _, sid in seq)
        key = "syn:" + hashlib.sha1("|".join(sig).encode()).hexdigest()[:16]
        if key not in made:
            pts = []
            for sid in sig:
                c = coords.get(sid)
                if c and (not pts or pts[-1] != c):
                    pts.append(c)
            made[key] = pts if len(pts) >= 2 else None
        if made[key] is None:
            no_stops += 1
            continue
        kept[key] = made[key]
        trip_shape[t] = key
        by_line[rshort.get(trip_route[t], "?")] += 1
    log(f"Tvarů ze zastávek: {sum(1 for v in made.values() if v)}, spojů: {sum(by_line.values())}, "
        f"bez použitelných zastávek: {no_stops + len(missing - set(acc))}")
    log("  po linkách: " + ", ".join(f"{ln}={n}" for ln, n in by_line.most_common(20)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--full", required=True)
    ap.add_argument("--filtered", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--meta", required=True)
    ap.add_argument("--upstream", default="")
    ap.add_argument("--prev", help="shapes.json předchozí verze (kontrola, že nový build není podezřele malý)")
    ap.add_argument("--min-ratio", type=float, default=0.9)
    ap.add_argument("--min-trips", type=int, default=1000)
    ap.add_argument("--force", action="store_true",
                help="Přeskočí kontroly počtu spojů před publikováním")
    ap.add_argument("--overrides", default="", help="JSON s ručními úpravami tras")
    ap.add_argument("--pid-ids-code", default=PID_IDS_CODE,
                    help="kód IDS PID v line-snapshot.json; spoje PID (jdf-filtered je vyhazuje) se přidají do tras")
    ap.add_argument("--no-pid", action="store_true", help="nepřidávat spoje PID")
    a = ap.parse_args()
    t0 = time.time()
    work = os.path.dirname(os.path.abspath(a.out))

    log("Rozbaluji gtfs.zip z obou tarů…")
    zf = zipfile.ZipFile(extract_gtfs(a.full, os.path.join(work, "full-gtfs.zip")))
    zl = zipfile.ZipFile(extract_gtfs(a.filtered, os.path.join(work, "filtered-gtfs.zip")))
    if "shapes.txt" not in zf.namelist():
        raise SystemExit("jdf.tar neobsahuje shapes.txt, změnil se formát výstupu jrutil-rs?")

    # 1) spoje, které appka zná (filtrovaný feed)
    ix, r = rows(zl, "trips.txt")
    trip_route = {row[ix["trip_id"]]: row[ix["route_id"]] for row in r}
    wanted = set(trip_route)
    ix, r = rows(zl, "routes.txt")
    short = {row[ix["route_id"]]: row[ix["route_short_name"]] for row in r}
    trip_line = {t: short.get(rid, "") for t, rid in trip_route.items()}
    log(f"Spojů ve filtrovaném feedu: {len(wanted)}")

    # 1b) spoje PID: jdf-filtered je vyhazuje ("už je publikují jiné feedy"), ale appka je potřebuje
    #     (tools/add_pid_lines.py je přidává do jízdních řádů), takže potřebují i tvary
    pid_routes, full_short = set(), {}
    if not a.no_pid:
        pid_lines = pid_lines_from_tar(a.filtered, a.pid_ids_code)
        ix, r = rows(zf, "routes.txt")
        for row in r:
            rid = row[ix["route_id"]]
            full_short[rid] = row[ix["route_short_name"]]
            if route_line(rid) in pid_lines:
                pid_routes.add(rid)
        log(f"Linek PID (line-snapshot.json): {len(pid_lines)}, v plném feedu: {len(pid_routes)}")

    # 2) jejich shape_id z plného feedu
    ix, r = rows(zf, "trips.txt")
    c_t, c_s, c_r = ix["trip_id"], ix["shape_id"], ix["route_id"]
    trip_shape, in_full, full_groups = {}, set(), Counter()
    pid_trips = set()
    for row in r:
        full_groups[trip_group(row[c_t])] += 1
        is_pid = row[c_r] in pid_routes and row[c_t] not in wanted
        if row[c_t] in wanted or is_pid:
            if is_pid:
                pid_trips.add(row[c_t])
                trip_route[row[c_t]] = row[c_r]
            in_full.add(row[c_t])
            if row[c_s]:
                trip_shape[row[c_t]] = row[c_s]
    if pid_trips:
        wanted |= pid_trips
        trip_line.update({t: full_short.get(trip_route[t], "") for t in pid_trips})
        log(f"Spojů PID navíc: {len(pid_trips)} (s tvarem {sum(1 for t in pid_trips if t in trip_shape)})")
    ratio_found = len(trip_shape) / max(1, len(wanted))
    log(f"Z nich s tvarem v plném feedu: {len(trip_shape)} ({ratio_found:.0%})")
    if ratio_found < 0.5:
        raise SystemExit("Většina trip_id se v plném feedu nenašla, změnilo se číslování? Končím.")
    need = set(trip_shape.values())

    # 3) tvary: všechny, které potřebují spoje z filtrovaného feedu (bez ořezu na oblast)
    ix, r = rows(zf, "shapes.txt")
    c_i, c_la, c_lo, c_q = ix["shape_id"], ix["shape_pt_lat"], ix["shape_pt_lon"], ix["shape_pt_sequence"]
    kept, finished = {}, set()
    cur, buf = None, []

    def flush():
        if cur is not None and cur in need and len(buf) >= 2:
            buf.sort(key=lambda x: x[0])
            kept[cur] = [(la, lo) for _, la, lo in buf]

    for row in r:
        sid = row[c_i]
        if sid != cur:
            flush()
            if cur is not None:
                finished.add(cur)
            if sid in finished:
                raise SystemExit(f"shapes.txt není seřazený podle shape_id ({sid} se vrací), končím.")
            cur, buf = sid, []
        if sid not in need:
            continue
        buf.append((int(row[c_q]), float(row[c_la]), float(row[c_lo])))
    flush()
    log(f"Tvarů: {len(kept)}")
    synthesize_missing_shapes(zf, trip_route, trip_shape, kept, log)
    report_unshaped(wanted, in_full, trip_shape, kept, full_groups, log)
    ovs, ov_sha = load_overrides(a.overrides)
    if ovs:
        kept, trip_shape = apply_overrides(ovs, kept, trip_shape, trip_line, trip_route)

    # 4) zjednodušit, zakódovat, uložit
    if os.path.exists(a.out):
        os.remove(a.out)
    db = sqlite3.connect(a.out)
    db.executescript("""
        CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE shape(id INTEGER PRIMARY KEY, pts BLOB NOT NULL);
        CREATE TABLE trip_shape(gid TEXT PRIMARY KEY, shape INTEGER NOT NULL) WITHOUT ROWID;
    """)
    sid_of, pts_in, pts_out = {}, 0, 0
    used = set(trip_shape.values())
    for n, (g, pts) in enumerate(((g, p) for g, p in kept.items() if g in used), 1):
        simple = simplify(pts, EPS_M)
        pts_in += len(pts); pts_out += len(simple)
        db.execute("INSERT INTO shape VALUES(?,?)", (n, encode(simple)))
        sid_of[g] = n
    pairs = [(t, sid_of[s]) for t, s in trip_shape.items() if s in sid_of]
    db.executemany("INSERT INTO trip_shape VALUES(?,?)", pairs)
    built = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    db.executemany("INSERT INTO meta VALUES(?,?)", [
        ("built", built), ("upstream", a.upstream), ("trips", str(len(pairs))), ("shapes", str(len(sid_of)))])
    db.commit()
    db.execute("VACUUM")
    db.close()
    log(f"Body: {pts_in} -> {pts_out}; spojů s trasou: {len(pairs)}; velikost: {os.path.getsize(a.out) / 1e6:.1f} MB")

    # 5) pojistky proti špatnému buildu
    if a.force:
        log("FORCE: kontroly počtu spojů přeskočeny, pokračuji v publikování.")
    else:
        if len(pairs) < a.min_trips:
            raise SystemExit(
                f"Podezřele málo spojů ({len(pairs)} < {a.min_trips}), nepublikuji."
            )

        if a.prev and os.path.exists(a.prev):
            try:
                with open(a.prev, encoding="utf-8") as f:
                    prev = json.load(f)["trips"]

                if len(pairs) < prev * a.min_ratio:
                    raise SystemExit(
                        f"Spojů s trasou {len(pairs)} je méně než "
                        f"{a.min_ratio:.0%} z minula ({prev}), nepublikuji."
                    )
            except (ValueError, KeyError):
                log("prev meta nečitelná, kontrola přeskočena")

    sha = hashlib.sha256(open(a.out, "rb").read()).hexdigest()
    here = os.path.dirname(os.path.abspath(__file__))
    builder = hashlib.sha256(b"".join(open(os.path.join(here, f), "rb").read()
                                      for f in ("build_shapes.py", "pid_lines.py"))).hexdigest()
    json.dump({"schema": 1, "built": built, "upstream": a.upstream, "trips": len(pairs),
            "shapes": len(sid_of), "size": os.path.getsize(a.out), "sha256": sha,
            "overrides": ov_sha, "builder": builder}, open(a.meta, "w"))
    os.remove(os.path.join(work, "full-gtfs.zip"))
    os.remove(os.path.join(work, "filtered-gtfs.zip"))
    log(f"Hotovo za {time.time() - t0:.0f} s")


if __name__ == "__main__":
    main()
