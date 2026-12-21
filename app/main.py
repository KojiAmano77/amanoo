from fastapi import FastAPI, Request, Depends, HTTPException, status, Form, File, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session
from datetime import datetime, timedelta
from typing import List, Optional, Any, Dict
from pydantic import BaseModel, Field
import os
import secrets
import uuid
import json
import math
import xml.etree.ElementTree as ET

from database import get_db, create_tables, User, Activity, PasswordResetToken, Event, AccountRequest
from auth import get_password_hash, verify_password, create_access_token, get_current_user, password_fingerprint
from email_validator import validate_email, EmailNotValidError
from fastapi.concurrency import run_in_threadpool
import chatwork_service
import sheet_service
import poster
import visit
from activity_report import (
    REPORT_ACTIVITY_TYPES, ActivityReport, build_message, build_memo, build_gpx, clean_segments, lonlat_only, parse_date,
)
from email_service import (
    send_password_reset_email, send_password_changed_email, send_new_account_email,
    send_account_request_email, APPROVER_EMAILS, ADMIN_EMAIL, SITE_URL,
)

def _parse_activity_date(date_value: Any) -> datetime:
    if isinstance(date_value, datetime):
        return date_value

    if date_value is None:
        raise HTTPException(status_code=400, detail="日付は必須です")

    text_value = str(date_value).strip()
    for fmt in ["%Y-%m-%d", "%Y/%m/%d", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"]:
        try:
            return datetime.strptime(text_value, fmt)
        except ValueError:
            continue

    try:
        return datetime.fromisoformat(text_value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="日付の形式が正しくありません") from exc


def _calculate_distance_km(coordinates: List[List[float]]) -> Optional[float]:
    if not coordinates or len(coordinates) < 2:
        return None
    R = 6371
    total = 0.0
    for i in range(1, len(coordinates)):
        lon1, lat1 = coordinates[i-1][0], coordinates[i-1][1]
        lon2, lat2 = coordinates[i][0], coordinates[i][1]
        dlat = math.radians(lat2 - lat1)
        dlon = math.radians(lon2 - lon1)
        a = (math.sin(dlat/2)**2
             + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon/2)**2)
        total += R * 2 * math.asin(math.sqrt(a))
    return round(total, 2)


def _extract_gpx_segments(gpx_content: str) -> Optional[List[List[List[float]]]]:
    """GPXからセグメント(<trkseg>)単位で座標を取り出す。
    複数GPXを連結した記録では元ファイルごとに別セグメントになっているため、
    区切りを保つことでファイル間が直線で結ばれないようにする。"""
    try:
        root = ET.fromstring(gpx_content)
    except ET.ParseError:
        return None

    def _points(parent) -> List[List[float]]:
        points: List[List[float]] = []
        for trkpt in parent.findall(".//{*}trkpt"):
            lat = trkpt.get("lat")
            lon = trkpt.get("lon")
            if lat and lon:
                points.append([float(lon), float(lat)])
        return points

    trksegs = root.findall(".//{*}trkseg")
    # trksegが無いのにtrkptだけあるGPXは、全点を1セグメントとして扱う
    candidates = [_points(seg) for seg in trksegs] if trksegs else [_points(root)]
    segments = [pts for pts in candidates if len(pts) >= 2]
    if segments:
        return segments

    # 線にできるセグメントが無い場合（1点だけのGPX等）は従来通り全点を1本として返す
    points = _points(root)
    return [points] if points else None


def _build_track_geojson(segments: List[List[List[float]]]) -> dict:
    """1セグメントは従来通りLineString、複数セグメントはMultiLineStringにする"""
    if len(segments) == 1:
        geometry = {"type": "LineString", "coordinates": segments[0]}
    else:
        geometry = {"type": "MultiLineString", "coordinates": segments}
    return {"type": "Feature", "geometry": geometry, "properties": {}}


def _geometry_distance_km(geometry: dict) -> Optional[float]:
    """線ジオメトリの距離。MultiLineStringは各セグメントの合計（セグメント間は含めない）"""
    geo_type = geometry.get("type")
    if geo_type == "LineString":
        return _calculate_distance_km(geometry["coordinates"])
    if geo_type == "MultiLineString":
        distances = [_calculate_distance_km(seg) for seg in geometry["coordinates"]]
        distances = [d for d in distances if d is not None]
        return round(sum(distances), 2) if distances else None
    return None


def _generate_numeric_password(length: int = 6) -> str:
    """スマホでの入力・高齢者の視認性を考慮し数字のみの短いパスワードを生成"""
    return "".join(secrets.choice("0123456789") for _ in range(length))


