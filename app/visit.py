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
from datetime import datetime, timedelta
from typing import Dict, List, Optional
from urllib.parse import quote
from xml.sax.saxutils import escape

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

import visit_geo
import xlsx_reader
import xlsx_writer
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
# 住所を書き換えるときの欄（名簿にある列だけを使う）
ADDRESS_FIELDS = (("address", "住所"), ("address1", "市区町村"), ("address2", "町域"), ("address3", "丁目・番地・号"),
                  ("address4", "建物名"), ("address5", "部屋番号"))
DEFAULT_CITY = "岡崎市"


def _decode(data: bytes, meta: Optional[dict] = None) -> str:
    for encoding in ("utf-8-sig", "cp932"):
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        if meta is not None:
            meta["encoding"] = encoding
        return text
    raise HTTPException(status_code=400, detail="ファイルを読み取れません。Excel（.xlsx）かUTF-8のCSVを選んでください")


def _match_header(row: List[str]) -> Dict[str, int]:
    cells = [unicodedata.normalize("NFKC", c).strip().lower() for c in row]
    return {key: cells.index(alias) for key, aliases in COLUMNS.items()
            for alias in [next((a for a in map(str.lower, aliases) if a in cells), None)] if alias is not None}


def _read_tables(data: bytes, meta: Optional[dict] = None) -> List[List[List[str]]]:
    """CSVなら1つ、Excelならシートの数だけの表にする"""
    if data[:2] == b"PK":
        if meta is not None:
            meta["format"] = "xlsx"
        try:
            return xlsx_reader.read_sheets(data)
        except xlsx_reader.XlsxError as e:
            raise HTTPException(status_code=400, detail=str(e))
    if data[:4] == b"\xd0\xcf\x11\xe0":   # 古い .xls と、パスワード付きの .xlsx
        raise HTTPException(status_code=400, detail="古い形式（.xls）かパスワード付きのExcelファイルです。パスワードなしの .xlsx で保存し直してください")
    try:
        if meta is not None:
            meta["format"] = "csv"
        return [list(csv.reader(io.StringIO(_decode(data, meta))))]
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


def compose_address(get, header: Dict[str, int]):
    """名簿の住所の列から (住所, 建物・部屋) を作る。get(項目) はその列の値"""
    if "address1" in header:
        town = get("address2")
        address = (get("address1") or (DEFAULT_CITY if town else "")) + town + get("address3")
    else:
        address = get("address")
    building = " ".join(v for v in (get("address4"), get("address5")) if v)
    return address[:255], building[:255]


def parse_roster(data: bytes, meta: Optional[dict] = None) -> List[dict]:
    """名簿（CSV・Excel）を1人ずつの辞書にする。Excelは、名簿の見出しがある最初のシートを使う。
    meta を渡すと、元の様式（見出しの行・列の対応・形式・文字コード）を書き込む。各人の "source" は元の行"""
    meta = {} if meta is None else meta
    header, start, rows = {}, 0, []
    for rows in _read_tables(data, meta):
        header, start = _find_header(rows)
        if header:
            break
    if not header:
        raise HTTPException(status_code=400, detail="見出しが見つかりません。「氏名」と「住所」（または市区町村・町域・番地）の列が必要です")

    known = set(header.values())
    width = max([len(r) for r in rows[:start]] + [max(header.values()) + 1])
    people = []
    for row in rows[start:]:
        row = list(row)
        def get(key):
            i = header.get(key)
            return row[i].strip() if i is not None and i < len(row) else ""
        name = get("name")
        if not name:
            continue
        i = header.get("address3")
        if i is not None and i < len(row):
            # Excelが「10-4」を日付（2026/10/4）に変えてしまった番地は、元に戻す（書き出すときも直した形で出す）
            row[i] = re.sub(r"^\d{4}/(\d{1,2})/(\d{1,2})$", r"\1-\2", row[i].strip())
        address, building = compose_address(get, header)
        # 様式に無い列（県議リーフレットなど）も、値があれば残す
        extra = [row[i].strip() for i in range(len(row)) if i not in known and row[i].strip()]
        width = max(width, len(row))
        people.append({
            "name": name[:100], "kana": get("kana")[:100], "rank": get("rank")[:50], "age": get("age")[:20],
            "memo": get("memo"), "zipcode": get("zipcode")[:20], "address": address, "building": building,
            "tag": " / ".join(extra)[:255], "source": row,
        })
    meta.update(header_rows=[list(r) for r in rows[:start]], columns=header, width=width)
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
    reaction: Optional[str] = Field(default=None, pattern="^(|◎|〇|△|レ|×)$")
    roster_obtained: Optional[bool] = None
    lat: Optional[float] = Field(default=None, ge=20, le=46)
    lon: Optional[float] = Field(default=None, ge=122, le=154)
    # 住所の書き換えは文字だけ。位置（ピン）は変えない。逆に位置を直しても住所は変えない（ユーザーの指定）
    address: Optional[str] = Field(default=None, max_length=255)
    building: Optional[str] = Field(default=None, max_length=255)
    # 元の様式がある名簿では、名簿の住所の列ごとに書き換える（書き出したときに元の列に入るように）
    address_parts: Optional[Dict[str, str]] = None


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


