"""SQLite 数据访问层。

表结构：
  books       一册书
  sheets      拼版表（按正确叠次，每册至多 80 张印张）
  scans       正/背扫描表（按实扫顺序逐面：扫描号 + 已辨左右页码，未辨留空）
  pairs       馆员确认的同一张正/背扫描
  runs        试算结果（一份结果只使用起算时刻的资料快照）
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime

from flask import g

DB_PATH = os.environ.get("FOLDOUT_DB", os.path.join(os.getcwd(), "data", "foldout.db"))

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS books (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sheets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    sheet_no INTEGER NOT NULL,
    fl INTEGER,
    fr INTEGER,
    bl INTEGER,
    br INTEGER,
    UNIQUE(book_id, sheet_no)
);

CREATE TABLE IF NOT EXISTS scans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    side TEXT NOT NULL CHECK(side IN ('front','back')),
    position INTEGER NOT NULL,
    scan_no TEXT NOT NULL,
    recognized_l INTEGER,
    recognized_r INTEGER,
    UNIQUE(book_id, side, position),
    UNIQUE(book_id, side, scan_no)
);

CREATE TABLE IF NOT EXISTS pairs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    front_scan_id INTEGER NOT NULL REFERENCES scans(id) ON DELETE CASCADE,
    back_scan_id INTEGER NOT NULL REFERENCES scans(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    UNIQUE(book_id, front_scan_id, back_scan_id)
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    pair_count INTEGER NOT NULL,
    feasible INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    optimal_cost INTEGER,
    result_json TEXT NOT NULL
);

-- ---------------- OCR 页码验收 ----------------

-- 每册选用一个已人工翻检的历史方案作为 OCR 对照（每册至多一个现行对照）。
-- sheets_json 冻结所选方案的印张/期望页码及正背扫描号映射，
-- 此后重传拼版表或扫描表都不影响 OCR 核算。
CREATE TABLE IF NOT EXISTS ocr_ref_schemes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    book_name TEXT NOT NULL,
    source_run_id INTEGER REFERENCES runs(id) ON DELETE SET NULL,
    source_plan_index INTEGER NOT NULL DEFAULT 0,
    inspected_at TEXT NOT NULL DEFAULT '',
    sheets_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(book_id)
);

-- 一次上传校验通过的 OCR 批次（多册）；被整批退回的上传只写 ocr_rejected。
CREATE TABLE IF NOT EXISTS ocr_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    source_kind TEXT NOT NULL DEFAULT 'file',   -- file / paste / sample
    source_name TEXT NOT NULL DEFAULT '',
    file_count INTEGER NOT NULL DEFAULT 0,
    row_count INTEGER NOT NULL,
    volume_count INTEGER NOT NULL,
    sheet_count INTEGER NOT NULL,
    trial_nos_json TEXT NOT NULL DEFAULT '[]',
    ref_codes_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS ocr_batch_rows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL REFERENCES ocr_batches(id) ON DELETE CASCADE,
    line_no INTEGER NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    trial_no TEXT NOT NULL,
    scheme_code TEXT NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('front','back')),
    scan_no TEXT NOT NULL,
    page_l INTEGER,
    page_r INTEGER,
    conf REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ocr_rows_batch ON ocr_batch_rows(batch_id);

-- 按印张装配的观测 + 冻结期望（试算直接读这里，不依赖当前对照/书表）。
CREATE TABLE IF NOT EXISTS ocr_batch_sheets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL REFERENCES ocr_batches(id) ON DELETE CASCADE,
    ref_id INTEGER,
    scheme_code TEXT NOT NULL,
    book_id INTEGER,
    book_name TEXT NOT NULL,
    sheet_no INTEGER NOT NULL,
    front_scan_no TEXT NOT NULL,
    back_scan_no TEXT NOT NULL,
    front_l INTEGER,
    front_r INTEGER,
    front_conf REAL NOT NULL,
    back_l INTEGER,
    back_r INTEGER,
    back_conf REAL NOT NULL,
    exp_fl INTEGER NOT NULL,
    exp_fr INTEGER NOT NULL,
    exp_bl INTEGER NOT NULL,
    exp_br INTEGER NOT NULL,
    UNIQUE(batch_id, scheme_code, sheet_no)
);
CREATE INDEX IF NOT EXISTS idx_ocr_sheets_batch ON ocr_batch_sheets(batch_id);

-- 被整批退回的上传留痕（不产生可用批次，上一批不受影响）。
CREATE TABLE IF NOT EXISTS ocr_rejected (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    source_kind TEXT NOT NULL DEFAULT 'file',
    source_name TEXT NOT NULL DEFAULT '',
    error_summary TEXT NOT NULL,
    errors_json TEXT NOT NULL DEFAULT '[]'
);

-- 一次阈值寻优试算（馆员可换错收上限反复试，结果随批次永久保存）。
CREATE TABLE IF NOT EXISTS ocr_trials (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL REFERENCES ocr_batches(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    max_wrong INTEGER NOT NULL,
    front_threshold REAL,
    back_threshold REAL,
    accepted_count INTEGER,
    wrong_count INTEGER,
    feasible INTEGER NOT NULL DEFAULT 1,
    result_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ocr_trials_batch ON ocr_trials(batch_id);

-- 全部转人工的转办单与逐张明细。
CREATE TABLE IF NOT EXISTS ocr_handoffs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL REFERENCES ocr_batches(id) ON DELETE CASCADE,
    trial_id INTEGER REFERENCES ocr_trials(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    scope TEXT NOT NULL DEFAULT 'all',
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS ocr_manual_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    handoff_id INTEGER NOT NULL REFERENCES ocr_handoffs(id) ON DELETE CASCADE,
    batch_sheet_id INTEGER,
    scheme_code TEXT NOT NULL,
    book_name TEXT NOT NULL,
    sheet_no INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_ocr_items_handoff ON ocr_manual_items(handoff_id);
"""


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        conn = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 15000")
        g.db = conn
    return g.db


