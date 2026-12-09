"""执行结论页：把【改动】【验收】原文解析成速读卡片与可读 HTML。"""

from __future__ import annotations

import html
import re

MARKS = ("【改动】", "【验收】")
NO_CHANGE = ("未改动任何文件", "没有改动任何文件", "未修改任何文件",
             "未对工程代码做任何写入改动", "未做任何写入改动",
             "未执行任何修改", "无代码改动")
LABEL_RE = re.compile(r"^([^：:]{2,24})[：:]\s*(.*)$")
STEP_RE = re.compile(r"^(\d+)\)\s*(.*)$")
EXIT_RE = re.compile(r"exit=(\d+)")
CMD_RE = re.compile(r"`([^`]+)`")


def parse(md: str) -> dict:
    lines = md.splitlines()
    meta, conclusion, advice, trace = {}, [], [], []
    section = ""
    for ln in lines:
        if ln.startswith("# "):
            meta["标题"] = ln[2:].strip()
            continue
        if not section and ln.startswith("- "):
            k, sep, v = ln[2:].partition("：")
            if sep:
                meta[k.strip()] = v.strip()
            continue
        if ln.startswith("## "):
            section = ln[3:].strip()
            continue
        if section == "结论":
            if not ln.startswith("```"):
                conclusion.append(ln)
        elif section.startswith("验收建议"):
            advice.append(ln)
        elif section == "工具轨迹" and not ln.startswith("```"):
            trace.append(ln)
    return {
        "meta": meta,
        "conclusion": "\n".join(conclusion).strip(),
        "advice": [x[2:] for x in advice if x.startswith("- ")],
        "trace": "\n".join(trace).strip(),
    }


def sections(conclusion: str) -> dict:
    out = {m: [] for m in MARKS}
    cur = ""
    for ln in conclusion.splitlines():
        hit = next((m for m in MARKS if ln.strip().startswith(m)), None)
        if hit:
            cur = hit
            rest = ln.strip()[len(hit):].strip()
            if rest:
                out[cur].append(rest)
        elif cur and ln.strip():
            out[cur].append(ln.strip())
    return {m: "\n".join(v).strip() for m, v in out.items()}