def _meta(v: VisitList) -> Optional[dict]:
    """元の名簿の様式。この仕組みを入れる前に読み込んだ名簿には無い"""
    return json.loads(v.source_meta) if v.source_meta else None


def _address_fields(meta: Optional[dict]) -> Optional[List[List[str]]]:
    if not meta:
        return None
    return [[key, label] for key, label in ADDRESS_FIELDS if key in meta["columns"]]


def _address_parts(p: VisitPerson, meta: Optional[dict]) -> Optional[Dict[str, str]]:
    if not meta or not p.source_row:
        return None
    row = json.loads(p.source_row)
    return {key: (row[i].strip() if (i := meta["columns"][key]) < len(row) else "")
            for key, _label in ADDRESS_FIELDS if key in meta["columns"]}


def _person_dict(p: VisitPerson, meta: Optional[dict] = None) -> dict:
    return {
        "address_parts": _address_parts(p, meta), "address_edited": bool(p.address_edited),
        "id": p.id, "name": p.name, "kana": p.kana, "rank": p.rank, "age": p.age, "memo": p.memo, "tag": p.tag,
        "zipcode": p.zipcode, "address": p.address, "building": p.building,
        "lat": p.latitude, "lon": p.longitude, "geo_level": p.geo_level,
        "district": p.district, "near_border": p.near_border,
        "status": p.status, "visit_note": p.visit_note, "reaction": p.reaction or "", "roster_obtained": bool(p.roster_obtained), "visited_at": _iso(p.visited_at), "visited_by": p.visited_by,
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
    meta: dict = {}
    people = parse_roster(data, meta)
    locate_people(people)
    visit_list = VisitList(name=(name.strip() or os.path.splitext(file.filename or "名簿")[0])[:100], created_by=user.username,
                           source_meta=json.dumps(meta, ensure_ascii=False))
    for i, p in enumerate(people):
        visit_list.people.append(VisitPerson(
            row_no=i, name=p["name"], kana=p["kana"], rank=p["rank"], age=p["age"], memo=p["memo"], tag=p["tag"],
            zipcode=p["zipcode"], address=p["address"], building=p["building"], latitude=p["lat"], longitude=p["lon"],
            geo_level=p["geo_level"], district=p["district"], near_border=p["near_border"], status="",
            source_row=json.dumps(p["source"], ensure_ascii=False)))
    db.add(visit_list)
    db.commit()
    return {"id": visit_list.id}


@router.get("/api/visit/lists/{list_id}")
def get_list(list_id: int, user: User = Depends(require_manager), db: Session = Depends(get_db)):
    v = _get_list(db, list_id)
    people = db.query(VisitPerson).filter(VisitPerson.list_id == v.id).order_by(VisitPerson.row_no).all()
    meta = _meta(v)
    return {"id": v.id, "name": v.name, "address_fields": _address_fields(meta),
            "people": [_person_dict(p, meta) for p in people], "routes": [_route_dict(r) for r in v.routes]}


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
    if body.reaction is not None:
        p.reaction = body.reaction or None
    if body.roster_obtained is not None:
        p.roster_obtained = body.roster_obtained
    meta = _meta(p.visit_list)
    if body.address_parts is not None:
        if not meta or not p.source_row:
            raise HTTPException(status_code=400, detail="この名簿は住所の列ごとには書き換えられません。住所と建物・部屋で書き換えてください")
        columns, row = meta["columns"], json.loads(p.source_row)
        for key, value in body.address_parts.items():
            if key not in dict(ADDRESS_FIELDS) or key not in columns:
                raise HTTPException(status_code=400, detail=f"名簿に無い住所の欄です: {key}")
            if len(value) > 255:
                raise HTTPException(status_code=400, detail="住所が長すぎます")
            i = columns[key]
            row.extend([""] * (i + 1 - len(row)))
            row[i] = " ".join(value.split())
        get = lambda key: row[columns[key]].strip() if key in columns and columns[key] < len(row) else ""
        address, building = compose_address(get, columns)
        if not address:
            raise HTTPException(status_code=400, detail="住所を空にはできません")
        if (address, building or None) != (p.address, p.building or None):
            p.address_edited = True
        p.source_row, p.address, p.building = json.dumps(row, ensure_ascii=False), address, building or None
    if meta and (body.address is not None or body.building is not None):
        raise HTTPException(status_code=400, detail="この名簿は、名簿の住所の列ごとに書き換えてください")
    if body.address is not None:
        address = " ".join(body.address.split())
        if not address:
            raise HTTPException(status_code=400, detail="住所を空にはできません")
        p.address_edited = p.address_edited or address != p.address
        p.address = address
    if body.building is not None:
        building = " ".join(body.building.split()) or None
        p.address_edited = p.address_edited or building != (p.building or None)
        p.building = building
    if body.lat is not None and body.lon is not None:
        changed = {p.district}
        p.latitude, p.longitude, p.geo_level = body.lat, body.lon, "manual"
        p.district, p.near_border = visit_geo.Districts().find(body.lat, body.lon)
        changed.add(p.district)
        db.query(VisitRoute).filter(VisitRoute.list_id == p.list_id, VisitRoute.district.in_([d for d in changed if d])) \
            .update({"stale": True}, synchronize_session=False)
    db.commit()
    return _person_dict(p, meta)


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


# ---------------------------------------------------------------- 書き出し（結果の振り返り・スマート選挙への読み込み直し・Googleマイマップ）

STATUS_LABEL = {"done": "訪問済み", "absent": "不在", "": "未訪問"}
GEO_LEVEL_LABEL = {"exact": "番地まで一致", "near": "近くの番地", "town": "町の中心（おおよそ）", "none": "位置が不明", "manual": "手で直した"}
# 元の名簿の右に足す列
REACTIONS = ("◎", "〇", "△", "レ", "×")
RESULT_COLUMNS = ("小学校区", "コース", "回る順", "訪問結果", "反応", "名簿", "訪問日時", "訪問した人", "訪問メモ", "住所の書き換え", "位置", "緯度", "経度")
# 元の様式が無い名簿（この仕組みを入れる前に読み込んだもの）で使う列
PLAIN_COLUMNS = ("氏名", "カナ", "ランク", "年齢", "メモ", "郵便番号", "住所", "建物・部屋", "その他")
JST = timedelta(hours=9)


def _places(v: VisitList) -> Dict[int, tuple]:
    """人のid → (コース, 回る順)。ルートを作った学区の人だけ"""
    place = {}
    for r in v.routes:
        for ci, course in enumerate(json.loads(r.courses), 1):
            for si, stop in enumerate(course["stops"], 1):
                for pid in stop["people"]:
                    place[pid] = (ci, si)
    return place


def _result_cells(p: VisitPerson, place: Dict[int, tuple]) -> list:
    ci, si = place.get(p.id, ("", ""))
    when = (p.visited_at + JST).strftime("%Y/%m/%d %H:%M") if p.visited_at else ""
    return [p.district or "学区不明", ci, si, STATUS_LABEL.get(p.status, p.status), p.reaction or "",
            "取得" if p.roster_obtained else "", when, p.visited_by or "",
            p.visit_note or "", "書き換えた" if p.address_edited else "", GEO_LEVEL_LABEL.get(p.geo_level, p.geo_level),
            round(p.latitude, 6) if p.latitude is not None else "", round(p.longitude, 6) if p.longitude is not None else ""]


def export_rows(v: VisitList, people: List[VisitPerson]):
    """(見出しの行, 本文の行)。元の様式がある名簿は元の列をそのまま並べ、右に結果の列を足す"""
    meta, place = _meta(v), _places(v)
    if meta:
        width = meta["width"]
        header = [list(r) + [""] * (width - len(r)) for r in meta["header_rows"]]
        for r in header[:-1]:
            r.extend([""] * len(RESULT_COLUMNS))
        header[-1].extend(RESULT_COLUMNS)
        body = []
        for p in people:
            row = json.loads(p.source_row) if p.source_row else []
            body.append(row + [""] * (width - len(row)) + _result_cells(p, place))
        return header, body
    return [list(PLAIN_COLUMNS) + list(RESULT_COLUMNS)], [
        [p.name, p.kana, p.rank, p.age, p.memo, p.zipcode, p.address, p.building, p.tag] + _result_cells(p, place)
        for p in people]


def _summary_rows(people: List[VisitPerson]) -> list:
    """学区ごとの人数・訪問の結果・反応（◎〇△レ×）・名簿を取得できた数"""
    def counts(ps):
        n = len(ps)
        done = sum(1 for p in ps if p.status == "done")
        absent = sum(1 for p in ps if p.status == "absent")
        return [n, done, absent, n - done - absent, f"{round(done * 100 / n) if n else 0}%"] \
            + [sum(1 for p in ps if p.reaction == r) for r in REACTIONS] + [sum(1 for p in ps if p.roster_obtained)]
    groups: Dict[str, List[VisitPerson]] = {}
    for p in people:
        groups.setdefault(p.district or "学区不明", []).append(p)
    rows = [["小学校区", "人数", "訪問済み", "不在", "未訪問", "訪問済みの割合", *REACTIONS, "名簿"]]
    for d, ps in sorted(groups.items(), key=lambda kv: (kv[0] == "学区不明", -len(kv[1]), kv[0])):
        rows.append([d] + counts(ps))
    rows.append(["合計"] + counts(people))
    return rows


def _csv_safe(value) -> str:
    # 自分たちで入力した「訪問メモ」などが = で始まっても、Excelで計算式として動かないようにする
    text_value = "" if value is None else str(value)
    return "'" + text_value if text_value[:1] in ("=", "+", "@", "\t", "\r") else text_value


def _csv_bytes(header, body, n_source: int, encoding: str) -> bytes:
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\r\n")
    w.writerows(header)
    # 元の名簿の列は、読み込み直せるように手を加えない。足した列だけ安全のために整える
    w.writerows([row[:n_source] + [_csv_safe(c) for c in row[n_source:]] for row in body])
    text_value = out.getvalue()
    if encoding == "cp932":
        try:
            return text_value.encode("cp932")     # 元の名簿と同じ文字コード（Shift_JIS）で返す
        except UnicodeEncodeError:
            pass                                  # Shift_JISに無い字（髙など）があるときは UTF-8 にする
    return text_value.encode("utf-8-sig")


def _kml_bytes(v: VisitList, people: List[VisitPerson]) -> bytes:
    """Googleマイマップに読み込めるKML。訪問結果で色分けし、表の列（データ）に名簿の項目を入れる"""
    place = _places(v)
    icon = {"done": "grn-circle", "absent": "orange-circle", "": "blu-circle"}
    x = lambda s: escape("" if s is None else str(s))
    out = ['<?xml version="1.0" encoding="UTF-8"?>\n<kml xmlns="http://www.opengis.net/kml/2.2"><Document>',
           f"<name>{x(v.name)}</name>"]
    for key, name in icon.items():
        out.append(f'<Style id="s_{key or "todo"}"><IconStyle><Icon><href>https://maps.google.com/mapfiles/kml/paddle/{name}.png</href></Icon></IconStyle></Style>')
    for p in people:
        if p.latitude is None:
            continue
        ci, si = place.get(p.id, ("", ""))
        data = [("氏名", p.name), ("カナ", p.kana), ("住所", p.address), ("建物・部屋", p.building), ("小学校区", p.district or "学区不明"),
                ("ランク", p.rank), ("メモ", p.memo), ("訪問結果", STATUS_LABEL.get(p.status, p.status)),
                ("反応", p.reaction), ("名簿", "取得" if p.roster_obtained else ""), ("訪問メモ", p.visit_note),
                ("コース", ci), ("回る順", si), ("位置", GEO_LEVEL_LABEL.get(p.geo_level, p.geo_level))]
        desc = "<br>".join(f"{x(k)}：{x(val)}" for k, val in data[2:] if val not in (None, ""))
        out.append(f"<Placemark><name>{x(p.name)}</name><styleUrl>#s_{p.status or 'todo'}</styleUrl>"
                   f"<description>{x(desc)}</description><ExtendedData>"
                   + "".join(f'<Data name="{x(k)}"><value>{x(val)}</value></Data>' for k, val in data)
                   + f"</ExtendedData><Point><coordinates>{p.longitude:.6f},{p.latitude:.6f}</coordinates></Point></Placemark>")
    out.append("</Document></kml>")
    return "".join(out).encode("utf-8")


@router.get("/api/visit/lists/{list_id}/export")
def export_list(list_id: int, fmt: str = "xlsx", user: User = Depends(require_manager), db: Session = Depends(get_db)):
    if fmt not in ("xlsx", "csv", "kml"):
        raise HTTPException(status_code=400, detail="形式は xlsx・csv・kml のどれかです")
    v = _get_list(db, list_id)
    people = db.query(VisitPerson).filter(VisitPerson.list_id == v.id).order_by(VisitPerson.row_no).all()
    stamp = (datetime.utcnow() + JST).strftime("%Y%m%d")
    if fmt == "kml":
        data, media = _kml_bytes(v, people), "application/vnd.google-earth.kml+xml"
    else:
        header, body = export_rows(v, people)
        meta = _meta(v)
        n_source = meta["width"] if meta else len(PLAIN_COLUMNS)
        if fmt == "csv":
            data, media = _csv_bytes(header, body, n_source, (meta or {}).get("encoding", "utf-8-sig")), "text/csv"
        else:
            widths = [None] * n_source + [12, 6, 6, 9, 6, 6, 16, 10, 30, 10, 14, 11, 11]
            data = xlsx_writer.write_workbook([("名簿と訪問結果", header + body, len(header), widths),
                                               ("学区別の集計", _summary_rows(people), 1, [16, 8, 9, 8, 8, 14, 6, 6, 6, 6, 6, 8])])
            media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    filename = f"{v.name}_訪問結果_{stamp}.{fmt}"
    return Response(content=data, media_type=media, headers={
        "Content-Disposition": f"attachment; filename=\"visit_{stamp}.{fmt}\"; filename*=UTF-8''{quote(filename)}",
        "Cache-Control": "no-store",
    })
