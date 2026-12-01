"""engine/research_pass.py：调研类会话二次提取（research pass，T-439）。

背景（T-438 评估，2026-11-23）
------------------------------
v026 提示词把「客观知识 / 调研结论 / 参数表」正确判为 ``wiki_candidate``，
memory 只收用户事实。但 agnes 在第三方调研类会话上倾向整段返回 ``[]``——
memory 口径没错，wiki 候选也没产出，调研内容随 raw 文件标 refined 一起蒸发。

本模块在 L1 正常提取**零记忆**时补一次「知识页提取」：

- 触发（全部满足）：``refine.research_pass.enabled`` / 本轮 0 记忆 /
  剪枝后正文 ≥ ``min_chars`` / 块失败数 0；
- 提示词：独立 stage ``l1_research``（manifest v001），输出
  ``{title, summary, claims[{text, evidence}], tags, confidence}``；
- 落库：``wiki_pages`` 草稿（``status='draft'`` / ``category='research'``），
  检索侧天然排除，人工 promote 后才可见；
- 三层去重：页内同标题合并 claims → 库内同标题（或摘要 embedding ≥0.85）
  追加到已有页 → 同文件重跑 page_id 确定性命中（``research-{file_id}-{n}``）；
- 旁路语义：任何异常只记日志/计数，绝不影响正常提炼与落库。

不做的事：不放宽 memory 口径、不改 v026 路由判据、不引入新记忆类型。
"""

from __future__ import annotations

import logging
import re
import sqlite3
from typing import Any

from sgme.llm import chain as llm_chain
from sgme.prompts import BucketCtx
from sgme.prompts.manager import PromptStore

logger = logging.getLogger("sgme.engine.research_pass")

#: 触发门槛默认值（与 config.DEFAULT_REFINE_CONFIG["research_pass"] 对齐）
DEFAULT_MIN_CHARS = 3000
DEFAULT_MAX_PAGES = 3
DEFAULT_CONFIDENCE_THRESHOLD = 0.5
#: 库内去重：摘要 embedding 相似度阈值（设计稿 §三.3）
EMBEDDING_SIMILARITY_THRESHOLD = 0.85
#: 库内 embedding 比对最多看多少个候选页（控成本；标题完全相同不消耗 embedding）
EMBEDDING_MAX_CANDIDATES = 5
#: 草稿页分类（wiki_pages.category 原始值；category_class 由 wiki_classify 归一为「研究调研」）
RESEARCH_CATEGORY = "research"
#: 草稿页型
RESEARCH_PAGE_TYPE = "topic"


# ---------- 配置 / 触发判定 ----------


