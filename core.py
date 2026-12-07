"""
hytree 树编排层 —— 让节点长成树。

机制（写死）：
1. 自底向上生长：初始只有叶子（子模型），父由"共性发现"催生。
2. 共性发现：两个叶子目标同属一个更高层共性时，长出一个父来承接。
3. 父只抽象、只调权、不下命令、不信任子。
4. 能力重排：父根据子模型的目标重心变化，重新分配"谁拥有什么能力"。
5. 断裂可存活：父丢失时，子携带子树重新吸附；兼容性由被吸附方裁决。

智能（由混元大模型接管，非硬编码）：
- 共性抽取（Abstractor.abstract）
- 重排策略（Tree.rebalance）
- 吸附兼容性裁决（Tree.attach）
这三个点通过 HunyuanClient 调用大模型完成，正是"父模型的抽象能力 = 大模型归纳"的落点。
"""

from __future__ import annotations

import json
from typing import Optional

from protocol import Abstraction, AdviceLevel, Goal, Node
from hunyuan import HunyuanClient, abstract_client


# ---------------------------------------------------------------------------
# 抽象器 —— 父模型的抽象能力，由混元大模型承担。
# ---------------------------------------------------------------------------
class Abstractor:
    def __init__(self, client: Optional[HunyuanClient] = None):
        # 父模型的抽象能力 → 抽象层模型（hy4-flash）
        self.client = client or abstract_client()

    def abstract(self, child_intents: list[str]) -> Abstraction:
        """让大模型归纳：这些目标同属什么更高层共性？抽出的共性是什么？"""
        system = (
            "你是模型树中的父模型，负责抽象。"
            "你会收到若干子模型的目标描述，请归纳它们同属的更高层共性（分类），"
            "并抽出共同特征。只输出 JSON，格式固定为："
            '{"category":"分类名","commonalities":["共性1","共性2"]}'
        )
        user = "子模型目标列表：\n" + "\n".join(f"- {i}" for i in child_intents)
        raw = self.client.chat(system, user)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = {"category": raw.strip(), "commonalities": []}
        return Abstraction(
            category=data.get("category", "未归类"),
            commonalities=data.get("commonalities", []),
            advice=[(AdviceLevel.FUZZY, "倾向：聚焦共同特征")],
        )


