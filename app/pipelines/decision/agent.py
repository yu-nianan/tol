"""Agent 主循环：让模型自己决定调哪个工具、调几次（M13，ADR-0013）。

三个硬边界（不遵守就等于把系统交给模型）：

1. **最多 5 次工具调用**（``MAX_TOOL_CALLS``）。模型想不出来就会一直调，必须有闸；
2. **只抽证据、不判结论**。模型输出里的 ``code`` 必须在 ``rules.SIGNALS`` 白名单内，
   ``text`` 必须是原文片段（脱敏后比对），对不上的整条丢弃——这一条同时挡住了
   "模型编造证据"和"模型直接给分数"两种坏情况（ADR-0002 的延续）；
3. **任何异常都不外抛**。模型挂了、JSON 坏了、工具全超时，都返回
   ``degraded=True`` 的空结果，由 engine 退回规则链路，用户看到的是正常服务。

框架选择：LangChain（``langchain-openai`` 的 ``ChatOpenAI`` + 手工工具循环）。
工具层（``tools.py``）不依赖框架，所以这里只依赖 LangChain 的两件事：
"发一条带 tools 的聊天请求"和"读回 tool_calls"。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any

from app.core.logging import get_logger
from app.pipelines.decision import tools as toolbox
from app.pipelines.text import rules
from app.schemas import Evidence, SourceKind

log = get_logger(__name__)

MAX_TOOL_CALLS = 5
"""最多工具调用次数（ADR-0013）。超过就强制收尾，不再让模型继续。"""

FALLBACK_CONFIDENCE = 0.6
"""模型只给出证据、没给出处时的置信度：封顶在 0.6，避免与规则证据同权。"""

_LLM_CACHE: dict[tuple[str, str, float], Any] = {}
"""已构造的聊天客户端缓存。键是 (base_url, model, timeout)，理由见 ``_build_llm``。"""

_SYSTEM_PROMPT = """你是反诈线索分析助手。你拿到一段"当事人与对方"的对话（可能只有一条消息）。

你的任务：用工具去找线索，最后交回一份 JSON 结论。

可用工具：
- search_kb：在剧本与案例库里找相似案例（判断"这是什么骗术"时用）
- extract_entities：抽取手机号、银行卡、链接、金额
- check_url_reputation：查链接信誉（对方给了网址时用）
- notify_guardian：风险较高时提醒通知监护人（演示环境返回预览）
- finish：认为线索够用时结束

硬规则：
1. 最多调用 5 次工具；用够就调用 finish 或直接给结论。
2. 最终结论只允许下面两种形态之一：
   {"evidences": [{"code": "<信号编号>", "text": "<原文片段>", "confidence": 0.0-1.0, "reason": "<一句话>"}]}
   {"finished": true, "reason": "<一句话>"}
