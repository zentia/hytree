# hytree 可复用脚本登记

| 脚本 | 用途 | 输入 | 输出 |
|---|---|---|---|
| `export_trajectories.py` | 导出「状态/动作/后果/达成」轨迹样本，做脏标签清洗与固定回归集 | `service_log` / `exec_progress` / `nodes.goals` / `goal_lessons`（只读） | `data/trajectories_v1.jsonl`、`data/trajectories_v1_dirty.jsonl`、`data/regression_set_v1.jsonl` |
| `recover_cli_conclusion.py` | 从 CodeBuddy Code CLI 会话 jsonl 回收指定时刻前最后一条 assistant 结论，用于超时取证 | `~/.codebuddy/projects/<slug>/<sessionId>.jsonl`、`~/.codebuddy/sessions/<pid>.json`（只读） | stdout 打印回收文本与时刻；找不到退出码 1 |
| `recheck_conclusions.py` | 用当前 `conclusion_self_check` 判据回判已结束目标，把语义失败从 `executed` 纠正为 `failed` | `hytree.db` 的 `nodes.goals`；只处理 `executed` 且 `achieved!=verified` | 默认 dry-run 列命中；`--apply` 落库 status/achieved/achieved_by、写回 `[结论自检]` 块与 lesson、重写 `output/<gid>.md` |

`recover_cli_conclusion.py` 用法：

```
C:/Python314/python.exe scripts/recover_cli_conclusion.py --pid 38752 --before "2026-12-09 11:09:00" --limit 4000
```

未给 `--session` 时由 `--pid` 从 sessions 文件读 sessionId；已用 g19 真实事故数据验证（回收到 11:08:39 的完整结论 2036 字）。

`recheck_conclusions.py` 用法：

```
python scripts/recheck_conclusions.py                 # dry-run
python scripts/recheck_conclusions.py --apply --gid g20
```

`--apply` 会把 `[结论自检]` 块写回 `result`，使 `requeue._EXCLUDE` 生效，回判目标不会被自动重排队；已 `accepted` 或 `failed` 的目标不动。首次用于 g20（职责「修复Tapd上面的bug」、结论「未改动任何文件」），回判为 `failed`/`achieved=failed`。


用法：

```
C:/Python314/python.exe scripts/export_trajectories.py
```

清洗口径见脚本头部注释；对应 `doc/裁决契约_前景与路线.md` §9 第 2 件事与 `doc/决策模型设计.md` §7。
