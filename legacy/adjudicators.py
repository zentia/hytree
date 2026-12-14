"""
达成判据提供方（承载层硬判据的可插拔协议 v0）。

契约：
    provider(name, fn)
    fn(goal, ctx) -> (state, evidence) | None
        state: "verified" | "unverified" | "failed"
        ctx: {"verify_result": (passed, out) | None,
              "selfcheck": (passed, out) | None,
              "result": str}
    返回 None 表示该提供方不适用，不参与汇总。

汇总优先级：failed > verified > unverified；无适用提供方 -> unverified。
新增判据只需 register()，不改 executor 核心。
"""

from __future__ import annotations

import re

_REGISTRY: dict[str, object] = {}


def register(name: str, fn):
    _REGISTRY[name] = fn


def providers() -> list[str]:
    return list(_REGISTRY)


def _verify_exit(goal, ctx):
    v = ctx.get("verify_result")
    if v is None:
        return None
    passed, out = v
    if not passed:
        return "failed", "验收命令 exit!=0：" + out.splitlines()[0][:120]
    return "verified", "验收命令 exit=0：" + out.splitlines()[0][:120]


def _selfcheck(goal, ctx):
    c = ctx.get("selfcheck")
    if c is None:
        return None
    return "failed", "结论自检命中未落地/工具被拒措辞：" + str(c[1])[:120]


# g22 的「get-version --version 79 读回逐行 diff」是第一个真实正向判据样本。
# v0 先从结论里的命令与输出提取证据（文本证据型），后续升级为承载层实际执行读回命令。
_DIFF = re.compile(r"其余\s*(\d+)\s*行完全一致|逐行\s*diff|读回命令", re.I)


def _readback_evidence(goal, ctx):
    text = ctx.get("result") or ""
    head = text.split("[工具轨迹]")[0]
    if "get-version" not in head or not _DIFF.search(head):
        return None
    m = _DIFF.search(head)
    lines = re.search(r"仅[^\n]{0,80}差异", head)
    ev = "读回编排 diff 证据：" + (lines.group(0) if lines else m.group(0))
    return "verified", ev[:200]


register("verify_exit", _verify_exit)
register("selfcheck", _selfcheck)
register("readback_evidence", _readback_evidence)


def collect(goal, ctx: dict) -> tuple[str, str]:
    """遍历所有判据提供方，汇总达成状态与证据串。"""
    states, evidences = [], []
    for name, fn in _REGISTRY.items():
        try:
            r = fn(goal, ctx)
        except Exception as e:
            evidences.append(f"{name}: 判据异常 {e}")
            continue
        if r is None:
            continue
        state, ev = r
        states.append(state)
        evidences.append(f"{name}: {ev}")
    joined = " | ".join(evidences)
    if "failed" in states:
        return "failed", joined
    if "verified" in states:
        return "verified", joined
    if not states:
        return "unverified", "无适用判据提供方（verify_command 未配置）"
    return "unverified", joined
