"""
运行时硬告警（承载层硬指标）—— 只读检测，不进模型 prompt、不触发维护动作、不改状态机。

当前检测项：
  A LONG_RUNNING        长任务接近 workbuddy_cli_timeout
  C DECIDE_API_FAILURES 决策/监管 API 连续失败（在承载层直达执行兜底触发前预警）

命中后写 service_log(action="alert")，并通过 active() 暴露给 /status。
"""

from __future__ import annotations

import time
from datetime import datetime

import store

_ALERT_STATE: dict[str, float] = {}   # key -> 上次落库时间
_ACTIVE: dict[str, dict] = {}         # key -> 当前仍成立的告警


def _cfg(key: str, default: str) -> str:
    return store.get_config(key, "") or default


def _float(key: str, default: float) -> float:
    try:
        return float(_cfg(key, str(default)))
    except ValueError:
        return default


def _emit(code: str, level: str, gid: str, nid: str, msg: str, now: float) -> dict | None:
    key = f"{code}:{gid or '-'}"
    a = {"code": code, "level": level, "gid": gid, "nid": nid, "msg": msg,
         "ts": datetime.now().isoformat(timespec="seconds")}
    _ACTIVE[key] = a
    cooldown = _float("alert_cooldown", 300.0)
    if now - _ALERT_STATE.get(key, 0.0) < cooldown:
        return None
    _ALERT_STATE[key] = now
    store.log_service(a["ts"], None, None, "alert", f"[{code}] {msg}", 0.0)
    return a


def active() -> list[dict]:
    """进程内当前仍成立的告警，供 /status 与网页读取。"""
    return list(_ACTIVE.values())


def check() -> list[dict]:
    """只读检测，返回本轮新增落库的告警；不改树、不调模型。"""
    if _cfg("alert_enabled", "1") != "1":
        _ACTIVE.clear()
        return []
    import service
    now = time.time()
    fresh: list[dict] = []

    # A：长任务接近超时
    try:
        timeout = float(store.get_config("workbuddy_cli_timeout", "") or 900)
    except ValueError:
        timeout = 900.0
    ratio = _float("alert_timeout_ratio", 0.8)
    running = [p for p in store.get_progress() if p["status"] == "running"]
    running_gids = {p["gid"] for p in running}
    for p in running:
        try:
            started = datetime.fromisoformat(p["started"]).timestamp()
        except (ValueError, TypeError):
            continue
        elapsed = now - started
        if timeout > 0 and elapsed >= ratio * timeout:
            msg = (f"{p['gid']} @ {p['nid']} 已运行 {elapsed:.0f}s，"
                   f"占超时上限 {timeout:.0f}s 的 {elapsed / timeout:.0%}，"
                   f"轨迹 {len(p['steps'])} 步")
            a = _emit("LONG_RUNNING", "warn", p["gid"], p["nid"], msg, now)
            if a:
                fresh.append(a)
    for key in [k for k in _ACTIVE if k.startswith("LONG_RUNNING:")
                and k.split(":", 1)[1] not in running_gids]:
        _ACTIVE.pop(key, None)

    # C：决策/监管 API 连续失败（兜底阈值为 3，提前一步预警）
    failures = service._decide_failures["n"]
    key = "DECIDE_API_FAILURES:-"
    if failures >= 2:
        msg = f"决策/监管 API 连续失败 {failures} 次（承载层直达执行阈值 3）"
        a = _emit("DECIDE_API_FAILURES", "warn", "", "", msg, now)
        if a:
            fresh.append(a)
    else:
        _ACTIVE.pop(key, None)

    return fresh
