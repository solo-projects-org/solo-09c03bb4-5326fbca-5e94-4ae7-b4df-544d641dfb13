"""可试跑样例：8 张印张（32 面）。

- 正面实扫时第 3–5 面（对应叠次 3、4、5 的连续段）被整体倒序；
- 背面保持原序，但留两个未辨认面；
- 馆员已确认一条同张关系。
预期：最优倒转次数 = 1，且方案唯一（只有正面需要倒转）。
"""
from __future__ import annotations

import sqlite3

from . import db

SAMPLE_BOOK_NAME = "样例册·8印张"


def _sample_dataset() -> dict:
    sheets = [
        # sheet_no, 正面左/右, 背面左/右（合成折手，仅保证自洽）
        (1, 32, 1, 2, 31),
        (2, 30, 3, 4, 29),
        (3, 28, 5, 6, 27),
        (4, 26, 7, 8, 25),
        (5, 24, 9, 10, 23),
        (6, 22, 11, 12, 21),
        (7, 20, 13, 14, 19),
        (8, 18, 15, 16, 17),
    ]
    sheet_rows = [
        {"sheet_no": no, "fl": fl, "fr": fr, "bl": bl, "br": br}
        for no, fl, fr, bl, br in sheets
    ]

    # 正面：正确叠次的扫描号 F1..F8；实扫时位置 2..4（0-based，即第 3–5 面）倒序
    front_in_order = [
        ("F1", 32, 1),
        ("F2", 30, 3),
        ("F3", 28, 5),
        ("F4", 26, 7),
        ("F5", 24, 9),
        ("F6", 22, 11),
        ("F7", 20, 13),
        ("F8", 18, 15),
    ]
    order = [0, 1, 4, 3, 2, 5, 6, 7]
    blank_front_positions = {6}  # 第 7 面未辨认
    front_rows = []
    for new_pos, old in enumerate(order):
        no, l, r = front_in_order[old]
        if new_pos in blank_front_positions:
            l, r = None, None
        front_rows.append({"scan_no": no, "l": l, "r": r})

    # 背面：保持原序，第 2、8 面未辨认
    back_in_order = [
        ("B1", 2, 31),
        ("B2", 4, 29),
        ("B3", 6, 27),
        ("B4", 8, 25),
        ("B5", 10, 23),
        ("B6", 12, 21),
        ("B7", 14, 19),
        ("B8", 16, 17),
    ]
    blank_back_positions = {1, 7}
    back_rows = []
    for i, (no, l, r) in enumerate(back_in_order):
        if i in blank_back_positions:
            l, r = None, None
        back_rows.append({"scan_no": no, "l": l, "r": r})

    # 同张确认：正面 F4 与背面 B4 属于同一张印张（叠次 4）
    pairs = [{"front_scan_no": "F4", "back_scan_no": "B4"}]

    return {
        "sheets": sheet_rows,
        "front": front_rows,
        "back": back_rows,
        "pairs": pairs,
    }


def seed_if_empty(conn: sqlite3.Connection) -> int | None:
    """库内无书时写入样例，返回新书 id；已存在则返回 None。"""
    existing = conn.execute("SELECT 1 FROM books LIMIT 1").fetchone()
    if existing:
        return None
    return load_sample(conn, name=SAMPLE_BOOK_NAME)


def load_sample(conn: sqlite3.Connection, name: str = SAMPLE_BOOK_NAME,
                note: str = "系统生成的试跑样例：正面第3–5面倒序，背面有未辨面") -> int:
    data = _sample_dataset()
    cur = conn.execute(
        "INSERT INTO books(name, note, created_at) VALUES (?,?,datetime('now'))",
        (name, note),
    )
    book_id = cur.lastrowid
    db.replace_sheets(conn, book_id, data["sheets"])
    db.replace_scans(conn, book_id, "front", data["front"])
    db.replace_scans(conn, book_id, "back", data["back"])
    for p in data["pairs"]:
        fs = db.find_scan(conn, book_id, "front", p["front_scan_no"])
        bs = db.find_scan(conn, book_id, "back", p["back_scan_no"])
        db.add_pair(conn, book_id, fs["id"], bs["id"])
    return book_id


def main() -> None:
    db.init_db()
    conn = sqlite3.connect(db.DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        new_id = seed_if_empty(conn)
        conn.commit()
        if new_id is None:
            print("库内已有书册，跳过样例写入。")
        else:
            print(f"已写入样例册《{SAMPLE_BOOK_NAME}》，book_id={new_id}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
