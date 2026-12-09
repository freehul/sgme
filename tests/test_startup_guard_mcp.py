# -*- coding: utf-8 -*-
"""tests/test_startup_guard_mcp.py：T-469① MCP 9913 启动边界守卫。

覆盖：
1. _enforce_mcp_bind_guard 纯函数级判定（不起端口）：回环放行 / 非回环无 TLS
   拒绝（SystemExit(2) + 可行动 message）/ SGME_ALLOW_PLAINTEXT=1 告警放行 /
   cert+key 放行 / TLS 半配置拒绝。
2. mount_mcp 路径断言：非回环无 TLS → 拒绝发生在 run_mcp_server 之前
   （不起线程、不绑端口）；回环默认零回归；cert/key 透传 run_mcp_server。

TLS env 沿用 HTTP 侧 SGME_TLS_CERT / SGME_TLS_KEY / SGME_ALLOW_PLAINTEXT
（同进程同部署，一份 TLS 配置覆盖两个端口）。
"""
from __future__ import annotations

import os
import sys
import types

import pytest

import sgme.mcp_server as mcp_mod
from sgme.mcp_server import mount_mcp
from sgme.startup_guard import evaluate_bind_security

_ENV_KEYS = (
    "SGME_MCP_HOST", "SGME_MCP_PORT", "SGME_MCP_DISABLED",
    "SGME_TLS_CERT", "SGME_TLS_KEY", "SGME_ALLOW_PLAINTEXT",
)


def _prep_env(monkeypatch, **env: str) -> None:
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)


def _fake_app():
    """最小 app 替身：mount_mcp 读 state 上的 cfg/连接/安全实例等（均置空）。"""
    state = types.SimpleNamespace(
        cfg={}, mem_conn=None, session_conn=None, wiki_conn=None,
        skills_conn=None, credentials_conn=None, key_store=object(),
        security_state=None, security_ip_limiter=None,
        security_key_limiter=None, security_tool_limiter=None,
        security_log=None, log_dir="",
    )
    return types.SimpleNamespace(state=state)


# ---------- 1. _enforce_mcp_bind_guard 纯函数级 ----------


def test_mcp_guard_loopback_ok(monkeypatch, capsys):
    """默认回环 bind → 放行、无输出（本机开发零回归）。"""
    _prep_env(monkeypatch, SGME_MCP_HOST="127.0.0.1")
    mcp_mod._enforce_mcp_bind_guard("127.0.0.1", None, None)
    assert capsys.readouterr() == ("", "")


def test_mcp_guard_non_loopback_plaintext_refused(monkeypatch, capsys):
    """非回环 bind + 无 TLS + 未显式放行 → SystemExit(2)，message 可直接指导运维。"""
    _prep_env(monkeypatch, SGME_MCP_HOST="0.0.0.0")
    with pytest.raises(SystemExit) as exc:
        mcp_mod._enforce_mcp_bind_guard("0.0.0.0", None, None)
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "SGME_MCP_HOST=0.0.0.0" in err          # 指出哪个绑定不安全
    assert "SGME_TLS_CERT" in err                  # 出路①：配 TLS
    assert "SGME_ALLOW_PLAINTEXT=1" in err         # 出路③：显式放行
    assert "127.0.0.1" in err                      # 出路②：改绑回环


def test_mcp_guard_allow_plaintext_warns_only(monkeypatch, capsys):
    """SGME_ALLOW_PLAINTEXT=1 → 放行但 stderr 强告警（不退出）。"""
    _prep_env(monkeypatch, SGME_MCP_HOST="10.0.0.8", SGME_ALLOW_PLAINTEXT="1")
    mcp_mod._enforce_mcp_bind_guard("10.0.0.8", None, None)
    assert "明文" in capsys.readouterr().err


def test_mcp_guard_tls_pair_ok(monkeypatch, tmp_path, capsys):
    """cert/key 齐备 → 放行、无告警（uvicorn 以 HTTPS 起 MCP）。"""
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    cert.write_text("dummy", encoding="utf-8")
    key.write_text("dummy", encoding="utf-8")
    _prep_env(
        monkeypatch,
        SGME_MCP_HOST="0.0.0.0",
        SGME_TLS_CERT=str(cert),
        SGME_TLS_KEY=str(key),
    )
    mcp_mod._enforce_mcp_bind_guard("0.0.0.0", str(cert), str(key))
    assert capsys.readouterr() == ("", "")


