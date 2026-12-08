"""
hytree 子模型 runtime（承载基础设施层）—— tool-use 循环。

用"纯文本 JSON 工具协议"，不依赖模型原生 function calling，
因此对 hy4 / hy4-flash 都可靠。流程：
  模型输出 JSON 工具调用 → runtime 执行 → 结果回填 → 下一轮，
直到模型输出 {"action":"final","content":"..."} 或达到 max_steps。

max_steps / 超时属于基础设施层的熔断，不参与树的生长逻辑。
"""

from __future__ import annotations

import json
import os
from hunyuan import child_client
import tools
import rules

MAX_STEPS = int(os.environ.get("HYTREE_MAX_STEPS", "6"))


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
- 直接围绕目标取数，不要探索无关文件；工具轮数有限（{max_steps} 轮）。
- 最终答案应具体、完整、可执行。"""


def _parse(raw: str) -> dict | None:
    try:
        start = raw.index("{")
        end = raw.rindex("}") + 1
        return json.loads(raw[start:end])
    except (ValueError, json.JSONDecodeError):
        return None


def run(goal: str, model: str, scope: list[str] | None = None,
        max_steps: int = MAX_STEPS, verbose: bool = False,
        clearer: str = "", rules_text: str = "",
        allowed: list[str] | None = None, plugins: list[str] | None = None,
        rule_ids: list[str] | None = None) -> tuple[str, list[str], bool]:
    """执行一个目标，返回 (最终结论, 工具轨迹, 是否正常完成)。

    model 由父模型指派的规格决定（唯一的决定权在这里被消费）。
    """
    client = child_client(model)
    allowed = allowed if allowed is not None else list(tools.REGISTRY)
    def describe_allowed() -> str:
        return "\n".join(f"- {n}: {tools.REGISTRY[n]['desc']}（参数 {tools.REGISTRY[n]['args']}）"
                         for n in allowed if n in tools.REGISTRY)
    system = SYSTEM_TEMPLATE.format(tools=describe_allowed(),
                                   workspace=str(tools.workspace()),
                                   max_steps=max_steps,
                                   cmd_timeout=tools.COMMAND_TIMEOUT)
    if rules_text:
        system += "\n\n【本次规范】\n" + rules_text

    trace: list[str] = []

    def emit(content, ok):
        # 规范声明的插件在承载层执行，不依赖模型自觉
        if "write_doc" in (plugins or []) and content:
            path = rules.write_landing_doc(content, goal, model, rule_ids)
            trace.append(f"[插件] 落地文档 → {path}")
            content += f"\n\n落地文档：{path}"
        return content, trace, ok

    history = [f"目标：{goal}"]
    if scope:
        history.append(f"边界：{scope}")
    if clearer:
        # 父模型反哺的建议；父无强制力，采纳权在子模型
        history.append(f"父模型建议的更明确目标表述（仅供参考，采纳权在你）：{clearer}")

    for step in range(1, max_steps + 1):
        user = "\n\n".join(history)
        raw = client.chat(system, user)
        action = _parse(raw)
        if action is None:
            # 模型没按协议输出 → 视为直接给出最终答案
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
        trace.append(line)
        if verbose:
            print(f"  [{line}]")
        history.append(f"你调用了 {name}({json.dumps(args, ensure_ascii=False)})，结果：\n{result[:3000]}")
    # 轮数用尽时再给一次收尾机会：只要求基于已有信息综合，不再调用工具。
    # 否则前面所有取证都白费，直接返回固定失败文本。
    wrap = (
        "工具调用轮数已用尽。请基于上面已获得的信息直接给出最终结论，"
        "不要再调用工具。只输出 {\"action\":\"final\",\"content\":\"最终答案\"}；"
        "信息不足时明确写出未覆盖的部分，不要编造。"
    )
    raw = client.chat(system, "\n\n".join(history) + "\n\n" + wrap)
    action = _parse(raw)
    trace.append("[收尾] 工具轮数用尽，基于已有信息综合")
    if action is None:
        return emit(raw, True)
    if action.get("action") == "final":
        return emit(action.get("content", ""), True)
    return emit("工具轮数用尽后模型仍尝试调用工具，未能给出最终结论", False)
