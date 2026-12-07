"""
hytree CLI —— 实际可用的 agent 入口（P0）。

需求者/发起方通过 `add` 投喂目标；`grow` 让树自主生长（每个 tick 自动持久化 + 轨迹记录）；
`show` 查看当前树；`runs` 查看生长轨迹；`reset` 清空。
"""

from __future__ import annotations

import sys

from protocol import Goal
from store import load, save, mutate, list_runs, get_run_history
from grow import grow, render_state

USAGE = """用法：
  python -u agent.py add "目标描述"        # 需求者投喂一个新目标
  python -u agent.py grow [max_ticks]      # 让树自主生长（默认 12 轮，支持断点续跑）
  python -u agent.py show                  # 查看当前树
  python -u agent.py runs                  # 查看生长 run 与决策轨迹
  python -u agent.py reset                 # 清空树
"""


def cmd_add(intent: str):
    gid_holder = {}

    def do(tree):
        gid = f"g{len(tree.nodes)}"
        node = f"N{len(tree.nodes)}"
        tree.plant_goal(Goal(id=gid, intent=intent, origin="requester"), node_id=node)
        gid_holder["node"] = node

    tree = mutate(do)   # 单事务内 load→改→save，并发安全
    print(f"已投喂目标 [{intent}] → 节点 {gid_holder.get('node')}")
    print("当前树：\n" + render_state(tree))


def cmd_grow(max_ticks: int):
    tree = load()
    print("=" * 60)
    print(f"自主生长（模型驱动，最多 {max_ticks} 轮）")
    print("=" * 60)
    result = grow(tree, max_ticks=max_ticks, on_tick=lambda t: save(t))
    save(tree)
    print(f"\nrun={result['run_id']} status={result['status']} "
          f"tick {result['start_tick']}→{result['end_tick']}")
    print("\n--- 最终树状态 ---\n")
    print(render_state(tree))


def cmd_show():
    print(render_state(load()))


def cmd_runs():
    for r in list_runs():
        print(f"[{r['status']}] {r['run_id']}  最后 tick={r['last_tick']}  {r['created_at']}")
    runs = list_runs()
    if runs:
        r = runs[0]
        print(f"\n--- 最近 run {r['run_id']} 的决策轨迹 ---")
        for h in get_run_history(r["run_id"], limit=12):
            print(f"  tick {h['tick']}: {h['action']} → {h['msg']}")


def cmd_reset():
    from core import Tree
    save(Tree())
    print("树已清空")


def main():
    args = sys.argv[1:]
    if not args:
        print(USAGE)
        return
    cmd = args[0]
    if cmd == "add" and len(args) >= 2:
        cmd_add(" ".join(args[1:]))
    elif cmd == "grow":
        cmd_grow(int(args[1]) if len(args) >= 2 else 12)
    elif cmd == "show":
        cmd_show()
    elif cmd == "runs":
        cmd_runs()
    elif cmd == "reset":
        cmd_reset()
    else:
        print(USAGE)


if __name__ == "__main__":
    main()
