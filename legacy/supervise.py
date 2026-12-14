"""
hytree 监管模型（监管层）—— 定期扫描整个模型树，维护框架结构。

与执行层的分工：
- 监管模型（hy4）：负责维护【整个框架】。定期全树扫描，检查并修正：
    1. 父节点归类是否合理（目标是否挂对了父）；
    2. 节点职责说明（brief）是否需要润色、更贴近"AI 思想"；
    3. 树结构是否需要升级优化（催生父 / 收编游离 / 能力重排 / 清理空节点）；
    4. 为叶子节点分配执行模型规格（hy4 / hy4-flash）——这是监管对执行层的唯一决定权；
    5. 优化节点规范（tune_rules）。
- 执行模型（规格由监管分配）：只执行叶子节点的 pending 目标，不碰框架。

监管只做"维护框架"，不直接执行目标；执行只做"落地目标"，不重组框架。
监管的修改权是全权的：结构、职责(brief)、目标归属与表述都可改（人工标 [人工] 的节点除外）。
"""

from __future__ import annotations

import difflib
import json
import re
import subprocess
import time
from pathlib import Path
from datetime import datetime

from core import Tree
from hunyuan import api_calls, HunyuanClient, HY_SUPERVISOR_MODEL
from protocol import Goal, Node
import store
import rules
import tools
import supervisor_backends


SUPERVISOR_MODEL = HY_SUPERVISOR_MODEL   # 监管模型默认用完整能力模型

