# -*- coding: utf-8 -*-
"""SGME MemoryProvider — 桥接 Hermes 与 SGME 记忆引擎 Gateway.

瘦桥接层：不碰 LLM、不碰数据库，纯 HTTP 调 SGME Gateway（默认 http://127.0.0.1:9910；生产部署用 SGME_BASE_URL 指向 NAS）。
重活（L1/L1.5/L2 提炼、向量、TTL）全在 SGME Gateway 侧。

接入方式（Hermes 原生 memory provider 槽位）：
  config.yaml → memory.provider: sgme

生命周期（MemoryProvider ABC）：
  - system_prompt_block(): 当前角色提示词（T-211）+ SGME 画像摘要（Tier0，/v1/inject）
  - prefetch(query): 每轮 LLM 前召回相关记忆（/v1/search，<100ms 预算）
  - sync_turn(): 每轮对话后写原始层（/v1/append，后台线程异步）
  - on_session_end(): 会话结束触发提炼（/v1/admin/refine/trigger）
  - get_tool_schemas()/handle_tool_call(): 60 个 sgme_* 工具（默认面；对齐 MCP 64 工具基准；
    agent_onboarding / append 两项永久豁免 + role_save/role_delete 适配器自有工具，
    详见 adapters/hermes/README.md）

故障隔离：SGME Gateway 不可达 → 静默降级（is_available=false / try-except），
绝不阻塞 Hermes 主流程。
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlsplit

try:
    import httpx
    _HAS_HTTPX = True
except ImportError:  # pragma: no cover
    _HAS_HTTPX = False

# D-59：技能落盘缓存（本目录随包副本，真源 adapters/_shared/skill_cache.py）
try:
    from . import skill_cache as _skill_cache
except ImportError:  # pragma: no cover - 单文件方式加载插件时按路径兜底
    _skill_cache = None
    try:
        import importlib.util as _ilu

        _cache_spec = _ilu.spec_from_file_location(
            "sgme_skill_cache",
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "skill_cache.py"),
        )
        if _cache_spec and _cache_spec.loader:
            _skill_cache = _ilu.module_from_spec(_cache_spec)
            _cache_spec.loader.exec_module(_skill_cache)
    except Exception:  # 缓存是可选项：加载失败只降级回旧 materialize 路径
        _skill_cache = None

try:
    from agent.memory_provider import MemoryProvider
except ImportError:  # pragma: no cover
    # 独立测试环境兜底：无 Hermes 时用最小 ABC
    from abc import ABC, abstractmethod

    class MemoryProvider(ABC):  # type: ignore[no-redef]
        @property
        @abstractmethod
        def name(self) -> str: ...

        @abstractmethod
        def is_available(self) -> bool: ...

        @abstractmethod
        def initialize(self, session_id: str, **kwargs) -> None: ...

        @abstractmethod
        def get_tool_schemas(self) -> List[Dict[str, Any]]: ...

        def system_prompt_block(self) -> str:
            return ""

        def prefetch(self, query: str, *, session_id: str = "") -> str:
            return ""

        def sync_turn(self, user_content, assistant_content, *, session_id="", messages=None) -> None:
            pass

        def on_session_end(self, messages: List[Dict[str, Any]]) -> None:
            pass

        def handle_tool_call(self, tool_name: str, args: Dict[str, Any], **kwargs) -> str:
            raise NotImplementedError

        def shutdown(self) -> None:
            pass

logger = logging.getLogger("sgme.provider")


def _env_bool(name: str, default: bool) -> bool:
    """布尔环境配置解析（容忍 1/true/yes/on；缺失/非法 → 默认值），经规则11解析层。"""
    raw = (_resolve_setting(name, "") or "").strip()
    if not raw:
        return default
    return raw.lower() in ("1", "true", "yes", "on")


# 默认 SGME 端点与 Key 环境变量（可经 plugin.yaml config 段覆盖）
_DEV_AGENT_KEY = "dev-agent-key-change-me"  # 兜底 key：回环开发默认；远端接入必须换真 key
_DEV_ADMIN_KEY = "dev-admin-key-change-me"
# 规则11（catalog 准入 2026-10-10）：密钥与环境覆盖只经 agent.secret_scope.get_secret
# 解析（尊重多 profile 隔离；supermemory/hindsight 同款写法）。单 profile 时框架自身
# 回落 os.environ；无 agent 运行时（独立测试/裸 pip 安装）由 _resolve_setting 兜底。
# 解析发生在构造/register 调用时（非模块导入时），避免进程环境在导入瞬间被冻死。
def _resolve_setting(name: str, default: str) -> str:
    """按准入规则11解析环境配置：优先 agent.secret_scope.get_secret，缺失回落 os.environ。"""
    try:
        from agent.secret_scope import get_secret
    except ImportError:
        return os.environ.get(name, default)
    return get_secret(name, default) or default


_DEFAULT_BASE_URL = "http://127.0.0.1:9910"  # 静态默认（回环）；环境覆盖构造时解析
_DEFAULT_PROFILE = "i1i2i3"
_VALID_PROFILES = {"i1", "i2", "i3", "i1i2", "i1i3", "i2i3", "i1i2i3"}
_DEFAULT_MAX_TOKENS = "800"


def _coerce_profile(value: object) -> str:
    """归一注入 profile：旧模板名/未知值 → 默认 i1i2i3（D21-31）。"""
    raw = str(value or "").strip().lower()
    return raw if raw in _VALID_PROFILES else _DEFAULT_PROFILE
_DEFAULT_TIMEOUT = "30.0"
# 2026-10-18：默认值 5.0 → 30.0。NAS 本地向量模型（bge-m3，纯 CPU）单次推理
# 常态 0.3-1s、冷载或排队时 40-80s，5s 会让 /v1/search 与 /v1/health 在
# 正常态也报「Gateway 不可达」。可用环境变量 SGME_HTTP_TIMEOUT 覆盖。
# T-211/T-214（2026-09-27）：行为偏好环境变量（桌面设置面板值落 $HERMES_HOME/sgme/config.json）
# 溯源 agent_id（B35 自报，2026-08-11）：append body 带唯一标识，
# 与共享鉴权 key 解耦——Hermes 写入的记忆可正确溯源到 hermes

# _probe 探测结果缓存 TTL（秒）：失败短缓存允许 Gateway 事后启动恢复；成功长缓存避免每轮重复探测
_PROBE_FAIL_TTL = 3.0
_PROBE_OK_TTL = 30.0

# ---------- 工具面常量与参数辅助（能力面对齐 MCP 64 工具基准） ----------

# 检索层白名单（取值见 sgme/operations/search.py）
_SEARCH_SCOPES = ("memory", "wiki", "wiki_pages", "sessions", "skills")
# 检索默认层：记忆池 + 技能层（技能不预载——按需检索后再 sgme_skill_get 取全文）
_DEFAULT_SEARCH_SCOPES = ["memory", "skills"]
# 工具名 → 处理器方法名的例外表（其余工具按 sgme_<name> → _t_<name> 推导）
_TOOL_HANDLERS: Dict[str, str] = {
    "sgme_memory_search": "_t_search",
    "sgme_conversation_search": "_t_conversation_search",
    "sgme_signal_pull": "_tool_signal_pull",
    "sgme_signal_claim": "_tool_signal_claim",
    "sgme_signal_ack": "_tool_signal_ack",
}
# 技能节名前缀（# / ## ...）剥除正则
_SECTION_PREFIX_RE = re.compile(r"^#+\s*")

# ---------- T-211：配置面板 / 角色看板 ----------

# 角色下拉「空态」选项（同时是「取消当前角色」的提交值）
_NO_ROLE_LABEL = "（不使用角色）"
# 角色看板（下拉选项 + 服务端当前角色）进程级 TTL 缓存：面板轮询不放大网络调用
_ROLE_BOARD_TTL = 60.0
_ROLE_BOARD_FAIL_TTL = 15.0
_ROLE_BOARD_CACHE: Dict[str, Any] = {"at": 0.0, "choices": None, "active": "", "ok": False}


def _path_seg(value: Any) -> str:
    """URL 路径段编码（page_id / memory_id / 技能名，防斜杠与特殊字符破坏路由）。"""
    return quote(str(value), safe="")


def _normalize_section(section: Any) -> Optional[str]:
    """技能节名归一化：剥掉 # 前缀与两侧空白。

    契约坑（SGME 1.1.0 实测）：服务端 section 要**纯标题文本**（`前置条件`），
    而 skill_digest 的 sections 骨架给的是**带 # 的原样行**（`## 前置条件`）——
    照抄骨架传上去必 404，且错误文案误导为「技能不存在」。
    """
    if section is None:
        return None
    text = _SECTION_PREFIX_RE.sub("", str(section)).strip()
    return text or None


def _arg_str(args: Dict[str, Any], name: str, max_len: Optional[int] = 200) -> str:
    """取字符串参数（去空白；max_len=None 表示不限长，如技能/页面正文）。"""
    value = args.get(name)
    if value is None:
        return ""
    text = str(value).strip()
    return text if max_len is None else text[:max_len]


def _bool_arg(value: Any, default: bool) -> bool:
    """取布尔参数（容忍 "true"/"1"/"yes"/"on" 字符串形态）。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _clamp_limit(value: Any, default: int, maximum: int) -> int:
    """取整数 limit：缺失/非法用 default，结果夹在 [1, maximum]。"""
    try:
        num = int(value)
    except (TypeError, ValueError):
        num = default
    return max(1, min(num, maximum))


def _arg_int(value: Any, default: int, minimum: int, maximum: Optional[int] = None) -> int:
    """取整数参数：缺失/非法用 default，夹在 [minimum, maximum]（下限可为 0，如 offset）。"""
    try:
        num = int(value)
    except (TypeError, ValueError):
        num = default
    if maximum is not None:
        return max(minimum, min(num, maximum))
    return max(minimum, num)


def _pick_scopes(value: Any) -> List[str]:
    """取 scopes 列表：按白名单过滤（未知层丢弃，防误传到服务端）。"""
    if not isinstance(value, (list, tuple)):
        return []
    return [s for s in (str(x).strip() for x in value) if s in _SEARCH_SCOPES]


def _as_tags(value: Any) -> Optional[List[str]]:
    """标签归一化：接受逗号分隔字符串或字符串数组；空值返回 None。"""
    if value is None:
        return None
    raw = list(value) if isinstance(value, (list, tuple)) else str(value).split(",")
    items = [str(t).strip() for t in raw]
    items = [t for t in items if t]
    return items or None


def _role_board_cache_reset() -> None:
    """清空角色看板缓存（测试 / 手动刷新用）。"""
    _ROLE_BOARD_CACHE.update({"at": 0.0, "choices": None, "active": "", "ok": False})


def _slugify_role_id(name: Any) -> str:
    """角色名 → 角色 id（小写字母/数字/连字符；全非 ASCII 名回退 custom）。"""
    text = re.sub(r"[^a-z0-9]+", "-", str(name or "").strip().lower()).strip("-")
    return text[:64] or "custom"


def _is_loopback_url(base_url: Any) -> bool:
    """base_url 是否回环地址（localhost / 127.0.0.0/8 / ::1）。"""
    try:
        host = (urlsplit(str(base_url or "")).hostname or "").lower()
    except Exception:
        return False
    return host == "localhost" or host == "::1" or host.startswith("127.")


def _read_local_config(hermes_home: str) -> Dict[str, Any]:
    """读本地配置（双路径合并，后者优先）；缺失/损坏 → {}。

    - ``$HERMES_HOME/sgme.json``——旧向导 / raw 面板写入点（兼容读取）
    - ``$HERMES_HOME/sgme/config.json``——桌面声明式面板（config_schema.py）写入点

    T-214（2026-09-27）：桌面「设置 → 记忆与上下文 → 持久记忆」面板由 Hermes 框架直接写
    ``sgme/config.json``（插件无保存钩子），此前只读 sgme.json 导致面板值不生效。
    """
    if not hermes_home:
        return {}
    merged: Dict[str, Any] = {}
    for rel in ("sgme.json", os.path.join("sgme", "config.json")):
        try:
            path = os.path.join(str(hermes_home), rel)
            if not os.path.exists(path):
                continue
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                merged.update(data)
        except Exception:
            continue
    return merged


