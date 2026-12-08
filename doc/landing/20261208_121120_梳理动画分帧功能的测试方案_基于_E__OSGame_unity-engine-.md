# 梳理动画分帧功能的测试方案：基于 E:\OSGame\unity-engine-source 中的游戏引擎源码和 E:\OSGame\Client_proj 中的游戏工程代码，结合 Client_proj 的 SVN 提交记录定位近期动画分帧相关改动，明确测试范围、测试步骤、验证指标和回归场景。

- 时间：2026-12-08T12:11:20
- 执行规格：hy4
- 有效规范：（无）
- 结论等级：待验收（由发起方判定）

---

动画分帧功能测试方案（基于已取数，含证据与未覆盖说明）

0. 改动定位结论
- Client_proj SVN：Working Copy Root E:\OSGame\Client_proj，URL http://svn-cd1.tencent.com/OSGame/Client_proj/branches/OSDev_Animation_20261201，Revision 861373，Last Changed Rev 861356（2026-12-01 16:34:28），来源 /branches/OS_Daily:861355。`svn log -l 60 -v --stop-on-copy` 仅一条 r861356：A /branches/OSDev_Animation_20261201 (from /branches/OS_Daily:861355)，信息为 ## Don't Merge This!!! ## create branch OSDev_Animation_20261201 --story=858558837。即分支刚创建、尚无业务代码提交。
- `svn log -l 200 -v`（含 OS_Daily/trunk 历史）中未出现「分帧 / 动画分帧 / URO」提交信息；命中的 anim/frame/帧 多为无关项：AC40 场景 Anim_*.prefab 增删（2384-2421 行）、OSHotReload（2742、3333-3341）、Tools/PerfTools/PerfToolsPlus/tools/perf_jank_cli/frame_features.py 与 test_frame_features.py（3490/3495）、KeyboardAndMouseMiddleware.cs（2161）、各 story 单号。=> 近期动画分帧改动不在 Client_proj SVN 提交记录里，需等分支后续提交或追踪需求单 858558837。
- 引擎 git（E:\OSGame\unity-engine-source）：`git log --grep=分帧` 命中历史 URO 动画分帧二期：--story=117273814 V94主干引擎修改-URO动画分帧二期 unity2022 uro支持以及相应策略修改（bc35aa811e、74a82fc25b、1e60d05f84、9554985d00、fe7ec15974），--story=116439987 【V94】【工具】URO动画分帧二期 unity2022 uro支持以及相应策略修改（d169179746、7e0d13d82b），以及 animSkip_jackyxztan / jackyxztan_animcull22 合并、低端机粒子分帧裁剪优化（2a226e5b9d，镜头外分帧、最大粒子数量为1）。
- 近期 HEAD 附近动画/帧相关提交：b887d42b60（SyncEditorCurves 补 euler 曲线同步、AclCompress 前 editor->runtime sync）、3f073adf7f（AnimationWindow 时间指针与游戏播放动画实时对齐）、162bd48ac8（导出 anim 是否 ACL 压缩）、a6b18c1a5f（ACL Decompress）、49bfea7bab（Spine/Animation 埋点刷新）、29a95813ae 与 e870baa15c（Spine 内存统计、按 Animation 分割资产）、c16c646d4f 与 4a0cc71e6a（FrameStats、endofframe 回调、Windows 补 frame 统计）、a521c29a82（多线程渲染 WaitForPresentAfterDraw）、53d0b08e2f（Resources.IsAsyncLoadingOrQueued）。=> 能力主体在引擎 URO/animSkip/animcull + ACL/Spine/FrameStats，Client_proj 分支用于承接与验收。

1. 测试范围
A. 引擎侧：URO 动画分帧更新策略（Animator 降频/隔帧、按 LOD/可见性/距离分帧、skip/cull 开关与回退）；动画正确性（ACL 压缩解压、Editor 曲线同步、AnimationWindow 实时对齐）；帧统计与埋点（FrameStats 的 DrawCall/Mesh/Shader/顶点/三角面、endofframe、Spine/Animation 埋点、perf_jank_cli frame_features）；并发时序（WaitForPresentAfterDraw、异步加载期间动画更新）。
B. 工程侧（分支 OSDev_Animation_20261201）：后续提交中的 Animator/Animation 参数、URO 策略配置、LOD/裁剪配置、ACL 导出标记、Spine 资产分割、PerfTools 接入；AC40 等 Art_Prefabs/Prefabs_Scenes 下 Anim_*.prefab、NPC/棋盘/大厅/局外/局内角色动画；平台覆盖 Windows Editor、Windows Player、Android IL2CPP Dev/NonDev、低端机档位。
C. 排除/待确认：分支尚无代码提交，具体文件、开关名、API 未核实；OSHotReload、WebDev、聊天/亲密度等无关 story 改动只做冒烟，不纳入分帧主验。