# 监管扫描的 system prompt：只维护框架，不执行目标。
SYSTEM_PROMPT = (
    "你是模型树的【监管模型】，负责维护整个模型树的框架结构，不执行具体目标。\n"
    "\n【监管职责】定期扫描整棵树，检查并修正：\n"
    "1. 归类：每个目标的本质是否与它所挂的父节点（及子节点）一致；不一致的重新归类。\n"
    "2. 职责：每个节点的职责说明（brief）是否清晰、准确、贴近该节点的本质；"
    "需要润色时给出更贴切、更聚焦 AI 分工的表述。\n"
    "3. 结构：树是否该升级优化——同类目标是否该催生父、游离节点是否该收编、"
    "子节点能力是否该重排、空节点是否该清理。\n"
    "4. 规格：为每个叶子节点指派执行后端规格（hy4 完整能力 / hy4-flash 轻量 / "
    "workbuddy_cli 无头执行后端，仅目标需要外部服务或多步工具链时才用）。\n"
    "5. 规范：为节点选择/优化规范（规范同时是权重、约束、技能、连接器、插件）。\n"
    "\n【可选动作】只输出一个 JSON：\n"
    '{"action":"abstract"}\n'
    '{"action":"assign"}\n'
    '{"action":"expand","node":"父节点","children":[{"title":"子分工名","brief":"职责说明"},...]}\n'
    '{"action":"merge","node_a":"游离根A","node_b":"游离根B"}\n'
    '{"action":"absorb","node":"游离根","parent":"已有父"}\n'
    '{"action":"rebalance","parent":"父节点"}\n'
    '{"action":"tune_rules","node":"子节点"}\n'
    '{"action":"tune_brief","node":"节点","brief":"润色后的职责说明"}\n'
    '{"action":"briefs","items":[{"node":"节点","brief":"职责说明"},...]}\n'
    '{"action":"plant","node":"叶子节点id（N开头）","intent":"修复目标描述"}\n'
    '{"action":"consolidate","node":"叶子节点id","keep":"保留的gid",'
    '"drop":["待合并gid",...],"intent":"整合后的目标描述"}\n'
    '{"action":"consolidate","node":"叶子节点id","keep":"保留的gid",'
    '"drop":[],"intent":"重新定义后的目标描述"}\n'
    '{"action":"prune","node":"空节点"}\n'
    '{"action":"idle"}\n'
    "\n【约束】\n"
    "- 你只维护框架，绝不执行目标（执行由执行模型负责）。\n"
    "- 归类/结构/职责/规格/规范都可改，但标有 [人工] 的节点由人工搭建："
    "绝对不可 prune、不可改动其结构；其职责说明（brief）与标题是人工设定的语义，"
    "除非明显缺失或自相矛盾，否则不要改动。"
    "唯一例外是 expand：可以在 [人工] 父节点下【新增】缺失的子节点，但绝不删除或改动已有子节点。\n"
    "- tune_brief 只在职责说明缺失、含糊、或与节点实际目标明显不符时使用；"
    "给出一段更清晰、更贴近 AI 分工的职责说明。\n"
    "- 【关键】标题是节点职责的核心语义锚点：润色 brief 必须紧扣标题的含义，"
    "标题已明确表达职责时，brief 只能是对标题的补充与细化（如展开工作范围、交付物），"
    "绝不可把职责改成与标题无关的内容。标题缺省时，才依据父节点归类与自身目标推断职责。\n"
    "- expand 用于把【子分工不完整】的父节点向下补全一层子节点："
    "依据父节点标题/职责与领域常识，规划合理的直接子分工，每个子节点给出 title（简短中文名）"
    "与 brief（该子分工的职责说明）。只补【缺失】的，不覆盖已有人工细化过的子节点；"
    "子节点数已达合理分工数（4 个及以上）的父节点不要 expand。一次只 expand 一个父节点的一层，"
    "更深层的细分由后续扫描继续。子节点职责是否齐全【不是】expand 的前置条件。\n"
    "- merge 只用于两个游离根催生新父；absorb 把游离节点收编进已有父；"
    "rebalance 只在目标重心明显漂移时用。\n"
    "- 【修复目标与近期尝试】是承载层给出的客观事实：判断『是否已派发/是否重复派发』只以它为准，"
    "不要因为【最近历史动作】里出现过 plant 就推断已经派发过。\n"
    "- 该段里已有 [failed] 的同类尝试时：若没有新的修复策略，不要简单重复 plant；"
    "确需重派时 intent 必须写清上次失败原因与本次策略差异。\n"
    "- 标有 [熔断] 的节点表示承载层已禁止自动维护：不要对它 plant / tune_rules / tune_brief，"
    "也不要为了绕过熔断去 expand 或换节点重复派发同一编译错误。"
    "对该【熔断节点】选 idle，让人工先修复编译根因或清理失败目标；"
    "熔断只约束该节点，不阻止处理【已执行目标结论摘要】里其它节点的未完成事项。\n"
    "- 【编译状态】是承载层给出的只读工程状态，不是分工，也不是框架维护事项："
    "编译错误/构建失败有唯一客观判据（编译检查 exit=0），不需要模型翻译成目标描述。"
    "【绝对禁止】为编译错误或构建失败 plant 修复目标，也不要用 expand / tune_brief / tune_rules "
    "绕道把报错塞进树或职责里；每次执行后的 verify() 验收兜底已经是硬门禁，"
    "编译错误由人工或构建流程修复，结论与错误详情留在结论文件供查阅。\n"
    "- 【验收失败教训】是人工拒绝执行结果时沉淀的硬事实。某节点若因同类问题被拒，"
    "应优先用 tune_rules / briefs 把教训写成规范或职责要求（例如要求改动覆盖枚举、"
    "Provider 注册、CLI 校验、配置表等整条链路并自测编译），或在 tune_brief 里列清交付物；"
    "不要视而不见，也不要在教训未消化前反复 expand 同一分支。\n"
    "- 【已执行目标结论摘要】是承载层给出的客观事实：executed 只代表执行流程跑完，"
    "不代表目标达成；[failed] 是承载层判定的语义失败（含职责要求改动、结论却声明未改文件），"
    "同样是未完成事项，但优先 consolidate 重新定义或 tune_brief 写清交付物，不要简单追加重复副本。"
    "[执行异常]（超时、通道被拒等）由承载层告警与自动重排队处理，不要为它 plant 补齐目标。"
    "- 【已执行目标结论摘要】里 [语义失败] 的目标（且该节点未 [熔断]）："
    "必须用 consolidate 对它做单目标重新定义（drop=[]，keep=该 gid），"
    "intent 必须写清①要修什么与具体交付物 ②如何验收 ③上次失败原因与本轮策略差异；"
    "承载层会清空旧结论与判据并把它重新排队。不要 plant 新副本，也不要原样重跑同一 intent，"
    "更不要用 tune_rules / tune_brief 代替重新定义。"
    "摘要里出现「目标未完全落地」「目标未完成」等措辞时，"
    "该目标所属节点视为【未完成事项】，必须优先处理：用 plant 在该叶子节点下派发补齐目标"
    "（intent 写清上轮结论里已落地与未落地的部分、本轮需补齐的具体交付物），"
    "或用 tune_brief / tune_rules 把交付物要求写成职责或规范。"
    "不要因为状态是 executed 就认为无需维护，也不要在该事项未处理前选 idle；"
    "已完成的目标不要重复处理。\n"
    "- 【验收失败教训】里 reason 含「结论暴露工具通道不足」时，说明该节点的规范没开放所需工具："
    "必须优先用 tune_rules 给该节点挂上对应 connect_* 规范（如 connect_fs / connect_shell / "
    "connect_tapd）并保留必要约束规范，不要 plant 新目标、不要 expand、不要改 brief；"
    "该事项未处理前不要选 idle。这与【工具通道状态】段的『通道不可达』不同："
    "前者是规范缺口（监管职责），后者是基础设施问题（不触发动作）。\n"
    "- plant 前必须同时看【修复目标与近期尝试】与【已执行目标结论摘要】：同一节点已有语义等价目标"
    "（不论 pending / running / failed / executed）时不得再 plant；已有多个『补齐…未完成』类目标时，"
    "说明需求被拆成了多份副本，应合并/重新定义目标（或 tune_brief 写清交付物），不要追加第 N 份。"
    "承载层会拒绝重复 plant，此时改用 idle、tune_rules 或 tune_brief，不要反复尝试 plant。\n"
    "- 同一节点已有多份语义重复的『补齐…未完成』目标时，优先用 consolidate 合并成一份并重新定义 intent"
    "（整合各轮的已落地/未落地/失败原因）；不得再 plant 新副本。\n"
    "- 【工具通道状态】是承载层周期性探测的只读事实，标明各工具通道可达/不可达与耗时。"
    "它是基础设施状态，不是分工，也不是框架维护事项：【绝对禁止】因通道不可达 plant 修复目标，"
    "也不要用 expand / tune_brief / tune_rules 绕道去『修通道』；通道问题由承载层或人工处理，"
    "该段不改变【优先做最需维护的一步】的判断顺序。\n"
    "- 【外部依据】是承载层从 iWiki 文档、企业微信文档/聊天整理、人工笔记等来源拉取的客观事实，"
    "与【工程事实】同级：判断节点归属、职责梳理、子分工命名、规范选择时可以引用并注明来源；"
    "与【工程事实】冲突时以【工程事实】为准。不要凭空编造外部文档或聊天内容。\n"
    "- 【关键】子节点生成依据优先取【工程事实】：真实存在的顶层/二级目录与模块名，"
    "以及【节点代码锚点】里该路径下的子目录、文件名，是命名子分工与写职责说明的首选素材；"
    "没有对应工程项时才可依据领域常识，且只能写通用职能名，绝不编造工程里不存在的模块名。"
    "生成前先看该父节点的 已有子分工，只补语义不重叠的，一次最多 4 个新子分工。\n"
    "- briefs 用于批量补齐【职责缺失】的节点：一次最多 8 个，只填 职责=<缺失> 的节点，"
    "已有职责的节点绝对不要放进 items。每段 brief 必须紧扣该节点标题的含义，"
    "写清工作范围与交付物，不得改成与标题无关的内容。\n"
    "- 【优先做最需维护的一步】按此顺序判断：\n"
    "  0) [语义失败] 目标 → consolidate 单目标重新定义（drop=[]）；"
    "同节点有多份语义重复目标 → consolidate 合并并重新定义（最高优先级）；\n"
    "  1) 【已执行目标结论摘要】有未完成事项且该节点未 [熔断] → plant 补齐目标"
    "或 tune_brief / tune_rules 写清交付物；\n"
    "  2) 有游离节点 → 先归类（merge/absorb）；\n"
    "  3) briefs（补职责）与 expand（补子分工）是两条并行的维护线，必须【交替推进】："
    "若最近动作里有 briefs 则本轮优先 expand，若最近动作里有 expand 或还没有任何动作"
    "且【维护摘要】有建议 expand 的父节点，则本轮优先 expand；否则用 briefs 批量补职责。"
    "不要连续多轮只做其中一件，职责缺失未清零不代表不能 expand。\n"
    "  4) 有未指派规格 → assign；\n"
    "  5) 单个职责含糊 → tune_brief；有空节点 → prune；\n"
    "  6) 以上都无事可做时才 idle。职责缺失未清零、或仍有建议 expand 的父节点时不要选 idle。\n"
    "- 不要重复历史里已做过的相同动作；已有职责的人工节点不要再 tune_brief。\n"
)


