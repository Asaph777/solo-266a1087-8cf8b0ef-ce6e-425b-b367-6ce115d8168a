"""整库备份恢复：JSON 校验、整库替换、过期页面拒绝、并发与原子性。"""

import io
import json
import os
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import backup as backupmod
from app import create_app
from app import db as dbmod
from app.logic import DIFFERENT, SAME


@pytest.fixture()
def app():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    application = create_app(db_path=path)
    application.config.update(TESTING=True)
    yield application
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(path + suffix)
        except OSError:
            pass


@pytest.fixture()
def client(app):
    return app.test_client()


def _conn(app):
    return dbmod.connect(app.config["DB_PATH"])


def _seed(app, n):
    conn = _conn(app)
    rows = [("S%02d" % i, "NO-%03d" % i, "文物%d" % i) for i in range(1, n + 1)]
    inserted, skipped = dbmod.insert_records(conn, rows)
    conn.close()
    assert inserted == n and skipped == 0
    return rows


def _judge(client, a, b, verdict, version=None):
    data = {"record_a": a, "record_b": b, "verdict": verdict}
    if version is not None:
        data["state_version"] = version
    return client.post("/judge", data=data)


def _snapshot(app):
    conn = _conn(app)
    snap = dbmod.get_snapshot(conn)
    conn.close()
    return snap


def _download_backup(client):
    resp = client.get("/backup/download")
    assert resp.status_code == 200
    assert resp.mimetype == "application/json"
    assert "attachment" in resp.headers["Content-Disposition"]
    return json.loads(resp.data.decode("utf-8"))


def _restore_file(client, payload_dict, version=None, filename="b.json",
                  follow_redirects=True):
    raw = json.dumps(payload_dict, ensure_ascii=False).encode("utf-8")
    data = {"backup_file": (io.BytesIO(raw), filename)}
    if version is not None:
        data["state_version"] = version
    return client.post(
        "/restore/preview", data=data,
        content_type="multipart/form-data",
        follow_redirects=follow_redirects,
    )


def _confirm(client, raw_json, version):
    return client.post(
        "/restore/confirm",
        data={"backup_json": raw_json, "state_version": version},
    )


def _do_full_restore(client, payload, version):
    """上传 -> 确认，返回 confirm 响应。"""
    preview = _restore_file(client, payload, version=version)
    assert preview.status_code == 200
    return _confirm(client, json.dumps(payload, ensure_ascii=False), version)


# ---------- 备份下载 ----------

def test_backup_download_contains_full_state(app, client):
    _seed(app, 4)
    _judge(client, 1, 2, SAME, version=1)
    _judge(client, 1, 3, DIFFERENT, version=1)
    payload = _download_backup(client)
    assert payload["format"] == backupmod.BACKUP_FORMAT
    assert payload["format_version"] == backupmod.SUPPORTED_FORMAT_VERSION
    assert payload["state_version"] == 1  # 普通写入不推进版本
    assert [r["id"] for r in payload["records"]] == [1, 2, 3, 4]
    assert {(r["source"], r["original_no"]) for r in payload["records"]} == {
        ("S01", "NO-001"), ("S02", "NO-002"), ("S03", "NO-003"), ("S04", "NO-004")
    }
    jmap = {(j["record_a"], j["record_b"]): j["verdict"] for j in payload["judgments"]}
    assert jmap == {(1, 2): SAME, (1, 3): DIFFERENT}
    assert [j["id"] for j in payload["judgments"]] == [1, 2]  # 判断 ID 保留
    assert "exported_at" in payload and payload["exported_at"]


def test_backup_of_empty_database_is_valid(app, client):
    payload = _download_backup(client)
    assert payload["records"] == [] and payload["judgments"] == []
    # 空备份本身必须能通过完整校验
    records, judgments = backupmod.validate_backup(payload)
    assert records == [] and judgments == []


# ---------- 完整恢复流程 ----------

