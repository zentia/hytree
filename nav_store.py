"""hytree v2 · WorkBuddy 问题分类导航台 —— 本地数据层。

用途：把 WorkBuddy 左侧「按工作空间分组」升级为可无限细分的问题分类树。
数据分四类来源（session / manual / bug / feedback），统一落在 issues 表，
分类树落在 categories 表，WorkBuddy 会话与分组是只读同步来的快照。

设计约束：
- 单 SQLite 连接 + 锁，journal_mode 保持 DELETE，不启用 WAL。
  （旧版高频开关 WAL 连接会产生 -wal/-shm 文件反复删除，进回收站堆积。）
- 对 WorkBuddy 主库只读，绝不写 WorkBuddy 自身数据。
- 不依赖任何第三方库，只用 Python 标准库。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("HT_DB", str(ROOT / "nav.db")))

_LOCK = threading.RLock()
_CONN: sqlite3.Connection | None = None

# WorkBuddy 左侧分组之下的「问题域」二级分类模板（可继续往下加任意层级）
DOMAINS = [
    "稳定性·崩溃与卡死",
    "性能·帧率与内存",
    "引擎·渲染与脚本",
    "构建·编译与工具链",
    "连接器·插件与授权",
    "企业微信·消息与协同",
    "自动化·巡检与机器人",
    "文档·知识与汇报",
    "故障排查·工具与平台",
    "需求开发·功能实现",
    "数据·配置与资源",
    "平台·系统与兼容",
    "其它·待归类",
]

# 顺序即优先级：先命中更具体的故障域，避免「企微日报」被泛化成文档类
_DOMAIN_RULES = [
    ("稳定性·崩溃与卡死", ["crash", "崩溃", "闪退", "堆栈", "stack", "卡死", "hang", "anr",
                          "sigtrap", "oom", "exception", "异常", "卡死率", "崩溃率", "输入法", "ime"]),
    ("性能·帧率与内存", ["性能", "帧率", "fps", "jank", "卡顿", "内存", "gpu", "cpu",
                        "掉帧", "优化", "spine", "timeline", "分帧", "profile"]),
    ("引擎·渲染与脚本", ["引擎", "unity", "lua", "xlua", "shader", "渲染", "动画", "mesh",
                        "贴图", "shadervariants", "assetbundle", "资源导入"]),
    ("构建·编译与工具链", ["编译", "build", "cmake", "链接", "msvc", "visual studio", "vs ",
                          "ide", "c++", "dll", "静态库", "构建", "git", "svn"]),
    ("连接器·插件与授权", ["连接器", "mcp", "插件", "plugin", "skill", "授权", "登录",
                          "token", "凭据", "oauth", "a2a", "api key", "端点", "接口"]),
    ("企业微信·消息与协同", ["企微", "企业微信", "群聊", "单聊", "聊天", "wecom", "消息推送"]),
    ("自动化·巡检与机器人", ["自动化", "定时", "巡检", "机器人", "cron", "automation", "监控"]),
    ("文档·知识与汇报", ["文档", "iwiki", "知识库", "周报", "日报", "自评", "okr", "汇报",
                        "总结", "专利", "方案", "报告", "整理", "归档", "脑图", "ppt"]),
    ("故障排查·工具与平台", ["排查", "定位", "失败", "报错", "无响应", "失效", "无法", "不支持",
                            "bug", "修复", "检查", "查看", "弹窗", "日志", "抓帧", "流水线",
                            "tapd", "aisee", "cursor", "powershell", "renderdoc", "断链",
                            "问题", "原因", "原因", "调试", "占比", "黑屏"]),
    ("需求开发·功能实现", ["重构", "添加", "新增", "增加", "实现", "制作", "复刻", "接入", "适配",
                          "克隆", "开发", "需求", "改造", "扩展", "支持", "功能", "设计"]),
    ("数据·配置与资源", ["配置", "导入", "导出", "资源", "lod", "assetdatabase", "序列化", "材质",
                        "acl", "压缩", "文件统计", "config", "合并", "资产"]),
    ("平台·系统与兼容", ["鸿蒙", "android", "ios", "粘贴板", "安装", "手机", "dx ", "windows",
                        "linux", "mac", "兼容", "分支", "版本"]),
]

ISSUE_STATUS = ("open", "doing", "resolved", "archived")
ISSUE_SOURCE = ("session", "manual", "bug", "feedback")


def now_ms() -> int:
    return int(time.time() * 1000)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def conn() -> sqlite3.Connection:
    """返回进程内唯一的连接；首次调用建表。"""
    global _CONN
    with _LOCK:
        if _CONN is None:
            DB_PATH.parent.mkdir(parents=True, exist_ok=True)
            c = sqlite3.connect(str(DB_PATH), timeout=15, check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=DELETE")
            c.execute("PRAGMA foreign_keys=OFF")
            _CONN = c
            _init_schema(c)
        return _CONN


def _init_schema(c: sqlite3.Connection) -> None:
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS categories (
            id TEXT PRIMARY KEY,
            parent_id TEXT,
            name TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            sort_order INTEGER NOT NULL DEFAULT 0,
            wb_space_id TEXT NOT NULL DEFAULT '',
            auto INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_cat_parent ON categories(parent_id);

        CREATE TABLE IF NOT EXISTS issues (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            detail TEXT NOT NULL DEFAULT '',
            category_id TEXT,
            source TEXT NOT NULL DEFAULT 'manual',
            status TEXT NOT NULL DEFAULT 'open',
            severity TEXT NOT NULL DEFAULT 'normal',
            tags TEXT NOT NULL DEFAULT '',
            session_id TEXT NOT NULL DEFAULT '',
            space_id TEXT NOT NULL DEFAULT '',
            origin_url TEXT NOT NULL DEFAULT '',
            external_id TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            resolved_at INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_issue_cat ON issues(category_id);
        CREATE INDEX IF NOT EXISTS idx_issue_session ON issues(session_id);
        CREATE INDEX IF NOT EXISTS idx_issue_status ON issues(status);

        CREATE TABLE IF NOT EXISTS sessions (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT '',
            cwd TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT '',
            space_id TEXT NOT NULL DEFAULT '',
            space_name TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '',
            mode TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL DEFAULT 0,
            last_activity_at INTEGER NOT NULL DEFAULT 0,
            is_background_automation INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_session_space ON sessions(space_id);

        CREATE TABLE IF NOT EXISTS spaces (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL DEFAULT '',
            primary_folder_path TEXT NOT NULL DEFAULT '',
            create_folder_path TEXT NOT NULL DEFAULT '',
            sort_order INTEGER NOT NULL DEFAULT 0,
            pinned INTEGER NOT NULL DEFAULT 0,
            deleted_at INTEGER
        );

        CREATE TABLE IF NOT EXISTS jumps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            issue_id TEXT NOT NULL DEFAULT '',
            session_id TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL,
            url TEXT NOT NULL,
            created_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )
    c.commit()


def set_meta(key: str, value: str) -> None:
    with _LOCK:
        conn().execute(
            "INSERT INTO meta(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value)
        )
        conn().commit()


def get_meta(key: str, default: str = "") -> str:
    with _LOCK:
        r = conn().execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r["value"] if r else default


def _dict(r: sqlite3.Row | None) -> dict | None:
    return dict(r) if r is not None else None


# ---------------------------------------------------------------- 分类树

def categories() -> list[dict]:
    with _LOCK:
        return [dict(r) for r in conn().execute(
            "SELECT * FROM categories ORDER BY sort_order, created_at, id")]


def category(cid: str) -> dict | None:
    with _LOCK:
        return _dict(conn().execute("SELECT * FROM categories WHERE id=?", (cid,)).fetchone())


def save_category(payload: dict) -> dict:
    """新增/重命名/移动分类。parent_id='' 表示根分类。"""
    cid = (payload.get("id") or "").strip()
    name = (payload.get("name") or "").strip()
    if not name:
        raise ValueError("分类名不能为空")
    parent_id = (payload.get("parent_id") or "").strip()
    if parent_id:
        p = category(parent_id)
        if not p:
            raise ValueError("父分类不存在")
        if cid and _is_descendant(parent_id, cid):
            raise ValueError("不能把分类挂到自己的子节点下")
    ts = now_ms()
    with _LOCK:
        c = conn()
        if cid:
            cur = c.execute("SELECT * FROM categories WHERE id=?", (cid,)).fetchone()
            if not cur:
                raise ValueError("分类不存在")
            c.execute(
                "UPDATE categories SET name=?,note=?,parent_id=?,sort_order=?,updated_at=? WHERE id=?",
                (name, (payload.get("note") or "").strip(), parent_id or None,
                 int(payload.get("sort_order") or cur["sort_order"]), ts, cid),
            )
        else:
            cid = new_id("cat")
            c.execute(
                "INSERT INTO categories(id,parent_id,name,note,sort_order,wb_space_id,auto,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,0,?,?)",
                (cid, parent_id or None, name, (payload.get("note") or "").strip(),
                 int(payload.get("sort_order") or 0), (payload.get("wb_space_id") or "").strip(), ts, ts),
            )
        c.commit()
    return category(cid)


def _is_descendant(maybe_child: str, ancestor: str) -> bool:
    """maybe_child 是否位于 ancestor 的子树下。"""
    seen = set()
    cur = maybe_child
    while cur and cur not in seen:
        if cur == ancestor:
            return True
        seen.add(cur)
        r = category(cur)
        cur = (r["parent_id"] or "") if r else ""
    return False


def delete_category(cid: str) -> dict:
    """删除分类本身；子分类上提一层，问题退回未分类，不级联删除数据。"""
    with _LOCK:
        c = conn()
        cat = category(cid)
        if not cat:
            raise ValueError("分类不存在")
        parent = cat["parent_id"] or None
        c.execute("UPDATE categories SET parent_id=?, updated_at=? WHERE parent_id=?",
                  (parent, now_ms(), cid))
        c.execute("UPDATE issues SET category_id=NULL, updated_at=? WHERE category_id=?",
                  (now_ms(), cid))
        c.execute("DELETE FROM categories WHERE id=?", (cid,))
        c.commit()
    return {"deleted": cid, "children_promoted": True}


MERGED_SPACES_KEY = "merged_space_ids"


def merge_category(src_id: str, dst_id: str) -> dict:
    """把源分类合并进目标分类：子分类与问题改挂目标，源节点删除，数据不丢。

    约束：目标不能是源的子孙（否则成环）；WorkBuddy 分组根的 space 映射会记录到
    meta.merged_space_ids，避免下次同步时被 ensure_space_roots 重新建成根。
    """
    src, dst = category(src_id), category(dst_id)
    if not src or not dst:
        raise ValueError("源分类或目标分类不存在")
    if src_id == dst_id:
        raise ValueError("不能合并到自身")
    if _is_descendant(dst_id, src_id):
        raise ValueError("目标分类不能是源分类的子节点（会形成环）")
    ts = now_ms()
    with _LOCK:
        c = conn()
        # 目标下已有同名自动子分类时先归并，否则合并后会出现成对重名的问题域节点
        twins_merged = 0
        src_children = [dict(r) for r in c.execute(
            "SELECT id,name,auto FROM categories WHERE parent_id=?", (src_id,))]
        for ch in src_children:
            if not ch["auto"]:
                continue
            twin = c.execute(
                "SELECT id FROM categories WHERE parent_id=? AND name=? AND auto=1 AND id<>? "
                "ORDER BY created_at,id LIMIT 1", (dst_id, ch["name"], ch["id"])).fetchone()
            if not twin:
                continue
            keep = twin["id"]
            c.execute("UPDATE issues SET category_id=?, updated_at=? WHERE category_id=?",
                      (keep, ts, ch["id"]))
            c.execute("UPDATE categories SET parent_id=?, updated_at=? WHERE parent_id=?",
                      (keep, ts, ch["id"]))
            c.execute("DELETE FROM categories WHERE id=?", (ch["id"],))
            twins_merged += 1
        children = c.execute("SELECT COUNT(*) n FROM categories WHERE parent_id=?", (src_id,)).fetchone()["n"]
        issues_n = c.execute("SELECT COUNT(*) n FROM issues WHERE category_id=?", (src_id,)).fetchone()["n"]
        c.execute("UPDATE categories SET parent_id=?, updated_at=? WHERE parent_id=?",
                  (dst_id, ts, src_id))
        c.execute("UPDATE issues SET category_id=?, updated_at=? WHERE category_id=?",
                  (dst_id, ts, src_id))
        merged_space = ""
        if src["wb_space_id"]:
            try:
                arr = json.loads(get_meta(MERGED_SPACES_KEY, "{}"))
            except ValueError:
                arr = {}
            if isinstance(arr, list):          # 兼容早期只记 space_id 的名单
                arr = {sid: "" for sid in arr}
            arr[src["wb_space_id"]] = dst_id  # 记录承接该分组的目标根
            c.execute("INSERT INTO meta(key,value) VALUES(?,?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (MERGED_SPACES_KEY, json.dumps(arr)))
            merged_space = src["wb_space_id"]
            if not dst["wb_space_id"]:
                c.execute("UPDATE categories SET wb_space_id=?, updated_at=? WHERE id=?",
                          (merged_space, ts, dst_id))
        c.execute("DELETE FROM categories WHERE id=?", (src_id,))
        c.commit()
    return {"src": src_id, "dst": dst_id, "children_moved": children,
            "issues_moved": issues_n, "twins_merged": twins_merged,
            "deleted_src": True, "space_kept": merged_space}


def category_path(cid: str, cats: dict[str, dict] | None = None) -> str:
    if not cid:
        return "未分类"
    cats = cats or {x["id"]: x for x in categories()}
    parts, seen, cur = [], set(), cid
    while cur and cur not in seen and cur in cats:
        seen.add(cur)
        parts.append(cats[cur]["name"])
        cur = cats[cur]["parent_id"] or ""
    return " / ".join(reversed(parts)) if parts else "未分类"


def tree() -> list[dict]:
    """返回带问题计数的嵌套树（计数含子树）。"""
    cats = categories()
    by_id = {x["id"]: x for x in cats}
    counts: dict[str, int] = {}
    with _LOCK:
        for r in conn().execute("SELECT category_id, COUNT(*) n FROM issues GROUP BY category_id"):
            if r["category_id"]:
                counts[r["category_id"]] = r["n"]
    nodes = {x["id"]: {**x, "direct": counts.get(x["id"], 0), "total": counts.get(x["id"], 0),
                       "children": []} for x in cats}
    roots = []
    for x in cats:
        n = nodes[x["id"]]
        p = x["parent_id"] or ""
        if p and p in nodes:
            nodes[p]["children"].append(n)
        else:
            roots.append(n)

    def roll(n: dict) -> int:
        n["total"] = n["direct"] + sum(roll(ch) for ch in n["children"])
        return n["total"]

    for r in roots:
        roll(r)
    return roots


# ---------------------------------------------------------------- 问题台账

def issue(iid: str) -> dict | None:
    with _LOCK:
        return _dict(conn().execute("SELECT * FROM issues WHERE id=?", (iid,)).fetchone())


def save_issue(payload: dict) -> dict:
    iid = (payload.get("id") or "").strip()
    title = (payload.get("title") or "").strip()
    if not title:
        raise ValueError("问题标题不能为空")
    source = (payload.get("source") or "manual").strip()
    if source not in ISSUE_SOURCE:
        raise ValueError(f"非法来源: {source}")
    status = (payload.get("status") or "open").strip()
    if status not in ISSUE_STATUS:
        raise ValueError(f"非法状态: {status}")
    cat_id = (payload.get("category_id") or "").strip()
    if cat_id and not category(cat_id):
        raise ValueError("分类不存在")
    fields = {
        "title": title,
        "detail": (payload.get("detail") or "").strip(),
        "category_id": cat_id or None,
        "source": source,
        "status": status,
        "severity": (payload.get("severity") or "normal").strip(),
        "tags": (payload.get("tags") or "").strip(),
        "session_id": (payload.get("session_id") or "").strip(),
        "space_id": (payload.get("space_id") or "").strip(),
        "origin_url": (payload.get("origin_url") or "").strip(),
        "external_id": (payload.get("external_id") or "").strip(),
    }
    ts = now_ms()
    with _LOCK:
        c = conn()
        if iid:
            cur = c.execute("SELECT * FROM issues WHERE id=?", (iid,)).fetchone()
            if not cur:
                raise ValueError("问题不存在")
            sets = ", ".join(f"{k}=?" for k in fields)
            c.execute(f"UPDATE issues SET {sets}, updated_at=? WHERE id=?",
                      (*fields.values(), ts, iid))
            if status == "resolved" and not cur["resolved_at"]:
                c.execute("UPDATE issues SET resolved_at=? WHERE id=?", (ts, iid))
            elif status != "resolved":
                c.execute("UPDATE issues SET resolved_at=NULL WHERE id=?", (iid,))
        else:
            iid = new_id("iss")
            cols = ["id", *fields.keys(), "created_at", "updated_at", "resolved_at"]
            vals = [iid, *fields.values(), ts, ts, ts if status == "resolved" else None]
            c.execute(
                f"INSERT INTO issues({','.join(cols)}) VALUES({','.join('?' for _ in cols)})", vals
            )
        c.commit()
    return issue(iid)


def delete_issue(iid: str) -> dict:
    with _LOCK:
        c = conn()
        c.execute("DELETE FROM issues WHERE id=?", (iid,))
        c.commit()
    return {"deleted": iid}


def issues(category_id: str = "", status: str = "", source: str = "", q: str = "",
           include_descendants: bool = True, limit: int = 500) -> list[dict]:
    """按分类/状态/来源/关键词筛选；分类默认包含子树。"""
    ids: set[str] | None = None
    if category_id:
        ids = {category_id}
        if include_descendants:
            cats = categories()
            changed = True
            while changed:
                changed = False
                for x in cats:
                    p = x["parent_id"] or ""
                    if p in ids and x["id"] not in ids:
                        ids.add(x["id"])
                        changed = True
    sql = "SELECT * FROM issues WHERE 1=1"
    args: list = []
    if ids:
        sql += f" AND category_id IN ({','.join('?' for _ in ids)})"
        args += list(ids)
    if status:
        sql += " AND status=?"
        args.append(status)
    if source:
        sql += " AND source=?"
        args.append(source)
    if q:
        sql += " AND (lower(title) LIKE ? OR lower(detail) LIKE ? OR lower(tags) LIKE ? OR lower(external_id) LIKE ?)"
        like = f"%{q.lower()}%"
        args += [like] * 4
    sql += " ORDER BY CASE status WHEN 'open' THEN 0 WHEN 'doing' THEN 1 WHEN 'resolved' THEN 2 ELSE 3 END, updated_at DESC LIMIT ?"
    args.append(limit)
    with _LOCK:
        rows = [dict(r) for r in conn().execute(sql, args)]
    cats = {x["id"]: x for x in categories()}
    for r in rows:
        r["category_path"] = category_path(r["category_id"] or "", cats)
    return rows


def overview() -> dict:
    with _LOCK:
        c = conn()
        by_status = {r["status"]: r["n"] for r in c.execute(
            "SELECT status, COUNT(*) n FROM issues GROUP BY status")}
        by_source = {r["source"]: r["n"] for r in c.execute(
            "SELECT source, COUNT(*) n FROM issues GROUP BY source")}
        total = c.execute("SELECT COUNT(*) n FROM issues").fetchone()["n"]
        sessions_n = c.execute("SELECT COUNT(*) n FROM sessions").fetchone()["n"]
        spaces_n = c.execute("SELECT COUNT(*) n FROM spaces WHERE deleted_at IS NULL OR deleted_at = -1").fetchone()["n"]
        cats_n = c.execute("SELECT COUNT(*) n FROM categories").fetchone()["n"]
    return {
        "total": total, "by_status": by_status, "by_source": by_source,
        "sessions": sessions_n, "spaces": spaces_n, "categories": cats_n,
        "last_sync": get_meta("last_sync"),
        "db": str(DB_PATH),
    }


# ---------------------------------------------------------------- 自动分类建议

def suggest_domain(title: str, detail: str = "", cwd: str = "") -> str:
    """按关键词给一条问题建议二级分类（问题域）；不做大模型调用。"""
    text = f"{title} {detail}".lower()
    for domain, words in _DOMAIN_RULES:
        if any(w in text for w in words):
            return domain
    # 未命中任何规则时按工作目录兜底，仍无依据才落到「其它·待归类」
    if cwd and cwd.lower().rstrip("\\/").endswith(("unity-engine-source", "client_proj")):
        return "引擎·渲染与脚本"
    return "其它·待归类"


def ensure_space_roots() -> int:
    """为每个 WorkBuddy 左侧分组生成一个根分类（幂等）。"""
    with _LOCK:
        spaces = [dict(r) for r in conn().execute(
            "SELECT * FROM spaces WHERE deleted_at IS NULL OR deleted_at = -1 ORDER BY sort_order, name")]
        existing = {r["wb_space_id"]: r["id"] for r in conn().execute(
            "SELECT id, wb_space_id FROM categories WHERE wb_space_id <> ''")}
        try:
            mm = json.loads(get_meta(MERGED_SPACES_KEY, "{}"))
        except ValueError:
            mm = {}
        merged = set(mm.keys()) if isinstance(mm, dict) else set(mm)
    ts, made = now_ms(), 0
    with _LOCK:
        c = conn()
        for i, s in enumerate(spaces):
            if s["id"] in existing or s["id"] in merged:
                continue
            cid = new_id("cat")
            c.execute(
                "INSERT INTO categories(id,parent_id,name,note,sort_order,wb_space_id,auto,created_at,updated_at) "
                "VALUES(?,NULL,?,?,?,?,1,?,?)",
                (cid, s["name"], f"WorkBuddy 左侧分组：{s['name']}（{s['primary_folder_path'] or s['create_folder_path']}）",
                 i, s["id"], ts, ts),
            )
            made += 1
        c.commit()
    return made


def dedupe_auto_nodes() -> dict:
    """同一父节点下、同名且 auto=1 的问题域节点归并为最早的一个。

    合并两个 WorkBuddy 分组根时，源根的同名问题域子分类会被改挂到目标根下，
    形成重名节点；只归一自动节点，用户手工建的同名分类（auto=0）不动。
    """
    with _LOCK:
        c = conn()
        rows = [dict(r) for r in c.execute(
            "SELECT id,parent_id,name,created_at FROM categories "
            "WHERE auto=1 AND parent_id IS NOT NULL ORDER BY created_at,id")]
        groups: dict[tuple[str, str], list[str]] = {}
        for r in rows:
            groups.setdefault((r["parent_id"], r["name"]), []).append(r["id"])
        merged, moved = 0, 0
        ts = now_ms()
        for (_parent, _name), ids in groups.items():
            if len(ids) < 2:
                continue
            keep = ids[0]
            for dup in ids[1:]:
                moved += c.execute("SELECT COUNT(*) n FROM issues WHERE category_id=?", (dup,)).fetchone()["n"]
                c.execute("UPDATE issues SET category_id=?, updated_at=? WHERE category_id=?", (keep, ts, dup))
                c.execute("UPDATE categories SET parent_id=?, updated_at=? WHERE parent_id=?", (keep, ts, dup))
                c.execute("DELETE FROM categories WHERE id=?", (dup,))
                merged += 1
        if merged:
            c.commit()
    return {"nodes_merged": merged, "issues_moved": moved}


def ensure_domain_node(root_id: str, domain: str) -> str:
    """在某个分组根下确保存在一个问题域二级分类，返回其 id。"""
    with _LOCK:
        c = conn()
        r = c.execute("SELECT id FROM categories WHERE parent_id=? AND name=? "
                      "ORDER BY created_at,id LIMIT 1", (root_id, domain)).fetchone()
        if r:
            return r["id"]
        cid = new_id("cat")
        ts = now_ms()
        order = DOMAINS.index(domain) if domain in DOMAINS else 99
        c.execute(
            "INSERT INTO categories(id,parent_id,name,note,sort_order,wb_space_id,auto,created_at,updated_at) "
            "VALUES(?,?,?,?,?,'',1,?,?)", (cid, root_id, domain, "按关键词自动建议的问题域", order, ts, ts)
        )
        c.commit()
        return cid


def auto_classify() -> dict:
    """先归并重名自动节点，再把未分类/自动节点下的问题挂到「左侧分组 / 问题域」两级树下。"""
    ensure_space_roots()
    dedup = dedupe_auto_nodes()
    with _LOCK:
        roots = {r["wb_space_id"]: r["id"] for r in conn().execute(
            "SELECT id, wb_space_id FROM categories WHERE wb_space_id <> ''")}
        # 未归类兜底根
        misc = conn().execute(
            "SELECT id FROM categories WHERE name='未归类会话' AND parent_id IS NULL").fetchone()
        if not misc:
            mid = new_id("cat")
            ts = now_ms()
            conn().execute(
                "INSERT INTO categories(id,parent_id,name,note,sort_order,wb_space_id,auto,created_at,updated_at) "
                "VALUES(?,NULL,'未归类会话','无 WorkBuddy 分组归属的会话与手工问题',999,'',1,?,?)", (mid, ts, ts)
            )
            conn().commit()
            misc_id = mid
        else:
            misc_id = misc["id"]
        auto_ids = [r["id"] for r in conn().execute(
            "SELECT id FROM categories WHERE auto=1 AND name IN (%s)" % ",".join("?" for _ in DOMAINS),
            DOMAINS)]
        cond = "i.category_id IS NULL OR i.category_id=''"
        args: list = []
        if auto_ids:
            cond += f" OR i.category_id IN ({','.join('?' for _ in auto_ids)})"
            args += auto_ids
        rows = [dict(r) for r in conn().execute(
            "SELECT i.*, s.title AS s_title, s.cwd AS s_cwd FROM issues i "
            "LEFT JOIN sessions s ON s.id=i.session_id WHERE " + cond, args)]
    try:
        mm = json.loads(get_meta(MERGED_SPACES_KEY, "{}"))
    except ValueError:
        mm = {}
    merged_map = mm if isinstance(mm, dict) else {x: "" for x in mm}
    cats_map = {x["id"]: x for x in categories()}

    def root_of(cid: str) -> str:
        """返回某分类所在的根 id；用于被合并分组的问题保持在当前根下。"""
        cur, seen = cid, set()
        while cur and cur in cats_map and cur not in seen:
            seen.add(cur)
            p = cats_map[cur]["parent_id"] or ""
            if not p:
                return cur
            cur = p
        return ""

    changed = 0
    for r in rows:
        sid = r["space_id"] or ""
        root = roots.get(sid, "")
        if not root and sid in merged_map:
            # 分组根已被合并：优先用记录的目标根，旧记录则沿用问题当前所在根
            target = merged_map[sid]
            root = target if target in cats_map else (root_of(r["category_id"] or "") or misc_id)
        if not root:
            root = misc_id
        domain = suggest_domain(r["title"], r["detail"], r.get("s_cwd") or "")
        node = ensure_domain_node(root, domain)
        with _LOCK:
            conn().execute("UPDATE issues SET category_id=?, updated_at=? WHERE id=?",
                           (node, now_ms(), r["id"]))
            conn().commit()
        changed += 1
    return {"classified": changed, "roots": len(roots),
            "deduped": dedup["nodes_merged"], "dedup_issues_moved": dedup["issues_moved"]}


# ---------------------------------------------------------------- 跳转日志

def log_jump(issue_id: str, session_id: str, kind: str, url: str) -> None:
    with _LOCK:
        conn().execute("INSERT INTO jumps(issue_id,session_id,kind,url,created_at) VALUES(?,?,?,?,?)",
                       (issue_id, session_id, kind, url, now_ms()))
        conn().commit()


def jumps(limit: int = 50) -> list[dict]:
    with _LOCK:
        return [dict(r) for r in conn().execute(
            "SELECT * FROM jumps ORDER BY id DESC LIMIT ?", (limit,))]
