"""
hytree 自主生长 CLI 循环（P1 后为薄封装）。

自主决策逻辑已统一到 decide.py 的 decide_step（单步可调度单元）。
本模块保留 grow() 接口，供 `agent.py grow` 以循环方式连续跑若干步；
常驻服务则直接调度 decide_step，两者共用同一套决策逻辑。
"""

from __future__ import annotations

from typing import Callable, Optional

from core import Tree
from decide import decide_step, render_state, apply_action, SYSTEM_PROMPT
import store

__all__ = ["grow", "render_state", "apply_action", "SYSTEM_PROMPT"]


def grow(
    tree: Tree,
    max_ticks: int = 12,
    on_tick: Optional[Callable[[Tree], None]] = None,
    verbose: bool = True,
    run_id: Optional[str] = None,
) -> dict:
    """连续跑若干步自主决策；每步独立持久化，中断可续。"""
    log: list[str] = []
    rid = run_id
    start = None
    end = 0
    status = "active"
    for i in range(max_ticks):
        r = decide_step(tree, run_id=rid, verbose=verbose)
        rid = r["run_id"]
        if start is None:
            start = r["tick"]
        end = r["tick"]
        log.append(f"[tick {r['tick']}] {r['action']} → {r['msg']}")
        if on_tick:
            on_tick(tree)
        if r["action"] == "idle":
            # idle 表示模型判断当前无需动作：结束本轮 run，但不代表系统停止运转
            status = "stopped"
            break
    if status == "stopped" and rid:
        store.finish_run(rid, "stopped")
    return {"run_id": rid or "", "start_tick": start or 0, "end_tick": end,
            "log": log, "status": status}
