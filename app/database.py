from sqlalchemy import create_engine, Column, Integer, String, DateTime, Text, ForeignKey, Float, Double, Boolean, inspect, text
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker, relationship
from datetime import datetime
from visit_crypto import EncryptedFloat, EncryptedText
import os
import time
import json
import math
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

def _haversine_km(coords):
    R = 6371
    total = 0.0
    for i in range(1, len(coords)):
        lon1, lat1 = coords[i-1][0], coords[i-1][1]
        lon2, lat2 = coords[i][0], coords[i][1]
        dlat = math.radians(lat2 - lat1)
        dlon = math.radians(lon2 - lon1)
        a = (math.sin(dlat/2)**2
             + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon/2)**2)
        total += R * 2 * math.asin(math.sqrt(a))
    return round(total, 2)

DATABASE_URL = os.getenv("DATABASE_URL", "mysql+pymysql://app_user:app_password@mysql:3306/team_activities")

engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,   # 使用前にコネクションの死活確認（切れていれば自動再接続）
    pool_recycle=3600,    # 1時間でコネクションを再作成（MySQLのwait_timeout対策）
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()

class User(Base):
    __tablename__ = "users"
    
    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(50), unique=True, index=True, nullable=False)
    email = Column(String(100), unique=True, index=True, nullable=True)
    password_hash = Column(String(255), nullable=False)
    is_admin = Column(Boolean, default=False, nullable=False)
    is_readonly = Column(Boolean, default=False, nullable=False)
    is_editor = Column(Boolean, default=False, nullable=False)   # 記録編集者：他人の記録も編集・削除できる（ユーザー管理は不可）
    can_visit = Column(Boolean, default=False, nullable=False)   # あいさつ回りの名簿（支援者の個人情報）を見られる
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=True)
    
    activities = relationship("Activity", back_populates="user")
    events = relationship("Event", back_populates="user")

class Activity(Base):
    __tablename__ = "activities"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    activity_type = Column(String(50), nullable=False)  # ポスター掲示、ポスティング、辻立ち等
    location = Column(String(255), nullable=False)      # 場所
    location_name = Column(String(255))                 # 逆ジオコーディングで取得した場所名
    latitude = Column(Float)                            # 緯度（中心点またはポイント）
    longitude = Column(Float)                           # 経度（中心点またはポイント）
    polygon_coordinates = Column(MEDIUMTEXT)             # GeoJSON形式のポリゴン座標データ
    gpx_content = Column(MEDIUMTEXT)                    # GPXファイルの元データ
    distance_km = Column(Float, nullable=True)          # 歩行距離（km）
    date = Column(DateTime, nullable=False)             # 実施日
    memo = Column(Text)                                 # メモ
    created_at = Column(DateTime, default=datetime.utcnow)
    
    user = relationship("User", back_populates="activities")

class Event(Base):
    __tablename__ = "events"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    title = Column(String(100), nullable=False)
    start = Column(DateTime, nullable=False)
    end = Column(DateTime, nullable=True)
    description = Column(Text, nullable=True)
    adjust_url = Column(String(255), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    user = relationship("User", back_populates="events")

class PasswordResetToken(Base):
    __tablename__ = "password_reset_tokens"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    token = Column(String(255), unique=True, index=True, nullable=False)
    expires_at = Column(DateTime, nullable=False)
    used = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    
    user = relationship("User")


class AccountRequest(Base):
    """ログイン画面からの新規アカウント申請（支部長の承認待ち）"""
    __tablename__ = "account_requests"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(50), nullable=False)
    email = Column(String(100), nullable=False)
    token = Column(String(255), unique=True, index=True, nullable=False)  # 承認用リンクの合言葉
    status = Column(String(20), default="pending", nullable=False)        # pending / approved / rejected
    created_at = Column(DateTime, default=datetime.utcnow)
    decided_at = Column(DateTime, nullable=True)


class PosterElection(Base):
    """ポスター貼り：選挙ごとの掲示板セット。token を含むURLを配れば、ログインなしで報告できる"""
    __tablename__ = "poster_elections"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    token = Column(String(64), unique=True, index=True, nullable=False)  # 報告用URLの合言葉
    is_active = Column(Boolean, default=True, nullable=False)            # False なら報告を受け付けない
    created_at = Column(DateTime, default=datetime.utcnow)

    boards = relationship("PosterBoard", back_populates="election", cascade="all, delete-orphan")
    photos = relationship("PosterPhoto", back_populates="election", cascade="all, delete-orphan")


