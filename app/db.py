"""SQLite 数据访问层。

并发策略：
- 每个写事务以 BEGIN IMMEDIATE 立即获取 RESERVED 锁，两个页面并发提交时
  第二个写者等待（busy_timeout），随后在同一事务内重新基于最新数据做冲突校验，
  因此不可能同时写入互相矛盾的判断；被拒绝的操作不会留下任何痕迹。
- 下载映射在读事务（deferred）中一次性读取记录与全部判断并计算分组，
  保证映射对应某一完整判断状态，而不是读到半截数据。
- record 表只提供 INSERT，不提供 UPDATE/DELETE，原记录永不改写；
  唯一例外是整库恢复（restore_snapshot），它在单个事务内整体替换。

整库恢复与过期页面：
- meta.state_version 是持久化的整库状态版本，仅在整库恢复成功后 +1
  （普通导入/判定/撤销不递增）。页面渲染时把该版本作为隐藏令牌随写表单下发；
  任何写事务在锁内核对令牌，不一致即抛 StaleStateError 并回滚。
  因此恢复前打开的旧页面在恢复后必然被拒绝，与记录 ID 是否被重用无关，
  服务重启也不影响（令牌在数据库中持久化）。
- restore_snapshot 在单个 BEGIN IMMEDIATE 事务内完成令牌核对、清空、
  按原 ID 重写、自增序列重置与版本号推进；任何一步失败都回滚到完整旧目录，
  中断/断电后 SQLite 原子提交保证库里只有完整旧状态或完整恢复结果。

WAL 快照隔离下的版本守卫：
- 写事务内的普通 SELECT 只能看到事务开始时的快照，读不到本事务开始后并发
  恢复已提交的版本推进；
- 因此每个写事务在 COMMIT 之前、仍持有写锁时，另开一个只读短连接读取最新
  已提交版本（_verify_fresh_before_commit）。写锁保证此刻到 COMMIT 之间
  不可能有其他写事务提交，故“先复核、后提交”足以串行化所有写入，
  无需任何提交后补偿，也不会误删恢复后按相同 ID 重写的数据。
"""

import sqlite3

from .logic import Judgment, Record, compute_groups, evaluate_proposal, group_of_record

