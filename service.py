"""
hytree 常驻服务（P1）—— 把 CLI 换成常驻进程，自主决策改为"每步一个可调度单元"。

承载层：
- ThreadingHTTPServer 提供接口，后台线程按 interval 调度 decide_step。
- 每步独立加载/决策/执行/持久化，彻底绕开长循环被进程时长限制打断的问题。
- 结构化日志与指标落 service_log（步数/API 调用数/耗时）。
- 调度间隔、超时、暂停/恢复属基础设施层硬指标，不参与生长逻辑决策。

生长逻辑层仍是 decide.py 里"模型自主决定下一步动作"，一字未改其决策性质。
"""

from __future__ import annotations

import html
import json
import os
import queue
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import store
import web
import executor
from decide import decide_step, render_state, tree_state_hash, next_tree_id
from supervise import supervise_step
from pathlib import Path

WEB_DIR = Path(__file__).parent / "web"
_SELF = sys.modules[__name__]

HOST = os.environ.get("HYTREE_HOST", "127.0.0.1")
PORT = int(os.environ.get("HYTREE_PORT", "8765"))
INTERVAL = float(os.environ.get("HYTREE_INTERVAL", "15"))
# 监管模型独立调度周期（秒）：定期全树扫描，维护框架。默认 120s。
SUPERVISE_INTERVAL = float(os.environ.get("HYTREE_SUPERVISE_INTERVAL", "120"))

_lock = threading.Lock()          # 决策锁：保证全局只有一个自主决策在跑
_events: list[str] = []           # 投喂事件队列（不直接改树，避免与决策 lost update）
_events_lock = threading.Lock()
_running = threading.Event()   # 服务运行标志（全程 set，不可用于定时等待）
_kick: queue.Queue = queue.Queue()   # 唤醒信号：投喂入队 / 停止 时 put 一次
_paused = threading.Event()
_busy = threading.Event()
_exec_waiting = threading.Event()   # 有手动执行请求在等决策锁：调度线程本轮让路
_steps = {"n": 0, "skipped": 0}
_decide_failures = {"n": 0}
_last = {"state": None, "action": None}
_last_supervise = {"ts": 0.0}   # 上次监管扫描的时间戳
IDLE_SKIP = os.environ.get("HYTREE_IDLE_SKIP", "1") == "1"
# 行为/异常线（承载层）：单日累计 API 调用上限，0 = 不限。
# 免费额度下用途是空转告警而非省钱；只在决策步开始前检查，
# 不限制模型一轮内做几次抽象判断。
DAILY_LIMIT = int(os.environ.get("HYTREE_DAILY_CALL_LIMIT", "5000"))
_budget_halted = threading.Event()
_started = datetime.now().isoformat()


def _budget_exceeded() -> bool:
    return DAILY_LIMIT > 0 and store.today_api_calls() >= DAILY_LIMIT


def _wait_tick():
    """等待一个调度周期；收到投喂/停止信号时提前返回。"""
    try:
        _kick.get(timeout=INTERVAL)
    except queue.Empty:
        pass


def enqueue(intent: str) -> int:
    """投喂事件（HTTP /add 与 REPL 共用）。队列由空变非空时唤醒调度器。"""
    with _events_lock:
        was_empty = not _events
        _events.append(intent)
        n = len(_events)
    if was_empty:
        _kick.put(1)
    return n


def stop():
    """停止服务（供 REPL 退出时调用）。"""
    _running.clear()
    _kick.put(1)
    if "server" in globals():
        server.shutdown()


def _drain_events():
    """决策步开始时统一消费投喂事件，落库后再让模型看到最新树。"""
    with _events_lock:
        intents = list(_events)
        _events.clear()
    if not intents:
        return 0
    from protocol import Goal
    for intent in intents:
        def do(tree, intent=intent):
            gid = next_tree_id(tree, "g")
            tree.plant_goal(Goal(id=gid, intent=intent, origin="requester"),
                            node_id=next_tree_id(tree, "N"))
        store.mutate(do)
    return len(intents)


def _step():
    """执行步：消费事件 → 加载最新树 → 执行模型单步（exec/refine/idle）→ 持久化。"""
    if _budget_exceeded():
        _budget_halted.set()
        raise RuntimeError(f"成本熔断：今日累计 API 调用已达上限 {DAILY_LIMIT}")
    with _lock:
        _busy.set()
        try:
            n = _drain_events()
            if n:
                print(f"[events] 消费 {n} 条投喂", flush=True)
            tree = store.load()
            _last["state"] = tree_state_hash(tree)
            r = decide_step(tree, verbose=True)
            _last["action"] = r["action"]
            _steps["n"] += 1
            _decide_failures["n"] = 0
            return r
        finally:
            _busy.clear()


