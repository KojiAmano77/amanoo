"""Excel（.xlsx）の中身を、CSVと同じ「行ごとの文字列のリスト」にする（標準ライブラリだけで読む）"""
import io
import re
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from typing import List

MAX_PART_BYTES = 60 * 1024 * 1024   # 展開後の大きさの上限（小さく圧縮した巨大ファイルでメモリを使い切らないため）
MAX_COLUMNS = 200
_REL_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


class XlsxError(ValueError):
    pass


def _part(zf: zipfile.ZipFile, name: str):
    try:
        info = zf.getinfo(name)
    except KeyError:
        return None
    if info.file_size > MAX_PART_BYTES:
        raise XlsxError("Excelファイルの中身が大きすぎます")
    data = zf.read(info)
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise XlsxError("このExcelファイルは読み込めません")
    return ET.fromstring(data)


def _text(el) -> str:
    """文字列の本文だけを取り出す（Excelが持つふりがな <rPh> は除く）"""
    return "".join(t.text or "" for t in [*el.findall("{*}t"), *el.findall("{*}r/{*}t")])


def _date_styles(zf) -> set:
    """日付の表示形式が付いている書式の番号"""
    root = _part(zf, "xl/styles.xml")
    if root is None:
        return set()
    dates = {*range(14, 18), 22, *range(27, 32), 36, *range(50, 59)}   # Excelに最初からある日付の形式
    for f in root.findall("{*}numFmts/{*}numFmt"):
        code = re.sub(r'"[^"]*"|\[[^\]]*\]|\\.', "", f.get("formatCode") or "").lower()
        if "d" in code or ("m" in code and "y" in code):
            dates.add(int(f.get("numFmtId")))
    return {i for i, xf in enumerate(root.findall("{*}cellXfs/{*}xf")) if int(xf.get("numFmtId") or 0) in dates}


def _column(ref: str) -> int:
    n = 0
    for c in re.match(r"[A-Z]*", ref).group():
        n = n * 26 + ord(c) - 64
    return n - 1


def _number(raw: str, is_date: bool, base: datetime) -> str:
    try:
        value = float(raw)
        if is_date:
            d = base + timedelta(days=value)
            return f"{d.year}/{d.month}/{d.day}"
        return str(int(value)) if value == int(value) else raw
    except (ValueError, OverflowError):
        return raw


def read_sheets(data: bytes) -> List[List[List[str]]]:
    """シートごとの行のリスト。空の行は含めない"""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            book, rels = _part(zf, "xl/workbook.xml"), _part(zf, "xl/_rels/workbook.xml.rels")
            if book is None or rels is None:
                raise XlsxError("Excelファイル（.xlsx）として読み込めません")
            shared_root = _part(zf, "xl/sharedStrings.xml")
            shared = [] if shared_root is None else [_text(si) for si in shared_root.findall("{*}si")]
            dates = _date_styles(zf)
            pr = book.find("{*}workbookPr")
            base = datetime(1904, 1, 1) if pr is not None and pr.get("date1904") in ("1", "true") else datetime(1899, 12, 30)
            targets = {r.get("Id"): r.get("Target") or "" for r in rels}
            sheets = []
            for sheet in book.findall("{*}sheets/{*}sheet"):
                target = targets.get(sheet.get(_REL_ID), "")
                root = _part(zf, target.lstrip("/") if target.startswith("/") else "xl/" + target)
                if root is None:
                    continue
                rows = []
                for row in root.findall("{*}sheetData/{*}row"):
                    cells: List[str] = []
                    for c in row.findall("{*}c"):
                        i = _column(c.get("r") or "")
                        i = len(cells) if i < 0 else i
                        if i >= MAX_COLUMNS:
                            continue
                        kind, v = c.get("t"), c.findtext("{*}v") or ""
                        if kind == "s":
                            value = shared[int(v)] if v else ""
                        elif kind == "inlineStr":
                            inline = c.find("{*}is")
                            value = "" if inline is None else _text(inline)
                        elif kind in ("str", "b", "d"):
                            value = v
                        elif kind == "e" or not v:
                            value = ""
                        else:
                            value = _number(v, int(c.get("s") or 0) in dates, base)
                        cells += [""] * (i + 1 - len(cells))
                        cells[i] = value
                    if any(cells):
                        rows.append(cells)
                sheets.append(rows)
            return sheets
    except (zipfile.BadZipFile, ET.ParseError, IndexError, ValueError, RuntimeError, NotImplementedError) as e:
        if isinstance(e, XlsxError):
            raise
        raise XlsxError("Excelファイルが壊れているか、対応していない形式です")
