"""あいさつ回り（/visit）の計算部分：住所→座標、小学校区の判定、道順

すべてサーバー内のデータ（geodata/okazaki.sqlite と school_districts.geojson）だけで計算する。
名簿の住所や位置を外部の地図サービスに送らないため。データの作り方は build_visit_geodata.py を参照。
"""
import heapq
import json
import math
import os
import random
import re
import sqlite3
import sys
import time
import unicodedata
from array import array
from typing import Dict, List, Optional, Tuple

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
GEODATA_PATH = os.path.join(BASE_DIR, "geodata", "okazaki.sqlite")
DISTRICTS_PATH = os.path.join(BASE_DIR, "frontend", "school_districts.geojson")

Point = Tuple[float, float]   # (緯度, 経度)
M_PER_DEG = 111195.0


def distance_m(a: Point, b: Point) -> float:
    """近い2点の距離（市内の広さなら平面とみなして十分正確）"""
    return math.hypot((a[0] - b[0]) * M_PER_DEG,
                      (a[1] - b[1]) * M_PER_DEG * math.cos(math.radians((a[0] + b[0]) / 2)))


def _project(p: Point, a: Point, b: Point) -> Tuple[float, float]:
    """線分abの上でpに最も近い位置（0〜1）と、そこまでの距離(m)"""
    kx = M_PER_DEG * math.cos(math.radians(p[0]))
    ax, ay = (a[1] - p[1]) * kx, (a[0] - p[0]) * M_PER_DEG
    bx, by = (b[1] - p[1]) * kx, (b[0] - p[0]) * M_PER_DEG
    dx, dy = bx - ax, by - ay
    d2 = dx * dx + dy * dy
    t = 0.0 if d2 == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / d2))
    return t, math.hypot(ax + t * dx, ay + t * dy)


# ---------------------------------------------------------------- 住所 → 座標

_KANJI = "〇一二三四五六七八九"