def test_restore_roundtrip_preserves_ids_and_rebuilds_groups(app, client):
    _seed(app, 5)
    _judge(client, 1, 2, SAME, version=1)
    _judge(client, 2, 3, SAME, version=1)
    _judge(client, 1, 4, DIFFERENT, version=1)
    payload = _download_backup(client)

    # 先把当前库改乱：新增记录、追加判断，制造不同状态
    _seed_like = [("SX", "X-1", "新增文物")]
    conn = _conn(app)
    dbmod.insert_records(conn, _seed_like)
    conn.close()
    _judge(client, 4, 5, SAME, version=1)
    assert len(_snapshot(app)["records"]) == 6

    resp = _do_full_restore(client, payload, version=1)
    assert resp.status_code == 302
    snap = _snapshot(app)
    assert len(snap["records"]) == 5
    assert len(snap["judgments"]) == 3
    assert [(r.id, r.source, r.original_no, r.name) for r in snap["records"]] == [
        (i, "S%02d" % i, "NO-%03d" % i, "文物%d" % i) for i in range(1, 6)
    ]
    assert [(j.id, j.a, j.b, j.verdict) for j in snap["judgments"]] == [
        (1, 1, 2, SAME), (2, 2, 3, SAME), (3, 1, 4, DIFFERENT)
    ]
    # 分组由同物判断重新构建：1/2/3 同组，4、5 独立
    gmap = snap["group_map"]
    assert gmap[1] == gmap[2] == gmap[3]
    assert gmap[4] != gmap[1] and gmap[5] != gmap[1] and gmap[4] != gmap[5]
    # 状态版本推进
    assert snap["state_version"] == 2


def test_restore_resets_sequence_so_new_ids_follow_backup_max(app, client):
    _seed(app, 6)
    big = _download_backup(client)  # 记录 1..6
    # 恢复一个只含 id=5 的备份（模拟找回更早的核对目录）
    small = dict(big)
    small["records"] = [r for r in big["records"] if r["id"] == 5]
    small["judgments"] = []
    resp = _do_full_restore(client, small, version=1)
    assert resp.status_code == 302
    snap = _snapshot(app)
    assert [r.id for r in snap["records"]] == [5]
    # 自增序列按备份内容重置：新记录从备份最大 ID（5）之后分配，不重用 1..4
    conn = _conn(app)
    dbmod.insert_records(conn, [("SN", "N-1", "新记录")], expected_version=2)
    snap2 = dbmod.get_snapshot(conn)
    conn.close()
    new_ids = [r.id for r in snap2["records"] if r.source == "SN"]
    assert new_ids == [6]


def test_restore_same_backup_again_still_bumps_version(app, client):
    _seed(app, 3)
    payload = _download_backup(client)
    assert _do_full_restore(client, payload, version=1).status_code == 302
    assert _snapshot(app)["state_version"] == 2
    # 即使恢复完全相同的备份，版本也必须推进（旧页面不能因此绕过）
    assert _do_full_restore(client, payload, version=2).status_code == 302
    assert _snapshot(app)["state_version"] == 3


# ---------- 拒绝：格式错误 ----------

