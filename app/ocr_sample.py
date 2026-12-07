"""OCR 验收页的可试跑样例：一批两册、共 11 张印张。

册甲 OCR-A：6 印张，历史方案来自“正面第 3–5 面倒序”的校正试算（cost=1），
  演示 OCR 行按扫描号上报、核算却照所选方案把扫描号映射回正确印张/页码。
册乙 OCR-B：5 印张，历史方案为原序（cost=0）。

质量情形刻意覆盖阈值权衡：
  OA-3 高置信页码错收(0.98/0.97)、OB-2 中置信错收(0.98/0.83)、OB-5 低置信错收(0.72/0.99)；
  OA-4 正面低置信(0.61)、OB-3 背面低置信(0.58)、OA-6 背面缺页码。
预期寻优（见 tests/test_ocr.py）：
  上限 0 -> 接收 4、错收 0，选中 (正 0.99, 背 0.58)；
  上限 1 -> 接收 6、错收 1（OA 册印张 3），选中 (0.97, 0.97)；
  上限 2 -> 接收 8、错收 2；上限 3 -> 接收 10、错收 3。
"""
from __future__ import annotations

import csv
import io
import sqlite3
from functools import lru_cache
from typing import Any

from . import db, ocr, ocr_db
from .solver import ScanRow, solve

CODE_A = "OCR-A"
CODE_B = "OCR-B"
BOOK_A_NAME = "OCR验收样例·册甲（6印张·历史方案含倒序）"
BOOK_B_NAME = "OCR验收样例·册乙（5印张）"
SAMPLE_SOURCE_NAME = "OCR 多册试跑样例（2 册 11 印张）"

# 每册每印张的 OCR 质量画像：置信分 + 页码篡改/留空
PROFILES: dict[str, dict[int, dict[str, Any]]] = {
    "A": {
        1: {"fc": 0.99, "bc": 0.985},
        2: {"fc": 0.97, "bc": 0.99},
        3: {"fc": 0.98, "bc": 0.97, "wrong": {"fl": 29}},
        4: {"fc": 0.61, "bc": 0.98},
        5: {"fc": 0.99, "bc": 0.98},
        6: {"fc": 0.98, "bc": 0.55, "blank": {"br"}},
    },
    "B": {
        1: {"fc": 0.99, "bc": 0.99},
        2: {"fc": 0.98, "bc": 0.83, "wrong": {"br": 77}},
        3: {"fc": 0.99, "bc": 0.58},
        4: {"fc": 0.98, "bc": 0.97},
        5: {"fc": 0.72, "bc": 0.99, "wrong": {"fl": 17}},
    },
}
TRIAL_NO = {"A": "OCR-TRIAL-A", "B": "OCR-TRIAL-B"}


def _make_sheets(n: int) -> list[dict[str, int]]:
    """合成 n 张印张拼版表，4n 个页码互不重复。"""
    total = 4 * n
    sheets = []
    for i in range(n):
        sheets.append({
            "sheet_no": i + 1,
            "fl": total - 2 * i,
            "fr": 2 * i + 1,
            "bl": 2 * i + 2,
            "br": total - 2 * i - 1,
        })
    return sheets


def _scan_rows(sheets: list[dict], side: str, perm: list[int]) -> list[dict]:
    """按实扫顺序生成扫描表行；扫描号编码其真实所属印张 old+1。"""
    prefix = "F" if side == "front" else "B"
    rows = []
    for new_pos, old in enumerate(perm):
        s = sheets[old]
        l, r = (s["fl"], s["fr"]) if side == "front" else (s["bl"], s["br"])
        rows.append({"scan_no": f"{prefix}{old + 1}", "l": l, "r": r})
    return rows


def _perm_reverse_segment(n: int, lo: int, hi: int) -> list[int]:
    p = list(range(n))
    p[lo:hi + 1] = p[lo:hi + 1][::-1]
    return p


def _format_conf(c: float) -> str:
    return str(c)


def _build_volume(key: str, code: str, name: str, n: int,
                   front_perm: list[int]) -> dict[str, Any]:
    sheets = _make_sheets(n)
    front_scans = _scan_rows(sheets, "front", front_perm)
    back_scans = _scan_rows(sheets, "back", list(range(n)))

    front_solver_rows = [
        ScanRow(r["scan_no"], i, r["l"], r["r"]) for i, r in enumerate(front_scans)]
    back_solver_rows = [
        ScanRow(r["scan_no"], i, r["l"], r["r"]) for i, r in enumerate(back_scans)]
    result = solve(sheets, front_solver_rows, back_solver_rows, [])
    if not result.get("feasible"):
        raise RuntimeError(f"样例册 {code} 的历史方案求解失败：{result.get('reason')}")

    ref = ocr.reference_from_plan(
        code=code, book_id=-1, book_name=name, run_id=None,
        plan_index=0, result=result)

    # 依据冻结映射与质量画像生成 OCR CSV 行
    csv_rows: list[tuple] = []
    for sh in sorted(sheets, key=lambda s: s["sheet_no"]):
        sn = int(sh["sheet_no"])
        prof = PROFILES[key][sn]
        f_scan = ref["faces"]["front"][sn]
        b_scan = ref["faces"]["back"][sn]

        def page(field: str, expected: int) -> int | None:
            if field in prof.get("blank", set()):
                return None
            if field in prof.get("wrong", {}):
                return int(prof["wrong"][field])
            return expected

        fl = page("fl", sh["fl"])
        fr = page("fr", sh["fr"])
        bl = page("bl", sh["bl"])
        br = page("br", sh["br"])
        csv_rows.append((TRIAL_NO[key], code, "正面", f_scan,
                         "" if fl is None else fl, "" if fr is None else fr,
                         _format_conf(prof["fc"])))
        csv_rows.append((TRIAL_NO[key], code, "背面", b_scan,
                         "" if bl is None else bl, "" if br is None else br,
                         _format_conf(prof["bc"])))

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["试算号", "方案序号", "正背面", "扫描号",
                     "识别左页码", "识别右页码", "置信分"])
    writer.writerows(csv_rows)
    csv_text = buf.getvalue()

    ocr_rows = ocr.parse_ocr_csv(csv_text, source="sample.csv")
    # book_id 占位在持久化后由调用方补齐；校验只依赖 code 映射
    ref_for_validate = dict(ref)
    observations = ocr.validate_ocr_batch(ocr_rows, {code: ref_for_validate})

    return {
        "key": key, "code": code, "name": name, "n": n,
        "sheets": sheets, "front_scans": front_scans, "back_scans": back_scans,
        "solve_result": result, "ref": ref, "csv_text": csv_text,
        "ocr_rows": ocr_rows, "observations": observations,
    }


