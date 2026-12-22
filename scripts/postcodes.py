#!/usr/bin/env python3
"""Writes <id>.postcodes.json for one map: the area each postal code covers, so
the app can show it on the map when somebody searches for the code.

  {"v": 1, "country": ["PT"], "by": ["OpenStreetMap", ...], "areas": {"3025": {
      "p": "Coimbra",              the town most of its addresses name, if any
      "s": [[[x, y, dx, dy, ...], hole, ...], ...]}}}
                                   polygons; each ring in 1e-5 degrees, the
                                   first point and then the steps between
                                   "by": who the data is from, to be shown

Where OpenStreetMap has the area itself (boundary=postal_code) that is used,
and in the United States the Census Bureau's own areas.
Everywhere else it is worked out from the addresses: every spot belongs to the
code most of its five nearest addresses have, as far out as there are
addresses. A code is left out when its addresses are too few or too scattered
to say where it is, and on a map with addresses for few of its codes only the
drawn areas count, so the app shows no area rather than a wrong one.

Where a full code is one street or one building (Portugal, the Netherlands,
the United Kingdom, Ireland, Canada, Brazil...), the area is that of its first
part: 3025 of 3025-001.

  postcodes.py <id> <extract.osm.pbf> <out.json>

The extract is not read for the United States. Needs osmium, shapely, numpy,
scipy, contourpy and pyshp."""

import collections
import csv
import io
import json
import math
import multiprocessing
import os
import re
import sys
import tarfile
import time
import urllib.error
import urllib.request
import zipfile
from array import array

import contourpy
import numpy as np
import osmium
import shapely
from scipy import ndimage
from scipy.spatial import cKDTree
from shapely.geometry import shape

UK = (r"([A-Z]{1,2}\d[A-Z\d]?)(\d[A-Z]{2})?", r"\1")
# How a country writes its codes, once spaces and dashes are gone, and the
# part an area is made for. Countries not here: the shapes most codes have.
RULES = {
    "PT": (r"(\d{4})(\d{3})?", r"\1"),
    "NL": (r"(\d{4})([A-Z]{2})?", r"\1"),
    "GB": UK, "IM": UK, "GG": UK, "JE": UK,
    "IE": (r"([A-Z]\d{2}|D6W)([A-Z\d]{4})?", r"\1"),
    "CA": (r"([A-Z]\d[A-Z])(\d[A-Z]\d)?", r"\1"),
    "US": (r"(\d{5})(\d{4})?", r"\1"),
    "BR": (r"(\d{5})(\d{3})?", r"\1"),
    "AR": (r"[A-Z]?(\d{4})([A-Z]{3})?", r"\1"),
    "TW": (r"(\d{3})(\d{2,3})?", r"\1"),
    "MT": (r"([A-Z]{3})\d{2,4}", r"\1"),
    "KR": (r"(\d{5})", r"\1"),
    "IN": (r"(\d{6})", r"\1"),
    "CN": (r"(\d{6})", r"\1"),
    "AD": (r"(?:AD)?(\d{3})", r"AD\1"),
    "LU": (r"L?(\d{4})", r"\1"),
}
CHECK = os.environ.get("CHECK")  # also work out the codes with a drawn area, and compare
NEAREST = 5  # addresses asked about each spot
REACH = int(os.environ.get("REACH", 10000))  # metres: gaps up to twice this between addresses are filled
EDGE = 300  # metres kept past the outermost addresses
MIN_POINTS = 12  # places with the code, fewer say too little
MIN_SHARE = 0.7  # of a code's addresses inside its area, and of the area's its own
MIN_CODES = 0.5  # of the codes there are on a map; under this only drawn areas count


def metres_per_unit(y):
    """Metres on the ground per Mercator metre at Mercator y."""
    return 1 / np.cosh(np.asarray(y) / 6378137.0)


def mercator(lon, lat):
    lon, lat = np.asarray(lon, float), np.asarray(lat, float)
    return np.radians(lon) * 6378137.0, np.arctanh(np.sin(np.radians(lat))) * 6378137.0