def _supervise_step():
    """监管步：定期全树扫描，维护框架（归类/职责/结构/规格/规范）。与执行步共用锁串行。"""
    if _budget_exceeded():
        _budget_halted.set()
        raise RuntimeError(f"成本熔断：今日累计 API 调用已达上限 {DAILY_LIMIT}")
    with _lock:
        _busy.set()
        try:
            tree = store.load()
            r = supervise_step(tree, verbose=True)
            _last["action"] = "supervise:" + r["action"]
            _last_supervise["ts"] = time.time()
            return r
        finally:
            _busy.clear()


def _due_for_supervise() -> bool:
    return (time.time() - _last_supervise["ts"]) >= SUPERVISE_INTERVAL


def _scheduler():
    while _running.is_set():
        # 次日额度自动恢复；熔断期间不写噪声日志、不触达 API
        if _budget_halted.is_set():
            if not _budget_exceeded():
                _budget_halted.clear()
                print("[budget] 新的一天，成本熔断自动解除", flush=True)
            else:
                _wait_tick()
                continue
        # 手动执行请求在等锁时不再新开决策/监管步，避免用户点执行后干等
        if _exec_waiting.is_set():
            _wait_tick()
            continue
        # 不阻塞 HTTP：调度线程只负责触发，决策本身在 _step / _supervise_step 里串行
        if not _paused.is_set():
            try:
                # 监管模型独立周期：定期全树扫描维护框架，优先于执行步
                if _due_for_supervise():
                    _supervise_step()
                else:
                    # 承载层熔断：执行模型刚判 idle、树状态未变、无投喂事件 → 不重复提问
                    if (IDLE_SKIP and not _events and _last["action"] in ("idle", "idle_skipped")):
                        state = tree_state_hash(store.load())
                        if state == _last["state"]:
                            _steps["skipped"] += 1
                            _last["action"] = "idle_skipped"
                            _wait_tick()
                            continue
                    _step()
            except Exception as e:
                _decide_failures["n"] += 1
                store.log_service(datetime.now().isoformat(), None, None,
                                  "error", str(e), 0.0)
                print(f"[scheduler error] {e}", flush=True)
                # 决策/监管模型 API 连续失败时，承载层直接执行 pending 目标，
                # 不让"模型调不通"成为执行体的单点阻塞。
                if _decide_failures["n"] >= 3:
                    _decide_failures["n"] = 0
                    try:
                        import web
                        tree = store.load()
                        nid = next((n.node_id for n in tree.nodes.values()
                                    if not n.children and any(
                                        g.status == "pending" for k, g in n.goals.items()
                                        if not k.startswith("_"))), None)
                        if nid:
                            r = web.execute(nid)
                            print(f"[direct exec] {nid} → {r.get('count', 0)} 个目标",
                                  flush=True)
                    except Exception as ee:
                        store.log_service(datetime.now().isoformat(), None, None,
                                          "error", f"承载层直达执行失败：{ee}", 0.0)
        _wait_tick()


