"""tests/test_t465_startup_guard.py：T-465 ② 非回环 bind + 无 TLS 的启动边界。

覆盖：
1. is_loopback_bind 判定（127.0.0.0/8、::1、localhost → 回环；
   0.0.0.0 / :: / 空串 / 局域网 IP / 主机名 → 非回环）
2. evaluate_bind_security 四象限：回环放行 / 非回环无 TLS 拒绝 /
   SGME_ALLOW_PLAINTEXT=1 强告警放行 / cert+key 放行
3. TLS 配置不完整（只给 cert 或只给 key）、证书文件不存在 → 拒绝
4. main() 接线：拒绝发生在 create_app 之前（不建库不启服务）+ SystemExit(2)；
   放行时 ssl_certfile / ssl_keyfile 透传 uvicorn.run
"""
from __future__ import annotations

import sys

import pytest

import sgme.__main__ as main_mod
from sgme.__main__ import main as main_entry
from sgme.startup_guard import evaluate_bind_security, is_loopback_bind

_ENV_KEYS = ("SGME_HOST", "SGME_PORT", "SGME_TLS_CERT", "SGME_TLS_KEY", "SGME_ALLOW_PLAINTEXT")


def _prep_env(monkeypatch, **env: str) -> None:
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)


def _patch_runtime(monkeypatch, captured: list[dict], app_calls: list[dict]):
    class _FakeUvicorn:
        @staticmethod
        def run(app, **kwargs):
            captured.append(kwargs)

    monkeypatch.setitem(sys.modules, "uvicorn", _FakeUvicorn)
    monkeypatch.setattr(main_mod, "create_app", lambda **kw: app_calls.append(kw) or object())


# ---------- 1. 回环判定 ----------


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.5", "::1", "localhost", "LOCALHOST"])
def test_is_loopback_bind_true(host):
    assert is_loopback_bind(host) is True


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "", None, "10.0.0.8", "10.1.2.3", "sgme.example"])
def test_is_loopback_bind_false(host):
    assert is_loopback_bind(host) is False


# ---------- 2. evaluate_bind_security 四象限 ----------


def test_loopback_plaintext_ok():
    """回环 bind 不要求 TLS（本机开发/单机部署零回归）。"""
    d = evaluate_bind_security("127.0.0.1", certfile=None, keyfile=None, allow_plaintext=False)
    assert d.action == "ok"
    assert d.message == ""


def test_non_loopback_plaintext_refused():
    """非回环 bind + 无 TLS + 未显式放行 → 拒绝启动，提示两条出路。"""
    d = evaluate_bind_security("0.0.0.0", certfile=None, keyfile=None, allow_plaintext=False)
    assert d.action == "refuse"
    assert "SGME_ALLOW_PLAINTEXT=1" in d.message
    assert "SGME_TLS_CERT" in d.message
    assert "0.0.0.0" in d.message


def test_non_loopback_plaintext_allowed_warns():
    """显式 SGME_ALLOW_PLAINTEXT=1 → 放行但强告警（含风险说明）。"""
    d = evaluate_bind_security("0.0.0.0", certfile=None, keyfile=None, allow_plaintext=True)
    assert d.action == "warn"
    assert "明文" in d.message
    assert "0.0.0.0" in d.message


def test_non_loopback_with_tls_ok(tmp_path):
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    cert.write_text("dummy", encoding="utf-8")
    key.write_text("dummy", encoding="utf-8")

    d = evaluate_bind_security("0.0.0.0", certfile=str(cert), keyfile=str(key), allow_plaintext=False)
    assert d.action == "ok"


# ---------- 3. TLS 配置不完整 / 文件缺失 ----------


def test_tls_cert_without_key_refused(tmp_path):
    cert = tmp_path / "cert.pem"
    cert.write_text("dummy", encoding="utf-8")

    d = evaluate_bind_security("0.0.0.0", certfile=str(cert), keyfile=None, allow_plaintext=False)
    assert d.action == "refuse"
    assert "成对" in d.message


def test_tls_key_without_cert_refused(tmp_path):
    key = tmp_path / "key.pem"
    key.write_text("dummy", encoding="utf-8")

    d = evaluate_bind_security("0.0.0.0", certfile=None, keyfile=str(key), allow_plaintext=False)
    assert d.action == "refuse"
    assert "成对" in d.message


def test_tls_missing_file_refused(tmp_path):
    cert = tmp_path / "missing-cert.pem"
    key = tmp_path / "missing-key.pem"

    d = evaluate_bind_security("0.0.0.0", certfile=str(cert), keyfile=str(key), allow_plaintext=False)
    assert d.action == "refuse"
    assert "不存在" in d.message


# ---------- 4. main() 接线 ----------


def test_main_refuses_non_loopback_plaintext_before_create_app(monkeypatch, capsys):
    """SGME_HOST=0.0.0.0 且无 TLS/未放行 → SystemExit(2)，create_app 与 uvicorn.run 都不执行。"""
    _prep_env(monkeypatch, SGME_HOST="0.0.0.0", SGME_PORT="9910")
    captured: list[dict] = []
    app_calls: list[dict] = []
    _patch_runtime(monkeypatch, captured, app_calls)

    with pytest.raises(SystemExit) as exc:
        main_entry()

    assert exc.value.code == 2
    assert app_calls == []
    assert captured == []
    err = capsys.readouterr().err
    assert "SGME_ALLOW_PLAINTEXT=1" in err


def test_main_allows_non_loopback_with_explicit_plaintext(monkeypatch, capsys):
    """显式放行 → 正常启动 + stderr 强告警；uvicorn 不带 ssl 参数。"""
    _prep_env(monkeypatch, SGME_HOST="0.0.0.0", SGME_PORT="9910", SGME_ALLOW_PLAINTEXT="1")
    captured: list[dict] = []
    app_calls: list[dict] = []
    _patch_runtime(monkeypatch, captured, app_calls)

    main_entry()

    assert len(app_calls) == 1
    assert len(captured) == 1
    assert captured[0]["host"] == "0.0.0.0"
    assert "ssl_certfile" not in captured[0]
    assert "明文" in capsys.readouterr().err


def test_main_passes_tls_files(monkeypatch, tmp_path):
    """cert/key 齐备 → uvicorn.run 收到 ssl_certfile / ssl_keyfile。"""
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    cert.write_text("dummy", encoding="utf-8")
    key.write_text("dummy", encoding="utf-8")
    _prep_env(
        monkeypatch,
        SGME_HOST="0.0.0.0",
        SGME_PORT="9910",
        SGME_TLS_CERT=str(cert),
        SGME_TLS_KEY=str(key),
    )
    captured: list[dict] = []
    app_calls: list[dict] = []
    _patch_runtime(monkeypatch, captured, app_calls)

    main_entry()

    assert captured[0]["ssl_certfile"] == str(cert)
    assert captured[0]["ssl_keyfile"] == str(key)


def test_main_loopback_default_no_tls_no_warning(monkeypatch, capsys):
    """默认 127.0.0.1 → 无告警、无 ssl 参数（零回归）。"""
    _prep_env(monkeypatch, SGME_PORT="9910")
    captured: list[dict] = []
    app_calls: list[dict] = []
    _patch_runtime(monkeypatch, captured, app_calls)

    main_entry()

    assert captured[0]["host"] == "127.0.0.1"
    assert "ssl_certfile" not in captured[0]
    assert capsys.readouterr().err == ""
