# hytree —— 模型树最小骨架（混元接管抽象层）

以需求为中心的自组织抽象系统的最小可运行原型。目标是让"节点怎么长成树"这件事跑起来。

## 设计原则（对应《模型设计.md》）

宪法：**没有硬性指标，一切由模型自主成长和决策。**

| 类别 | 写死了吗 | 内容 |
|------|---------|------|
| **机制**（物理规则） | ✅ 写死 | 节点如何通信、树如何生长、父如何抽象、断裂如何吸附 |
| **智能**（抽象归纳） | ❌ 不写死 | 共性抽取、重排策略、吸附裁决 —— 由混元大模型接管 |

## 架构映射

| 模型树概念 | 代码位置 | 说明 |
|-----------|---------|------|
| 子模型 / 父模型 | `protocol.py: Node` | 父/子靠 `layer` 和运行时角色区分 |
| 失真梯度 | `protocol.py: Node.distortion` | 失真 = 层级，决定"下命令"资格 |
| 目标（需求者发起） | `protocol.py: Goal` | 树的种子 |
| 父的抽象产出 | `protocol.py: Abstraction` | 全是建议，非命令 |
| 权重档位 | `protocol.py: AdviceLevel` | 三档都是"标注强度"，非强制力 |
| 混元大模型 | `hunyuan.py: HunyuanClient` | 父模型抽象能力的来源（hy4） |
| 共性抽取 | `core.py: Abstractor.abstract` | 大模型归纳 |
| 自底向上生长 | `core.py: Tree.discover_commonality` | 共性发现 → 催生父 |
| 能力重排 | `core.py: Tree.rebalance` | 大模型判断重心 |
| 断裂可存活 / 吸附 | `core.py: Tree.detach / attach` | 兼容性由被吸附方（大模型）裁决 |

## 配置

复制 `.env.example` 为 `.env`，填入混元 API Key：

```bash
HY_API_BASE_URL=https://tokenlink.woa.com/openapi/v1/chat/completions
HY_API_KEY=sk-你的key
HY_MODEL=hy4
```

`.env` 已加入 `.gitignore`，勿提交密钥。

## 用法：作为实际 agent 运行

```bash
cd I:/OSGame/hytree
python -u agent.py start                      # 推荐：启动服务并进入交互式会话
# 服务启动后浏览器打开 http://127.0.0.1:8765/ 即 Web 控制台
python -u agent.py add "移动端 崩溃 排查"     # 需求者投喂目标
python -u agent.py add "移动端 卡死 排查"
python -u agent.py grow 12                    # 让树自主生长（模型驱动，直到自己判断合理才停）
python -u agent.py show                       # 查看当前树
python -u agent.py runs                       # 查看生长 run 与决策轨迹
python -u agent.py models                     # 查看模型分层与父模型的实际指派
python -u agent.py assign                     # 让所有父模型行使决定权，指派子模型规格
python -u agent.py abstract                   # 父模型持续抽象子树并反哺更明确的目标
python -u agent.py refine                     # 子模型自行决定是否采纳父的反哺建议
python -u agent.py exec [node_id]             # 执行待办目标（不指定则执行全部叶子）
python -u agent.py tools                      # 查看子模型可用工具
python -u agent.py results                   # 查看执行结果与量化建议
python -u agent.py goals                     # 列出全部目标
python -u agent.py delete <goal_id>           # 删除目标
python -u agent.py accept <goal_id>           # 发起方验收通过
python -u agent.py reject <goal_id>           # 验收拒绝（目标回到 pending）
python -u agent.py serve                      # 启动常驻服务（P1）
python -u agent.py status                     # 查看常驻服务状态与指标
python -u agent.py cache [clear]              # 查看归纳缓存条数 / 清空（P3）
python -u agent.py reset                      # 清空

# 常驻服务接口：GET / (控制台) /status /tree /log /runs /budget
#                     /api/overview /api/results /api/goals /api/rules
#              POST /add {"intent":"..."} /api/verdict /api/delete /api/exec
#                     /api/rules/set /api/rules/define /api/rules/remove
#                     /step /pause /resume /shutdown
# 配置：HYTREE_HOST / HYTREE_PORT / HYTREE_INTERVAL（调度间隔秒）
#      HYTREE_DAILY_CALL_LIMIT=5000（单日调用异常线，0=不限）
#      HYTREE_MAX_STEPS=6（单个目标的工具轮数上限）
```

