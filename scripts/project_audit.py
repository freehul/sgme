#!/usr/bin/env python3
"""project_audit.py — 项目目录 / 项目池 / 项目卡 三方一致性审计（D-100 / T-516 C4）。

三层防遗忘保险，回答两个问题：

1. **有项目目录、没登记**：`<projects-root>` 下带 `.git` 或 `docs/` 的目录，是否在
   `project_meta`（`GET /v1/admin/projects`）里有对应项目？
2. **登记了、没卡**：`project_meta` 的每个项目是否已有项目卡？C1 起「注册即建卡」
   是不变量，出现无卡即注册链路没走 `_seed_card`。

**登记真源是 `project_meta`，不是记忆正文**。旧实现靠 `/v1/search` 找「项目立项：<name>」
字样，而 `POST /v1/admin/projects` 登记的目录在记忆里根本没有那句话 → 恒误报未登记；
服务一挂又 fail-open 静默通过 → 审计永远绿。本版按 C4 审查 A1/A2/A3/A5 改：

- **鉴权用 admin key**（`/v1/admin/projects*` 全是 `require_admin_key`，agent key 恒 403）；
- **删除「卡无项目行」**（读侧没有枚举 `project_cards` 的端点，只调 HTTP 做不到）；
- **接口不可达只打印跳过，不回退记忆检索**（回退＝假绿复辟）；记忆检索仅用于
  「接口正常但 `project_meta` 为空」这一种退化态，且每次都明说；
- **分页取齐**：`limit=200`，`total` 更大时翻页；仍取不齐就打印「审计可能不完整」。

输出约定：**有异常才打印，全部正常静默**。退出码默认恒 0（cron 友好）；`--strict`
时「不可达 / 缺 key」返回 1，供人工巡检或 CI 用。

用法::

    python scripts/project_audit.py                     # 只读审计，静默＝正常
    python scripts/project_audit.py --strict            # 不可达即非零
    python scripts/project_audit.py --projects-root <projects-root>
    python scripts/project_audit.py --api-key-env SGME_ADMIN_KEY
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))  # 确保同目录 _sgme_net 可导入
from _sgme_net import sgme_http_base  # noqa: E402

PAGE_LIMIT = 200                 # 服务端上限（operations/project.py LIST_MAX_LIMIT）
DEFAULT_KEY_ENV = "SGME_ADMIN_KEY"
TIMEOUT_S = 8

# 非项目目录（排除）：只影响「目录扫描」这一路，不影响「已登记项目查卡」
EXCLUDE = {
    "SGME", "aixm",  # SGME 自身 + AIXM（旧 Python hook 项目）
    "memory-system-research", "tackmark", "hermes",  # 研究/工具目录
}

# 显式空代理：防 Clash/系统代理劫持局域网请求（与 register_known_projects.py 同款）
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class Unreachable(Exception):
    """服务不可达或鉴权被拒。``auth`` 为真表示 401/403（key 档位/缺失问题）。"""

    def __init__(self, reason: str, status: int | None = None, auth: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status
        self.auth = auth


# ---------- 网络 ----------

def _http_json(
    method: str,
    url: str,
    key: str,
    body: dict[str, Any] | None = None,
) -> tuple[int, Any]:
    """发一次请求，返回 ``(status, payload)``；连接层失败抛 ``Unreachable``。"""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json", "X-API-Key": key},
    )
    try:
        with _OPENER.open(req, timeout=TIMEOUT_S) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:  # 403/404 等：HTTP 层可达
        return e.code, None
    except urllib.error.URLError as e:
        raise Unreachable(f"连接失败: {e.reason}") from None
    except (TimeoutError, OSError) as e:
        raise Unreachable(f"连接失败: {e}") from None


def _list_projects(base: str, key: str) -> tuple[list[dict[str, Any]], bool]:
    """取全部已登记项目。返回 ``(items, complete)``；``complete=False`` 表示翻页仍取不齐。"""
    items: list[dict[str, Any]] = []
    page = 1
    total = 0
    while True:
        status, payload = _http_json(
            "GET", f"{base}/v1/admin/projects?limit={PAGE_LIMIT}&page={page}", key
        )
        if status in (401, 403):
            raise Unreachable(
                f"HTTP {status} 鉴权拒绝：/v1/admin/projects 需管理员 Key", status=status, auth=True
            )
        if status != 200 or not isinstance(payload, dict):
            raise Unreachable(f"HTTP {status} 响应异常", status=status)
        chunk = payload.get("items") or []
        total = int(payload.get("total") or len(chunk))
        items.extend(chunk)
        if len(chunk) < PAGE_LIMIT or len(items) >= total:
            break
        page += 1
    return items, len(items) >= total


def _card_exists(base: str, key: str, project_id: str) -> bool | None:
    """项目卡是否存在。``False``=已登记未建卡；``None``=端点 404（登记行不一致）。"""
    status, payload = _http_json("GET", f"{base}/v1/admin/projects/{project_id}/card", key)
    if status == 200 and isinstance(payload, dict):
        return bool(payload.get("exists"))
    if status == 404:
        return None
    raise Unreachable(f"HTTP {status} 读卡失败（{project_id}）", status=status)


# ---------- 记忆兜底（仅 project_meta 为空时用） ----------

def _check_registered_via_memory(name: str, base: str, key: str) -> bool:
    """旧口径的启发式判定：记忆里出现「项目立项：<name>」。只在退化态兜底。"""
    try:
        status, data = _http_json(
            "POST",
            f"{base}/v1/search",
            key,
            {"query": f"项目立项 {name} 项目注册", "scopes": ["memory"], "limit": 5},
        )
    except Unreachable:
        return True
    if status != 200 or not isinstance(data, dict):
        return True
    for r in data.get("results") or []:
        content = str(r.get("content") or "")
        if f"项目立项：{name}" in content:
            return True
        if name in content and ("项目注册" in content or "项目立项" in content):
            return True
    return False


# ---------- 目录扫描 ----------

def _project_dirs(root: Path) -> list[Path]:
    if not root.exists():
        return []
    out = []
    for d in sorted(root.iterdir()):
        if not d.is_dir() or d.name.startswith(".") or d.name in EXCLUDE:
            continue
        if (d / ".git").exists() or (d / "docs").exists():
            out.append(d)
    return out


# ---------- 主流程 ----------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="项目目录 / 项目池 / 项目卡 一致性审计")
    ap.add_argument("--projects-root", default=os.environ.get("SGME_PROJECTS_ROOT") or os.getcwd())
    ap.add_argument("--api-key-env", default=DEFAULT_KEY_ENV, help="管理员 Key 的环境变量名")
    ap.add_argument("--strict", action="store_true", help="不可达 / 缺 key 时返回 1（默认 0）")
    args = ap.parse_args(argv)

    key = os.environ.get(args.api_key_env, "")
    base = sgme_http_base()
    if not key:
        print(f"⚠️ 审计跳过：环境变量 {args.api_key_env} 未设置（项目审计需管理员 Key）")
        return 1 if args.strict else 0

    try:
        projects, complete = _list_projects(base, key)
    except Unreachable as e:
        kind = "鉴权拒绝" if e.auth else "不可达"
        print(f"⚠️ 审计跳过：SGME {kind}（{e.reason}）——未做任何登记判定")
        return 1 if args.strict else 0

    if not complete:
        print(f"⚠️ 项目数超过分页上限，已取 {len(projects)} 条，审计可能不完整")

    issues: list[str] = []
    root = Path(args.projects_root).expanduser().resolve()
    dirs = _project_dirs(root)

    if projects:
        known = set()
        for p in projects:
            pid = str(p.get("project_id") or "").strip().upper()
            name = str(p.get("name") or "").strip()
            if pid:
                known.add(pid)
            if name:
                known.add(name.upper())
        for d in dirs:
            if d.name.upper() not in known:
                issues.append(f"  - {d.name}（目录未登记）")

        try:
            no_card: list[str] = []
            inconsistent: list[str] = []
            for p in projects:
                pid = str(p.get("project_id") or "").strip().upper()
                if not pid:
                    continue
                exists = _card_exists(base, key, pid)
                if exists is False:
                    no_card.append(pid)
                elif exists is None:
                    inconsistent.append(pid)
        except Unreachable as e:
            print(f"⚠️ 审计中断：读卡阶段失败（{e.reason}）——卡状态未判定")
            return 1 if args.strict else 0
        if no_card:
            issues.append("  - " + "、".join(no_card) + "（已登记但未建卡）")
        if inconsistent:
            issues.append("  - " + "、".join(inconsistent) + "（登记行存在但卡端点 404）")
    else:
        print("⚠️ project_meta 为空：改用记忆启发式判定（过渡态，建议先补登记项目）")
        for d in dirs:
            if not _check_registered_via_memory(d.name, base, key):
                issues.append(f"  - {d.name}（目录未登记）")

    if issues:
        print("⚠️ 项目审计发现异常：")
        for line in issues:
            print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