def _get_or_create_api_user(db: Session, requested_username: Optional[str]) -> User:
    username = (requested_username or "API").strip() or "API"
    user = db.query(User).filter(User.username == username).first()
    if user:
        return user

    user = User(
        username=username,
        email=None,
        password_hash=get_password_hash(str(uuid.uuid4())),
        is_readonly=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


# Pydantic models for Calendar Events
class EventBase(BaseModel):
    title: str
    start: datetime
    end: Optional[datetime] = None
    description: Optional[str] = None
    adjust_url: Optional[str] = None

class EventCreate(EventBase):
    pass

class EventSchema(EventBase):
    id: int
    user_id: int

    class Config:
        from_attributes = True


class AdminActivityEditRequest(BaseModel):
    username: str
    activity_type: str
    date: str
    location: str
    memo: Optional[str] = ""
    distance_km: Optional[float] = None


class AdminUserCreateRequest(BaseModel):
    username: str
    email: Optional[str] = None
    password: str
    is_admin: bool = False
    is_readonly: bool = False
    is_editor: bool = False


class AdminUserUpdateRequest(BaseModel):
    username: str
    email: Optional[str] = None
    password: Optional[str] = None   # 空欄なら変更なし
    is_admin: bool = False
    is_readonly: bool = False
    is_editor: bool = False


class FormActivityRequest(BaseModel):
    user_id: Optional[str] = None
    担当者: Optional[str] = None
    activity_type: Optional[str] = None
    活動種別: Optional[str] = None
    date: Optional[str] = None
    日付: Optional[str] = None
    location: Optional[str] = None
    場所: Optional[str] = None
    memo: Optional[str] = None
    メモ: Optional[str] = None
    gpx_file: Optional[str] = None
    gpx_file_content: Optional[str] = None
    gpx_content: Optional[str] = None
    gpx: Optional[str] = None


app = FastAPI(
    title="愛知第12支部活動記録マップ",
    description="支部活動記録マップ",
    version="1.0.0"
)

# CORS設定
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://sanseitoaichi12.f5.si",
        "http://localhost:3000",
        "http://localhost:8000"
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# データベースの初期化
create_tables()

# 選挙ポスター貼りの報告（/poster, /api/poster/...）
app.include_router(poster.router)

# あいさつ回り（/visit, /api/visit/...）
app.include_router(visit.router)

@app.get("/favicon.ico")
async def favicon():
    return FileResponse("frontend/favicon.ico")

templates = Jinja2Templates(directory="frontend")
frontend_path_where = os.path.join(os.path.dirname(__file__), "frontend")

# 新規アカウント申請（支部長の承認制）
# 申請 → 支部長にメール通知 → 確認ページで承認 → 申請者にID・パスワードをメール通知
MAX_PENDING_ACCOUNT_REQUESTS = 30  # いたずらで承認者にメールが大量に届くのを防ぐ上限


def _account_request_page(request: Request, state: str, account_request=None, detail: str = ""):
    return templates.TemplateResponse(request, "account-request.html", {
        "state": state,
        "account_request": account_request,
        "detail": detail,
    })


@app.post("/request-account")
async def request_account(
    username: str = Form(...),
    email: str = Form(...),
    db: Session = Depends(get_db)
):
    # Googleフォームの投稿者名と同じ規則（スペース除去）にそろえ、同じアカウントに記録が紐づくようにする
    username = username.replace(" ", "").replace("　", "").strip()
    email = email.strip()

    if not username or len(username) > 50:
        raise HTTPException(status_code=400, detail="お名前を50文字以内で入力してください")
    try:
        validate_email(email, check_deliverability=False)
    except EmailNotValidError:
        raise HTTPException(status_code=400, detail="メールアドレスの形式が正しくありません")
    if len(email) > 100:
        raise HTTPException(status_code=400, detail="メールアドレスが長すぎます")

    if not APPROVER_EMAILS:
        print("アカウント申請エラー: APPROVER_EMAILS が未設定です")
        raise HTTPException(status_code=503, detail="現在アカウント申請を受け付けられません")

    if db.query(User).filter(User.username == username).first():
        raise HTTPException(status_code=400, detail="このお名前のアカウントは既にあります。ログインできない場合は「パスワードをお忘れですか？」をお試しください")
    if db.query(User).filter(User.email == email).first():
        raise HTTPException(status_code=400, detail="このメールアドレスは既に登録されています")

    accepted_message = "申請を受け付けました。支部長の承認後、メールでログイン情報をお送りします。"

    pending = db.query(AccountRequest).filter(AccountRequest.status == "pending").all()
    if any(r.username == username or r.email == email for r in pending):
        return {"message": accepted_message}  # 承認待ちが既にあるので重複して作らない
    if len(pending) >= MAX_PENDING_ACCOUNT_REQUESTS:
        raise HTTPException(status_code=503, detail="現在申請が混み合っています。時間をおいて再度お試しください")

    account_request = AccountRequest(
        username=username,
        email=email,
        token=secrets.token_urlsafe(32),
        status="pending",
    )
    db.add(account_request)
    db.commit()
    db.refresh(account_request)

    review_url = f"{SITE_URL}/account-requests/{account_request.token}"
    sent = await send_account_request_email(username, email, review_url)
    if not sent:
        # 承認者に届かない申請を残すと再申請もできなくなるため取り消す
        db.delete(account_request)
        db.commit()
        raise HTTPException(status_code=500, detail="申請の送信に失敗しました。時間をおいて再度お試しください")

    return {"message": accepted_message}


def _find_account_request(db: Session, token: str):
    return db.query(AccountRequest).filter(AccountRequest.token == token).first()


# 承認者（支部長）用の確認ページ。開いただけでは承認されない（メールの自動リンク確認による誤承認を防ぐ）
@app.get("/account-requests/{token}", response_class=HTMLResponse)
async def account_request_page(request: Request, token: str, db: Session = Depends(get_db)):
    account_request = _find_account_request(db, token)
    if not account_request:
        return _account_request_page(request, "invalid")
    return _account_request_page(request, account_request.status, account_request)


@app.post("/account-requests/{token}/approve", response_class=HTMLResponse)
async def approve_account_request(request: Request, token: str, db: Session = Depends(get_db)):
    account_request = _find_account_request(db, token)
    if not account_request:
        return _account_request_page(request, "invalid")
    if account_request.status != "pending":
        return _account_request_page(request, account_request.status, account_request)

    # 申請後に同じ名前・メールアドレスのアカウントが作られていないか再確認
    if db.query(User).filter(User.username == account_request.username).first():
        return _account_request_page(request, "error", account_request,
                                     "同じお名前のアカウントが既に存在するため、発行できません。")
    if db.query(User).filter(User.email == account_request.email).first():
        return _account_request_page(request, "error", account_request,
                                     "このメールアドレスは既に別のアカウントで使われているため、発行できません。")

    password = _generate_numeric_password()
    user = User(
        username=account_request.username,
        email=account_request.email,
        password_hash=get_password_hash(password),
        is_readonly=True,
    )
    db.add(user)
    account_request.status = "approved"
    account_request.decided_at = datetime.utcnow()
    try:
        db.flush()
    except Exception as e:
        # 複数の承認者がほぼ同時に承認した場合など
        print(f"アカウント発行エラー: {e}")
        db.rollback()
        return _account_request_page(request, "error", _find_account_request(db, token),
                                     "アカウントを発行できませんでした。ページを開き直して状況をご確認ください。")

    sent = False
    try:
        sent = await send_new_account_email(
            account_request.email, account_request.username, password,
            bcc=APPROVER_EMAILS + [ADMIN_EMAIL],
        )
    except Exception as e:
        print(f"アカウント発行通知メール送信エラー: {e}")
    if not sent:
        # パスワードを伝えられないアカウントを残さない。申請は承認待ちのままなので再度承認できる
        db.rollback()
        return _account_request_page(request, "error", _find_account_request(db, token),
                                     "通知メールの送信に失敗したため、アカウントは発行していません。時間をおいてもう一度お試しください。")

    db.commit()
    return _account_request_page(request, "approved", account_request)


@app.post("/account-requests/{token}/reject", response_class=HTMLResponse)
async def reject_account_request(request: Request, token: str, db: Session = Depends(get_db)):
    account_request = _find_account_request(db, token)
    if not account_request:
        return _account_request_page(request, "invalid")
    if account_request.status == "pending":
        account_request.status = "rejected"
        account_request.decided_at = datetime.utcnow()
        db.commit()
    return _account_request_page(request, account_request.status, account_request)

# ログインページ表示
@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return templates.TemplateResponse(request, "index.html")

# パスワードリセットページ表示
@app.get("/reset-password", response_class=HTMLResponse)
async def reset_password_page(request: Request, token: str = None):
    return templates.TemplateResponse(request, "reset-password.html", {"token": token})

# ログイン
# ログインの有効期間。年配の利用者が多く頻繁な再ログインは負担になるため長めにしている。
# その代わり、試行回数の制限（総当たり対策）と、パスワード変更時の古いログイン無効化を入れている
LOGIN_DAYS = 90
ADMIN_LOGIN_DAYS = 7  # 管理者はユーザー管理や記録の編集ができるため短め

# ログイン試行の回数制限（発行パスワードが数字6桁のため、総当たりを防ぐ）
LOGIN_MAX_FAILURES = 5        # 同じユーザー名で続けて失敗できる回数
LOGIN_IP_MAX_FAILURES = 20    # 同じ接続元から LOGIN_LOCK_MINUTES 内に失敗できる回数（ユーザー名を変えながらの試行対策）
LOGIN_LOCK_MINUTES = 15
LOGIN_LOCKED_MESSAGE = (
    f"ログインに続けて失敗したため、しばらくログインできません。"
    f"{LOGIN_LOCK_MINUTES}分ほど待ってからお試しください"
)
# 失敗した時刻の記録（キー: "user:名前" / "ip:アドレス"）。プロセス内のメモリに持つので再起動で消える
_login_failures: Dict[str, List[datetime]] = {}


def _recent_login_failures(key: str, now: datetime) -> List[datetime]:
    since = now - timedelta(minutes=LOGIN_LOCK_MINUTES)
    recent = [t for t in _login_failures.get(key, []) if t > since]
    if recent:
        _login_failures[key] = recent
    else:
        _login_failures.pop(key, None)
    return recent


@app.post("/login")
async def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db)
):
    now = datetime.utcnow()
    # nginx 経由のため、接続元は X-Real-IP で受け取る
    client_ip = request.headers.get("x-real-ip") or (request.client.host if request.client else "unknown")
    user_key = f"user:{username.strip()}"
    ip_key = f"ip:{client_ip}"

    # ロック中は正しいパスワードでも通さない（通すと総当たりを続けられてしまう）
    if (len(_recent_login_failures(user_key, now)) >= LOGIN_MAX_FAILURES
            or len(_recent_login_failures(ip_key, now)) >= LOGIN_IP_MAX_FAILURES):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=LOGIN_LOCKED_MESSAGE)

    user = db.query(User).filter(User.username == username).first()
    if not user or not verify_password(password, user.password_hash):
        # 存在しないユーザー名でも同じように数える（アカウントの有無を探られないようにする）
        if len(_login_failures) > 5000:
            # 大量の名前で試された場合に記録が増え続けないよう、期限切れの分を掃除する
            for key in list(_login_failures):
                _recent_login_failures(key, now)
        _login_failures.setdefault(user_key, []).append(now)
        _login_failures.setdefault(ip_key, []).append(now)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="ユーザー名またはパスワードが正しくありません"
        )

    _login_failures.pop(user_key, None)

    access_token_expires = timedelta(days=ADMIN_LOGIN_DAYS if user.is_admin else LOGIN_DAYS)
    access_token = create_access_token(
        data={"sub": user.username, "pwv": password_fingerprint(user.password_hash)},
        expires_delta=access_token_expires
    )
    return {"access_token": access_token, "token_type": "bearer"}

