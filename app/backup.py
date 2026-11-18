"""整库备份的 JSON 序列化与严格校验（纯函数，不依赖数据库）。

备份对应某一完整状态：全部记录 + 全部判断 + 导出时的状态版本。
分组是同物判断的派生视图，不入库也不入备份，恢复后按判断重新构建。

恢复前逐项校验，任一项不合格即抛 BackupError，由路由层整项拒绝、
当前目录保持不变：
- 结构/格式错误（非 JSON、字段缺失或多余、版本不支持、类型错误）
- 违反原有唯一性（记录 ID、来源+原编号、判断 ID、记录对）
- 引用不存在的记录
- 同物/异物矛盾（异物边落在同物传递闭包之内）
"""

import json

from .logic import DIFFERENT, SAME, DSU

BACKUP_FORMAT = "catalog-dedup-backup"
SUPPORTED_FORMAT_VERSION = 1

TOP_KEYS = {"format", "format_version", "exported_at", "state_version",
            "records", "judgments"}
RECORD_KEYS = {"id", "source", "original_no", "name"}
JUDGMENT_KEYS = {"id", "record_a", "record_b", "verdict"}


class BackupError(Exception):
    """备份内容不合法；消息面向数据员，可直接展示。"""


def _is_int(value):
    # bool 是 int 的子类，JSON 的 true/false 不得冒充整数 ID
    return isinstance(value, int) and not isinstance(value, bool)


def _is_nonempty_str(value):
    return isinstance(value, str) and bool(value.strip())


def build_backup(snapshot, exported_at):
    """由读事务快照构造备份 dict（状态版本取自同一快照）。"""
    return {
        "format": BACKUP_FORMAT,
        "format_version": SUPPORTED_FORMAT_VERSION,
        "exported_at": exported_at,
        "state_version": snapshot["state_version"],
        "records": [
            {
                "id": r.id,
                "source": r.source,
                "original_no": r.original_no,
                "name": r.name,
            }
            for r in snapshot["records"]
        ],
        "judgments": [
            {
                "id": j.id,
                "record_a": j.a,
                "record_b": j.b,
                "verdict": j.verdict,
            }
            for j in snapshot["judgments"]
        ],
    }


def dump_backup(payload):
    return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")


def parse_backup(raw):
    """解析上传字节/文本；只做 JSON 语法与根节点检查，语义校验见 validate_backup。"""
    if isinstance(raw, bytes):
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise BackupError("备份文件不是有效的 UTF-8 编码，请使用本系统导出的 JSON") from exc
    else:
        text = raw
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise BackupError(
            "备份文件不是合法的 JSON（第 %d 行第 %d 列附近语法错误），已拒绝恢复"
            % (exc.lineno, exc.colno)
        ) from exc
    if not isinstance(payload, dict):
        raise BackupError("备份根节点必须是 JSON 对象，已拒绝恢复")
    return payload