SCHEMA = """
CREATE TABLE IF NOT EXISTS record (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source      TEXT NOT NULL,
    original_no TEXT NOT NULL,
    name        TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(source, original_no)
);

CREATE TABLE IF NOT EXISTS judgment (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    record_a   INTEGER NOT NULL REFERENCES record(id),
    record_b   INTEGER NOT NULL REFERENCES record(id),
    verdict    TEXT NOT NULL CHECK(verdict IN ('same', 'different')),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(record_a, record_b),
    CHECK(record_a < record_b)
);

CREATE INDEX IF NOT EXISTS idx_judgment_a ON judgment(record_a);
CREATE INDEX IF NOT EXISTS idx_judgment_b ON judgment(record_b);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

INITIAL_STATE_VERSION = 1


class StaleStateError(Exception):
    """写表单携带的状态版本与当前库不一致：页面已过期，必须重载后再操作。"""


def connect(db_path):
    conn = sqlite3.connect(db_path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    init_db(conn)
    return conn


def init_db(conn):
    conn.executescript(SCHEMA)
    # 旧库（无 meta 表数据）兼容：首次访问时补初始版本
    conn.execute(
        "INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)",
        ("state_version", str(INITIAL_STATE_VERSION)),
    )
    conn.commit()


def get_state_version(conn):
    row = conn.execute(
        "SELECT value FROM meta WHERE key = 'state_version'"
    ).fetchone()
    if row is None:  # 极端旧库兜底
        return INITIAL_STATE_VERSION
    return int(row["value"])


# ---------- 读取 ----------

def _load_records(conn):
    rows = conn.execute(
        "SELECT id, source, original_no, name FROM record ORDER BY id"
    ).fetchall()
    return [Record(r["id"], r["source"], r["original_no"], r["name"]) for r in rows]


def _load_judgments(conn):
    rows = conn.execute(
        "SELECT id, record_a, record_b, verdict FROM judgment ORDER BY id"
    ).fetchall()
    return [Judgment(r["id"], r["record_a"], r["record_b"], r["verdict"]) for r in rows]


def get_snapshot(conn):
    """在单个读事务中取一致快照（记录 + 判断 + 派生分组 + 状态版本）。"""
    conn.execute("BEGIN")
    try:
        records = _load_records(conn)
        judgments = _load_judgments(conn)
        record_ids = [r.id for r in records]
        groups = compute_groups(judgments, record_ids)
        mapping = group_of_record(groups)
        return {
            "records": records,
            "judgments": judgments,
            "groups": groups,
            "group_map": mapping,
            "state_version": get_state_version(conn),
        }
    finally:
        conn.execute("COMMIT")


# ---------- 写入 ----------

def _check_version(conn, expected_version):
    """在已持有的写事务内核对页面令牌；不一致即抛 StaleStateError，
    由各写函数统一的 except 分支回滚，保证回滚只发生一次。"""
    if expected_version is not None and get_state_version(conn) != expected_version:
        raise StaleStateError(
            "此页面基于恢复前的旧状态，所有写入已被拒绝，请重新载入页面后再操作"
        )


def _fresh_state_version(conn):
    """用全新连接读取最新已提交版本。

    WAL 下长事务内的 SELECT 只看得到事务开始时的快照，读不到本事务开始后
    并发恢复已提交的版本推进；而全新连接的首次读取取最新 WAL 快照。
    只读连接不与本连接持有的写锁冲突，可在持锁期间安全调用。
    """
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    guard = sqlite3.connect(path, timeout=30, isolation_level=None)
    try:
        guard.row_factory = sqlite3.Row
        guard.execute("PRAGMA busy_timeout = 30000")
        return get_state_version(guard)
    finally:
        guard.close()


def _verify_fresh_before_commit(conn, expected_version):
    """提交前（仍持有写锁）用全新连接复核整库版本。

    并发正确性的关键：本连接持有写锁直到 COMMIT，期间任何其他写事务
    （含整库恢复）都无法提交；所以此刻读到的最新版本与紧接着的 COMMIT 之间
    不存在可穿插的写入。版本一旦被恢复推进，本事务整体回滚、不留任何痕迹，
    无需“提交后补偿撤销”，也不会误删恢复后按相同 ID 重写的数据。
    expected_version 为 None 时（直接调用数据层的旧调用方）不校验。
    """
    if expected_version is None:
        return
    if _fresh_state_version(conn) != expected_version:
        raise StaleStateError(
            "此页面基于恢复前的旧状态，所有写入已被拒绝，请重新载入页面后再操作"
        )


def insert_records(conn, rows, expected_version=None):
    """批量插入记录；遇 (source, original_no) 重复则跳过。

    rows: [(source, original_no, name), ...]，调用方已完成字段校验/去重。
    expected_version: 页面下发的状态版本令牌，与当前库不一致时整项拒绝。
    返回 (inserted_count, skipped_count)。
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        _check_version(conn, expected_version)
        inserted = skipped = 0
        for source, original_no, name in rows:
            cur = conn.execute(
                "INSERT OR IGNORE INTO record(source, original_no, name) VALUES (?, ?, ?)",
                (source, original_no, name),
            )
            if cur.rowcount:
                inserted += 1
            else:
                skipped += 1
        _verify_fresh_before_commit(conn, expected_version)
        conn.execute("COMMIT")
        return inserted, skipped
    except Exception:
        conn.execute("ROLLBACK")
        raise


