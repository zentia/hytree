"""hytree v2 · WorkBuddy 原会话历史消息导入。

数据位置（2026-12-14 实测）：
    ~/.workbuddy/projects/<工作区 slug>/<sessionId>.jsonl
每行一条 JSON；消息行形如
    {"type":"message","role":"user"|"assistant","content":"[{'type':'input_text','text':...}]",...}
`content` 是 **Python 字面量字符串**（不是 JSON），且个别行含非字面量节点，
所以不用 ast.literal_eval，改为 ast.parse 后只取 Dict 里的 Constant 文本节点。

用户消息 text 里裹着 <system-reminder>...</system-reminder> 宿主上下文，
真实输入在 <user_query>...</user_query> 内；导入前必须清洗，否则会把系统提示词当历史灌进 CLI。

两条出口：
- import_into_chat()  → 写 chat_messages(origin='wb_session')，网页里能看到原会话消息
- format_prompt()      → 拼进网页对话首轮 stdin，让 CLI 模型真的读到历史
"""

from __future__ import annotations

import ast
import datetime
import json
import os
import re
from pathlib import Path

import nav_store as store

PROJECTS = Path(os.environ.get("HT_WB_PROJECTS", r"C:\Users\zentiali\.workbuddy\projects"))
MAX_MESSAGES = 40
PER_MSG = 3000
PROMPT_LIMIT = 24000


def find_file(session_id: str) -> Path | None:
    if not session_id or not PROJECTS.is_dir():
        return None
    name = session_id + ".jsonl"
    direct = PROJECTS / name
    if direct.is_file():
        return direct
    try:
        for d in os.scandir(PROJECTS):
            if d.is_dir():
                p = Path(d.path) / name
                if p.is_file():
                    return p
    except OSError:
        return None
    return None


def _content_texts(content) -> list[str]:
    if isinstance(content, (list, tuple)):
        return [str(x.get("text", "")) for x in content if isinstance(x, dict) and x.get("text")]
    if not isinstance(content, str):
        return []
    try:
        node = ast.parse(content, mode="eval").body
    except (SyntaxError, ValueError):
        return []
    out = []
    if isinstance(node, (ast.List, ast.Tuple)):
        for el in node.elts:
            if not isinstance(el, ast.Dict):
                continue
            for k, v in zip(el.keys, el.values):
                if (isinstance(k, ast.Constant) and k.value == "text"
                        and isinstance(v, ast.Constant) and isinstance(v.value, str)):
                    out.append(v.value)
    return out


def clean_user(text: str) -> str:
    text = re.sub(r"<system-reminder\b[^>]*>.*?</system-reminder>", "", text, flags=re.S | re.I)
    m = re.search(r"<user_query>(.*?)</user_query>", text, flags=re.S)
    if m:
        text = m.group(1)
    text = re.sub(r"<image_local_path>.*?</image_local_path>", "", text, flags=re.S)
    return text.strip()


def read_messages(session_id: str, max_messages: int = MAX_MESSAGES,
                  per_msg: int = PER_MSG) -> list[dict]:
    """按时间顺序返回清洗后的消息，只取 user/assistant 文本。"""
    f = find_file(session_id)
    if not f:
        return []
    out: list[dict] = []
    try:
        with f.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if d.get("type") != "message" or d.get("role") not in ("user", "assistant"):
                    continue
                text = "".join(_content_texts(d.get("content")))
                if d["role"] == "user":
                    text = clean_user(text)
                if not text.strip():
                    continue
                if len(text) > per_msg:
                    text = text[:per_msg] + "\n…（本条已截断）"
                ts = d.get("timestamp")
                try:
                    t = int(ts)
                except (TypeError, ValueError):
                    t = 0
                out.append({"role": d["role"], "text": text, "ts": t})
    except OSError:
        return []
    return out[-max_messages:] if max_messages > 0 else out


def _fmt_ts(ts: int) -> str:
    if not ts:
        return "时间未知"
    return datetime.datetime.fromtimestamp(ts / 1000).strftime("%m-%d %H:%M")


def format_prompt(session_id: str, limit: int = PROMPT_LIMIT) -> str:
    """拼成首轮 stdin 的历史段落；优先保留最近的消息。"""
    msgs = read_messages(session_id)
    if not msgs:
        return ""
    parts: list[str] = []
    used = 0
    for m in reversed(msgs):
        s = f"[{_fmt_ts(m['ts'])}] {'我' if m['role']=='user' else 'WorkBuddy'}：{m['text']}"
        if used + len(s) > limit:
            break
        parts.append(s)
        used += len(s)
    parts.reverse()
    head = ("【WorkBuddy 原会话历史消息（只读导入，按时间顺序；已清洗宿主上下文）】\n"
            "以下是这条问题对应会话里已经发生过的对话，请据此接着处理，不要重复已做过的工作。\n")
    tail = "\n【历史消息结束】"
    return head + "\n\n".join(parts) + tail


def import_into_chat(chat_id: str, session_id: str) -> dict:
    """把历史消息写入 chat_messages，标记 origin='wb_session' 与网页发言区分。"""
    msgs = read_messages(session_id)
    if not msgs:
        return {"imported": 0, "session_id": session_id, "file": ""}
    # 幂等：同一对话不重复导入
    with store._LOCK:
        c = store.conn()
        cols = [r[1] for r in c.execute("PRAGMA table_info(chat_messages)")]
        if "origin" not in cols:
            c.execute("ALTER TABLE chat_messages ADD COLUMN origin TEXT NOT NULL DEFAULT 'web'")
        exists = c.execute("SELECT COUNT(*) n FROM chat_messages WHERE chat_id=? AND origin='wb_session'",
                           (chat_id,)).fetchone()["n"]
        if not exists:
            now = store.now_ms()
            for m in msgs:
                c.execute("INSERT INTO chat_messages(chat_id,role,text,created_at,origin) VALUES(?,?,?,?,?)",
                          (chat_id, m["role"], m["text"], m["ts"] or now, "wb_session"))
            c.execute("UPDATE chats SET updated_at=? WHERE id=?", (now, chat_id))
        c.commit()
    return {"imported": 0 if exists else len(msgs), "session_id": session_id,
            "file": str(find_file(session_id) or ""), "already": bool(exists)}
