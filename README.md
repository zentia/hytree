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

## 运行

```bash
cd I:/OSGame/hytree
python main.py
```

仅依赖 Python 标准库，无第三方包。

## 三个占位点已由大模型接管

| 占位点 | 方法 | 大模型做什么 |
|--------|------|-------------|
| 共性抽取 | `Abstractor.abstract` | 归纳目标同属的高层共性、抽共同特征 |
| 重排策略 | `Tree.rebalance` | 判断每个目标该归到哪个子模型（重心） |
| 吸附裁决 | `Tree.attach` | 被吸附方判断是否接纳（兼容性） |

这三个点不再硬编码关键词，而是调用混元 `hy4` 做归纳——正是"父模型的抽象能力 = 大模型归纳"的落点。

## 下一步

1. 引入"需求者/验收方"两端：目标由需求者发起，结果由发起方验收。
2. 让节点真正"执行"（目前只有目标数据结构，没有执行体）。
3. 让父的抽象产出真正"反哺"子模型（把 `clearer_goals` 写回子模型目标）。
