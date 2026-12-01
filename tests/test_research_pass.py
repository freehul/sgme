"""T-439 调研类会话二次提取（research pass）回归。

验收（设计稿 docs/research/SGME-调研类会话知识提取-v0.1.md）：
1. 触发条件全部满足才跑：0 记忆 + 剪枝后 ≥ min_chars + 块失败 0 + 开关开；
2. 开关默认关，关闭时 refine_file 零额外调用、零写库；
3. 产出落 wiki_pages 草稿（category=research / status=draft），不回记忆池；
4. 三层去重：页内同标题合并 claims、库内同标题追加、同文件重跑页数不增；
5. 置信度 <0.5 丢弃；claims 无原文证据句丢弃。
"""

from __future__ import annotations

import copy
import json

import pytest

from sgme import config
from sgme.data import db as db_mod
from sgme.data import memory_dao, session_dao
from sgme.engine import l2_extraction, refine, research_pass
from sgme.prompts.manager import PromptStore
from sgme.raw import store as raw_store


# ---------------- fixtures / helpers ----------------


@pytest.fixture
def env(tmp_path, monkeypatch):
    """隔离数据目录：memory / session / wiki 三库 + raw 目录。"""
    cfg = config.load_config()
    monkeypatch.setattr(config, "RAW_DIR", tmp_path / "raw")
    mem, sess, wiki = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem, cfg["dimensions"], cfg["aliases"])
    yield cfg, mem, sess, wiki, tmp_path
    for c in (mem, sess, wiki):
        try:
            c.close()
        except Exception:  # noqa: BLE001
            pass


def _rp_cfg(cfg: dict, **overrides) -> dict:
    c = copy.deepcopy(cfg)
    rp = {"enabled": True}
    rp.update(overrides)
    c.setdefault("refine", {})["research_pass"] = rp
    return c


def _page_payload(title="ComfyUI 作者生态", summary="ComfyUI 扩展生态以 Custom Nodes 为主。",
                  claims=None, confidence=0.9, tags=None):
    return {
        "title": title,
        "summary": summary,
        "claims": claims if claims is not None else [
            {"text": "ComfyUI 扩展生态以 Custom Nodes 为主",
             "evidence": "ComfyUI 扩展生态以 Custom Nodes 为主"},
        ],
        "tags": tags if tags is not None else ["ComfyUI", "生态"],
        "confidence": confidence,
    }


def _patch_llm(monkeypatch, payloads: list[list[dict]]):
    """把 research pass 的 LLM 调用替换为按次序返回的固定 JSON 数组。"""
    calls: list[str] = []

    def fake_call(prompt, cfg, client):
        calls.append(prompt)
        idx = min(len(calls) - 1, len(payloads) - 1)
        return json.dumps(payloads[idx], ensure_ascii=False), "fake-provider", {"total_tokens": 12}

    monkeypatch.setattr(research_pass, "_call_llm", fake_call)
    return calls


def _research_rows(wiki):
    return wiki.execute(
        "SELECT page_id, title, category, status, tags, description, origin_json"
        " FROM wiki_pages WHERE category='research' ORDER BY page_id"
    ).fetchall()


_CONV = (
    "[user] 帮我调研 ComfyUI 的作者生态，看看核心扩展怎么分发\n"
    "[assistant] ComfyUI 扩展生态以 Custom Nodes 为主。作者多通过 GitHub 发布节点包，"
    "社区会用 Manager 做安装和版本管理。"
)


def _seed_session(sess, file_id: str, content: str) -> None:
    msgs = [{"timestamp": "2026-12-02T03:00:01Z", "role": "user", "content": content}]
    raw_store.write_new_file(
        file_id=file_id, session_key="rp", started_at="2026-12-02T03:00:00Z",
        agent_id="tester", source_type="session", first_messages=msgs,
    )
    session_dao.insert_raw_file(
        sess, file_id=file_id, path=raw_store.relative_path(file_id),
        session_key="rp", started_at="2026-12-02T03:00:00Z",
        status="new", last_refined_seq=0, size=0, content_hash=None,
    )


# ---------------- 触发条件 / 开关 ----------------


def test_should_run_requires_all_conditions(env):
    cfg, *_ = env
    on = _rp_cfg(cfg)
    assert research_pass.should_run(0, 3000, 0, on) is True
    assert research_pass.should_run(1, 5000, 0, on) is False
    assert research_pass.should_run(0, 2999, 0, on) is False
    assert research_pass.should_run(0, 5000, 1, on) is False
    assert research_pass.should_run(0, 5000, 0, cfg) is False  # 默认关


