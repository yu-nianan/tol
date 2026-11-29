"""T-19 重启恢复：会话状态 / 报告 / 告警都在库里，换一个引擎实例还能接着用。

守三件事：
1. 报告（含 timeline / kb_version）在"新进程"里仍能生成；
2. 单条告警与列表在重启后仍查得到、仍能确认；
3. 统计数（sessions / messages / alerts）来自库，不是内存。
"""

from __future__ import annotations

from pathlib import Path

from app.core.config import KB_DIR
from app.pipelines.decision.engine import DetectionEngine
from app.pipelines.knowledge.store import KnowledgeBase
from app.pipelines.memory import MemoryStore
from app.schemas import AlertStatus

SCAM = (
    "我是市局经侦支队的，你的银行卡涉嫌洗钱，现在需要你配合资金审查，"
    "不要告诉任何人，把存款转到安全账户。"
)
TAIL = "不要告诉任何人，把钱转到安全账户"


def _engine(db_path: Path) -> DetectionEngine:
    return DetectionEngine(KnowledgeBase(KB_DIR), store=MemoryStore(db_path))


def test_report_and_alerts_survive_restart(tmp_path: Path) -> None:
    db = tmp_path / "app.db"
    first = _engine(db)
    alert, _decision, _latency = first.detect_text(SCAM, session_id="restart-1", role="elder", turn=1)
    first.detect_text(TAIL, session_id="restart-1", role="elder", turn=2)
    assert alert is not None

    second = _engine(db)
    assert not second.sessions, "新实例的内存应是空的，数据只能来自库"

    report = second.build_report("restart-1")
    assert report.turns == 2
    assert [row.turn for row in report.timeline] == [1, 2]
    assert report.kb_version == second.kb.kb_version
    assert report.evidence_chain
    assert all(item["speaker"] for item in report.evidence_chain)

    stored = second.get_alert(alert.id)
    assert stored is not None and stored.level == alert.level
    assert alert.id in {item.id for item in second.list_alerts(session_id="restart-1")}

    acked = second.ack_alert(alert.id, "ack", "已电话联系")
    assert acked.status is AlertStatus.ACKED

    third = _engine(db)
    reloaded = third.get_alert(alert.id)
    assert reloaded is not None and reloaded.status is AlertStatus.ACKED


def test_context_and_stage_survive_restart(tmp_path: Path) -> None:
    db = tmp_path / "app.db"
    first = _engine(db)
    first.detect_text(SCAM, session_id="restart-2", role="normal", turn=1)
    stage = first.sessions["restart-2"].stage_index
    assert stage >= 1

    second = _engine(db)
    _alert, decision, _latency = second.detect_text(
        "不要告诉任何人", session_id="restart-2", role="normal", turn=2
    )

    assert decision.stage_index >= stage
    assert "安全账户" in second.store.recent_summary("restart-2")


def test_stats_count_from_storage(tmp_path: Path) -> None:
    engine = _engine(tmp_path / "app.db")
    engine.detect_text(SCAM, session_id="restart-3", role="elder", turn=1)

    stats = engine.stats()

    assert stats["sessions"] >= 1
    assert stats["messages"] >= 1
    assert stats["alerts"] >= 1
    assert stats["open_alerts"] >= 1


def test_notifications_survive_restart(tmp_path: Path) -> None:
    """通知记录也要落盘：重启后报告"五、通知记录"不能凭空消失。"""
    db = tmp_path / "app.db"
    first = _engine(db)
    first.detect_text(SCAM, session_id="restart-4", role="elder", turn=1)
    assert first.sessions["restart-4"].notifications, "首轮告警应产生一条通知记录（未配通道时为 skipped）"

    second = _engine(db)
    report = second.build_report("restart-4")

    assert any(item.get("event") == "notify" for item in report.notifications)