- **需求者/发起方**通过 `add` 投喂目标；树状态持久化在 SQLite（`hytree.db`，已 gitignore），首次运行自动从旧 `tree.json` 迁移。默认 DELETE journal 模式，`HYTREE_WAL=1` 可开启 WAL（规模化时再用）。
- **模型分层**：父模型/抽象层用 `hy4-flash`；**子模型用哪个规格由目标决定，且这是父模型唯一的决定权**（`hy4` 完整能力 / `hy4-flash` 轻量）。父在催生、重排、收编时自动行使，`assign` 可对已有树补指派；`models` 查看实际指派。规格可用 `HY_ABSTRACT_MODEL` / `HY_CHILD_MODEL` 配置。
- **自主生长**：`grow` 每轮把"树状态 + 生长目标 + 历史动作"交给模型，由模型决定下一步动作，直到它自己选 `stop`。不再由脚本固定流程驱动。
- **韧性（P0）**：每个 tick 自动落库 + 记 `tick_log`；中断后复用同一 `run_id` 从上次 tick 续跑，历史动作一并恢复，不重复决策。
- **并发安全（P0）**：`add` 走 `mutate()` 单事务读改存，多进程同时投喂不丢、不重复。
- **可配置**：`HYTREE_DB` 可指定库路径；密钥优先级为显式参数 > 环境变量 > `.env`（`.env` 仅本地开发）。
- 建议加 `-u`（无缓冲）以实时看到每轮动作。

P0 验收：`python -u verify_p0.py`（三项：断点续跑、并发 add、API 失败重试）。

## 执行体与验收闭环（P2）

```
需求者 add → 父模型归类/指派规格 → 子模型用被指派规格执行目标 → 父模型提供量化建议 → 发起方验收
```

- **子模型执行**：`exec` 用 `child_client(node.model)` 执行叶子上所有 pending 目标，真正消费父模型唯一的决定权。产出与状态持久化。
- **抽象反哺**：父模型 `abstract`（`reabstract`）持续把子树目标归类、抽共性，并整理出"更明确的目标表述"写入 `Goal.clearer`；执行时作为参考上下文注入。`refine` 让子模型**自行决定是否采纳**并改写自己的目标——父无强制力，采纳权在子模型手里。催生新父时也会自动生成反哺。
- **父模型量化建议**：执行后父模型给出"如何判断达标"的可量化建议（`success_criteria`）——可量化是一种抽象能力，只是建议，非硬性指标。
- **发起方验收**：`accept` 通过；`reject` 让目标回到 pending，可被重新执行。`results` 查看结果、建议与状态。

### 工具 / 子 agent runtime

`executor.execute_goal` 走 `runtime.run` 的 tool-use 循环：模型输出纯文本 JSON 工具调用，runtime 执行并回填，直到模型给出 `final` 或达到轮数上限。协议不依赖原生 function calling，对 `hy4`/`hy4-flash` 都可靠；`child_client(node.model)` 在此真正消费父模型唯一的决定权。

`python -u agent.py tools` 查看工具集：

| 工具 | 作用 |
|------|------|
| `run_command` | 在受限 workspace 内执行命令（超时 30s，输出截断） |
| `read_file` / `write_file` / `list_files` | workspace 内文件读写与列举 |
| `http_get` | 只读 HTTP GET |
| `delegate` | 派发子需求给独立子 agent（可指定规格，默认沿用当前指派） |

### 节点规范（唯一的能力抽象）

**只有规范，没有并列的 MCP / 技能 / 能力集概念**——它们都是规范的面向。一条规范同时是：

