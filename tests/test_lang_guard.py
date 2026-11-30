"""语言漂移判据：只看人话，不看工具输出。

2026-10-31 实测教训：全量重建前 20 个文件里，23 条中文记忆被当成"英文会话里的漂移"丢掉。
根因是判语言时把工具回执（英文 JSON/路径/命令）一起算了占比，中文会话被判成英文会话。

两条铁律：
1. 判会话语言必须**先剥掉 tool 段**
2. 逐条漂移判定的中文阈值不能太低——英文会话里夹个中文专名不该丢整条记忆
"""

from __future__ import annotations

from sgme.engine import l2_extraction

ZH_TALK = """# 2026-10-31T00:00:01Z user
帮我看看这个插件为什么加载不了
# 2026-10-31T00:00:02Z assistant
我查一下路径转换的问题
# 2026-10-31T00:00:03Z tool
{"path": "C:\\\\Users\\\\LEO\\\\AppData\\\\Roaming\\\\hermes\\\\plugins", "status": "ok", "resolved": true,
 "stack": "at Object.<anonymous> (C:\\\\node_modules\\\\something\\\\index.js:12:34)"}
{"error": "ENOENT: no such file or directory, open 'D:\\\\HermesAgent\\\\plugins\\\\x\\\\manifest.json'"}
"""

EN_TALK = """# 2026-10-31T00:00:01Z user
Can you check why this plugin fails to load? I keep getting an error about the manifest file,
and I have already tried reinstalling it twice without any change in the behaviour.
# 2026-10-31T00:00:02Z assistant
Sure, I will inspect the plugin directory and the manifest resolution order first, then compare
the resolved absolute path against the one written in the loader configuration file to see
whether the sandbox rewrites it before the plugin registry is initialised.
# 2026-10-31T00:00:03Z tool
{"path": "/home/u/plugins", "status": "ok"}
"""


def test_chinese_session_with_english_tool_noise_is_not_english():
    assert l2_extraction._is_english_session(ZH_TALK) is False
    assert "tool" not in l2_extraction._human_text(ZH_TALK)


def test_real_english_session_detected():
    assert l2_extraction._is_english_session(EN_TALK) is True


def test_short_chinese_name_in_english_memory_not_dropped():
    item = {"content": "User prefers WeChat (微信) for quick messages"}
    assert l2_extraction._item_lang_drift(item, True) is False


def test_fully_chinese_memory_in_english_session_dropped():
    item = {"content": "用户要求所有插件改动都先写测试再改代码，避免回归"}
    assert l2_extraction._item_lang_drift(item, True) is True


def test_strips_tool_blocks_in_refine_format():
    """提炼侧格式 `[msg#N] <ts> <role>:` 也必须能剥（第一次修复只认 L0 格式，形同虚设）。"""
    text = """[msg#1] 2026-10-31T00:00:01Z user:
  帮我查一下这个插件为什么加载不了
[msg#2] 2026-10-31T00:00:02Z assistant:
  我先看路径转换
[msg#3] 2026-10-31T00:00:03Z tool:
  (tool=bash)
  {"path": "C:\\Users\\LEO\\plugins", "error": "ENOENT", "stack": "at Object.<anonymous> (...)"}
"""
    human = l2_extraction._human_text(text)
    assert "ENOENT" not in human and "stack" not in human
    assert "插件" in human
    assert l2_extraction._is_english_session(text) is False


def test_drift_kept_by_default_and_dropped_only_on_request():
    """默认只告警不丢——判英文会话靠字符占比，误判代价是整条记忆消失。"""
    session = EN_TALK
    item = {"content": "用户要求所有插件改动都先写测试再改代码，避免回归"}
    kept = l2_extraction._drop_lang_drift_items([item], session)
    assert kept == [item], "默认必须保留"

    dropped = l2_extraction._drop_lang_drift_items([item], session, drop=True)
    assert dropped == [], "显式开启才丢"


# ---------- 2026-11-30：按「用户消息主体语言」判定 ----------
#
# 实测事故：S3 是纯中文会话，日志却报 3 次
# 「L1 语言漂移（英文会话里出现中文条目，已保留）」——助手回复里大量英文
# 代码/路径/JSON 把整段会话的拉丁字符占比拉高，会话被误判成英文。
# 修正口径：只看 **user 消息**判会话语言；中文占比高即判中文。
# 同时必须保证：真英文会话里出现中文条目，告警仍然生效。

def test_chinese_user_with_english_assistant_noise_is_not_english():
    """中文用户 + 大段英文助手回复：会话语言仍是中文，不报漂移。"""
    session = """[msg#1] 2026-11-30T00:00:01Z user:
  我现在在做记忆引擎的本地档测试，需要你帮我看一下这个配置为什么没有生效。
[msg#2] 2026-11-30T00:00:02Z assistant:
  The configuration file is parsed by the loader at startup, and the environment
  variables are read from os.environ before the merge step. If the key is missing
  from the whitelist it will be silently dropped, so you need to check the merge
  function and the section keys table before debugging the runtime. Here is the
  traceback: File "/srv/sgme/engine/refine.py", line 735, in refine_file.
"""
    assert l2_extraction._is_english_session(session) is False
    memories = [{"content": "用户正在做记忆引擎本地档测试，配置没有生效。"}]
    assert l2_extraction._lang_mismatch(session, memories) is False
    kept = l2_extraction._drop_lang_drift_items(memories, session)
    assert kept == memories


def test_chinese_user_with_english_technical_terms_stays_chinese():
    """中文用户句子里夹大量英文术语（FastAPI/SQLite/Redis）：仍判中文。"""
    session = """# 2026-11-30T00:00:01Z user
  我们用的是 FastAPI + SQLite + Redis + Celery + Docker + Nginx 这套组合，
  帮我看看为什么 refine 的 worker 一直卡住，日志里只有 timeout 没有堆栈。
# 2026-11-30T00:00:02Z assistant
  Let me inspect the worker queue and the broker connection settings.
"""
    assert l2_extraction._is_english_session(session) is False


def test_english_user_session_with_chinese_memory_still_warns():
    """真英文会话（user 消息英文）里出现中文条目：块级告警与逐条丢弃都要生效。"""
    item = {"content": "用户要求所有插件改动都先写测试再改代码，避免回归"}
    assert l2_extraction._is_english_session(EN_TALK) is True
    assert l2_extraction._lang_mismatch(EN_TALK, [item]) is True
    dropped = l2_extraction._drop_lang_drift_items([item], EN_TALK, drop=True)
    assert dropped == []


def test_user_message_language_dominates_over_tool_and_code_blocks():
    """用户消息里的代码块先剥掉，再按主体语言判——粘贴大段英文代码不改判中文。"""
    session = """# 2026-11-30T00:00:01Z user
  这段脚本为什么跑不起来？报错在下面：
  ```
  import os
  from sgme.engine import refine
  raise RuntimeError("boom")
  ```
  我怀疑是路径问题，帮我看看。
# 2026-11-30T00:00:02Z tool
  {"error": "ENOENT: no such file or directory", "path": "/srv/sgme"}
"""
    assert l2_extraction._is_english_session(session) is False
