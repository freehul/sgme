"""sgme/startup_guard.py：启动期网络边界守卫（T-465 ②，2026-12-02）。

背景：``python -m sgme`` 原先直接 uvicorn.run(host=...)，非回环 bind（0.0.0.0）
且无 TLS 时全程明文——同网段任何人可抓包拿到 X-API-Key 与全部请求/响应体。
本模块把「非回环 bind 必须有 TLS，否则显式逃生」做成可测的纯函数，
由 ``sgme/__main__.py`` 在 create_app 之前调用（拒绝时不开库、不起服务）。

判定口径：
- 回环 bind（127.0.0.0/8、::1、localhost）→ 放行，不要求 TLS（本机开发零回归）；
- 非回环 bind + cert/key 齐备 → 放行（uvicorn 以 HTTPS 启动）；
- 非回环 bind + 无 TLS + SGME_ALLOW_PLAINTEXT=1 → 放行但强告警
  （反代/容器网络已终止 TLS 的部署）；
- 其余 → 拒绝启动，给出可行动出路。

纯叶子模块：只依赖标准库，任何层可安全 import。
"""
from __future__ import annotations

from ipaddress import ip_address
from pathlib import Path
from typing import NamedTuple


class BindDecision(NamedTuple):
    """启动判定：action ∈ {"ok", "warn", "refuse"}；message 为中文可行动说明。"""

    action: str
    message: str


def is_loopback_bind(host: str | None) -> bool:
    """绑定地址是否回环：127.0.0.0/8、::1、localhost。

    空串（= INADDR_ANY，监听全部网卡）、0.0.0.0、::、局域网 IP、主机名一律 False
    ——安全侧失败：宁可要求配置 TLS，不可把「看起来像本机」当回环。
    """
    h = (host or "").strip().lower()
    if not h:
        return False
    if h == "localhost":
        return True
    try:
        return ip_address(h).is_loopback
    except ValueError:
        return False


def evaluate_bind_security(
    host: str | None,
    *,
    certfile: str | None,
    keyfile: str | None,
    allow_plaintext: bool,
    env_name: str = "SGME_HOST",
) -> BindDecision:
    """启动前判定网络边界（纯函数，不读环境变量、不起服务）。

    Args:
        host: uvicorn 绑定地址（HTTP 侧读 SGME_HOST；MCP 侧读 SGME_MCP_HOST）。
        certfile / keyfile: TLS 证书/私钥路径（SGME_TLS_CERT / SGME_TLS_KEY）。
        allow_plaintext: 是否显式放行明文（SGME_ALLOW_PLAINTEXT=1）。
        env_name: 绑定地址的环境变量名——仅用于 message 指路（默认 HTTP 侧
            SGME_HOST；MCP 侧传 SGME_MCP_HOST，避免让运维去改错变量）。

    Returns:
        BindDecision：ok 正常启动；warn 打印强告警后启动；refuse 拒绝启动（退出码 2）。
    """
    cert = (certfile or "").strip()
    key = (keyfile or "").strip()

    # TLS 配置要么都不给、要么成对给——只给一半是配置错误，回环也一样拒绝
    if bool(cert) != bool(key):
        return BindDecision(
            "refuse",
            "TLS 配置不完整：SGME_TLS_CERT 与 SGME_TLS_KEY 必须成对设置"
            f"（当前 cert={'有' if cert else '无'} / key={'有' if key else '无'}）",
        )
    if cert and key:
        missing = [p for p in (cert, key) if not Path(p).is_file()]
        if missing:
            return BindDecision(
                "refuse",
                "TLS 证书/私钥文件不存在：" + "、".join(missing) +
                "（检查 SGME_TLS_CERT / SGME_TLS_KEY 路径）",
            )
        return BindDecision("ok", "")

    if is_loopback_bind(host):
        return BindDecision("ok", "")

    bind_desc = (host or "").strip() or "<空>"
    if allow_plaintext:
        return BindDecision(
            "warn",
            f"[安全告警] SGME 以明文 HTTP 绑定非回环地址 {bind_desc}："
            "同网段/公网可抓包读取 X-API-Key 与全部请求响应。"
            "已由 SGME_ALLOW_PLAINTEXT=1 显式放行——仅限反向代理/容器网络已终止 TLS 的部署；"
            f"裸暴露请改用 SGME_TLS_CERT / SGME_TLS_KEY 启动 HTTPS，或改绑 {env_name}=127.0.0.1。",
        )

    return BindDecision(
        "refuse",
        f"[启动失败] {env_name}={bind_desc} 是非回环地址，但未配置 TLS——"
        "明文对外会泄露 X-API-Key 与记忆数据。\n"
        "  处置：① 配置 SGME_TLS_CERT / SGME_TLS_KEY 以 HTTPS 启动\n"
        f"        ② 改绑 {env_name}=127.0.0.1（仅本机访问）\n"
        "        ③ 确由反向代理/容器网络终止 TLS 时，显式设置 SGME_ALLOW_PLAINTEXT=1 跳过本检查",
    )
