"""OCR 验收相关 SQLite 数据访问（表结构见 db.SCHEMA）。"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from . import ocr


def now() -> str:
    return datetime.utcnow().isoformat(timespec="seconds")


# ---------------- 对照方案 ----------------

def _snapshot_sheets(ref: dict[str, Any]) -> list[dict[str, Any]]:
    """把冻结页码与正背扫描号合成可序列化的快照行。"""
    out = []
    for sh in ref["sheets"]:
        sn = int(sh["sheet_no"])
        out.append({
            "sheet_no": sn,
            "fl": sh["fl"], "fr": sh["fr"], "bl": sh["bl"], "br": sh["br"],
            "front_scan_no": ref["faces"]["front"][sn],
            "back_scan_no": ref["faces"]["back"][sn],
        })
    return out


def upsert_reference(conn: sqlite3.Connection, ref: dict[str, Any]) -> int:
    """按 book_id 唯一：同一册重新选用方案时替换现行对照（旧批次自带快照不受影响）。"""
    ts = ref.get("created_at") or now()
    inspected = ref.get("inspected_at") or ts
    snapshot = json.dumps(_snapshot_sheets(ref), ensure_ascii=False)
    existing = conn.execute(
        "SELECT * FROM ocr_ref_schemes WHERE book_id=?", (ref["book_id"],)).fetchone()
    if existing is not None:
        # code 若被别的书占用则拒绝
        clash = conn.execute(
            "SELECT id FROM ocr_ref_schemes WHERE code=? AND id<>?",
            (ref["code"], existing["id"])).fetchone()
        if clash is not None:
            raise ValueError(f"方案序号 {ref['code']} 已被另一册的对照方案占用。")
        conn.execute(
            """
            UPDATE ocr_ref_schemes
               SET code=?, book_name=?, source_run_id=?, source_plan_index=?,
                   inspected_at=?, sheets_json=?, created_at=?
             WHERE id=?
            """,
            (ref["code"], ref["book_name"], ref.get("source_run_id"),
             int(ref.get("source_plan_index", 0)), inspected, snapshot, ts,
             existing["id"]),
        )
        return int(existing["id"])
    clash = conn.execute(
        "SELECT id FROM ocr_ref_schemes WHERE code=?", (ref["code"],)).fetchone()
    if clash is not None:
        raise ValueError(f"方案序号 {ref['code']} 已存在，请换一个方案序号。")
    cur = conn.execute(
        """
        INSERT INTO ocr_ref_schemes
          (code, book_id, book_name, source_run_id, source_plan_index,
           inspected_at, sheets_json, created_at)
        VALUES (?,?,?,?,?,?,?,?)
        """,
        (ref["code"], ref["book_id"], ref["book_name"], ref.get("source_run_id"),
         int(ref.get("source_plan_index", 0)), inspected, snapshot, ts),
    )
    return int(cur.lastrowid)


def list_ref_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM ocr_ref_schemes ORDER BY id").fetchall()


def get_ref_row(conn: sqlite3.Connection, ref_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM ocr_ref_schemes WHERE id=?", (ref_id,)).fetchone()


def get_ref_by_code(conn: sqlite3.Connection, code: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM ocr_ref_schemes WHERE code=?", (code,)).fetchone()


def refs_by_code(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for row in list_ref_rows(conn):
        out[row["code"]] = ocr.reference_from_stored(row, row["sheets_json"])
    return out


def delete_reference(conn: sqlite3.Connection, ref_id: int) -> None:
    conn.execute("DELETE FROM ocr_ref_schemes WHERE id=?", (ref_id,))


# ---------------- 可登记的历史方案（来自既有试算 runs） ----------------

def list_selectable_plans(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """返回 [{book, runs:[{run, plans:[{index,total_cost,...}]}]}]，按书/试算排序。"""
    books = conn.execute(
        "SELECT * FROM books ORDER BY id").fetchall()
    result: list[dict[str, Any]] = []
    for book in books:
        runs = conn.execute(
            "SELECT * FROM runs WHERE book_id=? AND feasible=1 ORDER BY id DESC",
            (book["id"],)).fetchall()
        run_items = []
        for run in runs:
            try:
                payload = json.loads(run["result_json"])
            except (ValueError, TypeError):
                continue
            plans = []
            for idx, plan in enumerate(payload.get("plans") or []):
                plans.append({
                    "index": idx,
                    "total_cost": plan.get("total_cost"),
                    "sheet_count": len(plan.get("front", {}).get("rows", [])),
                })
            if plans:
                run_items.append({"run": run, "plans": plans})
        if run_items:
            result.append({"book": book, "runs": run_items})
    return result


# ---------------- 批次 ----------------

def save_batch(
    conn: sqlite3.Connection,
    *,
    source_kind: str,
    source_name: str,
    file_count: int,
    rows: list[ocr.OcrRow],
    sheets: list[ocr.SheetObs],
    refs: dict[str, dict[str, Any]],
) -> int:
    codes = sorted({s.scheme_code for s in sheets})
    trial_nos = sorted({r.trial_no for r in rows})
    cur = conn.execute(
        """
        INSERT INTO ocr_batches
          (created_at, source_kind, source_name, file_count, row_count,
           volume_count, sheet_count, trial_nos_json, ref_codes_json)
        VALUES (?,?,?,?,?,?,?,?,?)
        """,
        (now(), source_kind, source_name[:500], file_count, len(rows),
         len(codes), len(sheets),
         json.dumps(trial_nos, ensure_ascii=False),
         json.dumps(codes, ensure_ascii=False)),
    )
    batch_id = int(cur.lastrowid)
    conn.executemany(
        """
        INSERT INTO ocr_batch_rows
          (batch_id, line_no, source, trial_no, scheme_code, side, scan_no,
           page_l, page_r, conf)
        VALUES (?,?,?,?,?,?,?,?,?,?)
        """,
        [(batch_id, r.line_no, r.source[:200], r.trial_no, r.scheme_code,
          r.side, r.scan_no, r.l, r.r, r.conf) for r in rows],
    )
    ref_id_by_code = {code: refs[code]["id"] for code in codes if refs.get(code)}
    conn.executemany(
        """
        INSERT INTO ocr_batch_sheets
          (batch_id, ref_id, scheme_code, book_id, book_name, sheet_no,
           front_scan_no, back_scan_no, front_l, front_r, front_conf,
           back_l, back_r, back_conf, exp_fl, exp_fr, exp_bl, exp_br)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        [(batch_id, ref_id_by_code.get(s.scheme_code), s.scheme_code,
          s.book_id, s.book_name, s.sheet_no, s.front_scan_no, s.back_scan_no,
          s.front_l, s.front_r, s.front_conf, s.back_l, s.back_r, s.back_conf,
          s.exp_fl, s.exp_fr, s.exp_bl, s.exp_br) for s in sheets],
    )
    return batch_id


