"""CSV 解析：拼版表与正/背扫描表。

拼版表列（表头支持中英文）：sheet_no, fl, fr, bl, br
  （印张号, 正面左, 正面右, 背面左, 背面右）
扫描表列：scan_no, recognized_l, recognized_r
  （扫描号, 已辨左页码, 已辨右页码；未辨留空）
"""
from __future__ import annotations

import csv
import io

from .solver import MAX_SHEETS

SHEET_ALIASES = {
    "sheet_no": ("sheet_no", "印张号", "张号", "序号"),
    "fl": ("fl", "正面左", "正左"),
    "fr": ("fr", "正面右", "正右"),
    "bl": ("bl", "背面左", "背左"),
    "br": ("br", "背面右", "背右"),
}
SCAN_ALIASES = {
    "scan_no": ("scan_no", "扫描号", "编号"),
    "l": ("recognized_l", "l", "已辨左", "左页码", "左"),
    "r": ("recognized_r", "r", "已辨右", "右页码", "右"),
}


class CsvError(ValueError):
    pass


def _norm_header(name: str) -> str:
    return (name or "").strip().lower().replace(" ", "")


def _map_headers(fieldnames: list[str], aliases: dict) -> dict:
    norm = {_norm_header(f): f for f in fieldnames}
    mapping = {}
    for key, names in aliases.items():
        for alias in names:
            if _norm_header(alias) in norm:
                mapping[key] = norm[_norm_header(alias)]
                break
        if key not in mapping:
            raise CsvError(f"CSV 缺少必需列：{aliases[key][0]}（实际表头：{fieldnames}）")
    return mapping


def _int_or_none(raw) -> int | None:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError as exc:
        raise CsvError(f"页码必须是整数或留空，收到：{raw!r}") from exc


def parse_sheets_csv(text: str) -> list[dict]:
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise CsvError("拼版表 CSV 为空或缺少表头。")
    m = _map_headers(reader.fieldnames, SHEET_ALIASES)
    rows: list[dict] = []
    seen_no: set[int] = set()
    for line_no, raw in enumerate(reader, start=2):
        if not any((v or "").strip() for v in raw.values()):
            continue  # 跳过空行
        try:
            sheet_no = int(raw[m["sheet_no"]])
        except (TypeError, ValueError) as exc:
            raise CsvError(f"第 {line_no} 行印张号不是整数：{raw[m['sheet_no']]!r}") from exc
        if sheet_no in seen_no:
            raise CsvError(f"第 {line_no} 行印张号重复：{sheet_no}")
        seen_no.add(sheet_no)
        rows.append({
            "sheet_no": sheet_no,
            "fl": _int_or_none(raw[m["fl"]]),
            "fr": _int_or_none(raw[m["fr"]]),
            "bl": _int_or_none(raw[m["bl"]]),
            "br": _int_or_none(raw[m["br"]]),
        })
    if not rows:
        raise CsvError("拼版表没有数据行。")
    if len(rows) > MAX_SHEETS:
        raise CsvError(f"印张数 {len(rows)} 超过上限 {MAX_SHEETS}。")
    rows.sort(key=lambda r: r["sheet_no"])
    expected = list(range(1, len(rows) + 1))
    actual = [r["sheet_no"] for r in rows]
    if actual != expected:
        raise CsvError(f"印张号必须从 1 连续编号，期望 {expected}，实际 {actual}")
    missing = [r["sheet_no"] for r in rows
               if None in (r["fl"], r["fr"], r["bl"], r["br"])]
    if missing:
        raise CsvError(f"拼版表页码不允许留空，印张 {missing} 存在空页码。")
    return rows


def parse_scans_csv(text: str) -> list[dict]:
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise CsvError("扫描 CSV 为空或缺少表头。")
    m = _map_headers(reader.fieldnames, SCAN_ALIASES)
    rows: list[dict] = []
    seen_no: set[str] = set()
    for line_no, raw in enumerate(reader, start=2):
        scan_no = (raw[m["scan_no"]] or "").strip()
        if not scan_no:
            if not any((v or "").strip() for v in raw.values()):
                continue
            raise CsvError(f"第 {line_no} 行缺少扫描号。")
        if scan_no in seen_no:
            raise CsvError(f"扫描号重复：{scan_no}")
        seen_no.add(scan_no)
        rows.append({
            "scan_no": scan_no,
            "l": _int_or_none(raw[m["l"]]),
            "r": _int_or_none(raw[m["r"]]),
        })
    if not rows:
        raise CsvError("扫描表没有数据行。")
    return rows
