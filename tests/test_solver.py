"""求解器核心逻辑测试。"""
from app.solver import ScanRow, solve, MAX_SHEETS


def make_sheets(n):
    """合成 n 张印张的拼版表，页码唯一，便于辨认。"""
    total = 4 * n
    sheets = []
    for i in range(n):
        k = i + 1
        sheets.append({
            "sheet_no": k,
            "fl": total - 2 * i,
            "fr": 2 * i + 1,
            "bl": 2 * i + 2,
            "br": total - 2 * i - 1,
        })
    return sheets


def scans_from_sheets(sheets, side, perm, blanks=()):
    """按实扫顺序构造扫描序列：新位置 new_pos 上放原印张 perm[new_pos] 的扫描。
    blanks 中的新位置页码留空。"""
    rows = []
    prefix = "F" if side == "front" else "B"
    for new_pos, old in enumerate(perm):
        s = sheets[old]
        if side == "front":
            l, r = s["fl"], s["fr"]
        else:
            l, r = s["bl"], s["br"]
        if new_pos in blanks:
            l, r = None, None
        rows.append(ScanRow(f"{prefix}{old + 1}", new_pos, l, r))
    return rows


def identity_perm(n):
    return list(range(n))


def reversed_segment_perm(n, l, r):
    """实扫序列中叠次 l..r（0-based）被整体倒序后的新位置->原位置映射。"""
    p = list(range(n))
    p[l:r + 1] = p[l:r + 1][::-1]
    return p


def test_identity_already_correct_cost_zero():
    n = 6
    sheets = make_sheets(n)
    front = scans_from_sheets(sheets, "front", identity_perm(n))
    back = scans_from_sheets(sheets, "back", identity_perm(n))
    res = solve(sheets, front, back, [])
    assert res["feasible"]
    assert res["optimal_cost"] == 0
    assert res["unique"]
    plan = res["plans"][0]
    assert plan["front"]["cost"] == 0 and plan["back"]["cost"] == 0


def test_single_side_reversed_segment_cost_one():
    n = 8
    sheets = make_sheets(n)
    # 正面第 3–5 面（0-based 2..4）倒序
    f_perm = reversed_segment_perm(n, 2, 4)
    front = scans_from_sheets(sheets, "front", f_perm)
    back = scans_from_sheets(sheets, "back", identity_perm(n))
    res = solve(sheets, front, back, [])
    assert res["feasible"]
    assert res["optimal_cost"] == 1
    plan = res["plans"][0]
    assert plan["front"]["l"] == 2 and plan["front"]["r"] == 4
    assert plan["back"]["l"] is None
    # 校正后每一行都与拼版表对上
    assert all(row["l_ok"] and row["r_ok"] for row in plan["front"]["rows"])
    assert all(row["l_ok"] and row["r_ok"] for row in plan["back"]["rows"])


def test_both_sides_reversed_cost_two():
    n = 8
    sheets = make_sheets(n)
    front = scans_from_sheets(sheets, "front", reversed_segment_perm(n, 1, 3))
    back = scans_from_sheets(sheets, "back", reversed_segment_perm(n, 5, 7))
    res = solve(sheets, front, back, [])
    assert res["feasible"]
    assert res["optimal_cost"] == 2
    plan = res["plans"][0]
    assert plan["front"]["cost"] == 1 and plan["back"]["cost"] == 1


def test_blanks_still_solvable():
    n = 6
    sheets = make_sheets(n)
    f_perm = reversed_segment_perm(n, 2, 4)
    front = scans_from_sheets(sheets, "front", f_perm, blanks={0, 3})
    back = scans_from_sheets(sheets, "back", identity_perm(n), blanks={2})
    res = solve(sheets, front, back, [])
    assert res["feasible"]
    assert res["optimal_cost"] == 1
    assert res["plans"][0]["front"]["l"] == 2


def test_confirmation_aligned_with_reversal():
    n = 8
    sheets = make_sheets(n)
    # 实扫时叠次 3..5（0-based 2..4）被倒序，校正动作即倒转同一段
    f_perm = reversed_segment_perm(n, 2, 4)
    front = scans_from_sheets(sheets, "front", f_perm)
    back = scans_from_sheets(sheets, "back", identity_perm(n))
    # F4 与 B4 同张（原叠次 4，0-based 3；段中点，倒序后位置不变）
    pairs = [{"front_scan_no": "F4", "back_scan_no": "B4"}]
    res = solve(sheets, front, back, pairs)
    assert res["feasible"]
    assert res["optimal_cost"] == 1
    plan = res["plans"][0]
    assert plan["front"]["l"] == 2 and plan["front"]["r"] == 4
    # 校正后叠次 4（行索引3）上正面为 F4、背面为 B4
    assert plan["front"]["rows"][3]["scan_no"] == "F4"
    assert plan["back"]["rows"][3]["scan_no"] == "B4"


def test_confirmation_makes_no_solution():
    n = 8
    sheets = make_sheets(n)
    front = scans_from_sheets(sheets, "front", identity_perm(n))
    back = scans_from_sheets(sheets, "back", identity_perm(n))
    # 单段倒转是对合（p[p[x]]=x）：要求正面 0->0 且 1->3 同时成立。
    # 位置0 不动 => 任何倒转段都不能覆盖0；把位置1映到3需要段 [1,3]，
    # 该段下 p[1]=3，与“1->1”矛盾，故无解。
    pairs = [
        {"front_scan_no": "F1", "back_scan_no": "B1"},
        {"front_scan_no": "F2", "back_scan_no": "B4"},
    ]
    res = solve(sheets, front, back, pairs)
    assert not res["feasible"]
    assert "同张确认" in res["reason"]


