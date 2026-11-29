---
title: T-18 契约补洞交付回执（队长）
owner: 队长
status: final
last_updated: 2026-11-29
summary: 证据带轮次/说话人、报告带逐轮快照、告警可列表、kb_version 全链路；前端删掉原文反查
audience: human
depends_on: [../INDEX.md, ../tickets/T-18-契约补洞.md, ../decisions/ADR-0010-证据轮次与逐轮快照.md]
---

# T-18 交付回执

## 做了什么

- **证据带归属**：`Evidence.turn` / `Evidence.speaker`；`DetectTextRequest` 新增 `turn` / `speaker`，
  前端把"对话第几条、谁说的"传上来，后端原样盖章；没传时后端按检测次序编号（旧客户端不变）。
- **报告带逐轮快照**：`Report.timeline`（每轮分数 / 等级 / 阶段 / 剧本 / 告警 id / 脱敏片段），最多 100 轮；
  `Report.kb_version` 与 `Report.evidence_chain[*].turn/speaker` 同步透出；可打印 HTML 增加"逐轮评分"表。
- **告警可列表**：新增 `GET /api/v1/alerts?session_id=&level_min=&status=&limit=`，返回 `AlertListResponse`；
  `Alert.kb_version` 记录"判这条时基于哪版案例库"。
- **知识库版本接线**：`cases.json` 的 `version` 加载进 `KnowledgeBase.kb_version`，每次入库 patch+1；
  `/health` 返回 `kb_version`。
- **前端不再猜**：`adapter.js` 删除 `locate()` 原文反查，直接使用后端 `turn/speaker`；
  `report.js` 曲线优先读 `report.timeline`、证据表读 `turn/speaker`；`app.js` 知识库版本读 `/health`；
  `index.html` 去掉写死的 `v1.2.3` / 待审 `2`，改为"—"。
- **文档**：T-18 任务单、ADR-0010、本回执；修正 `docs/agents/技术栈与架构决策.md` 里 ADR-0009 那行插断表格的问题，并补齐 §2 的 ADR-0006~0010。

## 没做完

1. **告警列表前端还没接**：页面刷新时会话本身也会清空（没有会话持久化），只补列表会变成"有告警、没对话"。
   接口已就绪，接入需要先决定"会话 id 与对话内容是否一起持久化"，另开单。
2. **逐轮快照只在进程内存**：服务重启即清空（与告警、会话同口径）。要跨重启得做会话/快照落盘，属另一单。
3. **我方消息仍未参与打分**：`speaker=me` 的证据只用于展示与受害状态，不进加权（改这个要重算权重与消融表）。
4. **FR-4.2 / FR-4.3 仍暂缓**（人工审核开关），覆盖表保留 1 条警告，与本单无关。

## 下次接手

- **入口**：`engine.detect_text(text, session_id, role, turn, speaker)`；轮次快照在 `SessionState.rounds`；
  报告映射在 `report_builder.build_report(..., rounds=, kb_version=)`。
- **口径别改**：`turn` = 对话第几条消息（双方合计），由调用方给；`speaker` 只标来源，不影响分数。
- **加字段先看 ADR**：`docs/decisions/ADR-0010-证据轮次与逐轮快照.md`，里面写了代价与推翻条件。
- **前端注意**：`state.serverReport` 的形状是 `{report: {...}}`，读通知/曲线/版本都要先 `.report`（本次修了旧路径）。

## 怎么验收

```powershell
$p = 'C:\Users\Lenovo\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe'
& $p -m pytest                                  # 167 passed
& $p -m ruff check .                            # All checks passed!
& $p scripts/docs.py check                      # OK 阻断 0 / 警告 1（FR-4.2/4.3 未认领）
scripts\start.cmd                               # 另开终端
& $p scripts/smoke.py                           # 6/6 全部通过
```

手工三条（对着 `http://127.0.0.1:8000/docs` 点）：

1. `POST /api/v1/detect/text`，body 带 `"turn":3,"speaker":"them"` → 证据里出现 `turn=3 / speaker=them`。
2. 连发 3 轮后 `GET /api/v1/report/<session_id>` → `timeline` 3 行，分数与三次返回一致，`kb_version` 与 `/health` 一致。
3. `GET /api/v1/alerts?session_id=<sid>&level_min=3` → 只回该会话的 L3 告警。
