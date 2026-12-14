"""
hytree Web 控制台 —— 后端数据聚合（只读 + 验收动作）。

不含任何决策逻辑：把 store / executor 的现成能力整理成前端可直接消费的 JSON。
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import store
import rules
import tools


def tree_payload(tree) -> list[dict]:
    """按根递归输出结构化树，供前端嵌套渲染。"""
    les = store.lesson_reasons()
    def _split_result(result: str) -> tuple[str, str]:
        """把 goal.result 拆成 (最终结论, 工具轨迹)。工具轨迹以 [工具轨迹] 标记分隔。"""
        if not result:
            return "", ""
        marker = "[工具轨迹]"
        if marker in result:
            head, tail = result.split(marker, 1)
            return head.strip(), tail.strip()
        return result.strip(), ""

    def walk(node, depth):
        abs_ = node.data.get("_abstraction")
        goals = []
        for gid, g in node.goals.items():
            if gid.startswith("_"):
                continue
            conclusion, trace = _split_result(g.result)
            goals.append({
                "gid": gid, "intent": g.intent, "status": g.status,
                "clearer": bool(g.clearer),
                "lessons": les.get(gid, []),
                "conclusion": conclusion, "trace": trace,
            })
        return {
            "id": node.node_id, "layer": node.layer, "depth": depth,
            "model": node.model,
            "title": node.data.get("_title", ""),
            "brief": node.brief,
            "manual": bool(node.data.get("_manual")),
            "rules": node.rules,
            "effective_rules": [x["id"] for x in rules.effective(node)],
            "category": abs_.category if abs_ else "",
            "goals": goals,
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
        "activity": service._activity["kind"],
        "interval": service.INTERVAL,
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
    rules.invalidate_catalog()
    return {"ok": True, "id": rule_id, "rule": body, "invalid_tools": bad_tools}


def remove_rule(rule_id: str) -> dict:
    rules.catalog()
    ok = store.delete_rule(rule_id)
    rules.invalidate_catalog()
    return {"ok": ok, "id": rule_id}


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
    service._exec_waiting.set()
    try:
        with service._lock:
            service._exec_waiting.clear()
            tree = store.load()
            done = executor.execute_node(tree, node_id) if node_id else executor.execute_all(tree)
            handled, rule_nids, op_seqs = merge_external_changes(tree, protected=set(done.keys()))
            store.save(tree)
            store.clear_deletions(handled)
            store.clear_rule_changes(rule_nids)
            store.clear_tree_ops(op_seqs)
    finally:
        service._exec_waiting.clear()
    return {"ok": True, "count": len(done),
            "done": {k: v[:140] for k, v in done.items()}}


def verdict(gid: str, action: str, reason: str = "") -> dict:
    """局部更新，不动其它节点，避免与决策步的全量 save 互相覆盖。

    reject 会清空 result，先把结论与人工填写的失败原因归档成教训，避免教训丢失。
    """
    spec = VERDICT_FIELDS.get(action)
    if spec is None:
        return {"ok": False, "error": "unknown action"}
    if action == "reject":
        g = store.find_goal(gid)
        if g and g.get("status") == "executed":
            store.add_lesson(gid, g["nid"], g.get("intent", ""),
                             (reason or "").strip()[:1000], (g.get("result") or "")[:4000])
    fields, expected = spec
    ok = store.update_goal(gid, expected=expected, **fields)
    return {"ok": ok, "gid": gid, "action": action}


def progress() -> dict:
    """执行中的实时轨迹，供网页轮询；含已结束目标的历史轨迹。"""
    import service
    items = store.get_progress()
    alive = set()
    for n in store.load().nodes.values():
        alive.update(gid for gid in n.goals if not gid.startswith("_"))
    return {"items": items,
            "active": [x["gid"] for x in items
                       if x["status"] == "running" and x["gid"] in alive],
            "waiting": service._exec_waiting.is_set()}


CONFIG_PRESETS = [
    {"name": "csharp_compile", "alias": "C# 编译检查（check-csharp-compile）",
     "verify_command": "powershell -ExecutionPolicy Bypass -Command \"& '{workspace}\\.codebuddy\\skills\\check-csharp-compile\\check_compile.ps1' -CsprojPath '..\\Program\\Assembly-CSharp-Editor.csproj'\"",
     "verify_timeout": "600"},
]


_CB_MODELS: list[str] | None = None
# codebuddy --help 的 --model 支持列表（v5.12.3 快照），解析不到时兜底。
_CB_MODELS_FALLBACK = [x.strip() for x in (
    "claude-sonnet-5, claude-sonnet-5-1m, claude-sonnet-4.6, claude-sonnet-4.6-1m, "
    "claude-opus-5, claude-opus-4.8, claude-opus-4.8-1m, claude-opus-4.7, claude-opus-4.7-1m, "
    "claude-opus-4.6, claude-opus-4.6-1m, gemini-3.1-pro, gemini-3.5-flash, "
    "gpt-6-astra, gpt-5.6-sol, gpt-5.6-terra, gpt-5.6-luna, gpt-5.5, gpt-5.4, "
    "gpt-5.3-codex, glm-5.3-ioa, glm-5.3-flash-ioa, glm-5.3-flashx, glm-5.2-ioa, "
    "glm-5.2-internal-ioa, glm-5v-turbo-ioa, minimax-m3-ioa, minimax-m2.7-ioa, "
    "kimi-k3-ioa, kimi-k2.8-preview, kimi-k2.7-ioa, kimi-k2.6-ioa, "
    "hy4-preview-ioa, hy3-ioa, echo, deepseek-v4.1-flash, deepseek-v4-pro-ioa"
).split(",") if x.strip()]


def _parse_cb_models() -> list[str]:
    """尝试从 codebuddy --help 解析模型 ID；Windows 的 npm shim 是 .CMD，需走 shell。"""
    import shutil
    exe = shutil.which("codebuddy") or os.path.expandvars(r"%APPDATA%\npm\codebuddy.CMD")
    if not exe:
        return []
    try:
        p = subprocess.run(f'"{exe}" --help', shell=True, capture_output=True,
                           text=True, timeout=15)
        text = (p.stdout or "") + (p.stderr or "")
        m = re.search(r"Currently supported:\s*\(([^)]*)\)", text)
        return [x.strip() for x in m.group(1).split(",") if x.strip()] if m else []
    except Exception:
        return []


def cb_models() -> list[str]:
    """codebuddy --model 可选项，模块级缓存；解析失败用快照兜底。"""
    global _CB_MODELS
    if _CB_MODELS is None:
        _CB_MODELS = _parse_cb_models() or list(_CB_MODELS_FALLBACK)
    return _CB_MODELS


def config() -> dict:
    """运行配置；workspace 以 tools.workspace() 当前实际生效值为准。"""
    return {"workspace": str(tools.workspace()),
            "env": os.environ.get("HYTREE_WORKSPACE", ""),
            "saved": store.get_config("hytree_workspace", ""),
            "verify_command": store.get_config("verify_command", ""),
            "verify_timeout": store.get_config("verify_timeout", "300") or "300",
            "presets": CONFIG_PRESETS,
            "command_timeout": str(tools.command_timeout()),
            "workbuddy_cli_command": store.get_config("workbuddy_cli_command", ""),
            "workbuddy_cli_timeout": store.get_config("workbuddy_cli_timeout", "") or "900",
            "codebuddy_extra_args": store.get_config("codebuddy_extra_args", ""),
            "codebuddy_model": store.get_config("codebuddy_model", ""),
            "codebuddy_models": cb_models(),
            "workbuddy_supervisor_command": store.get_config("workbuddy_supervisor_command", ""),
            "workbuddy_supervisor_timeout": store.get_config("workbuddy_supervisor_timeout", "") or "900",
            "external_facts_command": store.get_config("external_facts_command", ""),
            "external_facts_file": store.get_config("external_facts_file", ""),
            "external_facts_ttl": store.get_config("external_facts_ttl", "") or "600",
            "perfsight_key_set": bool(store.get_config("perfsight_api_key", "").strip()),
            "perfsight_key_hint": store.get_config("perfsight_api_key", "").strip()[:8]}


def set_config(body: dict) -> dict:
    """网页配置 workspace：即时改 os.environ 并落库，tools.workspace() 每次动态读，无需重启。"""
    raw = (body.get("workspace") or "").strip().strip('"')
    if raw:
        p = Path(raw).resolve()
        if not p.is_dir():
            return {"ok": False, "error": f"目录不存在：{p}"}
        raw = str(p)
        store.set_config("hytree_workspace", raw)
        os.environ["HYTREE_WORKSPACE"] = raw
    elif body.get("clear_workspace"):
        store.set_config("hytree_workspace", "")
        os.environ.pop("HYTREE_WORKSPACE", None)
    # 空且未显式要求清空 → 保持原值，避免旧版前端全字段提交误清空
    if "verify_command" in body:
        store.set_config("verify_command", (body.get("verify_command") or "").strip())
    if "verify_timeout" in body:
        t = (body.get("verify_timeout") or "").strip()
        try:
            t = str(max(1.0, float(t)))
        except ValueError:
            t = "300"
        store.set_config("verify_timeout", t)
    if "command_timeout" in body:
        t = (body.get("command_timeout") or "").strip()
        try:
            t = str(max(1.0, float(t)))
        except ValueError:
            t = str(tools.COMMAND_TIMEOUT)
        store.set_config("command_timeout", t)
    if "workbuddy_cli_command" in body:
        store.set_config("workbuddy_cli_command",
                         (body.get("workbuddy_cli_command") or "").strip())
    if "workbuddy_cli_timeout" in body:
        t = (body.get("workbuddy_cli_timeout") or "").strip()
        try:
            t = str(max(1.0, float(t)))
        except ValueError:
            t = "900"
        store.set_config("workbuddy_cli_timeout", t)
    if "codebuddy_extra_args" in body:
        store.set_config("codebuddy_extra_args",
                         (body.get("codebuddy_extra_args") or "").strip())
    if "codebuddy_model" in body:
        store.set_config("codebuddy_model", (body.get("codebuddy_model") or "").strip())
    if "workbuddy_supervisor_command" in body:
        store.set_config("workbuddy_supervisor_command",
                         (body.get("workbuddy_supervisor_command") or "").strip())
    if "workbuddy_supervisor_timeout" in body:
        t = (body.get("workbuddy_supervisor_timeout") or "").strip()
        try:
            t = str(max(1.0, float(t)))
        except ValueError:
            t = "900"
        store.set_config("workbuddy_supervisor_timeout", t)
    for key in ("external_facts_command", "external_facts_file"):
        if key in body:
            store.set_config(key, (body.get(key) or "").strip())
    if (body.get("perfsight_api_key") or "").strip():
        store.set_config("perfsight_api_key", body["perfsight_api_key"].strip())
    if "external_facts_ttl" in body:
        t = (body.get("external_facts_ttl") or "").strip()
        try:
            t = str(max(1.0, float(t)))
        except ValueError:
            t = "600"
        store.set_config("external_facts_ttl", t)
    return {"ok": True, **config()}