3. 信号编号只能用：{signals}。
4. text 必须是原文里真实存在的片段，**不许改写、不许补全**；找不到就不要输出该条。
5. 不要输出 score / level / advice：分数和等级由程序计算，你只负责找线索。
"""


@dataclass
class AgentOutcome:
    """一轮 Agent 编排的产出。``degraded`` 为真表示"这轮少了一些证据"。"""

    evidences: list[Evidence] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    degraded: bool = False
    degraded_tools: list[str] = field(default_factory=list)
    reason: str = ""
    calls: int = 0


def _signal_codes() -> str:
    """模型可用的信号编号：直接取规则层的白名单，两处不会漂移。"""
    return "、".join(sorted({rule.code for rule in rules.RULES}))


def _llm_enabled() -> bool:
    """能不能调模型：直接复用 ``text.llm`` 的判定，两处不会给出相反结论。

    不在这里自己拼 ``LLM_BASE_URL/API_KEY/MODEL`` 的判断——那样一旦和 ``text.llm``
    的读法不同（例如谁先读环境变量、谁读配置默认值），就会出现"引擎认为能调、
    Agent 认为不能调"或者反过来的情况，排查时会怀疑人生。
    """
    from app.pipelines.text import llm as text_llm

    return text_llm.load_config() is not None


def _build_llm():
    """构造 LangChain 聊天模型。只在真正要跑 Agent 时调用（没配模型不会进来）。

    注意：**第一次构造很贵**（实测本机首次约 5.5 秒，主要是 langchain_openai 的
    模块导入与 pydantic 模型首次构建），之后约 1 毫秒。所以：
    - 客户端按"端点+模型+超时"缓存，不在每次请求里重造（``_LLM_CACHE``）；
    - 预热放在启动时做（``warmup()``），不要放在用户的第一个请求里。
    """
    from langchain_openai import ChatOpenAI

    from app.pipelines.text import llm as text_llm

    resolved = text_llm.load_config()
    if resolved is None:  # pragma: no cover —— 调用方已用 _llm_enabled 挡过
        raise RuntimeError("未配置 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL")
    raw_timeout = os.getenv("LLM_TIMEOUT", "").strip()
    timeout = float(raw_timeout) if raw_timeout else 8.0
    key = (resolved.base_url, resolved.model, timeout)
    cached = _LLM_CACHE.get(key)
    if cached is not None:
        return cached
    client = ChatOpenAI(
        model=resolved.model,
        api_key=resolved.api_key,
        base_url=resolved.base_url,
        temperature=0.0,
        timeout=timeout,
        max_retries=0,
    )
    _LLM_CACHE[key] = client
    return client


def warmup() -> None:
    """启动时预热一次，把 5 秒的首次导入开销挪出用户请求。失败不影响服务。"""
    try:
        if _llm_enabled():
            _build_llm()
    except Exception as exc:  # noqa: BLE001 —— 预热失败不该拦住启动
        log.warning("Agent 预热失败：%s", exc)


def _to_lc_tools(specs: list[toolbox.ToolSpec]):
    """把工具箱转换成 LangChain 的 tool 列表（description/参数 schema 原样透传）。"""
    from langchain_core.tools import StructuredTool

    def _make(spec: toolbox.ToolSpec):
        def _run(**kwargs: Any) -> str:
            result = toolbox.call_tool(spec, kwargs)
            return json.dumps(result.as_dict(), ensure_ascii=False)

        return StructuredTool.from_function(
            func=_run,
            name=spec.name,
            description=spec.description,
        )

    return [_make(spec) for spec in specs]


def _parse_payload(raw: str) -> dict[str, Any] | None:
    """从模型回复里抠出 JSON（容忍 ```json 围栏与前后废话）。"""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        payload = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def _evidences_from_payload(payload: dict[str, Any] | None, masked: str) -> list[Evidence]:
    """把模型结论转成 Evidence，并做两道校验：编号白名单 + 原文子串。"""
    if not payload:
        return []
    raw_items = payload.get("evidences")
    if not isinstance(raw_items, list):
        return []
    allowed = {rule.code for rule in rules.RULES}
    out: list[Evidence] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code", "")).strip()
        snippet = str(item.get("text", "")).strip()
        if code not in allowed or not snippet:
            log.warning("Agent 返回的证据被丢弃", extra={"code": code, "why": "编号不在白名单或片段为空"})
            continue
        if snippet not in masked:
            log.warning("Agent 返回的片段不在原文中，丢弃", extra={"code": code})
            continue
        try:
            confidence = float(item.get("confidence", FALLBACK_CONFIDENCE))
        except (TypeError, ValueError):
            confidence = FALLBACK_CONFIDENCE
        confidence = max(0.0, min(1.0, confidence))
        reason = str(item.get("reason", "")).strip()
        out.append(
            Evidence(
                code=f"agent_{code}",
                label=f"Agent 线索：{reason}" if reason else f"Agent 线索：{code}",
                category="stage",
                text=snippet[:60],
                weight=confidence,
                confidence=confidence,
                kind=SourceKind.MODEL,
                meta={"tool": "agent", "signal": code},
            )
        )
    return out


def run_agent(
    masked: str,
    hints: list[str],
    kb,
    specs: list[toolbox.ToolSpec] | None = None,
    enabled: bool | None = None,
) -> AgentOutcome:
    """跑一轮 Agent 编排。

    ``masked`` 必须是**已脱敏**的文本（手机号/卡号已打码），工具与模型都只看得到它；
    ``hints`` 是规则层已命中的信号编号，给模型当参考但不强制采纳；
    ``specs`` 只在测试里显式传入（替换某个工具做故障注入），业务调用一律不传；
    ``enabled`` 为 ``None`` 时按配置判断（业务默认），测试里显式传 True/False，
    **不再靠环境变量**——否则测试的成败取决于跑它的那台机器配没配 key。
    """
    outcome = AgentOutcome()
    ready = _llm_enabled() if enabled is None else enabled
    if not ready:
        # 没配模型：不调 Agent，engine 会退回"规则 + 旧 llm()"链路，行为与改造前一致
        outcome.reason = "未配置模型，跳过 Agent"
        return outcome

    specs = specs if specs is not None else toolbox.build_toolset(kb)
    try:
        from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage

        llm = _build_llm().bind_tools(_to_lc_tools(specs))
        messages: list[Any] = [
            SystemMessage(content=_SYSTEM_PROMPT.replace("{signals}", _signal_codes())),
            HumanMessage(
                content=(
                    f"待分析对话：\n{masked}\n\n"
                    f"规则层已命中的信号（仅供参考，可不采纳）：{'、'.join(hints) if hints else '无'}"
                )
            ),
        ]
        tool_map = {spec.name: spec for spec in specs}

        for _ in range(MAX_TOOL_CALLS + 1):
            reply = llm.invoke(messages)
            calls = getattr(reply, "tool_calls", None) or []
            if not calls:
                outcome.evidences = _evidences_from_payload(
                    _parse_payload(str(reply.content)), masked
                )
                outcome.reason = "模型给出结论"
                break
            if outcome.calls >= MAX_TOOL_CALLS:
                # 次数用尽：不再执行工具，直接让模型据现有线索收尾
                messages.append(reply)
                messages.append(
                    HumanMessage(content="工具调用次数已用尽，请立刻给出最终 JSON 结论，不要再调用工具。")
                )
                reply = llm.invoke(messages)
                outcome.evidences = _evidences_from_payload(_parse_payload(str(reply.content)), masked)
                outcome.reason = f"达到工具调用上限 {MAX_TOOL_CALLS}，强制收尾"
                break

            messages.append(reply)
            finished = False
            for call in calls:
                if outcome.calls >= MAX_TOOL_CALLS:
                    break
                name = str(call.get("name", ""))
                args = call.get("args") or {}
                spec = tool_map.get(name)
                outcome.calls += 1
                if spec is None:
                    result = toolbox.ToolResult(
                        tool=name, status=toolbox.STATUS_ERROR, data={"error": "未知工具"}
                    )
                else:
                    result = toolbox.call_tool(spec, dict(args))
                if result.status != toolbox.STATUS_OK:
                    outcome.degraded = True
                    outcome.degraded_tools.append(result.tool)
                outcome.tool_calls.append(result.as_dict())
                if result.tool == "finish" and result.status == toolbox.STATUS_OK:
                    # finish 是"我说完了"的信号：不再把结果塞回模型，直接收尾
                    finished = True
                messages.append(
                    ToolMessage(
                        content=json.dumps(result.as_dict(), ensure_ascii=False),
                        tool_call_id=str(call.get("id", name)),
                    )
                )
            if finished:
                outcome.reason = "模型主动结束"
                break
    except Exception as exc:  # noqa: BLE001 —— Agent 任何失败都不许影响主链路
        log.warning("Agent 编排失败，退回规则链路", extra={"error": f"{type(exc).__name__}: {exc}"})
        outcome.evidences = []
        outcome.degraded = True
        outcome.reason = f"Agent 编排失败：{type(exc).__name__}"

    outcome.degraded_tools = list(dict.fromkeys(outcome.degraded_tools))
    return outcome