@pytest.mark.parametrize("mutate,expect", [
    (lambda p: p.update({"format": "something-else"}), "格式标识"),
    (lambda p: p.update({"format_version": 99}), "格式版本"),
    (lambda p: p.pop("records"), "缺少必需字段"),
    (lambda p: p.update({"extra": 1}), "无法识别"),
    (lambda p: p.update({"state_version": 0}), "state_version"),
    (lambda p: p.update({"records": "not-a-list"}), "数组"),
    (lambda p: p.update({"records": [{"id": 1, "source": "A",
                                      "original_no": "1", "name": "x", "x": 1}]}), "字段"),
    (lambda p: p.update({"records": [{"id": "1", "source": "A",
                                      "original_no": "1", "name": "x"}]}), "整数"),
    (lambda p: p.update({"records": [{"id": True, "source": "A",
                                      "original_no": "1", "name": "x"}]}), "整数"),
    (lambda p: p.update({"records": [{"id": 0, "source": "A",
                                      "original_no": "1", "name": "x"}]}), "不小于 1"),
    (lambda p: p.update({"records": [{"id": 1, "source": "  ",
                                      "original_no": "1", "name": "x"}]}), "非空字符串"),
])
def test_preview_rejects_malformed_backup(app, client, mutate, expect):
    payload = _download_backup(client)
    mutate(payload)
    resp = client.post(
        "/restore/preview",
        data={"backup_file": (io.BytesIO(json.dumps(payload).encode()), "b.json"),
              "state_version": 1},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert expect.encode() in resp.data
    # 库未被改动：仍然是空库
    assert _snapshot(app)["records"] == []


def test_preview_rejects_non_json_syntax(app, client):
    resp = client.post(
        "/restore/preview",
        data={"backup_file": (io.BytesIO(b"{not json"), "b.json"),
              "state_version": 1},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert "合法的 JSON".encode() in resp.data


def test_preview_without_file_rejected(app, client):
    resp = client.post("/restore/preview", data={"state_version": 1},
                       follow_redirects=True)
    assert "请先选择".encode() in resp.data


def test_confirm_revalidates_tampered_payload(app, client):
    _seed(app, 3)
    payload = _download_backup(client)
    preview = _restore_file(client, payload, version=1)
    assert preview.status_code == 200
    # 篡改确认表单里的备份原文
    tampered = json.loads(json.dumps(payload))
    tampered["records"].append(
        {"id": 1, "source": "DUP", "original_no": "9", "name": "重复ID"})
    resp = _confirm(client, json.dumps(tampered), 1)
    assert resp.status_code == 302
    # 跟随后看到错误提示，且库未变
    page = client.get("/backup")
    assert _snapshot(app)["state_version"] == 1
    assert len(_snapshot(app)["records"]) == 3


# ---------- 拒绝：唯一性 / 引用 / 矛盾 ----------

def test_reject_duplicate_record_id(app, client):
    payload = _download_backup(client)
    payload["records"] = [
        {"id": 1, "source": "A", "original_no": "1", "name": "x"},
        {"id": 1, "source": "B", "original_no": "2", "name": "y"},
    ]
    resp = _restore_file(client, payload, version=1, follow_redirects=True)
    assert "记录 ID 唯一性".encode() in resp.data


def test_reject_duplicate_source_original_no(app, client):
    payload = _download_backup(client)
    payload["records"] = [
        {"id": 1, "source": "A", "original_no": "1", "name": "x"},
        {"id": 2, "source": "A", "original_no": "1", "name": "y"},
    ]
    resp = _restore_file(client, payload, version=1, follow_redirects=True)
    assert "违反原有唯一性".encode() in resp.data


def test_reject_judgment_referencing_missing_record(app, client):
    payload = _download_backup(client)
    payload["records"] = [
        {"id": 1, "source": "A", "original_no": "1", "name": "x"},
        {"id": 2, "source": "A", "original_no": "2", "name": "y"},
    ]
    payload["judgments"] = [
        {"id": 1, "record_a": 1, "record_b": 99, "verdict": SAME}
    ]
    resp = _restore_file(client, payload, version=1, follow_redirects=True)
    assert "引用了备份中不存在的记录".encode() in resp.data


def test_reject_duplicate_judgment_pair_and_id(app, client):
    payload = _download_backup(client)
    payload["records"] = [
        {"id": i, "source": "S", "original_no": str(i), "name": "n%d" % i}
        for i in range(1, 4)
    ]
    payload["judgments"] = [
        {"id": 1, "record_a": 1, "record_b": 2, "verdict": SAME},
        {"id": 1, "record_a": 2, "record_b": 1, "verdict": DIFFERENT},
    ]
    resp = _restore_file(client, payload, version=1, follow_redirects=True)
    assert "判断 ID 唯一性".encode() in resp.data

    payload["judgments"] = [
        {"id": 1, "record_a": 1, "record_b": 2, "verdict": SAME},
        {"id": 2, "record_a": 2, "record_b": 1, "verdict": DIFFERENT},
    ]
    resp = _restore_file(client, payload, version=1, follow_redirects=True)
    assert "已存在判断".encode() in resp.data


def test_reject_same_different_contradiction(app, client):
    """同物链 1-2-3 与异物 1-3 矛盾，必须拒绝且当前目录不变。"""
    _seed(app, 4)
    payload = _download_backup(client)
    payload["judgments"] = [
        {"id": 1, "record_a": 1, "record_b": 2, "verdict": SAME},
        {"id": 2, "record_a": 2, "record_b": 3, "verdict": SAME},
        {"id": 3, "record_a": 1, "record_b": 3, "verdict": DIFFERENT},
    ]
    resp = _restore_file(client, payload, version=1, follow_redirects=True)
    assert "同物异物矛盾".encode() in resp.data
    snap = _snapshot(app)
    assert snap["judgments"] == [] and len(snap["records"]) == 4
    assert snap["state_version"] == 1


def test_failed_restore_keeps_old_catalog_intact(app, client):
    _seed(app, 4)
    _judge(client, 1, 2, SAME, version=1)
    good = _download_backup(client)
    bad = json.loads(json.dumps(good))
    bad["judgments"].append(
        {"id": 9, "record_a": 1, "record_b": 2, "verdict": DIFFERENT}  # 重复对 + 矛盾
    )
    resp = _restore_file(client, bad, version=1, follow_redirects=True)
    assert resp.status_code == 200
    snap = _snapshot(app)
    assert len(snap["records"]) == 4 and len(snap["judgments"]) == 1
    assert snap["judgments"][0].verdict == SAME
    # 再试确认接口直接提交坏内容
    resp2 = _confirm(client, json.dumps(bad), 1)
    assert resp2.status_code == 302
    snap2 = _snapshot(app)
    assert len(snap2["records"]) == 4 and len(snap2["judgments"]) == 1
    assert snap2["state_version"] == 1


# ---------- 过期页面：恢复后旧页面写入一律拒绝 ----------

def test_stale_page_writes_rejected_after_restore(app, client):
    _seed(app, 4)
    old_payload = _download_backup(client)
    # 旧页面在恢复前已渲染，令牌为 1
    # 先恢复到另一份备份（此处内容相同即可，版本推进到 2）
    assert _do_full_restore(client, old_payload, version=1).status_code == 302

    # 旧页面提交判定 -> 拒绝
    resp = _judge(client, 1, 2, SAME, version=1)
    assert resp.status_code == 302
    # 跟随重定向后应看到过期提示
    followed = client.post("/judge", data={"record_a": 2, "record_b": 3,
                                           "verdict": SAME, "state_version": 1},
                           follow_redirects=True)
    assert "写入已被拒绝".encode() in followed.data
    assert _snapshot(app)["judgments"] == []

    # 旧页面提交撤销（含目标不存在的情况）-> 一律拒绝
    resp = client.post("/judgment/999/undo", data={"state_version": 1},
                       follow_redirects=True)
    assert "写入已被拒绝".encode() in resp.data
    resp = client.post("/judgment/888/undo", data={"state_version": 1},
                       follow_redirects=True)
    assert "写入已被拒绝".encode() in resp.data

    # 旧页面提交导入 -> 拒绝，且没有写入
    csv_raw = "来源,原编号,名称\nZ,1,新物\n".encode()
    resp = client.post(
        "/upload",
        data={"csv_file": (io.BytesIO(csv_raw), "c.csv"), "state_version": 1},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert "写入已被拒绝".encode() in resp.data
    assert len(_snapshot(app)["records"]) == 4

    # 缺失/伪造令牌同样拒绝
    resp = _judge(client, 1, 2, SAME)  # 无 state_version
    assert resp.status_code == 302
    resp = _judge(client, 1, 2, SAME, version="abc")
    assert resp.status_code == 302
    assert _snapshot(app)["judgments"] == []

    # 新页面（令牌 2）写入正常
    assert _judge(client, 1, 2, SAME, version=2).status_code == 302
    assert len(_snapshot(app)["judgments"]) == 1


def test_stale_page_cannot_be_bypassed_by_id_reuse(app, client):
    """恢复后记录 ID 被重用，旧页面凭旧 ID 提交仍被令牌拦截。"""
    _seed(app, 3)
    first = _download_backup(client)
    # 构造一份 ID 完全重叠但内容不同的备份
    other = json.loads(json.dumps(first))
    for r in other["records"]:
        r["source"] = "NEW-SRC"
    other["state_version"] = first["state_version"]
    assert _do_full_restore(client, other, version=1).status_code == 302
    snap = _snapshot(app)
    assert snap["state_version"] == 2
    assert all(r.source == "NEW-SRC" for r in snap["records"])
    # 旧页面仍用 id=1/2 提交判断 -> 必须拒绝，不能作用于新内容
    resp = _judge(client, 1, 2, SAME, version=1)
    assert resp.status_code == 302
    assert _snapshot(app)["judgments"] == []


def test_restore_confirm_with_stale_token_rejected(app, client):
    _seed(app, 3)
    payload = _download_backup(client)
    # 连续两次恢复：第二次确认仍携带第一次前的旧令牌
    assert _do_full_restore(client, payload, version=1).status_code == 302
    resp = _confirm(client, json.dumps(payload), version=1)  # 令牌过期
    assert resp.status_code == 302
    page = client.get("/")
    assert "写入已被拒绝".encode() in page.data
    assert _snapshot(app)["state_version"] == 2


def test_normal_writes_do_not_bump_version(app, client):
    _seed(app, 3)
    _judge(client, 1, 2, SAME, version=1)
    conn = _conn(app)
    dbmod.insert_records(conn, [("Q", "q1", "q")], expected_version=1)
    dbmod.delete_judgment(conn, 1, expected_version=1)
    conn.close()
    assert _snapshot(app)["state_version"] == 1


# ---------- 并发：恢复与普通写入整项先后生效 ----------

def test_concurrent_restore_and_judgment_are_serialized(app):
    """恢复与判定并发：整项先后生效，最终库只能是两种完整状态之一。"""
    _seed(app, 6)
    db_path = app.config["DB_PATH"]
    payload = _backup_payload(db_path)
    barrier = threading.Barrier(2)
    outcomes = []

    def restore_worker():
        conn = dbmod.connect(db_path)
        try:
            barrier.wait()
            records, judgments = backupmod.validate_backup(payload)
            try:
                dbmod.restore_snapshot(conn, records, judgments, expected_version=1)
                outcomes.append("restore-ok")
            except dbmod.StaleStateError:
                outcomes.append("restore-stale")
        finally:
            conn.close()

    def judge_worker():
        conn = dbmod.connect(db_path)
        try:
            barrier.wait()
            try:
                dbmod.add_judgment(conn, 1, 2, SAME, expected_version=1)
                outcomes.append("judge-ok")
            except dbmod.StaleStateError:
                outcomes.append("judge-stale")
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(restore_worker), pool.submit(judge_worker)]
        for f in futs:
            f.result()

    snap = _snapshot(app)
    # 不变量：恢复成功则判断数必为 0（并发判定若先提交也会被守卫补偿撤销）；
    # 判定成功则版本未推进且恰有一条判断。绝不出现“恢复结果里混入新判断”。
    if snap["state_version"] == 2:
        assert "restore-ok" in outcomes
        assert snap["judgments"] == []
        assert len(snap["records"]) == 6
    else:
        assert sorted(outcomes) == ["judge-ok", "restore-stale"]
        assert len(snap["judgments"]) == 1
        assert snap["state_version"] == 1


def test_concurrent_restores_leave_consistent_version(app):
    _seed(app, 4)
    db_path = app.config["DB_PATH"]
    payload = _backup_payload(db_path)
    barrier = threading.Barrier(3)
    results = []

    def worker(token):
        conn = dbmod.connect(db_path)
        try:
            barrier.wait()
            records, judgments = backupmod.validate_backup(payload)
            try:
                results.append(dbmod.restore_snapshot(
                    conn, records, judgments, expected_version=token))
            except dbmod.StaleStateError:
                results.append("stale")
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=3) as pool:
        futs = [pool.submit(worker, 1) for _ in range(3)]
        for f in futs:
            f.result()

    # 最终版本恰好比初始多 1（每次成功恢复 +1，过期确认抛异常而非重复推进）；
    # 数据仍与备份完全一致，没有被重复清空/重写破坏
    snap = _snapshot(app)
    assert snap["state_version"] == 2
    assert len(snap["records"]) == 4
    assert results.count(2) == 1
    assert results.count("stale") == 2


def test_mapping_download_never_mixes_states_around_restore(app):
    _seed(app, 8)
    db_path = app.config["DB_PATH"]
    payload = _backup_payload(db_path)
    # 备份只保留前 3 条，恢复后库会缩小
    payload["records"] = [r for r in payload["records"] if r["id"] <= 3]
    payload["judgments"] = []
    stop = threading.Event()
    errors = []

    def reader():
        conn = dbmod.connect(db_path)
        try:
            while not stop.is_set():
                snap = dbmod.get_snapshot(conn)
                ids = {r.id for r in snap["records"]}
                # 不变量：快照内每个判断引用的记录都在快照内；组成员均存在
                for j in snap["judgments"]:
                    assert j.a in ids and j.b in ids
                for g in snap["groups"]:
                    for rid in g["members"]:
                        assert rid in ids
        except Exception as exc:  # pragma: no cover
            errors.append(exc)
        finally:
            conn.close()

    t = threading.Thread(target=reader)
    t.start()
    conn = dbmod.connect(db_path)
    for v in (1, 2, 3):
        records, judgments = backupmod.validate_backup(payload)
        try:
            dbmod.restore_snapshot(conn, records, judgments, expected_version=v)
        except dbmod.StaleStateError:
            pass
    conn.close()
    stop.set()
    t.join(timeout=10)
    assert not t.is_alive() and not errors
    final = _snapshot(app)
    assert {r.id for r in final["records"]} == {1, 2, 3}
    assert final["state_version"] == 4


# ---------- 中断 / 重启：只剩完整旧状态或完整恢复结果 ----------

def test_rollback_on_mid_restore_failure_leaves_complete_old_catalog(app):
    """恢复过程中注入故障：事务回滚，另开连接（模拟重启）看到完整旧目录。"""
    _seed(app, 4)
    _judge(app.test_client(), 1, 2, SAME, version=1)
    conn = _conn(app)
    payload_records = [(10, "A", "1", "x"), (11, "B", "2", "y")]
    payload_judgments = [(7, 10, 11, SAME)]

    real_executemany = conn.executemany

    class FlakyConn:
        """包装连接：在判断写入阶段抛错，模拟恢复中途进程故障。"""

        def __getattr__(self, name):
            return getattr(conn, name)

        def executemany(self, sql, params):
            if sql.lstrip().upper().startswith("INSERT INTO JUDGMENT"):
                raise RuntimeError("simulated crash during restore")
            return real_executemany(sql, params)

    flaky = FlakyConn()
    with pytest.raises(RuntimeError):
        dbmod.restore_snapshot(flaky, payload_records, payload_judgments,
                               expected_version=1)
    conn.close()

    # 另开连接（模拟重启）：旧目录完整无损，完整性检查通过
    conn2 = _conn(app)
    snap = dbmod.get_snapshot(conn2)
    integrity = conn2.execute("PRAGMA integrity_check").fetchone()[0]
    conn2.close()
    assert integrity == "ok"
    assert len(snap["records"]) == 4
    assert len(snap["judgments"]) == 1
    assert snap["state_version"] == 1


def test_state_version_persists_across_reconnect(app):
    _seed(app, 2)
    payload = _download_backup(app.test_client())
    assert _do_full_restore(app.test_client(), payload, version=1).status_code == 302
    # 全部连接关闭后重新打开（模拟服务重启），令牌仍在
    del app
    conn = dbmod.connect(_db_path)
    try:
        assert dbmod.get_state_version(conn) == 2
        # 重启后旧令牌 1 依然会被拒绝
        with pytest.raises(dbmod.StaleStateError):
            dbmod.insert_records(conn, [("R", "1", "n")], expected_version=1)
    finally:
        conn.close()


# ---------- 兼容已有数据库 ----------

def test_legacy_database_without_meta_table_gets_initial_version(tmp_path):
    path = str(tmp_path / "legacy.db")
    # 手工建一个只有旧表结构的库
    import sqlite3
    legacy = sqlite3.connect(path)
    legacy.executescript("""
    CREATE TABLE record (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source TEXT NOT NULL, original_no TEXT NOT NULL, name TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        UNIQUE(source, original_no));
    CREATE TABLE judgment (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        record_a INTEGER NOT NULL REFERENCES record(id),
        record_b INTEGER NOT NULL REFERENCES record(id),
        verdict TEXT NOT NULL CHECK(verdict IN ('same','different')),
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        UNIQUE(record_a, record_b), CHECK(record_a < record_b));
    """)
    legacy.execute("INSERT INTO record(source, original_no, name) VALUES "
                   "('A','1','x'),('B','2','y')")
    legacy.commit()
    legacy.close()

    conn = dbmod.connect(path)  # 自动补 meta
    try:
        snap = dbmod.get_snapshot(conn)
        assert dbmod.get_state_version(conn) == dbmod.INITIAL_STATE_VERSION
        assert len(snap["records"]) == 2
        # 旧操作仍可用
        inserted, skipped = dbmod.insert_records(
            conn, [("A", "1", "x"), ("C", "3", "z")], expected_version=1)
        assert (inserted, skipped) == (1, 1)
        result = dbmod.add_judgment(conn, 1, 2, SAME, expected_version=1)
        assert result["status"] == "ok"
        assert dbmod.delete_judgment(conn, 1, expected_version=1) is True
    finally:
        conn.close()


# ---------- 备份模块纯函数补充 ----------

def test_validate_backup_accepts_normalized_pair_order():
    payload = {
        "format": backupmod.BACKUP_FORMAT,
        "format_version": 1,
        "exported_at": "2026-11-18 10:00:00",
        "state_version": 1,
        "records": [
            {"id": 1, "source": "A", "original_no": "1", "name": "x"},
            {"id": 2, "source": "A", "original_no": "2", "name": "y"},
        ],
        "judgments": [
            {"id": 1, "record_a": 2, "record_b": 1, "verdict": SAME}
        ],
    }
    records, judgments = backupmod.validate_backup(payload)
    assert judgments == [(1, 1, 2, SAME)]  # 规范化为 a < b


def test_parse_backup_errors_are_backup_errors():
    with pytest.raises(backupmod.BackupError):
        backupmod.parse_backup(b"\xff\xfe{}")
    with pytest.raises(backupmod.BackupError):
        backupmod.parse_backup("[1, 2]")  # 根节点不是对象


# ---------- 辅助 ----------

_db_path = None


@pytest.fixture(autouse=True)
def _remember_db_path(app):
    global _db_path
    _db_path = app.config["DB_PATH"]
    yield


def _backup_payload(db_path):
    conn = dbmod.connect(db_path)
    try:
        snap = dbmod.get_snapshot(conn)
        return backupmod.build_backup(snap, "2026-11-18 10:00:00")
    finally:
        conn.close()