def degrees(x, y):
    return np.degrees(np.asarray(x) / 6378137.0), np.degrees(np.arctan(np.sinh(np.asarray(y) / 6378137.0)))


def reader(countries):
    """Turns a postal code as written into the code an area is made for."""
    rules = [(re.compile(RULES[c][0]), RULES[c][1]) for c in countries if c in RULES]
    generic = any(c not in RULES for c in countries)
    prefix = re.compile("(?:" + "|".join(countries) + r")(\d{3,})")

    def read(text):
        """(code, True when the whole code was kept)"""
        s = re.sub(r"[\s\-.]", "", re.split(r"[;,/]", text)[0]).upper()
        for rx, to in rules:
            m = rx.fullmatch(s)
            if m:
                code = m.expand(to)
                return code, code == s or not any(m.groups()[1:])
        if generic and re.fullmatch(r"(?=.*\d)[A-Z\d]{3,10}", s):
            m = prefix.fullmatch(s)
            return (m.group(1) if m else s), True
        return None, False

    return read, generic


class Places:
    """Every place with a postal code: where, and which."""

    def __init__(self):
        self.lon, self.lat, self.code = array("d"), array("d"), array("i")
        self.number = {}
        self.towns = collections.defaultdict(collections.Counter)

    def add(self, lon, lat, code, town=""):
        self.lon.append(lon)
        self.lat.append(lat)
        self.code.append(self.number.setdefault(code, len(self.number)))
        if town:
            self.towns[code][town] += 1


def addresses(pbf, read, places):
    """OpenStreetMap's."""
    fp = osmium.FileProcessor(pbf).with_locations().with_filter(osmium.filter.KeyFilter("addr:postcode"))
    for o in fp:
        code, _ = read(o.tags["addr:postcode"])
        if not code:
            continue
        if o.is_node():
            places.add(o.location.lon, o.location.lat, code, o.tags.get("addr:city"))
        elif o.is_way():
            at = [(n.lon, n.lat) for n in o.nodes if n.location.valid()]
            if at:
                places.add(sum(a[0] for a in at) / len(at), sum(a[1] for a in at) / len(at), code, o.tags.get("addr:city"))


def ine_addresses(read, places):
    """Portugal's national address base (Instituto Nacional de Estatistica,
    CC BY 4.0), as the CSV files Central de Dados keeps of it."""
    url = "https://codeload.github.com/centraldedados/enderecos/tar.gz/refs/heads/master"
    with tarfile.open(fileobj=io.BytesIO(fetch(url)), mode="r:gz") as tar:
        for f in tar:
            if not f.name.endswith(".csv"):
                continue
            for row in csv.DictReader(io.StringIO(tar.extractfile(f).read().decode("utf-8", "replace"))):
                code, _ = read(row.get("postcode") or "")
                try:
                    lon, lat = float(row["lon"]), float(row["lat"])
                except (KeyError, TypeError, ValueError):
                    continue
                if code:
                    places.add(lon, lat, code)


def fetch(url):
    """A file from the web, or None when there is no such file."""
    for attempt in range(5):
        try:
            with urllib.request.urlopen(url, timeout=300) as res:
                return res.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if attempt == 4:
                raise
        except OSError:
            if attempt == 4:
                raise
        time.sleep(10 * (attempt + 1))


def geonames(name, area):
    """The rows of one of GeoNames' postal code files (CC BY 4.0) on this map."""
    body = fetch(f"https://download.geonames.org/export/zip/{name}")
    if not body:
        return []
    z = zipfile.ZipFile(io.BytesIO(body))
    text = z.read(next(n for n in z.namelist() if "readme" not in n.lower())).decode()
    rows = [r.split("\t") for r in text.split("\n")]
    rows = [r for r in rows if len(r) > 10 and r[9] and r[10]]
    if not rows:
        return []
    inside = shapely.contains_xy(area, [float(r[10]) for r in rows], [float(r[9]) for r in rows])
    return [r for r, here in zip(rows, inside) if here]


