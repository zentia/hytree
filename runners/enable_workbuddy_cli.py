"""
一键把 codebuddy 无头 CLI 接成 hytree 的 workbuddy_cli 执行后端。

前置：在终端启动 `codebuddy` 交互会话并执行 /login（需要浏览器/账号交互，AI 不代跑）。
本脚本只做检查与配置，不做登录、不写任何凭据：
  1. 用 `-p --model echo` 探测登录状态
  2. 未登录 → 打印指引并退出
  3. 已登录 → 写 config.workbuddy_cli_command 指向 codebuddy_runner.py
  4. 走一遍后端契约，打印结果
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import backends  # noqa: E402
import store  # noqa: E402
from codebuddy_runner import child_env  # noqa: E402

RUNNER = Path(__file__).resolve().parent / "codebuddy_runner.py"
COMMAND = f"C:/Python314/python.exe {RUNNER.as_posix()}"


def probe() -> str:
    try:
        p = subprocess.run(["codebuddy", "-p", "--model", "echo",
                            "--output-format", "json", "ping"],
                           capture_output=True, text=True, timeout=60,
                           shell=True, env=child_env())
        return (p.stdout or "") + (p.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"探测失败：{e}"


def main():
    print("探测 codebuddy 无头登录状态 …")
    out = probe()
    if "Authentication required" in out:
        print("未登录。请在终端执行：")
        print("  1) codebuddy            # 进入交互会话")
        print("  2) /login               # 按提示完成账号登录")
        print("  3) 退出后再运行本脚本")
        return 1
    if not out.strip() or "探测失败" in out:
        print(f"无法确认 CLI 可用：{out.strip()[:200]}")
        return 1
    store.set_config("workbuddy_cli_command", COMMAND)
    print(f"已配置：{COMMAND}")
    b = backends.resolve_backend("workbuddy_cli")
    print(f"后端解析 = {b.name}")
    r = b.run(intent="连通性验证：只回复一行 ok", model="workbuddy_cli",
              brief="", on_step=lambda x: print("  step:", x[:120]))
    print(f"result = {r[0][:200]}")
    print(f"ok = {r[2]}")
    return 0 if r[2] else 1


if __name__ == "__main__":
    raise SystemExit(main())