def _write_local_config(hermes_home: str, values: Dict[str, Any]) -> None:
    """原子写 ``$HERMES_HOME/sgme/config.json``（0600；临时文件 + 替换，防写一半）。

    T-214：写入点与桌面声明式面板统一（此前写 sgme.json；旧值仍经
    _read_local_config 兼容读取）。
    """
    if not hermes_home:
        return
    path = os.path.join(str(hermes_home), "sgme", "config.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(values, ensure_ascii=False, indent=2) + "\n")
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _coerce_local_value(key: str, value: Any) -> Any:
    """本地 json 值归一（int / bool / str）；非法 int 抛 ValueError。"""
    if key == "inject_max_tokens":
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            raise ValueError(f"inject_max_tokens 非法: {value!r}") from None
    if key in ("capture_enabled", "refine_on_end"):
        return _bool_arg(value, True)
    return str(value if value is not None else "").strip()


class _SkillCacheTransport:
    """把插件的 httpx 客户端适配成 SkillCache 传输层（D-59）。

    复用 provider 的 base_url / agent_key / timeout 与 ``trust_env=False`` 的客户端
    （防 Clash 劫持回环请求，项目铁律）；目录/清单端点失败由缓存层记为「不可比」
    并降级为直接拉包，包下载失败则把 HTTP 语义原样抛给调用方。
    """

    def __init__(self, provider: "SGMEProvider") -> None:
        self._provider = provider

    def _get(self, path: str):
        assert _skill_cache is not None
        cli = self._provider._http()
        if cli is None:
            raise _skill_cache.SkillCacheError("httpx 不可用（插件依赖缺失）")
        try:
            r = cli.get(
                f"{self._provider.base_url}{path}",
                headers={"X-API-Key": self._provider.agent_key},
                timeout=self._provider.timeout,
            )
        except Exception as e:
            raise _skill_cache.SkillCacheError(f"SGME Gateway 不可达: {e}") from e
        status = int(getattr(r, "status_code", 0) or 0)
        if status != 200:
            detail = str(getattr(r, "text", "") or "")[:200]
            raise _skill_cache.HTTPStatusError(status, f"SGME 返回 {status}: {detail}")
        return r

    def get_json(self, path: str):
        r = self._get(path)
        try:
            return r.json()
        except Exception as e:
            raise _skill_cache.SkillCacheError(f"响应解析失败: {e}") from e  # type: ignore[union-attr]

    def get_bytes(self, path: str):
        r = self._get(path)
        body = getattr(r, "content", None)
        if body is None:  # 传输层兜底：httpx Response 一定有 content，测试 stub 未必
            body = b""
        headers = {str(k).lower(): v for k, v in (getattr(r, "headers", {}) or {}).items()}
        return bytes(body), headers


class SGMEProvider(MemoryProvider):
    """SGME 记忆引擎 Hermes 桥接 provider。

    配置优先级：$HERMES_HOME/sgme/config.json（桌面面板值，T-214）> $HERMES_HOME/sgme.json
    （旧向导写入，兼容）> plugin.yaml config 段 > 环境配置 > 默认值；密钥经
    agent.secret_scope.get_secret 解析（准入规则11，尊重多 profile 隔离；无 agent
    运行时回落进程环境变量），不进本地 json。角色：本机面板值优先于服务端「当前角色」（T-214）。
    """

    def __init__(
        self,
        base_url: Optional[str] = None,
        agent_key: Optional[str] = None,
        admin_key: Optional[str] = None,
        inject_mode: Optional[str] = None,
        inject_profile: Optional[str] = None,
        inject_max_tokens: Optional[int] = None,
        timeout: Optional[float] = None,
        capture_enabled: Optional[bool] = None,
        refine_on_end: Optional[bool] = None,
        agent_id: Optional[str] = None,
        credential_get_enabled: Optional[bool] = None,
        **kwargs,
    ) -> None:
        self.base_url = (base_url or _resolve_setting("SGME_BASE_URL", _DEFAULT_BASE_URL)).rstrip("/")
        # 密钥只走规则11解析层（scope 优先，无框架回落进程环境）；显式传参最优先
        self.agent_key = agent_key or _resolve_setting("SGME_AGENT_KEY", _DEV_AGENT_KEY)
        self.admin_key = admin_key or _resolve_setting("SGME_ADMIN_KEY", _DEV_ADMIN_KEY)
        self.inject_profile = _coerce_profile(
            inject_profile
            or inject_mode
            or _resolve_setting("SGME_INJECT_PROFILE", "")
            or _resolve_setting("SGME_INJECT_MODE", _DEFAULT_PROFILE)
        )
        # 兼容旧属性名（外部/旧测试读取 inject_mode；语义已是 profile）
        self.inject_mode = self.inject_profile
        try:
            self.inject_max_tokens = int(inject_max_tokens or _resolve_setting("SGME_INJECT_MAX_TOKENS", _DEFAULT_MAX_TOKENS))
        except (TypeError, ValueError):
            self.inject_max_tokens = int(_DEFAULT_MAX_TOKENS)
        try:
            self.timeout = float(timeout or _resolve_setting("SGME_HTTP_TIMEOUT", _DEFAULT_TIMEOUT))
        except (TypeError, ValueError):
            self.timeout = float(_DEFAULT_TIMEOUT)
        self.capture_enabled = _env_bool("SGME_CAPTURE_ENABLED", True) if capture_enabled is None else bool(capture_enabled)
        self.refine_on_end = _env_bool("SGME_REFINE_ON_END", True) if refine_on_end is None else bool(refine_on_end)
        # 凭据值读取门禁（catalog 审核整改 2026-10）：默认关闭；显式传参/面板/环境变量可开
        self.credential_get_enabled = (
            _env_bool("SGME_ENABLE_CREDENTIAL_GET", False)
            if credential_get_enabled is None
            else bool(credential_get_enabled)
        )
        # 溯源标识（B35）：append body 自报，可经 plugin.yaml config 段覆盖
        self.agent_id = agent_id or _resolve_setting("SGME_HERMES_AGENT_ID", "hermes")

        self._session_id: str = ""
        self._hermes_home: str = ""
        self._client: Optional[httpx.Client] = None
        self._client_lock = threading.Lock()  # B152：client 创建/关闭互斥（防并发 close 套接字竞争）
        self._session_key: str = ""
        self._started_at: str = ""
        self._lock = threading.Lock()
        self._turn_buffer: List[Dict[str, Any]] = []  # 会话内消息缓冲（session 级 append）
        self._exported_keys: set = set()  # 已导出消息指纹（增量去重，ST-23③ 2026-08-11）
        self._last_started_at: str = ""  # 上次 append 的 started_at（单调兜底，防同刻碰撞）
        self._available: Optional[bool] = None  # 探测缓存（带 TTL，见 _probe）
        self._probe_at: Optional[float] = None  # 上次探测时间戳（time.monotonic）
        self._role_block_cache: Optional[str] = None  # 角色提示词块（会话级缓存，T-211）
        self._role_block_fetched: bool = False  # 本会话是否已取过角色块
        self._custom_role_applied: Optional[tuple] = None  # 惰性自定义角色 (id, prompt) 去重标记（T-214）

    # ---------- 基础 ----------

    @property
    def name(self) -> str:
        return "sgme"

    # ---------- 配置面板（T-211：桌面设置 / hermes memory setup） ----------

    def _role_board(self) -> "tuple[List[str], str]":
        """角色看板（进程级 TTL 缓存）：下拉选项（含「不使用角色」）+ 服务端当前角色。

        失败短缓存 + 回退旧值——网关重启期间面板不炸、不放大网络调用。
        """
        cache = _ROLE_BOARD_CACHE
        now = time.monotonic()
        ttl = _ROLE_BOARD_TTL if cache.get("ok") else _ROLE_BOARD_FAIL_TTL
        if cache.get("choices") is not None and now - float(cache.get("at") or 0.0) < ttl:
            return list(cache["choices"]), str(cache.get("active") or "")
        ids: List[str] = []
        active = ""
        ok = False
        try:
            data, err = self._request("GET", "/v1/admin/roles", timeout=1.5)
            if not err and isinstance(data, dict):
                ids = [str(r.get("role_id")).strip() for r in (data.get("roles") or [])
                       if isinstance(r, dict) and r.get("role_id")]
                ok = True
            data2, err2 = self._request("GET", "/v1/admin/care/active-role", timeout=1.5)
            if not err2 and isinstance(data2, dict):
                active = str(data2.get("role_id") or "").strip()
            else:
                ok = False
        except Exception:
            ok = False
        if ok or cache.get("choices") is None:
            choices = [_NO_ROLE_LABEL, *ids]
            if active and active not in choices:
                choices.append(active)
            cache.update({"at": now, "choices": choices, "active": active, "ok": ok})
        return list(cache.get("choices") or [_NO_ROLE_LABEL]), str(cache.get("active") or "")

    def get_config_schema(self) -> List[Dict[str, Any]]:
        """桌面设置面板 / ``hermes memory setup`` 字段（12 项：连接·鉴权·行为·角色）。

        角色下拉实时拉取服务端角色（含自建；失败优雅回退「不使用角色」）；
        role_id 默认值 = 服务端当前角色——打开面板所见即所得。
        """
        choices, active = self._role_board()
        return [
            {"key": "base_url",
             "description": "SGME 服务地址（本机默认 http://127.0.0.1:9910；远端填完整地址）",
             "default": "http://127.0.0.1:9910", "env_var": "SGME_BASE_URL"},
            {"key": "agent_key",
             "description": "Agent Key（远端接入必填；本机回环可留空用开发默认）——建议用 register 签发的专属 key",
             "secret": True, "env_var": "SGME_AGENT_KEY"},
            {"key": "admin_key",
             "description": "Admin Key（可选：记忆纠错 / wiki 写入 / 三池登记等管理类工具需要）",
             "secret": True, "env_var": "SGME_ADMIN_KEY"},
            {"key": "inject_profile",
             "description": "画像注入分层（i1 常驻 / i2 信号 / i3 按需；可组合，缺省 i1i2i3）",
             "default": "i1i2i3", "choices": ["i1", "i2", "i3", "i1i2", "i1i3", "i2i3", "i1i2i3"],
             "env_var": "SGME_INJECT_PROFILE"},
            {"key": "inject_max_tokens",
             "description": "画像注入 token 预算", "default": 800,
             "type": "integer", "minimum": 100, "maximum": 4000,
             "env_var": "SGME_INJECT_MAX_TOKENS"},
            {"key": "capture_enabled",
             "description": "会话写入开关（关闭 = 只读不记录）", "default": True,
             "type": "boolean", "env_var": "SGME_CAPTURE_ENABLED"},
            {"key": "refine_on_end",
             "description": "会话结束触发提炼（需写入开启）", "default": True,
             "type": "boolean", "env_var": "SGME_REFINE_ON_END"},
            {"key": "agent_id",
             "description": "写入溯源标识（append 自报的 agent_id）", "default": "hermes",
             "env_var": "SGME_HERMES_AGENT_ID"},
            {"key": "credential_get_enabled",
             "description": "允许读取凭据值（默认关闭：凭据值进入对话会被随会话日志记录）",
             "default": False, "type": "boolean", "env_var": "SGME_ENABLE_CREDENTIAL_GET"},
            {"key": "role_id",
             "description": "会话角色（换皮不换芯）：选择即设为服务端当前角色；「不使用角色」= 取消",
             "choices": choices, "default": active or _NO_ROLE_LABEL},
            {"key": "custom_role_name",
             "description": "自定义角色名（配合下一条：填写提示词后保存即生成/更新角色卡并启用）",
             "default": ""},
            {"key": "custom_role_prompt",
             "description": "自定义角色提示词（长文本建议用 SGME WebUI 角色页编辑；留空不改动）",
             "default": ""},
        ]

    def save_config(self, values: Dict[str, Any], hermes_home: str) -> None:
        """面板 / 向导保存：非密钥值 → ``$HERMES_HOME/sgme/config.json``（原子写 0600；T-214 起）。

        角色同步（T-211）：``role_id`` 选择即收敛为服务端「当前角色」
        （「不使用角色」= 取消）；``custom_role_prompt`` 非空且变化 → 生成/更新
        角色卡（id 由名称归一）并启用。角色动作失败 → 抛 ValueError（面板/向导
        回报错误），本地不落半成品。密钥（agent_key/admin_key）不经本方法——
        由 Hermes 框架写 .env。
        """
        values = dict(values or {})
        home = str(hermes_home or "")
        existing = _read_local_config(home)

        # ① 自定义角色：提示词非空且（名称/提示词）有变化 → upsert 角色卡
        name_in = str(values.get("custom_role_name") or "").strip()
        prompt_in = str(values.get("custom_role_prompt") or "").strip()
        custom_role_id = ""
        if prompt_in and (
            prompt_in != str(existing.get("custom_role_prompt") or "").strip()
            or name_in != str(existing.get("custom_role_name") or "").strip()
        ):
            custom_role_id = _slugify_role_id(name_in)
            self._upsert_custom_role(custom_role_id, name_in, prompt_in)

        # ② 当前角色同步（与服务端对账：相同不发动作；不同才发）
        role_in = str(values.get("role_id") or "").strip()
        target = custom_role_id or ("" if role_in in ("", _NO_ROLE_LABEL) else role_in)
        data, cerr = self._request("GET", "/v1/admin/care/active-role")
        current = str((data or {}).get("role_id") or "").strip() if isinstance(data, dict) else ""
        if cerr:
            if target:
                self._set_active_role_or_raise(target)  # 意图明确：照发，失败即报
            # 空态 + 网关不可达 → 静默跳过（不阻塞其它字段保存）
        elif target != current:
            self._set_active_role_or_raise(target)

        # ③ 非密钥值落盘（密钥由框架写 .env；role_id 走服务端动作，不由本方法回写本地）
        payload: Dict[str, Any] = {}
        for key in ("base_url", "inject_profile", "inject_max_tokens", "capture_enabled",
                    "refine_on_end", "agent_id", "custom_role_name", "custom_role_prompt"):
            if key in values:
                payload[key] = _coerce_local_value(key, values[key])
        _write_local_config(home, {**existing, **payload})

    def _upsert_custom_role(self, role_id: str, name: str, system_prompt: str) -> None:
        """生成/更新自定义角色卡（合并既有卡其它字段；失败抛 ValueError）。"""
        payload_data: Dict[str, Any] = {
            "name": name or role_id,
            "description": "自定义角色（Hermes 设置面板）",
            "system_prompt": system_prompt,
        }
        cur, cerr = self._request("GET", f"/v1/admin/roles/{_path_seg(role_id)}")
        if not cerr and isinstance(cur, dict) and isinstance(cur.get("role"), dict):
            old = cur["role"].get("data") or {}
            if not name and old.get("name"):
                payload_data["name"] = str(old["name"])
            if old.get("description"):
                payload_data["description"] = str(old["description"])
            for key in ("personality", "scenario", "first_mes", "mes_example",
                        "post_history_instructions", "character_book", "extensions"):
                if key in old:
                    payload_data[key] = old[key]
        _data, err = self._request("POST", f"/v1/admin/roles/{_path_seg(role_id)}",
                                   json_body={"data": payload_data})
        if err:
            raise ValueError(f"自定义角色保存失败（{role_id}）: {err}")

    def _set_active_role_or_raise(self, role_id: str) -> None:
        """PUT 服务端当前角色（空串 = 取消）；失败抛 ValueError。"""
        _data, err = self._request("PUT", "/v1/admin/care/active-role",
                                   json_body={"role_id": role_id})
        if err:
            raise ValueError(f"设置当前角色失败（{role_id or '取消'}）: {err}")

    def _http(self) -> Optional[httpx.Client]:
        """懒创建 httpx 客户端（trust_env=False 防 Clash 劫持 localhost）。

        B152（2026-09-05）：is_closed 检测——client 被 shutdown()（agent 拆卸时序）
        关闭后自动重建。原实现只判 None：后台线程在 shutdown 前拿到 client 引用，
        关闭后再发请求报 "Cannot send a request, as the client has been closed."
        （生产 341 次/天，2026-09-05 实锤）。
        """
        if not _HAS_HTTPX:
            return None
        with self._client_lock:
            if self._client is None or self._client.is_closed:
                try:
                    self._client = httpx.Client(
                        timeout=self.timeout, trust_env=False,
                    )
                except Exception:
                    return None
            return self._client

    # ---------- D-58（2026-11-04）：能力面自检 ----------

    def capabilities(self) -> "tuple[Optional[Any], Optional[str]]":
        """GET /v1/capabilities（服务端能力广告；旧版无端点返回 error）。"""
        return self._request("GET", "/v1/capabilities")

    def api_compat_check(self, supported: str = "1.x") -> Dict[str, Any]:
        """比较服务端 api_compat；不匹配/端点缺失只返回结构化结果，不抛异常。"""
        caps, err = self.capabilities()
        if err or not isinstance(caps, dict):
            return {"ok": False, "reason": "unreachable", "supported": supported,
                    "error": err}
        api_compat = caps.get("api_compat")
        schema = caps.get("schema_version")
        if api_compat != supported:
            return {"ok": False, "reason": "mismatch", "supported": supported,
                    "api_compat": api_compat, "schema_version": schema}
        return {"ok": True, "reason": None, "supported": supported,
                "api_compat": api_compat, "schema_version": schema}

    def _probe_compat(self) -> None:
        """D-58：后台读能力广告并记日志（不阻塞 initialize / 不起额外线程池）。"""
        try:
            info = self.api_compat_check()
            if info.get("ok"):
                logger.info(
                    "sgme provider: api_compat=%s（能力面匹配）", info.get("api_compat")
                )
            elif info.get("reason") == "mismatch":
                logger.warning(
                    "sgme provider: API 兼容族不匹配（服务端 %s，适配器支持 %s）——"
                    "按 1.x 继续，请升级适配器/服务端",
                    info.get("api_compat"), info.get("supported"),
                )
            else:
                logger.info("sgme provider: /v1/capabilities 不可用（旧版 SGME），按 1.x 继续")
        except Exception as exc:  # noqa: BLE001
            logger.debug("sgme provider: 能力面自检异常（忽略）: %s", exc)

    def _probe(self) -> bool:
        """探测 SGME Gateway 可达性（结果带 TTL 缓存）。

        失败只缓存 _PROBE_FAIL_TTL 秒——Gateway 事后启动可恢复；
        成功缓存 _PROBE_OK_TTL 秒——避免每轮对话重复探测。
        """
        now = time.monotonic()
        if self._available is not None and self._probe_at is not None:
            ttl = _PROBE_OK_TTL if self._available else _PROBE_FAIL_TTL
            if now - self._probe_at < ttl:
                return self._available
        cli = self._http()
        if cli is None:
            self._available = False
            self._probe_at = now
            return False
        try:
            r = cli.get(f"{self.base_url}/v1/health", timeout=1.5)
            self._available = r.status_code == 200
        except Exception:
            self._available = False
        self._probe_at = now
        return self._available

    def is_available(self) -> bool:
        """只检查配置与依赖（不网络调用——ABC 约束）。

        T-211 修正：兜底开发 key + 非回环地址 = 尚未完成配置（远端接入必须
        真 key，否则请求必被 403）→ 不可用，面板显示「待配置」而非「就绪」。
        """
        if not _HAS_HTTPX:
            return False
        if not self.agent_key:
            return False
        if self.agent_key == _DEV_AGENT_KEY and not _is_loopback_url(self.base_url):
            return False
        # 不在这里探测网络（is_available 不许网络调用）；由 initialize 探测
        return True

    def initialize(self, session_id: str, **kwargs) -> None:
        """会话初始化：记 session 上下文 + 应用面板配置 + 后台探测 Gateway。"""
        self._session_id = session_id
        self._hermes_home = str(kwargs.get("hermes_home") or "")
        # T-211：应用 $HERMES_HOME/sgme.json（设置面板值，开新会话生效）
        self._apply_runtime_config(self._hermes_home)
        # 角色块按会话重置（新会话重取服务端当前角色）
        self._role_block_cache = None
        self._role_block_fetched = False
        # 技能检索协议块（每会话一次）：SGME 渐进式披露的入口
        self._protocol_block_cache = None
        self._protocol_block_fetched = False
        agent_context = kwargs.get("agent_context") or "primary"
        if agent_context != "primary":
            # 非 primary（cron/subagent）不写入，防画像污染
            self.capture_enabled = False
            logger.info("sgme provider: agent_context=%s，禁用写入", agent_context)
        # v0.5（2026-08-07）：会话级元数据——session_key 与 started_at 固定为
        # 会话开始时刻，append 全程复用（原实现每轮取 now，导致 started_at
        # 失真为最后一轮时间，且同会话轮次时间戳漂移）
        from datetime import datetime, timezone
        self._started_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if not self._session_key:
            self._session_key = f"hermes-{session_id[:12]}"
        # 后台探测（不阻塞初始化）
        threading.Thread(target=self._probe, daemon=True).start()
        # D-58：后台读能力广告（只日志提示，不阻塞）
        threading.Thread(target=self._probe_compat, daemon=True).start()

    # ---------- 注入（读方向） ----------

    def system_prompt_block(self) -> str:
        """静态块（Tier0），进 system prompt：技能检索协议 + 角色提示词 + 用户画像摘要。

        **技能检索协议（2026-11-03 补接线）**：拉 ``GET /v1/skills/coldstart``，
        取其中的协议正片段（``index.items[].content``，≈3.5KB）拼在最前面。
        这是 SGME 渐进式披露的入口——协议告诉 agent「记忆/知识/专业技能分别走
        inject / wiki_search / skill_search→skill_get」，全量技能按需检索、不预载。

        此前这一步**没接线**：system prompt 里只有角色与画像，agent 因此不知道
        SGME 有技能库可搜——开发任务该加载的 coding-discipline 等从来没被想起过。
        只注入协议、不注入 manual（后者 7.4KB，属按需查阅）。

        ``hotset`` 设计上恒空（协议范式取代热集），不拼。

        角色块 = 服务端「当前角色」的 system_prompt（换皮不换芯——记忆与事实
        仍以记忆池为准）；未设置角色时与旧版一致（仅画像）。失败静默降级。
        """
        cli = self._http()
        if cli is None or not self._probe():
            return ""
        parts: List[str] = []
        protocol_block = self._skill_protocol_block(cli)
        if protocol_block:
            parts.append(protocol_block)
        role_block = self._role_prompt_block()
        if role_block:
            parts.append(role_block)
        try:
            r = cli.post(
                f"{self.base_url}/v1/inject",
                json={"profile": self.inject_profile, "max_tokens": self.inject_max_tokens},
                headers={"X-API-Key": self.agent_key},
            )
            if r.status_code == 200:
                data = r.json()
                lines: List[str] = []
                for b in data.get("blocks", []):
                    title = b.get("title", "")
                    items = b.get("items", [])
                    if not items:
                        continue
                    lines.append(f"【{title}】")
                    for it in items:
                        c = it.get("content", "")
                        if c:
                            lines.append(f"- {c}")
                if lines:
                    parts.append("\n".join(["# 用户画像（SGME）", *lines]))
        except Exception as e:
            logger.warning("sgme system_prompt_block 失败: %s", e)
        return "\n\n".join(parts)

    def _skill_protocol_block(self, cli) -> str:
        """技能检索协议块（每会话缓存一次；失败/关闭 → 空串）。

        SGME 渐进式披露的**入口**：只注入协议本体（≈3.5KB），全量技能不预载，
        由 agent 运行时 `skill_search → skill_digest → skill_get` 取用。

        为什么必须注入：不注入时 system prompt 里只有角色与画像，agent 不知道
        SGME 有技能库，于是开发任务该加载的 coding-discipline / git-pr-workflow
        等**从来没被想起过**（2026-11-03 排查结论）。

        开关：``SGME_INJECT_PROTOCOL=0`` 关闭（与其它 setting 同一解析口径）。
        不注入 manual（7.4KB，属按需查阅）；hotset 设计上恒空。
        """
        if getattr(self, "_protocol_block_fetched", False):
            return getattr(self, "_protocol_block_cache", None) or ""
        # 防御：initialize() 之前被调用时属性还不存在（测试/早期调用路径），
        # 用 getattr 兜底而不是直接崩。
        self._protocol_block_fetched = True
        flag = str(_resolve_setting("SGME_INJECT_PROTOCOL", "1")).strip().lower()
        if flag in ("0", "false", "off", "no"):
            self._protocol_block_cache = ""
            return ""
        # 2026-11-04（B291）：先置空再拉取——拉取成功但无正片段 / 抛异常时，
        # 末尾 return self._protocol_block_cache 不能因属性未设而炸（hermes 测试实测）。
        self._protocol_block_cache = ""
        try:
            r = cli.get(
                f"{self.base_url}/v1/skills/coldstart",
                headers={"X-API-Key": self.agent_key},
                timeout=10,
            )
            if r.status_code != 200:
                return ""
            items = ((r.json().get("index") or {}).get("items") or [])
            bodies = [(it.get("content") or "").strip() for it in items]
            block = "\n\n".join(b for b in bodies if b)
            if block:
                self._protocol_block_cache = (
                    "# SGME 技能检索协议（常驻 · 按需取全文）\n\n" + block
                )
        except Exception as e:  # noqa: BLE001——协议注入失败不得影响会话启动
            logger.warning("sgme 技能协议注入失败（降级为空）: %s", e)
        return self._protocol_block_cache or ""

    def _role_prompt_block(self) -> str:
        """当前角色提示词块（每会话缓存一次；未设置/失败 → 空串）。

        T-214 本机优先序（桌面面板值 → 服务端状态）：
        ① ``custom_role_prompt`` 非空 → 惰性 upsert 角色卡（内容变化才写服务端）并采用；
        ② 本机 ``role_id`` 已设置 → 采用（「不使用角色」= 显式关闭，不回退服务端）；
        ③ 本机均未设置 → 跟随服务端「当前角色」（与旧行为一致）。
        """
        if self._role_block_fetched:
            return self._role_block_cache or ""
        self._role_block_fetched = True
        block = ""
        try:
            cfg = _read_local_config(self._hermes_home or "")
            role_id = ""
            custom_prompt = str(cfg.get("custom_role_prompt") or "").strip()
            if custom_prompt:
                custom_name = str(cfg.get("custom_role_name") or "").strip()
                custom_id = _slugify_role_id(custom_name)
                applied = (custom_id, custom_prompt)
                if applied != self._custom_role_applied:
                    try:
                        self._upsert_custom_role(custom_id, custom_name, custom_prompt)
                        self._custom_role_applied = applied
                    except ValueError as e:
                        logger.warning("sgme 自定义角色惰性生成失败: %s", e)
                if self._custom_role_applied == applied:
                    role_id = custom_id
            if not role_id:
                if "role_id" in cfg:
                    local_role = str(cfg.get("role_id") or "").strip()
                    role_id = "" if local_role == _NO_ROLE_LABEL else local_role
                else:
                    data, err = self._request("GET", "/v1/admin/care/active-role")
                    if not err and isinstance(data, dict):
                        role_id = str(data.get("role_id") or "").strip()
            if role_id:
                # T-303：render=true 让服务端替换 {{char}}/{{user}} 宏，宏不再原样进模型
                asm, err2 = self._request(
                    "GET", f"/v1/admin/roles/{_path_seg(role_id)}/assemble",
                    params={"render": True},
                )
                if not err2 and isinstance(asm, dict):
                    prompt = str(asm.get("system_prompt") or "").strip()
                    if prompt:
                        role_name = str(asm.get("role_name") or role_id)
                        block = (
                            f"# 沟通角色：{role_name}（SGME 当前角色）\n"
                            f"{prompt}\n"
                            "（以上为沟通风格指引——换皮不换芯，记忆与事实以记忆池为准。）"
                        )
        except Exception as e:
            logger.warning("sgme 角色提示词获取失败: %s", e)
        self._role_block_cache = block
        return block

    def _apply_runtime_config(self, hermes_home: str) -> None:
        """应用本地配置覆盖（$HERMES_HOME/sgme/config.json 优先、sgme.json 兼容；密钥不在文件内）。"""
        cfg = _read_local_config(hermes_home)
        if not cfg:
            return
        if cfg.get("base_url"):
            self.base_url = str(cfg["base_url"]).rstrip("/")
        profile_val = cfg.get("inject_profile") or cfg.get("inject_mode")
        if profile_val:
            self.inject_profile = _coerce_profile(profile_val)
            self.inject_mode = self.inject_profile
        try:
            if cfg.get("inject_max_tokens") is not None:
                self.inject_max_tokens = int(str(cfg["inject_max_tokens"]).strip())
        except (TypeError, ValueError):
            pass
        if "capture_enabled" in cfg:
            self.capture_enabled = _bool_arg(cfg["capture_enabled"], True)
        if "refine_on_end" in cfg:
            self.refine_on_end = _bool_arg(cfg["refine_on_end"], True)
        if cfg.get("agent_id"):
            self.agent_id = str(cfg["agent_id"])
        if "credential_get_enabled" in cfg:
            self.credential_get_enabled = _bool_arg(cfg["credential_get_enabled"], False)

    def prefetch(self, query: str, *, session_id: str = "") -> str:
        """每轮 LLM 前召回相关记忆 + wiki 页面（/v1/search，双 scope）。

        T-427（2026-11-20）：场景层退役，`wiki` scope 收敛为 wiki_pages；
        不再渲染「相关场景（L2 匹配）」块。
        时间预算 <100ms 目标：本地 HTTP 达标；失败返回空串不阻塞。
        """
        if not query or not self._probe():
            return ""
        cli = self._http()
        if cli is None:
            return ""
        try:
            r = cli.post(
                f"{self.base_url}/v1/search",
                json={"query": query[:200], "scopes": ["memory", "wiki"], "limit": 5},
                headers={"X-API-Key": self.agent_key},
            )
            if r.status_code != 200:
                return ""
            data = r.json()
            results = data.get("results", [])
            if not results:
                return ""
            # 场景层已退役（T-427）：所有命中统一进「相关记忆」块；
            # 历史 source='wiki_scene' 结果不再产生，遇到也按普通条目处理。
            mem_lines: List[str] = []
            for it in results:
                c = it.get("content", "")
                if not c:
                    continue
                mem_lines.append(f"- {c}")
            lines: List[str] = []
            if mem_lines:
                lines.append("# 相关记忆（SGME）")
                lines.extend(mem_lines[:5])
            return "\n".join(lines)
        except Exception as e:
            logger.warning("sgme prefetch 失败: %s", e)
            return ""

    # ---------- 写入（capture 方向） ----------

    def sync_turn(
        self,
        user_content: str,
        assistant_content: str,
        *,
        session_id: str = "",
        messages: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        """每轮对话后写原始层（/v1/append，后台线程异步）。

        ST-23③（2026-08-11）：消息驱动增量导出——Hermes 运行时经
        memory_manager.sync_all 传入 messages 全量，本方法只导出本轮新增消息
        （_exported_keys 指纹去重），每轮用导出时刻作 started_at（恢复引擎
        追加语义；v0.5 固定 started_at 曾导致 08-07 起每轮捕获失效）。
        """
        if not self.capture_enabled:
            return
        # 后台写，不阻塞主流程
        if messages is not None:
            threading.Thread(
                target=self._append_delta,
                args=(messages,),
                daemon=True,
            ).start()
            return
        # 退化路径（无消息列表的调用方）：保留旧行为，写本轮 user/assistant 文本
        threading.Thread(
            target=self._append_turn,
            args=(user_content or "", assistant_content or ""),
            daemon=True,
        ).start()

    @staticmethod
    def _msg_key(msg: Dict[str, Any]) -> str:
        """消息去重指纹：tool 消息用 tool_call_id；其余用 role+内容哈希。

        ST-23③ tool 消息重复治理（2026-08-11 实锤：同时间戳 tool 输出
        重复 3-6 次）——指纹保证同一 tool 事件只导出一次。
        """
        role = str(msg.get("role", ""))
        if role == "tool":
            tid = str(msg.get("tool_call_id") or "")
            if tid:
                return f"tool:{tid}"
        content = str(msg.get("content") or "")
        return f"{role}:{hash(content)}"

    def _append_delta(self, messages: List[Dict[str, Any]]) -> None:
        """增量导出本轮新增消息（指纹去重）→ /v1/append。

        started_at 用本轮导出时刻：不同轮次时间戳不同 → 引擎追加语义生效
        （同 session_key + 同 started_at 幂等丢弃，不同则追加）。
        指纹标记先于网络请求（锁内完成），防并发重复导出。
        """
        cli = self._http()
        if cli is None or not self._probe():
            return
        from datetime import datetime, timezone, timedelta

        # 毫秒精度 + 单调兜底：秒级时间戳同秒内两轮 append 会撞幂等（08-11 实测）；
        # 单调递增保证快速连续调用也不碰撞（引擎侧同 session_key+同 started_at 丢弃）
        now_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        # 锁内完成过滤 + 标记（原子），网络请求在锁外
        items: List[tuple[str, str]] = []
        with self._lock:
            if self._last_started_at and now_ts <= self._last_started_at:
                base = datetime.fromisoformat(self._last_started_at.replace("Z", "+00:00"))
                now_ts = (base + timedelta(milliseconds=1)).strftime(
                    "%Y-%m-%dT%H:%M:%S.%f"
                )[:-3] + "Z"
            self._last_started_at = now_ts
            for msg in messages or []:
                role = str(msg.get("role", ""))
                content = str(msg.get("content") or "")
                if role not in ("user", "assistant", "tool") or not content:
                    continue
                # 凭据值永不入 L0（catalog 审核整改 2026-10）：sgme_credential_get 的
                # 返回值含凭据明文——进对话即随会话日志落盘。跳过其 tool 消息。
                if role == "tool" and str(msg.get("name") or "") == "sgme_credential_get":
                    continue
                key = self._msg_key(msg)
                if key in self._exported_keys:
                    continue
                self._exported_keys.add(key)
                items.append((role, content))
        if not items:
            return
        content = "".join(f"# {now_ts} {role}\n{text}\n" for role, text in items)
        try:
            r = cli.post(
                f"{self.base_url}/v1/append",
                json={
                    "session_key": self._session_key or f"hermes-{self._session_id[:12]}",
                    "started_at": now_ts,
                    "agent_id": self.agent_id,
                    "content": content,
                },
                headers={"X-API-Key": self.agent_key},
            )
            if r.status_code != 200:
                logger.warning("sgme append 失败: %s %s", r.status_code, r.text[:150])
        except Exception as e:
            logger.warning("sgme append 异常: %s", e)

    def _append_turn(self, user_content: str, assistant_content: str) -> None:
        cli = self._http()
        if cli is None or not self._probe():
            return
        try:
            from datetime import datetime, timezone

            def _now() -> str:
                return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            # v0.5：started_at 固定为会话开始时刻（initialize 记录），
            # 消息时间戳取各自真实生成时刻（不再统一 now）
            content = ""
            if user_content:
                content += f"# {_now()} user\n{user_content}\n"
            if assistant_content:
                content += f"# {_now()} assistant\n{assistant_content}\n"
            if not content:
                return
            r = cli.post(
                f"{self.base_url}/v1/append",
                json={
                    "session_key": self._session_key or f"hermes-{self._session_id[:12]}",
                    "started_at": self._started_at or _now(),
                    "agent_id": self.agent_id,
                    "content": content,
                },
                headers={"X-API-Key": self.agent_key},
            )
            if r.status_code != 200:
                logger.warning("sgme append 失败: %s %s", r.status_code, r.text[:150])
        except Exception as e:
            logger.warning("sgme append 异常: %s", e)

    def on_session_end(self, messages: List[Dict[str, Any]]) -> None:
        """会话结束：补最后一轮增量 + 触发提炼（/v1/admin/refine/trigger）。

        ST-23③（2026-08-11）：先补导 messages 中尚未导出的消息（_exported_keys
        增量语义，覆盖末轮 append 后新增的消息），再触发提炼。
        提炼可能耗时数分钟（真实 LLM 分块），必须 fire-and-forget：
        独立线程 + 短连接超时，绝不阻塞 Hermes 会话结束流程。
        提炼在 SGME Gateway 侧后台进行，失败由 SGME 批扫兜底。
        """
        if not self.capture_enabled or not self.refine_on_end:
            return
        threading.Thread(target=self._on_session_end_worker, args=(messages or [],), daemon=True).start()

    def _on_session_end_worker(self, messages: List[Dict[str, Any]]) -> None:
        """补最后增量 + 触发提炼（同一后台线程，保证顺序：先落盘后提炼）。"""
        if messages:
            self._append_delta(messages)
        self._trigger_refine()

    def _trigger_refine(self) -> None:
        cli = self._http()
        if cli is None or not self._probe():
            return
        try:
            # 异步端点：SGME 后台线程提炼，立即返回（fire-and-forget）
            r = cli.post(
                f"{self.base_url}/v1/admin/refine/trigger-async",
                json={"limit": 50},
                headers={"X-API-Key": self.admin_key},
                timeout=5.0,
            )
            if r.status_code != 200:
                logger.warning("sgme refine trigger 失败: %s", r.status_code)
        except Exception as e:
            logger.warning("sgme refine trigger 异常: %s", e)

    # ---------- 工具（Agent 主动检索 / 治理：对齐 MCP 64 工具基准） ----------

    def get_tool_schemas(self) -> List[Dict[str, Any]]:
        """暴露 SGME 能力面工具。

        对齐唯一基准 = SGME MCP 工具面（sgme/mcp_server.py，44 个）；
        hermes 侧 2 项永久豁免（agent_onboarding / append）理由见 README。
        ``sgme_credential_get`` 默认不下发（catalog 审核整改：凭据值默认不进对话），
        开启（面板 / SGME_ENABLE_CREDENTIAL_GET=1 / 显式传参）后恢复下发。
        """
        if self.credential_get_enabled:
            return self._TOOL_SCHEMAS
        return [s for s in self._TOOL_SCHEMAS if s.get("name") != "sgme_credential_get"]

    _TOOL_SCHEMAS: List[Dict[str, Any]] = [
        {
            "name": "sgme_memory_search",
            "description": "检索 SGME 记忆池（L1.5 标签化记忆）+ 技能层（默认两层并检）。"
                           "可检索技能层：命中时只返回技能名与触发描述（不含正文），"
                           "配合 sgme_skill_get 取全文后执行。"
                           "用于查找用户的长期事实、偏好、项目历史、决策记录；"
                           "查询不到时返回空，应如实告知「记忆库中未找到」。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索关键词或自然语言问题"},
                    "limit": {"type": "integer", "description": "返回条数（默认 5，最大 20）"},
                    "scopes": {
                        "type": "array", "items": {"type": "string"},
                        "description": "检索层（默认 [memory, skills]；可选 memory/skills/wiki/"
                                       "wiki_pages/sessions）",
                    },
                    "dimensions": {
                        "type": "array", "items": {"type": "string"},
                        "description": "维度过滤（identity/status/focus/goals/ideas 等）",
                    },
                    "match": {"type": "string", "description": "维度匹配语义：any=任一命中 / all=全部命中（默认 any）"},
                },
                "required": ["query"],
            },
        },
        {
            "name": "sgme_conversation_search",
            "description": "检索 SGME 原始会话层（L0 raw，sessions scope，子串/BM25 匹配）。"
                           "用于查找「某次对话的原话」——记忆池是提炼后的事实，本工具是会话原文。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索关键词"},
                    "limit": {"type": "integer", "description": "返回条数（默认 5，最大 20）"},
                },
                "required": ["query"],
            },
        },
        {
            "name": "sgme_inject",
            "description": "拉取 SGME 画像注入（POST /v1/inject）。按 I1 常驻 / I2 信号 / I3 按需分层；"
                           "profile 可选单层 i1/i2/i3 或组合（缺省 i1i2i3）。"
                           "低频使用：切换 profile 会改变注入块，同一会话内请勿反复切换。",
            "parameters": {
                "type": "object",
                "properties": {
                    "profile": {"type": "string", "description": "注入分层：i1 / i2 / i3 及其组合（缺省用插件配置 i1i2i3）"},
                },
                "required": [],
            },
        },
        {
            "name": "sgme_answer",
            "description": "向 SGME 提聚合型问题并直接拿答案（跨会话计数/列举/时序推理，比检索多一步 LLM 合成）。"
                           "适用「我一共提过几次 X」「Y 是什么时候改的」「列出做过 Z 的项目」；"
                           "纯检索请用 sgme_memory_search。会消耗一次服务端 LLM 调用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "自然语言问题"},
                    "question_type": {"type": "string", "description": "题型：temporal 时序 / aggregate 计数列举 / generic 通用（省略自动分派）"},
                    "limit": {"type": "integer", "description": "检索候选条数（默认 8，服务端上限 20）"},
                },
                "required": ["query"],
            },
        },
        {
            "name": "sgme_wiki_search",
            "description": "检索 SGME wiki 知识库页面（含技能手册，执行通道不过滤 skill）。"
                           "用于查找操作手册/经验文档正文；配合 sgme_wiki_pages（列目录）与 "
                           "sgme_wiki_page（按 page_id 拉全文）使用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索关键词或自然语言问题"},
                    "limit": {"type": "integer", "description": "返回条数（默认 10，最大 50）"},
                },
                "required": ["query"],
            },
        },
        {
            "name": "sgme_wiki_pages",
            "description": "列出 SGME 知识库页面（可按 category 过滤，如 skill/sgme、design），返回轻量字段。"
                           "渐进式披露：先列目录判断加载哪本，再用 sgme_wiki_page 按 page_id 拉全文。",
            "parameters": {
                "type": "object",
                "properties": {
                    "category": {"type": "string", "description": "分类过滤（省略列出全部 active 页）"},
                    "limit": {"type": "integer", "description": "返回条数（默认 50，最大 200）"},
                    "offset": {"type": "integer", "description": "分页偏移（默认 0）"},
                },
                "required": [],
            },
        },
        {
            "name": "sgme_wiki_page",
            "description": "按 page_id 拉取 SGME 知识库页面全文（含 frontmatter 与踩坑记录）。"
                           "page_id 来自 sgme_wiki_pages / sgme_wiki_search 返回结果。",
            "parameters": {
                "type": "object",
                "properties": {
                    "page_id": {"type": "string", "description": "页面 id（wiki_pages 返回的 page_id）"},
                },
                "required": ["page_id"],
            },
        },
        {
            "name": "sgme_wiki_page_add",
            "description": "创建 SGME 知识库页面（原样写入，不走 LLM 提炼；同 title+content 幂等 upsert）。"
                           "category 建议 skill/<domain>（技能手册）或 design（设计方案）。"
                           "写入后立即可被 sgme_wiki_search 检索。"
                           "2.1 出处铁律：origin.session_ids / source_url / source_file 三者至少其一，否则 422 拒绝建页。需管理员 Key。",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "页面标题（如「XXX 操作手册」）"},
                    "content": {"type": "string", "description": "页面正文（markdown）"},
                    "category": {"type": "string", "description": "分类（如 skill/sgme、design；可选）"},
                    "tags": {"type": "string", "description": "标签，逗号分隔（可选，如 sgme,运维,踩坑）"},
                    "description": {"type": "string", "description": "摘要（索引用，可选）"},
                    "author": {"type": "string", "description": "作者标识（可选，如 agent 名）"},
                    "origin": {"type": "object", "description": "出处（与 source_url/source_file 三选一）：如 {\"session_ids\": [\"s1\"]}"},
                    "source_url": {"type": "string", "description": "出处 URL（三选一之二）"},
                    "source_file": {"type": "string", "description": "出处文件路径（三选一之三）"},
                    "occurred_at": {"type": "string", "description": "页面事件时间（ISO，可选；会话产物页传会话时间）"},
                    "time_kind": {"type": "string", "description": "时间口径（可选）：stated（会话产物）/ ingested（导入聚合，缺省）"},
                },
                "required": ["title", "content"],
            },
        },
        {
            "name": "sgme_wiki_page_update",
            "description": "按 page_id 更新 SGME 知识库页面（默认 append=true 追加正文，append=false 整体覆盖）。"
                           "用于修正手册内容、追加踩坑记录或更新元数据（title/category/tags/description）。"
                           "2.1 出处追加（可选）：origin 传入时 references 合并去重 + page_version+1，正文不动。需管理员 Key。",
            "parameters": {
                "type": "object",
                "properties": {
                    "page_id": {"type": "string", "description": "页面 id"},
                    "content": {"type": "string", "description": "要写入的正文（append=true 时追加到末尾）"},
                    "append": {"type": "boolean", "description": "默认 true 追加；false 整体覆盖"},
                    "title": {"type": "string", "description": "新标题（可选）"},
                    "category": {"type": "string", "description": "新分类（可选）"},
                    "tags": {"type": "string", "description": "新标签，逗号分隔（可选）"},
                    "description": {"type": "string", "description": "新摘要（可选）"},
                    "author": {"type": "string", "description": "作者标识（可选）"},
                    "origin": {"type": "object", "description": "出处（可选，出处追加）：如 {\"session_ids\": [\"s1\"]}"},
                    "occurred_at": {"type": "string", "description": "页面事件时间（ISO，可选）"},
                    "time_kind": {"type": "string", "description": "时间口径（可选）：stated / ingested"},
                },
                "required": ["page_id", "content"],
            },
        },
        {
            "name": "sgme_wiki_evolve_trigger",
            "description": "手动触发 SGME 自进化（会话经验 → 写回 wiki 手册）。"
                           "本适配器每轮结束已自动触发，本工具用于补触发（如指定会话立即提炼）。"
                           "服务端有费用门禁与规则闸门兜底（消息块不足会跳过），但仍会计入 LLM 调用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "session_key": {"type": "string", "description": "指定会话（如 hermes-<会话id>）；省略由服务端按游标处理"},
                    "min_rounds": {"type": "integer", "description": "费用门禁：会话消息块下限（默认 5）"},
                },
                "required": [],
            },
        },
        {
            "name": "sgme_memory_get",
            "description": "查询单条 SGME 记忆详情（内容/维度/状态 + 溯源 + 归档链）。"
                           "memory_id 来自 sgme_memory_search 结果，用于核实记忆准确性。",
            "parameters": {
                "type": "object",
                "properties": {
                    "memory_id": {"type": "string", "description": "记忆 id（memory_search 返回）"},
                },
                "required": ["memory_id"],
            },
        },
        {
            "name": "sgme_memory_reject",
            "description": "标记记忆「不采用」（用户指出记忆有误时调用；不删除、可恢复，之后不再注入/检索）。"
                           "幂等（重复调用更新理由）。需管理员 Key。",
            "parameters": {
                "type": "object",
                "properties": {
                    "memory_id": {"type": "string", "description": "记忆 id"},
                    "reason": {"type": "string", "description": "纠错理由（用户说明的错误原因）"},
                },
                "required": ["memory_id"],
            },
        },
        {
            "name": "sgme_memory_unreject",
            "description": "撤销记忆的「不采用」标记，恢复为 active（重新参与注入与检索）。"
                           "用于 sgme_memory_reject 误操作后的恢复。需管理员 Key。",
            "parameters": {
                "type": "object",
                "properties": {
                    "memory_id": {"type": "string", "description": "记忆 id"},
                },
                "required": ["memory_id"],
            },
        },
        {
            "name": "sgme_memory_delete",
            "description": "逻辑删除记忆（D-44 两态收口 T-420；仅 logical：status=rejected + user_delete + 审计，"
                           "数据保留、退出主注入，可经 sgme_memory_unreject 恢复）。"
                           "彻底删除（purge）不经适配器：仅管理员走 WebUI 现场确认（D-54 两道门）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "memory_id": {"type": "string", "description": "记忆 id"},
                    "reason": {"type": "string", "description": "删除原因（可选；缺省落 user_delete）"},
                },
                "required": ["memory_id"],
            },
        },
        {
            "name": "sgme_review_list",
            "description": "查看 SGME 待审记忆队列：提炼产物置信度不足时打 needs_review=1 闸门，"
                           "暂不进主注入，需人工逐条放行或拒绝。D-30/D21-22：7 天未处理的会被自动消化"
                           "（转低权注入或丢弃，不再保守直存），建议定期来看一眼别让队列积压。需管理员 Key。",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "页大小 1-200（默认 50）"},
                    "offset": {"type": "integer", "description": "跳过条数（分页翻页用，默认 0）"},
                    "dimension": {"type": "string", "description": "按维度过滤（注册表 id，如 identity/goals/status；省略=全部）"},
                },
                "required": [],
            },
        },
        {
            "name": "sgme_review_approve",
            "description": "放行一条 SGME 待审记忆：needs_review 置 0，恢复进主注入与检索。"
                           "与用户核对内容无误后再放行；可附 note 备注溯源。幂等。需管理员 Key。",
            "parameters": {
                "type": "object",
                "properties": {
                    "memory_id": {"type": "string", "description": "待审记忆 id（sgme_review_list 可见）"},
                    "note": {"type": "string", "description": "放行备注（可选，追加进该记忆的 notes）"},
                },
                "required": ["memory_id"],
            },
        },
        {
            "name": "sgme_review_reject",
            "description": "拒绝一条 SGME 待审记忆：软删（status=rejected，不物理删除，可恢复）。"
                           "⚠️ 必须给 reason 说明理由（如与既有记忆冲突/信息过期/误提炼）。幂等。需管理员 Key。",
            "parameters": {
                "type": "object",
                "properties": {
                    "memory_id": {"type": "string", "description": "待审记忆 id（sgme_review_list 可见）"},
                    "reason": {"type": "string", "description": "拒绝理由（必填，落 reject_reason 可溯源）"},
                },
                "required": ["memory_id", "reason"],
            },
        },
        {
            "name": "sgme_review_auto_resolve",
            "description": "触发 SGME 待审队列超期自动消化（D21-22）：超过 N 天（默认 7）无人处理的待审记忆"
                           "按 action 处置——low_weight=转 inferred 低权注入（绝不写 confirmed）/"
                           "discard=软删（可恢复）；action 缺省读服务端配置（出厂 low_weight）。"
                           "只处置 status=active 的行（已软删的不再动）。"
                           "每日由梦境步骤执行，但受 dream.auto_resolve.enabled 控制，出厂默认关"
                           "（关 = 只统计候选条数、不处置）；本工具用于手动提前消化或核查结果。需管理员 Key。",
            "parameters": {
                "type": "object",
                "properties": {
                    "days": {"type": "integer", "description": "超期天数阈值（默认 7，≥1）"},
                    "action": {
                        "type": "string",
                        "enum": ["low_weight", "discard"],
                        "description": "显式处置动作（low_weight=低权注入 / discard=软删）；缺省读服务端配置",
                    },
                },
                "required": [],
            },
        },
        {
            "name": "sgme_near_dup_list",
            "description": "查看 SGME 近似重复隔离区（灰区）：提炼时判定「像重复但拿不准」的新记忆"
                           "不进记忆池、暂存此处，等人工判是重复还是独立事实。每条带 matched_content"
                           "（被撞上的既有记忆原文）供左右对照。需管理员 Key。",
            "parameters": {
                "type": "object",
                "properties": {
                    "status": {"type": "string", "description": "pending/discarded/restored（默认 pending）"},
                    "limit": {"type": "integer", "description": "页大小 1-200（默认 50）"},
                    "offset": {"type": "integer", "description": "跳过条数（默认 0）"},
                },
                "required": [],
            },
        },
        {
            "name": "sgme_near_dup_discard",
            "description": "丢弃一条灰区隔离记录：确认是重复，不写进记忆池。reason 可选但建议填"
                           "（落 discard_reason，调阈值时靠它回算「丢掉的是哪类」）。需管理员 Key。",
            "parameters": {
                "type": "object",
                "properties": {
                    "qid": {"type": "integer", "description": "隔离行 ID（sgme_near_dup_list 可见）"},
                    "reason": {"type": "string", "description": "丢弃理由（可选）"},
                },
                "required": ["qid"],
            },
        },
        {
            "name": "sgme_near_dup_restore",
            "description": "放行一条灰区隔离记录：判定其实是独立事实，补录进记忆池并即时回填向量。"
                           "reason 可选（落 restore_reason）。已补录过的行会报错，不重复补录。需管理员 Key。",
            "parameters": {
                "type": "object",
                "properties": {
                    "qid": {"type": "integer", "description": "隔离行 ID（sgme_near_dup_list 可见）"},
                    "reason": {"type": "string", "description": "放行理由（可选）"},
                },
                "required": ["qid"],
            },
        },
        {
            "name": "sgme_card_list",
            "description": "查看 core 记忆卡（D-79）：关于用户本人的稳定事实——身份/家庭/作息/偏好/协作准则/目标，"
                           "这是每次注入必带的那批信息。返回六张卡内容 + 槽位定义 + 字数上限。需管理员 Key。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
        {
            "name": "sgme_card_update",
            "description": "写 core 记忆卡的一个槽位（覆盖式更新，旧值进历史）。card_id/slot_key 见 sgme_card_list 的 schema；"
                           "family 的「成员」是多值槽（传数组）。value 传空 = 清除该槽位。"
                           "⚠️ 只装「人」不装「事」：项目进度与技术细节走记忆池，不要写卡；写卡需用户明确授权。需管理员 Key。",
            "parameters": {
                "type": "object",
                "properties": {
                    "card_id": {"type": "string", "description": "卡 id：identity/family/routine/preferences/principles/goals"},
                    "slot_key": {"type": "string", "description": "槽位名（见 sgme_card_list 的 schema）"},
                    "value": {"type": "string", "description": "值；多值槽用换行或 JSON 数组字符串"},
                    "reason": {"type": "string", "description": "修改理由（可选，写进历史）"},
                },
                "required": ["card_id", "slot_key"],
            },
        },
        {
            "name": "sgme_card_history",
            "description": "core 记忆卡修改历史（谁在何时改了什么、为什么）。需管理员 Key。",
            "parameters": {
                "type": "object",
                "properties": {
                    "card_id": {"type": "string", "description": "只看某张卡（省略=全部）"},
                    "limit": {"type": "integer", "description": "条数（默认 50）"},
                },
                "required": [],
            },
        },
        {
            "name": "sgme_refine_trigger",
            "description": "同步触发提炼：给 file_id 提炼单个会话原文，或扫 status=new 批量提炼。"
                           "⚠️ 同步阻塞直到完成且真实消耗 LLM 额度；批量任务优先用 sgme_refine_batch（异步）。"
                           "仅在用户明确要求立即提炼时调用。需管理员 Key。",
            "parameters": {
                "type": "object",
                "properties": {
                    "file_id": {"type": "string", "description": "单个会话原文 id；省略则批量扫 status=new"},
                    "limit": {"type": "integer", "description": "批量上限（默认 100）"},
                },
                "required": [],
            },
        },
        {
            "name": "sgme_refine_batch",
            "description": "异步批量提炼：后台线程执行，立即返回排队结果（不阻塞对话）。"
                           "⚠️ 会真实消耗 LLM 额度；仅在用户明确要求补提炼时调用。需管理员 Key。",
            "parameters": {
                "type": "object",
                "properties": {
                    "file_id": {"type": "string", "description": "只提炼该文件；省略则批量扫 status=new"},
                    "limit": {"type": "integer", "description": "批量上限（默认 100）"},
                },
                "required": [],
            },
        },
        {
            "name": "sgme_refine_status",
            "description": "查看 SGME 提炼状态：最近提炼批次记录（含 error/running）。"
                           "用于排查「会话入库了但没变成记忆」——看队列是否堆积、最近批次是否报错。需管理员 Key。",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "返回最近批次条数（默认 10）"},
                    "status": {"type": "string", "description": "只看该状态的批次：running/ok/error（省略=全部）"},
                },
                "required": [],
            },
        },
        {
            "name": "sgme_stats",
            "description": "SGME 统计概览：记忆总数/归档数、原始文件各状态计数、维度分布、提炼水位、已注册 agent。"
                           "用户问「记忆库现在多少条」「哪些维度用得最多」时用。需管理员 Key。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
        {
            "name": "sgme_health",
            "description": "SGME 健康自检：服务版本、LLM 可用性、提炼水位与是否停摆、向量库水位。"
                           "排查「记忆检索没结果」「刚说的话没进记忆」时先跑本工具定位是哪一环断了。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
        {
            "name": "sgme_config_get",
            "description": "读取 SGME 服务端运行时配置（整体读或按段读：l2_extraction/scene_aggregate/refine/search/backup 等）。"
                           "用于核实服务端实际生效的配置值。需管理员 Key。",
            "parameters": {
                "type": "object",
                "properties": {
                    "section": {"type": "string", "description": "配置段名（l2_extraction/scene_aggregate/refine/search/backup）；省略返回全部"},
                },
                "required": [],
            },
        },
        {
            "name": "sgme_config_update",
            "description": "更新 SGME 服务端配置段（部分更新，合并后落盘并热生效）。"
                           "⚠️ 会改变记忆引擎的实际运行行为且立即生效，仅在用户明确要求时调用，"
                           "不确定当前值先用 sgme_config_get 读。需管理员 Key。",
            "parameters": {
                "type": "object",
                "properties": {
                    "section": {"type": "string", "description": "要更新的配置段名（l2_extraction/scene_aggregate/refine/search/backup）"},
                    "values": {"type": "object", "description": "该段的键值对（只传要改的键，未传的保留）"},
                },
                "required": ["section", "values"],
            },
        },
        {
            "name": "sgme_idea_add",
            "description": "添加创意到 SGME 创意池（仅当用户主动提出创意时才记录——不要自行发散）。"
                           "创意长期保存（无 TTL）；删除/升格由用户在 WebUI 操作。需管理员 Key。",
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {"type": "string", "description": "创意内容（一句话概括）"},
                    "priority": {"type": "integer", "description": "优先级 0-100（默认 50）"},
                    "source_ref": {"type": "string", "description": "溯源标识（可选，如会话主题）"},
                },
                "required": ["content"],
            },
        },
        {
            "name": "sgme_demand_create",
            "description": "登记待办到 SGME 待办池（跨项目统一待办）。"
                           "会话中遇到用户要办的事/项目任务/后续跟进事项，主动调用本工具登记，不要只留在对话里。"
                           "project_id 是自由标记（未登记项目也允许）。需管理员 Key。",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "待办标题（一句概括）"},
                    "content": {"type": "string", "description": "详情（可选）"},
                    "priority": {"type": "integer", "description": "优先级 0-100（默认 50）"},
                    "project_id": {"type": "string", "description": "关联项目 id（自由标记，一律大写，可选）"},
                    "source_ref": {"type": "string", "description": "溯源标识（可选）"},
                },
                "required": ["title"],
            },
        },
        {
            "name": "sgme_project_register",
            "description": "登记/创建项目到 SGME 项目池（仅当用户主动提出立项/创建时调用；upsert，二次登记=更新）。"
                           "project_id 用纯英文且一律大写；新建时 path 必填。需管理员 Key。",
            "parameters": {
                "type": "object",
                "properties": {
                    "project_id": {"type": "string", "description": "项目 id（纯英文，一律大写，如 DHVS）"},
                    "path": {"type": "string", "description": "项目本地路径（新建时必填）"},
                    "name": {"type": "string", "description": "项目显示名（可选）"},
                    "git_repo": {"type": "string", "description": "git 仓库地址（可选）"},
                    "milestone": {"type": "string", "description": "当前里程碑（可选）"},
                },
                "required": ["project_id"],
            },
        },
        {
            "name": "sgme_project_card_get",
            "description": "读项目卡（D-100）：返回 card/exists/schema。exists=false 表示项目已登记但尚未建卡"
                           "（不是错误）。注入块里项目卡的 items 形状是 {slot,label,values}，与其它块 items[].content 不同。",
            "parameters": {
                "type": "object",
                "properties": {
                    "project_id": {"type": "string", "description": "项目 id（纯英文，通常大写）"},
                },
                "required": ["project_id"],
            },
        },
        {
            "name": "sgme_project_card_update",
            "description": "人工改项目卡一个槽位（D-100）：整槽覆盖，value=null 清空并留痕。"
                           "6 槽位 goal/stage/decisions/blockers/stack/next；写卡属管理面，需管理员 Key。",
            "parameters": {
                "type": "object",
                "properties": {
                    "project_id": {"type": "string", "description": "项目 id"},
                    "slot_key": {"type": "string", "description": "槽位名（goal/stage/decisions/blockers/stack/next）"},
                    "value": {"type": "string", "description": "新值；多值槽（stage/decisions/blockers/stack）可用换行或 JSON 数组字符串传多条；不传或 null 表示清空该槽"},
                    "reason": {"type": "string", "description": "可选理由（落历史留痕）"},
                },
                "required": ["project_id", "slot_key"],
            },
        },
        {
            "name": "sgme_signal_pull",
            "description": "拉取 SGME 未消费关怀信号（care_*：待办到期/情绪/过劳/每日）。"
                           "会话开始时调用一次，只拉取不消费；拿到事件后用 sgme_signal_claim "
                           "原子认领 → 关怀用户 → sgme_signal_ack 写回执（谁消费谁标记）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "返回条数（默认 20，最大 20）"},
                },
                "required": [],
            },
        },
        {
            "name": "sgme_signal_claim",
            "description": "原子认领关怀信号（谁消费谁标记）。认领成功后应关怀用户，"
                           "再调 sgme_signal_ack 写回执；已被他人消费时返回 409，跳过即可。",
            "parameters": {
                "type": "object",
                "properties": {
                    "event_id": {"type": "string", "description": "信号事件 id（来自 sgme_signal_pull 结果）"},
                },
                "required": ["event_id"],
            },
        },
        {
            "name": "sgme_signal_ack",
            "description": "写关怀信号消费回执（claimed/acked/failed）。"
                           "认领后处理完调用，报告处理结果供溯源。",
            "parameters": {
                "type": "object",
                "properties": {
                    "event_id": {"type": "string", "description": "信号事件 id"},
                    "status": {"type": "string", "description": "回执状态（默认 acked；可选 claimed/acked/failed）"},
                    "result": {"type": "string", "description": "处理结果摘要（如「已转告用户，提醒喝水」）"},
                },
                "required": ["event_id"],
            },
        },
        {
            "name": "sgme_signal_clear",
            "description": "批量清空 SGME 未消费信号（全部标记已消费，幂等；二次调用 consumed=0）。"
                           "用于信号堆积时的一次性清理。⚠️ 清空后 pull 不再推送这些信号——"
                           "仅在用户明确要求清理时调用。需管理员 Key。",
            "parameters": {
                "type": "object",
                "properties": {
                    "signal_type": {"type": "string", "description": "只清空该类型（如 anomaly_warn）；省略=全部类型"},
                    "subscriber_id": {"type": "string", "description": "同步推进该订阅者的持久游标（如 hermes）；省略则不推进"},
                },
                "required": [],
            },
        },
        {
            "name": "sgme_role_list",
            "description": "列出 SGME 可用角色模板（管家/伴侣/朋友/导师，含人设摘要）。"
                           "会话开始（或用户指定角色）时调用；选定后调 sgme_role_assemble 拿人设——换皮不换芯。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
        {
            "name": "sgme_role_assemble",
            "description": "装配角色沟通提示词（角色卡 system_prompt + persona + 关怀策略 + 可选画像）。"
                           "role_id 来自 sgme_role_list；产物作为风格指引使用——按角色语气说话，"
                           "但记忆与事实以记忆池为准。服务端已渲染 {{char}}/{{user}} 宏（render=true）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "role_id": {"type": "string", "description": "角色 id（sgme_role_list 返回）"},
                    "inject_mode": {"type": "string", "description": "兼容开关：非空即附加默认 I1/I2/I3 画像（省略不带画像）"},
                },
                "required": ["role_id"],
            },
        },
        {
            "name": "sgme_role_active_get",
            "description": "读取当前沟通角色（未设置返回 role_id=null）。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
        {
            "name": "sgme_role_active_set",
            "description": "设置当前沟通角色（换皮不换芯：只换沟通外皮，记忆池不动）。"
                           "role_id 必须存在（sgme_role_list 可见）；用户要求切换角色时调用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "role_id": {"type": "string", "description": "角色 id（sgme_role_list 返回）"},
                },
                "required": ["role_id"],
            },
        },
        {
            "name": "sgme_persona_fill",
            "description": "人设懒补全（D-76）：用户追问角色人生中没写过的细节时调用——"
                           "查档案命中直接用；未命中生成类型级背景+冲突检查+写回角色卡。"
                           "用 answer 回答用户；status=unset 表示冲突补不了（答「这个我没提过」）。"
                           "角色人生事实只写角色卡，永不写记忆池。",
            "parameters": {
                "type": "object",
                "properties": {
                    "role_id": {"type": "string", "description": "角色 id（sgme_role_list 返回）"},
                    "question": {"type": "string", "description": "用户的追问原文"},
                },
                "required": ["role_id", "question"],
            },
        },
        {
            "name": "sgme_guard_reply",
            "description": "越界三级后果（D-77）：角色回复发送前调用，自检并改写越界表述。"
                           "命中禁用项（身份自曝/客服腔/愧疚挽留/编造专名）→ 记录角色卡并改写一次；"
                           "status=clean 原样发送，status=rewritten 用返回的 reply 发送（不要发 original）。"
                           "constraint 非空时把该约束附加到本会话后续回复上下文。",
            "parameters": {
                "type": "object",
                "properties": {
                    "role_id": {"type": "string", "description": "角色 id（sgme_role_list 返回）"},
                    "reply": {"type": "string", "description": "角色待发送的回复原文"},
                    "session_id": {"type": "string", "description": "会话标识（可选；用于同会话越界阈值）"},
                },
                "required": ["role_id", "reply"],
            },
        },
        {
            "name": "sgme_role_save",
            "description": "新建/更新角色卡（让 AI 帮用户设置角色提示词；换皮不换芯）。"
                           "role_id 省略时按 name 生成 id；更新既有卡会保留其性格/开场白等其它字段。"
                           "设置「当前角色」用 sgme_role_active_set。",
            "parameters": {
                "type": "object",
                "properties": {
                    "system_prompt": {"type": "string", "description": "角色提示词正文（system prompt）"},
                    "name": {"type": "string", "description": "角色名（如「小秘书」；role_id 省略时用于生成 id）"},
                    "role_id": {"type": "string", "description": "角色 id（小写字母/数字/连字符；省略=按 name 生成）"},
                    "description": {"type": "string", "description": "角色简介（可选）"},
                },
                "required": ["system_prompt"],
            },
        },
        {
            "name": "sgme_role_delete",
            "description": "归档角色卡（移入 .archive/，原件永不删）。删除前先与用户确认该角色不再使用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "role_id": {"type": "string", "description": "角色 id（sgme_role_list 返回）"},
                },
                "required": ["role_id"],
            },
        },
        {
            "name": "sgme_skill_search",
            "description": "检索 SGME 技能库（BM25+向量融合，全量技能）。需要某项专业能力但不确定有没有时必用。"
                           "只返回技能名与触发描述（不含正文）——选定后调 sgme_skill_get 取全文再执行，"
                           "不要凭空编造操作步骤。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索关键词或能力描述（如「docker 部署」「pdf 提取」）"},
                    "limit": {"type": "integer", "description": "返回条数（默认 5，最大 20）"},
                },
                "required": ["query"],
            },
        },
        {
            "name": "sgme_skill_digest",
            "description": "查看技能摘要（L1）：frontmatter 字段 + 正文小节骨架 + uses 依赖清单。"
                           "用于执行前审核——先看骨架判断是否对症、有没有依赖要一并拉，再决定要不要 sgme_skill_get 全文。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "技能名（sgme_skill_search 返回，kebab-case）"},
                },
                "required": ["name"],
            },
        },
        {
            "name": "sgme_skill_get",
            "description": "拉取技能全文（L2）并注入上下文——拿到后按其步骤执行，不要凭空编造。"
                           "正文较长时传 section 只取该标题下的内容省 token（节名不对会 404，先 sgme_skill_digest 看骨架）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "技能名（sgme_skill_search / sgme_skill_digest 返回）"},
                    "section": {"type": "string", "description": "只取该小节，传标题文本如「前置条件」（带 # 前缀会自动剥离）"},
                },
                "required": ["name"],
            },
        },
        {
            "name": "sgme_skill_materialize",
            "description": "把 SGME 技能落盘为**本地**真文件：字节保真写盘 <HERMES_HOME>/plugin-data/sgme/skills/<name>/，返回本地 path 与 sha256。"
                           "走技能库包通道 + 两级缓存（目录版本短路 + package_sha256 比对）：已是最新时零下载。"
                           "dest_dir 参数已停用（落盘根固定，防绕过写保护）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "技能名（kebab-case）"},
                    "dest_dir": {"type": "string", "description": "目标目录（技能写到 <dest_dir>/<name>/SKILL.md，服务端路径）"},
                },
                "required": ["name", "dest_dir"],
            },
        },
        {
            "name": "sgme_skill_list",
            "description": "列出 SGME 技能库索引（L0：name/description/category，分页浏览全量）。"
                           "不确定有没有某个技能时用 sgme_skill_search 更精准；本工具适合浏览摸底。",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "返回条数（默认 50）"},
                    "offset": {"type": "integer", "description": "分页偏移（默认 0）"},
                },
                "required": [],
            },
        },
        {
            "name": "sgme_skill_coldstart",
            "description": "拉取技能冷启动包：仅注入《技能检索协议》+ SGME 操作手册（全量技能不预载）。"
                           "会话开始调一次即知道「要用技能时先检索、再拉全文」的正确姿势。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
        {
            "name": "sgme_skill_put",
            "description": "写入/覆盖 SGME 技能（content 传 SKILL.md 全文，服务端自动解析 frontmatter）。"
                           "⚠️ 服务端过 lint 门禁 + 三层查重后落盘并提交技能源仓（同名同内容/同内容异名会被拒）。"
                           "仅在用户明确要求沉淀技能时调用；写入前先 sgme_skill_search 查重。需管理员 Key。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "技能名（kebab-case）"},
                    "content": {"type": "string", "description": "SKILL.md 全文（含 frontmatter）"},
                    "skip_limits": {"type": "boolean", "description": "超限从拒绝降为警告（仅历史存量整体入库用，默认 false）"},
                },
                "required": ["name", "content"],
            },
        },
        {
            "name": "sgme_skill_delete",
            "description": "删除 SGME 技能：默认软删（标记 deprecated，可恢复）；hard=true 物理删目录。"
                           "⚠️ 有入向 uses 引用时服务端会拒绝，需 force=true 强制——属破坏性操作，"
                           "仅在用户明确要求删除时才调用。需管理员 Key。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "技能名"},
                    "hard": {"type": "boolean", "description": "物理删除（默认 false=软删标记 deprecated）"},
                    "force": {"type": "boolean", "description": "强制清理入向引用后删除（默认 false）"},
                },
                "required": ["name"],
            },
        },
        {
            "name": "sgme_skill_rename",
            "description": "技能改名（墓碑制：写新名副本 + 旧位置留 superseded_by 墓碑，永不原地改名）。"
                           "⚠️ 新名已占用或过不了门禁会被拒；仅在用户明确要求改名时调用。需管理员 Key。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "旧技能名"},
                    "new_name": {"type": "string", "description": "新技能名（kebab-case）"},
                },
                "required": ["name", "new_name"],
            },
        },
        {
            "name": "sgme_skill_catalog_version",
            "description": "技能目录版本（两级缓存第 1 级，<100 字节）。批量比对技能前先调："
                           "与本地记录的目录版本相同就零请求复用本地目录（几百个技能逐条比对会变成几百次请求）。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
        {
            "name": "sgme_skill_manifest",
            "description": "单技能缓存清单（两级缓存第 2 级）：package_sha256 相同即复用本地副本（零整包传输）；"
                           "files[] 列出全部附件（references/scripts/assets，含 sha256/size）。"
                           "判断「要不要重拉」或「这个技能带哪些附件」时用；附件原文用 sgme_skill_file_get。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "技能名（kebab-case）"},
                },
                "required": ["name"],
            },
        },
        {
            "name": "sgme_skill_file_get",
            "description": "读技能附件原文（references/scripts/assets）：技能正文用 sgme_skill_get，"
                           "正文里引用的 references/x.md、scripts/y.py 用本工具取。"
                           "二进制或超过 64 KiB 只返回 path/size/sha256 摘要并指路 HTTP 原字节通道。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "技能名（kebab-case）"},
                    "relpath": {"type": "string", "description": "相对技能目录的路径，如 references/notes.md"},
                },
                "required": ["name", "relpath"],
            },
        },
        {
            "name": "sgme_skill_file_put",
            "description": "写入技能附件（references/ scripts/ assets/ 白名单；需管理员 Key）。"
                           "给已存在的技能补参考手册/脚本时用——sgme_skill_put 只带 SKILL.md 正文，"
                           "附件没有通道会让正文里的 references/ 引用断链（先建技能再补附件）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "技能名（kebab-case，必须已存在）"},
                    "relpath": {"type": "string", "description": "相对路径，首段必须在 references/ scripts/ assets/ 内"},
                    "content": {"type": "string", "description": "文件全文（UTF-8 文本）"},
                },
                "required": ["name", "relpath", "content"],
            },
        },
        {
            "name": "sgme_skill_lint",
            "description": "技能格式预检（只校验不入库，需管理员 Key）：返回 ok / errors / warnings / violations。"
                           "准备 sgme_skill_put 前先跑，省一次被 lint 门禁拦下的失败写；纯只读，可反复调用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "技能名（kebab-case）"},
                    "content": {"type": "string", "description": "SKILL.md 全文（含 frontmatter）"},
                },
                "required": ["name", "content"],
            },
        },
        {
            "name": "sgme_skill_nomination_list",
            "description": "技能提名队列（D21-34/D21-39，Agent Key）：route=skill 的 pending 指针"
                           "（含 age_days）+ 状态计数；查询时服务端按 skills.nominations_retention_days "
                           "惰性过期（默认 30 天）。看到待采纳的方法后，凭 nomination_id 调 "
                           "sgme_skill_nomination_adopt 提交 SKILL.md 全文。",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "返回条数（默认 50，最大 500）"},
                },
                "required": [],
            },
        },
        {
            "name": "sgme_skill_nomination_adopt",
            "description": "采纳技能提名（D21-34/D21-39，Agent Key）：凭 nomination_id 提交 SKILL.md "
                           "全文。content 必填、≤8K、过技能 gates（frontmatter/大小/kebab-case）、"
                           "frontmatter 禁声明 scripts、且与指针摘录至少一个完整句子重合（≥10 字）；"
                           "成功 = 指针 adopted + 技能候选 pending（人审 promote 后才进检索主面）；"
                           "幂等键 = nomination_id。",
            "parameters": {
                "type": "object",
                "properties": {
                    "nomination_id": {"type": "string", "description": "提名指针 id（sgme_skill_nomination_list 返回）"},
                    "content": {"type": "string", "description": "SKILL.md 全文（含 frontmatter）"},
                },
                "required": ["nomination_id", "content"],
            },
        },
        {
            "name": "sgme_credential_list",
            "description": "列出 SGME 凭据库的键名与元数据（不含值；EP-11，需凭据模块已启用）。"
                           "想知道「有哪些凭据可用」时用；取值走 sgme_credential_get 或 sgme-cred run 注入。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
        {
            "name": "sgme_credential_get",
            "description": "取凭据单值（EP-11，需凭据模块已启用）。⚠️ 值不得进入对话正文——标准姿势是"
                           "客户端注入（sgme-cred run，值不落盘不进对话）；本工具仅限「必须显式查看」场景，"
                           "取用后勿复述值（值经会话上下文将沿 L0 与云端模型链路扩散，不可回收）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "凭据键名（sgme_credential_list 可见）"},
                },
                "required": ["name"],
            },
        },
    ]

    # ---------- 工具实现（统一 HTTP 桥接；一切失败结构化返回，绝不抛异常） ----------

    def _request(
        self,
        method: str,
        path: str,
        *,
        key: Optional[str] = "agent",
        params: Optional[Dict[str, Any]] = None,
        json_body: Any = None,
        timeout: Optional[float] = None,
    ) -> "tuple[Optional[Any], Optional[str]]":
        """统一 HTTP 调用：返回 (data, error)；任何异常都转 error，不抛。

        key："agent" 用 Agent Key / "admin" 用管理员 Key / None 免鉴权（仅 /v1/health）。
        客户端 trust_env=False（防代理劫持回环请求，项目铁律）。
        """
        cli = self._http()
        if cli is None:
            return None, "httpx 不可用（插件依赖缺失）"
        headers: Dict[str, str] = {}
        if key == "agent":
            headers["X-API-Key"] = self.agent_key
        elif key == "admin":
            headers["X-API-Key"] = self.admin_key
        sender = getattr(cli, str(method).lower(), None)
        if sender is None:
            return None, f"客户端不支持 {method} 请求"
        kwargs: Dict[str, Any] = {"headers": headers, "timeout": timeout or self.timeout}
        if params:
            kwargs["params"] = params
        if json_body is not None:
            kwargs["json"] = json_body
        try:
            r = sender(f"{self.base_url}{path}", **kwargs)
        except Exception as e:
            return None, f"SGME Gateway 不可达: {e}"
        if not 200 <= int(getattr(r, "status_code", 0)) < 300:
            detail = str(getattr(r, "text", "") or "")[:200]
            return None, f"SGME 返回 {r.status_code}: {detail}"
        try:
            return r.json(), None
        except Exception as e:
            return None, f"响应解析失败: {e}"

    def _request_bytes(
        self, path: str, *, key: str = "agent", timeout: Optional[float] = None
    ) -> "tuple[Optional[bytes], Dict[str, str], Optional[str]]":
        """原始字节 GET（附件读用）：返回 (body, headers, error)。

        ``_request`` 只解 JSON，二进制附件（octet-stream）会解析失败；
        本方法保留原字节 + 小写化响应头，供上层判定文本/二进制并取 X-File-Sha256。
        """
        cli = self._http()
        if cli is None:
            return None, {}, "httpx 不可用（插件依赖缺失）"
        headers = {"X-API-Key": self.admin_key if key == "admin" else self.agent_key}
        try:
            r = cli.get(f"{self.base_url}{path}", headers=headers,
                        timeout=timeout or self.timeout)
        except Exception as e:
            return None, {}, f"SGME Gateway 不可达: {e}"
        if not 200 <= int(getattr(r, "status_code", 0)) < 300:
            detail = str(getattr(r, "text", "") or "")[:200]
            return None, {}, f"SGME 返回 {r.status_code}: {detail}"
        raw = getattr(r, "content", None)
        if raw is None:
            raw = b""
        resp_headers = {str(k).lower(): v for k, v in (getattr(r, "headers", {}) or {}).items()}
        return bytes(raw), resp_headers, None

    @staticmethod
    def _ok(payload: Any) -> str:
        """工具成功返回：JSON 字符串（Hermes 工具层约定返回值类型）。"""
        return json.dumps(payload, ensure_ascii=False, default=str)

    @staticmethod
    def _err(message: str) -> str:
        """工具失败返回：结构化错误（不抛异常，不阻塞 Hermes 主流程）。"""
        return json.dumps({"error": message}, ensure_ascii=False)

    @staticmethod
    def _ok_receipt(data: Any) -> str:
        """登记类工具回执**精简**（T-204 D0：输入侧防污染）。

        背景：工具返回值会进入会话上下文，随下一轮 ``append`` 写入 L0，再被 L1
        当「用户事实」提炼 → 生产实证残迹 ``…已建档（source_ref=「hermes 会话…」），
        priority=70``。登记类回执里的 ``priority`` / ``source_ref`` / ``content``
        等结构化字段本就不是事实，回显即污染源。

        故只保留 id 类与 status，其余一律不回显（信息不丢：需要详情走对应查询工具）。
        """
        if not isinstance(data, dict):
            return SGMEProvider._ok({"status": "ok"})
        out: Dict[str, Any] = {"status": "ok"}
        for key in ("demand_id", "idea_id", "project_id", "page_id", "memory_id"):
            if key in data:
                out[key] = data[key]
        return SGMEProvider._ok(out)

    def _t_search(self, args: Dict[str, Any]) -> str:
        """sgme_memory_search：统一检索（默认 memory + skills 两层，可按 scopes 覆盖）。"""
        query = _arg_str(args, "query", 200)
        if not query:
            return self._err("缺少 query")
        scopes = _pick_scopes(args.get("scopes")) or list(_DEFAULT_SEARCH_SCOPES)
        limit = _clamp_limit(args.get("limit"), 5, 20)
        body: Dict[str, Any] = {"query": query, "scopes": scopes, "limit": limit}
        dimensions = args.get("dimensions")
        if isinstance(dimensions, (list, tuple)) and dimensions:
            body["dimensions"] = [str(d).strip() for d in dimensions if str(d).strip()]
        match = _arg_str(args, "match")
        if match in ("any", "all"):
            body["match"] = match
        data, err = self._request("POST", "/v1/search", json_body=body)
        if err:
            return self._err(f"检索失败: {err}")
        results = data.get("results") if isinstance(data, dict) else None
        results = results or []
        return self._ok({
            "query": query, "scopes": scopes,
            "count": len(results), "results": results[:limit],
        })

    def _t_conversation_search(self, args: Dict[str, Any]) -> str:
        """sgme_conversation_search：L0 原始会话层检索（sessions scope）。"""
        query = _arg_str(args, "query", 200)
        if not query:
            return self._err("缺少 query")
        limit = _clamp_limit(args.get("limit"), 5, 20)
        data, err = self._request(
            "POST", "/v1/search",
            json_body={"query": query, "scopes": ["sessions"], "limit": limit},
        )
        if err:
            return self._err(f"会话检索失败: {err}")
        results = data.get("results") if isinstance(data, dict) else None
        results = results or []
        return self._ok({
            "query": query, "scopes": ["sessions"],
            "count": len(results), "results": results[:limit],
        })

    def _t_inject(self, args: Dict[str, Any]) -> str:
        """sgme_inject：按 I1/I2/I3 分层拉取画像（POST /v1/inject）。"""
        profile = _arg_str(args, "profile") or self.inject_profile
        data, err = self._request(
            "POST", "/v1/inject", json_body={"profile": profile},
        )
        if err:
            return self._err(f"画像注入失败: {err}")
        if not isinstance(data, dict):
            return self._ok({"profile": profile, "blocks": []})
        out = dict(data)
        out.setdefault("profile", profile)
        return self._ok(out)

    def _t_answer(self, args: Dict[str, Any]) -> str:
        """sgme_answer：聚合型提问（服务端检索候选 + LLM 合成答案）。"""
        query = _arg_str(args, "query", 500)
        if not query:
            return self._err("缺少 query")
        body: Dict[str, Any] = {"query": query}
        question_type = _arg_str(args, "question_type")
        if question_type in ("temporal", "aggregate", "generic"):
            body["question_type"] = question_type
        if args.get("limit") not in (None, ""):
            body["limit"] = _clamp_limit(args.get("limit"), 8, 20)
        data, err = self._request("POST", "/v1/answer", json_body=body)
        if err:
            return self._err(f"聚合问答失败（LLM 链路可能不可用）: {err}")
        if not isinstance(data, dict):
            return self._err("聚合问答响应异常")
        return self._ok(data)

    def _t_wiki_search(self, args: Dict[str, Any]) -> str:
        """sgme_wiki_search：wiki 知识库页面检索（执行通道，含 skill 手册）。"""
        query = _arg_str(args, "query", 200)
        if not query:
            return self._err("缺少 query")
        limit = _clamp_limit(args.get("limit"), 10, 50)
        data, err = self._request(
            "GET", "/v1/wiki/search", params={"q": query, "limit": limit},
        )
        if err:
            return self._err(f"wiki 检索失败: {err}")
        results = data.get("results") if isinstance(data, dict) else None
        results = results or []
        return self._ok({"query": query, "count": len(results), "results": results})

    def _t_wiki_pages(self, args: Dict[str, Any]) -> str:
        """sgme_wiki_pages：按分类列出知识库页面（轻量字段）。"""
        params: Dict[str, Any] = {
            "limit": _clamp_limit(args.get("limit"), 50, 200),
            "offset": max(0, _clamp_limit(args.get("offset"), 0, 100000) if args.get("offset") else 0),
        }
        category = _arg_str(args, "category")
        if category:
            params["category"] = category
        data, err = self._request("GET", "/v1/wiki/pages", params=params)
        if err:
            return self._err(f"列知识库页面失败: {err}")
        if not isinstance(data, dict):
            return self._err("列知识库页面响应异常")
        return self._ok(data)

    def _t_wiki_page(self, args: Dict[str, Any]) -> str:
        """sgme_wiki_page：按 page_id 拉取知识库页面全文。"""
        page_id = _arg_str(args, "page_id")
        if not page_id:
            return self._err("缺少 page_id")
        data, err = self._request("GET", f"/v1/wiki/pages/{_path_seg(page_id)}")
        if err:
            return self._err(f"拉取页面失败（page_id={page_id}）: {err}")
        if not isinstance(data, dict):
            return self._err("拉取页面响应异常")
        return self._ok(data)

    def _t_wiki_page_add(self, args: Dict[str, Any]) -> str:
        """sgme_wiki_page_add：创建知识库页面（幂等 upsert，不走 LLM）。需管理员 Key。

        2.1 出处铁律（§5.3.1）：origin.session_ids / source_url / source_file
        三者至少其一，全缺省时由服务端 422 ERR_WIKI_ORIGIN_REQUIRED 拒绝
        （适配器只透传，不判非法——数据卫生纪律）。
        """
        title = _arg_str(args, "title", 500)
        content = _arg_str(args, "content", None)
        if not title or not content:
            return self._err("缺少 title 或 content")
        body: Dict[str, Any] = {"title": title, "content": content}
        category = _arg_str(args, "category")
        if category:
            body["category"] = category
        tags = _as_tags(args.get("tags"))
        if tags:
            body["tags"] = tags
        description = _arg_str(args, "description", 1000)
        if description:
            body["description"] = description
        author = _arg_str(args, "author") or self.agent_id
        body["author"] = author
        # 2.1 出处透传（§5.3.1）：origin 必须是对象；字符串/数字等误传按缺省丢弃
        origin = args.get("origin")
        if isinstance(origin, dict) and origin:
            body["origin"] = origin
        for field, max_len in (("source_url", 2000), ("source_file", 1000),
                               ("occurred_at", 64), ("time_kind", 32)):
            value = _arg_str(args, field, max_len)
            if value:
                body[field] = value
        data, err = self._request("POST", "/v1/wiki/pages", key="admin", json_body=body)
        if err:
            return self._err(f"写入知识库页面失败: {err}")
        return self._ok(data if isinstance(data, dict) else {"status": "ok"})

    def _t_wiki_page_update(self, args: Dict[str, Any]) -> str:
        """sgme_wiki_page_update：按 page_id 更新/追加页面正文。需管理员 Key。

        2.1 §4.3：origin 传入时出处追加（references 合并去重 + page_version+1），
        正文按 append 语义不动；occurred_at/time_kind 显式传入才落时间轴列。
        """
        page_id = _arg_str(args, "page_id")
        content = _arg_str(args, "content", None)
        if not page_id or not content:
            return self._err("缺少 page_id 或 content")
        body: Dict[str, Any] = {"content": content, "append": _bool_arg(args.get("append"), True)}
        tags = _as_tags(args.get("tags"))
        if tags:
            body["tags"] = tags
        for field, max_len in (("title", 500), ("category", 200), ("description", 1000)):
            value = _arg_str(args, field, max_len)
            if value:
                body[field] = value
        author = _arg_str(args, "author") or self.agent_id
        body["author"] = author
        # 2.1 出处透传（§4.3）：origin 必须是对象；字符串/数字等误传按缺省丢弃
        origin = args.get("origin")
        if isinstance(origin, dict) and origin:
            body["origin"] = origin
        for field, max_len in (("occurred_at", 64), ("time_kind", 32)):
            value = _arg_str(args, field, max_len)
            if value:
                body[field] = value
        data, err = self._request(
            "PATCH", f"/v1/wiki/pages/{_path_seg(page_id)}", key="admin", json_body=body,
        )
        if err:
            return self._err(f"更新知识库页面失败（page_id={page_id}）: {err}")
        return self._ok(data if isinstance(data, dict) else {"page_id": page_id, "status": "ok"})

    def _t_wiki_evolve_trigger(self, args: Dict[str, Any]) -> str:
        """sgme_wiki_evolve_trigger：手动补触发自进化（会话经验 → wiki 手册）。"""
        body: Dict[str, Any] = {"min_rounds": _clamp_limit(args.get("min_rounds"), 5, 100)}
        session_key = _arg_str(args, "session_key")
        if session_key:
            body["session_key"] = session_key
        data, err = self._request("POST", "/v1/wiki/evolve/trigger", json_body=body)
        if err:
            return self._err(f"自进化触发失败: {err}")
        return self._ok(data if isinstance(data, dict) else {"status": "ok"})

    def _t_memory_get(self, args: Dict[str, Any]) -> str:
        """sgme_memory_get：单条记忆详情（含溯源与归档链）。"""
        memory_id = _arg_str(args, "memory_id")
        if not memory_id:
            return self._err("缺少 memory_id")
        data, err = self._request("GET", f"/v1/memory/{_path_seg(memory_id)}")
        if err:
            return self._err(f"查询记忆失败（memory_id={memory_id}）: {err}")
        if not isinstance(data, dict):
            return self._err("查询记忆响应异常")
        return self._ok(data)

    def _t_memory_reject(self, args: Dict[str, Any]) -> str:
        """sgme_memory_reject：标记记忆不采用（不删除、可恢复）。需管理员 Key。"""
        memory_id = _arg_str(args, "memory_id")
        if not memory_id:
            return self._err("缺少 memory_id")
        reason = _arg_str(args, "reason", 500) or "用户纠错"
        data, err = self._request(
            "POST", f"/v1/memory/{_path_seg(memory_id)}/reject",
            key="admin", json_body={"reason": reason},
        )
        if err:
            return self._err(f"标记不采用失败（memory_id={memory_id}）: {err}")
        return self._ok(data if isinstance(data, dict) else {"memory_id": memory_id, "status": "rejected"})

    def _t_memory_unreject(self, args: Dict[str, Any]) -> str:
        """sgme_memory_unreject：撤销「不采用」，恢复 active。需管理员 Key。"""
        memory_id = _arg_str(args, "memory_id")
        if not memory_id:
            return self._err("缺少 memory_id")
        data, err = self._request(
            "POST", f"/v1/memory/{_path_seg(memory_id)}/unreject",
            key="admin", json_body={},
        )
        if err:
            return self._err(f"撤销不采用失败（memory_id={memory_id}）: {err}")
        return self._ok(data if isinstance(data, dict) else {"memory_id": memory_id, "status": "active"})

    def _t_memory_delete(self, args: Dict[str, Any]) -> str:
        """sgme_memory_delete：逻辑删除记忆（仅 logical，可恢复；彻底删除不经适配器）。"""
        memory_id = _arg_str(args, "memory_id")
        if not memory_id:
            return self._err("缺少 memory_id")
        body: Dict[str, Any] = {"mode": "logical"}
        reason = _arg_str(args, "reason", 500)
        if reason:
            body["reason"] = reason
        data, err = self._request(
            "POST", f"/v1/memory/{_path_seg(memory_id)}/delete",
            json_body=body,
        )
        if err:
            return self._err(f"逻辑删除失败（memory_id={memory_id}）: {err}")
        return self._ok(data if isinstance(data, dict) else {"memory_id": memory_id, "status": "deleted", "mode": "logical"})

    def _t_review_list(self, args: Dict[str, Any]) -> str:
        """sgme_review_list：待审记忆队列分页列表（needs_review=1）。需管理员 Key。"""
        params: Dict[str, Any] = {"limit": _clamp_limit(args.get("limit"), 50, 200)}
        # offset 允许 0，不能用 _clamp_limit（其下限 1）
        params["offset"] = _arg_int(args.get("offset"), 0, minimum=0)
        dimension = _arg_str(args, "dimension")
        if dimension:
            params["dimension"] = dimension
        data, err = self._request("GET", "/v1/admin/review/pending", key="admin", params=params)
        if err:
            return self._err(f"查询待审队列失败: {err}")
        if not isinstance(data, dict):
            return self._err("查询待审队列响应异常")
        items = data.get("items")
        return self._ok({
            "total": data.get("total", len(items) if isinstance(items, list) else 0),
            "count": len(items) if isinstance(items, list) else 0,
            "items": items if isinstance(items, list) else [],
            "limit": params["limit"], "offset": params["offset"],
        })

    def _t_review_approve(self, args: Dict[str, Any]) -> str:
        """sgme_review_approve：放行待审记忆（needs_review 置 0）。需管理员 Key。"""
        memory_id = _arg_str(args, "memory_id")
        if not memory_id:
            return self._err("缺少 memory_id")
        body: Dict[str, Any] = {}
        note = _arg_str(args, "note", 500)
        if note:
            body["note"] = note
        data, err = self._request(
            "POST", f"/v1/admin/review/{_path_seg(memory_id)}/approve",
            key="admin", json_body=body,
        )
        if err:
            return self._err(f"放行失败（memory_id={memory_id}）: {err}")
        return self._ok(data if isinstance(data, dict) else {"memory_id": memory_id, "status": "approved"})

    def _t_review_reject(self, args: Dict[str, Any]) -> str:
        """sgme_review_reject：拒绝待审记忆（软删 status=rejected，可恢复）。需管理员 Key。"""
        memory_id = _arg_str(args, "memory_id")
        if not memory_id:
            return self._err("缺少 memory_id")
        reason = _arg_str(args, "reason", 500)
        if not reason:
            return self._err("缺少 reason（拒绝必须说明理由，服务端落 reject_reason 溯源）")
        data, err = self._request(
            "POST", f"/v1/admin/review/{_path_seg(memory_id)}/reject",
            key="admin", json_body={"reason": reason},
        )
        if err:
            return self._err(f"拒绝失败（memory_id={memory_id}）: {err}")
        return self._ok(data if isinstance(data, dict) else {"memory_id": memory_id, "status": "rejected"})

    def _t_review_auto_resolve(self, args: Dict[str, Any]) -> str:
        """sgme_review_auto_resolve：超期待审处置（D21-22 低权/丢弃）。需管理员 Key。"""
        body: Dict[str, Any] = {}
        if args.get("days") not in (None, ""):
            body["days"] = _arg_int(args.get("days"), 7, minimum=1)
        action = _arg_str(args, "action")
        if action:
            if action not in ("low_weight", "discard"):
                return self._err("action 只支持 low_weight / discard")
            body["action"] = action
        data, err = self._request(
            "POST", "/v1/admin/review/auto-resolve", key="admin", json_body=body,
        )
        if err:
            return self._err(f"触发自动消化失败: {err}")
        return self._ok(data if isinstance(data, dict) else {"resolved": 0})

    def _t_near_dup_list(self, args: Dict[str, Any]) -> str:
        """sgme_near_dup_list：近似重复隔离区列表（灰区待人工复核）。需管理员 Key。"""
        params: Dict[str, Any] = {
            "status": _arg_str(args, "status") or "pending",
            "limit": _clamp_limit(args.get("limit"), 50, 200),
            "offset": _arg_int(args.get("offset"), 0, minimum=0),
        }
        data, err = self._request(
            "GET", "/v1/admin/near-dup/quarantine", key="admin", params=params
        )
        if err:
            return self._err(f"查询近似重复隔离区失败: {err}")
        if not isinstance(data, dict):
            return self._err("查询近似重复隔离区响应异常")
        items = data.get("items")
        return self._ok({
            "total": data.get("total", len(items) if isinstance(items, list) else 0),
            "count": len(items) if isinstance(items, list) else 0,
            "items": items if isinstance(items, list) else [],
            "limit": params["limit"], "offset": params["offset"],
        })

    def _t_near_dup_discard(self, args: Dict[str, Any]) -> str:
        """sgme_near_dup_discard：丢弃一条灰区隔离记录（不进记忆池）。需管理员 Key。"""
        qid = _arg_int(args.get("qid"), 0, minimum=1)
        if not qid:
            return self._err("缺少 qid（隔离行 ID）")
        body: Dict[str, Any] = {}
        reason = _arg_str(args, "reason", 500)
        if reason:
            body["reason"] = reason
        data, err = self._request(
            "POST", f"/v1/admin/near-dup/{qid}/discard", key="admin", json_body=body
        )
        if err:
            return self._err(f"丢弃失败（qid={qid}）: {err}")
        return self._ok(data if isinstance(data, dict) else {"id": qid, "status": "discarded"})

    def _t_near_dup_restore(self, args: Dict[str, Any]) -> str:
        """sgme_near_dup_restore：放行一条灰区隔离记录（补录进记忆池）。需管理员 Key。"""
        qid = _arg_int(args.get("qid"), 0, minimum=1)
        if not qid:
            return self._err("缺少 qid（隔离行 ID）")
        body: Dict[str, Any] = {}
        reason = _arg_str(args, "reason", 500)
        if reason:
            body["reason"] = reason
        data, err = self._request(
            "POST", f"/v1/admin/near-dup/{qid}/restore", key="admin", json_body=body
        )
        if err:
            return self._err(f"放行失败（qid={qid}）: {err}")
        return self._ok(data if isinstance(data, dict) else {"id": qid, "status": "restored"})

    def _t_card_list(self, args: Dict[str, Any]) -> str:
        """sgme_card_list：core 记忆卡列表。需管理员 Key。"""
        data, err = self._request("GET", "/v1/admin/cards", key="agent")
        if err:
            return self._err(f"查询记忆卡失败: {err}")
        if not isinstance(data, dict):
            return self._err("查询记忆卡响应异常")
        cards = data.get("cards")
        return self._ok({
            "total": data.get("total", len(cards) if isinstance(cards, list) else 0),
            "cards": cards if isinstance(cards, list) else [],
        })

    def _t_card_update(self, args: Dict[str, Any]) -> str:
        """sgme_card_update：写 core 记忆卡的一个槽位。需管理员 Key。"""
        card_id = _arg_str(args, "card_id")
        slot_key = _arg_str(args, "slot_key")
        if not card_id or not slot_key:
            return self._err("缺少 card_id 或 slot_key")
        body: Dict[str, Any] = {}
        value = args.get("value")
        if value is not None:
            body["value"] = value
        reason = _arg_str(args, "reason", 500)
        if reason:
            body["reason"] = reason
        data, err = self._request(
            "POST", f"/v1/admin/cards/{_path_seg(card_id)}/slots/{_path_seg(slot_key)}",
            key="agent", json_body=body,
        )
        if err:
            return self._err(f"写记忆卡失败（{card_id}.{slot_key}）: {err}")
        return self._ok(data if isinstance(data, dict) else {"card_id": card_id, "slot_key": slot_key})

    def _t_card_history(self, args: Dict[str, Any]) -> str:
        """sgme_card_history：core 记忆卡修改历史。需管理员 Key。"""
        params: Dict[str, Any] = {"limit": _clamp_limit(args.get("limit"), 50, 200)}
        card_id = _arg_str(args, "card_id")
        path = "/v1/admin/cards/history"
        if card_id:
            path = f"/v1/admin/cards/{_path_seg(card_id)}/history"
        data, err = self._request("GET", path, key="agent", params=params)
        if err:
            return self._err(f"查询卡片历史失败: {err}")
        return self._ok(data if isinstance(data, dict) else {})

    def _t_refine_trigger(self, args: Dict[str, Any]) -> str:
        """sgme_refine_trigger：同步提炼（阻塞 + 消耗 LLM 额度）。需管理员 Key。"""
        body: Dict[str, Any] = {}
        file_id = _arg_str(args, "file_id")
        if file_id:
            body["file_id"] = file_id
        if args.get("limit") not in (None, ""):
            body["limit"] = _clamp_limit(args.get("limit"), 100, 1000)
        data, err = self._request("POST", "/v1/admin/refine/trigger", key="admin", json_body=body)
        if err:
            return self._err(f"提炼失败: {err}")
        return self._ok(data if isinstance(data, dict) else {"status": "ok"})

    def _t_refine_batch(self, args: Dict[str, Any]) -> str:
        """sgme_refine_batch：异步批量提炼（排队即返）。需管理员 Key。"""
        body: Dict[str, Any] = {}
        file_id = _arg_str(args, "file_id")
        if file_id:
            body["file_id"] = file_id
        if args.get("limit") not in (None, ""):
            body["limit"] = _clamp_limit(args.get("limit"), 100, 1000)
        data, err = self._request(
            "POST", "/v1/admin/refine/trigger-async", key="admin", json_body=body,
        )
        if err:
            return self._err(f"批量提炼排队失败: {err}")
        return self._ok(data if isinstance(data, dict) else {"status": "queued"})

    def _t_refine_status(self, args: Dict[str, Any]) -> str:
        """sgme_refine_status：提炼批次记录（服务端无独立 status 端点，用 refine_runs 近似）。需管理员 Key。"""
        params: Dict[str, Any] = {"limit": _clamp_limit(args.get("limit"), 10, 200)}
        status = _arg_str(args, "status")
        if status in ("running", "ok", "error"):
            params["status"] = status
        data, err = self._request("GET", "/v1/admin/refine_runs", key="admin", params=params)
        if err:
            return self._err(f"查询提炼状态失败: {err}")
        if not isinstance(data, dict):
            return self._err("查询提炼状态响应异常")
        return self._ok(data)

    def _t_stats(self, args: Dict[str, Any]) -> str:
        """sgme_stats：统计概览。需管理员 Key。"""
        data, err = self._request("GET", "/v1/admin/stats", key="admin")
        if err:
            return self._err(f"查询统计失败: {err}")
        if not isinstance(data, dict):
            return self._err("查询统计响应异常")
        return self._ok(data)

    def _t_health(self, args: Dict[str, Any]) -> str:
        """sgme_health：健康自检（/v1/health 免鉴权）。"""
        # 2026-10-18：上限 3.0 → 10.0。服务端 health 内含向量探针（预算 15s，
        # 命中缓存时毫秒级），3s 会让工具在探针未命中缓存的每一轮都超时。
        data, err = self._request("GET", "/v1/health", key=None, timeout=min(self.timeout, 10.0))
        if err:
            return self._err(f"SGME Gateway 不可达（本插件是桥接插件，请确认 SGME 本体在运行）: {err}")
        if not isinstance(data, dict):
            return self._err("健康检查响应异常")
        return self._ok(data)

    def _t_config_get(self, args: Dict[str, Any]) -> str:
        """sgme_config_get：读服务端运行时配置（整体或按段）。需管理员 Key。"""
        section = _arg_str(args, "section")
        path = f"/v1/admin/config/{_path_seg(section)}" if section else "/v1/admin/config"
        data, err = self._request("GET", path, key="admin")
        if err:
            return self._err(f"读配置失败: {err}")
        if not isinstance(data, dict):
            return self._err("读配置响应异常")
        return self._ok(data)

    def _t_config_update(self, args: Dict[str, Any]) -> str:
        """sgme_config_update：更新服务端配置段（热生效 + 落盘）。需管理员 Key。"""
        section = _arg_str(args, "section")
        values = args.get("values")
        if not section:
            return self._err("缺少 section（分段更新，防整段误覆盖）")
        if not isinstance(values, dict) or not values:
            return self._err("缺少 values（要修改的键值对）")
        data, err = self._request(
            "POST", "/v1/admin/config", key="admin",
            json_body={"section": section, "values": values},
        )
        if err:
            return self._err(f"更新配置失败（section={section}）: {err}")
        return self._ok(data if isinstance(data, dict) else {"section": section, "status": "ok"})

    def _t_idea_add(self, args: Dict[str, Any]) -> str:
        """sgme_idea_add：登记创意池（用户主动提出才记录）。需管理员 Key。"""
        content = _arg_str(args, "content", 2000)
        if not content:
            return self._err("缺少 content")
        body: Dict[str, Any] = {"content": content}
        if args.get("priority") not in (None, ""):
            body["priority"] = _clamp_limit(args.get("priority"), 50, 100)
        source_ref = _arg_str(args, "source_ref", 500)
        if source_ref:
            body["source_ref"] = source_ref
        data, err = self._request("POST", "/v1/admin/ideas", key="admin", json_body=body)
        if err:
            return self._err(f"登记创意失败: {err}")
        return self._ok_receipt(data)  # T-204 D0：回执精简，防结构化字段进 L0

    def _t_demand_create(self, args: Dict[str, Any]) -> str:
        """sgme_demand_create：登记待办池（跨项目统一）。需管理员 Key。"""
        title = _arg_str(args, "title", 500)
        if not title:
            return self._err("缺少 title")
        body: Dict[str, Any] = {"title": title}
        content = _arg_str(args, "content", 4000)
        if content:
            body["content"] = content
        if args.get("priority") not in (None, ""):
            body["priority"] = _clamp_limit(args.get("priority"), 50, 100)
        for field, max_len in (("project_id", 200), ("source_ref", 500)):
            value = _arg_str(args, field, max_len)
            if value:
                body[field] = value
        data, err = self._request("POST", "/v1/admin/demands", key="admin", json_body=body)
        if err:
            return self._err(f"登记待办失败: {err}")
        return self._ok_receipt(data)  # T-204 D0：回执精简，防结构化字段进 L0

    def _t_project_register(self, args: Dict[str, Any]) -> str:
        """sgme_project_register：登记/更新项目池（upsert）。需管理员 Key。"""
        project_id = _arg_str(args, "project_id", 200)
        if not project_id:
            return self._err("缺少 project_id")
        body: Dict[str, Any] = {"project_id": project_id}
        for field, max_len in (("path", 500), ("name", 300), ("git_repo", 500), ("milestone", 300)):
            value = _arg_str(args, field, max_len)
            if value:
                body[field] = value
        data, err = self._request("POST", "/v1/admin/projects", key="admin", json_body=body)
        if err:
            return self._err(f"登记项目失败: {err}")
        receipt = self._ok_receipt(data)  # T-204 D0：回执精简
        # project_id 是调用方自己传的登记值，回显无污染风险且便于串联后续调用
        if isinstance(data, dict) and "project_id" not in data:
            import json as _json
            payload = _json.loads(receipt)
            payload["project_id"] = project_id
            receipt = self._ok(payload)
        return receipt

    def _t_project_card_get(self, args: Dict[str, Any]) -> str:
        """sgme_project_card_get：读项目卡（card/exists/schema 全量返回）。"""
        project_id = _arg_str(args, "project_id", 200)
        if not project_id:
            return self._err("缺少 project_id")
        data, err = self._request("GET", f"/v1/admin/projects/{project_id}/card", key="admin")
        if err:
            return self._err(f"读项目卡失败: {err}")
        if not isinstance(data, dict):
            return self._err("读项目卡响应异常")
        # 查询工具全量返回：card/exists/schema 都带上（裁剪会把工具变成空壳）
        return self._ok({
            "project_id": data.get("project_id") or project_id,
            "project": data.get("project"),
            "exists": data.get("exists"),
            "card": data.get("card"),
            "schema": data.get("schema"),
        })

    def _t_project_card_update(self, args: Dict[str, Any]) -> str:
        """sgme_project_card_update：人工改一个槽位（整槽覆盖；null 清空）。需管理员 Key。"""
        project_id = _arg_str(args, "project_id", 200)
        slot_key = _arg_str(args, "slot_key", 60)
        if not project_id:
            return self._err("缺少 project_id")
        if not slot_key:
            return self._err("缺少 slot_key")
        body: Dict[str, Any] = {"slot_key": slot_key}
        # value 支持显式 null（清空）——只传键存在性，区分「没传」与「传 null」
        if "value" in args:
            body["value"] = args.get("value")
        reason = _arg_str(args, "reason", 300)
        if reason:
            body["reason"] = reason
        data, err = self._request(
            "PATCH", f"/v1/admin/projects/{project_id}/card", key="admin", json_body=body,
        )
        if err:
            return self._err(f"改项目卡失败: {err}")
        return self._ok_receipt(data)

    def _t_signal_clear(self, args: Dict[str, Any]) -> str:
        """sgme_signal_clear：批量清空未消费信号（幂等）。需管理员 Key。"""
        params: Dict[str, Any] = {}
        signal_type = _arg_str(args, "signal_type")
        if signal_type:
            params["type"] = signal_type
        subscriber_id = _arg_str(args, "subscriber_id")
        if subscriber_id:
            params["subscriber_id"] = subscriber_id
        data, err = self._request(
            "POST", "/v1/admin/events/consume_all", key="admin",
            params=params or None, json_body={},
        )
        if err:
            return self._err(f"清空信号失败: {err}")
        return self._ok(data if isinstance(data, dict) else {"status": "ok"})

    def _t_role_list(self, args: Dict[str, Any]) -> str:
        """sgme_role_list：可用角色模板列表。"""
        data, err = self._request("GET", "/v1/admin/roles")
        if err:
            return self._err(f"列角色失败: {err}")
        if not isinstance(data, dict):
            return self._err("列角色响应异常")
        return self._ok(data)

    def _t_role_assemble(self, args: Dict[str, Any]) -> str:
        """sgme_role_assemble：装配角色沟通提示词（换皮不换芯）。"""
        role_id = _arg_str(args, "role_id")
        if not role_id:
            return self._err("缺少 role_id")
        inject_mode = _arg_str(args, "inject_mode")
        # T-303：始终 render=true，产物里的 {{char}}/{{user}} 宏由服务端渲染
        params: Dict[str, Any] = {"render": True}
        if inject_mode:
            params["inject_mode"] = inject_mode
        data, err = self._request(
            "GET", f"/v1/admin/roles/{_path_seg(role_id)}/assemble", params=params,
        )
        if err:
            return self._err(f"装配角色失败（role_id={role_id}）: {err}")
        if not isinstance(data, dict):
            return self._err("装配角色响应异常")
        return self._ok(data)

    def _t_role_active_get(self, args: Dict[str, Any]) -> str:
        """sgme_role_active_get：读当前沟通角色。"""
        data, err = self._request("GET", "/v1/admin/care/active-role")
        if err:
            return self._err(f"读当前角色失败: {err}")
        if not isinstance(data, dict):
            return self._err("读当前角色响应异常")
        return self._ok(data)

    def _t_role_active_set(self, args: Dict[str, Any]) -> str:
        """sgme_role_active_set：设置当前沟通角色。"""
        role_id = _arg_str(args, "role_id")
        if not role_id:
            return self._err("缺少 role_id")
        data, err = self._request(
            "PUT", "/v1/admin/care/active-role", json_body={"role_id": role_id},
        )
        if err:
            return self._err(f"设置角色失败（role_id={role_id}）: {err}")
        return self._ok(data if isinstance(data, dict) else {"role_id": role_id, "status": "ok"})

    def _t_persona_fill(self, args: Dict[str, Any]) -> str:
        """sgme_persona_fill：人设懒补全与写回（D-76，四步闭环在服务端）。"""
        role_id = _arg_str(args, "role_id")
        if not role_id:
            return self._err("缺少 role_id")
        question = _arg_str(args, "question", 200)
        if not question:
            return self._err("缺少 question")
        data, err = self._request(
            "POST", f"/v1/admin/roles/{_path_seg(role_id)}/persona-fill",
            json_body={"question": question},
        )
        if err:
            return self._err(f"人设补全失败（role_id={role_id}）: {err}")
        if not isinstance(data, dict):
            return self._err("人设补全响应异常")
        return self._ok(data)

    def _t_guard_reply(self, args: Dict[str, Any]) -> str:
        """sgme_guard_reply：越界三级后果（D-77，软拦截/记录/硬后果在服务端）。"""
        role_id = _arg_str(args, "role_id")
        if not role_id:
            return self._err("缺少 role_id")
        reply = _arg_str(args, "reply", 2000)
        if not reply:
            return self._err("缺少 reply")
        session_id = _arg_str(args, "session_id", 100)
        body: Dict[str, Any] = {"reply": reply}
        if session_id:
            body["session_id"] = session_id
        data, err = self._request(
            "POST", f"/v1/admin/roles/{_path_seg(role_id)}/guard-reply",
            json_body=body,
        )
        if err:
            return self._err(f"越界自检失败（role_id={role_id}）: {err}")
        if not isinstance(data, dict):
            return self._err("越界自检响应异常")
        return self._ok(data)

    def _t_role_save(self, args: Dict[str, Any]) -> str:
        """sgme_role_save：新建/更新角色卡（AI 帮用户设置角色提示词）。"""
        name = _arg_str(args, "name", 200)
        prompt = _arg_str(args, "system_prompt", None)
        if not prompt:
            return self._err("缺少 system_prompt（角色提示词）")
        role_id = _arg_str(args, "role_id", 64) or _slugify_role_id(name)
        payload_data: Dict[str, Any] = {
            "name": name or role_id,
            "description": _arg_str(args, "description", 200) or "自定义角色（经 Hermes agent 创建）",
            "system_prompt": prompt,
        }
        cur, cerr = self._request("GET", f"/v1/admin/roles/{_path_seg(role_id)}")
        if not cerr and isinstance(cur, dict) and isinstance(cur.get("role"), dict):
            old = cur["role"].get("data") or {}
            if not name and old.get("name"):
                payload_data["name"] = str(old["name"])
            if not args.get("description") and old.get("description"):
                payload_data["description"] = str(old["description"])
            for key in ("personality", "scenario", "first_mes", "mes_example",
                        "post_history_instructions", "character_book", "extensions"):
                if key in old:
                    payload_data[key] = old[key]
        _data, err = self._request("POST", f"/v1/admin/roles/{_path_seg(role_id)}",
                                   json_body={"data": payload_data})
        if err:
            return self._err(f"角色保存失败（role_id={role_id}）: {err}")
        return self._ok({"role_id": role_id, "status": "saved",
                         "hint": "设当前角色用 sgme_role_active_set；用户视角可在 SGME WebUI 角色页编辑"})

    def _t_role_delete(self, args: Dict[str, Any]) -> str:
        """sgme_role_delete：归档角色卡（原件永不删——服务端移入 .archive/）。"""
        role_id = _arg_str(args, "role_id", 64)
        if not role_id:
            return self._err("缺少 role_id")
        data, err = self._request("DELETE", f"/v1/admin/roles/{_path_seg(role_id)}")
        if err:
            return self._err(f"角色归档失败（role_id={role_id}）: {err}")
        return self._ok(data if isinstance(data, dict) else {"role_id": role_id, "status": "archived"})

    def _t_skill_search(self, args: Dict[str, Any]) -> str:
        """sgme_skill_search：技能检索（/v1/search scope=skills，只给名与描述）。"""
        query = _arg_str(args, "query", 200)
        if not query:
            return self._err("缺少 query")
        limit = _clamp_limit(args.get("limit"), 5, 20)
        data, err = self._request(
            "POST", "/v1/search",
            json_body={"query": query, "scopes": ["skills"], "limit": limit},
        )
        if err:
            return self._err(f"技能检索失败（技能模块可能未启用）: {err}")
        results = data.get("results") if isinstance(data, dict) else None
        results = results or []
        return self._ok({
            "query": query, "count": len(results), "results": results[:limit],
            "hint": "结果只含技能名与触发描述；用 sgme_skill_get 传 name 取全文后执行",
        })

    def _t_skill_digest(self, args: Dict[str, Any]) -> str:
        """sgme_skill_digest：技能 L1 摘要（骨架 + uses 依赖）。"""
        name = _arg_str(args, "name")
        if not name:
            return self._err("缺少 name")
        data, err = self._request("GET", f"/v1/skills/{_path_seg(name)}/digest")
        if err:
            return self._err(f"技能不存在或 Gateway 不可达（name={name}）: {err}")
        if not isinstance(data, dict):
            return self._err("技能摘要响应异常")
        return self._ok(data)

    def _t_skill_get(self, args: Dict[str, Any]) -> str:
        """sgme_skill_get：技能 L2 全文（section 给定时只取该节）。"""
        name = _arg_str(args, "name")
        if not name:
            return self._err("缺少 name")
        section = _normalize_section(args.get("section"))
        params = {"section": section} if section else None
        data, err = self._request("GET", f"/v1/skills/{_path_seg(name)}", params=params)
        if err:
            return self._err(
                f"拉取技能失败（name={name}"
                + (f", section={section}" if section else "")
                + f"；先 sgme_skill_search 确认）: {err}"
            )
        if not isinstance(data, dict):
            return self._err("技能全文响应异常")
        out = dict(data)
        out.setdefault("name", name)
        if section:
            out.setdefault("section", section)
        return self._ok(out)

    def _t_skill_list(self, args: Dict[str, Any]) -> str:
        """sgme_skill_list：技能 L0 索引列表（分页）。"""
        params = {
            "limit": _clamp_limit(args.get("limit"), 50, 500),
            "offset": max(0, int(args.get("offset") or 0)),
        }
        data, err = self._request("GET", "/v1/skills", params=params)
        if err:
            return self._err(f"列技能失败（技能模块可能未启用）: {err}")
        if not isinstance(data, dict):
            return self._err("列技能响应异常")
        return self._ok(data)

    def _t_skill_coldstart(self, args: Dict[str, Any]) -> str:
        """sgme_skill_coldstart：冷启动包（技能检索协议 + SGME 操作手册）。"""
        data, err = self._request("GET", "/v1/skills/coldstart")
        if err:
            return self._err(f"拉取冷启动包失败（技能模块可能未启用）: {err}")
        if not isinstance(data, dict):
            return self._err("冷启动包响应异常")
        return self._ok(data)

    def _t_skill_materialize(self, args: Dict[str, Any]) -> str:
        """sgme_skill_materialize：技能落盘到**本地**固定根（包通道 + D-59 两级缓存）。

        落盘根固定 = ``$HERMES_HOME/plugin-data/sgme/skills/``（catalog 审核整改：
        禁模型自选 dest_dir，防绕过 Hermes 写保护）。D-60：技能来源从「服务端
        materialize」改为「库接口 + 落盘缓存」——先 catalog_version 短路、再
        package_sha256 比对，命中零传输；未命中才下载完整包、按包内 MANIFEST 校验后
        原子替换。服务端未部署包通道（404/405）时回退旧的 materialize 端点，
        旧版 SGME 照常可用。
        """
        name = _arg_str(args, "name")
        requested = _arg_str(args, "dest_dir", 1000)
        if not name:
            return self._err("缺少 name")
        if requested:
            return self._err(
                "dest_dir 已停用（catalog 审核整改 2026-10）：落盘根固定为 "
                "$HERMES_HOME/plugin-data/sgme/skills/，只传 name 即可；"
                "需要写到别的位置请用 sgme_skill_get 取正文自行写盘"
            )
        root = self._materialize_root()
        if not root:
            return self._err("无法确定 HERMES_HOME（物化落盘根），请经 Hermes 正常启动本插件")
        if _skill_cache is not None:
            try:
                cache = _skill_cache.SkillCache(_SkillCacheTransport(self), state_dir=root)
                path = cache.ensure_skill(name, root)
                manifest = cache.last_manifest or {}
                return self._ok({
                    "name": name,
                    "path": str(path),
                    "sha256": manifest.get("content_hash", ""),
                    "files": len(manifest.get("files") or []),
                    "cached": bool(cache.last_hit),
                    "channel": "package-cache",
                })
            except _skill_cache.HTTPStatusError as e:
                # 404/405 = 服务端未部署包通道（旧版 SGME）→ 回退服务端 materialize
                if e.status not in (404, 405):
                    return self._err(f"技能物化失败（name={name}）: {e}")
            except _skill_cache.SkillCacheError as e:
                return self._err(f"技能物化失败（name={name}）: {e}")
        data, err = self._request(
            "POST", f"/v1/skills/{_path_seg(name)}/materialize",
            json_body={"dest_dir": root, "allowed_roots": [root]},
        )
        if err:
            return self._err(f"技能物化失败（name={name}）: {err}")
        if not isinstance(data, dict):
            return self._err("技能物化响应异常")
        return self._ok(data)

    def _materialize_root(self) -> str:
        """L3 物化固定落盘根（绝对路径）：$HERMES_HOME/plugin-data/sgme/skills/。"""
        home = self._hermes_home or _resolve_setting("HERMES_HOME", "") \
            or os.path.join(os.path.expanduser("~"), ".hermes")
        if not str(home).strip():
            return ""
        return os.path.abspath(os.path.join(str(home), "plugin-data", "sgme", "skills"))

    def _t_skill_put(self, args: Dict[str, Any]) -> str:
        """sgme_skill_put：写入/覆盖技能（lint 门禁 + 查重后落盘提交）。需管理员 Key。"""
        name = _arg_str(args, "name")
        content = _arg_str(args, "content", None)
        if not name or not content:
            return self._err("缺少 name 或 content")
        body = {"content": content, "skip_limits": _bool_arg(args.get("skip_limits"), False)}
        data, err = self._request(
            "PUT", f"/v1/admin/skills/{_path_seg(name)}", key="admin", json_body=body,
        )
        if err:
            return self._err(f"写入技能失败（lint 门禁/查重拒绝/未配置管理员 Key）: {err}")
        return self._ok(data if isinstance(data, dict) else {"name": name, "status": "ok"})

    def _t_skill_delete(self, args: Dict[str, Any]) -> str:
        """sgme_skill_delete：删除技能（默认软删）。需管理员 Key。"""
        name = _arg_str(args, "name")
        if not name:
            return self._err("缺少 name")
        params: Dict[str, Any] = {}
        if _bool_arg(args.get("hard"), False):
            params["hard"] = "true"
        if _bool_arg(args.get("force"), False):
            params["force"] = "true"
        data, err = self._request(
            "DELETE", f"/v1/admin/skills/{_path_seg(name)}", key="admin",
            params=params or None,
        )
        if err:
            return self._err(f"删除技能失败（存在入向引用且未 force / 未配置管理员 Key）: {err}")
        return self._ok(data if isinstance(data, dict) else {"name": name, "status": "ok"})

    def _t_skill_rename(self, args: Dict[str, Any]) -> str:
        """sgme_skill_rename：技能改名（墓碑制）。需管理员 Key。"""
        name = _arg_str(args, "name")
        new_name = _arg_str(args, "new_name")
        if not name or not new_name:
            return self._err("缺少 name 或 new_name")
        data, err = self._request(
            "PUT", f"/v1/admin/skills/{_path_seg(name)}/rename", key="admin",
            json_body={"new_name": new_name},
        )
        if err:
            return self._err(f"技能改名失败（{name} → {new_name}）: {err}")
        return self._ok(data if isinstance(data, dict) else {"name": new_name, "status": "ok"})

    # ---------- 技能缓存与附件（2.0 D-59 / T-404：对齐 MCP 五工具） ----------

    def _t_skill_catalog_version(self, args: Dict[str, Any]) -> str:
        """sgme_skill_catalog_version：目录版本短路（<100 字节，零请求复用本地目录）。"""
        data, err = self._request("GET", "/v1/skills/catalog-version")
        if err:
            return self._err(f"取技能目录版本失败: {err}")
        return self._ok(data if isinstance(data, dict) else {"catalog_version": "unknown"})

    def _t_skill_manifest(self, args: Dict[str, Any]) -> str:
        """sgme_skill_manifest：单技能清单（package_sha256 + files[] 附件清单）。"""
        name = _arg_str(args, "name")
        if not name:
            return self._err("缺少 name")
        data, err = self._request("GET", f"/v1/skills/{_path_seg(name)}/manifest")
        if err:
            return self._err(f"取技能清单失败（name={name}）: {err}")
        return self._ok(data if isinstance(data, dict) else {"error": "清单响应异常"})

    def _t_skill_file_get(self, args: Dict[str, Any]) -> str:
        """sgme_skill_file_get：附件原文（二进制/超 64 KiB 只给摘要 + 指路 HTTP）。"""
        name = _arg_str(args, "name")
        relpath = _arg_str(args, "relpath", 500)
        if not name or not relpath:
            return self._err("缺少 name 或 relpath")
        seg = "/".join(_path_seg(p) for p in relpath.split("/") if p)
        raw, headers, err = self._request_bytes(f"/v1/skills/{_path_seg(name)}/files/{seg}")
        if err:
            return self._err(f"读附件失败（{name}/{relpath}）: {err}")
        body = raw or b""
        sha = str(headers.get("x-file-sha256") or "")
        payload: Dict[str, Any] = {
            "name": name, "path": relpath, "size": len(body), "sha256": sha,
        }
        text: Optional[str] = None
        if b"\x00" not in body:
            try:
                text = body.decode("utf-8")
            except UnicodeDecodeError:
                text = None
        if text is None:
            payload["binary"] = True
            payload["hint"] = (
                f"二进制附件不进对话；原字节走 HTTP GET /v1/skills/{name}/files/{relpath}（octet-stream），"
                f"或完整包 GET /v1/skills/{name}/package（tar.gz + MANIFEST.sha256）"
            )
            return self._ok(payload)
        limit = 64 * 1024
        truncated = len(body) > limit
        if truncated:
            text = body[:limit].decode("utf-8", "ignore")
            payload["hint"] = (
                f"内容超过 {limit // 1024} KiB 已截断；完整原文走 HTTP 单文件通道 "
                f"GET /v1/skills/{name}/files/{relpath}"
            )
        payload.update({"binary": False, "content": text, "truncated": truncated})
        return self._ok(payload)

    def _t_skill_file_put(self, args: Dict[str, Any]) -> str:
        """sgme_skill_file_put：写附件（白名单目录；需管理员 Key）。"""
        name = _arg_str(args, "name")
        relpath = _arg_str(args, "relpath", 500)
        content = args.get("content")
        if not name or not relpath:
            return self._err("缺少 name 或 relpath")
        if not isinstance(content, str):
            return self._err("content 必须是文件全文（字符串）")
        seg = "/".join(_path_seg(p) for p in relpath.split("/") if p)
        data, err = self._request(
            "PUT", f"/v1/admin/skills/{_path_seg(name)}/files/{seg}",
            key="admin", json_body={"content": content},
        )
        if err:
            return self._err(
                f"写附件失败（{name}/{relpath}；技能未建 / 路径不在白名单 / 超配额 / 未配置管理员 Key）: {err}"
            )
        return self._ok(data if isinstance(data, dict) else {"ok": True})

    def _t_skill_lint(self, args: Dict[str, Any]) -> str:
        """sgme_skill_lint：格式预检（只校验不入库；需管理员 Key）。

        走 GET + ``?content=``（服务端 GET 支持查询串/正文两种入参）；正文较大时
        自动改走旧 POST 兼容别名——URL 请求行过长会被反向代理拒绝。
        """
        name = _arg_str(args, "name")
        content = args.get("content")
        if not name:
            return self._err("缺少 name")
        if not isinstance(content, str) or not content.strip():
            return self._err("content（SKILL.md 全文）不能为空")
        path = f"/v1/admin/skills/{_path_seg(name)}/lint"
        if len(content) > 12000:
            data, err = self._request("POST", path, key="admin", json_body={"content": content})
        else:
            data, err = self._request("GET", path, key="admin", params={"content": content})
        if err:
            return self._err(f"技能预检失败（name={name}）: {err}")
        return self._ok(data if isinstance(data, dict) else {"ok": False, "error": "预检响应异常"})

    # ---------- 调用端显式提名通道（D21-34 / D21-39，Agent Key 平级） ----------

    def _t_skill_nomination_list(self, args: Dict[str, Any]) -> str:
        """sgme_skill_nomination_list：提名队列（pending + 惰性过期，Agent Key）。"""
        try:
            limit = int(args.get("limit") or 50)
        except (TypeError, ValueError):
            limit = 50
        limit = max(1, min(limit, 500))
        data, err = self._request(
            "GET", "/v1/skills/nominations", params={"limit": limit}
        )
        if err:
            return self._err(f"提名队列读取失败（技能模块可能未启用）: {err}")
        if not isinstance(data, dict):
            return self._err("提名队列响应异常")
        return self._ok(data)

    def _t_skill_nomination_adopt(self, args: Dict[str, Any]) -> str:
        """sgme_skill_nomination_adopt：采纳提名（指针 adopted + 候选 pending）。"""
        nomination_id = _arg_str(args, "nomination_id", 100)
        content = args.get("content")
        if not nomination_id:
            return self._err("缺少 nomination_id")
        if not isinstance(content, str) or not content.strip():
            return self._err("content（SKILL.md 全文）不能为空")
        data, err = self._request(
            "POST",
            "/v1/skills/nominations/adopt",
            json_body={"nomination_id": nomination_id, "content": content},
        )
        if err:
            return self._err(
                f"提名采纳失败（nomination_id={nomination_id}；"
                "过 gates/禁 scripts/句子重合任一不过即拒）: {err}"
            )
        if not isinstance(data, dict):
            return self._err("提名采纳响应异常")
        return self._ok(data)

    # ---------- 凭据模块（EP-11：读侧两工具，Agent Key 平级） ----------

    def _t_credential_list(self, args: Dict[str, Any]) -> str:
        """sgme_credential_list：凭据列表（键名+元数据，不含值）。"""
        data, err = self._request("GET", "/v1/credentials")
        if err:
            return self._err(f"列凭据失败: {err}")
        if not isinstance(data, dict):
            return self._err("列凭据响应异常")
        return self._ok(data)

    def _t_credential_get(self, args: Dict[str, Any]) -> str:
        """sgme_credential_get：取凭据单值（默认关闭；catalog 审核整改——值入对话即入 L0）。

        纵深防御第二层（第一层 = 工具面不下发 schema）：即便被直接调用也拒绝。
        """
        if not self.credential_get_enabled:
            return self._err(
                "sgme_credential_get 默认关闭（凭据值进入对话会被随会话日志记录）。"
                "确需开启：桌面「设置 → 记忆与上下文 → SGME」开启「允许读取凭据值」，"
                "或设环境变量 SGME_ENABLE_CREDENTIAL_GET=1"
            )
        name = _arg_str(args, "name")
        if not name:
            return self._err("缺少 name（凭据键名，sgme_credential_list 可见）")
        data, err = self._request("GET", f"/v1/credentials/{_path_seg(name)}")
        if err:
            return self._err(f"取凭据失败（name={name}）: {err}")
        if not isinstance(data, dict):
            return self._err("取凭据响应异常")
        return self._ok(data)

    def handle_tool_call(self, tool_name: str, args: Dict[str, Any], **kwargs) -> str:
        """分发 sgme_* 工具调用 → SGME Gateway HTTP。

        约定：一切失败都返回结构化 JSON 错误（{"error": ...}），绝不抛异常——
        Hermes 工具层拿到异常会记 error 日志，但静默降级更符合「记忆可选」的定位。
        """
        args = args or {}
        handler_name = _TOOL_HANDLERS.get(tool_name)
        if not handler_name and tool_name.startswith("sgme_"):
            handler_name = f"_t_{tool_name[len('sgme_'):]}"
        handler = getattr(self, handler_name, None) if handler_name else None
        if handler is None:
            return self._err(f"未知工具 {tool_name}")
        try:
            return handler(args)
        except Exception as e:  # 兜底：工具层异常不得冒泡到 Hermes 主流程
            logger.warning("sgme 工具 %s 执行失败: %s", tool_name, e)
            return self._err(f"工具 {tool_name} 执行失败: {e}")

    # ---------- 关怀信号消费（ST-27 T-60：谁消费谁标记） ----------

    @staticmethod
    def _fmt_signal_events(events: List[Dict[str, Any]]) -> List[str]:
        """事件列表 → 简洁可读行（id/type/ts/payload 摘要），供 agent 快速判断。"""
        lines: List[str] = []
        for ev in events or []:
            eid = str(ev.get("id") or ev.get("event_id") or "")
            etype = str(ev.get("type") or ev.get("event_type") or "")
            ts = str(ev.get("ts") or ev.get("timestamp") or ev.get("created_at") or "")
            payload = ev.get("payload")
            if isinstance(payload, dict):
                payload = json.dumps(payload, ensure_ascii=False)[:200]
            else:
                payload = str(payload or "")[:200]
            lines.append(f"- [{eid}] {etype} @{ts} {payload}".rstrip())
        return lines

    def _tool_signal_pull(self, args: Dict[str, Any]) -> str:
        """sgme_signal_pull：拉取未消费关怀信号（只拉取，不消费）。

        契约：GET {base}/v1/events/pull?subscriber_id=<agent_id>&limit=N
        返回 {events:[...], next_cursor}。每次调用最多拉 limit 条（≤20），
        不循环拉空——会话开始时调一次即可，剩余留给后续轮次/其他消费者。
        """
        cli = self._http()
        if cli is None or not self._probe():
            return json.dumps({"error": "SGME Gateway 不可达"}, ensure_ascii=False)
        limit = min(max(int(args.get("limit", 20)), 1), 20)
        try:
            r = cli.get(
                f"{self.base_url}/v1/events/pull",
                params={"subscriber_id": self.agent_id, "limit": limit},
                headers={"X-API-Key": self.agent_key},
            )
            if r.status_code != 200:
                return json.dumps({"error": f"SGME 返回 {r.status_code}"}, ensure_ascii=False)
            data = r.json()
            events = data.get("events", [])[:limit]
            next_cursor = data.get("next_cursor")
            summary = "\n".join(self._fmt_signal_events(events))
            if not events:
                return json.dumps(
                    {"events": [], "next_cursor": next_cursor, "message": "暂无未消费关怀信号"},
                    ensure_ascii=False,
                )
            return json.dumps(
                {"events": events, "next_cursor": next_cursor, "summary": summary},
                ensure_ascii=False,
            )
        except Exception as e:
            return json.dumps({"error": f"拉取信号失败: {e}"}, ensure_ascii=False)

    def _tool_signal_claim(self, args: Dict[str, Any]) -> str:
        """sgme_signal_claim：原子认领关怀信号（谁消费谁标记）。

        契约：POST {base}/v1/admin/care/signals/{event_id}/consume
        已被他人消费 → 409 ERR_CONFLICT（认领失败，跳过即可，不重试）。
        """
        cli = self._http()
        if cli is None or not self._probe():
            return json.dumps({"error": "SGME Gateway 不可达"}, ensure_ascii=False)
        event_id = str(args.get("event_id", "")).strip()
        if not event_id:
            return json.dumps({"error": "缺少 event_id"}, ensure_ascii=False)
        try:
            r = cli.post(
                f"{self.base_url}/v1/admin/care/signals/{_path_seg(event_id)}/consume",
                headers={"X-API-Key": self.agent_key},
            )
            if r.status_code == 409:
                return json.dumps(
                    {"event_id": event_id, "claimed": False, "message": "该信号已被其他 agent 认领消费，跳过即可"},
                    ensure_ascii=False,
                )
            if r.status_code != 200:
                return json.dumps({"error": f"SGME 返回 {r.status_code}: {r.text[:150]}"}, ensure_ascii=False)
            data = r.json()
            if isinstance(data, dict):
                data.setdefault("event_id", event_id)
                data.setdefault("claimed", True)
            return json.dumps(data, ensure_ascii=False)
        except Exception as e:
            return json.dumps({"error": f"认领信号失败: {e}"}, ensure_ascii=False)

    def _tool_signal_ack(self, args: Dict[str, Any]) -> str:
        """sgme_signal_ack：写关怀信号消费回执（认领后报告处理结果，供溯源）。

        契约：POST {base}/v1/admin/care/signals/{event_id}/ack
        body {"status": "acked", "result": "<摘要>"}；status 限 claimed/acked/failed。
        """
        cli = self._http()
        if cli is None or not self._probe():
            return json.dumps({"error": "SGME Gateway 不可达"}, ensure_ascii=False)
        event_id = str(args.get("event_id", "")).strip()
        if not event_id:
            return json.dumps({"error": "缺少 event_id"}, ensure_ascii=False)
        status = str(args.get("status", "acked")).strip() or "acked"
        if status not in ("claimed", "acked", "failed"):
            return json.dumps({"error": f"非法回执状态: {status}（限 claimed/acked/failed）"}, ensure_ascii=False)
        result = str(args.get("result", "")).strip()
        try:
            r = cli.post(
                f"{self.base_url}/v1/admin/care/signals/{_path_seg(event_id)}/ack",
                json={"status": status, "result": result},
                headers={"X-API-Key": self.agent_key},
            )
            if r.status_code != 200:
                return json.dumps({"error": f"SGME 返回 {r.status_code}: {r.text[:150]}"}, ensure_ascii=False)
            data = r.json()
            if isinstance(data, dict):
                data.setdefault("event_id", event_id)
            return json.dumps(data, ensure_ascii=False)
        except Exception as e:
            return json.dumps({"error": f"写回执失败: {e}"}, ensure_ascii=False)

    # ---------- 生命周期 ----------

    def shutdown(self) -> None:
        """关闭客户端。B152（2026-09-05）：加锁幂等——并发 close 同一 httpx client
        会触发套接字竞争（WinError 10038），关一次 + 置 None 即可。"""
        with self._client_lock:
            if self._client is None:
                return
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None


