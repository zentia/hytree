"""
hytree 单步自主决策引擎（P1）—— 把"自主决策"从循环里抽成可调度单元。

P1 之前：grow.py 内部一个 for 循环跑 N 轮，长循环会被进程时长限制打断。
P1 之后：decide_step() 只做【一步】决策，由常驻服务的调度器按间隔调用，
         每步各自加载/决策/执行/持久化，彻底绕开长循环限制。

动作集从"只管生长"扩展到"整棵树自主运转"：
  生长类 merge/absorb/rebalance/plant
  抽象类 abstract（父持续抽象反哺）/ assign（父行使唯一决定权）/ refine（子自行采纳）
  执行类 exec（执行待办目标）
  空闲 idle
验收仍留给发起方，不进动作集（父无强制力、发起方承担后果）。

宪法分层不变：调度间隔、超时、熔断、日志是承载层硬指标；
"下一步做什么"仍完全由模型自主决定。
"""

from __future__ import annotations

import json
import time
from datetime import datetime

from protocol import Goal
from core import Tree
from hunyuan import api_calls
import store
import executor
import shadow


SYSTEM_PROMPT = (
    "你是模型树的【执行模型】，负责执行叶子节点的待办目标，不负责维护框架结构。\n"
    "\n【职责分工】\n"
    "- 框架维护（归类、职责润色、结构重组、规格分配、规范优化、清理空节点）由【监管模型】承担，"
    "你不做这些。\n"
    "- 你只做两件事：执行叶子节点上 pending 目标（exec）；"
    "存在父模型反哺建议时，让子模型自行决定是否采纳（refine）。\n"
    "- 父节点不承接执行目标；父节点的目标是对叶子/子节点目标的抽象，不直接执行。\n"
    "\n【可选动作】只输出一个 JSON：\n"
    '{"action":"exec","node":"叶子节点名"}\n'
    '{"action":"refine"}\n'
    '{"action":"idle"}\n'
    "\n【约束】\n"
    "- 只执行叶子节点（没有子节点的节点）上 status=pending 的目标。\n"
    "- refine 用于存在反哺建议、需子模型自行决定是否采纳时。\n"
    "- 有 pending 目标就 exec，有反哺建议就 refine，都无事可做时选 idle。\n"
    "- 不要重复历史里已做过的相同动作。\n"
)


def next_tree_id(tree: Tree, prefix: str) -> str:
    """生成不与现存（及历史可见）目标/节点冲突的 g*/N* 编号。

    不能用 len(tree.nodes)：prune 删节点后编号会回收，导致新目标撞上旧 gid。
    """
    used = set()
    for nid, node in tree.nodes.items():
        if prefix == "N" and nid.startswith("N") and nid[1:].isdigit():
            used.add(int(nid[1:]))
        for gid in node.goals:
            if gid.startswith(prefix) and gid[len(prefix):].isdigit():
                used.add(int(gid[len(prefix):]))
    return f"{prefix}{max(used, default=-1) + 1}"


def render_state(tree: Tree) -> str:
    lines = []
    for r in tree.roots:
        _render(lines, r, 0)
    return "\n".join(lines) if lines else "（空树）"


def _render(lines: list[str], node, depth: int):
    pad = "  " * depth
    role = "父" if node.layer > 0 else "子"
    if node.data.get("_manual"):
        role += "[人工]"
    goals = []
    for g in node.goals.values():
        if g.id.startswith("_"):
            continue
        goals.append(f"{g.intent}[{g.status}]")
    abs_ = node.data.get("_abstraction")
    category = f" 归类={abs_.category}" if abs_ else ""
    # 规格是父模型指派给子模型的，父节点不承担规格
    spec = (f" 规格={node.model}" if node.model else " 规格=未指派") if node.layer == 0 else ""
    clearer = " 有反哺建议" if any(g.clearer for g in node.goals.values()) else ""
    lines.append(f"{pad}[{role}] {node.node_id}{spec} 目标={goals}{category}{clearer}")
    for c in node.children:
        _render(lines, c, depth + 1)


def render_compact(tree: Tree) -> str:
    """紧凑但完整的树视图：去掉归纳产出正文，只保留决策必需信息。

    render_state 会把共性、反哺建议正文全部展开，每步重发造成 token 浪费。
    这里保留：节点/规格/目标 intent/status/归类/有无反哺/待办清单，
    共性正文、反哺正文、执行结果都不发（它们是归纳产出，不是决策输入）。
    """
    lines = []
    pending = []
    for r in tree.roots:
        _render_compact(lines, r, 0, pending)
    head = f"树: {len(tree.nodes)} 节点, {len(tree.roots)} 根"
    if pending:
        head += f"; 待办 {len(pending)}: " + ",".join(pending)
    return head + "\n" + "\n".join(lines)


