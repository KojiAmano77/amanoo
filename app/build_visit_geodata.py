"""あいさつ回り（/visit）用の地図データ geodata/okazaki.sqlite を作る

名簿の住所を外部サービスに送らずに、住所→座標の変換と道順の計算をサーバー内で行うためのデータ。
作り直しは年1回程度でよい（新しい道路・町名を反映したいとき）。

元データ:
  1. 街区レベル位置参照情報（国土交通省）  https://nlftp.mlit.go.jp/isj/  の岡崎市（23202）のCSV
  2. 大字・町丁目レベル位置参照情報（同じサイト。1 に無い町を町の中心で補う）
  3. 道路（OpenStreetMap、ODbL）  https://download.geofabrik.de/asia/japan/chubu.html の chubu-latest.osm.pbf から、
     osmium-tool で岡崎市周辺の車道だけを切り出したもの:
       osmium extract -b 137.06,34.80,137.44,35.08 chubu-latest.osm.pbf -o area.osm.pbf
       osmium tags-filter area.osm.pbf w/highway=trunk,trunk_link,primary,primary_link,secondary,secondary_link,tertiary,tertiary_link,unclassified,residential,living_street,service -o roads.osm

使い方: python build_visit_geodata.py roads.osm street/23202_2025.csv town/23202_2025.csv
"""
import csv
import os
import sqlite3
import sys
import xml.etree.ElementTree as ET
from array import array
from collections import Counter

from visit_geo import GEODATA_PATH, distance_m, normalize_address

# 信号待ちや曲がり角も含めた、市街地でのおおよその平均時速
SPEED_KMH = {"trunk": 40, "primary": 35, "secondary": 32, "tertiary": 30, "unclassified": 24,
             "residential": 20, "living_street": 12, "service": 10}


COARSE_SHARED = 15   # これより多くの番地が同じ1点になっていれば、番地の位置ではなく町のおおよその位置とみなす


def build_addresses(con, street_csv, town_csv):
    con.execute("""CREATE TABLE addr (town TEXT, num INTEGER, lat REAL, lon REAL, coarse INTEGER,
                   PRIMARY KEY (town, num)) WITHOUT ROWID""")
    rows = {}
    with open(street_csv, encoding="cp932", newline="") as f:
        for r in csv.DictReader(f):
            if not r["街区符号・地番"].isdigit():
                continue
            key = (normalize_address(r["市区町村名"] + r["大字・丁目名"] + r["小字・通称名"]), int(r["街区符号・地番"]))
            # 同じ番地が複数あるときは、代表の点・最新の点を優先する
            rank = (r["更新前履歴フラグ"] != "1", r["代表フラグ"] == "1")
            if key not in rows or rank > rows[key][0]:
                rows[key] = (rank, float(r["緯度"]), float(r["経度"]))
    shared = Counter((la, lo) for _, la, lo in rows.values())
    records = [(t, n, la, lo, int(shared[(la, lo)] > COARSE_SHARED)) for (t, n), (_, la, lo) in rows.items()]
    towns = {t for t, _ in rows}
    with open(town_csv, encoding="cp932", newline="") as f:
        for r in csv.DictReader(f):
            town = normalize_address(r["市区町村名"] + r["大字町丁目名"])
            if not any(t.startswith(town) for t in towns):
                records.append((town, 0, float(r["緯度"]), float(r["経度"]), 1))
                towns.add(town)
    con.executemany("INSERT INTO addr VALUES (?,?,?,?,?)", records)
    print(f"住所: {len(records)}件")


def _drivable(tags):
    if tags.get("area") == "yes" or tags.get("service") in ("parking_aisle", "driveway", "drive-through", "emergency_access"):
        return False
    access = tags.get("motorcar") or tags.get("motor_vehicle") or tags.get("vehicle") or tags.get("access")
    return access not in ("no", "private", "agricultural", "forestry", "customers", "delivery")


def _read_osm(path):
    """車で通れる道（タグ・節点番号・座標）。ファイルは節点が先、道が後に並んでいる"""
    points, ways = {}, []
    for _, el in ET.iterparse(path):
        if el.tag == "node":
            points[el.get("id")] = (float(el.get("lat")), float(el.get("lon")))
        elif el.tag == "way":
            tags = {t.get("k"): t.get("v") for t in el.findall("tag")}
            nodes = [n.get("ref") for n in el.findall("nd") if n.get("ref") in points]
            if tags.get("highway", "").replace("_link", "") in SPEED_KMH and _drivable(tags) and len(nodes) >= 2:
                ways.append({"tags": tags, "nodes": nodes, "geom": [points[n] for n in nodes]})
        if el.tag in ("node", "way", "relation"):
            el.clear()
    return ways


def build_roads(con, path):
    ways = _read_osm(path)
    used = Counter()
    for w in ways:
        used.update(w["nodes"])
        used.update((w["nodes"][0], w["nodes"][-1]))   # 端は必ず交差点として扱う

    con.execute("""CREATE TABLE edge (u INTEGER, v INTEGER, sec REAL, oneway INTEGER, service INTEGER,
                   minlat REAL, maxlat REAL, minlon REAL, maxlon REAL, geom BLOB)""")
    ids, count = {}, 0
    for w in ways:
        tags = w["tags"]
        kind = tags["highway"].replace("_link", "")
        oneway = tags.get("oneway")
        roundabout = tags.get("junction") in ("roundabout", "circular")
        nodes, geom = w["nodes"], w["geom"]
        if oneway == "-1":
            nodes, geom = nodes[::-1], geom[::-1]
        is_oneway = oneway in ("yes", "true", "1", "-1") or (roundabout and oneway != "no")
        start = 0
        for i in range(1, len(nodes)):
            if used[nodes[i]] < 2:
                continue
            part = geom[start:i + 1]
            length = sum(distance_m(a, b) for a, b in zip(part, part[1:]))
            u, v = (ids.setdefault(n, len(ids)) for n in (nodes[start], nodes[i]))
            start = i
            if length == 0:
                continue
            flat = array("i", [round(c * 1e6) for p in part for c in p])
            if sys.byteorder != "little":
                flat.byteswap()
            lats, lons = [p[0] for p in part], [p[1] for p in part]
            con.execute("INSERT INTO edge VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (u, v, round(length / (SPEED_KMH[kind] / 3.6), 2), int(is_oneway), int(kind == "service"),
                         min(lats), max(lats), min(lons), max(lons), flat.tobytes()))
            count += 1
    con.execute("CREATE INDEX edge_lat ON edge (minlat)")
    print(f"道路: {count}区間")


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    os.makedirs(os.path.dirname(GEODATA_PATH), exist_ok=True)
    tmp = GEODATA_PATH + ".tmp"
    if os.path.exists(tmp):
        os.remove(tmp)
    con = sqlite3.connect(tmp)
    build_addresses(con, sys.argv[2], sys.argv[3])
    build_roads(con, sys.argv[1])
    con.commit()
    con.execute("VACUUM")
    con.close()
    os.replace(tmp, GEODATA_PATH)
    print(f"{GEODATA_PATH} {os.path.getsize(GEODATA_PATH) / 1e6:.1f}MB")
