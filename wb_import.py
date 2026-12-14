"""hytree v2 · WorkBuddy 本地数据只读同步。

从 WorkBuddy 主库 workbuddy.db 读 sessions / spaces / space_folders，
写入导航台自己的 nav.db，绝不回写 WorkBuddy 数据。

同步口径：
- 有效会话 = deleted_at IS NULL OR deleted_at = -1
- 人工会话（非后台自动化）自动登记为 source='session' 的问题条目，幂等，不覆盖用户后续编辑
- 后台自动化会话只进会话索引，避免 45+ 条每小时巡检刷屏；可在控制台手动「提升为问题」
- 同步完成后按「左侧分组 / 问题域」两级规则自动归类
"""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

import nav_store as store

WB_DB = Path(os.environ.get("HT_WB_DB", r"C:\Users\zentiali\.workbuddy\workbuddy.db"))


def _wb() -> sqlite3.Connection:
    if not WB_DB.exists():
        raise FileNotFoundError(f"WorkBuddy 主库不存在: {WB_DB}（可用 HT_WB_DB 指定）")
    c = sqlite3.connect(f"file:{WB_DB.as_posix()}?mode=ro", uri=True, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA query_only=ON")
    return c


def sync() -> dict:
    wb = _wb()
    try:
        spaces = [dict(r) for r in wb.execute(
            "SELECT id,name,primary_folder_path,create_folder_path,sort_order,pinned,deleted_at FROM spaces")]
        sessions = [dict(r) for r in wb.execute(
            "SELECT id,title,cwd,status,space_id,model,mode,created_at,updated_at,"
            "last_activity_at,is_background_automation FROM sessions "
            "WHERE deleted_at IS NULL OR deleted_at = -1")]
    finally:
        wb.close()

    space_name = {s["id"]: s["name"] for s in spaces}
    c = store.conn()
    ts = store.now_ms()
    with store._LOCK:
        for s in spaces:
            c.execute(
                "INSERT INTO spaces(id,name,primary_folder_path,create_folder_path,sort_order,pinned,deleted_at) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                "name=excluded.name, primary_folder_path=excluded.primary_folder_path, "
                "create_folder_path=excluded.create_folder_path, sort_order=excluded.sort_order, "
                "pinned=excluded.pinned, deleted_at=excluded.deleted_at",
                (s["id"], s["name"] or "", s["primary_folder_path"] or "",
                 s["create_folder_path"] or "", s["sort_order"] or 0, s["pinned"] or 0, s["deleted_at"]),
            )
        for s in sessions:
            c.execute(
                "INSERT INTO sessions(id,title,cwd,status,space_id,space_name,model,mode,created_at,"
                "updated_at,last_activity_at,is_background_automation) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET title=excluded.title, cwd=excluded.cwd, "
                "status=excluded.status, space_id=excluded.space_id, space_name=excluded.space_name, "
                "model=excluded.model, mode=excluded.mode, updated_at=excluded.updated_at, "
                "last_activity_at=excluded.last_activity_at, "
                "is_background_automation=excluded.is_background_automation",
                (s["id"], s["title"] or "", s["cwd"] or "", s["status"] or "",
                 s["space_id"] or "", space_name.get(s["space_id"] or "", ""),
                 s["model"] or "", s["mode"] or "", s["created_at"] or 0,
                 s["updated_at"] or 0, s["last_activity_at"] or 0,
                 1 if s["is_background_automation"] else 0),
            )
        created = 0
        for s in sessions:
            if s["is_background_automation"]:
                continue
            exists = c.execute("SELECT id FROM issues WHERE session_id=?", (s["id"],)).fetchone()
            if exists:
                continue
            detail = (f"来源：WorkBuddy 历史会话\n会话 ID：{s['id']}\n"
                      f"工作目录：{s['cwd'] or '（无）'}\n"
                      f"左侧分组：{space_name.get(s['space_id'] or '', '（无）')}")
            c.execute(
                "INSERT INTO issues(id,title,detail,category_id,source,status,severity,tags,session_id,"
                "space_id,origin_url,external_id,created_at,updated_at,resolved_at) "
                "VALUES(?,?,?,NULL,'session','open','normal','',?,?,'','',?,?,NULL)",
                (store.new_id("iss"), s["title"] or f"会话 {s['id'][:8]}", detail,
                 s["id"], s["space_id"] or "", s["created_at"] or ts, s["updated_at"] or ts),
            )
            created += 1
        c.commit()
    store.set_meta("last_sync", str(ts))
    classified = store.auto_classify()
    return {
        "spaces": len(spaces), "sessions": len(sessions),
        "session_issues_created": created, "auto_classified": classified["classified"],
        "roots": classified["roots"], "synced_at": ts,
    }


def sessions(q: str = "", limit: int = 300, only_unlinked: bool = False) -> list[dict]:
    sql = "SELECT s.*, (SELECT COUNT(*) FROM issues i WHERE i.session_id=s.id) AS linked FROM sessions s WHERE 1=1"
    args: list = []
    if q:
        sql += " AND (lower(s.title) LIKE ? OR lower(s.cwd) LIKE ? OR lower(s.space_name) LIKE ?)"
        like = f"%{q.lower()}%"
        args += [like] * 3
    if only_unlinked:
        sql += " AND NOT EXISTS(SELECT 1 FROM issues i WHERE i.session_id=s.id)"
    sql += " ORDER BY s.last_activity_at DESC LIMIT ?"
    args.append(limit)
    with store._LOCK:
        return [dict(r) for r in store.conn().execute(sql, args)]


def promote(session_id: str) -> dict:
    """把会话索引中的任意会话提升为问题条目（幂等）。"""
    with store._LOCK:
        r = store.conn().execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        if not r:
            raise ValueError("会话不存在，请先同步")
        s = dict(r)
        cur = store.conn().execute("SELECT id FROM issues WHERE session_id=?", (session_id,)).fetchone()
        if cur:
            return store.issue(cur["id"])
    return store.save_issue({
        "title": s["title"] or f"会话 {session_id[:8]}",
        "detail": (f"来源：WorkBuddy 会话（手动提升）\n会话 ID：{session_id}\n"
                   f"工作目录：{s['cwd'] or '（无）'}\n左侧分组：{s['space_name'] or '（无）'}"),
        "source": "session", "status": "open", "session_id": session_id,
        "space_id": s["space_id"] or "",
    })


if __name__ == "__main__":
    print(sync())