2. 测试步骤（可执行）
S0 基线固化：以 OS_Daily:861355 / r861356 为基线，记录引擎 git HEAD 与 Client_proj revision；同场景、同机型、同画质档位分别采集「关闭分帧」与「开启分帧」两组数据。
S1 改动落地核对：待分支产生提交后逐条执行 svn log -v / svn diff -c <rev>，筛 Animator/URO/ACL/Spine/FrameStats/PerfTools/分帧 关键字并更新范围清单；若无提交，按「引擎能力预研 + 分支接入验收」执行。
S2 功能开关验证：Editor 与 Player 分别切换 URO/分帧开/关、更新间隔（每 2/3/4 帧）、可见/不可见、镜头内/外、近/远 LOD，确认按策略跳帧且状态机不丢事件，策略可即时切换与回退。
S3 动画正确性：播放 idle/走/跑/技能/受击/死亡/过渡融合/根运动/IK/事件帧/动画层；对比开关前后骨骼姿态、位移、特效音效事件帧；用 AnimationWindow 时间指针与运行时对齐（3f073adf7f）核对；对 ACL clip 做 editor->runtime 曲线同步（b887d42b60）与解压一致性检查。
S4 性能采集：用 FrameStats / PerfTools / perf_jank_cli frame_features 采集每帧 Animator.Update 耗时、DrawCall、Mesh、Shader、顶点/三角面、jank/帧率；对比主线程耗时下降与帧时间平稳性；验证 endofframe 回调与 WaitForPresentAfterDraw 不引入额外等待。
S5 资源与异步：在 Resources.IsAsyncLoadingOrQueued 为真（异步加载/热更/OSHotReload）期间反复进出场景、加载卸载 Anim_*.prefab 与 Spine 按 Animation 分割资产，检查不卡死、不空姿态、无泄漏。
S6 平台矩阵：Windows Editor、Windows Player、Android IL2CPP Dev/NonDev、低端机档位（粒子分帧裁剪、最大粒子数 1）各跑 S2-S5 一轮。
S7 A/B 回归：用 OS_Daily 基线包跑同一矩阵，输出差异报告。

3. 验证指标
- 功能正确性：状态机、过渡、根运动、IK、Animation Event、Spine 事件与基线 100% 一致；无丢事件、无姿态跳变、无 T-pose/空骨骼；AnimationWindow 时间指针与运行时偏差 ≤ 1 帧；ACL clip editor/runtime 曲线一致、euler 曲线无缺失。
- 分帧行为：目标 Animator 更新频率符合配置（每 N 帧一次），镜头外/低 LOD 走 skip/cull，镜头内/高 LOD 不误跳帧。
- 性能收益：主线程 Animation/Animator.Update 平均与 P95 耗时下降（建议目标 ≥ 20%~30%，阈值用 S0 基线校准）；平均帧率不下降、P95/P99 帧时间不劣化、jank 次数不增加；FrameStats 的 DrawCall/三角面/顶点数偏差 ≤ 5% 或可解释。
- 稳定性：连续 30 分钟 + 100 次场景进出/异步加载无 Crash、无 ANR、Spine/Animation 内存统计无持续增长；Windows 与 mobile frame 统计口径一致（c16c646d4f）。
- 兼容性：Dev/NonDev、IL2CPP、多线程渲染、ACL 压缩/非压缩、Spine/普通 Animation 资产均通过。

4. 回归场景
- 分帧核心：URO 二期策略（story 117273814 / 116439987）、animSkip、animcull、低端机粒子分帧裁剪（2a226e5b9d）的开关组合与档位切换。
- ACL/曲线：b887d42b60、a6b18c1a5f、162bd48ac8、3f073adf7f、1d62ea5da3（曲线编辑器 Crash）、599b7c15e0。
- Spine：29a95813ae / e870baa15c 按 Animation 分割资产、c6ec957d41 spine 内存优化、49bfea7bab 埋点刷新、d3df337d0e spine 内存统计接口。
- 帧统计/渲染：4a0cc71e6a、c16c646d4f、a521c29a82、53d0b08e2f、frame_features.py 与 test_frame_features.py（svnlog 3490/3495）。
- 工程资源：AC40 的 Anim_OS_AC40_Xitai_01/03、Denglong、Fish_03、Ruchang、Toutie_01d、Win、Anim_OSG_NPC_AC40_01/02/02a/04_Lod 等 prefab（2384-2421 行）；棋盘/大厅/局外/局内角色与 NPC LOD 动画。
- 牵连冒烟：OSHotReload（3333-3341、2742）、KeyboardAndMouseMiddleware.cs（2161）、WebDev/热更、多线程渲染与触控延迟（785d9a6fa7 / 9f53d8cf1d）。
- 分支管理：OSDev_Animation_20261201 标记 Don't Merge This 且 --story=858558837，回归需确认合入 OS_Daily 前不误合、合入后 r861356 之后提交完整带入。

