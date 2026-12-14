"""
hytree 子模型 runtime（承载基础设施层）—— tool-use 循环。

用"纯文本 JSON 工具协议"，不依赖模型原生 function calling，
因此对 hy4 / hy4-flash 都可靠。流程：
  模型输出 JSON 工具调用 → runtime 执行 → 结果回填 → 下一轮，
直到模型输出 {"action":"final","content":"..."} 或触发熔断。

熔断属于基础设施层的硬指标，不参与树的生长逻辑。
"""

from __future__ import annotations

import json
import os
import time
from hunyuan import child_client
import tools
import rules

# 轮数只是死循环兜底，不是额度/预算：结束由模型输出 final 决定。
MAX_STEPS = int(os.environ.get("HYTREE_MAX_STEPS", "60"))
STALL_LIMIT = int(os.environ.get("HYTREE_STALL_LIMIT", "3"))
MAX_SECONDS = float(os.environ.get("HYTREE_RUN_TIMEOUT", "900"))


SYSTEM_TEMPLATE = """你是模型树中的子模型，负责聚焦事务本身、发挥最大能力、对结果负责。
你可以使用工具来真正完成任务（而不是只给建议）。

【可用工具】
{tools}

【输出协议】只输出一个 JSON，不要输出其他文字：
需要调用工具时：{{"action":"call","tool":"工具名","args":{{...}}}}
可以直接给出最终结论时：{{"action":"final","content":"最终答案"}}

【运行环境】
- 操作系统 Windows；run_command 走 cmd.exe，不是 bash 也不是 PowerShell。
- 只能用 cmd 语法：用 & 或 && 连接命令，用 dir / type / cd /d；
  不要用 pwd、uname、ls -la、head、tail、wc，也不要用分号连接。
- 当前工作目录是 workspace（{workspace}）；可用绝对路径访问其它盘，如 cd /d E:\\OSGame。
- 命令或参数里含 & 或空格时要用双引号包裹。
- run_command 单次超时 {cmd_timeout} 秒；一条命令里不要同时做大范围扫描
  （如全引擎 findstr /s）与多个 svn diff，拆成小命令分步执行。

规则：
- 需要真实数据/执行结果时，必须调用工具，不要编造。
- 每次只调用一个工具；工具结果会回填给你，再决定下一步。
- 直接围绕目标取数，不要探索无关文件。
- 工具调用次数由你自主决定；确认目标已落地后输出 final 结束，不要重复调用同一工具。
- 最终结论只写两节，不写过程复述、原因分析或工具调用清单：
  【改动】逐项列出实际修改/新增的文件（完整路径）与关键改动点；没有落地任何改动就明确写"未改动任何文件"。
  【验收】给出可执行的验收步骤（编译/构建命令、检查项、预期结果），并列出本次未验证或有风险的部分。
"""


def _parse(raw: str) -> dict | None:
    try:
        start = raw.index("{")
        end = raw.rindex("}") + 1
        return json.loads(raw[start:end])
    except (ValueError, json.JSONDecodeError):
        return None


def _looks_like_call(raw: str) -> bool:
    """协议输出但 JSON 损坏：不能当成自由文本结论。"""
    s = raw.strip()
    return '"action"' in s and ('"call"' in s or '"tool"' in s)