def test_config_default_off_and_merge(env):
    cfg, *_ = env
    defaults = config.DEFAULT_REFINE_CONFIG["research_pass"]
    assert defaults["enabled"] is False
    assert defaults["min_chars"] == 3000
    assert defaults["max_pages"] == 3
    assert "research_pass" in config.SECTION_KEYS["refine"]

    merged = config._merge_refine_config({
        "research_pass": {
            "enabled": True, "min_chars": 5000, "max_pages": 2,
            "confidence_threshold": 0.7,
        }
    })
    assert merged["research_pass"]["enabled"] is True
    assert merged["research_pass"]["min_chars"] == 5000
    assert merged["research_pass"]["max_pages"] == 2
    assert merged["research_pass"]["confidence_threshold"] == 0.7

    bad = config._merge_refine_config({
        "research_pass": {"enabled": "yes", "min_chars": -1, "max_pages": 0},
    })
    assert bad["research_pass"]["enabled"] is False
    assert bad["research_pass"]["min_chars"] == 3000
    assert bad["research_pass"]["max_pages"] == 3


def test_prompt_registered(env):
    pv = PromptStore().get("l1_research")
    assert pv.version == "v001"
    assert "{{conversation}}" in pv.text
    assert "{{max_pages}}" in pv.text
    assert "evidence" in pv.text


# ---------------- 产出落库 ----------------


def test_run_writes_research_draft(env, monkeypatch):
    cfg, mem, sess, wiki, _ = env
    calls = _patch_llm(monkeypatch, [[_page_payload()]])

    out = research_pass.maybe_run(
        file_id="f-rp1", memories_count=0, pruned_chars=5000, failed_chunks=0,
        conversations=[_CONV], mem_conn=mem, cfg=_rp_cfg(cfg),
        agent_tag="tester", client=object(),
    )

    assert out["enabled"] is True
    assert out["pages"] == 1
    assert out["candidates"] == 1
    assert out["errors"] == 0
    assert len(calls) == 1
    rows = _research_rows(wiki)
    assert len(rows) == 1
    page = rows[0]
    assert page["page_id"] == "research-f-rp1-1"
    assert page["status"] == "draft"
    assert page["category"] == "research"
    assert "ComfyUI" in page["title"]
    assert "Custom Nodes" in page["description"]
    assert "tester" in (page["tags"] or "")
    origin = json.loads(page["origin_json"])
    assert origin["source_ref"] == "f-rp1"
    assert "f-rp1" in origin["session_ids"]
    # 不回记忆池
    assert mem.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 0
    # 观测：refine_runs 一行 + action_counts.research_pass
    run = mem.execute(
        "SELECT stage, action_counts FROM refine_runs WHERE stage='l1_research'"
    ).fetchone()
    assert run is not None
    counts = json.loads(run["action_counts"])
    assert counts["research_pass"]["pages"] == 1


def test_switch_off_skips_without_llm_or_write(env, monkeypatch):
    cfg, mem, sess, wiki, _ = env
    calls = _patch_llm(monkeypatch, [[_page_payload()]])

    out = research_pass.maybe_run(
        file_id="f-off", memories_count=0, pruned_chars=9000, failed_chunks=0,
        conversations=[_CONV], mem_conn=mem, cfg=cfg, client=object(),
    )

    assert out["enabled"] is False
    assert out["skipped_reason"] == "disabled"
    assert calls == []
    assert _research_rows(wiki) == []


def test_confidence_and_evidence_filters(env, monkeypatch):
    cfg, mem, sess, wiki, _ = env
    low = _page_payload(title="低置信主题", confidence=0.4)
    hallucinated = _page_payload(
        title="幻觉主题",
        claims=[{"text": "原文没说过", "evidence": "这句话不在会话里"}],
    )
    mixed = _page_payload(
        title="混合主题",
        claims=[
            {"text": "有效结论", "evidence": "扩展生态以 Custom Nodes 为主"},
            {"text": "无效结论", "evidence": "不存在于原文的证据"},
        ],
    )
    _patch_llm(monkeypatch, [[low, hallucinated, mixed]])

    out = research_pass.maybe_run(
        file_id="f-filter", memories_count=0, pruned_chars=5000, failed_chunks=0,
        conversations=[_CONV], mem_conn=mem, cfg=_rp_cfg(cfg), client=object(),
    )

    assert out["pages"] == 1
    assert out["dropped"] == 2
    rows = _research_rows(wiki)
    assert [r["title"] for r in rows] == ["混合主题"]
    content = wiki.execute(
        "SELECT content FROM wiki_pages WHERE title='混合主题'"
    ).fetchone()["content"]
    assert "有效结论" in content
    assert "无效结论" not in content


