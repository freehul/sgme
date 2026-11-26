# -*- coding: utf-8 -*-
"""tests/test_credentials_runtime_link.py：T-449 凭据真源 → 运行时联动（单真源语义）。

验收口径（2026-11-26 用户拍板「不要双轨，credentials.db 即唯一真源」）：
1. inject_into_environ：active 值型凭据解密写入 os.environ（overwrite=True 覆盖容器 env 同名项）；
2. write_credential 带值 → 运行时环境变量即时更新（轮换免重启）；
3. 软删 → 环境变量回收；恢复 → 回填；
4. bootstrap 项（真源没有的键）不受影响。
"""
from __future__ import annotations

import os
import sqlite3

import pytest

from sgme.operations import credentials as creds_ops
from sgme import credentials as cred


@pytest.fixture()
def creds_conn(tmp_path, monkeypatch):
    """tmp_path 凭据库（主密钥走测试 env）。"""
    monkeypatch.setenv("CREDENTIALS_MASTER_KEY", "t449-master-key-for-tests")
    from sgme.data import credentials_dao
    conn = credentials_dao.connect_credentials(tmp_path)
    return conn


def _cleanup_env(monkeypatch, *names):
    for n in names:
        monkeypatch.delenv(n, raising=False)


class TestInjectIntoEnviron:
    def test_inject_overwrites_container_env(self, creds_conn, monkeypatch):
        """真源值覆盖容器 env 同名项（唯一真源语义）。"""
        _cleanup_env(monkeypatch, "T449_INJECT_A")
        os.environ["T449_INJECT_A"] = "from-docker-env"  # 容器 env 旧值
        creds_ops.write_credential(creds_conn, key_name="T449_INJECT_A", value="from-source-of-truth")
        creds_ops.inject_into_environ(creds_conn, overwrite=True)
        assert os.environ["T449_INJECT_A"] == "from-source-of-truth", "真源必须覆盖容器 env"
        os.environ.pop("T449_INJECT_A")

    def test_file_type_skipped(self, creds_conn):
        """file 类型凭据不进环境变量。"""
        r = creds_ops.put_file(creds_conn, key_name="T449_FILE_KEY", filename="a.txt", data=b"hello", actor="t")
        assert r.ok
        creds_ops.inject_into_environ(creds_conn, overwrite=True)
        assert "T449_FILE_KEY" not in os.environ

    def test_bootstrap_key_not_touched(self, creds_conn, monkeypatch):
        """真源没有的键（bootstrap 项）注入后保持原值。"""
        monkeypatch.setenv("T449_BOOTSTRAP", "keep-me")
        creds_ops.write_credential(creds_conn, key_name="T449_OTHER", value="v1")
        creds_ops.inject_into_environ(creds_conn, overwrite=True)
        assert os.environ["T449_BOOTSTRAP"] == "keep-me"


class TestWriteLinkage:
    def test_write_syncs_environ_immediately(self, creds_conn, monkeypatch):
        """写路径联动：write 后 os.environ 即为新值（轮换免重启）。"""
        _cleanup_env(monkeypatch, "T449_WL")
        r = creds_ops.write_credential(creds_conn, key_name="T449_WL", value="v-old")
        assert r.ok
        assert os.environ["T449_WL"] == "v-old"
        r2 = creds_ops.write_credential(creds_conn, key_name="T449_WL", value="v-new")
        assert r2.ok
        assert os.environ["T449_WL"] == "v-new", "轮换必须即时生效"

    def test_metadata_only_write_keeps_value(self, creds_conn, monkeypatch):
        """仅更新元数据（value=None）→ 不触碰环境变量值。"""
        _cleanup_env(monkeypatch, "T449_META")
        creds_ops.write_credential(creds_conn, key_name="T449_META", value="keep")
        before = os.environ["T449_META"]
        creds_ops.write_credential(creds_conn, key_name="T449_META", value=None,
                                   description="只改描述")
        assert os.environ["T449_META"] == before


class TestDeleteRestoreLinkage:
    def test_delete_removes_environ(self, creds_conn, monkeypatch):
        _cleanup_env(monkeypatch, "T449_DEL")
        creds_ops.write_credential(creds_conn, key_name="T449_DEL", value="v")
        assert os.environ.get("T449_DEL") == "v"
        r = creds_ops.delete_credential(creds_conn, key_name="T449_DEL")
        assert r.ok
        assert "T449_DEL" not in os.environ, "软删后运行时必须回收（唯一真源语义）"

    def test_restore_refills_environ(self, creds_conn, monkeypatch):
        _cleanup_env(monkeypatch, "T449_RES")
        creds_ops.write_credential(creds_conn, key_name="T449_RES", value="back")
        creds_ops.delete_credential(creds_conn, key_name="T449_RES")
        assert "T449_RES" not in os.environ
        r = creds_ops.restore_credential(creds_conn, key_name="T449_RES")
        assert r.ok
        assert os.environ["T449_RES"] == "back", "恢复后回填"


class TestRemoveFromEnviron:
    def test_never_injected_key_untouched(self, monkeypatch):
        """非真源注入的键（bootstrap 误传）回收是 no-op。"""
        monkeypatch.setenv("T449_NOT_INJECTED", "survive")
        creds_ops.remove_from_environ("T449_NOT_INJECTED")
        assert os.environ["T449_NOT_INJECTED"] == "survive"
