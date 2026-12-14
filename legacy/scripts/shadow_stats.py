"""
影子轨迹积累观测与开训就绪度（只读，不写库、不调模型、不触发执行后端）。

用法：
  python scripts/shadow_stats.py
  python scripts/shadow_stats.py --gate --json

判据对齐 doc/决策模型设计.md §7.3（按时间切、禁止随机打散）、§3.2（版本漂移拒用）、
§14 风险 2（轨迹量不足）。就绪后不需要改代码：用
export_decide_traces.py --source shadow 导出，再把决策器输出写进
{"<trace_id>": "<action_id>"} 交给 ab_replay.py --candidate 走同一把尺子。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def parse_ts(text: str):
    try:
        return datetime.fromisoformat(str(text).replace(" ", "T")[:26])
    except (ValueError, TypeError):
        return None


def load(db: Path) -> list[dict]:
    conn = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT payload FROM decide_trace ORDER BY ts, id").fetchall()
    except sqlite3.OperationalError as e:
        print(f"读取 decide_trace 失败：{e}；请先重启常驻服务以建表", flush=True)
        raise SystemExit(1)
    finally:
        conn.close()
    return [json.loads(r[0]) for r in rows]


def summarize(rows: list[dict], now: datetime) -> dict:
    ts = [parse_ts(r.get("ts", "")) for r in rows]
    valid = [t for t in ts if t]
    first, last = (min(valid), max(valid)) if valid else (None, None)
    span_days = round((last - first).total_seconds() / 86400, 2) if first and last else 0.0
    recent = sum(1 for t in valid if (now - t).total_seconds() <= 3600
                 and (now - t).total_seconds() >= 0)
    achieved = Counter((r.get("outcome") or {}).get("achieved", "") for r in rows)
    versions = {
        k: sorted({str(r.get(k, "")) for r in rows})
        for k in ("state_schema_version", "feature_set_version", "action_set_version")
    }
    all_kinds, chosen_kinds, cand_sizes = set(), Counter(), []
    action_names = Counter()
    for r in rows:
        cands = r.get("action_set") or []
        cand_sizes.append(len(cands))
        for c in cands:
            if isinstance(c, dict):
                all_kinds.add(c.get("kind", ""))
        chosen = r.get("chosen_action") or {}
        action_names[str(chosen.get("action", ""))] += 1
        cid = r.get("chosen_action_id")
        hit = next((c for c in cands if isinstance(c, dict) and c.get("id") == cid), None)
        if hit:
            chosen_kinds[hit.get("kind", "")] += 1
    n = len(rows)
    splits = {"train": sum(1 for i in range(n) if i / max(n, 1) < 0.6),
              "val": sum(1 for i in range(n) if 0.6 <= i / max(n, 1) < 0.8),
              "test": sum(1 for i in range(n) if i / max(n, 1) >= 0.8)}
    in_set = sum(1 for r in rows if r.get("chosen_in_action_set"))
    next_hash = sum(1 for r in rows if r.get("next_state_hash"))
    judgeable = achieved["verified"] + achieved["failed"]
    return {
        "total": n,
        "first_ts": first.isoformat() if first else "",
        "last_ts": last.isoformat() if last else "",
        "span_days": span_days,
        "stale_minutes": round((now - last).total_seconds() / 60, 1) if last else None,
        "last_hour_writes": recent,
        "achieved": dict(achieved),
        "judgeable": judgeable,
        "in_action_set": in_set,
        "in_action_set_rate": round(in_set / n, 4) if n else None,
        "next_state_hash_rate": round(next_hash / n, 4) if n else None,
        "versions": versions,
        "candidate_kinds": sorted(all_kinds),
        "unchosen_kinds": sorted(all_kinds - set(chosen_kinds)),
        "chosen_action_names": dict(action_names),
        "candidate_size": {
            "min": min(cand_sizes) if cand_sizes else 0,
            "max": max(cand_sizes) if cand_sizes else 0,
            "avg": round(sum(cand_sizes) / n, 2) if n else 0,
        },
        "split": splits,
    }


def readiness(s: dict, a) -> list[str]:
    bad = []
    if s["total"] < a.min_total:
        bad.append(f"轨迹总量 {s['total']} < {a.min_total}")
    if s["judgeable"] < a.min_judgeable:
        bad.append(f"可判据样本 {s['judgeable']} < {a.min_judgeable}")
    if s["achieved"].get("verified", 0) < 1 or s["achieved"].get("failed", 0) < 1:
        bad.append("verified 与 failed 需各有样本，否则学不到区分")
    if s["span_days"] < a.min_days:
        bad.append(f"时间跨度 {s['span_days']} 天 < {a.min_days} 天")
    if any(v < 1 for v in s["split"].values()):
        bad.append(f"按时间切分有空片：{s['split']}")
    for k, vals in s["versions"].items():
        if len(vals) != 1 or not vals[0]:
            bad.append(f"{k} 不唯一或缺失：{vals}，特征漂移需重新积累")
    if a.check_live and (s["stale_minutes"] is None
                         or s["stale_minutes"] > a.max_stale_min):
        bad.append(f"影子链路疑似停写：最近一条距现在 {s['stale_minutes']} 分钟")
    return bad


def show(s: dict, bad: list[str], gate: bool, max_stale_min: float):
    print(f"影子轨迹 {s['total']} 条 | {s['first_ts'] or '-'} → {s['last_ts'] or '-'} "
          f"| 跨度 {s['span_days']} 天 | 近 1h 写入 {s['last_hour_writes']} 条 "
          f"| 最近距现在 {s['stale_minutes']} 分钟")
    print(f"标签 {s['achieved']} | 可判据 {s['judgeable']}")
    print(f"候选集内动作 {s['in_action_set']}（{s['in_action_set_rate']}） "
          f"| next_state_hash 覆盖 {s['next_state_hash_rate']}")
    print(f"候选数 min/avg/max = {s['candidate_size']['min']}/"
          f"{s['candidate_size']['avg']}/{s['candidate_size']['max']} "
          f"| 从未被选中的候选类型 {s['unchosen_kinds']}")
    print(f"按时间切片 {s['split']} | 动作分布 {s['chosen_action_names']}")
    for k, v in s["versions"].items():
        print(f"版本 {k} = {v}")
    if s["stale_minutes"] is not None and s["stale_minutes"] > max_stale_min:
        print(f"注意：影子链路疑似停写，最近一条距现在 {s['stale_minutes']} 分钟 "
              f"（阈值 {max_stale_min}）")
    if gate:
        if bad:
            print("开训就绪度：未达标")
            for x in bad:
                print(f"  - {x}")
        else:
            print("开训就绪度：达标 → 可接决策后端（--source shadow → ab_replay.py --candidate）")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(ROOT / "hytree.db"))
    ap.add_argument("--gate", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--min-total", type=int, default=500)
    ap.add_argument("--min-judgeable", type=int, default=100)
    ap.add_argument("--min-days", type=float, default=7.0)
    ap.add_argument("--check-live", action="store_true")
    ap.add_argument("--max-stale-min", type=float, default=60.0)
    a = ap.parse_args()
    s = summarize(load(Path(a.db)), datetime.now())
    bad = readiness(s, a)
    if a.json:
        print(json.dumps({"stats": s, "ready": not bad, "blockers": bad},
                         ensure_ascii=False, indent=2))
    else:
        show(s, bad, a.gate, a.max_stale_min)
    if a.gate and bad:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
