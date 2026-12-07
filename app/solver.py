"""倒序校正求解器（纯函数，不依赖 Flask / 数据库）。

问题模型
========
一册折页书至多 80 张印张。拼版表按正确叠次列出每张印张的正面左/右、背面左/右
页码。正、背两份扫描表按实扫顺序逐面记录：扫描号 + 已辨认的左/右页码（未辨留空）。

移叠事故只会把**一个连续叠次段**整体倒序，因此每一侧（正面/背面）允许的校正动作
只有两种：保持原序，或倒转一个连续段 [l, r]（1-based，闭区间）。

校正后须同时满足：
1. 每个已辨认页码都与拼版表中同位置印张的对应面页码一致；
2. 馆员确认的“同一张”正/背扫描，校正后落在同一叠次位置。

目标：两侧倒转次数之和最小（保持原序代价 0，倒转一段代价 1，故最优代价 ∈ {0,1,2}）。
最优不唯一时给出两个具体方案。
"""
from __future__ import annotations

from dataclasses import dataclass

MAX_SHEETS = 80


@dataclass(frozen=True)
class ScanRow:
    """一条扫描记录。pos 为 0-based 实扫位置，l/r 为已辨页码（None 表示未辨）。"""
    scan_no: str
    pos: int
    l: int | None
    r: int | None


@dataclass(frozen=True)
class Candidate:
    """一侧的一个候选校正。l/r 为 0-based 闭区间；l is None 表示保持原序。"""
    l: int | None
    r: int | None
    cost: int
    perm: tuple[int, ...]          # 校正后位置 -> 原扫描位置（倒转为对合，故即逆置换）
    arranged: tuple[ScanRow, ...]  # 校正后的扫描序列
    signature: tuple[int, ...]     # 各条同张确认中，本侧配对扫描落到的校正后位置


def _parse_page(value) -> int | None:
    if value is None:
        return None
    if isinstance(value, int):
        return value
    s = str(value).strip()
    if not s:
        return None
    return int(s)


def _candidate_perm(n: int, l: int | None, r: int | None) -> tuple[int, ...]:
    perm = list(range(n))
    if l is not None:
        perm[l:r + 1] = perm[l:r + 1][::-1]
    return tuple(perm)


def _page_matches(row: ScanRow, target_l: int, target_r: int) -> bool:
    """已辨页码（可能全空）是否与拼版表目标页码相容。"""
    if row.l is not None and row.l != target_l:
        return False
    if row.r is not None and row.r != target_r:
        return False
    return True


def _build_candidates(
    rows: tuple[ScanRow, ...],
    targets: tuple[tuple[int, int], ...],
    side_pair_positions: tuple[int, ...],
) -> list[Candidate]:
    """枚举一侧全部可行候选：原序 + 每个连续段倒转（长度 1 的段等同原序，跳过）。

    side_pair_positions：本侧参与各条同张确认的扫描原位置（按确认顺序）。
    签名为这些扫描校正后所在位置；正背两侧签名逐元相等，即每条确认的两面同位置。
    """
    n = len(rows)
    out: list[Candidate] = []

    def make(l: int | None, r: int | None, cost: int) -> Candidate | None:
        perm = _candidate_perm(n, l, r)
        arranged = tuple(rows[p] for p in perm)
        for i, row in enumerate(arranged):
            if not _page_matches(row, targets[i][0], targets[i][1]):
                return None
        # 倒转段是对合：perm[原位置] 即该扫描校正后的位置
        signature = tuple(perm[p] for p in side_pair_positions)
        return Candidate(l=l, r=r, cost=cost, perm=perm,
                         arranged=arranged, signature=signature)

    identity = make(None, None, 0)
    if identity is not None:
        out.append(identity)
    for l in range(n):
        for r in range(l + 1, n):  # r>l：长度 1 的倒转无意义
            cand = make(l, r, 1)
            if cand is not None:
                out.append(cand)
    return out