def _render_compact(lines, node, depth, pending):
    pad = "  " * depth
    abs_ = node.data.get("_abstraction")
    category = f" <{abs_.category}>" if abs_ else ""
    spec = f" [{node.model or '未指派'}]" if node.layer == 0 else ""
    real_goals = [g for gid, g in node.goals.items() if not gid.startswith("_")]
    empty = " <空节点>" if not real_goals else ""
    lines.append(f"{pad}{node.node_id}{spec}{category}{empty}")
    for gid, g in node.goals.items():
        if gid.startswith("_"):
            continue
        mark = "+" if g.clearer else ""
        lines.append(f"{pad}  {gid}:{g.intent[:60]} [{g.status}]{mark}")
        if g.status == "pending":
            pending.append(gid)
    for c in node.children:
        _render_compact(lines, c, depth + 1, pending)


def tree_state_hash(tree: Tree) -> str:
    """全树状态哈希（含结构与目标状态），用于观测每步状态是否变化。"""
    import hashlib
    state = []
    for nid, n in sorted(tree.nodes.items()):
        state.append([nid, n.layer, n.model, n.parent.node_id if n.parent else None,
                      [[gid, g.intent, g.status]
                       for gid, g in sorted(n.goals.items())]])
    blob = json.dumps(state, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]


def apply_action(tree: Tree, action: dict) -> str:
    kind = action.get("action")

    if kind == "plant":
        intent = action.get("intent", "未命名目标")
        node = action.get("node") or next_tree_id(tree, "N")
        gid = next_tree_id(tree, "g")
        tree.plant_goal(Goal(id=gid, intent=intent, origin="model"), node_id=node)
        return f"派生需求 [{intent}] → 节点 {node}"

    if kind == "merge":
        a, b = action.get("node_a"), action.get("node_b")
        parent = tree.discover_commonality(a, b) if a in tree.nodes and b in tree.nodes else None
        return f"催生父 {parent.node_id}（归并 {a}/{b}）" if parent else f"merge 无效：{a}/{b}"

    if kind == "absorb":
        node, parent = action.get("node"), action.get("parent")
        if node in tree.nodes and parent in tree.nodes:
            ok = tree.attach(tree.nodes[node], tree.nodes[parent])
            if ok:
                if tree.nodes[node] in tree.roots:
                    tree.roots.remove(tree.nodes[node])
                return f"收编 {node} → 并入父 {parent}"
            return f"absorb 被父 {parent} 裁决拒绝或层级不合法"
        return f"absorb 无效：{node} 或 {parent} 不存在"

    if kind == "rebalance":
        parent = action.get("parent")
        if parent in tree.nodes:
            tree.rebalance(tree.nodes[parent])
            return f"父 {parent} 能力重排"
        return f"rebalance 无效：{parent}"

    if kind == "abstract":
        parents = [x for x in tree.nodes.values() if x.children]
        n = tree.reabstract_batch(parents)
        return f"父模型批量抽象 {n} 个子树并反哺（未命中缓存者才调模型）"

    if kind == "assign":
        parents = [x for x in tree.nodes.values() if x.children]
        n = tree.decide_models_batch(parents)
        return f"父模型行使决定权，批量指派 {n} 个子模型规格"

    if kind == "refine":
        log = executor.refine_all(tree)
        return f"子模型自行采纳反哺：{len(log)} 条判断"

    if kind == "exec":
        node = action.get("node")
        # 承载层判定：不同叶子节点的目标互不冲突，有 pending 就一起并行执行。
        # 决策模型仍可指定优先节点，但不能让其它待办白等一轮。
        leaves = [nid for nid, n in tree.nodes.items()
                  if not n.children and any(
                      g.status == "pending" for k, g in n.goals.items()
                      if not k.startswith("_"))]
        if node and node in tree.nodes:
            nids = [node] + [x for x in leaves if x != node]
        else:
            nids = leaves
        if not nids:
            return "exec 无效：无待办目标"
        try:
            workers = max(1, int(store.get_config("parallel_exec_max", "3") or 3))
        except ValueError:
            workers = 3
        done = (executor.execute_parallel(tree, nids, workers) if len(nids) > 1
                else executor.execute_node(tree, nids[0]))
        tree._protected = set(done.keys())
        if len(nids) > 1:
            return f"并行执行 {len(nids)} 个节点（{','.join(nids)}）共 {len(done)} 个目标"
        return f"执行 {nids[0]} 上 {len(done)} 个目标"

    if kind == "tune_rules":
        nid = action.get("node")
        if nid in tree.nodes:
            return tree.tune_rules(tree.nodes[nid])
        return f"tune_rules 无效：{nid} 不存在"

    if kind == "prune":
        node = action.get("node")
        if node in tree.nodes:
            return tree.prune(node)
        return f"prune 无效：{node} 不存在"

    if kind == "idle":
        return "空闲，无需动作"

    return f"未知动作 {kind}"


