"""
hytree 工具注册表（承载基础设施层）—— 子模型执行体可调用的工具集。

安全边界（基础设施层的硬指标，不涉及生长逻辑）：
- 文件读写限定在 workspace 目录内（HYTREE_WORKSPACE 可配置）。
- 命令执行限定 cwd=workspace、有超时、输出截断。
- 不提供任意代码执行、不提供网络写操作。

工具协议与模型无关：模型输出纯文本 JSON，runtime 解析执行。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from hunyuan import child_client, HY_ABSTRACT_MODEL, HY_CHILD_MODEL
import store

DEFAULT_WORKSPACE = Path(__file__).parent / "workspace"
COMMAND_TIMEOUT = 30
MAX_OUTPUT = 8000
HTTP_TIMEOUT = 20


def workspace() -> Path:
    p = Path(os.environ.get("HYTREE_WORKSPACE") or DEFAULT_WORKSPACE).resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p


def _safe_path(rel: str) -> Path | None:
    """把相对路径限制在 workspace 内，越界返回 None。"""
    root = workspace()
    try:
        target = (root / rel).resolve()
    except (OSError, ValueError):
        return None
    if root == target or root in target.parents:
        return target
    return None


_TIMEOUT_CACHE = {"ts": 0.0, "value": None}


def command_timeout() -> float:
    """命令超时可配：环境变量 > config 表 > 内置默认；短缓存避免每命令都开库。"""
    now = time.monotonic()
    if _TIMEOUT_CACHE["value"] is not None and now - _TIMEOUT_CACHE["ts"] < 5:
        return _TIMEOUT_CACHE["value"]
    try:
        v = float(os.environ.get("HYTREE_COMMAND_TIMEOUT")
                  or store.get_config("command_timeout", "")
                  or COMMAND_TIMEOUT)
    except (ValueError, OSError):
        v = float(COMMAND_TIMEOUT)
    _TIMEOUT_CACHE.update(ts=now, value=v)
    return v


def _run_command(args: dict, ctx: dict) -> str:
    cmd = args.get("command", "")
    if not cmd:
        return "错误：缺少 command"
    t = command_timeout()
    try:
        p = subprocess.run(cmd, shell=True, cwd=str(workspace()),
                           capture_output=True, text=True, timeout=t)
        out = (p.stdout or "") + (("\n[stderr]\n" + p.stderr) if p.stderr else "")
        return f"exit={p.returncode}\n{out[:MAX_OUTPUT]}"
    except subprocess.TimeoutExpired:
        return f"错误：命令超时（{t}s）"
    except Exception as e:
        return f"错误：{e}"


def _read_file(args: dict, ctx: dict) -> str:
    path = _safe_path(args.get("path", ""))
    if path is None:
        return "错误：路径越出 workspace"
    if not path.exists() or not path.is_file():
        return f"错误：文件不存在 {path.name}"
    try:
        return path.read_text(encoding="utf-8", errors="replace")[:MAX_OUTPUT]
    except Exception as e:
        return f"错误：{e}"


def _write_file(args: dict, ctx: dict) -> str:
    path = _safe_path(args.get("path", ""))
    if path is None:
        return "错误：路径越出 workspace"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(args.get("content", ""), encoding="utf-8")
        return f"已写入 {path.name}（{len(args.get('content',''))} 字符）"
    except Exception as e:
        return f"错误：{e}"


def _list_files(args: dict, ctx: dict) -> str:
    root = workspace()
    files = [str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()]
    return "\n".join(files[:200]) or "（空目录）"


def _http_get(args: dict, ctx: dict) -> str:
    url = args.get("url", "")
    if not url.startswith(("http://", "https://")):
        return "错误：仅支持 http/https"
    try:
        with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT) as r:
            return r.read(MAX_OUTPUT).decode("utf-8", errors="replace")
    except Exception as e:
        return f"错误：{e}"


def _delegate(args: dict, ctx: dict) -> str:
    """子 agent runtime：把子需求派发给一个独立会话执行并返回结果。

    规格默认沿用当前子模型（父模型指派的结果）；也可显式指定 spec。
    对应架构里"模型 A 认为能力不够，通过路由向模型 B 派发新需求"。
    """
    subtask = args.get("task", "")
    if not subtask:
        return "错误：缺少 task"
    spec = args.get("spec") or ctx.get("model")
    if spec not in (HY_ABSTRACT_MODEL, HY_CHILD_MODEL):
        spec = HY_CHILD_MODEL
    client = child_client(spec)
    system = ("你是被派发的子 agent，独立完成下面的子任务，"
              "只输出最终结论，不要请求更多工具。")
    try:
        return f"[子agent {spec}] " + client.chat(system, subtask)
    except Exception as e:
        return f"错误：子 agent 执行失败 {e}"


def _mcp_call(url: str, headers: dict, method: str, params: dict, label: str) -> str:
    """统一的 MCP tools/call：JSON 或 SSE 响应归一化为文本，错误一律以「错误：」开头。"""
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": method, "arguments": params}}).encode()
    req = urllib.request.Request(url, data=payload,
                                 headers={"Content-Type": "application/json",
                                          "Accept": "application/json, text/event-stream",
                                          **headers})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
            raw = r.read(MAX_OUTPUT * 2).decode("utf-8", errors="replace")
    except Exception as e:
        return f"错误：{label} MCP 调用失败 {e}"
    body = raw
    if body.lstrip().startswith(("data:", "event:")):
        for line in body.splitlines():
            if line.startswith("data:"):
                body = line[5:].strip()
                break
    try:
        d = json.loads(body)
        if "error" in d:
            return "错误：" + json.dumps(d["error"], ensure_ascii=False)[:1000]
        content = d.get("result", {}).get("content", [])
        text = "\n".join(c.get("text", "") for c in content if isinstance(c, dict))
        return (text or json.dumps(d.get("result"), ensure_ascii=False))[:MAX_OUTPUT]
    except ValueError:
        return raw[:MAX_OUTPUT]


def _mcp_args(args: dict, label: str) -> tuple[str, dict] | str:
    method = (args.get("method") or "").strip()
    if not method:
        return f"错误：method 必填（{label} MCP 工具名）"
    params = args.get("params") or {}
    if not isinstance(params, dict):
        return "错误：params 必须是对象"
    return method, params


def _host_mcp(server: str, args: dict, ctx: dict, label: str) -> str:
    """调用宿主注入的 MCP server（CODEBUDDY_MCP_CONFIG），凭据不落盘、不回显。"""
    spec = _mcp_args(args, label)
    if isinstance(spec, str):
        return spec
    method, params = spec
    try:
        servers = json.loads(os.environ.get("CODEBUDDY_MCP_CONFIG", "{}")).get("mcpServers", {})
        srv = servers.get(server)
    except (ValueError, TypeError):
        srv = None
    if not srv or not srv.get("url"):
        return f"错误：宿主未注入 {server} MCP 配置（CODEBUDDY_MCP_CONFIG）"
    return _mcp_call(srv["url"], srv.get("headers") or {}, method, params, label)


def _crashsight_mcp(args: dict, ctx: dict) -> str:
    """CrashSight MCP，鉴权走本机已配置的 csk_ token。"""
    spec = _mcp_args(args, "CrashSight")
    if isinstance(spec, str):
        return spec
    method, params = spec
    key = store.get_config("crashsight_api_key", "").strip()
    if not key:
        try:
            cfg = json.loads((Path.home() / ".workbuddy" / "mcp.json")
                             .read_text(encoding="utf-8"))
            key = cfg["mcpServers"]["crashsight"]["headers"]["X-CSMCP-API-KEY"]
        except (OSError, ValueError, KeyError, TypeError):
            return "错误：未配置 crashsight_api_key 且本机 mcp.json 不可读"
    return _mcp_call("https://crashsight.qq.com/mcp", {"X-CSMCP-API-KEY": key},
                     method, params, "CrashSight")


def _tapd_mcp(args: dict, ctx: dict) -> str:
    return _host_mcp("tapd-woa", args, ctx, "TAPD")


def _iwiki_mcp(args: dict, ctx: dict) -> str:
    return _host_mcp("iwiki-woa", args, ctx, "iWiki")


def _perfsight_mcp(args: dict, ctx: dict) -> str:
    """PerfSight MCP（QQ 端点 + 个人 Key Bearer 鉴权），只读查询性能数据。"""
    spec = _mcp_args(args, "PerfSight")
    if isinstance(spec, str):
        return spec
    method, params = spec
    key = store.get_config("perfsight_api_key", "").strip()
    if not key:
        return "错误：未配置 perfsight_api_key（网页运行配置可填）"
    return _mcp_call("https://api.perfsight.qq.com/mcp",
                     {"Authorization": "Bearer " + key}, method, params, "PerfSight")


REGISTRY = {
    "run_command": {"fn": _run_command, "desc": "在 workspace 内执行命令（有超时）",
                    "args": "command: string"},
    "read_file": {"fn": _read_file, "desc": "读取 workspace 内文件", "args": "path: string"},
    "write_file": {"fn": _write_file, "desc": "写入 workspace 内文件",
                   "args": "path: string, content: string"},
    "list_files": {"fn": _list_files, "desc": "列出 workspace 内文件", "args": "无"},
    "http_get": {"fn": _http_get, "desc": "发起只读 HTTP GET", "args": "url: string"},
    "delegate": {"fn": _delegate, "desc": "派发子需求给独立子 agent",
                 "args": "task: string, spec?: hy4|hy4-flash"},
    "crashsight_mcp": {"fn": _crashsight_mcp,
                       "desc": "调用 CrashSight MCP 工具查询崩溃/卡死数据（只读）",
                       "args": "method: string, params?: object"},
    "tapd_mcp": {"fn": _tapd_mcp,
                 "desc": "调用 TAPD MCP 查询单据/附件（只读，宿主注入鉴权）",
                 "args": "method: string, params?: object"},
    "iwiki_mcp": {"fn": _iwiki_mcp,
                  "desc": "调用 iWiki MCP 检索/读取知识库文档（只读，宿主注入鉴权）",
                  "args": "method: string, params?: object"},
    "perfsight_mcp": {"fn": _perfsight_mcp,
                      "desc": "调用 PerfSight MCP 查询帧率/卡顿/性能聚合与逐秒数据（只读）",
                      "args": "method: string, params?: object"},
}


def describe() -> str:
    return "\n".join(f"- {name}: {t['desc']}（参数 {t['args']}）"
                     for name, t in REGISTRY.items())


def execute(name: str, args: dict, ctx: dict) -> str:
    tool = REGISTRY.get(name)
    if tool is None:
        return f"错误：未知工具 {name}"
    return tool["fn"](args, ctx)