def solve(
    sheets: list[dict],
    front_rows: list[ScanRow],
    back_rows: list[ScanRow],
    pairs: list[dict],
) -> dict:
    """求最少倒转校正方案。

    sheets: [{"sheet_no":1..n, "fl","fr","bl","br"}]，按正确叠次排列
    front_rows / back_rows: 实扫顺序的扫描记录，长度须都等于 n
    pairs: [{"front_scan_no": ..., "back_scan_no": ...}]

    返回 dict：
      feasible=False 时含 reason；
      feasible=True 时含 optimal_cost 与 plans（1 或 2 个具体方案）。
    """
    n = len(sheets)
    if n == 0:
        return {"feasible": False, "reason": "拼版表为空，无法试算。"}
    if n > MAX_SHEETS:
        return {"feasible": False,
                "reason": f"印张数 {n} 超过上限 {MAX_SHEETS}。"}
    if len(front_rows) != n or len(back_rows) != n:
        return {"feasible": False,
                "reason": f"扫描面数与拼版表不一致：正面 {len(front_rows)}、"
                          f"背面 {len(back_rows)}、印张 {n}。"}

    front_targets = tuple((_parse_page(s["fl"]), _parse_page(s["fr"])) for s in sheets)
    back_targets = tuple((_parse_page(s["bl"]), _parse_page(s["br"])) for s in sheets)

    # 扫描号 -> 原扫描位置
    f_index = {row.scan_no: row.pos for row in front_rows}
    b_index = {row.scan_no: row.pos for row in back_rows}

    # 校验同张确认：扫描号存在，且确认之间不允许一侧位置重复（一张扫描不能配两张）
    pair_specs: list[tuple[int, int]] = []
    seen_f: set[int] = set()
    seen_b: set[int] = set()
    for p in pairs:
        fno, bno = p["front_scan_no"], p["back_scan_no"]
        if fno not in f_index:
            return {"feasible": False,
                    "reason": f"同张确认引用了不存在的正面扫描号 {fno}。"}
        if bno not in b_index:
            return {"feasible": False,
                    "reason": f"同张确认引用了不存在的背面扫描号 {bno}。"}
        fp, bp = f_index[fno], b_index[bno]
        if fp in seen_f:
            return {"feasible": False,
                    "reason": f"正面扫描 {fno} 被多次确认同张，数据冲突。"}
        if bp in seen_b:
            return {"feasible": False,
                    "reason": f"背面扫描 {bno} 被多次确认同张，数据冲突。"}
        seen_f.add(fp)
        seen_b.add(bp)
        pair_specs.append((fp, bp))

    f_pair_positions = tuple(fp for fp, _ in pair_specs)
    b_pair_positions = tuple(bp for _, bp in pair_specs)

    f_cands = _build_candidates(tuple(front_rows), front_targets, f_pair_positions)
    b_cands = _build_candidates(tuple(back_rows), back_targets, b_pair_positions)
    if not f_cands:
        return {"feasible": False,
                "reason": "正面扫描不存在任何与拼版表相容的倒转方案。"}
    if not b_cands:
        return {"feasible": False,
                "reason": "背面扫描不存在任何与拼版表相容的倒转方案。"}

    # 签名：每条同张确认中，本侧配对扫描校正后所处位置（落点）。
    # 两侧签名逐元相等，即每条确认的正/背两面落在同一叠次位置。
    f_groups: dict[tuple, Candidate] = {}
    for c in f_cands:
        cur = f_groups.get(c.signature)
        if cur is None or c.cost < cur.cost:
            f_groups[c.signature] = c
    b_groups: dict[tuple, Candidate] = {}
    for c in b_cands:
        cur = b_groups.get(c.signature)
        if cur is None or c.cost < cur.cost:
            b_groups[c.signature] = c

    common = set(f_groups) & set(b_groups)
    if not common:
        return {"feasible": False,
                "reason": "页码可以对齐，但没有任何方案能同时满足全部同张确认；"
                          "新确认可能导致无解，已退回，原试算结果仍可查看。"}

    best_cost = min(f_groups[s].cost + b_groups[s].cost for s in common)

    def _key(sig):
        # None（保持原序）用 n 作哨兵，保证排序键类型一致、输出稳定
        fc, bc = f_groups[sig], b_groups[sig]
        return (
            n if fc.l is None else fc.l,
            n if bc.l is None else bc.l,
            n if fc.r is None else fc.r,
            n if bc.r is None else bc.r,
        )

    best_sigs = sorted(
        (s for s in common if f_groups[s].cost + b_groups[s].cost == best_cost),
        key=_key,
    )

    plans = [_plan_payload(f_groups[s], b_groups[s], sheets) for s in best_sigs[:2]]
    return {
        "feasible": True,
        "optimal_cost": best_cost,
        "unique": len(best_sigs) == 1,
        "plan_count_available": len(best_sigs),
        "plans": plans,
    }


def _range_text(c: Candidate) -> str:
    if c.l is None:
        return "保持原序"
    return f"倒转第 {c.l + 1}–{c.r + 1} 面（连续 {c.r - c.l + 1} 面）"


def _plan_payload(fc: Candidate, bc: Candidate, sheets: list[dict]) -> dict:
    def side_payload(c: Candidate, side: str) -> dict:
        rows = []
        for pos, row in enumerate(c.arranged):
            tgt = sheets[pos]
            if side == "front":
                tl, tr = tgt["fl"], tgt["fr"]
            else:
                tl, tr = tgt["bl"], tgt["br"]
            rows.append({
                "position": pos + 1,
                "scan_no": row.scan_no,
                "recognized_l": row.l,
                "recognized_r": row.r,
                "target_l": tl,
                "target_r": tr,
                "l_ok": row.l is None or row.l == tl,
                "r_ok": row.r is None or row.r == tr,
            })
        return {
            "action": _range_text(c),
            "cost": c.cost,
            "l": c.l,
            "r": c.r,
            "rows": rows,
        }

    return {
        "total_cost": fc.cost + bc.cost,
        "front": side_payload(fc, "front"),
        "back": side_payload(bc, "back"),
    }


def check_confirmations_feasible(
    sheets: list[dict],
    front_rows: list[ScanRow],
    back_rows: list[ScanRow],
    pairs: list[dict],
) -> dict:
    """供“提交同张确认”调用：直接复用同一套相容性判定。"""
    return solve(sheets, front_rows, back_rows, pairs)
