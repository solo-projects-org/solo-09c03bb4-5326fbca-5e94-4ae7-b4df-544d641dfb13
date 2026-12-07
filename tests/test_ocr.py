"""OCR 页码验收：纯逻辑（解析/校验/寻优/冻结映射）+ Flask 端到端。"""
import io
import json
import sqlite3

import pytest

from app import ocr, ocr_sample
from app.solver import ScanRow, solve


# ---------------- 辅助 ----------------

def _raw_conn():
    from app import db as db_mod
    conn = sqlite3.connect(db_mod.DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _bundle():
    return ocr_sample.build_sample_bundle()


def _sheets_dicts():
    return [s.to_dict() for s in _bundle()["observations"]]


def _ocr_csv_from_ref(ref, conf="0.99", trial="T1"):
    lines = ["试算号,方案序号,正背面,扫描号,识别左页码,识别右页码,置信分"]
    side_specs = (
        ("front", "正面", "front_scan_no", "fl", "fr"),
        ("back", "背面", "back_scan_no", "bl", "br"),
    )
    for sh in ref["sheets"]:
        sn = sh["sheet_no"]
        for side_key, side_label, scan_key, lk, rk in side_specs:
            scan_no = sh.get(scan_key) or ref["faces"][side_key][sn]
            lines.append(
                f"{trial},{ref['code']},{side_label},{scan_no},"
                f"{sh[lk]},{sh[rk]},{conf}")
    return "\n".join(lines) + "\n"


# ---------------- CSV 解析 ----------------

def test_parse_ocr_csv_chinese_headers_and_sides():
    text = (
        "试算号,方案序号,正背面,扫描号,识别左页码,识别右页码,置信分\n"
        "T1,FA01,正面,F1,32,1,0.98\n"
        "T1,FA01,背面,B1,, ,0.55\n"
        "T2,FA01,front,F2,30,3,1\n"
    )
    rows = ocr.parse_ocr_csv(text)
    assert len(rows) == 3
    assert rows[0].side == "front" and rows[0].l == 32 and rows[0].r == 1
    assert rows[0].conf == pytest.approx(0.98)
    assert rows[1].side == "back" and rows[1].l is None and rows[1].r is None
    assert rows[2].side == "front" and rows[2].conf == 1.0


def test_parse_ocr_csv_english_headers_and_combo_pages():
    text = (
        "trial_no,scheme_code,side,scan_no,recognized_pages,confidence\n"
        "T1,S1,F,F1,32/1,0.9\n"
        "T1,S1,back,B1,2;31,0.8\n"
    )
    rows = ocr.parse_ocr_csv(text)
    assert rows[0].l == 32 and rows[0].r == 1
    assert rows[1].l == 2 and rows[1].r == 31


def test_parse_ocr_csv_bad_confidence_rejected():
    base = "试算号,方案序号,正背面,扫描号,识别左页码,识别右页码,置信分\n"
    with pytest.raises(ocr.OcrCsvError, match="0 到 1"):
        ocr.parse_ocr_csv(base + "T1,S1,正面,F1,1,2,1.5\n")
    with pytest.raises(ocr.OcrCsvError, match="置信分不能为空"):
        ocr.parse_ocr_csv(base + "T1,S1,正面,F1,1,2,\n")
    with pytest.raises(ocr.OcrCsvError, match="数字"):
        ocr.parse_ocr_csv(base + "T1,S1,正面,F1,1,2,abc\n")


def test_parse_ocr_csv_missing_required_column():
    with pytest.raises(ocr.OcrCsvError, match="缺少必需列"):
        ocr.parse_ocr_csv("试算号,方案序号,正背面,扫描号,识别左页码,识别右页码\n"
                          "T1,S1,正面,F1,1,2\n")


def test_parse_ocr_csv_bad_side_and_missing_trial():
    header = "试算号,方案序号,正背面,扫描号,识别左页码,识别右页码,置信分\n"
    with pytest.raises(ocr.OcrCsvError, match="正背面取值非法"):
        ocr.parse_ocr_csv(header + "T1,S1,侧面,F1,1,2,0.9\n")
    with pytest.raises(ocr.OcrCsvError, match="缺少试算号"):
        ocr.parse_ocr_csv(header + ",S1,正面,F1,1,2,0.9\n")


# ---------------- 整批校验 ----------------

def test_sample_bundle_is_valid_and_has_11_sheets():
    b = _bundle()
    assert len(b["rows"]) == 22
    assert len(b["observations"]) == 11
    codes = {s.scheme_code for s in b["observations"]}
    assert codes == {"OCR-A", "OCR-B"}
    assert sum(1 for s in b["observations"] if s.scheme_code == "OCR-A") == 6
    assert sum(1 for s in b["observations"] if s.scheme_code == "OCR-B") == 5


def test_validate_missing_row_rejects_batch():
    b = _bundle()
    rows = b["rows"][1:]  # 删掉第一行（OCR-A 册甲印张1正面 F1）
    with pytest.raises(ocr.OcrBatchError) as ei:
        ocr.validate_ocr_batch(rows, b["refs"])
    msg = "\n".join(ei.value.errors)
    assert "缺行" in msg and "F1" in msg and "OCR-A" in msg


def test_validate_duplicate_same_face_rejects_batch():
    b = _bundle()
    dup = ocr.OcrRow(
        line_no=999, trial_no="DUP", scheme_code="OCR-A", side="front",
        scan_no="F1", l=24, r=1, conf=0.99)
    with pytest.raises(ocr.OcrBatchError, match="同一面重复"):
        ocr.validate_ocr_batch(b["rows"] + [dup], b["refs"])


def test_validate_unknown_scheme_rejects_batch():
    b = _bundle()
    rows = [
        ocr.OcrRow(r.line_no, r.trial_no, "OCR-X", r.side, r.scan_no,
                   r.l, r.r, r.conf)
        if r.scheme_code == "OCR-A" else r
        for r in b["rows"]
    ]
    with pytest.raises(ocr.OcrBatchError, match="没有对应的已翻检历史方案"):
        ocr.validate_ocr_batch(rows, b["refs"])


def test_validate_scan_not_in_scheme_rejects_batch():
    b = _bundle()
    bad = ocr.OcrRow(
        line_no=999, trial_no="X", scheme_code="OCR-B", side="back",
        scan_no="B999", l=1, r=2, conf=0.9)
    with pytest.raises(ocr.OcrBatchError, match="与方案对不上"):
        ocr.validate_ocr_batch(b["rows"] + [bad], b["refs"])


def test_reference_mapping_uses_corrected_plan_not_scan_order():
    """倒序方案下，OCR 按扫描号上报，映射必须落到校正后的正确印张页码。"""
    sheets = [
        {"sheet_no": 1, "fl": 16, "fr": 1, "bl": 2, "br": 15},
        {"sheet_no": 2, "fl": 14, "fr": 3, "bl": 4, "br": 13},
        {"sheet_no": 3, "fl": 12, "fr": 5, "bl": 6, "br": 11},
        {"sheet_no": 4, "fl": 10, "fr": 7, "bl": 8, "br": 9},
    ]
    # 正面实扫顺序 F1,F3,F2,F4（叠次 2–3 倒序），背面原序
    front = [
        ScanRow("F1", 0, 16, 1), ScanRow("F3", 1, 12, 5),
        ScanRow("F2", 2, 14, 3), ScanRow("F4", 3, 10, 7)]
    back = [
        ScanRow("B1", 0, 2, 15), ScanRow("B2", 1, 4, 13),
        ScanRow("B3", 2, 6, 11), ScanRow("B4", 3, 8, 9)]
    result = solve(sheets, front, back, [])
    assert result["feasible"] and result["optimal_cost"] == 1
    ref = ocr.reference_from_plan(
        code="T", book_id=1, book_name="测试册", run_id=1,
        plan_index=0, result=result)
    # 校正后叠次 2（sheet_no=2）的正面扫描是 F2，期望页码 14/3
    assert ref["faces"]["front"][2] == "F2"
    assert ref["scan_map"][("front", "F2")] == {"sheet_no": 2, "l": 14, "r": 3}
    assert ref["scan_map"][("front", "F3")] == {"sheet_no": 3, "l": 12, "r": 5}
    # 用该映射生成的全对 CSV 必须通过整批校验且零错收
    csv_text = _ocr_csv_from_ref(ref)
    rows = ocr.parse_ocr_csv(csv_text)
    obs = ocr.validate_ocr_batch(rows, {"T": ref})
    res = ocr.optimize_thresholds([s.to_dict() for s in obs], 0)
    assert res["feasible"] and res["accepted_count"] == 4
    assert res["wrong_count"] == 0


# ---------------- 阈值寻优 ----------------

def _sheet(code, no, gf, gb, wrong=False, complete=True):
    """构造寻优输入；wrong=True 时把一个期望页码改错。"""
    s = {
        "scheme_code": code, "book_id": 1, "book_name": "册", "sheet_no": no,
        "front_scan_no": f"F{no}", "back_scan_no": f"B{no}",
        "front_conf": gf, "back_conf": gb,
        "exp_fl": 100 + no, "exp_fr": 1, "exp_bl": 2, "exp_br": 99 - no,
    }
    if complete:
        s["front_l"] = s["exp_fl"]
        s["front_r"] = s["exp_fr"]
        s["back_l"] = s["exp_bl"]
        s["back_r"] = s["exp_br"]
    else:
        s["front_l"] = None
        s["front_r"] = None
        s["back_l"] = s["exp_bl"]
        s["back_r"] = s["exp_br"]
    if wrong:
        s["front_l"] = 9999
    return s


def test_optimizer_l0_prefers_max_correct_and_strict_tiebreak():
    sheets = [
        _sheet("C", 1, 0.99, 0.99),            # 全对高置信
        _sheet("W", 2, 0.98, 0.98, wrong=True),  # 高置信错收
        _sheet("C", 3, 0.50, 0.99),            # 正面低置信但正确
    ]
    r0 = ocr.optimize_thresholds(sheets, 0)
    assert r0["feasible"]
    # 排除错收 sheet2：把背面阈值提到 0.99（其背置信 0.98），
    # 同时正面阈值放到 0.50 以接纳低置信但正确的 sheet3 -> 接收 2、零错收
    assert r0["accepted_count"] == 2
    assert r0["wrong_count"] == 0
    assert r0["chosen"] == {"front_threshold": 0.50, "back_threshold": 0.99}
    assert [w["sheet_no"] for w in r0["wrong_sheets"]] == []

    r1 = ocr.optimize_thresholds(sheets, 1)
    assert r1["feasible"]
    assert r1["accepted_count"] == 3
    assert r1["wrong_count"] == 1
    assert r1["chosen"] == {"front_threshold": 0.50, "back_threshold": 0.98}
    assert r1["wrong_sheets"][0]["scheme_code"] == "W"
    assert r1["wrong_sheets"][0]["sheet_no"] == 2


def test_optimizer_infeasible_when_cap_too_strict():
    # 错收张两面置信都恰为 1.0，网格内没有任何阈值对能排除它
    sheets = [_sheet("W", 1, 1.0, 1.0, wrong=True)]
    r = ocr.optimize_thresholds(sheets, 0)
    assert not r["feasible"]
    assert r["minimum_wrong"] == 1
    assert "过严" in r["message"]


def test_optimizer_incomplete_sheet_never_accepted():
    sheets = [
        _sheet("C", 1, 0.99, 0.99),
        _sheet("B", 2, 0.99, 0.99, complete=False),  # 正面页码全空
    ]
    r = ocr.optimize_thresholds(sheets, 10)
    assert r["accepted_count"] == 1
    assert r["wrong_count"] == 0
    evals = {e["sheet_no"]: e for e in r["sheet_evals"]}
    assert evals[2]["accepted"] is False
    assert any("正面缺页码" in x for x in evals[2]["reasons"])


def test_sample_tradeoff_curve_matches_design():
    sheets = _sheets_dicts()
    expected = {
        0: (4, 0, (0.99, 0.58), []),
        1: (6, 1, (0.97, 0.97), [("OCR-A", 3)]),
        2: (8, 2, (0.97, 0.58), [("OCR-A", 3), ("OCR-B", 2)]),
        3: (10, 3, (0.61, 0.58), [("OCR-A", 3), ("OCR-B", 2), ("OCR-B", 5)]),
    }
    for limit, (acc, wrong, pair, wrong_list) in expected.items():
        r = ocr.optimize_thresholds(sheets, limit)
        assert r["feasible"], limit
        assert (r["accepted_count"], r["wrong_count"]) == (acc, wrong), limit
        assert (r["chosen"]["front_threshold"],
                r["chosen"]["back_threshold"]) == pair, limit
        got = [(w["scheme_code"], w["sheet_no"]) for w in r["wrong_sheets"]]
        assert got == wrong_list, (limit, got)


# ---------------- Flask 端到端 ----------------

def test_ocr_index_and_nav(client):
    resp = client.get("/ocr")
    assert resp.status_code == 200
    text = resp.get_data(as_text=True)
    assert "OCR 页码验收" in text and "一键载入多册试跑样例" in text
    home = client.get("/")
    assert '/ocr' in home.get_data(as_text=True)


def test_sample_endpoint_creates_batch_and_zero_wrong_trial(client):
    resp = client.post("/ocr/sample")
    assert resp.status_code == 302
    loc = resp.headers["Location"]
    assert "/ocr/batches/1?trial=1" in loc
    page = client.get(loc)
    assert page.status_code == 200
    text = page.get_data(as_text=True)
    assert "本次最优阈值对" in text and "零错收" in text
    assert "0.99" in text and "0.58" in text

    conn = _raw_conn()
    trial = conn.execute(
        "SELECT result_json FROM ocr_trials WHERE batch_id=1 ORDER BY id LIMIT 1"
    ).fetchone()
    result = json.loads(trial["result_json"])
    assert result["feasible"] and result["accepted_count"] == 4
    assert result["wrong_count"] == 0

    csv_resp = client.get("/ocr/sample.csv")
    assert csv_resp.status_code == 200
    assert csv_resp.get_data(as_text=True).splitlines()[0].startswith("试算号,")
    assert len(csv_resp.get_data(as_text=True).strip().splitlines()) == 23


def test_rejected_batch_keeps_previous_batch_usable(client):
    client.post("/ocr/sample")
    csv_text = client.get("/ocr/sample.csv").get_data(as_text=True)
    # 删掉第一条数据行（册甲印张1正面 F1）
    lines = csv_text.strip().splitlines()
    bad = "\n".join([lines[0]] + lines[2:]) + "\n"
    resp = client.post("/ocr/upload", data={"paste_ocr": bad},
                       follow_redirects=True)
    text = resp.get_data(as_text=True)
    assert "整批校验未通过" in text and "缺行" in text and "F1" in text

    conn = _raw_conn()
    assert conn.execute("SELECT COUNT(*) c FROM ocr_batches").fetchone()["c"] == 1
    assert conn.execute("SELECT COUNT(*) c FROM ocr_rejected").fetchone()["c"] >= 1
    # 上一批仍可打开，且 L=0 试算结果仍在
    page = client.get("/ocr/batches/1")
    assert page.status_code == 200
    assert "本次最优阈值对" in page.get_data(as_text=True)
    # 首页仍列出旧批次
    assert "#1" in client.get("/ocr").get_data(as_text=True)


def test_duplicate_and_unknown_uploads_are_rejected(client):
    client.post("/ocr/sample")
    csv_text = client.get("/ocr/sample.csv").get_data(as_text=True)
    lines = csv_text.strip().splitlines()

    dup = csv_text + lines[1] + "\n"
    resp = client.post("/ocr/upload", data={"paste_ocr": dup},
                       follow_redirects=True)
    assert "同一面重复" in resp.get_data(as_text=True)

    unknown = csv_text.replace("OCR-B", "OCR-XX")
    resp = client.post("/ocr/upload", data={"paste_ocr": unknown},
                        follow_redirects=True)
    assert "没有对应的已翻检历史方案" in resp.get_data(as_text=True)

    conn = _raw_conn()
    assert conn.execute("SELECT COUNT(*) c FROM ocr_batches").fetchone()["c"] == 1


def test_multiple_files_form_one_batch(client):
    client.post("/ocr/sample")  # 先登记 OCR-A/OCR-B 对照
    bundle = _bundle()
    vol_a = bundle["volumes"][0]["csv_text"].encode()
    vol_b = bundle["volumes"][1]["csv_text"].encode()
    resp = client.post(
        "/ocr/upload",
        data={"ocr_csv": [
            (io.BytesIO(vol_a), "册甲.csv"),
            (io.BytesIO(vol_b), "册乙.csv"),
        ]},
        content_type="multipart/form-data",
        follow_redirects=False,
    )
    assert resp.status_code == 302
    bid = int(resp.headers["Location"].rstrip("/").split("/")[-1].split("?")[0])
    conn = _raw_conn()
    b = conn.execute("SELECT * FROM ocr_batches WHERE id=?", (bid,)).fetchone()
    assert b["row_count"] == 22 and b["sheet_count"] == 11 and b["file_count"] == 2


def test_trial_with_limit_and_handoff_flow(client):
    client.post("/ocr/sample")
    resp = client.post("/ocr/batches/1/trial", data={"max_wrong": "1"})
    assert resp.status_code == 302
    tid = int(resp.headers["Location"].split("trial=")[1])
    page = client.get(f"/ocr/batches/1?trial={tid}")
    text = page.get_data(as_text=True)
    assert "接收 6" in text or ("6" in text and "错收 1" in text)
    assert "OCR验收样例·册甲" in text and ">3<" in text

    conn = _raw_conn()
    trial = conn.execute("SELECT result_json FROM ocr_trials WHERE id=?",
                         (tid,)).fetchone()
    result = json.loads(trial["result_json"])
    assert result["accepted_count"] == 6 and result["wrong_count"] == 1
    assert [(w["scheme_code"], w["sheet_no"]) for w in result["wrong_sheets"]] == [
        ("OCR-A", 3)]

    resp = client.post("/ocr/batches/1/handoff", data={"trial_id": tid})
    assert resp.status_code == 302
    hid = int(resp.headers["Location"].rstrip("/").split("/")[-1])
    assert conn.execute("SELECT COUNT(*) c FROM ocr_manual_items "
                        "WHERE handoff_id=?", (hid,)).fetchone()["c"] == 11
    hpage = client.get(f"/ocr/handoffs/{hid}")
    assert hpage.status_code == 200 and "待人工复核" in hpage.get_data(as_text=True)

    r = client.post(f"/ocr/handoffs/{hid}/resolve", follow_redirects=True)
    assert r.status_code == 200 and "已处理" in r.get_data(as_text=True)
    assert _raw_conn().execute(
        "SELECT resolved_at IS NOT NULL v FROM ocr_handoffs WHERE id=?",
        (hid,)).fetchone()["v"] == 1


def test_handoff_without_explicit_trial_uses_latest(client):
    client.post("/ocr/sample")  # 自带 L=0 试算
    resp = client.post("/ocr/batches/1/handoff", data={})
    assert resp.status_code == 302
    hid = int(resp.headers["Location"].rstrip("/").split("/")[-1])
    conn = _raw_conn()
    h = conn.execute("SELECT trial_id FROM ocr_handoffs WHERE id=?",
                     (hid,)).fetchone()
    assert h["trial_id"] == 1
    assert conn.execute("SELECT COUNT(*) c FROM ocr_manual_items "
                         "WHERE handoff_id=?", (hid,)).fetchone()["c"] == 11


def test_register_scheme_requires_inspected_confirmation(client):
    book_id = _create_book_via_http(client, "OCR登记测试册")
    _import_four_sheet_book(client, book_id)
    run_id = _solve_book(client, book_id)
    resp = client.post("/ocr/schemes", data={
        "book_id": book_id, "run_id": run_id, "plan_index": 0,
        "scheme_code": "NO-INSPECT",
        # 故意不勾 inspected
    }, follow_redirects=True)
    assert "请先勾选确认该历史方案已经人工翻检" in resp.get_data(as_text=True)
    conn = _raw_conn()
    assert conn.execute("SELECT COUNT(*) c FROM ocr_ref_schemes").fetchone()["c"] == 0


def test_registered_reference_frozen_after_sheets_reupload(client):
    """核心需求：重传拼版表后，OCR 仍按所选历史方案的印张/页码核算。"""
    book_id = _create_book_via_http(client, "冻结对照册")
    _import_four_sheet_book(client, book_id)
    run_id = _solve_book(client, book_id)

    resp = client.post("/ocr/schemes", data={
        "book_id": book_id, "run_id": run_id, "plan_index": 0,
        "scheme_code": "FROZEN-1", "inspected": "1",
    }, follow_redirects=False)
    assert resp.status_code == 302

    conn = _raw_conn()
    ref_row = conn.execute(
        "SELECT * FROM ocr_ref_schemes WHERE code='FROZEN-1'").fetchone()
    assert ref_row is not None
    ref = ocr.reference_from_stored(ref_row, ref_row["sheets_json"])
    # 冻结快照里册1印张1正面左仍是旧拼版页码 16
    assert ref["sheets"][0]["fl"] == 16

    # 馆员后来重传拼版表（页码全变）
    altered = (
        "sheet_no,fl,fr,bl,br\n"
        "1,901,902,903,904\n2,905,906,907,908\n"
        "3,909,910,911,912\n4,913,914,915,916\n"
    )
    r = client.post(f"/books/{book_id}/import/sheets",
                   data={"paste_sheets": altered}, follow_redirects=True)
    assert "拼版表已导入" in r.get_data(as_text=True)
    now_sheet = conn.execute(
        "SELECT fl FROM sheets WHERE book_id=? AND sheet_no=1",
        (book_id,)).fetchone()
    assert now_sheet["fl"] == 901  # 当前书表确实已换

    # OCR CSV 仍按所选冻结方案的扫描号/页码生成并上传
    csv_text = _ocr_csv_from_ref(ref)
    resp = client.post("/ocr/upload", data={"paste_ocr": csv_text},
                       follow_redirects=False)
    assert resp.status_code == 302, resp.get_data(as_text=True)[:500]
    bid = int(resp.headers["Location"].split("/batches/")[1].split("?")[0])

    resp = client.post(f"/ocr/batches/{bid}/trial", data={"max_wrong": "0"})
    tid = int(resp.headers["Location"].split("trial=")[1])
    trial = conn.execute("SELECT result_json FROM ocr_trials WHERE id=?",
                         (tid,)).fetchone()
    result = json.loads(trial["result_json"])
    assert result["feasible"]
    assert result["accepted_count"] == 4
    assert result["wrong_count"] == 0  # 用的是冻结的旧页码，与 OCR 全对


def test_bad_max_wrong_form_rejected(client):
    client.post("/ocr/sample")
    resp = client.post("/ocr/batches/1/trial", data={"max_wrong": "abc"},
                       follow_redirects=True)
    assert "错收张数上限必须是不小于 0 的整数" in resp.get_data(as_text=True)
    conn = _raw_conn()
    # 只有样例自带的 L=0 试算
    assert conn.execute("SELECT COUNT(*) c FROM ocr_trials").fetchone()["c"] == 1


def test_404_for_unknown_batch_and_handoff(client):
    assert client.get("/ocr/batches/999").status_code == 404
    assert client.get("/ocr/handoffs/999").status_code == 404


# ---------------- 既有倒序台辅助 ----------------

SHEETS_CSV = """sheet_no,fl,fr,bl,br
1,16,1,2,15
2,14,3,4,13
3,12,5,6,11
4,10,7,8,9
"""
FRONT_CSV = """scan_no,recognized_l,recognized_r
F1,16,1
F3,12,5
F2,14,3
F4,10,7
"""
BACK_CSV = """scan_no,recognized_l,recognized_r
B1,2,15
B2,4,13
B3,6,11
B4,8,9
"""


def _create_book_via_http(client, name):
    resp = client.post("/books", data={"name": name, "note": ""},
                       follow_redirects=True)
    assert resp.status_code == 200
    return int(resp.request.path.rstrip("/").split("/")[-1])


def _import_four_sheet_book(client, book_id):
    for side, text in (("sheets", SHEETS_CSV), ("front", FRONT_CSV),
                       ("back", BACK_CSV)):
        field = f"paste_{side}"
        resp = client.post(f"/books/{book_id}/import/{side}",
                           data={field: text}, follow_redirects=True)
        assert resp.status_code == 200


def _solve_book(client, book_id):
    resp = client.post(f"/books/{book_id}/solve", follow_redirects=False)
    assert resp.status_code == 302
    return int(resp.headers["Location"].rstrip("/").split("/")[-1])
