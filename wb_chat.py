"""hytree v2 · 网页内对话（本机 codebuddy CLI 无头模式桥接）。

链路：网页输入 → app.py SSE → 本模块 → `codebuddy -p --output-format stream-json`
      → 逐行解析 assistant 文本/工具调用 → SSE 回推 → 消息落 nav.db。

实测口径（2026-12-14，CodeBuddy Code CLI）：
- `-p --output-format stream-json` 逐行 JSON；assistant 文本在
  {"type":"assistant","message":{"content":[{"type":"text","text":...}]}}；
  结束行 {"type":"result","result":"...","is_error":...}
- `--session-id <id>` 建会话、`--resume <id>` 续接（第二次 cache_read 命中、num_turns 累加）
- 宿主注入的 CODEBUDDY_* 凭据/项目变量必须剥离，否则独立 CLI 读不到自己的登录态

安全边界：
- 只监听 127.0.0.1；默认只读工具集（不给 Bash/Edit/Write），避免网页对话改动文件
- cwd 固定为导航台目录，额外可访问目录由 HT_CHAT_ADD_DIR 显式给出
- 这是 CLI 自己的会话，不是 WorkBuddy 桌面客户端里的那个会话；要回原会话仍用 workbuddy:// 深链
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import nav_store as store
import wb_history

ROOT = Path(__file__).resolve().parent
CHAT_CWD = Path(os.environ.get("HT_CHAT_CWD", str(ROOT)))
ADD_DIR = os.environ.get("HT_CHAT_ADD_DIR", "").strip()
TIMEOUT = float(os.environ.get("HT_CHAT_TIMEOUT", "300"))
DEFAULT_TOOLS = os.environ.get(
    "HT_CHAT_TOOLS",
    "Read,Glob,Grep,WebFetch,WebSearch,LSP,ToolSearch,DeferExecuteTool,ViewImage",
)

STRIP_ENV = ("CODEBUDDY_CREDENTIALS_IN_MEMORY", "CODEBUDDY_API_KEY_DISABLED",
             "CODEBUDDY_API_KEY_HELPER_DISABLED", "CODEBUDDY_PROJECT_CONFIG_DIR")


def cli_exe() -> str:
    exe = shutil.which("codebuddy") or shutil.which("codebuddy.cmd")
    if exe:
        return exe
    p = Path(os.path.expandvars(r"%APPDATA%\npm\codebuddy.cmd"))
    if p.is_file():
        return str(p)
    raise RuntimeError("未找到 codebuddy CLI（PATH 与 %APPDATA%\\npm 均无）")


def status() -> dict:
    try:
        exe = cli_exe()
        return {"available": True, "cli": exe, "cwd": str(CHAT_CWD),
                "add_dir": ADD_DIR, "tools": DEFAULT_TOOLS, "timeout": TIMEOUT}
    except RuntimeError as exc:
        return {"available": False, "error": str(exc)}


def ensure_schema() -> None:
    with store._LOCK:
        store.conn().executescript(
            """
            CREATE TABLE IF NOT EXISTS chats (
                id TEXT PRIMARY KEY,
                cli_session_id TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL DEFAULT '',
                issue_id TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT NOT NULL,
                role TEXT NOT NULL,
                text TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_msg_chat ON chat_messages(chat_id, id);
            """
        )
        cols = [r[1] for r in store.conn().execute("PRAGMA table_info(chat_messages)")]
        if "origin" not in cols:
            store.conn().execute(
                "ALTER TABLE chat_messages ADD COLUMN origin TEXT NOT NULL DEFAULT 'web'")
            # 历史消息按原会话时间排序，网页消息按落库顺序；额外索引便于区分来源
            store.conn().execute(
                "CREATE INDEX IF NOT EXISTS idx_msg_origin ON chat_messages(chat_id, origin)")
        store.conn().commit()


def chats() -> list[dict]:
    ensure_schema()
    with store._LOCK:
        return [dict(r) for r in store.conn().execute(
            "SELECT c.*, (SELECT COUNT(*) FROM chat_messages m WHERE m.chat_id=c.id) AS msg_count "
            "FROM chats c ORDER BY c.updated_at DESC")]


def chat(cid: str) -> dict | None:
    ensure_schema()
    with store._LOCK:
        return dict(store.conn().execute("SELECT * FROM chats WHERE id=?", (cid,)).fetchone() or {}) or None


def messages(cid: str) -> list[dict]:
    ensure_schema()
    with store._LOCK:
        return [dict(r) for r in store.conn().execute(
            "SELECT * FROM chat_messages WHERE chat_id=? ORDER BY id", (cid,))]


def context_for(issue_id: str) -> str:
    if not issue_id:
        return ""
    iss = store.issue(issue_id)
    if not iss:
        return ""
    cats = {x["id"]: x for x in store.categories()}
    lines = [
        "你正在 WorkBuddy 问题分类导航台的网页对话里协助处理一条已登记的问题。",
        f"问题标题：{iss['title']}",
        f"分类路径：{store.category_path(iss['category_id'] or '', cats)}",
        f"状态：{iss['status']}；来源：{iss['source']}",
    ]
    if iss.get("detail"):
        lines.append("问题背景：" + iss["detail"])
    if iss.get("origin_url"):
        lines.append("原单据：" + iss["origin_url"])
    if iss.get("session_id"):
        lines.append("WorkBuddy 桌面端关联会话 ID：" + iss["session_id"])
    lines.append("回答要结论优先、给出可执行下一步；如需写入文件，请先说明再等用户确认。")
    if iss.get("session_id"):
        hist = wb_history.format_prompt(iss["session_id"])
        if hist:
            lines.append("")
            lines.append(hist)
    return "\n".join(lines)


def new_chat(issue_id: str = "", title: str = "", model: str = "") -> dict:
    ensure_schema()
    cid = store.new_id("chat")
    sid = "ht_" + cid.split("_", 1)[1]  # CLI 要求以字母/数字开头
    iss = store.issue(issue_id) if issue_id else None
    name = (title or (iss["title"] if iss else "新对话")).strip()[:120]
    ts = store.now_ms()
    with store._LOCK:
        store.conn().execute(
            "INSERT INTO chats(id,cli_session_id,title,issue_id,model,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)", (cid, sid, name, issue_id or "", model.strip(), ts, ts)
        )
        store.conn().commit()
    return chat(cid)


def delete_chat(cid: str) -> dict:
    ensure_schema()
    with store._LOCK:
        store.conn().execute("DELETE FROM chat_messages WHERE chat_id=?", (cid,))
        store.conn().execute("DELETE FROM chats WHERE id=?", (cid,))
        store.conn().commit()
    return {"deleted": cid}


def _add_message(cid: str, role: str, text: str) -> None:
    with store._LOCK:
        store.conn().execute("INSERT INTO chat_messages(chat_id,role,text,created_at) VALUES(?,?,?,?)",
                             (cid, role, text, store.now_ms()))
        store.conn().execute("UPDATE chats SET updated_at=? WHERE id=?", (store.now_ms(), cid))
        store.conn().commit()


def _child_env() -> dict:
    env = {k: v for k, v in os.environ.items()
           if k not in STRIP_ENV and k not in ("CODEBUDDY_PROJECT_DIR", "CLAUDE_PROJECT_DIR")}
    env["CODEBUDDY_PROJECT_DIR"] = str(CHAT_CWD)
    env["CLAUDE_PROJECT_DIR"] = str(CHAT_CWD)
    return env


def _command(c: dict, first: bool) -> list[str]:
    cmd = [cli_exe(), "-p", "--output-format", "stream-json", "--input-format", "text"]
    if first:
        cmd += ["--session-id", c["cli_session_id"]]
    else:
        cmd += ["--resume", c["cli_session_id"]]
    if c.get("model"):
        cmd += ["--model", c["model"]]
    if ADD_DIR:
        cmd += ["--add-dir", ADD_DIR]
    if DEFAULT_TOOLS:
        cmd += ["--tools", DEFAULT_TOOLS]
    cmd += ["--permission-mode", "bypassPermissions"]
    return cmd


def send_stream(cid: str, text: str):
    """生成器：逐条 yield SSE 事件 dict；结束时把消息落库。"""
    c = chat(cid)
    if not c:
        yield {"type": "error", "text": "对话不存在"}
        return
    text = (text or "").strip()
    if not text:
        yield {"type": "error", "text": "消息不能为空"}
        return
    # 只有「网页发出的消息」决定 CLI 会话是否已存在；导入的原会话历史不算一轮
    first = not any(m.get("origin", "web") == "web" for m in messages(cid))
    _add_message(cid, "user", text)
    try:
        cmd = _command(c, first)
    except RuntimeError as exc:
        yield {"type": "error", "text": str(exc)}
        return

    # Windows 下 .cmd 需要 shell=True；prompt 走 stdin，避开 8191 字符命令行上限与引号转义
    cmdline = subprocess.list2cmdline(cmd)
    try:
        p = subprocess.Popen(cmdline, shell=True, cwd=str(CHAT_CWD),
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, encoding="utf-8",
                             errors="replace", env=_child_env())
    except OSError as exc:
        yield {"type": "error", "text": f"CLI 启动失败：{exc}"}
        return

    q: queue.Queue = queue.Queue()
    err_lines: list[str] = []

    def drain_stdout():
        try:
            for line in iter(p.stdout.readline, ""):
                q.put(line)
        finally:
            q.put(None)  # 只有 stdout 结束才通知主循环，stderr 不得提前放哨兵

    def drain_stderr():
        for line in iter(p.stderr.readline, ""):
            err_lines.append(line)

    threading.Thread(target=drain_stdout, daemon=True).start()
    threading.Thread(target=drain_stderr, daemon=True).start()
    try:
        payload = text
        if first:
            ctx = context_for(c["issue_id"])
            if ctx:
                payload = ctx + "\n\n【用户消息】\n" + text
        p.stdin.write(payload)
        p.stdin.close()
    except OSError:
        pass

    chunks: list[str] = []
    final = ""
    t0 = time.time()
    yield {"type": "start", "chat_id": cid, "cli_session_id": c["cli_session_id"]}
    while True:
        try:
            line = q.get(timeout=0.5)
        except queue.Empty:
            line = ""
        if line is None:
            break
        if line == "":
            if time.time() - t0 > TIMEOUT:
                p.kill()
                yield {"type": "error", "text": f"CLI 超时（{int(TIMEOUT)}s）"}
                break
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        typ = d.get("type")
        if typ == "assistant":
            for part in (d.get("message", {}).get("content") or []):
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "text" and part.get("text"):
                    chunks.append(part["text"])
                    yield {"type": "delta", "text": part["text"]}
                elif part.get("type") == "thinking" and part.get("thinking"):
                    yield {"type": "think", "text": part["thinking"][:400]}
                elif part.get("type") == "tool_use":
                    yield {"type": "tool", "text": str(part.get("name") or "tool")}
        elif typ == "result":
            final = str(d.get("result") or "")
            if d.get("is_error"):
                yield {"type": "error", "text": final or "CLI 返回错误"}
            break
    try:
        p.wait(timeout=3)
    except subprocess.TimeoutExpired:
        p.kill()
    answer = "\n\n".join(chunks).strip() or final.strip()
    if not answer and err_lines:
        answer = "CLI 无输出：" + "".join(err_lines)[:800]
    if answer:
        _add_message(cid, "assistant", answer)
        yield {"type": "done", "text": answer, "rc": p.returncode}
    else:
        yield {"type": "error", "text": "CLI 未返回内容，可检查登录态（codebuddy /login）"}
