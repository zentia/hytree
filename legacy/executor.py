"""
hytree 执行体（P2）—— 子模型真正执行目标，消费父模型唯一的决定权。

职责边界：
- 子模型（叶子）：用父模型指派的规格 child_client(node.model) 执行目标，
  发挥最大能力、对结果负责、离数据最近、不失真。
- 父模型：执行完成后提供"可量化建议"（success_criteria）——可量化是一种抽象能力，
  只是建议，不是硬性指标；父不下命令、不强制约束。
- 发起方（需求者）：验收，判 accepted / rejected；被拒绝的目标回到 pending。

本模块属于承载基础设施层 + 结果处理，不改 grow.py 的模型自主决策逻辑。
"""

from __future__ import annotations

import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Optional

from protocol import Goal, Node
from core import Tree
from hunyuan import child_client, HY_CHILD_MODEL
import backends
import rules
import store
import tools

RESULT_DIR = Path(__file__).parent / "output"


def write_result_file(node: Node, goal: Goal) -> str:
    """把结论、验收建议与完整工具轨迹落盘为 Markdown，供本地阅读与 diff。"""
    RESULT_DIR.mkdir(parents=True, exist_ok=True)
    head, _, trace = goal.result.partition("\n\n[工具轨迹]\n")
    lines = [f"# {goal.id} · {goal.intent}", "",
             f"- 节点：{node.node_id}（{node.data.get('_title', '')}）",
             f"- 状态：{goal.status}",
             f"- 规格：{node.model or '未指派'}",
             f"- 时间：{datetime.now().isoformat(timespec='seconds')}", ""]
    lines += ["## 结论", head.strip() or "（无）", ""]
    if goal.success_criteria:
        lines += ["## 验收建议（父模型量化建议）"] + [f"- {c}" for c in goal.success_criteria] + [""]
    if trace:
        lines += ["## 工具轨迹", "```text", trace.strip(), "```"]
    body = "\n".join(lines) + "\n"
    path = RESULT_DIR / f"{goal.id}.md"
    path.write_text(body, encoding="utf-8")
    hist = RESULT_DIR / "history"
    hist.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    (hist / f"{goal.id}_{stamp}.md").write_text(body, encoding="utf-8")
    return str(path)


def execute_goal(node: Node, goal: Goal, on_step=None) -> tuple[str, list[str], bool]:
    """用该子模型被指派的规格执行单个目标，返回 (结果, 工具轨迹, 是否正常完成)。

    走 runtime 的 tool-use 循环；父模型指派的规格在这里被真正消费。
    on_step 把每一步工具调用实时上报，供网页展示执行中的细节。
    """
    text, allowed, plugins = rules.resolve(node)
    return backends.resolve_backend(node.model).run(
        intent=goal.intent, model=node.model, scope=goal.scope,
        clearer=goal.clearer, rules_text=text, allowed=allowed,
        plugins=plugins, brief=node.brief, on_step=on_step,
        lessons=store.lessons_for(node.node_id))


def verify(node: Node, goal: Goal) -> tuple[bool, str] | None:
    """承载层验收兜底：执行完跑可配置的编译/自测命令，不依赖模型自觉。

    命令为空表示不启用；支持 {workspace} / {node} / {gid} 占位。
    """
    cmd = store.get_config("verify_command", "").strip()
    if not cmd:
        return None
    try:
        timeout = float(store.get_config("verify_timeout", "300") or 300)
    except ValueError:
        timeout = 300.0
    cmd = (cmd.replace("{workspace}", str(tools.workspace()))
              .replace("{node}", node.node_id).replace("{gid}", goal.id))
    t0 = time.time()
    try:
        p = subprocess.run(cmd, shell=True, cwd=str(tools.workspace()),
                           capture_output=True, text=True, timeout=timeout)
        out = (p.stdout or "") + (("\n[stderr]\n" + p.stderr) if p.stderr else "")
        return p.returncode == 0, (f"exit={p.returncode} 耗时={time.time()-t0:.1f}s\n"
                                   + out[:8000])
    except subprocess.TimeoutExpired:
        return False, f"验收命令超时（{timeout}s）"
    except OSError as e:
        return False, f"验收命令执行失败：{e}"


