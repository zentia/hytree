"""
hytree 决策步级轨迹导出 v0（只读，不写库、不调模型、不触发执行后端）。

用法：python scripts/export_decide_traces.py [--source log|shadow] [--db PATH] [--out PATH]

契约：样本形状对齐 doc/决策模型设计.md §7.1，清洗口径 §7.2，按时间切片 §7.3。
来源：log    = 从 service_log 重建的 v0 代理态（不产生 verified 正标签）；
      shadow = decide._finish 影子采集写入 decide_trace 的真实 State/ActionSet/逐步判据。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = "hytree.decide_trace.v0"
STATE_SCHEMA_VERSION = "reconstructed_v0"
FEATURE_SET_VERSION = "decide_proxy_v0"
ACTION_SET_VERSION = "vocab_v0"
METRIC_SPEC_VERSION = "ab_replay_v0"
ACTION_VOCAB = sorted([
    "plant", "merge", "absorb", "rebalance", "abstract", "assign",
    "refine", "exec", "exec_all", "tune_rules", "prune", "idle",
])
ACTION_SET_HASH = hashlib.sha256(
    json.dumps([ACTION_SET_VERSION, ACTION_VOCAB], ensure_ascii=False,
               separators=(",", ":")).encode("utf-8")).hexdigest()[:16]
MISSING_FIELDS = [
    "tree.node_count", "tree.root_count", "tree.leaf_count", "tree.depth_max",
    "tree.pending_gids", "tree.pending_by_node", "tree.goal_intent_emb_ref",
    "goal.goal_status", "goal.goal_origin", "goal.goal_age_s", "goal.goal_retry_count",
    "criteria.verify_configured", "criteria.verify_last_pass", "criteria.selfcheck_hit",
    "runtime.activity", "runtime.busy", "runtime.paused", "runtime.steps_skipped",
    "runtime.running_elapsed_s", "runtime.running_steps", "runtime.timeout_ratio",
    "runtime.decide_failures", "runtime.direct_exec_count",
    "runtime.channel_status", "alerts.alerts_active", "cost.budget_limit",
    "cost.budget_halted", "next_state_hash",
]
SEMANTIC_FAIL_MARKS = [
    "未落地", "未改动", "未执行任何", "工具被拒", "权限拒绝", "超时",
    "编译错误", "执行失败", "无法完成", "验收兜底", "无写入改动",
]
PAD = "<PAD>"


def digest(obj) -> str:
    blob = json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def ro_conn(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True)


def parse_ts(text: str):
    try:
        return datetime.fromisoformat(str(text).replace(" ", "T")[:26])
    except (ValueError, TypeError):
        return None


def fetch_steps(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT s.id, s.ts, s.run_id, s.tick, s.action, s.msg, s.elapsed, "
        "s.api_calls, s.prompt_len, t.action "
        "FROM service_log s LEFT JOIN tick_log t "
        "ON t.run_id = s.run_id AND t.tick = s.tick "
        "WHERE s.run_id IS NOT NULL AND s.tick IS NOT NULL "
        "AND s.action NOT LIKE 'supervise:%' ORDER BY s.id").fetchall()
    keys = ("log_id", "ts", "run_id", "tick", "action", "msg", "elapsed",
            "api_calls", "prompt_len", "tick_payload")
    return [dict(zip(keys, r)) for r in rows]


def fetch_events(conn) -> tuple[list[dict], list[dict]]:
    lessons = [{"gid": g, "ts": t, "reason": r or ""} for g, t, r in
               conn.execute("SELECT gid, ts, reason FROM goal_lessons ORDER BY ts")]
    starts = [{"gid": g, "ts": t, "status": s} for g, t, s in
              conn.execute("SELECT gid, started, status FROM exec_progress ORDER BY started")]
    return lessons, starts


def current_goals(conn) -> dict:
    out = {}
    for (blob,) in conn.execute("SELECT goals FROM nodes"):
        for gid, g in json.loads(blob or "{}").items():
            out[gid] = g
    return out


def window_events(ts: datetime, horizon: int, lessons, starts) -> tuple[list, list]:
    end = ts + timedelta(seconds=horizon)
    def hit(ev):
        t = parse_ts(ev["ts"])
        return t is not None and ts <= t <= end
    return [e for e in lessons if hit(e)], [e for e in starts if hit(e)]


def build_state(row, hist: deque, today_calls: int, prev_ts) -> dict:
    tail = list(hist)
    padded = ([PAD] * (8 - len(tail))) + [h["action"] for h in tail]
    gap = None
    t = parse_ts(row["ts"])
    if prev_ts is not None and t is not None:
        gap = round((t - prev_ts).total_seconds(), 2)
    return {
        "run_tick": row["tick"],
        "recent_actions": padded,
        "recent_elapsed_s": [round(h["elapsed"] or 0, 2) for h in tail],
        "recent_api_calls": [h["api_calls"] or 0 for h in tail],
        "today_calls_before": today_calls,
        "prompt_len": row["prompt_len"] or 0,
        "gap_since_prev_step_s": gap,
        "hour_of_day": t.hour if t else None,
        "missing_mask": MISSING_FIELDS,
    }


def build_outcome(row, lessons_hit, starts_hit) -> dict:
    msg = row["msg"] or ""
    selfcheck = next((m for m in SEMANTIC_FAIL_MARKS if m in msg), "")
    achieved = "unverified"
    attribution = "window_only"
    if lessons_hit:
        achieved, attribution = "failed", "goal_lessons_ts"
    elif selfcheck:
        achieved, attribution = "failed", "step_msg_semantic_marks"
    return {
        "achieved": achieved,
        "achieved_by": "" if achieved == "unverified" else attribution,
        "status_after": None,
        "elapsed_s": round(row["elapsed"] or 0, 2),
        "api_calls": row["api_calls"] or 0,
        "lesson_codes": [e["reason"][:120] for e in lessons_hit[:5]],
        "alert_codes": [],
        "window_exec_starts": len(starts_hit),
        "selfcheck_hit": selfcheck,
        "attribution": attribution,
    }


def build(db: Path, horizon: int) -> tuple[list[dict], list[dict], dict]:
    conn = ro_conn(db)
    try:
        steps, (lessons, starts) = fetch_steps(conn), fetch_events(conn)
        goals = current_goals(conn)
    finally:
        conn.close()

    traces, regression = [], []
    hist = deque(maxlen=8)
    today_calls, prev_ts, prev_day = 0, None, None
    n = len(steps)
    for i, row in enumerate(steps):
        ts = parse_ts(row["ts"])
        day = row["ts"][:10]
        if day != prev_day:
            today_calls, prev_day = 0, day
        action = row["action"] or "idle"
        if action not in ACTION_VOCAB:
            continue
        state = build_state(row, hist, today_calls, prev_ts)
        lessons_hit, starts_hit = (window_events(ts, horizon, lessons, starts)
                                   if ts else ([], []))
        outcome = build_outcome(row, lessons_hit, starts_hit)
        payload = row["tick_payload"]
        try:
            chosen_payload = json.loads(payload) if payload else {}
        except (ValueError, TypeError):
            chosen_payload = {}
        trace_id = f"{row['run_id']}:{row['tick']}:{row['log_id']}"
        dirty_marks = [m for m in SEMANTIC_FAIL_MARKS if m in (row["msg"] or "")]
        dirty = bool(dirty_marks) and outcome["achieved"] != "failed"
        unverified = outcome["achieved"] == "unverified"
        quality = {
            "dirty": dirty,
            "unverified": unverified,
            "marks": dirty_marks[:5],
            "chosen_payload": chosen_payload,
        }
        trace = {
            "schema": SCHEMA,
            "trace_id": trace_id,
            "ts": row["ts"],
            "run_id": row["run_id"],
            "tick": row["tick"],
            "state": state,
            "state_schema_version": STATE_SCHEMA_VERSION,
            "feature_set_version": FEATURE_SET_VERSION,
            "action_set": ACTION_VOCAB,
            "action_set_version": ACTION_SET_VERSION,
            "action_set_hash": ACTION_SET_HASH,
            "action_set_source": "reconstructed_vocab",
            "chosen_action_id": action,
            "chosen_source": "fallback" if action in ("error", "decide_fallback") else "model",
            "model_version": "hy4_flash_legacy",
            "next_state_hash": None,
            "outcome": outcome,
            "horizon_s": horizon,
            "split_tag": "train" if i / max(n, 1) < 0.6 else
                         ("val" if i / max(n, 1) < 0.8 else "test"),
            "quality": quality,
        }
        if dirty:
            regression.append(dict(trace, regression_reason="脏标签"))
        else:
            traces.append(trace)
            if outcome["achieved"] == "failed":
                regression.append(dict(trace, regression_reason="窗口内负例"))
        hist.append(row)
        today_calls += row["api_calls"] or 0
        prev_ts = ts or prev_ts

    meta = {
        "schema": SCHEMA,
        "db": Path(db).name,
        "exported_at": datetime.now().isoformat(),
        "horizon_s": horizon,
        "metric_spec_version": METRIC_SPEC_VERSION,
        "action_set_version": ACTION_SET_VERSION,
        "action_set_hash": ACTION_SET_HASH,
        "feature_set_version": FEATURE_SET_VERSION,
        "state_schema_version": STATE_SCHEMA_VERSION,
        "steps_in_log": n,
        "traces": len(traces),
        "regression": len(regression),
        "trace_hash": digest(sorted({t["trace_id"] for t in traces + regression})),
        "counts": {
            "verified": 0,
            "failed": sum(1 for t in traces
                          if t["outcome"]["achieved"] == "failed"),
            "unverified": sum(1 for t in traces
                              if t["outcome"]["achieved"] == "unverified"),
            "dirty_excluded": sum(1 for t in regression
                                  if t["regression_reason"] == "脏标签"),
            "split": {k: sum(1 for t in traces if t["split_tag"] == k)
                      for k in ("train", "val", "test")},
        },
        "current_goal_achieved": {
            k: sum(1 for g in goals.values() if g.get("achieved") == k)
            for k in ("verified", "unverified", "failed", "")
        },
        "gaps": [
            "库未持久化逐步 State / ActionSet / next_state_hash，state 只有承载层可观测代理特征",
            "nodes.goals 是全量覆盖快照，achieved 无时序，无法归因到具体决策步",
            "无逐步客观判据留痕，本导出不产生 verified 正标签，达成率类指标不可离线严格评估",
            "要跑 §8.2 完整指标，需在 decide._finish 加影子采集写 State/ActionSet/outcome 行",
        ],
    }
    return traces, regression, meta


def build_shadow(db: Path, horizon: int) -> tuple[list[dict], list[dict], dict]:
    conn = ro_conn(db)
    try:
        rows = conn.execute("SELECT payload FROM decide_trace ORDER BY ts, id").fetchall()
    except sqlite3.OperationalError as e:
        print(f"读取 decide_trace 失败：{e}；请先重启常驻服务以建表", flush=True)
        raise SystemExit(1)
    finally:
        conn.close()
    raw = [json.loads(r[0]) for r in rows]
    n = len(raw)
    traces, regression = [], []
    for i, item in enumerate(raw):
        t = dict(item)
        t["split_tag"] = ("train" if i / max(n, 1) < 0.6 else
                          ("val" if i / max(n, 1) < 0.8 else "test"))
        marks = [m for m in SEMANTIC_FAIL_MARKS if m in (t.get("outcome", {}).get("selfcheck_hit") or "")]
        ach = t.get("outcome", {}).get("achieved", "")
        dirty = ach not in ("failed", "verified") and bool(marks)
        t["quality"] = {"dirty": dirty, "unverified": ach == "unverified",
                        "marks": marks, "chosen_in_action_set": t.get("chosen_in_action_set")}
        if dirty:
            regression.append(dict(t, regression_reason="脏标签"))
        else:
            traces.append(t)
            if ach == "failed":
                regression.append(dict(t, regression_reason="窗口内负例"))
    all_rows = traces + regression
    meta = {
        "schema": "hytree.decide_trace.v1_shadow",
        "source": "shadow",
        "db": Path(db).name,
        "exported_at": datetime.now().isoformat(),
        "horizon_s": horizon,
        "metric_spec_version": METRIC_SPEC_VERSION,
        "feature_set_version": raw[0].get("feature_set_version") if raw else "",
        "state_schema_version": raw[0].get("state_schema_version") if raw else "",
        "action_set_version": raw[0].get("action_set_version") if raw else "",
        "traces": len(traces),
        "regression": len(regression),
        "trace_hash": digest(sorted({t["trace_id"] for t in all_rows})),
        "counts": {
            "verified": sum(1 for t in traces if t["outcome"]["achieved"] == "verified"),
            "failed": sum(1 for t in traces if t["outcome"]["achieved"] == "failed"),
            "unverified": sum(1 for t in traces if t["outcome"]["achieved"] == "unverified"),
            "dirty_excluded": sum(1 for t in regression
                                  if t["regression_reason"] == "脏标签"),
            "chosen_in_action_set": sum(1 for t in all_rows
                                        if t.get("chosen_in_action_set")),
            "split": {k: sum(1 for t in traces if t["split_tag"] == k)
                      for k in ("train", "val", "test")},
        },
        "gaps": [
            "候选集仅作记录，未参与动作否决；chosen_in_action_set=false 是越界动作统计",
            "confidence / value_estimate / ECE 需决策后端接入后才有",
            "达成信号落在 horizon_s 窗口外的长任务需回填 outcome",
            "model_version 仍为 hy4-flash 原问答路径，即 §8.1 baseline",
        ],
    }
    return traces, regression, meta


def dump(path: Path, rows: list[dict]):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(ROOT / "hytree.db"))
    ap.add_argument("--out")
    ap.add_argument("--horizon", type=int, default=1800)
    ap.add_argument("--source", default="log", choices=["log", "shadow"])
    a = ap.parse_args()
    out = Path(a.out or (ROOT / "data" /
               ("decide_traces_shadow.jsonl" if a.source == "shadow"
                else "decide_traces_v0.jsonl")))
    if a.source == "shadow":
        traces, regression, meta = build_shadow(Path(a.db), a.horizon)
    else:
        traces, regression, meta = build(Path(a.db), a.horizon)
    dump(out, traces)
    dump(out.with_name(out.stem + "_regression.jsonl"), regression)
    dump(out.with_name(out.stem + "_meta.json"), [meta])
    print(f"来源={a.source} 决策步轨迹 {len(traces)} | 回归集 {len(regression)} "
          f"| 原始步数 {meta.get('steps_in_log', meta['traces'])}")
    print(f"failed {meta['counts']['failed']} | unverified {meta['counts']['unverified']} "
          f"| verified {meta['counts']['verified']} | 切片 {meta['counts']['split']}")
    print(f"trace_hash={meta['trace_hash']}")
    if a.source == "shadow":
        print(f"候选集内动作 {meta['counts']['chosen_in_action_set']}/{len(traces) + len(regression)}")
    else:
        print(f"action_set_hash={meta['action_set_hash']}")
        print("注意：log 来源无逐步客观判据，verified 恒为 0；达成率类指标需影子采集后才可严格评估")


if __name__ == "__main__":
    main()
