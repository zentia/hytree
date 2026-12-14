# hytree 可复用脚本登记

| 脚本 | 用途 | 输入 | 输出 |
|---|---|---|---|
| `export_trajectories.py` | 导出「状态/动作/后果/达成」轨迹样本，做脏标签清洗与固定回归集 | `service_log` / `exec_progress` / `nodes.goals` / `goal_lessons`（只读） | `data/trajectories_v1.jsonl`、`data/trajectories_v1_dirty.jsonl`、`data/regression_set_v1.jsonl` |
| `recover_cli_conclusion.py` | 从 CodeBuddy Code CLI 会话 jsonl 回收指定时刻前最后一条 assistant 结论，用于超时取证 | `~/.codebuddy/projects/<slug>/<sessionId>.jsonl`、`~/.codebuddy/sessions/<pid>.json`（只读） | stdout 打印回收文本与时刻；找不到退出码 1 |
| `recheck_conclusions.py` | 用当前 `conclusion_self_check` 判据回判已结束目标，把语义失败从 `executed` 纠正为 `failed` | `hytree.db` 的 `nodes.goals`；只处理 `executed` 且 `achieved!=verified` | 默认 dry-run 列命中；`--apply` 落库 status/achieved/achieved_by、写回 `[结论自检]` 块与 lesson、重写 `output/<gid>.md` |
| `export_decide_traces.py` | 导出**决策步级**轨迹，形状对齐 `doc/决策模型设计.md` §7.1；`--source log` 重建态 v0 / `--source shadow` 影子采集态 | log：`service_log` / `tick_log` / `goal_lessons` / `exec_progress` / `nodes.goals`；shadow：`decide_trace`（均 URI `mode=ro` 只读） | `data/decide_traces_v0.jsonl` 或 `data/decide_traces_shadow.jsonl`，附 `_regression.jsonl`、`_meta.json` |
| `ab_replay.py` | 离线回放严格 A/B v0（§8.1），只替换动作选择器，锁 `eval_hash` / `trace_hash` | 上一步的 jsonl；不打开 db、不调模型、不触发执行后端 | stdout 指标表；`--report` 写 JSON；`--gate` 时未达标退出码 2，尺子不一致退出码 3 |
| `shadow_stats.py` | 影子轨迹积累观测与开训就绪度（只读） | `decide_trace` | stdout 健康/标签/候选集覆盖/版本一致性；`--gate` 未达标退出码 2，`--json` 结构化输出 |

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

决策步级轨迹与回放用法：

```
C:/Python314/python.exe scripts/export_decide_traces.py
C:/Python314/python.exe scripts/ab_replay.py --traces data/decide_traces_v0.jsonl
C:/Python314/python.exe scripts/ab_replay.py --candidate data/candidate_actions.json --gate

C:/Python314/python.exe scripts/export_decide_traces.py --source shadow
C:/Python314/python.exe scripts/ab_replay.py --traces data/decide_traces_shadow.jsonl
```

`export_decide_traces.py` 是**重建态** v0：库里没存逐步 State / ActionSet / 客观判据，state 只有承载层可观测代理特征（28 个字段记在 `missing_mask`），action_set 是 `vocab_v0` 封闭动作词表，不产生 `verified` 正标签。因此 `ab_replay.py` 只给出可离线证明的指标（决策一致性、后悔值上界代理、可用性、降级率、回归集通过率），达成率 / 延迟 p99 / ECE / 单位成本明确列为 N/A，不伪造反事实后果。`_meta.json` 的 `gaps` 列出了要跑 §8.2 完整指标必须先做的事：在 `decide._finish` 加影子采集。

## 影子采集（已落地）

`shadow.py` 在 `decide_step` 调模型**之前**只读采集 State（`state_v1_shadow` / `shadow_v1`）与 §4.1 封闭候选集（`K≤32`，`idle` 恒存在，含掩码位），由 `decide._finish` 在 `log_service` 之后落 `store.append_decide_trace` 写 `decide_trace` 表（`trace_id UNIQUE` + `INSERT OR IGNORE` 幂等）。同时记录 `next_state_hash`、`chosen_in_action_set`、以及 `executor.adjudicate` 刚写入的 `achieved` / `achieved_by` —— 这是逐步客观判据的来源，shadow 来源因此能产出 `verified` 正标签。

采集必须在动作前完成（`_finish` 时树已是动作后状态），但落盘点仍在 `_finish`，决策行为完全不变：候选集只记录、不参与选择或否决。整条影子链路在 `capture` / `commit` / `decide_step` 三层都有异常自吞，采集或落盘失败只打印 warning，不影响决策步与调度闭环。

**生效需要重启常驻服务**（`_ensure_schema` 在进程首次连接时建 `decide_trace` 表）。按 hytree 运维约定：改完重启后保持调度继续运行，不要自动 `/pause`。重启后可用 `python scripts/export_decide_traces.py --source shadow` 核对 `verified` 数量与 `chosen_in_action_set` 比例。

`ab_replay.py` 的尺子不变：`eval_hash` 仍由轨迹集、每步 `action_set_hash`、判据口径与切片构成，log 与 shadow 两种来源共用；`--gate` 额外要求回归集非空。shadow 来源仍不伪造候选动作的反事实达成率，`N/A` 项会按来源给出对应说明。

## 落地与积累期操作

1. 用随附落地包一条命令完成文件落地与幂等建表（先 `git apply --check`，不通过则逐文件三方比对、原文件备份），或手工应用全量补丁；**重启常驻服务**才会生效：

```
C:/Python314/python.exe <落地包>/apply.py I:\OSGame\hytree
```

```
curl -X POST http://127.0.0.1:8765/shutdown
C:/Python314/python.exe -u agent.py start
```

统一用 `agent.py start`（服务 + 交互式会话的推荐入口），不再用 `serve`。`_ensure_schema` 在进程首次连接时建 `decide_trace` 表；`_restore_config` 不恢复 paused，重启即继续调度，**不要自动 `/pause`**。

2. 重启后自检影子链路是不是真的在写：

```
C:/Python314/python.exe scripts/shadow_stats.py
```

看 `近 1h 写入` 与 `最近距现在`；超过 60 分钟没新轨迹会打印停写提示（`--max-stale-min` 可调）。

3. 积累期随时看进度与"够不够接决策"：

```
C:/Python314/python.exe scripts/shadow_stats.py --gate
```

默认门槛：轨迹 ≥ 500、可判据 ≥ 100 且 `verified`/`failed` 各有样本、时间跨度 ≥ 7 天、`train`/`val`/`test` 非空、三个版本号唯一；可用 `--min-total` / `--min-judgeable` / `--min-days` 调整。`unchosen_kinds` 指出从未被选中的候选动作（这些学不到），`in_action_set_rate` 是越界动作率，版本不唯一说明特征漂移、需重新积累（§3.2）。

4. 达标后再接决策，不需要改代码：

```
C:/Python314/python.exe scripts/export_decide_traces.py --source shadow
C:/Python314/python.exe scripts/ab_replay.py --traces data/decide_traces_shadow.jsonl --candidate <映射>.json --gate
```

`<映射>.json` 就是决策器的输出接口：`{"<trace_id>": "<action_id>"}`，`action_id` 必须落在该步 `action_set` 内。
