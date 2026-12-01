"""本地提炼档（口径 P1：内容零出本机）——档位判定 + 本地链构造。

为什么单独成模块（2026-11-29）：L1 抽提（engine/refine.py）与 L3 裁决
（engine/l3_adjudicate.py）各自要在**云端链解析之前**换成单节点本地链。两处各写
一份必然漂移——provider 连接字段漏拷一个（比如 max_tokens / timeout_s）就是静默
走默认值，线上表现为「跑得慢 / 输出被截断」，而不报错。

三条不可动摇的口径：

1. **零出本机**：本地档链里只有一个节点，且**绝不追加云端兜底**。本地不可达 =
   文件保持 status=new（走既有块级重试 + D-80 补跑队列），不降级云端。
2. **override 必须显式绕开**：生产 ``refine.llm_override`` 把提炼主链钉在云端，而
   resolve 规则 1 是 override 优先——档位选择必须在 ``apply_llm_override`` **之前**，
   且本地档不再调用它；否则本地档永不生效，且 mock 测试可能全绿（静默失效）。
3. **配置不完整不静默**：``enabled=true`` 但 provider/model 空 → 调用方拿到
   reason，记 ERROR + 告警并延后，不猜、不回退云端。
"""

from __future__ import annotations

import copy
import logging
import math

logger = logging.getLogger(__name__)

# providers.yaml 里属于「连接层」的字段（与 sgme/llm/resolve.py 同一口径）。
# 采样参数不在此列：它属于链节点（llm.yaml），由 build_local_llm_cfg 从原链头继承。
_CONN_KEYS = (
    "base_url",
    "api_key_env",
    "provider_type",
    "context_window",
    "timeout_s",
    "max_retries",
    "health_endpoint",
    "health_interval_s",
)

DEFAULT_MAX_TOKENS = 3400
DEFAULT_CHUNK_SIZE = 3000

#: 思考预算动态策略默认值（T-447②）。config.DEFAULT_REFINE_CONFIG["local_model"]
#: 里的同名段必须与本常量一致（tests/test_l1_thinking_budget.py 锁死，防两处漂移）。
#: - 预算 ≈ 块字符数 / chars_per_token（1.5 = 提示词侧实测量级，偏保守）；
#: - 钳到 [min, max]；再保证 ≤ max_tokens - max_tokens_reserve，给正文留空间。
DEFAULT_THINKING_BUDGET = {
    "enabled": True,
    "min": 512,
    "max": 8192,
    "chars_per_token": 1.5,
    "max_tokens_reserve": 512,
}


class LocalTierError(Exception):
    """本地档配置不可用（provider 未定义连接 / 字段缺失）。调用方按「延后 + 告警」处置。"""


def cosine_similarity(a: list[float] | None, b: list[float] | None) -> float | None:
    """两个向量的余弦相似度（0–1 口径外不裁剪，返回原始 -1..1 计算值）。

    纯 Python 实现（零 numpy 依赖，向量维度 1024 时开销可忽略）：写动作前置
    要判「这条 update 到底像不像候选」，用现成的 vector_search 只能拿到 top-k
    名次分，命中不到候选就无从判——这里直接算两两余弦，不受名次影响。

    任一向量为空 / 维度不一致 → None（调用方按「不满足前置」处理，降级 store）。
    """
    if not a or not b or len(a) != len(b):
        return None
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0.0 or nb <= 0.0:
        return None
    return dot / ((na ** 0.5) * (nb ** 0.5))



def local_model_cfg(cfg: dict) -> dict:
    """取 ``refine.local_model`` 段（缺失/类型错 → 空 dict，不抛）。"""
    lm = ((cfg or {}).get("refine") or {}).get("local_model") or {}
    return lm if isinstance(lm, dict) else {}


def _provider_model(lm: dict) -> tuple[str, str]:
    return (
        str(lm.get("provider") or "").strip(),
        str(lm.get("model") or "").strip(),
    )


def l1_status(cfg: dict) -> tuple[bool, str]:
    """L1 抽提是否走本地档 → (启用, 不启用原因)。

    reason 非空且 enabled 为 False 时，表示「配置点名要本地档、但配置不完整」——
    调用方必须按延后 + 告警处置，**不得**静默回退云端档。
    """
    lm = local_model_cfg(cfg)
    if not lm.get("enabled"):
        return False, ""
    provider, model = _provider_model(lm)
    if not provider or not model:
        return False, "refine.local_model.enabled=true 但 provider/model 未配置"
    return True, ""


def l3_status(cfg: dict) -> tuple[bool, str]:
    """L3 裁决是否走本地档 → (启用, 不启用原因)。开关独立于 L1。"""
    lm = local_model_cfg(cfg)
    l3 = lm.get("l3") or {}
    if not isinstance(l3, dict) or not l3.get("enabled"):
        return False, ""
    provider, model = _provider_model(lm)
    if not provider or not model:
        return False, "refine.local_model.l3.enabled=true 但 provider/model 未配置"
    return True, ""


def evolve_status(cfg: dict) -> tuple[bool, str]:
    """wiki 自进化（evolve_extraction）是否走本地档 → (启用, 不启用原因)。

    与 ``l1_status`` / ``l3_status`` 同构：第三个出网节点各有独立开关（默认关）。
    reason 非空且 enabled 为 False 时，表示「配置点名要本地档、但配置不完整」——
    调用方必须按延后 + 告警处置，**不得**静默回退云端档。
    """
    lm = local_model_cfg(cfg)
    ev = lm.get("evolve") or {}
    if not isinstance(ev, dict) or not ev.get("enabled"):
        return False, ""
    provider, model = _provider_model(lm)
    if not provider or not model:
        return False, "refine.local_model.evolve.enabled=true 但 provider/model 未配置"
    return True, ""


