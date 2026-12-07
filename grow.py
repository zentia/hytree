"""
hytree 自主生长引擎（B）—— 树由模型持续多轮驱动，直到模型自己判断"树已合理"。

与"演示脚本"的区别：
- 不再按固定顺序触发，而是每轮把"树状态 + 生长目标 + 历史动作"交给模型，由模型决定下一步动作。
- 模型拥有明确的"生长目标"：让所有目标按本质特征正确归类、同类收敛到同一父模型、父抽象共性。
- 扩充动作集：plant（派生需求）/ merge（催生父）/ absorb（收编孤立节点到已有父）/ rebalance / stop。
- 模型自行判断何时 stop；系统只提供 max_ticks 上限防止失控。

"何时生长、往哪长"完全由模型决定 —— 这是"父模型抽象能力 = 大模型归纳"的完整落点。
"""

from __future__ import annotations

import json
from typing import Callable, Optional

from protocol import Goal
from core import Tree
from hunyuan import HunyuanClient


GROWTH_SYSTEM_PROMPT = (
    "你是模型树的自主生长控制器（相当于父模型的抽象/调度职责）。\n"
    "\n【生长目标】\n"
    "让所有目标按本质特征正确归类：同类目标应收敛到同一个父模型之下，"
    "父模型负责抽象出该类的共性；不应存在'明显同属一类却分散在不同游离节点'的情况；"
    "子模型承接的目标重心应与父模型的归类一致。\n"
    "\n【可选动作】只输出一个 JSON，不要输出其他文字：\n"
    '{"action":"plant","intent":"派生需求的目标描述","node":"挂到哪个节点"}\n'
    '{"action":"merge","node_a":"游离根节点A","node_b":"游离根节点B"}\n'
    '{"action":"absorb","node":"游离根节点","parent":"已有父节点"}\n'
    '{"action":"rebalance","parent":"父节点"}\n'
    '{"action":"stop"}\n'
    "\n【约束】\n"
    "- merge 只能用于两个'游离根节点'（没有父的节点）合并催生新父。\n"
    "- absorb 用于把一个游离节点收编进'已存在的父'（该父的归类与其目标本质相符时）。\n"
    "- rebalance 只在父下子模型目标重心明显漂移时执行。\n"
    "- plant 极少使用：仅在确有'现有目标无法覆盖、必须派生新需求'时才用，且只能挂到【子/叶子节点】，绝不挂到父节点。\n"
    "- 父节点只做抽象/归类，不承接具体执行目标。\n"
    "- 优先收敛：当同类目标已归于同一父、父已抽象出共性、无重心漂移时，应直接选 stop，不要为了'再优化一点'反复 rebalance/plant。\n"
    "- 不要重复执行历史里已做过的相同动作；重复动作视为无效，会浪费轮次。\n"
)


def render_state(tree: Tree) -> str:
    """把树状态（含父的抽象归类）序列化成给模型看的文本。"""
    lines = []
    for r in tree.roots:
        _render(lines, r, 0)
    return "\n".join(lines) if lines else "（空树）"


def _render(lines: list[str], node, depth: int):
    pad = "  " * depth
    role = "父" if node.layer > 0 else "子"
    goals = [g.intent for g in node.goals.values() if not g.id.startswith("_")]
    abs_ = node.data.get("_abstraction")
    category = f" 归类={abs_.category}" if abs_ else ""
    common = ""
    if abs_ and abs_.commonalities:
        common = " 共性=" + "；".join(str(c) for c in abs_.commonalities)[:120]
    spec = f" 规格={node.model}" if node.model else ""
    clearer = [g.clearer for g in node.goals.values() if g.clearer]
    refined = f" 反哺建议={clearer}" if clearer else ""
    lines.append(f"{pad}[{role}] {node.node_id}{spec} 目标={goals}{category}{common}{refined}")
    for c in node.children:
        _render(lines, c, depth + 1)