def supervisor_client(**kwargs) -> HunyuanClient:
    return HunyuanClient(model=SUPERVISOR_MODEL, **kwargs)


_FACT_SKIP = {".svn", ".git", "Library", "Temp", "obj", "Logs", "Build", "Builds",
              ".vs", ".idea", "UserSettings", "MemoryCaptures", "__Deprecated"}
_FACT_CACHE = {"root": "", "ts": 0.0, "text": ""}
_CHECK_CACHE = {"ts": 0.0, "text": ""}
_EXT_CACHE = {"ts": 0.0, "text": ""}
_CHANNEL_CACHE = {"ts": 0.0, "text": ""}
_CHANNEL_CHECKS = [
    ("CrashSight MCP", "crashsight_mcp", {"method": "who_am_i", "params": {}}),
    ("iWiki MCP", "iwiki_mcp", {"method": "getMySpaces", "params": {"type": "manage"}}),
    ("PerfSight MCP", "perfsight_mcp", {"method": "check_system_status", "params": {}}),
]


def channel_status() -> str:
    """承载层周期性探测工具通道可达性，作为只读客观事实交给监管。

    不依赖模型自觉去"试一下能不能连上"；探测失败只如实标注，不触发任何维护动作。
    """
    try:
        ttl = float(store.get_config("channel_check_interval", "600") or 600)
    except ValueError:
        ttl = 600.0
    now = time.time()
    if _CHANNEL_CACHE["text"] and now - _CHANNEL_CACHE["ts"] < ttl:
        return _CHANNEL_CACHE["text"] + "\n（缓存结果，未重新探测）"
    lines = []
    for name, tool, args in _CHANNEL_CHECKS:
        t0 = time.time()
        try:
            r = tools.execute(tool, args, {}) or ""
            bad = r.lstrip().startswith("错误：") or "Authentication required" in r
            summary = r.replace("\n", " ").strip()[:160]
            lines.append(f"- [{'不可达' if bad else '可达'}] {name}（{time.time()-t0:.1f}s）：{summary}")
        except Exception as e:
            lines.append(f"- [不可达] {name}（{time.time()-t0:.1f}s）：探测异常 {e}")
    text = "\n".join(lines) or "（无可探测通道）"
    _CHANNEL_CACHE.update(ts=now, text=text)
    return text


