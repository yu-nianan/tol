---
title: T-19 运行时库落地回执（队长）
owner: 队长
status: final
last_updated: 2026-11-29
summary: 把 T-14 的 storage.py 合进 main，重启后报告/告警/确认回写/统计都还能用；顺带补上 T-18 的 rounds/kb_version
audience: human
depends_on: [../INDEX.md, ../tickets/T-14-运行时库-队长.md, ../decisions/ADR-0011-运行时库.md, ../modules/存储.md]
---

# T-19 交付回执

## 做了什么

- **捡回 T-14**：`app/pipelines/storage.py` 落进 main（建表 + `schema_version` + 会话/消息/告警/统计），
  engine 增加 `_hydrate()` / `_persist()`，`GET /alerts/{id}` 走 `engine.get_alert()`。
- **与 T-09 合并**：`memory/store.py` 改成 `Storage` 的薄适配器，保留 8 个方法签名（画像/冷却零改动）；
  `messages` 保留 `role`（T-14 原版没有，照抄会坏上下文摘要）。
- **补 T-18 字段**：`sessions` 增加 `stage_index / rounds / kb_version`，`alerts` 增加 `kb_version / acked_at`；
  `SCHEMA_VERSION` 升到 2，`_migrate()` 只 `ADD COLUMN`，老库启动时自动补齐。
- **库文件**：`data/app.db`（`APP_DB_PATH` 可覆盖，`RESET_DB=1` 可重置）；旧 `memory.sqlite3` 不再使用、不迁移。
- **测试隔离**：新增 `tests/conftest.py`，把 `APP_DB_PATH` 指到临时目录，跑测试不写 `data/app.db`。
- **文档**：T-14 任务单改为 `covers: []`、`supports: [FR-1.5, FR-2.6]`（避免与 T-09 双主责）；
  新增 ADR-0011、更新模块文档 `docs/modules/存储.md` 与技术栈决策表。

## 没做完

1. **页面对话不会恢复**：后端能恢复报告与告警，但 `frontend` 的 `state.conv` 仍在内存，刷新后对话区是空的。
   要连对话一起恢复，得前端把会话 id 与对话存起来，另开单。
2. **落盘没有留存/清理**：内容已脱敏，但没有按天数清理的定时任务（`purge_before` 未做）。
3. **旧库不迁移**：`data/memory.sqlite3` 里的历史消息不再可查（演示环境无真实数据，接受）。
4. **写放大未压测**：每轮重写整段 JSON，10 并发下的 P95 还没复测（T-12 的压测单里补）。

## 下次接手

- **入口**：`Storage`（`app/pipelines/storage.py`）是唯一 SQL 层；`MemoryStore` 只是适配器，
  加新查询请加到 `Storage`，别在适配器里写 SQL。
- **加字段的姿势**：`SCHEMA` 改 + `SCHEMA_VERSION` +1 + `_MIGRATIONS` 补列，三处一起改；
  然后跑 `python -m pytest tests/storage tests/test_restart_recovery.py tests/test_api.py -q`。
- **别直接连 `data/app.db` 演示**：演示前想清空就 `RESET_DB=1` 启动一次，或删文件；
  测试永远走 `tmp_path` / `APP_DB_PATH`。
- **T-14 旧分支**：`feature/decision-runtime-storage` 已完成使命，合入后可以删。

## 怎么验收

```powershell
$p = 'C:\Users\Lenovo\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe'
& $p -m pytest                                  # 181 passed
& $p -m ruff check .                            # All checks passed!
& $p scripts/docs.py check                      # OK 阻断 0 / 警告 1（FR-4.2/4.3 未认领）
scripts\start.cmd                               # 另开终端
& $p scripts/smoke.py                           # 6/6 全部通过
```

**真重启演示**（这次的核心证据）：

```text
1) POST /api/v1/detect/text ×2，session_id=demo-persist，记下 alert id
2) Ctrl+C 停服务 → 重新 scripts\start.cmd
3) GET /api/v1/report/demo-persist → 200，timeline 2 行，kb_version 与 /health 一致
4) GET /api/v1/alerts?session_id=demo-persist → 1 条，kb_version 一致
5) POST /api/v1/alerts/{id}/ack → 200；再重启一次，GET 该告警 status=acked
6) GET /api/v1/stats → sessions/messages/alerts 为库内真实计数
```
