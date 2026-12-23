import io
import os
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from array import array
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastapi import HTTPException, Response, UploadFile
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

# 本物のDBには接続しない（SQLiteのメモリDBを使う）。氏名・住所はすべて架空。コンテナ内で実行する:
#   docker exec activity_app python -m unittest tests.test_visit

os.environ.setdefault("VISIT_DATA_KEY", "c2VjcmV0LWtleS1mb3ItdGVzdHMtb25seS0xMjM0NTY=")   # 試験用の鍵

import visit
import visit_geo
from sqlalchemy import text
from sqlalchemy.dialects import mysql

from database import Base, VisitList, VisitPerson, VisitRoute

ADMIN = SimpleNamespace(username="管理者", is_admin=True, is_editor=False, can_visit=True)
EDITOR = SimpleNamespace(username="編集者", is_admin=False, is_editor=True, can_visit=True)
MEMBER = SimpleNamespace(username="一般", is_admin=False, is_editor=False, can_visit=True)            # 閲覧可の印がある一般の人
OTHER_ADMIN = SimpleNamespace(username="別の管理者", is_admin=True, is_editor=True, can_visit=False)  # 印の無い管理者

LAT0, LON0, STEP = 34.900, 137.190, 0.002   # 上地小学校区の近く


def make_geodata(path, oneway_row=None):
    """5×5の碁盤の目の道路と、架空の町の番地"""
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE addr (town TEXT, num INTEGER, lat REAL, lon REAL, coarse INTEGER, PRIMARY KEY (town, num)) WITHOUT ROWID")
    con.executemany("INSERT INTO addr VALUES (?,?,?,?,?)", [
        ("岡崎市緑丘一丁目", 2, 34.9001, 137.1901, 0), ("岡崎市緑丘一丁目", 5, 34.9021, 137.1921, 0),
        ("岡崎市美合町", 1, 34.91, 137.20, 0), ("岡崎市美合町入込", 10, 34.9041, 137.1961, 0),
        ("岡崎市大和町", 7, 34.93, 137.13, 1)])
    con.execute("""CREATE TABLE edge (u INTEGER, v INTEGER, sec REAL, oneway INTEGER, service INTEGER,
                   minlat REAL, maxlat REAL, minlon REAL, maxlon REAL, geom BLOB)""")

    def add(a, b, oneway=0):
        (r1, c1), (r2, c2) = a, b
        p, q = (LAT0 + r1 * STEP, LON0 + c1 * STEP), (LAT0 + r2 * STEP, LON0 + c2 * STEP)
        geom = array("i", [round(v * 1e6) for v in (*p, *q)]).tobytes()
        con.execute("INSERT INTO edge VALUES (?,?,?,?,0,?,?,?,?,?)",
                    (r1 * 5 + c1, r2 * 5 + c2, visit_geo.distance_m(p, q) / 6, oneway,
                     min(p[0], q[0]), max(p[0], q[0]), min(p[1], q[1]), max(p[1], q[1]), geom))
    for r in range(5):
        for c in range(5):
            if c < 4:
                add((r, c), (r, c + 1), int(r == oneway_row))
            if r < 4:
                add((r, c), (r + 1, c))
    con.commit()
    con.close()


def upload(text, encoding="utf-8-sig", name="名簿.csv"):
    return UploadFile(io.BytesIO(text.encode(encoding)), filename=name)


ROSTER = """氏名,,,,,住所,,,,,,
name,kana,rank,age,memo,zipcode1,address1,address2,address3,address4,address5,tag2
姓名,カナ,ランク,年齢,メモ欄,郵便番号,市区町村,町域,丁目・番地・号,建物名,部屋番号,県議リーフレット
山田一郎,ヤマダ,後援会○,50,"1行目
2行目",444-0000,岡崎市,緑丘,1-2-3,架空荘,101,県議リーフ
鈴木二郎,,後援会△,,,444-0000,岡崎市,緑丘,１丁目２番地８号,,,
佐藤三郎,,後援会△,,,444-0000,岡崎市,美合町入込,10-4,,,
"""