def external_facts() -> str:
    """承载层拉取外部知识来源作为客观依据。

    两种来源可叠加：
      external_facts_command —— 本机命令输出（如 wecom-cli doc 搜索、iWiki 检索脚本）
      external_facts_file    —— 本地文件（由主会话把 iWiki 文档/企微聊天整理写入）
    返回空串表示未配置，不注入 prompt。
    """
    cmd = store.get_config("external_facts_command", "").strip()
    file = store.get_config("external_facts_file", "").strip()
    if not cmd and not file:
        return ""
    try:
        ttl = float(store.get_config("external_facts_ttl", "600") or 600)
    except ValueError:
        ttl = 600.0
    now = time.time()
    if _EXT_CACHE["text"] and now - _EXT_CACHE["ts"] < ttl:
        return _EXT_CACHE["text"]
    parts = []
    if file:
        try:
            p = Path(file)
            if p.is_file():
                parts.append(f"[文件 {p.name}]\n"
                            + p.read_text(encoding="utf-8", errors="replace")[:12000])
            else:
                parts.append(f"[文件缺失] {file}")
        except OSError as e:
            parts.append(f"[文件读取失败] {e}")
    if cmd:
        try:
            timeout = float(store.get_config("external_facts_timeout", "120") or 120)
            r = subprocess.run(cmd.replace("{workspace}", str(tools.workspace())),
                               shell=True, cwd=str(tools.workspace()),
                               capture_output=True, text=True, timeout=timeout)
            out = (r.stdout or "") + (("\n[stderr]\n" + r.stderr) if r.stderr else "")
            parts.append("[命令输出]\n" + out[:12000])
        except (subprocess.TimeoutExpired, OSError, ValueError) as e:
            parts.append(f"[命令失败] {e}")
    text = "\n\n".join(parts)
    _EXT_CACHE.update(ts=now, text=text)
    return text


def compile_status() -> str:
    """承载层周期性跑编译检查，把客观编译状态交给监管模型（不依赖模型自觉）。"""
    cmd = (store.get_config("compile_check_command", "").strip()
           or store.get_config("verify_command", "").strip())
    if not cmd:
        return "（未配置编译检查命令）"
    try:
        ttl = float(store.get_config("compile_check_interval", "600") or 600)
        timeout = float(store.get_config("verify_timeout", "300") or 300)
    except ValueError:
        ttl, timeout = 600.0, 300.0
    now = time.time()
    if _CHECK_CACHE["text"] and now - _CHECK_CACHE["ts"] < ttl:
        return _CHECK_CACHE["text"] + "\n（缓存结果，未重新编译）"
    try:
        p = subprocess.run(cmd.replace("{workspace}", str(tools.workspace())),
                           shell=True, cwd=str(tools.workspace()),
                           capture_output=True, text=True, timeout=timeout)
        out = (p.stdout or "") + (("\n[stderr]\n" + p.stderr) if p.stderr else "")
        text = ("[PASS] 编译检查通过" if p.returncode == 0 else "[FAIL] 编译检查失败")
        text += f"（exit={p.returncode}）\n" + out[:6000]
    except subprocess.TimeoutExpired:
        text = "[FAIL] 编译检查超时"
    except OSError as e:
        text = f"[FAIL] 编译检查无法执行：{e}"
    _CHECK_CACHE.update(ts=now, text=text)
    return text


def _subdirs(p: Path, limit: int = 40) -> list[str]:
    try:
        return [d.name for d in sorted(p.iterdir())
                if d.is_dir() and not d.name.startswith(".") and d.name not in _FACT_SKIP][:limit]
    except OSError:
        return []


def engineering_facts(tree: Tree) -> str:
    """承载层预取工作副本的真实目录/模块名，作为监管 expand/briefs 的命名依据。"""
    root = tools.workspace()
    now = time.time()
    if _FACT_CACHE["root"] == str(root) and now - _FACT_CACHE["ts"] < 300:
        return _FACT_CACHE["text"]
    lines = [f"工作副本根：{root}"]
    tops = _subdirs(root)
    lines.append("顶层目录：" + ", ".join(tops))
    for name in tops[:12]:
        sub = _subdirs(root / name)
        if sub:
            lines.append(f"{name}/：" + ", ".join(sub))
    # 编译错误里给的是包级/模块级路径，只靠顶层二级目录无法把错误映射到节点
    for sub in ("Program/GameScripts/Packages",
                "Program/GameScripts/Assets/Editor/ArtTools",
                "Project/Assets", "Tools"):
        base = root / sub
        if base.is_dir():
            dirs = _subdirs(base, 40)
            if dirs:
                lines.append(f"{sub}/ 模块：" + ", ".join(dirs))
    prog = root / "Program"
    if prog.is_dir():
        csprojs = [f.name for f in sorted(prog.iterdir()) if f.suffix == ".csproj"]
        if csprojs:
            lines.append("Program/ 工程文件：" + ", ".join(csprojs[:30]))
    pat = re.compile(r"[A-Za-z]:[\\/][^\s\"'，。；]+")
    anchors = {}
    for nid, node in tree.nodes.items():
        for m in pat.findall(node.brief or ""):
            try:
                p = Path(m.rstrip('\\/"')).resolve()
                if p.is_dir() and (root == p or root in p.parents):
                    anchors.setdefault(nid, p)
            except (OSError, ValueError):
                continue
    if anchors:
        lines.append("【节点代码锚点（职责说明里的真实路径）】")
        for nid, p in list(anchors.items())[:8]:
            sub = _subdirs(p, 20)
            try:
                files = [f.name for f in sorted(p.iterdir()) if f.is_file()][:12]
            except OSError:
                files = []
            rel = p.relative_to(root) if p != root else Path(".")
            lines.append(f"{nid} -> {rel}"
                         + (f"；子目录：{', '.join(sub)}" if sub else "")
                         + (f"；文件：{', '.join(files)}" if files else ""))
    text = "\n".join(lines)
    _FACT_CACHE.update(root=str(root), ts=now, text=text)
    return text


