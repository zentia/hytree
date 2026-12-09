"""用当前结论自检判据回判已结束目标，把语义失败从 executed 纠正为 failed。

用法：
    python scripts/recheck_conclusions.py                 # dry-run，只列命中
    python scripts/recheck_conclusions.py --apply         # 落库 + 写 lesson + 重写 md
    python scripts/recheck_conclusions.py --apply --gid g20

只处理 status=executed 且 achieved!=verified 的目标；accepted / failed 不动。
回判会把 [结论自检] 块写回 result，使 requeue 的 _EXCLUDE 生效，不会被自动重排队。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import executor
import store

MARKER = "\n\n[工具轨迹]\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--gid", default="")
    args = ap.parse_args()
    tree = store.load()
    hits = []
    for nid, node in tree.nodes.items():
        for gid, g in node.goals.items():
            if gid.startswith("_") or g.status != "executed" or g.achieved == "verified":
                continue
            if args.gid and gid != args.gid:
                continue
            c = executor.conclusion_self_check(g, node)
            if c and not c[0]:
                hits.append((nid, node, g, c[1]))
    for nid, node, g, cout in hits:
        print(f"[hit] {g.id} @ {nid} status={g.status} achieved={g.achieved or '未判定'} "
              f"→ {cout[:160]}")
        if not args.apply:
            continue
        result = g.result
        block = f"\n\n[结论自检]\n未通过：{cout}"
        result = (result.replace(MARKER, block + MARKER, 1)
                  if MARKER in result else result + block)
        mark = cout.split("「")[1].split("」")[0] if "「" in cout else "结论自检命中"
        evidence = "结论回判/职责-结论冲突：" + mark
        ok = store.update_goal(g.id, expected={"executed"}, status="failed",
                               result=result, achieved="failed",
                               achieved_by=evidence)
        if not ok:
            print(f"[skip] {g.id} 状态已变化")
            continue
        store.add_lesson(g.id, nid, g.intent, "结论自检：目标语义未完全落地", cout[:4000])
        g.status, g.result = "failed", result
        g.achieved, g.achieved_by = "failed", evidence
        executor.write_result_file(node, g)
        print(f"[applied] {g.id} → failed")
    print(f"命中 {len(hits)} 个目标；{'已落库' if args.apply else 'dry-run（未改动）'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
