"""backup/manager.py：备份恢复管理器（§17）。

职责：
- create_snapshot：SQLite backup API 一致快照（免停机）+ 原始层复制
- rotate_snapshots：按 level 分类的轮转清理
- push_remote：异地副本推送（失败不阻塞本地备份）
- archive_raw_cold：>N 天原始文件冷归档（zstd 优先，降级 gzip）
- restore：恢复前自动再备份 + 覆盖恢复
- verify_integrity：溯源链完整性校验（memories → sources → raw_files）

快照目录结构：dest_dir/{snapshot_id}/{memory.db, session.db, wiki.db, credentials.db(可选), raw/}
snapshot_id 格式：{level}_{YYYYMMDD_HHMMSS}_{uuid8}

v0.7 三库拆分：raw_files 迁入 session.db，scenes 系列迁入 memory.db，
故快照/恢复/完整性校验均按三库口径（memory.db + session.db + wiki.db）。

v0.8 凭据模块（T-273）：独立库 credentials.db 纳入备份链（四库口径）。
含/不含的**单一实现源** = 数据目录文件存在性——文件在 → 含；不在 → 跳过
（绝不用 sqlite3.connect 建空库，快照内不出现空 credentials.db）；
手动备份与每日调度同口径。主密钥（SGME_CRED_KEY）不随快照携带。
"""
from __future__ import annotations

import gzip
import logging
import re
import shutil
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sgme import config as sgme_config
from sgme.data import db as db_mod

logger = logging.getLogger("sgme.backup")

# 五库文件名（快照/恢复统一口径，顺序 = (memory, session, wiki, credentials, skills)）
DB_FILENAMES: tuple[str, str, str, str, str] = (
    "memory.db", "session.db", "wiki.db", "credentials.db", "skills.db",
)


# ---------- 内部工具 ----------


def _resolve_snapshot_sources(
    conn_pair: tuple[sqlite3.Connection | None, ...] | None,
) -> tuple[
    sqlite3.Connection | None,
    sqlite3.Connection | None,
    sqlite3.Connection | None,
    sqlite3.Connection | None,
]:
    """把调用方传入的连接元组归一为 `(mem, session, wiki, creds)`，缺位返回 None。

    - 四元组 `(mem, session, wiki, creds)`：v0.8 四库口径（T-273），原样返回
    - 三元组 `(mem, session, wiki)`：v0.7 三库口径，creds 位留空由调用方兜底
      （空位 = 无 live 连接，凭据库含/不含交由文件存在性回退决定）
    - 二元组 `(mem, wiki)`：v0.7 前旧口径，session / creds 位留空由调用方兜底
    - None / 空元组：四位全空
    - 其余长度视为非法，抛 ValueError（早失败优于静默备错库）
    """
    if not conn_pair:
        return None, None, None, None
    conns = tuple(conn_pair)
    if len(conns) == 4:
        return conns[0], conns[1], conns[2], conns[3]
    if len(conns) == 3:
        return conns[0], conns[1], conns[2], None
    if len(conns) == 2:
        # 兼容旧二元组 (mem_conn, wiki_conn)
        return conns[0], None, conns[1], None
    raise ValueError(f"conn_pair 长度必须为 2/3/4，得到 {len(conns)}")


def _connect_credentials_conn(data_dir: str | Path) -> sqlite3.Connection:
    """打开凭据库 credentials.db 连接（懒导入 credentials_dao 单一实现源，T-273）。

    凭据模块以 ``sgme.data.credentials_dao.connect_credentials`` 为连接唯一出口
    （跑结构就绪逻辑，与 db_mod.connect_* 同款「连接归 data 层」纪律）；本模块
    只转发、不内联建库建表。函数内懒导入：凭据模块未合入/未启用时，备份链
    其余功能零影响（本函数只被 restore 的凭据重开路径调用）。
    """
    from sgme.data import credentials_dao

    return credentials_dao.connect_credentials(data_dir)

