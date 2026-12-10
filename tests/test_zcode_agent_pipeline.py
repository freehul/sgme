# -*- coding: utf-8 -*-
"""tests/test_zcode_agent_pipeline.py：ZCode agent 任务包 → 导入 → 落库（零 LLM）。

2026-11-07：外部网关（magpie / CLI 桥）调 API 会被体验桶风控封，改为「ZCode 客户端里
的 agent 自己推理、脚本只做打包与落库」。本测试钉住这条链路的契约：
1. zcode_stage 能把待提炼文件渲染成「模型该看到的完整提示词」+ manifest；
2. zcode_import 能校验 agent 产出的 JSON、归一化、落库，并推进 raw_files 游标。
"""
from __future__ import annotations

import json

import pytest


@pytest.fixture()
def home(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    (tmp_path / "raw" / "sessions").mkdir(parents=True)
    monkeypatch.setenv("SGME_HOME", str(tmp_path))
    monkeypatch.setenv("SGME_L2_SCHEMA", "2.0")
    monkeypatch.delenv("SGME_CONFIG_PATH", raising=False)
    return tmp_path


def _seed_file(home):
    from sgme.data import db as db_mod, session_dao
    from sgme.raw import store as raw_store

    mem, ses, _ = db_mod.init_databases(home / "data")
    fid = "test-file-1"
    msgs = [
        {"timestamp": "2026-11-06T10:00:00Z", "role": "user", "content": "我在调显存，4080S 上跑 4B 模型"},
        {"timestamp": "2026-11-06T10:01:00Z", "role": "assistant", "content": "先看显存占用再调 batch"},
    ]
    raw_store.write_new_file(
        file_id=fid, session_key="sess-test", started_at="2026-11-06T10:00:00Z",
        agent_id="test", source_type="session", first_messages=msgs, metadata=None,
    )
    session_dao.insert_raw_file(
        ses, file_id=fid, path=raw_store.relative_path(fid),
        session_key="sess-test", started_at="2026-11-06T10:00:00Z",
        status="new", size=raw_store.file_size(fid),
    )
    mem.close()
    ses.close()
    return fid


def test_stage_generates_prompt_and_manifest(home):
    from scripts import zcode_stage

    _seed_file(home)
    rc = zcode_stage.main(["--home", str(home), "--out", str(home / "staging")])
    assert rc == 0
    manifest = json.loads((home / "staging" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["total_tasks"] == 1
    task = manifest["tasks"][0]
    prompt = (home / "staging" / task["prompt_path"]).read_text(encoding="utf-8")
    assert "[msg#1]" in prompt and "我在调显存" in prompt
    assert "输出" in prompt or "JSON" in prompt


def test_import_persists_memories_and_advances_cursor(home):
    from scripts import zcode_import, zcode_stage

    _seed_file(home)
    staging = home / "staging"
    zcode_stage.main(["--home", str(home), "--out", str(staging)])
    manifest = json.loads((staging / "manifest.json").read_text(encoding="utf-8"))
    out = staging / manifest["tasks"][0]["out_path"]
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps([
        # T-514：原数据「用户有 4080S 显卡」会被 route_guard R2（env_fact_to_card：
        # 硬件词 + 拥有动词）判成环境事实进环境卡、不进记忆池 → 断言落库 1 条必失败。
        # 该用例测的是「导入→落库→推进游标」链路，不是环境事实的去向，
        # 故换成人相关事实（无硬件词），链路断言意图不变。
        {"content": "用户偏好先看结论再看细节", "memory_type": "fact",
         "priority": 50, "time_velocity": "static", "dimensions": ["skills"]},
    ], ensure_ascii=False), encoding="utf-8")

    rc = zcode_import.main(["--home", str(home), "--staging", str(staging)])
    assert rc == 0
    import sqlite3

    m = sqlite3.connect(str(home / "data" / "memory.db"))
    assert m.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 1
    assert m.execute("SELECT content FROM memories").fetchone()[0] == "用户偏好先看结论再看细节"

    s = sqlite3.connect(str(home / "data" / "session.db"))
    status, seq = s.execute("SELECT status, last_refined_seq FROM raw_files").fetchone()
    assert status == "refined"
    assert seq == 2

    # 幂等：再跑一次不重复落库
    zcode_import.main(["--home", str(home), "--staging", str(staging)])
    assert m.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 1


def test_empty_after_prune_is_skipped_and_refined(home):
    """纯 tool 消息：import 后照常标 refined。

    2.1 WP2 剪枝变更：``tool_output=drop`` 不再整段抹掉 tool 输出——
    有 tool_name 时保留工具名 + 内容头 ``tool_keep_chars=300``（sgme/engine/prune.py
    DEFAULT_PRUNE_CFG）。因此纯 tool 文件剪枝后仍有正文 → stage 产 1 个任务、
    empty_files 不再收录该文件（旧行为「纯 tool=空」已随 2.1 失效）。
    本用例保留为回归锁：链路跑通 + import 标 refined。
    """
    from sgme.data import db as db_mod, session_dao
    from sgme.raw import store as raw_store
    from scripts import zcode_import, zcode_stage

    mem, ses, _ = db_mod.init_databases(home / "data")
    fid = "tool-only-1"
    msgs = [
        {"timestamp": "2026-11-06T10:00:00Z", "role": "tool", "content": "some tool dump", "tool_name": "bash"},
        {"timestamp": "2026-11-06T10:01:00Z", "role": "tool", "content": "another dump", "tool_name": "read"},
    ]
    raw_store.write_new_file(
        file_id=fid, session_key="sess-tool", started_at="2026-11-06T10:00:00Z",
        agent_id="test", source_type="session", first_messages=msgs, metadata=None,
    )
    session_dao.insert_raw_file(
        ses, file_id=fid, path=raw_store.relative_path(fid),
        session_key="sess-tool", started_at="2026-11-06T10:00:00Z",
        status="new", size=raw_store.file_size(fid),
    )
    mem.close()
    ses.close()

    staging = home / "staging"
    zcode_stage.main(["--home", str(home), "--out", str(staging)])
    manifest = json.loads((staging / "manifest.json").read_text(encoding="utf-8"))
    # 2.1：tool 输出保头 300 → 纯 tool 文件有正文，产 1 个任务且不算空文件
    assert manifest["total_tasks"] == 1
    assert manifest["empty_files"] == []

    # agent 推理结果：tool-only 内容零记忆（空数组合法），import 照常标 refined
    task = manifest["tasks"][0]
    out = staging / task["out_path"]
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("[]", encoding="utf-8")

    rc = zcode_import.main(["--home", str(home), "--staging", str(staging)])
    assert rc == 0
    import sqlite3

    m = sqlite3.connect(str(home / "data" / "memory.db"))
    assert m.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 0
    s = sqlite3.connect(str(home / "data" / "session.db"))
    status = s.execute("SELECT status FROM raw_files WHERE file_id=?", (fid,)).fetchone()[0]
    assert status == "refined"