# 三类语义失败：结论自己承认没落地 / 工具通道被权限或宿主拒绝 / 声明无任何写入改动
SELF_CHECK_MARKS = (
    "目标未完全落地", "目标未落地", "目标未完成", "未能完全落地", "未完全实现",
    "无法在本轮完成", "未能完成任何实际落地", "未实际落地",
)
SELF_CHECK_REJECT_MARKS = (
    "工具调用均被宿主拒绝", "工具调用被拒绝", "工具调用被权限拒绝",
    "工具调用均被权限拒绝", "Permission ... denied",
    "permission prompts are not available", "this tool requires approval",
)
SELF_CHECK_NOWRITE_MARKS = (
    "未对工程代码做任何写入改动", "未做任何写入改动", "未对工程代码做写入",
    "本次未进行任何写入", "无任何实际落地",
)
# 只读型目标本就不该改文件，声明"无写入"属于正常结论，豁免第三类
SELF_CHECK_READONLY_MARKS = ("本次为只读检查", "只读检查", "只读目标", "不改代码")
# 职责要求落地改动；结论的【改动】段却声明没改 → 语义失败，不看模型自称完成与否
DUTY_CHANGE_MARKS = ("修复", "落地修复", "修改", "改动", "实现", "补齐代码",
                     "新增", "合线", "调整", "提交")
NO_CHANGE_MARKS = ("未改动任何文件", "没有改动任何文件", "未修改任何文件",
                   "无代码改动", "未落地修复代码", "未执行任何修改", "未做任何修改")


def conclusion_self_check(goal: Goal, node: Node | None = None) -> tuple[bool, str] | None:
    """承载层结论级自检：不依赖模型自觉，抓结论里承认没落地/工具被拒/无写入改动的措辞。

    探测范围 = 结论开头 120 字 + 【验收】段前 600 字（工具被拒常写在"未验证项"里）；
    只读型目标豁免"声明无写入改动"，避免把正常的只读检查判成失败。
    node 传入时额外做职责-结论冲突检查：职责要求修复/落地，【改动】段却声明未改动文件。
    """
    head = goal.result.split("\n\n[工具轨迹]\n")[0].strip()
    verify = head[head.index("【验收】"):][:600] if "【验收】" in head else ""
    probe = head[:120] + "\n" + verify
    duty = ((goal.intent or "") + " " + (node.brief if node else ""))
    readonly = any(m in probe for m in SELF_CHECK_READONLY_MARKS) or any(
        m in duty for m in SELF_CHECK_READONLY_MARKS)
    # 先查更具体的"工具被拒"，避免被同段里泛化的"无法完成"抢先命中
    hit = next((m for m in SELF_CHECK_REJECT_MARKS if m in probe), None)
    kind = "工具通道被拒绝"
    if hit is None:
        hit = next((m for m in SELF_CHECK_MARKS if m in probe), None)
        kind = "目标语义未落地"
    if hit is None and not readonly:
        hit = next((m for m in SELF_CHECK_NOWRITE_MARKS if m in probe), None)
        kind = "声明无写入改动"
    if hit is None and not readonly and node is not None and any(
            m in duty for m in DUTY_CHANGE_MARKS):
        change = head[head.index("【改动】"):][:400] if "【改动】" in head else head[:240]
        hit = next((m for m in NO_CHANGE_MARKS if m in change), None)
        kind = "职责-结论冲突：职责要求修复/落地，结论声明未改动文件"
    if hit is None:
        return None
    return False, f"结论自检命中「{hit}」（{kind}）：{head[:300]}"


def adjudicate(verify_result, selfcheck, goal=None) -> tuple[str, str]:
    """承载层裁决：只认可验证事实，不认模型自述。

    verified   = 有正向硬判据且无负向命中 → 可自动 accept
    unverified = 无正向判据、也无负向命中 → 仍是 executed，待人验收
    failed     = 自检命中语义失败或验收命令非零退出
    goal 传入时走可插拔判据提供方（adjudicators.collect）；不传为兼容旧调用。
    """
    import adjudicators
    ctx = {"verify_result": verify_result, "selfcheck": selfcheck,
           "result": getattr(goal, "result", "") if goal is not None else ""}
    if goal is None:
        # 兼容路径：只让内置两类生效，跳过需要结论文本的提供方
        saved = adjudicators._REGISTRY.pop("readback_evidence", None)
        try:
            return adjudicators.collect(goal, ctx)
        finally:
            if saved is not None:
                adjudicators._REGISTRY["readback_evidence"] = saved
    return adjudicators.collect(goal, ctx)