class PosterBoard(Base):
    """ポスター掲示板1か所（MyMapのピン1つ）"""
    __tablename__ = "poster_boards"

    id = Column(Integer, primary_key=True, index=True)
    election_id = Column(Integer, ForeignKey("poster_elections.id"), nullable=False, index=True)
    number = Column(String(50), nullable=False)       # 掲示板番号（ピン名の先頭の番号。無ければピン名）
    name = Column(String(255), nullable=False)        # ピン名そのまま
    description = Column(Text, nullable=True)         # ピンの説明（住所など）
    latitude = Column(Double, nullable=False)        # 倍精度（FLOATだと経度で最大1m強ずれる）
    longitude = Column(Double, nullable=False)
    sort_key = Column(Integer, default=0, nullable=False)
    group_no = Column(Integer, nullable=True)         # 手分けするグループ（1〜）。距離の近い掲示板どうしでまとめる

    election = relationship("PosterElection", back_populates="boards")
    photos = relationship("PosterPhoto", back_populates="board")


class PosterPhoto(Base):
    """撮影された写真。board_id が入っていれば、その掲示板は貼り終わり"""
    __tablename__ = "poster_photos"

    id = Column(Integer, primary_key=True, index=True)
    election_id = Column(Integer, ForeignKey("poster_elections.id"), nullable=False, index=True)
    board_id = Column(Integer, ForeignKey("poster_boards.id"), nullable=True, index=True)
    reporter = Column(String(50), nullable=False)
    latitude = Column(Double, nullable=True)         # 撮影した場所（掲示板の目の前）。倍精度
    longitude = Column(Double, nullable=True)
    accuracy_m = Column(Float, nullable=True)
    address = Column(String(255), nullable=True)
    distance_m = Column(Float, nullable=True)         # 撮影位置から掲示板までの距離
    file_name = Column(String(100), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    election = relationship("PosterElection", back_populates="photos")
    board = relationship("PosterBoard", back_populates="photos")


class VisitList(Base):
    """あいさつ回り：取り込んだ名簿1つ"""
    __tablename__ = "visit_lists"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(EncryptedText(), nullable=False)
    created_by = Column(String(50), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    # 元の名簿の見出し行・列の対応・文字コード（JSON）。書き出すときに元の様式を保つため
    source_meta = Column(EncryptedText(long=True), nullable=True)

    people = relationship("VisitPerson", back_populates="visit_list", cascade="all, delete-orphan")
    routes = relationship("VisitRoute", back_populates="visit_list", cascade="all, delete-orphan")


class VisitPerson(Base):
    """あいさつ回り：名簿の1人。個人情報なので、APIは「名簿の閲覧可」の人にだけ返す。個人を特定できる列は暗号化して保存する（visit_crypto.py）"""
    __tablename__ = "visit_people"

    id = Column(Integer, primary_key=True, index=True)
    list_id = Column(Integer, ForeignKey("visit_lists.id"), nullable=False, index=True)
    row_no = Column(Integer, nullable=False)          # 名簿での並び順
    name = Column(EncryptedText(), nullable=False)
    kana = Column(EncryptedText(), nullable=True)
    rank = Column(EncryptedText(), nullable=True)
    age = Column(EncryptedText(), nullable=True)
    memo = Column(EncryptedText(), nullable=True)
    tag = Column(EncryptedText(), nullable=True)
    zipcode = Column(EncryptedText(), nullable=True)
    address = Column(EncryptedText(), nullable=False)     # 市区町村〜番地・号
    building = Column(EncryptedText(), nullable=True)     # 建物名・部屋番号
    source_row = Column(EncryptedText(), nullable=True)   # 元の名簿の行（JSONの配列）。住所を書き換えるとここも書き換える
    address_edited = Column(Boolean, default=False, nullable=False)   # 住所を手で書き換えた
    latitude = Column(EncryptedFloat(), nullable=True)
    longitude = Column(EncryptedFloat(), nullable=True)
    geo_level = Column(String(10), nullable=False)    # exact 番地まで一致 / near 近い番地 / town 町の中心 / none 不明 / manual 手で直した
    district = Column(String(50), nullable=True)      # 小学校区
    near_border = Column(Boolean, default=False, nullable=False)  # 学区の境目のすぐ近く
    status = Column(String(10), default="", nullable=False)       # "" 未訪問 / done 訪問済み / absent 不在
    visit_note = Column(EncryptedText(), nullable=True)
    reaction = Column(EncryptedText(), nullable=True)     # 訪問したときの反応（◎ 〇 △ レ ×）。後で集計する
    roster_obtained = Column(Boolean, default=False, nullable=False)  # 後援会名簿に住所・氏名を書いてもらえた
    visited_at = Column(DateTime, nullable=True)
    visited_by = Column(String(50), nullable=True)

    visit_list = relationship("VisitList", back_populates="people")


class VisitRoute(Base):
    """あいさつ回り：小学校区ごとに作ったルート（1学区に1つ。作り直すと置き換える）"""
    __tablename__ = "visit_routes"

    id = Column(Integer, primary_key=True, index=True)
    list_id = Column(Integer, ForeignKey("visit_lists.id"), nullable=False, index=True)
    district = Column(String(50), nullable=False)
    per_course = Column(Integer, nullable=False)
    courses = Column(EncryptedText(long=True), nullable=False)  # コースごとの回る順と道のり（JSON）
    stale = Column(Boolean, default=False, nullable=False)                      # 作った後に位置を直した
    created_at = Column(DateTime, default=datetime.utcnow)

    visit_list = relationship("VisitList", back_populates="routes")


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def create_tables():
    max_retries = 10
    retry_delay = 5
    
    for attempt in range(max_retries):
        try:
            Base.metadata.create_all(bind=engine)
            inspector = inspect(engine)
            if "activities" in inspector.get_table_names():
                activity_columns = {column["name"] for column in inspector.get_columns("activities")}
                if "gpx_content" not in activity_columns:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE activities ADD COLUMN gpx_content MEDIUMTEXT"))
                else:
                    # TEXT → MEDIUMTEXT へのアップグレード
                    col_type = {c["name"]: c["type"] for c in inspector.get_columns("activities")}
                    for col in ("gpx_content", "polygon_coordinates"):
                        if col in col_type and "mediumtext" not in str(col_type[col]).lower():
                            with engine.begin() as conn:
                                conn.execute(text(f"ALTER TABLE activities MODIFY COLUMN {col} MEDIUMTEXT"))
            if "users" in inspector.get_table_names():
                user_columns = {column["name"] for column in inspector.get_columns("users")}
                if "is_admin" not in user_columns:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE users ADD COLUMN is_admin BOOLEAN NOT NULL DEFAULT FALSE"))
                if "is_readonly" not in user_columns:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE users ADD COLUMN is_readonly BOOLEAN NOT NULL DEFAULT FALSE"))
                if "is_editor" not in user_columns:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE users ADD COLUMN is_editor BOOLEAN NOT NULL DEFAULT FALSE"))
                if "can_visit" not in user_columns:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE users ADD COLUMN can_visit BOOLEAN NOT NULL DEFAULT FALSE"))
                if "updated_at" not in user_columns:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE users ADD COLUMN updated_at DATETIME NULL"))
            if "activities" in inspector.get_table_names():
                activity_columns = {column["name"] for column in inspector.get_columns("activities")}
                if "distance_km" not in activity_columns:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE activities ADD COLUMN distance_km FLOAT"))
                        # 既存GPXデータから距離をバックフィル
                        rows = conn.execute(text(
                            "SELECT id, polygon_coordinates FROM activities WHERE polygon_coordinates IS NOT NULL"
                        )).fetchall()
                        for row in rows:
                            try:
                                geo = json.loads(row[1])
                                geom = geo.get("geometry", geo)
                                if geom.get("type") == "LineString":
                                    coords = geom["coordinates"]
                                    dist = _haversine_km(coords)
                                    conn.execute(text(
                                        "UPDATE activities SET distance_km = :d WHERE id = :id"
                                    ), {"d": dist, "id": row[0]})
                            except Exception:
                                pass
            for table in ("poster_boards", "poster_photos"):
                # 座標を FLOAT（単精度）から DOUBLE へ。単精度だと経度で最大1m強ずれ、写真で直した位置の精度が落ちる
                if table in inspector.get_table_names() and engine.dialect.name == "mysql":
                    types = {c["name"]: str(c["type"]).upper() for c in inspector.get_columns(table)}
                    for col, null in (("latitude", "NULL" if table == "poster_photos" else "NOT NULL"),
                                      ("longitude", "NULL" if table == "poster_photos" else "NOT NULL")):
                        if types.get(col, "").startswith("FLOAT"):
                            with engine.begin() as conn:
                                conn.execute(text(f"ALTER TABLE {table} MODIFY {col} DOUBLE {null}"))
            if "poster_boards" in inspector.get_table_names():
                board_columns = {column["name"] for column in inspector.get_columns("poster_boards")}
                if "group_no" not in board_columns:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE poster_boards ADD COLUMN group_no INT NULL"))
            if "visit_lists" in inspector.get_table_names():
                # あいさつ回り：元の名簿の様式を保って書き出すための列（暗号化して入れるので TEXT）
                if "source_meta" not in {c["name"] for c in inspector.get_columns("visit_lists")}:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE visit_lists ADD COLUMN source_meta MEDIUMTEXT NULL"))
                people_columns = {c["name"] for c in inspector.get_columns("visit_people")}
                if "source_row" not in people_columns:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE visit_people ADD COLUMN source_row TEXT NULL"))
                if "reaction" not in people_columns:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE visit_people ADD COLUMN reaction TEXT NULL"))
                if "roster_obtained" not in people_columns:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE visit_people ADD COLUMN roster_obtained BOOLEAN NOT NULL DEFAULT FALSE"))
                if "address_edited" not in people_columns:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE visit_people ADD COLUMN address_edited BOOLEAN NOT NULL DEFAULT FALSE"))
            print("Database tables created successfully!")
            return
        except Exception as e:
            print(f"Attempt {attempt + 1}/{max_retries} failed: {e}")
            if attempt < max_retries - 1:
                print(f"Retrying in {retry_delay} seconds...")
                time.sleep(retry_delay)
            else:
                print("Failed to create database tables after all retries")
                raise