class RosterCsvTests(unittest.TestCase):
    def test_roster_format(self):
        people = visit.parse_roster(ROSTER.encode("utf-8-sig"))
        self.assertEqual([p["name"] for p in people], ["山田一郎", "鈴木二郎", "佐藤三郎"])   # 見出し3行は人に数えない
        self.assertEqual(people[0]["address"], "岡崎市緑丘1-2-3")
        self.assertEqual(people[0]["building"], "架空荘 101")
        self.assertEqual(people[0]["memo"], "1行目\n2行目")
        self.assertEqual(people[0]["tag"], "県議リーフ")

    def test_plain_format_and_shift_jis(self):
        people = visit.parse_roster("住所,お名前\n岡崎市美合町1,田中\n".encode("cp932"))
        self.assertEqual((people[0]["name"], people[0]["address"]), ("田中", "岡崎市美合町1"))

    def test_errors(self):
        for data in (b"PK\x03\x04", "a,b\n1,2\n".encode(), "氏名,住所\n".encode(), b""):
            with self.assertRaises(HTTPException):
                visit.parse_roster(data)


def make_xlsx(sheets):
    """シートの中身（<row>の並び）から、最小限の.xlsxを作る"""
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("xl/workbook.xml", f'<workbook {ns} xmlns:r="{rel}"><sheets>' + "".join(
            f'<sheet name="s{i}" sheetId="{i}" r:id="r{i}"/>' for i in range(len(sheets))) + "</sheets></workbook>")
        zf.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' + "".join(
            f'<Relationship Id="r{i}" Target="worksheets/sheet{i}.xml"/>' for i in range(len(sheets))) + "</Relationships>")
        zf.writestr("xl/styles.xml", f'<styleSheet {ns}><cellXfs><xf numFmtId="0"/><xf numFmtId="56"/></cellXfs></styleSheet>')
        zf.writestr("xl/sharedStrings.xml", f"<sst {ns}><si><t>山田一郎</t><rPh sb=\"0\" eb=\"2\"><t>ヤマダ</t></rPh></si>"
                    "<si><r><t>緑</t></r><r><t>丘</t></r></si></sst>")
        for i, rows in enumerate(sheets):
            zf.writestr(f"xl/worksheets/sheet{i}.xml", f"<worksheet {ns}><sheetData>{rows}</sheetData></worksheet>")
    return buf.getvalue()


class RosterXlsxTests(unittest.TestCase):
    def test_xlsx(self):
        def s(ref, text):
            return f'<c r="{ref}" t="inlineStr"><is><t>{text}</t></is></c>'
        rows = (f'<row r="1">{s("A1", "氏名")}{s("B1", "年齢")}{s("D1", "市区町村")}{s("E1", "町域")}{s("F1", "番地")}</row>'
                f'<row r="2"><c r="A2" t="s"><v>0</v></c><c r="B2"><v>50</v></c>{s("D2", "岡崎市")}<c r="E2" t="s"><v>1</v></c>'
                '<c r="F2" s="1"><v>46299</v></c></row>'          # 10-4 と入力して日付に化けた番地（2026/10/4）
                f'<row r="3">{s("A3", "鈴木二郎")}{s("E3", "美合町")}<c r="F3"><v>12</v></c></row>')
        people = visit.parse_roster(make_xlsx([f'<row r="1">{s("A1", "説明のシート")}</row>', rows]))
        self.assertEqual([(p["name"], p["age"], p["address"]) for p in people],
                         [("山田一郎", "50", "岡崎市緑丘10-4"), ("鈴木二郎", "", "岡崎市美合町12")])   # ふりがなは混ざらない

    def test_bad_files(self):
        empty_zip = io.BytesIO()
        zipfile.ZipFile(empty_zip, "w").close()
        for data in (b"PK\x03\x04broken", empty_zip.getvalue(), b"\xd0\xcf\x11\xe0old", make_xlsx([""])):
            with self.assertRaises(HTTPException) as e:
                visit.parse_roster(data)
            self.assertEqual(e.exception.status_code, 400)


class GeoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "geo.sqlite")

    def tearDown(self):
        self.tmp.cleanup()

    def test_geocoder(self):
        make_geodata(self.path)
        g = visit_geo.Geocoder(self.path)
        same = {g.locate(a) for a in ("岡崎市緑丘1-2-3", "岡崎市緑丘１丁目２番地３号", "岡崎市 緑丘一丁目2－3")}
        self.assertEqual(same, {(34.9001, 137.1901, "exact")})
        self.assertEqual(g.locate("岡崎市美合町字入込10-4")[2], "exact")       # 「字」の有無
        self.assertEqual(g.locate("岡崎市美合町入込12")[2], "near")
        self.assertEqual(g.locate("岡崎市大和町7")[2], "town")                 # 元データが町単位の精度
        self.assertEqual(g.locate("岡崎市美合町知らない小字5")[2], "town")
        self.assertEqual(g.locate("")[2], "none")
        self.assertEqual(g.locate("どこか")[2], "none")
        g.close()

    def test_districts_use_map_data(self):
        d = visit_geo.Districts()
        self.assertIsNone(d.find(35.5, 138.0)[0])
        # 学区データの輪の上の点は、境目の近くと判定される
        name, _, rings = d.polygons[0]
        lon, lat = rings[0][0][:2]
        hits = [d.find(lat + dy, lon + dx) for dy in (-1e-4, 1e-4) for dx in (-1e-4, 1e-4)]
        self.assertIn((name, True), hits)

    def test_order_is_shortest(self):
        # 一直線に並ぶ点は、端から順に回るのが最短
        pos = [5, 1, 9, 3, 7, 0, 8, 2, 6, 4]
        order = visit_geo.best_order([[abs(a - b) for b in pos] for a in pos], 1)
        self.assertIn([pos[i] for i in order], (list(range(10)), list(range(9, -1, -1))))

    def test_order_matches_brute_force_with_one_way_costs(self):
        import itertools
        import random
        rnd = random.Random(1)
        for _ in range(10):
            cost = [[0 if i == j else rnd.randint(1, 50) for j in range(7)] for i in range(7)]
            best = min(visit_geo._path_cost(cost, p) for p in itertools.permutations(range(7)))
            order = visit_geo.best_order(cost, 2)
            self.assertEqual(sorted(order), list(range(7)))
            self.assertLessEqual(visit_geo._path_cost(cost, order), best * 1.1)

    def test_split_courses(self):
        cost = [[abs(a - b) for b in range(10)] for a in range(10)]
        parts = visit_geo.split_courses(cost, list(range(10)), [1, 1, 1, 9, 1, 1, 1, 1, 1, 1], 4)
        self.assertEqual([s for p in parts for s in p], list(range(10)))
        self.assertEqual(parts, [[0, 1, 2], [3], [4, 5, 6], [7, 8, 9]])   # 上限を超える地点は単独のコース

    def test_route_follows_roads_and_one_way(self):
        make_geodata(self.path, oneway_row=0)   # いちばん南の道は東向きの一方通行
        a, b = (LAT0, LON0 + STEP * 0.5), (LAT0, LON0 + STEP * 1.5)
        net = visit_geo.RoadNetwork([a, b], self.path)
        sec_ab, m_ab, line = net.path(0, 1)
        self.assertAlmostEqual(m_ab, visit_geo.distance_m(a, b), delta=2)
        self.assertLess(visit_geo.distance_m(line[0], a), 1)
        self.assertLess(visit_geo.distance_m(line[-1], b), 1)
        self.assertGreater(net.path(1, 0)[1], m_ab * 2)          # 逆向きは回り道になる
        self.assertAlmostEqual(net.matrix()[0][1], sec_ab)


class VisitFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        path = str(Path(self.tmp.name) / "geo.sqlite")
        make_geodata(path)
        real_coder, real_net = visit_geo.Geocoder, visit_geo.RoadNetwork
        for name, fake in (("Geocoder", lambda: real_coder(path)), ("RoadNetwork", lambda stops: real_net(stops, path))):
            patcher = mock.patch.object(visit_geo, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        # 学区は、架空の道路全体を囲む1つだけにする
        patcher = mock.patch.object(visit_geo.Districts, "find",
                                    lambda self, lat, lon, border_m=40: ("試験小学校", False) if 34.89 < lat < 34.92 else (None, False))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine, tables=[Base.metadata.tables[t] for t in ("users", "visit_lists", "visit_people", "visit_routes")])
        self.db = sessionmaker(bind=engine)()
        self.addCleanup(self.db.close)
        self.list_id = visit.import_list(upload(ROSTER), "", EDITOR, self.db)["id"]

    def people(self):
        return visit.get_list(self.list_id, ADMIN, self.db)["people"]

    def test_only_people_with_permission(self):
        for user in (OTHER_ADMIN, SimpleNamespace(username="x", is_admin=False, is_editor=False)):
            with self.assertRaises(HTTPException) as e:
                visit.require_manager(Response(), user)
            self.assertEqual(e.exception.status_code, 403)
        response = Response()
        self.assertIs(visit.require_manager(response, MEMBER), MEMBER)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        # すべてのAPIに権限の確認が付いていること
        for route in visit.router.routes:
            if route.path.startswith("/api/"):
                self.assertIn(visit.require_manager, [d.call for d in route.dependant.dependencies], route.path)

    def test_import_and_route(self):
        self.assertEqual({p["district"] for p in self.people()}, {"試験小学校"})
        route = visit.make_route(self.list_id, visit.RouteRequest(district="試験小学校"), ADMIN, self.db)
        self.assertEqual(len(route["courses"]), 1)
        stops = route["courses"][0]["stops"]
        self.assertEqual(sorted(len(s["people"]) for s in stops), [1, 2])   # 同じ街区の2人は1地点
        self.assertEqual(len(route["courses"][0]["legs"]), 1)
        self.assertGreater(route["courses"][0]["legs"][0]["m"], 100)
        visit.make_route(self.list_id, visit.RouteRequest(district="試験小学校"), ADMIN, self.db)
        self.assertEqual(self.db.query(VisitRoute).count(), 1)              # 作り直しは置き換え

    def test_status_and_only_unvisited(self):
        for p in self.people()[:2]:
            visit.update_person(p["id"], visit.PersonUpdate(status="done"), EDITOR, self.db)
        self.assertEqual(visit.get_lists(ADMIN, self.db)[0]["done"], 2)
        route = visit.make_route(self.list_id, visit.RouteRequest(district="試験小学校", only_unvisited=True), ADMIN, self.db)
        self.assertEqual([s["people"] for s in route["courses"][0]["stops"]], [[self.people()[2]["id"]]])
        p = visit.update_person(self.people()[0]["id"], visit.PersonUpdate(status=""), EDITOR, self.db)
        self.assertIsNone(p["visited_at"])

    def test_moving_a_person_marks_route_stale(self):
        visit.make_route(self.list_id, visit.RouteRequest(district="試験小学校"), ADMIN, self.db)
        p = visit.update_person(self.people()[0]["id"], visit.PersonUpdate(lat=34.95, lon=137.2), ADMIN, self.db)
        self.assertEqual((p["district"], p["geo_level"]), (None, "manual"))
        self.assertTrue(visit.get_list(self.list_id, ADMIN, self.db)["routes"][0]["stale"])

    def test_address_and_position_are_edited_separately(self):
        first = self.people()[0]
        self.assertEqual(first["address_parts"], {"address1": "岡崎市", "address2": "緑丘", "address3": "1-2-3", "address4": "架空荘", "address5": "101"})
        p = visit.update_person(first["id"], visit.PersonUpdate(address_parts={"address3": " 二丁目 5 ", "address5": ""}), EDITOR, self.db)
        self.assertEqual((p["address"], p["building"], p["address_edited"]), ("岡崎市緑丘二丁目 5", "架空荘", True))
        self.assertEqual((p["lat"], p["lon"], p["district"], p["geo_level"]),
                         (first["lat"], first["lon"], first["district"], first["geo_level"]))   # 住所を変えても位置はそのまま
        p = visit.update_person(first["id"], visit.PersonUpdate(lat=34.95, lon=137.2), ADMIN, self.db)
        self.assertEqual((p["address"], p["building"]), ("岡崎市緑丘二丁目 5", "架空荘"))   # 位置を変えても住所はそのまま
        for bad in ({"name": "x"}, {"address1": "", "address2": "", "address3": ""}):
            with self.assertRaises(visit.HTTPException):
                visit.update_person(first["id"], visit.PersonUpdate(address_parts=bad), EDITOR, self.db)
        with self.assertRaises(visit.HTTPException):
            visit.update_person(first["id"], visit.PersonUpdate(address="岡崎市"), EDITOR, self.db)

    def test_list_imported_before_source_rows(self):
        self.db.query(VisitList).update({"source_meta": None})
        self.db.commit()
        first = self.people()[0]
        self.assertIsNone(first["address_parts"])
        p = visit.update_person(first["id"], visit.PersonUpdate(address="  岡崎市 緑丘二丁目  ", building=""), EDITOR, self.db)
        self.assertEqual((p["address"], p["building"], p["address_edited"]), ("岡崎市 緑丘二丁目", None, True))
        with self.assertRaises(visit.HTTPException):
            visit.update_person(first["id"], visit.PersonUpdate(address="   "), EDITOR, self.db)
        data = visit.export_list(self.list_id, "csv", ADMIN, self.db).body.decode("utf-8-sig")
        self.assertTrue(data.startswith("氏名,カナ,ランク"))
        self.assertIn("岡崎市 緑丘二丁目", data)

    def export(self, fmt):
        return visit.export_list(self.list_id, fmt, ADMIN, self.db)

    def test_export_keeps_roster_format(self):
        first = self.people()[0]
        visit.update_person(first["id"], visit.PersonUpdate(address_parts={"address3": "5-6"}), EDITOR, self.db)
        visit.update_person(first["id"], visit.PersonUpdate(status="done", visit_note="=玄関は裏手", reaction="◎", roster_obtained=True), EDITOR, self.db)
        visit.make_route(self.list_id, visit.RouteRequest(district="試験小学校"), ADMIN, self.db)
        res = self.export("csv")
        self.assertEqual(res.headers["cache-control"], "no-store")
        rows = list(visit.csv.reader(io.StringIO(res.body.decode("utf-8-sig"))))
        original = list(visit.csv.reader(io.StringIO(ROSTER)))
        for i in range(2):
            self.assertEqual(rows[i][:12], original[i])                      # 見出しの行は元のまま
        self.assertEqual(rows[2][12:16], ["小学校区", "コース", "回る順", "訪問結果"])
        self.assertEqual(rows[3][:12], original[3][:8] + ["5-6"] + original[3][9:])   # 書き換えた住所が元の列に入る
        self.assertEqual(rows[3][12], "試験小学校")
        self.assertEqual(rows[3][15:18], ["訪問済み", "◎", "取得"])
        self.assertEqual(rows[3][19], "編集者")
        self.assertEqual(rows[4][15:18], ["未訪問", "", ""])
        self.assertIn("'=玄関は裏手", rows[3])                               # 足した列は計算式にならないように
        self.assertEqual(rows[5][8], "10-4")
        # そのまま読み込み直せる（足した列は「その他」に入るだけ）
        again = visit.parse_roster(res.body)
        self.assertEqual([(p["name"], p["address"]) for p in again],
                         [("山田一郎", "岡崎市緑丘5-6"), ("鈴木二郎", "岡崎市緑丘１丁目２番地８号"), ("佐藤三郎", "岡崎市美合町入込10-4")])

    def test_reaction_and_roster(self):
        ids = [p["id"] for p in self.people()]
        visit.update_person(ids[0], visit.PersonUpdate(reaction="レ", roster_obtained=True), EDITOR, self.db)
        p = visit.update_person(ids[1], visit.PersonUpdate(reaction="〇"), EDITOR, self.db)
        self.assertEqual((p["reaction"], p["roster_obtained"]), ("〇", False))
        p = visit.update_person(ids[1], visit.PersonUpdate(reaction=""), EDITOR, self.db)
        self.assertEqual(p["reaction"], "")
        with self.assertRaises(Exception):
            visit.PersonUpdate(reaction="good")
        total = visit.xlsx_reader.read_sheets(self.export("xlsx").body)[1]
        self.assertEqual(total[0][6:], ["◎", "〇", "△", "レ", "×", "名簿"])
        self.assertEqual(total[-1][6:], ["0", "0", "0", "1", "0", "1"])

    def test_export_xlsx_and_shift_jis(self):
        sheets = visit.xlsx_reader.read_sheets(self.export("xlsx").body)
        self.assertEqual(len(sheets), 2)
        self.assertEqual(sheets[0][3][0], "山田一郎")
        self.assertEqual(sheets[0][3][4], "1行目\n2行目")
        self.assertEqual(sheets[1][0][:3], ["小学校区", "人数", "訪問済み"])
        self.assertEqual(sheets[1][-1][:2], ["合計", "3"])
        self.assertEqual([p["name"] for p in visit.parse_roster(self.export("xlsx").body)], ["山田一郎", "鈴木二郎", "佐藤三郎"])
        sjis = visit.import_list(upload(ROSTER, "cp932"), "", EDITOR, self.db)["id"]
        for person, mark in zip(visit.get_list(sjis, ADMIN, self.db)["people"], visit.REACTIONS):
            visit.update_person(person["id"], visit.PersonUpdate(reaction=mark), EDITOR, self.db)
        data = visit.export_list(sjis, "csv", ADMIN, self.db).body
        self.assertTrue(data.decode("cp932").startswith("氏名"))        # 反応の印はどれもShift_JISにある文字

    def test_export_kml(self):
        import xml.etree.ElementTree as ET
        root = ET.fromstring(self.export("kml").body)
        ns = {"k": "http://www.opengis.net/kml/2.2"}
        marks = root.findall(".//k:Placemark", ns)
        self.assertEqual(len(marks), 3)
        self.assertEqual(marks[0].find("k:name", ns).text, "山田一郎")
        lon, lat = map(float, marks[0].find(".//k:coordinates", ns).text.split(","))
        self.assertAlmostEqual(lat, self.people()[0]["lat"], places=5)
        with self.assertRaises(HTTPException):
            self.export("pdf")

    def test_stored_encrypted(self):
        visit.update_person(self.people()[0]["id"], visit.PersonUpdate(visit_note="玄関は裏手"), EDITOR, self.db)
        visit.make_route(self.list_id, visit.RouteRequest(district="試験小学校"), ADMIN, self.db)
        raw = " ".join(str(v) for t in ("visit_lists", "visit_people", "visit_routes")
                       for row in self.db.execute(text(f"SELECT * FROM {t}")) for v in row)
        for secret in ("山田", "緑丘", "架空荘", "444-0000", "玄関", "後援会", "34.90", "137.19", "名簿"):
            self.assertNotIn(secret, raw)
        self.assertIn("試験小学校", raw)                                     # 学区名は絞り込みに使うので暗号化しない
        self.assertEqual(self.people()[0]["name"], "山田一郎")              # 画面には元の文字で返る

    def test_mysql_columns_stay_encrypted(self):
        # MySQL向けの型でも暗号化の処理が外れていないこと（with_variant で型を差し替えると外れる）
        dialect = mysql.dialect()
        for table in (VisitList, VisitPerson, VisitRoute):
            for column in table.__table__.columns:
                if column.name in ("name", "address", "latitude", "courses", "visit_note"):
                    self.assertIsNotNone(column.type.bind_processor(dialect), f"{table.__tablename__}.{column.name}")
        self.assertIn("MEDIUMTEXT", str(VisitRoute.__table__.c.courses.type.dialect_impl(dialect).compile(dialect=dialect)))

    def test_delete(self):
        visit.make_route(self.list_id, visit.RouteRequest(district="試験小学校"), ADMIN, self.db)
        other = SimpleNamespace(username="別の編集者", is_admin=False, is_editor=True, can_visit=True)
        with self.assertRaises(HTTPException):
            visit.delete_list(self.list_id, other, self.db)
        visit.delete_list(self.list_id, EDITOR, self.db)
        self.assertEqual((self.db.query(VisitPerson).count(), self.db.query(VisitRoute).count()), (0, 0))


if __name__ == "__main__":
    unittest.main()
