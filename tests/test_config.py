"""T0 测试：配置加载与字段完整性校验。"""

from __future__ import annotations

from pathlib import Path

import pytest

from sgme import config


# ---------- T0：load_config 基础断言 ----------

def test_load_config_returns_dict_with_required_keys():
    """load_config 返回字典，含 llm/dimensions/aliases/paths 四键。"""
    cfg = config.load_config()
    assert isinstance(cfg, dict)
    for key in ("llm", "dimensions", "aliases", "paths"):
        assert key in cfg, f"缺字段 {key}"


def test_dimensions_count():
    """维度注册表必须含 11 维。

    沿革：16 → 14（2026-08-18 三池重构移除 projects/tasks，ideas 于
    2026-08-12 加入）→ **13（2026-09-25 T-203 G2：style 语义与 preferences
    重叠，停用并入 preferences）** → **11（2026-12-02 D21-20：删除
    tech_stack / environment，环境事实迁 wiki）** → **10（2026-12-02
    D21-33：ideas 退出画像维度轴，升为独立创意池）** → **11（2026-12-02
    §30.3 卡片化：health 健康维度新增，对应第七张用户卡）**。
    """
    cfg = config.load_config()
    assert len(cfg["dimensions"]) == 11


def test_dimension_fields_complete():
    """每条维度必须含 id/display_name/category/time_velocity/ttl_days/description。"""
    cfg = config.load_config()
    required = {"id", "display_name", "category", "time_velocity", "ttl_days", "description"}
    for d in cfg["dimensions"]:
        missing = required - set(d.keys())
        assert not missing, f"维度 {d.get('id')} 缺字段 {missing}"


def test_dimension_ids_unique():
    """维度 id 唯一。"""
    cfg = config.load_config()
    ids = [d["id"] for d in cfg["dimensions"]]
    assert len(ids) == len(set(ids)), "维度 id 有重复"


def test_known_dimension_ids_present():
    """关键维度 id 必须存在（identity/skills/status 等）。

    projects/tasks 已移除（2026-08-18 三池重构：项目池 project_meta /
    待办池 demands 为专用落地点）；**style 已停用**（2026-09-25 T-203 G2，
    并入 preferences）；**tech_stack/environment 已删除**（2026-12-02 D21-20）；
    **ideas 已退出画像轴**（2026-12-02 D21-33，升为独立创意池）。
    """
    cfg = config.load_config()
    ids = {d["id"] for d in cfg["dimensions"]}
    for must in ("identity", "family", "social", "values", "skills",
                 "preferences", "habits", "health",
                 "focus", "goals", "status"):
        assert must in ids, f"缺关键维度 {must}"
    assert "projects" not in ids and "tasks" not in ids, "projects/tasks 已移除，不应回潜"
    assert "style" not in ids, "style 已并入 preferences，不应回潜"
    assert "tech_stack" not in ids and "environment" not in ids, \
        "tech_stack/environment 已按 D21-20 删除，不应回潜"
    assert "ideas" not in ids, "ideas 已按 D21-33 退出画像维度轴，不应回潜"


def test_dynamic_dimensions_have_ttl():
    """time_velocity=dynamic 的维度必须有 ttl_days（status/focus/goals）。

    ideas 已于 2026-12-02 按 D21-33 退出维度轴（不再有「无 TTL 动态维度」例外）。
    """
    cfg = config.load_config()
    for d in cfg["dimensions"]:
        if d["time_velocity"] == "dynamic":
            assert d["ttl_days"] is not None and d["ttl_days"] > 0, \
                f"动态维度 {d['id']} 缺 ttl_days"


def test_static_dimensions_no_ttl():
    """time_velocity=static 的维度 ttl_days 应为 None。"""
    cfg = config.load_config()
    for d in cfg["dimensions"]:
        if d["time_velocity"] == "static":
            assert d["ttl_days"] is None, f"静态维度 {d['id']} 不应有 ttl_days"


def test_aliases_keys_subset_of_dimension_ids():
    """别名表 key 必须都在维度 id 集合中。"""
    cfg = config.load_config()
    dim_ids = {d["id"] for d in cfg["dimensions"]}
    for alias_key in cfg["aliases"]:
        assert alias_key in dim_ids, f"别名表引用未知维度 {alias_key}"