| 面向 | 字段 | 作用 |
|------|------|------|
| 权重 | `weight` | 注入优先级，也参与父子继承时的强度 |
| 约束 | `text` | 注入子模型 system 的约束文本 |
| 技能 | `hint` | 可选的操作提示 |
| 连接器 / 插件 | `tools` / `plugin` | 已有工具名的引用 / workspace 内脚本钩子 |

**中文别名**：每条规范有 `alias` 字段（中文别名），`id` 仍是唯一引用键。Web 的规范目录、下拉选项、树节点标签与展开面板都优先显示中文别名，id 以小字或副标题保留；`rules.describe()` 给父模型的目录、REPL `rl`、CLI `rules` 也带别名。旧库升级时 `store._ensure_schema` 自动 `ALTER TABLE` 加列，`rules.catalog()` 用种子回填一次。

**规范目录以 SQLite `rule_catalog` 表为唯一真值源**：`rules.catalog()` 读库，空表时用 `rules.SEED_RULES` 回填一次；之后人工增删改直接落库，`rules.py` 不再持有运行时目录。条目字段就是上面五个面向。人工定义/修改：`POST /api/rules/define {"id":...,"alias":...,"weight":...,"text":...,"hint":...,"tools":[...],"plugin":...}`、REPL `rd <id> <权重> <约束文本>` / `rdel <id>`、CLI `agent.py ruledef` / `ruledel`。

**每个节点（含父节点）都有自己的规范**：`Node.rules` 存 `data["_rules"]`，不新增表列。**子节点的规范要考虑父节点的规范**，由两层保证：

1. 指派层：`core._ask_assignments` 在**同一次 `assign` 调用**里输出 `{"assignments":{"子节点":"规格"},"rules":{"节点":["规范id"]}}`，prompt 明确要求"先为父节点定规范，再据此为子节点定规范，不得与父冲突，必要时加 `inherit_parent`"，并列出各节点现有规范。
2. 承载层：`rules.effective(node)` 沿父链合并规范（父在前、子在后、去重、按权重降序），`rules.resolve` 得到注入文本与允许工具；**即使模型指派时没写好，父规范也一定生效**。

消费链：`_apply_assignments` 写 `node.model` 与各节点 `rules` → `executor.execute_goal` 调 `rules.resolve(node)` → `runtime.run(rules_text=..., allowed=...)`。`SYSTEM_TEMPLATE` 只列被允许的工具，规范文本追加到 system，`tools.execute` 之前再次校验工具名，越权调用直接返回错误。父链上没有任何规范开启工具时放开全部工具（保持"发挥最大能力"）。`normalize` 兼容旧缓存里 dict 形态的规格值。

**在 Web 上查看节点引用的规范**：直接在**模型树**里索引——树节点行显示「规范 …」（自身）、「继承 …」（父链）或无规范时的「无规范」标签，并有「规范 N ▸」按钮；点击在该节点下展开内联面板，列出自身、继承、父节点、有效规范（按权重 `w=`）、开启工具、插件，并提供「改规范」内联编辑。展开状态保存在前端集合里，轮询重建树后仍保持。明细由 `/api/overview` 的树数据（`rules` / `effective_rules`）与 `/api/rules` 的目录在前端推出，不依赖服务重启；`GET /api/rules` 另返回 `node_detail` 供其它消费者使用。「规范目录」区只负责规范条目本身的新增/编辑/删除。

**父节点优化子规范**：动作集 `tune_rules`（`core.Tree.tune_rules`）让父模型在运转中依据目标本质、父链规范、当前规范与最近执行结果，优化【直接子节点】的规范；只在重心变化、执行失败或出现新证据时使用，不修改自身或其它层级，也不绕过 `effective()` 的父链合并。

**工具引用与插件**：`tools` 只引用 `tools.REGISTRY` 里**已有的工具名**（`rules.filter_tools` 会丢弃无效引用）；需要新能力时把实现放到 `workspace/`，用已有的 `run_command` 调用，不往注册表加硬编码项。`plugin` 声明承载层后处理，实现放 `workspace/plugins/<name>.py`，由 `runtime.emit` 在所有返回点统一执行，不存在则忽略。

