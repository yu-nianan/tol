"""干预与报告：告警确认/忽略（人机协同）、会话报告（四个必填段落）。"""

from __future__ import annotations

from fastapi import APIRouter, Query

from app.core.errors import AppError
from app.pipelines.decision.engine import get_engine
from app.pipelines.notify.guardian import record_ack_in_session
from app.schemas import AckRequest, Alert, AlertListResponse, AlertStatus, ReportResponse

router = APIRouter(prefix="/api/v1", tags=["alerts"])


@router.get("/alerts", response_model=AlertListResponse, summary="告警列表（按会话/等级/状态过滤）")
def list_alerts(
    session_id: str | None = Query(None, max_length=64, description="只看某个会话"),
    level_min: int = Query(0, ge=0, le=3, description="最低等级（0–3）"),
    status: AlertStatus | None = Query(None, description="open / acked / dismissed"),
    limit: int = Query(20, ge=1, le=200),
) -> AlertListResponse:
    """返回后端真实存下来的告警（新的在前）。

    T-18 之前只有 `GET /alerts/{id}`，列表是前端自己攒的，刷新即丢；
    这里补上"列出来"这条路，页面/脚本都能直接读。
    """
    engine = get_engine()
    items = engine.list_alerts(
        session_id=session_id,
        level_min=level_min,
        status=status,
        limit=limit,
    )
    return AlertListResponse(count=len(items), items=items)


@router.get("/alerts/{alert_id}", response_model=Alert, summary="查询告警")
def get_alert(alert_id: str) -> Alert:
    engine = get_engine()
    alert = engine.alerts.get(alert_id)
    if alert is None:
        raise AppError("告警不存在", code="alert_not_found", status=404)
    return alert


@router.post("/alerts/{alert_id}/ack", response_model=Alert, summary="确认/忽略告警")
def ack_alert(alert_id: str, payload: AckRequest) -> Alert:
    engine = get_engine()
    try:
        alert = engine.ack_alert(alert_id, payload.action, payload.note)
    except KeyError as exc:
        raise AppError("告警不存在", code="alert_not_found", status=404) from exc
    # 人工处置结论回写会话，报告"通知记录"一节里能看到谁在什么时候怎么处理的
    state = engine.sessions.get(alert.session_id)
    if state is not None:
        record_ack_in_session(state, alert, payload.action, payload.note)
    return alert


@router.get("/report/{session_id}", response_model=ReportResponse, summary="生成会话报告")
def get_report(session_id: str) -> ReportResponse:
    engine = get_engine()
    try:
        report = engine.build_report(session_id)
    except KeyError as exc:
        raise AppError("该会话还没有任何检测记录", code="session_not_found", status=404) from exc
    return ReportResponse(report=report)


@router.get("/stats", summary="运行概览")
def stats() -> dict[str, object]:
    return get_engine().stats()