def validate_backup(payload):
    """完整语义校验。

    返回 (records, judgments)：
      records   = [(id, source, original_no, name), ...]
      judgments = [(id, record_a, record_b, verdict), ...]（a < b）
    任何不合法都抛 BackupError；本函数不修改任何外部状态。
    """
    keys = set(payload.keys())
    missing = TOP_KEYS - keys
    if missing:
        raise BackupError("备份缺少必需字段：%s" % "、".join(sorted(missing)))
    extra = keys - TOP_KEYS
    if extra:
        raise BackupError("备份含无法识别的字段：%s" % "、".join(sorted(extra)))

    if payload["format"] != BACKUP_FORMAT:
        raise BackupError("备份格式标识不匹配（format 应为 %r）" % BACKUP_FORMAT)
    if payload["format_version"] != SUPPORTED_FORMAT_VERSION:
        raise BackupError(
            "仅支持备份格式版本 %d，文件版本为 %r"
            % (SUPPORTED_FORMAT_VERSION, payload["format_version"])
        )
    if not _is_nonempty_str(payload["exported_at"]):
        raise BackupError("exported_at 必须是非空字符串")
    if not _is_int(payload["state_version"]) or payload["state_version"] < 1:
        raise BackupError("state_version 必须是不小于 1 的整数")

    raw_records = payload["records"]
    raw_judgments = payload["judgments"]
    if not isinstance(raw_records, list) or not isinstance(raw_judgments, list):
        raise BackupError("records 与 judgments 必须是数组")

    # ---------- 记录 ----------
    records = []
    record_ids = set()
    unique_keys = set()
    for idx, item in enumerate(raw_records, start=1):
        if not isinstance(item, dict):
            raise BackupError("第 %d 条记录不是 JSON 对象" % idx)
        if set(item.keys()) != RECORD_KEYS:
            raise BackupError(
                "第 %d 条记录字段必须且只能是 id/source/original_no/name" % idx
            )
        rid = item["id"]
        if not _is_int(rid) or rid < 1:
            raise BackupError("第 %d 条记录的 id 必须是不小于 1 的整数" % idx)
        if rid in record_ids:
            raise BackupError("记录 id=%d 在备份内重复，违反记录 ID 唯一性" % rid)
        for field in ("source", "original_no", "name"):
            if not _is_nonempty_str(item[field]):
                raise BackupError(
                    "第 %d 条记录的 %s 必须是非空字符串" % (idx, field)
                )
        unique_key = (item["source"], item["original_no"])
        if unique_key in unique_keys:
            raise BackupError(
                "记录 id=%d 违反原有唯一性：来源 %r + 原编号 %r 在备份内重复"
                % (rid, unique_key[0], unique_key[1])
            )
        unique_keys.add(unique_key)
        record_ids.add(rid)
        records.append((rid, item["source"], item["original_no"], item["name"]))

    # ---------- 判断 ----------
    judgments = []
    judgment_ids = set()
    pairs = set()
    for idx, item in enumerate(raw_judgments, start=1):
        if not isinstance(item, dict):
            raise BackupError("第 %d 条判断不是 JSON 对象" % idx)
        if set(item.keys()) != JUDGMENT_KEYS:
            raise BackupError(
                "第 %d 条判断字段必须且只能是 id/record_a/record_b/verdict" % idx
            )
        jid = item["id"]
        if not _is_int(jid) or jid < 1:
            raise BackupError("第 %d 条判断的 id 必须是不小于 1 的整数" % idx)
        if jid in judgment_ids:
            raise BackupError("判断 id=%d 在备份内重复，违反判断 ID 唯一性" % jid)
        judgment_ids.add(jid)

        a, b = item["record_a"], item["record_b"]
        if not (_is_int(a) and _is_int(b)):
            raise BackupError("判断 id=%d 的 record_a/record_b 必须是整数" % jid)
        if a not in record_ids or b not in record_ids:
            raise BackupError(
                "判断 id=%d 引用了备份中不存在的记录（record_a=%r, record_b=%r）"
                % (jid, a, b)
            )
        if a == b:
            raise BackupError("判断 id=%d 不能对同一条记录建立判断" % jid)
        lo, hi = sorted((a, b))
        if (lo, hi) in pairs:
            raise BackupError(
                "判断 id=%d 违反原有唯一性：记录 %d 与 %d 之间已存在判断"
                % (jid, lo, hi)
            )
        pairs.add((lo, hi))
        verdict = item["verdict"]
        if verdict not in (SAME, DIFFERENT):
            raise BackupError(
                "判断 id=%d 的 verdict 必须是 same 或 different" % jid
            )
        judgments.append((jid, lo, hi, verdict))

    # ---------- 同物/异物矛盾：异物边不得落在同物传递闭包之内 ----------
    dsu = DSU(list(record_ids))
    for _jid, lo, hi, verdict in judgments:
        if verdict == SAME:
            dsu.union(lo, hi)
    for jid, lo, hi, verdict in judgments:
        if verdict == DIFFERENT and dsu.find(lo) == dsu.find(hi):
            raise BackupError(
                "判断 id=%d 构成同物异物矛盾：记录 %d 与 %d 已由同物判断连通，"
                "不能再判定为异物" % (jid, lo, hi)
            )

    return records, judgments