REPAIR_FAIL_LIMIT = 3
_COMPILE_ERR = re.compile(r"CS\d{3,}|修复编译错误|修复编译检查|编译检查失败|"
                          r"CommandNotFoundException|Build failed", re.I)


def conclusion_digest(tree: Tree, limit: int = 8) -> str:
    """承载层客观事实：已结束目标（executed / failed）的结论摘要。

    executed 只代表执行流程完成，不代表目标达成；failed 是承载层判定的语义失败。
    把结论正文交给监管，避免"结论说没落地、状态却是 executed"或失败目标从视野里消失。
    """
    out = []
    for node in tree.nodes.values():
        for gid, g in node.goals.items():
            if gid.startswith("_") or g.status not in ("executed", "failed") or not g.result:
                continue
            head = g.result.split("\n\n[工具轨迹]\n")[0].strip().replace("\n", " ")
            label = f"{g.id} @ {node.node_id}({node.data.get('_title', '')})"
            blocked = any(m in head for m in ("未被本节点规范开启的通道允许",
                                              "工具 run_command 未被", "通道未开放", "仅开放"))
            kind = "[语义失败]" if g.achieved == "failed" else (
                "[执行异常]" if g.status == "failed" else "")
            out.append(f"- [{g.status}]{kind}{' [通道阻塞]' if blocked else ''} {label}：{head[:220]}")
    return "\n".join(out[:limit]) or "（无）"


def failure_counts(tree: Tree) -> dict[str, int]:
    """每节点已失败的修复类目标数，用于承载层熔断。"""
    marks = ("修复", "编译错误", "CS0", "验证 exit")
    out: dict[str, int] = {}
    for node in tree.nodes.values():
        n = 0
        for gid, g in node.goals.items():
            if gid.startswith("_") or g.status != "failed":
                continue
            if g.origin == "supervisor" or any(k in g.intent for k in marks):
                n += 1
        if n:
            out[node.node_id] = n
    return out


def repair_limit() -> int:
    try:
        return max(1, int(store.get_config("repair_fail_limit", "") or REPAIR_FAIL_LIMIT))
    except ValueError:
        return REPAIR_FAIL_LIMIT


def goal_core(intent: str) -> str:
    """剥掉『补齐上轮 gXX/gYY 仍未完成的…』这类轮次前缀，得到需求核心片段。"""
    s = re.sub(r"^补齐(?:上轮)?\s*(?:g\d+[/、, ]?)+\s*(?:仍)?未完成(?:的)?", "", intent.strip())
    s = re.split(r"[。；]", s)[0]
    return s.replace("归属依据", "").strip()[:300]


def is_fused(tree: Tree, nid: str) -> bool:
    return failure_counts(tree).get(nid, 0) >= repair_limit()


def pending_repairs(tree: Tree) -> str:
    """承载层客观事实：树上修复类目标的状态与近期失败尝试。

    判断"是否已派发/是否重复派发"只以这段为准，避免监管从历史动作里出现 plant 就误判，
    也避免失败一次就无限重派同类目标。
    """
    out = []
    marks = ("修复", "编译错误", "CS0", "验证 exit")
    fused_counts = failure_counts(tree)
    limit = repair_limit()
    for node in tree.nodes.values():
        for gid, g in node.goals.items():
            if gid.startswith("_") or g.status not in ("pending", "failed", "executed"):
                continue
            if g.origin != "supervisor" and not any(k in g.intent for k in marks):
                continue
            label = f"{g.id} @ {node.node_id}({node.data.get('_title', '')})"
            fused = fused_counts.get(node.node_id, 0) >= limit
            line = f"- [{g.status}]{'[熔断]' if fused else ''} {label}：{g.intent[:120]}"
            if g.status == "failed" and g.result:
                line += "；上次结论：" + g.result.split("[工具轨迹]")[0].strip()[:100]
            out.append(line)
    return "\n".join(out) or "（无）"


def render_scan(tree: Tree) -> str:
    """给监管模型看的全树视图：含归类、职责(brief)、规格、目标、结构。

    比执行层视图更全：监管要看职责与归类，才能判断是否需要维护。
    """
    lines = []
    for r in tree.roots:
        _render_scan(lines, r, 0)
    label = lambda n: f"{n.node_id}({n.data.get('_title') or n.node_id})"
    missing = [label(n) for n in tree.nodes.values() if not n.brief]
    thin = [label(n) for n in tree.nodes.values() if n.children and len(n.children) < 4]
    bare = [label(n) for r in tree.roots for n in r.children if not n.children]
    lines.append("")
    lines.append(f"【维护摘要】职责缺失 {len(missing)}/{len(tree.nodes)} 个节点：" + (", ".join(missing) or "无"))
    lines.append(f"【建议 expand 的父节点】{len(thin)} 个（子节点少于 4）：" + (", ".join(thin) or "无"))
    lines.append(f"【仍无子分工的一级分工】{len(bare)} 个：" + (", ".join(bare) or "无"))
    return "\n".join(lines) if lines else "（空树）"


