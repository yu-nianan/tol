---
title: T-21 Agent 编排与工具调用（M13）
owner: 队长
status: final
last_updated: 2026-12-02
related_code: app/pipelines/decision/agent.py, app/pipelines/decision/tools.py, app/pipelines/decision/engine.py, app/schemas/alert.py, tests/decision/test_agent.py
audience: agent
summary: 给决策链路加"模型自己调工具"的主循环（最多 5 次），工具层不依赖框架，降级不报错、分数只升不降。
covers: []
supports: [FR-2.3, FR-2.8, NFR-3]
depends_on_task: [T-06]
---

# T-21 Agent 编排与工具调用（M13）

## 1. 背景

早期后端设计里有 M13"编排与工具调用"，一直没实现：模型只能看一眼就答，不能先查案例库、抽实体、查链接信誉。
需求清单里的 `FR-2.8`（多源数据融合）因此只能靠规则和一个 LLM 调用硬撑。
设计依据见 `docs/decisions/ADR-0013-Agent编排与工具调用.md`。

## 2. 目标

1. 决策链路里有一个**主循环**：模型决定调哪个工具、调几次，最多 5 次；
2. 工具层**不依赖 LangChain**，只认 `dict → ToolResult`；
3. 任何失败都不外抛，降级信息进 `Decision`，用户看到的是正常服务；
4. 降级轮**不许掉分**。

## 3. 输入输出

输入（内部接口，不对外暴露）：

```python
run_agent(masked, hints, kb, specs=None, enabled=None) -> AgentOutcome
```

输出：`AgentOutcome(evidences, tool_calls, degraded, degraded_tools, reason, calls)`，
其中 `evidences` 会被 `engine` 合并进 `Decision.evidence`，`degraded_*` 透传到 `Decision`。

对外契约新增三个字段（`app/schemas/alert.py`，只有队长能改）：

| 字段 | 类型 | 含义 |
|---|---|---|
| `degraded` | bool | 本轮少了一些证据 |
| `degraded_tools` | list[str] | 谁降级了：`agent:llm` 或具体工具名 |
| `score_floor_applied` | bool | 是否触发了"分数只升不降" |

## 4. 允许改的路径

```
app/pipelines/decision/agent.py      新增
app/pipelines/decision/tools.py      新增
app/pipelines/decision/engine.py     只改"取证据"那一段 + 末尾加分数保底
app/schemas/alert.py                 只加三个字段
tests/decision/test_agent.py         新增
requirements.txt / pyproject.toml    加两个依赖（队长已批准）
```

## 5. 本次不做

- **不做并发工具调用**：串行更容易解释"第几次调了什么"，也更容易在报告里复述。要并发，先解决"同一工具被并行调 5 次"的限流问题，另行开单。
- **不做会话记忆**：每轮仍是整段重判（与 `engine` 现状一致）；带历史是另一件事，见 ADR-0013 §4。
- **不接真实链接信誉查询**：`check_url_reputation` 是模拟工具，返回值带 `simulated: true`。要做真的，需要外部 API 与配额，另行开单。
- **不改评分公式**：`scoring.py` 一行没动，权重与阈值都不变。

## 6. 验收

| 验收项 | 怎么验 | 通过标准 |
|---|---|---|
| 正常路径 | `pytest tests/decision/test_agent.py` | 两次工具调用后证据正确合并 |
| 次数上限 | 同上 | 模型反复要求调工具时，最多执行 5 次即收尾 |
| 工具超时降级 | 同上 | 超时工具记进 `degraded_tools`，其他证据照常保留 |
| 原文校验 | 同上 | 模型编的原文（不在文本里）被丢弃 |
| 信号白名单 | 同上 | 白名单外的 code 被丢弃 |
| 模拟工具标注 | 同上 | `simulated: true` 出现在 `tool_calls` |
| 没配模型 | 同上 | `enabled=False` 时零调用、理由含"未配置" |
| 全量回归 | `make test` | 无 failed / error，且本次新增用例全过 |
| 风格 | `make lint` | All checks passed |

> 验收标准**不写死测试总数**：总数会随别人加用例变化，写死了就成了假标准。

## 7. 预计与截止

- 预计 1 个工作日（实际：实现 4 小时 + 修测试隔离 1 小时 + 文档 1 小时）
- 截止：2026-12-03

## 8. 交付时会问的三个问题

1. **为什么最多 5 次？** —— 超过 5 次说明模型在"找线索"里绕圈，第 6 次开始只会增加时延；这个数字是拍的，改它只需要改一个常量。
2. **降级了凭什么还能出分？** —— 因为规则链路一直是主链路，模型只是加证据；分不够时策略是"分数只升不降"，避免同一段对话因为一次超时反而看起来更安全。
3. **模拟工具会不会被告到？** —— 不会，只要如实标了 `simulated: true`。反过来，不标才是问题。

## 9. 完成记录

- 实现：`agent.py`（277 行）、`tools.py`、`engine.py` 接入、`Decision` 三字段
- 测试：`tests/decision/test_agent.py` 9 条，全部离线（假模型 + 假工具箱）
- 验证：`ruff` All checks passed；`pytest` 全量 190 passed
- 已知限制：见 ADR-0013 §3；模型侧一次失败会导致约 10 秒延迟（两次 8 秒超时叠加），已记入 `docs/进度.md` 已知问题
