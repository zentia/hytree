"""
hytree CLI —— 实际可用的 agent 入口。

需求者/发起方通过 `add` 投喂目标；`grow` 让树自主生长（每个 tick 自动持久化）；
`show` 查看当前树；`reset` 清空。
"""

from __future__ import annotations

import sys

from protocol import Goal
from store import load, save
from grow import grow, render_state

USAGE = """用法：
  python agent.py add "目标描述"        # 需求者投喂一个新目标
  python agent.py grow [max_ticks]      # 让树自主生长（默认 12 轮）
  python agent.py show                  # 查看当前树
  python agent.py reset                 # 清空树
"""


def cmd_add(intent: str):
    tree = load()
    gid = f"g{len(tree.nodes)}"
    node = f"N{len(tree.nodes)}"
    tree.plant_goal(Goal(id=gid, intent=intent, origin="requester"), node_id=node)
    save(tree)
    print(f"已投喂目标 [{intent}] → 节点 {node}")
    print("当前树：\n" + render_state(tree))


def cmd_grow(max_ticks: int):
    tree = load()
    print("=" * 60)
    print(f"自主生长（模型驱动，最多 {max_ticks} 轮）")
    print("=" * 60)
    grow(tree, max_ticks=max_ticks, on_tick=lambda t: save(t))
    save(tree)
    print("\n--- 最终树状态 ---\n")
    print(render_state(tree))


def cmd_show():
    tree = load()
    print(render_state(tree))


def cmd_reset():
    save(load_from_empty())
    print("树已清空")


def load_from_empty():
    from core import Tree
    return Tree()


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
    elif cmd == "reset":
        cmd_reset()
    else:
        print(USAGE)


if __name__ == "__main__":
    main()