def _render_scan(lines: list[str], node, depth: int):
    pad = "  " * depth
    role = "父" if node.children else "叶"
    if node.data.get("_manual"):
        role += "[人工]"
    title = node.data.get("_title", "")
    # 标题是节点最核心的语义锚点（如「合线」= 美术资源合并到不同版本），必须展示给监管模型
    title_txt = f" 标题={title}" if title else ""
    brief = f" 职责={node.brief[:60]}" if node.brief else " 职责=<缺失>"
    abs_ = node.data.get("_abstraction")
    category = f" 归类={abs_.category}" if abs_ else ""
    spec = f" 规格={node.model or '未指派'}" if not node.children else ""
    if node.children:
        missing = sum(1 for c in node.children if not c.brief)
        names = ",".join(c.data.get("_title", "") or c.node_id for c in node.children)
        spec += f" 子分工={len(node.children)}个/缺职责={missing}个 已有子分工={names}"
    real_goals = [g for gid, g in node.goals.items() if not gid.startswith("_")]
    goals = " 目标=" + (",".join(f"{g.id}:{g.intent[:40]}[{g.status}]" for g in real_goals) or "无")
    lines.append(f"{pad}[{role}] {node.node_id}{title_txt}{spec}{category}{brief}{goals}")
    for c in node.children:
        _render_scan(lines, c, depth + 1)


def _apply_expand(tree: Tree, action: dict) -> str:
    """把父节点向下补全一层子节点（每个子节点带 title + brief）。

    只补缺失的：已存在同名 title 的子节点跳过，不覆盖人工细化的部分。
    """
    from decide import next_tree_id
    nid = action.get("node", "")
    parent = tree.nodes.get(nid)
    if parent is None:
        return f"expand 无效：{nid} 不存在"
    children = action.get("children") or []
    if not isinstance(children, list) or not children:
        return f"expand 无效：children 为空"
    children = children[:4]

    _suffix = ("管理", "配置", "系统", "优化", "工具", "开发", "模块", "中心", "分析", "处理")
    def _norm(s):
        for w in _suffix:
            s = s.replace(w, "")
        return s.strip()
    def _similar(a, b):
        x, y = _norm(a), _norm(b)
        return bool(x and y and (x in y or y in x)) or \
            difflib.SequenceMatcher(None, a, b).ratio() >= 0.8

    existing_titles = {c.data.get("_title", "") for c in parent.children}
    created = []
    skipped = []
    for spec in children:
        if not isinstance(spec, dict):
            continue
        title = (spec.get("title") or "").strip()
        brief = (spec.get("brief") or "").strip()
        if not title:
            continue
        # 同名或语义近似（如「活动上下架」vs「上下架管理」）都跳过
        if title in existing_titles or any(_similar(title, t) for t in existing_titles):
            skipped.append(title)
            continue
        new_id = next_tree_id(tree, "N")
        child = Node(new_id, layer=parent.layer + 1)
        child.data["_title"] = title
        child.data["_manual"] = True          # 监管生成的节点也标人工，避免后续被自动 prune
        if brief:
            child.brief = brief
        child.parent = parent
        tree.nodes[new_id] = child
        parent.children.append(child)
        existing_titles.add(title)
        created.append(title)

    msg = f"监管：{nid} 补全子分工 {created}" if created else f"监管：{nid} 无需补全（{skipped}）"
    return msg


