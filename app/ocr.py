"""OCR 页码验收：CSV 解析、整批校验、历史方案冻结映射、阈值对寻优。

本模块不依赖 Flask / 数据库，可直接被路由与测试调用。

业务规则（与需求逐条对应）
==========================
1. 一条 OCR 行 = 某册某方案下一个**面**（正面或背面）的识别结果：
   试算号、方案序号、正背面、扫描号、识别的左/右页码（未辨留空）、置信分(0..1)。
2. 每册对照一个馆员已人工翻检的历史方案（既有倒序校正试算的某个具体方案）。
   选定方案时把“扫描号 -> 印张号/期望左右页码”的映射冻结进对照方案；
   之后即使重传拼版表或扫描表，OCR 核算仍照冻结映射进行。
3. 上传批次先做整批校验，任一问题即退回整批、不落库：
   - 缺行：方案要求的 (正/背, 扫描号) 没有 OCR 行；
   - 同一面重复：同一 (方案, 正背面, 扫描号) 出现多行；
   - 与方案对不上：方案序号未登记、正背面非法、扫描号不属于该方案。
4. 接收单位是**整张印张**（正、背两个面，共四个页码）：
   正面置信 >= 正面阈值 且 背面置信 >= 背面阈值，且四个页码全部非空，才接收。
5. 已接收印张中任一识别页码与冻结方案期望不符，记一次**错收**（按印张计 1 次）。
6. 给定错收张数上限 L，在全部“按观测置信分生成”的阈值对网格中，
   找错收 <= L 且接收张数最多的一对阈值；并列时取错收更少、阈值更严格者
   （对本批决策相同，但更保守，便于沿用至后续批次）。
"""
from __future__ import annotations

import csv
import io
import math
import re
from bisect import bisect_right
from dataclasses import dataclass
from typing import Any

# ---------------- CSV 表头与取值 ----------------

TRIAL_ALIASES = ("trial_no", "trial_id", "trial", "试算号", "试算编号", "OCR试算号")
SCHEME_ALIASES = ("scheme_code", "scheme_no", "scheme_id", "plan_no", "方案序号",
                  "方案号", "方案编号", "对照方案")
SIDE_ALIASES = ("side", "face", "正背面", "面别", "正反面")
SCAN_ALIASES = ("scan_no", "scan_id", "扫描号", "扫描编号", "编号")
PAGE_L_ALIASES = ("recognized_l", "page_l", "left_page", "l",
                  "识别左页码", "识别左", "左页码", "已辨左", "正面左")
PAGE_R_ALIASES = ("recognized_r", "page_r", "right_page", "r",
                  "识别右页码", "识别右", "右页码", "已辨右", "正面右")
CONF_ALIASES = ("confidence", "conf", "score", "置信分", "置信度", "置信", "识别置信")

# 兼容把左右页码写在同一列的导出（形如 "32,1" / "32/1" / "32 1"）
COMBO_PAGE_ALIASES = ("recognized_pages", "pages", "识别的左右页码", "识别页码",
                      "左右页码")

_CODE_RE = re.compile(r"^[\w一-鿿][\w一-鿿\-_.]*$", re.UNICODE)


class OcrCsvError(ValueError):
    """OCR CSV 本身无法解析（表头/取值非法）。"""


class OcrBatchError(ValueError):
    """整批校验未通过；errors 为全部问题清单（一次性返回，便于馆员修正）。"""

    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        super().__init__("；".join(self.errors[:5]))


@dataclass(frozen=True)
class OcrRow:
    line_no: int
    trial_no: str
    scheme_code: str
    side: str          # 'front' | 'back'
    scan_no: str
    l: int | None
    r: int | None
    conf: float
    source: str = ""   # 来源文件名（多文件上传时区分），粘贴时为空


