"""Flask 端到端测试：导入、确认退回、试算快照、级联清除。"""
import json

SHEETS_CSV = """sheet_no,fl,fr,bl,br
1,16,1,2,15
2,14,3,4,13
3,12,5,6,11
4,10,7,8,9
"""

# 正面实扫：叠次 2..3（0-based 1..2）倒序 -> F1,F3,F2,F4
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


def _import(client, book_id, side, text):
    return client.post(
        f"/books/{book_id}/import/{side}",
        data={f"paste_{side}": text},
        follow_redirects=True,
    )


def _create_book(client, name="测试册"):
    resp = client.post("/books", data={"name": name, "note": ""},
                       follow_redirects=True)
    assert resp.status_code == 200
    # 重定向到 /books/<id>
    return int(resp.request.path.rstrip("/").split("/")[-1])


def test_full_flow_import_solve(client):
    book_id = _create_book(client)
    assert _import(client, book_id, "sheets", SHEETS_CSV).status_code == 200
    assert _import(client, book_id, "front", FRONT_CSV).status_code == 200
    assert _import(client, book_id, "back", BACK_CSV).status_code == 200

    resp = client.post(f"/books/{book_id}/solve", follow_redirects=True)
    assert resp.status_code == 200
    run_id = int(resp.request.path.rstrip("/").split("/")[-1])

    from app import db as db_mod
    conn = db_mod.get_db()
    run = db_mod.get_run(conn, run_id)
    result = json.loads(run["result_json"])
    assert result["feasible"]
    assert result["optimal_cost"] == 1
    plan = result["plans"][0]
    assert plan["front"]["l"] == 1 and plan["front"]["r"] == 2
    assert plan["back"]["cost"] == 0
    # 校正后序列逐行核对拼版表
    assert all(r["l_ok"] and r["r_ok"]
               for r in plan["front"]["rows"] + plan["back"]["rows"])
    # 快照已随结果保存
    snap = json.loads(run["snapshot_json"])
    assert len(snap["sheets"]) == 4 and snap["pairs"] == []


def test_confirmation_that_keeps_feasibility_is_saved(client):
    book_id = _create_book(client)
    _import(client, book_id, "sheets", SHEETS_CSV)
    _import(client, book_id, "front", FRONT_CSV)
    _import(client, book_id, "back", BACK_CSV)
    # F2 实扫位置2，倒 [1,2] 后落到1；B2 实扫位置1、背面不动 -> 同位置
    resp = client.post(
        f"/books/{book_id}/pairs",
        data={"front_scan_no": "F2", "back_scan_no": "B2"},
        follow_redirects=True,
    )
    assert "已确认同张" in resp.get_data(as_text=True)

    resp = client.post(f"/books/{book_id}/solve", follow_redirects=True)
    run_id = int(resp.request.path.rstrip("/").split("/")[-1])
    from app import db as db_mod
    result = json.loads(db_mod.get_run(db_mod.get_db(), run_id)["result_json"])
    assert result["feasible"] and result["optimal_cost"] == 1
    assert db_mod.get_run(db_mod.get_db(), run_id)["pair_count"] == 1


def test_confirmation_causing_no_solution_is_rejected(client):
    book_id = _create_book(client)
    _import(client, book_id, "sheets", SHEETS_CSV)
    _import(client, book_id, "front", FRONT_CSV)
    _import(client, book_id, "back", BACK_CSV)
    # F1 实扫位置0；要求它与 B2（实扫位置1）同位置：
    # 位置0 要不动（已辨认页码锁死原序候选之外的倒转会破坏页码），无解
    resp = client.post(
        f"/books/{book_id}/pairs",
        data={"front_scan_no": "F1", "back_scan_no": "B2"},
        follow_redirects=True,
    )
    text = resp.get_data(as_text=True)
    assert "已退回" in text
    from app import db as db_mod
    assert db_mod.get_pairs(db_mod.get_db(), book_id) == []


def test_run_uses_snapshot_when_data_changes_afterward(client):
    book_id = _create_book(client)
    _import(client, book_id, "sheets", SHEETS_CSV)
    _import(client, book_id, "front", FRONT_CSV)
    _import(client, book_id, "back", BACK_CSV)
    client.post(f"/books/{book_id}/solve", follow_redirects=True)
    # 之后重新导入正面扫描（级联清除确认），旧 run 仍保留旧快照与旧结论
    new_front = """scan_no,recognized_l,recognized_r
F1,16,1
F2,14,3
F3,12,5
F4,10,7
"""
    _import(client, book_id, "front", new_front)
    from app import db as db_mod
    conn = db_mod.get_db()
    run = conn.execute("SELECT * FROM runs WHERE book_id=?", (book_id,)).fetchone()
    snap = json.loads(run["snapshot_json"])
    assert [r["scan_no"] for r in snap["front"]] == ["F1", "F3", "F2", "F4"]
    assert db_mod.get_pairs(conn, book_id) == []


def test_import_rolls_back_on_count_mismatch(client):
    book_id = _create_book(client)
    _import(client, book_id, "sheets", SHEETS_CSV)  # 4 张
    bad_front = "scan_no,recognized_l,recognized_r\nF1,16,1\nF2,14,3\n"
    resp = _import(client, book_id, "front", bad_front)
    assert "回滚" in resp.get_data(as_text=True)
    from app import db as db_mod
    assert db_mod.get_scans(db_mod.get_db(), book_id, "front") == []


def test_sample_loading_and_detail_page(client):
    resp = client.post("/sample", follow_redirects=True)
    assert resp.status_code == 200
    text = resp.get_data(as_text=True)
    assert "样例册" in text and "拼版表" in text
    book_id = int(resp.request.path.rstrip("/").split("/")[-1])

    resp = client.post(f"/books/{book_id}/solve", follow_redirects=True)
    assert "最少倒转次数：<strong>1</strong>" in resp.get_data(as_text=True)
    assert "倒转第 3–5 面" in resp.get_data(as_text=True)


def test_index_and_404(client):
    assert client.get("/").status_code == 200
    assert client.get("/books/9999").status_code == 404
