"""
hytree Web 控制台 —— 后端数据聚合（只读 + 验收动作）。

不含任何决策逻辑：把 store / executor 的现成能力整理成前端可直接消费的 JSON。
"""

from __future__ import annotations

import store
import rules


def tree_payload(tree) -> list[dict]:
    """按根递归输出结构化树，供前端嵌套渲染。"""
    def walk(node, depth):
        abs_ = node.data.get("_abstraction")
        return {
            "id": node.node_id, "layer": node.layer, "depth": depth,
            "model": node.model,
            "title": node.data.get("_title", ""),
            "manual": bool(node.data.get("_manual")),
            "rules": node.rules,
            "effective_rules": [x["id"] for x in rules.effective(node)],
            "category": abs_.category if abs_ else "",
            "goals": [{"gid": gid, "intent": g.intent, "status": g.status,
                       "clearer": bool(g.clearer)}
                      for gid, g in node.goals.items() if not gid.startswith("_")],
            "children": [walk(c, depth + 1) for c in node.children],
        }
    return [walk(r, 0) for r in tree.roots]


def overview(tree, service) -> dict:
    nodes = len(tree.nodes)
    parents = sum(1 for n in tree.nodes.values() if n.children)
    pending = executed = failed = accepted = 0
    for n in tree.nodes.values():
        for gid, g in n.goals.items():
            if gid.startswith("_"):
                continue
            if g.status == "pending":
                pending += 1
            elif g.status == "executed":
                executed += 1
            elif g.status == "failed":
                failed += 1
            elif g.status == "accepted":
                accepted += 1
    return {
        "running": service._running.is_set(),
        "paused": service._paused.is_set(),
        "busy": service._busy.is_set(),
        "interval": service.INTERVAL,
        "pending_events": len(service._events),
        "budget": {"limit": service.DAILY_LIMIT,
                   "today": store.today_api_calls(),
                   "halted": service._budget_halted.is_set()},
        "stats": store.service_stats(),
        "counts": {"nodes": nodes, "parents": parents, "pending": pending,
                   "executed": executed, "failed": failed, "accepted": accepted},
        "tree": tree_payload(tree),
    }


def results_payload(tree) -> dict:
    waiting, failed = [], []
    accepted = 0
    for nid, node in tree.nodes.items():
        for gid, g in node.goals.items():
            if gid.startswith("_"):
                continue
            item = {"gid": gid, "nid": nid, "intent": g.intent,
                    "criteria": len(g.success_criteria),
                    "preview": g.result.split("[工具轨迹]")[0].strip()
                               .replace("\n", " ")[:220],
                    "result": g.result}
            if g.status == "executed":
                waiting.append(item)
            elif g.status == "failed":
                failed.append(item)
            elif g.status == "accepted":
                accepted += 1
    return {"waiting": waiting, "failed": failed, "accepted": accepted}


VERDICT_FIELDS = {
    "accept": ({"status": "accepted"}, {"executed"}),
    "reject": ({"status": "pending", "result": "", "success_criteria": []}, {"executed"}),
    "retry": ({"status": "pending", "result": "", "success_criteria": []}, {"failed"}),
}


def all_goals(tree=None) -> list[dict]:
    """全量目标清单（含 pending / accepted），供控制台管理与删除。"""
    t = tree if tree is not None else store.load()
    out = []
    for nid, node in t.nodes.items():
        for gid, g in node.goals.items():
            if gid.startswith("_"):
                continue
            out.append({"gid": gid, "nid": nid, "intent": g.intent, "status": g.status})
    return out


def catalog() -> dict:
    tree = store.load()
    detail = {}
    for nid, node in tree.nodes.items():
        eff = rules.effective(node)
        eff_ids = [x["id"] for x in eff]
        resolved = rules.resolve(node)
        tools, plugins = resolved[1], resolved[2]
        detail[nid] = {
            "own": node.rules,
            "inherited": [x for x in eff_ids if x not in node.rules],
            "effective": eff_ids,
            "weights": {x["id"]: x["weight"] for x in eff},
            "tools": tools,
            "plugins": plugins,
            "parent": node.parent.node_id if node.parent else "",
        }
    return {"rules": [dict(v, id=k) for k, v in rules.catalog().items()],
            "known_tools": rules.ALL_TOOLS,
            "nodes": {nid: n.rules for nid, n in tree.nodes.items()},
            "node_detail": detail}


def tree_edit(op: dict) -> dict:
    """人工修改模型树：局部 mutate 落库，并写显式记录供决策步重放。"""
    import core
    from decide import next_tree_id
    if op.get("op") == "create" and not op.get("node"):
        op = dict(op, node=next_tree_id(store.load(), "N"))
    out = [("", False)]
    store.mutate(lambda t: out.__setitem__(0, core.apply_tree_op(t, op)))
    msg, ok = out[0]
    if ok:
        store.add_tree_op(op)
    return {"ok": ok, "op": op, "msg": msg}


def define_rule(rule_id: str, fields: dict) -> dict:
    """人工定义/修改规范条目本身，落 SQLite。工具名只认已有实现。"""
    if not rule_id:
        return {"ok": False, "error": "missing id"}
    rules.catalog()   # 先确保内置种子已回填，避免自定义条目抢先让表非空
    ok_tools, bad_tools = rules.filter_tools(fields.get("tools", []))
    body = {"weight": fields.get("weight", 0.5), "text": fields.get("text", ""),
            "hint": fields.get("hint", ""), "tools": ok_tools,
            "plugin": fields.get("plugin", ""), "alias": fields.get("alias", "")}
    store.upsert_rule(rule_id, body)
    return {"ok": True, "id": rule_id, "rule": body, "invalid_tools": bad_tools}


def remove_rule(rule_id: str) -> dict:
    rules.catalog()
    return {"ok": store.delete_rule(rule_id), "id": rule_id}


def set_rules(nid: str, ids) -> dict:
    """人工修改节点规范；非法 id 直接丢弃，不落库。"""
    clean = rules.normalize(ids)
    ok = store.set_node_rules(nid, clean)
    return {"ok": ok, "node": nid, "rules": clean}


def delete(gid: str) -> dict:
    return {"ok": store.delete_goal(gid), "gid": gid}


def execute(node_id: str = "") -> dict:
    """立即执行目标；与决策步共用锁，提交前合并用户局部改动。"""
    import service
    import executor
    from decide import merge_external_changes
    with service._lock:
        tree = store.load()
        done = executor.execute_node(tree, node_id) if node_id else executor.execute_all(tree)
        handled, rule_nids, op_seqs = merge_external_changes(tree, protected=set(done.keys()))
        store.save(tree)
        store.clear_deletions(handled)
        store.clear_rule_changes(rule_nids)
        store.clear_tree_ops(op_seqs)
    return {"ok": True, "count": len(done),
            "done": {k: v[:140] for k, v in done.items()}}


def verdict(gid: str, action: str) -> dict:
    """局部更新，不动其它节点，避免与决策步的全量 save 互相覆盖。"""
    spec = VERDICT_FIELDS.get(action)
    if spec is None:
        return {"ok": False, "error": "unknown action"}
    fields, expected = spec
    ok = store.update_goal(gid, expected=expected, **fields)
    return {"ok": ok, "gid": gid, "action": action}
