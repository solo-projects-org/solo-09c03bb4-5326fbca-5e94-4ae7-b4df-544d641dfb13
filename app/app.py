"""Flask 路由：书册管理、CSV 导入、同张确认、试算与结果查阅。"""
from __future__ import annotations

import json

from flask import (Flask, abort, flash, redirect, render_template, request,
                   url_for)

from . import csvio, db
from .ocr_routes import ocr_bp
from .solver import ScanRow, check_confirmations_feasible, solve


def create_app() -> Flask:
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "foldout-dev-key-change-in-production"
    app.teardown_appcontext(db.close_db)
    app.register_blueprint(ocr_bp)

    with app.app_context():
        db.init_db()

    # ---------------- 首页：书册列表 ----------------

    @app.get("/")
    def index():
        conn = db.get_db()
        books = db.list_books(conn)
        return render_template("index.html", books=books)

    @app.post("/books")
    def create_book():
        conn = db.get_db()
        name = request.form.get("name", "").strip()
        note = request.form.get("note", "").strip()
        if not name:
            flash("书册名称不能为空。", "error")
            return redirect(url_for("index"))
        try:
            conn.execute("BEGIN IMMEDIATE")
            new_id = db.create_book(conn, name, note)
            conn.execute("COMMIT")
        except Exception as exc:  # noqa: BLE001
            conn.execute("ROLLBACK")
            flash(f"创建失败：{exc}", "error")
            return redirect(url_for("index"))
        flash(f"已创建书册《{name}》，请导入拼版表与扫描表。", "ok")
        return redirect(url_for("book_detail", book_id=new_id))

    @app.post("/sample")
    def create_sample():
        conn = db.get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            from .seed import load_sample
            book_id = load_sample(conn)
            conn.execute("COMMIT")
        except Exception as exc:  # noqa: BLE001
            conn.execute("ROLLBACK")
            flash(f"样例创建失败：{exc}", "error")
            return redirect(url_for("index"))
        flash("已载入试跑样例（8 印张，正面第 3–5 面倒序）。", "ok")
        return redirect(url_for("book_detail", book_id=book_id))

    # ---------------- 书册详情 ----------------

    @app.get("/books/<int:book_id>")
    def book_detail(book_id: int):
        conn = db.get_db()
        book = db.get_book(conn, book_id)
        if book is None:
            abort(404)
        sheets = db.get_scans(conn, book_id, "front")
        back = db.get_scans(conn, book_id, "back")
        return render_template(
            "book.html",
            book=book,
            sheets=db.get_sheets(conn, book_id),
            front=sheets,
            back=back,
            pairs=db.get_pairs(conn, book_id),
            runs=db.list_runs(conn, book_id),
        )

    # ---------------- CSV 导入 ----------------

    @app.post("/books/<int:book_id>/import/<side>")
    def import_csv(book_id: int, side: str):
        if side not in ("sheets", "front", "back"):
            abort(404)
        conn = db.get_db()
        if db.get_book(conn, book_id) is None:
            abort(404)

        text = _read_upload_text(side)
        if text is None:
            return redirect(url_for("book_detail", book_id=book_id))
        try:
            if side == "sheets":
                rows = csvio.parse_sheets_csv(text)
            else:
                rows = csvio.parse_scans_csv(text)
        except csvio.CsvError as exc:
            flash(f"CSV 解析失败：{exc}", "error")
            return redirect(url_for("book_detail", book_id=book_id))

        try:
            conn.execute("BEGIN IMMEDIATE")
            if side == "sheets":
                db.replace_sheets(conn, book_id, rows)
                flash(f"拼版表已导入：{len(rows)} 张印张。", "ok")
            else:
                # 正背面数必须与拼版表一致（若拼版表已存在）
                existing = db.get_sheets(conn, book_id)
                if existing and len(rows) != len(existing):
                    raise ValueError(
                        f"扫描面数 {len(rows)} 与拼版表印张数 {len(existing)} 不一致。")
                # 正背两份面数也要一致
                other = "back" if side == "front" else "front"
                other_rows = db.get_scans(conn, book_id, other)
                if other_rows and len(other_rows) != len(rows):
                    raise ValueError(
                        f"正、背扫描面数不一致：{len(rows)} vs {len(other_rows)}。")
                db.replace_scans(conn, book_id, side, rows)
                flash(("正面" if side == "front" else "背面")
                      + f"扫描表已导入：{len(rows)} 面；相关同张确认已重置。", "ok")
            conn.execute("COMMIT")
        except Exception as exc:  # noqa: BLE001
            conn.execute("ROLLBACK")
            flash(f"导入已回滚：{exc}", "error")
        return redirect(url_for("book_detail", book_id=book_id))

    # ---------------- 同张确认 ----------------

    @app.post("/books/<int:book_id>/pairs")
    def add_pair(book_id: int):
        conn = db.get_db()
        if db.get_book(conn, book_id) is None:
            abort(404)
        f_no = request.form.get("front_scan_no", "").strip()
        b_no = request.form.get("back_scan_no", "").strip()
        if not f_no or not b_no:
            flash("请同时选择正面与背面扫描号。", "error")
            return redirect(url_for("book_detail", book_id=book_id))
        fs = db.find_scan(conn, book_id, "front", f_no)
        bs = db.find_scan(conn, book_id, "back", b_no)
        if fs is None or bs is None:
            flash("扫描号不存在，请先导入两份扫描表。", "error")
            return redirect(url_for("book_detail", book_id=book_id))

        # 起算：在同一快照上评估“既有确认 + 新确认”是否仍有解
        payload = _assemble(conn, book_id)
        if payload is None:
            flash("数据不齐（需拼版表与正背扫描表各一份），暂不能确认。", "error")
            return redirect(url_for("book_detail", book_id=book_id))
        trial_pairs = payload["pairs"] + [
            {"front_scan_no": f_no, "back_scan_no": b_no}]
        check = check_confirmations_feasible(
            payload["sheets"], payload["front_rows"],
            payload["back_rows"], trial_pairs)
        if not check["feasible"]:
            # 确认导致无解：退回，不落库，原试算结果照用
            flash("该确认会导致无校正方案，已退回：" + check["reason"], "error")
            return redirect(url_for("book_detail", book_id=book_id))

        try:
            conn.execute("BEGIN IMMEDIATE")
            db.add_pair(conn, book_id, fs["id"], bs["id"])
            conn.execute("COMMIT")
        except Exception as exc:  # noqa: BLE001
            conn.execute("ROLLBACK")
            flash(f"确认保存失败：{exc}", "error")
            return redirect(url_for("book_detail", book_id=book_id))
        flash(f"已确认同张：{f_no} ↔ {b_no}。", "ok")
        return redirect(url_for("book_detail", book_id=book_id))

    # ---------------- 试算 ----------------

    @app.post("/books/<int:book_id>/solve")
    def run_solve(book_id: int):
        conn = db.get_db()
        if db.get_book(conn, book_id) is None:
            abort(404)
        # 一份结果只用起算时的资料：单事务内取快照、计算、落库
        try:
            conn.execute("BEGIN IMMEDIATE")
            payload = _assemble(conn, book_id)
            if payload is None:
                conn.execute("ROLLBACK")
                flash("数据不齐：需先导入拼版表与正、背扫描表。", "error")
                return redirect(url_for("book_detail", book_id=book_id))
            result = solve(payload["sheets"], payload["front_rows"],
                           payload["back_rows"], payload["pairs"])
            run_id = db.save_run(
                conn, book_id,
                snapshot=payload["snapshot"],
                pair_count=len(payload["pairs"]),
                result=result,
            )
            conn.execute("COMMIT")
        except Exception as exc:  # noqa: BLE001
            conn.execute("ROLLBACK")
            flash(f"试算失败：{exc}", "error")
            return redirect(url_for("book_detail", book_id=book_id))
        return redirect(url_for("run_detail", book_id=book_id, run_id=run_id))

    @app.get("/books/<int:book_id>/runs/<int:run_id>")
    def run_detail(book_id: int, run_id: int):
        conn = db.get_db()
        if db.get_book(conn, book_id) is None:
            abort(404)
        run = db.get_run(conn, run_id)
        if run is None or run["book_id"] != book_id:
            abort(404)
        return render_template(
            "run.html",
            book=db.get_book(conn, book_id),
            run=run,
            result=json.loads(run["result_json"]),
            snapshot=json.loads(run["snapshot_json"]),
        )

    return app