**人工修改规范**：Web 树节点展开面板里的「改规范」（**多选下拉列表选规范 ID**，显示权重、预选自身规范，Ctrl/Shift 多选，编辑期间暂停轮询）；规范目录表单里的工具引用同样是多选下拉、REPL `rl` 列目录 / `sr <节点> <id,...>` 修改、CLI `agent.py rules`，以及 `GET /api/rules`（目录与各节点规范）、`POST /api/rules/set {"node":...,"rules":[...]}`。非法 id 由 `rules.normalize` 丢弃。

人工修改走 `store.set_node_rules` **局部更新** `data["_rules"]` 并写 `rule_changes` 显式记录；决策步提交前由 `merge_external_changes` 应用该记录、提交后只清已处理的，避免被全量 save 覆盖。另外 `_apply_assignments` **只给尚无规范的节点写入**（缓存签名不含规范），因此人工修改与 `tune_rules` 的结果不会被 `assign` 缓存覆盖回去。

安全边界（承载基础设施层的硬指标）：文件/命令限定在 `workspace/`（`HYTREE_WORKSPACE` 可配）、路径越界拦截、命令超时、输出截断、无任意代码执行与网络写操作。工具轨迹随结果一并持久化到 `Goal.result`。

`python main.py` 是最早的固定流程演示，保留作参考；实际使用走 `agent.py`。

## Web 控制台

服务启动后访问 `http://127.0.0.1:8765/` 即可，与 REPL 共用同一服务，**两者可同时使用**。单页原生 JS/CSS、深色主题、无外部依赖（离线可用），8 秒自动刷新。

- 顶部指标：节点/父、待办、待验收、执行失败、今日调用与异常线；状态徽章显示运行中/决策中/暂停/熔断
- 投喂框：回车或点按钮投递事件
- 左列：**蓝图/脑图式画布**（卡片可拖动、贝塞尔曲线连线、从卡片右侧圆点拖到另一卡片改父节点，含规格、归类、目标状态与规范索引）+ 最近日志。布局按层级自动排列，拖动后的位置存 `localStorage`（`hytree_node_pos`），属视图状态不入库；展开面板与折叠状态保存在前端集合里，执行/编辑/拖拽期间暂停轮询。**在检查器新增目标**：`add_goal` 操作（`node` + `value`，gid 自动生成且全局查重）让检查器「目标」分区的「＋ 新增目标」直接在选中节点下创建 pending 目标，不必走投喂框（投喂框由决策步创建新节点、无法指定归属）。同样走 `/api/tree/edit` 与 `tree_ops` 重放，决策步快照合并后目标不丢。

**标题与目标可编辑**：新增人工操作 `set_title`（写 `node.data["_title"]`，留空恢复显示 id）与 `set_goal`（按 `gid` 改 `Goal.intent`），同样走 `/api/tree/edit` 与 `tree_ops` 重放；`tree_payload` 返回 `title`。画布卡片标题优先显示中文标题、id 以小字保留；检查器里标题行和每条目标各带「编辑」，展开内联输入框保存；卡片上的目标文本**双击**也可直接编辑，编辑期间暂停轮询避免输入被重建冲掉。`apply_tree_op` 返回 `(描述, 是否成功)`，`web.tree_edit` 据此给前端 `ok`，失败才不写 `tree_ops`、前端显示错误提示。改 intent 会让 `_subtree_signature` 变化、`assign` 缓存失效，符合"目标本质变了应重新指派"。

**节点详情检查器**：点画布卡片选中（蓝色高亮），画布右上角浮出属性面板，显示层级/规格/父节点/归类、**目标全文**（gid、状态、是否反哺）、**每条有效规范**（中文别名、id、权重、约束、技能提示、工具、插件）、开启工具汇总、子节点列表，并提供「规范明细」「编辑」入口；点空白处或 × 关闭。面板在 `#tree-inner` 之外，不受画布缩放/平移的 transform 影响。

