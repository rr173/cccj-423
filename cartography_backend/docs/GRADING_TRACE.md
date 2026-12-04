# 判卷、勘误、复核与成绩发布对照

| 题目要求 | 实现位置 | 自动化验证 |
| --- | --- | --- |
| 教务录入卷号及逐题格号答案，允许空答 | `GradingService.register_answer_sheet`；`_normalise_answers` 把空答存为缺省 | `test_answer_sheet_is_registered_once_and_blank_is_allowed`、`test_unlisted_cells_and_blank_answers_score_zero` |
| 同一卷号原始答卷只登记一次；原样重送取回已有登记，内容不同拒绝 | `answer_sheets` 主键 + `answer_checksum`；`replayed=True`；`AnswerSheetConflict` | 同上、`test_sheet_may_arrive_before_issuance_is_confirmed_but_scores_may_not` |
| 答卷可先到；只有教务确认该卷实际发给某学生，才可按该笔发卷的学生/印发号/地图版出分 | `Academy.confirmed_issuance`（仅 `CONFIRMED`）；`_evaluate_sheet` 从发卷取学生/印发号/地图版 | `test_sheet_may_arrive_before_issuance_is_confirmed_but_scores_may_not`、`test_sheet_before_issuance_keeps_order_of_registration` |
| 每个印发号及地图版有自己的评分规则 | `score_rules` 唯一键 `(exam, issue_no, map_edition_id, version)`；`create_rule` | `test_rule_is_per_issue_and_map_edition` |
| 每题固定题号与整数满分 | `exam_questions`；`register_questions`；`_validate_full_scores` | `test_rule_points_must_be_integer_within_full_score`、示例 CLI |
| 规则为不同格号规定 0..满分整数得分；未列出格号与空答计零分 | `_validate_mapping`；`_auto_score_for` | `test_unlisted_cells_and_blank_answers_score_zero` |
| 改正地图本身不改变已印纸卷判分依据 | 规则按 `issue_no+map_edition_id` 存，与地图补正解耦；发卷确认固定 `map_edition_id` | `test_issuance_issue_and_edition_must_match_the_sheet`、演示 [0][2] |
| 教务可更正现有题满分与给分关系；保留可查的原规则 | `correct_rule` 写新 `score_rules` 版本 + 不可变 `errata`；`rule_view(旧 rule_id)` | `test_rule_correction_keeps_queryable_history` |
| 老师就一份答卷某一题提复核，看到原答案/当时满分/自动给分 | `review_rounds.snapshot_json`、`auto_score`、`full_score`；`review_view` | `test_review_snapshots_answer_full_score_and_automatic_score` |
| 教务可裁定 0..满分整数分作为该题实际得分 | `decide_review` 范围校验；`_evaluate_sheet` 用裁定分为 `actual_score` | `test_decision_becomes_the_actual_score_and_must_be_in_range` |
| 同卷同题同时只能有一轮待裁定 | `request_review` 检查 `PENDING`/`DECIDED` | `test_review_snapshots_answer_full_score_and_automatic_score` |
| 待裁定的题不能出正式成绩 | `_evaluate_sheet(require_formal=True)` 抛 `QuestionPendingReview`；发布拒 | `test_pending_review_blocks_formal_publication` |
| 复核开启后勘误改变该题满分或该原答案自动得分，已作/未作裁定都失效，即使后来改回 | `correct_rule` 对 `PENDING`+`DECIDED` 轮次调用 `_round_voided_by_change` → `VOIDED`；`decide_review` 拒迟到 | `test_erratum_changing_the_same_answer_voids_decision_even_if_restored`、`test_unfinished_decision_cannot_take_effect_after_erratum` |
| 该题显示待重新复核，须基于现行规则重开并裁定 | `reopen_review` 只在 `VOIDED` 时开新一轮（快照现行规则） | `test_reopen_under_current_rule_then_decide` |
| 只改该题其他答案给分时，本答卷复核照常有效 | `_round_voided_by_change` 只比较该 `cell_no` 的自动得分与满分 | `test_erratum_changing_q1_other_answer_keeps_sheet_review`、`test_erratum_without_any_sheet_effect_keeps_decision` |
| 没申请复核的题按现行规则自动给分 | `_evaluate_sheet` 对无 `DECIDED` 轮的题用 `_auto_score_for` | `test_unlisted_cells_and_blank_answers_score_zero` |
| 发布指定本场一批卷号，全部能出分才能发布 | `publish_batch`/`_recheck_batch` 重算全部卷号；缺项抛 `PublicationNotReady`/`QuestionPendingReview` | `test_pending_review_blocks_formal_publication`、`test_prepare_is_all_or_nothing_when_a_roll_cannot_be_graded` |
| 每个发布编号固定该批学生/卷号/分项/总分/采用规则/复核结果 | `publications` 行 + `details`（items/rule_id/round_id/source）+ sha256 | `test_published_snapshot_records_rule_and_review_basis`、`test_publication_number_query_returns_original_snapshot` |
| 准备一批可分次处理，期间受理规则更正与复核 | `prepare_batch` 追加同一 `batch_id`，整批重算后写一个 `prepared_basis` | `test_batch_preparation_and_publication`、`test_prepare_allows_pending_review_but_publish_requires_it_decided` |
| 发布须纳入已生效且关系到本批的变化，或拒绝，不能拼不同时间依据 | 严格发布在同一锁内重算并比对 `basis_checksum`；`PublicationBasisChanged` | `test_effective_relevant_erratum_after_preparation_refuses_publication`、`test_review_decision_after_preparation_refuses_strict_publication` |
| 与本批无关的更正/复核不能阻止发布 | `basis_checksum` 只含该卷有效分项/复核身份；无关规则变化不影响 | `test_preparation_does_not_block_unrelated_work`、`test_pending_review_on_a_roll_outside_the_batch_does_not_block`、`test_unrelated_issue_erratum_does_not_block_publication` |
| 重启后上一编号仍可查询，待发布的部分结果不可见 | `publications` 惰性快照；`publication_view` 校验 checksum；未发布只有 `batch_view` | `test_publication_survives_restart_and_unpublished_parts_stay_invisible`、`test_batch_can_be_extended_after_restart` |
| 提供本地后端入口和可复跑用例，模拟纸卷答案录入 | `carto.grading_server`、`carto.grading_cli`、`carto.grading_demo`、`scripts/run_grading_demo.sh` | `tests/test_grading.py`（27）、`tests/test_grading_http.py`（1）、`scripts/run_grading_demo.sh` |