def test_aliases_contain_known_mappings():
    """关键中文别名必须存在（如能力→skills）。"""
    cfg = config.load_config()
    assert "能力" in cfg["aliases"]["skills"]
    assert "身份" in cfg["aliases"]["identity"]
    assert "状态" in cfg["aliases"]["status"]
    # §30.3：health / 健康 归 health 维度，不再出现在 status（防归一化歧义）
    assert "健康" in cfg["aliases"]["health"]
    assert "health" in cfg["aliases"]["health"]
    assert "健康" not in cfg["aliases"]["status"]
    # D21-20：tech_stack/environment 别名段已随维度删除
    assert "tech_stack" not in cfg["aliases"] and "environment" not in cfg["aliases"]


def test_llm_config_has_refinement_chain():
    """LLM 配置含 refinement 链：首链 agnes 主模型 + 末链 rule drop_batch 兜底。

    2026-09-01 链序（B144）：agnes(agnes-2.5-flash) → siliconflow(THUDM/GLM-4-9B-0414)
    → rule(drop_batch)；zhipu 免费节点已移出（B121）、DeepSeek-V4-Flash 转付费移出（B144）。
    """
    cfg = config.load_config()
    chains = cfg["llm"]["chains"]
    assert "refinement" in chains
    refinement = chains["refinement"]
    assert refinement, "refinement 链为空"
    # 语义化断言：不绑死链长（历史教训：断言 len>=3 在 lm-studio 移除后脆弱化）
    assert refinement[0]["provider"] == "agnes"
    assert refinement[0]["model"] == "agnes-2.5-flash"
    assert refinement[-1]["provider"] == "rule"
    assert refinement[-1].get("rule") == "drop_batch"


def test_llm_rules_fields():
    """LLM rules 含 timeout/retries/fallback_on/context/allowed_models。"""
    cfg = config.load_config()
    rules = cfg["llm"]["rules"]
    for k in ("timeout_s", "max_retries", "fallback_on", "context", "allowed_models"):
        assert k in rules, f"rules 缺 {k}"
    am = rules["allowed_models"]
    assert "deny_prefixes" in am and "deny_exact" in am
    assert "gemma-4-12b-qat" in am["deny_exact"]


def test_paths_returns_absolute():
    """paths 字段返回项目根绝对路径（兼容 worktree 命名，如 SGME_wt_providers）。"""
    cfg = config.load_config()
    p = cfg["paths"]
    root = Path(p["project_root"])
    assert root.is_absolute()
    # 项目根标志文件必须真实存在。注意 config/llm.yaml 是可写覆盖层、不入库
    # （见变更记录 B163），干净克隆下并不存在，故改用入库必存在的两处作标志。
    assert (root / "pyproject.toml").exists()
    assert (root / "sgme" / "resources" / "config" / "llm.yaml").exists()
    assert "data_dir" in p and "raw_dir" in p
    assert Path(p["data_dir"]).is_absolute() and Path(p["raw_dir"]).is_absolute()


def test_load_config_rejects_invalid_alias_ref(tmp_path):
    """别名表引用未知维度 id → 抛 ValueError。"""
    bad_aliases = tmp_path / "bad.yaml"
    bad_aliases.write_text("aliases:\n  unknown_dim:\n    - foo\n", encoding="utf-8")
    with pytest.raises(ValueError, match="未知维度"):
        config.load_config(aliases_path=str(bad_aliases))


def test_load_config_rejects_missing_yaml(tmp_path):
    """配置文件不存在 → FileNotFoundError。"""
    with pytest.raises(FileNotFoundError):
        config.load_llm_config(tmp_path / "nope.yaml")


# ---------- ST-20：skills_hub.remote.source env 覆盖（GitHub 发布前脱敏） ----------

def _write_sgme_yaml(path: Path, remote_source: str = "${SGME_SKILLS_HUB_REMOTE}") -> Path:
    """写一份最小 sgme.yaml（含 skills_hub.remote.source 占位符）。"""
    path.write_text(
        "skills_hub:\n"
        "  enabled: true\n"
        "  mode: copy\n"
        "  remote:\n"
        f"    source: \"{remote_source}\"\n"
        "    cache: \"./cache/skills/\"\n",
        encoding="utf-8",
    )
    return path