class Handler(BaseHTTPRequestHandler):
    def _send(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            page = WEB_DIR / "index.html"
            if not page.exists():
                self._send({"error": "web/index.html not found"}, 404)
                return
            body = page.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/result/"):
            name = self.path[len("/result/"):].split("?")[0]
            want_md = name.endswith(".md")
            gid = name[:-3] if want_md else name
            if not gid or "/" in gid or "\\" in gid:
                self._send({"error": "bad gid"}, 400)
                return
            path = executor.RESULT_DIR / f"{gid}.md"
            if not path.is_file():
                self._send({"error": "result not found"}, 404)
                return
            body = path.read_bytes()
            if want_md:
                self.send_response(200)
                self.send_header("Content-Type", "text/markdown; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            css = ("body{background:#0f1115;color:#e6e6e6;font:14px/1.75 system-ui,"
                   "'Microsoft YaHei',sans-serif;margin:0;padding:32px 24px 80px}"
                   ".wrap{max-width:1080px;margin:0 auto}"
                   "h1{font-size:20px;margin:0 0 12px;color:#8ab4f8}"
                   ".bar{margin-bottom:18px}a{color:#8ab4f8;text-decoration:none;"
                   "border:1px solid #333;border-radius:6px;padding:5px 12px;margin-right:8px}"
                   "pre{white-space:pre-wrap;word-break:break-word;background:#171a21;"
                   "border:1px solid #262b36;border-radius:8px;padding:20px 22px;"
                   "font:13px/1.8 ui-monospace,Consolas,'Microsoft YaHei',monospace}")
            page = ("<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
                    f"<title>{html.escape(gid)} · 执行结论</title><style>{css}</style></head>"
                    f"<body><div class=\"wrap\"><h1>{html.escape(gid)} · 执行结论</h1>"
                    "<div class=\"bar\">"
                    f"<a href=\"/result/{html.escape(gid)}.md\" download>下载 .md</a>"
                    f"<a href=\"javascript:location.reload()\">刷新</a></div>"
                    f"<pre>{html.escape(body.decode('utf-8', errors='replace'))}</pre>"
                    "</div></body></html>")
            data = page.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == "/api/overview":
            self._send(web.overview(store.load(), _SELF))
            return
        if self.path == "/api/results":
            self._send(web.results_payload(store.load()))
            return
        if self.path == "/api/goals":
            self._send({"goals": web.all_goals()})
            return
        if self.path == "/api/rules":
            self._send(web.catalog())
            return
        if self.path == "/api/config":
            self._send(web.config())
            return
        if self.path == "/api/progress":
            self._send(web.progress())
            return
        if self.path == "/status":
            self._send({
                "running": _running.is_set(), "paused": _paused.is_set(),
                "started": _started, "interval": INTERVAL,
                "steps": _steps["n"], "skipped": _steps["skipped"],
                "busy": _busy.is_set(),
                "pending_events": len(_events), "stats": store.service_stats(),
                "budget": {"limit": DAILY_LIMIT, "today_calls": store.today_api_calls(),
                           "halted": _budget_halted.is_set()},
            })
        elif self.path == "/tree":
            self._send({"tree": render_state(store.load())})
        elif self.path == "/log":
            self._send({"log": store.recent_service_log(30)})
        elif self.path == "/budget":
            self._send({"limit": DAILY_LIMIT, "today_calls": store.today_api_calls(),
                        "halted": _budget_halted.is_set()})
        elif self.path == "/runs":
            self._send({"runs": store.list_runs()})
        else:
            self._send({"error": "unknown path"}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length).decode("utf-8") if length else "{}"
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = {}
        if self.path == "/add":
            intent = body.get("intent", "")
            if not intent:
                self._send({"error": "missing intent"}, 400)
                return
            # 只投递事件，立即返回；实际落库由决策步开始时统一消费，
            # 避免与决策的 store.save 产生 lost update，也不被决策锁阻塞。
            n = enqueue(intent)
            self._send({"ok": True, "intent": intent, "queued": n})
        elif self.path == "/api/tree/edit":
            self._send(web.tree_edit(body))
        elif self.path == "/api/rules/define":
            self._send(web.define_rule(body.get("id", ""), body.get("rule", body)))
        elif self.path == "/api/rules/remove":
            self._send(web.remove_rule(body.get("id", "")))
        elif self.path == "/api/rules/set":
            self._send(web.set_rules(body.get("node", ""), body.get("rules", [])))
        elif self.path == "/api/exec":
            self._send(web.execute(body.get("node", "")))
        elif self.path == "/api/delete":
            self._send(web.delete(body.get("gid", "")))
        elif self.path == "/api/verdict":
            r = web.verdict(body.get("gid", ""), body.get("action", ""),
                            body.get("reason", ""))
            self._send(r, 200 if r.get("ok") else 400)
        elif self.path == "/api/config/set":
            self._send(web.set_config(body))
        elif self.path == "/step":
            try:
                r = _step()
                self._send({"ok": True, "step": r})
            except RuntimeError as e:
                self._send({"ok": False, "error": str(e)}, 429)
        elif self.path == "/pause":
            _paused.set()
            self._send({"paused": True})
        elif self.path == "/resume":
            _paused.clear()
            self._send({"paused": False})
        elif self.path == "/shutdown":
            self._send({"ok": True, "shutting_down": True})
            threading.Thread(target=_shutdown, daemon=True).start()
        else:
            self._send({"error": "unknown path"}, 404)


def _shutdown():
    time.sleep(0.3)
    _running.clear()
    _kick.put(1)
    server.shutdown()


def _restore_config():
    """库里的网页配置优先于默认 workspace；启动环境变量显式给定时以其为准。"""
    saved = store.get_config("hytree_workspace", "")
    if saved and not os.environ.get("HYTREE_WORKSPACE"):
        os.environ["HYTREE_WORKSPACE"] = saved
    n = store.recover_progress()
    if n:
        print(f"[startup] 恢复 {n} 个中断执行的目标为 pending", flush=True)


def main():
    global server
    _restore_config()
    _running.set()
    threading.Thread(target=_scheduler, daemon=True).start()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"hytree 常驻服务 http://{HOST}:{PORT}  调度间隔={INTERVAL}s", flush=True)
    print("接口: GET /status /tree /log /runs /budget  POST /add /step /pause /resume /shutdown",
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _running.clear()
        server.server_close()


if __name__ == "__main__":
    main()
