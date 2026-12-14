"""hytree v2 · WorkBuddy 问题分类导航台 —— 入口与 HTTP 服务。

用法：
    python -u app.py                 # 同步一次并启动控制台（默认 127.0.0.1:8787）
    python -u app.py serve --port 8787
    python -u app.py sync            # 只做一次只读同步，不启动服务

配置：HT_PORT / HT_HOST / HT_DB / HT_WB_DB
无第三方依赖；不做常驻调度，不调用大模型，只提供分类检索与 WorkBuddy 深链跳转。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import nav_store as store
import wb_chat
import wb_history
import wb_import
import wb_links

ROOT = Path(__file__).resolve().parent
WEB_DIR = ROOT / "web"
HOST = os.environ.get("HT_HOST", "127.0.0.1")
PORT = int(os.environ.get("HT_PORT", "8787"))


def sync_once(verbose: bool = True) -> dict:
    try:
        r = wb_import.sync()
        if verbose:
            print(f"[sync] 分组 {r['spaces']} / 会话 {r['sessions']} / 新登记问题 {r['session_issues_created']} "
                  f"/ 自动归类 {r['auto_classified']}")
        return r
    except Exception as exc:
        if verbose:
            print(f"[sync] 同步失败（可稍后在控制台点「同步」重试）: {exc}")
        return {"error": str(exc)}


class Handler(BaseHTTPRequestHandler):
    server_version = "HyTreeNav/2.0"

    def log_message(self, fmt: str, *args) -> None:
        if os.environ.get("HT_QUIET") != "1":
            sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    # ------------------------------------------------------------ helpers
    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception as exc:
            raise ValueError(f"请求体不是合法 JSON: {exc}")

    def _err(self, exc: Exception) -> None:
        self._json({"error": str(exc)}, 400)

    def _sse_chat(self, payload: dict) -> None:
        """网页对话：把 CLI 的 stream-json 逐行翻译成 SSE 事件推给前端。"""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            for ev in wb_chat.send_stream(payload.get("chat_id", ""), payload.get("text", "")):
                data = json.dumps(ev, ensure_ascii=False).encode("utf-8")
                self.wfile.write(b"data: " + data + b"\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass  # 前端关闭/切页，生成器结束后子进程会自行退出
        except Exception as exc:
            try:
                self.wfile.write(b"data: " + json.dumps({"type": "error", "text": str(exc)},
                                                        ensure_ascii=False).encode("utf-8") + b"\n\n")
                self.wfile.flush()
            except OSError:
                pass

    # ------------------------------------------------------------ GET
    def do_GET(self) -> None:
        u = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query, keep_blank_values=True).items()}
        try:
            if u.path in ("/", "/index.html"):
                f = WEB_DIR / "index.html"
                if not f.exists():
                    self._json({"error": f"缺少控制台页面 {f}"}, 500)
                    return
                self._send(200, f.read_bytes(), "text/html; charset=utf-8")
            elif u.path == "/api/overview":
                self._json(store.overview())
            elif u.path == "/api/tree":
                self._json({"tree": store.tree(), "domains": store.DOMAINS,
                            "status": list(store.ISSUE_STATUS), "sources": list(store.ISSUE_SOURCE)})
            elif u.path == "/api/categories":
                self._json({"categories": store.categories()})
            elif u.path == "/api/issues":
                self._json({"issues": store.issues(
                    category_id=q.get("category", ""), status=q.get("status", ""),
                    source=q.get("source", ""), q=q.get("q", ""),
                    limit=int(q.get("limit", "500")))})
            elif u.path == "/api/issue":
                r = store.issue(q.get("id", ""))
                if not r:
                    raise ValueError("问题不存在")
                r["category_path"] = store.category_path(r["category_id"] or "")
                self._json(r)
            elif u.path == "/api/sessions":
                self._json({"sessions": wb_import.sessions(
                    q=q.get("q", ""), limit=int(q.get("limit", "300")),
                    only_unlinked=q.get("unlinked") == "1")})
            elif u.path == "/api/spaces":
                with store._LOCK:
                    self._json({"spaces": [dict(r) for r in store.conn().execute(
                        "SELECT * FROM spaces ORDER BY sort_order, name")]})
            elif u.path == "/api/jumps":
                self._json({"jumps": store.jumps(int(q.get("limit", "50")))})
            elif u.path == "/api/chat/config":
                self._json(wb_chat.status())
            elif u.path == "/api/chats":
                self._json({"chats": wb_chat.chats()})
            elif u.path == "/api/chat/history":
                self._json({"messages": wb_chat.messages(q.get("chat_id", ""))})
            elif u.path == "/api/link/preview":
                iid = q.get("issue_id", "")
                iss = store.issue(iid) if iid else None
                if iid and not iss:
                    raise ValueError("问题不存在")
                mode = q.get("mode", "auto")
                sid = q.get("session_id", "") or (iss or {}).get("session_id", "")
                if mode == "origin":
                    url = (iss or {}).get("origin_url", "")
                    kind = "origin"
                elif mode == "chat" or (mode == "auto" and sid):
                    url, kind = wb_links.chat_url(sid), "chat"
                elif mode == "task" or mode == "auto":
                    if not iss:
                        raise ValueError("新建任务需要指定问题")
                    url, kind = wb_links.task_url(iss), "task"
                else:
                    raise ValueError(f"非法跳转模式: {mode}")
                self._json({"kind": kind, "url": url,
                            "prompt": wb_links.build_prompt(iss) if kind == "task" else ""})
            else:
                self._json({"error": "not found"}, 404)
        except Exception as exc:
            self._err(exc)

    # ------------------------------------------------------------ POST
    def do_POST(self) -> None:
        u = urllib.parse.urlparse(self.path)
        try:
            p = self._body()
            if u.path == "/api/chat/send":
                self._sse_chat(p)
                return
            if u.path == "/api/sync":
                self._json(sync_once(False))
            elif u.path == "/api/classify":
                self._json(store.auto_classify())
            elif u.path == "/api/issue/save":
                self._json(store.save_issue(p))
            elif u.path == "/api/issue/delete":
                self._json(store.delete_issue(p.get("id", "")))
            elif u.path == "/api/category/save":
                self._json(store.save_category(p))
            elif u.path == "/api/category/delete":
                self._json(store.delete_category(p.get("id", "")))
            elif u.path == "/api/category/merge":
                self._json(store.merge_category(p.get("src", ""), p.get("dst", "")))
            elif u.path == "/api/session/promote":
                self._json(wb_import.promote(p.get("session_id", "")))
            elif u.path == "/api/chat/new":
                c = wb_chat.new_chat(p.get("issue_id", ""), p.get("title", ""), p.get("model", ""))
                imported = {"imported": 0}
                if p.get("with_history", True) and c["issue_id"]:
                    iss = store.issue(c["issue_id"])
                    if iss and iss.get("session_id"):
                        imported = wb_history.import_into_chat(c["id"], iss["session_id"])
                self._json({**c, **imported})
            elif u.path == "/api/chat/delete":
                self._json(wb_chat.delete_chat(p.get("id", "")))
            elif u.path == "/api/jump":
                self._json(wb_links.jump(p))
            else:
                self._json({"error": "not found"}, 404)
        except Exception as exc:
            if os.environ.get("HT_DEBUG") == "1":
                traceback.print_exc()
            self._err(exc)


def main() -> None:
    ap = argparse.ArgumentParser(description="WorkBuddy 问题分类导航台")
    ap.add_argument("command", nargs="?", default="serve", choices=["serve", "sync"])
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--host", default=HOST)
    a = ap.parse_args()

    r = sync_once()
    if a.command == "sync":
        return
    print(f"[nav] 控制台 http://{a.host}:{a.port}/  数据 {store.DB_PATH}")
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[nav] 已停止")


if __name__ == "__main__":
    main()