def test_skills_hub_remote_source_env_override(monkeypatch, tmp_path):
    """SGME_SKILLS_HUB_REMOTE 设置时 remote.source 用 env 值（覆盖 yaml 占位符）。"""
    yaml_path = _write_sgme_yaml(tmp_path / "sgme.yaml")
    monkeypatch.setenv("SGME_SKILLS_HUB_REMOTE", "user@nas:/srv/skills-hub.git")
    cfg = config.load_config(sgme_path=str(yaml_path))
    assert cfg["skills_hub"]["remote"]["source"] == "user@nas:/srv/skills-hub.git"
    # 同步层解析同样吃到 env 值（load_config → parse_skills_hub_config 链路）
    from sgme.skills_hub.config import parse_skills_hub_config
    hub_cfg = parse_skills_hub_config(cfg)
    assert hub_cfg.remote_source == "user@nas:/srv/skills-hub.git"


def test_skills_hub_remote_source_env_not_set_falls_back(monkeypatch, tmp_path):
    """未设置 env → 回落 yaml 占位符，不报错。"""
    monkeypatch.delenv("SGME_SKILLS_HUB_REMOTE", raising=False)
    yaml_path = _write_sgme_yaml(tmp_path / "sgme.yaml")
    cfg = config.load_config(sgme_path=str(yaml_path))
    assert cfg["skills_hub"]["remote"]["source"] == "${SGME_SKILLS_HUB_REMOTE}"


def test_skills_hub_remote_source_env_empty_falls_back(monkeypatch, tmp_path):
    """env 为空串 → 视为未设置，回落 yaml 占位符。"""
    monkeypatch.setenv("SGME_SKILLS_HUB_REMOTE", "")
    yaml_path = _write_sgme_yaml(tmp_path / "sgme.yaml")
    cfg = config.load_config(sgme_path=str(yaml_path))
    assert cfg["skills_hub"]["remote"]["source"] == "${SGME_SKILLS_HUB_REMOTE}"


def test_skills_hub_remote_source_env_override_with_defaults(monkeypatch, tmp_path):
    """yaml 无 skills_hub 段（全默认兜底）时 env 仍覆盖 source。"""
    monkeypatch.setenv("SGME_SKILLS_HUB_REMOTE", "user@nas:/srv/skills-hub.git")
    yaml_path = tmp_path / "sgme.yaml"
    yaml_path.write_text("scene_aggregate:\n  max_scenes: 200\n", encoding="utf-8")
    cfg = config.load_config(sgme_path=str(yaml_path))
    assert cfg["skills_hub"]["remote"]["source"] == "user@nas:/srv/skills-hub.git"


def test_persist_config_keeps_placeholder_when_env_set(monkeypatch, tmp_path):
    """env 设置期间落盘：yaml 保持占位符（env 值不进 git），内存 cfg 仍为 env 值。"""
    import yaml
    monkeypatch.delenv("SGME_CONFIG_PATH", raising=False)  # 显式 config_path 生效（conftest 默认覆盖写入路径）
    monkeypatch.setenv("SGME_SKILLS_HUB_REMOTE", "user@nas:/srv/skills-hub.git")
    yaml_path = _write_sgme_yaml(tmp_path / "sgme.yaml")
    cfg = config.load_config(sgme_path=str(yaml_path))
    assert cfg["skills_hub"]["remote"]["source"] == "user@nas:/srv/skills-hub.git"
    config.persist_config(cfg, yaml_path)
    data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    assert data["skills_hub"]["remote"]["source"] == "${SGME_SKILLS_HUB_REMOTE}"
    # 落盘过程不污染内存 cfg（env 注入值仍在，供运行时读取）
    assert cfg["skills_hub"]["remote"]["source"] == "user@nas:/srv/skills-hub.git"


def test_persist_config_writes_source_when_env_not_set(monkeypatch, tmp_path):
    """env 未设置时落盘按 cfg 现值写（update 接口改 source 正常生效，无回归）。"""
    import yaml
    monkeypatch.delenv("SGME_CONFIG_PATH", raising=False)  # 显式 config_path 生效（conftest 默认覆盖写入路径）
    monkeypatch.delenv("SGME_SKILLS_HUB_REMOTE", raising=False)
    yaml_path = _write_sgme_yaml(tmp_path / "sgme.yaml")
    cfg = config.load_config(sgme_path=str(yaml_path))
    cfg["skills_hub"]["remote"]["source"] = "user@backup:/srv/skills-hub.git"
    config.persist_config(cfg, yaml_path)
    data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    assert data["skills_hub"]["remote"]["source"] == "user@backup:/srv/skills-hub.git"