def _load_plugin_config() -> dict:
    """读插件自身 plugin.yaml 的 config 段（不依赖任何 ctx 能力 / yaml 库，CLI/gateway 双环境都可用）。

    优先级：插件 manifest config > 环境变量（SGME_BASE_URL 等）> 代码默认值。
    用正则提取（瘦桥接原则，不引入 yaml 依赖）：只认 `  key: value` 形式的顶层键。
    """
    cfg: dict = {}
    try:
        yaml_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "plugin.yaml")
        if not os.path.exists(yaml_path):
            return cfg
        with open(yaml_path, encoding="utf-8") as f:
            for line in f:
                line = line.rstrip("\n")
                # 仅顶层 config 段内的 `key: value`（两个空格缩进，value 不含冒号+空格）
                if not line.startswith("  ") or line.startswith("    "):
                    continue
                if ":" not in line:
                    continue
                key, _, val = line.partition(":")
                key = key.strip()
                val = val.strip()
                if not key or not val or val.startswith("#"):
                    continue
                # 剥离行内注释（` # ...`）与包裹引号
                if " #" in val:
                    val = val.split(" #", 1)[0].strip()
                val = val.strip('"').strip("'").strip()
                if not val:
                    continue
                cfg[key] = val
    except Exception:
        pass
    return cfg