**连线可操作**：每条线有透明加宽的命中区，点击选中后高亮并出现工具条，显示「父 X → 子 Y」，可用两个下拉**分别指定父节点与子节点**（下拉排除会成环的选项）、「断开」（子节点变游离根）或「取消」。改子时用 `detach` 原子 + `move` 新子到原父，改父时再 `move` 到新父，成环仍由后端 `apply_tree_op` 兜底。端口支持双向拉线：从右侧 `.port.out` 拖到卡片＝**指定子节点**（发起者为父），从左侧 `.port.in` 拖到卡片＝**指定父节点**（落点为父）。

**子节点展开/折叠**：有子节点的卡片头部有 `▾` / `▸ N` 按钮，切换该父节点的子树可见性；位置按**完整树**分配，折叠只过滤 `_flat` 的可见集合，因此不会挪动其它节点，连线也随隐藏节点一起消失。折叠集合存 `localStorage` 的 `hytree_collapsed`，轮询与全屏后保持。

**画布无边界**：`#tree-inner` 与连线层都不设尺寸边界，SVG 不设 viewBox、靠 `overflow:visible` 渲染任意正负世界坐标；卡片拖拽不再钳制到非负值，右键创建与连线也支持负坐标。视口由平移/缩放决定，可编辑区域与画布一样无限。

画布支持**平移与缩放**：空白处拖拽平移视口，滚轮以光标为锚点缩放（0.4~2.5），标题栏另有 − / 百分比 / ＋ / 复位控件；视图状态存 `localStorage` 的 `hytree_canvas_view`，卡片拖拽位移与端口连线坐标都按缩放换算到世界坐标。标题栏「全屏」按钮（或 Esc 退出）用 fixed 覆盖整个视口，全屏下仍保留拖拽、连线改父、右键创建与所有编辑面板
- 左列还含「全部目标」清单，覆盖 pending/accepted 等所有状态；**pending 项带「执行」按钮**，标题处有「执行全部待办」
- 右列：待验收列表（通过/拒绝/删除按钮）、执行失败列表（重试/删除按钮）

**人工节点的 prune 保护**：人工 `create` 的节点会自动写 `data["_manual"]=True`；`Tree.prune` 默认拒绝清理这类节点，自主决策的 `prune` 动作因此不会把人搭的结构拆掉（`decide._render` 给状态标 `[人工]`，SYSTEM_PROMPT 同步加约束）。人工在画布「编辑」面板删除时走 `apply_tree_op` 的 `prune` 并传 `force=True`，仍可删除；`set_manual` 操作可给任意节点加/取消保护。缺少这层保护时，人工创建的空节点会在几十秒内被决策步 `prune` 连续清掉。

**人工修改模型树**：树节点行的「编辑 ▸」展开面板可改模型规格（hy4 / hy4-flash / 未指派）、把节点挂到别的父节点或变为游离根、脱离父节点、删除空节点；**画布右键创建节点**：空白处右键「新建节点（根节点）」，在卡片上右键「创建该节点的子节点」，节点落在右键处的世界坐标（位置存 `localStorage`），id 由后端 `next_tree_id` 自动生成。走 `POST /api/tree/edit {"op":...,"node":...,...}`，`core.apply_tree_op` 直接改结构，**不走 `Tree.attach` 的大模型兼容性裁决**（人工有权决定），并做"不能挂到自身或自己的后代下"的成环防护；`prune` 复用 `Tree.prune`，只清无目标的空节点、子节点变游离根。

人工改树通过 `store.mutate` 局部落库，同时写 `tree_ops` 显式操作记录；决策步提交前 `merge_external_changes` 在旧快照上**重放**这些记录、`_finish` 提交后只清已处理的 seq，避免被全量 save 覆盖。编辑面板与折叠状态一样保存在前端集合里，轮询重建树后仍保持。

**删除目标**：三个入口都支持——Web 各处删除按钮（点击即删，无二次确认）、REPL `g` 列出全部目标后 `d <序号>`、CLI `agent.py delete <gid>`。后端 `store.delete_goal` 是**局部更新**（只删一个 Goal，保留节点），同时写 `deleted_goals` 显式删除记录；决策步提交前 `decide.merge_external_changes` **只依据该记录**移除快照里的目标，绝不靠"库里不存在该 gid"推断删除（并发交错时会把整树目标误判为已删除）。合并后只清理本次已处理的记录。