# パスワードリセット要求
@app.post("/request-password-reset")
async def request_password_reset(
    email: str = Form(...),
    db: Session = Depends(get_db)
):
    # ユーザー存在確認
    user = db.query(User).filter(User.email == email).first()
    if not user:
        # セキュリティのため、ユーザーが存在しない場合でも成功レスポンスを返す
        return {"message": "パスワードリセット用のメールを送信しました（該当するアカウントが存在する場合）"}
    
    # 既存の未使用トークンを無効化
    db.query(PasswordResetToken).filter(
        PasswordResetToken.user_id == user.id,
        PasswordResetToken.used == False
    ).update({PasswordResetToken.used: True})
    
    # 新しいリセットトークンを生成
    reset_token = str(uuid.uuid4())
    expires_at = datetime.utcnow() + timedelta(hours=24)  # 24時間有効
    
    db_token = PasswordResetToken(
        user_id=user.id,
        token=reset_token,
        expires_at=expires_at
    )
    db.add(db_token)
    db.commit()
    
    # メール送信
    print(f"リセットトークンが生成されました: {reset_token}")
    try:
        email_sent = await send_password_reset_email(user.email, reset_token)
        if email_sent:
            return {"message": "パスワードリセット用のメールを送信しました", "debug_token": reset_token}
        else:
            # メール送信失敗でも一時的に成功レスポンスを返す（デバッグ用）
            print(f"メール送信に失敗しましたが、リセットトークンが生成されました: {reset_token}")
            return {"message": "パスワードリセット用のメールを送信しました", "debug_token": reset_token}
    except Exception as e:
        print(f"メール送信でエラーが発生: {e}")
        print(f"リセットトークン: {reset_token}")
        return {"message": "パスワードリセット用のメールを送信しました", "debug_token": reset_token}

