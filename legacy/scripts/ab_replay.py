"""
hytree 决策器离线回放严格 A/B v0（只读轨迹，不写库、不调模型、不触发执行后端）。

用法：
  python scripts/ab_replay.py --traces data/decide_traces_v0.jsonl
  python scripts/ab_replay.py --traces ... --candidate data/candidate_actions.json --gate
  python scripts/ab_replay.py --traces ... --expect-hash <trace_hash>

协议：对齐 doc/决策模型设计.md §8.1。baseline = 轨迹内实录动作（hy4-flash 原路径），
      candidate 只替换动作选择器；同一批轨迹、同一 action_set_hash、同一判据口径。
      后果只能从轨迹 outcome 读取，因此候选动作的反事实达成率不可知 —— 本脚本输出
      可证指标（一致性、后悔值上界、可用性、降级率、回归集通过率）与明确 N/A 项，
      不伪造达成率对比。
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
METRIC_SPEC_VERSION = "ab_replay_v0"
FALLBACK = "<FALLBACK>"
PAD = "<PAD>"


def digest(obj) -> str:
    blob = json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def load_jsonl(path: Path) -> list[dict]:
    with path.open("r", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def eval_hash(traces: list[dict], split: str) -> str:
    rows = [[t["trace_id"], t["action_set_hash"], t["chosen_action_id"],
             t["outcome"]["achieved"], t["horizon_s"]]
            for t in traces if t["split_tag"] == split]
    return digest([METRIC_SPEC_VERSION, split,
                   sorted(rows, key=lambda r: r[0])])


def action_ids(trace: dict) -> list[str]:
    return [c["id"] if isinstance(c, dict) else c for c in trace["action_set"]]


def priority_policy(trace: dict) -> str:
    state = trace["state"]
    recent = state.get("recent_actions", [])
    tail = [a for a in recent if a != PAD][-3:]
    elapsed = state.get("recent_elapsed_s", [])
    kind = "exec"
    if len(tail) >= 2 and len(set(tail)) == 1 and tail[-1] != "idle":
        kind = "idle"
    elif tail and tail[-1] == "exec" and elapsed and (elapsed[-1] or 0) > 300:
        kind = "idle"
    for target_kind in (kind, "idle"):
        for c in trace["action_set"]:
            if isinstance(c, dict) and c["kind"] == target_kind and not c.get("masked"):
                return c["id"]
    ids = action_ids(trace)
    return kind if kind in ids else ("idle" if "idle" in ids else FALLBACK)


def make_selector(args, traces):
    if args.candidate:
        mapping = json.loads(Path(args.candidate).read_text(encoding="utf-8"))
        def select(t):
            a = mapping.get(t["trace_id"], FALLBACK)
            return a if a in action_ids(t) else FALLBACK
        return select, "candidate_file:" + Path(args.candidate).name
    if args.policy == "priority":
        return priority_policy, "deterministic_priority"
    return (lambda t: t["chosen_action_id"]), "recorded_selfcheck"


def rate(num: int, den: int):
    return round(num / den, 4) if den else None


def evaluate(traces, regression, select, split):
    samples = [t for t in traces if t["split_tag"] == split]
    picked = [select(t) for t in samples]
    recorded = [t["chosen_action_id"] for t in samples]
    available = sum(1 for i, a in enumerate(picked)
                    if a != FALLBACK and a in action_ids(samples[i]))
    fallback = sum(1 for a in picked if a == FALLBACK)
    agreement = sum(1 for a, r in zip(picked, recorded) if a == r)
    verified = [i for i, t in enumerate(samples)
                if t["outcome"]["achieved"] == "verified"]
    failed = [i for i, t in enumerate(samples)
              if t["outcome"]["achieved"] == "failed"]
    reg_picked = [select(t) for t in regression]
    reg_pass = sum(1 for a, t in zip(reg_picked, regression)
                   if a == t["chosen_action_id"])
    metrics = {
        "sample_count": len(samples),
        "judgeable_count": len(verified) + len(failed),
        "decision_agreement": rate(agreement, len(samples)),
        "verified_hit_rate": rate(sum(1 for i in verified if picked[i] == recorded[i]),
                                  len(verified)),
        "failed_avoidance": rate(sum(1 for i in failed if picked[i] != recorded[i]),
                                 len(failed)),
        "regret_upper_bound": rate(sum(1 for i in verified if picked[i] != recorded[i]),
                                   len(verified)),
        "availability": rate(available, len(samples)),
        "fallback_rate": rate(fallback, len(samples)),
        "action_distribution": {a: sum(1 for x in picked if x == a)
                                for a in sorted(set(picked))},
        "regression_count": len(regression),
        "regression_pass": rate(reg_pass, len(regression)),
        "not_evaluable": (
            ["候选动作的达成率与相对提升：后果为反事实，需在线影子或灰度",
             "动作后悔值（严格口径）：同上，仅给出上界代理",
             "决策延迟 p99 / 每次决策成本 / 降级后达成率：需在线指标",
             "ECE / 置信度校准：需决策后端输出 confidence"]
            if samples and str(samples[0].get("schema", "")).endswith("v1_shadow")
            else ["达成率与相对提升：无逐步客观判据，且候选动作后果为反事实",
                  "动作后悔值（严格口径）：同上，仅给出上界代理",
                  "决策延迟 p99 / ECE / 每次决策成本 / 降级后达成率：需在线指标"]),
        "legal_in_action_set": available,
    }
    return metrics


def gate(metrics) -> list[str]:
    bad = []
    checks = [
        ("可用性 ≥ 99.9%", metrics["availability"] is None
         or metrics["availability"] >= 0.999, metrics["availability"]),
        ("降级率 ≤ 20%", metrics["fallback_rate"] is None
         or metrics["fallback_rate"] <= 0.2, metrics["fallback_rate"]),
        ("回归集非空", metrics["regression_count"] > 0, metrics["regression_count"]),
        ("回归集通过率 100%", metrics["regression_pass"] is None
         or metrics["regression_pass"] == 1.0, metrics["regression_pass"]),
    ]
    for name, ok, value in checks:
        if not ok:
            bad.append(f"{name} 未达标（实际 {value}）")
    return bad


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--traces", default=str(ROOT / "data" / "decide_traces_v0.jsonl"))
    ap.add_argument("--regression")
    ap.add_argument("--candidate")
    ap.add_argument("--policy", default="priority", choices=["priority", "recorded"])
    ap.add_argument("--split", default="test", choices=["train", "val", "test"])
    ap.add_argument("--expect-hash")
    ap.add_argument("--gate", action="store_true")
    ap.add_argument("--report")
    a = ap.parse_args()

    traces_path = Path(a.traces)
    traces = load_jsonl(traces_path)
    reg_path = Path(a.regression) if a.regression else traces_path.with_name(
        traces_path.stem + "_regression.jsonl")
    regression = load_jsonl(reg_path) if reg_path.exists() else []
    ehash = eval_hash(traces, a.split)
    thash = digest(sorted({t["trace_id"] for t in traces + regression}))
    if a.expect_hash and a.expect_hash not in (ehash, thash):
        print(f"尺子不一致：期望 {a.expect_hash}，eval_hash={ehash} "
              f"trace_hash={thash}；拒绝对比", flush=True)
        raise SystemExit(3)
    select, selector_name = make_selector(a, traces)
    metrics = evaluate(traces, regression, select, a.split)
    report = {
        "metric_spec_version": METRIC_SPEC_VERSION,
        "baseline": "recorded hy4-flash decide_step",
        "candidate": selector_name,
        "split": a.split,
        "eval_hash": ehash,
        "trace_hash": thash,
        "traces": str(traces_path),
        "metrics": metrics,
    }
    print(f"严格 A/B | baseline=实录动作 | candidate={selector_name} | split={a.split}")
    print(f"eval_hash={ehash} trace_hash={thash} "
          f"样本={metrics['sample_count']} 可判据={metrics['judgeable_count']}")
    print("──────────────────────────────")
    for k in ("decision_agreement", "verified_hit_rate", "failed_avoidance",
              "regret_upper_bound", "availability", "fallback_rate", "regression_pass"):
        v = metrics[k]
        print(f"{k:24s} {'N/A' if v is None else v}")
    print(f"动作分布 {metrics['action_distribution']}")
    print("不可离线严格评估：" + "；".join(metrics["not_evaluable"]))
    if a.report:
        Path(a.report).parent.mkdir(parents=True, exist_ok=True)
        Path(a.report).write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                  encoding="utf-8")
        print(f"报告已写 {a.report}")
    if a.gate:
        bad = gate(metrics)
        if bad:
            print("门禁未通过：" + " / ".join(bad))
            raise SystemExit(2)
        print("门禁通过（仅限可离线评估项）")


if __name__ == "__main__":
    main()