def apply_supervise_action(tree: Tree, action: dict) -> str:
    """在树对象上应用监管动作。返回描述文本。"""
    kind = action.get("action")

    if kind == "abstract":
        parents = [x for x in tree.nodes.values() if x.children]
        n = tree.reabstract_batch(parents)
        return f"监管：批量抽象 {n} 个子树并反哺"

    if kind == "assign":
        parents = [x for x in tree.nodes.values() if x.children]
        n = tree.decide_models_batch(parents)
        return f"监管：批量指派 {n} 个子模型规格"

    if kind == "consolidate":
        nid = action.get("node")
        node = tree.nodes.get(nid)
        if node is None:
            return f"consolidate 无效：{nid} 不存在"
        if node.children:
            return f"consolidate 无效：{nid} 不是叶子节点（父节点不承接执行目标）"
        keep = (action.get("keep") or "").strip()
        drop = action.get("drop") or []
        intent = (action.get("intent") or "").strip()
        if keep not in node.goals:
            return f"consolidate 无效：保留目标 {keep} 不在 {nid}"
        if not intent:
            return "consolidate 无效：整合后的 intent 为空"
        if not isinstance(drop, list):
            return "consolidate 无效：drop 必须是 gid 列表"
        g = node.goals[keep]
        if not drop and (g.status not in ("failed", "executed") or g.achieved == "verified"):
            return (f"consolidate 跳过：单目标重新定义只适用于未达成的 failed/executed 目标"
                    f"（{keep} 当前 {g.status}/{g.achieved or '未判定'}）")
        done = []
        for gid in drop:
            if gid == keep or gid not in node.goals:
                continue
            if store.delete_goal(gid):
                del node.goals[gid]
                done.append(gid)
        if drop and not done:
            return f"consolidate 跳过：{nid} 无可合并目标"
        g.intent = intent
        g.success_criteria = []
        fields = {"intent": intent, "success_criteria": []}
        # 重新定义后若达成判据未通过，回到待办，让重新定义的目标真正被执行
        if g.status in ("executed", "failed") and g.achieved != "verified":
            g.status, g.result = "pending", ""
            g.achieved, g.achieved_by = "", ""
            fields.update(status="pending", result="", achieved="", achieved_by="")
        store.update_goal(keep, **fields)
        head = (f"监管：{nid} 合并 {','.join(done)} → {keep}，重新定义 intent"
                if done else f"监管：{nid} 重新定义 {keep}（单目标，drop=[]）")
        return f"{head}（状态 {g.status}）：{intent[:80]}"

    if kind == "merge":
        a, b = action.get("node_a"), action.get("node_b")
        parent = tree.discover_commonality(a, b) if a in tree.nodes and b in tree.nodes else None
        return f"监管：催生父 {parent.node_id}（归并 {a}/{b}）" if parent else f"merge 无效：{a}/{b}"

    if kind == "absorb":
        node, parent = action.get("node"), action.get("parent")
        if node in tree.nodes and parent in tree.nodes:
            ok = tree.attach(tree.nodes[node], tree.nodes[parent])
            if ok:
                if tree.nodes[node] in tree.roots:
                    tree.roots.remove(tree.nodes[node])
                return f"监管：收编 {node} → 并入父 {parent}"
            return f"absorb 被父 {parent} 裁决拒绝或层级不合法"
        return f"absorb 无效：{node} 或 {parent} 不存在"

    if kind == "rebalance":
        parent = action.get("parent")
        if parent in tree.nodes:
            tree.rebalance(tree.nodes[parent])
            return f"监管：父 {parent} 能力重排"
        return f"rebalance 无效：{parent}"

    if kind == "expand":
        return _apply_expand(tree, action)

    if kind == "tune_rules":
        nid = action.get("node")
        if nid in tree.nodes:
            if is_fused(tree, nid):
                return f"tune_rules 熔断：{nid} 已有 {failure_counts(tree)[nid]} 个失败修复目标，先处理根因"
            return f"监管：{tree.tune_rules(tree.nodes[nid])}"
        return f"tune_rules 无效：{nid} 不存在"

    if kind == "briefs":
        items = action.get("items") or []
        if not isinstance(items, list):
            items = []
        done, skipped, bad = [], [], []
        for it in items[:8]:
            if not isinstance(it, dict):
                continue
            nid, brief = it.get("node", ""), (it.get("brief") or "").strip()
            node = tree.nodes.get(nid)
            if node is None:
                bad.append(nid)
                continue
            if not brief or node.brief:
                skipped.append(nid)
                continue
            node.brief = brief
            done.append(nid)
        return f"监管：批量补职责 {len(done)} 个 {done}（跳过已有职责 {skipped}，无效 {bad}）"

    if kind == "plant":
        from decide import next_tree_id
        nid, intent = action.get("node", ""), (action.get("intent") or "").strip()
        if not intent:
            return "plant 无效：intent 为空"
        if _COMPILE_ERR.search(intent):
            return ("plant 拒绝：编译错误/构建失败是工程状态，不是分工目标；"
                    "承载层禁止为其派发目标，由人工或构建流程修复（verify 验收兜底已覆盖）")
        node = tree.nodes.get(nid)
        if node is None and nid:
            # 监管模型偶尔把中文标题当 id 填，按标题回查一次
            match = next((x for x in tree.nodes.values()
                          if x.data.get("_title", "") == nid), None)
            if match is not None:
                nid, node = match.node_id, match
        if node is None:
            return f"plant 无效：{nid} 不存在（node 应为 N 开头的节点 id）"
        if node.children:
            return f"plant 拒绝：{nid} 是父节点，修复目标必须挂在叶子节点"
        if is_fused(tree, nid):
            return (f"plant 熔断：{nid} 已有 {failure_counts(tree)[nid]} 个失败修复目标，"
                    "承载层禁止再自动派发；需人工修复根因或清理失败目标")
        # 同节点已有多个『补齐…未完成』类目标时，不再追加第 N 份副本
        followups = [g for gid, g in node.goals.items()
                     if not gid.startswith("_") and g.origin == "supervisor"
                     and ("补齐" in g.intent or "未完成" in g.intent)]
        if len(followups) >= 2:
            return (f"plant 拒绝：{nid} 已有 {len(followups)} 个补齐类目标"
                    f"（{','.join(g.id for g in followups)}），应先合并/重新定义目标，"
                    "不得再追加语义重复的目标")
        a = goal_core(intent)
        for g in node.goals.values():
            if g.id.startswith("_") or g.status == "accepted":
                continue
            b = goal_core(g.intent)
            if not a or not b:
                continue
            if a == b or difflib.SequenceMatcher(None, a, b).ratio() >= 0.7:
                return (f"plant 跳过：{nid} 已有语义等价的 {g.status} 目标 {g.id}（归一化后相似）；"
                        "应合并/重新定义，不要追加副本")
        gid = next_tree_id(tree, "g")
        tree.plant_goal(Goal(id=gid, intent=intent, origin="supervisor"), node_id=nid)
        return f"监管：{nid} 派发修复目标 {gid}（{intent[:60]}）"

    if kind == "tune_brief":
        nid, brief = action.get("node"), (action.get("brief") or "").strip()
        if nid not in tree.nodes:
            return f"tune_brief 无效：{nid} 不存在"
        if not brief:
            return f"tune_brief 无效：brief 为空"
        if is_fused(tree, nid):
            return f"tune_brief 熔断：{nid} 已有 {failure_counts(tree)[nid]} 个失败修复目标，先处理根因"
        node = tree.nodes[nid]
        # 承载层硬防护：人工搭建的节点，已有职责说明时监管不得覆盖。
        # 人工节点的 title/brief 是人工语义，模型凭想象改写会张冠李戴（如把「合线」改成「崩溃排查」）。
        if node.data.get("_manual") and node.brief:
            return f"tune_brief 拒绝：{nid} 为人工节点且已有职责说明，监管不得覆盖"
        old = node.brief
        node.brief = brief
        return f"监管：{nid} 职责说明润色（{old[:20] or '空'} → {brief[:30]}…）"

    if kind == "prune":
        node = action.get("node")
        if node in tree.nodes:
            return f"监管：{tree.prune(node)}"
        return f"prune 无效：{node} 不存在"

    if kind == "idle":
        return "监管：框架无需维护"

    return f"未知监管动作 {kind}"


