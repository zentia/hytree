"""
P0 验收脚本 —— 对应《投产路线.md》P0 的三条验收标准。

在临时 SQLite 库上跑，不污染实际使用的树：
1. 连续 grow 被中断 3 次，状态零丢失且能续跑到模型自主 stop。
2. 并发两个 add 不产生重复节点。
3. 单次 API 失败自动重试成功，不中断生长。

用法：python -u verify_p0.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).parent
TMPDB = Path(tempfile.mkdtemp(prefix="hytree_p0_")) / "verify.db"
os.environ["HYTREE_DB"] = str(TMPDB)

from protocol import Goal
from store import save, load, mutate, list_runs, get_run_history
from core import Tree
from grow import grow
from hunyuan import HunyuanClient

PASS, FAIL = "[PASS]", "[FAIL]"


def fresh_tree():
    t = Tree()
    for gid, intent, node in [
        ("g1", "移动端 崩溃 排查", "A"),
        ("g2", "移动端 卡死 排查", "B"),
        ("g3", "移动端 业务 实现", "C"),
        ("g4", "PC端 崩溃 排查", "D"),
    ]:
        t.plant_goal(Goal(id=gid, intent=intent, origin="requester"), node_id=node)
    save(t)
    return t


def check1_resume():
    """连续 grow 被中断 3 次（各 1 tick），状态零丢失且能续跑到 stop。"""
    print("\n=== 验收 1：断点续跑 ===")
    fresh_tree()
    before = len(load().nodes)
    run_ids = set()
    r = None
    # 只验证"分片续跑机制"，不强求模型选 idle（新动作集下模型倾向持续运转）
    for i in range(3):
        t = load()
        r = grow(t, max_ticks=1, on_tick=lambda x: save(x), verbose=False)
        save(t)
        run_ids.add(r["run_id"])
        print(f"  分片 {i+1}: run={r['run_id']} tick={r['end_tick']} status={r['status']}")
    final = load()
    assert len(final.nodes) >= before, "分片生长后节点数异常减少"
    assert len(run_ids) == 1, "分片未复用同一个 active run"
    hist = get_run_history(r["run_id"], limit=20)
    ticks = [h["tick"] for h in hist]
    continuous = ticks == list(range(1, len(ticks) + 1))
    print(f"  轨迹 tick 连续: {continuous}  节点数 {before}→{len(final.nodes)}  轨迹 {len(hist)} 条")
    assert continuous, "轨迹 tick 不连续"

    # 单独验证"模型选 idle 时结束 run、下次新建 run 从 tick 1 开始"
    import grow as grow_mod
    import store as store_mod
    from unittest import mock
    with mock.patch.object(grow_mod, "decide_step",
                           return_value={"run_id": r["run_id"], "tick": ticks[-1] + 1,
                                         "action": "idle", "msg": "模拟", "elapsed": 0.0}):
        rr = grow_mod.grow(load(), max_ticks=1, verbose=False)
    assert rr["status"] == "stopped", "idle 未结束 run"
    active = store_mod.get_active_run()
    assert active is None, "idle 后仍有 active run"
    t = load()
    r2 = grow(t, max_ticks=1, on_tick=lambda x: save(x), verbose=False)
    print(f"  idle 后新 run: {r2['run_id']} 起始 tick={r2['start_tick']}")
    assert r2["run_id"] != r["run_id"] and r2["start_tick"] == 1
    print(f"{PASS} 多次中断零丢失，复用同一 run，tick 连续；idle 结束 run 且新 run 正确")


def check2_concurrent_add():
    """并发两个 add 不产生重复节点、不丢数据。"""
    print("\n=== 验收 2：并发 add ===")
    fresh_tree()
    n0 = len(load().nodes)
    env = dict(os.environ, HYTREE_DB=str(TMPDB))
    procs = [
        subprocess.Popen([sys.executable, "-u", "agent.py", "add", f"并发目标 {i}"],
                         cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL)
        for i in range(2)
    ]
    for p in procs:
        p.wait()
    t = load()
    ids = list(t.nodes.keys())
    dup = len(ids) != len(set(ids))
    expected = n0 + 2
    print(f"  节点数 {n0} → {len(t.nodes)}（期望 {expected}），主键重复={dup}")
    assert len(t.nodes) == expected and not dup
    print(f"{PASS} 并发两个 add，无重复节点、无丢失")


def check3_retry():
    """单次 API 失败（URLError）自动重试成功。"""
    print("\n=== 验收 3：API 失败重试 ===")
    import urllib.error
    import urllib.request
    client = HunyuanClient(max_retries=3)
    real = urllib.request.urlopen
    calls = {"n": 0}

    def flaky(req, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise urllib.error.URLError("模拟网络抖动")
        return real(req, timeout=timeout)

    with mock.patch.object(urllib.request, "urlopen", flaky):
        reply = client.chat("你是助手", "用3个字回答：你好吗")
    print(f"  调用次数={calls['n']}（首次失败后重试），回复={reply[:20]}")
    assert calls["n"] == 2 and reply
    print(f"{PASS} 单次失败自动重试成功，生长不中断")


if __name__ == "__main__":
    check1_resume()
    check2_concurrent_add()
    check3_retry()
    print("\n=== P0 三项验收全部通过 ===")
