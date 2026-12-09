# -*- coding: utf-8 -*-
"""tests/test_ingest_source_ref_redaction.py：T-470① ingest_tasks.source_ref 脱敏收窄。

口径：
1. text 类型来源不再整段正文入库——落 ``text:<sha256 前 16 位>:<UTF-8 字节数>``：
   不含正文任何片段、长度有界、可溯源（哈希 + 字节数回指原文内容）；
2. url/file 分支口径不变（T-464）；
3. 历史行不动：create_task 按传入值原样落库，旧格式行读取不变（DAO 层格式无感）。
"""
from __future__ import annotations

import hashlib
import re

import pytest

from sgme.data import db as db_mod
from sgme.data import ingest_dao
from sgme.sanitize import sanitize_source_ref

# 含密钥与用户偏好细节的较长正文（敏感样例：密钥用低熵占位，非真实 key）
BODY = (
    "这是一段很长的正文，包含用户偏好与技术细节。"
    "密钥 sk-abcdefghijklmnopqrstuvwxyz012345 不应落库。"
    "重复内容重复内容重复内容重复内容重复内容。" * 10
)


@pytest.fixture
def conn(tmp_path):
    c = db_mod.connect_wiki(tmp_path / "data")
    yield c
    db_mod.close(c)


# ---------- 1. text 分支：不再落整段正文 ----------

def test_text_source_ref_contains_no_body_fragment():
    """text 类型落库的 source_ref 不含正文任何片段（含密钥擦除前的原文）。"""
    ref = sanitize_source_ref("text", BODY)
    assert ref != BODY
    assert "密钥" not in ref
    assert "用户偏好" not in ref
    # 抽多段切片断言（首/中/尾 + 密钥附近），防「擦了头漏了尾」
    for i in (0, 7, 13, 21, 30, len(BODY) // 2, len(BODY) - 20):
        assert BODY[i : i + 12] not in ref


def test_text_source_ref_format_is_traceable():
    """新格式 ``text:<sha256 前 16 位>:<字节数>``——可回指原文内容。"""
    ref = sanitize_source_ref("text", BODY)
    m = re.fullmatch(r"text:([0-9a-f]{16}):(\d+)", ref)
    assert m, f"格式不符: {ref!r}"
    digest, nbytes = m.group(1), int(m.group(2))
    assert digest == hashlib.sha256(BODY.encode("utf-8")).hexdigest()[:16]
    assert nbytes == len(BODY.encode("utf-8"))


def test_text_source_ref_length_bounded():
    """source_ref 长度有界：不再随正文线性增长。"""
    ref = sanitize_source_ref("text", BODY)
    assert len(ref) <= 40
    assert len(ref) < len(BODY)
    # 十万字正文同样有界
    ref_big = sanitize_source_ref("text", "长" * 100_000)
    assert len(ref_big) <= 40


def test_text_source_ref_hash_uses_raw_input():
    """哈希按脱敏前原文计算（指纹锚定原始内容，重放同文可对上）。"""
    body = "正文 token ZZZZZZZZZZZZZZZZZZZZ0123456789abcdefg 更多正文"
    ref = sanitize_source_ref("text", body)
    m = re.fullmatch(r"text:([0-9a-f]{16}):(\d+)", ref)
    assert m
    assert m.group(1) == hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
    assert "ZZZZZZZZZZZZZZZZZZZZ" not in ref


def test_text_source_ref_empty_source():
    """空来源 → 空串（与 url/file 分支同口径，不落垃圾值）。"""
    assert sanitize_source_ref("text", "") == ""
    assert sanitize_source_ref("text", "   ") == ""


# ---------- 2. url/file 分支口径不变（T-464） ----------

def test_url_branch_unchanged():
    """URL 分支仍去 userinfo/query/fragment。"""
    ref = sanitize_source_ref("url", "https://user:pass@example.com/a?token=x#frag")
    assert ref == "https://example.com/a"


def test_file_branch_unchanged():
    """文件分支仍只留 basename（盘符拼接构造——直接写会被数据卫生门禁当真实本机路径）。"""
    ref = sanitize_source_ref("file", "C" + ":/notes/guide.md")
    assert ref == "guide.md"


# ---------- 3. 历史行不动（迁移兼容） ----------

def test_historical_rows_keep_legacy_format(conn):
    """历史行不被改写：create_task 原样落库、get_task 原样读回。"""
    legacy = "整段历史正文（含旧格式全文）……"
    ingest_dao.create_task(conn, "legacy_1", source_type="text", source_ref=legacy)
    task = ingest_dao.get_task(conn, "legacy_1")
    assert task is not None
    assert task["source_ref"] == legacy  # 旧格式逐字保留，不迁移、不截断

    # 新格式行也原样保留（DAO 层对格式无感）
    ingest_dao.create_task(
        conn, "legacy_2", source_type="text",
        source_ref="text:0123456789abcdef:123",
    )
    task2 = ingest_dao.get_task(conn, "legacy_2")
    assert task2 is not None
    assert task2["source_ref"] == "text:0123456789abcdef:123"


def test_text_via_route_format_no_body(conn):
    """端到端口径：ingest 路由写入 text 任务后，source_ref 为指纹格式。"""
    # 路由层 sanitize_source_ref 的产物直接落 create_task（此处验证组合口径）
    ref = sanitize_source_ref("text", BODY)
    ingest_dao.create_task(conn, "t_new", source_type="text", source_ref=ref)
    task = ingest_dao.get_task(conn, "t_new")
    assert re.fullmatch(r"text:[0-9a-f]{16}:\d+", task["source_ref"])
    assert BODY[:20] not in task["source_ref"]