def norm_side(raw: str | None) -> str | None:
    """把各种正背面写法归一为 front/back；无法识别返回 None。"""
    s = (raw or "").strip().lower().replace(" ", "").replace("　", "")
    if s in ("正", "正面", "正页", "正面页", "front", "f", "frontside", "front_side"):
        return "front"
    if s in ("背", "背面", "背页", "背面页", "back", "b", "backside", "back_side"):
        return "back"
    return None


def side_label(side: str) -> str:
    return "正面" if side == "front" else "背面"


def valid_code(code: str) -> bool:
    return bool(code) and len(code) <= 40 and bool(_CODE_RE.match(code))


def _norm_header(name: str) -> str:
    return (name or "").strip().lower().replace(" ", "").replace("　", "")


def _find_column(fieldnames: list[str], aliases: tuple[str, ...]) -> str | None:
    norm_map = {_norm_header(f): f for f in fieldnames}
    for alias in aliases:
        hit = norm_map.get(_norm_header(alias))
        if hit is not None:
            return hit
    return None


def _page_int(raw: str | None, line_no: int, field: str) -> int | None:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError as exc:
        raise OcrCsvError(
            f"第 {line_no} 行{field}页码必须是整数或留空，收到：{raw!r}") from exc


def _conf_float(raw: str | None, line_no: int) -> float:
    s = (raw or "").strip()
    if not s:
        raise OcrCsvError(f"第 {line_no} 行置信分不能为空（未辨页码时页码留空即可）。")
    try:
        value = float(s)
    except ValueError as exc:
        raise OcrCsvError(f"第 {line_no} 行置信分必须是 0 到 1 的数字，收到：{raw!r}") from exc
    if not (0.0 <= value <= 1.0) or not math.isfinite(value):
        raise OcrCsvError(f"第 {line_no} 行置信分须在 0 到 1 之间，收到：{raw!r}")
    return value


def _split_combo_pages(raw: str | None) -> tuple[int | None, int | None]:
    """解析合并的左右页码列：支持 '32,1'、'32/1'、'32 1'、'32；1'。"""
    s = (raw or "").strip()
    if not s:
        return None, None
    parts = re.split(r"[,/;；\s]+", s)
    parts = [p for p in parts if p]
    if len(parts) != 2:
        raise OcrCsvError(f"合并页码列须包含左右两个页码（用逗号/斜杠/空格分隔），收到：{raw!r}")
    try:
        return int(parts[0]), int(parts[1])
    except ValueError as exc:
        raise OcrCsvError(f"合并页码列中的页码必须是整数，收到：{raw!r}") from exc


