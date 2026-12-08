"""
hytree CLI —— 实际可用的 agent 入口（P0）。

需求者/发起方通过 `add` 投喂目标；`grow` 让树自主生长（每个 tick 自动持久化 + 轨迹记录）；
`show` 查看当前树；`runs` 查看生长轨迹；`reset` 清空。
"""

from __future__ import annotations

import sys

from protocol import Goal
from store import load, save, mutate, list_runs, get_run_history, cache_size, clear_cache
from grow import grow, render_state
from hunyuan import abstract_client, child_client
import executor
import tools

USAGE = """用法：
  python -u agent.py add "目标描述"        # 需求者投喂一个新目标
  python -u agent.py grow [max_ticks]      # 让树自主生长（默认 12 轮，支持断点续跑）
  python -u agent.py show                  # 查看当前树
  python -u agent.py runs                  # 查看生长 run 与决策轨迹
  python -u agent.py models                # 查看角色 → 模型分层与父模型的实际指派
  python -u agent.py assign                # 让所有父模型行使决定权，指派子模型规格
  python -u agent.py abstract              # 父模型重新抽象子树并反哺更明确的目标
  python -u agent.py refine                 # 子模型自行决定是否采纳父的反哺建议
  python -u agent.py exec [node_id]        # 执行待办目标（不指定则执行全部叶子）
  python -u agent.py results               # 查看执行结果与量化建议
  python -u agent.py tools                 # 查看子模型可用工具
  python -u agent.py goals                  # 列出全部目标
  python -u agent.py delete <goal_id>       # 删除目标
  python -u agent.py accept <goal_id>      # 发起方验收通过
  python -u agent.py reject <goal_id>      # 验收拒绝（目标回到 pending）
  python -u agent.py start                 # 启动服务并进入交互式会话（推荐）
  python -u agent.py serve                 # 只启动常驻服务（P1）
  python -u agent.py status                # 查看常驻服务状态与指标
  python -u agent.py cache [clear]         # 查看归纳缓存条数 / 清空
  python -u agent.py reset                 # 清空树
"""


def cmd_add(intent: str):
    gid_holder = {}

    def do(tree):
        gid = f"g{len(tree.nodes)}"
        node = f"N{len(tree.nodes)}"
        tree.plant_goal(Goal(id=gid, intent=intent, origin="requester"), node_id=node)
        gid_holder["node"] = node

    tree = mutate(do)   # 单事务内 load→改→save，并发安全
    print(f"已投喂目标 [{intent}] → 节点 {gid_holder.get('node')}")
    print("当前树：\n" + render_state(tree))


def cmd_grow(max_ticks: int):
    tree = load()
    print("=" * 60)
    print(f"自主生长（模型驱动，最多 {max_ticks} 轮）")
    print("=" * 60)
    result = grow(tree, max_ticks=max_ticks, on_tick=lambda t: save(t))
    save(tree)
    print(f"\nrun={result['run_id']} status={result['status']} "
          f"tick {result['start_tick']}→{result['end_tick']}")
    print("\n--- 最终树状态 ---\n")
    print(render_state(tree))


def cmd_show():
    print(render_state(load()))


def cmd_runs():
    for r in list_runs():
        print(f"[{r['status']}] {r['run_id']}  最后 tick={r['last_tick']}  {r['created_at']}")
    runs = list_runs()
    if runs:
        r = runs[0]
        print(f"\n--- 最近 run {r['run_id']} 的决策轨迹 ---")
        for h in get_run_history(r["run_id"], limit=12):
            print(f"  tick {h['tick']}: {h['action']} → {h['msg']}")


def cmd_models():
    a, c = abstract_client(), child_client()
    print("角色 → 模型分层（父抽象 / 子具象）")
    print(f"  父模型/抽象层 (归类/抽共性/约束/调权/裁决/生长决策): {a.model}")
    print(f"  子模型/执行层 (聚焦事务本身，P2 执行体使用):        {c.model}")
    print(f"  端点: {a.base_url}")
    print("\n父模型对各子模型的实际指派（唯一决定权）：")
    tree = load()
    assigned = [(n.node_id, n.model) for n in tree.nodes.values() if n.model]
    for nid, spec in assigned:
        print(f"  {nid} → {spec}")
    if not assigned:
        print("  （尚无指派；父模型在催生/重排/收编时行使决定权）")


def cmd_exec(node_id=None):
    tree = load()
    before = executor.pending_goals(tree)
    if not before:
        print("没有待执行目标")
        return
    print(f"待执行 {len(before)} 个目标：")
    for gid, nid, intent, spec in before:
        print(f"  {gid}@{nid} [{spec}] {intent}")
    print("\n--- 执行中 ---")
    done = executor.execute_node(tree, node_id) if node_id else executor.execute_all(tree)
    save(tree)
    for gid, preview in done.items():
        print(f"  {gid}: {preview}...")


