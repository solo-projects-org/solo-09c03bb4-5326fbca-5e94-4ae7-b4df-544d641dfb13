"""CSV 解析测试。"""
import pytest

from app.csvio import CsvError, parse_scans_csv, parse_sheets_csv

SHEETS_CSV = """sheet_no,fl,fr,bl,br
1,32,1,2,31
2,30,3,4,29
3,28,5,6,27
"""

SCANS_CSV = """scan_no,recognized_l,recognized_r
F1,32,1
F2,,
F3,28,5
"""


def test_parse_sheets_basic():
    rows = parse_sheets_csv(SHEETS_CSV)
    assert [r["sheet_no"] for r in rows] == [1, 2, 3]
    assert rows[0] == {"sheet_no": 1, "fl": 32, "fr": 1, "bl": 2, "br": 31}


def test_parse_sheets_chinese_headers():
    text = "印张号,正面左,正面右,背面左,背面右\n1,32,1,2,31\n"
    rows = parse_sheets_csv(text)
    assert rows[0]["fl"] == 32 and rows[0]["br"] == 31


def test_parse_sheets_rejects_gap():
    text = "sheet_no,fl,fr,bl,br\n1,1,2,3,4\n3,5,6,7,8\n"
    with pytest.raises(CsvError, match="连续编号"):
        parse_sheets_csv(text)


def test_parse_sheets_rejects_blank_page():
    text = "sheet_no,fl,fr,bl,br\n1,1,2,3,\n"
    with pytest.raises(CsvError, match="空页码"):
        parse_sheets_csv(text)


def test_parse_sheets_limit():
    lines = ["sheet_no,fl,fr,bl,br"]
    for i in range(81):
        lines.append(f"{i+1},{4*i+4},{4*i+1},{4*i+2},{4*i+3}")
    with pytest.raises(CsvError, match="上限"):
        parse_sheets_csv("\n".join(lines))


def test_parse_scans_blanks_and_dup():
    rows = parse_scans_csv(SCANS_CSV)
    assert rows[1]["l"] is None and rows[1]["r"] is None
    assert rows[0]["scan_no"] == "F1"
    dup = SCANS_CSV + "F1,1,2\n"
    with pytest.raises(CsvError, match="扫描号重复"):
        parse_scans_csv(dup)


def test_parse_scans_missing_column():
    with pytest.raises(CsvError, match="缺少必需列"):
        parse_scans_csv("scan_no,foo\nF1,1\n")


def test_parse_scans_bad_int():
    with pytest.raises(CsvError, match="整数"):
        parse_scans_csv("scan_no,recognized_l,recognized_r\nF1,x,1\n")
