# 需求—实现—测试对照

| 题目要求 | 实现位置 | 自动化验证 |
| --- | --- | --- |
| 两个互相独立的分页器，各有数据盘、格式不同 | `carto/pagers.py:208` 的 `Pager`；`JsonLinesFormat` 与 `LengthPrefixedTsvFormat`；数据目录分别为 `pagers/pager-a/entries.jsonl`、`pagers/pager-b/entries.lpts` | `tests/test_core.py::test_two_pagers_use_different_durable_formats_and_parallel_paper` |
| 补正可改街口所属格或删除标记 | `CorrectionRequest`、`MOVE/DELETE`；`ControlPlane.apply_correction()` | `test_cross_pager_move_new_edition_but_old_issue_pins_v0`、`test_delete_marker_is_honored_by_new_unit_edition` |
| 影响学习单元按版号出图 | `Topology.affected_units()`；提交时只更新受影响单元的 `unit_editions` | `test_same_pager_move_only_affects_relevant_units`、跨盘移动测试中的 `affected_units` |
| 教师按多个格生成拼图试卷 | `carto/exam.py:52` 的 `ExamBuilder.build()`；返回 `ExamPaper`、计数、校验和、文本渲染 | 全部试卷测试；CLI `exam --text` |
| 任一坐标只从该版所属分页器读 | `Topology.pager_for_cell()` 每格固定路由一个 pager；`ExamBuilder.read_cell` 只调用该 pager | 并行测试断言 `query_traces` 同时含 `pager-a/pager-b`；HTTP 直接读 B2 v1 |
| 同一拼图不漏、不重叠已改籍街口 | 版本化事件归约 + `ExamBuilder` 的 `corner_id` 唯一性校验 + `verify_corr_id` | 跨盘移动、删除、6 街口并发测试；最终位置字典与唯一 ID 断言 |
| 跨格补正成功后新试卷用新版 | 控制端 `COMMIT_CORRECTION` 是发布点；单元当前指针切换到新 `Edition` | `test_cross_pager...` 中断言新试卷 `v1` 和 B2 位置 |
| 旧印发号继续读原格图 | `IssueRegistry`/journal 的 `ISSUE_REGISTERED`；`ISSUE-PRINT-001 -> v0`；旧事件不可变，`visible_edition_ids=("v0",)` | 多个测试在补正/删除后仍用 `ISSUE-PRINT-001` 读到 A1/A2 原始位置 |
| 读者运行中不得对两个分页器取得共同锁 | 无跨 pager 共享锁；每格读任务只进入一个 `Pager`；`Pager.read_cell` 仅在短索引锁内复制事件元组 | `test_parallel_cell_queries_overlap_and_slow_read_does_not_block_pager_write`；10 个慢读线程测试 |
| 读请求开始后冻结版号，再慢慢读取 | `ControlPlane.freeze_exam()` 先冻结 `Edition` 与 `visible_edition_ids`；`Pager.read_cell(slow_seconds=...)` 可延迟 | `test_many_frozen_readers_keep_old_issue_while_correction_is_blocked`、慢读并行耗时测试 |
| 新补正与无关格读写继续 | 控制端按街口 `KeyedLocks`；pager 锁只保护本盘追加/索引；试卷并行 | 6 个不同街口并发补正；崩溃期间 pager-a 处理 `C-GAMMA` |
| 至多每条街口跨片更正串行 | `KeyedLocks.acquire("corner:{corner_id}")`；同街口第二个过期请求冲突 | `test_stale_expected_cell_is_conflicted_and_marked_failed`；并发测试中每街口仅一个补正 |
| 单分页器在条目写入后、元数据落盘前被杀死并重启 | 写路径先 `flush+fsync` 数据，再经 `CrashPlan` 注入 `after_data_before_metadata`；`Pager.open()` 重放日志、重建 metadata | `test_pager_killed_after_data_before_metadata_restarts_and_resumes` |
| 另一分页器仍可接受未涉及补正 | 崩溃目标为 `pager-b`；只涉及 `A1/A2` 的 `C-GAMMA` 走 `pager-a` 并提交 | 同上测试 |
| 辨别旧版尚未移除、新版已转籍、根本未生效 | `ControlPlane.derive_phase()` 输出 `NOT_EFFECTIVE/OLD_STILL_PRESENT/NEW_TRANSFERRED_DURABLE/AWAITING_COMMIT/COMMITTED/FAILED`；`inspect_corner()` 聚合两盘事件 | `test_blocked_saga_exposes_new_durable_phase_but_does_not_publish`、两个崩溃恢复测试 |
| 等待恢复期间不得拼接部分补正 | 试卷只能读已发布 `Edition`；读取按提交历史 `visible_edition_ids` 过滤，未提交版事件不可见 | 崩溃后等待试卷仍为 v0；无关后提交版 `v2` 也不泄露中断的 `v1` |
| 没有跨盘事务，可增加控制端 | `ControlJournal` 单盘 append/fsync；Saga 每步 checkpoint；pager 操作确定性 `op_id` 幂等 | 崩溃后 `recover_pending()`；`test_crash_after_metadata_before_ack...`；整根重开测试 |
| 提供复跑断点 | journal 的 `CHECKPOINT` 事件与 `correction.checkpoints`；CLI `recover`、API `/api/recover`、`/api/corrections/{id}/resume` | `test_full_control_and_pager_process_reopen_resumes_from_checkpoint` |
| 提供并行查询 | `concurrency.parallel_map` + `ThreadPoolExecutor`；HTTP/CLI 均支持 `parallel` | 4 格慢读并行耗时小于串行下界；HTTP 测试 |
| 后台可通过接口使用 | `carto/server.py` 提供 JSON HTTP API；`carto/cli.py` 提供命令行 | `tests/test_http_api.py`；人工 curl 全链路与 HTTP 故障恢复 |

## 故障窗口说明

1. `after_data_before_metadata`：原生数据帧已 fsync，`metadata.json` 尚未替换。重启后扫描数据日志即可恢复完整条目。
2. `after_metadata_before_ack`：数据和元数据均已 durable，但控制端尚未记录下一步 checkpoint 或尚未收到返回。重试时 `op_id` 命中已存在事件，不重复追加。

两种窗口都由自动化测试覆盖；演示命令 `./scripts/run_demo.sh` 会现场走第一种窗口。