def _kanji_number(n: int) -> str:
    if n < 10:
        return _KANJI[n]
    return ("" if n // 10 == 1 else _KANJI[n // 10]) + "十" + (_KANJI[n % 10] if n % 10 else "")


def normalize_address(text: str) -> str:
    """全角・半角、ハイフンの種類、「1丁目/一丁目」「ケ/ヶ」「字」の違いをそろえる"""
    s = re.sub(r"\s", "", unicodedata.normalize("NFKC", text or ""))
    s = re.sub(r"(?<=\d)[‐‑‒–—―−ーｰ-](?=\d)", "-", s)
    s = re.sub(r"(\d{1,2})丁目", lambda m: _kanji_number(int(m.group(1))) + "丁目", s)
    s = s.replace("ヶ", "ケ").replace("ノ", "の").replace("之", "の")
    return re.sub(r"(?<=[市町村])(?:大字|字)", "", s)


class Geocoder:
    def __init__(self, path: str = GEODATA_PATH):
        self.con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
        self.towns = {r[0] for r in self.con.execute("SELECT DISTINCT town FROM addr")}

    def close(self):
        self.con.close()

    def _longest_town(self, s: str) -> Optional[str]:
        return next((s[:n] for n in range(len(s), 3, -1) if s[:n] in self.towns), None)

    def locate(self, address: str) -> Tuple[Optional[float], Optional[float], str]:
        """市区町村からの住所を (緯度, 経度, 確かさ) にする。
        exact: 番地・街区まで一致 / near: 同じ町の近い番号 / town: 町の中心 / none: 分からない"""
        s = normalize_address(address)
        # 「緑丘1-2-3」は「緑丘一丁目2-3」のこと
        m = re.match(r"^(\D+)(\d{1,2})-(\d.*)$", s)
        if m and f"{m.group(1)}{_kanji_number(int(m.group(2)))}丁目" in self.towns:
            s = f"{m.group(1)}{_kanji_number(int(m.group(2)))}丁目{m.group(3)}"
        town = self._longest_town(s)
        if town:
            m = re.match(r"\d+", s[len(town):])
            if m:
                num = int(m.group())
                lat, lon, found, coarse = self.con.execute(
                    "SELECT lat, lon, num, coarse FROM addr WHERE town = ? ORDER BY ABS(num - ?), num LIMIT 1", (town, num)).fetchone()
                return lat, lon, "town" if coarse else "exact" if found == num else "near"
            rows = self.con.execute("SELECT lat, lon FROM addr WHERE town = ?", (town,)).fetchall()
        else:
            # 小字などがデータに無い住所：先頭から一致する範囲がいちばん長い町の中心にする
            base = re.match(r"^(.+?[市町村])(.+)$", re.split(r"\d", s)[0])
            if not base:
                return None, None, "none"
            stem = base.group(1) + base.group(2)
            rows = []
            while len(stem) > len(base.group(1)) + 1 and not rows:
                rows = self.con.execute("SELECT lat, lon FROM addr WHERE substr(town, 1, ?) = ?", (len(stem), stem)).fetchall()
                stem = stem[:-1]
            if not rows:
                return None, None, "none"
        # 平均の位置ではなく、平均にいちばん近い実在の番地にする（川や山の中を指さないように）
        mean = (sum(r[0] for r in rows) / len(rows), sum(r[1] for r in rows) / len(rows))
        lat, lon = min(rows, key=lambda r: distance_m(r, mean))
        return lat, lon, "town"


# ---------------------------------------------------------------- 小学校区

class Districts:
    """活動記録マップの「小学校区」と同じデータで、地点がどの学区かを調べる"""

    def __init__(self, path: str = DISTRICTS_PATH):
        with open(path, encoding="utf-8") as f:
            features = json.load(f)["features"]
        self.polygons = []   # (学区名, 外接四角形, 輪のリスト)
        for feature in features:
            geom = feature["geometry"]
            for rings in ([geom["coordinates"]] if geom["type"] == "Polygon" else geom["coordinates"]):
                xs, ys = [c[0] for c in rings[0]], [c[1] for c in rings[0]]
                self.polygons.append((feature["properties"]["A27_007"], (min(xs), min(ys), max(xs), max(ys)), rings))

    @staticmethod
    def _inside(ring, x, y) -> bool:
        inside = False
        x1, y1 = ring[-1][0], ring[-1][1]
        for c in ring:
            x2, y2 = c[0], c[1]
            if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
                inside = not inside
            x1, y1 = x2, y2
        return inside

    def find(self, lat: float, lon: float, border_m: float = 40) -> Tuple[Optional[str], bool]:
        """(学区名, 境目から border_m 以内か)"""
        for name, (x0, y0, x1, y1), rings in self.polygons:
            if not (x0 <= lon <= x1 and y0 <= lat <= y1) or not self._inside(rings[0], lon, lat):
                continue
            if any(self._inside(r, lon, lat) for r in rings[1:]):
                continue
            near = any(_project((lat, lon), (a[1], a[0]), (b[1], b[0]))[1] < border_m
                       for r in rings for a, b in zip(r, r[1:]))
            return name, near
        return None, False


# ---------------------------------------------------------------- 道路

class RoadNetwork:
    """訪問先のまわりの道路だけを読み込み、訪問先どうしの所要時間と道のりを求める。
    一方通行を守る。行き止まりの島（どこからも出入りできない道）は使わない"""

    CELL = 0.002   # 約200m

    def __init__(self, stops: List[Point], path: str = GEODATA_PATH, margin: float = 0.015):
        self.adj: List[list] = []       # 節点 → [(行き先, 秒, 形, 向き)]
        edges = self._load(stops, path, margin)
        if not edges:
            raise ValueError("訪問先の近くに道路データがありません")
        self._attach(stops, edges)

    def _load(self, stops, path, margin):
        lats, lons = [p[0] for p in stops], [p[1] for p in stops]
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT u, v, sec, oneway, service, geom FROM edge WHERE maxlat >= ? AND minlat <= ? AND maxlon >= ? AND minlon <= ?",
                (min(lats) - margin, max(lats) + margin, min(lons) - margin, max(lons) + margin)).fetchall()
        finally:
            con.close()
        ids: Dict[int, int] = {}
        edges = []
        for u, v, sec, oneway, service, blob in rows:
            flat = array("i")
            flat.frombytes(blob)
            if sys.byteorder != "little":
                flat.byteswap()
            geom = [(flat[i] / 1e6, flat[i + 1] / 1e6) for i in range(0, len(flat), 2)]
            edges.append((ids.setdefault(u, len(ids)), ids.setdefault(v, len(ids)), sec, oneway, service, geom))
        keep = self._largest_component(len(ids), edges)
        self.adj = [[] for _ in ids]
        return [e for e in edges if e[0] in keep and e[1] in keep]

    @staticmethod
    def _largest_component(n, edges) -> set:
        """互いに行き来できる節点の、いちばん大きなまとまり"""
        out, back = [[] for _ in range(n)], [[] for _ in range(n)]
        for u, v, _, oneway, _, _ in edges:
            out[u].append(v)
            back[v].append(u)
            if not oneway:
                out[v].append(u)
                back[u].append(v)
        seen, order = [False] * n, []
        for s in range(n):
            if seen[s]:
                continue
            seen[s] = True
            stack = [(s, iter(out[s]))]
            while stack:
                node, it = stack[-1]
                nxt = next((x for x in it if not seen[x]), None)
                if nxt is None:
                    order.append(node)
                    stack.pop()
                else:
                    seen[nxt] = True
                    stack.append((nxt, iter(out[nxt])))
        done, best = [False] * n, set()
        for s in reversed(order):
            if done[s]:
                continue
            done[s] = True
            group, stack = {s}, [s]
            while stack:
                for x in back[stack.pop()]:
                    if not done[x]:
                        done[x] = True
                        group.add(x)
                        stack.append(x)
            if len(group) > len(best):
                best = group
        return best

    def _attach(self, stops, edges):
        """訪問先をいちばん近い道につなぐ（道の途中に節点を足す）"""
        cells: Dict[Tuple[int, int], list] = {}
        for ei, e in enumerate(edges):
            for si, (a, b) in enumerate(zip(e[5], e[5][1:])):
                for cy in range(int(min(a[0], b[0]) / self.CELL), int(max(a[0], b[0]) / self.CELL) + 1):
                    for cx in range(int(min(a[1], b[1]) / self.CELL), int(max(a[1], b[1]) / self.CELL) + 1):
                        cells.setdefault((cy, cx), []).append((ei, si))

        on_edge: Dict[int, list] = {}
        self.stop_nodes = [0] * len(stops)
        for i, p in enumerate(stops):
            cy, cx = int(p[0] / self.CELL), int(p[1] / self.CELL)
            best = None
            for radius in (1, 4, 12):
                near = {s for y in range(cy - radius, cy + radius + 1) for x in range(cx - radius, cx + radius + 1)
                        for s in cells.get((y, x), ())}
                for ei, si in near:
                    geom = edges[ei][5]
                    t, d = _project(p, geom[si], geom[si + 1])
                    score = (d + (15 if edges[ei][4] else 0), ei, si, t)   # 敷地内通路より普通の道を優先
                    if best is None or score < best:
                        best = score
                if best:
                    break
            if best is None:
                raise ValueError("近くに車で通れる道が見つからない訪問先があります")
            _, ei, si, t = best
            on_edge.setdefault(ei, []).append((si, t, i))

        for ei, (u, v, sec, oneway, _, geom) in enumerate(edges):
            if ei not in on_edge:
                self._add(u, v, sec, oneway, geom)
                continue
            total = sum(distance_m(a, b) for a, b in zip(geom, geom[1:])) or 1.0
            node, part, seg = u, [geom[0]], 0
            for si, t, stop in sorted(on_edge[ei]):
                while seg < si:
                    seg += 1
                    part.append(geom[seg])
                a, b = geom[si], geom[si + 1]
                cut = (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)
                part.append(cut)
                self.adj.append([])
                new = len(self.adj) - 1
                self.stop_nodes[stop] = new
                self._add(node, new, sec * self._length(part) / total, oneway, part)
                node, part = new, [cut]
            part += geom[seg + 1:]
            self._add(node, v, sec * self._length(part) / total, oneway, part)

    @staticmethod
    def _length(geom) -> float:
        return sum(distance_m(a, b) for a, b in zip(geom, geom[1:]))

    def _add(self, u, v, sec, oneway, geom):
        self.adj[u].append((v, sec, geom, False))
        if not oneway:
            self.adj[v].append((u, sec, geom, True))

    def _search(self, source: int, targets: set, want_path: bool = False):
        dist, prev, left, settled = {source: 0.0}, {}, set(targets), set()
        heap = [(0.0, source)]
        while heap and left:
            d, u = heapq.heappop(heap)
            if u in settled:
                continue
            settled.add(u)
            left.discard(u)
            for v, sec, geom, reverse in self.adj[u]:
                nd = d + sec
                if nd < dist.get(v, math.inf):
                    dist[v] = nd
                    if want_path:
                        prev[v] = (u, geom, reverse)
                    heapq.heappush(heap, (nd, v))
        return dist, prev

    def matrix(self) -> List[List[float]]:
        targets = set(self.stop_nodes)
        rows = []
        for s in self.stop_nodes:
            dist, _ = self._search(s, targets)
            rows.append([dist.get(t, 1e7) for t in self.stop_nodes])
        return rows

    def path(self, i: int, j: int) -> Tuple[float, float, List[Point]]:
        """訪問先iからjへの (秒, m, 道の形)"""
        source, target = self.stop_nodes[i], self.stop_nodes[j]
        dist, prev = self._search(source, {target}, want_path=True)
        parts, node = [], target
        while node != source:
            node, geom, reverse = prev[node]
            parts.append(geom[::-1] if reverse else geom)
        line: List[Point] = []
        for part in reversed(parts):
            line += part if not line else part[1:]
        return dist[target], self._length(line), line


