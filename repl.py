"""
hytree 交互式会话（REPL）—— 把使用收敛到"投喂 / 看结果 / 验收"三件事。

设计：与常驻服务同进程（服务跑在 daemon 线程），投喂复用 service.enqueue 事件队列，
其余直接读 store / 调 executor，不新增后端能力、不改决策逻辑。
隐藏端口、curl、命令名与 goal_id。
"""

from __future__ import annotations

import threading
import time

import service
import store
import executor
from decide import render_state

HELP = """命令：
  直接输入文字   投喂一个目标
  s              状态（树摘要 / 待办 / 待验收 / 今日调用）
  r              查看执行结果与待验收项（带序号）
  a <序号>       验收通过        j <序号>  验收拒绝（回到 pending）
  x <序号>       重试执行失败项
  g              列出全部目标      d <序号>  删除目标
  e <序号>       立即执行该目标     e all    执行全部待办
  rl             列出规范目录        sr <节点> <id,...>  修改节点规范
  rd <id> <权重> <约束文本>         定义/修改规范（可选 |技能|工具,工具|插件）
  rdel <id>      删除规范
  t              树结构          l        最近日志
  h              帮助            q        退出并停止服务
"""


def _wait_ready(timeout: float = 5.0):
    import urllib.request
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://{service.HOST}:{service.PORT}/status",
                                       timeout=0.5):
                return True
        except Exception:
            time.sleep(0.1)
    return False


def _tree_summary(tree) -> tuple[int, int, int, int]:
    nodes = len(tree.nodes)
    parents = sum(1 for n in tree.nodes.values() if n.children)
    pending = executed = 0
    for n in tree.nodes.values():
        for gid, g in n.goals.items():
            if gid.startswith("_"):
                continue
            if g.status == "pending":
                pending += 1
            elif g.status == "executed":
                executed += 1
    return nodes, parents, pending, executed


def cmd_status():
    tree = store.load()
    nodes, parents, pending, executed = _tree_summary(tree)
    stats = store.service_stats()
    budget = {"limit": service.DAILY_LIMIT, "today": store.today_api_calls(),
              "halted": service._budget_halted.is_set()}
    print(f"树 {nodes} 节点 / {parents} 父    待办 {pending}    待验收 {executed}    "
          f"待消费事件 {len(service._events)}")
    print(f"今日调用 {budget['today']}/{budget['limit']}"
          f"{'  [异常线已触发]' if budget['halted'] else ''}    "
          f"累计 {stats['steps']} 步 / 平均 {stats['avg_elapsed']}s")
    print(f"服务 {'暂停' if service._paused.is_set() else '运行中'}    "
          f"间隔 {service.INTERVAL}s    决策中={service._busy.is_set()}")


def cmd_results():
    """打印结果，返回 (验收序号, 重试序号) 两个映射。"""
    tree = store.load()
    order: list[str] = []
    retry_order: list[str] = []
    accepted = 0
    waiting, failed = [], []
    for nid, node in tree.nodes.items():
        for gid, g in node.goals.items():
            if gid.startswith("_"):
                continue
            if g.status == "accepted":
                accepted += 1
            elif g.status == "executed":
                waiting.append((gid, nid, g))
            elif g.status == "failed":
                failed.append((gid, nid, g))
    if waiting:
        print(f"待验收 {len(waiting)} 项（另已验收 {accepted} 项）：")
        for i, (gid, nid, g) in enumerate(waiting, 1):
            order.append(gid)
            print(f"  [{i}] {g.intent[:70]}  ({nid})")
            if g.success_criteria:
                print(f"      父模型量化建议 {len(g.success_criteria)} 条")
            preview = g.result.split("[工具轨迹]")[0].strip().replace("\n", " ")[:110]
            print(f"      产出：{preview}...")
        print("  a <序号> 通过 / j <序号> 拒绝")
    else:
        print("没有待验收项" + (f"（已验收 {accepted} 项）" if accepted else ""))
    if failed:
        print(f"\n执行失败 {len(failed)} 项（未产出有效结论，不计入验收）：")
        for i, (gid, nid, g) in enumerate(failed, 1):
            retry_order.append(gid)
            print(f"  [{i}] {g.intent[:70]}  ({nid})  {g.result.splitlines()[0][:40]}")
        print("  x <序号> 重试")
    return order, retry_order


def cmd_verdict(arg: str, order: list[str], accept: bool):
    if not arg.isdigit() or not (1 <= int(arg) <= len(order)):
        print("序号无效，先输入 r 查看待验收项")
        return
    gid = order[int(arg) - 1]
    import web
    ok = web.verdict(gid, "accept" if accept else "reject")["ok"]
    print(f"{gid} {'验收通过' if accept else '验收拒绝（回到 pending）'}" if ok
          else f"{gid} 状态不允许该操作")


def cmd_goals() -> list[str]:
    import web
    goals = web.all_goals()
    if not goals:
        print("树中没有目标")
        return []
    print(f"全部目标 {len(goals)} 项：")
    for i, x in enumerate(goals, 1):
        print(f"  [{i}] {x['intent'][:66]}  ({x['gid']}@{x['nid']} [{x['status']}])")
    print("  d <序号> 删除")
    return [x["gid"] for x in goals]


