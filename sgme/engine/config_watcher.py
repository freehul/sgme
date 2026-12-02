"""engine/config_watcher.py：D-8 配置热重载定时器（2026-12-02）。

既有「部分段热生效」= ``PUT /v1/admin/config`` 就地改内存 + 落盘；本模块补
**磁盘 → 内存**方向：运营直接改 ``sgme.yaml`` / ``llm.yaml`` / ``providers.yaml``
（NAS 挂载卷、SSH、其它进程写）后，无需重启即生效。

做法（最小侵入，复用 backup/cost_scheduler 的守护定时器模式，不引 APScheduler）：

- ``check_once``：按 ``(mtime_ns, size)`` 指纹检测；变化才重载，未变化零 I/O 内容；
- 重载失败（坏 YAML / 供应商表不兼容）只记 warning、**保留旧配置**；失败指纹不
  推进，下轮继续重试，同一份坏文件只告警一次；
- ``ensure_scheduler`` / ``stop_scheduler``：幂等 daemon 线程，间隔与开关每轮
  从 ``cfg["hot_reload"]`` 现读（与其它 scheduler 同口径，配置可运行时切换）。

注册表（dimensions/aliases/...）不在监视范围：它是启动期导入 DB 的种子，运行时
真相在 DB，热改需要重导入，保持重启口径（见 ``sgme.config.watched_config_paths``）。
"""

from __future__ import annotations

import logging
import threading
from typing import Any

from sgme import config as sgme_config

logger = logging.getLogger("sgme.engine.config_watcher")

#: 定时器线程守卫（ensure_scheduler 幂等）
_scheduler_lock = threading.Lock()
_scheduler_thread: threading.Thread | None = None
_scheduler_stop: threading.Event | None = None

#: check_once 的进程级状态（无状态调用方也可直接 check_once）
_state: dict[str, Any] = {}


def check_once(
    cfg: dict,
    *,
    state: dict | None = None,
    paths: list | None = None,
) -> bool:
    """检测一次配置指纹；有变化则重载并返回 True。

    Args:
        cfg: 运行时配置字典（重载时就地替换）。
        state: 指纹状态（默认用模块级状态；测试可传独立 dict）。
        paths: 监视文件列表（默认 ``sgme.config.watched_config_paths()``）。

    Returns:
        True = 本轮发生了重载；False = 无变化 / 重载失败（失败时保留旧配置）。
    """
    st = state if state is not None else _state
    fp = sgme_config.config_file_fingerprint(paths)

    # 首次调用只建基线：启动加载已读到当前文件内容，无需再 reload 一次
    if st.get("fp") is None:
        st["fp"] = fp
        return False
    if fp == st["fp"]:
        return False

    try:
        sgme_config.reload_runtime_config(cfg)
    except Exception as e:  # noqa: BLE001 —— 热重载是旁路：失败必须保留旧配置
        if st.get("err_fp") != fp:
            logger.warning(
                "配置热重载失败（保留旧配置，下轮重试）: %s", e
            )
            st["err_fp"] = fp
        return False

    st["fp"] = fp
    st["err_fp"] = None
    logger.info("检测到配置文件变化 → 已热重载（无需重启）")
    return True


def _watch_loop(
    cfg: dict,
    stop_event: threading.Event,
    interval_override: float | None = None,
) -> None:
    """定时器线程体：每 interval 秒 check_once 一次（配置每轮现读）。"""
    local_state: dict[str, Any] = {}
    while not stop_event.is_set():
        hr = cfg.get("hot_reload") or {}
        try:
            interval = float(interval_override if interval_override is not None
                             else (hr.get("interval_s", 10) or 10))
        except (TypeError, ValueError):
            interval = 10.0
        # 下限 1s：防配置写坏退化成忙轮询
        if stop_event.wait(max(1.0, interval)):
            return
        # 等待期间开关可能被改（API 热生效）——醒来后重读一次，不用睡眠前的旧值
        hr = cfg.get("hot_reload") or {}
        if not bool(hr.get("enabled", True)):
            continue
        check_once(cfg, state=local_state)


def ensure_scheduler(cfg: dict, interval_s: float | None = None) -> bool:
    """幂等启动配置热重载线程（daemon）。已启动返回 False。

    Args:
        cfg: 运行时配置字典（线程持有引用，重载就地生效）。
        interval_s: 测试/显式覆盖检测间隔；None = 读 cfg["hot_reload"]["interval_s"]。
    """
    global _scheduler_thread, _scheduler_stop
    with _scheduler_lock:
        if _scheduler_thread is not None and _scheduler_thread.is_alive():
            return False
        _scheduler_stop = threading.Event()
        _scheduler_thread = threading.Thread(
            target=_watch_loop,
            args=(cfg, _scheduler_stop, interval_s),
            daemon=True,
            name="sgme-config-watcher",
        )
        _scheduler_thread.start()
        logger.info(
            "配置热重载定时器已启动（interval_s=%s, enabled=%s）",
            interval_s if interval_s is not None
            else (cfg.get("hot_reload") or {}).get("interval_s"),
            (cfg.get("hot_reload") or {}).get("enabled", True),
        )
        return True


def stop_scheduler(timeout: float = 5.0) -> bool:
    """停止配置热重载线程（幂等；测试/关停用）。"""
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
