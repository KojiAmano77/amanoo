import asyncio
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote

from fastapi import HTTPException, UploadFile
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

# 本物のDBには接続しない（SQLiteのメモリDBを使う）。auth の import に SECRET_KEY が要るのでコンテナ内で実行する:
#   docker exec activity_app python -m unittest tests.test_poster

import poster
from database import Base, PosterBoard, PosterElection, PosterPhoto

KML = """<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2"><Document><Folder><name>掲示板</name>
<Placemark><name>10 ○○公民館前</name><description>岡崎市○○町1-2</description>
  <Point><coordinates>137.1700,34.9500,0</coordinates></Point></Placemark>
<Placemark><name>２－１ △△公園</name><Point><coordinates>137.1800,34.9600,0</coordinates></Point></Placemark>
<Placemark><name>2-10 □□</name><Point><coordinates>137.1900,34.9700,0</coordinates></Point></Placemark>
<Placemark><name>線</name><LineString><coordinates>137.1,34.9 137.2,34.95</coordinates></LineString></Placemark>
</Folder></Document></kml>""".encode("utf-8")

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 100

MANAGER = SimpleNamespace(id=1, is_admin=False, is_editor=True, is_readonly=False)
MEMBER = SimpleNamespace(id=2, is_admin=False, is_editor=False, is_readonly=False)
ADMIN = SimpleNamespace(id=3, is_admin=True, is_editor=False, is_readonly=False)


def run(coro):
    return asyncio.run(coro)


def upload(data: bytes, name: str) -> UploadFile:
    return UploadFile(file=io.BytesIO(data), filename=name)