# ---------------------------------------------------------------------------
# 树 —— 节点集合 + 生长/重排/吸附的编排。
# ---------------------------------------------------------------------------
class Tree:
    def __init__(self, abstractor: Optional[Abstractor] = None, client: Optional[HunyuanClient] = None):
        # Tree 上的客户端承担父模型职责（重排/吸附裁决/生长决策）→ 抽象层模型
        self.client = client or abstract_client()
        self.abstractor = abstractor or Abstractor(self.client)
        self.nodes: dict[str, Node] = {}
        self.roots: list[Node] = []

    # --- 生长 -------------------------------------------------------------
    def plant_goal(self, goal: Goal, node_id: str) -> Node:
        if node_id not in self.nodes:
            self.nodes[node_id] = Node(node_id, layer=0)
        leaf = self.nodes[node_id]
        leaf.goals[goal.id] = goal
        if leaf not in self.roots and leaf.parent is None:
            self.roots.append(leaf)
        return leaf

    def discover_commonality(self, leaf_a: str, leaf_b: str) -> Optional[Node]:
        if leaf_a not in self.nodes or leaf_b not in self.nodes or leaf_a == leaf_b:
            return None
        a, b = self.nodes[leaf_a], self.nodes[leaf_b]
        # 只有游离根节点才能被合并出新父（自底向上生长）。
        if a.parent is not None or b.parent is not None:
            return None
        intents = [g.intent for g in a.goals.values()] + [g.intent for g in b.goals.values()]
        abstraction = self.abstractor.abstract(intents)

        parent = Node(f"P_{leaf_a}_{leaf_b}", layer=max(a.layer, b.layer) + 1)
        self.nodes[parent.node_id] = parent

        for child in (a, b):
            child.parent = parent
            parent.children.append(child)
            if child in self.roots:
                self.roots.remove(child)

        for child in (a, b):
            child.data["_abstraction"] = abstraction

        parent.goals = {"_common": Goal(id=abstraction.category, intent=abstraction.category)}
        self.roots.append(parent)
        return parent

    # --- 能力重排（由大模型判断重心） -------------------------------------
    def rebalance(self, parent: Node) -> dict[str, list[str]]:
        """父把子模型的目标按"重心"重新归类。归到哪里由大模型决定。"""
        if parent is None or len(parent.children) < 2:
            return {}
        children = parent.children
        child_names = [c.node_id for c in children]
        all_goals = []
        for c in children:
            for gid, g in c.goals.items():
                if gid.startswith("_"):
                    continue
                all_goals.append({"node": c.node_id, "id": gid, "intent": g.intent})

        system = (
            "你是模型树中的父模型，负责能力重排。"
            "下面有若干目标，当前挂在不同的子模型下。请根据目标的本质，"
            "把每个目标重新分配给最合适的子模型（子模型有："
            + "、".join(child_names)
            + "）。"
            "只输出 JSON，格式为："
            '{"assignments":{"目标id":"子模型名"}}'
        )
        user = "目标列表：\n" + "\n".join(f"{g['id']}@{g['node']}: {g['intent']}" for g in all_goals)
        raw = self.client.chat(system, user)
        try:
            data = json.loads(raw)
            assignments = data.get("assignments", {})
        except json.JSONDecodeError:
            assignments = {}

        result: dict[str, list[str]] = {c.node_id: [] for c in children}
        for c in children:
            for gid in list(c.goals.keys()):
                if gid.startswith("_"):
                    continue
                del c.goals[gid]
        for g in all_goals:
            target = assignments.get(g["id"], g["node"])
            if target not in self.nodes:
                target = g["node"]
            self.nodes[target].goals[g["id"]] = Goal(id=g["id"], intent=g["intent"], origin="model")
            result[target].append(g["intent"])
        return result

    # --- 断裂可存活 / 吸附（兼容性由被吸附方裁决） ------------------------
    def detach(self, parent_id: str) -> list[Node]:
        if parent_id not in self.nodes:
            return []
        parent = self.nodes[parent_id]
        orphans = list(parent.children)
        for c in orphans:
            c.parent = None
        if parent in self.roots:
            self.roots.remove(parent)
        del self.nodes[parent_id]
        return orphans

    def attach(self, child: Node, new_parent: Node) -> bool:
        """子吸附到新父。兼容性由【被吸附方】(new_parent) 用大模型裁决。"""
        if new_parent.layer <= child.layer:
            return False
        # 幂等：已经是该父的子节点，不重复吸附、不重复裁决
        if child.parent is new_parent:
            return True
        system = (
            "你是模型树中的一个父模型。有一个子模型要吸附到你这里。"
            "请判断你是否接纳它（兼容性由你裁决）。只输出一个字：接受 或 拒绝。"
        )
        user = f"子模型目标：{[g.intent for g in child.goals.values()]}\n你的现有子模型：{[c.node_id for c in new_parent.children]}"
        verdict = self.client.chat(system, user).strip()
        if "拒绝" in verdict:
            return False
        # 从旧父的 children 中摘除（若曾挂过），避免重复
        if child.parent is not None and child in child.parent.children:
            child.parent.children.remove(child)
        child.parent = new_parent
        if child not in new_parent.children:
            new_parent.children.append(child)
        return True

    def render(self) -> str:
        lines = []
        for r in self.roots:
            lines.append(self._render_node(r, 0))
        return "\n".join(lines)

    def _render_node(self, node: Node, depth: int) -> str:
        pad = "  " * depth
        line = f"{pad}{node}"
        for c in node.children:
            line += "\n" + self._render_node(c, depth + 1)
        return line