def parse_ocr_csv(text: str, source: str = "") -> list[OcrRow]:
    """解析一批 OCR 结果 CSV 为 OcrRow 列表。

    必需列：试算号、方案序号、正背面、扫描号、置信分；
    左右页码两列（识别左页码/识别右页码 等别名），或一列合并的“识别的左右页码”。
    """
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise OcrCsvError("OCR 结果 CSV 为空或缺少表头。")
    fields = reader.fieldnames

    col_trial = _find_column(fields, TRIAL_ALIASES)
    col_scheme = _find_column(fields, SCHEME_ALIASES)
    col_side = _find_column(fields, SIDE_ALIASES)
    col_scan = _find_column(fields, SCAN_ALIASES)
    col_conf = _find_column(fields, CONF_ALIASES)
    missing = [name for name, col in (
        ("试算号", col_trial), ("方案序号", col_scheme), ("正背面", col_side),
        ("扫描号", col_scan), ("置信分", col_conf)) if col is None]
    if missing:
        raise OcrCsvError(
            f"OCR CSV 缺少必需列：{'、'.join(missing)}（实际表头：{fields}）")

    col_l = _find_column(fields, PAGE_L_ALIASES)
    col_r = _find_column(fields, PAGE_R_ALIASES)
    col_combo = _find_column(fields, COMBO_PAGE_ALIASES)
    if (col_l is None or col_r is None) and col_combo is None:
        raise OcrCsvError(
            "OCR CSV 缺少左右页码列（识别左页码/识别右页码，或合并列“识别的左右页码”）。")

    rows: list[OcrRow] = []
    for line_no, raw in enumerate(reader, start=2):
        if not raw or not any((v or "").strip() for v in raw.values() if v is not None):
            continue  # 跳过空行
        trial_no = (raw[col_trial] or "").strip()
        scheme_code = (raw[col_scheme] or "").strip()
        side_raw = (raw[col_side] or "").strip()
        scan_no = (raw[col_scan] or "").strip()
        if not trial_no:
            raise OcrCsvError(f"第 {line_no} 行缺少试算号。")
        if not scheme_code:
            raise OcrCsvError(f"第 {line_no} 行缺少方案序号。")
        side = norm_side(side_raw)
        if side is None:
            raise OcrCsvError(
                f"第 {line_no} 行正背面取值非法：{side_raw!r}（应为 正面/背面 或 front/back）。")
        if not scan_no:
            raise OcrCsvError(f"第 {line_no} 行缺少扫描号。")
        conf = _conf_float(raw[col_conf], line_no)
        if col_combo is not None and (col_l is None or col_r is None):
            page_l, page_r = _split_combo_pages(raw[col_combo])
        else:
            page_l = _page_int(raw[col_l] if col_l else None, line_no, "左")
            page_r = _page_int(raw[col_r] if col_r else None, line_no, "右")
        rows.append(OcrRow(
            line_no=line_no, trial_no=trial_no, scheme_code=scheme_code,
            side=side, scan_no=scan_no, l=page_l, r=page_r, conf=conf,
            source=source or ""))
    if not rows:
        raise OcrCsvError("OCR 结果 CSV 没有数据行。")
    return rows


# ---------------- 历史方案 -> 冻结对照映射 ----------------

def reference_from_plan(
    *,
    code: str,
    book_id: int,
    book_name: str,
    run_id: int | None,
    plan_index: int,
    result: dict[str, Any],
    ref_id: int | None = None,
    inspected_at: str = "",
    created_at: str = "",
) -> dict[str, Any]:
    """把既有试算结果中的一个具体方案固化为 OCR 对照方案。

    返回可直接入库的 dict：sheets 为按叠次排列的期望四页码，
    scan_map / faces 给出 (side, scan_no) -> 印张与期望页码。
    """
    if not result or not result.get("feasible"):
        raise ValueError("所选历史试算没有可行方案，不能作为对照。")
    plans = result.get("plans") or []
    if not (0 <= plan_index < len(plans)):
        raise ValueError(f"方案序号 {plan_index + 1} 不存在（该试算共 {len(plans)} 个方案）。")
    plan = plans[plan_index]
    front_rows = plan["front"]["rows"]
    back_rows = plan["back"]["rows"]
    if len(front_rows) != len(back_rows) or not front_rows:
        raise ValueError("所选方案的正/背行不完整，不能作为对照。")

    sheets: list[dict[str, int]] = []
    scan_map: dict[tuple[str, str], dict[str, int]] = {}
    faces: dict[str, dict[int, str]] = {"front": {}, "back": {}}
    for i, (fr, br) in enumerate(zip(front_rows, back_rows)):
        sheet_no = int(fr["position"])
        fl, fR = int(fr["target_l"]), int(fr["target_r"])
        bl, brp = int(br["target_l"]), int(br["target_r"])
        if int(br["position"]) != sheet_no:
            raise ValueError("所选方案正背叠次不对齐，不能作为对照。")
        sheets.append({"sheet_no": sheet_no, "fl": fl, "fr": fR, "bl": bl, "br": brp})
        scan_map[("front", fr["scan_no"])] = {
            "sheet_no": sheet_no, "l": fl, "r": fR}
        scan_map[("back", br["scan_no"])] = {
            "sheet_no": sheet_no, "l": bl, "r": brp}
        faces["front"][sheet_no] = fr["scan_no"]
        faces["back"][sheet_no] = br["scan_no"]

    return {
        "id": ref_id,
        "code": code,
        "book_id": book_id,
        "book_name": book_name,
        "source_run_id": run_id,
        "source_plan_index": plan_index,
        "inspected_at": inspected_at,
        "created_at": created_at,
        "sheets": sheets,
        "scan_map": scan_map,
        "faces": faces,
    }


