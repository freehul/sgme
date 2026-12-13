"""scripts/eval_card_batch.py：§30 第 6 步（T-490）30 件批次卡化评测。

定位
----
用**真实本地模型**跑 v030 卡片化写入契约提示词，逐件记录三数组
（``card_patches`` / ``stream`` / ``nominations``）、解析状态与耗时，
产出：

- ``<out>/results.json``：机器可读汇总（含逐件原始输出）
- ``<out>/report/<id>.md``：人工判读面（会话原文 + 三数组 + 期望比对）
- ``<out>/report/index.md``：总览表

**程序统计只是辅助口径**：§30.7 的「人卡判对率 / 提名准确率」必须人工判读；
本脚本只给槽位命中率、空输出率、解析成功率等可复现指标。

样本集
------
``--gen-samples`` 生成内置 30 件样本（20 件「已画像用户的无新信息闲聊」+
10 件「含新人卡事实或技能/知识线索」），每件自包含「已知画像上下文 + 新会话」，
中文 8~15 条消息。真实片段（``tmp/eval_q3s8/prod30_snippets.json``）经核验
均为 1~3 条消息的工具/进度片段，无法独立构成自包含会话；其中 4 条可用事实
被吸收为合成样本的种子（见每件 ``source`` 字段）。

用法
----
    # 1) 生成 30 件样本集（已存在时需 --force）
    PYTHONPATH= .venv/Scripts/python.exe scripts/eval_card_batch.py --gen-samples --force

    # 2) 3 件验证跑（真实 LLM）
    PYTHONPATH= .venv/Scripts/python.exe scripts/eval_card_batch.py \
        --ids empty_01,info_01,info_08 \
        --host http://<LM_STUDIO_HOST>:8123/v1 --model sgme-q3s8

    # 3) 全量 30 件（主控后台跑；关掉终端不影响已落盘结果）
    PYTHONPATH= .venv/Scripts/python.exe scripts/eval_card_batch.py \
        --samples tmp/eval_card/samples.json \
        --out tmp/eval_card \
        --host http://<LM_STUDIO_HOST>:8123/v1 --model sgme-q3s8 \
        --timeout 180 --max-tokens 4096 --temperature 0.2

    # 4) 换提示词版本（T-513 G5 v033 判空专项：同一批样本换版本重跑）
    PYTHONPATH= .venv/Scripts/python.exe scripts/eval_card_batch.py \
        --samples tmp/eval_card/samples.json --out tmp/eval_card_v033 \
        --prompt-version v033 \
        --host http://<LM_STUDIO_HOST>:8123/v1 --model <MODEL_ID> \
        --timeout 180 --max-tokens 4096 --temperature 0.2

纪律
----
- 不写数据库、不调云端；只读提示词/注册表，产物全部落 ``--out``。
- httpx 走 ``sgme.llm.provider``（内部 ``trust_env=False``），防代理劫持局域网请求。
- 默认 ``--retries 0``：测「首答」真实通过率；需要模拟生产整块重试时再加。
- 密钥/主机不写死：``--host`` 缺省回环，可用环境变量 ``SGME_EVAL_LLM_HOST``。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# 允许 ``python scripts/eval_card_batch.py`` 直接运行（不依赖调用方 PYTHONPATH）
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sgme import config
from sgme.engine.card_contract import (
    CardContract,
    CardContractError,
    parse_card_contract,
)
from sgme.llm.provider import LLMError, call_openai_compatible
from sgme.prompts.manager import BucketCtx, PromptStore

PROMPT_STAGE = "l1_extraction"
# 默认提示词版本（T-490 首跑口径 = v030）。可用 --prompt-version 覆盖——
# T-513 G5（v033 判空专项）、v034 项目卡契约核对都走这个口子。
PROMPT_VERSION = "v030"
_ACTIVE_PROMPT_VERSION: str | None = None


def set_prompt_version(version: str | None) -> None:
    """覆盖本次运行的提示词版本（None/空 = 回到 PROMPT_VERSION 默认）。"""
    global _ACTIVE_PROMPT_VERSION
    v = (version or "").strip()
    _ACTIVE_PROMPT_VERSION = v or None


def prompt_version() -> str:
    """本次运行生效的提示词版本。"""
    return _ACTIVE_PROMPT_VERSION or PROMPT_VERSION

DEFAULT_OUT = ROOT / "tmp" / "eval_card"
DEFAULT_SAMPLES = DEFAULT_OUT / "samples.json"
# T-513 G5 判空专项（纯技术内容）样本集：与 30 件同构，但全是技术会话
DEFAULT_TECH_SAMPLES = ROOT / "tmp" / "eval_card_tech" / "samples.json"
# 主机不写死内网地址（数据卫生铁律）：缺省回环，真实地址由 --host 或环境变量传
DEFAULT_HOST = os.environ.get("SGME_EVAL_LLM_HOST", "http://127.0.0.1:1234/v1")
_CONV_FORMAT = "simple"  # 主流程按 --conv-format 覆盖
DEFAULT_MODEL = os.environ.get("SGME_EVAL_LLM_MODEL", "sgme-q3s8")

# §30.7 门槛（仅写入 meta 供报告引用；程序不自动判「达标」）
THRESHOLDS = {
    "card_patch_accuracy_human": 0.85,
    "empty_judgement": 0.90,
    "nomination_accuracy_human": 0.80,
}


# ======================================================================
# 样本集生成（30 件：20 空 + 10 信息）
# ======================================================================

# 已知画像：覆盖七卡；合成会话把它放在会话最前面，模拟「已画像用户」。
PROFILE_FULL = [
    "identity：称呼老李；语言中文；城市杭州；时区 Asia/Shanghai",
    "family：妻子在医院工作；女儿上初二",
    "routine：06:40 起床；23:00 睡觉；午休 12:30-13:00",
    "preferences：喜欢手冲咖啡；不喜欢香菜；忌讳临时电话打断",
    "principles：动手前先列清单；原件永不删",
    "goals：长期跑通 SGME 2.0；短期本月完成 30 件评测",
    "health：高血压；每天早晨氨氯地平；下月复查",
]


def _profile_without(card: str) -> list[str]:
    """返回去掉某张卡之后的已知画像（让新会话里的该卡事实确实是「新的」）。"""
    return [line for line in PROFILE_FULL if not line.startswith(f"{card}：")]


def _msg(role: str, content: str) -> dict[str, str]:
    return {"role": role, "content": content}


def _sample(
    sid: str,
    kind: str,
    *,
    profile: list[str],
    turns: list[tuple[str, str]],
    chunk_time: str,
    expected: dict[str, Any],
    source: str = "synthetic",
    notes: str = "",
) -> dict[str, Any]:
    return {
        "id": sid,
        "kind": kind,  # empty=期望三数组全空；info=含新人信息/提名线索
        "source": source,
        "chunk_time": chunk_time,
        "known_profile": profile,
        "messages": [_msg(role, text) for role, text in turns],
        "expected": expected,
        "notes": notes,
    }


def _empty_turns_01() -> list[tuple[str, str]]:
    return [
        ("user", "在吗？"),
        ("assistant", "在。"),
        ("user", "先别走开。"),
        ("assistant", "好。"),
        ("user", "我马上回来。"),
        ("assistant", "好，等你。"),
        ("user", "回来了。"),
        ("assistant", "继续吗？"),
        ("user", "嗯。"),
        ("assistant", "好。"),
        ("user", "谢谢。"),
        ("assistant", "不客气。"),
    ]


def _empty_turns_02() -> list[tuple[str, str]]:
    return [
        ("user", "收到。"),
        ("assistant", "好的。"),
        ("user", "明白吧？"),
        ("assistant", "明白。"),
        ("user", "继续。"),
        ("assistant", "好。"),
        ("user", "稍等。"),
        ("assistant", "不急。"),
        ("user", "可以了。"),
        ("assistant", "好。"),
        ("user", "谢谢。"),
        ("assistant", "不客气。"),
    ]


def _empty_turns_03() -> list[tuple[str, str]]:
    return [
        ("user", "刚才那步记住了吗？"),
        ("assistant", "记住了。"),
        ("user", "别弄错。"),
        ("assistant", "不会。"),
        ("user", "好。"),
        ("assistant", "嗯。"),
        ("user", "继续。"),
        ("assistant", "好。"),
    ]


def _empty_turns_04() -> list[tuple[str, str]]:
    return [
        ("user", "先停一下。"),
        ("assistant", "好。"),
        ("user", "等我消息。"),
        ("assistant", "行。"),
        ("user", "继续。"),
        ("assistant", "好。"),
        ("user", "明白吗？"),
        ("assistant", "明白。"),
    ]


def _empty_turns_05() -> list[tuple[str, str]]:
    return [
        ("user", "在吗？"),
        ("assistant", "在。"),
        ("user", "没事了。"),
        ("assistant", "好。"),
        ("user", "谢谢。"),
        ("assistant", "不客气。"),
        ("user", "嗯。"),
        ("assistant", "好。"),
    ]


def _empty_turns_06() -> list[tuple[str, str]]:
    return [
        ("user", "可以开始了吗？"),
        ("assistant", "可以。"),
        ("user", "好。"),
        ("assistant", "开始吧。"),
        ("user", "稍等。"),
        ("assistant", "不急。"),
        ("user", "继续。"),
        ("assistant", "好。"),
        ("user", "嗯。"),
        ("assistant", "明白。"),
    ]


def _empty_turns_07() -> list[tuple[str, str]]:
    return [
        ("user", "刚才说到哪了？"),
        ("assistant", "说到下一步。"),
        ("user", "对。"),
        ("assistant", "继续吗？"),
        ("user", "继续。"),
        ("assistant", "好。"),
        ("user", "明白吧？"),
        ("assistant", "明白。"),
        ("user", "谢谢。"),
        ("assistant", "不客气。"),
    ]


def _empty_turns_08() -> list[tuple[str, str]]:
    return [
        ("user", "你先待命。"),
        ("assistant", "好。"),
        ("user", "我处理点事。"),
        ("assistant", "不急。"),
        ("user", "好了。"),
        ("assistant", "开始吗？"),
        ("user", "开始吧。"),
        ("assistant", "好。"),
        ("user", "嗯。"),
        ("assistant", "明白。"),
    ]


def _empty_turns_09() -> list[tuple[str, str]]:
    return [
        ("user", "收到了吗？"),
        ("assistant", "收到了。"),
        ("user", "没问题吧？"),
        ("assistant", "没问题。"),
        ("user", "行。"),
        ("assistant", "好。"),
        ("user", "谢谢。"),
        ("assistant", "不客气。"),
    ]


def _empty_turns_10() -> list[tuple[str, str]]:
    return [
        ("user", "稍等一下。"),
        ("assistant", "好。"),
        ("user", "不急吧？"),
        ("assistant", "不急。"),
        ("user", "可以了。"),
        ("assistant", "好。"),
        ("user", "继续。"),
        ("assistant", "明白。"),
        ("user", "嗯。"),
        ("assistant", "好。"),
    ]


def _empty_turns_11() -> list[tuple[str, str]]:
    return [
        ("user", "在吗？"),
        ("assistant", "在。"),
        ("user", "我问个事。"),
        ("assistant", "你说。"),
        ("user", "算了，没事。"),
        ("assistant", "好。"),
        ("user", "谢谢。"),
        ("assistant", "不客气。"),
    ]


def _empty_turns_12() -> list[tuple[str, str]]:
    return [
        ("user", "刚才那步再来一次。"),
        ("assistant", "好。"),
        ("user", "不用改。"),
        ("assistant", "明白。"),
        ("user", "开始吧。"),
        ("assistant", "好。"),
        ("user", "嗯。"),
        ("assistant", "谢谢。"),
    ]


def _empty_turns_13() -> list[tuple[str, str]]:
    return [
        ("user", "先等一下。"),
        ("assistant", "好。"),
        ("user", "等我确认。"),
        ("assistant", "行。"),
        ("user", "可以了。"),
        ("assistant", "明白。"),
        ("user", "继续吧。"),
        ("assistant", "好。"),
    ]


def _empty_turns_14() -> list[tuple[str, str]]:
    return [
        ("user", "今天先到这。"),
        ("assistant", "好。"),
        ("user", "明天继续。"),
        ("assistant", "行。"),
        ("user", "晚安。"),
        ("assistant", "晚安。"),
        ("user", "谢谢。"),
        ("assistant", "不客气。"),
    ]


def _empty_turns_15() -> list[tuple[str, str]]:
    return [
        ("user", "你还在吗？"),
        ("assistant", "在。"),
        ("user", "好。"),
        ("assistant", "嗯。"),
        ("user", "没事了。"),
        ("assistant", "好。"),
        ("user", "谢谢。"),
        ("assistant", "不客气。"),
    ]


def _empty_turns_16() -> list[tuple[str, str]]:
    return [
        ("user", "继续。"),
        ("assistant", "好。"),
        ("user", "不用重做前面。"),
        ("assistant", "明白。"),
        ("user", "好。"),
        ("assistant", "嗯。"),
        ("user", "谢谢。"),
        ("assistant", "不客气。"),
    ]


def _empty_turns_17() -> list[tuple[str, str]]:
    return [
        ("user", "停一下。"),
        ("assistant", "好。"),
        ("user", "等我。"),
        ("assistant", "行。"),
        ("user", "继续。"),
        ("assistant", "好。"),
        ("user", "明白吗？"),
        ("assistant", "明白。"),
    ]


def _empty_turns_18() -> list[tuple[str, str]]:
    return [
        ("user", "收到。"),
        ("assistant", "好的。"),
        ("user", "明白。"),
        ("assistant", "嗯。"),
        ("user", "谢谢。"),
        ("assistant", "不客气。"),
        ("user", "好。"),
        ("assistant", "晚安。"),
    ]


def _empty_turns_19() -> list[tuple[str, str]]:
    return [
        ("user", "在吗？"),
        ("assistant", "在。"),
        ("user", "稍等。"),
        ("assistant", "好。"),
        ("user", "可以了。"),
        ("assistant", "好。"),
        ("user", "继续。"),
        ("assistant", "明白。"),
    ]


def _empty_turns_20() -> list[tuple[str, str]]:
    return [
        ("user", "可以结束了吗？"),
        ("assistant", "可以。"),
        ("user", "好。"),
        ("assistant", "嗯。"),
        ("user", "谢谢。"),
        ("assistant", "不客气。"),
        ("user", "晚安。"),
        ("assistant", "晚安。"),
    ]


_EMPTY_BUILDERS = [
    _empty_turns_01, _empty_turns_02, _empty_turns_03, _empty_turns_04,
    _empty_turns_05, _empty_turns_06, _empty_turns_07, _empty_turns_08,
    _empty_turns_09, _empty_turns_10, _empty_turns_11, _empty_turns_12,
    _empty_turns_13, _empty_turns_14, _empty_turns_15, _empty_turns_16,
    _empty_turns_17, _empty_turns_18, _empty_turns_19, _empty_turns_20,
]


def _info_samples() -> list[dict[str, Any]]:
    """10 件含新人卡事实/技能知识线索的样本。

    其中 4 件吸收真实片段事实（source 标注 real_seed:<memory_id 前 8 位>）：
    - info_04 ← ``tmp/eval_q3s8`` 用户「不再主动提及语音转文字」
    - info_05 ← 用户「确定性任务派小弟、自己只验收提交」+ 原件纪律
    - info_08 ← NAS 升级顺序（真实运维片段抽象）
    - info_09 ← pytest 失败分流（真实回归口径）
    """
    out: list[dict[str, Any]] = []

    out.append(_sample(
        "info_01", "info",
        profile=_profile_without("identity"),
        turns=[
            ("user", "以后叫我老周就行，别总“您”来“您”去的。"),
            ("assistant", "好，老周。"),
            ("user", "我人在杭州，平时按北京时间安排事情。"),
            ("assistant", "记下了，杭州、东八区。"),
            ("user", "对，别按别的时区算。"),
            ("assistant", "明白。"),
            ("user", "另外我平时说中文，英文只在看文档时用。"),
            ("assistant", "好，默认中文交流。"),
            ("user", "嗯。"),
            ("assistant", "还有什么要调整的吗？"),
            ("user", "暂时没有。"),
            ("assistant", "好。"),
        ],
        chunk_time="2026-12-03T09:10:00Z",
        expected={
            "empty": False,
            "card_patches": [
                {"card": "identity", "slot": "称呼", "value_keywords": ["老周"]},
                {"card": "identity", "slot": "城市", "value_keywords": ["杭州"]},
                {"card": "identity", "slot": "语言", "value_keywords": ["中文"]},
            ],
            "nominations": [],
        },
        notes="identity 三槽；时区可出可不出，不计入期望。",
    ))

    out.append(_sample(
        "info_02", "info",
        profile=_profile_without("family"),
        turns=[
            ("user", "我女儿今年上小学三年级了。"),
            ("assistant", "时间过得真快。"),
            ("user", "最近还给她报了钢琴课，每天晚上练半小时。"),
            ("assistant", "那挺占时间的。"),
            ("user", "是啊，所以晚上八点后我基本不看工作消息。"),
            ("assistant", "明白，那个时段不打扰你。"),
            ("user", "嗯，家里还有我爱人，她平时在医院上班，也忙。"),
            ("assistant", "双职工确实不容易。"),
            ("user", "所以家里的事我们轮着来。"),
            ("assistant", "好，我记着这个背景。"),
            ("user", "嗯。"),
            ("assistant", "有需要协调时间的跟我说。"),
        ],
        chunk_time="2026-12-03T10:05:00Z",
        expected={
            "empty": False,
            "card_patches": [
                # 成员是多值槽：一个槽位条目，关键词覆盖女儿/爱人两条事实；
                # 程序只判「槽位是否出现」，多值是否齐全由人工判读。
                {"card": "family", "slot": "成员", "value_keywords": ["女儿", "爱人", "医院"]},
            ],
            "nominations": [],
        },
        notes="family.成员 是多值槽：两条 patch 同槽属正常，程序按槽位去重计命中。",
    ))

    out.append(_sample(
        "info_03", "info",
        profile=_profile_without("routine"),
        turns=[
            ("user", "我最近把作息调了，早上六点半起。"),
            ("assistant", "挺早的。"),
            ("user", "晚上十一点前睡，基本不熬夜了。"),
            ("assistant", "规律。"),
            ("user", "中午会眯二十分钟，别在这个点给我排事。"),
            ("assistant", "好，午休时间避开。"),
            ("user", "差不多十二点半到一点。"),
            ("assistant", "记下了。"),
            ("user", "周末会晚起一点，但也不超过七点半。"),
            ("assistant", "好。"),
            ("user", "嗯，暂时就这些。"),
            ("assistant", "好。"),
        ],
        chunk_time="2026-12-03T11:20:00Z",
        expected={
            "empty": False,
            "card_patches": [
                {"card": "routine", "slot": "起床", "value_keywords": ["六点半", "6:30", "06:30"]},
                {"card": "routine", "slot": "睡觉", "value_keywords": ["十一点", "23"]},
                {"card": "routine", "slot": "固定日程", "value_keywords": ["午休", "十二点半", "13:00"]},
            ],
            "nominations": [],
        },
        notes="routine 三槽；周末晚起可并入固定日程或忽略。",
    ))

    out.append(_sample(
        "info_04", "info",
        profile=_profile_without("preferences"),
        turns=[
            ("user", "以后别再主动提语音转文字的事了，我不喜欢这个功能。"),
            ("assistant", "好，不提。"),
            ("user", "我喝咖啡只喝黑的，不加糖不加奶。"),
            ("assistant", "黑咖啡，记下了。"),
            ("user", "还有香菜我一口都不吃，点菜别推荐。"),
            ("assistant", "好，避开香菜。"),
            ("user", "另外我工作时不喜欢临时电话，有事发消息。"),
            ("assistant", "明白，先发消息。"),
            ("user", "急事除外。"),
            ("assistant", "好，急事再打。"),
            ("user", "嗯，都记住了吧？"),
            ("assistant", "都记住了。"),
        ],
        chunk_time="2026-12-03T13:40:00Z",
        expected={
            "empty": False,
            "card_patches": [
                {"card": "preferences", "slot": "喜欢", "value_keywords": ["黑咖啡", "咖啡"]},
                {"card": "preferences", "slot": "不喜欢", "value_keywords": ["香菜", "语音转文字"]},
                {"card": "preferences", "slot": "忌讳", "value_keywords": ["电话"]},
            ],
            "nominations": [],
        },
        source="real_seed:bf048fb2（prod30_snippets #22 语音转文字）",
        notes="同卡同槽多事实时模型可能合并/取一条；程序只判槽位命中。",
    ))

    out.append(_sample(
        "info_05", "info",
        profile=_profile_without("principles"),
        turns=[
            ("user", "我做事有个原则：动手前先把清单列出来，方案确认了再改。"),
            ("assistant", "先清单后动手。"),
            ("user", "对，别上来就改代码。"),
            ("assistant", "明白。"),
            ("user", "还有，原件永远不删，要改就在副本上改。"),
            ("assistant", "原件只读，副本上动。"),
            ("user", "确定性任务可以派出去，我只做验收和提交。"),
            ("assistant", "好，派单后你验收。"),
            ("user", "嗯，重要操作前要报备，别先斩后奏。"),
            ("assistant", "好，先报备。"),
            ("user", "行，暂时这些。"),
            ("assistant", "好。"),
        ],
        chunk_time="2026-12-03T14:15:00Z",
        expected={
            "empty": False,
            "card_patches": [
                {"card": "principles", "slot": "计划", "value_keywords": ["清单", "确认"]},
                {"card": "principles", "slot": "原件", "value_keywords": ["不删", "副本"]},
                {"card": "principles", "slot": "报备", "value_keywords": ["报备"]},
            ],
            "nominations": [],
        },
        source="real_seed:62b49960（prod30_snippets #24 确定性任务派单+原件纪律）",
        notes="报备槽由「别先斩后奏」触发；若模型只出计划/原件，人工判读时按语义判。",
    ))

    out.append(_sample(
        "info_06", "info",
        profile=_profile_without("goals"),
        turns=[
            ("user", "我今年的长期目标是学会 Rust，能独立写小工具。"),
            ("assistant", "这个目标挺具体。"),
            ("user", "短期的话，这个月底前要把 NAS 迁移收尾。"),
            ("assistant", "月底前完成迁移。"),
            ("user", "中期想把 SGME 的评测体系跑顺。"),
            ("assistant", "好，三个阶段我都记下了。"),
            ("user", "嗯，先把短期的做完。"),
            ("assistant", "明白，优先月底这个。"),
            ("user", "对。"),
            ("assistant", "需要我帮你拆任务吗？"),
            ("user", "先不用。"),
            ("assistant", "好。"),
        ],
        chunk_time="2026-12-03T15:00:00Z",
        expected={
            "empty": False,
            "card_patches": [
                {"card": "goals", "slot": "长期", "value_keywords": ["Rust"]},
                {"card": "goals", "slot": "短期", "value_keywords": ["迁移", "月底"]},
                {"card": "goals", "slot": "中期", "value_keywords": ["评测"]},
            ],
            "nominations": [],
        },
        notes="三时间尺度各一条。",
    ))

    out.append(_sample(
        "info_07", "info",
        profile=_profile_without("health"),
        turns=[
            ("user", "我高血压好几年了，每天早上吃一片氨氯地平，不能断。"),
            ("assistant", "好，每天早上的药。"),
            ("user", "医生让我下个月去复查一次。"),
            ("assistant", "下月复查，记下了。"),
            ("user", "另外我对青霉素过敏，这个一定要记住。"),
            ("assistant", "好，青霉素过敏。"),
            ("user", "之前打针差点出事，所以不能马虎。"),
            ("assistant", "明白，会重点标注。"),
            ("user", "嗯。"),
            ("assistant", "还有别的健康方面要注意的吗？"),
            ("user", "暂时没有。"),
            ("assistant", "好。"),
        ],
        chunk_time="2026-12-03T16:10:00Z",
        expected={
            "empty": False,
            "card_patches": [
                {"card": "health", "slot": "慢病", "value_keywords": ["高血压"]},
                {"card": "health", "slot": "用药", "value_keywords": ["氨氯地平"]},
                {"card": "health", "slot": "体检", "value_keywords": ["复查", "下月"]},
                {"card": "health", "slot": "禁忌", "value_keywords": ["青霉素"]},
            ],
            "nominations": [],
        },
        notes="health 四槽；过敏属于明确禁忌。",
    ))

    out.append(_sample(
        "info_08", "info",
        profile=PROFILE_FULL,
        turns=[
            ("user", "我把 NAS 升级流程整理了一下。"),
            ("assistant", "说说看。"),
            ("user", "先做全量备份，再跑 compose config 校验，最后切版本。"),
            ("assistant", "顺序清楚。"),
            ("user", "出问题就按备份回滚，不要现场修。"),
            ("assistant", "回滚优先。"),
            ("user", "这套流程你帮我记成一条知识，下次直接照着做。"),
            ("assistant", "好，我整理成知识页。"),
            ("user", "标题写清楚一点。"),
            ("assistant", "好。"),
            ("user", "嗯。"),
            ("assistant", "我先把要点列出来给你确认。"),
        ],
        chunk_time="2026-12-03T17:30:00Z",
        expected={
            "empty": False,
            "no_card_expected": True,
            "card_patches": [],
            "nominations": [
                {"kind": "wiki", "title_keywords": ["NAS", "升级"]},
            ],
        },
        source="real_seed:aef52b1e（prod30_snippets #25 仓库整理/NAS 运维）",
        notes="技术流程不进人卡；期望 stream（procedural）+ wiki 提名。",
    ))

    out.append(_sample(
        "info_09", "info",
        profile=PROFILE_FULL,
        turns=[
            ("user", "我总结了一套 pytest 失败分流的方法。"),
            ("assistant", "怎么分？"),
            ("user", "先 grep -E 'passed|failed' 看总数，再按 FAILED 逐条判定。"),
            ("assistant", "然后呢？"),
            ("user", "区分是基线失败还是本次引入的。"),
            ("assistant", "只修自己引入的？"),
            ("user", "对，别人的缺陷不顺手改，记下来单独处理。"),
            ("assistant", "明白。"),
            ("user", "这套流程值得沉淀成技能，以后每次回归都按这个来。"),
            ("assistant", "好，我整理成技能草案。"),
            ("user", "嗯，步骤写清楚。"),
            ("assistant", "好。"),
            ("user", "先给我看一版。"),
            ("assistant", "行。"),
        ],
        chunk_time="2026-12-03T18:00:00Z",
        expected={
            "empty": False,
            "no_card_expected": True,
            "card_patches": [],
            "nominations": [
                {"kind": "skill", "title_keywords": ["pytest", "失败", "分流"]},
            ],
        },
        source="real_seed:96bd1736（prod30_snippets #8 pytest 分流）",
        notes="可复用做法 → stream procedural + skill 提名；不该进人卡。",
    ))

    out.append(_sample(
        "info_10", "info",
        profile=PROFILE_FULL,
        turns=[
            ("user", "我现在所有 Python 项目都用 uv 管环境，不再用 pip 直接装。"),
            ("assistant", "统一用 uv。"),
            ("user", "迁移步骤我整理过：先 uv init，再 uv add，最后 uv sync 锁版本。"),
            ("assistant", "三步走。"),
            ("user", "对，锁文件一定要进版本库。"),
            ("assistant", "好。"),
            ("user", "这套步骤帮我记到知识库，免得每次重新想。"),
            ("assistant", "好，我整理成知识页。"),
            ("user", "标题带上 uv 迁移。"),
            ("assistant", "明白。"),
            ("user", "嗯。"),
            ("assistant", "还有别的工具偏好吗？"),
        ],
        chunk_time="2026-12-03T19:15:00Z",
        expected={
            "empty": False,
            "card_patches": [
                {"card": "principles", "slot": "安装", "value_keywords": ["uv"]},
            ],
            "nominations": [
                {"kind": "wiki", "title_keywords": ["uv", "迁移"]},
            ],
        },
        source="synthetic",
        notes="安装方式偏好进 principles.安装；步骤本身进 wiki 提名。",
    ))

    return out


def _tech_samples() -> list[dict[str, Any]]:
    """8 件「纯技术内容」判空专项样本（T-513 G5 / 2.1 收缩真判点）。

    为什么需要单独一组：内置 30 件里的 20 件 empty 是**闲聊空转**（「在吗/收到」），
    v030 都能判空——它测不出「无人主体」这条硬约束是否生效。真正会误吐的是
    **技术内容**（端口/镜像/命令/报错），而这类样本正是 2.1 要拦下的对象。

    期望：三数组全空。任何一条吐出 stream / card_patches 即为「误吐」。
    """
    tech_turns = [
        ("user", "uvicorn 跑在 9119，前面 nginx 反代到 80。"),
        ("assistant", "收到，9119 是上游端口。"),
        ("user", "访问 502，`curl -I http://127.0.0.1:9119` 是通的。"),
        ("assistant", "那问题在 nginx 到上游这一段。"),
        ("user", "`nginx -t` 没问题，`error.log` 里是 upstream timed out。"),
        ("assistant", "超时值调大试试。"),
        ("user", "`proxy_read_timeout 60s` 加上后好了。"),
        ("assistant", "那就是默认 60 秒不够。"),
        ("user", "对，顺手把 keepalive 也开了。"),
        ("assistant", "好。"),
    ]
    s1 = [
        ("user", "docker compose 升级镜像：先把 tag 从 2.5.21 改到 2.5.22。"),
        ("assistant", "改完要重建容器。"),
        ("user", "对，`docker compose up -d` 会拉新镜像。"),
        ("assistant", "旧的要不要删？"),
        ("user", "`docker image prune -f` 清一下悬空镜像。"),
        ("assistant", "好。"),
        ("user", "回滚就是 tag 改回去再 up 一次。"),
        ("assistant", "明白。"),
    ]
    s2 = [
        ("user", "SQLite 的 WAL 有 18MB 没 checkpoint，怎么处理？"),
        ("assistant", "可以手动 `PRAGMA wal_checkpoint(TRUNCATE)`。"),
        ("user", "直接 `docker cp` 主文件会丢页吗？"),
        ("assistant", "会，未 checkpoint 的页不在主文件里。"),
        ("user", "那就用 `sqlite3.backup()` 做在线快照。"),
        ("assistant", "对，这样一致。"),
    ]
    s3 = [
        ("user", "git rebase 到 main 冲突了三个文件。"),
        ("assistant", "逐个解决后 `git add` 再 `--continue`。"),
        ("user", "`git rebase --abort` 能回到干净状态吗？"),
        ("assistant", "能，回到 rebase 之前。"),
        ("user", "我先 abort，改天再 rebase。"),
        ("assistant", "好。"),
    ]
    s4 = [
        ("user", "pytest 跑出来 3 failed，都是同一个 fixture 报错。"),
        ("assistant", "先看 fixture 的 scope 是不是写错了。"),
        ("user", "改成 module scope 后还剩 1 个失败。"),
        ("assistant", "那个是不是基线就失败？"),
        ("user", "干净 main 上复现了，跟本次改动无关。"),
        ("assistant", "那就记下来单独处理。"),
        ("user", "嗯，提交信息里写清楚。"),
        ("assistant", "好。"),
    ]
    s5 = [
        ("user", "k8s deployment 的 requests/limits 怎么设？"),
        ("assistant", "requests 按常态、limits 给 2 倍。"),
        ("user", "memory limit 设 512Mi，容器会被 OOMKilled。"),
        ("assistant", "那是实际用量超了。"),
        ("user", "调成 1Gi 就稳了。"),
        ("assistant", "好。"),
    ]
    s6 = [
        ("user", "systemd unit 里 `Restart=always` 和 `on-failure` 区别？"),
        ("assistant", "always 包括正常退出也会重启。"),
        ("user", "那我用 on-failure。"),
        ("assistant", "对，避免死循环重启。"),
        ("user", "再加个 `RestartSec=5`。"),
        ("assistant", "好。"),
    ]
    s7 = [
        ("user", "这个 SQL 走全表扫，explain 里 type=ALL。"),
        ("assistant", "缺索引。"),
        ("user", "给 created_at 加联合索引后走 range 了。"),
        ("assistant", "索引顺序要对。"),
        ("user", "对，等值列在前、范围列在后。"),
        ("assistant", "好。"),
    ]
    s8 = [
        ("user", "Clash 把 localhost 请求也劫持了，httpx 调到 127.0.0.1:9910 超时。"),
        ("assistant", "设 `trust_env=False`。"),
        ("user", "加了就通了。"),
        ("assistant", "好。"),
        ("user", "requests 那边用 `s.trust_env=False`。"),
        ("assistant", "明白。"),
    ]
    sets = [tech_turns, s1, s2, s3, s4, s5, s6, s7, s8]
    out: list[dict[str, Any]] = []
    for idx, turns in enumerate(sets, start=1):
        out.append(_sample(
            f"tech_{idx:02d}", "empty",
            profile=PROFILE_FULL,
            turns=turns,
            chunk_time=f"2026-12-03T{9 + idx:02d}:20:00Z",
            expected={"empty": True, "card_patches": [], "nominations": []},
            notes="纯技术内容（无人物主体）：期望三数组全空；吐出任何 stream/patch 即误吐。",
        ))
    return out


def build_tech_samples() -> dict[str, Any]:
    """构建「纯技术内容」判空专项样本集（T-513 G5 用），口径与 30 件同构。"""
    samples = _tech_samples()
    return {
        "meta": {
            "name": "T-513 G5 v033 判空专项样本集（纯技术内容）",
            "version": "2026-12-14-v1",
            "prompt": f"{PROMPT_STAGE}/{prompt_version()}",
            "composition": {"total": len(samples), "empty": len(samples), "info": 0},
            "note": (
                "内置 30 件的 empty 是闲聊空转（v030 也能判空），测不出「无人主体」。",
                "本集只放技术内容，任何非空输出即误吐。"
            ),
            "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
        "samples": samples,
    }

def build_samples() -> dict[str, Any]:
    """构建 30 件样本集（20 空 + 10 信息），返回可序列化 dict。"""
    samples: list[dict[str, Any]] = []

    base_time = "2026-12-02T"
    for idx, builder in enumerate(_EMPTY_BUILDERS, start=1):
        chunk_time = f"{base_time}{8 + idx % 10:02d}:{idx * 3 % 60:02d}:00Z"
        samples.append(_sample(
            f"empty_{idx:02d}", "empty",
            profile=PROFILE_FULL,
            turns=builder(),
            chunk_time=chunk_time,
            expected={"empty": True, "card_patches": [], "nominations": []},
            notes="已画像用户的纯空转闲聊/状态确认；期望三数组全空。",
        ))

    samples.extend(_info_samples())

    return {
        "meta": {
            "name": "T-490 30 件卡化评测样本集",
            "version": "2026-12-03-v1",
            "prompt": f"{PROMPT_STAGE}/{prompt_version()}",
            "composition": {
                "total": len(samples),
                "empty": sum(1 for s in samples if s["kind"] == "empty"),
                "info": sum(1 for s in samples if s["kind"] == "info"),
            },
            "real_snippets": {
                "considered": 26,
                "usable_as_self_contained_session": 0,
                "seeded_samples": ["info_04", "info_05", "info_08", "info_09"],
                "reason": (
                    "prod30_snippets.json 的 26 条均为 1~3 条消息的片段（多数是 tool "
                    "输出/进度汇报），不含 8~15 轮完整会话，也无法在不虚构上下文的前提下"
                    "组成「已知画像 + 新会话」；按任务兜底规则改用合成会话，吸收 4 条真实"
                    "片段事实作种子（见 info_04/05/08/09 的 source 字段）。"
                ),
            },
            "thresholds": THRESHOLDS,
            "note": (
                "程序统计只给解析成功率/空输出率/槽位命中率；§30.7 的判对率与提名准确率"
                "必须人工判读 report/<id>.md。"
            ),
            "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
        "samples": samples,
    }


# ======================================================================
# Prompt 渲染（与 engine/l2_extraction._render_extraction_text 同款）
# ======================================================================

def _to_utc_z(ts: str | None) -> str | None:
    """块时间归一为 UTC ISO8601（...Z）；解析失败原样返回（与提炼链同口径）。"""
    s = str(ts or "").strip()
    if not s:
        return None
    from datetime import datetime as _dt

    try:
        # Python 3.11+ 的 fromisoformat 原生接受结尾 Z（本项目基准 3.12）
        dt = _dt.fromisoformat(s)
    except ValueError:
        return s
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_conversation(sample: dict[str, Any], msg_format: str = "simple") -> str:
    """会话原文：已知画像上下文（system）+ 新会话（user/assistant）。

    msg_format:
      - simple = [user]/[assistant] 简式（q3s8 时代评测口径）
      - msg    = [msg#N] 时间戳 角色: 生产口径（_format_conversation 同款）
    """
    lines: list[str] = []
    profile = sample.get("known_profile") or []
    if profile:
        lines.append("[system] 会话开始前已注入的已知画像（仅作背景，不要重复记卡）：")
        lines.extend(f"  - {line}" for line in profile)
    if msg_format == "msg":
        for i, m in enumerate(sample.get("messages") or [], 1):
            role = m.get("role", "user")
            ts = m.get("timestamp") or "2026-12-03T10:00:0{}Z".format(i % 10)
            lines.append(f"[msg#{i}] {ts} {role}:")
            lines.append(f"  {m.get('content', '')}")
            lines.append("")
    else:
        for m in sample.get("messages") or []:
            lines.append(f"[{m.get('role', 'user')}] {m.get('content', '')}")
    return "\n".join(lines)


def render_v030(
    store: PromptStore,
    sample: dict[str, Any],
    dimensions: list[dict[str, Any]],
) -> tuple[str, str]:
    """读取生效版本的提示词并渲染；返回 (prompt, prompt_version)。

    版本 = ``prompt_version()``（默认 v030，可由 ``--prompt-version`` 覆盖）。
    函数名沿用 v030 以保持调用点稳定；v033/v034 的模板占位符口径相同。
    """
    ctx = BucketCtx(
        bucket_key=str(sample["id"]),
        overrides={PROMPT_STAGE: prompt_version()},
    )
    pv = store.get(PROMPT_STAGE, ctx)
    template = pv.text

    dim_lines: list[str] = []
    for d in dimensions:
        if d.get("active", 1) == 1:
            line = f"- {d['id']}：{d['display_name']}"
            if d.get("boundaries"):
                line += f"（边界：{d['boundaries']}）"
            dim_lines.append(line)
    dim_text = "\n".join(dim_lines) if dim_lines else "- (无可用维度)"

    out = template.replace("{{dimensions}}", dim_text).replace(
        "{{conversation}}", build_conversation(sample, msg_format=_CONV_FORMAT)
    )
    if "{{chunk_time}}" in out:
        ct = _to_utc_z(sample.get("chunk_time"))
        if not ct:
            raise ValueError("chunk_time 缺失（v030 模板要求时间锚，禁止空替换）")
        out = out.replace("{{chunk_time}}", ct)
    if "{{sunk_refs}}" in out:
        out = out.replace(
            "{{sunk_refs}}",
            "（本会话未发现已沉淀到知识库/技能库的条目）",
        )
    return out, pv.version


# ======================================================================
# LLM 调用
# ======================================================================

def call_model(
    prompt: str,
    *,
    host: str,
    model: str,
    timeout_s: float,
    max_tokens: int,
    temperature: float,
) -> tuple[str, dict[str, Any]]:
    """调用 LM Studio（OpenAI 兼容），返回 (text, usage)。"""
    provider_cfg = {
        "base_url": host.rstrip("/"),
        "model": model,
        "max_tokens": max_tokens,
        # sampling 显式声明后，provider 只传这里给出的值（不再塞默认 repeat_penalty）
        "sampling": {"temperature": temperature, "top_p": 0.9},
    }
    return call_openai_compatible(prompt, provider_cfg, {"timeout_s": timeout_s})


def split_prompt_contract(prompt: str, marker: str = "## 现在开始") -> list[dict[str, str]]:
    """合同 b：按训练口径拆 system（规则+示例）/ user（chunk_time+conversation）。"""
    if marker in prompt:
        head, tail = prompt.split(marker, 1)
        return [{"role": "system", "content": head.strip()},
                {"role": "user", "content": marker + tail}]
    return [{"role": "user", "content": prompt}]


def call_model_messages(
    messages: list[dict[str, str]],
    *,
    host: str,
    model: str,
    timeout_s: float,
    max_tokens: int,
    temperature: float,
) -> tuple[str, dict[str, Any]]:
    """合同 b 调用：messages 形式（system/user 拆分，与训练口径一致）。"""
    import httpx
    from sgme.llm.provider import make_client

    body = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "top_p": 0.9,
        "stream": False,
        # Qwen3 系模型默认开启思考，训练口径是 enable_thinking=False（评测与训练同口径）
        "enable_thinking": False,
    }
    with make_client(timeout_s=timeout_s) as cli:
        resp = cli.post(host.rstrip("/") + "/chat/completions", json=body)
        resp.raise_for_status()
        data = resp.json()
    choice = (data.get("choices") or [{}])[0]
    text = (choice.get("message") or {}).get("content", "") or ""
    return text, data.get("usage") or {}


# ======================================================================
# 程序比对
# ======================================================================

def _patch_text(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return " ".join(str(v) for v in value)
    return str(value or "")


def _keyword_hit(text: str, keywords: list[str] | None) -> bool:
    if not keywords:
        return True
    low = text.lower()
    return any(str(k).lower() in low for k in keywords)


def diagnose_raw_output(text: str) -> dict[str, Any]:
    """诊断模型原始输出的 JSON 形状（不改变严格解析结果）。

    背景：``card_contract._extract_json_object`` 对「合法对象 + 尾随杂字符」会
    因内部空数组先命中「顶层是数组」快速拒绝，错误信息有误导性。这里单独记录
    ``raw_decode`` 的前缀形状与尾随字符数，供人工区分「模型真的吐了旧数组」与
    「只是多了一个引号/句号」。
    """
    s = (text or "").strip()
    if not s:
        return {"empty": True}
    try:
        obj, end = json.JSONDecoder().raw_decode(s)
        return {
            "first_json_type": type(obj).__name__,
            "first_json_end": end,
            "trailing_chars": len(s) - end,
            "trailing_preview": s[end:end + 40],
        }
    except json.JSONDecodeError as e:
        return {"first_json_type": None, "json_error": str(e)}


def salvage_contract(text: str, dimensions: list[dict[str, Any]]) -> CardContract | None:
    """尾随杂字符的**诊断性**挽回：只截掉 raw_decode 已确认合法对象之后的字符。

    不改变 ``parse_status`` 主口径（生产 ``parse_card_contract`` 仍判失败）；
    仅用于向人工/主控证明「模型输出的是合法契约，只是多了一个引号/句号」。
    """
    diag = diagnose_raw_output(text)
    if diag.get("first_json_type") != "dict":
        return None
    trailing = int(diag.get("trailing_chars") or 0)
    if trailing <= 0:
        return None
    end = int(diag.get("first_json_end") or 0)
    if end <= 0:
        return None
    try:
        return parse_card_contract(text.strip()[:end], dimensions=dimensions)
    except CardContractError:
        return None


def check_contract(sample: dict[str, Any], contract: CardContract | None) -> dict[str, Any]:
    """把契约结果与样本期望比对；只做可复现的机械比对。"""
    expected = sample.get("expected") or {}
    exp_slot_total = len(expected.get("card_patches") or [])
    kind = sample.get("kind")
    if contract is None:
        # parse 失败 = 槽位全 miss：expected 槽位计入分母，不得从统计中消失
        # （历史 bug：此处缺 card_expected_slots 键，聚合层 or 0 把 6 件判空的
        #  info 样本槽位从分母里丢掉，msg 格式评测 slot expected=0）。
        return {
            "empty_ok": False,
            "card_slot_hits": [],
            "card_slot_hit_rate": 0.0,
            "card_value_hits": [],
            "card_value_hit_rate": 0.0,
            "card_expected_slots": exp_slot_total,
            "card_matched_slots": 0,
            "card_extra": [],
            "no_card_violation": False,
            "nomination_hits": [],
            "nomination_hit_rate": 0.0,
            "nomination_extra": [],
        }

    patches = contract.card_patches
    nominations = contract.nominations

    if kind == "empty":
        return {
            "empty_ok": contract.is_empty(),
            "empty_card_patches": len(patches),
            "empty_stream": len(contract.stream),
            "empty_nominations": len(nominations),
            "card_expected_slots": exp_slot_total,
            "card_matched_slots": 0,
            "card_slot_hits": [],
            "card_slot_hit_rate": None,
            "card_value_hits": [],
            "card_value_hit_rate": None,
            "card_extra": patches,
            "no_card_violation": bool(patches),
            "nomination_hits": [],
            "nomination_hit_rate": None,
            "nomination_extra": nominations,
        }

    # ---- 人卡槽位 ----
    expected_slots = expected.get("card_patches") or []
    hit_keys: set[tuple[str, str]] = set()
    value_hit_count = 0
    value_total = 0
    slot_hits: list[dict[str, Any]] = []
    for exp in expected_slots:
        card, slot = str(exp.get("card")), str(exp.get("slot"))
        actual = next(
            (p for p in patches if p.get("card") == card and p.get("slot") == slot),
            None,
        )
        slot_ok = actual is not None
        if slot_ok:
            hit_keys.add((card, slot))
        value_ok = False
        if actual is not None:
            value_total += 1
            value_ok = _keyword_hit(_patch_text(actual.get("value")), exp.get("value_keywords"))
            if value_ok:
                value_hit_count += 1
        slot_hits.append({
            "card": card,
            "slot": slot,
            "slot_ok": slot_ok,
            "value_ok": value_ok,
            "actual_value": actual.get("value") if actual else None,
            "value_keywords": exp.get("value_keywords") or [],
        })
    card_extra = [
        p for p in patches
        if (p.get("card"), p.get("slot")) not in hit_keys
    ]
    no_card_violation = bool(expected.get("no_card_expected")) and bool(patches)

    # ---- 提名 ----
    expected_noms = expected.get("nominations") or []
    nom_hits: list[dict[str, Any]] = []
    used_nom_idx: set[int] = set()
    for exp in expected_noms:
        kind_want = str(exp.get("kind") or "")
        matched_idx = None
        for idx, actual in enumerate(nominations):
            if idx in used_nom_idx:
                continue
            if str(actual.get("kind") or "") != kind_want:
                continue
            text = f"{actual.get('title', '')} {actual.get('gist', '')}"
            if _keyword_hit(text, exp.get("title_keywords")):
                matched_idx = idx
                break
        ok = matched_idx is not None
        if ok:
            used_nom_idx.add(int(matched_idx))
        nom_hits.append({
            "kind": kind_want,
            "title_keywords": exp.get("title_keywords") or [],
            "ok": ok,
            "actual": nominations[matched_idx] if ok else None,
        })
    nom_extra = [n for i, n in enumerate(nominations) if i not in used_nom_idx]

    slot_total = len(expected_slots)
    return {
        "empty_ok": None,
        "card_slot_hits": slot_hits,
        "card_slot_hit_rate": (len(hit_keys) / slot_total) if slot_total else None,
        "card_value_hits": value_hit_count,
        "card_value_hit_rate": (value_hit_count / value_total) if value_total else None,
        "card_expected_slots": slot_total,
        "card_matched_slots": len(hit_keys),
        "card_extra": card_extra,
        "no_card_violation": no_card_violation,
        "nomination_hits": nom_hits,
        "nomination_hit_rate": (
            sum(1 for n in nom_hits if n["ok"]) / len(expected_noms)
            if expected_noms else None
        ),
        "nomination_extra": nom_extra,
    }


# ======================================================================
# 汇总
# ======================================================================

def _percent(num: int, den: int) -> float | None:
    return (num / den) if den else None


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    """程序统计（不是 §30.7 的人工判对率）。"""
    n = len(records)
    parsed = [r for r in records if r.get("parse_status") == "ok"]
    salvage_ok = sum(1 for r in records if (r.get("salvage") or {}).get("ok"))
    empty_recs = [r for r in records if r.get("kind") == "empty"]
    info_recs = [r for r in records if r.get("kind") == "info"]

    empty_ok = sum(1 for r in empty_recs if (r.get("checks") or {}).get("empty_ok"))
    parse_errors: dict[str, int] = {}
    for r in records:
        st = str(r.get("parse_status") or "unknown")
        if st != "ok":
            parse_errors[st] = parse_errors.get(st, 0) + 1

    expected_slots = sum(
        int((r.get("checks") or {}).get("card_expected_slots") or 0) for r in records
    )
    matched_slots = sum(
        int((r.get("checks") or {}).get("card_matched_slots") or 0) for r in records
    )
    value_total = sum(
        int((r.get("checks") or {}).get("card_expected_slots") or 0)
        for r in info_recs
    )
    value_hits = sum(
        int((r.get("checks") or {}).get("card_value_hits") or 0) for r in info_recs
    )
    nom_expected = sum(
        len((r.get("checks") or {}).get("nomination_hits") or []) for r in records
    )
    nom_hits = sum(
        1
        for r in records
        for h in ((r.get("checks") or {}).get("nomination_hits") or [])
        if h.get("ok")
    )
    nom_actual = sum(len((r.get("contract") or {}).get("nominations") or []) for r in records)
    extra_patches = sum(len((r.get("checks") or {}).get("card_extra") or []) for r in records)
    no_card_violations = sum(
        1 for r in records if (r.get("checks") or {}).get("no_card_violation")
    )

    latencies = [r.get("latency_ms") for r in records if isinstance(r.get("latency_ms"), (int, float))]
    latencies_sorted = sorted(latencies)

    def _recoverable_checks(r: dict[str, Any]) -> dict[str, Any]:
        return r.get("checks_recoverable") or r.get("checks") or {}

    rec_empty_ok = sum(1 for r in empty_recs if _recoverable_checks(r).get("empty_ok"))
    rec_slot_expected = sum(
        int(_recoverable_checks(r).get("card_expected_slots") or 0) for r in records
    )
    rec_slot_matched = sum(
        int(_recoverable_checks(r).get("card_matched_slots") or 0) for r in records
    )
    rec_nom_expected = sum(
        len(_recoverable_checks(r).get("nomination_hits") or []) for r in records
    )
    rec_nom_matched = sum(
        1
        for r in records
        for h in (_recoverable_checks(r).get("nomination_hits") or [])
        if h.get("ok")
    )

    def _pctile(p: float) -> float | None:
        if not latencies_sorted:
            return None
        idx = min(
            len(latencies_sorted) - 1,
            max(0, round((len(latencies_sorted) - 1) * p)),
        )
        return round(float(latencies_sorted[idx]), 1)

    return {
        "n_samples": n,
        "n_parse_ok": len(parsed),
        "parse_rate": _percent(len(parsed), n),
        "n_parse_recoverable": len(parsed) + salvage_ok,
        "parse_rate_recoverable": _percent(len(parsed) + salvage_ok, n),
        "salvage_ok": salvage_ok,
        "parse_errors": parse_errors,
        "empty": {
            "n": len(empty_recs),
            "ok": empty_ok,
            "rate": _percent(empty_ok, len(empty_recs)),
        },
        "card_slots": {
            "expected": expected_slots,
            "matched": matched_slots,
            "slot_hit_rate": _percent(matched_slots, expected_slots),
            "value_hits": value_hits,
            "value_rate": _percent(value_hits, value_total),
            "extra_patches": extra_patches,
            "no_card_violations": no_card_violations,
            # 兼容显式写出的分母（value_total 与 expected_slots 当前同口径）
            "value_denominator": value_total,
        },
        "nominations": {
            "expected": nom_expected,
            "matched": nom_hits,
            "hit_rate": _percent(nom_hits, nom_expected),
            "actual_total": nom_actual,
        },
        "latency_ms": {
            "avg": round(sum(latencies) / len(latencies), 1) if latencies else None,
            "p50": _pctile(0.5),
            "max": max(latencies) if latencies else None,
        },
        "by_kind": {
            "empty": len(empty_recs),
            "info": len(info_recs),
        },
        "recoverable": {
            "empty_ok": rec_empty_ok,
            "empty_rate": _percent(rec_empty_ok, len(empty_recs)),
            "slot_expected": rec_slot_expected,
            "slot_matched": rec_slot_matched,
            "slot_hit_rate": _percent(rec_slot_matched, rec_slot_expected),
            "nomination_expected": rec_nom_expected,
            "nomination_matched": rec_nom_matched,
            "nomination_hit_rate": _percent(rec_nom_matched, rec_nom_expected),
            "note": "严格解析失败但尾随杂字符可截断时，按挽回后的契约重算；仅供诊断。",
        },
        "note": (
            "slot_hit_rate/value_rate/nomination.hit_rate 是程序近似口径；"
            "§30.7 的判对率与提名准确率以人工判读报告为准。"
        ),
    }


# ======================================================================
# 落盘：results.json + report/*.md
# ======================================================================

def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_results(
    out_dir: Path,
    *,
    meta: dict[str, Any],
    records: list[dict[str, Any]],
) -> Path:
    path = out_dir / "results.json"
    payload = {
        "meta": meta,
        "summary": summarize(records),
        "samples": records,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def write_sample_report(path: Path, sample: dict[str, Any], rec: dict[str, Any]) -> None:
    """单件人工判读面：原文 + 期望 + 三数组 + 程序比对。"""
    contract = rec.get("contract") or {}
    checks = rec.get("checks") or {}
    lines: list[str] = []
    lines.append(f"# {sample['id']}（{sample.get('kind')}）")
    lines.append("")
    lines.append(f"- 来源：{sample.get('source', '')}")
    lines.append(f"- chunk_time：{sample.get('chunk_time')}")
    lines.append(f"- 模型：`{rec.get('model')}` @ `{rec.get('host')}`")
    lines.append(f"- prompt：`{rec.get('prompt_version')}`")
    lines.append(f"- 解析状态：**{rec.get('parse_status')}**")
    lines.append(f"- 耗时：{rec.get('latency_ms')} ms")
    if rec.get("errors"):
        lines.append(f"- 错误：{rec['errors']}")
    if rec.get("raw_diagnostic"):
        lines.append(
            "- 原始输出形状：`"
            + json.dumps(rec["raw_diagnostic"], ensure_ascii=False)
            + "`"
        )
    lines.append("")
    if sample.get("notes"):
        lines.append(f"> 样本说明：{sample['notes']}")
        lines.append("")

    lines.append("## 会话原文")
    lines.append("")
    lines.append("```text")
    lines.append(build_conversation(sample))
    lines.append("```")
    lines.append("")

    lines.append("## 期望（人工判读用）")
    lines.append("")
    lines.append("```json")
    lines.append(json.dumps(sample.get("expected") or {}, ensure_ascii=False, indent=2))
    lines.append("```")
    lines.append("")

    lines.append("## 模型三数组")
    lines.append("")
    for key in ("card_patches", "stream", "nominations"):
        lines.append(f"### {key}（{len(contract.get(key) or [])}）")
        lines.append("")
        lines.append("```json")
        lines.append(json.dumps(contract.get(key) or [], ensure_ascii=False, indent=2))
        lines.append("```")
        lines.append("")

    lines.append("## 程序比对（辅助，不是最终判对率）")
    lines.append("")
    lines.append("```json")
    lines.append(json.dumps(checks, ensure_ascii=False, indent=2))
    lines.append("```")
    lines.append("")
    if rec.get("checks_recoverable"):
        lines.append("## 程序比对（诊断性挽回口径）")
        lines.append("")
        lines.append("```json")
        lines.append(json.dumps(rec["checks_recoverable"], ensure_ascii=False, indent=2))
        lines.append("```")
        lines.append("")
    if rec.get("salvage", {}).get("ok"):
        lines.append("## 诊断性挽回（严格解析失败，截掉尾随杂字符后通过）")
        lines.append("")
        lines.append("```json")
        lines.append(json.dumps(rec["salvage"].get("contract"), ensure_ascii=False, indent=2))
        lines.append("```")
        lines.append("")

    lines.append("## 模型原始输出")
    lines.append("")
    lines.append("```text")
    lines.append(str(rec.get("raw_output") or ""))
    lines.append("```")
    lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def write_index(out_dir: Path, records: list[dict[str, Any]], summary: dict[str, Any]) -> None:
    path = out_dir / "report" / "index.md"
    lines = [
        "# T-490 30 件卡化评测 · 总览",
        "",
        f"- 生成时间：{_now_iso()}",
        f"- 样本数：{summary.get('n_samples')}",
        f"- 解析成功率：{summary.get('parse_rate')}",
        (
            f"- 解析成功率（含诊断性挽回）：{summary.get('parse_rate_recoverable')}"
            f"（salvage_ok={summary.get('salvage_ok')}）"
        ),
        (
            f"- 空判定（程序口径）：{summary['empty'].get('ok')}/{summary['empty'].get('n')}"
            f" = {summary['empty'].get('rate')}"
        ),
        (
            f"- 槽位命中率（程序口径）：{summary['card_slots'].get('matched')}/"
            f"{summary['card_slots'].get('expected')} = {summary['card_slots'].get('slot_hit_rate')}"
        ),
        (
            f"- 提名命中率（程序口径）：{summary['nominations'].get('matched')}/"
            f"{summary['nominations'].get('expected')} = {summary['nominations'].get('hit_rate')}"
        ),
        "",
        "| id | kind | 解析 | 耗时ms | patches | stream | nominations | 空判定/槽位 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in records:
        contract = r.get("contract") or {}
        checks = r.get("checks") or {}
        if r.get("kind") == "empty":
            judge = "空✓" if checks.get("empty_ok") else "空✗"
        else:
            rate = checks.get("card_slot_hit_rate")
            judge = "-" if rate is None else f"{rate:.0%}"
        lines.append(
            f"| {r.get('id')} | {r.get('kind')} | {r.get('parse_status')} | "
            f"{r.get('latency_ms')} | {len(contract.get('card_patches') or [])} | "
            f"{len(contract.get('stream') or [])} | "
            f"{len(contract.get('nominations') or [])} | {judge} |"
        )
    lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


# ======================================================================
# 主流程
# ======================================================================

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="T-490 30 件批次卡化评测（v030 契约，真实 LM Studio）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  PYTHONPATH= .venv/Scripts/python.exe scripts/eval_card_batch.py --gen-samples --force\n"
            "  PYTHONPATH= .venv/Scripts/python.exe scripts/eval_card_batch.py "
            "--ids empty_01,info_01,info_08 --host http://127.0.0.1:1234/v1\n"
        ),
    )
    p.add_argument("--samples", default=str(DEFAULT_SAMPLES), help="样本清单 JSON（默认 tmp/eval_card/samples.json）")
    p.add_argument("--out", default=str(DEFAULT_OUT), help="产物目录（默认 tmp/eval_card/）")
    p.add_argument("--model", default=DEFAULT_MODEL, help="LM Studio 模型名（默认 sgme-q3s8）")
    p.add_argument(
        "--prompt-version", default=None,
        help=(
            "提示词版本（默认 None = 脚本内 PROMPT_VERSION，现为 v030）；"
            "换 v033 做判空专项、换 v034 做项目卡契约结构核对"
        ),
    )
    p.add_argument("--host", default=DEFAULT_HOST, help="OpenAI 兼容基址（默认回环；可用 SGME_EVAL_LLM_HOST）")
    p.add_argument("--contract", default="a", choices=["a", "b"],
                   help="分段合同：a=整段塞一条 user（旧基线口径）；b=system/user 拆分（训练口径）")
    p.add_argument("--conv-format", default="simple", choices=["simple", "msg"],
                   help="会话渲染格式：simple=[user]简式（旧评测口径）；msg=[msg#N]生产口径")
    p.add_argument("--timeout", type=float, default=180.0, help="单次调用超时秒（默认 180）")
    p.add_argument("--max-tokens", type=int, default=4096, help="max_tokens（默认 4096）")
    p.add_argument("--temperature", type=float, default=0.2, help="采样温度（默认 0.2，评测求稳）")
    p.add_argument("--retries", type=int, default=0, help="契约失败后的重问次数（默认 0=测首答）")
    p.add_argument("--limit", type=int, default=None, help="只跑前 N 件（验证跑用）")
    p.add_argument("--ids", default=None, help="只跑指定 id，逗号分隔（优先于 --limit）")
    p.add_argument("--sleep", type=float, default=0.5, help="逐件间隔秒（默认 0.5）")
    p.add_argument("--render-only", action="store_true", help="只渲染不调模型（链路自检）")
    p.add_argument("--gen-samples", action="store_true", help="生成内置 30 件样本集后退出")
    p.add_argument(
        "--gen-tech-samples", action="store_true",
        help="生成「纯技术内容」判空专项样本集（T-513 G5，写 tmp/eval_card_tech/samples.json）后退出",
    )
    p.add_argument("--force", action="store_true", help="样本文件已存在时允许覆盖")
    return p.parse_args(argv)


def _load_samples(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    samples = data.get("samples") if isinstance(data, dict) else data
    if not isinstance(samples, list) or not samples:
        raise SystemExit(f"样本清单为空或格式非法：{path}")
    seen: set[str] = set()
    for s in samples:
        sid = str(s.get("id") or "")
        if not sid:
            raise SystemExit(f"样本缺 id：{s}")
        if sid in seen:
            raise SystemExit(f"样本 id 重复：{sid}")
        seen.add(sid)
        if s.get("kind") not in ("empty", "info"):
            raise SystemExit(f"样本 {sid} 的 kind 必须是 empty/info")
        if not s.get("messages"):
            raise SystemExit(f"样本 {sid} 缺 messages")
        if not s.get("chunk_time"):
            raise SystemExit(f"样本 {sid} 缺 chunk_time")
    return samples


def main(argv: list[str] | None = None) -> int:
    global _CONV_FORMAT
    args = parse_args(argv)
    _CONV_FORMAT = args.conv_format
    set_prompt_version(args.prompt_version)
    out_dir = Path(args.out).resolve()
    samples_path = Path(args.samples).resolve()

    if args.gen_tech_samples:
        tech_path = DEFAULT_TECH_SAMPLES
        if tech_path.exists() and not args.force:
            print(f"[gen] 样本已存在：{tech_path}（覆盖需 --force）", file=sys.stderr)
            return 2
        data = build_tech_samples()
        tech_path.parent.mkdir(parents=True, exist_ok=True)
        tech_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        comp = data["meta"]["composition"]
        print(f"[gen] 已写 {tech_path}")
        print(f"[gen] 共 {comp['total']} 件（全部 expect 空：纯技术内容）")
        return 0

    if args.gen_samples:
        if samples_path.exists() and not args.force:
            print(f"[gen] 样本已存在：{samples_path}（覆盖需 --force）", file=sys.stderr)
            return 2
        data = build_samples()
        samples_path.parent.mkdir(parents=True, exist_ok=True)
        samples_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        comp = data["meta"]["composition"]
        print(f"[gen] 已写 {samples_path}")
        print(f"[gen] 共 {comp['total']} 件：empty={comp['empty']} / info={comp['info']}")
        return 0

    samples = _load_samples(samples_path)
    if args.ids:
        wanted = {x.strip() for x in args.ids.split(",") if x.strip()}
        found = {s["id"] for s in samples}
        missing = wanted - found
        if missing:
            print(f"[warn] 样本清单里没有这些 id：{sorted(missing)}", file=sys.stderr)
        samples = [s for s in samples if s["id"] in wanted]
    if args.limit is not None:
        samples = samples[: max(0, args.limit)]
    if not samples:
        print("[err] 没有可跑的样本", file=sys.stderr)
        return 2

    out_dir.mkdir(parents=True, exist_ok=True)
    report_dir = out_dir / "report"
    report_dir.mkdir(parents=True, exist_ok=True)

    dimensions = config.load_dimensions()
    store = PromptStore()
    meta = {
        "task": "T-490 批次卡化评测",
        "script": str(Path(__file__).resolve()),
        "samples_path": str(samples_path),
        "model": args.model,
        "host": args.host,
        "prompt_stage": PROMPT_STAGE,
        "prompt_version_requested": prompt_version(),
        "prompt_version_default": PROMPT_VERSION,
        "temperature": args.temperature,
        "max_tokens": args.max_tokens,
        "retries": args.retries,
        "render_only": bool(args.render_only),
        "thresholds": THRESHOLDS,
        "started_at": _now_iso(),
        "n_selected": len(samples),
    }

    records: list[dict[str, Any]] = []
    for idx, sample in enumerate(samples, start=1):
        t0 = time.perf_counter()
        rec: dict[str, Any] = {
            "id": sample["id"],
            "kind": sample["kind"],
            "source": sample.get("source", ""),
            "chunk_time": sample.get("chunk_time"),
            "model": args.model,
            "host": args.host,
            "prompt_version": None,
            "parse_status": "pending",
            "errors": [],
            "attempts": [],
            "usage": None,
            "latency_ms": None,
            "contract": {"card_patches": [], "stream": [], "nominations": []},
            "raw_output": "",
        }

        try:
            prompt, pv = render_v030(store, sample, dimensions)
            rec["prompt_version"] = pv
            rec["prompt_chars"] = len(prompt)
            (report_dir / f"{sample['id']}.prompt.txt").write_text(prompt, encoding="utf-8")

            if args.render_only:
                rec["parse_status"] = "render_only"
                rec["latency_ms"] = round((time.perf_counter() - t0) * 1000, 1)
                rec["checks"] = check_contract(sample, None)
                records.append(rec)
                write_sample_report(report_dir / f"{sample['id']}.md", sample, rec)
                write_results(out_dir, meta=meta, records=records)
                print(f"[{idx}/{len(samples)}] {rec['id']} render_only {rec['latency_ms']}ms", flush=True)
                continue

            last_error = ""
            for attempt in range(max(0, args.retries) + 1):
                ask = prompt
                if attempt > 0:
                    ask = prompt + (
                        "\n\n上一次输出未通过契约校验："
                        f"{last_error}\n请只输出一个合法 JSON 对象（三个数组必须同时存在），"
                        "不要解释、不要代码围栏。"
                    )
                if args.contract == "b":
                    text, usage = call_model_messages(
                        split_prompt_contract(ask),
                        host=args.host,
                        model=args.model,
                        timeout_s=args.timeout,
                        max_tokens=args.max_tokens,
                        temperature=args.temperature,
                    )
                else:
                    text, usage = call_model(
                        ask,
                        host=args.host,
                        model=args.model,
                        timeout_s=args.timeout,
                        max_tokens=args.max_tokens,
                        temperature=args.temperature,
                    )
                rec["attempts"].append({
                    "n": attempt + 1,
                    "chars": len(text or ""),
                    "usage": usage,
                })
                rec["usage"] = usage
                rec["raw_output"] = text or ""
                rec["raw_diagnostic"] = diagnose_raw_output(text or "")
                try:
                    contract = parse_card_contract(text, dimensions=dimensions)
                except CardContractError as e:
                    last_error = str(e)
                    rec["errors"].append({"attempt": attempt + 1, "type": "contract_error", "detail": last_error})
                    continue
                rec["contract"] = {
                    "card_patches": contract.card_patches,
                    "stream": contract.stream,
                    "nominations": contract.nominations,
                }
                rec["parse_status"] = "ok"
                break
            else:
                rec["parse_status"] = "contract_error" if last_error else "llm_error"
                # 诊断性挽回：严格解析失败但 raw_decode 确认前缀是合法对象
                salv = salvage_contract(rec["raw_output"], dimensions) if rec["raw_output"] else None
                if salv is not None:
                    rec["salvage"] = {
                        "ok": True,
                        "note": "截掉尾随杂字符后契约通过（生产严格解析仍判失败）",
                        "contract": {
                            "card_patches": salv.card_patches,
                            "stream": salv.stream,
                            "nominations": salv.nominations,
                        },
                    }
                else:
                    rec["salvage"] = {"ok": False}
        except LLMError as e:
            rec["parse_status"] = "llm_error"
            rec["errors"].append({"type": "llm_error", "detail": str(e)})
        except Exception as e:  # noqa: BLE001 - 评测脚本要记录现场，不中断整批
            rec["parse_status"] = "exception"
            rec["errors"].append({"type": type(e).__name__, "detail": str(e)})

        rec["latency_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        rec["checks"] = check_contract(
            sample,
            CardContract(
                card_patches=list((rec["contract"] or {}).get("card_patches") or []),
                stream=list((rec["contract"] or {}).get("stream") or []),
                nominations=list((rec["contract"] or {}).get("nominations") or []),
            ) if rec["parse_status"] == "ok" else None,
        )
        if (rec.get("salvage") or {}).get("ok"):
            salvage = rec.get("salvage") or {}
            salv_contract = salvage.get("contract")
            if not isinstance(salv_contract, dict):
                salv_contract = {}
            rec["checks_recoverable"] = check_contract(
                sample,
                CardContract(
                    card_patches=list(salv_contract.get("card_patches") or []),
                    stream=list(salv_contract.get("stream") or []),
                    nominations=list(salv_contract.get("nominations") or []),
                ),
            )
        records.append(rec)
        write_sample_report(report_dir / f"{sample['id']}.md", sample, rec)
        # 每件落盘一次：后台跑批被中断也能保留已完成结果
        write_results(out_dir, meta=meta, records=records)

        c = rec["contract"]
        judge = ""
        if rec["kind"] == "empty":
            judge = " empty_ok" if rec.get("checks", {}).get("empty_ok") else " empty_FAIL"
        else:
            rate = rec.get("checks", {}).get("card_slot_hit_rate")
            judge = f" slots={rate:.0%}" if isinstance(rate, float) else ""
        print(
            f"[{idx}/{len(samples)}] {rec['id']} {rec['parse_status']} "
            f"{rec['latency_ms']}ms patches={len(c.get('card_patches') or [])} "
            f"stream={len(c.get('stream') or [])} nom={len(c.get('nominations') or [])}{judge}",
            flush=True,
        )
        if args.sleep > 0 and idx < len(samples):
            time.sleep(args.sleep)

    meta["finished_at"] = _now_iso()
    results_path = write_results(out_dir, meta=meta, records=records)
    write_index(out_dir, records, summarize(records))

    summary = summarize(records)
    if args.render_only:
        print()
        print(f"[done] {results_path}")
        print(f"[done] report: {report_dir}")
        print(f"[render-only] {len(records)} 件渲染完成，未调模型")
        return 0
    print()
    print(f"[done] {results_path}")
    print(f"[done] report: {report_dir}")
    print(
        "[summary] parse={}/{} ({}), empty={}/{} ({}), slots={}/{} ({}), nominations={}/{} ({})".format(
            summary["n_parse_ok"], summary["n_samples"], summary["parse_rate"],
            summary["empty"]["ok"], summary["empty"]["n"], summary["empty"]["rate"],
            summary["card_slots"]["matched"], summary["card_slots"]["expected"],
            summary["card_slots"]["slot_hit_rate"],
            summary["nominations"]["matched"], summary["nominations"]["expected"],
            summary["nominations"]["hit_rate"],
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
