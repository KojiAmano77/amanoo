"""あいさつ回り（/visit）：名簿（CSV・Excel）を小学校区ごとに分け、車で回る順番を作る

名簿は支援者の個人情報なので、APIはすべて「名簿の閲覧可」（users.can_visit）の人だけが使える。
名簿の中身はデータベースに暗号化して保存する（visit_crypto.py）。
住所→座標と道順の計算は visit_geo.py（サーバー内のデータだけを使い、外部に住所を送らない）。
"""
import csv
import io
import json
import os
import re
import threading
import unicodedata
from datetime import datetime
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

import visit_geo
import xlsx_reader
from auth import get_current_user
from database import User, VisitList, VisitPerson, VisitRoute, get_db

router = APIRouter()

FRONTEND_DIR = os.path.join(os.path.dirname(__file__), "frontend")
MAX_CSV_BYTES = 5 * 1024 * 1024
MAX_PEOPLE = 5000
MAX_STOPS = 250            # 1学区で一度に計算する訪問地点の上限
_route_lock = threading.Lock()   # 計算が重いので、同時に1つだけ行う（サーバーのメモリが1GBのため）


def require_manager(response: Response, current_user: User = Depends(get_current_user)) -> User:
    # 管理者でも、閲覧可の印が無ければ見られない（見られる人を名簿の関係者に絞るため）
    if not getattr(current_user, "can_visit", False):
        raise HTTPException(status_code=403, detail="あいさつ回りの名簿を見る権限がありません")
    response.headers["Cache-Control"] = "no-store"   # 個人情報をブラウザのキャッシュに残さない
    return current_user


# ---------------------------------------------------------------- 名簿の読み込み

# 項目 → 見出しの候補（個人名簿登録用の英字の行と、一般的な日本語の見出し）
COLUMNS = {
    "name": ("name", "氏名", "姓名", "名前", "お名前"),
    "kana": ("kana", "カナ", "フリガナ", "ふりがな", "氏名カナ"),
    "rank": ("rank", "ランク"),
    "age": ("age", "年齢"),
    "memo": ("memo", "メモ欄", "メモ", "備考"),
    "zipcode": ("zipcode1", "zipcode", "郵便番号"),
    "address1": ("address1", "市区町村", "市町村"),
    "address2": ("address2", "町域", "町名"),
    "address3": ("address3", "丁目・番地・号", "番地", "丁目番地号"),
    "address4": ("address4", "建物名", "建物"),
    "address5": ("address5", "部屋番号"),
    "address": ("address", "住所"),
}
REQUIRED = ("name", "address1", "address2")
DEFAULT_CITY = "岡崎市"


def _decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "cp932"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise HTTPException(status_code=400, detail="ファイルを読み取れません。Excel（.xlsx）かUTF-8のCSVを選んでください")


def _match_header(row: List[str]) -> Dict[str, int]:
    cells = [unicodedata.normalize("NFKC", c).strip().lower() for c in row]
    return {key: cells.index(alias) for key, aliases in COLUMNS.items()
            for alias in [next((a for a in map(str.lower, aliases) if a in cells), None)] if alias is not None}


def _read_tables(data: bytes) -> List[List[List[str]]]:
    """CSVなら1つ、Excelならシートの数だけの表にする"""
    if data[:2] == b"PK":
        try:
            return xlsx_reader.read_sheets(data)
        except xlsx_reader.XlsxError as e:
            raise HTTPException(status_code=400, detail=str(e))
    if data[:4] == b"\xd0\xcf\x11\xe0":   # 古い .xls と、パスワード付きの .xlsx
        raise HTTPException(status_code=400, detail="古い形式（.xls）かパスワード付きのExcelファイルです。パスワードなしの .xlsx で保存し直してください")
    try:
        return [list(csv.reader(io.StringIO(_decode(data))))]
    except csv.Error:
        raise HTTPException(status_code=400, detail="CSVファイルとして読み込めません")


def _find_header(rows: List[List[str]]):
    """見出しを先頭5行から探す（名簿登録用の様式は見出しが3行ある）。戻り値は (項目→列番号, 本文の始まる行)"""
    header, start = {}, 0
    for i, row in enumerate(rows[:5]):
        found = _match_header(row)
        usable = "name" in found and ("address" in found or all(k in found for k in REQUIRED))
        if usable and len(found) >= len(header):
            header, start = found, i + 1
    return header, start


