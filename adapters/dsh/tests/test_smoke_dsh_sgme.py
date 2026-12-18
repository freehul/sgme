"""T-526 真宿主冒烟脚本纯函数测试：脱敏、环境白名单/隔离、固定标记判定。"""
import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "smoke_dsh_sgme.py"
_spec = importlib.util.spec_from_file_location("smoke_dsh_sgme", _SCRIPT)
smoke = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(smoke)  # type: ignore[union-attr]


def test_redact_line_masks_url_token_and_auth_headers():
    line = "dsh web: http://127.0.0.1:12406/?token=fake-secret-123&x=1 Authorization: Bearer abc.def-ghi X-API-Key: k-987"
    out = smoke.redact_line(line)
    assert "fake-secret-123" not in out
    assert "abc.def-ghi" not in out
    assert "k-987" not in out
    assert "?token=<REDACTED>&x=1" in out
    assert "Bearer <REDACTED>" in out
    assert "X-API-Key: <REDACTED>" in out


def test_tail_redacts_even_uncollected_lines():
    lines = ["normal", "http://localhost/?token=leak-me&code=xyz"]
    out = smoke.tail(lines)
    assert "leak-me" not in out and "xyz" not in out
    assert "token=<REDACTED>" in out


def test_make_env_whitelists_and_isolates_home(tmp_path, monkeypatch):
    for k, v in {
        "SGME_ADMIN_KEY": "admin-secret",
        "SGME_DSH_AGENT_KEY": "agent-secret",
        "DEEPSEEK_API_KEY": "fake-api-key-value",
        "NPM_KEY": "npm-secret",
        "DSH_PROFILE": "desktop",
        "USERPROFILE": str(tmp_path / "real-home"),
        "HOME": str(tmp_path / "real-home"),
        "PATH": "/usr/bin",
        "HTTP_PROXY": "http://127.0.0.1:7897",
    }.items():
        monkeypatch.setenv(k, v)
    dsh_home = tmp_path / "dsh-home"
    home = tmp_path / "isolated-home"
    env = smoke.make_env(dsh_home, home)
    assert env["DSH_HOME"] == str(dsh_home)
    assert env["HOME"] == str(home)
    assert env["USERPROFILE"] == str(home)
    assert env["SGME_BASE_URL"] == "http://127.0.0.1:1"
    assert env["SGME_AGENT_KEY"] == "" and env["SGME_ADMIN_KEY"] == ""
    assert env["DSH_TELEMETRY_DISABLED"] == "1"
    assert env["PATH"] == "/usr/bin"
    assert env["HTTP_PROXY"] == "http://127.0.0.1:7897"
    assert env["SGME_DSH_AGENT_KEY"] == ""
    for secret_key in ("DEEPSEEK_API_KEY", "NPM_KEY", "DSH_PROFILE"):
        assert secret_key not in env
    assert "admin-secret" not in env.values() and "agent-secret" not in env.values()


def test_has_required_requires_all_fragments_on_same_marker_line():
    good = "[dsh-sgme][host-contract] state=ok ok=tools,commands,systemPrompt,context,session-sync degraded=none pending=none"
    assert smoke.has_required(["SGME bridge loaded: x", good]) is True
    assert smoke.has_required([good.replace("pending=none", "pending=systemPrompt")]) is False
    assert smoke.has_required([good.replace("state=ok", "state=degraded")]) is False
    assert smoke.has_required(["[dsh-sgme][host-contract] state=pending ok=tools"]) is False