**目标编号与派生去重**：`decide.next_tree_id` 按现存 gid/nid 取最大值 +1 生成 `g*`/`N*`，不再用 `len(tree.nodes)`（prune 删节点后编号会回收、撞上历史 gid）；`plant` 与投喂事件都统一走它。SYSTEM_PROMPT 明确要求 `plant` 不得派生与已有目标语义重复或仅换措辞的需求。注意这是**引导而非硬指标**，语义相似度仍由模型判断。

**exec 动作的状态保护**：`apply_action` 的 exec 分支把本次执行的 gid 集合记为 `tree._protected`，`_finish` 传给 `merge_external_changes(protected=...)`，避免被库里旧快照回退成 pending（与 `web.execute` 同理）；合并后清理该临时属性。缺了这层会出现"反复执行同一批目标却始终 pending"。

**轮数用尽的收尾**：`runtime.run` 在 `max_steps` 耗尽后**追加一次收尾调用**，要求模型只基于已有信息输出 `final`、不再调工具；成功则记为 `executed`（结论可能不完整，由发起方验收时判断），仍在调工具才记 `failed`，trace 末尾留 `[收尾]` 标记。避免 6 轮全用于取证、直接返回固定失败文本导致前功尽弃。

**执行体平台提示与步数**：`runtime.SYSTEM_TEMPLATE` 明确告知子模型当前是 Windows / `cmd.exe`（`&`/`&&`、`dir`/`type`/`cd /d`，禁用 `pwd`/`uname`/`ls -la`/`head`/`tail`/`wc`/分号）、workspace 路径、可用绝对路径访问其它盘，并要求直接围绕目标取数。`HYTREE_MAX_STEPS`（默认 6）可按需调大；注意每步重发完整 history，prompt 长度 O(k)，累计 token 成本 **O(N²)**，不宜设过大。

**立即执行**：Web 的「执行」/「执行全部待办」按钮、REPL 的 `e <序号>` / `e all`、HTTP `POST /api/exec {"node":"..."}`，都走 `web.execute`——与决策步共用 `_lock`，执行完 `merge_external_changes(tree, protected=本次执行的 gid)` 再落库，避免把刚产出的状态回退成库里的旧状态。执行耗时可能较长，前端按钮会显示"执行中…"。

**prune 动作**：模型可自主选 `{"action":"prune","node":"..."}` 清理**空节点**（无任何具体目标；父仅含 `_common` 归类目标也算空）。`core.Tree.prune` 拒绝清理仍有目标的节点；父节点被清理时子节点按"断裂可存活"变为游离根，后续仍由模型决定归类。紧凑视图对空节点标 `<空节点>` 供模型识别。

后端只做数据聚合：`web.py` 提供 `overview`/`results_payload`/`verdict`，`service.py` 托管 `web/index.html` 并暴露 `GET /api/overview`、`GET /api/results`、`POST /api/verdict`。不含任何决策逻辑。

**投喂唤醒**：事件队列由空变非空时 `enqueue` 会 put 一个 `_kick` 信号，调度器用 `queue.Queue.get(timeout=INTERVAL)` 等待，收到信号立即跑一个决策步消费事件，不必等下一个调度周期；连续投喂只产生一个信号，不会触发多余决策步。只改调度时机，不碰决策逻辑。

**并发一致性**：验收/拒绝/重试走 `store.update_goal` **局部更新**（只改一个 Goal，带状态校验），不做全量快照覆盖；决策步在 `store.save` 前由 `decide._merge_verdict_states` 合并库里更新的验收状态。因此 Web、REPL、CLI 三条验收路径与后台决策步并发时都不会互相覆盖。调度间隔用独立的 `_wakeup` Event 等待（`_running` 是全程 set 的运行标志，不能用它做定时等待），否则间隔形同虚设、决策步会全速连续跑。

## 交互式会话（推荐入口）

