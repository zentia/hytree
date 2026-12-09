"""
决策步影子采集（承载层，只读采集 + 落轨迹，不改变决策行为）。

契约：doc/决策模型设计.md §3 State / §4 ActionSet / §7.1 轨迹样本 / §9.1 调用时序。
边界：不调模型、不生成动作、不做否决、不写树、不触发工具探测；
      候选集仅作记录，实际动作仍由 decide_step 的原路径决定。
      采集与落盘全部异常自吞，影子链路失败不影响决策步与调度闭环。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import time
from datetime import datetime

import store

STATE_SCHEMA_VERSION = "state_v1_shadow"
FEATURE_SET_VERSION = "shadow_v1"
ACTION_SET_VERSION = "action_set_v1"
MODEL_VERSION = "hy4_flash_legacy"
HORIZON_S = 1800
MAX_CANDIDATES = 32
SEMANTIC_FAIL_MARKS = [
    "未落地", "未改动", "未执行任何", "工具被拒", "权限拒绝", "超时",
    "编译错误", "执行失败", "无法完成", "验收兜底", "无写入改动",
]
MISSING_FIELDS = [
    "goal_intent_emb_ref", "verify_last_pass", "selfcheck_hit",
    "action_outcome", "running_elapsed_s", "running_steps", "timeout_ratio",
    "direct_exec_count", "channel_status", "goal_intent_text",
]


def digest(obj) -> str:
    blob = json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def ro_conn():
    return sqlite3.connect(store.DB_PATH.resolve().as_uri() + "?mode=ro", uri=True)


def _db_snapshot() -> tuple[dict, dict, dict]:
    conn = ro_conn()
    try:
        prog = {g: {"started": s, "status": st} for g, s, st in
                conn.execute("SELECT gid, started, status FROM exec_progress")}
        lessons = {g: n for g, n in
                   conn.execute("SELECT gid, COUNT(*) FROM goal_lessons GROUP BY gid")}
        cfg = {k: v for k, v in conn.execute("SELECT key, value FROM config")}
        return prog, lessons, cfg
    finally:
        conn.close()


def _recent_steps(rid) -> tuple[list[str], list[float], list[int]]:
    conn = ro_conn()
    try:
        rows = conn.execute(
            "SELECT action, elapsed, api_calls FROM service_log "
            "WHERE run_id=? AND tick IS NOT NULL AND action NOT LIKE 'supervise:%' "
            "ORDER BY id DESC LIMIT 8", (rid,)).fetchall()[::-1]
    finally:
        conn.close()
    return ([str(a) for a, _, _ in rows],
            [round(e or 0, 2) for _, e, _ in rows],
            [int(c or 0) for _, _, c in rows])


def _action_name(raw) -> str:
    try:
        return json.loads(raw).get("action", str(raw))
    except (ValueError, TypeError):
        return str(raw)


def _runtime() -> dict:
    svc = sys.modules.get("service")
    def get(name, default=None):
        return getattr(svc, name, default) if svc else default
    limit = int(os.environ.get("HYTREE_DAILY_CALL_LIMIT", "5000"))
    return {
        "activity": (get("_activity") or {}).get("kind"),
        "busy": bool(get("_busy").is_set()) if get("_busy") is not None else None,
        "paused": bool(get("_paused").is_set()) if get("_paused") is not None else None,
        "steps_skipped": (get("_steps") or {}).get("skipped"),
        "decide_failures": (get("_decide_failures") or {}).get("n"),
        "budget_limit": limit,
        "budget_halted": bool(get("_budget_halted").is_set())
                         if get("_budget_halted") is not None else None,
    }


def _state(tree, rid, tick, hist_rows, prompt_len, runtime) -> dict:
    prog, lessons, cfg = _db_snapshot()
    _, recent_elapsed, recent_calls = _recent_steps(rid)
    pending, pending_by_node, goals = [], {}, {}
    for nid, n in sorted(tree.nodes.items()):
        for gid, g in sorted(n.goals.items()):
            if gid.startswith("_"):
                continue
            p = prog.get(gid, {})
            age = None
            if p.get("started"):
                try:
                    age = round(time.time() - datetime.fromisoformat(
                        p["started"].replace(" ", "T")[:26]).timestamp())
                except (ValueError, TypeError):
                    age = None
            goals[gid] = {
                "goal_status": g.status, "goal_origin": g.origin,
                "goal_scope_len": len(g.scope or []),
                "goal_achieved": g.achieved,
                "goal_age_s": age,
                "goal_retry_count": lessons.get(gid, 0),
                "criteria_count": len(g.success_criteria or []),
            }
            if g.status == "pending":
                pending.append(gid)
                pending_by_node[nid] = pending_by_node.get(nid, 0) + 1
    depth = 0
    for r in tree.roots:
        stack = [(r, 1)]
        while stack:
            n, d = stack.pop()
            depth = max(depth, d)
            stack.extend((c, d + 1) for c in n.children)
    try:
        import alerts
        alert_codes = [a.get("code") for a in alerts.active()]
    except Exception:
        alert_codes = []
    return {
        "tick": tick,
        "node_count": len(tree.nodes),
        "root_count": len(tree.roots),
        "leaf_count": sum(1 for n in tree.nodes.values() if not n.children),
        "depth_max": depth,
        "pending_gids": sorted(pending),
        "pending_by_node": pending_by_node,
        "goals": goals,
        "verify_configured": bool(cfg.get("verify_command")),
        "criteria_count": sum(v["criteria_count"] for v in goals.values()),
        "recent_actions": [_action_name(r["action"]) for r in hist_rows][-8:],
        "recent_elapsed_s": recent_elapsed,
        "recent_api_calls": recent_calls,
        "activity": runtime["activity"],
        "busy": runtime["busy"],
        "paused": runtime["paused"],
        "steps_skipped": runtime["steps_skipped"],
        "decide_failures": runtime["decide_failures"],
        "today_calls": store.today_api_calls(),
        "budget_limit": runtime["budget_limit"],
        "budget_halted": runtime["budget_halted"],
        "alerts_active": alert_codes,
        "prompt_len": prompt_len,
        "state_schema_version": STATE_SCHEMA_VERSION,
        "feature_set_version": FEATURE_SET_VERSION,
        "missing_mask": MISSING_FIELDS,
    }


def _action_set(tree, runtime) -> list[dict]:
    cands = []
    leaves = [nid for nid, n in sorted(tree.nodes.items()) if not n.children
              and any(g.status == "pending" for gid, g in n.goals.items()
                      if not gid.startswith("_"))]
    for nid in leaves:
        cands.append({"kind": "exec", "params": {"node": nid}})
    pending = sum(1 for n in tree.nodes.values() for gid, g in n.goals.items()
                  if not gid.startswith("_") and g.status == "pending")
    if pending >= 2:
        cands.append({"kind": "exec_all", "params": {}})
    if any(g.clearer for n in tree.nodes.values()
           for gid, g in n.goals.items() if not gid.startswith("_")):
        cands.append({"kind": "refine", "params": {}})
    cands = cands[:MAX_CANDIDATES - 1]
    cands.append({"kind": "idle", "params": {}})
    blocked = bool(runtime["budget_halted"] or runtime["paused"])
    out = []
    for i, c in enumerate(cands):
        out.append({"id": f"a_{i}", "kind": c["kind"], "params": c["params"],
                    "masked": blocked and c["kind"] != "idle"})
    return out


def resolve(cands: list[dict], action: dict) -> tuple[str, bool]:
    kind, node = action.get("action"), action.get("node")
    target = "exec_all" if kind == "exec" and not node else kind
    for c in cands:
        if c["kind"] != target:
            continue
        if target == "exec" and node and c["params"].get("node") != node:
            continue
        return c["id"], True
    return str(kind), False


def capture(tree, rid, tick, hist_rows, prompt_len) -> dict:
    try:
        runtime = _runtime()
        state = _state(tree, rid, tick, hist_rows, prompt_len, runtime)
        cands = _action_set(tree, runtime)
        return {
            "ok": True, "ts": datetime.now().isoformat(), "run_id": rid, "tick": tick,
            "state": state, "action_set": cands,
            "action_set_hash": digest([ACTION_SET_VERSION,
                                       [[c["kind"], c["params"]] for c in cands]]),
            "alert_codes": state["alerts_active"],
        }
    except Exception as e:
        return {"ok": False, "error": f"capture: {e}"}


def _outcome(tree, protected, msg, elapsed, calls, alert_codes, pre_ts) -> dict:
    gids = set(protected or [])
    scope = []
    for n in tree.nodes.values():
        for gid, g in n.goals.items():
            if gid in gids:
                scope.append({"gid": gid, "achieved": g.achieved,
                              "achieved_by": g.achieved_by, "status_after": g.status})
    achieved, achieved_by = "", ""
    for rank in ("failed", "verified", "unverified"):
        hit = next((s for s in scope if s["achieved"] == rank), None)
        if hit:
            achieved, achieved_by = rank, hit["achieved_by"]
            break
    conn = ro_conn()
    try:
        lesson_codes = [r[0][:120] for r in conn.execute(
            "SELECT reason FROM goal_lessons WHERE ts >= ? ORDER BY ts LIMIT 20",
            (pre_ts,))]
    finally:
        conn.close()
    return {
        "achieved": achieved or "unverified",
        "achieved_by": achieved_by,
        "status_after": scope[0]["status_after"] if scope else "",
        "elapsed_s": round(elapsed, 2),
        "api_calls": calls,
        "lesson_codes": lesson_codes,
        "alert_codes": alert_codes,
        "selfcheck_hit": next((m for m in SEMANTIC_FAIL_MARKS if m in (msg or "")), ""),
        "attribution": "adjudicate_step_scope" if achieved else "pending",
        "scope_gids": sorted(gids),
    }


def commit(pre: dict, ctx: dict) -> dict | None:
    if not pre or not pre.get("ok"):
        print(f"[shadow] 采集跳过：{pre.get('error', 'no pre-state')}", flush=True)
        return None
    try:
        action = ctx["action"]
        chosen_id, in_set = resolve(pre["action_set"], action)
        trace = {
            "schema": "hytree.decide_trace.v1_shadow",
            "trace_id": f"{ctx['rid']}:{ctx['tick']}",
            "ts": pre["ts"],
            "run_id": ctx["rid"],
            "tick": ctx["tick"],
            "state": pre["state"],
            "state_schema_version": STATE_SCHEMA_VERSION,
            "feature_set_version": FEATURE_SET_VERSION,
            "action_set": pre["action_set"],
            "action_set_version": ACTION_SET_VERSION,
            "action_set_hash": pre["action_set_hash"],
            "action_set_source": "shadow_capture",
            "chosen_action": action,
            "chosen_action_id": chosen_id,
            "chosen_in_action_set": in_set,
            "chosen_source": "model" if in_set else "model_out_of_set",
            "model_version": MODEL_VERSION,
            "next_state_hash": ctx["next_state_hash"],
            "outcome": _outcome(ctx["tree"], ctx["protected"], ctx["msg"],
                                ctx["elapsed"], ctx["calls"],
                                pre["alert_codes"], pre["ts"]),
            "horizon_s": HORIZON_S,
            "split_tag": "",
        }
        store.append_decide_trace(trace)
        return trace
    except Exception as e:
        print(f"[shadow] 轨迹落盘失败（不影响决策步）：{e}", flush=True)
        return None
