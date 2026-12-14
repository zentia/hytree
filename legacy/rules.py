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

import time

import store
import tools

_CATALOG_CACHE = {"ts": 0.0, "data": None}
CATALOG_TTL = 1.0

# 内置种子：仅在 rule_catalog 为空时写入一次；之后以 SQLite 为唯一真值源。
SEED_RULES = {
    # --- 纯约束型 ---
    "evidence_only": {
        "alias": "证据优先",
        "weight": 0.9,
        "text": "结论必须基于工具实际返回值，不得编造；信息不足时明确写出未覆盖的部分。",
    },
    "no_destructive": {
        "alias": "禁止破坏性操作",
        "weight": 1.0,
        "text": "禁止执行删除、格式化、覆盖系统文件或修改版本库历史等破坏性命令；"
                "正常修改工程代码文件不属于破坏性操作，允许直接改代码落地目标。",
    },
    "edit_code_no_commit": {
        "alias": "直接改代码不提交",
        "weight": 1.0,
        "text": "直接修改工程代码文件来落地目标，改动留在工作副本；禁止执行 svn/git commit、push、"
                "merge 到版本库等提交动作，提交由人工完成。",
        "hint": "先用 read_file 定位现有实现，再用 write_file 修改代码；不要执行任何提交或版本库写入命令。",
    },
    "concise": {
        "alias": "结论简洁",
        "weight": 0.4,
        "text": "结论简洁：只写【改动】（改了哪些文件与改动点）与【验收】（可执行验收步骤、未验证项）两节。每节分条，每条独立成行并以短标签开头（如「文件：」「命令：」「未验证：」），禁止把单据字段、源码路径、过程复述堆成一大段；若确实没有改动，须在【改动】首行明确写「未改动任何文件」。",
    },
    "cite_paths": {
        "alias": "标注路径出处",
        "weight": 0.6,
        "text": "引用文件时给出完整路径与行号或命令出处。",
    },
    "inherit_parent": {
        "alias": "父规范优先",
        "weight": 0.8,
        "text": "父节点的规范优先于本节点的判断；冲突时以父为准。",
    },
    # --- 连接器 / 插件型（规范开启工具通道） ---
    "connect_fs": {
        "alias": "本地文件通道",
        "weight": 0.5,
        "text": "允许通过本地文件通道取证与落地产物。",
        "tools": ["list_files", "read_file", "write_file"],
    },
    "connect_shell": {
        "alias": "本地命令通道",
        "weight": 0.5,
        "text": "允许通过本地命令通道取证；遵守命令超时与单次范围限制。",
        "tools": ["run_command"],
    },
    "connect_web": {
        "alias": "只读网页通道",
        "weight": 0.5,
        "text": "允许只读 HTTP GET 取证，需注明来源。",
        "tools": ["http_get"],
    },
    "connect_agent": {
        "alias": "子agent通道",
        "weight": 0.5,
        "text": "允许把独立子需求派发给子 agent 并综合其结论。",
        "tools": ["delegate"],
    },
    # --- 技能型（规范带操作提示） ---
    "connect_devops": {
        "alias": "蓝盾流水线通道",
        "weight": 0.9,
        "text": "允许通过本机 devops CLI 读取与修改蓝盾流水线编排（保存编排草稿不属于版本库提交动作）；保存草稿前先在结论里写清目标流水线与改动参数，发布正式版本由人工完成。",
        "hint": "用 run_command 调 C:/Python314/python.exe 执行 "
                "C:\\Users\\zentiali\\.workbuddy\\skills\\yongyiduan-1771996416__knot\\scripts\\ 下 CLI："
                "pipeline_client.py 查流水线，pipeline_generate_client.py get-version 读编排、"
                "save-draft 改草稿；鉴权已在该 skill 的 config.json，无需 token。",
    },
    "connect_crashsight": {
        "alias": "CrashSight 数据通道",
        "weight": 0.9,
        "text": "允许通过 CrashSight MCP 只读查询各平台崩溃/卡死/卡顿数据与趋势；"
                "取数后必须注明平台、时间范围与数据来源，不得编造监控数值。",
        "hint": "用 crashsight_mcp 工具，method 为 MCP 工具名、params 为其参数。"
                "常用：who_am_i 验连通；get_app_info_list 取应用与 platformId；"
                "get_daily_trend / get_top_issue_daily 看趋势；query_crash_list 查上报；"
                "fetch_last_crash_detail_in_issue 看详情。"
                "platformId：1=Android，2=iOS，10=PC，20=Linux，40=Harmony。",
        "tools": ["crashsight_mcp"],
    },
    "connect_tapd": {
        "alias": "TAPD 单据通道",
        "weight": 0.9,
        "text": "允许通过 TAPD MCP 只读查询单据与附件；必须注明单据 id、字段来源与查询结果，"
                "取不到时如实说明阻塞，不得编造标题、描述、版本或附件。",
        "hint": "用 tapd_mcp 工具，method 为 MCP 工具名、params 为其参数。代理式三步："
                "lookup_tapd_tool 的 params 必须带 task_description（任务描述，不是 query）→ "
                "lookup_tool_param_schema({tool_name}) 取参数 schema → "
                "proxy_execute_tool({tool_name, tool_args}) 执行；tool_args 必须是 JSON 对象，"
                "不能是序列化字符串。常用工具：bugs_get、get_attachment_info、"
                "get_attachment_download_url；workspace_id 取 TAPD URL 里 tapd_fe/ 后的数字段，"
                "bug id 取 /bug/detail/ 后的数字。",
        "tools": ["tapd_mcp"],
    },
    "connect_iwiki": {
        "alias": "iWiki 知识库通道",
        "weight": 0.9,
        "text": "允许通过 iWiki MCP 只读检索与读取知识库文档作为依据；必须注明文档 id、标题、所属空间与检索词，"
                "取不到时如实说明阻塞，不得编造文档内容或结论。",
        "hint": "用 iwiki_mcp 工具，method 为 MCP 工具名、params 为其参数。"
                "常用：aiSearchDocument({query,limit}) 语义检索；searchDocument 关键词检索；"
                "getDocument({docid}) 读正文；metadata({docid}) 取元信息；"
                "getMySpaces({type:'manage'|'favorite'}) / getSpacePageTree 找空间与目录。"
                "createDocument/saveDocument 等写操作不在本规范范围。",
        "tools": ["iwiki_mcp"],
    },
    "connect_perfsight": {
        "alias": "PerfSight 性能数据通道",
        "weight": 0.9,
        "text": "允许通过 PerfSight MCP 只读查询帧率、卡顿、内存等性能聚合与单局逐秒数据；"
                "结论必须注明 appId、平台、时间范围与指标口径，取不到时如实说明阻塞，不得编造监控数值。",
        "hint": "用 perfsight_mcp 工具，method 为 MCP 工具名、params 为其参数。三步："
                "check_system_status 验连通 → list_user_apps 取 appId → "
                "conditional_search({userIdList,...}) 找对局，再用 query_single_detail / query_single_kv 取逐秒、"
                "query_aggregate_data / query_conditional_summary 取聚合，list_condition_metrics 查可用指标。"
                "端点固定 QQ https://api.perfsight.qq.com/mcp，Bearer Key 走运行配置 perfsight_api_key；"
                "内网 perfsight.woa.com/mcp 被网关拦，不要用。",
        "tools": ["perfsight_mcp"],
    },
    "connect_aisee": {
        "alias": "AISee 反馈单据通道",
        "weight": 0.9,
        "text": "允许通过只读网页通道引用 AISee 反馈单据作为依据；必须注明 fid、工单 id 与字段来源，"
                "取不到单据数据时如实说明阻塞，不得编造用户描述、机型、版本或时间。",
        "hint": "用 http_get 访问 AISee 单据页，示例："
                "https://aisee.woa.com/admin/p-e91f6811-8459-37e9-9215-8dff4d521ea1/"
                "b-3e688e20-1bd0-3c4a-aca2-2d13f88bfbbe/mnsh83vta6/operate/aiseeDetail"
                "?fid=e021d731241b58edcdef5dbe46173f9c；fid 取 ?fid= 参数，"
                "p-/b- 段为项目与单据标识。该页是 Vue SPA，GET 只返回页面壳、不含单据字段；"
                "字段须由用户提供或人工写入 external_facts_file，不得据页面壳推断。"
                "实测无可用 MCP：api.aisee.qq.com/mcp 404、aisee.woa.com/mcp 返回 SPA 壳、"
                "api.aisee.woa.com/mcp 网关 502。",
        "tools": ["http_get"],
    },
    "skill_self_test": {
        "alias": "落地后自测",
        "weight": 0.9,
        "text": "落地代码改动后必须执行编译/自测并报告结果；未执行或未通过不得宣称完成。",
        "hint": "改完代码跑一次编译或自测命令，把退出码与关键输出写进结论。",
    },
    "skill_vcs_trace": {
        "alias": "版本提交追溯",
        "weight": 0.7,
        "text": "以版本库提交记录为主要证据。",
        "hint": "用 svn log/diff/info 定位改动，基于提交内容给结论。",
        "tools": ["run_command", "read_file"],
    },
    "skill_code_search": {
        "alias": "本地源码检索",
        "weight": 0.7,
        "text": "以本地源码检索为主要证据。",
        "hint": "优先用 findstr/dir 定位文件再读取片段，避免整仓扫描。",
        "tools": ["list_files", "read_file", "run_command"],
    },
    "skill_web_research": {
        "alias": "网页资料取证",
        "weight": 0.6,
        "text": "以网页资料为主要证据并注明来源。",
        "hint": "只读 GET 取证，不要编造未取到的内容。",
        "tools": ["http_get", "read_file"],
    },
}