def reference_from_stored(row: Any, sheets_json: str) -> dict[str, Any]:
    """从 ocr_ref_schemes 行 + sheets_json 还原内存对照方案（scan_map/faces 由 sheets 重建）。"""
    import json
    sheets = json.loads(sheets_json)
    scan_map: dict[tuple[str, str], dict[str, int]] = {}
    faces: dict[str, dict[int, str]] = {"front": {}, "back": {}}
    for sh in sheets:
        sn = int(sh["sheet_no"])
        for side, lk, rk in (("front", "fl", "fr"), ("back", "bl", "br")):
            scan_no = sh.get(f"{side}_scan_no")
            if scan_no is None:
                # 兼容旧快照：快照里只存页码时无法重建扫描号映射
                continue
            scan_map[(side, scan_no)] = {"sheet_no": sn,
                                         "l": int(sh[lk]), "r": int(sh[rk])}
            faces[side][sn] = scan_no
    return {
        "id": row["id"],
        "code": row["code"],
        "book_id": row["book_id"],
        "book_name": row["book_name"],
        "source_run_id": row["source_run_id"],
        "source_plan_index": row["source_plan_index"],
        "inspected_at": row["inspected_at"],
        "created_at": row["created_at"],
        "sheets": sheets,
        "scan_map": scan_map,
        "faces": faces,
    }


# ---------------- 整批校验与印张装配 ----------------

@dataclass(frozen=True)
class SheetObs:
    """一张印张的正背 OCR 观测 + 冻结方案期望。"""
    scheme_code: str
    book_id: int
    book_name: str
    sheet_no: int
    front_scan_no: str
    back_scan_no: str
    front_l: int | None
    front_r: int | None
    back_l: int | None
    back_r: int | None
    front_conf: float
    back_conf: float
    exp_fl: int
    exp_fr: int
    exp_bl: int
    exp_br: int

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