def full_codes(countries, read, area, places):
    """Every full code of the United Kingdom and Canada, a place each: few
    addresses in OpenStreetMap have one there."""
    for c in ("GB", "CA"):
        if c in countries:
            for r in geonames(f"{c}_full.csv.zip", area):
                code, _ = read(r[1])
                if code:
                    places.add(float(r[10]), float(r[9]), code)


def known_codes(countries, read, area):
    """The codes GeoNames lists on this map, to tell how many of them the
    addresses reach, and the towns it names for each. Codes for big companies'
    post (CEDEX) have no area and do not count."""
    towns = collections.defaultdict(collections.Counter)
    for c in countries:
        for r in geonames(f"{c}.zip", area):
            code, _ = read(r[1])
            if code and "CEDEX" not in r[2].upper():
                towns[code][re.sub(r"\s*\(.*", "", r[2])] += 1
    return towns


def census_areas(area):
    """The United States: the Census Bureau's area for each ZIP Code (public
    domain)."""
    import shapefile

    url = "https://www2.census.gov/geo/tiger/GENZ2020/shp/cb_2020_us_zcta520_500k.zip"
    z = zipfile.ZipFile(io.BytesIO(fetch(url)))
    part = lambda end: io.BytesIO(z.read(next(n for n in z.namelist() if n.endswith(end))))
    out = {}
    with shapefile.Reader(shp=part(".shp"), shx=part(".shx"), dbf=part(".dbf")) as f:
        for r in f.iterShapeRecords(bbox=area.bounds):
            g = shapely.make_valid(shape(r.shape.__geo_interface__))
            # On this map by most of it: a state's extract is drawn a little wide.
            if area.intersection(g).area >= 0.5 * g.area:
                out[r.record["ZCTA5CE20"]] = g
    return out


def drawn_areas(pbf, read):
    """The areas OpenStreetMap has itself."""
    out = collections.defaultdict(list)
    wkb = osmium.geom.WKBFactory()
    kind = osmium.filter.TagFilter(("boundary", "postal_code"))
    for o in osmium.FileProcessor(pbf).with_areas(kind).with_filter(kind):
        if not o.is_area():
            continue
        text = o.tags.get("postal_code") or o.tags.get("addr:postcode") or o.tags.get("ref") or ""
        code, whole = read(text)
        if not code or not whole or ";" in text or "," in text:
            continue
        try:
            out[code].append(shapely.make_valid(shapely.from_wkb(wkb.create_multipolygon(o), on_invalid="ignore")))
        except RuntimeError:
            continue
    return {c: shapely.union_all(g) for c, g in out.items()}


def coastline(pbf):
    """The coast, as pairs of points in Mercator metres."""
    a, b = [], []
    kind = osmium.filter.TagFilter(("natural", "coastline"))
    for o in osmium.FileProcessor(pbf).with_locations().with_filter(kind):
        if o.is_way():
            at = [(n.lon, n.lat) for n in o.nodes if n.location.valid()]
            a += at[:-1]
            b += at[1:]
    if not a:
        return np.zeros((0, 4))
    a, b = np.array(a), np.array(b)
    return np.c_[np.stack(mercator(a[:, 0], a[:, 1]), 1), np.stack(mercator(b[:, 0], b[:, 1]), 1)]


def within(area, other):
    """A map that lies inside another (Berlin in Brandenburg, Monaco in
    Provence): everything on it is its own."""
    return shapely.intersection(area, other).area > 0.9 * area.area


def ours(map_id, lon, lat):
    """Which places are this map's own. Geofabrik draws each map a little past
    the border, so a strip of the country next to it is on it too; there a
    place is on the side whose outline is further away."""
    rows = {r["id"]: r for r in json.load(open("build-list.json"))}
    outlines = json.load(open("outlines.json"))
    area = shapely.make_valid(shape(outlines[map_id]))
    abroad = np.zeros(len(lon), bool)
    next_door = np.zeros(len(lon), bool)
    for other in rows[map_id]["neighbours"]:
        o = shapely.make_valid(shape(outlines[other]))
        if within(area, o):
            continue
        shapely.prepare(o)
        inside = np.flatnonzero(shapely.contains_xy(o, lon, lat))
        if not len(inside):
            continue
        p = shapely.points(lon[inside], lat[inside])
        theirs = shapely.distance(p, area.boundary) < shapely.distance(p, o.boundary)
        side = next_door if set(rows[other]["country"]) & set(rows[map_id]["country"]) else abroad
        side[inside[theirs]] = True
    return abroad, next_door