def run(goal: str, model: str, scope: list[str] | None = None,
        max_steps: int = MAX_STEPS, verbose: bool = False,
        clearer: str = "", rules_text: str = "",
        allowed: list[str] | None = None,
        plugins: list[str] | None = None,
        brief: str = "", on_step=None,
        lessons: list[dict] | None = None) -> tuple[str, list[str], bool]:
    """执行一个目标，返回 (最终结论, 工具轨迹, 是否正常完成)。

    model 由父模型指派的规格决定（唯一的决定权在这里被消费）。
    brief 是本节点的自定义规范/职责说明，注入 system 作为背景设定。
    """
    client = child_client(model)
    allowed = allowed if allowed is not None else list(tools.REGISTRY)
    def describe_allowed() -> str:
        return "\n".join(f"- {n}: {tools.REGISTRY[n]['desc']}（参数 {tools.REGISTRY[n]['args']}）"
                         for n in allowed if n in tools.REGISTRY)
    system = SYSTEM_TEMPLATE.format(tools=describe_allowed(),
                                   workspace=str(tools.workspace()),
                                   cmd_timeout=tools.command_timeout())
    if brief:
        system += "\n\n【本节点职责与背景】\n" + brief
    if rules_text:
        system += "\n\n【本次规范】\n" + rules_text

    trace: list[str] = []

    def _log(line):
        trace.append(line)
        if on_step:
            on_step(line)

    def emit(content, ok):
        # 规范声明的插件在承载层执行（实现放 workspace），不依赖模型自觉
        for name in (plugins or []):
            out = rules.run_plugin(name, content, goal)
            if out:
                _log(f"[插件] {name} → {out[:160]}")
                content += f"\n\n[{name}]\n{out}"
        _log("[完成] 模型给出最终结论" if ok else "[失败] 未能给出最终结论")
        return content, trace, ok

    history = [f"目标：{goal}"]
    if scope:
        history.append(f"边界：{scope}")
    if clearer:
        # 父模型反哺的建议；父无强制力，采纳权在子模型
        history.append(f"父模型建议的更明确目标表述（仅供参考，采纳权在你）：{clearer}")
    if lessons:
        items = []
        for i, x in enumerate(lessons, 1):
            head = x.get("result", "").split("[工具轨迹]")[0].strip()[:300]
            line = f"{i}. 目标「{x.get('intent', '')}」验收被拒"
            if x.get("reason"):
                line += f"；人工原因：{x['reason']}"
            if head:
                line += f"；上次结论摘要：{head}"
            items.append(line)
        history.append("【本节点历史验收失败教训】（必须避免重犯，落地改动要覆盖上次遗漏项）\n"
                       + "\n".join(items))

    t_start = time.monotonic()
    last_sig = ""
    stall = 0
    read_streak = 0
    reason = "工具调用已达安全上限"
    for step in range(1, max_steps + 1):
        if time.monotonic() - t_start > MAX_SECONDS:
            reason = "执行时长已达上限"
            break
        user = "\n\n".join(history)
        raw = client.chat(system, user)
        action = _parse(raw)
        if action is None:
            if _looks_like_call(raw):
                # 工具调用 JSON 损坏：给一次纠正机会，绝不把畸形 JSON 当结论
                _log("[格式错误] 工具调用 JSON 无法解析，要求模型重新输出")
                history.append(
                    "你上一条输出的工具调用 JSON 格式损坏、无法解析。请重新输出一个合法 JSON："
                    "{\"action\":\"call\",\"tool\":\"工具名\",\"args\":{...}} 或 "
                    "{\"action\":\"final\",\"content\":\"最终答案\"}，不要输出其它文字。")
                continue
            if verbose:
                print(f"  [step {step}] 非协议输出，作为最终答案")
            return emit(raw, True)
        if action.get("action") == "final":
            if verbose:
                print(f"  [step {step}] final")
            return emit(action.get("content", ""), True)
        name = action.get("tool", "")
        args = action.get("args") or {}
        if name not in allowed:
            # 约束落在承载层：提示之外也不允许调用未被规范开启的通道
            result = f"错误：工具 {name} 未被本节点规范开启的通道允许"
        else:
            result = tools.execute(name, args, {"model": model})
        line = f"step {step}: {name}({args}) → {result[:160]}"
        _log(line)
        if verbose:
            print(f"  [{line}]")
        history.append(f"你调用了 {name}({json.dumps(args, ensure_ascii=False)})，结果：\n{result[:3000]}")
        # 软提醒：连续只取证不动手时，把模型从检索循环里拉回来
        read_streak = read_streak + 1 if name in ("read_file", "list_files", "run_command") else 0
        if read_streak and read_streak % 8 == 0:
            history.append("【提醒】你已连续取证多轮。若信息已足够，请立即用 write_file 落地修改，"
                           "然后输出 final 结束；不要继续在只读检索上消耗轮次。")
        sig = name + "|" + json.dumps(args, ensure_ascii=False, sort_keys=True)
        stall = stall + 1 if sig == last_sig else 0
        last_sig = sig
        if stall >= STALL_LIMIT:
            reason = "连续多轮重复调用同一工具"
            break
    # 熔断后仍给一次收尾机会：只要求基于已有信息综合，不再调用工具。
    wrap = (
        f"{reason}。请基于上面已获得的信息直接给出最终结论，"
        "不要再调用工具。只输出 {\"action\":\"final\",\"content\":\"最终答案\"}；"
        "信息不足时明确写出未覆盖的部分，不要编造。"
    )
    raw = client.chat(system, "\n\n".join(history) + "\n\n" + wrap)
    action = _parse(raw)
    _log(f"[收尾] {reason}，基于已有信息综合")
    if action is None:
        if _looks_like_call(raw):
            return emit("收尾时模型输出的工具调用 JSON 格式损坏，未能给出最终结论", False)
        return emit(raw, True)
    if action.get("action") == "final":
        return emit(action.get("content", ""), True)
    return emit(f"{reason}后模型仍尝试调用工具，未能给出最终结论", False)