def local_prompt_overrides(lm: dict) -> dict[str, str]:
    """本地档的钉版提示词（BucketCtx.overrides 形态）；未配置返回空 dict。"""
    version = str(lm.get("prompt_version") or "").strip()
    return {"l1_extraction": version} if version else {}


def local_chunk_size(lm: dict, fallback: int) -> int:
    """本地档块长（与训练/评测口径对齐，默认 3000）；非法值回落 fallback。"""
    val = lm.get("chunk_size")
    if isinstance(val, int) and not isinstance(val, bool) and val >= 200:
        return val
    return fallback


def normalize_thinking_budget_policy(policy: dict | None) -> dict:
    """把配置里的思考预算策略规整成完整 dict；缺字段/非法值回落默认。

    不在配置缺失时抛错：思考预算属于「锦上添花」的采样参数，配置写错不该让
    整份提炼延后。非法 ``enabled``（如字符串 "yes"）按默认 True 处理。
    """
    out = dict(DEFAULT_THINKING_BUDGET)
    if not isinstance(policy, dict):
        return out
    if isinstance(policy.get("enabled"), bool):
        out["enabled"] = policy["enabled"]
    for key in ("min", "max", "max_tokens_reserve"):
        val = policy.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            out[key] = val
    ratio = policy.get("chars_per_token")
    if isinstance(ratio, (int, float)) and not isinstance(ratio, bool) and ratio > 0:
        out["chars_per_token"] = float(ratio)
    if out["min"] > out["max"]:
        out["min"] = DEFAULT_THINKING_BUDGET["min"]
        out["max"] = DEFAULT_THINKING_BUDGET["max"]
    return out


def thinking_budget_for_chars(
    chunk_chars: int,
    policy: dict | None,
    max_tokens: int | None = None,
) -> int | None:
    """按块字符数算思考预算（T-447②）。

    公式：``ceil(chars / chars_per_token)``，钳到 ``[min, max]``；
    若给了 ``max_tokens``，再保证 ``budget ≤ max_tokens - max_tokens_reserve``，
    避免思考把输出预算吃光（实测正文近空的直接原因）。

    返回 None = 本节点不启用思考预算（请求体不注入该字段）。
    """
    p = normalize_thinking_budget_policy(policy)
    if not p["enabled"]:
        return None
    chars = max(0, int(chunk_chars or 0))
    desired = math.ceil(chars / p["chars_per_token"])
    budget = max(p["min"], min(p["max"], desired))
    if isinstance(max_tokens, int) and not isinstance(max_tokens, bool) and max_tokens > 0:
        cap = max_tokens - p["max_tokens_reserve"]
        if cap <= 0:
            return None
        budget = min(budget, cap)
    return int(budget)


def build_local_llm_cfg(llm_cfg: dict, lm: dict) -> dict:
    """构造**只含本地单节点**的 llm 配置副本（不改入参）。

    - 链：``chains.refinement = [本地节点]``，尾部不追加 rule/云端兜底；
    - 节点：provider/model + providers.yaml 连接字段 + 原链头的采样参数
      （sampling / extra_body，如关思考）+ max_tokens；
    - 其余链（answer/care 等）原样保留——本档只接管提炼，其余上云路径不在本次范围。

    抛 ``LocalTierError``：provider 不在 providers 表（缺 base_url）或 model 为空。
    """
    provider, model = _provider_model(lm)
    if not provider or not model:
        raise LocalTierError(
            "本地档 provider/model 未配置（需 providers.yaml 连接名 + ollama 实际 tag）"
        )
    out = copy.deepcopy(llm_cfg or {})
    chains = out.setdefault("chains", {})
    static_nodes = chains.get("refinement") or []
    static_node = static_nodes[0] if static_nodes and isinstance(static_nodes[0], dict) else {}

    providers = out.get("providers") or {}
    conn = providers.get(provider)
    if not isinstance(conn, dict) or not conn.get("base_url"):
        raise LocalTierError(
            f"本地档 provider 未在 providers.yaml 定义连接（缺 base_url）: {provider}"
        )

    node: dict = {"provider": provider, "model": model}
    for key in _CONN_KEYS:
        if conn.get(key) is not None:
            node[key] = conn[key]
    # 采样参数沿用原链头：换模型不该顺手改 temperature/关思考这类模型行为配置
    for key in ("sampling", "extra_body"):
        if static_node.get(key) is not None:
            node[key] = static_node[key]
    max_tokens = lm.get("max_tokens")
    node["max_tokens"] = (
        max_tokens
        if isinstance(max_tokens, int) and not isinstance(max_tokens, bool) and max_tokens >= 256
        else DEFAULT_MAX_TOKENS
    )
    # T-447②：把思考预算策略挂在本地节点上；l2_extraction 逐块按块长算实际
    # budget 并写入请求体。云端/其它链节点没有这个键 → 请求体零变化。
    node["thinking_budget"] = normalize_thinking_budget_policy(lm.get("thinking_budget"))
    chains["refinement"] = [node]
    return out
