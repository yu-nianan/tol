"""会话记忆：对外仍叫 MemoryStore，内部是 storage.Storage 的薄适配器。

T-19 起，**SQL 只出现在 `app/pipelines/storage.py` 一处**；本模块只保留 T-09 定下的
方法签名（record_turn / recent_summary / context_evidence / record_alert / record_ack /
recent_alerts / alert_count / turn_count），让 engine、profile、cooldown 一行都不用改。

数据落在 `data/app.db`（可用 `APP_DB_PATH` 覆盖；`RESET_DB=1` 启动时清空）。
相比 T-09 的旧实现，多了"会话状态可回读"：`save_session` / `load_session`。
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

from app.core.config import DATA_DIR
from app.pipelines.storage import SessionRecord, Storage
from app.schemas import Alert, AlertStatus, Evidence, Level, Modality, SourceKind

DEFAULT_DB_NAME = "app.db"
SUMMARY_TURNS = 5
SUMMARY_MAX_CHARS = 200


class MemoryStore:
    """三张表的轻量封装：写会话、取最近摘要、记告警、查冷却窗口，以及会话状态回读。"""

    def __init__(self, db_path: str | Path | None = None) -> None:
        # 显式传路径优先；否则先看 APP_DB_PATH（测试隔离靠它），最后才落默认库
        env_path = os.getenv("APP_DB_PATH", "").strip()
        if db_path is not None:
            self.db_path = Path(db_path)
        elif env_path:
            self.db_path = Path(env_path)
        else:
            self.db_path = DATA_DIR / DEFAULT_DB_NAME
        self.db = Storage(path=self.db_path)

    # Storage 每次调用自开连接，旧代码里的 close/with 仍可用（只是无事可做）
    def close(self) -> None:
        return None

    def __enter__(self) -> MemoryStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # ---------- 会话 / 消息 ----------
    def record_turn(
        self,
        session_id: str,
        text: str,
        role: str = "normal",
        *,
        created_at: str | None = None,
    ) -> int:
        """记一轮对话；会话不存在就建，角色与更新时间跟着最新一轮走。"""
        self.db.ensure_session(session_id, role, created_at=created_at)
        self.db.append_message(session_id, text=text, role=role, created_at=created_at)
        return self.db.count_messages(session_id)

    def recent_messages(self, session_id: str, limit: int = SUMMARY_TURNS) -> list[dict[str, object]]:
        return self.db.recent_messages(session_id, limit)

    def recent_summary(self, session_id: str, max_chars: int = SUMMARY_MAX_CHARS) -> str:
        """最近 5 轮的摘要，硬上限 max_chars（默认 200 字），超出补省略号。"""
        rows = self.recent_messages(session_id, SUMMARY_TURNS)
        parts = [_clip(str(row["text"]), 60) for row in rows if str(row["text"]).strip()]
        if not parts:
            return ""
        summary = "；".join(parts)
        if len(summary) > max_chars:
            summary = summary[: max_chars - 1] + "…"
        return summary

    def context_evidence(self, session_id: str) -> Evidence | None:
        """把摘要包装成 Evidence(kind=CONTEXT)，交给打分器当会话上下文证据。"""
        rows = self.recent_messages(session_id, SUMMARY_TURNS)
        summary = self.recent_summary(session_id)
        if not summary:
            return None
        return Evidence(
            code="session_context",
            label="会话上下文摘要",
            category="other",
            text=summary,
            weight=0.3,
            confidence=0.6,
            modality=Modality.TEXT,
            kind=SourceKind.CONTEXT,
            meta={"session_id": session_id, "turns": len(rows)},
        )

    def turn_count(self, session_id: str) -> int:
        return self.db.count_messages(session_id)

    # ---------- 会话状态（T-19：重启可回读） ----------
    def save_session(self, state: object, *, kb_version: str = "") -> None:
        """把 engine.SessionState 的整体状态落库（字段名与 SessionState 一致）。"""
        self.db.save_session(
            str(state.session_id),
            role=str(getattr(state, "role", "normal")),
            turns=int(getattr(state, "turns", 0)),
            texts=list(getattr(state, "texts", [])),
            evidence=[item.model_dump() for item in getattr(state, "evidence", [])],
            notifications=list(getattr(state, "notifications", [])),
            last_decision=_decision_dump(getattr(state, "last_decision", None)),
            stage_index=int(getattr(state, "stage_index", 0)),
            rounds=list(getattr(state, "rounds", [])),
            kb_version=kb_version,
        )

    def load_session(self, session_id: str) -> SessionRecord | None:
        return self.db.load_session(session_id)

    # ---------- 告警 ----------
    def record_alert(self, alert: Alert, *, created_at: str | None = None) -> None:
        if created_at:
            alert.created_at = created_at
        self.db.save_alert(alert)

    def save_alert(self, alert: Alert) -> None:
        self.db.save_alert(alert)

    def get_alert(self, alert_id: str) -> Alert | None:
        return self.db.get_alert(alert_id)

    def list_alerts(
        self,
        *,
        session_id: str | None = None,
        level_min: int = 0,
        status: AlertStatus | None = None,
        limit: int = 20,
    ) -> list[Alert]:
        return self.db.list_alerts(
            session_id=session_id, level_min=level_min, status=status, limit=limit
        )

    def record_ack(self, alert_id: str, status: str = "acked", *, now: str | None = None) -> bool:
        """人工处置回写；返回是否真的更新到一行。"""
        target = AlertStatus.DISMISSED if status == "dismissed" else AlertStatus.ACKED
        return self.db.update_alert_status(alert_id, target, acked_at=now) is not None

    def mark_acked(self, alert_id: str, status: str = "acked", note: str = "") -> Alert | None:
        """处置回写（带备注）：返回更新后的告警，找不到返回 None。"""
        target = AlertStatus.DISMISSED if status == "dismissed" else AlertStatus.ACKED
        return self.db.update_alert_status(alert_id, target, note)

    def recent_alerts(
        self,
        session_id: str,
        *,
        min_level: Level = Level.L0,
        window_minutes: int = 30,
        now: datetime | None = None,
    ) -> list[dict[str, object]]:
        return self.db.recent_alerts(
            session_id,
            min_level=int(min_level),
            window_minutes=window_minutes,
            now=now,
        )

    def alert_count(
        self,
        *,
        role: str | None = None,
        session_id: str | None = None,
        days: int = 30,
        now: datetime | None = None,
    ) -> int:
        """历史告警次数（画像用）：按角色或会话过滤，默认看最近 30 天。"""
        return self.db.alert_count(role=role, session_id=session_id, days=days, now=now)

    def stats(self) -> dict[str, int]:
        return self.db.stats()


def _decision_dump(decision: object) -> dict[str, object] | None:
    if decision is None:
        return None
    dump = getattr(decision, "model_dump", None)
    return dump() if callable(dump) else None


def _clip(text: str, limit: int) -> str:
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1] + "…"
