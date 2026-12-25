"""選挙ポスター貼りの報告機能

- 管理（ログイン必須）: 選挙の作成、MyMapから書き出したKML/KMZで掲示板を取り込み、写真の付け替え・削除
- 報告（合言葉付きURL、ログイン不要）: 写真を撮って送ると、選んだ掲示板が「貼り終わり」になる
"""
import io
import json
import math
import os
import random
import re
import secrets
import unicodedata
import uuid
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from typing import Dict, List, Optional
from urllib.parse import quote
from xml.sax.saxutils import escape

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from auth import get_current_user
from database import PosterBoard, PosterElection, PosterPhoto, User, get_db

router = APIRouter()

FRONTEND_DIR = os.path.join(os.path.dirname(__file__), "frontend")
PHOTO_DIR = os.getenv("POSTER_PHOTO_DIR", os.path.join(os.path.dirname(__file__), "uploads", "poster"))
MAX_PHOTO_BYTES = 8 * 1024 * 1024
MAX_KML_BYTES = 20 * 1024 * 1024


# ---------------------------------------------------------------- 共通

def _distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _iso(dt: Optional[datetime]) -> Optional[str]:
    # DBにはUTCで入っているので、画面側で日本時間に直せるよう Z を付ける
    return dt.isoformat() + "Z" if dt else None


def _require_manager(user: User) -> None:
    if not (user.is_admin or user.is_editor):
        raise HTTPException(status_code=403, detail="管理者または記録編集者の権限が必要です")


def _get_election(db: Session, election_id: int) -> PosterElection:
    election = db.query(PosterElection).filter(PosterElection.id == election_id).first()
    if not election:
        raise HTTPException(status_code=404, detail="選挙が見つかりません")
    return election


def _get_election_by_token(db: Session, token: str) -> PosterElection:
    election = db.query(PosterElection).filter(PosterElection.token == token).first()
    if not election:
        raise HTTPException(status_code=404, detail="URLが正しくありません")
    return election


def _photo_path(file_name: str) -> str:
    return os.path.join(PHOTO_DIR, file_name)


def _remove_photo_file(file_name: str) -> None:
    try:
        os.remove(_photo_path(file_name))
    except FileNotFoundError:
        pass


def _board_status(db: Session, election: PosterElection) -> List[dict]:
    """掲示板ごとに、最初に貼り終わった写真の情報を付けて返す"""
    photos = (
        db.query(PosterPhoto)
        .filter(PosterPhoto.election_id == election.id, PosterPhoto.board_id.isnot(None))
        .order_by(PosterPhoto.created_at)
        .all()
    )
    by_board: Dict[int, List[PosterPhoto]] = {}
    for p in photos:
        by_board.setdefault(p.board_id, []).append(p)

    boards = db.query(PosterBoard).filter(PosterBoard.election_id == election.id).order_by(PosterBoard.sort_key).all()
    result = []
    for b in boards:
        done = by_board.get(b.id, [])
        first = done[0] if done else None
        result.append({
            "id": b.id,
            "number": b.number,
            "name": b.name,
            "description": b.description,
            "fields": board_fields(b.description),
            "group": b.group_no,
            "lat": b.latitude,
            "lon": b.longitude,
            "done": bool(first),
            "done_at": _iso(first.created_at) if first else None,
            "done_by": first.reporter if first else None,
            "photo_ids": [p.id for p in done],
        })
    return result


# ---------------------------------------------------------------- KML/KMZ の読み込み

_NUMBER_RE = re.compile(r"^\s*(?:No\.?|NO\.?|no\.?|№|#|第)?\s*(\d+(?:\s*[-‐‑–—−ーの]\s*\d+)*)")


def _board_number(name: str) -> Optional[str]:
    """ピン名の先頭にある番号（例: 「12-3 ○○公民館前」→「12-3」）。全角数字も可"""
    m = _NUMBER_RE.match(unicodedata.normalize("NFKC", name))
    if not m:
        return None
    return re.sub(r"\s*[-‐‑–—−ーの]\s*", "-", m.group(1))


def _natural_key(text: str):
    return [(0, int(t), "") if t.isdigit() else (1, 0, t) for t in re.split(r"(\d+)", text) if t]


def _strip_html(text: Optional[str]) -> Optional[str]:
    if not text:
        return None
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = text.replace("﻿", "").strip()   # マイマップの書き出しは先頭にBOMが付くことがある
    return text[:2000] or None


