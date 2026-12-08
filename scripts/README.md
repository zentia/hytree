# hytree 可复用脚本登记

| 脚本 | 用途 | 输入 | 输出 |
|---|---|---|---|
| `export_trajectories.py` | 导出「状态/动作/后果/达成」轨迹样本，做脏标签清洗与固定回归集 | `service_log` / `exec_progress` / `nodes.goals` / `goal_lessons`（只读） | `data/trajectories_v1.jsonl`、`data/trajectories_v1_dirty.jsonl`、`data/regression_set_v1.jsonl` |

用法：

```
C:/Python314/python.exe scripts/export_trajectories.py
```

清洗口径见脚本头部注释；对应 `doc/裁决契约_前景与路线.md` §9 第 2 件事与 `doc/决策模型设计.md` §7。
