"""HTTP 层契约：前端、冒烟脚本、评测脚本都只认这里的字段。"""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator

from app.schemas.alert import Alert, Decision
from app.schemas.report import Report


class DetectTextRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=4000, description="用户输入的文本")
    session_id: str = Field("default", min_length=1, max_length=64)
    role: str = Field("normal", description="normal / elder / child / student / finance")
    # T-18：调用方知道"这是对话的第几条、谁说的"，就原样告诉后端；
    # 不传时后端按自己的检测次序编号（旧客户端行为不变）
    turn: int = Field(0, ge=0, le=100_000, description="对话里的第几条消息（1-based）；0=由后端编号")
    speaker: str = Field("them", description="them / me / system")

    @field_validator("text")
    @classmethod
    def _text_not_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("文本不能为空或全为空白字符")
        return stripped

    @field_validator("role")
    @classmethod
    def _role_allowed(cls, value: str) -> str:
        allowed = {"normal", "elder", "child", "student", "finance"}
        if value not in allowed:
            raise ValueError(f"role 必须是 {sorted(allowed)} 之一")
        return value

    @field_validator("speaker")
    @classmethod
    def _speaker_allowed(cls, value: str) -> str:
        allowed = {"them", "me", "system"}
        if value not in allowed:
            raise ValueError(f"speaker 必须是 {sorted(allowed)} 之一")
        return value


class DetectResponse(BaseModel):
    session_id: str
    decision: Decision
    alert: Alert | None = None
    latency_ms: float = 0.0


class AckRequest(BaseModel):
    action: str = Field("ack", description="ack / dismiss / confirm_false_positive")
    note: str = Field("", max_length=200)


class HealthResponse(BaseModel):
    status: str = "ok"
    version: str = "0.1.0"
    kb_scripts: int = 0
    kb_cases: int = 0
    # T-18：知识库版本（来自 cases.json 的 version，入库后 patch+1）
    kb_version: str = ""
    llm_enabled: bool = False
    asr_enabled: bool = False
    ocr_enabled: bool = False


class AlertListResponse(BaseModel):
    """告警列表（T-18）：刷新页面也能拿回当前会话的告警。"""

    count: int = 0
    items: list[Alert] = Field(default_factory=list)


class ReportResponse(BaseModel):
    report: Report


class ErrorResponse(BaseModel):
    code: str
    message: str