def close_db(exc=None) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_db(path: str | None = None) -> None:
    target = path or DB_PATH
    os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
    conn = sqlite3.connect(target)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


# ---------- 读取 ----------

def get_book(conn: sqlite3.Connection, book_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()


def list_books(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM books ORDER BY id").fetchall()


def get_sheets(conn: sqlite3.Connection, book_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM sheets WHERE book_id=? ORDER BY sheet_no", (book_id,)
    ).fetchall()


def get_scans(conn: sqlite3.Connection, book_id: int, side: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM scans WHERE book_id=? AND side=? ORDER BY position",
        (book_id, side),
    ).fetchall()


def get_pairs(conn: sqlite3.Connection, book_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT p.id, p.front_scan_id, p.back_scan_id, p.created_at,
               fs.scan_no AS front_scan_no, bs.scan_no AS back_scan_no
        FROM pairs p
        JOIN scans fs ON fs.id = p.front_scan_id
        JOIN scans bs ON bs.id = p.back_scan_id
        WHERE p.book_id=?
        ORDER BY p.id
        """,
        (book_id,),
    ).fetchall()


def get_run(conn: sqlite3.Connection, run_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()


def list_runs(conn: sqlite3.Connection, book_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM runs WHERE book_id=? ORDER BY id DESC", (book_id,)
    ).fetchall()


def find_scan(conn: sqlite3.Connection, book_id: int, side: str,
              scan_no: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM scans WHERE book_id=? AND side=? AND scan_no=?",
        (book_id, side, scan_no),
    ).fetchone()


# ---------- 写入 ----------

def create_book(conn: sqlite3.Connection, name: str, note: str) -> int:
    cur = conn.execute(
        "INSERT INTO books(name, note, created_at) VALUES (?,?,?)",
        (name.strip(), note.strip(), datetime.utcnow().isoformat(timespec="seconds")),
    )
    return cur.lastrowid


def replace_sheets(conn: sqlite3.Connection, book_id: int,
                   rows: list[dict]) -> None:
    """整册替换拼版表（单事务内完成）。"""
    conn.execute("DELETE FROM sheets WHERE book_id=?", (book_id,))
    conn.executemany(
        "INSERT INTO sheets(book_id, sheet_no, fl, fr, bl, br) "
        "VALUES (?,?,?,?,?,?)",
        [(book_id, i + 1, r["fl"], r["fr"], r["bl"], r["br"])
         for i, r in enumerate(rows)],
    )


def replace_scans(conn: sqlite3.Connection, book_id: int, side: str,
                  rows: list[dict]) -> None:
    """整侧替换扫描表。扫描被替换后，引用旧扫描的同张确认随外键级联一并清除。"""
    conn.execute("DELETE FROM scans WHERE book_id=? AND side=?", (book_id, side))
    conn.executemany(
        "INSERT INTO scans(book_id, side, position, scan_no, recognized_l, "
        "recognized_r) VALUES (?,?,?,?,?,?)",
        [(book_id, side, i + 1, r["scan_no"], r["l"], r["r"])
         for i, r in enumerate(rows)],
    )


def add_pair(conn: sqlite3.Connection, book_id: int,
             front_scan_id: int, back_scan_id: int) -> None:
    conn.execute(
        "INSERT INTO pairs(book_id, front_scan_id, back_scan_id, created_at) "
        "VALUES (?,?,?,?)",
        (book_id, front_scan_id, back_scan_id,
         datetime.utcnow().isoformat(timespec="seconds")),
    )


def save_run(conn: sqlite3.Connection, book_id: int, snapshot: dict,
             pair_count: int, result: dict) -> int:
    cur = conn.execute(
        "INSERT INTO runs(book_id, created_at, snapshot_json, pair_count, "
        "feasible, reason, optimal_cost, result_json) VALUES (?,?,?,?,?,?,?,?)",
        (
            book_id,
            datetime.utcnow().isoformat(timespec="seconds"),
            json.dumps(snapshot, ensure_ascii=False),
            pair_count,
            1 if result.get("feasible") else 0,
            result.get("reason", ""),
            result.get("optimal_cost"),
            json.dumps(result, ensure_ascii=False),
        ),
    )
    return cur.lastrowid
