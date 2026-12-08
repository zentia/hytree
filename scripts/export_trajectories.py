"""
用途：从 hytree 承载层数据导出「状态/动作/后果/达成」轨迹样本，供离线回放与判据清洗。
用法：C:/Python314/python.exe scripts/export_trajectories.py [--db <path>] [--out <dir>]
输入：service_log / exec_progress / nodes.goals / goal_lessons（只读）
输出：data/trajectories_v1.jsonl          主样本
      data/trajectories_v1_dirty.jsonl    被判定为脏标签、需重标或剔除
      data/regression_set_v1.jsonl        固定回归集（脏样本 + g22 成功判据样本）
依赖：仅标准库 + 本仓 executor.conclusion_self_check

清洗口径 v1：
  - dirty：goal 状态为 executed/accepted，但结论自检命中语义失败措辞
  - unverified：状态 executed 且 achieved 为空/unverified，单独标记，不算负例
  - 回归集：全部 dirty + g22（读回 diff 正向判据样本）
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import executor  # noqa: E402
from protocol import Goal  # noqa: E402


def goals_from_nodes(conn) -> dict[str, dict]:
    out = {}
    for (blob,) in conn.execute("SELECT goals FROM nodes"):
        for gid, g in json.loads(blob).items():
            out[gid] = g
    return out


def lessons(conn) -> dict[str, list[str]]:
    out = {}
    for gid, reason in conn.execute("SELECT gid, reason FROM goal_lessons"):
        out.setdefault(gid, []).append(reason or "")
    return out


def log_actions(conn, started: str) -> list[dict]:
    rows = conn.execute(
        "SELECT ts, action, msg, elapsed FROM service_log WHERE ts >= ? "
        "ORDER BY ts LIMIT 120", (started[:19],)).fetchall()
    return [{"ts": r[0], "action": r[1], "msg": (r[2] or "")[:200],
             "elapsed": r[3]} for r in rows]


def build(db: Path) -> tuple[list[dict], list[dict], list[dict]]:
    conn = sqlite3.connect(str(db))
    try:
        goals, les = goals_from_nodes(conn), lessons(conn)
        rows = conn.execute(
            "SELECT gid, nid, started, status, steps FROM exec_progress "
            "ORDER BY started").fetchall()
    finally:
        conn.close()
    main, dirty, regression = [], [], []
    for gid, nid, started, status, steps_blob in rows:
        g = goals.get(gid, {})
        steps = json.loads(steps_blob or "[]")
        result = g.get("result", "")
        probe = Goal(id=gid, intent=g.get("intent", ""), result=result,
                     status=g.get("status", status))
        hit = executor.conclusion_self_check(probe)
        sample = {
            "gid": gid, "nid": nid, "started": started,
            "status": status, "goal_status": g.get("status", status),
            "achieved": g.get("achieved", ""),
            "achieved_by": g.get("achieved_by", ""),
            "intent": g.get("intent", "")[:300],
            "origin": g.get("origin", ""),
            "steps": len(steps),
            "step_tail": [s[:160] for s in steps[-3:]],
            "lesson_reasons": les.get(gid, []),
            "actions": log_actions(sqlite3.connect(str(db)), started),
            "selfcheck_hit": hit[1][:200] if hit else "",
            "dirty": False, "unverified": False,
        }
        gstat = g.get("status", status)
        ach = g.get("achieved", "")
        if hit and gstat in ("executed", "accepted"):
            sample["dirty"] = True
            dirty.append(sample)
            regression.append(dict(sample, regression_reason="语义失败却成功态"))
            continue
        if gstat == "executed" and ach in ("", "unverified"):
            sample["unverified"] = True
        main.append(sample)
        if gid == "g22":
            regression.append(dict(sample, regression_reason="读回 diff 正向判据样本"))
    return main, dirty, regression


def dump(path: Path, rows: list[dict]):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(ROOT / "hytree.db"))
    ap.add_argument("--out", default=str(ROOT / "data"))
    a = ap.parse_args()
    main_rows, dirty_rows, reg_rows = build(Path(a.db))
    out = Path(a.out)
    dump(out / "trajectories_v1.jsonl", main_rows)
    dump(out / "trajectories_v1_dirty.jsonl", dirty_rows)
    dump(out / "regression_set_v1.jsonl", reg_rows)
    print(f"主样本 {len(main_rows)} | 脏样本 {len(dirty_rows)} | 回归集 {len(reg_rows)}")
    print("判据提供方 =", __import__("adjudicators").providers())


if __name__ == "__main__":
    main()