def list_batches(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM ocr_batches ORDER BY id DESC").fetchall()


def get_batch(conn: sqlite3.Connection, batch_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM ocr_batches WHERE id=?", (batch_id,)).fetchone()


def get_batch_rows(conn: sqlite3.Connection, batch_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM ocr_batch_rows WHERE batch_id=? ORDER BY id",
        (batch_id,)).fetchall()


def get_batch_sheet_rows(conn: sqlite3.Connection, batch_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM ocr_batch_sheets WHERE batch_id=? "
        "ORDER BY scheme_code, sheet_no", (batch_id,)).fetchall()


def sheet_rows_to_dicts(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [
        {
            "scheme_code": r["scheme_code"],
            "book_id": r["book_id"],
            "book_name": r["book_name"],
            "sheet_no": r["sheet_no"],
            "front_scan_no": r["front_scan_no"],
            "back_scan_no": r["back_scan_no"],
            "front_l": r["front_l"], "front_r": r["front_r"],
            "back_l": r["back_l"], "back_r": r["back_r"],
            "front_conf": r["front_conf"], "back_conf": r["back_conf"],
            "exp_fl": r["exp_fl"], "exp_fr": r["exp_fr"],
            "exp_bl": r["exp_bl"], "exp_br": r["exp_br"],
        }
        for r in rows
    ]


def save_rejected(conn: sqlite3.Connection, *, source_kind: str, source_name: str,
                  errors: list[str]) -> int:
    cur = conn.execute(
        """
        INSERT INTO ocr_rejected (created_at, source_kind, source_name,
                                   error_summary, errors_json)
        VALUES (?,?,?,?,?)
        """,
        (now(), source_kind, source_name[:500],
         "；".join(errors[:3])[:500],
         json.dumps(errors, ensure_ascii=False)),
    )
    return int(cur.lastrowid)


def list_rejected(conn: sqlite3.Connection, limit: int = 5) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM ocr_rejected ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


# ---------------- 试算 ----------------

def save_trial(conn: sqlite3.Connection, batch_id: int, max_wrong: int,
                result: dict[str, Any]) -> int:
    chosen = result.get("chosen") or {}
    cur = conn.execute(
        """
        INSERT INTO ocr_trials
          (batch_id, created_at, max_wrong, front_threshold, back_threshold,
           accepted_count, wrong_count, feasible, result_json)
        VALUES (?,?,?,?,?,?,?,?,?)
        """,
        (batch_id, now(), max_wrong,
         chosen.get("front_threshold"), chosen.get("back_threshold"),
         result.get("accepted_count"), result.get("wrong_count"),
         1 if result.get("feasible") else 0,
         json.dumps(result, ensure_ascii=False)),
    )
    return int(cur.lastrowid)


def list_trials(conn: sqlite3.Connection, batch_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM ocr_trials WHERE batch_id=? ORDER BY id DESC",
        (batch_id,)).fetchall()


def get_trial(conn: sqlite3.Connection, trial_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM ocr_trials WHERE id=?", (trial_id,)).fetchone()


def latest_trial(conn: sqlite3.Connection, batch_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM ocr_trials WHERE batch_id=? ORDER BY id DESC LIMIT 1",
        (batch_id,)).fetchone()


def trial_summary_for_batches(conn: sqlite3.Connection) -> dict[int, sqlite3.Row]:
    """每个批次最近一次试算（供首页列表）。"""
    out: dict[int, sqlite3.Row] = {}
    for row in conn.execute(
        "SELECT * FROM ocr_trials ORDER BY id DESC"
    ).fetchall():
        out.setdefault(int(row["batch_id"]), row)
    return out


# ---------------- 全部转人工 ----------------

def create_handoff(conn: sqlite3.Connection, batch_id: int,
                    trial_id: int | None) -> int:
    cur = conn.execute(
        "INSERT INTO ocr_handoffs (batch_id, trial_id, created_at, scope) "
        "VALUES (?,?,?, 'all')",
        (batch_id, trial_id, now()),
    )
    handoff_id = int(cur.lastrowid)
    sheet_rows = get_batch_sheet_rows(conn, batch_id)
    trial_result = None
    if trial_id is not None:
        t = get_trial(conn, trial_id)
        if t is not None and t["batch_id"] == batch_id:
            trial_result = json.loads(t["result_json"])
    eval_by_index: dict[int, dict[str, Any]] = {}
    if trial_result and trial_result.get("feasible"):
        for ev in trial_result.get("sheet_evals", []):
            eval_by_index[ev["index"]] = ev
    # get_batch_sheet_rows 按 scheme_code, sheet_no 排序；与 optimize 输入顺序一致
    # （路由传入的 sheets 也来自该函数），故 index 即此处枚举序号。
    items = []
    for idx, sr in enumerate(sheet_rows):
        ev = eval_by_index.get(idx)
        if ev is not None:
            reason = "；".join(ev.get("reasons", [])) or (
                "接收且页码一致" if ev.get("accepted") else "未接收")
        else:
            reason = "全部转人工：未关联阈值试算"
        detail = {
            "recognized": {
                "fl": sr["front_l"], "fr": sr["front_r"],
                "bl": sr["back_l"], "br": sr["back_r"]},
            "expected": {
                "fl": sr["exp_fl"], "fr": sr["exp_fr"],
                "bl": sr["exp_bl"], "br": sr["exp_br"]},
            "conf": {"front": sr["front_conf"], "back": sr["back_conf"]},
            "front_scan_no": sr["front_scan_no"],
            "back_scan_no": sr["back_scan_no"],
            "trial_eval": ev,
        }
        items.append((handoff_id, sr["id"], sr["scheme_code"], sr["book_name"],
                      sr["sheet_no"], reason[:500],
                      json.dumps(detail, ensure_ascii=False)))
    conn.executemany(
        """
        INSERT INTO ocr_manual_items
          (handoff_id, batch_sheet_id, scheme_code, book_name, sheet_no,
           reason, detail_json)
        VALUES (?,?,?,?,?,?,?)
        """,
        items,
    )
    return handoff_id


def list_handoffs(conn: sqlite3.Connection, limit: int = 10) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT h.*, b.source_name AS batch_name, b.sheet_count AS sheet_count,
               (SELECT COUNT(*) FROM ocr_manual_items i WHERE i.handoff_id=h.id) AS item_count
          FROM ocr_handoffs h
          JOIN ocr_batches b ON b.id=h.batch_id
         ORDER BY h.id DESC LIMIT ?
        """, (limit,)).fetchall()


def get_handoff(conn: sqlite3.Connection, handoff_id: int) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT h.*, b.source_name AS batch_name, b.id AS batch_id_real
          FROM ocr_handoffs h
          JOIN ocr_batches b ON b.id=h.batch_id
         WHERE h.id=?
        """, (handoff_id,)).fetchone()


def get_manual_items(conn: sqlite3.Connection, handoff_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM ocr_manual_items WHERE handoff_id=? ORDER BY id",
        (handoff_id,)).fetchall()


def resolve_handoff(conn: sqlite3.Connection, handoff_id: int) -> None:
    conn.execute(
        "UPDATE ocr_handoffs SET resolved_at=? WHERE id=?", (now(), handoff_id))