def validate_ocr_batch(rows: list[OcrRow],
                       refs: dict[str, dict[str, Any]]) -> list[SheetObs]:
    """整批校验；通过后按印张装配 SheetObs。任一问题抛出 OcrBatchError。"""
    errors: list[str] = []

    # 1) 同一面重复：键 = (方案序号, 正背面, 扫描号)
    occurrences: dict[tuple[str, str, str], list[int]] = {}
    for row in rows:
        occurrences.setdefault(
            (row.scheme_code, row.side, row.scan_no), []).append(row.line_no)
    for (code, side, scan_no), lines in sorted(
            occurrences.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2])):
        if len(lines) > 1:
            errors.append(
                f"同一面重复：方案 {code} 的{side_label(side)}扫描号 {scan_no} "
                f"在 CSV 第 {('、'.join(str(x) for x in lines))} 行重复 {len(lines)} 次。")

    # 2) 方案序号必须已登记对照方案
    codes_in_rows = sorted({r.scheme_code for r in rows})
    for code in codes_in_rows:
        if code not in refs:
            errors.append(
                f"方案序号 {code!r} 没有对应的已翻检历史方案：请先在本页为该册选用历史方案，"
                f"并让 CSV 的“方案序号”与登记的方案序号一致。")

    # 3) 逐方案核对缺行 / 对不上
    for code in codes_in_rows:
        ref = refs.get(code)
        if ref is None:
            continue
        expected_pairs = set(ref["scan_map"].keys())  # (side, scan_no)
        actual_pairs = {(k[1], k[2]) for k in occurrences if k[0] == code}
        missing = sorted(
            expected_pairs - actual_pairs,
            key=lambda k: (0 if k[0] == "front" else 1,
                           ref["scan_map"][k]["sheet_no"], k[1]))
        extra = sorted(
            actual_pairs - expected_pairs,
            key=lambda k: (0 if k[0] == "front" else 1, k[1]))
        for side, scan_no in missing:
            target = ref["scan_map"][(side, scan_no)]
            errors.append(
                f"缺行：方案 {code}《{ref['book_name']}》印张 {target['sheet_no']} 的"
                f"{side_label(side)}面扫描号 {scan_no} 缺少 OCR 行。")
        for side, scan_no in extra:
            errors.append(
                f"与方案对不上：方案 {code}《{ref['book_name']}》的"
                f"{side_label(side)}扫描号 {scan_no} 不属于所选历史方案"
                f"（扫描号或方案序号填错，或该方案不是这一版资料）。")

    if errors:
        raise OcrBatchError(errors)

    # 4) 装配印张观测（键集合已与冻结方案完全一致）
    rows_by_key = {(r.scheme_code, r.side, r.scan_no): r for r in rows}
    observations: list[SheetObs] = []
    for code in codes_in_rows:
        ref = refs[code]
        for sh in sorted(ref["sheets"], key=lambda s: int(s["sheet_no"])):
            sn = int(sh["sheet_no"])
            f_scan = ref["faces"]["front"][sn]
            b_scan = ref["faces"]["back"][sn]
            fr = rows_by_key[(code, "front", f_scan)]
            br = rows_by_key[(code, "back", b_scan)]
            observations.append(SheetObs(
                scheme_code=code, book_id=int(ref["book_id"]),
                book_name=str(ref["book_name"]), sheet_no=sn,
                front_scan_no=f_scan, back_scan_no=b_scan,
                front_l=fr.l, front_r=fr.r, back_l=br.l, back_r=br.r,
                front_conf=fr.conf, back_conf=br.conf,
                exp_fl=int(sh["fl"]), exp_fr=int(sh["fr"]),
                exp_bl=int(sh["bl"]), exp_br=int(sh["br"])))
    return observations


# ---------------- 阈值对寻优 ----------------

def _candidate_grid(confs: list[float]) -> list[float]:
    """阈值候选：0、1 与该侧全部观测置信分（去重升序）。

    接收集合只在阈值越过某个观测置信分时变化，故分数网格覆盖所有决策点；
    0 对应“不设置信门槛（仅要求页码齐全）”，1 对应最严格。
    """
    values = {0.0, 1.0}
    for c in confs:
        values.add(float(c))
    return sorted(values)


def _sheet_gate(s: dict[str, Any]) -> tuple[float, float, bool]:
    """返回 (正面门槛分 gf, 背面门槛分 gb, 是否页码全齐)。

    某侧两个页码缺一，该侧门槛分记 -1（任何 >=0 的阈值都不会放行）。
    """
    f_ok = s["front_l"] is not None and s["front_r"] is not None
    b_ok = s["back_l"] is not None and s["back_r"] is not None
    gf = float(s["front_conf"]) if f_ok else -1.0
    gb = float(s["back_conf"]) if b_ok else -1.0
    return gf, gb, f_ok and b_ok


def _page_mismatches(s: dict[str, Any]) -> list[str]:
    diffs: list[str] = []
    pairs = (
        ("正面左", "front_l", "exp_fl"),
        ("正面右", "front_r", "exp_fr"),
        ("背面左", "back_l", "exp_bl"),
        ("背面右", "back_r", "exp_br"),
    )
    for label, got_key, exp_key in pairs:
        got = s.get(got_key)
        exp = s[exp_key]
        if got is not None and int(got) != int(exp):
            diffs.append(f"{label} 识别 {got}≠方案 {exp}")
    return diffs