def test_mcp_guard_tls_half_config_refused(monkeypatch, tmp_path):
    """只给 cert 不给 key → 拒绝（成对设置口径与 HTTP 侧一致）。"""
    cert = tmp_path / "cert.pem"
    cert.write_text("dummy", encoding="utf-8")
    _prep_env(monkeypatch, SGME_MCP_HOST="0.0.0.0", SGME_TLS_CERT=str(cert))
    with pytest.raises(SystemExit) as exc:
        mcp_mod._enforce_mcp_bind_guard("0.0.0.0", str(cert), None)
    assert exc.value.code == 2


def test_mcp_guard_reuses_http_decision(monkeypatch):
    """守卫与 HTTP 侧共用 evaluate_bind_security：同输入同判定（不复制逻辑）。"""
    _prep_env(monkeypatch)
    d = evaluate_bind_security("0.0.0.0", certfile=None, keyfile=None,
                                allow_plaintext=False)
    with pytest.raises(SystemExit):
        mcp_mod._enforce_mcp_bind_guard("0.0.0.0", None, None)
    assert d.action == "refuse"  # 与守卫拒绝同源


# ---------- 2. mount_mcp 路径断言（不真起端口） ----------


def _patch_startup(monkeypatch, calls: list[dict]):
    """桩掉 build_mcp_server / run_mcp_server：只记录调用，不起线程不绑端口。"""
    monkeypatch.setattr(mcp_mod, "build_mcp_server", lambda: object())
    monkeypatch.setattr(
        mcp_mod, "run_mcp_server",
        lambda mcp, key_store, host, port, conn=None, certfile=None, keyfile=None: calls.append(
            {"host": host, "port": port, "certfile": certfile, "keyfile": keyfile}),
    )


def test_mount_mcp_refuses_before_run_server(monkeypatch, capsys):
    """SGME_MCP_HOST=0.0.0.0 无 TLS → SystemExit(2)，run_mcp_server 未被调用。"""
    _prep_env(monkeypatch, SGME_MCP_HOST="0.0.0.0", SGME_MCP_PORT="9913")
    calls: list[dict] = []
    _patch_startup(monkeypatch, calls)

    with pytest.raises(SystemExit) as exc:
        mount_mcp(_fake_app(), start_server=True)

    assert exc.value.code == 2
    assert calls == []                       # 拒绝发生在启动之前
    assert "SGME_TLS_CERT" in capsys.readouterr().err


def test_mount_mcp_loopback_default_starts(monkeypatch):
    """默认 127.0.0.1 → 正常调用 run_mcp_server（零回归）。"""
    _prep_env(monkeypatch, SGME_MCP_PORT="9913")
    calls: list[dict] = []
    _patch_startup(monkeypatch, calls)

    mount_mcp(_fake_app(), start_server=True)

    assert len(calls) == 1
    assert calls[0]["host"] == "127.0.0.1"
    assert calls[0]["certfile"] is None and calls[0]["keyfile"] is None


def test_mount_mcp_passes_tls_files(monkeypatch, tmp_path):
    """cert/key 齐备 → 透传 run_mcp_server（MCP 实际以 HTTPS 启动）。"""
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    cert.write_text("dummy", encoding="utf-8")
    key.write_text("dummy", encoding="utf-8")
    _prep_env(
        monkeypatch,
        SGME_MCP_HOST="0.0.0.0", SGME_MCP_PORT="9913",
        SGME_TLS_CERT=str(cert), SGME_TLS_KEY=str(key),
    )
    calls: list[dict] = []
    _patch_startup(monkeypatch, calls)

    mount_mcp(_fake_app(), start_server=True)

    assert calls[0]["certfile"] == str(cert)
    assert calls[0]["keyfile"] == str(key)


def test_mount_mcp_plaintext_escape_hatch_starts(monkeypatch, capsys):
    """SGME_ALLOW_PLAINTEXT=1 → 放行启动 + stderr 强告警。"""
    _prep_env(monkeypatch, SGME_MCP_HOST="0.0.0.0",
              SGME_MCP_PORT="9913", SGME_ALLOW_PLAINTEXT="1")
    calls: list[dict] = []
    _patch_startup(monkeypatch, calls)

    mount_mcp(_fake_app(), start_server=True)

    assert len(calls) == 1
    assert "明文" in capsys.readouterr().err


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