5. 未覆盖 / 需补充（不编造）
- 未读取引擎源码文件级实现：URO/Animator 更新调度、animSkip/animcull 具体文件与开关名未核实；`git grep -l -i 分帧 -- Modules Runtime Editor` 无命中，导致同条命令后续的 Client_proj `findstr /s /i /m /c:分帧 ...*.cs` 与 docs 检索未执行。
- 未取得分支 r861356 之后任何 diff（--stop-on-copy 仅创建记录），具体开关、配置表、脚本路径、验收阈值需待分支提交后补测。
- svn log 仅 -l 200 且含 trunk/OS_Daily 历史；更早提交、需求单 858558837 内容、TAPD 验收标准未拉取。
- 未实际运行 Unity/PerfTools，上述性能阈值为建议值，须用 S0 基线数据校准。

[工具轨迹]
step 1: run_command({'command': 'cd /d E:\\OSGame\\Client_proj && svn info && dir /b && svn log -l 200 -v > I:\\OSGame\\hytree\\workspace\\svnlog.txt 2>&1 && findstr /n /i /c:"anim" /c:"分帧" /c:"frame" /c:"动画" I:\\OSGame\\hytree\\workspace\\svnlog.txt'}) → exit=0
Path: .
Working Copy Root Path: E:\OSGame\Client_proj
Working Copy Compatible With Version: 1.8
Working Copy Format: 31
Working Copy Store Pristine: yes

step 2: run_command({'command': 'cd /d I:\\OSGame\\hytree\\workspace && findstr /n /i /c:"分帧" /c:"frame" /c:"anim" /c:"story" svnlog.txt | findstr /v /i /c:"prefab" /c:".meta" /c:"Art_" > hits.txt && type hits.txt && echo ===HEAD=== && for /f "tokens=1,* delims=:" %a in (\'findstr /n "^" svnlog.txt\') do @if %a LEQ 100 echo %b'}) → exit=0
4:   A /branches/OSDev_Animation_20261201 (from /branches/OS_Daily:861355)
6:## Don't Merge This!!! ## create branch OSDev_Animation_20261201 --story=858
step 3: run_command({'command': 'cd /d I:\\OSGame\\hytree\\workspace && for /f "tokens=1,* delims=:" %a in (\'findstr /n "^" svnlog.txt\') do @if %a LEQ 160 echo %b'}) → exit=0
------------------------------------------------------------------------
r861356 | osgameAuto | 2026-12-01 16:34:28 +0800 (Tue, 01 Dec 2026) | 1 line
Cha
step 4: run_command({'command': 'cd /d I:\\OSGame\\hytree\\workspace && findstr /n /i /c:"分帧" /c:"帧" /c:"animator" /c:"animation" /c:"frame" /c:"骨骼" svnlog.txt | findstr /v /i /c:"prefab" /c:".meta" /c:"Art_" > kw.txt && type kw.txt && echo ===ENGINE=== && cd /d E:\\OSGame\\unity-engine-source && dir /b'}) → exit=0
4:   A /branches/OSDev_Animation_20261201 (from /branches/OS_Daily:861355)
6:## Don't Merge This!!! ## create branch OSDev_Animation_20261201 --story=858
step 5: run_command({'command': 'cd /d E:\\OSGame\\Client_proj && svn log -l 60 -v --stop-on-copy > I:\\OSGame\\hytree\\workspace\\branchlog.txt 2>&1 && type I:\\OSGame\\hytree\\workspace\\branchlog.txt && echo ===ENGINE_GIT=== && cd /d E:\\OSGame\\unity-engine-source && git log --oneline -40'}) → exit=0
------------------------------------------------------------------------
r861356 | osgameAuto | 2026-12-01 16:34:28 +0800 (Tue, 01 Dec 2026) | 1 line
Cha
step 6: run_command({'command': 'cd /d E:\\OSGame\\unity-engine-source && echo ===GITLOG_FENZHEN=== && git log --oneline -i --grep="分帧" -30 && echo ===GITLOG_ANIM=== && git log --oneline -i --grep="anim" -40 && echo ===GITGREP_FENZHEN=== && git grep -l -i "分帧" -- Modules Runtime Editor | findstr /n "^" && echo ===CLIENT_CS=== && findstr /s /i /m /c:"分帧" "E:\\OSGame\\Client_proj\\Program\\GameScripts\\Assets\\Scripts\\*.cs" && echo ===CLIENT_DOCS=== && findstr /s /i /m /c:"分帧" "E:\\OSGame\\Client_proj\\docs\\*.*"'}) → exit=1
===GITLOG_FENZHEN=== 
ed6ef2d97b Merge branch 'dev_zexilu-mergefix1115' into 'sgame_unity_dev' (merge request !769)
2a226e5b9d 针对低端机的优化：粒子分帧裁剪优化，镜头外分帧，最大
[收尾] 工具轮数用尽，基于已有信息综合