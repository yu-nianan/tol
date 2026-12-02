"""分级与决策：阈值、画像偏移、无证据封顶，都集中在这里。

改阈值只改这一处 —— 测试与文档都以本文件为准。
"""

from __future__ import annotations

from enum import Enum, IntEnum

from pydantic import BaseModel, Field

from app.schemas.evidence import Evidence


class Level(IntEnum):
    L0 = 0  # 只记录
    L1 = 1  # 提醒
    L2 = 2  # 警告
    L3 = 3  # 紧急（通知监护人）

    @property
    def label(self) -> str:
        return {
            Level.L0: "L0 仅记录",
            Level.L1: "L1 提醒",
            Level.L2: "L2 警告",
            Level.L3: "L3 紧急",
        }[self]


# 分数 ≥ 阈值即进入该级；从高到低匹配
LEVEL_THRESHOLD: tuple[tuple[float, Level], ...] = (
    (85.0, Level.L3),
    (60.0, Level.L2),
    (35.0, Level.L1),
)

# 同一分数，不同人群的实际风险不同 —— 用偏移表达，而不是写死四套阈值
ROLE_BIAS: dict[str, float] = {
    "elder": 8.0,
    "child": 10.0,
    "student": 5.0,
    "finance": -3.0,
    "normal": 0.0,
}

# 没有剧本/案例证据支撑时，分数不允许越过此线（压幻觉）
CAP_WITHOUT_EVIDENCE = 60.0


def level_for(score: float) -> Level:
    for threshold, level in LEVEL_THRESHOLD:
        if score >= threshold:
            return level
    return Level.L0


class ScriptHit(BaseModel):
    """命中的诈骗剧本与所处阶段 —— 报告和答辩里最常用的一句解释。"""

    script_id: str
    name: str
    stage_name: str
    stage_label: str
    stage_weight: float = Field(..., ge=0.0, le=1.0)
    risk_base: int = 90
    advice: list[str] = Field(default_factory=list)
    matched_signals: list[str] = Field(default_factory=list)

    @property
    def stage_score(self) -> float:
        return round(self.stage_weight, 3)


class Decision(BaseModel):
    score: float = Field(..., ge=0.0, le=100.0)
    level: Level
    script: ScriptHit | None = None
    evidence: list[Evidence] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    cap_applied: bool = False
    # M13 Agent 编排（ADR-0013）：本轮是否有工具降级、降级了哪些工具。
    # degraded=True 表示"这轮少了一些证据"，前端必须如实提示，不许显示成一切正常。
    degraded: bool = False
    degraded_tools: list[str] = Field(default_factory=list)
    # 降级时触发了"分数只升不降"保底：本轮分数被抬回上一轮的水平
    score_floor_applied: bool = False
    need_human: bool = False
    # 阶段序号 0=未命中剧本，1..4=接触/立威/隔离/诱导转账（T-07）
    stage_index: int = Field(0, ge=0, le=4)
    # 本次判定引用的历史案例 id（T-08）；无引用时为空
    cited_case_ids: list[str] = Field(default_factory=list)
    # 各维度得分率（0..1，键为 stage/entity/pressure/cross/channel/profile）。
    # 缺失的维度不出现（与 scoring 的归一化口径一致）；前端「维度得分率」面板据此渲染，
    # 权重口径只在 scoring.py 一处，不在前端复制，避免两端漂移（ADR-0006）。
    dims: dict[str, float] = Field(default_factory=dict)
    # 各维度的权重（百分数，如 stage=30）。只有 scoring.py 能定这个值，
    # 这里只做转发，前端不许自己写权重常量（否则加减权会后端改了前端不跟）。
    dim_weights: dict[str, float] = Field(default_factory=dict)

    @property
    def level_label(self) -> str:
        return self.level.label


class AlertStatus(str, Enum):
    OPEN = "open"
    ACKED = "acked"
    DISMISSED = "dismissed"


class Alert(BaseModel):
    id: str
    session_id: str
    score: float
    level: Level
    script_name: str = ""
    created_at: str = ""
    status: AlertStatus = AlertStatus.OPEN
    actions: list[str] = Field(default_factory=list)
    # 产生这条告警时生效的知识库版本（T-18）：事后可追溯"当时是基于哪版案例库判的"
    kb_version: str = ""

    @property
    def level_label(self) -> str:
        return self.level.label