def suggest_criteria(tree: Tree, node: Node, goal: Goal) -> list[str]:
    """父模型提供量化建议（可量化是一种抽象能力），仅为建议，非硬性指标。"""
    parent = node.parent
    if parent is None:
        return []
    system = (
        "你是模型树中的父模型。子模型已完成一个目标。"
        "请依据该目标的本质，给出若干条「如何判断结果是否达标」的可量化建议。"
        "这些只是建议，最终验收由发起方承担。只输出 JSON："
        '{"criteria":["建议1","建议2"]}'
    )
    user = f"目标：{goal.intent}\n子模型产出：{goal.result[:600]}\n父的归类：{parent.goals}"
    raw = tree.client.chat(system, user)
    try:
        return json.loads(raw).get("criteria", [])
    except json.JSONDecodeError:
        return []


def execute_node(tree: Tree, node_id: str) -> dict:
    """执行某节点上所有 pending 目标。返回 {gid: 结果摘要}。"""
    if node_id not in tree.nodes:
        return {}
    node = tree.nodes[node_id]
    if node.children:
        return {}   # 父节点只抽象，不承接执行目标
    done = {}
    for gid, goal in node.goals.items():
        if gid.startswith("_") or goal.status != "pending":
            continue
        store.start_progress(gid, node_id)
        store.update_goal(gid, expected={"pending"}, status="running")
        def on_step(line, _gid=gid):
            store.append_progress(_gid, line)
        result, trace, ok = execute_goal(node, goal, on_step=on_step)
        goal.result = result
        if trace:
            goal.result += "\n\n[工具轨迹]\n" + "\n".join(trace)
        v = verify(node, goal)
        if v is not None:
            passed, vout = v
            block = f"\n\n[验收兜底]\n{'通过' if passed else '未通过'}：{vout}"
            marker = "\n\n[工具轨迹]\n"
            if marker in goal.result:
                head, tail = goal.result.split(marker, 1)
                goal.result = head + block + marker + tail
            else:
                goal.result += block
            store.append_progress(gid, f"[验收兜底] {'通过' if passed else '未通过'} → {vout[:160]}")
            if not passed:
                ok = False
                store.add_lesson(gid, node_id, goal.intent, "承载层验收命令未通过", vout[:4000])
        c = conclusion_self_check(goal, node)
        if c is not None:
            cpassed, cout = c
            block = f"\n\n[结论自检]\n{'通过' if cpassed else '未通过'}：{cout}"
            marker = "\n\n[工具轨迹]\n"
            if marker in goal.result:
                head, tail = goal.result.split(marker, 1)
                goal.result = head + block + marker + tail
            else:
                goal.result += block
            store.append_progress(gid, f"[结论自检] 未通过 → {cout[:160]}")
            if not cpassed:
                ok = False
                store.add_lesson(gid, node_id, goal.intent,
                                 "结论自检：目标语义未完全落地", cout[:4000])
        goal.status = "executed" if ok else "failed"
        achieved, achieved_by = adjudicate(v, c, goal)
        goal.achieved, goal.achieved_by = achieved, achieved_by
        if achieved == "verified" and ok and store.get_config("auto_accept_verified", "1") == "1":
            goal.status = "accepted"
            store.append_progress(gid, f"[自动裁决] 判据齐备 → accepted：{achieved_by[:120]}")
        parent = node.parent
        if ok and parent is not None:
            goal.success_criteria = suggest_criteria(tree, node, goal)
        store.update_goal(gid, status=goal.status, result=goal.result,
                          success_criteria=goal.success_criteria,
                          achieved=goal.achieved, achieved_by=goal.achieved_by)
        store.finish_progress(gid, goal.status)
        try:
            write_result_file(node, goal)
        except OSError as e:
            print(f"[result] 结论落盘失败 {gid}: {e}", flush=True)
        # 结论暴露"工具通道不足"时自动沉淀成教训，让监管下一轮自己调规范，不需要人工诊断
        head = goal.result.split("\n\n[工具轨迹]\n")[0]
        if any(m in head for m in ("未被本节点规范开启的通道允许", "工具 run_command 未被",
                                   "通道未开放", "仅开放")):
            store.add_lesson(gid, node_id, goal.intent,
                             "承载层：结论暴露工具通道不足，需 tune_rules 开启对应 connect_* 规范",
                             head[:4000])
        done[gid] = goal.result[:100]
    return done