def register(ctx=None) -> "SGMEProvider":
    """Hermes 插件入口。

    兼容两种加载方式：
    - 插件式：ctx 是 _ProviderCollector，调 register_memory_provider 捕获
    - 直接式：无 ctx 时返回实例（MemoryProvider 子类扫描兜底）

    配置来源（2026-08-20 修复）：
    - 优先插件自身 plugin.yaml 的 config.base_url（不依赖 ctx.get_config——
      _ProviderCollector 只转发 register_*，get_config 会 AttributeError）
    - 再尝试 ctx.get_config()（真 PluginContext 场景）
    - 最后回退环境变量/默认值（SGME_BASE_URL 等）
    """
    # ① 插件 manifest config（最可靠，双环境一致）
    manifest_cfg = _load_plugin_config()
    base_url = manifest_cfg.get("base_url") or None
    inject_profile = manifest_cfg.get("inject_profile") or manifest_cfg.get("inject_mode") or None

    # ② ctx.get_config() 覆盖（真 PluginContext 场景；_ProviderCollector 会 AttributeError）
    if ctx is not None and hasattr(ctx, "get_config"):
        try:
            base_url = ctx.get_config("base_url") or base_url
            inject_profile = (
                ctx.get_config("inject_profile")
                or ctx.get_config("inject_mode")
                or inject_profile
            )
        except Exception:
            pass

    # ③ 环境覆盖优先（经规则11解析层；密钥只从环境读，不落 config）
    base_url = _resolve_setting("SGME_BASE_URL", "") or base_url
    agent_key = _resolve_setting("SGME_AGENT_KEY", "") or None
    admin_key = _resolve_setting("SGME_ADMIN_KEY", "") or None

    provider = SGMEProvider(
        base_url=base_url,
        agent_key=agent_key,
        admin_key=admin_key,
        inject_profile=inject_profile,
    )
    if ctx is not None and hasattr(ctx, "register_memory_provider"):
        ctx.register_memory_provider(provider)
        return provider
    return provider