def evaluate_pair(sheets: list[dict[str, Any]], tf: float, tb: float) -> dict[str, Any]:
    """按给定阈值对评估整批，返回逐张判定与汇总。"""
    evals: list[dict[str, Any]] = []
    accepted = 0
    wrong = 0
    wrong_sheets: list[dict[str, Any]] = []
    for idx, s in enumerate(sheets):
        gf, gb, complete = _sheet_gate(s)
        pass_f = gf >= tf
        pass_b = gb >= tb
        is_accepted = pass_f and pass_b
        diffs = _page_mismatches(s) if complete else []
        is_wrong = is_accepted and bool(diffs)
        reasons: list[str] = []
        if not (s["front_l"] is not None and s["front_r"] is not None):
            missing = [n for n, v in (("正面左", s["front_l"]),
                                      ("正面右", s["front_r"])) if v is None]
            reasons.append("正面缺页码：" + "、".join(missing))
        elif not pass_f:
            reasons.append(f"正面置信 {s['front_conf']:.2f} < 阈值 {tf:.2f}")
        if not (s["back_l"] is not None and s["back_r"] is not None):
            missing = [n for n, v in (("背面左", s["back_l"]),
                                      ("背面右", s["back_r"])) if v is None]
            reasons.append("背面缺页码：" + "、".join(missing))
        elif not pass_b:
            reasons.append(f"背面置信 {s['back_conf']:.2f} < 阈值 {tb:.2f}")
        if is_accepted and diffs:
            reasons.extend(diffs)
        if is_accepted:
            accepted += 1
        if is_wrong:
            wrong += 1
            wrong_sheets.append(_wrong_entry(idx, s, diffs))
        evals.append({
            "index": idx,
            "scheme_code": s["scheme_code"],
            "book_id": s.get("book_id"),
            "book_name": s["book_name"],
            "sheet_no": s["sheet_no"],
            "front_scan_no": s["front_scan_no"],
            "back_scan_no": s["back_scan_no"],
            "pass_front": pass_f,
            "pass_back": pass_b,
            "complete": complete,
            "accepted": is_accepted,
            "wrong": is_wrong,
            "reasons": reasons,
        })
    return {
        "front_threshold": tf, "back_threshold": tb,
        "accepted_count": accepted, "wrong_count": wrong,
        "wrong_sheets": wrong_sheets, "evals": evals,
    }


def _wrong_entry(idx: int, s: dict[str, Any], diffs: list[str]) -> dict[str, Any]:
    return {
        "index": idx,
        "scheme_code": s["scheme_code"],
        "book_id": s.get("book_id"),
        "book_name": s["book_name"],
        "sheet_no": s["sheet_no"],
        "front_scan_no": s["front_scan_no"],
        "back_scan_no": s["back_scan_no"],
        "recognized": {
            "fl": s["front_l"], "fr": s["front_r"],
            "bl": s["back_l"], "br": s["back_r"]},
        "expected": {
            "fl": s["exp_fl"], "fr": s["exp_fr"],
            "bl": s["exp_bl"], "br": s["exp_br"]},
        "front_conf": s["front_conf"], "back_conf": s["back_conf"],
        "mismatches": diffs,
    }


