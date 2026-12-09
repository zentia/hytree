"""
用途：从 CodeBuddy Code CLI 会话 jsonl 回收指定时刻前最后一条 assistant 结论，用于超时抢救取证。
用法：C:/Python314/python.exe scripts/recover_cli_conclusion.py --session <sessionId> [--pid <cliPid>] [--before "YYYY-MM-DD HH:MM:SS"] [--limit 4000]
输入：~/.codebuddy/projects/<slug>/<sessionId>.jsonl（只读）；未给 --session 时可由 --pid 从
      ~/.codebuddy/sessions/<pid>.json 读 sessionId。
输出：stdout 打印回收到的结论文本（截断到 --limit 字），找不到时输出说明并退出码 1。
依赖：仅标准库。
"""

from __future__ import annotations

import argparse
import datetime
import glob
import json
import os
from pathlib import Path

HOME = Path.home() / ".codebuddy"
TZ = datetime.timezone(datetime.timedelta(hours=8))


def session_from_pid(pid: str) -> str:
    p = HOME / "sessions" / f"{pid}.json"
    if not p.is_file():
        return ""
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("sessionId", "")
    except (ValueError, OSError):
        return ""


def find_jsonl(session: str) -> Path | None:
    hits = glob.glob(str(HOME / "projects" / "*" / f"{session}.jsonl"))
    return Path(hits[0]) if hits else None


def content_text(row: dict) -> str:
    c = row.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        parts = []
        for x in c:
            if isinstance(x, dict):
                parts.append(str(x.get("text") or ""))
        return "\n".join(p for p in parts if p)
    return ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--session", default="")
    ap.add_argument("--pid", default="")
    ap.add_argument("--before", default="")
    ap.add_argument("--limit", type=int, default=4000)
    a = ap.parse_args()
    sid = a.session or session_from_pid(a.pid)
    if not sid:
        print("未取得 sessionId（给 --session 或 --pid）")
        raise SystemExit(1)
    p = find_jsonl(sid)
    if p is None:
        print(f"未找到会话文件：{sid}")
        raise SystemExit(1)
    cutoff = None
    if a.before:
        cutoff = datetime.datetime.strptime(a.before, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ).timestamp() * 1000
    best = None
    for line in p.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except ValueError:
            continue
        ts = r.get("timestamp") or 0
        if cutoff and ts > cutoff:
            continue
        if r.get("type") == "message" and r.get("role") == "assistant":
            t = content_text(r).strip()
            if t and (best is None or ts >= best[0]):
                best = (ts, t)
    if best is None:
        print("该时刻前无 assistant 结论")
        raise SystemExit(1)
    ts, text = best
    when = datetime.datetime.fromtimestamp(ts / 1000, TZ).strftime("%Y-%m-%d %H:%M:%S")
    print(f"# 回收自 {p} | 时刻 {when} | 长度 {len(text)}")
    print(text[:a.limit])


if __name__ == "__main__":
    main()