def add_judgment(conn, a, b, verdict, expected_version=None):
    """在写事务内重新加载最新状态并校验后写入判断。

    返回 evaluate_proposal 的结果 dict，并附带 judgment_id（仅 ok 时）。
    冲突/冗余/令牌过期时回滚，数据库保持原状。
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        # 令牌核对在锁内、任何业务回滚之前完成
        _check_version(conn, expected_version)
        records = _load_records(conn)
        judgments = _load_judgments(conn)
        result = evaluate_proposal(judgments, [r.id for r in records], a, b, verdict)
        if result["status"] != "ok":
            conn.execute("ROLLBACK")
            return result
        lo, hi = sorted((a, b))
        cur = conn.execute(
            "INSERT INTO judgment(record_a, record_b, verdict) VALUES (?, ?, ?)",
            (lo, hi, verdict),
        )
        result["judgment_id"] = cur.lastrowid
        _verify_fresh_before_commit(conn, expected_version)
        conn.execute("COMMIT")
        return result
    except Exception:
        conn.execute("ROLLBACK")
        raise


def delete_judgment(conn, judgment_id, expected_version=None):
    """撤销单条判断；分组由剩余同物判断重新派生，仍有其他连接的记录不会被拆开。

    返回 True 表示撤销成功，False 表示该判断不存在（同样保持原状）。
    页面令牌过期时抛 StaleStateError，不动任何数据。
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        # 令牌核对优先于“判断是否存在”：过期页面的撤销即使目标不存在也必须拒绝，
        # 不能因为没有可删的行就放行
        _check_version(conn, expected_version)
        cur = conn.execute("DELETE FROM judgment WHERE id = ?", (judgment_id,))
        found = cur.rowcount > 0
        _verify_fresh_before_commit(conn, expected_version)
        conn.execute("COMMIT")
        return found
    except Exception:
        conn.execute("ROLLBACK")
        raise


def restore_snapshot(conn, records, judgments, expected_version):
    """整库恢复：单事务整体替换，保留原记录/判断 ID，并重置自增序列。

    records:   [(id, source, original_no, name), ...]
    judgments: [(id, record_a, record_b, verdict), ...]（a < b，调用方已校验）
    expected_version: 确认页下发的状态版本令牌。

    成功返回新版本号；令牌过期抛 StaleStateError；任何错误都回滚，
    旧目录完整保留。普通操作（导入/判定/撤销）与恢复共用同一把写锁，
    因此并发时整项先后生效，不会互相穿插。

    并发正确性三道防线（SQLite WAL 快照隔离下）：
    1. 开启写事务前用全新连接核对一次最新版本，快速拒绝过期确认页；
    2. 写事务内再核对（挡住事务开始前已完成的恢复）；
    3. 全部写入完成、COMMIT 之前仍持有写锁，用全新连接最终复核——此刻其他
       写事务无法提交，读到的版本与本次提交之间不存在任何穿插写入；版本已被
       另一个恢复推进则整体回滚并按过期拒绝。
    中断/断电由 SQLite 原子提交保证：库里只有完整旧状态或完整恢复结果。
    """
    if _fresh_state_version(conn) != expected_version:
        raise StaleStateError(
            "此页面基于恢复前的旧状态，所有写入已被拒绝，请重新载入页面后再操作"
        )
    conn.execute("BEGIN IMMEDIATE")
    try:
        _check_version(conn, expected_version)
        # 先判断后记录，遵守外键约束；恢复内容的语义校验已在备份模块完成
        conn.execute("DELETE FROM judgment")
        conn.execute("DELETE FROM record")
        conn.executemany(
            "INSERT INTO record(id, source, original_no, name) VALUES (?, ?, ?, ?)",
            records,
        )
        conn.executemany(
            "INSERT INTO judgment(id, record_a, record_b, verdict) "
            "VALUES (?, ?, ?, ?)",
            judgments,
        )
        # 重置 AUTOINCREMENT 序列，保证后续新 ID 从备份最大 ID 之后分配
        seq_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'"
        ).fetchone()
        if seq_exists is not None:
            conn.execute(
                "DELETE FROM sqlite_sequence WHERE name IN ('record', 'judgment')"
            )
        new_version = get_state_version(conn) + 1
        conn.execute(
            "UPDATE meta SET value = ? WHERE key = 'state_version'",
            (str(new_version),),
        )
        # 持锁最终复核：与普通写共用同一守卫，恢复之间也整项串行
        _verify_fresh_before_commit(conn, expected_version)
        conn.execute("COMMIT")
        return new_version
    except Exception:
        conn.execute("ROLLBACK")
        raise


def get_judgment(conn, judgment_id):
    row = conn.execute(
        "SELECT id, record_a, record_b, verdict FROM judgment WHERE id = ?",
        (judgment_id,),
    ).fetchone()
    if row is None:
        return None
    return Judgment(row["id"], row["record_a"], row["record_b"], row["verdict"])
