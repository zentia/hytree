"""
hytree workbuddy_cli 执行后端桥接（可插拔 runner 骨架）。

契约（由 backends.WorkbuddyCliBackend 调用）：
  stdin  收 context JSON：intent / model / scope / clearer / rules_text /
          allowed / plugins / brief / lessons
  stdout 输出 {"result": "...", "trace": [...], "ok": true}

实现：把 context 组装成 prompt 交给本机 `codebuddy -p`（无头模式），
再把 CLI 输出翻译成契约格式。前置条件是 codebuddy 已完成 /login；
未登录或命令失败时明确返回 ok=false，绝不伪造结论。

配置方式：
  config.workbuddy_cli_command = "C:/Python314/python.exe I:/OSGame/hytree/runners/codebuddy_runner.py"
  config.codebuddy_model        = 模型 ID（留空用 CLI 默认），对应 HYTREE_CB_MODEL
  config.codebuddy_extra_args   = 额外参数，对应 HYTREE_CB_EXTRA_ARGS
可用环境变量微调（config 优先）：
  HYTREE_CB_MODEL        codebuddy --model 参数；extra 里已含 --model 时跳过
  HYTREE_CB_TIMEOUT      子进程超时秒（默认 900）
  HYTREE_CB_EXTRA_ARGS   追加给 codebuddy 的额外参数（空格分隔）；
                         默认 "--permission-mode bypassPermissions"，设空字符串可关闭
  HYTREE_CB_MCP_CONFIG   --mcp-config 的 JSON 字符串；未设时回退 CODEBUDDY_MCP_CONFIG
  HYTREE_CB_ROOT         允许的工作目录根（默认 G:/OSGame），cwd 越界直接拒绝执行
  HYTREE_CB_ADD_DIR      --add-dir 值（默认取 HYTREE_CB_ROOT）

工作边界：承载层把 cwd 设为 hytree workspace（G:\\OSGame\\Client_proj），
runner 再校验 cwd 必须落在 HYTREE_CB_ROOT 下，默认放行权限只在这个范围内使用。
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

# 宿主注入到 WorkBuddy 会话的开关会让独立 CLI 不读自己的登录凭据
STRIP_ENV = ("CODEBUDDY_CREDENTIALS_IN_MEMORY", "CODEBUDDY_API_KEY_DISABLED",
             "CODEBUDDY_API_KEY_HELPER_DISABLED")


def cb_root() -> str:
    return os.environ.get("HYTREE_CB_ROOT", "G:/OSGame").replace("\\", "/").rstrip("/")


def within_root() -> bool:
    cwd = os.getcwd().replace("\\", "/").lower()
    root = cb_root().lower()
    return cwd == root or cwd.startswith(root + "/")


def child_env() -> dict:
    env = {k: v for k, v in os.environ.items()
           if k not in STRIP_ENV and k not in ("CODEBUDDY_PROJECT_CONFIG_DIR",)}
    # 宿主注入的 CODEBUDDY_PROJECT_DIR / CLAUDE_PROJECT_DIR 指向当前 WorkBuddy 会话
    # 的工作区（I:/OSGame），会把无头 CLI 的项目根带偏，导致看不到 G 盘的 Tools/。
    # 显式改指承载层设定的 cwd（G:/OSGame/Client_proj）。
    env["CODEBUDDY_PROJECT_DIR"] = os.getcwd()
    env["CLAUDE_PROJECT_DIR"] = os.getcwd()
    return env


def build_prompt(ctx: dict) -> str:
    parts = [f"目标：{ctx.get('intent', '')}"]
    if ctx.get("brief"):
        parts.append(f"本节点职责与背景：{ctx['brief']}")
    if ctx.get("rules_text"):
        parts.append(f"本次规范：\n{ctx['rules_text']}")
    if ctx.get("scope"):
        parts.append("边界：" + ", ".join(map(str, ctx["scope"])))
    if ctx.get("clearer"):
        parts.append(f"父模型建议的目标表述（仅供参考）：{ctx['clearer']}")
    lessons = ctx.get("lessons") or []
    if lessons:
        parts.append("历史验收失败教训：\n" + "\n".join(
            f"- {(x.get('reason') or x.get('result') or '')[:200]}" for x in lessons))
    parts.append("请真正落地改动，结论只写【改动】（改了哪些文件与改动点）"
                 "与【验收】（可执行验收步骤、未验证项）两节，不写过程复述。"
                 "每节分条、每条独立成行并以短标签开头（如「文件：」「命令：」「未验证：」），"
                 "禁止把单据字段、源码路径堆成一大段；若没有改动，【改动】首行写「未改动任何文件」。")
    return "\n\n".join(parts)


def emit(result: str, trace: list[str], ok: bool):
    print(json.dumps({"result": result, "trace": trace, "ok": ok},
                     ensure_ascii=False))


def main():
    try:
        ctx = json.load(sys.stdin)
    except (ValueError, OSError) as e:
        emit(f"runner 无法解析 stdin context：{e}", [], False)
        return
    if not within_root():
        emit(f"runner 工作目录越界：{os.getcwd()} 不在 {cb_root()} 下，拒绝执行", [], False)
        return
    # stream-json 逐行输出 assistant 消息，超时时可抢救已完成的部分结论
    cmd = ["codebuddy", "-p"]
    add_dir = os.environ.get("HYTREE_CB_ADD_DIR", cb_root()).strip()
    if add_dir:
        cmd += ["--add-dir", add_dir]
    mcp = (os.environ.get("HYTREE_CB_MCP_CONFIG")
           or os.environ.get("CODEBUDDY_MCP_CONFIG", "")).strip()
    mcp_path = ""
    if mcp.startswith("{"):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False,
                                        encoding="utf-8") as f:
            f.write(mcp)
            mcp_path = f.name
        cmd += ["--mcp-config", mcp_path]
    # 额外参数默认 bypassPermissions；显式设置 HYTREE_CB_EXTRA_ARGS 覆盖，设空串关闭放行
    extra = os.environ.get("HYTREE_CB_EXTRA_ARGS", "--permission-mode bypassPermissions").strip()
    extra_parts = shlex.split(extra)
    if "--output-format" not in extra_parts:
        cmd += ["--output-format", "stream-json"]
    model = os.environ.get("HYTREE_CB_MODEL", "").strip()
    if model and "--model" not in extra_parts:
        cmd += ["--model", model]
    if extra_parts:
        cmd += extra_parts
    exe = shutil.which("codebuddy") or ""
    if not exe:
        for candidate in (os.path.expandvars(r"%APPDATA%\npm\codebuddy.cmd"),
                          os.path.expandvars(r"%APPDATA%\npm\codebuddy")):
            if os.path.isfile(candidate):
                exe = candidate
                break
    if not exe:
        emit("未找到 codebuddy CLI（PATH 与 %APPDATA%\\npm 均无），请先安装或给出绝对路径",
             [], False)
        return
    cmd[0] = exe
    # prompt 走 stdin，避免 Windows 命令行 8191 字符上限与引号转义问题；
    # CLI 结束前不写 stdout，故用线程读流、主线程定期输出心跳，让承载层能看到进度。
    import threading
    try:
        timeout = float(os.environ.get("HYTREE_CB_TIMEOUT", "900"))
    except ValueError:
        timeout = 900.0
    p = None
    out_lines, err_lines = [], []
    state = {"result": "", "assistant": "", "is_error": False}
    try:
        p = subprocess.Popen(subprocess.list2cmdline(cmd), shell=True,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, env=child_env())
        p.stdin.write(build_prompt(ctx))
        p.stdin.close()
        def drain(stream, sink, report=True):
            for line in iter(stream.readline, ""):
                sink.append(line)
                if not report:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if d.get("type") == "assistant":
                    content = d.get("message", {}).get("content") or []
                    parts, calls = [], []
                    for c in content:
                        if not isinstance(c, dict):
                            continue
                        if c.get("type") == "text" and c.get("text"):
                            parts.append(c["text"])
                        elif c.get("type") == "tool_use":
                            arg = json.dumps(c.get("input") or {}, ensure_ascii=False)[:120]
                            calls.append(f"{c.get('name') or '?'}({arg})")
                    if parts:
                        state["assistant"] = "\n".join(parts)
                        print("__STEP__ CLI: " + " ".join(parts)[:300].replace("\n", " "), flush=True)
                    for call in calls:
                        print("__STEP__ CLI 调用 " + call, flush=True)
                elif d.get("type") == "result":
                    state["result"] = str(d.get("result") or "")
                    state["is_error"] = bool(d.get("is_error"))
        th_out = threading.Thread(target=drain, args=(p.stdout, out_lines), daemon=True)
        th_err = threading.Thread(target=drain, args=(p.stderr, err_lines, False), daemon=True)
        th_out.start()
        th_err.start()
        t0 = time.time()
        last = t0
        while p.poll() is None:
            if time.time() - t0 > timeout:
                p.kill()
                tail = state["assistant"] or state["result"]
                msg = f"codebuddy 无头执行超时（{timeout}s）"
                if tail:
                    msg += "\n\n[超时前部分结论]\n" + tail[:4000]
                emit(msg, [], False)
                return
            if time.time() - last >= 15:
                print(f"__STEP__ CLI 仍在运行（{int(time.time() - t0)}s）", flush=True)
                last = time.time()
            time.sleep(0.5)
        th_out.join(timeout=3)
        th_err.join(timeout=3)
    except OSError as e:
        emit(f"codebuddy 无头执行启动失败：{e}", [], False)
        return
    finally:
        if p is not None and p.poll() is None:
            try:
                p.kill()
            except OSError:
                pass
        if mcp_path:
            try:
                os.unlink(mcp_path)
            except OSError:
                pass
    out = "".join(out_lines).strip()
    err = "".join(err_lines).strip()
    if "Authentication required" in out or "Authentication required" in err:
        emit("codebuddy 未登录：请先在终端执行 /login，再启用 workbuddy_cli 后端", [], False)
        return
    text = state["result"] or state["assistant"] or out
    failed = state["is_error"]
    ok = p.returncode == 0 and bool(text) and not failed
    emit(text or (err or "codebuddy 无输出"), ["[runner] codebuddy -p 完成"], ok)


if __name__ == "__main__":
    main()
