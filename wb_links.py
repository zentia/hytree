"""hytree v2 · WorkBuddy 深链构造与跳转。

客户端实测口径（WorkBuddy 5.13.1 app.asar）：
- workbuddy://chat/<sessionId>       打开指定历史会话（官方任务通知点击路径）
- workbuddy://task?action=start&prompt=<text>  新建会话并以该文本启动任务
      parseTaskUrl 要求 hostname == 'task'，parseDeeplink 要求 action=start，
      prompt 上限 8000 字符；还支持 connectorIds / permissionMode / createCwd。
- 协议注册：HKCU\\Software\\Classes\\workbuddy\\shell\\open\\command -> WorkBuddy.exe "%1"

不修改 WorkBuddy 客户端，只通过系统协议处理器唤起它。
"""

from __future__ import annotations

import os
import sys
import urllib.parse
import webbrowser

import nav_store as store

PROMPT_LIMIT = 8000

_SOURCE_LABEL = {
    "session": "WorkBuddy 历史会话",
    "manual": "手工录入",
    "bug": "使用问题 / bug 台账",
    "feedback": "线上反馈单",
}
_STATUS_LABEL = {"open": "待处理", "doing": "处理中", "resolved": "已解决", "archived": "已归档"}


def chat_url(session_id: str) -> str:
    if not session_id:
        raise ValueError("该问题没有关联 WorkBuddy 会话")
    return "workbuddy://chat/" + urllib.parse.quote(session_id, safe="")


def build_prompt(iss: dict) -> str:
    cats = {x["id"]: x for x in store.categories()}
    lines = [
        "【WorkBuddy 问题导航台 · 接手处理】",
        f"问题：{iss['title']}",
        f"分类：{store.category_path(iss.get('category_id') or '', cats)}",
        f"来源：{_SOURCE_LABEL.get(iss.get('source', ''), iss.get('source', ''))}",
        f"状态：{_STATUS_LABEL.get(iss.get('status', ''), iss.get('status', ''))}",
    ]
    if iss.get("severity") and iss["severity"] != "normal":
        lines.append(f"严重度：{iss['severity']}")
    if iss.get("tags"):
        lines.append(f"标签：{iss['tags']}")
    if iss.get("detail"):
        lines.append("")
        lines.append("问题背景：")
        lines.append(iss["detail"])
    if iss.get("origin_url"):
        lines.append(f"原单据：{iss['origin_url']}")
    if iss.get("external_id"):
        lines.append(f"外部编号：{iss['external_id']}")
    if iss.get("session_id"):
        lines.append(f"关联会话 ID：{iss['session_id']}")
    lines.append("")
    lines.append("请基于以上背景在 WorkBuddy 中定位并处理该问题；若需要更多上下文，再向我确认。")
    text = "\n".join(lines)
    return text[:PROMPT_LIMIT]


def task_url(iss: dict) -> str:
    return "workbuddy://task?" + urllib.parse.urlencode(
        {"action": "start", "prompt": build_prompt(iss)}, quote_via=urllib.parse.quote
    )


def open_url(url: str) -> dict:
    """通过系统协议处理器唤起 WorkBuddy；失败时返回 url 供浏览器/手工兜底。"""
    try:
        if sys.platform == "win32":
            os.startfile(url)  # noqa: S606 - 仅本地生成的 workbuddy:// 或 https:// 链接
        else:
            webbrowser.open(url)
        return {"opened": True, "error": ""}
    except Exception as exc:  # 协议未注册 / 系统拦截
        return {"opened": False, "error": str(exc)}


def jump(payload: dict) -> dict:
    """mode: auto | chat | task | origin。

    auto = 有关联会话则回原会话，否则新建带上下文的任务（用户选定的默认行为）。
    """
    mode = (payload.get("mode") or "auto").strip()
    iid = (payload.get("issue_id") or "").strip()
    sid = (payload.get("session_id") or "").strip()
    iss = store.issue(iid) if iid else None
    if iid and not iss:
        raise ValueError("问题不存在")
    if iss:
        sid = sid or (iss.get("session_id") or "")

    if mode == "origin":
        if not iss or not iss.get("origin_url"):
            raise ValueError("该问题没有外部单据链接")
        url = iss["origin_url"]
        kind = "origin"
    elif mode == "chat" or (mode == "auto" and sid):
        url = chat_url(sid)
        kind = "chat"
    elif mode in ("task", "auto"):
        if not iss:
            raise ValueError("新建任务需要指定问题")
        url = task_url(iss)
        kind = "task"
    else:
        raise ValueError(f"非法跳转模式: {mode}")

    res = open_url(url)
    store.log_jump(iid, sid if kind == "chat" else "", kind, url)
    return {"mode": mode, "kind": kind, "url": url, **res}
