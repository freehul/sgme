"""tests/test_register_known_projects.py：补登记脚本的校验面（T-516 C1，2026-12-10）。

只测「不碰网络」的部分：输入校验、去重、dry-run 不写库。真实写入走 HTTP，由
`tests/test_admin_project_card.py` 覆盖端点本身。

数据卫生：清单里的项目名/路径全为假值。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import register_known_projects as reg  # noqa: E402


def _write(tmp_path: Path, payload) -> Path:
    path = tmp_path / "known_projects.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def test_plan_normalizes_and_keeps_optional_fields(tmp_path):
    path = _write(tmp_path, [
        {"project_id": " demoA ", "path": "/srv/demo-a", "name": "示例A", "milestone": "v0.1"},
        {"project_id": "DEMOB", "path": "/srv/demo-b", "git_repo": "ssh://git@example.com/x.git"},
    ])
    plan = reg._load_plan(path)

    assert [row["project_id"] for row in plan] == ["DEMOA", "DEMOB"]
    assert plan[0]["milestone"] == "v0.1"
    assert plan[1]["git_repo"] == "ssh://git@example.com/x.git"
    assert "name" not in plan[1]


def test_plan_rejects_bad_id_path_and_duplicates(tmp_path):
    path = _write(tmp_path, [
        {"project_id": "有中文", "path": "/srv/a"},
        {"project_id": "OK", "path": ""},
        {"project_id": "DUP", "path": "/srv/b"},
        {"project_id": "dup", "path": "/srv/c"},
    ])
    with pytest.raises(SystemExit) as exc_info:
        reg._load_plan(path)
    message = str(exc_info.value)
    assert "project_id 非法" in message
    assert "path 必填" in message
    assert "project_id 重复: DUP" in message


def test_dry_run_does_not_touch_network(tmp_path, monkeypatch, capsys):
    """默认 dry-run：即使 host 指向不可达地址也不发请求、退出码 0。"""
    path = _write(tmp_path, [{"project_id": "DEMOA", "path": "/srv/demo-a"}])

    def _boom(*_args, **_kwargs):  # pragma: no cover - 被调用即失败
        raise AssertionError("dry-run 不应发网络请求")

    monkeypatch.setattr(reg, "_post", _boom)
    code = reg.main(["--input", str(path), "--host", "http://127.0.0.1:1"])

    out = capsys.readouterr().out
    assert code == 0
    assert "DRY-RUN" in out
    assert "未写入任何数据" in out


def test_apply_without_key_refuses(tmp_path, monkeypatch, capsys):
    """--apply 但没有 admin key → 拒绝发送，退出码 2。"""
    path = _write(tmp_path, [{"project_id": "DEMOA", "path": "/srv/demo-a"}])
    monkeypatch.delenv("SGME_ADMIN_KEY", raising=False)
    monkeypatch.setattr(reg, "_post", lambda *a, **k: pytest.fail("无 key 不应发请求"))

    code = reg.main(["--input", str(path), "--apply"])

    err = capsys.readouterr().err
    assert code == 2
    assert "SGME_ADMIN_KEY" in err