`python -u agent.py start` 启动常驻服务并进入 REPL，把使用收敛到**投喂 / 看结果 / 验收**三件事，隐藏端口、curl、命令名与 goal_id：

| 输入 | 作用 |
|------|------|
| 直接输入文字 | 投喂目标（复用事件队列，立即返回） |
| `s` | 状态：树摘要、待办、待验收、今日调用、异常线 |
| `r` | 结果列表：**待验收项带序号** + 单独列出执行失败项 |
| `a <序号>` / `j <序号>` | 验收通过 / 拒绝（回到 pending） |
| `x <序号>` | 重试执行失败项 |
| `g` / `d <序号>` | 列出全部目标 / 按序号删除目标 |
| `e <序号>` / `e all` | 立即执行该目标 / 执行全部待办 |
| `t` / `l` / `h` / `q` | 树结构 / 最近日志 / 帮助 / 退出并停服务 |

`assign`/`abstract`/`refine`/`grow` 这些动作服务会自主选择，日常无需手动调用；`serve`、`models`、`cache`、`tools` 等保留为高级命令。

**执行失败状态**：`runtime.run` 轮数耗尽时返回未完成标志，执行体记为 `failed` 而非 `executed`，不生成父模型量化建议、不进验收列表；可用 `x <序号>` 或 `agent.py` 之外的方式重试。历史 6 项此类记录已修正为 `failed`。

## 常驻服务（P1）

`agent.py serve` 启动常驻进程：后台调度线程按 `HYTREE_INTERVAL`（默认 15s）调用一次 `decide_step`，**每步一个可调度单元**，各自加载/决策/执行/持久化，彻底绕开长循环被进程时长限制打断的问题。

自主决策逻辑统一在 `decide.py`：动作集从"只管生长"扩展为**整棵树自主运转**——生长类（`merge`/`absorb`/`rebalance`/`plant`）、抽象类（`abstract`/`assign`/`refine`）、执行类（`exec`）、空闲（`idle`）。验收仍留给发起方，不进动作集。`grow.py` 改为薄封装，CLI 与常驻服务共用同一套决策逻辑。

结构化日志与指标落 `service_log`（步数、实际 API 调用数、耗时、prompt 长度），`GET /log`、`agent.py status` 可查。

**异常线**：`HYTREE_DAILY_CALL_LIMIT`（默认 **5000**，0=不限）按 `service_log` 统计今日累计 API 调用数，在决策步开始前检查。免费额度下用途是**空转告警而非省钱**：按实测约 230 次/小时，5000 约等于 21 小时满负荷，正常节奏碰不到，触发时应查看 `/log` 判断服务是否在反复做无进展的事。超限暂停调度、不写噪声日志、投喂仍可入队，次日自动解除，`GET /budget` 可查，`/step` 超限返回 429。调度间隔、超时、暂停/恢复、异常线都是承载层硬指标，"下一步做什么"及"一轮内做几次抽象判断"仍完全由模型决定。

## 缓存与批量归纳（P3）

| 项 | 位置 | 实测效果 |
|----|------|---------|
| 批量指派 | `core.py: decide_models_batch` | 3 父 11 子：4 次调用 → 1 次 |
| 批量抽象 | `core.py: reabstract_batch` | 3 父：3 次 → 1 次 |
| 归纳缓存 | `store.py: induction_cache` | 树状态不变时 0 次调用 |

子树签名（`_subtree_signature`）只含归纳**输入**（intent/status），排除 model/clearer/result 等输出，避免写回后缓存自我失效；缓存按父粒度共享，批量与单父路径互通。`agent.py cache` 查看条数，`cache clear` 清空。

## 状态重发与投喂吞吐（P3）

| 项 | 做法 | 实测 |
|----|------|------|
| 紧凑视图 | `decide.render_compact`：去掉共性/反哺/结果正文，只留决策输入 | 1245 → 1064 字符（85.5%） |
| 可观测 | `service_log.prompt_len`、`service_stats.avg_prompt_len` | 每步 prompt 长度可查 |
| 投喂事件队列 | `/add` 只投递事件立即返回，决策步开始时统一消费落库 | 投喂 0.086s 返回，不被决策锁阻塞 |
| 空闲跳过 | 模型刚判 idle + 树状态哈希未变 + 无事件 → 不重复提问 | `HYTREE_IDLE_SKIP=0` 可关 |

