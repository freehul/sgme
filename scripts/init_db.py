# -*- coding: utf-8 -*-
"""scripts/init_db.py：SGME 三库 + skills 库全新建库脚本（2.1.0 基线）。

用途（AI-INSTALL O2 运维步骤的落地脚本）
----------------------------------------
在**显式指定的目标目录**创建全新数据库（复用 ``sgme/data/db.py::init_databases``，
不改 db.py），并默认把注册表种子（``sgme/resources/registry/*.yaml`` 的维度与别名）
导入 memory.db 的 dimension_registry / dimension_alias。

    python scripts/init_db.py <target_dir> [--no-seed] [--force]

参数
----
- ``<target_dir>``  目标目录（必填，显式传参——脚本绝不默认指向任何生产路径）。
- ``--no-seed``     跳过注册表种子导入（dimension_registry / dimension_alias 保持空表）。
- ``--force``       目标目录已存在 .db 时允许重建；旧库先 rename 成
                    ``<name>.db.bak-<YYYYMMDD-HHMMSS>``（**绝不直接删除**）。

护栏（四道，全部硬拒绝 / 退出码 2）
------------------------------------
1. 目标目录等于或位于生产路径之下（黑名单见 ``PROD_PATHS`` 常量：NAS 容器
   数据盘挂载约定路径与 ``$SGME_HOME`` 本身及其子目录）→ 拒绝。生产库只能由服务自身维护，
   运维脚本对副本目录操作，人工搬回。
2. 目标目录已存在任一 ``*.db`` 且未给 ``--force`` → 拒绝（防误覆盖）。
3. ``--force`` 覆盖前先把旧库逐个 rename 备份（时间戳后缀，不删任何文件）。
4. 目标目录不存在 → 自动 ``mkdir -p``（创建不算危险操作）。

环境隔离（防串台）
------------------
加载 ``sgme.config`` 前把环境变量 ``SGME_HOME`` 临时摘除——``sgme/config.py``
在 import 时刻读取该变量决定 USER_ROOT / 覆盖配置目录，残留值会让建库脚本
读到 $SGME_HOME/config 的覆盖配置（串台）。脚本结束时恢复原值。

自证（退出码 1 = 数据异常）
---------------------------
建库完成后对 ``memories``（memory.db）/ ``skills``（skills.db）/
``wiki_pages``（wiki.db）三表执行 ``SELECT COUNT(*)`` 并打印；
全新库任一行数非 0 → 异常退出（说明目标目录混入了非预期数据）。
同时打印导入维度数（``--no-seed`` 时为 0）。

退出码：0 = 成功；1 = 自证失败；2 = 用法 / 护栏拒绝。
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime
from pathlib import Path

# 允许直接 `python scripts/xxx.py` 时从仓库根导入 sgme
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# ---- SGME_HOME 隔离（必须在 import sgme.* 之前完成）----
# sgme/config.py 在 import 时刻读取 SGME_HOME 决定 USER_ROOT / config 覆盖目录；
# 建库脚本必须用包内默认配置 + 包内 registry/*.yaml，故先摘除、结束时恢复。
_SGME_HOME_SAVED: str | None = os.environ.pop("SGME_HOME", None)

from sgme.config import load_config  # noqa: E402  （SGME_HOME 已摘除后才 import）
from sgme.data import db as sgme_db  # noqa: E402
from sgme.data import memory_dao  # noqa: E402

#: 生产路径黑名单（NAS 容器数据盘挂载约定路径，属部署拓扑而非凭据；scan-allow）
PROD_PATHS: tuple[str, ...] = ("/data", "/vol1/1000/Docker/sgme/data")  # scan-allow

#: 自证清单：表名 → 所在库文件名（全新库全部应为 0 行）
SELF_CHECK_TABLES: tuple[tuple[str, str], ...] = (
    ("memories", "memory.db"),
    ("skills", "skills.db"),
    ("wiki_pages", "wiki.db"),
)

#: 库文件名清单（--force 备份与「已存在检测」共用）
_DB_NAMES: tuple[str, ...] = ("memory.db", "session.db", "wiki.db", "skills.db")


def _norm(path: Path) -> str:
    """路径归一化成 posix 字符串（Windows 反斜杠也转成 /，便于与黑名单比对）。"""
    return str(path.resolve()).replace("\\", "/")


def _norm_raw(path: Path) -> str:
    """不经 resolve 的原样归一（保留输入字面量）。

    Windows 上 ``Path('/data').resolve()`` 会展开成当前盘符（如 ``D:/data``），
    与黑名单字面量 ``/data`` 对不上——比对时两条口径都要查，防字面量绕过。
    """
    return str(path).replace("\\", "/")


def _is_prod_path(target: Path) -> str | None:
    """护栏①：目标目录命中生产路径黑名单 / SGME_HOME → 返回拒绝原因，否则 None。

    判定口径：目标目录**等于**黑名单路径或**位于其下**都算命中——
    在生产目录里建子目录塞库文件同样是污染生产。
    resolve 后与原样字面量两条口径都参与比对。
    """
    candidates = {_norm(target), _norm_raw(target)}
    for prod in PROD_PATHS:
        prefix = prod.rstrip("/") + "/"
        for norm in candidates:
            if norm == prod or norm.startswith(prefix):
                return f"目标目录命中生产路径黑名单（{prod}）: {norm}"
    # SGME_HOME 取运行时环境变量（monkeypatch 场景）+ import 时快照，二者任一命中即拒绝
    for home in (os.environ.get("SGME_HOME", ""), _SGME_HOME_SAVED or ""):
        if not home.strip():
            continue
        home_path = Path(home).expanduser()
        home_norms = {_norm(home_path), _norm_raw(home_path)}
        for norm in candidates:
            for home_norm in home_norms:
                if norm == home_norm or norm.startswith(home_norm + "/"):
                    return f"目标目录位于 $SGME_HOME 之内（生产用户根）: {norm}"
    return None


def _existing_dbs(target: Path) -> list[Path]:
    """目录里已存在的 .db 文件清单（护栏② / 备份③共用）。"""
    if not target.is_dir():
        return []
    return sorted(p for p in target.iterdir() if p.is_file() and p.suffix == ".db")


def _backup_existing(dbs: list[Path], ts: str) -> list[str]:
    """护栏③：--force 覆盖前把旧库 rename 成 <name>.db.bak-<ts>（绝不删除）。

    返回备份后的文件名清单（供打印自证）。
    """
    backed: list[str] = []
    for old in dbs:
        bak = old.with_name(old.name + f".bak-{ts}")
        old.rename(bak)
        backed.append(bak.name)
    return backed


def create_databases(target_dir: str | Path, *, seed: bool = True) -> dict:
    """在 target_dir 建库 + （可选）导入注册表种子；返回自证统计。

    复用 ``sgme.data.db.init_databases``（建 memory/session/wiki 三库，含 2.1 迁移）
    与 ``sgme.data.db.connect_skills``（skills 库）；种子导入复用
    ``sgme.data.memory_dao.import_registry``（幂等 upsert，单事务）。
    """
    target = Path(target_dir)
    # 护栏④：目录不存在 → mkdir（parents 允许，建库目录本来就该新建）
    target.mkdir(parents=True, exist_ok=True)

    cfg = load_config()  # SGME_HOME 已在模块 import 前摘除，读包内默认配置
    mem, session, wiki = sgme_db.init_databases(target)
    skills = sgme_db.connect_skills(target)
    dims_imported = 0
    try:
        if seed:
            # 种子来源：包内 resources/registry/dimensions.yaml + aliases.yaml
            dims_imported = memory_dao.import_registry(
                mem, cfg["dimensions"], cfg["aliases"]
            )
            mem.commit()
        else:
            print("[init_db] --no-seed：跳过注册表种子导入（dimension_registry 保持空表）")
    finally:
        for conn in (mem, session, wiki, skills):
            try:
                conn.commit()
            finally:
                conn.close()

    # 自证：全新库三表必须全 0 行
    counts: dict[str, int] = {}
    for table, db_name in SELF_CHECK_TABLES:
        conn = sgme_db._connect(target / db_name)
        try:
            counts[table] = int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        finally:
            conn.close()

    return {
        "target": _norm(target),
        "seeded": bool(seed),
        "dimensions_imported": dims_imported,
        "row_counts": counts,
    }


def main(argv: list[str] | None = None) -> int:
    """CLI 入口。退出码：0 成功 / 1 自证失败 / 2 用法或护栏拒绝。"""
    parser = argparse.ArgumentParser(
        description="SGME 全新建库脚本（目标目录必须显式传参；绝不默认指向生产路径）",
    )
    parser.add_argument("target_dir", help="目标目录（显式传参，脚本不会读写任何默认库路径）")
    parser.add_argument(
        "--no-seed", action="store_true", help="跳过 registry/*.yaml 维度与别名种子导入"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="目录已存在 .db 时允许重建（旧库先 rename 成 *.bak-<时间戳>，不删除）",
    )
    args = parser.parse_args(argv)

    target = Path(args.target_dir)

    # 护栏①：生产路径 / SGME_HOME
    prod_reason = _is_prod_path(target)
    if prod_reason:
        print(f"[init_db] 拒绝执行：{prod_reason}", file=sys.stderr)
        return 2

    # 护栏②③：已存在 .db 且无 --force → 拒绝；有 --force → 先备份
    existing = _existing_dbs(target)
    if existing and not args.force:
        names = ", ".join(p.name for p in existing)
        print(
            f"[init_db] 拒绝执行：目标目录已存在数据库文件（{names}）；"
            f"确认重建请加 --force（旧库会备份为 *.bak-<时间戳>）",
            file=sys.stderr,
        )
        return 2
    if existing and args.force:
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        backed = _backup_existing(existing, ts)
        print(f"[init_db] --force：旧库已备份（未删除）: {', '.join(backed)}")

    try:
        stats = create_databases(target, seed=not args.no_seed)
    finally:
        # SGME_HOME 还原：脚本进程内恢复原值（防串台的另一半）
        if _SGME_HOME_SAVED is not None:
            os.environ["SGME_HOME"] = _SGME_HOME_SAVED

    # 自证打印
    print(f"[init_db] 建库完成: {stats['target']}")
    for table, db_name in SELF_CHECK_TABLES:
        print(f"[init_db] 自证 {db_name}.{table}: COUNT = {stats['row_counts'][table]}")
    print(f"[init_db] 导入维度数: {stats['dimensions_imported']}")

    bad = {t: c for t, c in stats["row_counts"].items() if c != 0}
    if bad:
        print(
            f"[init_db] 自证失败：全新库不应有数据，非 0 行表: {bad}",
            file=sys.stderr,
        )
        return 1
    print("[init_db] 自证通过：三表行数均为 0")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