def inside_border(map_id):
    """This map's own country as far as it goes: its outline without the side
    of each strip that is the next country's (see ours), in Mercator metres."""
    rows = {r["id"]: r for r in json.load(open("build-list.json"))}
    outlines = json.load(open("outlines.json"))
    flat = lambda g: shapely.make_valid(shapely.transform(g, lambda p: np.stack(mercator(p[:, 0], np.clip(p[:, 1], -85, 85)), 1)))
    area = flat(shapely.make_valid(shape(outlines[map_id])))
    land = area
    for other in rows[map_id]["neighbours"]:
        if not set(rows[other]["country"]) & set(rows[map_id]["country"]):
            o = flat(shapely.make_valid(shape(outlines[other])))
            if within(area, o):
                continue
            # Half the strip's usual width.
            land = shapely.difference(land, shapely.buffer(o, -600))
    return shapely.simplify(land, 100)


G = {}


def largest_clusters(x, y, scale):
    """Leaves out addresses far from the rest: wrong codes, mostly."""
    link = 6000 / scale
    pairs = cKDTree(np.c_[x, y]).query_pairs(link, output_type="ndarray") if len(x) < 4000 else None
    if pairs is None:
        cx, cy = np.floor(x / link).astype(int), np.floor(y / link).astype(int)
        grid = np.zeros((np.ptp(cx) + 1, np.ptp(cy) + 1), bool)
        grid[cx - cx.min(), cy - cy.min()] = True
        labels, _ = ndimage.label(grid, structure=np.ones((3, 3)))
        label = labels[cx - cx.min(), cy - cy.min()]
    else:
        from scipy.sparse import coo_matrix
        from scipy.sparse.csgraph import connected_components

        m = coo_matrix((np.ones(len(pairs)), (pairs[:, 0], pairs[:, 1])), shape=(len(x), len(x)))
        _, label = connected_components(m, directed=False)
    sizes = np.bincount(label)
    return sizes[label] >= max(3, 0.05 * len(x))


def reached(x, y):
    """How far out there are addresses of any code: the gaps between them, up
    to twice REACH wide, are in, and past the outermost ones nothing is. A
    raster of the whole map: (its left, its bottom, its cell, the cells)."""
    pad = 1.2 * REACH / float(metres_per_unit(max(abs(y.min()), abs(y.max()))))
    x0, x1, y0, y1 = x.min() - pad, x.max() + pad, y.min() - pad, y.max() + pad
    cell = max(150.0, (x1 - x0) / 5000, (y1 - y0) / 5000)
    nx, ny = int((x1 - x0) / cell) + 1, int((y1 - y0) / cell) + 1
    scale = metres_per_unit(y0 + (np.arange(ny) + 0.5) * cell)[:, None].astype(np.float32) * np.float32(cell)
    empty = np.ones((ny, nx), bool)
    empty[((y - y0) / cell).astype(int), ((x - x0) / cell).astype(int)] = False
    near = ndimage.distance_transform_edt(empty).astype(np.float32) * scale <= REACH
    deep = ndimage.distance_transform_edt(near).astype(np.float32) * scale
    return x0, y0, cell, deep >= REACH - EDGE


def spots(x0, x1, y0, y1, cell):
    nx, ny = max(1, int((x1 - x0) / cell) + 1), max(1, int((y1 - y0) / cell) + 1)
    gx, gy = x0 + (np.arange(nx) + 0.5) * cell, y0 + (np.arange(ny) + 0.5) * cell
    return nx, ny, np.stack(np.meshgrid(gx, gy), -1).reshape(-1, 2)