# ---------------------------------------------------------------- 回る順番

def _path_cost(cost, order) -> float:
    return sum(cost[a][b] for a, b in zip(order, order[1:]))


def _improve(cost, order, deadline) -> List[int]:
    """2-opt（区間を逆向きに）と Or-opt（1〜3か所をまとめて移す）で短くする。始点・終点は自由"""
    n = len(order)

    def link(a, b):   # 列の外側（始点の前・終点の後）は費用0
        return 0.0 if a is None or b is None else cost[a][b]

    improved = True
    while improved and time.monotonic() < deadline:
        improved = False
        # 区間の費用をすぐ引けるよう、行きと帰りの累計を持つ（一方通行で行きと帰りは違う）
        fwd, bwd = [0.0] * n, [0.0] * n
        for i in range(1, n):
            fwd[i] = fwd[i - 1] + cost[order[i - 1]][order[i]]
            bwd[i] = bwd[i - 1] + cost[order[i]][order[i - 1]]
        best_gain, best_order = 1e-6, None
        for i in range(n):
            before = order[i - 1] if i else None
            for j in range(i, n):
                after = order[j + 1] if j + 1 < n else None
                inner = fwd[j] - fwd[i]
                removed = link(before, order[i]) + inner + link(order[j], after)
                if j > i:
                    gain = removed - (link(before, order[j]) + bwd[j] - bwd[i] + link(order[i], after))
                    if gain > best_gain:
                        best_gain, best_order = gain, order[:i] + order[i:j + 1][::-1] + order[j + 1:]
                if j - i > 2 or j - i + 1 == n:
                    continue
                closed = removed - inner - link(before, after)
                rest = order[:i] + order[j + 1:]
                for k in range(len(rest) + 1):
                    if k == i:
                        continue
                    a, b = rest[k - 1] if k else None, rest[k] if k < len(rest) else None
                    for head, tail, inside, rev in ((order[i], order[j], inner, False), (order[j], order[i], bwd[j] - bwd[i], True)):
                        gain = closed + inner - (link(a, head) + inside + link(tail, b) - link(a, b))
                        if gain > best_gain:
                            seg = order[i:j + 1]
                            best_gain, best_order = gain, rest[:k] + (seg[::-1] if rev else seg) + rest[k:]
        if best_order:
            order, improved = best_order, True
    return order


