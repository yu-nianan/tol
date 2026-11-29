---
title: T-20 前端会话持久化交付回执（队长）
owner: 队长
status: final
last_updated: 2026-11-29
summary: 刷新后对话/分数/告警都还在，且不重判；sessionStorage 存 sid/对话/结果，可一键清空
audience: human
depends_on: [../INDEX.md, ../tickets/T-20-前端会话持久化.md, ../decisions/ADR-0012-前端会话持久化.md]
---

# T-20 交付回执

## 做了什么

- `adapter.js`：新增 `adopt(sid, sent, last)`（复用已有会话，不重发历史）；`randomId()` 优先 `crypto.randomUUID()`；错误对象带 `code` / `status`。
- `app.js`：`sessionStorage` 键 `a30.detect.v1`；`saveStateNow / saveSoon / clearStored / restoreState`；启动恢复界面并调用 `adopt`；加消息、撤销、切角色、ack、反馈都会防抖保存。
- `index.html`：新增“清空本机记录”按钮与“本机只保留本次演练记录（原文），关标签页即失效”说明。
- `alert.js`：误报/确认反馈写入本机存储。
- 后端 `session_not_found`：提示“会话已找不到，已新建”，清本机记录并换新 sid，不白屏。
- `tests/test_web.py`：锁住 `a30.detect.v1` / `sessionStorage` / `adopt` / `wipe` 四个入口。

## 没做完

1. **多标签页**没有做 `storage` 事件同步，两个标签会互相覆盖（演示单标签，已知限制）。
2. **没有“刷新后按历史重判”**：要支持得先让后端按 `turn` 幂等，属另一单。
3. **只存原文、不加密**：共享屏幕/XSS 可读；缓解是“只 sessionStorage + 一键清除 + 页面提示”。

## 下次接手

- 入口：`frontend/app.js` 的 `restoreState()` 与 `saveStateNow()`；键名 `a30.detect.v1`，改结构必须升 `schemaVersion`。
- `adapter.adopt(sid, sent, last)` 的 `sent` 必须等于“后端已判过的条数”（当前用 `conv.length`，因为只有对方消息会送后端）。
- 不要把 `restoreState()` 改成“重发历史”——那会把告警翻倍，ADR-0012 写明了。
- 验收时用 `/api/v1/stats` 对比刷新前后的 alerts 数，不要只看页面。

## 怎么验收

```powershell
node --check frontend/app.js; node --check frontend/adapter.js
python -m pytest
python -m ruff check .
python scripts/docs.py check
scripts\start.cmd          # 另开终端
python scripts/smoke.py
```

手工清单：

1. 粘两轮 → F5 → 对话/分数/告警还在；`/api/v1/stats` 的 alerts 数不变。
2. 刷新后再加一条 → 请求体 `turn=3`、`session_id` 与刷新前相同。
3. 点“清空本机记录” → DevTools → Application → Session Storage 里 `a30.detect.v1` 消失。
4. 停服务、删 `data/app.db`、重启后刷新 → 提示会话已找不到并新建，页面不白屏。