class KmlParseTests(unittest.TestCase):
    def test_points_only_with_numbers_sorted_naturally(self):
        boards = poster.parse_kml_boards(KML)
        self.assertEqual([b["number"] for b in boards], ["2-1", "2-10", "10"])
        self.assertEqual(boards[2]["description"], "岡崎市○○町1-2")
        self.assertAlmostEqual(boards[2]["lat"], 34.95)
        self.assertAlmostEqual(boards[2]["lon"], 137.17)

    def test_kmz(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("doc.kml", KML)
        self.assertEqual(len(poster.parse_kml_boards(buf.getvalue())), 3)

    def test_name_without_number_and_duplicates(self):
        kml = b"""<kml xmlns="http://www.opengis.net/kml/2.2"><Document>
        <Placemark><name>Station</name><Point><coordinates>1,2</coordinates></Point></Placemark>
        <Placemark><name>Station</name><Point><coordinates>3,4</coordinates></Point></Placemark>
        </Document></kml>"""
        self.assertEqual(sorted(b["number"] for b in poster.parse_kml_boards(kml)), ["Station", "Station(2)"])

    def test_mymap_columns_are_split_into_fields(self):
        # マイマップの書き出し：説明欄に「列名: 値<br>」が並び、先頭にBOMが付く
        kml = """<kml xmlns="http://www.opengis.net/kml/2.2"><Document><Placemark><name>O155</name>
        <description><![CDATA[﻿投票区: 第22投票区<br>住所: 岡崎市竜美台1丁目1番地<br>ヒント: 正門南植込み<br>回る組: D]]></description>
        <Point><coordinates>137.175,34.938,0</coordinates></Point></Placemark></Document></kml>""".encode("utf-8")
        b = poster.parse_kml_boards(kml)[0]
        self.assertEqual(b["number"], "O155")
        fields = {f["key"]: f["value"] for f in poster.board_fields(b["description"])}
        self.assertEqual(fields, {"投票区": "第22投票区", "住所": "岡崎市竜美台1丁目1番地", "ヒント": "正門南植込み", "回る組": "D"})

    def test_extended_data_is_added_to_fields(self):
        kml = """<kml xmlns="http://www.opengis.net/kml/2.2"><Document><Placemark><name>1</name>
        <description>投票区: 第1投票区</description>
        <ExtendedData><Data name="投票区"><value>第1投票区</value></Data><Data name="ヒント"><value>公園の角</value></Data></ExtendedData>
        <Point><coordinates>137.1,34.9</coordinates></Point></Placemark></Document></kml>""".encode("utf-8")
        b = poster.parse_kml_boards(kml)[0]
        self.assertEqual([(f["key"], f["value"]) for f in poster.board_fields(b["description"])],
                         [("投票区", "第1投票区"), ("ヒント", "公園の角")])   # 重複は足さない

    def test_rejects_entities_and_empty(self):
        with self.assertRaises(HTTPException):
            poster.parse_kml_boards(b'<!DOCTYPE x [<!ENTITY a "b">]><kml/>')
        with self.assertRaises(HTTPException):
            poster.parse_kml_boards(b"<kml><Document/></kml>")


class GroupingTests(unittest.TestCase):
    def test_nearby_points_share_a_group_and_sizes_are_balanced(self):
        # 3つの町（それぞれ10か所、互いに数km離れている）を3グループに分ける
        towns = [(34.90, 137.10), (34.95, 137.20), (35.00, 137.10)]
        points = [(lat + (i % 5) * 0.001, lon + (i // 5) * 0.001) for lat, lon in towns for i in range(10)]
        labels = poster.group_points(points, 3)
        for t in range(3):
            self.assertEqual(len(set(labels[t * 10:(t + 1) * 10])), 1, "同じ町の掲示板は同じ組")
        self.assertEqual(len(set(labels)), 3)

    def test_group_size_cap(self):
        # 1か所に偏った配置でも、1組の数は平均の1.2倍（切り上げ）まで
        points = [(34.9 + i * 0.0001, 137.1) for i in range(40)] + [(35.2, 137.5 + i * 0.001) for i in range(10)]
        labels = poster.group_points(points, 10)
        sizes = [labels.count(g) for g in set(labels)]
        self.assertEqual(sum(sizes), 50)
        self.assertLessEqual(max(sizes), 6)

    def test_fewer_points_than_groups(self):
        self.assertEqual(sorted(poster.group_points([(34.9, 137.1), (34.95, 137.2)], 10)), [0, 1])
        self.assertEqual(poster.group_points([], 10), [])


class PosterFlowTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine, tables=[
            Base.metadata.tables[t] for t in ("users", "poster_elections", "poster_boards", "poster_photos")
        ])
        self.db = sessionmaker(bind=engine)()
        self.tmp = tempfile.TemporaryDirectory()
        poster.PHOTO_DIR = self.tmp.name
        self.election = run(poster.create_election(poster.ElectionCreate(name="市議選"), MANAGER, self.db))
        run(poster.import_boards(self.election["id"], upload(KML, "a.kml"), MANAGER, self.db))
        self.token = self.election["token"]

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def boards(self):
        return run(poster.get_report_data(self.token, self.db))["boards"]

    def send(self, board_id=None, data=JPEG, lat=34.9501, lon=137.1701):
        return run(poster.upload_photo(self.token, upload(data, "p.jpg"), "山田", lat, lon, 5.0, "岡崎市○○町",
                                       board_id, self.db))

    def test_member_cannot_manage(self):
        with self.assertRaises(HTTPException) as ctx:
            run(poster.create_election(poster.ElectionCreate(name="x"), MEMBER, self.db))
        self.assertEqual(ctx.exception.status_code, 403)
        with self.assertRaises(HTTPException):
            run(poster.delete_election(self.election["id"], MANAGER, self.db))  # 削除は管理者のみ

    def test_upload_marks_board_done(self):
        b10 = next(b for b in self.boards() if b["number"] == "10")
        r = self.send(b10["id"])
        self.assertEqual(r["board_number"], "10")
        done = next(b for b in self.boards() if b["number"] == "10")
        self.assertTrue(done["done"])
        self.assertEqual(done["done_by"], "山田")
        photo = self.db.query(PosterPhoto).one()
        self.assertLess(photo.distance_m, 20)
        self.assertTrue((Path(self.tmp.name) / photo.file_name).exists())
        summary = run(poster.list_elections(MEMBER, self.db))["elections"][0]
        self.assertEqual((summary["board_count"], summary["done_count"], summary["unassigned_count"]), (3, 1, 0))
        # 掲示板を選ばずに送った写真は「未仕分け」として数える
        self.send(None)
        summary = run(poster.list_elections(MEMBER, self.db))["elections"][0]
        self.assertEqual((summary["done_count"], summary["unassigned_count"]), (1, 1))

    def test_rejects_bad_token_non_jpeg_other_board_and_closed(self):
        with self.assertRaises(HTTPException) as ctx:
            run(poster.get_report_data("wrong", self.db))
        self.assertEqual(ctx.exception.status_code, 404)
        with self.assertRaises(HTTPException):
            self.send(data=b"\x89PNG....")
        other = run(poster.create_election(poster.ElectionCreate(name="別"), MANAGER, self.db))
        foreign = self.db.query(PosterBoard).first().id
        with self.assertRaises(HTTPException):
            run(poster.upload_photo(other["token"], upload(JPEG, "p.jpg"), "山田", None, None, None, None,
                                    foreign, self.db))
        run(poster.update_election(self.election["id"], poster.ElectionUpdate(is_active=False), MANAGER, self.db))
        with self.assertRaises(HTTPException) as ctx:
            self.send()
        self.assertEqual(ctx.exception.status_code, 403)

    def test_reimport_keeps_boards_with_photos(self):
        b10 = next(b for b in self.boards() if b["number"] == "10")
        self.send(b10["id"])
        only_one = b"""<kml xmlns="http://www.opengis.net/kml/2.2"><Document>
        <Placemark><name>2-1 moved</name><Point><coordinates>137.0,35.0</coordinates></Point></Placemark>
        </Document></kml>"""
        r = run(poster.import_boards(self.election["id"], upload(only_one, "b.kml"), MANAGER, self.db))
        self.assertEqual((r["added"], r["updated"], r["removed"], r["kept"]), (0, 1, 1, 1))
        numbers = {b["number"]: b for b in self.boards()}
        self.assertEqual(set(numbers), {"2-1", "10"})
        self.assertEqual(numbers["2-1"]["name"], "2-1 moved")
        self.assertTrue(numbers["10"]["done"])

    def test_make_groups_and_progress(self):
        with self.assertRaises(HTTPException):
            run(poster.make_groups(self.election["id"], poster.GroupRequest(count=2), MEMBER, self.db))
        summary = run(poster.make_groups(self.election["id"], poster.GroupRequest(count=2), MANAGER, self.db))
        self.assertEqual(sum(g["total"] for g in summary["groups"]), 3)
        boards = self.boards()
        self.assertEqual(boards[0]["group"], 1)   # 番号の若い掲示板を含む組が1組
        self.assertTrue(all(b["group"] in (1, 2) for b in boards))
        self.send(boards[0]["id"])
        summary = run(poster.list_elections(MEMBER, self.db))["elections"][0]
        self.assertEqual(summary["groups"][0]["done"], 1)
        # 手で組を付け替える
        run(poster.set_board_group(boards[2]["id"], poster.BoardGroupUpdate(group=1), MANAGER, self.db))
        self.assertEqual(self.boards()[2]["group"], 1)
        with self.assertRaises(HTTPException):
            run(poster.set_board_group(boards[2]["id"], poster.BoardGroupUpdate(group=2), MEMBER, self.db))
        with self.assertRaises(HTTPException):
            run(poster.set_board_group(boards[2]["id"], poster.BoardGroupUpdate(group=99), MANAGER, self.db))
        # 0 で解除
        summary = run(poster.make_groups(self.election["id"], poster.GroupRequest(count=0), MANAGER, self.db))
        self.assertEqual(summary["groups"], [])
        with self.assertRaises(HTTPException):
            run(poster.make_groups(self.election["id"], poster.GroupRequest(count=21), MANAGER, self.db))

    def test_reassign_and_delete_photo(self):
        boards = self.boards()
        self.send(boards[0]["id"])
        photo = self.db.query(PosterPhoto).one()
        run(poster.reassign_photo(photo.id, poster.PhotoUpdate(board_id=boards[1]["id"]), MANAGER, self.db))
        self.assertEqual([b["done"] for b in self.boards()], [False, True, False])
        run(poster.reassign_photo(photo.id, poster.PhotoUpdate(board_id=None), MANAGER, self.db))
        self.assertFalse(any(b["done"] for b in self.boards()))
        file_path = Path(self.tmp.name) / photo.file_name
        run(poster.delete_photo(photo.id, MANAGER, self.db))
        self.assertFalse(file_path.exists())

    def test_delete_election_removes_everything(self):
        self.send(self.boards()[0]["id"])
        file_path = Path(self.tmp.name) / self.db.query(PosterPhoto).one().file_name
        run(poster.delete_election(self.election["id"], ADMIN, self.db))
        self.assertEqual(self.db.query(PosterElection).count(), 0)
        self.assertEqual(self.db.query(PosterBoard).count(), 0)
        self.assertEqual(self.db.query(PosterPhoto).count(), 0)
        self.assertFalse(file_path.exists())


if __name__ == "__main__":
    unittest.main()


class PosterExportTests(unittest.TestCase):
    """写真の位置で精度を上げたKMZの書き出し"""
    MYMAP = """<kml xmlns="http://www.opengis.net/kml/2.2"><Document>
    <Placemark><name>O155</name><description><![CDATA[\ufeff投票区: 第22投票区<br>住所: 岡崎市竜美台1丁目1番地<br>ヒント: 正門南植込み]]></description>
      <Point><coordinates>137.1750000,34.9380000,0</coordinates></Point></Placemark>
    <Placemark><name>O156</name><description><![CDATA[投票区: 第22投票区<br>住所: 岡崎市竜美台2丁目<br>自由に書いた文]]></description>
      <Point><coordinates>137.1760000,34.9390000,0</coordinates></Point></Placemark>
    <Placemark><name>O157</name><description>投票区: 第23投票区</description>
      <Point><coordinates>137.1770000,34.9400000,0</coordinates></Point></Placemark>
    <Placemark><name>O158</name><description>投票区: 第23投票区</description>
      <Point><coordinates>137.1780000,34.9410000,0</coordinates></Point></Placemark>
    </Document></kml>""".encode("utf-8")

    def setUp(self):
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine, tables=[
            Base.metadata.tables[t] for t in ("users", "poster_elections", "poster_boards", "poster_photos")])
        self.db = sessionmaker(bind=engine)()
        self.tmp = tempfile.TemporaryDirectory()
        poster.PHOTO_DIR = self.tmp.name
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.db.close)
        e = run(poster.create_election(poster.ElectionCreate(name="市議選"), MANAGER, self.db))
        self.eid, self.token = e["id"], e["token"]
        run(poster.import_boards(self.eid, upload(self.MYMAP, "a.kml"), MANAGER, self.db))
        self.ids = {b["number"]: b["id"] for b in run(poster.get_report_data(self.token, self.db))["boards"]}

    def send(self, number, lat, lon, acc):
        run(poster.upload_photo(self.token, upload(JPEG, "p.jpg"), "山田", lat, lon, acc, "岡崎市竜美台1丁目1-5",
                                self.ids[number], self.db))

    def export(self):
        res = run(poster.export_boards(self.eid, MANAGER, self.db))
        with zipfile.ZipFile(io.BytesIO(res.body)) as z:
            return res, z.read("doc.kml")

    def test_photo_position_replaces_and_original_columns_stay(self):
        self.send("O155", 34.9381234, 137.1751234, 25)       # 使う（誤差が小さい方）
        self.send("O155", 34.9389999, 137.1759999, 8)
        self.send("O156", 34.9391000, 137.1761000, 85)       # 誤差が大きいので使わない
        self.send("O157", 34.9800000, 137.2000000, 5)        # 掲示板から離れすぎ（別の掲示板に付けた等）
        with self.assertRaises(HTTPException):
            run(poster.export_boards(self.eid, MEMBER, self.db))
        res, kml = self.export()
        self.assertEqual(res.headers["cache-control"], "no-store")
        self.assertEqual(json.loads(unquote(res.headers["x-export-summary"])),
                         {"total": 4, "updated": 1, "skipped": 2, "no_photo": 1})
        # 書き出したKMZを、そのまま取り込み直せる（マイマップに戻すのと同じ形）
        back = {b["number"]: b for b in poster.parse_kml_boards(kml, "x.kmz")}
        self.assertEqual((round(back["O155"]["lat"], 7), round(back["O155"]["lon"], 7)), (34.9389999, 137.1759999))
        self.assertEqual((back["O156"]["lat"], back["O157"]["lat"], back["O158"]["lat"]), (34.939, 34.94, 34.941))
        f = {x["key"]: x["value"] for x in poster.board_fields(back["O155"]["description"])}
        self.assertEqual((f["投票区"], f["住所"], f["ヒント"]), ("第22投票区", "岡崎市竜美台1丁目1番地", "正門南植込み"))
        self.assertEqual((f["位置"], f["位置の誤差m"], f["元の緯度"], f["撮影した人"], f["写真の枚数"]),
                         ("写真で更新", "8", "34.9380000", "山田", "2"))
        f = {x["key"]: x["value"] for x in poster.board_fields(back["O156"]["description"])}
        self.assertEqual((f["位置"], f["位置を更新しなかった理由"]), ("元のまま", "写真のGPSの誤差が大きい（±85m）"))
        self.assertIn("自由に書いた文", back["O156"]["description"])
        f = {x["key"]: x["value"] for x in poster.board_fields(back["O157"]["description"])}
        self.assertIn("500m以上離れている", f["位置を更新しなかった理由"])
