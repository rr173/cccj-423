# 补测预约与联组改签 — 需求/实现/测试对照

| 题目要求 | 实现位置 | 自动化验证 |
| --- | --- | --- |
| 开轮指定现有正式成绩发布编号与总分线，之后发布不改名单 | `MakeupService.open_round()` 读 `GradingService.publication_view()` 快照，把总分严格低于分数线的学生写入 `makeup_eligible` 并永久冻结 | `test_round_freezes_eligible_list_from_publication`（开轮后再发布 `PUB-MAKEUP-2`，名单不变） |
| 只有该发布中总分低于线的学生可参加 | 资格判断 `_eligible()` 查冻结表，否则 `StudentNotEligible` | `test_booking_rules_and_voucher_numbers`、HTTP `test_full_makeup_flow_over_http` |
| 每轮最多 40 个可单独预约席位，唯一编号 + 开场/结束分钟 | `_clean_seats()` 校验数量、唯一编号、`0<=opens<closes`；`makeup_seats` 表 `PRIMARY KEY(seat_no)` | `test_seat_validation_and_limit` |
| 服务端单调推进整数分钟；开场分钟停止预约/改签 | `makeup_meta.clock_minute` + `advance_clock()/_tick()` 拒绝回拨；预约与改签比较 `opens_at<=minute` 抛 `SeatNotOpen` | `test_clock_is_monotonic`、`test_booking_rules_and_voucher_numbers`、HTTP 时钟回拨用例 |
| 合资格且无有效预约者预约空席；一人至多一个有效预约；已到场不能再约 | `book_seat()` 依次校验资格、窗口、占席、方案保留、到场、已有预约；部分唯一索引 `uniq_held_student/uniq_held_seat` | `test_booking_rules_and_voucher_numbers`、`test_concurrent_bookings_have_one_serial_explanation` |
| 开场前可取消本人当前预约 | `cancel_reservation()` 校验窗口后置 `CANCELLED`；若在待确认方案中则同时作废该方案但只取消本人预约 | `test_cancel_before_opening_frees_seat`、`test_cancelling_original_reservation_voids_only_that_student` |
| 到场次结束仍未到场的预约失效 | `_sweep()` 在每次推进时把 `closes_at<=minute` 的 HELD 预约置 `EXPIRED` | `test_unchecked_reservation_expires_when_session_closes`、`test_restart_sweeps_due_schemes_and_reservations` |
| 联组改签：不同学生 + 各自偏好目标；持未开场预约、不在其他待确认方案；目标不含原席 | `create_group_reassignment()` 逐人校验重复学生、HELD 预约、原席/目标席开场、`_pending_scheme_of()`、原席命中目标报错 | `test_scheme_rejects_own_seat_target_and_pending_participant` |
| 未入选者留原席，不挤走未参加者；可用空席或同组获选者腾出的原席，允许互换/接力 | `_solve()` 仅允许 `empty_available` 或参与组原席；`leaf_feasible()` 要求被取的原席主人也在获选集合；非参与组席位直接跳过 | `test_not_moving_ranks_after_every_target_and_non_participant_kept`、`test_group_reassignment_swap_and_relay_choice`、`test_solver_white_box_choice_rules` |
| 选改签人数最多；同数按提交顺序逐人比较、越靠前目标越优先、不改签排在所有目标之后 | `_solve()` 带剪枝 DFS，先按 `best_count` 最大化人数，再按学生顺序的偏好秩（含末尾“不改签”）字典序取最早 | `test_max_count_then_lexicographic_preference_order`、`test_solver_white_box_choice_rules`（A–I） |
| 没人能改签时不留变更或保留 | 求解为空时只写 `GROUP_REASSIGNMENT_NOOP` 事件并返回 `scheme_created=false`，不插方案/席位保留 | `test_not_moving_ranks_after_every_target_and_non_participant_kept` |
| 只给获选人一份共同待确认方案，列原席与目标席 | `makeup_schemes.moves_json` 仅存获选人的 `{from_seat,to_seat,preference_rank}`；`scheme_view()` 返回共同方案 | `test_group_reassignment_swap_and_relay_choice` |
| 待确认期原预约有效；方案空席不给别人预约/改签；其他不冲突业务可办 | 空席写入 `makeup_scheme_seats`（含 `RESERVED_EMPTY` 角色）；`book_seat()` 经 `_seat_held_by_scheme()` 抛 `SeatReserved`；无关节位/学生仍可办理 | `test_group_reassignment_swap_and_relay_choice`、`test_rejection_voids_scheme_and_releases_held_empty_seat`、演示 [8] |
| 实际截止 = 管理员截止与所有原席/目标席开场分钟的最早值；不能在该分钟或之后建立，到点失效 | `effective_deadline=min(...)`；建立时 `minute>=deadline` 抛 `SchemeExpired`；`_sweep()` 到点置 `EXPIRED` | `test_scheme_cannot_be_created_at_or_after_effective_deadline`、`test_scheme_expires_on_effective_deadline_and_late_confirm_is_dead` |
| 获选人可确认/拒绝；重复确认不重复改变状态 | `makeup_confirmations` 主键 `(scheme,student)`；`confirm_scheme()` 对已有 CONFIRMED 直接返回当前视图 | `test_full_confirmation_applies_swap_with_new_vouchers_once`、HTTP 重复确认用例 |
| 全部获选人截止前确认才一次性换成新预约 | `_apply_scheme()` 单事务内先把旧 HELD 置 `SUPERSEDED` 再插新 HELD；仅在确认集合等于参与集合时触发 | `test_full_confirmation_applies_swap_with_new_vouchers_once`、`test_concurrent_confirmations_apply_exactly_one_swap` |
| 拒绝/取消/到期整组不生效并释放保留空席；取消只取消提出者 | `_void_scheme()` 删 `makeup_scheme_seats` 释放保留；`reject_scheme()` 置 `REJECTED`；取消路径置 `CANCELLED` 且仅取消本人预约 | `test_rejection_voids_scheme_and_releases_held_empty_seat`、`test_cancelling_original_reservation_voids_only_that_student`、`test_scheme_expires...` |
| 失效方案的迟到确认不影响新方案/新预约 | 非 PENDING 方案确认抛 `SchemeExpired/SchemeNotPending/SchemeAlreadyDecided`，不写新状态 | `test_scheme_expires_on_effective_deadline_and_late_confirm_is_dead`、`test_rejection_voids_scheme_and_releases_held_empty_seat` |
| 每次预约和成功改签都有新凭证编号；部分确认不发新凭证 | 凭证 `VCH-{round}-{id_seq}` 在预约与 `_apply_scheme()` 插入新行时新取序号；确认未齐时不动预约表 | `test_full_confirmation_applies_swap_with_new_vouchers_once`、HTTP 流程 |
| 开场至结束前凭当前编号到场，重复办理返回原记录 | `check_in()` 校验窗口 `[opens,closes)`、凭证等于当前 HELD 凭证；`makeup_checkins.student_id UNIQUE`，重复返回 `replayed=true` | `test_checkin_window_idempotency_and_voucher_rotation`、HTTP 重复到场用例 |
| 改签生效后旧编号不能到场，即使以后订回原席 | 旧 HELD 行变 `SUPERSEDED`；`check_in()` 只认当前行凭证，旧凭证抛校验错误 | `test_checkin_window_idempotency_and_voucher_rotation`、`test_checkin_requires_current_voucher` |
| 后端入口：查当前预约、方案及确认进度、到场记录 | HTTP `GET /api/makeup/reservations`、`/schemes[/{id}]`、`/checkins`；CLI `reservations/scheme-show/checkins`；服务层同名查询 | `tests/test_makeup_http.py`、CLI 演示 `run_makeup_demo.sh` |
| 并发可按一个先后顺序解释 | 所有写方法取同一 `RLock` 并在 `BEGIN IMMEDIATE` 事务内执行；序号在事务内单调分配 | `test_concurrent_bookings_have_one_serial_explanation`、`test_concurrent_confirmations_apply_exactly_one_swap`（连跑稳定） |
| 重启后可继续办理待确认方案，外部看不到部分改签 | 全部状态为耐久 SQLite 行（WAL+FULL）；新进程 `MakeupService(...)` 直接读回 PENDING 方案与确认；换席只在单事务提交后可见 | `test_pending_scheme_survives_restart_and_applies`、演示 [8] |
| 保留原有出卷、发卷与成绩业务 | 新模块只新增 `makeup.py/makeup_cli.py/makeup_server.py/makeup_demo.py` 与独立 `makeup.db`，不改既有表/接口 | 既有 78 个测试全量通过（`test_core/concurrency/crash_recovery/distribution/grading/grading_http/http_api`） |
