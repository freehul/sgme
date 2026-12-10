"""scripts/register_known_projects.py：批量补登记项目到 project_meta（D-100 / T-516 C1）。

**为什么需要它**：2026-12-10 实测生产 `project_meta` 为**空表（0 行）**，而待办池里已有
68 条带 `project_id` 的条目（`project_id` 只是自由标记，不代表项目登记过）。项目卡要求
「项目先登记才能写卡」（`ProjectNotFoundError`），所以 C2 的自动写入上线前必须有项目行。

**纪律**（D-100 三池职责）：项目登记是「用户主动立项、agent 执行」——本脚本**默认只打印
计划（dry-run）**，只有显式 `--apply` 才真正写入，且写入前会把计划再打印一遍留痕。

⚠️ **发版后再跑一次**：项目卡（`project_cards`）由**服务端**在 `register_project` 里同批建
（T-516 C1）。若服务端还是 C1 之前的版本，本脚本只写 `project_meta`、**不会建卡**；C1 发版后
**再跑一次同一份清单**即可补建空卡（upsert 幂等，重复跑只更新不重复建）。C1 不自动回填历史
项目，这是设计口径（`docs/design/项目卡设计-v0.1.md` §11.5 J4）。

用法::

    # 1) 先看计划（默认 dry-run，不写任何数据）
    python scripts/register_known_projects.py --input tmp/known_projects.json

    # 2) 确认无误后真写
    python scripts/register_known_projects.py --input tmp/known_projects.json --apply

输入文件（**不进仓库**，放 tmp/ 或仓库外）：JSON 数组，每项至少 project_id 与 path::

    [
      {"project_id": "SGME", "name": "拾光记忆引擎", "path": "<项目绝对路径>",
       "git_repo": "<远端地址，可空>", "milestone": "<可选，会播种 stage>"}
    ]

字段口径：`path` 是**目标机器视角**的路径（脚本通过 HTTP 调服务端，服务端按自己的文件系统
理解它），跨机登记时不要写本机路径。`project_id` 一律大写（脚本会归一，非法规格直接拒收）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:  # 允许直接 `python scripts/xxx.py`（不过分依赖调用方 cwd）
    sys.path.insert(0, str(REPO_ROOT))

from sgme.operations.project import (  # noqa: E402
    PROJECT_ID_MAX_LEN,
    PROJECT_ID_RE,
)

DEFAULT_HOST = "http://127.0.0.1:9910"   # 回环缺省；跨机用 --host 指向服务端地址
DEFAULT_KEY_ENV = "SGME_ADMIN_KEY"
TIMEOUT_S = 15


def _normalize_project_id(raw: object) -> str:
    """与 operations 层同口径：去空白 + 大写 + 合法性校验（不一致即拒收）。"""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("project_id 必填（纯英文）")
    value = raw.strip().upper()
    if len(value) > PROJECT_ID_MAX_LEN:
        raise ValueError(f"project_id 过长（最长 {PROJECT_ID_MAX_LEN} 字符）: {value}")
    if not PROJECT_ID_RE.match(value):
        raise ValueError(f"project_id 非法: {value}（仅英文字母/数字/下划线/连字符）")
    return value


def _load_plan(path: Path) -> list[dict]:
    """读输入清单并做**写库前**的全部校验（dry-run 就能暴露所有错误）。"""
    if not path.is_file():
        raise SystemExit(f"[ERROR] 输入文件不存在: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"[ERROR] 输入文件不是合法 JSON: {exc}") from exc
    if not isinstance(raw, list) or not raw:
        raise SystemExit("[ERROR] 输入文件必须是非空 JSON 数组")

    plan: list[dict] = []
    seen: set[str] = set()
    errors: list[str] = []
    for i, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            errors.append(f"第 {i} 项不是对象")
            continue
        try:
            pid = _normalize_project_id(item.get("project_id"))
        except ValueError as exc:
            errors.append(f"第 {i} 项: {exc}")
            continue
        if pid in seen:
            errors.append(f"第 {i} 项: project_id 重复: {pid}")
            continue
        path_value = item.get("path")
        if not isinstance(path_value, str) or not path_value.strip():
            errors.append(f"第 {i} 项({pid}): path 必填（新建项目 NOT NULL 列）")
            continue
        seen.add(pid)
        row: dict[str, object] = {"project_id": pid, "path": path_value.strip()}
        for key in ("name", "git_repo", "milestone"):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                row[key] = value.strip()
            elif value is not None:
                errors.append(f"第 {i} 项({pid}): {key} 必须是字符串或省略")
        plan.append(row)

    if errors:
        raise SystemExit("[ERROR] 输入校验失败：\n  - " + "\n  - ".join(errors))
    return plan


def _post(host: str, api_key: str, row: dict) -> dict:
    """调 `POST /v1/admin/projects`（upsert 语义，二次登记=更新）。"""
    body = json.dumps(row, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url=host.rstrip("/") + "/v1/admin/projects",
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "X-API-Key": api_key},
    )
    # 显式空 ProxyHandler：与项目约定一致（httpx trust_env=False），防止环境代理劫持回环请求
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=TIMEOUT_S) as resp:  # noqa: S310——host 由调用方显式给出
        return json.loads(resp.read().decode("utf-8"))


def _print_plan(plan: list[dict], host: str, apply: bool) -> None:
    mode = "APPLY（真写）" if apply else "DRY-RUN（只打印，不写）"
    print(f"[{mode}] 目标 {host}；待登记 {len(plan)} 个项目：")
    for row in plan:
        extras = " ".join(f"{k}={row[k]}" for k in ("name", "git_repo", "milestone") if k in row)
        print(f"  - {row['project_id']:<12} path={row['path']}" + (f"  {extras}" if extras else ""))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="批量补登记项目到 project_meta（默认 dry-run）")
    parser.add_argument("--input", required=True, help="JSON 清单路径（不进仓库）")
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"服务端地址（默认 {DEFAULT_HOST}）")
    parser.add_argument("--api-key-env", default=DEFAULT_KEY_ENV,
                        help=f"存放 admin key 的环境变量名（默认 {DEFAULT_KEY_ENV}；值不打印不落盘）")
    parser.add_argument("--apply", action="store_true", help="真正写入（不加则只打印计划）")
    args = parser.parse_args(argv)

    plan = _load_plan(Path(args.input))
    _print_plan(plan, args.host, args.apply)
    if not args.apply:
        print("\n未写入任何数据。确认无误后加 --apply 执行。")
        return 0

    api_key = os.environ.get(args.api_key_env, "").strip()
    if not api_key:
        print(f"[ERROR] 环境变量 {args.api_key_env} 为空——拒绝发送无鉴权请求。", file=sys.stderr)
        return 2

    failed = 0
    for row in plan:
        try:
            data = _post(args.host, api_key, row)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:200]
            print(f"  ✗ {row['project_id']}: HTTP {exc.code} {detail}", file=sys.stderr)
            failed += 1
            continue
        except (urllib.error.URLError, TimeoutError) as exc:
            print(f"  ✗ {row['project_id']}: 连接失败 {exc}", file=sys.stderr)
            failed += 1
            continue
        action = "新建" if data.get("created") else "更新"
        print(f"  ✓ {row['project_id']}: {action}")

    print(f"\n完成：成功 {len(plan) - failed} / 失败 {failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
