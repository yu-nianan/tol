"""测试隔离：运行时库一律写到临时文件，不碰仓库里的 data/app.db。

T-19 起会话/告警落盘，如果测试直接用默认库，会跨次运行互相污染
（同一 session_id 第二轮会接到上一轮的状态），也会把测试数据混进演示报告。
"""

from __future__ import annotations

import os

import pytest


@pytest.fixture(scope="session", autouse=True)
def _isolated_runtime_db(tmp_path_factory) -> None:
    path = tmp_path_factory.mktemp("runtime") / "test_app.db"
    os.environ["APP_DB_PATH"] = str(path)
    os.environ.pop("RESET_DB", None)
