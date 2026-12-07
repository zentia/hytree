"""
hytree 执行体（P2）—— 子模型真正执行目标，消费父模型唯一的决定权。

职责边界：
- 子模型（叶子）：用父模型指派的规格 child_client(node.model) 执行目标，
  发挥最大能力、对结果负责、离数据最近、不失真。
- 父模型：执行完成后提供"可量化建议"（success_criteria）——可量化是一种抽象能力，
  只是建议，不是硬性指标；父不下命令、不强制约束。
- 发起方（需求者）：验收，判 accepted / rejected；被拒绝的目标回到 pending。

本模块属于承载基础设施层 + 结果处理，不改 grow.py 的模型自主决策逻辑。
"""

from __future__ import annotations

import json
from typing import Optional

from protocol import Goal, Node
from core import Tree
from hunyuan import child_client, HY_CHILD_MODEL


def execute_goal(node: Node, goal: Goal) -> str:
    """用该子模型被指派的规格执行单个目标，返回结果文本。"""
    client = child_client(node.model)
    category = ""
    abs_ = node.data.get("_abstraction")
    if abs_:
        category = f"\n你所属的归类是：{abs_.category}"
    system = (
        "你是模型树中的子模型，负责聚焦事务本身、发挥最大能力、对结果负责。"
        "请直接完成下面的目标，给出具体、可执行、完整的产出。"
        f"{category}"
    )
    user = f"目标：{goal.intent}" + (f"\n边界：{goal.scope}" if goal.scope else "")
    return client.chat(system, user)


def suggest_criteria(tree: Tree, node: Node, goal: Goal) -> list[str]:
    """父模型提供量化建议（可量化是一种抽象能力），仅为建议，非硬性指标。"""
    parent = node.parent
    if parent is None:
        return []
    system = (
        "你是模型树中的父模型。子模型已完成一个目标。"
        "请依据该目标的本质，给出若干条「如何判断结果是否达标」的可量化建议。"
        "这些只是建议，最终验收由发起方承担。只输出 JSON："
        '{"criteria":["建议1","建议2"]}'
    )
    user = f"目标：{goal.intent}\n子模型产出：{goal.result[:600]}\n父的归类：{parent.goals}"
    raw = tree.client.chat(system, user)
    try:
        return json.loads(raw).get("criteria", [])
    except json.JSONDecodeError:
        return []


def execute_node(tree: Tree, node_id: str) -> dict:
    """执行某节点上所有 pending 目标。返回 {gid: 结果摘要}。"""
    if node_id not in tree.nodes:
        return {}
    node = tree.nodes[node_id]
    if node.children:
        return {}   # 父节点只抽象，不承接执行目标
    done = {}
    for gid, goal in node.goals.items():
        if gid.startswith("_") or goal.status != "pending":
            continue
        goal.result = execute_goal(node, goal)
        goal.status = "executed"
        parent = node.parent
        if parent is not None:
            goal.success_criteria = suggest_criteria(tree, node, goal)
        done[gid] = goal.result[:100]
    return done


def execute_all(tree: Tree) -> dict:
    """执行树上全部叶子节点的 pending 目标。"""
    done = {}
    for nid, node in tree.nodes.items():
        if not node.children:
            done.update(execute_node(tree, nid))
    return done


def accept(tree: Tree, gid: str) -> bool:
    """发起方验收通过。"""
    for node in tree.nodes.values():
        if gid in node.goals:
            g = node.goals[gid]
            if g.status == "executed":
                g.status = "accepted"
                return True
    return False


def reject(tree: Tree, gid: str) -> bool:
    """发起方验收拒绝 → 目标回到 pending，可被重新执行。"""
    for node in tree.nodes.values():
        if gid in node.goals:
            g = node.goals[gid]
            if g.status == "executed":
                g.status = "pending"
                g.result = ""
                return True
    return False


def pending_goals(tree: Tree) -> list[tuple[str, str, str, str]]:
    """列出待执行目标：(gid, node_id, intent, 规格)。"""
    out = []
    for nid, node in tree.nodes.items():
        if node.children:
            continue
        for gid, g in node.goals.items():
            if gid.startswith("_") or g.status != "pending":
                continue
            out.append((gid, nid, g.intent, node.model or HY_CHILD_MODEL))
    return out