def best_order(cost: List[List[float]], seconds: float = 3.0) -> List[int]:
    """すべての地点を1回ずつ通る、所要時間のなるべく短い順番（始点・終点は自由）"""
    n = len(cost)
    if n <= 2:
        return list(range(n)) if n < 2 or cost[0][1] <= cost[1][0] else [1, 0]
    deadline = time.monotonic() + seconds
    starts = []
    for s in range(n):   # いちばん近い所へ順に進む方法を、全部の始点で試す
        order, left = [s], set(range(n)) - {s}
        while left:
            nxt = min(left, key=lambda x: (cost[order[-1]][x], x))
            order.append(nxt)
            left.remove(nxt)
        starts.append((_path_cost(cost, order), order))
    best = _improve(cost, min(starts)[1], deadline)
    best_cost = _path_cost(cost, best)
    rnd = random.Random(0)
    tries = 0
    while n >= 5 and tries < 30 and time.monotonic() < deadline:   # 順番を少し崩して、よりよい順番を探す
        tries += 1
        a, b, c = sorted(rnd.sample(range(1, n), 3))
        cand = _improve(cost, best[:a] + best[b:c] + best[a:b] + best[c:], deadline)
        c_cost = _path_cost(cost, cand)
        if c_cost < best_cost - 1e-6:
            best, best_cost = cand, c_cost
    return best


