"""Agent 的工具箱：每个工具都是"普通函数 + 一份说明"，与框架无关。

为什么与框架解耦：

- 工具层只约定了 name / description / parameters / call，**不 import langchain**。
  这样单元测试不用装 LangChain，换框架（或退回手写循环）时这一层一行都不用改；
- 每个工具都带 ``simulated`` 标记。模拟工具（查域名信誉、通知监护人）没有真实
  外部服务，返回值里必须写明"这是模拟"，前端原样显示——**不许假装成功**
  （ADR-0010 第 4 节）。

超时与异常统一在这里收口：工具自己不抛异常给 Agent，而是返回一条
``status="timeout" / "error"`` 的结果，让 Agent 决定"少一条证据继续"。
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

# ---- 工具结果的状态取值 ----
STATUS_OK = "ok"
STATUS_TIMEOUT = "timeout"
STATUS_ERROR = "error"

# 单工具超时（秒）。取 2 秒：本地检索 10ms 级、模拟工具 0 成本，
# 真模型工具走单次 HTTP，2 秒足够；超时只丢这一条证据（ADR-0010）。
TOOL_TIMEOUT = 2.0

# 实体正则：手机号 / 银行卡 / 链接 / 金额。只做提取，不做判断。
_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_CARD = re.compile(r"(?<!\d)\d{16,19}(?!\d)")
_URL = re.compile(r"(?:https?://|www\.)[^\s，。；、）)]+")
_MONEY = re.compile(r"(?:\d+(?:\.\d+)?)\s*(?:万|元|块)")

# 模拟的"域名黑名单"：不是真实情报库，只用于演示"Agent 会去查链接"。
# 键是域名，值是编造的风险等级与注册时长，**值里带 simulated=true**。
_FAKE_DOMAIN_DB: dict[str, dict[str, Any]] = {
    "police-safety-check.cn": {"risk": "high", "age_days": 3, "fake_brand": True},
    "gaogn-anquan.cn": {"risk": "high", "age_days": 11, "fake_brand": True},
    "110-anquanzhanghu.top": {"risk": "high", "age_days": 1, "fake_brand": True},
    "kefu-tuikuan-vip.cn": {"risk": "medium", "age_days": 27, "fake_brand": True},
    "shuadan-fanli.xyz": {"risk": "high", "age_days": 5, "fake_brand": False},
}


@dataclass
class ToolResult:
    """一次工具调用的结果。

    ``status`` 不是 ok 时，``data`` 里仍带回最小信息（例如"超时了"），
    方便前端与报告如实展示"这一步没做完"。
    """

    tool: str
    status: str = STATUS_OK
    data: dict[str, Any] = field(default_factory=dict)
    simulated: bool = False
    elapsed_ms: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "status": self.status,
            "data": self.data,
            "simulated": self.simulated,
            "elapsed_ms": round(self.elapsed_ms, 2),
        }


@dataclass(frozen=True)
class ToolSpec:
    """工具的对外说明：Agent 靠它决定"要不要调、传什么参数"。"""

    name: str
    description: str
    parameters: dict[str, Any]
    call: Callable[..., dict[str, Any]]
    simulated: bool = False


# ---------- 工具实现（每个都很短，队友能看懂） ----------


def search_kb(kb, query: str) -> dict[str, Any]:
    """在剧本/案例库里检索与 query 最相近的案例（真实：走现有 BM25）。"""
    rows = kb.search_cases(query, top_k=3)
    hits = [
        {
            "case_id": row[0].id,
            "title": row[0].title,
            "similarity": round(float(row[1]), 3),
            "script_id": row[0].script_id,
        }
        for row in rows
    ]
    return {"hits": hits, "count": len(hits)}


def extract_entities(text: str) -> dict[str, Any]:
    """从文本里抽取手机号、银行卡、链接、金额（真实：纯正则，不做判断）。"""
    return {
        "phones": _PHONE.findall(text),
        "cards": _CARD.findall(text),
        "urls": _URL.findall(text),
        "amounts": _MONEY.findall(text),
    }


def check_url_reputation(url: str) -> dict[str, Any]:
    """查链接的信誉（**模拟**：查内置演示表，不联外网）。

    返回里的 ``simulated`` 由 ``ToolSpec`` 统一补，这里只给业务字段。
    """
    domain = re.sub(r"^https?://", "", url, flags=re.IGNORECASE).split("/")[0].lower()
    if domain in _FAKE_DOMAIN_DB:
        info = _FAKE_DOMAIN_DB[domain]
        return {
            "domain": domain,
            "found": True,
            "risk": info["risk"],
            "age_days": info["age_days"],
            "fake_brand": info["fake_brand"],
            "note": "命中演示用的高风险域名表",
        }
    return {
        "domain": domain,
        "found": False,
        "risk": "unknown",
        "note": "不在演示表中，未发现明显问题（不等于安全）",
    }


def notify_guardian_preview(level: int, reason: str) -> dict[str, Any]:
    """通知监护人（**模拟**：没有配置 webhook 时不假装发出去）。

    真实的推送由 ``app/pipelines/notify/guardian.py`` 在判定后走，本工具只让
    Agent 演示"它会想到去通知人"这一步，返回值永远是"未发送"。
    """
    return {
        "level": level,
        "reason": reason[:40],
        "sent": False,
        "channel": "preview",
        "note": "演示预览：未配置监护人 webhook，未真正发送",
    }


def finish(reason: str) -> dict[str, Any]:
    """结束本轮分析，返回结束原因。"""
    return {"finished": True, "reason": reason[:80]}


def build_toolset(kb) -> list[ToolSpec]:
    """按知识库实例组装五个工具（``kb`` 由 engine 注入，工具函数本身不依赖全局）。"""

    def _search(query: str) -> dict[str, Any]:
        return search_kb(kb, query)

    return [
        ToolSpec(
            name="search_kb",
            description="在诈骗剧本与历史案例库里检索相似案例。适合判断'这是什么骗术'时调用。",
            parameters={"query": {"type": "string", "description": "用来检索的原文片段或关键词"}},
            call=_search,
        ),
        ToolSpec(
            name="extract_entities",
            description="抽取文本中的手机号、银行卡号、链接、金额，便于核验对方身份与转账要求。",
            parameters={"text": {"type": "string", "description": "要抽取的原文"}},
            call=extract_entities,
        ),
        ToolSpec(
            name="check_url_reputation",
            description="查询一个链接或域名的信誉（是否仿冒官方、域名是否刚注册）。",
            parameters={"url": {"type": "string", "description": "待查的完整链接或域名"}},
            call=check_url_reputation,
            simulated=True,
        ),
        ToolSpec(
            name="notify_guardian",
            description="在风险较高时提醒通知监护人（演示环境只返回预览状态）。",
            parameters={
                "level": {"type": "integer", "description": "风险等级 0–3"},
                "reason": {"type": "string", "description": "通知理由，一句话"},
            },
            call=notify_guardian_preview,
            simulated=True,
        ),
        ToolSpec(
            name="finish",
            description="认为已经收集到足够线索时调用，结束本轮分析。",
            parameters={"reason": {"type": "string", "description": "结束原因，一句话"}},
            call=finish,
        ),
    ]


def call_tool(spec: ToolSpec, arguments: dict[str, Any]) -> ToolResult:
    """执行一个工具，把异常与耗时都收成 ``ToolResult``（不抛给 Agent）。

    超时在这里是"事后判断"：Python 线程拿不回控制权，所以工具耗时超过
    ``TOOL_TIMEOUT`` 会被标成 timeout，但结果仍然返回（本地工具都很快，
    真会超时的只有外部 HTTP，那种情况由函数自身抛异常 → 走 error 分支）。
    """
    started = time.perf_counter()
    try:
        data = spec.call(**arguments)
        status = STATUS_OK
    except TimeoutError:
        data = {"error": "工具执行超时"}
        status = STATUS_TIMEOUT
    except TypeError as exc:
        # 模型传错参数是常态（多传/少传/拼错），归一成 error 而不是把 500 抛给用户
        data = {"error": f"参数不合法：{exc}"}
        status = STATUS_ERROR
    except Exception as exc:  # noqa: BLE001 —— 工具层兜底，异常必须变成"这一步没成"
        data = {"error": f"{type(exc).__name__}: {exc}"}
        status = STATUS_ERROR
    elapsed = (time.perf_counter() - started) * 1000
    if status == STATUS_OK and elapsed > TOOL_TIMEOUT * 1000:
        status = STATUS_TIMEOUT
        data = {**data, "note": f"耗时 {elapsed:.0f}ms 超过 {TOOL_TIMEOUT * 1000:.0f}ms 预算"}
    return ToolResult(
        tool=spec.name,
        status=status,
        data=data,
        simulated=spec.simulated,
        elapsed_ms=elapsed,
    )
