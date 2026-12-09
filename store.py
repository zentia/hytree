"""
hytree 持久化（P0）—— SQLite 事务存储，让树的状态跨进程/跨次运行可恢复且并发安全。

与 P0 之前的区别：
- tree.json 单文件 → SQLite（WAL + 事务，原子写，busy_timeout 处理并发）。
- 提供 mutate()：在单个 IMMEDIATE 事务内 load→改→save，避免并发 add 丢数据。
- 提供 runs / tick_log：记录生长轨迹与断点续跑状态，供可观测性与续跑使用。
- 首次运行自动从旧 tree.json 迁移，不丢已有树。

注意：本文件只属于【承载基础设施层】，不参与任何"树的生长逻辑"决策。
"""

from __future__ import annotations

import functools
import json
import os
import sqlite3
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Callable

from protocol import Abstraction, AdviceLevel, Goal, Node


def readonly_retry(fn):
    """Windows 下多进程打开同一库时，纯读查询偶尔报 readonly/locked，短暂重试即可。"""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        for i in range(3):
            try:
                return fn(*args, **kwargs)
            except sqlite3.OperationalError as e:
                msg = str(e).lower()
                if i == 2 or ("readonly" not in msg and "locked" not in msg):
                    raise
                time.sleep(0.05 * (i + 1))
    return wrapper


DB_PATH = Path(os.environ.get("HYTREE_DB") or (Path(__file__).parent / "hytree.db"))
LEGACY_JSON = Path(__file__).parent / "tree.json"
_SCHEMA_READY: dict[str, bool] = {}


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.execute("PRAGMA busy_timeout=10000")
    # 默认 DELETE 模式：事务原子性与并发安全由 BEGIN IMMEDIATE + busy_timeout 保证。
    # WAL 只是读写并发优化，且在 Windows 上两进程首次建库时会竞争失败（readonly），
    # 属 P1/P3 规模化范畴，故设为可选（HYTREE_WAL=1）。
    if os.environ.get("HYTREE_WAL") == "1":
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError:
            pass
    # schema 是 DDL 写操作，每次连接都跑会在高并发/多进程下撞写锁
    # （日志实测 sqlite3.OperationalError: attempt to write a readonly database）。
    # 每个进程对每个库只检查一次，后续连接纯读写。
    key = str(DB_PATH)
    if not _SCHEMA_READY.get(key):
        _ensure_schema(conn)
        _SCHEMA_READY[key] = True
    return conn


