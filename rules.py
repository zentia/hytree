"""
hytree 规范目录 —— 唯一的节点能力抽象。

一条规范同时是：
  权重   weight      决定注入优先级，也参与父子继承时的强度
  约束   text        注入子模型 system 的约束文本
  技能   hint        可选的操作提示（技能的面向）
 连接器/插件 tools   该规范开启的工具通道（连接器/插件的面向）

不再有并列的 MCP / 技能 / 能力集概念：它们都是规范的面向。
每个节点（含父节点）都有自己的规范；子节点的规范必须考虑父节点的规范，
由 effective() 沿父链合并保证，不依赖模型自觉。
"""

from __future__ import annotations

import os
import re
from datetime import datetime
from pathlib import Path

DOCS_DIR = Path(os.environ.get("HYTREE_DOCS") or (Path(__file__).parent / "doc" / "landing"))

RULES = {
    # --- 纯约束型 ---
    "evidence_only": {
        "weight": 0.9,
        "text": "结论必须基于工具实际返回值，不得编造；信息不足时明确写出未覆盖的部分。",
    },
    "no_destructive": {
        "weight": 1.0,
        "text": "禁止执行删除、格式化、覆盖系统文件或修改版本库历史等破坏性命令。",
    },
    "concise": {
        "weight": 0.4,
        "text": "结论简洁，先给结论再给依据，不写过程复述。",
    },
    "cite_paths": {
        "weight": 0.6,
        "text": "引用文件时给出完整路径与行号或命令出处。",
    },
    "inherit_parent": {
        "weight": 0.8,
        "text": "父节点的规范优先于本节点的判断；冲突时以父为准。",
    },
    # --- 连接器 / 插件型（规范开启工具通道） ---
    "connect_fs": {
        "weight": 0.5,
        "text": "允许通过本地文件通道取证与落地产物。",
        "tools": ["list_files", "read_file", "write_file"],
    },
    "connect_shell": {
        "weight": 0.5,
        "text": "允许通过本地命令通道取证；遵守命令超时与单次范围限制。",
        "tools": ["run_command"],
    },
    "connect_web": {
        "weight": 0.5,
        "text": "允许只读 HTTP GET 取证，需注明来源。",
        "tools": ["http_get"],
    },
    "connect_agent": {
        "weight": 0.5,
        "text": "允许把独立子需求派发给子 agent 并综合其结论。",
        "tools": ["delegate"],
    },
    # --- 技能型（规范带操作提示） ---
    "skill_vcs_trace": {
        "weight": 0.7,
        "text": "以版本库提交记录为主要证据。",
        "hint": "用 svn log/diff/info 定位改动，基于提交内容给结论。",
        "tools": ["run_command", "read_file"],
    },
    "skill_code_search": {
        "weight": 0.7,
        "text": "以本地源码检索为主要证据。",
        "hint": "优先用 findstr/dir 定位文件再读取片段，避免整仓扫描。",
        "tools": ["list_files", "read_file", "run_command"],
    },
    "skill_web_research": {
        "weight": 0.6,
        "text": "以网页资料为主要证据并注明来源。",
        "hint": "只读 GET 取证，不要编造未取到的内容。",
        "tools": ["http_get", "read_file"],
    },
    # --- 插件型（规范声明承载层后处理） ---
    "plugin_landing_doc": {
        "weight": 0.65,
        "text": "最终结论必须落成一份可查阅的 Markdown 文档，并在结论中给出文件路径。",
        "hint": "结论按「目标 / 环境事实 / 结论等级 / 证据 / 待验证项」组织；具体落盘由承载层插件完成。",
        "tools": ["write_file"],
        "plugin": "write_doc",
    },
}

ALL_TOOLS = sorted({t for r in RULES.values() for t in r.get("tools", [])})


def describe() -> str:
    """给父模型看的规范目录（短，避免 assign 的 prompt 膨胀）。"""
    return "可选规范（按权重）：" + ", ".join(
        f"{k}(w={v['weight']})" for k, v in sorted(RULES.items(),
                                                   key=lambda x: -x[1]["weight"]))


def normalize(raw) -> list[str]:
    """把父模型输出收敛成合法的规范 id 列表。"""
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    out = []
    for x in raw:
        if isinstance(x, str) and x in RULES and x not in out:
            out.append(x)
        elif isinstance(x, dict) and x.get("id") in RULES and x["id"] not in out:
            out.append(x["id"])
    return out


def effective(node, inherited: list[str] | None = None) -> list[dict]:
    """沿父链合并规范：父在前、子在后，去重后按权重降序返回条目。

    这样"子节点的规范要考虑父节点的规范"由承载层保证。
    inherited 可由调用方显式给出（例如树对象尚未建立 parent 指针时）。
    """
    chain = []
    if inherited is not None:
        chain.extend(normalize(inherited))
    else:
        ancestors, cur = [], getattr(node, "parent", None)
        while cur is not None:
            ancestors.append(cur)
            cur = getattr(cur, "parent", None)
        for a in reversed(ancestors):
            chain.extend(normalize(a.rules))
    chain.extend(normalize(getattr(node, "rules", [])))
    ids = list(dict.fromkeys(chain))
    return [dict(RULES[x], id=x) for x in sorted(ids, key=lambda x: -RULES[x]["weight"])]


def resolve(node, inherited: list[str] | None = None) -> tuple[str, list[str], list[str]]:
    """返回 (注入 system 的规范文本, 允许的工具名, 启用的插件)。"""
    items = effective(node, inherited)
    lines = []
    for it in items:
        lines.append(f"- [w={it['weight']}] {it['text']}")
        if it.get("hint"):
            lines.append(f"  操作提示：{it['hint']}")
    tools = sorted({t for it in items for t in it.get("tools", [])})
    plugins = [it["plugin"] for it in items if it.get("plugin")]
    return "\n".join(lines), (tools or ALL_TOOLS), plugins


def write_landing_doc(content: str, goal: str, model: str = "",
                      rule_ids: list[str] | None = None) -> str:
    """插件 write_doc：把结论落到 HYTREE_DOCS（默认 doc/landing/）。

    路径由承载层生成、文件名净化，不经过模型的受限工具通道。
    """
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^\w\u4e00-\u9fff-]", "_", goal[:40]).strip("_") or "结论"
    path = DOCS_DIR / f"{datetime.now():%Y%m%d_%H%M%S}_{safe}.md"
    head = (f"# {goal}\n\n"
            f"- 时间：{datetime.now().isoformat(timespec='seconds')}\n"
            f"- 执行规格：{model or '未指派'}\n"
            f"- 有效规范：{', '.join(rule_ids or []) or '（无）'}\n"
            f"- 结论等级：待验收（由发起方判定）\n\n---\n\n")
    path.write_text(head + content, encoding="utf-8")
    return str(path)
