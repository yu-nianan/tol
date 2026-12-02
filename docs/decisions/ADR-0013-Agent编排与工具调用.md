---
title: ADR-0013 Agent 编排与工具调用
owner: 队长
status: final
last_updated: 2026-12-02
related_code: app/pipelines/decision/agent.py, app/pipelines/decision/tools.py, app/pipelines/decision/engine.py, app/schemas/alert.py
audience: agent
depends_on: [ADR-0002-evidence-contract.md, ADR-0006-decision-dims.md]
summary: 决策链路引入"模型自己调工具"的主循环（M13），用 LangChain 发带 tools 的请求；仍然只抽证据、不判结论，次数上限 5 次，降级时分数只升不降。
---

# ADR-0013 Agent 编排与工具调用

- 状态：已采纳（2026-12-02，队长批准引入依赖）
- 影响范围：`app/pipelines/decision/`、`app/schemas/alert.py`、`requirements.txt`、`pyproject.toml`

## 1. 背景

改造前，一条检测请求的证据只有两个来源，**平铺串行**：

```
文本 → rules.extract（规则，永远跑）
     → llm.extract_evidence（模型，配了才跑）
     → scoring.evaluate（算分）
```

这带来两个问题：

1. **模型只能"看一眼就答"**。它不能先去查案例库、不能抽实体、不能查链接信誉——
   而这些恰恰是判"这是什么骗术"最有用的动作。题面要求的"多源数据融合"实际上没有发生。
2. **降级是不透明的**。模型挂了谁也不知道，分数照算，报告里也没什么可说的。

早期后端设计里有一个模块一直没实现：**M13 编排与工具调用**——让模型自己决定调哪个工具、调几次。
这次把它补上。

## 2. 决策

### 2.1 用 LangChain，但只用两件事

引入 `langchain-core` + `langchain-openai`，用 `ChatOpenAI`（OpenAI 兼容协议，DeepSeek 直接能用）
发"带 tools 的聊天请求"，读回 `tool_calls`；工具用 `StructuredTool.from_function` 包装。

**没有用** `AgentExecutor` / `Chain` / `Memory` / `LangGraph`：

- 这些组件的工作是"隐藏循环"，而这个项目的评分点是**循环本身要可解释**——最多几次、超时怎么算、
  模拟工具怎么标，都必须能被写进文档、被测试断言。自己写 20 行循环比调框架更容易交代清楚。
- 少一个依赖层，`langchain-core` 的小版本变更就影响不到我们（0.4 起 `StructuredTool` 签名变过，所以版本上限卡在 `<0.4`）。

工具层 `tools.py` **不 import langchain**：它只认 `dict → ToolResult`，所以将来换框架或退化成手工 HTTP，
业务代码一行不用改。

### 2.2 五条硬边界

| 边界 | 取值 | 为什么 |
|---|---|---|
| 工具调用次数上限 | `MAX_TOOL_CALLS = 5` | 模型想不明白会一直调；5 次足够走完"查案例 → 抽实体 → 查信誉 → 收尾" |
| 单工具超时 | `TOOL_TIMEOUT = 2.0` 秒 | 一个工具卡住不能拖垮整轮；超时记 `degraded_tools` 并继续 |
| 证据原文校验 | `text` 必须是脱敏文本的子串 | 挡住"模型编造证据"和"模型直接给分"（ADR-0002 的延续） |
| 信号白名单 | 只能用 `rules.RULES` 里的 11 个 code | 与规则层同一份白名单，两处不会漂移 |
| 分数只升不降 | 降级轮取 `max(本轮, 上轮)` | 系统每轮**整段重判**（不是增量），少一条证据就可能掉分；降级导致的掉分是噪声，不是风险下降 |

### 2.3 工具清单与真实性

| 工具 | 真实/模拟 | 说明 |
|---|---|---|
| `search_kb` | 真实 | 查剧本库与案例库（BM25） |
| `extract_entities` | 真实 | 抽手机号、卡号、链接、金额（已脱敏文本上跑） |
| `check_url_reputation` | **模拟** | 内置 5 条假域名库；返回值带 `simulated: true` |
| `notify_guardian` | **模拟** | 恒返回 `sent: false`；返回 `simulated: true` |
| `finish` | 真实 | 结束循环 |

模拟工具**必须在返回值里标明** `simulated: true`，前端据此显示"模拟"角标。理由是这条项目原则：
**不让写代码的人以外的人误以为某个能力已经接通**。

### 2.4 失败怎么算

| 情况 | `degraded` | `degraded_tools` | 用户看到 |
|---|---|---|---|
| 没配模型 | False | `[]` | 规则链路，理由"未配置模型，跳过 Agent" |
| 模型连不上 / 超时 | True | `["agent:llm"]` | 规则证据照常出分 |
| 某个工具超时 | True | `["search_kb"]` | 其余证据照常合并 |
| 模型输出的 JSON 坏了 | False | `[]` | 只丢弃模型证据，不报错 |

## 3. 代价

1. **一轮多两秒**：Agent 循环最多 6 次模型往返。`LLM_TIMEOUT` 建议 4 秒，
   **代价是一旦模型慢，整段对话的判定会从"快"变成"稍慢"**——这个代价值得，因为默认部署（没配 key）走规则链路，不受影响。
2. **多两个依赖**：`langchain-core`、`langchain-openai`，合计约 20 个传递依赖。
3. **多一处需要人看守的地方**：prompt 里的白名单是拼出来的，如果 `rules.RULES` 改名忘了同步，模型会被判"编造证据"——所以白名单从 `rules` 取，不抄一份。

## 4. 什么时候推翻它

- 需要在**离线环境**部署（不能装 langchain）：`tools.py` 不用改，把 `agent.py` 的 `_build_llm` 换成标准库 httpx 即可；
- 模型调用变成**多轮对话**（要保留会话历史）：现在每轮都是无状态重判，一旦要带历史，应该换成显式的会话存储，而不是塞进 prompt；
- 工具调用需要**并发**（现在串行）：如果单轮时延超过 8 秒，把工具调用并行化，但要先解决"同一工具被并行调 5 次"的限流问题。

## 5. 相关

- ADR-0002：模型只抽证据、不判结论——本 ADR 是它的延伸
- ADR-0006：`Decision.dims` 由后端给——本 ADR 新增 `degraded` / `degraded_tools` / `score_floor_applied` 三个字段，同一原则：**前端不许自己算**