def optimize_thresholds(sheets: list[dict[str, Any]], max_wrong: int) -> dict[str, Any]:
    """在置信分网格上寻找满足错收上限的最优阈值对。

    返回结构见模块 README 级文档；chosen 为选中的一对，candidates 为按
    选择规则排序的候选（最多 100 条），sheet_evals 为选中阈值下的逐张判定。
    """
    if max_wrong < 0:
        raise ValueError("错收张数上限不能为负数。")
    if not sheets:
        raise ValueError("批次没有印张数据，无法试算。")

    front_grid = _candidate_grid([float(s["front_conf"]) for s in sheets])
    back_grid = _candidate_grid([float(s["back_conf"]) for s in sheets])
    uf, ub = len(front_grid), len(back_grid)

    gates = [_sheet_gate(s) for s in sheets]
    wrong_flags = [
        (g[2] and bool(_page_mismatches(s))) for s, g in zip(sheets, gates)]

    # 按正面阈值从严到松增量维护“已过正面门槛”的印张在背面阈值秩上的计数。
    gf_buckets: dict[float, list[int]] = {}
    for i, (gf, _gb, _complete) in enumerate(gates):
        gf_buckets.setdefault(gf, []).append(i)

    rank_count = [0] * (ub + 1)
    rank_wrong = [0] * (ub + 1)
    pair_stats: list[dict[str, Any]] = []

    for kf in range(uf - 1, -1, -1):
        tf = front_grid[kf]
        for i in gf_buckets.get(tf, ()):  # 网格包含全部 gf（含 -1 之外的观测值）
            _gf, gb, _c = gates[i]
            pb = bisect_right(back_grid, gb)
            rank_count[pb] += 1
            if wrong_flags[i]:
                rank_wrong[pb] += 1
        suffix_a = [0] * (ub + 2)
        suffix_w = [0] * (ub + 2)
        for p in range(ub, -1, -1):
            suffix_a[p] = suffix_a[p + 1] + rank_count[p]
            suffix_w[p] = suffix_w[p + 1] + rank_wrong[p]
        for kb, tb in enumerate(back_grid):
            a = suffix_a[kb + 1]
            w = suffix_w[kb + 1]
            pair_stats.append({
                "front": tf, "back": tb, "accepted": a, "wrong": w,
                "feasible": w <= max_wrong,
            })

    feasible = [p for p in pair_stats if p["feasible"]]
    complete_count = sum(1 for g in gates if g[2])
    total_wrong_possible = sum(wrong_flags)

    if not feasible:
        # 没有任何阈值对能把错收压到上限内：给出全局错收最少的 operating point
        best_w = min(p["wrong"] for p in pair_stats)
        fallback = sorted(
            (p for p in pair_stats if p["wrong"] == best_w),
            key=lambda p: (-p["accepted"], -p["front"], -p["back"]),
        )[0]
        return {
            "feasible": False,
            "max_wrong": max_wrong,
            "front_grid": front_grid,
            "back_grid": back_grid,
            "chosen": None,
            "accepted_count": fallback["accepted"],
            "wrong_count": fallback["wrong"],
            "minimum_wrong": best_w,
            "total_wrong_possible": total_wrong_possible,
            "sheet_total": len(sheets),
            "complete_count": complete_count,
            "message": (f"错收上限 {max_wrong} 张过严：即使取最严阈值组合，"
                        f"最少仍有 {best_w} 张错收（全批共 {total_wrong_possible} 张"
                        f"页码不符的全齐印张）。请调大上限，或把这些印张转人工。"),
            "candidates": _rank_candidates(pair_stats),
            "candidate_total": len(pair_stats),
            "wrong_sheets": [],
            "sheet_evals": [],
        }

    # 选择规则：接收最多 -> 错收更少 -> 阈值更严格（正、背依次）
    chosen = sorted(
        feasible,
        key=lambda p: (-p["accepted"], p["wrong"], -p["front"], -p["back"]),
    )[0]
    evaluation = evaluate_pair(sheets, chosen["front"], chosen["back"])

    return {
        "feasible": True,
        "max_wrong": max_wrong,
        "front_grid": front_grid,
        "back_grid": back_grid,
        "chosen": {"front_threshold": chosen["front"],
                   "back_threshold": chosen["back"]},
        "accepted_count": evaluation["accepted_count"],
        "wrong_count": evaluation["wrong_count"],
        "sheet_total": len(sheets),
        "complete_count": complete_count,
        "not_accepted_count": len(sheets) - evaluation["accepted_count"],
        "wrong_sheets": evaluation["wrong_sheets"],
        "sheet_evals": evaluation["evals"],
        "candidates": _rank_candidates(pair_stats),
        "candidate_total": len(pair_stats),
        "message": "",
    }


def _rank_candidates(pair_stats: list[dict[str, Any]], limit: int = 100) -> list[dict[str, Any]]:
    ranked = sorted(
        pair_stats,
        key=lambda p: (not p["feasible"], -p["accepted"], p["wrong"],
                       -p["front"], -p["back"]),
    )
    return ranked[:limit]
