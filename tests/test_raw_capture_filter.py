"""D-19 捕获过滤（think 块 / 心跳 / 空消息 / 报错回灌）纯规则测试。

覆盖：
1. ``strip_think_blocks``：成对 / 未闭合 think 块剥离，无标签不动
2. ``filter_capture_messages``：keep_think 开关、心跳精确匹配、空消息、报错回灌去重
3. ``append_l0`` 集成：落盘前过滤、跨 append 报错去重、全过滤不建空文件
4. 配置面：``raw.keep_think`` 默认 False，可打开
"""
from __future__ import annotations

import contextlib
import copy

import pytest

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.engine import pipeline as pipeline_mod
from sgme.raw import capture_filter as cf
from sgme.raw import store as raw_store

# ---------- fixtures ----------

@pytest.fixture
def cfg():
    return sgme_config.load_config()


@pytest.fixture
def raw_dir(tmp_path, monkeypatch):
    rd = tmp_path / "raw"
    rd.mkdir()
    monkeypatch.setattr(sgme_config, "RAW_DIR", rd)
    monkeypatch.setattr(raw_store, "config", sgme_config)
    return rd


@pytest.fixture
def conns(tmp_path, cfg):
    mem_conn, session_conn, wiki_conn = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem_conn, cfg["dimensions"], cfg["aliases"])
    yield mem_conn, session_conn, wiki_conn
    for c in (mem_conn, session_conn, wiki_conn):
        with contextlib.suppress(Exception):
            db_mod.close(c)


# ---------- 辅助 ----------

def _msg(role: str, content: str, tool_name: str | None = None,
         ts: str = "2026-12-01T10:00:00Z") -> dict:
    m = {"timestamp": ts, "role": role, "content": content}
    if tool_name:
        m["tool_name"] = tool_name
    return m


def _content(*messages: tuple[str, str]) -> str:
    """[(role, text)] → append content 契约文本。"""
    return "".join(f"# 2026-12-01T10:0{i}:00Z {role}\n{text}\n"
                   for i, (role, text) in enumerate(messages))


def _append(conns, cfg, content: str, started_at: str = "2026-12-01T10:00:00Z"):
    mem_conn, session_conn, _ = conns
    return pipeline_mod.append_l0(
        session_key="d19-sess",
        started_at=started_at,
        content=content,
        source_type="session",
        ended_at=None,
        agent_id="tester",
        metadata=None,
        cfg=cfg,
        mem_conn=mem_conn,
        session_conn=session_conn,
    )


# ---------- 1. think 块剥离 ----------

def test_strip_think_blocks_removes_paired_blocks():
    text = "<thinking>内部推理</thinking>\n正式回答\n<think:6124c78e>第二段</think:6124c78e>"
    assert cf.strip_think_blocks(text) == "正式回答"


def test_strip_think_blocks_removes_unclosed_leading_block():
    text = "  <think>被截断的推理\n没有收尾"
    assert cf.strip_think_blocks(text) == ""


def test_strip_think_blocks_noop_without_tags():
    text = "普通回复，提到 thinking 这个词但没有任何标签"
    assert cf.strip_think_blocks(text) == text


def test_filter_keep_think_true_preserves_blocks():
    msgs = [_msg("assistant", "<thinking>内部推理</thinking>\n正式回答")]
    kept, stats = cf.filter_capture_messages(msgs, keep_think=True)
    assert len(kept) == 1
    assert kept[0]["content"] == "<thinking>内部推理</thinking>\n正式回答"
    assert stats["think_stripped"] == 0


def test_filter_strips_think_only_on_assistant_role():
    msgs = [_msg("user", "<thinking>用户自己贴的标签</thinking>")]
    kept, _ = cf.filter_capture_messages(msgs, keep_think=False)
    assert kept[0]["content"] == "<thinking>用户自己贴的标签</thinking>"


# ---------- 2. 心跳 / 空消息 ----------

def test_filter_drops_exact_heartbeat_messages():
    msgs = [
        _msg("user", "heartbeat"),
        _msg("user", "[HEARTBEAT]"),
        _msg("assistant", "HEARTBEAT_OK"),
        _msg("user", "心跳"),
        _msg("user", "接入自检心跳（selfcheck.py）"),
        _msg("user", "今天心跳有点快，陪我去医院"),
    ]
    kept, stats = cf.filter_capture_messages(msgs)
    assert [m["content"] for m in kept] == ["今天心跳有点快，陪我去医院"]
    assert stats["heartbeat_dropped"] == 5


def test_filter_drops_empty_user_but_keeps_empty_tool_with_name():
    msgs = [
        _msg("user", "   "),
        _msg("assistant", ""),
        _msg("tool", "", tool_name="bash"),
        _msg("tool", "   "),
    ]
    kept, stats = cf.filter_capture_messages(msgs)
    assert len(kept) == 1
    assert kept[0]["tool_name"] == "bash"
    assert stats["empty_dropped"] == 3


def test_filter_drops_assistant_message_that_is_only_think():
    msgs = [_msg("assistant", "<thinking>全是推理</thinking>")]
    kept, stats = cf.filter_capture_messages(msgs)
    assert kept == []
    assert stats["think_stripped"] == 1
    assert stats["empty_dropped"] == 1


