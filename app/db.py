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