def execute_parallel(tree: Tree, node_ids: list[str], max_workers: int = 3) -> dict:
    """并行执行多个叶子节点的 pending 目标。

    共享同一 tree 快照（不同 node 的 Goal 互不相交），靠局部 SQLite 写落库；
    决策步的 _finish 全量 save 拿到的是已更新的快照，不会出现 lost update。
    """
    if not node_ids:
        return {}
    done = {}
    with ThreadPoolExecutor(max_workers=min(max_workers, len(node_ids))) as pool:
        futures = {pool.submit(execute_node, tree, nid): nid for nid in node_ids}
        for f in as_completed(futures):
            nid = futures[f]
            try:
                done.update(f.result())
            except Exception as e:
                msg = f"[exec] 并行节点 {nid} 失败：{e}"
                print(msg, flush=True)
                try:
                    store.log_service(datetime.now().isoformat(), None, None,
                                      "exec_node_error", msg, 0.0)
                except Exception:
                    pass
    return done


def execute_all(tree: Tree) -> dict:
    """执行树上全部叶子节点的 pending 目标。"""
    done = {}
    for nid, node in tree.nodes.items():
        if not node.children:
            done.update(execute_node(tree, nid))
    return done


def accept(tree: Tree, gid: str) -> bool:
    """发起方验收通过。"""
    for node in tree.nodes.values():
        if gid in node.goals:
            g = node.goals[gid]
            if g.status == "executed":
                g.status = "accepted"
                return True
    return False


def reject(tree: Tree, gid: str) -> bool:
    """发起方验收拒绝 → 目标回到 pending，可被重新执行。"""
    for node in tree.nodes.values():
        if gid in node.goals:
            g = node.goals[gid]
            if g.status == "executed":
                g.status = "pending"
                g.result = ""
                return True
    return False


def refine_goal(node: Node, goal: Goal) -> tuple[bool, str]:
    """子模型自己决定是否采纳父模型的反哺建议，并改写自己的目标。

    父无强制力、只有建议权；采纳权在子模型手里。返回 (是否改写, 原因/新目标)。
    """
    if not goal.clearer:
        return False, "父模型未提供反哺建议"
    client = child_client(node.model)
    system = (
        "你是子模型，对自己的目标负责。父模型给了一条'更明确的目标表述'建议，"
        "但父模型无强制力，采纳权完全在你。若建议确实让目标更清晰且不改变你的职责本质，"
        "采纳它；否则保留原目标。只输出 JSON："
        '{"adopt":true|false,"intent":"最终采用的目标表述","reason":"简短理由"}'
    )
    user = f"原目标：{goal.intent}\n父模型建议：{goal.clearer}"
    import json
    try:
        data = json.loads(client.chat(system, user))
    except (ValueError, json.JSONDecodeError):
        return False, "子模型未给出可解析的判断，保留原目标"
    if data.get("adopt") and data.get("intent"):
        new_intent = data["intent"]
        if new_intent != goal.intent:
            goal.intent = new_intent
            return True, f"采纳：{new_intent}（{data.get('reason','')}）"
    return False, f"未采纳：{data.get('reason', '子模型判断无需改写')}"


def refine_all(tree: Tree) -> list[str]:
    log = []
    for nid, node in tree.nodes.items():
        if node.children:
            continue
        for gid, g in node.goals.items():
            if gid.startswith("_") or not g.clearer:
                continue
            changed, msg = refine_goal(node, g)
            log.append(f"{gid}@{nid}: {msg}")
    return log


def retry(tree: Tree, gid: str) -> bool:
    """把执行失败的目标放回 pending，等待重新执行。"""
    for node in tree.nodes.values():
        if gid in node.goals:
            g = node.goals[gid]
            if g.status == "failed":
                g.status = "pending"
                g.result = ""
                g.success_criteria = []
                return True
    return False


def pending_goals(tree: Tree) -> list[tuple[str, str, str, str]]:
    """列出待执行目标：(gid, node_id, intent, 规格)。"""
    out = []
    for nid, node in tree.nodes.items():
        if node.children:
            continue
        for gid, g in node.goals.items():
            if gid.startswith("_") or g.status != "pending":
                continue
            out.append((gid, nid, g.intent, node.model or HY_CHILD_MODEL))
    return out
