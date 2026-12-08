"""
hytree 能力目录 —— 父模型为子模型选择 MCP 通道 / 技能 / 规范。

分工：
  MCP    = 工具通道，一组可调用的本地工具（等价于一个 MCP server 暴露的 tools）
  技能   = 工具组合 + 注入子模型提示的操作提示（等价于一个 Skill）
  规范   = 注入子模型 system 的约束文本（等价于 rules）

这三者与模型规格一样，都是父模型依据目标本质行使的决定权；
执行体只在被允许的通道内调用工具，不自行扩张能力。
"""

from __future__ import annotations

# MCP 工具通道：名字 -> 该通道暴露的工具
MCP = {
    "local_fs": ["list_files", "read_file", "write_file"],
    "shell": ["run_command"],
    "web": ["http_get"],
    "agent": ["delegate"],
}

# 技能：工具组合 + 操作提示
SKILLS = {
    "code_search": {
        "tools": ["list_files", "read_file", "run_command"],
        "hint": "代码检索：优先用 findstr/dir 定位文件，再读取相关片段，避免整仓扫描。",
    },
    "vcs_trace": {
        "tools": ["run_command", "read_file"],
        "hint": "版本追溯：用 svn log/diff/info 定位改动，基于提交内容给结论。",
    },
    "web_research": {
        "tools": ["http_get", "read_file"],
        "hint": "网页资料：只读 GET 取证，注明来源，不要编造未取到的内容。",
    },
    "sub_agent": {
        "tools": ["delegate", "run_command"],
        "hint": "复杂任务可派发给独立子 agent，并综合其结论。",
    },
    "file_output": {
        "tools": ["write_file", "read_file"],
        "hint": "需要落地产物时用 write_file 写入 workspace，并在结论中给出路径。",
    },
}

# 规范：注入 system 的约束
RULES = {
    "evidence_only": "结论必须基于工具实际返回值，不得编造；信息不足时明确写出未覆盖的部分。",
    "no_destructive": "禁止执行删除、格式化、覆盖系统文件或修改版本库历史等破坏性命令。",
    "concise": "结论简洁，先给结论再给依据，不写过程复述。",
    "cite_paths": "引用文件时给出完整路径与行号或命令出处。",
}

ALL_TOOLS = sorted({t for tools in MCP.values() for t in tools})


def describe() -> str:
    """给父模型看的能力目录（尽量短，避免 assign 的 prompt 膨胀）。"""
    mcp = ", ".join(f"{k}({','.join(v)})" for k, v in MCP.items())
    skills = ", ".join(SKILLS)
    rules = ", ".join(RULES)
    return (f"可选 MCP 通道：{mcp}\n可选技能：{skills}\n可选规范：{rules}")


def normalize(raw) -> dict:
    """把父模型输出的任意形态收敛成 {model, mcp, skills, rules}。"""
    if isinstance(raw, str):
        return {"model": raw, "mcp": [], "skills": [], "rules": []}
    if not isinstance(raw, dict):
        return {"model": None, "mcp": [], "skills": [], "rules": []}
    def pick(key, catalog):
        v = raw.get(key, [])
        if isinstance(v, str):
            v = [v]
        return [x for x in (v or []) if x in catalog]
    return {
        "model": raw.get("model"),
        "mcp": pick("mcp", MCP),
        "skills": pick("skills", SKILLS),
        "rules": pick("rules", RULES),
    }


def resolve(caps: dict | None) -> tuple[list[str], str, str]:
    """返回 (允许的工具名, 技能提示, 规范文本)。未选择时默认放开全部工具。"""
    caps = normalize(caps)
    allowed = set()
    for m in caps["mcp"]:
        allowed.update(MCP[m])
    for s in caps["skills"]:
        allowed.update(SKILLS[s]["tools"])
    if not allowed:
        allowed = set(ALL_TOOLS)   # 父未指定能力时保持"发挥最大能力"
    hints = [SKILLS[s]["hint"] for s in caps["skills"]]
    rules = [RULES[r] for r in caps["rules"]]
    return sorted(allowed), "\n".join(hints), "\n".join(rules)
