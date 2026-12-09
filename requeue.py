"""
失败目标的自动重排队（承载层，按"阻塞是否解除"判定，不需要人点重试）。

只处理一类情况：目标因**工具通道/配置缺失**取不到证据而失败，
而现在该节点的规范已开放了对应工具。其余失败（语义失败、超时、验收不通过、
结论自检命中）一律不自动重排，避免回到无限重派循环。

触发：service._scheduler 每轮调 check()，不持决策锁、不改树结构、不触发 plant。
留痕：service_log(action="auto_retry")。
"""

from __future__ import annotations

import time
from datetime import datetime

import rules
import store

# 结论里出现左侧措辞 → 需要右侧工具已在该节点 allowed 中
_BLOCK_TO_TOOL = {
    "TAPD": "tapd_mcp",
    "CrashSight": "crashsight_mcp",
    "iWiki": "iwiki_mcp",
    "PerfSight": "perfsight_mcp",
}
# 出现这些措辞说明是"没做完/被拒/超时"，不属于通道阻塞，不自动重排
_EXCLUDE = ("目标未完全落地", "未实际落地", "permission prompts are not available",
            "requires approval", "执行后端 workbuddy_cli 超时", "验收兜底 未通过",
            "结论自检命中")


def _cfg(key: str, default: str) -> str:
    return store.get_config(key, "") or default


def _int(key: str, default: int) -> int:
    try:
        return int(_cfg(key, str(default)))
    except ValueError:
        return default


def _retry_count(gid: str) -> int:
    conn = store._connect()
    try:
        return conn.execute("SELECT COUNT(*) FROM service_log WHERE action='auto_retry' "
                            "AND msg LIKE ?", (f"%[{gid}]%",)).fetchone()[0]
    finally:
        conn.close()


def _last_retry_ts(gid: str) -> float:
    conn = store._connect()
    try:
        row = conn.execute("SELECT MAX(ts) FROM service_log WHERE action='auto_retry' "
                           "AND msg LIKE ?", (f"%[{gid}]%",)).fetchone()
    finally:
        conn.close()
    try:
        return datetime.fromisoformat(row[0]).timestamp() if row and row[0] else 0.0
    except ValueError:
        return 0.0


def check() -> list[str]:
    """只读判定 + 局部 update_goal，返回本轮自动重排队的 gid 列表。"""
    if _cfg("auto_retry_enabled", "1") != "1":
        return []
    max_retries = _int("auto_retry_max", 2)
    cooldown = _int("auto_retry_cooldown", 600)
    now = time.time()
    done = []
    tree = store.load()
    for node in tree.nodes.values():
        try:
            allowed = rules.resolve(node)[1]
        except Exception:
            continue
        for gid, g in node.goals.items():
            if gid.startswith("_") or g.status not in ("failed", "executed"):
                continue
            # executed 但达成判据未通过、且结论暴露通道阻塞 → 规范补齐后自动重排队
            if g.status == "executed" and g.achieved == "verified":
                continue
            head = (g.result or "").split("[工具轨迹]")[0]
            if any(x in head for x in _EXCLUDE):
                continue
            low = head.lower()
            needed = {tool for mark, tool in _BLOCK_TO_TOOL.items() if mark.lower() in low}
            if not needed or not needed.issubset(set(allowed)):
                continue
            if _retry_count(gid) >= max_retries:
                continue
            if now - _last_retry_ts(gid) < cooldown:
                continue
            ok = store.update_goal(gid, expected={g.status}, status="pending",
                                   result="", success_criteria=[],
                                   achieved="", achieved_by="")
            if not ok:
                continue
            msg = (f"[{gid}] 阻塞工具通道已就绪（{','.join(sorted(needed))}），"
                   f"{node.node_id} 自动重排队"
                   f"（原状态 {g.status}，达成 {g.achieved or '未判定'}）")
            store.log_service(datetime.now().isoformat(), None, None,
                              "auto_retry", msg, 0.0)
            print(f"[auto_retry] {msg}", flush=True)
            done.append(gid)
    return done
