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

## 断网考场发卷与换场交接对照

| 题目要求 | 实现位置 | 自动化验证 |
| --- | --- | --- |
| 教务登记学生、初始考场、指定印发号及各考场实有纸卷 | `Academy.provision()`（`students/map_issues/rolls/rooms` 表）；`RoomNode.provision()` 下发各考场独立库 | `tests/test_distribution.py::DistributionTestBase.setUp`、CLI `academy provision` |
| 每张纸卷有唯一卷号和对应印发号，登记时钉住地图版，之后补正不影响 | 考场 `rolls(roll_no, issue_no)`；教务 `map_issues` 与 `students.map_edition_id`；`register_map_edition()` 只登记新印发号 | `test_happy_path_confirms_with_full_chain_and_pinned_edition`、演示 [13] |
| 各考场用各自持久化数据运行，断网不访问教务端、不共享存储 | 每考场独立 SQLite `rooms/<id>/room.db`、独立目录与锁；交互仅为签名信封文件和流水包 | `test_rooms_have_separate_databases_and_directories` |
| 模拟监考端和文件交接 | `RoomNode.issue_paper/transfer_out/receive_handoff`；`handoff.py` 的信封文件读写 | 全部 `HandoffTests`、`scripts/run_distribution_demo.sh` |
| 发卷同时核对本考场负责、印发号相符、纸卷在本考场且未发出 | `RoomNode.issue_paper()` 单 `BEGIN IMMEDIATE` 事务内四项检查 | `test_successful_issue_requires_all_four_conditions`、`test_issue_rejects_*` |
| 一名学生只能领一张 | `roster.issued_roll_no` + 事务检查 `StudentAlreadyIssued` | `test_one_student_one_paper_and_one_roll_one_issue` |
| 同一卷号只能发一次 | `rolls.status='ISSUED'` + `RollAlreadyIssued`；教务端全局 `ANOM_ROLL_REUSED` | `test_one_student...`、`test_roll_reuse_detected_as_anomaly` |
| 未领卷学生可换场；原考场此后停发 | `transfer_out()` 置 `custody='AWAY'`；再发卷抛 `NotCustodian` | `test_old_room_stops_issuing_after_transfer`、`test_cannot_transfer_an_already_issued_student` |
| 新考场接收后用自己库存发卷，可继续交接到下一考场 | `receive_handoff()` 置 `HELD`；多级 `previous_handoff_id` 链 | `test_chain_can_continue_to_next_room`、演示 [6] |
| 旧交接文件再次送达不能恢复已交出资格 | 信封 `handoff_id` 去重 + 链头 `previous_handoff_id` 校验 | `test_stale_envelope_cannot_restore_eligibility`、`test_receive_idempotent_and_ref_reuse_conflict` |
| 发卷与换场争用同一学生至多一项成功，未涉及学生继续 | 每操作一个 IMMEDIATE 事务、行级锁；不同学生不互相阻塞 | `test_issue_and_transfer_race_on_same_student_only_one_wins`、`test_parallel_operations_on_distinct_students_all_succeed`（连跑 5 次无 flake） |
| 操作有调用方编号；重启/丢回复后同编号同内容取回原结果，同编号不同内容拒绝 | `idempotency` 表按 `caller_ref` 存指纹与结果；`IdempotencyConflict` | `IdempotencyTests` 全部、`test_room_state_survives_restart` |
| 各考场独立上交流水 | `RoomNode.export_bundle()` 生成签名 `carto-room-ledger-bundle/v1` | `test_retransmitted_bundle_changes_nothing` 等 |
| 教务端可先收到发卷/后续换场再收到先前交接 | `ingest_bundle()` 按 `(room_id,event_id)` 幂等入库，任意顺序 `_reconcile_student` | `test_issuance_arrives_before_handoff_basis_shows_pending_then_confirms`、`test_academy_state_survives_restart_and_ingest_order_independence` |
| 已收到但缺交接依据的发卷显示待核，依据齐全后确认学生/卷号/印发号/实际考场/换场经过 | `STATE_PENDING`→`STATE_CONFIRMED`；`_custody_at_issuance()` 要求链上每环 `COMPLETE`；结果含 `handoff_path` | 同上两个测试、演示 [10][11] |
| 重传或换到达顺序不能制造第二次发卷或改掉已确认结果 | 已确认行冻结，只追加后期双发异常；事件去重 | `test_retransmitted_bundle_changes_nothing`、`test_roll_reuse_detected_as_anomaly`、`test_custody_conflict_when_issuing_room_never_held_student` |
| 尚无发卷记录的学生显示未收到发卷记录 | `STATE_NO_RECORD`；`reconciliation_summary()` 计入无状态行学生 | `test_student_with_no_issuance_shows_no_record` |
| 提供可本地运行入口和复跑用例 | `carto.distribution.cli`、`carto.distribution.demo`、`scripts/run_distribution_demo.sh`、`examples/distribution-manifest.json` | `scripts/run_distribution_demo.sh` 冒烟通过；33 个 unittest |
| 信封/流水防篡改、防伪造、防错考试 | `handoff.py` 与 bundle 的 sha256 校验和 + HMAC；`HandoffRejected/BundleRejected` | `test_tampered_envelope_is_rejected`、`test_forged_hmac_is_rejected`、`test_wrong_exam_envelope_rejected`、`test_bundle_with_bad_checksum_is_rejected` |

## 判卷/勘误/复核/成绩发布对照

见 [`docs/GRADING_TRACE.md`](GRADING_TRACE.md)。