# ---------------- 三层去重 ----------------


def test_in_page_title_dedupe_merges_claims(env, monkeypatch):
    cfg, mem, sess, wiki, _ = env
    p1 = _page_payload(claims=[{"text": "结论 A", "evidence": "Custom Nodes 为主"}])
    p2 = _page_payload(claims=[{"text": "结论 B", "evidence": "Manager 做安装和版本管理"}])
    _patch_llm(monkeypatch, [[p1, p2]])

    out = research_pass.maybe_run(
        file_id="f-inpage", memories_count=0, pruned_chars=5000, failed_chunks=0,
        conversations=[_CONV], mem_conn=mem, cfg=_rp_cfg(cfg), client=object(),
    )

    assert out["pages"] == 1
    rows = _research_rows(wiki)
    assert len(rows) == 1
    content = wiki.execute(
        "SELECT content FROM wiki_pages WHERE page_id='research-f-inpage-1'"
    ).fetchone()["content"]
    assert "结论 A" in content and "结论 B" in content


def test_rerun_same_file_keeps_one_page(env, monkeypatch):
    cfg, mem, sess, wiki, _ = env
    _patch_llm(monkeypatch, [[_page_payload()]])
    kwargs = dict(
        file_id="f-rerun", memories_count=0, pruned_chars=5000, failed_chunks=0,
        conversations=[_CONV], mem_conn=mem, cfg=_rp_cfg(cfg), client=object(),
    )
    first = research_pass.maybe_run(**kwargs)
    second = research_pass.maybe_run(**kwargs)

    assert first["pages"] == 1
    assert second["merged"] == 1
    assert len(_research_rows(wiki)) == 1


def test_cross_file_same_title_merges(env, monkeypatch):
    cfg, mem, sess, wiki, _ = env
    _patch_llm(monkeypatch, [[_page_payload()]])
    research_pass.maybe_run(
        file_id="f-a", memories_count=0, pruned_chars=5000, failed_chunks=0,
        conversations=[_CONV], mem_conn=mem, cfg=_rp_cfg(cfg), client=object(),
    )
    out = research_pass.maybe_run(
        file_id="f-b", memories_count=0, pruned_chars=5000, failed_chunks=0,
        conversations=[_CONV], mem_conn=mem, cfg=_rp_cfg(cfg), client=object(),
    )

    assert out["pages"] == 0
    assert out["merged"] == 1
    rows = _research_rows(wiki)
    assert len(rows) == 1
    assert rows[0]["page_id"] == "research-f-a-1"
    # 第二个文件的出处已追加
    origin = json.loads(rows[0]["origin_json"])
    assert "f-b" in origin["session_ids"]


def test_cross_file_similar_summary_merges_via_embedding(env, monkeypatch):
    """标题不同但摘要 embedding ≥0.85 → 合并到已有 research 页。"""
    cfg, mem, sess, wiki, _ = env
    _patch_llm(monkeypatch, [[_page_payload(title="ComfyUI 生态调研")]])
    research_pass.maybe_run(
        file_id="f-emb-a", memories_count=0, pruned_chars=5000, failed_chunks=0,
        conversations=[_CONV], mem_conn=mem, cfg=_rp_cfg(cfg), client=object(),
    )

    from sgme.data.search import vector

    monkeypatch.setattr(vector, "embed", lambda text, cfg, client=None: [1.0, 0.0, 0.0])
    _patch_llm(monkeypatch, [[_page_payload(title="ComfyUI 生态纵览")]])
    out = research_pass.maybe_run(
        file_id="f-emb-b", memories_count=0, pruned_chars=5000, failed_chunks=0,
        conversations=[_CONV], mem_conn=mem, cfg=_rp_cfg(cfg), client=object(),
    )

    assert out["pages"] == 0
    assert out["merged"] == 1
    assert len(_research_rows(wiki)) == 1


def test_max_pages_caps_output(env, monkeypatch):
    cfg, mem, sess, wiki, _ = env
    payload = [
        _page_payload(title=f"主题{i}", summary=f"第 {i} 个主题的调研结论。",
                      claims=[{"text": f"结论{i}", "evidence": "Custom Nodes 为主"}])
        for i in range(4)
    ]
    _patch_llm(monkeypatch, [payload])

    out = research_pass.maybe_run(
        file_id="f-cap", memories_count=0, pruned_chars=5000, failed_chunks=0,
        conversations=[_CONV], mem_conn=mem, cfg=_rp_cfg(cfg, max_pages=2),
        client=object(),
    )

    assert out["pages"] == 2
    assert out["dropped"] == 2
    assert len(_research_rows(wiki)) == 2


