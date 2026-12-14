"""
dshtree 节点间协议 —— 模型树的"物理规则"层。

注意：本文件写死的是【机制】，不是【指标】。
机制 = 节点之间如何通信、如何生长、如何失效后重连。
指标 = 每个节点该抽什么共性、权重多少、树分几类 —— 这些【留给模型自主生长】，本文件不定义。

架构核心（对应《模型设计.md》）：
- 失真梯度：层级越高抽象越深、失真越多 → 越只能"调权"，不能"下命令"。
- 父不信任子：父即使知道子的全部信息，也不采信子的自我表述，必须自己重新抽象。
- 父无强制力：父的产出（抽象/归类/约束/权重）全是"建议"，采纳权在子手里。
- 断裂可存活：父丢失时，子能携带自己的子树重新吸附到别的父上；兼容性由被吸附方裁决。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional


# ---------------------------------------------------------------------------
# 权重档位 —— 父对子的"建议强度"。注意：三档都不是强制力，只是标注强度。
# ---------------------------------------------------------------------------
class AdviceLevel(Enum):
    FORBIDDEN = "forbidden"   # 一定不可以做（强烈标注，非强制）
    MUST_CORRECT = "must"     # 一定要正确（高权重建议）
    FUZZY = "fuzzy"           # 模糊地带（只给倾向，子自己判断）


# ---------------------------------------------------------------------------
# 目标 —— 由需求者发起，是整棵树生长的种子。
# ---------------------------------------------------------------------------
@dataclass
class Goal:
    id: str
    intent: str                 # 自然语言描述的目标
    scope: list[str] = field(default_factory=list)   # 边界（需求者给的硬边界）
    success_criteria: list[str] = field(default_factory=list)  # 可量化建议（由父提供，非硬性）
    origin: str = "requester"   # 谁发起的：requester / model / parent
    status: str = "pending"     # pending / executed / accepted / rejected（执行流程状态）
    achieved: str = ""          # 承载层达成判据："" / verified / unverified / failed
    achieved_by: str = ""       # 达成判据来源（可验证事实，不认模型自述）
    result: str = ""            # 子模型执行产出的结果
    clearer: str = ""           # 父模型反哺的"更明确目标表述"（建议，非强制）


# ---------------------------------------------------------------------------
# 抽象产出 —— 父模型对子模型的"建议"，全部是软性的。
# ---------------------------------------------------------------------------
@dataclass
class Abstraction:
    category: str                      # 归类（如 "bug排查"）
    commonalities: list[str] = field(default_factory=list)   # 抽出的共性
    advice: list[tuple[AdviceLevel, str]] = field(default_factory=list)  # (档位, 内容)
    clearer_goals: list[str] = field(default_factory=list)   # 反哺给子模型的更明确目标


# ---------------------------------------------------------------------------
# 节点 —— 父/子模型的统一载体。父和子的区别不在代码结构，在【能力角色】。
#   能力角色是运行时由"目标 + 数据"决定的，不是硬编码的。
# ---------------------------------------------------------------------------
class Node:
    def __init__(self, node_id: str, layer: int = 0):
        self.node_id = node_id
        self.layer = layer                  # 层级：0 = 叶子（离数据最近）
        self.goals: dict[str, Goal] = {}    # 本节点承接的目标
        self.data: dict[str, Any] = {}      # 本节点的私有数据（只叶子完整持有）
        self.parent: Optional["Node"] = None
        self.children: list["Node"] = []
        # 子模型的模型规格（hy4 / hy4-flash）。由父模型依据目标本质决定，
        # 是父模型唯一享有的决定权；None = 尚未被父模型指派。
        self.model: Optional[str] = None

    @property
    def rules(self) -> list[str]:
        """本节点的规范 id 列表（父节点也有）；存在 data["_rules"]，不新增表列。"""
        return self.data.get("_rules") or []

    @rules.setter
    def rules(self, value: list[str]):
        self.data["_rules"] = value

    @property
    def brief(self) -> str:
        """本节点的自定义规范/职责说明（自由文本，如项目目录、职责范围）。

        与 rules（全局规范目录的引用）不同：brief 是节点专属的、一段话的背景设定。
        """
        return self.data.get("_brief") or ""

    @brief.setter
    def brief(self, value: str):
        self.data["_brief"] = value

    # 失真度：随层级递增。层级越高，抽象越深，失真越大。
    # 叶子(0)失真≈0；每升一层，失真增加。这决定了它"下命令"的资格。
    @property
    def distortion(self) -> float:
        return float(self.layer)   # 简化：失真 = 层级。可替换为更精确的模型。

    def can_command(self) -> bool:
        """只有失真最少的层才有"下命令"资格；高层只能调权。"""
        return self.distortion == 0

    def __repr__(self) -> str:
        role = "leaf" if self.layer == 0 else f"parent(L{self.layer})"
        return f"<Node {self.node_id} {role} goals={len(self.goals)}>"
