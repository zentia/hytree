# hytree v2 · WorkBuddy 问题分类导航台

**定位：把 WorkBuddy 左侧「只能按工作空间分组」升级为可无限细分的问题分类树，每条问题一键跳回 WorkBuddy。**

原来的 hytree 是「模型树最小骨架 + 混元自主决策/监管/执行闭环」，目标是让树自己长、让 agent 自己跑。
现在的目标只有一个：**解决 WorkBuddy 一堆问题查找不方便**。因此决策、监管、执行、规范通道、常驻调度全部退场，
只留下「分类 → 检索 → 跳转」这一条链路。旧版代码与数据归档在 `legacy/`，git 标记 `legacy-model-tree`。

## 与旧版的差异

| 维度 | 旧版模型树 | v2 导航台 |
|---|---|---|
| 目标 | 模型自主生长、决策步 A/B | WorkBuddy 问题分类与跳转 |
| 树节点 | 80 个 OSGame 业务分类 + 13 个 goal | 16 个 WorkBuddy 左侧分组 → 13 类问题域 → 任意层级 |
| 智能 | 混元 hy4 / hy4-flash 驱动 | 无大模型调用，关键词规则 + 人工分类 |
| 运行方式 | 常驻服务 + decide/supervise/executor 闭环 | 一次性同步 + 手动「同步」「自动归类」，无常驻调度 |
| 数据来源 | 人工投喂 intent、AISee/PerfSight/iWiki 通道 | WorkBuddy 本地库只读同步 + 手工/bug/反馈单录入 |
| 出口 | 执行结果写 output/*.md | `workbuddy://` 深链唤起客户端 + 网页内直接对话 |
| 端口 | 8765 | 8787 |

## 快速开始

```bash
cd I:/OSGame/hytree
python -u app.py sync          # 只做一次只读同步（可选）
python -u app.py               # 同步一次并启动控制台： http://127.0.0.1:8787/
python -u app.py serve --port 8787
```

无第三方依赖（Python 3.13 标准库：`http.server` + `sqlite3`）。
配置：`HT_PORT` / `HT_HOST` / `HT_DB`（默认 `nav.db`）/ `HT_WB_DB`（默认 `C:\Users\zentiali\.workbuddy\workbuddy.db`）。

首次同步实测（2026-12-14）：18 个分组记录 / 154 个有效会话 / 自动登记 109 条人工会话问题 / 生成 57 个分类节点。
45 条后台自动化会话只进索引，不刷屏问题列表。

## 分类体系

```
WorkBuddy 左侧分组（spaces，根，标记「WB 分组」）
  └── 问题域（按关键词自动建议，13 类）
        └── 自定义子分类（可无限层）
```

13 类问题域：稳定性·崩溃与卡死、性能·帧率与内存、引擎·渲染与脚本、构建·编译与工具链、
连接器·插件与授权、企业微信·消息与协同、自动化·巡检与机器人、文档·知识与汇报、
故障排查·工具与平台、需求开发·功能实现、数据·配置与资源、平台·系统与兼容、其它·待归类。

- 「同步 WorkBuddy」按 `spaces` 幂等生成根分类；「自动归类」把新问题按标题/描述关键词挂到「分组 / 问题域」下。
- 规则升级后可再点一次「自动归类」重算：只重算落在**自动节点**下的问题，手工指定的分类不会被覆盖。
- 「自动归类」（以及每次同步）会先做**重名自动节点归并**：同一父节点下、同名且 `auto=1` 的问题域节点合并到最早的一个，
  问题改挂过去；用户手工建的同名分类（`auto=0`）不动。`ensure_domain_node` 也固定取最早节点，避免重复再产生。
- 左侧可「+ 根」「+ 子」任意加层级、重命名、删除（删除时子分类上提一层、问题退回未分类，不删数据）。
- 首轮实测「其它·待归类」从 54/109 降到 9/109（约 8%）。

## 跳转口径（客户端 5.13.1 实测）

| 按钮 | 深链 | 行为 |
|---|---|---|
| 回到原会话 | `workbuddy://chat/<sessionId>` | 打开指定历史会话；官方任务通知点击即走此路径 |
| 新建处理（带上下文） | `workbuddy://task?action=start&prompt=...` | 把标题、分类路径、状态、背景、原单据拼成 prompt 新建会话并启动任务 |
| 自动跳转（默认） | 有 `session_id` 用前者，否则用后者 | 用户选定的默认行为 |
| 打开原单据 | 普通 https | AISee / TAPD / 企微文档链接 |

- `workbuddy://` 协议注册在 `HKCU\Software\Classes\workbuddy\shell\open\command` → `WorkBuddy.exe "%1"`。
- `task` 深链要求 hostname=`task`、`action=start`，`prompt` 上限 8000 字符；还支持 `connectorIds` / `permissionMode` / `createCwd`。
- 「预览链接」只生成 URL 不唤起客户端；每次跳转写 `jumps` 表，可在「跳转记录」页回溯。
- 唤起由服务端 `os.startfile` 完成；失败时把 URL 显示在详情面板，可手动复制。

## 直接对话（问题台账与对话已合并成同一页）

右侧不再是详情表单：**点击问题列表任意一条，直接进入该问题的对话**，可流式提问与看回复；
底层是本机 `codebuddy` CLI 的无头模式：

```
网页输入 → /api/chat/send (SSE) → codebuddy -p --output-format stream-json
        → 逐行解析 assistant 文本 → SSE 回推 → 消息落 nav.db
```

- 会话连续：首轮 `--session-id <id>` 建会话，后续 `--resume <id>` 续接（实测第二轮能复述第一轮内容）。
- 点击问题时自动查找该问题已有的对话，没有就新建（`/api/chat/new` 带 `issue_id`），**首轮自动带上该问题的标题、分类路径、状态、背景、原单据、关联会话 ID**；输入框不再预填，直接由你发问。
- 对话区顶部提供该问题的对话下拉、「+ 新对话」，以及四个跳转按钮（↗ 自动跳转 / 原会话 / 新建处理 / 原单据）；不可用的按钮会置灰。
- **原会话历史消息一并带入**：从 `~/.workbuddy/projects/<工作区>/<sessionId>.jsonl` 只读解析 `user`/`assistant` 消息
  （`content` 是 Python 字面量字符串，需 AST 取值；用户输入要剥掉 `<system-reminder>` 宿主上下文、取 `<user_query>` 内容），
  最多 40 条 / 单条 3000 字。这些消息以 `origin='wb_session'` 写入 `chat_messages`，网页里用**紫色虚线气泡**标注「原会话」；
  同时拼成历史段落注入首轮 stdin，CLI 模型能真正读到。`/api/chat/new` 返回 `imported` 条数，导入幂等。
- 消息与对话列表存在 `chats` / `chat_messages` 表，刷新页面不丢。
- 默认只读工具集 `Read,Glob,Grep,WebFetch,WebSearch,LSP,ToolSearch,DeferExecuteTool,ViewImage`，不给 Bash/Edit/Write；
  cwd 固定 `I:/OSGame/hytree`，只监听 127.0.0.1，超时 300s。
- 可选配置：`HT_CHAT_CWD` / `HT_CHAT_ADD_DIR` / `HT_CHAT_TOOLS` / `HT_CHAT_TIMEOUT`；
  新建对话时可指定 `--model`（留空用 CLI 默认模型）。
- 宿主注入的 `CODEBUDDY_*` 凭据/项目变量在子进程里被剥离，否则独立 CLI 读不到自己的登录态。

**Markdown 预览**：消息气泡内置轻量渲染器（纯 JS、无 CDN、离线可用），支持标题、粗/斜体、删除线、
行内代码、围栏代码块（点击可复制）、表格、有序/无序列表、引用、链接、水平线。
先转义 HTML 再生成标签，链接只放行 http(s)；流式生成时逐帧重渲染，未闭合的 ``` 按「到文本末尾」成块，避免抖动。

**边界**：这是 CLI 自己的会话，**不是 WorkBuddy 桌面客户端里那个会话**；要回原会话仍用 `workbuddy://chat/<id>` 深链。
CLI 需已登录（本机已登录；必要时终端执行 `codebuddy` → `/login`）。

## 四类数据源

| source | 来源 | 录入方式 |
|---|---|---|
| `session` | WorkBuddy 历史会话/任务 | 同步时自动登记人工会话；「WorkBuddy 会话」页可把自动化会话「提升为问题」 |
| `manual` | 手工录入问题域 | 控制台「+ 新建问题」 |
| `bug` | 使用问题 / bug 台账 | 新建后选来源，填描述、标签、严重度 |
| `feedback` | 线上反馈单 | 新建后填 `origin_url` 与 `external_id`（fid / bug id / 工单号） |

状态：`open` 待处理 / `doing` 处理中 / `resolved` 已解决 / `archived` 已归档。

## 控制台操作

三栏：左侧分类树（折叠、计数含子树）、中间问题列表（关键词 + 状态 + 来源筛选）、**右侧直接是对话**（消息流 + 输入框），点击列表条目即进对话。
顶部「同步 WorkBuddy」「自动归类」；标签页只有「问题台账 · 对话」「WorkBuddy 会话」「跳转记录」「说明」。
原来的详情编辑表单已移除，编辑能力转到右键菜单（重命名 / 设置状态 / 移到分类 / 删除），跳转能力转到对话区顶部按钮组与右键菜单。

**右键菜单**（分类树与问题列表都已接管 `contextmenu`，不再弹浏览器原生菜单）：

| 右键位置 | 菜单项 |
|---|---|
| 分类节点 | + 在此新增子分类 / + 在此分类下新建问题 / 重命名分类 / **合并到另一分类…** / 删除分类（子分类上提、问题不删） |
| 分类树空白处 | + 新增根分类 |
| 问题条目 | 重命名问题 / 设置状态 / 移到分类 / ↗ 自动跳转到 WorkBuddy / 删除问题（右键同时会打开该问题的对话） |
| 问题列表空白处 | + 新建问题 |

右键会先选中该节点，菜单项与上下方按钮共用同一组动作函数；Esc、点击别处或窗口失焦关闭菜单。

### 组与组之间如何合并

**右键源分类 → 「合并到另一分类…」→ 在弹窗里选目标分类 → 确认合并。**

- 源节点的直接子分类改挂到目标节点下，源节点下直接挂载的问题改挂到目标；**问题不丢失、不退回未分类**。
- 挂在源节点子树里的问题随子树整体移动，分类路径自动更新。
- 目标不能是源的子孙（会成环），弹窗里已过滤掉这些选项；合并后源节点删除。
- 若源是 WorkBuddy 左侧分组根，其 `wb_space_id` 会转给目标（目标没有映射时）并记入 `meta.merged_space_ids`
  （`{被合并的 space_id: 承接的目标根 id}`），下次「同步 WorkBuddy」不会把源组重新建出来；
  自动归类时这些 space 的问题会归到承接根，不会掉进「未归类会话」。
- 合并时若目标下已有**同名自动子分类**，会先把源的同名节点归并进去（问题与子分类改挂、删源重复节点），
  因此合并两个分组不会再产生成对重名的问题域节点。WorkBuddy 客户端自己的分组不受影响（导航台只读同步）。
- 与「删除分类」的区别：删除是子分类上提一层、问题退回未分类；合并是全部改挂到指定目标。

## API

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/overview` `/api/tree` `/api/categories` | 统计 / 树 / 扁平分类 |
| GET | `/api/issues?category=&status=&source=&q=` `/api/issue?id=` | 筛选与详情 |
| POST | `/api/issue/save` `/api/issue/delete` | 问题增改删 |
| POST | `/api/category/save` `/api/category/delete` `/api/category/merge` | 分类增改删、合并（`{src,dst}`） |
| POST | `/api/sync` `/api/classify` `/api/session/promote` | 同步、自动归类、会话提升 |
| GET | `/api/sessions?q=&unlinked=1` `/api/spaces` `/api/jumps` | 会话索引、分组、跳转日志 |
| GET | `/api/chat/config` `/api/chats` `/api/chat/history?chat_id=` | CLI 可用性、对话列表、消息历史 |
| POST | `/api/chat/new` `/api/chat/delete` | 新建（有关联会话时自动导入原会话历史，返回 `imported`）/删除网页对话 |
| POST | `/api/chat/send` `{chat_id,text}` | **SSE 流式对话**（`text/event-stream`，逐事件 `data: {...}`） |
| GET | `/api/link/preview?issue_id=&mode=auto\|chat\|task\|origin` | 只生成链接，不唤起客户端 |
| POST | `/api/jump` `{issue_id, mode}` 或 `{session_id, mode:"chat"}` | 唤起 WorkBuddy 并记日志 |

## 代码与数据

| 文件 | 职责 |
|---|---|
| `app.py` | 入口 + HTTP 服务 / API 路由 |
| `nav_store.py` | 分类树、问题台账、会话索引、跳转日志、关键词归类规则 |
| `wb_import.py` | WorkBuddy 主库**只读**同步、会话提升 |
| `wb_links.py` | `workbuddy://` 深链构造与唤起 |
| `wb_chat.py` | 网页内对话：CLI 无头桥接、SSE 事件生成、对话/消息落库 |
| `wb_history.py` | WorkBuddy 原会话 jsonl 解析、清洗、导入网页对话与首轮上下文 |
| `web/index.html` | 单文件控制台（原生 JS） |
| `nav.db` | 本地数据（gitignore；DELETE journal，不启用 WAL，避免 -wal/-shm 反复生成删除） |
| `legacy/` | 旧模型树全部代码、旧 `hytree.db`、旧 README（`legacy/README_model_tree.md`） |

**边界**：绝不回写 WorkBuddy 主库；不调用大模型；不做常驻调度；不改动 WorkBuddy 客户端。

## 验证步骤（由使用者执行）

```bash
cd I:/OSGame/hytree
python -m py_compile app.py nav_store.py wb_import.py wb_links.py
python -u app.py sync                    # 打印分组/会话/新问题/自动归类数量
python -u app.py serve --port 8787       # 浏览器打开 http://127.0.0.1:8787/
```

页面内确认：左侧树按 WorkBuddy 分组展开 → 点某问题域看问题列表 → 编辑详情保存 →
「预览链接」显示 `workbuddy://chat/...` 或 `workbuddy://task?action=start...` →
点「自动跳转」应唤起 WorkBuddy 并打开对应会话或新建带上下文的任务 →「跳转记录」出现一条日志。
点中间列表任意问题 → 右侧应直接变成对话（不再出现标题/描述/分类的表单），发送一句可逐字流式看到回复、消息历史可刷新重现；
在分类节点/问题条目上右键 → 应弹出自定义菜单而非浏览器菜单，「新增/重命名/设置状态/移到分类/删除」各项可用；
从一条有关联会话的问题进入对话 → 应出现「原会话」紫色虚线气泡，且首轮回复能引用原会话里发生过的事；
对话区顶部四个跳转按钮应能唤起 WorkBuddy（无原会话/原单据时对应按钮置灰）。