# ---------------- refine_file 接线 ----------------


def test_refine_file_zero_memories_triggers_pass(env, monkeypatch):
    cfg, mem, sess, wiki, _ = env
    long_text = "这是一段第三方调研素材。" * 300  # > 3000 字符
    _seed_session(sess, "f-int-on", long_text)
    monkeypatch.setattr(
        l2_extraction, "extract_memories",
        lambda *a, **k: ([], "fake", {"chunk_failures": 0, "chunk_total": 1}),
    )
    calls = _patch_llm(monkeypatch, [[_page_payload(
        claims=[{"text": "调研结论", "evidence": "第三方调研素材"}],
    )]])

    res = refine.refine_file(
        "f-int-on", mem, sess, _rp_cfg(cfg), client=object(),
    )

    assert res.status == "refined"
    assert res.memories == []
    assert res.research_pass.get("pages") == 1
    assert calls, "应触发 research pass 的额外 LLM 调用"
    assert len(_research_rows(wiki)) == 1


def test_refine_file_skips_pass_when_off(env, monkeypatch):
    cfg, mem, sess, wiki, _ = env
    long_text = "这是一段第三方调研素材。" * 300
    _seed_session(sess, "f-int-off", long_text)
    monkeypatch.setattr(
        l2_extraction, "extract_memories",
        lambda *a, **k: ([], "fake", {"chunk_failures": 0, "chunk_total": 1}),
    )
    calls = _patch_llm(monkeypatch, [[_page_payload()]])

    res = refine.refine_file("f-int-off", mem, sess, cfg, client=object())

    assert res.memories == []
    assert res.research_pass.get("skipped_reason") == "disabled"
    assert calls == []
    assert _research_rows(wiki) == []


def test_refine_file_skips_pass_on_failed_chunks(env, monkeypatch):
    cfg, mem, sess, wiki, _ = env
    long_text = "这是一段第三方调研素材。" * 300
    _seed_session(sess, "f-int-fail", long_text)
    monkeypatch.setattr(
        l2_extraction, "extract_memories",
        lambda *a, **k: ([], "fake", {"chunk_failures": 1, "chunk_total": 2}),
    )
    calls = _patch_llm(monkeypatch, [[_page_payload(
        claims=[{"text": "调研结论", "evidence": "第三方调研素材"}],
    )]])

    res = refine.refine_file(
        "f-int-fail", mem, sess, _rp_cfg(cfg), client=object(),
    )

    assert res.failed_chunks == 1
    assert res.research_pass.get("skipped_reason") == "chunk_failures"
    assert calls == []
    assert _research_rows(wiki) == []


def test_research_draft_not_searchable_until_promoted(env, monkeypatch):
    """草稿不参与检索；promote 转正后才可搜到（与 wiki_candidate 草稿同口径）。"""
    cfg, mem, sess, wiki, _ = env
    _patch_llm(monkeypatch, [[_page_payload()]])
    research_pass.maybe_run(
        file_id="f-draft", memories_count=0, pruned_chars=5000, failed_chunks=0,
        conversations=[_CONV], mem_conn=mem, cfg=_rp_cfg(cfg), client=object(),
    )

    from sgme.data import wiki_dao
    from sgme.wiki import fts as wiki_fts

    wiki_fts.init_wiki_fts(wiki)
    assert wiki_fts.search_wiki_fts(wiki, "ComfyUI") == []
    assert wiki_dao.promote_page(wiki, "research-f-draft-1", reviewer="lead") is True
    hits = wiki_fts.search_wiki_fts(wiki, "ComfyUI")
    assert [h["page_id"] for h in hits] == ["research-f-draft-1"]


def test_health_counts_research_output(env, monkeypatch):
    cfg, mem, sess, wiki, _ = env
    _patch_llm(monkeypatch, [[_page_payload()]])
    research_pass.maybe_run(
        file_id="f-health", memories_count=0, pruned_chars=5000, failed_chunks=0,
        conversations=[_CONV], mem_conn=mem, cfg=_rp_cfg(cfg), client=object(),
    )

    from sgme.engine import health

    info = health.check_research_pass(mem)
    assert info["error"] is None
    assert info["runs"] == 1
    assert info["pages"] == 1
    assert info["candidates"] == 1
