"""tests/test_project_audit.py：项目审计三面一致性（D-100 / T-516 C4）。

覆盖审查 A1/A3/A5 的三条硬口径：
- **admin key**：请求头里的 X-API-Key 必须来自 `SGME_ADMIN_KEY`（agent key 对该端点恒 403）；
- **不可达不回退记忆检索**：只打印跳过，且不得调用 `/v1/search`（否则假绿复辟）；
- **空表退化态**：`project_meta` 为空才允许走记忆启发式，并且必须打印提示；
- **分页**：`limit=200` + `total` 比对，翻页仍取不齐要提示「审计可能不完整」。

全部 monkeypatch 掉 HTTP，不打真网。
"""

from __future__ import annotations

import json

import pytest

from scripts import project_audit as audit


class FakeHTTP:
    """记录调用并按 URL 派发；可用 `raise_on` 模拟连接失败。"""

    def __init__(self, routes: dict[str, tuple[int, object]], raise_on: str | None = None):
        self.routes = routes
        self.raise_on = raise_on
        self.calls: list[tuple[str, str, str]] = []  # (method, url, key)

    def __call__(self, method, url, key, body=None):
        self.calls.append((method, url, key))
        if self.raise_on and self.raise_on in url:
            raise audit.Unreachable("连接失败: [Errno 111] Connection refused")
        for pattern, result in self.routes.items():
            if pattern in url and (pattern != "/card" or url.endswith("/card")):
                return result
        return 404, None

    def urls(self) -> list[str]:
        return [u for _, u, _ in self.calls]


@pytest.fixture(autouse=True)
def _base(monkeypatch, tmp_path):
    monkeypatch.setenv("SGME_ADMIN_KEY", "admin-key-test")
    monkeypatch.setattr(audit, "sgme_http_base", lambda: "http://sgme.test:9910")
    return tmp_path


def _mk_projects(monkeypatch, fake: FakeHTTP):
    monkeypatch.setattr(audit, "_http_json", fake)


def _dirs(tmp_path, *names: str) -> None:
    for n in names:
        d = tmp_path / n
        (d / ".git").mkdir(parents=True)


def _run(monkeypatch, capsys, argv=None) -> tuple[int, str]:
    """（未使用，保留占位以免测试文件改动面过大）"""
    raise NotImplementedError


# ---------- 1 三面混合：有卡 / 无卡 / 未登记 ----------

def test_reports_no_card_and_unregistered_only(monkeypatch, capsys, tmp_path):
    _dirs(tmp_path, "ALPHA", "BETA", "GAMMA")
    fake = FakeHTTP({
        "/v1/admin/projects?": (200, {"items": [
            {"project_id": "ALPHA", "name": "项目甲"},
            {"project_id": "BETA", "name": "项目乙"},
        ], "total": 2}),
        "ALPHA/card": (200, {"exists": True}),
        "BETA/card": (200, {"exists": False}),
    })
    _mk_projects(monkeypatch, fake)

    code = audit.main(["--projects-root", str(tmp_path)])
    out = capsys.readouterr().out

    assert code == 0
    assert "BETA" in out and "未建卡" in out
    assert "GAMMA" in out and "目录未登记" in out
    assert "ALPHA" not in out                     # 有卡 + 已登记 → 不报
    assert all(k == "admin-key-test" for _, _, k in fake.calls)  # A1：必须用 admin key


# ---------- 2 不可达：只跳过，不回退记忆检索 ----------

def test_unreachable_skips_without_memory_fallback(monkeypatch, capsys, tmp_path):
    _dirs(tmp_path, "ALPHA")
    fake = FakeHTTP({}, raise_on="/v1/admin/projects")
    _mk_projects(monkeypatch, fake)

    code = audit.main(["--projects-root", str(tmp_path)])
    out = capsys.readouterr().out

    assert code == 0
    assert "审计跳过" in out and "不可达" in out
    assert not any("/v1/search" in u for u in fake.urls())   # A3：不得回退


def test_strict_makes_unreachable_nonzero(monkeypatch, capsys, tmp_path):
    _mk_projects(monkeypatch, FakeHTTP({}, raise_on="/v1/admin/projects"))
    code = audit.main(["--projects-root", str(tmp_path), "--strict"])
    assert code == 1


def test_missing_key_skips(monkeypatch, capsys, tmp_path):
    monkeypatch.delenv("SGME_ADMIN_KEY", raising=False)
    fake = FakeHTTP({})
    _mk_projects(monkeypatch, fake)
    code = audit.main(["--projects-root", str(tmp_path)])
    out = capsys.readouterr().out
    assert code == 0
    assert "未设置" in out
    assert fake.calls == []


# ---------- 3 全正常：静默 ----------

def test_all_good_is_silent(monkeypatch, capsys, tmp_path):
    _dirs(tmp_path, "ALPHA")
    fake = FakeHTTP({
        "/v1/admin/projects?": (200, {"items": [{"project_id": "ALPHA", "name": "项目甲"}], "total": 1}),
        "ALPHA/card": (200, {"exists": True}),
    })
    _mk_projects(monkeypatch, fake)

    code = audit.main(["--projects-root", str(tmp_path)])
    assert code == 0
    assert capsys.readouterr().out == ""


# ---------- 4 空表退化态：走记忆启发式并明说 ----------

def test_empty_project_meta_falls_back_to_memory_with_notice(monkeypatch, capsys, tmp_path):
    _dirs(tmp_path, "ALPHA", "BETA")
    fake = FakeHTTP({
        "/v1/admin/projects?": (200, {"items": [], "total": 0}),
        # ALPHA 在记忆里有立项记录，BETA 没有
        "/v1/search": (200, {"results": [{"content": "项目立项：ALPHA 已登记"}]}),
    })
    _mk_projects(monkeypatch, fake)

    code = audit.main(["--projects-root", str(tmp_path)])
    out = capsys.readouterr().out

    assert code == 0
    assert "project_meta 为空" in out            # A3：退化态必须明说
    assert "BETA" in out and "ALPHA" not in out.replace("project_meta", "")
    assert any("/v1/search" in u for u in fake.urls())


# ---------- 5 分页：取不齐要提示 ----------

def test_incomplete_pagination_warns(monkeypatch, capsys, tmp_path):
    # 两页都满 200 条但 total=500 → 取不齐
    page = [{"project_id": f"P{i}", "name": f"项目{i}"} for i in range(200)]
    fake = FakeHTTP({
        "/v1/admin/projects?limit=200&page=1": (200, {"items": page, "total": 500}),
        "/v1/admin/projects?limit=200&page=2": (200, {"items": page, "total": 500}),
        # 第三页空（真实服务端取尽时的形态）→ 循环结束但 400 < 500，判不完整
        "/v1/admin/projects?limit=200&page=3": (200, {"items": [], "total": 500}),
        "/card": (200, {"exists": True}),
    })
    _mk_projects(monkeypatch, fake)

    code = audit.main(["--projects-root", str(tmp_path)])
    out = capsys.readouterr().out

    assert code == 0
    assert "审计可能不完整" in out
    assert any("page=2" in u for u in fake.urls())   # 确实翻了页