def vote(at, number, scale):
    """Which of these spots the code has: most of the five addresses nearest
    to each, as far out as there are any. Also how far the nearest one is."""
    x, c = G["x"], G["c"]
    d, i = G["tree"].query(at, k=min(NEAREST, len(x)), distance_upper_bound=3 * REACH / scale)
    if d.ndim == 1:
        d, i = d[:, None], i[:, None]
    n = np.append(c, -1)[i]  # a spot with fewer addresses near: -1
    own = (n == number).sum(1)
    # The most of any other code among the five.
    s = np.sort(np.where(n == number, -1, n), axis=1)
    run = np.where(s[:, 0] >= 0, 1, 0)
    best = run.copy()
    for k in range(1, s.shape[1]):
        run = np.where(s[:, k] < 0, 0, np.where(s[:, k] == s[:, k - 1], run + 1, 1))
        best = np.maximum(best, run)
    voted = (own > best) | ((own == best) & (n[:, 0] == number))
    left, bottom, cell, cells = G["reached"]
    row = np.clip(((at[:, 1] - bottom) / cell).astype(int), 0, cells.shape[0] - 1)
    col = np.clip(((at[:, 0] - left) / cell).astype(int), 0, cells.shape[1] - 1)
    return voted & (cells[row, col] | (d[:, 0] * scale <= EDGE)), d[:, 0] * scale


def worked_out(code):
    """(code, polygon in degrees or None, why not)"""
    x, y, c = G["x"], G["y"], G["c"]
    number = G["number"][code]
    mine = G["by_code"][code]
    mx, my = x[mine], y[mine]
    scale = float(metres_per_unit(np.median(my)))
    keep = largest_clusters(mx, my, scale)
    if keep.sum() < MIN_POINTS:
        return code, None, "few"
    kx, ky = mx[keep], my[keep]
    # A rough look first, to see how far it goes.
    pad = REACH / scale
    rough = max(np.ptp(kx) + 2 * pad, np.ptp(ky) + 2 * pad) / 120
    _, _, at = spots(kx.min() - pad, kx.max() + pad, ky.min() - pad, ky.max() + pad, rough)
    has = at[vote(at, number, scale)[0]]
    ex, ey = np.append(has[:, 0], kx), np.append(has[:, 1], ky)
    # Then closely, on that much of the map.
    pad = 1.5 * rough if len(has) else EDGE / scale
    x0, x1, y0, y1 = ex.min() - pad, ex.max() + pad, ey.min() - pad, ey.max() + pad
    cell = max(20 / scale, max(x1 - x0, y1 - y0) / 260)
    nx, ny, at = spots(x0, x1, y0, y1, cell)
    voted, far = (v.reshape(ny, nx) for v in vote(at, number, scale))
    # Not across the sea: only land that some address stands on.
    sea = G["coast"]
    if len(sea):
        near_by = (np.maximum(sea[:, 0], sea[:, 2]) >= x0) & (np.minimum(sea[:, 0], sea[:, 2]) <= x1)
        near_by &= (np.maximum(sea[:, 1], sea[:, 3]) >= y0) & (np.minimum(sea[:, 1], sea[:, 3]) <= y1)
        coast = sea[near_by]
        if len(coast):
            wall = np.zeros((ny, nx), bool)
            steps = np.ceil(np.maximum(abs(coast[:, 2] - coast[:, 0]), abs(coast[:, 3] - coast[:, 1])) / (cell / 2)).astype(int) + 1
            t = np.concatenate([np.linspace(0, 1, n) for n in steps])
            of = np.repeat(np.arange(len(coast)), steps)
            wx = ((coast[of, 0] + (coast[of, 2] - coast[of, 0]) * t - x0) / cell).astype(int)
            wy = ((coast[of, 1] + (coast[of, 3] - coast[of, 1]) * t - y0) / cell).astype(int)
            ok = (wx >= 0) & (wx < nx) & (wy >= 0) & (wy < ny)
            wall[wy[ok], wx[ok]] = True
            land, _ = ndimage.label(~wall)
            a = (x >= x0) & (x < x0 + nx * cell) & (y >= y0) & (y < y0 + ny * cell)
            stood = np.bincount(land[((y[a] - y0) / cell).astype(int), ((x[a] - x0) / cell).astype(int)], minlength=land.max() + 1)
            stood[0] = 0
            voted &= (stood[land] > 0) | (wall & (far < 500))
    if not voted.any():
        return code, None, "scattered"
    soft = ndimage.gaussian_filter(np.pad(voted, 2).astype(float), 1.0)
    px = x0 + (np.arange(-2, nx + 2) + 0.5) * cell
    py = y0 + (np.arange(-2, ny + 2) + 0.5) * cell
    lines = contourpy.contour_generator(px, py, soft, fill_type="OuterOffset").filled(0.5, 9)
    polys = []
    for pts, offs in zip(*lines):
        rings = [pts[a:b] for a, b in zip(offs[:-1], offs[1:])]
        polys.append(shapely.Polygon(rings[0], [r for r in rings[1:] if abs(shapely.Polygon(r).area) > 40 * cell * cell]))
    shapes = shapely.make_valid(shapely.simplify(shapely.MultiPolygon(polys), 0.6 * cell))
    parts = [p for p in shapely.get_parts(shapes) if p.geom_type == "Polygon"]
    if not parts:
        return code, None, "scattered"
    total = sum(p.area for p in parts)
    # Specks go, unless a good share of the addresses is in them.
    tidy = []
    for p in parts:
        shapely.prepare(p)
        if p.area >= 0.02 * total or shapely.contains_xy(p, mx, my).sum() >= 0.03 * len(mx):
            tidy.append(p)
    area = shapely.make_valid(shapely.intersection(shapely.MultiPolygon(tidy), G["land"]))
    if area.is_empty:
        return code, None, "scattered"
    shapely.prepare(area)
    share = shapely.contains_xy(area, mx, my).mean()
    bx0, by0, bx1, by1 = area.bounds
    box = np.flatnonzero((x >= bx0) & (x <= bx1) & (y >= by0) & (y <= by1))
    inside = box[shapely.contains_xy(area, x[box], y[box])]
    pure = (c[inside] == number).mean() if len(inside) else 0
    if share < MIN_SHARE or pure < MIN_SHARE:
        return code, None, "scattered"
    return code, shapely.transform(area, lambda p: np.stack(degrees(p[:, 0], p[:, 1]), 1)), ""