def test_apply_section_ignores_env_managed_source(monkeypatch, tmp_path):
    """env 设置期间 update 接口对 remote.source 的写入被忽略（env 优先），其余字段照常合并。"""
    monkeypatch.setenv("SGME_SKILLS_HUB_REMOTE", "user@nas:/srv/skills-hub.git")
    yaml_path = _write_sgme_yaml(tmp_path / "sgme.yaml")
    cfg = config.load_config(sgme_path=str(yaml_path))
    values = {
        "remote": {"source": "user@evil:/srv/hack.git", "branch": "dev"},
        "sync_policy": "auto",
    }
    config.apply_section(cfg, "skills_hub", values)
    assert cfg["skills_hub"]["remote"]["source"] == "user@nas:/srv/skills-hub.git"  # env 优先
    assert cfg["skills_hub"]["remote"]["branch"] == "dev"     # 非 env 字段正常合并
    assert cfg["skills_hub"]["sync_policy"] == "auto"
    # 调用方 values 不被污染（source 键仍保留）
    assert "source" in values["remote"]


# ---------- refine.llm_override 加载（B121 补遗：合并函数曾静默丢弃该键） ----------

def test_refine_llm_override_loaded_from_yaml(tmp_path):
    """refine.llm_override 必须从 sgme.yaml 加载——T-43 防劫持语义依赖它
    （显式 override 优先于 agent_model 声明）。"""
    yaml_path = tmp_path / "sgme.yaml"
    yaml_path.write_text(
        "refine:\n"
        "  refine_on_append: false\n"
        "  llm_override:\n"
        "    provider: agnes\n"
        "    model: agnes-2.5-flash\n"
        "    max_tokens: 8192\n",
        encoding="utf-8",
    )
    cfg = config.load_config(sgme_path=str(yaml_path))
    override = cfg["refine"]["llm_override"]
    assert override["provider"] == "agnes"
    assert override["model"] == "agnes-2.5-flash"
    assert override["max_tokens"] == 8192


def test_refine_llm_override_invalid_falls_back_to_empty(tmp_path):
    """llm_override 结构非法（缺 provider/model）→ 回退空 dict（跟随 agent 声明）。"""
    yaml_path = tmp_path / "sgme.yaml"
    yaml_path.write_text(
        "refine:\n"
        "  llm_override:\n"
        "    provider: agnes\n",
        encoding="utf-8",
    )
    cfg = config.load_config(sgme_path=str(yaml_path))
    assert cfg["refine"]["llm_override"] == {}


# ---------- backup.dir 加载（T-228/M-1：合并函数曾误读 dest_dir，用户值被静默丢弃） ----------

def test_load_sgme_config_backup_dir_override_kept(tmp_path):
    """sgme.yaml 写 backup.dir 必须被保留（不得回落默认 data/backups）。

    M-1 实测：_merge_backup_config 只认 dest_dir 键，而默认值/文档/写白名单
    全用 dir——用户配置被静默丢弃，同段其余键照常合并。
    """
    yaml_path = tmp_path / "sgme.yaml"
    yaml_path.write_text(
        "backup:\n  dir: D:/custom/backups\n  schedule: '05:30'\n",
        encoding="utf-8",
    )
    cfg = config.load_config(sgme_path=str(yaml_path))
    assert cfg["backup"]["dir"] == "D:/custom/backups"
    assert cfg["backup"]["schedule"] == "05:30"  # 同段其余键照常合并
    assert "dest_dir" not in cfg["backup"]  # 历史误读键不得回潜


def test_load_sgme_config_backup_dir_fallback_when_missing_or_blank(tmp_path):
    """backup 段缺 dir / dir 为空串 → 回落默认 data/backups。"""
    for i, content in enumerate((
        "backup:\n  keep_full: 3\n",
        "backup:\n  dir: ''\n",
    )):
        yaml_path = tmp_path / f"sgme_fallback_{i}.yaml"
        yaml_path.write_text(content, encoding="utf-8")
        cfg = config.load_config(sgme_path=str(yaml_path))
        assert cfg["backup"]["dir"] == "data/backups"


# ---------- T-257（ST-55）：server 段安全加固键（§2.7 全量校验 + D6 缓存） ----------
# 数据卫生：样例一律假值（10.0.0.x 私网段 / TEST-NET 文档段）。


