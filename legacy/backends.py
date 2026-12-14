"""
执行后端契约 —— 把"用什么执行体跑目标"与树的生长/调度/可观测性解耦。

契约（所有后端一致）：
  输入  intent / model / scope / clearer / rules_text / allowed / plugins / brief / lessons
  输出  (result_text, trace_lines, ok)
  回调  on_step(line) 每步实时上报，供 exec_progress、网页节点状态与结论文件消费

这样 executor / runtime 之上的状态机、实时进度、验收门禁、结论落盘与教训机制
都不需要知道执行体是混元还是 WorkBuddy。

WorkbuddyCliBackend 是可插拔占位：无头入口就绪后，只需让被配置的命令
从 stdin 读下面的 context JSON，并在 stdout 输出 {"result":..., "trace":[...], "ok":true}，
整条链即可直接工作，无需改动树、监管或前端。
"""

from __future__ import annotations

import json
import os
import subprocess
import threading

import runtime
import store
import tools
from hunyuan import EXEC_SPECS, HY_CHILD_MODEL


class ExecutionBackend:
    name = "base"

    def run(self, *, intent, model, scope=None, clearer="", rules_text="",
            allowed=None, plugins=None, brief="", lessons=None,
            on_step=None) -> tuple[str, list[str], bool]:
        raise NotImplementedError


class Hy4Backend(ExecutionBackend):
    name = "hy4"

    def __init__(self, spec: str = HY_CHILD_MODEL):
        self.spec = spec

    def run(self, *, intent, model, scope=None, clearer="", rules_text="",
            allowed=None, plugins=None, brief="", lessons=None,
            on_step=None) -> tuple[str, list[str], bool]:
        return runtime.run(intent, model or self.spec, scope, clearer=clearer,
                           rules_text=rules_text, allowed=allowed,
                           plugins=plugins, brief=brief, lessons=lessons,
                           on_step=on_step)


class WorkbuddyCliBackend(ExecutionBackend):
    name = "workbuddy_cli"

    def __init__(self, command: str | None = None):
        self.command = command if command is not None else \
            store.get_config("workbuddy_cli_command", "")

    def available(self) -> bool:
        return bool((self.command or "").strip())

    def run(self, *, intent, model, scope=None, clearer="", rules_text="",
            allowed=None, plugins=None, brief="", lessons=None,
            on_step=None) -> tuple[str, list[str], bool]:
        if not self.available():
            msg = "执行后端 workbuddy_cli 未配置（config.workbuddy_cli_command 为空）"
            if on_step:
                on_step("[后端] " + msg)
            return msg, [], False
        context = {"intent": intent, "model": model, "scope": scope or [],
                   "clearer": clearer, "rules_text": rules_text,
                   "allowed": allowed, "plugins": plugins or [],
                   "brief": brief, "lessons": lessons or []}
        try:
            timeout = float(store.get_config("workbuddy_cli_timeout", "900") or 900)
        except ValueError:
            timeout = 900.0
        try:
            env = os.environ.copy()
            extra = store.get_config("codebuddy_extra_args", "").strip()
            if extra:
                env["HYTREE_CB_EXTRA_ARGS"] = extra
            model = store.get_config("codebuddy_model", "").strip()
            if model:
                env["HYTREE_CB_MODEL"] = model
            # runner 内部超时略小于外层，保证由 runner 给出明确超时结论而不是被外层 kill
            env["HYTREE_CB_TIMEOUT"] = str(max(1.0, timeout - 20))
            p = subprocess.Popen(self.command, shell=True, cwd=str(tools.workspace()),
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True, env=env, bufsize=1)
            p.stdin.write(json.dumps(context, ensure_ascii=False))
            p.stdin.close()
            state = {"timeout": False, "final": "", "trace": []}

            def kill_on_timeout():
                if p.poll() is None:
                    state["timeout"] = True
                    p.kill()

            timer = threading.Timer(timeout, kill_on_timeout)
            timer.daemon = True
            timer.start()
            try:
                for line in iter(p.stdout.readline, ""):
                    line = line.strip()
                    if line.startswith("__STEP__ "):
                        state["trace"].append(line[9:])
                        if on_step:
                            on_step(line[9:])
                    elif line.startswith("{"):
                        state["final"] = line
            finally:
                timer.cancel()
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
        except OSError as e:
            msg = f"执行后端 workbuddy_cli 启动失败：{e}"
            if on_step:
                on_step("[后端] " + msg)
            return msg, [], False
        if not state["final"]:
            msg = (f"执行后端 workbuddy_cli 超时（{timeout}s）" if state["timeout"]
                   else "执行后端 workbuddy_cli 无输出（runner 提前退出）")
            if on_step:
                on_step("[后端] " + msg)
            return msg, state["trace"], False
        raw = state["final"]
        try:
            data = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
            result = data.get("result") or ""
            trace = list(data.get("trace") or [])
            ok = bool(data.get("ok", p.returncode == 0))
        except (ValueError, AttributeError):
            result = raw
            trace = []
            ok = p.returncode == 0
        for line in trace:
            if on_step:
                on_step(line)
        return result, trace, ok


def resolve_backend(model: str | None) -> ExecutionBackend:
    """按 node.model 选后端；未知规格回退 hy4，保证旧数据可用。"""
    spec = model or HY_CHILD_MODEL
    if spec == "workbuddy_cli":
        b = WorkbuddyCliBackend()
        # 监管可能指派该规格但无头入口尚未配置，此处回退避免目标直接失败
        return b if b.available() else Hy4Backend(HY_CHILD_MODEL)
    if spec in EXEC_SPECS:
        return Hy4Backend(spec)
    return Hy4Backend(HY_CHILD_MODEL)
