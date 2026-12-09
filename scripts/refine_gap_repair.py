"""补提炼前的单文件状态修复（T-501）。

背景
----
生产库存在两类「已标完成但零贡献」的会话文件：
  ① `status='refined'` 且 `refine_runs` 有行但 `memories_count=0`（契约通道记账失真，
     详见 T-499；判据须改用 `memory_sources`）；
  ② `status='error'`（分块失败 / 空响应），需要重试。
要让它们重新进入提炼，只改 `status='new'` 是不够的——`refine.py` 还有两道会让人白跑：

  * `refine.py:745-754`：增量由 `last_refined_seq` 决定，**不清零会走「无增量」分支直接
    收敛为 refined，一次 LLM 都不调**；
  * `refine.py:359-383`：`fail_count` 达到 `max_file_attempts` 后再次失败会立刻回 error，
    **不清零等于只给一次机会**；
  * `refine.py:736-743`：frontmatter 带 `metadata.background_automation: true` 的会话按设计
    跳过（D-1），**重跑会再次被跳过**。

因此本脚本把「重置」做成带闸门的运维动作，而不是裸 UPDATE。

四道闸 + 一前提（任一不过即拒绝该文件，不做任何写入）
--------------------------------------------------
  G0 存在性   file_id 必须在 `raw_files` 中，且 raw 原件可读
  G1 来源闸   `memory_sources` 中该 file_id 的来源数必须为 0（兼容三种分隔符：
              冒号前缀 `<fid>:n` / 裸 UUID / 下划线旧格式 `<fid>_n`）——非 0 说明已有产出，
              重跑必然重复
  G2 缓存闸   `refine.chunk_cache_store_empty` 必须为 False——为 True 时空结果会被缓存，
              重跑会直接命中旧空结果（现网为 False）
  G3 自动化闸  frontmatter 不得带 `metadata.background_automation: true`
  G4 状态闸   只接受 `refined` / `error`；必须显式给 `--file-id`（禁止全量批量）
  P  前提     该 file_id 不得有 `status='running'` 的 refine_run（悬挂行会让任务被判「在途」）

用法
----
    # 1) dry-run（默认）：只看闸门判定，不写库
    python scripts/refine_gap_repair.py --file-id <file_id> [--file-id <file_id> ...]

    # 2) 真正重置（写 session.db + 追加审计 JSONL）
    python scripts/refine_gap_repair.py --file-id <file_id> --apply

    # 3) 指定审计落点（默认 tmp/refine_gap_repair_audit.jsonl，已 gitignore）
    python scripts/refine_gap_repair.py --file-id <file_id> --apply --audit-path <path>

重置后不会自动触发提炼：由 batch_scan（现网 30 分钟）拾取，或手动调
`POST /v1/admin/refine/trigger`（会话内用 `refine_trigger` 工具）。**本脚本不发起 HTTP 调用。**

运维提示
--------
* 生产库请先做一次只读 dry-run，确认清单后再 `--apply`；
* `--apply` 逐文件独立事务，单个失败不影响其余；
* 审计为追加式 JSONL，含 `before` 状态与闸门判定，可回溯。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Iterable

#: 允许重置的来源状态（G4）
_ALLOWED_STATUS = ("refined", "error")

#: 默认审计落点（相对项目根，tmp/ 已 gitignore）
_DEFAULT_AUDIT = Path("tmp") / "refine_gap_repair_audit.jsonl"

#: 判断来源是否属于该 file_id 的分隔符形态（G1）
_SEPARATORS = (":", "_")


# ── 基础工具 ─────────────────────────────────────────────────────────


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any]:
    return dict(row) if row is not None else {}


def source_refs_for(mconn: sqlite3.Connection, file_id: str) -> list[str]:
    """返回属于该 file_id 的全部 `source_ref`（兼容三种分隔符）。

    注意：不能用 `LIKE '<fid>_%'` —— SQLite 的 `_` 是单字符通配符，会把 `<fid>X...`
    也算进来。这里先按前缀粗筛，再在 Python 里精确判形态。
    """
    rows = mconn.execute(
        "SELECT source_ref FROM memory_sources WHERE source_ref LIKE ?", (file_id + "%",)
    ).fetchall()
    out: list[str] = []
    for r in rows:
        ref = r[0] if not isinstance(r, sqlite3.Row) else r["source_ref"]
        if not isinstance(ref, str):
            continue
        if ref == file_id or any(ref.startswith(file_id + sep) for sep in _SEPARATORS):
            out.append(ref)
    return out


def _read_frontmatter(path: Path) -> dict[str, Any]:
    """读 raw 原件开头的 YAML frontmatter；解析失败按空处理（由 G0/G3 兜底）。"""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")[:8192]
    except OSError:
        return {}
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end == -1:
        return {}
    block = text[3:end]
    try:
        import yaml  # 项目已依赖（wiki frontmatter 同款）

        loaded = yaml.safe_load(block)
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def _resolve_raw(row: dict[str, Any], file_id: str, raw_dir: Path | None) -> Path | None:
    """定位 raw 原件：显式目录 → raw_files.path → 产品入口 store.file_path。"""
    candidates: list[Path] = []
    if raw_dir is not None:
        candidates.append(Path(raw_dir) / f"{file_id}.md")
    if row.get("path"):
        candidates.append(Path(str(row["path"])))
    for p in candidates:
        if p.is_file():
            return p
    try:  # 产品入口兜底（遵循真实路径解析，而不是自定义规则）
        from sgme.raw import store as store_mod

        p = Path(store_mod.file_path(file_id, source_type="session"))
        if p.is_file():
            return p
    except Exception:
        pass
    return None


def _cfg_store_empty(cfg: dict[str, Any] | None) -> bool:
    refine_cfg = (cfg or {}).get("refine") or {}
    return bool(refine_cfg.get("chunk_cache_store_empty", False))


# ── 核心：逐文件判定 + 可选写入 ─────────────────────────────────────


def _decide_one(
    sconn: sqlite3.Connection,
    mconn: sqlite3.Connection,
    file_id: str,
    cfg: dict[str, Any] | None,
    raw_dir: Path | None,
) -> dict[str, Any]:
    """对单个 file_id 跑全部闸门，返回判定（不写库）。"""
    decision: dict[str, Any] = {
        "file_id": file_id,
        "ok": False,
        "gate": None,
        "reason": "",
        "before": {},
        "action": "rejected",
    }

    row = sconn.execute("SELECT * FROM raw_files WHERE file_id=?", (file_id,)).fetchone()
    if row is None:
        decision.update(gate="G0", reason="raw_files 无该 file_id")
        return decision

    before = _row_to_dict(row)
    decision["before"] = {
        k: before.get(k)
        for k in ("status", "last_refined_seq", "fail_count", "last_error", "size")
    }

    # G4 状态闸（先判状态，避免对 archived 等做无意义检查）
    if before.get("status") not in _ALLOWED_STATUS:
        decision.update(
            gate="G4", reason=f"status={before.get('status')!r} 不在允许重置集合 {_ALLOWED_STATUS}"
        )
        return decision

    # G0 存在性：原件可读
    raw_path = _resolve_raw(before, file_id, raw_dir)
    if raw_path is None:
        decision.update(gate="G0", reason="raw 原件不存在或不可读")
        return decision
    decision["raw_path"] = str(raw_path)

    # G1 来源闸
    refs = source_refs_for(mconn, file_id)
    if refs:
        decision.update(
            gate="G1",
            reason=f"memory_sources 已有 {len(refs)} 条来源（如 {refs[0]}），重跑会重复",
            source_count=len(refs),
        )
        return decision
    decision["source_count"] = 0

    # G2 缓存闸
    if _cfg_store_empty(cfg):
        decision.update(
            gate="G2",
            reason="refine.chunk_cache_store_empty=true，空结果会被缓存，重跑会命中旧空结果",
        )
        return decision

    # G3 自动化闸
    fm = _read_frontmatter(raw_path)
    meta = fm.get("metadata") if isinstance(fm.get("metadata"), dict) else {}
    if meta.get("background_automation"):
        decision.update(
            gate="G3",
            reason="frontmatter metadata.background_automation=true，重跑会被 refine.py:736-743 再次跳过",
        )
        return decision

    # P 前提：无悬挂 running
    running = mconn.execute(
        "SELECT run_id FROM refine_runs WHERE file_id=? AND status='running' LIMIT 1", (file_id,)
    ).fetchone()
    if running is not None:
        decision.update(
            gate="P", reason=f"存在 running 的 refine_run（{running[0]}），先收敛再重置"
        )
        return decision

    decision.update(ok=True, action="reset_to_new", reason="四道闸全部通过")
    return decision


def plan(
    sconn: sqlite3.Connection,
    mconn: sqlite3.Connection,
    file_ids: Iterable[str],
    cfg: dict[str, Any] | None,
    raw_dir: Path | None,
    *,
    apply: bool = False,
    audit_path: Path | None = None,
) -> list[dict[str, Any]]:
    """对给定 file_id 列表做判定；`apply=True` 时对通过者执行重置并写审计。

    返回每个文件的判定字典（含 `ok` / `gate` / `reason` / `before` / `action`）。
    """
    targets = [str(f).strip() for f in file_ids if str(f).strip()]
    if not targets:
        raise ValueError("必须显式提供至少一个 --file-id（禁止全量批量重置）")

    decisions: list[dict[str, Any]] = []
    for file_id in targets:
        decision = _decide_one(sconn, mconn, file_id, cfg, raw_dir)

        if apply and decision["ok"]:
            try:
                sconn.execute(
                    "UPDATE raw_files SET status='new', refined_at=NULL, last_refined_seq=0, "
                    "fail_count=0, last_error=NULL WHERE file_id=?",
                    (file_id,),
                )
                sconn.commit()
                decision["action"] = "reset_to_new"
            except sqlite3.Error as exc:  # 单文件失败不影响其余
                sconn.rollback()
                decision.update(ok=False, action="rejected", gate="W", reason=f"写库失败: {exc}")

        if apply:
            _append_audit(decision, audit_path)
        decisions.append(decision)
    return decisions


def _append_audit(decision: dict[str, Any], audit_path: Path | None) -> None:
    """追加一条 JSONL 审计（写入失败不影响主流程，仅 stderr 告警）。"""
    target = Path(audit_path) if audit_path is not None else _DEFAULT_AUDIT
    record = dict(decision)
    record["ts"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    except OSError as exc:
        print(f"[warn] 审计写入失败（不影响主流程）: {exc}", file=sys.stderr)


# ── CLI ─────────────────────────────────────────────────────────────


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="补提炼前单文件状态修复（默认 dry-run；--apply 才写库）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--file-id", action="append", default=[], help="要修复的 file_id，可重复")
    p.add_argument("--apply", action="store_true", help="真正写库（默认只做 dry-run）")
    p.add_argument("--audit-path", default=None, help="审计 JSONL 路径（默认 tmp/refine_gap_repair_audit.jsonl）")
    p.add_argument("--raw-dir", default=None, help="raw 原件目录（默认走 raw_files.path / store.file_path）")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if not args.file_id:
        print("[error] 必须显式提供 --file-id（禁止全量批量重置）", file=sys.stderr)
        return 2

    from sgme.config import load_config
    from sgme.data.db import get_memory_conn, get_session_conn

    cfg = load_config()
    sconn = get_session_conn()
    mconn = get_memory_conn()

    raw_dir = Path(args.raw_dir) if args.raw_dir else None
    audit_path = Path(args.audit_path) if args.audit_path else None

    decisions = plan(
        sconn, mconn, args.file_id, cfg, raw_dir,
        apply=bool(args.apply), audit_path=audit_path,
    )

    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"=== refine_gap_repair [{mode}] 共 {len(decisions)} 个文件 ===")
    for d in decisions:
        flag = "OK  " if d["ok"] else "SKIP"
        before = d.get("before") or {}
        print(
            f"[{flag}] {d['file_id']}  status={before.get('status')}  "
            f"seq={before.get('last_refined_seq')}  fail={before.get('fail_count')}  "
            f"gate={d['gate'] or '-'}  {d['reason']}"
        )
    ok_n = sum(1 for d in decisions if d["ok"])
    print(f"--- 通过 {ok_n} / 拒绝 {len(decisions) - ok_n}")
    if not args.apply and ok_n:
        print("[提示] 上面是 dry-run，未写库。确认无误后加 --apply 执行。")
    if args.apply and ok_n:
        print("[提示] 已重置为 new，等待 batch_scan 拾取（现网 30 分钟）或手动触发 refine_trigger。")
    if not args.apply:
        return 0  # dry-run 只做展示：被闸门拒绝属正常结果，不视为执行失败
    return 0 if ok_n == len(decisions) else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