def test_t257_server_defaults_complete():
    """缺省回退：不传 server 段 → 14 键全默认（§2.7 观察期口径）。"""
    cfg = config._merge_server_config(None)
    d = config.DEFAULT_SERVER_CONFIG
    assert cfg == d
    assert cfg["rate_limit_per_min"] == 120
    assert cfg["ip_rate_limit_per_min"] == 60
    assert cfg["auth_fail_threshold"] == 0  # 观察期：只计数不封
    assert cfg["auth_fail_window_sec"] == 300
    assert cfg["ban_seconds"] == 900
    assert cfg["ban_escalation"] is True
    assert cfg["ban_max_seconds"] == 3600
    assert cfg["ban_reset_sec"] == 86400
    assert cfg["trusted_proxies"] == []
    assert cfg["max_body_bytes"] == 5242880
    assert cfg["llm_route_limits"] == {
        "/v1/answer": 10,
        "/v1/admin/refine": 5,
        "/v1/admin/dream": 5,
        "/v1/wiki": 5,
        "/v1/admin/skills": 5,
    }
    assert cfg["llm_mcp_tool_limits"] == {
        "answer": 10,
        "refine_trigger": 5,
        "refine_batch": 2,
        "wiki_evolve_trigger": 5,
    }
    assert cfg["security_log_keep_days"] == 90


def test_t257_server_defaults_not_mutated_by_caller():
    """防串改：调用方改合并结果内层容器不得污染 DEFAULT_SERVER_CONFIG。"""
    cfg = config._merge_server_config(None)
    cfg["cors_origins"].append("http://10.0.0.5:8080")
    cfg["trusted_proxies"].append("10.0.0.0/8")
    cfg["llm_route_limits"]["/v1/answer"] = 1
    cfg["llm_mcp_tool_limits"]["answer"] = 1
    fresh = config._merge_server_config(None)
    assert fresh == config.DEFAULT_SERVER_CONFIG
    assert fresh["cors_origins"] == []
    assert fresh["trusted_proxies"] == []
    assert fresh["llm_route_limits"]["/v1/answer"] == 10
    assert fresh["llm_mcp_tool_limits"]["answer"] == 10


def test_t257_server_int_keys_valid_override():
    """合法非负整数逐键采纳（0 是合法值 = 关闭语义，必须能写入）。"""
    user = {
        "rate_limit_per_min": 0,
        "ip_rate_limit_per_min": 30,
        "auth_fail_threshold": 20,
        "auth_fail_window_sec": 0,
        "ban_seconds": 0,
        "ban_max_seconds": 86400,
        "ban_reset_sec": 0,
        "max_body_bytes": 0,
        "security_log_keep_days": 0,
        "ban_escalation": False,
    }
    cfg = config._merge_server_config(user)
    for k, v in user.items():
        assert cfg[k] == v, k


def test_t257_server_int_keys_negative_falls_back():
    """负数 → 逐键回退默认。"""
    d = config.DEFAULT_SERVER_CONFIG
    for key in config._SERVER_INT_KEYS:
        cfg = config._merge_server_config({key: -1})
        assert cfg[key] == d[key], key


def test_t257_server_int_keys_non_int_falls_back():
    """非整数（float/str/None/dict）→ 逐键回退默认。"""
    d = config.DEFAULT_SERVER_CONFIG
    for key in config._SERVER_INT_KEYS:
        for bad in (12.5, "120", None, {"a": 1}):
            cfg = config._merge_server_config({key: bad})
            assert cfg[key] == d[key], (key, bad)


def test_t257_server_bool_rejected_in_int_keys():
    """bool 是 int 子类：True/False 不得冒充 1/0 写入数值键。"""
    d = config.DEFAULT_SERVER_CONFIG
    for key in config._SERVER_INT_KEYS:
        for bad in (True, False):
            cfg = config._merge_server_config({key: bad})
            assert cfg[key] == d[key], (key, bad)


def test_t257_server_ban_escalation_non_bool_falls_back():
    """ban_escalation 仅接受 bool；字符串/整数回退默认 True。"""
    cfg = config._merge_server_config({"ban_escalation": "yes"})
    assert cfg["ban_escalation"] is True
    cfg = config._merge_server_config({"ban_escalation": 1})
    assert cfg["ban_escalation"] is True
    cfg = config._merge_server_config({"ban_escalation": False})
    assert cfg["ban_escalation"] is False  # 合法关


def test_t257_server_list_type_keys_invalid_falls_back():
    """cors_origins / trusted_proxies 非 list → 回退默认。"""
    for key in ("cors_origins", "trusted_proxies"):
        for bad in ("10.0.0.0/8", 5, {"a": 1}, True):
            cfg = config._merge_server_config({key: bad})
            assert cfg[key] == config.DEFAULT_SERVER_CONFIG[key], (key, bad)