ALL_TOOLS = sorted(tools.REGISTRY)   # 工具只引用已有实现的名字


def catalog() -> dict:
    """规范目录以 SQLite 为唯一真值源；空表时用内置种子回填一次。

    短 TTL 进程内缓存：一次 HTTP 请求内树遍历会调用本函数上百次，
    逐次读库会把 /api/overview 与 /api/rules 拖到数秒级。
    规范写路径调用 invalidate_catalog()，其余情况最迟 1s 自动生效。
    """
    now = time.time()
    if _CATALOG_CACHE["data"] is not None and now - _CATALOG_CACHE["ts"] < CATALOG_TTL:
        return _CATALOG_CACHE["data"]
    data = store.load_rule_catalog()
    if data:
        # 旧库升级后别名可能为空，用种子回填一次
        changed = False
        for k, v in SEED_RULES.items():
            if k in data and not data[k].get("alias") and v.get("alias"):
                data[k]["alias"] = v["alias"]
                store.upsert_rule(k, data[k])
                changed = True
        _CATALOG_CACHE.update(ts=now, data=data)
        return data
    for k, v in SEED_RULES.items():
        store.upsert_rule(k, v)
    data = store.load_rule_catalog()
    _CATALOG_CACHE.update(ts=now, data=data)
    return data