def inline(text: str) -> str:
    s = html.escape(text)
    s = CMD_RE.sub(lambda m: f"<code>{m.group(1)}</code>", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
    return s


def body_html(text: str) -> str:
    out, in_list = [], False
    for ln in text.splitlines():
        if not ln.strip():
            continue
        step = STEP_RE.match(ln)
        label = LABEL_RE.match(ln)
        if step:
            if not in_list:
                out.append("<ol class=\"steps\">")
                in_list = True
            out.append(f"<li>{inline(step.group(2))}</li>")
            continue
        if in_list:
            out.append("</ol>")
            in_list = False
        if label:
            bits = [x.strip() for x in label.group(2).split("；") if x.strip()]
            content = "<br>".join(inline(x) for x in bits) if len(bits) > 1 else inline(label.group(2))
            out.append(f"<div class=\"kv\"><b>{inline(label.group(1))}</b><span>{content}</span></div>")
        else:
            bits = [x.strip() for x in ln.split("；") if x.strip()]
            out.append("<p>" + ("<br>".join(inline(x) for x in bits) if len(bits) > 1 else inline(ln)) + "</p>")
    if in_list:
        out.append("</ol>")
    return "\n".join(out)


def checks(acc: str) -> list[dict]:
    out = []
    for ln in acc.splitlines():
        cmd = CMD_RE.search(ln)
        if not cmd or LABEL_RE.match(ln) and ("风险" in ln or "未验证" in ln):
            continue
        exits = EXIT_RE.findall(ln)
        if not exits:
            continue
        exit_code = exits[-1]
        out.append({"cmd": cmd.group(1),
                    "exit": int(exit_code),
                    "pass": exit_code == "0"})
    if not out:
        for ln in acc.splitlines():
            if CMD_RE.search(ln) and ("验收" in ln or "执行" in ln):
                cmd = CMD_RE.search(ln)
                out.append({"cmd": cmd.group(1), "exit": None, "pass": None})
    return out[:12]


def risks(acc: str) -> list[str]:
    for ln in acc.splitlines():
        m = LABEL_RE.match(ln)
        if m and ("未验证" in m.group(1) or "风险" in m.group(1)):
            return [x.strip() for x in m.group(2).split("；") if x.strip()][:10]
    return []


def headline(sec: dict, goal, ck: list[dict]) -> tuple[str, str]:
    changed = sec.get("【改动】", "")
    no_write = not changed.strip() or any(x in changed[:160] for x in NO_CHANGE)
    state = getattr(goal, "achieved", "") or ""
    status = getattr(goal, "status", "") or ""
    failed = status == "failed" or state == "failed"
    legacy = not sec.get("【改动】", "").strip() and not sec.get("【验收】", "").strip()
    if legacy:
        text = "旧格式结论（未分【改动】【验收】两节），当前判据无法自动判定；请按下方全文人工验收。"
        tone = "warn"
    elif no_write:
        text = "本次没有修改任何文件，只做了取证与核验，目标要求的改动没有落地。"
        tone = "bad"
    elif failed:
        text = "改动已落地，但承载层判据判定未达成。"
        tone = "bad"
    elif state == "verified":
        text = "改动已落地，承载层判据确认达成。"
        tone = "ok"
    elif state == "failed":
        text = "改动已落地，但承载层判据判定未达成。"
        tone = "bad"
    else:
        text = "改动已落地，但没有可用的达成判据，需要人工验收。"
        tone = "warn"
    if ck and no_write:
        ok = sum(1 for c in ck if c["pass"])
        text += f" 期间跑了 {len(ck)} 条验收/复核命令（{ok} 条 exit=0），不构成修复证据。"
    if failed:
        text = "判定：失败。" + text
    elif status == "accepted":
        text = "人工验收已通过。" + text
        tone = "ok"
    return text, tone


def render(gid: str, md: str, goal, node=None) -> str:
    p = parse(md)
    sec = sections(p["conclusion"])
    ck = checks(sec.get("【验收】", ""))
    rk = risks(sec.get("【验收】", ""))
    text, tone = headline(sec, goal, ck)
    meta = p["meta"]
    title = meta.get("标题", "")
    intent = getattr(goal, "intent", "") or title.split(" · ", 1)[-1]
    brief = (node.brief if node else "") or ""
    criteria_note = ""
    if any("只读约束" in x or "变更文件数" in x for x in p["advice"]):
        criteria_note = "<div class=\"note\">父模型量化建议里含「只读约束 / 变更文件数=0」，会把目标导向取证而非修复，留意与节点职责是否一致。</div>"

    facts = [
        ("流程状态", getattr(goal, "status", "") or meta.get("状态", "")),
        ("达成判据", getattr(goal, "achieved", "") or "未判定"),
        ("判据来源", getattr(goal, "achieved_by", "") or "无"),
        ("节点", meta.get("节点", "")),
        ("执行规格", meta.get("规格", "")),
        ("完成时间", meta.get("时间", "")),
    ]
    facts_html = "".join(f"<div class=\"f\"><span>{html.escape(k)}</span><b>{inline(v)}</b></div>" for k, v in facts)

    ck_html = "".join(
        f"<li><code>{inline(c['cmd'])}</code> "
        + (f"<em class=\"{'pass' if c['pass'] else 'fail'}\">exit={c['exit']}</em>" if c["exit"] is not None
           else "<em class=\"muted\">未记录 exit</em>") + "</li>"
        for c in ck) or "<li class=\"muted\">结论里没有可抽取的验收命令 / exit code。</li>"
    rk_html = "".join(f"<li>{inline(x)}</li>" for x in rk) or "<li class=\"muted\">结论里没有单列未验证项。</li>"

    legacy = not sec.get("【改动】", "").strip() and not sec.get("【验收】", "").strip()
    sec_html = (f"<section class=\"csec\"><h3>结论全文（旧格式，未分节）</h3>"
                f"<div class=\"cbody\">{body_html(p['conclusion'])}</div></section>"
                if legacy else "".join(
                    f"<section class=\"csec\"><h3>{m}</h3><div class=\"cbody\">"
                    f"{body_html(sec[m]) if sec[m] else '<p class=\"muted\">（空）</p>'}</div></section>"
                    for m in MARKS))
    advice_html = "".join(f"<li>{inline(x)}</li>" for x in p["advice"]) or "<li class=\"muted\">（无）</li>"
    trace_n = sum(1 for x in p["trace"].splitlines() if x.startswith("step "))

    return PAGE.format(
        css=CSS,
        gid=html.escape(gid), tone=tone, headline=inline(text), intent=inline(intent),
        brief=inline(brief), criteria_note=criteria_note, facts=facts_html,
        changed=inline(sec.get("【改动】", "（空）")), ck=ck_html, risks=rk_html,
        sec=sec_html, advice=advice_html, advice_n=len(p["advice"]),
        trace=html.escape(p["trace"]), trace_n=trace_n)


CSS = """
*{box-sizing:border-box}body{background:#0f1115;color:#e6e6e6;font:14px/1.75 system-ui,'Microsoft YaHei',sans-serif;margin:0;padding:28px 24px 80px}
.wrap{max-width:1080px;margin:0 auto}h1{font-size:20px;margin:0 0 14px;color:#8ab4f8}
.bar{margin-bottom:18px}a{color:#8ab4f8;text-decoration:none;border:1px solid #333;border-radius:6px;padding:5px 12px;margin-right:8px}
.card{background:#171a21;border:1px solid #262b36;border-radius:10px;padding:18px 20px;margin-bottom:16px;overflow-wrap:anywhere}
.card h2{font-size:14px;color:#9aa4b2;margin:0 0 12px;font-weight:600;letter-spacing:.5px}
.verdict{border-left:4px solid #d9a441}.verdict.ok{border-left-color:#4caf7d}.verdict.warn{border-left-color:#d9a441}.verdict.bad{border-left-color:#e06c65}
.headline{font-size:17px;line-height:1.7;color:#f2f4f8;font-weight:600;margin-bottom:14px}
.facts{display:flex;flex-wrap:wrap;gap:8px}.f{background:#1f2430;border:1px solid #2c3442;border-radius:6px;padding:6px 10px;font-size:12px}
.f span{color:#8b95a5;margin-right:8px}.f b{font-weight:600;color:#dce3ee}
.card p{margin:0 0 10px}.card p:last-child{margin-bottom:0}
.goal{font-size:15px;color:#e8ecf3}.goal .lab{display:inline-block;min-width:72px;color:#8b95a5;font-size:12px}
.note{margin-top:12px;padding:10px 12px;background:#2a2419;border:1px solid #4a3c20;border-radius:6px;color:#e8c98a;font-size:13px}
table{width:100%;border-collapse:collapse;font-size:13px}td{padding:8px 10px;border-top:1px solid #2a3140;vertical-align:top}
td:first-child{width:130px;color:#8b95a5;white-space:nowrap}
ul,ol{margin:0;padding-left:22px}li{margin:4px 0}
code{background:#222836;border:1px solid #30394a;border-radius:4px;padding:1px 5px;font:12px/1.6 ui-monospace,Consolas,monospace;color:#c8d6f0;overflow-wrap:anywhere}
em{font-style:normal;font-size:12px;padding:1px 7px;border-radius:4px;margin-left:6px}
em.pass{background:#1e3a2c;color:#7fd6a3}em.fail{background:#3a2222;color:#f0968f}em.muted{background:#262b36;color:#8b95a5}
.muted{color:#7a8494}
.csec{margin-bottom:16px}.csec:last-child{margin-bottom:0}.csec h3{font-size:14px;color:#8ab4f8;margin:0 0 8px}
.cbody{background:#12151c;border:1px solid #242b37;border-radius:8px;padding:14px 16px;font-size:13px;line-height:1.85}
.cbody .kv{margin:0 0 10px}.cbody .kv b{color:#c9d6ea;display:inline-block;min-width:0;margin-right:10px}
.cbody .kv b::after{content:'：';color:#6c7688}.cbody .kv span{color:#d5dbe5}
.cbody .steps{padding-left:20px}.cbody .steps li{margin:8px 0}
details{background:#171a21;border:1px solid #262b36;border-radius:10px;margin-bottom:16px;padding:0 20px}
summary{cursor:pointer;padding:14px 0;color:#9aa4b2;font-size:14px;font-weight:600}
details[open] summary{border-bottom:1px solid #262b36;margin-bottom:14px}
.dbody{padding-bottom:18px;font-size:13px}
pre{white-space:pre-wrap;word-break:break-word;background:#12151c;border:1px solid #242b37;border-radius:8px;padding:16px;font:12px/1.7 ui-monospace,Consolas,'Microsoft YaHei',monospace;max-height:520px;overflow:auto}
"""

PAGE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>{gid} · 执行结论</title><style>{css}</style></head><body><div class="wrap">
<h1>{gid} · 执行结论</h1>
<div class="bar"><a href="/result/{gid}.md" download>下载 .md</a><a href="javascript:location.reload()">刷新</a></div>
<div class="card verdict {tone}"><div class="headline">{headline}</div><div class="facts">{facts}</div></div>
<div class="card"><h2>这条目标本来要做什么</h2>
<div class="goal"><span class="lab">目标</span>{intent}<br><span class="lab">节点职责</span>{brief}</div>{criteria_note}</div>
<div class="card"><h2>结论速读</h2><table>
<tr><td>改了什么</td><td>{changed}</td></tr>
<tr><td>跑了哪些验收</td><td><ul>{ck}</ul></td></tr>
<tr><td>未验证 / 风险</td><td><ul>{risks}</ul></td></tr>
</table></div>
<details open><summary>结论全文（【改动】【验收】）</summary><div class="dbody">{sec}</div></details>
<details><summary>验收建议（父模型量化建议） · {advice_n} 条</summary><div class="dbody"><ul>{advice}</ul></div></details>
<details><summary>工具轨迹 · 约 {trace_n} 步</summary><div class="dbody"><pre>{trace}</pre></div></details>
</div></body></html>"""