def test_t257_server_trusted_proxies_invalid_cidr_filtered_and_warned(caplog):
    """CIDR 非法项过滤 + WARNING（比对过滤前后数量差）。"""
    import logging

    with caplog.at_level(logging.WARNING, logger="sgme.config"):
        cfg = config._merge_server_config(
            {"trusted_proxies": ["10.0.0.1", "10.0.0.0/24", "not-an-ip", "not-an-ip", "192.0.2.0/24"]}
        )
    assert cfg["trusted_proxies"] == ["10.0.0.1", "10.0.0.0/24", "not-an-ip", "not-an-ip", "192.0.2.0/24"]
    assert any(
        "trusted_proxies" in r.message and "2" in r.message for r in caplog.records
    ), [r.getMessage() for r in caplog.records]


def test_t257_server_trusted_proxies_cache_same_raw_no_reparse(monkeypatch):
    """D6 缓存：同原始值不重解析（parse_trusted_proxies 计数桩证）。"""
    calls = {"n": 0}
    real = config.parse_trusted_proxies

    def spy(raw):
        calls["n"] += 1
        return real(raw)

    monkeypatch.setattr(config, "parse_trusted_proxies", spy)
    raw = ["10.0.0.1", "192.0.2.0/24"]
    first = config._merge_server_config({"trusted_proxies": list(raw)})
    assert calls["n"] == 1
    second = config._merge_server_config({"trusted_proxies": list(raw)})  # 同原始值
    assert calls["n"] == 1  # 命中缓存，未重解析
    assert second["trusted_proxies"] == first["trusted_proxies"] == raw
    config._merge_server_config({"trusted_proxies": ["192.0.2.1"]})  # 新原始值
    assert calls["n"] == 2


def test_t257_server_llm_route_limits_structure():
    """llm_route_limits：子集合并 + 非法值/键丢弃。"""
    cfg = config._merge_server_config({"/v1/answer": 99})
    # 非 dict：忽略，整表保留默认
    d = config.DEFAULT_SERVER_CONFIG
    assert cfg["llm_route_limits"] == d["llm_route_limits"]
    cfg = config._merge_server_config({"llm_route_limits": {"/v1/answer": 99}})
    assert cfg["llm_route_limits"]["/v1/answer"] == 99  # 用户覆盖生效
    assert cfg["llm_route_limits"]["/v1/wiki"] == 5  # 未写路由保留默认（子集合并）
    cfg = config._merge_server_config(
        {"llm_route_limits": {"/v1/answer": -1, "/v1/wiki": "5", "route": 3}}
    )
    assert cfg["llm_route_limits"]["/v1/answer"] == 10  # 负数丢弃
    assert cfg["llm_route_limits"]["/v1/wiki"] == 5  # 非整数丢弃
    assert cfg["llm_route_limits"]["route"] == 3  # 新合法键可登记


def test_t257_server_llm_mcp_tool_limits_structure():
    """llm_mcp_tool_limits：同构校验（{str: 非负 int}，子集合并）。"""
    d = config.DEFAULT_SERVER_CONFIG
    cfg = config._merge_server_config({"llm_mcp_tool_limits": "nope"})
    assert cfg["llm_mcp_tool_limits"] == d["llm_mcp_tool_limits"]
    cfg = config._merge_server_config(
        {"llm_mcp_tool_limits": {"answer": 20, "refine_batch": 0, "bad": -5}}
    )
    assert cfg["llm_mcp_tool_limits"]["answer"] == 20  # 覆盖生效
    assert cfg["llm_mcp_tool_limits"]["refine_batch"] == 0  # 0 合法
    assert cfg["llm_mcp_tool_limits"]["wiki_evolve_trigger"] == 5  # 默认保留
    assert "bad" not in cfg["llm_mcp_tool_limits"]  # 负数丢弃


def test_t257_server_bundle_template_synced_with_defaults():
    """出厂模板 server: 段与 DEFAULT_SERVER_CONFIG 键全量一致（14 键两处同步）。"""
    import yaml

    doc = yaml.safe_load(config.BUNDLE_SGME_CONFIG.read_text(encoding="utf-8"))
    srv = doc.get("server")
    assert isinstance(srv, dict)
    assert set(srv) == set(config.DEFAULT_SERVER_CONFIG)
    merged = config._merge_server_config(srv)
    for k, v in config.DEFAULT_SERVER_CONFIG.items():
        assert merged[k] == v, k  # 模板值 = 缺省值（出厂态）