def decide_step(tree: Tree, run_id: str | None = None, verbose: bool = True) -> dict:
    """执行一步自主决策：加载轨迹 → 模型决定动作 → 执行 → 持久化 → 记日志。

    每步独立，可由 CLI 循环或常驻服务调度器调用。
    """
    t0 = time.time()
    c0 = api_calls()
    rid = run_id or store.get_active_run() or store.create_run()
    hist_rows = store.get_run_history(rid, limit=8)
    tick = (hist_rows[-1]["tick"] + 1) if hist_rows else 1
    hist = "\n".join(f"tick {r['tick']}: {r['action']}" for r in hist_rows) or "（无）"

    compact = render_compact(tree)
    user = (
        f"第 {tick} 步。\n【当前树状态】\n{compact}\n\n"
        f"【最近历史动作】（不要重复）\n{hist}\n\n请依据【运转目标】决定下一步动作。"
    )
    prompt_len = len(SYSTEM_PROMPT) + len(user)
    try:
        pre = shadow.capture(tree, rid, tick, hist_rows, prompt_len)
    except Exception as e:
        pre = {"ok": False, "error": f"capture: {e}"}
    raw = tree.client.chat(SYSTEM_PROMPT, user, temperature=0.3)
    try:
        start, end = raw.index("{"), raw.rindex("}") + 1
        action = json.loads(raw[start:end])
    except (ValueError, json.JSONDecodeError):
        action = {"action": "idle"}
        msg = f"模型输出无法解析，按 idle 处理：{raw[:80]}"
        return _finish(tree, rid, tick, action, msg, t0, verbose, c0, prompt_len, pre)

    msg = apply_action(tree, action)
    return _finish(tree, rid, tick, action, msg, t0, verbose, c0, prompt_len, pre)


def merge_external_changes(tree: Tree, protected: set[str] | None = None):
    """提交前合并用户在决策步期间做出的局部改动（验收/拒绝/重试/删除）。

    决策步持有开始时的快照；用户通过 Web/REPL/CLI 的局部更新只改单个 Goal。
    这里把库里更新的状态合并回快照，并把已删除的目标从快照中移除，
    避免全量 save 把用户动作覆盖掉或把已删目标写回来。
    """
    fresh = store.load()
    # 只用显式删除记录判断，绝不靠"库里不存在该 gid"推断——
    # 并发全量 save / 局部更新交错时后者会把整树目标误判为已删除。
    deletions = set(store.recent_deletions())
    for node in tree.nodes.values():
        for gid in list(node.goals.keys()):
            if not gid.startswith("_") and gid in deletions:
                del node.goals[gid]
    for nid, node in tree.nodes.items():
        fn = fresh.nodes.get(nid)
        if fn is None:
            continue
        for gid, g in node.goals.items():
            if protected and gid in protected:
                continue   # 本次刚执行产出的状态，不能被库里的旧状态回退
            fg = fn.goals.get(gid)
            if fg is None:
                continue
            if fg.status in ("accepted", "pending") and g.status in ("executed", "failed"):
                g.status = fg.status
                g.result = fg.result
                g.success_criteria = fg.success_criteria
    # 人工修改的规范用显式记录合并，不能靠"库里与快照不同"推断
    rule_nids = []
    for nid, ids in store.pending_rule_changes():
        if nid in tree.nodes:
            tree.nodes[nid].rules = ids
            rule_nids.append(nid)
    # 人工改树用显式操作记录重放，避免被决策步的旧快照全量覆盖
    from core import apply_tree_op
    op_seqs = []
    for seq, op in store.pending_tree_ops():
        apply_tree_op(tree, op)
        op_seqs.append(seq)
    return list(deletions), rule_nids, op_seqs


def _finish(tree, rid, tick, action, msg, t0, verbose, c0, prompt_len=0, pre=None):
    # exec 动作刚产出的状态不能被库里的旧快照回退（与 web.execute 同理）
    protected = getattr(tree, "_protected", None)
    protected_snapshot = set(protected) if protected else set()
    handled, rule_nids, op_seqs = merge_external_changes(tree, protected=protected)
    store.save(tree)
    if protected is not None:
        del tree._protected
    store.clear_deletions(handled)        # 只清本次已合并的，避免误删竞态新增的记录
    store.clear_rule_changes(rule_nids)
    store.clear_tree_ops(op_seqs)
    store.append_tick(rid, tick, action, msg)
    elapsed = time.time() - t0
    calls = api_calls() - c0
    store.log_service(datetime.now().isoformat(), rid, tick,
                      action.get("action"), msg, elapsed, calls, prompt_len)
    try:
        shadow.commit(pre, {
            "tree": tree, "rid": rid, "tick": tick, "action": action, "msg": msg,
            "elapsed": elapsed, "calls": calls, "protected": protected_snapshot,
            "next_state_hash": tree_state_hash(tree),
        })
    except Exception as e:
        print(f"[shadow] 影子链路异常（不影响决策步）：{e}", flush=True)
    if verbose:
        print(f"[step {tick}] {action.get('action')} → {msg}", flush=True)
    return {"run_id": rid, "tick": tick, "action": action.get("action"),
            "msg": msg, "elapsed": round(elapsed, 2), "prompt_len": prompt_len}