# パスワードリセット実行
@app.post("/reset-password")
async def reset_password(
    token: str = Form(...),
    new_password: str = Form(...),
    db: Session = Depends(get_db)
):
    # トークンの検証
    db_token = db.query(PasswordResetToken).filter(
        PasswordResetToken.token == token,
        PasswordResetToken.used == False,
        PasswordResetToken.expires_at > datetime.utcnow()
    ).first()
    
    if not db_token:
        raise HTTPException(status_code=400, detail="無効なトークンまたは期限切れです")
    
    # ユーザーのパスワードを更新
    user = db.query(User).filter(User.id == db_token.user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="ユーザーが見つかりません")
    
    user.password_hash = get_password_hash(new_password)
    
    # トークンを使用済みにする
    db_token.used = True
    
    db.commit()
    
    # パスワード変更完了メールを送信
    try:
        await send_password_changed_email(user.email)
        print(f"パスワード変更完了メールを送信: {user.email}")
    except Exception as e:
        print(f"パスワード変更完了メール送信エラー: {e}")
    
    return {"message": "パスワードが正常に変更されました"}


class FormUserRegisterRequest(BaseModel):
    username: str
    email: Optional[str] = None


@app.post("/api/forms/register-user", status_code=status.HTTP_200_OK)
async def register_user_from_form(
    payload: FormUserRegisterRequest,
    db: Session = Depends(get_db)
):
    """Googleフォーム投稿者名でアカウントを自動発行し、初期パスワードをメール通知する。
    既に同名アカウントが存在する場合、またはメールアドレスが未入力の場合は何もしない。"""
    username = (payload.username or "").strip()
    email = (payload.email or "").strip() or None

    if not username:
        raise HTTPException(status_code=400, detail="ユーザー名は必須です")

    existing = db.query(User).filter(User.username == username).first()
    if existing:
        # メールアドレス未登録の削除不可アカウント（フォームのメール欄が無かった期間に
        # GPX投稿から自動作成されたもの等）は、パスワードを誰も知らずログインできないため、
        # 入力されたメールアドレスを紐づけてパスワードを発行し直し、通知して救済する
        if email and not existing.email and existing.is_readonly:
            if db.query(User).filter(User.email == email).first():
                return {"created": False, "message": "メールアドレスが他のアカウントで使用中のため紐づけませんでした"}

            password = _generate_numeric_password()
            existing.email = email
            existing.password_hash = get_password_hash(password)
            existing.updated_at = datetime.utcnow()
            db.commit()

            email_sent = False
            try:
                email_sent = await send_new_account_email(email, username, password)
            except Exception as e:
                print(f"アカウント救済通知メール送信エラー: {e}")
            return {"created": False, "email_linked": True, "username": username, "email_sent": email_sent}

        return {"created": False, "message": "既存アカウントのため作成しませんでした"}

    # メールアドレスが無いとパスワード通知ができず中途半端なアカウントになるため作成しない
    if not email:
        return {"created": False, "message": "メールアドレス未入力のため作成しませんでした"}

    # メールアドレスは unique 制約があるため、既に他ユーザーが使用中なら付与しない
    if email:
        email_taken = db.query(User).filter(User.email == email).first()
        if email_taken:
            email = None

    password = _generate_numeric_password()

    user = User(
        username=username,
        email=email,
        password_hash=get_password_hash(password),
        is_readonly=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    email_sent = False
    if email:
        try:
            email_sent = await send_new_account_email(email, username, password)
        except Exception as e:
            print(f"新規アカウント通知メール送信エラー: {e}")

    return {"created": True, "username": username, "email_sent": email_sent}

# Googleフォーム/Apps Script用の登録API
@app.post("/api/forms/activity", status_code=status.HTTP_201_CREATED)
async def create_activity_from_form_api(
    payload: FormActivityRequest,
    db: Session = Depends(get_db)
):
    user_id_value = None
    for key in ["user_id", "担当者(ユーザーID)", "担当者", "responsible_person"]:
        value = getattr(payload, key, None)
        if value not in (None, ""):
            user_id_value = value
            break

    activity_type = payload.activity_type or payload.活動種別
    date_value = payload.date or payload.日付
    location = payload.location or payload.場所
    memo = payload.memo or payload.メモ or ""

    if not activity_type:
        raise HTTPException(status_code=400, detail="活動種別は必須です")
    if not date_value:
        raise HTTPException(status_code=400, detail="日付は必須です")
    if not location:
        raise HTTPException(status_code=400, detail="場所は必須です")

    gpx_content = None
    gpx_filename = None
    for key in ["gpx_file", "GPXファイルの登録", "gpx_file_content", "gpx_content", "gpx", "gpx_file_registration"]:
        value = getattr(payload, key, None)
        if value not in (None, ""):
            gpx_content = str(value)
            break

    activity_date = _parse_activity_date(date_value)
    user = _get_or_create_api_user(db, str(user_id_value) if user_id_value is not None else "API")

    polygon_coordinates = None
    latitude = None
    longitude = None
    distance_km = None
    if gpx_content:
        segments = _extract_gpx_segments(gpx_content)
        if segments:
            track_geojson = _build_track_geojson(segments)
            polygon_coordinates = json.dumps(track_geojson)
            latitude = segments[0][0][1]
            longitude = segments[0][0][0]
            distance_km = _geometry_distance_km(track_geojson["geometry"])

    db_activity = Activity(
        user_id=user.id,
        activity_type=str(activity_type),
        location=str(location),
        location_name=None,
        latitude=latitude,
        longitude=longitude,
        polygon_coordinates=polygon_coordinates,
        gpx_content=gpx_content,
        date=activity_date,
        memo=str(memo),
        distance_km=distance_km
    )
    db.add(db_activity)
    db.commit()
    db.refresh(db_activity)

    return {
        "message": "活動記録を登録しました",
        "activity_id": db_activity.id,
        "user_id": user.username,
        "gpx_saved": bool(gpx_content),
        "gpx_filename": gpx_filename,
    }


# ---- 活動記録マップからの歩行ログ付き活動報告（ルートヒストリー＋Googleフォームの置き換え） ----
MAX_REPORT_PHOTOS = 10
MAX_REPORT_PHOTO_BYTES = 5 * 1024 * 1024


def _parse_activity_report(raw: str) -> ActivityReport:
    try:
        report = ActivityReport.model_validate_json(raw)
        parse_date(report.date)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="報告内容の形式が正しくありません") from exc
    _check_report_activity_type(report)
    return report