def test_recognized_pages_contradict_imposition():
    n = 4
    sheets = make_sheets(n)
    front = scans_from_sheets(sheets, "front", identity_perm(n))
    # 篡改一个已辨页码，任何排列都对不上拼版表
    front[0] = ScanRow("F1", 0, 99999, front[0].r)
    back = scans_from_sheets(sheets, "back", identity_perm(n))
    res = solve(sheets, front, back, [])
    assert not res["feasible"]
    assert "正面" in res["reason"]


def test_confirmation_with_mismatched_original_positions():
    """确认的两面实扫位置不同（fp≠bp）：校正置换须把二者送到同一位置。"""
    n = 6
    sheets = make_sheets(n)
    # 实扫时叠次 3..5（0-based 2..4）倒序，实扫序列为 F1,F2,F5,F4,F3,F6
    f_perm = reversed_segment_perm(n, 2, 4)
    front = scans_from_sheets(sheets, "front", f_perm)
    back = scans_from_sheets(sheets, "back", identity_perm(n))
    # F3 实扫位置4，校正动作倒转 [2,4] 后落到位置2；B3 实扫位置2、背面原序不动
    pairs = [{"front_scan_no": "F3", "back_scan_no": "B3"}]
    res = solve(sheets, front, back, pairs)
    assert res["feasible"]
    assert res["optimal_cost"] == 1
    plan = res["plans"][0]
    assert plan["front"]["l"] == 2 and plan["front"]["r"] == 4
    assert plan["front"]["rows"][2]["scan_no"] == "F3"
    assert plan["back"]["rows"][2]["scan_no"] == "B3"


def test_non_unique_optimal_returns_two_plans():
    """原序不满足确认，但正面或背面各自倒转同一段都能满足 => 两个并列最优。
    页码全部留空以解除页码约束，仅由同张确认决定方案。"""
    n = 3
    sheets = make_sheets(n)
    front = [ScanRow(f"F{i + 1}", i, None, None) for i in range(n)]
    back = [ScanRow(f"B{i + 1}", i, None, None) for i in range(n)]
    # 实扫位置配对 (0,0)、(1,2)、(2,1)；倒转段 [1,2] 的落点置换 perm=(0,2,1)。
    #   原序：正面签名 (0,1,2) ≠ 背面签名 (0,2,1)，代价 0 不可行；
    #   方案A：正面倒 [1,2]、背面原序，两侧签名同为 (0,2,1)，代价 1；
    #   方案B：正面原序、背面倒 [1,2]，两侧签名同为 (0,1,2)，代价 1。
    pairs = [
        {"front_scan_no": "F1", "back_scan_no": "B1"},
        {"front_scan_no": "F2", "back_scan_no": "B3"},
        {"front_scan_no": "F3", "back_scan_no": "B2"},
    ]
    res = solve(sheets, front, back, pairs)
    assert res["feasible"]
    assert res["optimal_cost"] == 1
    assert not res["unique"]
    assert len(res["plans"]) == 2
    actions = {(p["front"]["cost"], p["back"]["cost"]) for p in res["plans"]}
    assert actions == {(1, 0), (0, 1)}


def test_length_limit():
    n = MAX_SHEETS + 1
    sheets = make_sheets(n)
    front = scans_from_sheets(sheets, "front", identity_perm(n))
    back = scans_from_sheets(sheets, "back", identity_perm(n))
    res = solve(sheets, front, back, [])
    assert not res["feasible"]
    assert "上限" in res["reason"]


def test_exactly_80_sheets_solves_fast():
    n = MAX_SHEETS
    sheets = make_sheets(n)
    front = scans_from_sheets(sheets, "front", reversed_segment_perm(n, 10, 70))
    back = scans_from_sheets(sheets, "back", identity_perm(n))
    res = solve(sheets, front, back, [])
    assert res["feasible"]
    assert res["optimal_cost"] == 1
    assert res["plans"][0]["front"]["l"] == 10
    assert res["plans"][0]["front"]["r"] == 70


def test_duplicate_confirmation_position_rejected():
    n = 4
    sheets = make_sheets(n)
    front = scans_from_sheets(sheets, "front", identity_perm(n))
    back = scans_from_sheets(sheets, "back", identity_perm(n))
    pairs = [
        {"front_scan_no": "F1", "back_scan_no": "B1"},
        {"front_scan_no": "F1", "back_scan_no": "B2"},
    ]
    res = solve(sheets, front, back, pairs)
    assert not res["feasible"]
    assert "冲突" in res["reason"]


def test_unknown_scan_no_in_confirmation():
    n = 4
    sheets = make_sheets(n)
    front = scans_from_sheets(sheets, "front", identity_perm(n))
    back = scans_from_sheets(sheets, "back", identity_perm(n))
    res = solve(sheets, front, back, [{"front_scan_no": "X9", "back_scan_no": "B1"}])
    assert not res["feasible"]
    assert "X9" in res["reason"]
