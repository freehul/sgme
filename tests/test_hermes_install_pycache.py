"""tests/test_hermes_install_pycache.py：安装脚本必须清 __pycache__（T-516 收尾）。

背景（实测代价）：`install.py` 用 `shutil.copy2` 覆盖源码时会把真源的 mtime 带过来，
而 `plugins/sgme/__pycache__/` 里的 pyc 是装之前编译的——后端启动时复用 pyc，
**文件是新的、进程里还是旧代码**。表现为「重装 + 重启了，工具数一个没变」。

修法：`install()` 末尾删掉目标目录的 `__pycache__`。本测试锁这条行为。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_PY = REPO_ROOT / "adapters" / "hermes" / "install.py"


def _load_install_module():
    spec = importlib.util.spec_from_file_location("hermes_install_for_test", INSTALL_PY)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_install_clears_stale_pycache(tmp_path):
    mod = _load_install_module()
    home = tmp_path / "hermes_home"
    dest = home / "plugins" / "sgme"
    (dest / "__pycache__").mkdir(parents=True)
    stale = dest / "__pycache__" / "__init__.cpython-312.pyc"
    stale.write_bytes(b"stale-bytecode")

    out = mod.install(home)

    assert out == dest
    assert not (dest / "__pycache__").exists(), "安装后必须清掉陈旧字节码目录"
    # 白名单文件确实落地（不清 pycache 不等于不装文件）
    assert (dest / "__init__.py").is_file() or (dest / "plugin.yaml").is_file()


def test_install_is_idempotent_without_pycache(tmp_path):
    """没有 __pycache__ 时不得报错（幂等重装路径）。"""
    mod = _load_install_module()
    home = tmp_path / "hermes_home"
    dest = mod.install(home)
    dest2 = mod.install(home)
    assert dest == dest2