def _opts(cfg: dict) -> dict[str, Any]:
    """读 ``refine.research_pass`` 并做类型兜底（缺省/非法 → 默认值）。"""
    section = (cfg or {}).get("refine")
    raw = section.get("research_pass") if isinstance(section, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    enabled = raw.get("enabled") is True
    try:
        min_chars = int(raw.get("min_chars", DEFAULT_MIN_CHARS))
    except (TypeError, ValueError):
        min_chars = DEFAULT_MIN_CHARS
    if min_chars < 1:
        min_chars = DEFAULT_MIN_CHARS
    try:
        max_pages = int(raw.get("max_pages", DEFAULT_MAX_PAGES))
    except (TypeError, ValueError):
        max_pages = DEFAULT_MAX_PAGES
    if max_pages < 1:
        max_pages = DEFAULT_MAX_PAGES
    try:
        threshold = float(raw.get("confidence_threshold", DEFAULT_CONFIDENCE_THRESHOLD))
    except (TypeError, ValueError):
        threshold = DEFAULT_CONFIDENCE_THRESHOLD
    if not (0.0 <= threshold <= 1.0):
        threshold = DEFAULT_CONFIDENCE_THRESHOLD
    return {
        "enabled": enabled,
        "min_chars": min_chars,
        "max_pages": max_pages,
        "confidence_threshold": threshold,
    }


def is_enabled(cfg: dict) -> bool:
    """``refine.research_pass.enabled``（灰度开关，默认关）。"""
    return bool(_opts(cfg)["enabled"])


def should_run(
    memories_count: int,
    pruned_chars: int,
    failed_chunks: int,
    cfg: dict,
) -> bool:
    """触发条件（设计稿 §三，全部满足才跑）。"""
    opts = _opts(cfg)
    if not opts["enabled"]:
        return False
    if int(memories_count or 0) != 0:
        return False
    if int(failed_chunks or 0) != 0:
        return False
    return int(pruned_chars or 0) >= opts["min_chars"]


# ---------- 提示词渲染 / LLM 调用 / 解析 ----------


def render_prompt(template: str, conversation: str, max_pages: int) -> str:
    """替换 ``{{conversation}}`` / ``{{max_pages}}``（模板由 PromptStore 提供）。"""
    return (
        template
        .replace("{{conversation}}", conversation)
        .replace("{{max_pages}}", str(max_pages))
    )


def _call_llm(prompt: str, cfg: dict, client=None) -> tuple[str, str, dict]:
    """单次 LLM 调用（测试替换点）。

    走 ``refinement`` 链；research pass 每块只调用一次（设计稿 §四「成本」），
    不在这里叠加解析/空结果重试。
    """
    return llm_chain.call_with_fallback(
        cfg.get("llm") or {}, prompt, chain_name="refinement", client=client,
    )


def _parse_json_array(text: str) -> list:
    """复用 L1 的强鲁棒 JSON 数组解析（思考块/代码围栏/前后废话/尾逗号）。"""
    from sgme.engine.l2_extraction import _extract_json_array

    return _extract_json_array(text)


def _norm_ws(text: str) -> str:
    """折叠所有空白：证据句比对不受换行/空格差异影响。"""
    return re.sub(r"\s+", "", str(text or ""))


def _norm_title(title: str) -> str:
    """标题归一：小写 + 去掉空白与标点，用于页内/库内同标题判定。"""
    return re.sub(r"[\s\W_]+", "", str(title or "").lower())


def _has_evidence(evidence: str, conversation: str) -> bool:
    """证据句必须能在原文中逐字找到（空白差异容忍）。"""
    ev = _norm_ws(evidence)
    return bool(ev) and ev in _norm_ws(conversation)


def _clean_page(
    raw: Any,
    conversation: str,
    confidence_threshold: float,
) -> dict | None:
    """校验单页输出；不合格返回 None（由调用方计 dropped）。

    - title / summary 必填；
    - confidence < 阈值 → 丢弃；
    - 每条 claim 必须有原文证据句，找不到证据的 claim 单独丢弃；
    - 全部 claim 被丢弃 → 整页丢弃（只有 summary 没有可溯源结论，价值不足）。
    """
    if not isinstance(raw, dict):
        return None
    title = str(raw.get("title") or "").strip()
    summary = str(raw.get("summary") or "").strip()
    if not title or not summary or not _norm_title(title):
        return None
    try:
        conf_val = raw.get("confidence")
        if conf_val is None:
            return None
        confidence = float(conf_val)
    except (TypeError, ValueError):
        return None
    if confidence < confidence_threshold:
        return None

    claims: list[dict] = []
    for item in raw.get("claims") or []:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        evidence = str(item.get("evidence") or "").strip()
        if not text or not _has_evidence(evidence, conversation):
            continue
        claims.append({"text": text[:400], "evidence": evidence[:500]})
    if not claims:
        return None

    tags = []
    for tag in raw.get("tags") or []:
        val = str(tag or "").strip()
        if val and val not in tags:
            tags.append(val[:40])
    return {
        "title": title[:80],
        "summary": summary[:2000],
        "claims": claims[:20],
        "tags": tags[:5],
        "confidence": confidence,
    }


# ---------- 三层去重 ----------


def _dedupe_in_page(pages: list[dict]) -> list[dict]:
    """页内去重：同标题归一后合并 claims / tags（保留首个 summary）。"""
    merged: dict[str, dict] = {}
    order: list[str] = []
    for page in pages:
        key = _norm_title(page["title"])
        if key not in merged:
            merged[key] = {
                **page,
                "claims": [dict(c) for c in page["claims"]],
                "tags": list(page["tags"]),
            }
            order.append(key)
            continue
        target = merged[key]
        seen = {c["text"] for c in target["claims"]}
        for claim in page["claims"]:
            if claim["text"] not in seen:
                target["claims"].append(dict(claim))
                seen.add(claim["text"])
        for tag in page["tags"]:
            if tag not in target["tags"]:
                target["tags"].append(tag)
        target["confidence"] = max(target["confidence"], page["confidence"])
        if page["summary"] and page["summary"] not in target["summary"]:
            target["summary"] = (target["summary"] + "\n" + page["summary"])[:2000]
    return [merged[k] for k in order]


def _candidate_pages(
    wiki_conn: sqlite3.Connection,
    limit: int = 200,
) -> list[dict]:
    """取库内 research 页（含 draft，检索接口只认 active 故这里直读 DAO）。

    设计稿写「wiki_search(title)」，但 wiki_search 两条路都写死 status='active'，
    本 pass 产出的正是 draft；要跨文件合并同主题草稿，只能在 DAO 层按
    ``category='research'`` 取全量后自己比对。embedding 前用标题字符交集粗筛，
    控制比对成本。
    """
    try:
        pages = _list_research_pages(wiki_conn, limit=limit)
    except Exception as e:  # noqa: BLE001 ——库内去重失败按无候选处理
        logger.debug("research pass 库内候选查询失败（按无候选）: %s", e)
        return []
    out = []
    for page in pages:
        if page.get("status") not in ("draft", "active"):
            continue
        out.append(page)
    return out


def _list_research_pages(conn: sqlite3.Connection, limit: int = 200) -> list[dict]:
    """按 category 取 research 页（含所有状态），供去重比对。"""
    from sgme.data import wiki_dao

    return wiki_dao.list_pages(conn, category=RESEARCH_CATEGORY, limit=limit, status="all")


def _shares_title_signal(a: str, b: str) -> bool:
    """粗筛：一个标题包含另一个，或字符交集 ≥3（中文标题足够区分）。"""
    if not a or not b:
        return False
    if a in b or b in a:
        return True
    return len(set(a) & set(b)) >= 3


def _find_existing_page(
    wiki_conn: sqlite3.Connection,
    cfg: dict,
    client,
    page: dict,
) -> dict | None:
    """库内去重：标题归一化相等优先；否则摘要 embedding ≥0.85。"""
    candidates = _candidate_pages(wiki_conn)
    target_key = _norm_title(page["title"])
    for cand in candidates:
        if _norm_title(cand.get("title") or "") == target_key:
            return cand

    coarse = [
        c for c in candidates
        if _shares_title_signal(target_key, _norm_title(c.get("title") or ""))
    ][:EMBEDDING_MAX_CANDIDATES]
    if not coarse:
        return None
    try:
        from sgme.data.search import vector
        from sgme.engine.local_tier import cosine_similarity

        new_vec = vector.embed(f"{page['title']}\n{page['summary']}", cfg, client=client)
        if not new_vec:
            return None
        for cand in coarse:
            old_vec = vector.embed(
                f"{cand.get('title') or ''}\n{cand.get('description') or cand.get('summary') or ''}",
                cfg, client=client,
            )
            sim = cosine_similarity(new_vec, old_vec)
            if sim is not None and sim >= EMBEDDING_SIMILARITY_THRESHOLD:
                return cand
    except Exception as e:  # noqa: BLE001 ——embedding 是增强项，失败退化为仅标题相等
        logger.debug("research pass 摘要 embedding 去重跳过: %s", e)
    return None


# ---------- 落库 ----------


def _render_page_content(page: dict) -> str:
    """知识页正文：摘要 + 结论清单（每条带原文证据，便于人工评审）。"""
    lines = [page["summary"], "", "## 调研结论"]
    for claim in page["claims"]:
        lines.append(f"- {claim['text']}")
        lines.append(f"  证据：{claim['evidence']}")
    return "\n".join(lines)


def _write_new_page(
    wiki_conn: sqlite3.Connection,
    file_id: str,
    index: int,
    page: dict,
    agent_tag: str | None,
) -> str:
    """新建 research 草稿页（page_id 确定性幂等）。"""
    from sgme.data import wiki_dao

    page_id = f"research-{file_id}-{index}"
    tags = list(page["tags"])
    if agent_tag:
        tags.append(f"agent:{agent_tag}")
    actor = f"agent_{agent_tag or 'unknown'}"
    wiki_dao.insert_page(
        wiki_conn, page_id,
        title=page["title"],
        content=_render_page_content(page),
        category=RESEARCH_CATEGORY,
        tags=tags,
        source_type=RESEARCH_CATEGORY,
        source_file=file_id,
        description=page["summary"][:200],
        status="draft",
        page_type=RESEARCH_PAGE_TYPE,
        updated_by=actor,
        author=actor,
        origin={"session_ids": [file_id], "source_ref": file_id},
        references=[{"type": "file", "value": file_id}],
    )
    return page_id


def _append_to_page(
    wiki_conn: sqlite3.Connection,
    file_id: str,
    page: dict,
    target: dict,
    agent_tag: str | None,
) -> None:
    """追加到已有 research 页（update_page 自带 entry-hash 幂等）。"""
    from sgme.operations import wiki as wiki_ops

    actor = f"agent_{agent_tag or 'unknown'}"
    res = wiki_ops.update_page(
        wiki_conn,
        target["page_id"],
        content=_render_page_content(page),
        append=True,
        author=actor,
        origin={"session_ids": [file_id], "source_ref": file_id},
        references=[{"type": "file", "value": file_id}],
    )
    if not res.ok:
        raise RuntimeError(f"追加 research 页失败: {target.get('page_id')} {res.message}")


# ---------- 主流程 ----------


def maybe_run(
    *,
    file_id: str,
    memories_count: int,
    pruned_chars: int,
    failed_chunks: int,
    conversations: list[str],
    mem_conn: sqlite3.Connection,
    cfg: dict,
    agent_tag: str | None = None,
    client=None,
) -> dict[str, Any]:
    """条件满足才执行 research pass；不满足返回 skipped 统计（零 io/llm）。"""
    opts = _opts(cfg)
    if not opts["enabled"]:
        return _skipped("disabled")
    if int(memories_count or 0) != 0:
        return _skipped("has_memories")
    if int(failed_chunks or 0) != 0:
        return _skipped("chunk_failures")
    if int(pruned_chars or 0) < opts["min_chars"]:
        return _skipped("too_short")
    return run(
        file_id=file_id,
        conversations=conversations,
        mem_conn=mem_conn,
        cfg=cfg,
        agent_tag=agent_tag,
        client=client,
    )


def _skipped(reason: str) -> dict[str, Any]:
    return {
        "enabled": False,
        "skipped_reason": reason,
        "candidates": 0,
        "pages": 0,
        "merged": 0,
        "dropped": 0,
        "errors": 0,
        "chunks": 0,
        "prompt_version": None,
    }


def run(
    *,
    file_id: str,
    conversations: list[str],
    mem_conn: sqlite3.Connection,
    cfg: dict,
    agent_tag: str | None = None,
    client=None,
) -> dict[str, Any]:
    """执行二次提取并落草稿（调用方已保证触发条件成立）。

    每块最多一次 LLM 调用；单块失败只计数不抛出。任何库/文件异常都不向
    提炼主链上抛——research pass 是旁路，主链已把零记忆收敛为合法结果。
    """
    opts = _opts(cfg)
    stats: dict[str, Any] = {
        "enabled": True,
        "skipped_reason": None,
        "candidates": 0,
        "pages": 0,
        "merged": 0,
        "dropped": 0,
        "errors": 0,
        "chunks": len(conversations),
        "prompt_version": None,
    }
    if not conversations:
        return stats

    # 打开 wiki.db（照 routing 先例：按 memory.db 推导 data_dir，用完即关）
    wiki_conn = None
    try:
        from sgme.data import db as db_mod

        data_dir = db_mod.resolve_data_dir(mem_conn)
        wiki_conn = db_mod.connect_wiki(data_dir)
    except Exception as e:  # noqa: BLE001 ——wiki 不可用不该影响提炼
        logger.warning("research pass 跳过：wiki.db 连接失败（%s）", e)
        stats["errors"] += 1
        return stats

    # 先读提示词：版本号要写进 refine_runs.version（观测「research pass 用的哪版」）
    try:
        pv = PromptStore().get("l1_research", BucketCtx(bucket_key=file_id))
        stats["prompt_version"] = pv.version
    except Exception as e:  # noqa: BLE001 ——模板不可用按整体失败返回
        logger.warning("research pass 提示词读取失败（file=%s）: %s", file_id, e)
        stats["errors"] += 1
        try:
            from sgme.data import db as db_mod

            db_mod.close(wiki_conn)
        except Exception:  # noqa: BLE001
            pass
        return stats

    # refine_runs 留痕（stage=l1_research；观测口径见设计稿 §三.5）
    run_id = None
    provider_name = "pending"
    usage_total: dict[str, int] = {}
    try:
        from sgme.data.refine_dao import RefineRunRecorder

        run_id = RefineRunRecorder.start(
            mem_conn, file_id=file_id, stage="l1_research",
            version=pv.version, variant=pv.variant, provider="pending",
            bucket_key=file_id,
        )
    except Exception as e:  # noqa: BLE001 ——观测面不阻塞
        logger.warning("research pass refine_runs.start 失败（不阻塞）: %s", e)

    try:
        from sgme.wiki import fts as wiki_fts

        try:
            wiki_fts.init_wiki_fts(wiki_conn)
        except Exception as e:  # noqa: BLE001 ——索引就位失败不拦写入
            logger.warning("research pass init_wiki_fts 失败（写入继续）: %s", e)

        collected: list[dict] = []
        for conversation in conversations:
            try:
                prompt = render_prompt(pv.text, conversation, opts["max_pages"])
                text, provider_name, usage = _call_llm(prompt, cfg, client)
                for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                    if usage and usage.get(key) is not None:
                        usage_total[key] = usage_total.get(key, 0) + int(usage[key] or 0)
                if not str(text or "").strip():
                    stats["errors"] += 1
                    logger.warning("research pass 块输出为空（file=%s）", file_id)
                    continue
                raw_items = _parse_json_array(text)
            except Exception as e:  # noqa: BLE001 ——单块失败只计数
                stats["errors"] += 1
                logger.warning("research pass 块失败（file=%s）: %s", file_id, e)
                continue
            for raw in raw_items:
                page = _clean_page(raw, conversation, opts["confidence_threshold"])
                if page is None:
                    stats["dropped"] += 1
                    continue
                stats["candidates"] += 1
                collected.append(page)

        # 页内去重 → 单文件上限 → 库内去重（三层）
        pages = _dedupe_in_page(collected)
        if len(pages) > opts["max_pages"]:
            stats["dropped"] += len(pages) - opts["max_pages"]
            pages = pages[: opts["max_pages"]]

        for index, page in enumerate(pages, start=1):
            try:
                target = _find_existing_page(wiki_conn, cfg, client, page)
                if target is not None:
                    _append_to_page(wiki_conn, file_id, page, target, agent_tag)
                    stats["merged"] += 1
                else:
                    _write_new_page(wiki_conn, file_id, index, page, agent_tag)
                    stats["pages"] += 1
            except Exception as e:  # noqa: BLE001 ——单页失败不影响其余
                stats["errors"] += 1
                logger.warning(
                    "research pass 落库失败（file=%s title=%s）: %s",
                    file_id, page.get("title"), e,
                )
        try:
            wiki_conn.commit()
        except Exception:  # noqa: BLE001
            pass
        logger.info(
            "research pass 完成 file=%s：候选 %d / 新建 %d / 合并 %d / 丢弃 %d / 失败 %d",
            file_id, stats["candidates"], stats["pages"], stats["merged"],
            stats["dropped"], stats["errors"],
        )
    except Exception as e:  # noqa: BLE001 ——整体旁路
        stats["errors"] += 1
        logger.warning("research pass 整体失败（不影响提炼）file=%s: %s", file_id, e)
    finally:
        try:
            from sgme.data import db as db_mod

            db_mod.close(wiki_conn)
        except Exception:  # noqa: BLE001
            pass
        if run_id is not None:
            try:
                from sgme.data.refine_dao import RefineRunRecorder

                status = "ok"
                if stats["errors"] and stats["errors"] >= max(1, stats["chunks"]) and not stats["candidates"]:
                    status = "error"
                RefineRunRecorder.finish(
                    mem_conn, run_id,
                    memories_count=stats["pages"] + stats["merged"],
                    action_counts={"research_pass": {
                        "candidates": stats["candidates"],
                        "pages": stats["pages"],
                        "merged": stats["merged"],
                        "dropped": stats["dropped"],
                    }},
                    status=status,
                    error=("research_pass_failed" if status == "error" else None),
                    usage=(usage_total or None),
                    provider=(provider_name if provider_name != "pending" else "none"),
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("research pass refine_runs.finish 失败（不阻塞）: %s", e)

    return stats
