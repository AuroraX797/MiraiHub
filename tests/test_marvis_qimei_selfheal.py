"""qimei 状态文件自愈：坏文件不许再打死启动（回归 2026-12-28 用户现场）。

现场：`qimei_pool.json` 被并发写截断成 302 字节（断在 `"source": "generated"`
后面），`validate_or_raise()` 直接抛 `QimeiPoolError` -> `admin/server.py` 的
lifespan 启动钩子失败 -> uvicorn `Application startup failed` -> 桌面端
「本地服务启动失败（退出码 3）」，控制台进不去、marvis 全站 503。

这里锁住修好之后的行为：
  * 池文件坏 -> 从 `.bak` 或 `qimei_table.json` 恢复，并**立即写回**；
  * 表文件坏且没有备份 -> 仍然拒绝（设备身份不能被凭空重建）；
  * 每次落盘都留一份 `.bak`（下一轮恢复靠它）；
  * 多线程并发写不再产出半截文件（Windows 无 fcntl 时也要真的串行）。
"""
import json
import threading

import pytest

from admin.platform.marvis.core import qimei_assign as qa

UID = "E35C97C155B04B69BE4CE83A4929F172"
QIMEI = "9c7e0c1714c51a4353438caa30001781ac1c"


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch):
    """别让仓库 `.env` 的 QIMEI_SNAPSHOT_PATH 把测试导向线上快照。"""
    monkeypatch.setenv("QIMEI_SNAPSHOT_PATH", "")
    monkeypatch.delenv("QIMEI_TABLE_PATH", raising=False)
    monkeypatch.delenv("QIMEI_POOL_PATH", raising=False)
    monkeypatch.delenv("QIMEI_MAX_OWNERS_PER_DEVICE", raising=False)


def _entry(uid):
    ts = "2026-12-28T00:00:00Z"
    return {"owners": [uid], "real": True, "source": "generated",
            "created_at": ts, "last_rotated": ts, "last_used_at": ts}


def _seed(directory, *, truncate_pool=False, with_backup=False):
    (directory / "qimei_table.json").write_text(
        json.dumps({UID: QIMEI}, indent=2), encoding="utf-8")
    body = json.dumps({QIMEI: _entry(UID)}, indent=2, sort_keys=True)
    (directory / "qimei_pool.json").write_text(
        body[:body.index('"source"') + 12] if truncate_pool else body, encoding="utf-8")
    if with_backup:
        (directory / "qimei_pool.json.bak").write_text(body, encoding="utf-8")


def test_truncated_pool_recovers_and_rewrites(tmp_path):
    _seed(tmp_path, truncate_pool=True)
    state = qa.validate_or_raise(str(tmp_path))
    assert state.recovered or len(state.table) == 1

    data = json.loads((tmp_path / "qimei_pool.json").read_text(encoding="utf-8"))
    assert data[QIMEI]["owners"] == [UID]
    assert list(tmp_path.glob("qimei_pool.json.corrupt-*")), "坏文件必须留证"


def test_backup_is_preferred_over_rebuilding(tmp_path):
    _seed(tmp_path, truncate_pool=True, with_backup=True)
    state = qa.validate_or_raise(str(tmp_path))
    assert state.pool[QIMEI]["source"] == "generated", (
        "有备份时不该退化成 '按表重建'，那会丢掉表里没映射的名额")


def test_corrupt_table_without_backup_still_refuses(tmp_path):
    (tmp_path / "qimei_table.json").write_text('{"%s": "abc' % UID, encoding="utf-8")
    with pytest.raises(qa.QimeiPoolError):
        qa.validate_or_raise(str(tmp_path))


def test_every_write_keeps_a_backup(tmp_path):
    _seed(tmp_path)
    state = qa.load_state(str(tmp_path))
    qa.save_state(state)
    assert (tmp_path / "qimei_pool.json.bak").is_file()

    state = qa.load_state(str(tmp_path))
    qa.save_state(state)
    restored = json.loads((tmp_path / "qimei_pool.json.bak").read_text(encoding="utf-8"))
    assert set(restored) == {QIMEI}


def test_concurrent_writers_never_produce_half_files(tmp_path):
    _seed(tmp_path)
    errors = []

    def writer():
        try:
            for _ in range(12):
                qa.save_state(qa.load_state(str(tmp_path)))
        except Exception as exc:  # noqa: BLE001 - 失败要能带出原因
            errors.append(repr(exc))

    threads = [threading.Thread(target=writer) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors, errors[:3]
    json.loads((tmp_path / "qimei_pool.json").read_text(encoding="utf-8"))


def test_repair_state_reports_and_writes(tmp_path):
    _seed(tmp_path, truncate_pool=True, with_backup=True)
    report = qa.repair_state(state_dir=str(tmp_path))
    assert report["ok"] and report["status"] == "repaired" and report["written"]
    assert report["devices"] == 1 and report["bindings"] == 1
    json.loads((tmp_path / "qimei_pool.json").read_text(encoding="utf-8"))