_FIELD_RE = re.compile(r"^\s*([^:：\n]{1,20})\s*[:：]\s*(.*)$")


def board_fields(description: Optional[str]) -> List[dict]:
    """マイマップの表の列（「投票区: 第22投票区」「ヒント: …」の行）を項目ごとに分ける"""
    fields = []
    for line in (description or "").replace("﻿", "").splitlines():
        m = _FIELD_RE.match(line)
        if m and m.group(2).strip():
            fields.append({"key": m.group(1).strip(), "value": m.group(2).strip().rstrip(",、")})
    return fields


def _extended_data_lines(pm) -> List[str]:
    """<ExtendedData> に入っている列を「名前: 値」の行にする（説明欄に入っていない書き出し方への対応）"""
    lines = []
    for data in pm.findall(".//{*}ExtendedData/{*}Data"):
        value = (data.findtext("{*}value") or "").strip()
        if value:
            lines.append(f'{data.get("name") or data.findtext("{*}displayName") or ""}: {value}')
    for sd in pm.findall(".//{*}ExtendedData//{*}SimpleData"):
        if (sd.text or "").strip():
            lines.append(f'{sd.get("name")}: {sd.text.strip()}')
    return lines


def _read_kml_bytes(data: bytes, filename: str) -> bytes:
    if data[:2] == b"PK":  # KMZ（zip）
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                kmls = [i for i in zf.infolist() if i.filename.lower().endswith(".kml")]
                if not kmls:
                    raise HTTPException(status_code=400, detail="KMZの中にKMLが見つかりません")
                info = next((i for i in kmls if os.path.basename(i.filename).lower() == "doc.kml"), kmls[0])
                if info.file_size > MAX_KML_BYTES:
                    raise HTTPException(status_code=400, detail="KMLが大きすぎます")
                return zf.read(info)
        except zipfile.BadZipFile:
            raise HTTPException(status_code=400, detail="KMZファイルが壊れています")
    return data


def parse_kml_boards(data: bytes, filename: str = "") -> List[dict]:
    """KMLのポイント（Placemark）を掲示板として取り出す。線や面のピンは無視する"""
    kml = _read_kml_bytes(data, filename)
    if b"<!ENTITY" in kml:
        raise HTTPException(status_code=400, detail="このKMLは読み込めません")
    try:
        root = ET.fromstring(kml)
    except ET.ParseError:
        raise HTTPException(status_code=400, detail="KML/KMZファイルとして読み込めません")

    boards = []
    for pm in root.iter():
        if not pm.tag.endswith("Placemark"):
            continue
        coords_el = pm.find(".//{*}Point/{*}coordinates")
        if coords_el is None or not (coords_el.text or "").strip():
            continue
        try:
            lon, lat = [float(v) for v in coords_el.text.strip().split(",")[:2]]
        except ValueError:
            continue
        name = (pm.findtext("{*}name") or "").strip() or f"{lat:.5f},{lon:.5f}"
        description = _strip_html(pm.findtext("{*}description")) or ""
        have = {f["key"] for f in board_fields(description)}
        extra = [l for l in _extended_data_lines(pm) if l.split(":", 1)[0].strip() not in have]
        description = "\n".join([description] + extra if description else extra)
        boards.append({
            "name": name[:255],
            "number": (_board_number(name) or name)[:50],
            "description": description[:2000] or None,
            "lat": lat,
            "lon": lon,
        })
    if not boards:
        raise HTTPException(status_code=400, detail="ピン（地点）が1つも見つかりませんでした")

    # 番号の重複（番号の無いピン名が同じ等）は区別できるよう印を付ける
    seen: Dict[str, int] = {}
    for b in boards:
        n = seen.get(b["number"], 0) + 1
        seen[b["number"]] = n
        if n > 1:
            b["number"] = f'{b["number"]}({n})'[:50]
    boards.sort(key=lambda b: _natural_key(b["number"]))
    return boards


# ---------------------------------------------------------------- グループ分け

MAX_GROUPS = 20
GROUP_SLACK = 1.2   # 1グループの上限＝平均の1.2倍。距離のまとまりを優先しつつ、件数が偏りすぎないようにする