def cmd_results():
    tree = load()
    for nid, node in tree.nodes.items():
        for gid, g in node.goals.items():
            if gid.startswith("_") or g.status == "pending":
                continue
            print(f"[{g.status}] {gid}@{nid} 目标={g.intent}")
            if g.clearer:
                print(f"  父模型反哺建议：{g.clearer}")
            if g.success_criteria:
                print("  父模型量化建议：")
                for c in g.success_criteria:
                    print(f"    - {c}")
            print(f"  产出：{g.result[:300]}")
            print()


def cmd_verdict(gid, accept_flag):
    import web
    ok = web.verdict(gid, "accept" if accept_flag else "reject")["ok"]
    verb = "验收通过" if accept_flag else "验收拒绝（回到 pending）"
    print(f"{gid} {verb}" if ok else f"{gid} 状态不允许该操作（需为 executed）")


def cmd_assign():
    tree = load()
    parents = [n for n in tree.nodes.values() if n.children]
    if not parents:
        print("尚无父模型，无可指派的决定权")
        return
    for p in parents:
        result = tree.decide_models(p)
        print(f"父 {p.node_id} 指派：{result}")
    save(tree)


def cmd_reset():
    from core import Tree
    save(Tree())
    print("树已清空")


def main():
    args = sys.argv[1:]
    if not args:
        print(USAGE)
        return
    cmd = args[0]
    if cmd == "add" and len(args) >= 2:
        cmd_add(" ".join(args[1:]))
    elif cmd == "grow":
        cmd_grow(int(args[1]) if len(args) >= 2 else 12)
    elif cmd == "show":
        cmd_show()
    elif cmd == "runs":
        cmd_runs()
    elif cmd == "models":
        cmd_models()
    elif cmd == "assign":
        cmd_assign()
    elif cmd == "abstract":
        tree = load()
        for n in list(tree.nodes.values()):
            if n.children:
                a = tree.reabstract(n)
                if a:
                    print(f"父 {n.node_id} 归类={a.category} 反哺 {len(a.clearer_goals)} 条")
        save(tree)
    elif cmd == "refine":
        tree = load()
        for line in executor.refine_all(tree):
            print(line)
        save(tree)
    elif cmd == "exec":
        cmd_exec(args[1] if len(args) >= 2 else None)
    elif cmd == "results":
        cmd_results()
    elif cmd == "tools":
        print(f"workspace: {tools.workspace()}\n")
        print(tools.describe())
    elif cmd == "ruledef":
        import web
        if len(args) < 4:
            print("用法：ruledef <id> <权重> <约束文本>")
        else:
            r = web.define_rule(args[1], {"weight": float(args[2]), "text": " ".join(args[3:])})
            print(f"规范 {r['id']} 已写入 SQLite")
    elif cmd == "ruledel":
        import web
        print("已删除" if web.remove_rule(args[1])["ok"] else "规范不存在")
    elif cmd == "rules":
        import web, rules
        if len(args) == 1:
            for k, v in sorted(rules.RULES.items(), key=lambda x: -x[1]["weight"]):
                print(f"  {k} [{v.get('alias') or k}] (w={v['weight']}) {v['text'][:56]}")
            for nid, ids in web.catalog()["nodes"].items():
                print(f"  {nid}: {ids}")
        elif len(args) >= 2:
            ids = [x for x in args[2].split(",") if x] if len(args) >= 3 else []
            r = web.set_rules(args[1], ids)
            print(f"{args[1]} 规范已设为 {r['rules']}" if r["ok"] else f"节点 {args[1]} 不存在")
    elif cmd == "goals":
        import web
        for x in web.all_goals():
            print(f"  {x['gid']}@{x['nid']} [{x['status']}] {x['intent'][:70]}")
    elif cmd == "delete" and len(args) >= 2:
        import web
        print(f"{args[1]} 已删除" if web.delete(args[1])["ok"] else f"{args[1]} 不存在")
    elif cmd == "accept" and len(args) >= 2:
        cmd_verdict(args[1], True)
    elif cmd == "reject" and len(args) >= 2:
        cmd_verdict(args[1], False)
    elif cmd == "cache":
        if len(args) >= 2 and args[1] == "clear":
            clear_cache()
            print("归纳缓存已清空")
        else:
            print(f"归纳缓存条数: {cache_size()}")
    elif cmd == "start":
        import repl
        repl.main()
    elif cmd == "serve":
        import service
        service.main()
    elif cmd == "status":
        import urllib.request, json as _json
        from service import HOST, PORT
        try:
            with urllib.request.urlopen(f"http://{HOST}:{PORT}/status", timeout=5) as r:
                d = _json.loads(r.read().decode("utf-8"))
            print(f"running={d['running']} paused={d['paused']} interval={d['interval']}s "
                  f"steps={d['steps']} started={d['started']}")
            print(f"指标: {d['stats']}")
        except Exception as e:
            print(f"服务未启动或不可达：{e}")
    elif cmd == "reset":
        cmd_reset()
    else:
        print(USAGE)


if __name__ == "__main__":
    main()