def split_courses(cost, order: List[int], weights: List[int], limit: int) -> List[List[int]]:
    """一筆書きの順番を、1コース limit 軒以内に区切る。
    コース数は最小にしたうえで、長い移動の所で切り、軒数もなるべくそろえる。
    1地点だけで limit を超える場合（集合住宅など）は、その地点だけで1コースにする"""
    n = len(order)
    prefix = [0]
    for s in order:
        prefix.append(prefix[-1] + weights[s])
    count, load = 1, 0
    for s in order:
        if load and load + weights[s] > limit:
            count, load = count + 1, 0
        load += weights[s]
    target = prefix[-1] / count
    table = [[math.inf] * (n + 1) for _ in range(count + 1)]
    cut = [[0] * (n + 1) for _ in range(count + 1)]
    table[0][0] = 0.0
    for c in range(1, count + 1):
        for j in range(1, n + 1):
            travel = 0.0
            for i in range(j - 1, -1, -1):   # order[i:j] を1コースにする
                if i < j - 1:
                    travel += cost[order[i]][order[i + 1]]
                load = prefix[j] - prefix[i]
                if load > limit and j - i > 1:
                    break
                value = table[c - 1][i] + travel + 5 * (load - target) ** 2
                if value < table[c][j]:
                    table[c][j], cut[c][j] = value, i
    courses, j = [], n
    for c in range(count, 0, -1):
        i = cut[c][j]
        courses.append(order[i:j])
        j = i
    return courses[::-1]


def plan_courses(stops: List[Point], weights: List[int], limit: int) -> List[dict]:
    """訪問先を回るコースを作る。戻り値はコースごとの {stops: 地点の番号の列, legs: 次の地点までの道のり}"""
    if not stops:
        return []
    net = RoadNetwork(stops)
    cost = net.matrix()
    courses = []
    for part in split_courses(cost, best_order(cost, 6.0), weights, limit):
        sub = [[cost[a][b] for b in part] for a in part]
        order = [part[i] for i in best_order(sub, 1.0)]
        legs = []
        for a, b in zip(order, order[1:]):
            sec, meters, line = net.path(a, b)
            legs.append({"sec": round(sec), "m": round(meters), "line": [[round(p[0], 5), round(p[1], 5)] for p in line]})
        courses.append({"stops": order, "legs": legs})
    return courses
