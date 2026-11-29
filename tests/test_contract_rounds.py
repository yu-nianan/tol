"""T-18 契约补洞：证据带轮次/说话人、报告带逐轮快照、告警可列表、知识库版本可追溯。

这些用例守的是"数字从后端来，不是前端猜/记"：
1. Evidence.turn / speaker 由调用方给，后端原样盖章；
2. Report.timeline 每轮一行，分数与当时判定一致；
3. GET /alerts 能按会话/等级/状态过滤（刷新不用靠前端小本子）；
4. /health 与告警/报告都带 kb_version，结论可追溯到案例库版本。
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)

SCAM = (
    "我是市局经侦支队的，你的银行卡涉嫌洗钱，现在需要你配合资金审查，"
    "不要告诉任何人，把存款转到安全账户。"
)
SCAM_TAIL = "不要告诉任何人，把钱转到安全账户"
NORMAL = "明天下午三点在图书馆三楼讨论，记得带笔记本和充电器。"


def _detect(text: str, session_id: str, **extra: object):
    payload = {"text": text, "session_id": session_id, "role": "normal"}
    payload.update(extra)
    return client.post("/api/v1/detect/text", json=payload)


def test_evidence_carries_turn_and_speaker() -> None:
    resp = _detect(SCAM, "t18-ev-1", turn=3, speaker="them")
    assert resp.status_code == 200
    evidence = resp.json()["decision"]["evidence"]
    assert evidence

    them = [item for item in evidence if item["speaker"] == "them"]
    assert them, "规则/案例证据必须能标出是对方说的"
    assert all(item["turn"] == 3 for item in them)

    # 会话上下文摘要不是某一方说的话 → system
    context = [item for item in evidence if item["code"] == "session_context"]
    assert context and context[0]["speaker"] == "system"
    assert context[0]["turn"] == 3


def test_turn_defaults_to_detection_order() -> None:
    first = _detect(SCAM, "t18-ev-2").json()["decision"]["evidence"]
    assert first and all(item["turn"] == 1 for item in first)

    second = _detect(SCAM_TAIL, "t18-ev-2").json()["decision"]["evidence"]
    turns = {item["turn"] for item in second}
    # 本轮新证据 = 2；上一轮累积的历史证据保留 turn=1
    assert 2 in turns and 1 in turns


def test_speaker_me_is_recorded_without_frontend_matching() -> None:
    resp = _detect(SCAM, "t18-ev-3", turn=2, speaker="me")
    evidence = resp.json()["decision"]["evidence"]
    assert evidence
    spoken = [item for item in evidence if item["code"] != "session_context"]
    assert spoken and all(item["speaker"] == "me" for item in spoken)
    assert all(item["turn"] == 2 for item in spoken)


def test_unknown_speaker_is_rejected() -> None:
    assert _detect(NORMAL, "t18-bad-speaker", speaker="hacker").status_code == 422



def test_report_timeline_matches_each_round() -> None:
    session_id = "t18-report-1"
    scores: list[float] = []
    for index, text in enumerate((SCAM, SCAM_TAIL, SCAM_TAIL), start=1):
        resp = _detect(text, session_id, turn=index)
        scores.append(resp.json()["decision"]["score"])

    health = client.get("/health").json()
    report = client.get(f"/api/v1/report/{session_id}").json()["report"]

    timeline = report["timeline"]
    assert [row["turn"] for row in timeline] == [1, 2, 3]
    assert [row["score"] for row in timeline] == scores
    assert all(0 <= row["level"] <= 3 for row in timeline)
    assert report["turns"] == 3
    assert report["kb_version"] == health["kb_version"]

    # 证据链也带轮次与说话人，报告不用再去原文里找
    assert report["evidence_chain"]
    assert all("turn" in item and "speaker" in item for item in report["evidence_chain"])


def test_alert_list_filters_by_session_level_and_limit() -> None:
    session_a = "t18-alert-a"
    session_b = "t18-alert-b"
    _detect(SCAM, session_a)
    _detect(NORMAL, session_b)

    health_version = client.get("/health").json()["kb_version"]
    listed = client.get(f"/api/v1/alerts?session_id={session_a}").json()
    assert listed["count"] >= 1
    assert all(item["session_id"] == session_a for item in listed["items"])
    assert all(item["kb_version"] == health_version for item in listed["items"])

    assert client.get(f"/api/v1/alerts?session_id={session_b}").json()["count"] == 0
    assert len(client.get(f"/api/v1/alerts?session_id={session_a}&limit=1").json()["items"]) == 1

    high = client.get(f"/api/v1/alerts?session_id={session_a}&level_min=3").json()["items"]
    assert high and all(item["level"] >= 3 for item in high)

    # 参数越界交给 FastAPI 拒掉，不静默截断
    assert client.get("/api/v1/alerts?level_min=9").status_code == 422


def test_alert_status_filter_after_ack() -> None:
    session_id = "t18-alert-ack"
    alert = _detect(SCAM, session_id).json()["alert"]
    assert alert is not None

    acked = client.post(f"/api/v1/alerts/{alert['id']}/ack", json={"action": "ack"})
    assert acked.status_code == 200

    items = client.get(f"/api/v1/alerts?session_id={session_id}&status=acked").json()["items"]
    assert [item["id"] for item in items] == [alert["id"]]
    still_open = client.get(f"/api/v1/alerts?session_id={session_id}&status=open").json()["items"]
    assert still_open == []


def test_kb_version_bumps_on_ingest_and_duplicate_does_not() -> None:
    """入库一次 patch+1；重复入库不再涨（FR-4.1 的"打版本号"落到运行期）。"""
    before = client.get("/health").json()["kb_version"]
    payload = {
        "id": "C918",
        "script_id": "S01",
        "title": "T18 版本号测试",
        "text": "我是公安，请把钱转到安全账户接受资金审查",
        "level": "L3",
    }
    assert client.post("/api/v1/kb/cases", json=payload).json()["added"] is True
    after = client.get("/health").json()["kb_version"]
    assert after != before

    assert client.post("/api/v1/kb/cases", json=payload).json()["added"] is False
    assert client.get("/health").json()["kb_version"] == after


def test_rounds_are_capped_to_max() -> None:
    from app.core.config import KB_DIR
    from app.pipelines.decision.engine import MAX_ROUNDS, DetectionEngine
    from app.pipelines.knowledge.store import KnowledgeBase

    engine = DetectionEngine(KnowledgeBase(KB_DIR))
    for index in range(MAX_ROUNDS + 3):
        engine.detect_text(SCAM_TAIL, session_id="t18-cap", turn=index + 1)

    assert len(engine.sessions["t18-cap"].rounds) == MAX_ROUNDS
    assert engine.sessions["t18-cap"].rounds[-1]["turn"] == MAX_ROUNDS + 3


def test_cases_json_declares_version() -> None:
    path = Path(__file__).resolve().parents[1] / "app" / "kb" / "cases.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["version"]
    assert client.get("/health").json()["kb_version"]