def invalidate_catalog():
    _CATALOG_CACHE.update(ts=0.0, data=None)


def describe() -> str:
    """给父模型看的规范目录（短，避免 assign 的 prompt 膨胀）。"""
    cat = catalog()
    return "可选规范（按权重）：" + ", ".join(
        f"{k}({v.get('alias') or k}, w={v['weight']})" for k, v in sorted(cat.items(),
                                                   key=lambda x: -x[1]["weight"]))


def normalize(raw) -> list[str]:
    """把父模型输出收敛成合法的规范 id 列表。"""
    cat = catalog()
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    out = []
    for x in raw:
        if isinstance(x, str) and x in cat and x not in out:
            out.append(x)
        elif isinstance(x, dict) and x.get("id") in cat and x["id"] not in out:
            out.append(x["id"])
    return out


def filter_tools(raw) -> tuple[list[str], list[str]]:
    """工具名只认 tools.REGISTRY 里已有的实现；其余视为无效引用。

    需要新能力时把实现放进 workspace，用已有的 run_command 调用，
    不往工具注册表里加硬编码项。
    """
    if isinstance(raw, str):
        raw = [raw]
    ok, bad = [], []
    for x in (raw or []):
        if x in tools.REGISTRY and x not in ok:
            ok.append(x)
        elif x not in tools.REGISTRY:
            bad.append(x)
    return ok, bad


def effective(node, inherited: list[str] | None = None) -> list[dict]:
    """沿父链合并规范：父在前、子在后，去重后按权重降序返回条目。

    这样"子节点的规范要考虑父节点的规范"由承载层保证。
    inherited 可由调用方显式给出（例如树对象尚未建立 parent 指针时）。
    """
    cat = catalog()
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
    return [dict(cat[x], id=x) for x in sorted(ids, key=lambda x: -cat[x]["weight"])]


def resolve(node, inherited: list[str] | None = None) -> tuple[str, list[str], list[str]]:
    """返回 (注入 system 的规范文本, 允许的工具名, 启用的插件)。"""
    items = effective(node, inherited)
    lines = []
    for it in items:
        lines.append(f"- [w={it['weight']}] {it['text']}")
        if it.get("hint"):
            lines.append(f"  操作提示：{it['hint']}")
    allowed, _ = filter_tools({t for it in items for t in it.get("tools", [])})
    plugins = [it["plugin"] for it in items if it.get("plugin")]
    return "\n".join(lines), (allowed or ALL_TOOLS), plugins


def run_plugin(name: str, content: str, goal: str = "") -> str:
    """插件实现放 workspace/plugins/<name>.py；不存在则忽略。

    规范只引用名字，具体实现由 workspace 内的脚本提供，
    与"工具只引用已有实现、新实现放 workspace"是同一套约定。
    """
    import subprocess
    import sys
    path = tools.workspace() / "plugins" / f"{name}.py"
    if not path.is_file():
        return ""
    try:
        proc = subprocess.run([sys.executable, str(path)], input=content,
                              capture_output=True, text=True, timeout=30)
        return (proc.stdout or "").strip()
    except Exception as e:
        return f"[插件 {name} 失败] {e}"
