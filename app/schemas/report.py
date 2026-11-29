"""报告：赛题里说"识别结论、证据链、防范建议、监护记录"，这里就四段。"""

from __future__ import annotations

from pydantic import BaseModel, Field


class ReportRound(BaseModel):
    """逐轮快照：报告曲线的数据来源。

    T-18 之前，曲线由前端边判边记，刷新即丢、深链要重判；
    现在每轮由后端落一行，报告直接读，不再二次计算。
    """

    turn: int = Field(1, ge=1, description="第几条对话消息（1-based）")
    score: float = Field(0.0, ge=0.0, le=100.0)
    level: int = Field(0, ge=0, le=3)
    stage_index: int = Field(0, ge=0, le=4)
    script_id: str = ""
    script_name: str = ""
    alert_id: str | None = None
    evidence_codes: list[str] = Field(default_factory=list)
    text_excerpt: str = Field("", description="本轮输入的脱敏片段（≤60 字）")


class Report(BaseModel):
    session_id: str
    generated_at: str
    risk_summary: dict[str, object] = Field(default_factory=dict)
    evidence_chain: list[dict[str, object]] = Field(default_factory=list)
    script_match: dict[str, object] = Field(default_factory=dict)
    advice: list[str] = Field(default_factory=list)
    notifications: list[dict[str, object]] = Field(default_factory=list)
    turns: int = 0
    # 逐轮快照（T-18）：前端曲线直接用它，不再自己记账
    timeline: list[ReportRound] = Field(default_factory=list)
    # 生成这份报告时生效的知识库版本（T-18）：让结论可追溯到具体案例库版本
    kb_version: str = ""
    disclaimer: str = "本报告由原型系统自动生成，仅用于演练与教学，不构成法律意见。"

    def is_complete(self) -> bool:
        return all(
            [
                bool(self.risk_summary),
                bool(self.evidence_chain),
                bool(self.advice),
            ]
        )
