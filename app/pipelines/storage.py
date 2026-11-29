"""运行时库：会话 / 消息 / 告警的落库存取（SQLite 单文件，只用标准库）。

本模块是**唯一碰 SQL 的地方**（T-14 定，T-19 适配到当前契约）：

1. 表结构写在代码里，启动时 ``init_db()`` 幂等建表 + 补列；
2. 库文件不进 git，删掉 ``data/app.db`` 等于清空重放（``RESET_DB=1`` 也能一键重置）；
3. 内存只做热缓存，真相在库里——``engine._hydrate`` 在缓存缺失时回读；
4. 复杂字段（evidence / notifications / last_decision / rounds）存 JSON，
   改 Pydantic 模型不用改表；
5. ``schema_version`` 只增不减，加列靠 ``_migrate`` 里的显式分支。

与 T-14 版本的差异（适配 T-09 / T-18）：``messages`` 保留 ``role``、``sessions`` 增加
``stage_index / rounds / kb_version``、``alerts`` 增加 ``kb_version / acked_at``。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.core.config import DATA_DIR
from app.core.logging import get_logger
from app.schemas import Alert, AlertStatus, Level

log = get_logger(__name__)

# v2：sessions 加 stage_index/rounds/kb_version；messages 加 role；alerts 加 kb_version/acked_at
SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id    TEXT PRIMARY KEY,
    role          TEXT NOT NULL DEFAULT 'normal',
    turns         INTEGER NOT NULL DEFAULT 0,
    texts         TEXT NOT NULL DEFAULT '[]',
    evidence      TEXT NOT NULL DEFAULT '[]',
    notifications TEXT NOT NULL DEFAULT '[]',
    last_decision TEXT,
    stage_index   INTEGER NOT NULL DEFAULT 0,
    rounds        TEXT NOT NULL DEFAULT '[]',
    kb_version    TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role       TEXT NOT NULL DEFAULT 'normal',
    modality   TEXT NOT NULL DEFAULT 'text',
    text       TEXT NOT NULL DEFAULT '',
    level      INTEGER NOT NULL DEFAULT 0,
    score      REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, id);

CREATE TABLE IF NOT EXISTS alerts (
    id          TEXT PRIMARY KEY,
    session_id  TEXT NOT NULL,
    score       REAL NOT NULL,
    level       INTEGER NOT NULL,
    script_name TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'open',
    actions     TEXT NOT NULL DEFAULT '[]',
    kb_version  TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    acked_at    TEXT
);

CREATE INDEX IF NOT EXISTS idx_alerts_session ON alerts(session_id, created_at);
CREATE INDEX IF NOT EXISTS idx_alerts_created ON alerts(created_at);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# 旧库（T-14 的 v1 或更早）缺的列：启动时按需补，不删数据
_MIGRATIONS: dict[str, tuple[tuple[str, str], ...]] = {
    "sessions": (
        ("stage_index", "INTEGER NOT NULL DEFAULT 0"),
        ("rounds", "TEXT NOT NULL DEFAULT '[]'"),
        ("kb_version", "TEXT NOT NULL DEFAULT ''"),
    ),
    "messages": (("role", "TEXT NOT NULL DEFAULT 'normal'"),),
    "alerts": (
        ("actions", "TEXT NOT NULL DEFAULT '[]'"),
        ("kb_version", "TEXT NOT NULL DEFAULT ''"),
        ("acked_at", "TEXT"),
    ),
}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:  # 库被手工改坏时不要炸整个服务
        log.warning("存储内容不是合法 JSON，已按空值处理", extra={"raw_head": (raw or "")[:40]})
        return default


@dataclass
class SessionRecord:
    """一行的读模型：与 engine.SessionState 一一对应（T-18 之后多了 stage_index / rounds）。"""

    session_id: str
    role: str = "normal"
    turns: int = 0
    texts: list[str] = field(default_factory=list)
    evidence: list[dict[str, Any]] = field(default_factory=list)
    notifications: list[dict[str, Any]] = field(default_factory=list)
    last_decision: dict[str, Any] | None = None
    stage_index: int = 0
    rounds: list[dict[str, Any]] = field(default_factory=list)
    kb_version: str = ""
    created_at: str = ""
    updated_at: str = ""


class Storage:
    def __init__(self, path: str | Path | None = None, reset: bool = False) -> None:
        env_path = os.getenv("APP_DB_PATH", "").strip()
        self.path = Path(path or env_path or (DATA_DIR / "app.db"))
        self._lock = threading.Lock()
        self.init_db(reset=reset)

    # ---------- 建库 / 迁移 ----------
    def init_db(self, reset: bool = False) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if reset and self.path.exists():
            self.path.unlink()
            log.info("运行时库已重置", extra={"path": str(self.path)})
        with closing(self._connect()) as conn:
            conn.executescript(SCHEMA)
            self._migrate(conn)
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            conn.commit()
        log.info("运行时库就绪", extra={"path": str(self.path), "schema_version": SCHEMA_VERSION})

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """老库补列：只 ADD COLUMN，不动已有数据。"""
        for table, columns in _MIGRATIONS.items():
            existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
            for name, ddl in columns:
                if name not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    # ---------- 会话 ----------
    def ensure_session(self, session_id: str, role: str = "normal", *, created_at: str | None = None) -> None:
        """只保证会话行存在（消息落盘时用），不改已有状态。"""
        now = created_at or _now()
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO sessions(session_id, role, created_at, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    role = excluded.role,
                    updated_at = excluded.updated_at
                """,
                (session_id, role, now, now),
            )
            conn.commit()

    def save_session(
        self,
        session_id: str,
        *,
        role: str,
        turns: int,
        texts: list[str],
        evidence: list[dict[str, Any]],
        notifications: list[dict[str, Any]],
        last_decision: dict[str, Any] | None,
        stage_index: int = 0,
        rounds: list[dict[str, Any]] | None = None,
        kb_version: str = "",
    ) -> None:
        now = _now()
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO sessions
                    (session_id, role, turns, texts, evidence, notifications, last_decision,
                     stage_index, rounds, kb_version, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    role = excluded.role,
                    turns = excluded.turns,
                    texts = excluded.texts,
                    evidence = excluded.evidence,
                    notifications = excluded.notifications,
                    last_decision = excluded.last_decision,
                    stage_index = excluded.stage_index,
                    rounds = excluded.rounds,
                    kb_version = excluded.kb_version,
                    updated_at = excluded.updated_at
                """,
                (
                    session_id,
                    role,
                    turns,
                    _dumps(texts),
                    _dumps(evidence),
                    _dumps(notifications),
                    _dumps(last_decision) if last_decision is not None else None,
                    int(stage_index),
                    _dumps(rounds or []),
                    kb_version,
                    now,
                    now,
                ),
            )
            conn.commit()

    def load_session(self, session_id: str) -> SessionRecord | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        if row is None:
            return None
        return SessionRecord(
            session_id=row["session_id"],
            role=row["role"],
            turns=int(row["turns"]),
            texts=_loads(row["texts"], []),
            evidence=_loads(row["evidence"], []),
            notifications=_loads(row["notifications"], []),
            last_decision=_loads(row["last_decision"], None),
            stage_index=int(row["stage_index"] or 0),
            rounds=_loads(row["rounds"], []),
            kb_version=row["kb_version"] or "",
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    # ---------- 消息 ----------
    def append_message(
        self,
        session_id: str,
        *,
        text: str,
        role: str = "normal",
        modality: str = "text",
        level: int = 0,
        score: float = 0.0,
        created_at: str | None = None,
    ) -> None:
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                "INSERT INTO messages(session_id, role, modality, text, level, score, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (session_id, role, modality, text, int(level), float(score), created_at or _now()),
            )
            conn.commit()

    def list_messages(self, session_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM messages WHERE session_id = ? ORDER BY id ASC LIMIT ?",
                (session_id, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def recent_messages(self, session_id: str, limit: int = 5) -> list[dict[str, Any]]:
        """最近 N 条（按时间正序返回），字段与 T-09 的 MemoryStore.recent_messages 一致。"""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT role, text, created_at FROM messages
                WHERE session_id = ? ORDER BY id DESC LIMIT ?
                """,
                (session_id, limit),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def count_messages(self, session_id: str | None = None) -> int:
        with closing(self._connect()) as conn:
            if session_id is None:
                row = conn.execute("SELECT COUNT(*) AS n FROM messages").fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM messages WHERE session_id = ?", (session_id,)
                ).fetchone()
        return int(row["n"])

    # ---------- 告警 ----------
    def save_alert(self, alert: Alert) -> None:
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO alerts(id, session_id, score, level, script_name, status, actions,
                                   kb_version, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    score = excluded.score,
                    level = excluded.level,
                    script_name = excluded.script_name,
                    status = excluded.status,
                    actions = excluded.actions,
                    kb_version = excluded.kb_version
                """,
                (
                    alert.id,
                    alert.session_id,
                    float(alert.score),
                    int(alert.level),
                    alert.script_name,
                    alert.status.value,
                    _dumps(alert.actions),
                    alert.kb_version,
                    alert.created_at or _now(),
                ),
            )
            conn.commit()

    def get_alert(self, alert_id: str) -> Alert | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone()
        return self._row_to_alert(row) if row is not None else None

    def list_alerts(
        self,
        *,
        session_id: str | None = None,
        level_min: int = 0,
        status: AlertStatus | None = None,
        limit: int = 20,
    ) -> list[Alert]:
        sql = "SELECT * FROM alerts WHERE 1=1"
        args: list[Any] = []
        if session_id:
            sql += " AND session_id = ?"
            args.append(session_id)
        if level_min > 0:
            sql += " AND level >= ?"
            args.append(int(level_min))
        if status is not None:
            sql += " AND status = ?"
            args.append(status.value)
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        args.append(max(1, min(limit, 200)))
        with closing(self._connect()) as conn:
            rows = conn.execute(sql, args).fetchall()
        return [self._row_to_alert(row) for row in rows]

    def recent_alerts(
        self,
        session_id: str,
        *,
        min_level: int = 0,
        window_minutes: int = 30,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """冷却用：同会话窗口内的告警（新的在前），字段与 MemoryStore 版本一致。"""
        moment = now or datetime.now()
        since = (moment - timedelta(minutes=window_minutes)).isoformat(timespec="seconds")
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT id AS alert_id, session_id, score, level, script_name, status, created_at
                FROM alerts
                WHERE session_id = ? AND level >= ? AND created_at >= ?
                ORDER BY created_at DESC, id DESC
                """,
                (session_id, int(min_level), since),
            ).fetchall()
        return [dict(row) for row in rows]

    def alert_count(
        self,
        *,
        role: str | None = None,
        session_id: str | None = None,
        days: int = 30,
        now: datetime | None = None,
    ) -> int:
        moment = now or datetime.now()
        since = (moment - timedelta(days=days)).isoformat(timespec="seconds")
        sql = "SELECT COUNT(*) AS n FROM alerts WHERE created_at >= ?"
        params: list[object] = [since]
        if session_id is not None:
            sql += " AND session_id = ?"
            params.append(session_id)
        if role is not None:
            sql += " AND session_id IN (SELECT session_id FROM sessions WHERE role = ?)"
            params.append(role)
        with closing(self._connect()) as conn:
            row = conn.execute(sql, params).fetchone()
        return int(row["n"]) if row is not None else 0

    def update_alert_status(
        self,
        alert_id: str,
        status: AlertStatus,
        note: str = "",
        *,
        acked_at: str | None = None,
    ) -> Alert | None:
        alert = self.get_alert(alert_id)
        if alert is None:
            return None
        alert.status = status
        if note:
            alert.actions = [*alert.actions, f"备注：{note}"]
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                "UPDATE alerts SET status = ?, actions = ?, acked_at = ? WHERE id = ?",
                (status.value, _dumps(alert.actions), acked_at or _now(), alert_id),
            )
            conn.commit()
        return alert

    @staticmethod
    def _row_to_alert(row: sqlite3.Row) -> Alert:
        return Alert(
            id=row["id"],
            session_id=row["session_id"],
            score=row["score"],
            level=Level(int(row["level"])),
            script_name=row["script_name"],
            status=AlertStatus(row["status"]),
            actions=_loads(row["actions"], []),
            kb_version=row["kb_version"] or "",
            created_at=row["created_at"],
        )

    # ---------- 概览 ----------
    def stats(self) -> dict[str, Any]:
        with closing(self._connect()) as conn:
            sessions = conn.execute("SELECT COUNT(*) AS n FROM sessions").fetchone()["n"]
            alerts = conn.execute("SELECT COUNT(*) AS n FROM alerts").fetchone()["n"]
            open_alerts = conn.execute(
                "SELECT COUNT(*) AS n FROM alerts WHERE status = ?", (AlertStatus.OPEN.value,)
            ).fetchone()["n"]
            messages = conn.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"]
        return {
            "sessions": int(sessions),
            "messages": int(messages),
            "alerts": int(alerts),
            "open_alerts": int(open_alerts),
        }


@lru_cache(maxsize=1)
def get_storage() -> Storage:
    return Storage(reset=os.getenv("RESET_DB", "").strip() in {"1", "true", "yes"})