def _ensure_schema(conn: sqlite3.Connection):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS nodes (
            node_id TEXT PRIMARY KEY,
            layer   INTEGER NOT NULL,
            goals   TEXT NOT NULL,
            data    TEXT NOT NULL,
            model   TEXT
        );
        CREATE TABLE IF NOT EXISTS edges (
            parent_id TEXT NOT NULL,
            child_id  TEXT NOT NULL,
            PRIMARY KEY (parent_id, child_id)
        );
        CREATE TABLE IF NOT EXISTS roots (
            node_id TEXT PRIMARY KEY
        );
        CREATE TABLE IF NOT EXISTS runs (
            run_id     TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            status     TEXT NOT NULL,
            last_tick  INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS tick_log (
            run_id TEXT NOT NULL,
            tick   INTEGER NOT NULL,
            action TEXT NOT NULL,
            msg    TEXT NOT NULL,
            ts     TEXT NOT NULL,
            PRIMARY KEY (run_id, tick)
        );
        CREATE TABLE IF NOT EXISTS rule_catalog (
            id     TEXT PRIMARY KEY,
            weight REAL NOT NULL,
            text   TEXT NOT NULL,
            hint   TEXT NOT NULL DEFAULT '',
            tools  TEXT NOT NULL DEFAULT '[]',
            plugin TEXT NOT NULL DEFAULT '',
            alias  TEXT NOT NULL DEFAULT '',
            ts     TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS tree_ops (
            seq     INTEGER PRIMARY KEY AUTOINCREMENT,
            payload TEXT NOT NULL,
            ts      TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS rule_changes (
            nid   TEXT PRIMARY KEY,
            rules TEXT NOT NULL,
            ts    TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS deleted_goals (
            gid TEXT PRIMARY KEY,
            ts  TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS induction_cache (
            key     TEXT PRIMARY KEY,
            kind    TEXT NOT NULL,
            payload TEXT NOT NULL,
            ts      TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS service_log (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            ts        TEXT NOT NULL,
            run_id    TEXT,
            tick      INTEGER,
            action    TEXT,
            msg       TEXT,
            elapsed   REAL,
            api_calls INTEGER DEFAULT 0,
            prompt_len INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS config (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS goal_lessons (
            gid     TEXT NOT NULL,
            nid     TEXT NOT NULL,
            intent  TEXT NOT NULL,
            reason  TEXT NOT NULL,
            result  TEXT NOT NULL,
            ts      TEXT NOT NULL,
            PRIMARY KEY (gid, ts)
        );
        CREATE TABLE IF NOT EXISTS exec_progress (
            gid     TEXT PRIMARY KEY,
            nid     TEXT NOT NULL,
            started TEXT NOT NULL,
            status  TEXT NOT NULL,
            steps   TEXT NOT NULL DEFAULT '[]'
        );
        CREATE TABLE IF NOT EXISTS decide_trace (
            id                    INTEGER PRIMARY KEY AUTOINCREMENT,
            ts                    TEXT NOT NULL,
            trace_id              TEXT UNIQUE,
            run_id                TEXT,
            tick                  INTEGER,
            state_schema_version  TEXT,
            feature_set_version   TEXT,
            action_set_hash       TEXT,
            chosen_action_id      TEXT,
            chosen_in_action_set  INTEGER,
            chosen_source         TEXT,
            model_version         TEXT,
            outcome_achieved      TEXT,
            payload               TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_decide_trace_ts ON decide_trace(ts);
    """)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(rule_catalog)")}
    if "alias" not in cols:
        conn.execute("ALTER TABLE rule_catalog ADD COLUMN alias TEXT NOT NULL DEFAULT ''")
    # 兼容已有库：缺 model 列时补上
    cols = {r[1] for r in conn.execute("PRAGMA table_info(nodes)")}
    if "model" not in cols:
        conn.execute("ALTER TABLE nodes ADD COLUMN model TEXT")
        conn.commit()
    log_cols = {r[1] for r in conn.execute("PRAGMA table_info(service_log)")}
    if "prompt_len" not in log_cols:
        conn.execute("ALTER TABLE service_log ADD COLUMN prompt_len INTEGER DEFAULT 0")
        conn.commit()


# --- 序列化 ---------------------------------------------------------------
def _node_rows(tree: Tree):
    for nid, n in tree.nodes.items():
        goals = {}
        for gid, g in n.goals.items():
            goals[gid] = {
                "id": g.id, "intent": g.intent,
                "scope": g.scope, "success_criteria": g.success_criteria,
                "origin": g.origin, "status": g.status, "result": g.result,
                "clearer": g.clearer,
                "achieved": g.achieved, "achieved_by": g.achieved_by,
            }
        data = {}
        for k, v in n.data.items():
            if k == "_abstraction" and isinstance(v, Abstraction):
                data[k] = {
                    "category": v.category,
                    "commonalities": v.commonalities,
                    "advice": [[a.value, c] for a, c in v.advice],
                    "clearer_goals": v.clearer_goals,
                }
            elif isinstance(v, (str, int, float, bool, list, dict, type(None))):
                data[k] = v
        edges = [c.node_id for c in n.children]
        yield nid, n.layer, json.dumps(goals, ensure_ascii=False), json.dumps(data, ensure_ascii=False), n.model, edges


def _save_to_conn(conn: sqlite3.Connection, tree: Tree):
    conn.execute("DELETE FROM edges")
    conn.execute("DELETE FROM roots")
    conn.execute("DELETE FROM nodes")
    for nid, layer, goals, data, model, edges in _node_rows(tree):
        conn.execute("INSERT INTO nodes VALUES (?,?,?,?,?)", (nid, layer, goals, data, model))
        for cid in dict.fromkeys(edges):  # 去重
            conn.execute("INSERT OR IGNORE INTO edges VALUES (?,?)", (nid, cid))
    for r in dict.fromkeys(r.node_id for r in tree.roots):
        conn.execute("INSERT OR IGNORE INTO roots VALUES (?)", (r,))


def _load_from_conn(conn: sqlite3.Connection) -> Tree:
    from core import Tree   # 延迟导入，避免 core → rules → store 循环
    tree = Tree()
    rows = conn.execute("SELECT node_id, layer, goals, data, model FROM nodes").fetchall()
    for nid, layer, goals_json, data_json, model in rows:
        node = Node(nid, layer=layer)
        node.model = model
        for gid, g in json.loads(goals_json).items():
            node.goals[gid] = Goal(
                id=g.get("id", gid), intent=g.get("intent", ""),
                scope=g.get("scope", []), success_criteria=g.get("success_criteria", []),
                origin=g.get("origin", "requester"),
                status=g.get("status", "pending"), result=g.get("result", ""),
                clearer=g.get("clearer", ""),
                achieved=g.get("achieved", ""), achieved_by=g.get("achieved_by", ""),
            )
        for k, v in json.loads(data_json).items():
            if k == "_abstraction" and isinstance(v, dict):
                node.data[k] = Abstraction(
                    category=v.get("category", ""),
                    commonalities=v.get("commonalities", []),
                    advice=[(AdviceLevel(a), c) for a, c in v.get("advice", [])],
                    clearer_goals=v.get("clearer_goals", []),
                )
            else:
                node.data[k] = v
        tree.nodes[nid] = node
    for pid, cid in conn.execute("SELECT parent_id, child_id FROM edges"):
        if pid in tree.nodes and cid in tree.nodes:
            child = tree.nodes[cid]
            child.parent = tree.nodes[pid]
            tree.nodes[pid].children.append(child)
    tree.roots = [tree.nodes[r] for (r,) in conn.execute("SELECT node_id FROM roots") if r in tree.nodes]
    return tree


# --- 公开接口（签名与旧版一致） -------------------------------------------
@readonly_retry
def save(tree: Tree, path: Path | None = None):
    """全量快照写入（原子事务）。"""
    conn = _connect()
    try:
        with conn:
            _save_to_conn(conn, tree)
    finally:
        conn.close()


@readonly_retry
def load(path: Path | None = None) -> Tree:
    conn = _connect()
    try:
        _migrate_if_needed(conn)
        conn.commit()
        return _load_from_conn(conn)
    finally:
        conn.close()


@readonly_retry
def mutate(fn: Callable[[Tree], None]) -> Tree:
    """在单个 IMMEDIATE 事务内 load→fn→save，保证并发安全（不会丢并发 add）。"""
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        _migrate_if_needed(conn)
        tree = _load_from_conn(conn)
        fn(tree)
        _save_to_conn(conn, tree)
        conn.commit()
        return tree
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _migrate_if_needed(conn: sqlite3.Connection):
    """首次运行且存在旧 tree.json 时导入，避免丢失已有树。"""
    if not LEGACY_JSON.exists():
        return
    if conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0] > 0:
        return
    payload = json.loads(LEGACY_JSON.read_text(encoding="utf-8"))
    nodes_data = payload.get("nodes", {})
    # 只做 execute，事务由调用方（load 的 commit / mutate 的 IMMEDIATE 事务）管理
    for nid, nd in nodes_data.items():
        goals = json.dumps(nd.get("goals", {}), ensure_ascii=False)
        data = json.dumps(nd.get("data", {}), ensure_ascii=False)
        conn.execute("INSERT OR REPLACE INTO nodes (node_id,layer,goals,data,model) VALUES (?,?,?,?,?)",
                     (nid, nd.get("layer", 0), goals, data, nd.get("model")))
        for cid in dict.fromkeys(nd.get("children", [])):
            conn.execute("INSERT OR IGNORE INTO edges VALUES (?,?)", (nid, cid))
    for r in payload.get("roots", []):
        conn.execute("INSERT OR IGNORE INTO roots VALUES (?)", (r,))


# --- 生长轨迹 / 断点续跑 ---------------------------------------------------
def get_active_run() -> str | None:
    conn = _connect()
    try:
        row = conn.execute("SELECT run_id FROM runs WHERE status='active' ORDER BY created_at DESC LIMIT 1").fetchone()
        return row[0] if row else None
    finally:
        conn.close()


@readonly_retry
def create_run() -> str:
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
    conn = _connect()
    try:
        with conn:
            conn.execute("INSERT INTO runs VALUES (?,?,?,?)",
                         (run_id, datetime.now().isoformat(), "active", 0))
    finally:
        conn.close()
    return run_id


@readonly_retry
def append_tick(run_id: str, tick: int, action: dict, msg: str):
    conn = _connect()
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO tick_log VALUES (?,?,?,?,?)",
                         (run_id, tick, json.dumps(action, ensure_ascii=False), msg,
                          datetime.now().isoformat()))
            conn.execute("UPDATE runs SET last_tick=? WHERE run_id=?", (tick, run_id))
    finally:
        conn.close()


@readonly_retry
def finish_run(run_id: str, status: str):
    conn = _connect()
    try:
        with conn:
            conn.execute("UPDATE runs SET status=? WHERE run_id=?", (status, run_id))
    finally:
        conn.close()


def get_run_history(run_id: str, limit: int = 8) -> list[dict]:
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT tick, action, msg FROM tick_log WHERE run_id=? ORDER BY tick DESC LIMIT ?",
            (run_id, limit)).fetchall()
        return [{"tick": t, "action": a, "msg": m} for t, a, m in reversed(rows)]
    finally:
        conn.close()


def get_cache(key: str, kind: str) -> dict | None:
    conn = _connect()
    try:
        row = conn.execute("SELECT payload FROM induction_cache WHERE key=? AND kind=?",
                           (key, kind)).fetchone()
        return json.loads(row[0]) if row else None
    finally:
        conn.close()


@readonly_retry
def put_cache(key: str, kind: str, payload: dict):
    conn = _connect()
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO induction_cache VALUES (?,?,?,?)",
                         (key, kind, json.dumps(payload, ensure_ascii=False),
                          datetime.now().isoformat()))
    finally:
        conn.close()


@readonly_retry
def clear_cache():
    conn = _connect()
    try:
        with conn:
            conn.execute("DELETE FROM induction_cache")
    finally:
        conn.close()


@readonly_retry
def update_goal(gid: str, expected: set[str] | None = None, **fields) -> bool:
    """局部更新单个 Goal，不做全量快照覆盖。

    验收/重试这类用户动作只改一个 Goal 的字段，必须与决策步的全量 save 解耦，
    否则会互相覆盖。expected 用于校验当前状态，避免非法状态转换。
    """
    conn = _connect()
    try:
        with conn:
            rows = conn.execute("SELECT node_id, goals FROM nodes").fetchall()
            for nid, goals_json in rows:
                goals = json.loads(goals_json)
                if gid not in goals:
                    continue
                if expected is not None and goals[gid].get("status", "pending") not in expected:
                    return False
                goals[gid].update(fields)
                conn.execute("UPDATE nodes SET goals=? WHERE node_id=?",
                             (json.dumps(goals, ensure_ascii=False), nid))
                return True
        return False
    finally:
        conn.close()


def recent_deletions() -> list[str]:
    """显式删除记录，供决策步合并用（不能靠"库里不存在"推断删除）。"""
    conn = _connect()
    try:
        return [r[0] for r in conn.execute("SELECT gid FROM deleted_goals")]
    finally:
        conn.close()


def clear_deletions(gids: list[str]):
    if not gids:
        return
    conn = _connect()
    try:
        with conn:
            conn.executemany("DELETE FROM deleted_goals WHERE gid=?", [(g,) for g in gids])
    finally:
        conn.close()


@readonly_retry
def add_lesson(gid: str, nid: str, intent: str, reason: str, result: str):
    conn = _connect()
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO goal_lessons VALUES (?,?,?,?,?,?)",
                         (gid, nid, intent, reason, result, datetime.now().isoformat()))
    finally:
        conn.close()


@readonly_retry
def lessons_for(nid: str, limit: int = 3) -> list[dict]:
    conn = _connect()
    try:
        return [{"gid": g, "nid": n, "intent": i, "reason": r, "result": s, "ts": t}
                for g, n, i, r, s, t in conn.execute(
                    "SELECT gid,nid,intent,reason,result,ts FROM goal_lessons "
                    "WHERE nid=? ORDER BY ts DESC LIMIT ?", (nid, limit))]
    finally:
        conn.close()


@readonly_retry
def lesson_reasons(limit: int = 200) -> dict[str, list[str]]:
    """按 gid 汇总非空拒绝原因/教训，供前端详情面板展示。"""
    conn = _connect()
    try:
        rows = conn.execute("SELECT gid, reason FROM goal_lessons "
                            "WHERE reason IS NOT NULL AND reason != '' "
                            "ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
    finally:
        conn.close()
    out: dict[str, list[str]] = {}
    for gid, reason in rows:
        out.setdefault(gid, []).append(reason[:200])
    return out


def all_lessons(limit: int = 10) -> list[dict]:
    conn = _connect()
    try:
        return [{"gid": g, "nid": n, "intent": i, "reason": r, "result": s, "ts": t}
                for g, n, i, r, s, t in conn.execute(
                    "SELECT gid,nid,intent,reason,result,ts FROM goal_lessons "
                    "ORDER BY ts DESC LIMIT ?", (limit,))]
    finally:
        conn.close()


@readonly_retry
def find_goal(gid: str) -> dict | None:
    conn = _connect()
    try:
        for nid, blob in conn.execute("SELECT node_id, goals FROM nodes").fetchall():
            goals = json.loads(blob)
            if gid in goals:
                return {"nid": nid, **goals[gid]}
        return None
    finally:
        conn.close()


@readonly_retry
def start_progress(gid: str, nid: str):
    conn = _connect()
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO exec_progress VALUES (?,?,?,?,?)",
                         (gid, nid, datetime.now().isoformat(), "running", "[]"))
    finally:
        conn.close()


@readonly_retry
def append_progress(gid: str, line: str):
    conn = _connect()
    try:
        with conn:
            row = conn.execute("SELECT steps FROM exec_progress WHERE gid=?", (gid,)).fetchone()
            if row is None:
                return
            steps = json.loads(row[0])
            steps.append(line)
            conn.execute("UPDATE exec_progress SET steps=? WHERE gid=?",
                         (json.dumps(steps[-40:], ensure_ascii=False), gid))
    finally:
        conn.close()


@readonly_retry
def finish_progress(gid: str, status: str):
    conn = _connect()
    try:
        with conn:
            conn.execute("UPDATE exec_progress SET status=? WHERE gid=?", (status, gid))
    finally:
        conn.close()


@readonly_retry
def recover_progress() -> int:
    """服务重启时把残留的 running 目标放回 pending，轨迹标记为中断。"""
    conn = _connect()
    try:
        with conn:
            gids = [r[0] for r in conn.execute(
                "SELECT gid FROM exec_progress WHERE status='running'")]
            if not gids:
                return 0
            conn.execute("UPDATE exec_progress SET status='failed' WHERE status='running'")
            for nid, blob in conn.execute("SELECT node_id, goals FROM nodes").fetchall():
                goals = json.loads(blob)
                changed = False
                for g in goals.values():
                    if g.get("status") == "running":
                        g["status"] = "pending"
                        g["result"] = ""
                        g["success_criteria"] = []
                        changed = True
                if changed:
                    conn.execute("UPDATE nodes SET goals=? WHERE node_id=?",
                                 (json.dumps(goals, ensure_ascii=False), nid))
            return len(gids)
    finally:
        conn.close()


@readonly_retry
def get_progress() -> list[dict]:
    conn = _connect()
    try:
        return [{"gid": g, "nid": n, "started": s, "status": st,
                 "steps": json.loads(steps)}
                for g, n, s, st, steps in conn.execute(
                    "SELECT gid, nid, started, status, steps FROM exec_progress "
                    "ORDER BY started DESC LIMIT 30")]
    finally:
        conn.close()


@readonly_retry
def get_config(key: str, default: str = "") -> str:
    conn = _connect()
    try:
        row = conn.execute("SELECT value FROM config WHERE key=?", (key,)).fetchone()
        return row[0] if row else default
    finally:
        conn.close()


@readonly_retry
def set_config(key: str, value: str) -> bool:
    conn = _connect()
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO config VALUES (?,?)", (key, value))
        return True
    finally:
        conn.close()


@readonly_retry
def load_rule_catalog() -> dict:
    """规范目录以 SQLite 为唯一真值源。"""
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT id, weight, text, hint, tools, plugin, alias FROM rule_catalog").fetchall()
        return {i: {"weight": w, "text": t, "hint": h,
                    "tools": json.loads(tools), "plugin": p, "alias": a}
                for i, w, t, h, tools, p, a in rows}
    finally:
        conn.close()


@readonly_retry
def upsert_rule(rule_id: str, fields: dict) -> bool:
    conn = _connect()
    try:
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO rule_catalog "
                "(id, weight, text, hint, tools, plugin, alias, ts) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (rule_id, float(fields.get("weight", 0.5)), fields.get("text", ""),
                 fields.get("hint", ""), json.dumps(fields.get("tools", []), ensure_ascii=False),
                 fields.get("plugin", ""), fields.get("alias", ""),
                 datetime.now().isoformat()))
        return True
    finally:
        conn.close()


@readonly_retry
def delete_rule(rule_id: str) -> bool:
    conn = _connect()
    try:
        with conn:
            cur = conn.execute("DELETE FROM rule_catalog WHERE id=?", (rule_id,))
        return cur.rowcount > 0
    finally:
        conn.close()


@readonly_retry
def add_tree_op(payload: dict):
    conn = _connect()
    try:
        with conn:
            conn.execute("INSERT INTO tree_ops(payload, ts) VALUES (?,?)",
                         (json.dumps(payload, ensure_ascii=False),
                          datetime.now().isoformat()))
    finally:
        conn.close()


def pending_tree_ops() -> list[tuple[int, dict]]:
    conn = _connect()
    try:
        return [(seq, json.loads(blob))
                for seq, blob in conn.execute("SELECT seq, payload FROM tree_ops ORDER BY seq")]
    finally:
        conn.close()


def clear_tree_ops(seqs: list[int]):
    if not seqs:
        return
    conn = _connect()
    try:
        with conn:
            conn.executemany("DELETE FROM tree_ops WHERE seq=?", [(x,) for x in seqs])
    finally:
        conn.close()


@readonly_retry
def set_node_rules(nid: str, ids: list[str]) -> bool:
    """人工修改节点规范：局部更新 data["_rules"]，并写显式变更记录。

    变更记录供决策步合并，避免被全量 save 的旧快照覆盖。
    """
    conn = _connect()
    try:
        with conn:
            row = conn.execute("SELECT data FROM nodes WHERE node_id=?", (nid,)).fetchone()
            if row is None:
                return False
            data = json.loads(row[0])
            data["_rules"] = ids
            conn.execute("UPDATE nodes SET data=? WHERE node_id=?",
                         (json.dumps(data, ensure_ascii=False), nid))
            conn.execute("INSERT OR REPLACE INTO rule_changes VALUES (?,?,?)",
                         (nid, json.dumps(ids, ensure_ascii=False),
                          datetime.now().isoformat()))
        return True
    finally:
        conn.close()


def pending_rule_changes() -> list[tuple[str, list[str]]]:
    conn = _connect()
    try:
        return [(nid, json.loads(blob))
                for nid, blob in conn.execute("SELECT nid, rules FROM rule_changes")]
    finally:
        conn.close()


def clear_rule_changes(nids: list[str]):
    if not nids:
        return
    conn = _connect()
    try:
        with conn:
            conn.executemany("DELETE FROM rule_changes WHERE nid=?", [(n,) for n in nids])
    finally:
        conn.close()


@readonly_retry
def delete_goal(gid: str) -> bool:
    """局部删除单个 Goal，不做全量快照覆盖（与 update_goal 同理）。

    只删目标，保留节点；空节点由模型自主决定是否收编/归类。
    """
    conn = _connect()
    try:
        with conn:
            for nid, goals_json in conn.execute("SELECT node_id, goals FROM nodes").fetchall():
                goals = json.loads(goals_json)
                if gid not in goals:
                    continue
                del goals[gid]
                conn.execute("UPDATE nodes SET goals=? WHERE node_id=?",
                             (json.dumps(goals, ensure_ascii=False), nid))
                conn.execute("INSERT OR REPLACE INTO deleted_goals VALUES (?,?)",
                             (gid, datetime.now().isoformat()))
                return True
        return False
    finally:
        conn.close()


def today_api_calls() -> int:
    """今日累计 API 调用数（基于 service_log，跨进程/重启持久）。"""
    conn = _connect()
    try:
        return conn.execute(
            "SELECT COALESCE(SUM(api_calls),0) FROM service_log "
            "WHERE substr(ts,1,10)=?", (datetime.now().strftime("%Y-%m-%d"),)
        ).fetchone()[0]
    finally:
        conn.close()


def cache_size() -> int:
    conn = _connect()
    try:
        return conn.execute("SELECT COUNT(*) FROM induction_cache").fetchone()[0]
    finally:
        conn.close()


@readonly_retry
def log_service(ts: str, run_id: str | None, tick: int | None,
                action: str, msg: str, elapsed: float, api_calls: int = 0,
                prompt_len: int = 0):
    conn = _connect()
    try:
        with conn:
            conn.execute(
                "INSERT INTO service_log (ts,run_id,tick,action,msg,elapsed,api_calls,prompt_len) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (ts, run_id, tick, action, msg, elapsed, api_calls, prompt_len))
    finally:
        conn.close()


@readonly_retry
def append_decide_trace(trace: dict):
    conn = _connect()
    try:
        with conn:
            conn.execute(
                "INSERT OR IGNORE INTO decide_trace "
                "(ts,trace_id,run_id,tick,state_schema_version,feature_set_version,"
                "action_set_hash,chosen_action_id,chosen_in_action_set,chosen_source,"
                "model_version,outcome_achieved,payload) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (trace.get("ts"), trace.get("trace_id"), trace.get("run_id"),
                 trace.get("tick"), trace.get("state_schema_version"),
                 trace.get("feature_set_version"), trace.get("action_set_hash"),
                 trace.get("chosen_action_id"),
                 1 if trace.get("chosen_in_action_set") else 0,
                 trace.get("chosen_source"), trace.get("model_version"),
                 (trace.get("outcome") or {}).get("achieved", ""),
                 json.dumps(trace, ensure_ascii=False)))
    finally:
        conn.close()


def service_stats() -> dict:
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(api_calls),0), COALESCE(AVG(elapsed),0), "
            "COALESCE(AVG(CASE WHEN prompt_len>0 THEN prompt_len END),0), MAX(ts) "
            "FROM service_log").fetchone()
        return {"steps": row[0], "api_calls": row[1],
                "avg_elapsed": round(row[2], 2),
                "avg_prompt_len": round(row[3]), "last_ts": row[4]}
    finally:
        conn.close()


def recent_service_log(limit: int = 20) -> list[dict]:
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT ts,tick,action,msg,elapsed,api_calls,prompt_len FROM service_log "
            "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{"ts": t, "tick": k, "action": a, "msg": m,
                 "elapsed": e, "api_calls": c, "prompt_len": p}
                for t, k, a, m, e, c, p in rows]
    finally:
        conn.close()


def list_runs(limit: int = 10) -> list[dict]:
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT run_id, created_at, status, last_tick FROM runs ORDER BY created_at DESC LIMIT ?",
            (limit,)).fetchall()
        return [{"run_id": r, "created_at": c, "status": s, "last_tick": t} for r, c, s, t in rows]
    finally:
        conn.close()