def parse_roster(data: bytes) -> List[dict]:
    """名簿（CSV・Excel）を1人ずつの辞書にする。Excelは、名簿の見出しがある最初のシートを使う"""
    header, start, rows = {}, 0, []
    for rows in _read_tables(data):
        header, start = _find_header(rows)
        if header:
            break
    if not header:
        raise HTTPException(status_code=400, detail="見出しが見つかりません。「氏名」と「住所」（または市区町村・町域・番地）の列が必要です")

    known = set(header.values())
    people = []
    for row in rows[start:]:
        def get(key):
            i = header.get(key)
            return row[i].strip() if i is not None and i < len(row) else ""
        name = get("name")
        if not name:
            continue
        if "address1" in header:
            town = get("address2")
            # Excelが「10-4」を日付（2026/10/4）に変えてしまった番地は、元に戻す
            block = re.sub(r"^\d{4}/(\d{1,2})/(\d{1,2})$", r"\1-\2", get("address3"))
            address = (get("address1") or (DEFAULT_CITY if town else "")) + town + block
        else:
            address = get("address")
        # 様式に無い列（県議リーフレットなど）も、値があれば残す
        extra = [row[i].strip() for i in range(len(row)) if i not in known and row[i].strip()]
        people.append({
            "name": name[:100], "kana": get("kana")[:100], "rank": get("rank")[:50], "age": get("age")[:20],
            "memo": get("memo"), "zipcode": get("zipcode")[:20], "address": address[:255],
            "building": " ".join(v for v in (get("address4"), get("address5")) if v)[:255],
            "tag": " / ".join(extra)[:255],
        })
    if not people:
        raise HTTPException(status_code=400, detail="名簿に1人も入っていません")
    if len(people) > MAX_PEOPLE:
        raise HTTPException(status_code=400, detail=f"一度に読み込めるのは{MAX_PEOPLE}人までです")
    return people


def locate_people(people: List[dict]) -> None:
    """住所から座標と小学校区を求めて、各人の辞書に書き足す"""
    districts = visit_geo.Districts()
    geocoder = visit_geo.Geocoder()
    try:
        for p in people:
            address = p["address"]
            if address and not any(c in address[:8] for c in "市町村"):
                address = DEFAULT_CITY + address
            address = address.removeprefix("愛知県")
            p["lat"], p["lon"], p["geo_level"] = geocoder.locate(address)
            p["district"], p["near_border"] = (None, False) if p["lat"] is None else districts.find(p["lat"], p["lon"])
    finally:
        geocoder.close()


# ---------------------------------------------------------------- 画面

@router.get("/visit")
async def visit_page():
    return FileResponse(os.path.join(FRONTEND_DIR, "visit.html"))


# ---------------------------------------------------------------- API

class PersonUpdate(BaseModel):
    status: Optional[str] = Field(default=None, pattern="^(|done|absent)$")
    visit_note: Optional[str] = Field(default=None, max_length=1000)
    lat: Optional[float] = Field(default=None, ge=20, le=46)
    lon: Optional[float] = Field(default=None, ge=122, le=154)


class RouteRequest(BaseModel):
    district: str
    per_course: int = Field(default=25, ge=3, le=200)
    only_unvisited: bool = False


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() + "Z" if dt else None


def _get_list(db: Session, list_id: int) -> VisitList:
    found = db.query(VisitList).filter(VisitList.id == list_id).first()
    if not found:
        raise HTTPException(status_code=404, detail="名簿が見つかりません")
    return found


def _person_dict(p: VisitPerson) -> dict:
    return {
        "id": p.id, "name": p.name, "kana": p.kana, "rank": p.rank, "age": p.age, "memo": p.memo, "tag": p.tag,
        "zipcode": p.zipcode, "address": p.address, "building": p.building,
        "lat": p.latitude, "lon": p.longitude, "geo_level": p.geo_level,
        "district": p.district, "near_border": p.near_border,
        "status": p.status, "visit_note": p.visit_note, "visited_at": _iso(p.visited_at), "visited_by": p.visited_by,
    }


def _route_dict(r: VisitRoute) -> dict:
    return {"district": r.district, "per_course": r.per_course, "stale": r.stale,
            "created_at": _iso(r.created_at), "courses": json.loads(r.courses)}


@router.get("/api/visit/lists")
def get_lists(user: User = Depends(require_manager), db: Session = Depends(get_db)):
    result = []
    for v in db.query(VisitList).order_by(VisitList.created_at.desc(), VisitList.id.desc()):
        people = db.query(VisitPerson).filter(VisitPerson.list_id == v.id)
        result.append({"id": v.id, "name": v.name, "created_by": v.created_by, "created_at": _iso(v.created_at),
                       "total": people.count(), "done": people.filter(VisitPerson.status == "done").count(),
                       "can_delete": bool(user.is_admin or v.created_by == user.username)})
    return result


@router.post("/api/visit/lists", status_code=201)
def import_list(file: UploadFile = File(...), name: str = Form(""),
                user: User = Depends(require_manager), db: Session = Depends(get_db)):
    data = file.file.read(MAX_CSV_BYTES + 1)
    if len(data) > MAX_CSV_BYTES:
        raise HTTPException(status_code=400, detail="ファイルが大きすぎます（5MBまで）")
    people = parse_roster(data)
    locate_people(people)
    visit_list = VisitList(name=(name.strip() or os.path.splitext(file.filename or "名簿")[0])[:100], created_by=user.username)
    for i, p in enumerate(people):
        visit_list.people.append(VisitPerson(
            row_no=i, name=p["name"], kana=p["kana"], rank=p["rank"], age=p["age"], memo=p["memo"], tag=p["tag"],
            zipcode=p["zipcode"], address=p["address"], building=p["building"], latitude=p["lat"], longitude=p["lon"],
            geo_level=p["geo_level"], district=p["district"], near_border=p["near_border"], status=""))
    db.add(visit_list)
    db.commit()
    return {"id": visit_list.id}