def packed(area):
    out = []
    for p in shapely.get_parts(area):
        if p.geom_type != "Polygon":
            continue
        rings = []
        for r in [p.exterior, *p.interiors]:
            q = np.rint(np.asarray(r.coords)[:-1] * 1e5).astype(int)
            if len(q) < 3:
                continue
            steps = np.diff(q, axis=0, prepend=np.zeros((1, 2), int))
            rings.append(steps.reshape(-1).tolist())
        if rings:
            out.append(rings)
    return out


def main():
    map_id, pbf, out = sys.argv[1:4]
    row = next(r for r in json.load(open("build-list.json")) if r["id"] == map_id)
    outline = shapely.make_valid(shape(json.load(open("outlines.json"))[map_id]))
    shapely.prepare(outline)
    countries = row["country"]
    read, generic = reader(countries)
    places, by = Places(), ["OpenStreetMap"]
    if countries == ["US"]:
        drawn, by = census_areas(outline), ["U.S. Census Bureau"]
    else:
        addresses(pbf, read, places)
        if map_id == "portugal":
            ine_addresses(read, places)
            by.append("INE")
        if {"GB", "CA"} & set(countries):
            full_codes(countries, read, outline, places)
        if "GB" in countries:
            by += ["Royal Mail", "Ordnance Survey"]
        drawn = drawn_areas(pbf, read)
    by.append("GeoNames")
    names = list(places.number)
    lon, lat, c = (np.array(a) for a in (places.lon, places.lat, places.code))
    # One flat or fifty at the same door: one place.
    if len(c):
        _, first = np.unique(np.stack([np.rint(lon * 1e5), np.rint(lat * 1e5), c]), axis=1, return_index=True)
        lon, lat, c = lon[first], lat[first], c[first]
    if generic and len(c):
        # Typing mistakes: codes written like almost no other on this map.
        like = np.unique([re.sub(r"[A-Z]", "A", re.sub(r"\d", "9", n)) for n in names], return_inverse=True)[1]
        often = np.bincount(like[c]) >= 0.05 * len(c)
        keep = often[like[c]]
        lon, lat, c = lon[keep], lat[keep], c[keep]
    by_code, elsewhere = {}, set()
    if len(c):
        abroad, next_door = ours(map_id, lon, lat)
        lon, lat, c, next_door = lon[~abroad], lat[~abroad], c[~abroad], next_door[~abroad]
    if len(c):
        order = np.argsort(c, kind="stable")
        for at in np.split(order, np.flatnonzero(np.diff(c[order])) + 1):
            by_code[names[c[at[0]]]] = at
        elsewhere = {n for n, at in by_code.items() if next_door[at].mean() > 0.5}

    def fits(code, g):
        at = by_code.get(code, [])
        if len(at) < MIN_POINTS:
            return True
        shapely.prepare(g)
        return shapely.contains_xy(g, lon[at], lat[at]).mean() >= 0.5

    areas, why = {}, collections.Counter()
    for code, g in drawn.items():
        if g.area > 0 and code not in elsewhere and fits(code, g):
            areas[code] = shapely.simplify(g, 0.0002)
            why["drawn"] += 1
    towns = known_codes(countries, read, outline)
    seen = {n for n, at in by_code.items() if len(at) >= 3} - elsewhere
    known = set(towns) or seen | set(drawn)
    todo = [n for n in by_code if n not in elsewhere and (n not in areas or CHECK)]
    tried = [n for n in todo if len(by_code[n]) >= MIN_POINTS]
    why["few"] = len(todo) - len(tried)
    # The most codes there could be an area for: not worth working any out
    # when even that is too few.
    enough = len(set(tried) | set(areas)) >= MIN_CODES * len(known)
    if tried and (enough or CHECK):
        x, y = mercator(lon, lat)
        G.update(
            x=x, y=y, c=c, number=places.number, by_code=by_code, tree=cKDTree(np.c_[x, y]),
            coast=coastline(pbf), land=inside_border(map_id), reached=reached(x, y),
        )
        done = {}
        with multiprocessing.get_context("fork").Pool() as pool:
            for code, g, reason in pool.imap_unordered(worked_out, tried, 8):
                if g is None:
                    why[reason] += 1
                elif code in areas:
                    both = shapely.make_valid(areas[code])
                    km2 = both.area * 12364 * math.cos(math.radians(both.centroid.y))
                    shared = g.intersection(both).area
                    print("CHECK", code, len(by_code[code]), round(km2, 1), round(shared / g.union(both).area, 3), round(shared / both.area, 3), round(shared / g.area, 3))
                else:
                    done[code] = g
        enough = len(areas) + len(done) >= MIN_CODES * len(known)
        why["worked out"] = len(done)
        if enough:
            areas.update(done)
    share = len(areas) / len(known) if known else 0
    print(
        f"{map_id}: {len(c)} places, {len(seen)} codes on them, {len(towns)} listed, {len(areas)} areas ({share:.0%}),"
        f" {dict(why)}{'' if enough else ', too few codes: drawn areas only'}",
        file=sys.stderr,
    )
    answer = {}
    for code in sorted(areas):
        s = packed(areas[code])
        if not s:
            continue
        answer[code] = {"s": s}
        # The town its addresses name, or else the one GeoNames does.
        for named in (places.towns.get(code), towns.get(code)):
            town = named.most_common(1) if named else []
            if town and town[0][0] and town[0][1] >= 0.3 * sum(named.values()):
                answer[code]["p"] = town[0][0]
                break
    if answer:
        with open(out, "w") as f:
            json.dump({"v": 1, "country": countries, "by": by, "areas": answer}, f, ensure_ascii=False, separators=(",", ":"))


main()
