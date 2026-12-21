"""あいさつ回りの名簿を暗号化してデータベースに保存する（データベースやバックアップのファイルだけが漏れても読めないように）

鍵は環境変数 VISIT_DATA_KEY、無ければ instance/visit_data.key（初回に自動で作る）。
鍵はデータベースのバックアップには含まれない。鍵を失うと名簿は読めなくなるが、元の名簿ファイルを読み込み直せば戻る。
サーバーをまるごと乗っ取られた場合は鍵も読まれるので、この暗号化では守れない。
"""
import os
import threading
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy.types import Text, TypeDecorator

KEY_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "instance", "visit_data.key")
_lock = threading.Lock()
_fernet: Optional[Fernet] = None


def _get() -> Fernet:
    global _fernet
    with _lock:
        if _fernet is None:
            key = os.getenv("VISIT_DATA_KEY", "").strip().encode()
            if not key:
                os.makedirs(os.path.dirname(KEY_PATH), mode=0o700, exist_ok=True)
                try:   # 無いときだけ作る（既にあれば上書きしない）
                    fd = os.open(KEY_PATH, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(fd, "wb") as f:
                        f.write(Fernet.generate_key())
                except FileExistsError:
                    pass
                with open(KEY_PATH, "rb") as f:
                    key = f.read().strip()
            _fernet = Fernet(key)
        return _fernet


def encrypt(text: str) -> str:
    return _get().encrypt(text.encode("utf-8")).decode("ascii")


def decrypt(token: str) -> str:
    try:
        return _get().decrypt(token.encode("ascii")).decode("utf-8")
    except InvalidToken:
        raise ValueError("名簿の暗号を解けません。暗号の鍵（instance/visit_data.key）が変わった可能性があります")


class EncryptedText(TypeDecorator):
    """文字列を暗号化して保存する列。long=True はMySQLで MEDIUMTEXT（16MBまで）にする。
    with_variant() で型を差し替えると暗号化されなくなるので、長さはここで切り替える"""
    impl = Text
    cache_ok = True

    def __init__(self, long: bool = False):
        super().__init__()
        self.long = long

    def load_dialect_impl(self, dialect):
        if self.long and dialect.name == "mysql":
            from sqlalchemy.dialects.mysql import MEDIUMTEXT
            return dialect.type_descriptor(MEDIUMTEXT())
        return dialect.type_descriptor(Text())

    def process_bind_param(self, value, dialect):
        return None if value is None else encrypt(str(value))

    def process_result_value(self, value, dialect):
        return None if value is None else decrypt(value)


class EncryptedFloat(EncryptedText):
    """数値（緯度・経度）を暗号化して保存する列"""
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return None if value is None else encrypt(repr(float(value)))

    def process_result_value(self, value, dialect):
        return None if value is None else float(decrypt(value))
