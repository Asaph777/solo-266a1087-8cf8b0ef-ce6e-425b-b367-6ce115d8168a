"""Flask 应用工厂与路由。"""

import csv
import io
import os
from datetime import datetime

from flask import (
    Flask,
    Response,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)

from . import backup as backupmod
from . import db as dbmod
from .csvutil import CsvImportError, parse_catalog
from .logic import DIFFERENT, SAME, group_sizes

VERDICT_LABEL = {SAME: "同物", DIFFERENT: "异物"}
MAX_BACKUP_BYTES = 10 * 1024 * 1024
STALE_MESSAGE = (
    "此页面基于恢复前的旧状态，写入已被拒绝，请重新载入页面后再操作"
    "（记录 ID 可能已被恢复重排，旧页面的选择不再可信）"
)


def create_app(db_path=None):
    app = Flask(__name__)
    app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-in-production")
    app.config["DB_PATH"] = db_path or os.environ.get(
        "DB_PATH", os.path.join(os.getcwd(), "data", "catalog.db")
    )
    os.makedirs(os.path.dirname(app.config["DB_PATH"]), exist_ok=True)

    def get_db():
        return dbmod.connect(app.config["DB_PATH"])

    def _form_version():
        """读取写表单携带的状态版本令牌。

        返回 int 表示页面令牌；返回 None 表示表单缺失/伪造令牌——按过期处理，
        数据层约定 None 为“不校验”，因此路由在 None 时直接拒绝，不下发到数据层。
        """
        raw = request.form.get("state_version", "")
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None

    def _reject_if_missing_token():
        raw = request.form.get("state_version", "")
        try:
            int(raw)
        except (TypeError, ValueError):
            return _stale_response()
        return None

    def _stale_response():
        flash(("error", STALE_MESSAGE), "error")
        return redirect(url_for("index"))

    def record_index(snapshot):
        return {r.id: r for r in snapshot["records"]}

    def enrich_chain(chain, records_by_id):
        """把逻辑层返回的 record id 翻译成页面可展示的完整信息。"""
        out = []
        for step in chain:
            fr = records_by_id[step["from_record"]]
            tr = records_by_id[step["to_record"]]
            out.append({
                "judgment_id": step["judgment_id"],
                "from_record": fr,
                "to_record": tr,
                "verdict": step["verdict"],
                "verdict_label": VERDICT_LABEL[step["verdict"]],
            })
        return out

    def enriched_judgments(snapshot):
        by_id = record_index(snapshot)
        items = []
        for j in snapshot["judgments"]:
            items.append({
                "id": j.id,
                "a": by_id[j.a],
                "b": by_id[j.b],
                "verdict": j.verdict,
                "verdict_label": VERDICT_LABEL[j.verdict],
            })
        items.sort(key=lambda x: x["id"])
        return items

    # ---------- 页面 ----------

    @app.route("/")
    def index():
        conn = get_db()
        try:
            snapshot = dbmod.get_snapshot(conn)
        finally:
            conn.close()
        return render_template(
            "index.html",
            records=snapshot["records"],
            judgments=enriched_judgments(snapshot),
            groups=snapshot["groups"],
            group_map=snapshot["group_map"],
            group_sizes=group_sizes(snapshot["groups"]),
            multi_group_count=sum(1 for g in snapshot["groups"] if len(g["members"]) > 1),
            state_version=snapshot["state_version"],
            verdict_label=VERDICT_LABEL,
        )

    @app.route("/upload", methods=["POST"])
    def upload():
        file = request.files.get("csv_file")
        if file is None or not file.filename:
            flash(("error", "请先选择要上传的 CSV 文件"), "error")
            return redirect(url_for("index"))
        raw = file.read()
        if len(raw) > 10 * 1024 * 1024:
            flash(("error", "文件超过 10MB 限制"), "error")
            return redirect(url_for("index"))
        try:
            rows = parse_catalog(raw)
        except CsvImportError as exc:
            flash(("error", "导入失败：%s" % exc), "error")
            return redirect(url_for("index"))
        expected_version = _form_version()
        rejected = _reject_if_missing_token()
        if rejected is not None:
            return rejected
        conn = get_db()
        try:
            inserted, skipped = dbmod.insert_records(
                conn, rows, expected_version=expected_version
            )
        except dbmod.StaleStateError:
            return _stale_response()
        finally:
            conn.close()
        msg = "导入完成：新增 %d 条，跳过 %d 条（来源+原编号已存在的记录不重复写入，原记录不改写）" % (
            inserted, skipped)
        flash(("ok", msg), "ok")
        return redirect(url_for("index"))

    @app.route("/judge", methods=["POST"])
    def judge():
        try:
            a = int(request.form["record_a"])
            b = int(request.form["record_b"])
            verdict = request.form["verdict"]
        except (KeyError, TypeError, ValueError):
            flash(("error", "提交参数不完整或不合法"), "error")
            return redirect(url_for("index"))
        if verdict not in (SAME, DIFFERENT):
            flash(("error", "判断类型必须是 same 或 different"), "error")
            return redirect(url_for("index"))

        expected_version = _form_version()
        rejected = _reject_if_missing_token()
        if rejected is not None:
            return rejected
        conn = get_db()
        try:
            snapshot = dbmod.get_snapshot(conn)
            valid_ids = {r.id for r in snapshot["records"]}
            if a not in valid_ids or b not in valid_ids:
                flash(("error", "所选记录不存在，请刷新页面后重试"), "error")
                return redirect(url_for("index"))
            try:
                result = dbmod.add_judgment(
                    conn, a, b, verdict, expected_version=expected_version
                )
            except dbmod.StaleStateError:
                return _stale_response()
            by_id = record_index(snapshot)
            if result["status"] == "ok":
                flash((
                    "ok",
                    "已记录判断 #%d：%s 与 %s 为【%s】" % (
                        result["judgment_id"],
                        _label(by_id[a]), _label(by_id[b]),
                        VERDICT_LABEL[verdict],
                    ),
                ), "ok")
            elif result["status"] == "redundant":
                flash(("warn", result["reason"]), "warn")
            else:
                chain = enrich_chain(result.get("chain", []), by_id)
                flash((
                    "conflict",
                    "操作被拒绝，原状未改动：%s" % result["reason"],
                    chain,
                ), "conflict")
        finally:
            conn.close()
        return redirect(url_for("index"))

    @app.route("/judgment/<int:judgment_id>/undo", methods=["POST"])
    def undo(judgment_id):
        expected_version = _form_version()
        rejected = _reject_if_missing_token()
        if rejected is not None:
            return rejected
        conn = get_db()
        try:
            # 过期页面优先拦截：即使目标判断不存在，也必须返回“请重载”而非
            # “判断不存在”，否则恢复后 ID 重用会让旧页面得到误导性反馈
            try:
                ok = dbmod.delete_judgment(
                    conn, judgment_id, expected_version=expected_version
                )
            except dbmod.StaleStateError:
                return _stale_response()
            if not ok:
                flash(("error", "判断 #%d 不存在或已被撤销" % judgment_id), "error")
            else:
                flash(("ok", "已撤销判断 #%s，分组已按剩余判断重新形成" % judgment_id), "ok")
        finally:
            conn.close()
        return redirect(url_for("index"))

    @app.route("/download/mapping.csv")
    def download_mapping():
        conn = get_db()
        try:
            # 快照在单个读事务内生成，保证对应某一完整判断状态
            snapshot = dbmod.get_snapshot(conn)
        finally:
            conn.close()

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["去重组ID", "记录ID", "来源", "原编号", "名称", "组内记录数"])
        sizes = {g["group_id"]: len(g["members"]) for g in snapshot["groups"]}
        by_id = record_index(snapshot)
        for g in snapshot["groups"]:
            for rid in g["members"]:
                r = by_id[rid]
                writer.writerow([
                    g["group_id"], r.id, r.source, r.original_no, r.name,
                    sizes[g["group_id"]],
                ])
        data = buf.getvalue().encode("utf-8-sig")
        return Response(
            data,
            mimetype="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": "attachment; filename=dereplication_mapping.csv"
            },
        )

    # ---------- 备份与恢复 ----------

    def _backup_attachment_headers(exported_at):
        stamp = exported_at.strftime("%Y%m%d-%H%M%S")
        return {
            "Content-Disposition":
                "attachment; filename=catalog-backup-%s.json" % stamp
        }

    @app.route("/backup")
    def backup_page():
        conn = get_db()
        try:
            snapshot = dbmod.get_snapshot(conn)
        finally:
            conn.close()
        return render_template(
            "backup.html",
            record_count=len(snapshot["records"]),
            judgment_count=len(snapshot["judgments"]),
            group_count=len(snapshot["groups"]),
            state_version=snapshot["state_version"],
        )

    @app.route("/backup/download")
    def backup_download():
        conn = get_db()
        try:
            # 备份在单个读事务快照中生成，保证对应某一完整状态，不与写入混读
            snapshot = dbmod.get_snapshot(conn)
        finally:
            conn.close()
        exported_at = datetime.now().replace(microsecond=0)
        payload = backupmod.build_backup(snapshot, exported_at.isoformat(sep=" "))
        return Response(
            backupmod.dump_backup(payload),
            mimetype="application/json; charset=utf-8",
            headers=_backup_attachment_headers(exported_at),
        )

    @app.route("/restore/preview", methods=["POST"])
    def restore_preview():
        """第一步：上传备份并做完整校验，通过后展示确认页（不写库）。"""
        file = request.files.get("backup_file")
        if file is None or not file.filename:
            flash(("error", "请先选择要恢复的备份 JSON 文件"), "error")
            return redirect(url_for("backup_page"))
        raw = file.read()
        if len(raw) > MAX_BACKUP_BYTES:
            flash(("error", "备份文件超过 10MB 限制"), "error")
            return redirect(url_for("backup_page"))
        try:
            payload = backupmod.parse_backup(raw)
            records, judgments = backupmod.validate_backup(payload)
        except backupmod.BackupError as exc:
            flash(("error", "备份校验未通过，已拒绝恢复，当前目录未改动：%s" % exc), "error")
            return redirect(url_for("backup_page"))

        conn = get_db()
        try:
            current = dbmod.get_snapshot(conn)
            current_version = current["state_version"]
        finally:
            conn.close()
        # 原文回传确认页：恢复以再次校验后的内容为准，服务端不暂存文件
        return render_template(
            "restore_confirm.html",
            raw_json=raw.decode("utf-8-sig"),
            record_count=len(records),
            judgment_count=len(judgments),
            backup_state_version=payload["state_version"],
            exported_at=payload["exported_at"],
            current_record_count=len(current["records"]),
            current_judgment_count=len(current["judgments"]),
            state_version=current_version,
        )

    @app.route("/restore/confirm", methods=["POST"])
    def restore_confirm():
        """第二步：确认整库恢复。再次校验 + 单事务整体替换。"""
        raw_text = request.form.get("backup_json", "")
        expected_version = _form_version()
        rejected = _reject_if_missing_token()
        if rejected is not None:
            return rejected
        try:
            payload = backupmod.parse_backup(raw_text)
            records, judgments = backupmod.validate_backup(payload)
        except backupmod.BackupError as exc:
            flash(("error", "备份校验未通过，已拒绝恢复，当前目录未改动：%s" % exc), "error")
            return redirect(url_for("backup_page"))

        conn = get_db()
        try:
            try:
                new_version = dbmod.restore_snapshot(
                    conn, records, judgments, expected_version=expected_version
                )
            except dbmod.StaleStateError:
                return _stale_response()
        finally:
            conn.close()
        flash((
            "ok",
            "整库恢复完成：已恢复 %d 条记录、%d 条判断，记录与判断 ID 均按备份保留，"
            "去重组已重新构建（状态版本 %d → %d）。此前打开的旧页面写入将被拒绝，请重新载入。"
            % (len(records), len(judgments), expected_version, new_version),
        ), "ok")
        return redirect(url_for("index"))

    return app


def _label(record):
    return "%s/%s（%s）" % (record.source, record.original_no, record.name)
