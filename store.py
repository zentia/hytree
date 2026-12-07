"""
hytree 持久化 —— 让树的状态跨进程/跨次运行可恢复。

真实 agent 与演示脚本的根本区别：树不能每次运行都从头长。
用扁平结构（节点表 + 边 + 根列表）序列化，避免 parent/children 的循环引用。
"""

from __future__ import annotations

import json
from pathlib import Path

from protocol import Abstraction, AdviceLevel, Goal, Node
from core import Tree

STORE_PATH = Path(__file__).parent / "tree.json"


def save(tree: Tree, path: Path = STORE_PATH):
    nodes = {}
    for nid, n in tree.nodes.items():
        goals = {}
        for gid, g in n.goals.items():
            goals[gid] = {
                "id": g.id, "intent": g.intent,
                "scope": g.scope, "success_criteria": g.success_criteria,
                "origin": g.origin,
            }
        data = {}
        for k, v in n.data.items():
            if k == "_abstraction" and isinstance(v, Abstraction):
                data[k] = {
                    "category": v.category,
                    "commonalities": v.commonalities,
                    "advice": [[a.value, c] for a, c in v.advice],
                    "clearer_goals": v.clearer_goals,
                }
            elif isinstance(v, (str, int, float, bool, list, dict, type(None))):
                data[k] = v
        nodes[nid] = {"layer": n.layer, "goals": goals, "data": data,
                      "children": [c.node_id for c in n.children]}
    payload = {
        "nodes": nodes,
        "roots": [r.node_id for r in tree.roots],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def load(path: Path = STORE_PATH) -> Tree:
    """从磁盘恢复树。文件不存在时返回空树。"""
    tree = Tree()
    if not path.exists():
        return tree
    payload = json.loads(path.read_text(encoding="utf-8"))
    nodes_data = payload.get("nodes", {})

    # 第一遍：建节点
    for nid, nd in nodes_data.items():
        node = Node(nid, layer=nd.get("layer", 0))
        for gid, g in nd.get("goals", {}).items():
            node.goals[gid] = Goal(
                id=g.get("id", gid), intent=g.get("intent", ""),
                scope=g.get("scope", []), success_criteria=g.get("success_criteria", []),
                origin=g.get("origin", "requester"),
            )
        for k, v in nd.get("data", {}).items():
            if k == "_abstraction" and isinstance(v, dict):
                node.data[k] = Abstraction(
                    category=v.get("category", ""),
                    commonalities=v.get("commonalities", []),
                    advice=[(AdviceLevel(a), c) for a, c in v.get("advice", [])],
                    clearer_goals=v.get("clearer_goals", []),
                )
            else:
                node.data[k] = v
        tree.nodes[nid] = node

    # 第二遍：重建 parent / children 关系（去重，纠正历史脏数据）
    for nid, nd in nodes_data.items():
        node = tree.nodes[nid]
        seen = set()
        for cid in nd.get("children", []):
            if cid in tree.nodes and cid not in seen:
                seen.add(cid)
                child = tree.nodes[cid]
                child.parent = node
                node.children.append(child)

    tree.roots = [tree.nodes[r] for r in payload.get("roots", []) if r in tree.nodes]
    return tree
