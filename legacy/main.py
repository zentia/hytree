"""
hytree 入口 —— 演示"树是怎么长出来的"，三个占位点由混元大模型接管。

流程（对应《模型设计.md》的机制）：
1. 需求者种下目标（没有父，只有叶子）。
2. 共性发现（大模型归纳）→ 催生父模型。
3. 父执行能力重排（大模型判断重心）。
4. 断裂可存活 → 子吸附新父（兼容性由被吸附方用大模型裁决）。
"""

from core import Abstractor, Tree
from protocol import Goal


def main():
    tree = Tree(Abstractor())

    print("=" * 60)
    print("Step 1: 需求者种下目标（没有父，只有叶子）")
    print("=" * 60)
    tree.plant_goal(Goal(id="g1", intent="移动端 性能 优化", origin="requester"), node_id="A")
    tree.plant_goal(Goal(id="g2", intent="移动端 业务 实现", origin="requester"), node_id="B")
    tree.plant_goal(Goal(id="g3", intent="移动端 崩溃 卡死 排查", origin="requester"), node_id="A")
    print(tree.render())

    print("\n" + "=" * 60)
    print("Step 2: 共性发现（大模型归纳）→ 催生父模型")
    print("=" * 60)
    parent = tree.discover_commonality("A", "B")
    print(tree.render())
    abs_ = tree.nodes["A"].data.get("_abstraction")
    print(f"父模型抽象产出：category={abs_.category}, commonalities={abs_.commonalities}")

    print("\n" + "=" * 60)
    print("Step 3: 父执行能力重排（大模型判断重心）")
    print("=" * 60)
    result = tree.rebalance(parent)
    for node, intents in result.items():
        print(f"{node} 承接目标：{intents}")

    print("\n" + "=" * 60)
    print("Step 4: 父丢失 → 子树断裂可存活 → 吸附到新父")
    print("=" * 60)
    orphans = tree.detach(parent.node_id)
    print(f"父 {parent.node_id} 丢失，孤儿：{[o.node_id for o in orphans]}")

    new_parent = tree.discover_commonality("A", "B") if len(orphans) == 2 else None
    if new_parent:
        print(f"生成了新父 {new_parent.node_id}，A/B 重新吸附")
        print(tree.render())

    print("\n" + "=" * 60)
    print("三个占位点（共性抽取 / 重排策略 / 吸附裁决）已由混元大模型接管。")
    print("=" * 60)


if __name__ == "__main__":
    main()