@router.get("/api/visit/lists/{list_id}")
def get_list(list_id: int, user: User = Depends(require_manager), db: Session = Depends(get_db)):
    v = _get_list(db, list_id)
    people = db.query(VisitPerson).filter(VisitPerson.list_id == v.id).order_by(VisitPerson.row_no).all()
    return {"id": v.id, "name": v.name, "people": [_person_dict(p) for p in people], "routes": [_route_dict(r) for r in v.routes]}


@router.delete("/api/visit/lists/{list_id}", status_code=204)
def delete_list(list_id: int, user: User = Depends(require_manager), db: Session = Depends(get_db)):
    v = _get_list(db, list_id)
    if not (user.is_admin or v.created_by == user.username):
        raise HTTPException(status_code=403, detail="名簿を消せるのは、読み込んだ本人か管理者だけです")
    db.delete(v)
    db.commit()


@router.put("/api/visit/people/{person_id}")
def update_person(person_id: int, body: PersonUpdate, user: User = Depends(require_manager), db: Session = Depends(get_db)):
    p = db.query(VisitPerson).filter(VisitPerson.id == person_id).first()
    if not p:
        raise HTTPException(status_code=404, detail="この人は名簿にありません")
    if body.status is not None:
        p.status = body.status
        p.visited_at = datetime.utcnow() if body.status else None
        p.visited_by = user.username if body.status else None
    if body.visit_note is not None:
        p.visit_note = body.visit_note.strip()
    if body.lat is not None and body.lon is not None:
        changed = {p.district}
        p.latitude, p.longitude, p.geo_level = body.lat, body.lon, "manual"
        p.district, p.near_border = visit_geo.Districts().find(body.lat, body.lon)
        changed.add(p.district)
        db.query(VisitRoute).filter(VisitRoute.list_id == p.list_id, VisitRoute.district.in_([d for d in changed if d])) \
            .update({"stale": True}, synchronize_session=False)
    db.commit()
    return _person_dict(p)


def _address_key(p: VisitPerson) -> str:
    return visit_geo.normalize_address(p.address + (p.building or ""))


def build_stops(people: List[VisitPerson]) -> List[dict]:
    """同じ場所（同じ番地・同じ街区）の人を1つの訪問地点にまとめる。
    街区の中は番地の順（住居表示の号は街区のまわりに沿って付いているので、歩く順になる）"""
    stops: Dict[tuple, List[VisitPerson]] = {}
    for p in people:
        stops.setdefault((round(p.latitude, 6), round(p.longitude, 6)), []).append(p)

    def numbers(p):
        return [int(n) for n in "".join(c if c.isdigit() else " " for c in _address_key(p)).split()], _address_key(p), p.row_no
    return [{"point": point, "people": [p.id for p in sorted(members, key=numbers)],
             "homes": len({_address_key(p) for p in members})} for point, members in stops.items()]


@router.post("/api/visit/lists/{list_id}/routes")
def make_route(list_id: int, body: RouteRequest, user: User = Depends(require_manager), db: Session = Depends(get_db)):
    _get_list(db, list_id)
    query = db.query(VisitPerson).filter(VisitPerson.list_id == list_id, VisitPerson.district == body.district,
                                         VisitPerson.latitude.isnot(None))
    if body.only_unvisited:
        query = query.filter(VisitPerson.status != "done")
    stops = build_stops(query.order_by(VisitPerson.row_no).all())
    if not stops:
        raise HTTPException(status_code=400, detail="この学区には、回る相手がいません")
    if len(stops) > MAX_STOPS:
        raise HTTPException(status_code=400, detail=f"訪問地点が多すぎます（1学区{MAX_STOPS}か所まで）")
    try:
        with _route_lock:
            planned = visit_geo.plan_courses([s["point"] for s in stops], [s["homes"] for s in stops], body.per_course)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    courses = [{
        "stops": [{"lat": stops[i]["point"][0], "lon": stops[i]["point"][1], "homes": stops[i]["homes"],
                   "people": stops[i]["people"]} for i in c["stops"]],
        "legs": c["legs"],
    } for c in planned]
    db.query(VisitRoute).filter(VisitRoute.list_id == list_id, VisitRoute.district == body.district).delete()
    route = VisitRoute(list_id=list_id, district=body.district, per_course=body.per_course, stale=False,
                       courses=json.dumps(courses, separators=(",", ":")))
    db.add(route)
    db.commit()
    return _route_dict(route)
