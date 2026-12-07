"""OCR 页码验收页路由：对照方案登记、批次上传校验、阈值试算、全部转人工。"""
from __future__ import annotations

import json

from flask import (Blueprint, Response, abort, flash, redirect, render_template,
                   request, url_for)

from . import db, ocr, ocr_db, ocr_sample

ocr_bp = Blueprint("ocr", __name__, url_prefix="/ocr")


# ---------------- OCR 首页 ----------------

@ocr_bp.get("")
def ocr_index():
    conn = db.get_db()
    ref_views = [
        {"row": r, "sheet_count": len(json.loads(r["sheets_json"]))}
        for r in ocr_db.list_ref_rows(conn)
    ]
    return render_template(
        "ocr/index.html",
        refs=ref_views,
        selectable=ocr_db.list_selectable_plans(conn),
        batches=ocr_db.list_batches(conn),
        trial_map=ocr_db.trial_summary_for_batches(conn),
        rejected=ocr_db.list_rejected(conn),
        handoffs=ocr_db.list_handoffs(conn),
        prefill_book=request.args.get("book_id", type=int),
        prefill_run=request.args.get("run_id", type=int),
        prefill_plan=request.args.get("plan", type=int),
    )


# ---------------- 登记已翻检历史方案为对照 ----------------

@ocr_bp.post("/schemes")
def register_scheme():
    conn = db.get_db()
    book_id = request.form.get("book_id", type=int)
    run_id = request.form.get("run_id", type=int)
    plan_index = request.form.get("plan_index", type=int, default=0) or 0
    code = request.form.get("scheme_code", "").strip()
    inspected = request.form.get("inspected") == "1"

    if not inspected:
        flash("登记对照方案前，请先勾选确认该历史方案已经人工翻检。", "error")
        return redirect(url_for("ocr.ocr_index") + "#schemes")
    if book_id is None or run_id is None:
        flash("缺少书册或历史试算信息。", "error")
        return redirect(url_for("ocr.ocr_index") + "#schemes")
    if not ocr.valid_code(code):
        flash("方案序号须为 1–40 位字母、数字、中文、下划线、连字符或点号，且不含逗号。",
              "error")
        return redirect(url_for("ocr.ocr_index") + "#schemes")

    book = db.get_book(conn, book_id)
    run = db.get_run(conn, run_id)
    if book is None or run is None or run["book_id"] != book_id:
        flash("所选历史试算不存在或不属于该书册。", "error")
        return redirect(url_for("ocr.ocr_index") + "#schemes")
    if not run["feasible"]:
        flash("所选试算没有可行方案，不能作为 OCR 对照。", "error")
        return redirect(url_for("ocr.ocr_index") + "#schemes")

    try:
        result = json.loads(run["result_json"])
        ref = ocr.reference_from_plan(
            code=code, book_id=book_id, book_name=book["name"],
            run_id=run_id, plan_index=plan_index, result=result,
            inspected_at=ocr_db.now())
    except (ValueError, json.JSONDecodeError) as exc:
        flash(f"对照方案登记失败：{exc}", "error")
        return redirect(url_for("ocr.ocr_index") + "#schemes")

    try:
        conn.execute("BEGIN IMMEDIATE")
        ocr_db.upsert_reference(conn, ref)
        conn.execute("COMMIT")
    except Exception as exc:  # noqa: BLE001
        conn.execute("ROLLBACK")
        flash(f"对照方案保存失败：{exc}", "error")
        return redirect(url_for("ocr.ocr_index") + "#schemes")

    flash(f"已登记对照方案 {code}：《{book['name']}》选用试算 #{run_id} 的"
          f"第 {plan_index + 1} 个方案（{len(ref['sheets'])} 张印张），"
          f"印张与页码映射已冻结；此后重传拼版表/扫描表不影响 OCR 核算。", "ok")
    return redirect(url_for("ocr.ocr_index") + "#schemes")


@ocr_bp.post("/schemes/<int:ref_id>/delete")
def delete_scheme(ref_id: int):
    conn = db.get_db()
    row = ocr_db.get_ref_row(conn, ref_id)
    if row is None:
        abort(404)
    try:
        conn.execute("BEGIN IMMEDIATE")
        ocr_db.delete_reference(conn, ref_id)
        conn.execute("COMMIT")
    except Exception as exc:  # noqa: BLE001
        conn.execute("ROLLBACK")
        flash(f"删除对照方案失败：{exc}", "error")
        return redirect(url_for("ocr.ocr_index") + "#schemes")
    flash(f"已删除对照方案 {row['code']}；已上传批次的冻结核算不受影响。", "ok")
    return redirect(url_for("ocr.ocr_index") + "#schemes")


# ---------------- 样例 ----------------