# ---------------- 辅助函数 ----------------

def _read_upload_text(side: str) -> str | None:
    file = request.files.get(f"csv_{side}")
    text = request.form.get(f"paste_{side}", "")
    if file and file.filename:
        raw = file.read()
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            flash("CSV 文件须为 UTF-8 编码。", "error")
            return None
    if text.strip():
        return text
    flash("请选择 CSV 文件或在文本框粘贴 CSV 内容。", "error")
    return None


def _assemble(conn, book_id: int) -> dict | None:
    """把当前库内数据装配成求解器输入，并同时保存可落库的快照。"""
    sheet_rows = db.get_sheets(conn, book_id)
    f_rows = db.get_scans(conn, book_id, "front")
    b_rows = db.get_scans(conn, book_id, "back")
    if not sheet_rows or not f_rows or not b_rows:
        return None
    if not (len(sheet_rows) == len(f_rows) == len(b_rows)):
        return None

    sheets = [
        {"sheet_no": r["sheet_no"], "fl": r["fl"], "fr": r["fr"],
         "bl": r["bl"], "br": r["br"]}
        for r in sheet_rows
    ]
    front = [
        ScanRow(r["scan_no"], i, r["recognized_l"], r["recognized_r"])
        for i, r in enumerate(f_rows)
    ]
    back = [
        ScanRow(r["scan_no"], i, r["recognized_l"], r["recognized_r"])
        for i, r in enumerate(b_rows)
    ]
    pair_rows = db.get_pairs(conn, book_id)
    pairs = [
        {"front_scan_no": r["front_scan_no"],
         "back_scan_no": r["back_scan_no"]}
        for r in pair_rows
    ]
    snapshot = {
        "sheets": sheets,
        "front": [
            {"scan_no": r.scan_no, "l": r.l, "r": r.r} for r in front],
        "back": [
            {"scan_no": r.scan_no, "l": r.l, "r": r.r} for r in back],
        "pairs": pairs,
    }
    return {
        "sheets": sheets,
        "front_rows": front,
        "back_rows": back,
        "pairs": pairs,
        "snapshot": snapshot,
    }