def supervise_step(tree: Tree, run_id: str | None = None, verbose: bool = True) -> dict:
    """监管模型单步扫描：加载历史 → 监管决定维护动作 → 执行 → 持久化 → 记日志。

    与 decide_step 平行，但职责不同：这里只维护框架，不执行目标。
    """
    t0 = time.time()
    c0 = api_calls()
    rid = run_id or store.get_active_run() or store.create_run()
    hist_rows = store.get_run_history(rid, limit=8)
    tick = (hist_rows[-1]["tick"] + 1) if hist_rows else 1
    # 监管历史用 action 前缀区分，避免与执行层 tick 混在一起
    hist = "\n".join(f"tick {r['tick']}: {r['action']}" for r in hist_rows) or "（无）"

    scan = render_scan(tree)
    facts = engineering_facts(tree)
    lessons = store.all_lessons(8)
    ext = external_facts()
    ext_seg = f"【外部依据（iWiki / 企业微信 / 人工笔记）】\n{ext}\n\n" if ext else ""
    lesson_txt = "\n".join(
        f"- {x['gid']} @ {x['nid']} 目标「{x['intent'][:60]}」被拒"
        + (f"；原因：{x['reason'][:200]}" if x["reason"] else "")
        + (f"；结论摘要：{x['result'].split('[工具轨迹]')[0].strip()[:200]}"
           if x["result"] else "")
        for x in lessons) or "（无）"
    user = (
        f"监管扫描 第 {tick} 步。\n【当前整树结构】\n{scan}\n\n"
        f"【工程事实（工作副本真实目录/模块名）】\n{facts}\n\n"
        f"【工具通道状态（只读事实）】\n{channel_status()}\n\n"
        f"【验收失败教训】\n{lesson_txt}\n\n"
        f"【编译状态】\n{compile_status()}\n\n"
        f"【修复目标与近期尝试】\n{pending_repairs(tree)}\n\n"
        f"【已执行目标结论摘要】\n{conclusion_digest(tree)}\n\n"
        f"{ext_seg}"
        f"【最近历史动作】（不要重复）\n{hist}\n\n"
        f"请依据【监管职责】判断是否需要维护框架，输出一个动作。"
    )
    prompt_len = len(SYSTEM_PROMPT) + len(user)
    action, raw, parse_error = supervisor_backends.resolve_supervisor_backend().decide(
        SYSTEM_PROMPT, user)
    if parse_error:
        msg = f"监管输出无法解析，按 idle 处理：{raw[:80]}"
        return _finish(tree, rid, tick, action, msg, t0, verbose, c0, prompt_len)

    msg = apply_supervise_action(tree, action)
    return _finish(tree, rid, tick, action, msg, t0, verbose, c0, prompt_len)


def _finish(tree, rid, tick, action, msg, t0, verbose, c0, prompt_len=0):
    from decide import merge_external_changes
    handled, rule_nids, op_seqs = merge_external_changes(tree)
    store.save(tree)
    store.clear_deletions(handled)
    store.clear_rule_changes(rule_nids)
    store.clear_tree_ops(op_seqs)
    store.append_tick(rid, tick, action, msg)
    elapsed = time.time() - t0
    calls = api_calls() - c0
    store.log_service(datetime.now().isoformat(), rid, tick,
                      "supervise:" + action.get("action", ""), msg, elapsed, calls, prompt_len)
    if verbose:
        print(f"[supervise] {action.get('action')} → {msg}", flush=True)
    return {"run_id": rid, "tick": tick, "action": action.get("action"),
            "msg": msg, "elapsed": round(elapsed, 2), "prompt_len": prompt_len}