def _check_report_activity_type(report: ActivityReport):
    if report.activity_type not in REPORT_ACTIVITY_TYPES:
        raise HTTPException(status_code=400, detail="この画面から報告できない活動種類です")


@app.get("/api/reports/activity/rooms")
async def activity_report_rooms(current_user: User = Depends(get_current_user)):
    """報告画面で選べるChatworkの投稿先"""
    return {"rooms": chatwork_service.report_rooms(bool(current_user.is_admin))}


@app.post("/api/reports/activity/preview")
async def preview_activity_report(
    report: ActivityReport,
    current_user: User = Depends(get_current_user),
):
    """投稿前の確認用。実際の投稿と同じ関数で本文を組み立てて返す"""
    try:
        parse_date(report.date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="日付の形式が正しくありません") from exc
    _check_report_activity_type(report)
    return {"message": build_message(report, current_user.username)}


@app.post("/api/reports/activity", status_code=status.HTTP_201_CREATED)
async def create_activity_report(
    report: str = Form(...),
    photos: List[UploadFile] = File(default=[]),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """歩行ログ付きの活動報告（ポスティング・街宣車活動）を登録し、Chatworkに投稿する。
    Chatworkへの投稿に失敗しても、活動記録の登録は成功として扱う（結果はレスポンスで返す）"""

    data = _parse_activity_report(report)
    segments = clean_segments(data.segments)
    if not segments:
        raise HTTPException(status_code=400, detail="歩行ログ（ルート）がありません")
    if not data.area.strip():
        raise HTTPException(status_code=400, detail="活動エリアを入力してください")
    if len(photos) > MAX_REPORT_PHOTOS:
        raise HTTPException(status_code=400, detail=f"写真は{MAX_REPORT_PHOTOS}枚までです")

    images = []
    for i, photo in enumerate(photos, start=1):
        content = await photo.read()
        if not content:
            continue
        if len(content) > MAX_REPORT_PHOTO_BYTES:
            raise HTTPException(status_code=400, detail="写真のサイズが大きすぎます")
        if not (photo.content_type or "").startswith("image/"):
            raise HTTPException(status_code=400, detail="写真以外のファイルは添付できません")
        images.append((f"photo{i}.jpg", content))

    # 1. 活動記録として保存
    track_segments = lonlat_only(segments)
    track_geojson = _build_track_geojson(track_segments)
    activity_date = parse_date(data.date)
    db_activity = Activity(
        user_id=current_user.id,
        activity_type=data.activity_type,
        location=data.area.strip()[:255],
        location_name=None,
        latitude=track_segments[0][0][1],
        longitude=track_segments[0][0][0],
        polygon_coordinates=json.dumps(track_geojson),
        gpx_content=build_gpx(segments, f"{data.date} {current_user.username} {data.area.strip()}"),
        date=activity_date,
        memo=build_memo(data),
        distance_km=_geometry_distance_km(track_geojson["geometry"]),
    )
    db.add(db_activity)
    db.commit()
    db.refresh(db_activity)

    # 2. 軌跡画像を作り、写真の後ろに付けてChatworkに投稿（GASと同じ順番）
    message = build_message(data, current_user.username)
    map_image = await run_in_threadpool(chatwork_service.generate_track_map_image, track_segments)
    if map_image:
        images.append(("routeMap.jpg", map_image))
    try:
        chatwork_result = await run_in_threadpool(
            chatwork_service.post_report_to_rooms, message, images, data.room_ids, bool(current_user.is_admin))
    except Exception as e:
        print(f"Chatwork投稿エラー: {e}")
        chatwork_result = {"posted": False, "rooms": [], "skipped_reason": "投稿中にエラーが発生しました"}

    # 3. Googleフォームの回答シートにも1行残す（集計用）。失敗しても登録は成功扱い
    try:
        sheet_result = await run_in_threadpool(
            sheet_service.append_report, sheet_service.build_row_values(data, current_user.username))
    except Exception as e:
        print(f"スプレッドシート書き込みエラー: {e}")
        sheet_result = {"saved": False, "row": None, "unmatched": [], "skipped_reason": "書き込み中にエラーが発生しました"}

    return {
        "message": "活動記録を登録しました",
        "activity_id": db_activity.id,
        "distance_km": db_activity.distance_km,
        "map_image": bool(map_image),
        "chatwork": chatwork_result,
        "sheet": sheet_result,
    }


# 活動記録作成
@app.post("/activities")
async def create_activity(
    activity_type: str = Form(...),
    location: str = Form(...),
    date: str = Form(...),
    memo: str = Form(""),
    latitude: float = Form(None),
    longitude: float = Form(None),
    location_name: str = Form(None),
    polygon_coordinates: str = Form(None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    activity_date = datetime.fromisoformat(date)

    distance_km = None
    if polygon_coordinates:
        try:
            geo = json.loads(polygon_coordinates)
            geom = geo.get("geometry", geo)
            distance_km = _geometry_distance_km(geom)
        except Exception:
            pass

    db_activity = Activity(
        user_id=current_user.id,
        activity_type=activity_type,
        location=location,
        location_name=location_name,
        latitude=latitude,
        longitude=longitude,
        polygon_coordinates=polygon_coordinates,
        date=activity_date,
        memo=memo,
        distance_km=distance_km
    )
    db.add(db_activity)
    db.commit()
    db.refresh(db_activity)
    return db_activity

# 活動記録一覧取得
@app.get("/activities")
async def get_activities(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    activities = db.query(Activity).filter(Activity.user_id == current_user.id).all()
    
    # ポリゴンデータ含め、すべてのフィールドを返す
    return [
        {
            "id": activity.id,
            "activity_type": activity.activity_type,
            "location": activity.location,
            "location_name": activity.location_name,
            "latitude": activity.latitude,
            "longitude": activity.longitude,
            "polygon_coordinates": activity.polygon_coordinates,
            "date": activity.date.isoformat(),
            "memo": activity.memo,
            "distance_km": activity.distance_km,
            "created_at": activity.created_at.isoformat()
        }
        for activity in activities
    ]

# 現在のユーザー情報取得
@app.get("/user/me")
async def get_current_user_info(current_user: User = Depends(get_current_user)):
    return {
        "id": current_user.id,
        "username": current_user.username,
        "email": current_user.email,
        "is_admin": current_user.is_admin,
        "is_readonly": current_user.is_readonly,
        "is_editor": current_user.is_editor,
        "can_visit": bool(current_user.can_visit),
    }

@app.get("/admin/users")
async def list_admin_users(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="管理者権限が必要です")

    users = db.query(User).order_by(User.id).all()
    return [_user_response(user) for user in users]


def _can_edit_any_activity(user: User) -> bool:
    """他人の記録も編集・削除できるか（管理者と記録編集者）"""
    return bool(user.is_admin or user.is_editor) and not user.is_readonly


def _normalize_permissions(user: User) -> None:
    """権限の組み合わせを整える。管理者は記録編集者の権限を含むので編集者フラグは外す。
    削除不可は管理者・記録編集者と両立しないので、強い権限が付いていれば削除不可を外す"""
    if user.is_admin:
        user.is_editor = False
        user.is_readonly = False
    elif user.is_editor:
        user.is_readonly = False


def _user_response(user: User) -> dict:
    return {
        "id": user.id,
        "username": user.username,
        "email": user.email,
        "is_admin": user.is_admin,
        "is_readonly": user.is_readonly,
        "is_editor": user.is_editor,
        "created_at": user.created_at.isoformat() if user.created_at else None,
        "updated_at": user.updated_at.isoformat() if user.updated_at else None,
    }


@app.post("/admin/users")
async def admin_create_user(
    body: AdminUserCreateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="管理者権限が必要です")

    if db.query(User).filter(User.username == body.username).first():
        raise HTTPException(status_code=400, detail="このユーザー名は既に使用されています")

    if body.email and db.query(User).filter(User.email == body.email).first():
        raise HTTPException(status_code=400, detail="このメールアドレスは既に使用されています")

    new_user = User(
        username=body.username,
        email=body.email or None,
        password_hash=get_password_hash(body.password),
        is_admin=body.is_admin,
        is_readonly=body.is_readonly,
        is_editor=body.is_editor,
    )
    _normalize_permissions(new_user)
    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    return _user_response(new_user)


@app.put("/admin/users/{user_id}")
async def admin_update_user(
    user_id: int,
    body: AdminUserUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="管理者権限が必要です")

    target = db.query(User).filter(User.id == user_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="ユーザーが見つかりません")

    # ユーザー名重複チェック（自分自身は除外）
    if body.username != target.username:
        if db.query(User).filter(User.username == body.username).first():
            raise HTTPException(status_code=400, detail="このユーザー名は既に使用されています")

    # メール重複チェック（自分自身は除外）
    if body.email and body.email != target.email:
        if db.query(User).filter(User.email == body.email).first():
            raise HTTPException(status_code=400, detail="このメールアドレスは既に使用されています")

    target.username = body.username
    target.email = body.email or None

    if body.password and body.password.strip():
        target.password_hash = get_password_hash(body.password)

    target.is_admin = body.is_admin
    target.is_readonly = body.is_readonly
    target.is_editor = body.is_editor
    _normalize_permissions(target)

    target.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(target)
    return _user_response(target)


@app.post("/admin/users/{user_id}/toggle-readonly")
async def toggle_readonly_user(
    user_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="管理者権限が必要です")

    target_user = db.query(User).filter(User.id == user_id).first()
    if not target_user:
        raise HTTPException(status_code=404, detail="ユーザーが見つかりません")

    target_user.is_readonly = not target_user.is_readonly
    # 削除不可にする場合は管理者・記録編集者の権限を外す（相互排他）
    if target_user.is_readonly:
        target_user.is_admin = False
        target_user.is_editor = False
    db.commit()
    return _user_response(target_user)

@app.post("/admin/users/{user_id}/toggle-admin")
async def toggle_admin_user(
    user_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="管理者権限が必要です")

    target_user = db.query(User).filter(User.id == user_id).first()
    if not target_user:
        raise HTTPException(status_code=404, detail="ユーザーが見つかりません")

    target_user.is_admin = not target_user.is_admin
    _normalize_permissions(target_user)
    db.commit()
    return _user_response(target_user)


@app.post("/admin/users/{user_id}/toggle-editor")
async def toggle_editor_user(
    user_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """記録編集者（他人の記録も編集・削除できる。ユーザー管理は不可）の付与・解除"""
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="管理者権限が必要です")

    target_user = db.query(User).filter(User.id == user_id).first()
    if not target_user:
        raise HTTPException(status_code=404, detail="ユーザーが見つかりません")
    if target_user.is_admin:
        raise HTTPException(status_code=400, detail="管理者は記録編集者の権限を含んでいます")

    target_user.is_editor = not target_user.is_editor
    _normalize_permissions(target_user)
    db.commit()
    return _user_response(target_user)

# すべての活動記録を取得（支部全体）
@app.get("/activities/all")
async def get_all_activities(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    activities = db.query(Activity).join(User).all()
    return [
        {
            "id": activity.id,
            "user_id": activity.user_id,
            "username": activity.user.username,
            "activity_type": activity.activity_type,
            "location": activity.location,
            "location_name": activity.location_name,
            "latitude": activity.latitude,
            "longitude": activity.longitude,
            "polygon_coordinates": activity.polygon_coordinates,
            "date": activity.date.isoformat(),
            "memo": activity.memo,
            "distance_km": activity.distance_km,
            "created_at": activity.created_at.isoformat()
        }
        for activity in activities
    ]

# 活動記録更新
@app.put("/activities/{activity_id}")
async def update_activity(
    activity_id: int,
    activity_type: str = Form(...),
    location: str = Form(...),
    date: str = Form(...),
    memo: str = Form(""),
    latitude: float = Form(None),
    longitude: float = Form(None),
    location_name: str = Form(None),
    polygon_coordinates: str = Form(None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    activity = db.query(Activity).filter(Activity.id == activity_id).first()
    
    if not activity:
        raise HTTPException(status_code=404, detail="Activity not found")
    if activity.user_id != current_user.id and not _can_edit_any_activity(current_user):
        raise HTTPException(status_code=403, detail="この記録を編集する権限がありません")
    
    activity.activity_type = activity_type
    activity.location = location
    activity.location_name = location_name
    activity.latitude = latitude
    activity.longitude = longitude
    activity.polygon_coordinates = polygon_coordinates
    activity.date = datetime.fromisoformat(date)
    activity.memo = memo
    db.commit()
    return activity

# 活動記録削除
@app.delete("/activities/{activity_id}")
async def delete_activity(
    activity_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    activity = db.query(Activity).filter(Activity.id == activity_id).first()

    if not activity:
        raise HTTPException(status_code=404, detail="Activity not found")
    if current_user.is_readonly:
        # 削除不可アカウントは、記録の登録と自分の記録の編集はできるが、削除はできない
        raise HTTPException(status_code=403, detail="削除不可アカウントのため削除はできません")
    if activity.user_id != current_user.id and not _can_edit_any_activity(current_user):
        raise HTTPException(status_code=403, detail="この記録を削除する権限がありません")

    db.delete(activity)
    db.commit()
    return {"message": "Activity deleted successfully"}


# 管理者による活動記録編集（担当者変更を含む）
@app.put("/admin/activities/{activity_id}")
async def admin_update_activity(
    activity_id: int,
    body: AdminActivityEditRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if not _can_edit_any_activity(current_user):
        raise HTTPException(status_code=403, detail="管理者または記録編集者の権限が必要です")

    activity = db.query(Activity).filter(Activity.id == activity_id).first()
    if not activity:
        raise HTTPException(status_code=404, detail="活動記録が見つかりません")

    # 担当者名からユーザーを検索
    target_user = db.query(User).filter(User.username == body.username).first()
    if not target_user:
        raise HTTPException(status_code=404, detail=f"ユーザー '{body.username}' が見つかりません")

    activity.user_id = target_user.id
    activity.activity_type = body.activity_type
    activity.location = body.location
    activity.memo = body.memo or ""
    activity.distance_km = body.distance_km
    activity.date = _parse_activity_date(body.date)
    db.commit()
    db.refresh(activity)

    return {
        "id": activity.id,
        "username": target_user.username,
        "activity_type": activity.activity_type,
        "location": activity.location,
        "memo": activity.memo,
        "distance_km": activity.distance_km,
        "date": activity.date.isoformat(),
    }


# メインページ
@app.get("/", response_class=HTMLResponse)
async def root(request: Request):
    return templates.TemplateResponse(request, "activity.html")

@app.get("/activity", response_class=HTMLResponse)
async def activity_page(request: Request):
    return templates.TemplateResponse(request, "activity.html")

@app.get("/calendar", response_class=HTMLResponse)
async def calendar_page(request: Request):
    return templates.TemplateResponse(request, "calendar.html")

# 現在地の町名表示（街宣車用）：ログイン不要で公開
@app.get("/where")
async def where_page():
    return FileResponse(os.path.join(frontend_path_where, "where.html"))

# --- Calendar Event Endpoints ---
@app.get("/events", response_model=List[EventSchema])
async def get_events(
    db: Session = Depends(get_db),
    # current_user: User = Depends(get_current_user) # 公開アクセスに変更
):
    events = db.query(Event).all()
    return events

@app.post("/events", response_model=EventSchema)
async def create_event(
    event: EventCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    db_event = Event(
        **event.dict(),
        user_id=current_user.id
    )
    db.add(db_event)
    db.commit()
    db.refresh(db_event)
    return db_event

@app.put("/events/{event_id}", response_model=EventSchema)
async def update_event(
    event_id: int,
    event: EventCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    db_event = db.query(Event).filter(Event.id == event_id).first()
    if not db_event:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Event not found")
    
    if db_event.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized to edit this event")

    for var, value in vars(event).items():
        setattr(db_event, var, value) if value is not None else None

    db.add(db_event)
    db.commit()
    db.refresh(db_event)
    return db_event

@app.delete("/events/{event_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_event(
    event_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    db_event = db.query(Event).filter(Event.id == event_id).first()
    if not db_event:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Event not found")
    
    # 本人しか削除できないようにチェック
    if db_event.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized to delete this event")
        
    db.delete(db_event)
    db.commit()
    return

frontend_path = os.path.join(os.path.dirname(__file__), "frontend")
app.mount("/static", StaticFiles(directory=frontend_path), name="static")