def group_points(points: List[tuple], k: int, tries: int = 12) -> List[int]:
    """距離の近い地点どうしを k 個のグループにまとめる（件数の上限つき k-means）。
    points は (緯度, 経度)。戻り値は各地点のグループ番号（0〜k-1）"""
    n = len(points)
    if n == 0:
        return []
    k = max(1, min(k, n))
    lat0 = math.radians(sum(p[0] for p in points) / n)
    xy = [(p[1] * 111.32 * math.cos(lat0), p[0] * 110.57) for p in points]   # km単位の平面に直す
    cap = max(1, math.ceil(n / k * GROUP_SLACK))

    def d2(a, b):
        return (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2

    def assign(centers):
        # 近い組み合わせから順に、上限に達していないグループへ割り当てる
        pairs = sorted((d2(xy[i], centers[c]), i, c) for i in range(n) for c in range(k))
        label = [-1] * n
        size = [0] * k
        left = n
        for _, i, c in pairs:
            if label[i] < 0 and size[c] < cap:
                label[i] = c
                size[c] += 1
                left -= 1
                if left == 0:
                    break
        return label

    best_label, best_cost = None, None
    for t in range(tries):
        rnd = random.Random(t)   # 毎回同じ結果になるよう乱数を固定する
        centers = [xy[rnd.randrange(n)]]
        while len(centers) < k:   # k-means++：既存の中心から遠い地点ほど選ばれやすくする
            w = [min(d2(p, c) for c in centers) for p in xy]
            total = sum(w)
            if total == 0:
                centers.append(xy[rnd.randrange(n)])
                continue
            r, acc = rnd.random() * total, 0.0
            for i, wi in enumerate(w):
                acc += wi
                if acc >= r:
                    centers.append(xy[i])
                    break
        label = assign(centers)
        for _ in range(30):
            new_centers = []
            for c in range(k):
                members = [xy[i] for i in range(n) if label[i] == c]
                new_centers.append((sum(m[0] for m in members) / len(members), sum(m[1] for m in members) / len(members))
                                   if members else centers[c])
            centers = new_centers
            new_label = assign(centers)
            if new_label == label:
                break
            label = new_label
        cost = sum(d2(xy[i], centers[label[i]]) for i in range(n))
        if best_cost is None or cost < best_cost:
            best_label, best_cost = label, cost
    return best_label


# ---------------------------------------------------------------- 画面

@router.get("/poster")
async def poster_admin_page():
    return FileResponse(os.path.join(FRONTEND_DIR, "poster-admin.html"))


@router.get("/poster/{token}")
async def poster_report_page(token: str):
    return FileResponse(os.path.join(FRONTEND_DIR, "poster.html"))


# ---------------------------------------------------------------- 管理API（ログイン必須）

class ElectionCreate(BaseModel):
    name: str


class ElectionUpdate(BaseModel):
    name: Optional[str] = None
    is_active: Optional[bool] = None


class PhotoUpdate(BaseModel):
    board_id: Optional[int] = None


def _election_summary(db: Session, e: PosterElection) -> dict:
    total = db.query(PosterBoard).filter(PosterBoard.election_id == e.id).count()
    done = (
        db.query(PosterPhoto.board_id)
        .filter(PosterPhoto.election_id == e.id, PosterPhoto.board_id.isnot(None))
        .distinct().count()
    )
    # 「掲示板を選ばず写真だけ送る」で届き、まだ掲示板に割り当てられていない写真
    unassigned = (
        db.query(PosterPhoto)
        .filter(PosterPhoto.election_id == e.id, PosterPhoto.board_id.is_(None))
        .count()
    )
    # グループごとの進捗
    done_ids = {r[0] for r in db.query(PosterPhoto.board_id)
                .filter(PosterPhoto.election_id == e.id, PosterPhoto.board_id.isnot(None)).distinct()}
    groups: Dict[int, dict] = {}
    for board_id, group_no in db.query(PosterBoard.id, PosterBoard.group_no).filter(PosterBoard.election_id == e.id):
        if group_no is None:
            continue
        g = groups.setdefault(group_no, {"group": group_no, "total": 0, "done": 0})
        g["total"] += 1
        g["done"] += board_id in done_ids
    return {
        "id": e.id,
        "name": e.name,
        "token": e.token,
        "is_active": e.is_active,
        "created_at": _iso(e.created_at),
        "board_count": total,
        "done_count": done,
        "unassigned_count": unassigned,
        "groups": [groups[k] for k in sorted(groups)],
    }


@router.get("/api/poster/elections")
async def list_elections(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    elections = db.query(PosterElection).order_by(PosterElection.created_at.desc()).all()
    return {
        "can_manage": bool(current_user.is_admin or current_user.is_editor),
        "can_delete": bool(current_user.is_admin),
        "elections": [_election_summary(db, e) for e in elections],
    }


@router.post("/api/poster/elections", status_code=201)
async def create_election(body: ElectionCreate, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_manager(current_user)
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="選挙名を入力してください")
    election = PosterElection(name=name[:100], token=secrets.token_urlsafe(12))
    db.add(election)
    db.commit()
    db.refresh(election)
    return _election_summary(db, election)


@router.put("/api/poster/elections/{election_id}")
async def update_election(election_id: int, body: ElectionUpdate,
                          current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_manager(current_user)
    election = _get_election(db, election_id)
    if body.name is not None and body.name.strip():
        election.name = body.name.strip()[:100]
    if body.is_active is not None:
        election.is_active = body.is_active
    db.commit()
    return _election_summary(db, election)


@router.post("/api/poster/elections/{election_id}/reset-token")
async def reset_election_token(election_id: int, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """URLが外部に漏れたときに作り直す（古いURLは使えなくなる）"""
    _require_manager(current_user)
    election = _get_election(db, election_id)
    election.token = secrets.token_urlsafe(12)
    db.commit()
    return _election_summary(db, election)


@router.delete("/api/poster/elections/{election_id}", status_code=204)
async def delete_election(election_id: int, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="管理者権限が必要です")
    election = _get_election(db, election_id)
    file_names = [p.file_name for p in election.photos]
    db.delete(election)
    db.commit()
    for f in file_names:
        _remove_photo_file(f)


@router.post("/api/poster/elections/{election_id}/boards")
async def import_boards(election_id: int, file: UploadFile = File(...),
                        current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """KML/KMZで掲示板を取り込む。同じ番号の掲示板は位置・名前を更新し、
    ファイルから消えた掲示板は、写真が無ければ削除・写真があれば残す"""
    _require_manager(current_user)
    election = _get_election(db, election_id)
    data = await file.read(MAX_KML_BYTES + 1)
    if len(data) > MAX_KML_BYTES:
        raise HTTPException(status_code=400, detail="ファイルが大きすぎます（20MBまで）")
    parsed = parse_kml_boards(data, file.filename or "")

    existing = {b.number: b for b in db.query(PosterBoard).filter(PosterBoard.election_id == election.id).all()}
    added = updated = removed = kept = 0
    for i, item in enumerate(parsed):
        board = existing.pop(item["number"], None)
        if board:
            updated += 1
        else:
            board = PosterBoard(election_id=election.id, number=item["number"])
            db.add(board)
            added += 1
        board.name = item["name"]
        board.description = item["description"]
        board.latitude = item["lat"]
        board.longitude = item["lon"]
        board.sort_key = i

    for board in existing.values():
        has_photo = db.query(PosterPhoto).filter(PosterPhoto.board_id == board.id).first() is not None
        if has_photo:
            board.sort_key = len(parsed) + kept
            kept += 1
        else:
            db.delete(board)
            removed += 1
    db.commit()
    return {"added": added, "updated": updated, "removed": removed, "kept": kept,
            "election": _election_summary(db, election)}


class GroupRequest(BaseModel):
    count: int


@router.post("/api/poster/elections/{election_id}/groups")
async def make_groups(election_id: int, body: GroupRequest,
                      current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """掲示板を距離の近いものどうしで count 個のグループに分ける（今のグループ分けは上書き）。
    count が 0 ならグループ分けを解除する"""
    _require_manager(current_user)
    election = _get_election(db, election_id)
    if not 0 <= body.count <= MAX_GROUPS:
        raise HTTPException(status_code=400, detail=f"グループ数は1〜{MAX_GROUPS}で指定してください")
    boards = db.query(PosterBoard).filter(PosterBoard.election_id == election.id).order_by(PosterBoard.sort_key).all()
    if body.count == 0:
        for b in boards:
            b.group_no = None
    else:
        if not boards:
            raise HTTPException(status_code=400, detail="先に掲示板（KML/KMZ）を取り込んでください")
        labels = group_points([(b.latitude, b.longitude) for b in boards], body.count)
        # グループ番号は、含まれる掲示板の番号が若い順に 1, 2, 3… と振る
        first_index: Dict[int, int] = {}
        for i, label in enumerate(labels):
            first_index.setdefault(label, i)
        renumber = {label: n + 1 for n, label in enumerate(sorted(first_index, key=first_index.get))}
        for b, label in zip(boards, labels):
            b.group_no = renumber[label]
    db.commit()
    return _election_summary(db, election)


class BoardGroupUpdate(BaseModel):
    group: Optional[int] = None   # 空なら「組なし」


@router.put("/api/poster/boards/{board_id}/group")
async def set_board_group(board_id: int, body: BoardGroupUpdate,
                          current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """自動のグループ分けの結果を、掲示板1か所ずつ手で直す"""
    _require_manager(current_user)
    board = db.query(PosterBoard).filter(PosterBoard.id == board_id).first()
    if not board:
        raise HTTPException(status_code=404, detail="掲示板が見つかりません")
    if body.group is not None and not 1 <= body.group <= MAX_GROUPS:
        raise HTTPException(status_code=400, detail=f"組は1〜{MAX_GROUPS}で指定してください")
    board.group_no = body.group
    db.commit()
    return {"id": board.id, "group": board.group_no}


@router.get("/api/poster/elections/{election_id}/photos")
async def list_photos(election_id: int, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    election = _get_election(db, election_id)
    boards = {b.id: b for b in election.boards}
    photos = db.query(PosterPhoto).filter(PosterPhoto.election_id == election.id).order_by(PosterPhoto.created_at.desc()).all()
    return [{
        "id": p.id,
        "board_id": p.board_id,
        "board_number": boards[p.board_id].number if p.board_id in boards else None,
        "board_name": boards[p.board_id].name if p.board_id in boards else None,
        "reporter": p.reporter,
        "lat": p.latitude,
        "lon": p.longitude,
        "accuracy_m": p.accuracy_m,
        "address": p.address,
        "distance_m": p.distance_m,
        "created_at": _iso(p.created_at),
    } for p in photos]


@router.put("/api/poster/photos/{photo_id}")
async def reassign_photo(photo_id: int, body: PhotoUpdate,
                         current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """写真の掲示板を付け替える（board_id を空にすると「掲示板なし」に戻す）"""
    _require_manager(current_user)
    photo = db.query(PosterPhoto).filter(PosterPhoto.id == photo_id).first()
    if not photo:
        raise HTTPException(status_code=404, detail="写真が見つかりません")
    if body.board_id is None:
        photo.board_id = None
        photo.distance_m = None
    else:
        board = db.query(PosterBoard).filter(PosterBoard.id == body.board_id,
                                             PosterBoard.election_id == photo.election_id).first()
        if not board:
            raise HTTPException(status_code=400, detail="掲示板が見つかりません")
        photo.board_id = board.id
        photo.distance_m = (round(_distance_m(photo.latitude, photo.longitude, board.latitude, board.longitude), 1)
                            if photo.latitude is not None and photo.longitude is not None else None)
    db.commit()
    return {"ok": True}


@router.delete("/api/poster/photos/{photo_id}", status_code=204)
async def delete_photo(photo_id: int, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_manager(current_user)
    photo = db.query(PosterPhoto).filter(PosterPhoto.id == photo_id).first()
    if not photo:
        raise HTTPException(status_code=404, detail="写真が見つかりません")
    file_name = photo.file_name
    db.delete(photo)
    db.commit()
    _remove_photo_file(file_name)


# ---------------------------------------------------------------- 報告API（合言葉付きURL、ログイン不要）

@router.get("/api/poster/t/{token}")
async def get_report_data(token: str, db: Session = Depends(get_db)):
    election = _get_election_by_token(db, token)
    return {
        "name": election.name,
        "is_active": election.is_active,
        "boards": _board_status(db, election),
    }


@router.post("/api/poster/t/{token}/photos", status_code=201)
async def upload_photo(
    token: str,
    photo: UploadFile = File(...),
    reporter: str = Form(...),
    lat: Optional[float] = Form(None),
    lon: Optional[float] = Form(None),
    accuracy: Optional[float] = Form(None),
    address: Optional[str] = Form(None),
    board_id: Optional[int] = Form(None),
    db: Session = Depends(get_db),
):
    election = _get_election_by_token(db, token)
    if not election.is_active:
        raise HTTPException(status_code=403, detail="この選挙の報告受付は終了しています")
    reporter = reporter.strip()
    if not reporter:
        raise HTTPException(status_code=400, detail="名前を入力してください")

    data = await photo.read(MAX_PHOTO_BYTES + 1)
    if len(data) > MAX_PHOTO_BYTES:
        raise HTTPException(status_code=400, detail="写真が大きすぎます")
    if data[:3] != b"\xff\xd8\xff":
        raise HTTPException(status_code=400, detail="JPEG画像を送ってください")

    board = None
    distance = None
    if board_id is not None:
        board = db.query(PosterBoard).filter(PosterBoard.id == board_id, PosterBoard.election_id == election.id).first()
        if not board:
            raise HTTPException(status_code=400, detail="掲示板が見つかりません")
        if lat is not None and lon is not None:
            distance = round(_distance_m(lat, lon, board.latitude, board.longitude), 1)

    os.makedirs(PHOTO_DIR, exist_ok=True)
    file_name = f"{election.id}_{datetime.utcnow():%Y%m%d%H%M%S}_{uuid.uuid4().hex[:8]}.jpg"
    with open(_photo_path(file_name), "wb") as f:
        f.write(data)

    record = PosterPhoto(
        election_id=election.id,
        board_id=board.id if board else None,
        reporter=reporter[:50],
        latitude=lat,
        longitude=lon,
        accuracy_m=accuracy,
        address=(address or "").strip()[:255] or None,
        distance_m=distance,
        file_name=file_name,
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return {"id": record.id, "board_id": record.board_id, "board_number": board.number if board else None}


@router.get("/api/poster/t/{token}/photos/{photo_id}.jpg")
async def get_photo(token: str, photo_id: int, db: Session = Depends(get_db)):
    election = _get_election_by_token(db, token)
    photo = db.query(PosterPhoto).filter(PosterPhoto.id == photo_id, PosterPhoto.election_id == election.id).first()
    if not photo or not os.path.exists(_photo_path(photo.file_name)):
        raise HTTPException(status_code=404, detail="写真が見つかりません")
    return FileResponse(_photo_path(photo.file_name), media_type="image/jpeg")


# ---------------------------------------------------------------- 書き出し（写真の位置で精度を上げたKMZ。マイマップに戻す）

# 写真の位置を使う条件。GPSの誤差が大きい写真（屋内・電波の悪い所）や、掲示板から離れすぎた写真
# （別の掲示板に付けてしまった等）は使わず、元の位置のままにする
EXPORT_MAX_ACCURACY_M = 30
EXPORT_MAX_DISTANCE_M = 500
_JST = timedelta(hours=9)


def _best_photo(board: PosterBoard, photos: List[PosterPhoto]):
    """掲示板の位置に使う写真と、使わなかった理由。いちばん誤差の小さい写真（同じなら新しい方）を選ぶ"""
    with_pos = [p for p in photos if p.latitude is not None and p.longitude is not None]
    if not photos:
        return None, ""
    if not with_pos:
        return None, "写真に位置情報が無い"
    near = [p for p in with_pos if _distance_m(p.latitude, p.longitude, board.latitude, board.longitude) <= EXPORT_MAX_DISTANCE_M]
    if not near:
        return None, f"写真が掲示板から{EXPORT_MAX_DISTANCE_M}m以上離れている"
    good = [p for p in near if p.accuracy_m is not None and p.accuracy_m <= EXPORT_MAX_ACCURACY_M]
    if not good:
        best = min((p.accuracy_m for p in near if p.accuracy_m is not None), default=None)
        return None, f"写真のGPSの誤差が大きい（±{round(best)}m）" if best is not None else "写真のGPSの誤差が分からない"
    return min(good, key=lambda p: (p.accuracy_m, -(p.created_at or datetime.min).timestamp())), ""


def build_export_kml(election: PosterElection, boards: List[PosterBoard], photos: List[PosterPhoto]):
    """(KMLの文字列, 集計)。元のピン名・説明の項目（投票区・住所・ヒントなど）はそのまま残し、右に結果の項目を足す"""
    by_board: Dict[int, List[PosterPhoto]] = {}
    for p in photos:
        if p.board_id is not None:
            by_board.setdefault(p.board_id, []).append(p)
    x = lambda v: escape("" if v is None else str(v))
    stamp = (datetime.utcnow() + _JST).strftime("%Y/%m/%d")
    out = ['<?xml version="1.0" encoding="UTF-8"?>\n<kml xmlns="http://www.opengis.net/kml/2.2"><Document>',
           f"<name>{x(election.name)}（写真で位置を更新 {stamp}）</name>"]
    for sid, icon in (("photo", "grn-circle"), ("orig", "ylw-circle")):
        out.append(f'<Style id="{sid}"><IconStyle><Icon><href>https://maps.google.com/mapfiles/kml/paddle/{icon}.png</href></Icon></IconStyle></Style>')
    summary = {"total": len(boards), "updated": 0, "skipped": 0, "no_photo": 0}
    for b in boards:
        ps = by_board.get(b.id, [])
        best, reason = _best_photo(b, ps)
        fields = board_fields(b.description)
        field_keys = {f["key"] for f in fields}
        # 「名前: 値」になっていない説明の行（自由に書いた文）は、説明欄に残す
        free = [l for l in (b.description or "").replace("\ufeff", "").splitlines()
                if l.strip() and not (_FIELD_RE.match(l) and _FIELD_RE.match(l).group(2).strip())]
        lat, lon = (best.latitude, best.longitude) if best else (b.latitude, b.longitude)
        if best:
            summary["updated"] += 1
        elif ps:
            summary["skipped"] += 1
        else:
            summary["no_photo"] += 1
        first = min(ps, key=lambda p: p.created_at or datetime.min) if ps else None
        added = [
            ("位置", "写真で更新" if best else "元のまま"),
            ("位置の誤差m", round(best.accuracy_m) if best else ""),
            ("元の位置からのずれm", round(_distance_m(lat, lon, b.latitude, b.longitude)) if best else ""),
            ("元の緯度", f"{b.latitude:.7f}"), ("元の経度", f"{b.longitude:.7f}"),
            ("撮影した人", best.reporter if best else (first.reporter if first else "")),
            ("撮影日時", ((best or first).created_at + _JST).strftime("%Y/%m/%d %H:%M") if (best or first) and (best or first).created_at else ""),
            ("撮影地点の住所", best.address if best else ""),
            ("写真の枚数", len(ps)),
            ("位置を更新しなかった理由", reason),
        ]
        data = [(f["key"], f["value"]) for f in fields] + [(k, v) for k, v in added if k not in field_keys]
        out.append(f"<Placemark><name>{x(b.name)}</name><styleUrl>#{'photo' if best else 'orig'}</styleUrl>"
                   + (f"<description>{x(chr(10).join(free))}</description>" if free else "")
                   + "<ExtendedData>" + "".join(f'<Data name="{x(k)}"><value>{x(v)}</value></Data>' for k, v in data)
                   + f"</ExtendedData><Point><coordinates>{lon:.7f},{lat:.7f}</coordinates></Point></Placemark>")
    out.append("</Document></kml>")
    return "".join(out), summary


@router.get("/api/poster/elections/{election_id}/export.kmz")
async def export_boards(election_id: int, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """掲示板の一覧をKMZで書き出す。写真を撮った掲示板は、撮った場所（掲示板の目の前）の座標にする"""
    _require_manager(current_user)
    election = _get_election(db, election_id)
    boards = db.query(PosterBoard).filter(PosterBoard.election_id == election.id).order_by(PosterBoard.sort_key).all()
    if not boards:
        raise HTTPException(status_code=400, detail="掲示板が取り込まれていません")
    photos = db.query(PosterPhoto).filter(PosterPhoto.election_id == election.id).all()
    kml, summary = build_export_kml(election, boards, photos)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("doc.kml", kml)
    name = f"{election.name}_位置更新_{(datetime.utcnow() + _JST):%Y%m%d}.kmz"
    return Response(content=buf.getvalue(), media_type="application/vnd.google-earth.kmz", headers={
        "Content-Disposition": f"attachment; filename=\"poster_boards.kmz\"; filename*=UTF-8''{quote(name)}",
        "X-Export-Summary": quote(json.dumps(summary)),
        "Cache-Control": "no-store",
    })
