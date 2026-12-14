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

import hashlib
import json
from typing import Optional

from protocol import Abstraction, AdviceLevel, Goal, Node
import rules
from hunyuan import HunyuanClient, abstract_client, HY_ABSTRACT_MODEL, HY_CHILD_MODEL, EXEC_SPECS
import store


def _subtree_signature(parent: Node) -> str:
    """父子树的状态签名：只含归纳的【输入】。

    排除所有归纳产出（model / clearer / _abstraction / result / success_criteria），
    否则动作写回后签名就变、缓存必然失效。intent/status 变化代表树状态真变了，应失效。
    """
    state = {"parent": parent.node_id, "children": []}
    for c in parent.children:
        state["children"].append({
            "node": c.node_id,
            "goals": [[gid, g.intent, g.status]
                      for gid, g in c.goals.items() if not gid.startswith("_")],
        })
    blob = json.dumps(state, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _cache_get(key: str, kind: str):
    import store   # 局部导入，避免 store↔core 循环
    return store.get_cache(key, kind)


def _cache_put(key: str, kind: str, payload: dict):
    import store
    store.put_cache(key, kind, payload)


# ---------------------------------------------------------------------------
# 抽象器 —— 父模型的抽象能力，由混元大模型承担。
# ---------------------------------------------------------------------------
class Abstractor:
    def __init__(self, client: Optional[HunyuanClient] = None):
        # 父模型的抽象能力 → 抽象层模型（hy4-flash）
        self.client = client or abstract_client()

    def abstract(self, child_intents: list[str], targets: list[dict] | None = None) -> Abstraction:
        """让大模型归纳：共性是什么？并把每个目标整理成更明确的表述（clearer_goals）。

        targets 形如 [{"gid":..., "node":..., "intent":...}]，用于把抽象反哺到具体子模型。
        """
        system = (
            "你是模型树中的父模型，负责抽象。"
            "你会收到若干子模型的目标描述，请归纳它们同属的更高层共性（分类）、抽出共同特征，"
            "并把每个目标整理成一条更明确、更聚焦的表述（让子模型的目标更清楚）。\n"
            "只输出 JSON，格式固定为："
            '{"category":"分类名","commonalities":["共性1"],'
            '"clearer":[{"gid":"目标id","clearer":"更明确的目标表述"}]}'
        )
        lines = []
        if targets:
            for t in targets:
                lines.append(f"{t['gid']}@{t['node']}: {t['intent']}")
        else:
            lines = [f"- {i}" for i in child_intents]
        user = "子模型目标列表：\n" + "\n".join(lines)
        raw = self.client.chat(system, user)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = {"category": raw.strip(), "commonalities": []}
        return Abstraction(
            category=data.get("category", "未归类"),
            commonalities=data.get("commonalities", []),
            advice=[(AdviceLevel.FUZZY, "倾向：聚焦共同特征")],
            clearer_goals=data.get("clearer", []),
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
        targets = []
        for node in (a, b):
            for gid, g in node.goals.items():
                if not gid.startswith("_"):
                    targets.append({"gid": gid, "node": node.node_id, "intent": g.intent})
        intents = [t["intent"] for t in targets]
        abstraction = self.abstractor.abstract(intents, targets)

        parent = Node(f"P_{leaf_a}_{leaf_b}", layer=max(a.layer, b.layer) + 1)
        self.nodes[parent.node_id] = parent

        for child in (a, b):
            child.parent = parent
            parent.children.append(child)
            if child in self.roots:
                self.roots.remove(child)

        # 反哺：把"更明确的目标表述"作为建议写到承接它的 Goal 上（非强制，采纳权在子）。
        # 存到 Goal 而非 node.data，重排迁移原 Goal 对象时天然跟随。
        clearer_map = {str(c.get("gid", "")).split("@")[0]: c.get("clearer", "")
                       for c in abstraction.clearer_goals if c.get("gid")}
        for child in (a, b):
            child.data["_abstraction"] = abstraction
            for gid, g in child.goals.items():
                if gid in clearer_map:
                    g.clearer = clearer_map[gid]

        parent.goals = {"_common": Goal(id=abstraction.category, intent=abstraction.category)}
        self.roots.append(parent)
        # 父模型诞生即行使其唯一决定权：为子模型指派规格
        self.decide_models(parent)
        return parent

    # --- 父模型持续抽象并反哺 ---------------------------------------------
    def reabstract(self, parent: Node) -> Abstraction | None:
        """父模型重新抽象自己的子树：归类、抽共性、整理更明确的目标反哺给子模型。

        抽象不是只在催生时发生一次，父持续"整理目标和约束给子模型"。
        反哺是建议（父无强制力），采纳权在子模型。
        """
        if parent is None or not parent.children:
            return None
        targets = []
        for child in parent.children:
            for gid, g in child.goals.items():
                if not gid.startswith("_"):
                    targets.append({"gid": gid, "node": child.node_id, "intent": g.intent})
        if not targets:
            return None
        key = f"abstract:{_subtree_signature(parent)}"
        cached = _cache_get(key, "abstract")
        if cached is None:
            abstraction = self.abstractor.abstract([t["intent"] for t in targets], targets)
            cached = {"category": abstraction.category,
                      "commonalities": abstraction.commonalities,
                      "clearer": abstraction.clearer_goals,
                      "advice": [[a.value, c] for a, c in abstraction.advice]}
            _cache_put(key, "abstract", cached)
        return self._apply_abstraction(parent, cached)

    def _apply_abstraction(self, parent: Node, cached: dict) -> Abstraction:
        abstraction = Abstraction(
            category=cached.get("category", ""),
            commonalities=cached.get("commonalities", []),
            advice=[(AdviceLevel(a), c) for a, c in cached.get("advice", [])],
            clearer_goals=cached.get("clearer", []),
        )
        clearer_map = {str(c.get("gid", "")).split("@")[0]: c.get("clearer", "")
                       for c in abstraction.clearer_goals if c.get("gid")}
        for child in parent.children:
            child.data["_abstraction"] = abstraction
            for gid, g in child.goals.items():
                if gid in clearer_map:
                    g.clearer = clearer_map[gid]
        parent.goals = {"_common": Goal(id=abstraction.category, intent=abstraction.category)}
        return abstraction

    def reabstract_batch(self, parents: list[Node]) -> int:
        """批量抽象：一次 API 调用处理所有父，缓存按父粒度共享。

        未命中缓存的父才进批量请求；命中者直接复用，不产生任何调用。
        """
        parents = [p for p in parents if p.children]
        if not parents:
            return 0
        sigs = {p.node_id: _subtree_signature(p) for p in parents}
        payloads = {p.node_id: _cache_get(f"abstract:{sigs[p.node_id]}", "abstract")
                    for p in parents}
        missing = [p for p in parents if payloads[p.node_id] is None]
        if missing:
            lines = []
            for p in missing:
                for c in p.children:
                    for gid, g in c.goals.items():
                        if not gid.startswith("_"):
                            lines.append(f"{gid}@{c.node_id} (父 {p.node_id}): {g.intent}")
            system = (
                "你是模型树中的父模型群，负责抽象。"
                "下面按父分组列出各父下子模型的目标。请为每个父归纳更高层共性（分类）、"
                "抽出共同特征，并把每个目标整理成更明确的表述。\n"
                "只输出 JSON："
                '{"groups":[{"parent":"父节点名","category":"分类名",'
                '"commonalities":["共性"],"clearer":[{"gid":"目标id",'
                '"clearer":"更明确的目标表述"}]}]}'
            )
            raw = self.client.chat(system, "目标列表：\n" + "\n".join(lines))
            try:
                groups = json.loads(raw).get("groups", [])
            except json.JSONDecodeError:
                groups = []
            by_parent = {g.get("parent"): g for g in groups}
            for p in missing:
                g = by_parent.get(p.node_id, {})
                payloads[p.node_id] = {
                    "category": g.get("category", ""),
                    "commonalities": g.get("commonalities", []),
                    "clearer": g.get("clearer", []),
                    "advice": [[AdviceLevel.FUZZY.value, "倾向：聚焦共同特征"]],
                }
                _cache_put(f"abstract:{sigs[p.node_id]}", "abstract", payloads[p.node_id])
        for p in parents:
            self._apply_abstraction(p, payloads[p.node_id])
        return len(parents)

    # --- 父模型唯一的决定权：决定子模型用哪个规格 -------------------------
    def decide_models(self, parent: Node) -> dict[str, str]:
        """父模型依据子模型承接目标的本质，决定每个子模型用 hy4 还是 hy4-flash。

        这是父模型【唯一】享有的决定权：不下命令、不强制约束、不干预执行，
        只决定"由哪个规格的子模型承接该目标"。符合"父永远不信任子模型"——
        它自己读目标本质做判断，不采信子模型的自述。
        """
        if parent is None or not parent.children:
            return {}
        key = f"assign_rules:v2:{_subtree_signature(parent)}"
        payload = _cache_get(key, "assign")
        if payload is None:
            payload = self._ask_assignments([parent], {parent.node_id: key})
        return self._apply_assignments(parent, payload.get("assignments", {}),
                                       payload.get("rules", {}))

    def _ask_assignments(self, parents: list[Node], keys: dict) -> dict:
        """一次 API 调用：定模型规格 + 给所有节点（含父）定规范。"""
        lines = []
        for p in parents:
            lines.append(f"父 {p.node_id} 现有规范：{p.rules or ['（无）']}")
            for c in p.children:
                intents = [g.intent for g in c.goals.values() if not g.id.startswith("_")]
                lines.append(f"子 {c.node_id} (父 {p.node_id}) 现有规范：{c.rules or ['（无）']} 目标：{intents}")
        system = (
            "你是模型树中的父模型群，拥有唯一一项决定权：为每个子模型决定模型规格，"
            "并为【每个节点（含父节点自己）】选择规范。\n"
            f"可选规格：{HY_CHILD_MODEL}（完整能力）；{HY_ABSTRACT_MODEL}（轻量）；"
            "workbuddy_cli（WorkBuddy 无头执行后端，目标需要外部服务或多步工具链时才用）。\n"
            f"{rules.describe()}\n"
            "规范同时是权重、约束、技能、连接器与插件：带 tools 的规范会开启对应工具通道，"
            "带 hint 的规范会注入操作提示，weight 决定注入优先级。\n"
            "必须【先为父节点定规范，再据此为子节点定规范】；子节点规范要考虑父节点规范，"
            "不得与父冲突，必要时加入 inherit_parent。父规范会沿父链自动叠加到子节点。\n"
            "只输出 JSON："
            '{"assignments":{"子模型名":"模型规格"},'
            '"rules":{"节点名":["规范id",...]}}'
        )
        raw = self.client.chat(system, "节点与其目标：\n" + "\n".join(lines))
        try:
            out = json.loads(raw)
            if not isinstance(out, dict):
                out = {}
        except json.JSONDecodeError:
            out = {}
        payload = {"assignments": out.get("assignments") or {},
                   "rules": out.get("rules") or {}}
        for nid, key in keys.items():
            _cache_put(key, "assign", payload)
        return payload

    def _apply_assignments(self, parent: Node, assignments: dict,
                           rules_map: dict) -> dict[str, str]:
        """应用指派；兼容旧缓存里 dict 形态的规格值。"""
        result = {}
        # 已有规范优先保留：人工修改或 tune_rules 的调整不应被 assign 缓存覆盖
        if not parent.rules:
            parent.rules = rules.normalize(rules_map.get(parent.node_id))
        for c in parent.children:
            raw = assignments.get(c.node_id)
            spec = raw.get("model") if isinstance(raw, dict) else raw
            if spec not in EXEC_SPECS:
                spec = HY_CHILD_MODEL   # 缺省用完整能力（发挥最大能力）
            if spec == "workbuddy_cli" and not store.get_config("workbuddy_cli_command", "").strip():
                spec = HY_CHILD_MODEL   # 无头入口未配置，不指派不可用后端
            c.model = spec
            if not c.rules:
                c.rules = rules.normalize(rules_map.get(c.node_id))
            result[c.node_id] = spec
        return result

    def decide_models_batch(self, parents: list[Node]) -> int:
        """批量指派规格：一次 API 调用处理所有父，缓存按父粒度共享。"""
        parents = [p for p in parents if p.children]
        if not parents:
            return 0
        sigs = {p.node_id: f"assign_rules:v2:{_subtree_signature(p)}" for p in parents}
        all_payload = {p.node_id: _cache_get(sigs[p.node_id], "assign") for p in parents}
        missing = [p for p in parents if all_payload[p.node_id] is None]
        if missing:
            batch = self._ask_assignments(missing, {p.node_id: sigs[p.node_id] for p in missing})
            for p in missing:
                # 每个父只取自己关心的节点，避免跨父互相覆盖
                own_ids = {p.node_id, *(c.node_id for c in p.children)}
                all_payload[p.node_id] = {
                    "assignments": {k: v for k, v in batch["assignments"].items() if k in own_ids},
                    "rules": {k: v for k, v in batch["rules"].items() if k in own_ids},
                }
                _cache_put(sigs[p.node_id], "assign", all_payload[p.node_id])
        total = 0
        for p in parents:
            payload = all_payload[p.node_id] or {}
            total += len(self._apply_assignments(p, payload.get("assignments", {}),
                                                 payload.get("rules", {})))
        return total

    def tune_rules(self, child: Node) -> str:
        """父模型优化【直接子节点】的规范（唯一决定权的延伸）。

        依据目标本质、父链规范、当前规范与最近执行结果做局部调整；
        不修改自身或其它层级，也不绕过 effective() 的父链合并。
        """
        parent = child.parent
        if parent is None:
            return f"{child.node_id} 是根节点，没有父模型可优化其规范"
        eff = [x["id"] for x in rules.effective(child)]
        goals = [g for g in child.goals.values() if not g.id.startswith("_")]
        evidence = "\n".join(
            f"- {g.intent[:80]} [{g.status}] "
            f"{g.result.split('[工具轨迹]')[0].replace(chr(10), ' ').strip()[:240] if g.result else ''}"
            for g in goals) or "（无目标）"
        try:
            import store
            les = store.lessons_for(child.node_id, limit=3)
            if les:
                evidence += "\n最近验收失败教训：\n" + "\n".join(
                    f"- {x['reason'][:160]}" for x in les)
        except Exception:
            pass
        system = (
            "你是模型树中的父模型，可以优化【直接子节点】的规范。\n"
            f"{rules.describe()}\n"
            "规范同时是权重、约束、技能、连接器与插件；带 tools 的规范会开启工具通道。\n"
            "依据目标本质、父链规范与最近执行结果做最小必要调整；"
            "冲突时以父链规范为准，必要时加入 inherit_parent。\n"
            "若结论或教训指出工具通道不足（如 run_command 未被规范开启、仅开放只读通道），"
            "必须用对应的 connect_* 规范补齐所需通道，并保留必要约束规范；"
            "这是规范缺口，不是目标缺口，不要靠改职责或派目标绕过。\n"
            "只输出 JSON：{\"rules\":[\"规范id\",...]}"
        )
        user = (f"父链规范：{eff}\n子节点当前规范：{child.rules}\n"
                f"当前已开启工具：{rules.resolve(child)[1]}\n"
                f"子节点目标与最近结果：\n{evidence}")
        raw = self.client.chat(system, user)
        try:
            ids = rules.normalize(json.loads(raw).get("rules", []))
        except json.JSONDecodeError:
            ids = []
        if not ids or ids == child.rules:
            return f"{child.node_id} 规范无需调整"
        old = child.rules
        child.rules = ids
        return f"父 {parent.node_id} 优化 {child.node_id} 规范：{old} → {ids}"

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
                all_goals.append({"node": c.node_id, "id": gid, "goal": g})

        system = (
            "你是模型树中的父模型，负责能力重排。"
            "下面有若干目标，当前挂在不同的子模型下。请根据目标的本质，"
            "把每个目标重新分配给最合适的子模型（子模型有："
            + "、".join(child_names)
            + "）。"
            "只输出 JSON，格式为："
            '{"assignments":{"目标id":"子模型名"}}'
        )
        user = "目标列表：\n" + "\n".join(f"{g['id']}@{g['node']}: {g['goal'].intent}" for g in all_goals)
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
            # 迁移原 Goal 对象，保留执行结果与验收状态
            self.nodes[target].goals[g["id"]] = g["goal"]
            result[target].append(g["goal"].intent)
        # 目标重心变了 → 父重新行使决定权
        self.decide_models(parent)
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
        # 收编新子 → 父重新行使决定权
        self.decide_models(new_parent)
        return True

    def prune(self, node_id: str, force: bool = False) -> str:
        """清理空节点（没有任何具体目标的节点）。

        人工创建/标记的节点（data["_manual"]）受保护，自主决策的 prune 不能清理；
        人工在画布上删除时传 force=True。父节点被清理时子节点变为游离根节点。
        """
        if node_id not in self.nodes:
            return f"节点 {node_id} 不存在"
        node = self.nodes[node_id]
        if node.data.get("_manual") and not force:
            return f"节点 {node_id} 由人工创建，不可自动清理"
        if any(not gid.startswith("_") for gid in node.goals):
            return f"{node_id} 仍有目标，不可清理"
        orphans = self.detach(node_id)
        if node.parent is not None and node in node.parent.children:
            node.parent.children.remove(node)
        for o in orphans:
            if o not in self.roots:
                self.roots.append(o)
        tail = f"，{len(orphans)} 个子节点变为游离" if orphans else ""
        return f"清理空节点 {node_id}{tail}"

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


# --- 人工修改树（不走模型裁决，由显式记录重放保证并发安全） --------------

def apply_tree_op(tree: Tree, op: dict) -> tuple[str, bool]:
    """在树对象上应用一条人工操作；返回 (描述, 是否成功)。

    供 Web 与决策步合并共用；失败时 ok=False，前端可据此报错、不写 tree_ops。
    """
    kind, nid = op.get("op", ""), op.get("node", "")

    def is_ancestor(candidate, node):
        cur = node.parent
        while cur is not None:
            if cur is candidate:
                return True
            cur = cur.parent
        return False

    if kind == "set_model":
        n = tree.nodes.get(nid)
        if n is None:
            return f"节点 {nid} 不存在", False
        n.model = op.get("value") or None
        return f"{nid} 规格 → {n.model or '未指派'}", True

    if kind == "set_title":
        n = tree.nodes.get(nid)
        if n is None:
            return f"节点 {nid} 不存在", False
        value = (op.get("value") or "").strip()
        if value:
            n.data["_title"] = value
        else:
            n.data.pop("_title", None)
        return f"{nid} 标题 → {value or '（默认 id）'}", True

    if kind == "set_brief":
        n = tree.nodes.get(nid)
        if n is None:
            return f"节点 {nid} 不存在", False
        value = (op.get("value") or "").strip()
        if value:
            n.data["_brief"] = value
        else:
            n.data.pop("_brief", None)
        return f"{nid} 职责说明 → {value or '（已清空）'}", True

    if kind == "set_goal":
        n = tree.nodes.get(nid)
        gid, value = op.get("gid", ""), (op.get("value") or "").strip()
        g = n.goals.get(gid) if n else None
        if g is None:
            return f"目标 {gid} 不存在", False
        if not value:
            return "目标内容不能为空", False
        g.intent = value
        return f"{gid} 目标已更新", True

    if kind == "add_goal":
        n = tree.nodes.get(nid)
        if n is None:
            return f"节点 {nid} 不存在", False
        intent = (op.get("value") or "").strip()
        if not intent:
            return "目标内容不能为空", False
        gid = (op.get("gid") or "").strip()
        if not gid:
            used = {int(g[1:]) for nd in tree.nodes.values() for g in nd.goals
                    if g.startswith("g") and g[1:].isdigit()}
            gid = f"g{max(used, default=-1) + 1}"
        if gid in n.goals or any(gid in nd.goals for nd in tree.nodes.values()):
            return f"目标 {gid} 已存在", False
        n.goals[gid] = Goal(id=gid, intent=intent, origin="requester", status="pending")
        return f"{nid} 新增目标 {gid}", True

    if kind == "create":
        if not nid or nid in tree.nodes:
            return f"节点 {nid} 已存在或 id 为空", False
        parent = tree.nodes.get(op.get("parent", ""))
        layer = op.get("layer")
        n = Node(nid, layer=int(layer) if layer is not None else
                 ((parent.layer + 1) if parent else 0))
        n.data["_manual"] = True
        tree.nodes[nid] = n
        if parent:
            n.parent = parent
            parent.children.append(n)
        else:
            tree.roots.append(n)
        return f"新建 {nid}", True

    if kind == "set_manual":
        n = tree.nodes.get(nid)
        if n is None:
            return f"节点 {nid} 不存在", False
        on = bool(op.get("value"))
        if on:
            n.data["_manual"] = True
        else:
            n.data.pop("_manual", None)
        return f"{nid} {'已保护（自主 prune 跳过）' if on else '已取消保护'}", True

    if kind in ("move", "detach"):
        n = tree.nodes.get(nid)
        if n is None:
            return f"节点 {nid} 不存在", False
        parent = tree.nodes.get(op.get("parent", "")) if kind == "move" else None
        if parent is n or (parent and is_ancestor(n, parent)):
            return "不能挂到自身或自己的后代下", False
        if n.parent is not None and n in n.parent.children:
            n.parent.children.remove(n)
        if n in tree.roots:
            tree.roots.remove(n)
        if parent:
            n.parent = parent
            parent.children.append(n)
            return f"{nid} → 挂到 {parent.node_id}", True
        n.parent = None
        tree.roots.append(n)
        return f"{nid} 变为游离根", True

    if kind == "prune":
        msg = tree.prune(nid, force=True)   # 人工删除可绕过自动 prune 保护
        return msg, "仍有目标" not in msg and "不存在" not in msg

    return f"未知操作 {kind}", False