@ocr_bp.get("/sample.csv")
def sample_csv():
    return Response(
        ocr_sample.sample_csv_text(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=ocr_sample.csv"},
    )


@ocr_bp.post("/sample")
def load_sample():
    conn = db.get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        info = ocr_sample.load_or_create_sample(conn)
        conn.execute("COMMIT")
    except Exception as exc:  # noqa: BLE001
        conn.execute("ROLLBACK")
        flash(f"OCR 样例载入失败：{exc}", "error")
        return redirect(url_for("ocr.ocr_index"))
    if info["created"]:
        flash("已载入多册 OCR 试跑样例（2 册、11 张印张、22 行 OCR），"
              "并自动完成一次错收上限 0 的阈值寻优。", "ok")
    else:
        flash("OCR 样例批次已存在，已为你打开最近的样例结果。", "ok")
    target = url_for("ocr.batch_detail", batch_id=info["batch_id"])
    if info.get("trial_id"):
        target += f"?trial={info['trial_id']}"
    return redirect(target)


# ---------------- 上传整批 OCR CSV ----------------

@ocr_bp.post("/upload")
def upload_batch():
    conn = db.get_db()

    texts: list[tuple[str, str]] = []
    # 主字段名 ocr_csv（支持多文件）；同时兼容任意其他文件字段名，
    # 方便不同调用方按自己的字段名上传。
    files = [f for f in request.files.getlist("ocr_csv") if f and f.filename]
    seen_fs = {id(f) for f in files}
    for key in request.files.keys():
        for f in request.files.getlist(key):
            if f and f.filename and id(f) not in seen_fs:
                files.append(f)
                seen_fs.add(id(f))
    for f in files:
        raw = f.read()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            flash(f"CSV 文件 {f.filename} 须为 UTF-8 编码。", "error")
            return redirect(url_for("ocr.ocr_index"))
        texts.append((f.filename, text))
    paste = (request.form.get("paste_ocr")
             or request.form.get("csv_text")
             or request.form.get("ocr_text") or "")
    if paste.strip():
        texts.append(("粘贴内容", paste))
    if not texts:
        flash("请选择一个或多个 OCR CSV 文件，或在文本框粘贴 CSV 内容。", "error")
        return redirect(url_for("ocr.ocr_index"))

    all_rows: list[ocr.OcrRow] = []
    parse_errors: list[str] = []
    for name, text in texts:
        try:
            all_rows.extend(ocr.parse_ocr_csv(text, source=name))
        except ocr.OcrCsvError as exc:
            parse_errors.append(f"[{name}] {exc}")
    if parse_errors:
        for msg in parse_errors:
            flash(msg, "error")
        try:
            ocr_db.save_rejected(
                conn, source_kind="file" if files else "paste",
                source_name="；".join(n for n, _ in texts)[:500],
                errors=parse_errors)
        except Exception:  # noqa: BLE001
            pass
        return redirect(url_for("ocr.ocr_index"))

    source_name = "；".join(n for n, _ in texts)
    source_kind = "file" if files else "paste"
    try:
        conn.execute("BEGIN IMMEDIATE")
        refs = ocr_db.refs_by_code(conn)
        try:
            observations = ocr.validate_ocr_batch(all_rows, refs)
        except ocr.OcrBatchError as exc:
            conn.execute("ROLLBACK")
            ocr_db.save_rejected(
                conn, source_kind=source_kind, source_name=source_name,
                errors=exc.errors)
            flash("整批校验未通过，已退回整批且未写入任何 OCR 数据；"
                  "上一批仍可继续试算。问题清单：\n" + "\n".join(exc.errors),
                  "error")
            return redirect(url_for("ocr.ocr_index"))
        batch_id = ocr_db.save_batch(
            conn, source_kind=source_kind, source_name=source_name,
            file_count=len(files), rows=all_rows, sheets=observations, refs=refs)
        conn.execute("COMMIT")
    except Exception as exc:  # noqa: BLE001
        conn.execute("ROLLBACK")
        flash(f"批次导入失败，已回滚：{exc}", "error")
        return redirect(url_for("ocr.ocr_index"))

    codes = sorted({r.scheme_code for r in all_rows})
    flash(f"整批校验通过并已保存：{len(all_rows)} 行 OCR、"
          f"{len(codes)} 个方案（册）、{len(observations)} 张印张。"
          f"请设置错收张数上限进行阈值寻优。", "ok")
    return redirect(url_for("ocr.batch_detail", batch_id=batch_id))


# ---------------- 批次详情与阈值试算 ----------------

@ocr_bp.get("/batches/<int:batch_id>")
def batch_detail(batch_id: int):
    conn = db.get_db()
    batch = ocr_db.get_batch(conn, batch_id)
    if batch is None:
        abort(404)

    trials = ocr_db.list_trials(conn, batch_id)
    trial_row = None
    selected_id = request.args.get("trial", type=int)
    if selected_id is not None:
        candidate = ocr_db.get_trial(conn, selected_id)
        if candidate is not None and candidate["batch_id"] == batch_id:
            trial_row = candidate
    if trial_row is None and trials:
        trial_row = trials[0]
    trial_result = json.loads(trial_row["result_json"]) if trial_row else None

    handoffs = conn.execute(
        "SELECT * FROM ocr_handoffs WHERE batch_id=? ORDER BY id DESC",
        (batch_id,)).fetchall()

    return render_template(
        "ocr/batch.html",
        batch=batch,
        batch_rows=ocr_db.get_batch_rows(conn, batch_id),
        sheet_rows=ocr_db.get_batch_sheet_rows(conn, batch_id),
        trials=trials,
        trial=trial_row,
        result=trial_result,
        handoffs=handoffs,
        trial_nos=json.loads(batch["trial_nos_json"]),
        ref_codes=json.loads(batch["ref_codes_json"]),
    )


@ocr_bp.post("/batches/<int:batch_id>/trial")
def run_trial(batch_id: int):
    conn = db.get_db()
    if ocr_db.get_batch(conn, batch_id) is None:
        abort(404)
    raw = (request.form.get("max_wrong")
           or request.form.get("limit")
           or request.form.get("max_error") or "0").strip()
    try:
        max_wrong = int(raw)
        if max_wrong < 0:
            raise ValueError
    except ValueError:
        flash("错收张数上限必须是不小于 0 的整数。", "error")
        return redirect(url_for("ocr.batch_detail", batch_id=batch_id))

    sheets = ocr_db.sheet_rows_to_dicts(
        ocr_db.get_batch_sheet_rows(conn, batch_id))
    try:
        result = ocr.optimize_thresholds(sheets, max_wrong)
        conn.execute("BEGIN IMMEDIATE")
        trial_id = ocr_db.save_trial(conn, batch_id, max_wrong, result)
        conn.execute("COMMIT")
    except Exception as exc:  # noqa: BLE001
        conn.execute("ROLLBACK")
        flash(f"试算失败：{exc}", "error")
        return redirect(url_for("ocr.batch_detail", batch_id=batch_id))

    if result["feasible"]:
        flash(f"试算完成：上限 {max_wrong} 张，最优阈值对 "
              f"正面 {result['chosen']['front_threshold']:.2f} / "
              f"背面 {result['chosen']['back_threshold']:.2f}，"
              f"接收 {result['accepted_count']} 张，错收 {result['wrong_count']} 张。",
              "ok")
    else:
        flash(result["message"], "error")
    return redirect(url_for("ocr.batch_detail", batch_id=batch_id, trial=trial_id))


# ---------------- 全部转人工 ----------------

@ocr_bp.post("/batches/<int:batch_id>/handoff")
def create_handoff(batch_id: int):
    conn = db.get_db()
    batch = ocr_db.get_batch(conn, batch_id)
    if batch is None:
        abort(404)
    trial_id = request.form.get("trial_id", type=int)
    if trial_id is None:
        latest = ocr_db.latest_trial(conn, batch_id)
        trial_id = latest["id"] if latest is not None else None
    try:
        conn.execute("BEGIN IMMEDIATE")
        handoff_id = ocr_db.create_handoff(conn, batch_id, trial_id)
        conn.execute("COMMIT")
    except Exception as exc:  # noqa: BLE001
        conn.execute("ROLLBACK")
        flash(f"转人工失败：{exc}", "error")
        return redirect(url_for("ocr.batch_detail", batch_id=batch_id))
    flash(f"已将本批全部 {batch['sheet_count']} 张印张转入人工复核"
          f"（转办单 #{handoff_id}），逐张 OCR 与方案对照已列入复核队列。", "ok")
    return redirect(url_for("ocr.handoff_detail", handoff_id=handoff_id))


@ocr_bp.get("/handoffs/<int:handoff_id>")
def handoff_detail(handoff_id: int):
    conn = db.get_db()
    handoff = ocr_db.get_handoff(conn, handoff_id)
    if handoff is None:
        abort(404)
    items = ocr_db.get_manual_items(conn, handoff_id)
    detail_map = {it["id"]: json.loads(it["detail_json"]) for it in items}
    return render_template(
        "ocr/handoff.html", handoff=handoff, items=items, detail_map=detail_map)


@ocr_bp.post("/handoffs/<int:handoff_id>/resolve")
def resolve_handoff(handoff_id: int):
    conn = db.get_db()
    if ocr_db.get_handoff(conn, handoff_id) is None:
        abort(404)
    try:
        conn.execute("BEGIN IMMEDIATE")
        ocr_db.resolve_handoff(conn, handoff_id)
        conn.execute("COMMIT")
    except Exception as exc:  # noqa: BLE001
        conn.execute("ROLLBACK")
        flash(f"处理状态更新失败：{exc}", "error")
    else:
        flash(f"转办单 #{handoff_id} 已标记为处理完成。", "ok")
    return redirect(url_for("ocr.handoff_detail", handoff_id=handoff_id))
