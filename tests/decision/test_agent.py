"""M13 Agent 编排的离线用例（ADR-0013）。

全部用假模型，不打真接口：真模型的行为不稳定，测了也说明不了问题；
这里测的是**我们自己写的护栏**——次数上限、白名单、原文校验、降级、分数保底。
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.pipelines.decision import agent
from app.pipelines.decision import tools as toolbox


class FakeMessage:
    """模拟 LangChain 的 AIMessage：有 content 和（可能的）tool_calls。"""

    def __init__(self, content: str = "", tool_calls: list[dict[str, Any]] | None = None) -> None:
        self.content = content
        self.tool_calls = tool_calls or []


class FakeLLM:
    """按脚本依次返回预设回复；脚本用完了就返回最后一条（防止测试无限跑）。"""

    def __init__(self, replies: list[FakeMessage]) -> None:
        self.replies = replies
        self.calls = 0

    def bind_tools(self, _tools):
        return self

    def invoke(self, _messages):
        reply = self.replies[min(self.calls, len(self.replies) - 1)]
        self.calls += 1
        return reply


@pytest.fixture()
def kb_stub():
    """最小知识库替身：只实现 search_cases，返回一条固定案例。"""

    class _Case:
        id = "case_001"
        title = "冒充公检法要求资金审查"
        script_id = "S01"

    class _KB:
        def search_cases(self, query: str, top_k: int = 3):
            return [(_Case(), 0.42, "bm25")]

    stub = _KB()
    # 工具集合在测试开始时一次性建好，用例里显式传给 run_agent(specs=...)，
    # 不靠 monkeypatch 去改 agent.toolbox 这种属性路径（那条路曾静默拿到旧工具箱）。
    stub.toolset = toolbox.build_toolset(stub)
    # 模拟工具在真实工具集里叫 notify_guardian_preview，但给模型看的名字是
    # notify_guardian（模型不该看到 "preview" 这种实现细节）。判断前先归一化。
    stub.alias = {"notify_guardian_preview": "notify_guardian"}
    return stub


def _patch_llm(monkeypatch, replies: list[FakeMessage]) -> FakeLLM:
    fake = FakeLLM(replies)
    monkeypatch.setattr(agent, "_build_llm", lambda: fake)
    return fake


TEXT = "我是市公安局的王警官，你涉嫌洗钱，请把资金转入安全账户，不要告诉家人。"


def test_normal_two_tool_calls_merge_evidences(monkeypatch, kb_stub):
    """正常路径：调两次工具后给结论，证据正确合并。"""
    replies = [
        FakeMessage(
            tool_calls=[{"name": "search_kb", "args": {"query": "冒充公检法"}, "id": "c1"}],
        ),
        FakeMessage(
            tool_calls=[{"name": "extract_entities", "args": {"text": TEXT}, "id": "c2"}],
        ),
        FakeMessage(
            content=json.dumps(
                {
                    "evidences": [
                        {"code": "impersonate_authority", "text": "我是市公安局的王警官", "confidence": 0.9},
                        {"code": "transfer_demand", "text": "转入安全账户", "confidence": 0.8},
                    ]
                },
                ensure_ascii=False,
            )
        ),
    ]
    _patch_llm(monkeypatch, replies)
    outcome = agent.run_agent(TEXT, ["impersonate_authority"], kb_stub, kb_stub.toolset, enabled=True)

    assert outcome.degraded is False
    assert outcome.calls == 2
    assert [ev.meta["signal"] for ev in outcome.evidences] == ["impersonate_authority", "transfer_demand"]
    assert outcome.evidences[0].code == "agent_impersonate_authority"


def test_tool_calls_capped_at_max(monkeypatch, kb_stub):
    """模型连续要调工具：第 5 次之后不许再执行，直接收尾。"""
    loop_call = FakeMessage(
        tool_calls=[{"name": "search_kb", "args": {"query": "洗钱"}, "id": "loop"}],
    )
    replies = [loop_call] * 10 + [FakeMessage(content='{"evidences": []}')]
    _patch_llm(monkeypatch, replies)
    outcome = agent.run_agent(TEXT, [], kb_stub, kb_stub.toolset, enabled=True)

    assert outcome.calls <= agent.MAX_TOOL_CALLS
    assert "上限" in outcome.reason


def test_tool_timeout_degrades_but_keeps_other_evidence(monkeypatch, kb_stub):
    """一个工具失败 → 标记降级，其他工具的结果照常保留。"""
    def _boom(**kwargs):
        raise RuntimeError("模拟检索超时")

    # 只替换 search_kb 一个工具，其余保持原样（真正的故障注入）
    specs = [
        toolbox.ToolSpec(
            name="search_kb", description=spec.description, parameters=spec.parameters, call=_boom
        )
        if spec.name == "search_kb"
        else spec
        for spec in kb_stub.toolset
    ]

    replies = [
        FakeMessage(tool_calls=[{"name": "search_kb", "args": {"query": "洗钱"}, "id": "c1"}]),
        FakeMessage(tool_calls=[{"name": "extract_entities", "args": {"text": TEXT}, "id": "c2"}]),
        FakeMessage(
            content=json.dumps(
                {"evidences": [{"code": "isolation", "text": "不要告诉家人", "confidence": 0.8}]},
                ensure_ascii=False,
            )
        ),
    ]
    _patch_llm(monkeypatch, replies)
    outcome = agent.run_agent(TEXT, [], kb_stub, specs, enabled=True)

    assert outcome.degraded is True
    assert outcome.degraded_tools == ["search_kb"]
    assert len(outcome.evidences) == 1


def test_invalid_json_does_not_raise(monkeypatch, kb_stub):
    """模型胡言乱语 → 不抛异常，证据为空，reason 里说清楚。"""
    _patch_llm(monkeypatch, [FakeMessage(content="抱歉，我无法回答这个问题")])
    outcome = agent.run_agent(TEXT, [], kb_stub, kb_stub.toolset, enabled=True)

    assert outcome.evidences == []
    assert outcome.reason


def test_without_model_key_skips_agent(monkeypatch, kb_stub):
    """没配模型：彻底跳过 Agent，行为与改造前一致。

    开关显式传 False，**不读环境变量**——否则这条用例的成败取决于跑它的那台机器
    配没配 key：开发机配了 key 就会真去连一个不存在的地址，报 APIConnectionError。
    """
    outcome = agent.run_agent(TEXT, [], kb_stub, kb_stub.toolset, enabled=False)

    assert outcome.calls == 0
    assert outcome.evidences == []
    assert "未配置" in outcome.reason


def test_simulated_tool_is_marked(monkeypatch, kb_stub):
    """模拟工具的结果必须带 simulated=true，前端才能如实显示"这是模拟"。"""
    replies = [
        FakeMessage(
            tool_calls=[{"name": "check_url_reputation", "args": {"url": "http://police-safety-check.cn"}, "id": "c1"}]
        ),
        FakeMessage(
            tool_calls=[{"name": "notify_guardian", "args": {"level": 3, "reason": "疑似冒充公检法"}, "id": "c2"}]
        ),
        FakeMessage(
            content=json.dumps(
                {"evidences": [{"code": "impersonate_authority", "text": "王警官", "confidence": 0.9}]},
                ensure_ascii=False,
            )
        ),
    ]
    _patch_llm(monkeypatch, replies)
    outcome = agent.run_agent(TEXT, [], kb_stub, kb_stub.toolset, enabled=True)

    simulated = [call for call in outcome.tool_calls if call["simulated"]]
    names = {kb_stub.alias.get(call["tool"], call["tool"]) for call in simulated}
    assert names == {"check_url_reputation", "notify_guardian"}, outcome.tool_calls


def test_finish_stops_loop(monkeypatch, kb_stub):
    """模型主动 finish：后面不再继续调用工具。"""
    replies = [
        FakeMessage(tool_calls=[{"name": "finish", "args": {"reason": "线索够了"}, "id": "c1"}]),
        FakeMessage(tool_calls=[{"name": "search_kb", "args": {"query": "不该出现"}, "id": "c2"}]),
    ]
    _patch_llm(monkeypatch, replies)
    outcome = agent.run_agent(TEXT, [], kb_stub, kb_stub.toolset, enabled=True)

    assert outcome.calls == 1
    assert outcome.tool_calls[0]["tool"] == "finish"
    assert outcome.reason == "模型主动结束"


def test_evidence_snippet_must_exist_in_text(monkeypatch, kb_stub):
    """模型编造原文里没有的片段 → 那条证据被丢弃。"""
    _patch_llm(
        monkeypatch,
        [
            FakeMessage(
                content=json.dumps(
                    {
                        "evidences": [
                            {"code": "isolation", "text": "不要告诉家人", "confidence": 0.8},
                            {"code": "transfer_demand", "text": "立刻给我转 50 万", "confidence": 0.99},
                        ]
                    },
                    ensure_ascii=False,
                )
            )
        ],
    )
    outcome = agent.run_agent(TEXT, [], kb_stub, kb_stub.toolset, enabled=True)

    assert [ev.meta["signal"] for ev in outcome.evidences] == ["isolation"]


def test_unknown_signal_code_rejected(monkeypatch, kb_stub):
    """模型自造编号 → 丢弃（编号只认规则层白名单）。"""
    _patch_llm(
        monkeypatch,
        [
            FakeMessage(
                content=json.dumps(
                    {"evidences": [{"code": "super_scam_v2", "text": "王警官", "confidence": 0.9}]},
                    ensure_ascii=False,
                )
            )
        ],
    )
    outcome = agent.run_agent(TEXT, [], kb_stub, kb_stub.toolset, enabled=True)

    assert outcome.evidences == []
