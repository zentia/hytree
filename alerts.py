"""
运行时硬告警（承载层硬指标）—— 只读检测，不进模型 prompt、不触发维护动作、不改状态机。

当前检测项：
  A LONG_RUNNING        长任务接近 workbuddy_cli_timeout
  C DECIDE_API_FAILURES 决策/监管 API 连续失败（在承载层直达执行兜底触发前预警）

命中后写 service_log(action="alert")，并通过 active() 暴露给 /status。
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import datetime

import store

_ALERT_STATE: dict[str, float] = {}   # key -> 上次落库时间
_ACTIVE: dict[str, dict] = {}         # key -> 当前仍成立的告警
_ORPHAN_INTERVAL = 60.0
_last_orphan_check = 0.0
_PS_LIST = (
    "Get-CimInstance Win32_Process | ForEach-Object { "
    "[pscustomobject]@{ pid=$_.ProcessId; ppid=$_.ParentProcessId; "
    "created=$_.CreationDate.ToString('o'); cmd=$_.CommandLine } } | "
    "ConvertTo-Json -Compress"
)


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


def _ps(cmd: str, timeout: float = 20.0) -> subprocess.CompletedProcess:
    return subprocess.run(["powershell", "-NoProfile", "-NonInteractive",
                           "-Command", cmd], capture_output=True, text=True,
                          timeout=timeout)


def _local_ts(s: str) -> float | None:
    try:
        d = datetime.fromisoformat(s)
        if d.tzinfo is not None:
            d = d.astimezone().replace(tzinfo=None)
        return d.timestamp()
    except (ValueError, TypeError):
        return None


def _processes() -> list[dict]:
    r = _ps(_PS_LIST)
    data = json.loads(r.stdout or "[]")
    return data if isinstance(data, list) else [data]


def _check_orphans(now: float) -> list[dict]:
    """D：按 PID + 创建时间精确清理已确认孤儿 runner，绝不触碰当前执行组。"""
    global _last_orphan_check
    if now - _last_orphan_check < _ORPHAN_INTERVAL:
        return []
    _last_orphan_check = now
    key = "ORPHAN_RUNNER:-"
    if _cfg("alert_orphan_check", "0") != "1":
        _ACTIVE.pop(key, None)
        return []
    import service
    try:
        procs = _processes()
    except Exception as e:
        a = _emit("ORPHAN_RUNNER", "warn", "", "", f"孤儿进程检测失败：{e}", now)
        return [a] if a else []
    by_pid = {int(p["pid"]): p for p in procs if p.get("pid")}
    current = os.getpid()
    started = _local_ts(service._started)
    # 当前服务进程及其祖先链，硬边界：链上任何 PID 都不清理
    protected = {current}
    cur = current
    while cur in by_pid:
        cur = int(by_pid[cur].get("ppid") or 0)
        if cur in protected or cur == 0:
            break
        protected.add(cur)
    candidates: dict[int, tuple[str, int]] = {}
    for p in procs:
        cmd = (p.get("cmd") or "").replace("\\", "/")
        if "runners/codebuddy_runner.py" not in cmd:
            continue
        pid = int(p["pid"])
        created = _local_ts(p.get("created") or "")
        # 两道硬边界：创建时间早于当前服务启动、祖先链不含当前服务
        if created is None or (started and created >= started - 2):
            continue
        chain, x = set(), pid
        while x in by_pid and x not in chain:
            chain.add(x)
            x = int(by_pid[x].get("ppid") or 0)
        if x == current or (chain & protected):
            continue
        candidates[pid] = (p.get("created") or "?", int(p.get("ppid") or 0))
    # 外层 shell 与 runner python 都会命中同一串命令行，只保留链顶作为根
    roots = [(pid, c) for pid, (c, ppid) in candidates.items()
             if ppid not in candidates]
    if not roots:
        _ACTIVE.pop(key, None)
        return []
    to_kill: list[int] = []
    for pid, _ in roots:
        stack, sub = [pid], []
        while stack:
            x = stack.pop()
            sub.append(x)
            stack += [int(q["pid"]) for q in procs if int(q.get("ppid") or 0) == x
                      and q.get("pid")]
        to_kill += sub
    to_kill = [x for x in dict.fromkeys(reversed(to_kill)) if x not in protected]
    reaped = ""
    if to_kill and _cfg("alert_orphan_reap", "1") == "1":
        try:
            _ps("Stop-Process -Id " + ",".join(str(x) for x in to_kill)
                + " -Force -ErrorAction SilentlyContinue -Confirm:$false", 15.0)
            reaped = f"已清理 {len(to_kill)} 个进程（叶→根）"
        except Exception as e:
            reaped = f"清理失败：{e}"
    elif to_kill:
        reaped = "仅告警未清理（alert_orphan_reap=0）"
    created_str = roots[0][1][:19] if roots else "?"
    msg = (f"发现 {len(roots)} 组孤儿 runner（根 PID {[r[0] for r in roots]}，"
           f"创建于 {created_str}），{reaped}；当前执行组未受影响")
    a = _emit("ORPHAN_RUNNER", "warn", "", "", msg, now)
    return [a] if a else []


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

    fresh.extend(_check_orphans(now))
    return fresh