# ---------- 3. 运行报错回灌 ----------

_TRACEBACK = (
    "Traceback (most recent call last):\n"
    '  File "/app/main.py", line 42, in run\n'
    "    raise RuntimeError('boom')\n"
    "RuntimeError: boom"
)


def test_filter_dedupes_identical_error_tool_output():
    msgs = [
        _msg("tool", _TRACEBACK, tool_name="bash"),
        _msg("tool", _TRACEBACK.replace("\n", "  \n"), tool_name="bash"),
    ]
    kept, stats = cf.filter_capture_messages(msgs)
    assert len(kept) == 1
    assert kept[0]["content"] == _TRACEBACK
    assert stats["error_echo_dropped"] == 1


def test_filter_keeps_distinct_errors():
    other = _TRACEBACK.replace("RuntimeError: boom", "ValueError: bad input")
    msgs = [
        _msg("tool", _TRACEBACK, tool_name="bash"),
        _msg("tool", other, tool_name="bash"),
    ]
    kept, stats = cf.filter_capture_messages(msgs)
    assert len(kept) == 2
    assert stats["error_echo_dropped"] == 0


def test_filter_does_not_dedupe_error_text_in_assistant_message():
    """助手对报错的总结是结论，不按回灌丢弃。"""
    msgs = [
        _msg("tool", _TRACEBACK, tool_name="bash"),
        _msg("assistant", "刚才的报错是：\n" + _TRACEBACK),
    ]
    kept, _ = cf.filter_capture_messages(msgs)
    assert len(kept) == 2


def test_error_signature_recognizes_json_error_body():
    assert cf.error_signature('{"error": {"message": "timeout"}}') is not None
    assert cf.error_signature('{"result": "ok"}') is None


def test_collect_error_signatures_from_existing_messages():
    messages = [
        raw_store.Message(seq=1, timestamp="t", role="tool",
                          content=_TRACEBACK, tool_name="bash"),
        raw_store.Message(seq=2, timestamp="t", role="user", content="普通消息"),
    ]
    sigs = cf.collect_error_signatures(messages)
    assert len(sigs) == 1


# ---------- 4. append_l0 集成 ----------

def test_append_l0_filters_think_and_heartbeat(raw_dir, conns, cfg):
    content = _content(
        ("user", "heartbeat"),
        ("user", "帮我看看这个方案"),
        ("assistant", "<thinking>先分析</thinking>\n方案可行"),
    )
    res = _append(conns, cfg, content)
    assert res["status"] == "new"

    parsed = raw_store.parse_file(res["file_id"])
    assert [m.content for m in parsed.messages] == ["帮我看看这个方案", "方案可行"]


def test_append_l0_keep_think_config_preserves_blocks(raw_dir, conns, cfg):
    cfg2 = copy.deepcopy(cfg)
    cfg2.setdefault("raw", {})["keep_think"] = True
    content = _content(("assistant", "<thinking>内部推理</thinking>\n正式回答"))
    res = _append(conns, cfg2, content)

    parsed = raw_store.parse_file(res["file_id"])
    assert parsed.messages[0].content == "<thinking>内部推理</thinking>\n正式回答"


def test_append_l0_dedupes_error_echo_across_appends(raw_dir, conns, cfg):
    first = _append(conns, cfg, _content(("tool", _TRACEBACK)), started_at="2026-12-01T10:00:00Z")
    second = _append(
        conns, cfg, _content(("tool", _TRACEBACK)), started_at="2026-12-01T10:01:00Z",
    )
    assert second["filtered"] is True

    text = raw_store.file_path(first["file_id"]).read_text(encoding="utf-8")
    assert text.count("Traceback (most recent call last)") == 1


def test_append_l0_all_filtered_creates_no_file(raw_dir, conns, cfg):
    res = _append(conns, cfg, _content(("user", "heartbeat")))
    assert res["status"] == "filtered"
    assert res["file_id"] is None
    assert list(raw_dir.rglob("*.md")) == []


def test_append_l0_appends_when_only_error_echo_filtered(raw_dir, conns, cfg):
    first = _append(conns, cfg, _content(("tool", _TRACEBACK)), started_at="2026-12-01T10:00:00Z")
    second = _append(
        conns, cfg,
        _content(("user", "继续排查"), ("tool", _TRACEBACK)),
        started_at="2026-12-01T10:01:00Z",
    )
    assert second["appended"] is True
    assert second["file_id"] == first["file_id"]

    parsed = raw_store.parse_file(first["file_id"])
    assert [m.content for m in parsed.messages] == [_TRACEBACK, "继续排查"]


# ---------- 5. 配置面 ----------

def test_load_config_raw_keep_think_default_false(cfg):
    assert cfg["raw"]["keep_think"] is False


def test_merge_raw_config_accepts_bool_only():
    assert sgme_config._merge_raw_config({"keep_think": True})["keep_think"] is True
    # 非布尔值不生效（防 "false" 字符串被当成真值）
    assert sgme_config._merge_raw_config({"keep_think": "false"})["keep_think"] is False
