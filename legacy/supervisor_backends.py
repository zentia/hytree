"""
监管后端契约 —— 把"由谁决定维护动作"与树/调度/动作落地解耦。

与 backends.ExecutionBackend 对称，但输入输出不同：
  输入  system_prompt, user_prompt（整树视图 / 工程事实 / 教训 / 编译状态 / 历史）
  输出  (action_dict, raw_text, parse_error)
        action_dict 是监管动作 JSON；parse_error 表示输出无法解析，按 idle 处理

WorkbuddySupervisorBackend 是可插拔占位：无头入口就绪后配置
config.workbuddy_supervisor_command，命令从 stdin 读 {"system","user"}，
stdout 输出一个监管动作 JSON 即可，无需改动树、调度或动作落地代码。
"""

from __future__ import annotations

import json
import os
import subprocess

import store
import tools
from hunyuan import HunyuanClient, HY_SUPERVISOR_MODEL


class SupervisionBackend:
    name = "base"

    def decide(self, system: str, user: str) -> tuple[dict, str, bool]:
        raise NotImplementedError


class Hy4SupervisorBackend(SupervisionBackend):
    name = "hy4"

    def decide(self, system: str, user: str) -> tuple[dict, str, bool]:
        raw = HunyuanClient(model=HY_SUPERVISOR_MODEL).chat(system, user, temperature=0.2)
        try:
            start, end = raw.index("{"), raw.rindex("}") + 1
            action = json.loads(raw[start:end])
            if not isinstance(action, dict):
                raise ValueError("not a dict")
            return action, raw, False
        except (ValueError, json.JSONDecodeError):
            return {"action": "idle"}, raw, True


class WorkbuddySupervisorBackend(SupervisionBackend):
    name = "workbuddy_cli"

    def __init__(self, command: str | None = None):
        self.command = command if command is not None else \
            store.get_config("workbuddy_supervisor_command", "")

    def available(self) -> bool:
        return bool((self.command or "").strip())

    def decide(self, system: str, user: str) -> tuple[dict, str, bool]:
        if not self.available():
            return {"action": "idle"}, "监管后端 workbuddy_cli 未配置", True
        try:
            timeout = float(store.get_config("workbuddy_supervisor_timeout", "900") or 900)
        except ValueError:
            timeout = 900.0
        try:
            p = subprocess.run(self.command, shell=True, cwd=str(tools.workspace()),
                               input=json.dumps({"system": system, "user": user},
                                                ensure_ascii=False),
                               capture_output=True, text=True, timeout=timeout,
                               env=os.environ.copy())
        except (subprocess.TimeoutExpired, OSError) as e:
            return {"action": "idle"}, f"监管后端执行失败：{e}", True
        raw = (p.stdout or "").strip()
        try:
            action = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
            if not isinstance(action, dict):
                raise ValueError("not a dict")
            return action, raw, False
        except (ValueError, json.JSONDecodeError):
            return {"action": "idle"}, raw or (p.stderr or ""), True


def resolve_supervisor_backend() -> SupervisionBackend:
    cmd = store.get_config("workbuddy_supervisor_command", "").strip()
    return WorkbuddySupervisorBackend(cmd) if cmd else Hy4SupervisorBackend()