def _now_iso() -> str:
    """UTC ISO 8601 时间戳。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _backup_db(src_conn: sqlite3.Connection, dst_path: Path) -> None:
    """用 SQLite backup API 做一致快照（WAL 模式下安全）。

    dst_path 的父目录必须已存在。

    为什么这里直连 sqlite3 而非走 storage.db.connect_*（B30 边界说明）：
    SQLite backup API 需要原生 Connection 对象；connect_* 会跑迁移链
    （_ensure_schema/_migrate_*），备份场景打开源库绝不能触发迁移副作用。
    故保持裸连接（只读打开，不迁移），这是唯一允许绕过 data 层的场景。
    """
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    dst_conn = sqlite3.connect(str(dst_path))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()


def _restore_db_file(src_db: Path, dst_db: Path) -> None:
    """用 SQLite backup API 把快照库写回目标库（B171）。

    为什么不用「删 -wal/-shm + copy2 覆盖主库」（旧实现，已废止）：
    - Windows 下只要进程内还有任一连接持有目标库（服务进程必然有：MCP/引擎/
      调度器/逐请求 DAO），`unlink(-wal)` 就抛 PermissionError [WinError 32]；
    - 若删失败仍继续覆盖主库，**残留的旧 -wal 会在下次打开时被回放** →
      静默污染恢复结果（比报错更危险）。
    改用 backup API 反向写入：页级复制由 SQLite 完成，全程零文件级删除；
    旧 WAL 的历史帧会被新写入的帧正常取代，一致性由 SQLite 负责。
    """
    src_conn = sqlite3.connect(f"file:{src_db.as_posix()}?mode=ro", uri=True)
    try:
        dst_conn = sqlite3.connect(str(dst_db))
        try:
            src_conn.backup(dst_conn)
            dst_conn.commit()
            # 顺带把 WAL 落盘（快照库自包含，便于外部直接拷走该文件）；
            # 有其它连接持有 WAL 时 TRUNCATE 会 busy，属正常，不影响正确性
            try:
                dst_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.OperationalError:
                pass
        finally:
            dst_conn.close()
    finally:
        src_conn.close()


def _copy_raw_full(src_raw: Path, dst_raw: Path) -> list[str]:
    """全量复制 raw/ 目录，返回复制的相对路径列表。"""
    if not src_raw.exists():
        return []
    dst_raw.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    for f in src_raw.rglob("*"):
        if f.is_file():
            rel = f.relative_to(src_raw)
            dst_f = dst_raw / rel
            dst_f.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, dst_f)
            copied.append(str(rel))
    return copied


def _copy_raw_incremental(src_raw: Path, dst_raw: Path) -> list[str]:
    """增量复制：仅当日（本地时区）新增/变更文件（mtime > 今日 00:00）。"""
    if not src_raw.exists():
        return []
    dst_raw.mkdir(parents=True, exist_ok=True)
    # 今日 00:00 的 epoch 时间戳
    today_midnight = datetime.combine(
        datetime.now().date(), datetime.min.time()
    ).timestamp()
    copied: list[str] = []
    for f in src_raw.rglob("*"):
        if f.is_file() and f.stat().st_mtime > today_midnight:
            rel = f.relative_to(src_raw)
            dst_f = dst_raw / rel
            dst_f.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, dst_f)
            copied.append(str(rel))
    return copied


def _compress_file(src: Path, dst: Path) -> Path:
    """压缩单个文件，优先 zstd，降级 gzip。"""
    try:
        import zstandard
        cctx = zstandard.ZstdCompressor()
        data = src.read_bytes()
        dst.write_bytes(cctx.compress(data))
    except ImportError:
        # zstd 不可用，降级 gzip
        data = src.read_bytes()
        with gzip.open(str(dst), "wb") as f:
            f.write(data)
    return dst


# ---------- 公开 API ----------

def create_snapshot(
    data_dir: str | Path,
    dest_dir: str | Path,
    level: str = "incremental",
    conn_pair: tuple[sqlite3.Connection | None, ...] | None = None,
    id_prefix: str | None = None,
) -> dict:
    """创建一致快照。

    - 使用 SQLite backup API（conn.backup(dst)）做免停机一致快照
    - level='incremental'：四库全量快照 + 原始层仅复制当日新增/变更文件
    - level='full'/'monthly'：四库全量 + 原始层全量复制
    - 返回 {snapshot_id, level, path, created_at, files}
    - snapshot_id 格式：{id_prefix}{level}_{YYYYMMDD_HHMMSS}_{uuid8}

    conn_pair（v0.8 起四库口径，保留旧参数名以兼容既有调用方）：
    - 四元组 `(mem_conn, session_conn, wiki_conn, creds_conn)`：推荐口径
    - 三元组 `(mem_conn, session_conn, wiki_conn)`：v0.7 口径，creds 位空走文件存在性回退
    - 二元组 `(mem_conn, wiki_conn)`：v0.7 前旧口径，session.db 走临时裸连接兜底
    - None：核心三库走临时裸连接，credentials.db 按文件存在性回退

    credentials.db（T-273）：creds 连接为 None 且数据目录无该文件时**跳过**——
    绝不用 sqlite3.connect 建空库，快照内不出现空 credentials.db；文件在则走
    临时裸连接纳入（与每日调度同口径，含/不含语义单一实现源）。
    """
    data_dir = Path(data_dir)
    dest_dir = Path(dest_dir)

    # 生成 snapshot_id
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    uid = uuid.uuid4().hex[:8]
    prefix = id_prefix or ""
    snapshot_id = f"{prefix}{level}_{ts}_{uid}"
    snap_dir = dest_dir / snapshot_id
    snap_dir.mkdir(parents=True, exist_ok=True)

    # 四库一致快照（SQLite backup API）
    mem_src, session_src, wiki_src, creds_src = _resolve_snapshot_sources(conn_pair)

    # 未提供的连接走临时裸连接兜底
    # 源库直连（非 storage.connect_*）：backup API 需要原生 Connection，
    # 且绝不能触发 connect_* 的迁移链（备份期间改库结构 = 灾难）。
    # 唯一允许绕过 data 层的场景，见 _backup_db 注释（B30）。
    own_conns: list[sqlite3.Connection] = []
    if mem_src is None:
        mem_src = sqlite3.connect(str(data_dir / "memory.db"))
        own_conns.append(mem_src)
    if session_src is None:
        session_src = sqlite3.connect(str(data_dir / "session.db"))
        own_conns.append(session_src)
    if wiki_src is None:
        wiki_src = sqlite3.connect(str(data_dir / "wiki.db"))
        own_conns.append(wiki_src)

    # credentials.db（T-273）：无 live 连接时按文件存在性回退——
    # 文件在 → 临时裸连接纳入；不在 → 跳过。绝不 sqlite3.connect 建空库
    # （0 表空库会进快照并污染数据目录；含/不含语义与调度器同源）。
    if creds_src is None:
        creds_path = data_dir / "credentials.db"
        if creds_path.exists():
            creds_src = sqlite3.connect(str(creds_path))
            own_conns.append(creds_src)

    # skills.db（2026-12-02 真源切库）：技能唯一真源 → 快照必须覆盖；
    # 文件存在性回退与 credentials 同口径（不在 → 跳过，不建空库）。
    skills_path = data_dir / "skills.db"
    skills_src: sqlite3.Connection | None = None
    if skills_path.exists():
        skills_src = sqlite3.connect(str(skills_path))
        own_conns.append(skills_src)

    try:
        _backup_db(mem_src, snap_dir / "memory.db")
        _backup_db(session_src, snap_dir / "session.db")
        _backup_db(wiki_src, snap_dir / "wiki.db")
        if creds_src is not None:
            _backup_db(creds_src, snap_dir / "credentials.db")
        if skills_src is not None:
            _backup_db(skills_src, snap_dir / "skills.db")
    finally:
        for c in own_conns:
            try:
                c.close()
            except Exception:
                pass

    # 原始层复制（原始层位于项目根 raw/，通过 sgme_config.RAW_DIR 引用）
    raw_src = Path(sgme_config.RAW_DIR)
    snap_raw = snap_dir / "raw"
    if level == "incremental":
        _copy_raw_incremental(raw_src, snap_raw)
    else:
        # full / monthly：全量复制
        _copy_raw_full(raw_src, snap_raw)

    # 收集快照内文件列表（相对路径）
    files = sorted(
        str(f.relative_to(snap_dir))
        for f in snap_dir.rglob("*")
        if f.is_file()
    )

    return {
        "snapshot_id": snapshot_id,
        "level": level,
        "path": str(snap_dir),
        "created_at": _now_iso(),
        "files": files,
    }


_SNAP_TS_RE = re.compile(r"(\d{8})_(\d{6})")
_SNAP_KIND_RE = re.compile(r"(?:^|_)(incremental|full|monthly)_\d{8}_\d{6}_")


def _snapshot_kind(name: str) -> str | None:
    """从目录名识别快照类型（兼容 daily_ 等前缀；pre_restore_ 永不轮转）。"""
    if name.startswith("pre_restore_"):
        return None
    m = _SNAP_KIND_RE.search(name)
    return m.group(1) if m else None


def _snapshot_dt(name: str) -> datetime | None:
    """从目录名解析快照时间（无时间戳/非法 → None，视为不可判定）。"""
    m = _SNAP_TS_RE.search(name)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
    except ValueError:
        return None


def rotate_snapshots(
    backup_dir: str | Path,
    keep_full: int = 7,
    keep_monthly: int | None = None,
    keep_incremental_days: int | None = 30,
) -> dict:
    """按 level 分类轮转快照。

    - full：保留最近 keep_full 份
    - monthly：keep_monthly=None 表示不轮转（∞）
    - incremental：**D-44 ③（2026-11-04）——按天保留 keep_incremental_days 天
      （默认 30），过期删除；None = 不轮转（旧行为）。此前 1.x 只轮转 full，
      增量快照永久保留，「本机备份最长 30 天」不成立。**
    - pre_restore_*：永不轮转（恢复前自动备份需保留）
    - 返回 {removed: [...], kept: [...]}
    """
    backup_dir = Path(backup_dir)
    if not backup_dir.exists():
        return {"removed": [], "kept": []}

    # 按 level 分类收集快照目录
    # snapshot_id 格式：{prefix}{level}_{YYYYMMDD_HHMMSS}_{uuid8}
    # prefix 可为 "pre_restore_"
    categories: dict[str, list[Path]] = {}
    for d in backup_dir.iterdir():
        if not d.is_dir():
            continue
        name = d.name
        # pre_restore_ 前缀的快照不轮转
        if name.startswith("pre_restore_"):
            continue
        cat = _snapshot_kind(name)
        if cat is None:
            continue
        categories.setdefault(cat, []).append(d)

    removed: list[str] = []
    kept: list[str] = []

    for cat, dirs in categories.items():
        # 按名称降序排序（名称含时间戳，字典序 = 时间序）
        dirs.sort(key=lambda p: p.name, reverse=True)

        if cat == "full":
            limit = keep_full
        elif cat == "monthly":
            limit = keep_monthly  # None = 全部保留
        else:
            # incremental：D-44 ③ 按天保留（默认 30 天）
            if not keep_incremental_days:
                limit = None
            else:
                cutoff = datetime.now() - timedelta(days=int(keep_incremental_days))
                for d in dirs:
                    ts = _snapshot_dt(d.name)
                    if ts is not None and ts < cutoff:
                        shutil.rmtree(d, ignore_errors=True)
                        removed.append(d.name)
                    else:
                        kept.append(d.name)
                continue

        if limit is None:
            # 不轮转，全部保留
            kept.extend(d.name for d in dirs)
            continue

        # 保留最近 limit 份，删除其余
        for i, d in enumerate(dirs):
            if i < limit:
                kept.append(d.name)
            else:
                shutil.rmtree(d, ignore_errors=True)
                removed.append(d.name)

    return {"removed": removed, "kept": kept}


def push_remote(snapshot_path: str | Path, remote_dir: str | Path | None) -> dict:
    """推送快照到远程目录（NAS 挂载/异机目录）。

    - 失败仅返回 {ok: False, error: ...}，不抛异常（不阻塞本地备份）
    - remote_dir 为 None 时跳过返回 {ok: True, skipped: True}
    - 成功返回 {ok: True, remote_path: ...}
    """
    if remote_dir is None:
        return {"ok": True, "skipped": True}

    try:
        snapshot_path = Path(snapshot_path)
        remote_dir = Path(remote_dir)
        remote_dir.mkdir(parents=True, exist_ok=True)
        dst = remote_dir / snapshot_path.name
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(snapshot_path, dst)
        return {"ok": True, "remote_path": str(dst)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def archive_raw_cold(
    raw_dir: str | Path,
    archive_dir: str | Path,
    days: int = 90,
    require_refined: bool = True,
    session_conn: "sqlite3.Connection | None" = None,
) -> dict:
    """>days 天未修改的 .md 文件压缩为冷归档。

    - D-17 前置门控（T-422，2026-11-18）：require_refined=True（默认）时只归档
      raw_files.status='refined' 的会话——归档前置条件 = 已完成 L2 提炼，
      未提炼（new/error/archived）与状态查不到（无行）一律保守跳过（宁可不归档）；
      session_conn 为 None 且开门控时同样全部跳过（无状态可查 = 不归档）。
    - require_refined=False 显式豁免走旧行为（只按 mtime），供手工兜底场景。
    - zstd 不可用时降级 gzip
    - 归档后原文件保留（仍参与溯源）
    - 返回 {archived_count, files, skipped_unrefined, skipped_no_status}
    """
    raw_dir = Path(raw_dir)
    archive_dir = Path(archive_dir)
    archive_dir.mkdir(parents=True, exist_ok=True)

    if not raw_dir.exists():
        return {"archived_count": 0, "files": [], "skipped_unrefined": 0, "skipped_no_status": 0}

    cutoff = time.time() - days * 86400
    archived: list[str] = []
    skipped_unrefined = 0
    skipped_no_status = 0

    # D-17 门控：预载全量 status 映射（file_id → status；会话量级一次查询足够）
    status_map: dict[str, str | None] = {}
    if require_refined:
        if session_conn is None:
            logger.warning("archive_raw_cold: require_refined=True 但未提供 session_conn，全部保守跳过")
        else:
            cur = session_conn.execute("SELECT file_id, status FROM raw_files")
            status_map = {row[0]: row[1] for row in cur.fetchall()}

    # 判断 zstd 是否可用
    use_zstd = False
    try:
        import zstandard  # noqa: F401
        use_zstd = True
    except ImportError:
        pass

    for md_file in raw_dir.rglob("*.md"):
        if not md_file.is_file():
            continue
        if md_file.stat().st_mtime >= cutoff:
            continue
        if require_refined:
            status = status_map.get(md_file.stem)
            if status is None:
                # 状态查不到（无行 / 无连接）→ 保守跳过，宁可不归档
                skipped_no_status += 1
                continue
            if status != "refined":
                skipped_unrefined += 1
                continue
        # 压缩为冷归档
        ext = ".zst" if use_zstd else ".gz"
        dst = archive_dir / (md_file.name + ext)
        _compress_file(md_file, dst)
        archived.append(str(dst))

    return {
        "archived_count": len(archived),
        "files": archived,
        "skipped_unrefined": skipped_unrefined,
        "skipped_no_status": skipped_no_status,
    }


def parse_snapshot_level(name: str) -> str:
    """从快照目录名解析 level（F-7，2026-09-24：恢复语义按级别区分）。

    唯一实现——operations/backup._parse_level 委托到这里
    （依赖方向：operations → backup.manager，反向禁止）。
    """
    if name.startswith("pre_restore_"):
        return "pre_restore"
    if name.startswith("incremental_"):
        return "incremental"
    if name.startswith("full_"):
        return "full"
    if name.startswith("monthly_"):
        return "monthly"
    return "unknown"


def restore(
    snapshot_path: str | Path,
    data_dir: str | Path,
    raw_dir: str | Path,
    conn_pair: tuple[sqlite3.Connection | None, ...] | None = None,
) -> dict:
    """从快照恢复。

    - 恢复前自动再备份当前状态（snapshot_id 前缀 pre_restore_）
    - 关闭当前 conn（若提供）→ 覆盖 data_dir 下 db 文件 → 恢复 raw/ → 重开 conn
    - raw/ 恢复模式（F-7，2026-09-24）：增量快照 → merge（合并复制，不删快照外
      文件）；full/monthly → overwrite（覆盖，可精确回滚）；快照无 raw/ → skipped
    - 恢复后自动做溯源链校验（F-8，2026-09-24）：integrity = {ok, broken_count,
      broken_samples}；校验异常不影响恢复（integrity=None）
    - 返回 {restored: {...}, raw_restore: {mode}, integrity, pre_restore_snapshot}
    - 结果中 _new_conns 字段包含重开后的四元组
      `(mem_conn, session_conn, wiki_conn, creds_conn)`，供调用方更新引用；
      creds 位在「快照不含 credentials.db 且调用方未持有其连接」时为 None
    - conn_pair 语义同 `create_snapshot`（四元组优先，兼容旧三/二元组）
    """
    snapshot_path = Path(snapshot_path)
    data_dir = Path(data_dir)
    raw_dir = Path(raw_dir)

    # 1. 恢复前自动备份当前状态（pre_restore_ 前缀）
    pre_backup_dir = snapshot_path.parent
    pre_snap = create_snapshot(
        data_dir=data_dir,
        dest_dir=pre_backup_dir,
        level="full",
        conn_pair=conn_pair,
        id_prefix="pre_restore_",
    )

    # 2. 关闭当前 conn
    if conn_pair:
        for c in conn_pair:
            if c is None:  # 旧口径/未接线留空位（T-273：creds 位可为 None）
                continue
            try:
                c.close()
            except Exception:
                pass

    # 3. 用 backup API 把快照写回各库（B171：不再删 WAL、不再文件级覆盖）
    #    DB_FILENAMES 四库循环；快照内没有的库（如空库被跳过的 credentials.db）
    #    由 src_db.exists() 守卫自然跳过
    restored_files: list[str] = []
    data_dir.mkdir(parents=True, exist_ok=True)
    for db_name in DB_FILENAMES:
        src_db = snapshot_path / db_name
        if src_db.exists():
            _restore_db_file(src_db, data_dir / db_name)
            restored_files.append(db_name)

    # 4. 恢复 raw/（F-7 修复，2026-09-24 深度审查）
    # 增量快照的 raw/ 只含「当日」子集：覆盖式恢复会删除快照外的全部原始文件
    # （真实数据风险）→ 增量改为合并复制（不删任何文件）；full/monthly 保持
    # 覆盖语义（完整副本，可精确回滚）。
    src_raw = snapshot_path / "raw"
    raw_mode = "skipped"
    if src_raw.exists():
        level = parse_snapshot_level(snapshot_path.name)
        raw_dir.mkdir(parents=True, exist_ok=True)
        if level == "incremental":
            shutil.copytree(src_raw, raw_dir, dirs_exist_ok=True)
            raw_mode = "merge"
        else:
            shutil.rmtree(raw_dir, ignore_errors=True)
            shutil.copytree(src_raw, raw_dir)
            raw_mode = "overwrite"
        restored_files.append("raw/")

    # 5. 重开 conn（v0.7：三库；v0.8：+ 凭据库按需，T-273）
    new_mem = db_mod.connect_memory(data_dir)
    new_session = db_mod.connect_session(data_dir)
    new_wiki = db_mod.connect_wiki(data_dir)
    # credentials 重开规则：快照含该库（已随之恢复）或调用方原先持有其连接
    # （上面已关闭）→ 经 credentials_dao 重开；否则 None（凭据模块未启用时
    # 备份链/恢复零影响）。连接与建库归 data 层，本模块不内联。
    _, _, _, creds_src = _resolve_snapshot_sources(conn_pair)
    if (snapshot_path / "credentials.db").exists() or creds_src is not None:
        new_creds = _connect_credentials_conn(data_dir)
    else:
        new_creds = None

    # 6. 溯源链校验（F-8，2026-09-24 深度审查）：runbook 承诺的「恢复后自动校验」
    #    此前只写在文档里、代码未接——现补上；校验失败绝不影响恢复结果。
    integrity: dict | None = None
    try:
        integrity = verify_integrity(new_mem, new_session)
    except Exception as e:
        logger.warning("恢复后溯源链校验失败（不影响恢复）: %s", e)

    return {
        "restored": {
            "files": restored_files,
            "snapshot_id": snapshot_path.name,
        },
        "raw_restore": {"mode": raw_mode},
        "integrity": integrity,
        "pre_restore_snapshot": pre_snap["snapshot_id"],
        "_new_conns": (new_mem, new_session, new_wiki, new_creds),
    }


def verify_integrity(
    mem_conn: sqlite3.Connection,
    session_conn: sqlite3.Connection,
) -> dict:
    """校验溯源链完整性：memories → memory_sources.source_ref → raw_files.file_id。

    - source_ref 格式为 {file_id}:{seq}，提取 file_id 部分校验
    - v0.7：raw_files 已迁入 session.db，故第二个参数是 session_conn
    - 返回 {ok, broken_count, broken_samples}
    """
    # 获取所有 raw_files.file_id
    file_ids = {
        r["file_id"]
        for r in session_conn.execute("SELECT file_id FROM raw_files").fetchall()
    }

    # 检查每条 source_ref 是否指向存在的 file_id
    rows = mem_conn.execute(
        "SELECT memory_id, source_ref FROM memory_sources"
    ).fetchall()

    broken: list[dict] = []
    for r in rows:
        ref = r["source_ref"]
        # source_ref 格式：{file_id}:{seq}，提取 file_id
        file_id = ref.split(":")[0] if ":" in ref else ref
        if file_id not in file_ids:
            broken.append({"memory_id": r["memory_id"], "source_ref": ref})

    return {
        "ok": len(broken) == 0,
        "broken_count": len(broken),
        "broken_samples": broken[:10],
    }