@lru_cache(maxsize=1)
def build_sample_bundle() -> dict[str, Any]:
    """构造完整样例（纯内存，含解析与整批校验，保证样例本身合法）。"""
    vol_a = _build_volume(
        "A", CODE_A, BOOK_A_NAME, 6, _perm_reverse_segment(6, 2, 4))
    vol_b = _build_volume(
        "B", CODE_B, BOOK_B_NAME, 5, list(range(5)))
    volumes = [vol_a, vol_b]
    refs = {v["code"]: v["ref"] for v in volumes}
    rows = [r for v in volumes for r in v["ocr_rows"]]
    observations = [o for v in volumes for o in v["observations"]]
    # 跨两册再做一次整批校验（与真实上传同路径）
    ocr.validate_ocr_batch(rows, refs)
    # 两册各自带表头，对外下载/展示时合并为单表头 CSV
    header = ("试算号,方案序号,正背面,扫描号,识别左页码,识别右页码,置信分\n")
    body = "".join(
        "\n".join(v["csv_text"].splitlines()[1:]) + "\n" for v in volumes)
    csv_text = header + body
    return {
        "volumes": volumes, "refs": refs, "rows": rows,
        "observations": observations, "csv_text": csv_text,
    }


def sample_csv_text() -> str:
    return build_sample_bundle()["csv_text"]


def load_or_create_sample(conn: sqlite3.Connection) -> dict[str, Any]:
    """在调用方事务内写入样例书册/历史试算/对照方案/样例批次，并跑一次 L=0 试算。"""
    existing = conn.execute(
        "SELECT id FROM ocr_batches WHERE source_kind='sample' ORDER BY id LIMIT 1"
    ).fetchone()
    if existing is not None:
        batch_id = int(existing["id"])
        trial = ocr_db.latest_trial(conn, batch_id)
        return {"batch_id": batch_id,
                "trial_id": int(trial["id"]) if trial else None,
                "created": False}

    bundle = build_sample_bundle()
    refs_for_save: dict[str, dict[str, Any]] = {}
    batch_obs: list[ocr.SheetObs] = []
    all_rows: list[ocr.OcrRow] = []

    for vol in bundle["volumes"]:
        book_id = db.create_book(conn, vol["name"],
                                 "OCR 验收试跑样例：每册对照一个已翻检历史方案")
        db.replace_sheets(conn, book_id, vol["sheets"])
        db.replace_scans(conn, book_id, "front", vol["front_scans"])
        db.replace_scans(conn, book_id, "back", vol["back_scans"])

        snapshot = {
            "sample": True, "code": vol["code"],
            "sheets": vol["sheets"],
            "front": vol["front_scans"], "back": vol["back_scans"], "pairs": [],
        }
        run_id = db.save_run(
            conn, book_id, snapshot=snapshot, pair_count=0,
            result=vol["solve_result"])

        ref = dict(vol["ref"])
        ref["book_id"] = book_id
        ref["source_run_id"] = run_id
        ref_id = ocr_db.upsert_reference(conn, ref)
        saved_ref = dict(ref)
        saved_ref["id"] = ref_id
        refs_for_save[vol["code"]] = saved_ref
        batch_obs.extend(vol["observations"])
        all_rows.extend(vol["ocr_rows"])

    batch_id = ocr_db.save_batch(
        conn, source_kind="sample", source_name=SAMPLE_SOURCE_NAME,
        file_count=1, rows=all_rows, sheets=batch_obs, refs=refs_for_save)

    result = ocr.optimize_thresholds(
        [s.to_dict() for s in batch_obs], max_wrong=0)
    trial_id = ocr_db.save_trial(conn, batch_id, 0, result)
    return {"batch_id": batch_id, "trial_id": trial_id, "created": True}


def main() -> None:
    db.init_db()
    conn = sqlite3.connect(db.DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        info = load_or_create_sample(conn)
        conn.commit()
        if info["created"]:
            print(f"已写入 OCR 多册样例：batch_id={info['batch_id']}，"
                  f"首次 L=0 试算 trial_id={info['trial_id']}")
        else:
            print(f"OCR 样例批次已存在：batch_id={info['batch_id']}，跳过。")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
