"""engine/care_scheduler.py：关怀信号独立扫描定时器（T-210，2026-12-02）。

背景：care 扫描（care_todo_due / care_mood / care_overwork / care_daily）此前
唯一自动触发点内嵌在 Dream 夜间流水线——Dream 停摆或被禁用时主动关怀整体
哑火，heartbeat 只查提炼水位、不查 care 产出，也没有独立告警。

本模块把扫描解耦为独立常驻 daemon 线程（backup_scheduler / batch_scan 同款
模式）：生产模式 lifespan 启动即拉起（care.enabled=true），每日按
``care.schedule``（默认 03:00，与 Dream 对齐）调用
``scan_care_signals_daily``；Dream 内调用保留，两者共用「同一本地自然日只扫
一次」的持久水位守卫（care_scan_state）。

连接生命周期：线程自建独立连接（``db_mod.init_databases``），不共享宿主
app.state 连接（Windows 多线程共享 sqlite 连接存在 access violation 竞态，
对齐 dream/batch_scan/backup_scheduler）。线程退出时关闭自建连接。
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from sgme import config as sgme_config

logger = logging.getLogger(__name__)

# 默认调度参数（本地时区）。与 Dream 03:00 对齐——同日重复由
# scan_care_signals_daily 的 care_scan_state 水位守卫拦截，不会重复扫描。
DEFAULT_SCHEDULE = "03:00"

#: 定时器线程守卫（ensure_scheduler 幂等）
_scheduler_lock = threading.Lock()
_scheduler_thread: threading.Thread | None = None
_scheduler_stop: threading.Event | None = None


def _seconds_until(schedule: str) -> float:
    """距下次 HH:MM（本地时区）的秒数；非法格式回退 1 小时后重试。"""
    now = datetime.now()
    try:
        h, m = schedule.strip().split(":", 1)
        target = now.replace(hour=int(h), minute=int(m), second=0, microsecond=0)
    except (ValueError, TypeError):
        logger.warning("care schedule 格式非法（1 小时后重试）: %r", schedule)
        return 3600.0
    delta = (target - now).total_seconds()
    if delta <= 0:
        delta += 86400.0
    return delta


def _run_scan(cfg: dict[str, Any], mem_conn) -> dict[str, int]:
    """执行一次自动扫描（当日去重守卫在 scan_care_signals_daily 内）。"""
    from sgme.care import signals as signals_mod

    return signals_mod.scan_care_signals_daily(mem_conn, cfg)


def _scheduler_loop(
    cfg: dict[str, Any],
    stop_event: threading.Event | None = None,
    data_dir: str | Path | None = None,
) -> None:
    """定时器线程体：按 care.schedule 到点执行关怀信号扫描，循环。

    - schedule 为空（不自动只手动）：长眠 1 小时后复查（配置可被 API 修改）
    - enabled=false：到点跳过执行（开关可运行时切换）
    - stop_event：测试用（None = 生产常驻）

    线程自建独立连接（init_databases），退出时关闭——与 dream/backup_scheduler
    同款连接隔离（Windows 多线程共享 sqlite 连接有 access violation 竞态）。
    """
    from sgme.data import db as db_mod

    d = Path(data_dir) if data_dir else sgme_config.DATA_DIR
    mem_conn, _, _ = db_mod.init_databases(d)
    try:
        while stop_event is None or not stop_event.is_set():
            care_cfg = cfg.get("care", {}) or {}
            schedule = care_cfg.get("schedule", DEFAULT_SCHEDULE)
            if not schedule:
                if stop_event is not None:
                    if stop_event.wait(3600):
                        return
                else:
                    time.sleep(3600)
                continue
            wait = _seconds_until(schedule)
            if stop_event is not None:
                if stop_event.wait(wait):
                    return
            else:
                time.sleep(wait)
            if not (cfg.get("care", {}) or {}).get("enabled", True):
                continue
            try:
                stats = _run_scan(cfg, mem_conn)
                logger.info("关怀信号定时扫描完成: %s", stats)
            except Exception as e:
                logger.exception("关怀信号定时扫描异常（下次到点重试）: %s", e)
    finally:
        try:
            db_mod.close(mem_conn)
        except Exception:
            pass


def ensure_scheduler(
    cfg: dict[str, Any],
    data_dir: str | Path | None = None,
) -> bool:
    """幂等启动关怀信号定时器线程（daemon）。已启动返回 False。

    生产模式 lifespan 启动时调用；cfg 为共享可变字典（app.state.cfg），
    配置改动下个周期生效。data_dir：线程自建连接的数据库目录
    （缺省 sgme_config.DATA_DIR）。
    """
    global _scheduler_thread, _scheduler_stop
    with _scheduler_lock:
        if _scheduler_thread is not None and _scheduler_thread.is_alive():
            return False
        _scheduler_stop = threading.Event()
        _scheduler_thread = threading.Thread(
            target=_scheduler_loop,
            args=(cfg, _scheduler_stop, data_dir),
            daemon=True,
            name="sgme-care-scheduler",
        )
        _scheduler_thread.start()
        logger.info(
            "关怀信号扫描定时器已启动（schedule=%s）",
            (cfg.get("care", {}) or {}).get("schedule", DEFAULT_SCHEDULE),
        )
        return True


def stop_scheduler(timeout: float = 5.0) -> bool:
    """停止关怀信号定时器线程（幂等；测试/关停用，生产常驻可不调）。

    置位 stop_event 并 join 等待线程退出——线程当前可能在 sleep/wait 长周期，
    join 超时返回 False（不强制杀，daemon 线程随进程退出）。
    """
    global _scheduler_thread, _scheduler_stop
    with _scheduler_lock:
        if _scheduler_thread is None or not _scheduler_thread.is_alive():
            _scheduler_thread = None
            return True
        if _scheduler_stop is not None:
            _scheduler_stop.set()
        _scheduler_thread.join(timeout)
        if not _scheduler_thread.is_alive():
            _scheduler_thread = None
            return True
        return False