def apply_action(tree: Tree, action: dict) -> str:
    kind = action.get("action")

    if kind == "plant":
        intent = action.get("intent", "未命名目标")
        node = action.get("node") or f"N{len(tree.nodes)}"
        gid = f"g{len(tree.nodes)}"
        tree.plant_goal(Goal(id=gid, intent=intent, origin="model"), node_id=node)
        return f"派生需求 [{intent}] → 节点 {node}"

    if kind == "merge":
        a, b = action.get("node_a"), action.get("node_b")
        parent = None
        if a in tree.nodes and b in tree.nodes:
            parent = tree.discover_commonality(a, b)
        if parent:
            return f"发现共性 → 催生父 {parent.node_id}（归并 {a}/{b}）"
        return f"merge 无效：{a}/{b} 不存在、相同或已有父"

    if kind == "absorb":
        node, parent = action.get("node"), action.get("parent")
        if node in tree.nodes and parent in tree.nodes:
            ok = tree.attach(tree.nodes[node], tree.nodes[parent])
            if ok:
                if tree.nodes[node] in tree.roots:
                    tree.roots.remove(tree.nodes[node])
                return f"收编 {node} → 并入父 {parent}"
            return f"absorb 被父 {parent} 裁决拒绝，或层级不合法"
        return f"absorb 无效：{node} 或 {parent} 不存在"

    if kind == "rebalance":
        parent = action.get("parent")
        if parent in tree.nodes:
            tree.rebalance(tree.nodes[parent])
            return f"父 {parent} 执行能力重排"
        return f"rebalance 无效：父 {parent} 不存在"

    if kind == "stop":
        return "模型判断树已合理，停止生长"

    return f"未知动作 {kind}"


def grow(
    tree: Tree,
    max_ticks: int = 12,
    on_tick: Optional[Callable[[Tree], None]] = None,
    verbose: bool = True,
    run_id: Optional[str] = None,
) -> dict:
    """自治循环：模型持续决定下一步动作，直到自己选择 stop 或达到上限。

    P0 续跑层（承载基础设施，不改动模型自主决策逻辑）：
    - 复用 active run 或新建；tick 编号跨调用续接（last_tick+1）。
    - 每 tick 落一条 tick_log，下次续跑时恢复历史动作，避免重复。
    - stop / maxed / 解析失败时标记 run 结束。
    返回 {"run_id", "start_tick", "end_tick", "log", "status"}。
    """
    import store
    client: HunyuanClient = tree.client
    rid = run_id or store.get_active_run() or store.create_run()
    history_rows = store.get_run_history(rid, limit=8)
    start_tick = (history_rows[-1]["tick"] + 1) if history_rows else 1
    history = [f"tick {r['tick']}: {r['action']}" for r in history_rows]
    log: list[str] = []
    status = "maxed"
    end_tick = start_tick - 1

    if verbose:
        print(f"run_id={rid}  从 tick {start_tick} 开始（历史 {len(history_rows)} 条）"
              f"  抽象模型={client.model}")

    for offset in range(max_ticks):
        tick = start_tick + offset
        state = render_state(tree)
        hist = "\n".join(history[-6:]) if history else "（无）"
        user = (
            f"第 {tick} 轮。\n"
            f"【当前树状态】\n{state}\n\n"
            f"【最近历史动作】（不要重复）\n{hist}\n\n"
            f"请依据【生长目标】决定下一步动作。"
        )
        raw = client.chat(GROWTH_SYSTEM_PROMPT, user, temperature=0.3)
        try:
            start = raw.index("{")
            end = raw.rindex("}") + 1
            action = json.loads(raw[start:end])
        except (ValueError, json.JSONDecodeError):
            msg = f"模型输出无法解析，停止：{raw[:80]}"
            line = f"[tick {tick}] {msg}"
            log.append(line)
            store.append_tick(rid, tick, {}, msg)
            status = "aborted"
            end_tick = tick
            if verbose:
                print(line)
            break
        msg = apply_action(tree, action)
        line = f"[tick {tick}] {action.get('action')} → {msg}"
        log.append(line)
        history.append(f"tick {tick}: {action.get('action')} {action}")
        store.append_tick(rid, tick, action, msg)
        end_tick = tick
        if verbose:
            print(line)
        if on_tick:
            on_tick(tree)
        if action.get("action") == "stop":
            status = "stopped"
            break
    else:
        line = f"达到 max_ticks={max_ticks} 上限，停止（run 仍 active，可续跑）"
        log.append(line)
        if verbose:
            print(line)
        # maxed 不代表 run 结束，保持 active 以便下次续跑
        return {"run_id": rid, "start_tick": start_tick, "end_tick": end_tick,
                "log": log, "status": "active"}

    store.finish_run(rid, status)
    return {"run_id": rid, "start_tick": start_tick, "end_tick": end_tick,
            "log": log, "status": status}