**决策本身保持串行**：模型必须看整棵树自主决定下一步，并行决策会破坏全局性并写坏树。以上优化只作用于承载层（投喂延迟、token 体积、空闲期调度）。

LLM 无状态，每步仍需完整上下文，所以这里是"紧凑全量视图"而非纯增量；`render_compact` 与节点数同阶增长，属常数因子优化。

## 自主生长引擎（B）

| 动作 | 含义 | 由谁决定 |
|------|------|---------|
| `merge` | 两个游离节点发现共性 → 催生父模型 | 模型 |
| `absorb` | 游离节点收编进已有父（跨父抽象） | 模型 + 被吸附方裁决 |
| `rebalance` | 父对子模型目标按重心重排 | 模型 |
| `plant` | 父派生新需求（极少用，只挂子/叶节点） | 模型 |
| `stop` | 判断树已达生长目标、停止 | 模型 |

模型拥有明确的"生长目标"：同类目标收敛到同一父、父抽象共性、子目标重心与归类一致。
系统只提供 `max_ticks` 上限和历史动作防重复，其余全部交给模型自主决策。

## 三个占位点已由大模型接管

| 占位点 | 方法 | 大模型做什么 |
|--------|------|-------------|
| 共性抽取 | `Abstractor.abstract` | 归纳目标同属的高层共性、抽共同特征 |
| 重排策略 | `Tree.rebalance` | 判断每个目标该归到哪个子模型（重心） |
| 吸附裁决 | `Tree.attach` | 被吸附方判断是否接纳（兼容性） |

这三个点不再硬编码关键词，而是调用混元 `hy4` 做归纳——正是"父模型的抽象能力 = 大模型归纳"的落点。

## 文件

`模型设计.md` 是架构自然志（v3）的副本，正本归档在
`G:/OSGame/doc/双周_20261128-20261211/第2周_20261205-20261211/20261207_AI助手与owner边界_元认知复盘/`。
`投产路线.md` 是从原型到生产服务的工程路线（P0–P3）。

| 文件 | 作用 |
|------|------|
| `protocol.py` | 节点/目标/抽象产出的数据结构 + 失真梯度 |
| `core.py` | 树编排：生长、重排、断裂吸附（智能由模型接管） |
| `hunyuan.py` | 混元 `hy4` 客户端（标准库直调 OpenAI 兼容接口） |
| `grow.py` | 自主生长引擎（B）：模型驱动多轮，直到自主 stop |
| `store.py` | SQLite 事务持久化 + `mutate()` 并发安全 + runs/tick_log 轨迹 |
| `agent.py` | CLI：add / grow / show / runs / reset |
| `executor.py` | 执行体：子模型按指派规格执行目标 + 父模型量化建议 + 验收状态 |
| `repl.py` | 交互式会话（收敛到投喂/看结果/验收） |
| `web.py` / `web/index.html` | Web 控制台数据聚合 / 单页前端 |
| `decide.py` | 单步自主决策引擎（P1，动作集覆盖整棵树自主运转） |
| `service.py` | 常驻 HTTP 服务 + 调度线程 + 结构化指标 |
| `runtime.py` | tool-use 循环（纯文本 JSON 工具协议，模型无关） |
| `tools.py` | 受限工具注册表 + 子 agent 委托 |
| `rules.py` | 规范种子 + 目录读取（SQLite）+ 父子继承合并 + 工具引用校验 |
| `verify_p0.py` | P0 三项验收脚本 |
| `main.py` | 早期固定流程演示（参考用） |

## 下一步

1. 引入"验收方"出口：目标完成后由发起方验收，父提供量化建议。
2. 让节点真正"执行"（目前只有目标数据结构，没有执行体）。
3. 让父的抽象产出真正"反哺"子模型（把 `clearer_goals` 写回子模型目标）。
