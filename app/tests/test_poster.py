import asyncio
import io
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace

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

    def test_rejects_entities_and_empty(self):
        with self.assertRaises(HTTPException):
            poster.parse_kml_boards(b'<!DOCTYPE x [<!ENTITY a "b">]><kml/>')
        with self.assertRaises(HTTPException):
            poster.parse_kml_boards(b"<kml><Document/></kml>")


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