def cmd_delete(arg: str, goal_order: list[str]):
    if not arg.isdigit() or not (1 <= int(arg) <= len(goal_order)):
        print("序号无效，先输入 g 查看全部目标")
        return
    import web
    gid = goal_order[int(arg) - 1]
    print(f"{gid} 已删除" if web.delete(gid)["ok"] else f"{gid} 不存在")


def cmd_exec(arg: str, goal_order: list[str]):
    import web
    if arg == "all":
        r = web.execute()
        print(f"已执行 {r['count']} 个待办目标")
        return
    if not arg.isdigit() or not (1 <= int(arg) <= len(goal_order)):
        print("序号无效，先输入 g 查看全部目标；或 e all 执行全部待办")
        return
    gid = goal_order[int(arg) - 1]
    tree = store.load()
    nid = next((n for n, node in tree.nodes.items() if gid in node.goals), None)
    if nid is None:
        print(f"{gid} 不存在")
        return
    print(f"正在执行 {gid}@{nid} ...")
    r = web.execute(nid)
    print(f"已执行 {r['count']} 个目标" if r["count"] else f"{gid} 不是 pending 状态或无可执行目标")


def cmd_rules(arg: str):
    import web, rules
    parts = arg.split()
    if not parts:
        print("规范目录（按权重）：")
        for k, v in sorted(rules.RULES.items(), key=lambda x: -x[1]["weight"]):
            print(f"  {k} [{v.get('alias') or k}] (w={v['weight']}) {v['text'][:56]}")
        print("节点规范：")
        for nid, ids in web.catalog()["nodes"].items():
            print(f"  {nid}: {ids}")
        return
    if len(parts) < 2:
        print("用法：sr <节点> <规范id,规范id> （空串清空）")
        return
    nid, ids = parts[0], [x for x in parts[1].split(",") if x]
    r = web.set_rules(nid, ids)
    print(f"{nid} 规范已设为 {r['rules']}" if r["ok"] else f"节点 {nid} 不存在")


def cmd_define_rule(arg: str):
    import web
    parts = arg.split(None, 2)
    if len(parts) < 3:
        print("用法：rd <id> <权重> <约束文本>[|技能提示|工具,工具|插件]")
        return
    rid, weight, rest = parts
    seg = rest.split("|")
    fields = {"weight": float(weight) if weight.replace(".", "", 1).isdigit() else 0.5,
              "text": seg[0].strip(),
              "hint": seg[1].strip() if len(seg) > 1 else "",
              "tools": [x.strip() for x in seg[2].split(",") if x.strip()] if len(seg) > 2 else [],
              "plugin": seg[3].strip() if len(seg) > 3 else "",
              "alias": seg[4].strip() if len(seg) > 4 else ""}
    r = web.define_rule(rid, fields)
    print(f"规范 {rid} 已写入 SQLite: {r['rule']}" if r["ok"] else "定义失败",
          f"（无效工具名 {r['invalid_tools']} 已丢弃）" if r.get("invalid_tools") else "")


def cmd_log():
    rows = store.recent_service_log(10)
    for r in rows:
        print(f"  tick {r['tick']}: {r['action']} → {r['msg'][:90]}  "
              f"[{r['api_calls']} 调用 / {r['elapsed']:.1f}s]")


def main():
    threading.Thread(target=service.main, daemon=True).start()
    if not _wait_ready():
        print("服务启动失败，请检查端口是否被占用")
        return
    print("hytree 已启动。" + "  输入 h 看命令，q 退出。")
    order: list[str] = []
    retry_order: list[str] = []
    goal_order: list[str] = []
    while True:
        try:
            line = input("\n> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        parts = line.split(maxsplit=1)
        cmd, arg = parts[0].lower(), (parts[1] if len(parts) > 1 else "")
        if cmd in ("q", "quit", "exit"):
            break
        elif cmd in ("h", "help", "?"):
            print(HELP)
        elif cmd in ("s", "status"):
            cmd_status()
        elif cmd in ("r", "results"):
            order, retry_order = cmd_results()
        elif cmd in ("a", "accept"):
            cmd_verdict(arg, order, True)
        elif cmd in ("j", "reject"):
            cmd_verdict(arg, order, False)
        elif cmd in ("x", "retry"):
            if not arg.isdigit() or not (1 <= int(arg) <= len(retry_order)):
                print("序号无效，先输入 r 查看失败项")
            else:
                import web
                gid = retry_order[int(arg) - 1]
                web.verdict(gid, "retry")
                print(f"{gid} 已放回待办，等待重新执行")
        elif cmd in ("g", "goals"):
            goal_order = cmd_goals()
        elif cmd in ("d", "delete"):
            cmd_delete(arg, goal_order)
        elif cmd in ("e", "exec"):
            cmd_exec(arg, goal_order)
        elif cmd in ("rd", "ruledef"):
            cmd_define_rule(arg)
        elif cmd in ("rdel", "ruledel"):
            import web
            print(f"已删除规范 {arg}" if web.remove_rule(arg)["ok"] else f"规范 {arg} 不存在")
        elif cmd in ("rl", "rules"):
            cmd_rules(arg)
        elif cmd in ("sr", "setrules"):
            cmd_rules(arg)
        elif cmd in ("t", "tree"):
            print(render_state(store.load()))
        elif cmd in ("l", "log"):
            cmd_log()
        else:
            n = service.enqueue(line)
            print(f"已投喂（队列 {n} 条）：{line}")
    service.stop()
    print("服务已停止")


if __name__ == "__main__":
    main()
