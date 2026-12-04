# 制图课练习地图后台（双分页器 + 控制端 Saga）

一个仅依赖 Python 3.11 标准库的参考后台，实现题目要求的全部关键语义：

- 两个互相独立、各有数据盘、磁盘格式不同的分页器：
  - `pager-a`：JSON Lines（`root/pagers/pager-a/entries.jsonl`）。
  - `pager-b`：大端长度前缀 + 转义 TSV 帧（`root/pagers/pager-b/entries.lpts`）。
- 位置补正可把街口从一个格改到另一个格，或删除标记；补正按街口串行。
- 教师按多个格生成并行拼图试卷；每个坐标只路由到该冻结版号可见历史中的所属分页器。
- 补正提交后，新学习单元试卷使用新版；旧印发号永久钉住旧版 `v0` 原格图。
- 读请求开始时冻结版号与可见版历史，之后可慢速读取；读者不获取两个分页器的共同锁。
- 控制端用追加日志和分步 checkpoint 做无跨盘事务的 Saga/复跑断点。
- 分页器可在“数据条目已 fsync、元数据尚未原子落盘”时被杀死；重启后重放原生日志，用确定性 `op_id` 幂等恢复。
- 可明确区分：补正未生效、旧格仍在、新格条目已落盘但未发布、全部跨盘步骤完成等待控制端提交、已提交。
- 等待恢复期间只允许读取已发布版号，绝不拼接未完成补正。
- 提供 CLI、JSON HTTP API、14 个自动化测试和端到端演示。

## 快速运行

```bash
cd /workspace/cartography_backend

# 端到端演示：包含跨盘补正、崩溃、重启、断点续跑、旧印发号验证
./scripts/run_demo.sh

# 断网考场发卷 + 换场交接 + 教务事后核对（纯本地、可复跑）
./scripts/run_distribution_demo.sh
PYTHONPATH=. python3 -m carto.distribution.demo

# 判卷 + 勘误 + 复核 + 成绩发布（叙事演示 + CLI 全链路，纯本地、可复跑）
./scripts/run_grading_demo.sh
PYTHONPATH=. python3 -m carto.grading_demo

# 补测预约 + 联组改签 + 到场办理（叙事演示 + CLI 全链路，纯本地、可复跑）
./scripts/run_makeup_demo.sh
PYTHONPATH=. python3 -m carto.makeup_demo

# 全部测试（连续运行 5 次也已验证无并发 flake）
./scripts/run_tests.sh

# 启动 HTTP 后台
./scripts/serve.sh
# 判卷/成绩发布 HTTP 后台（同一数据根，另含模拟纸卷发卷端点）
./scripts/serve_grading.sh ./distdata
# 补测预约/联组改签 HTTP 后台（同一数据根，复用成绩发布快照）
./scripts/serve_makeup.sh ./distdata
# 或：
PYTHONPATH=. python3 -m carto.cli serve --root ./cartodata --host 127.0.0.1 --port 8000
PYTHONPATH=. python3 -m carto.grading_server --root ./distdata --port 8010
PYTHONPATH=. python3 -m carto.makeup_server --root ./distdata --port 8020
```

判卷服务要求数据根已由发卷子系统完成登记与发卷确认（可用 `room issue` 模拟纸卷实发，
再 `room export` + `academy ingest` 让教务确认）；`room issue` 同样强制
“本考场负责/印发号相符/纸卷在本考场/未发出且学生未领卷”。

不安装任何第三方依赖。测试使用临时目录，不会修改项目外数据。

## 常用 CLI

```bash
# 初始化默认拓扑和 6 个示例街口
PYTHONPATH=. python3 -m carto.cli init --root ./cartodata

# 按学习单元当前版生成多格拼图（并行查询）
PYTHONPATH=. python3 -m carto.cli exam \
  --root ./cartodata --cells A1,A2,B1,B2 --unit U-PUZZLE --text

# 使用旧印发号生成试卷；无论之后补正多少次，都读 v0
PYTHONPATH=. python3 -m carto.cli exam \
  --root ./cartodata --cells A1,A2,B1,B2 --issue ISSUE-PRINT-001 --text

# 提交跨格移动补正：C-ALPHA 从 pager-a 的 A1 改籍到 pager-b 的 B2
PYTHONPATH=. python3 -m carto.cli correct \
  --root ./cartodata --corner C-ALPHA --operation move \
  --expected A1 --target B2 --reason "坐标跨格"

# 删除 A1 中的错误标记 C-BETA
PYTHONPATH=. python3 -m carto.cli correct \
  --root ./cartodata --corner C-BETA --operation delete --expected A1

# 查看状态 / 恢复所有中断补正
PYTHONPATH=. python3 -m carto.cli status --root ./cartodata
PYTHONPATH=. python3 -m carto.cli recover --root ./cartodata
```

## HTTP API 示例

```bash
curl -s http://127.0.0.1:8000/health

curl -s -X POST http://127.0.0.1:8000/api/exams \
  -H 'Content-Type: application/json' \
  -d '{"cells":["A1","A2","B1","B2"],"unit_id":"U-PUZZLE"}'

curl -s -X POST http://127.0.0.1:8000/api/corrections \
  -H 'Content-Type: application/json' \
  -d '{"corner_id":"C-ALPHA","operation":"MOVE","expected_cell_id":"A1","target_cell_id":"B2"}'

curl -s -X POST http://127.0.0.1:8000/api/exams \
  -H 'Content-Type: application/json' \
  -d '{"cells":["A1","A2","B1","B2"],"issue_no":"ISSUE-PRINT-001"}'
```

主要端点：

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| GET | `/api/topology` | 分页器、格、学习单元拓扑 |
| GET | `/api/units` | 学习单元及其当前版号 |
| POST | `/api/corrections` | 提交并应用补正 |
| GET | `/api/corrections/{id}` | 查询补正状态与可辨别阶段 |
| POST | `/api/corrections/{id}/resume` | 从断点复跑单个补正 |
| POST | `/api/recover` | 恢复全部未完成补正 |
| POST | `/api/pagers/{id}/restart` | 重启单个分页器并重建索引 |
| GET | `/api/pagers/{id}/status` | 分页器磁盘/日志状态 |
| GET | `/api/pagers/{id}/cells/{cell}/records?edition=v1` | 单格版本化读取 |
| POST | `/api/issues` | 登记新的印发号到指定版号 |
| GET | `/api/issues/{no}` | 查询印发号钉住的版号 |
| POST | `/api/exams` | 并行生成拼图试卷 |
| GET | `/api/corners/{id}` | 聚合街口已提交位置、两盘事件和补正阶段 |
| POST | `/api/faults` | 教学/测试用故障注入 |

## 默认拓扑

| 格 | 所属分页器 | 格式 | 初始街口 |
| --- | --- | --- | --- |
| `A1` | `pager-a` | JSON Lines | `C-ALPHA`、`C-BETA` |
| `A2` | `pager-a` | JSON Lines | `C-GAMMA` |
| `B1` | `pager-b` | 长度前缀 TSV | `C-DELTA`、`C-EPSILON` |
| `B2` | `pager-b` | 长度前缀 TSV | `C-ZETA` |

学习单元：

- `U-GEO-1`：`A1,A2`，制图课一班老城拼版。
- `U-GEO-2`：`B1,B2`，制图课二班新区拼版。
- `U-PUZZLE`：四个格，综合拼图试卷。

补正影响范围由旧格和目标格与学习单元格集合的交集计算；只有受影响单元的当前指针会在控制端提交时切换到新版。

## 关键设计

### 1. 版号冻结与发布可见历史

`v0` 是初始种子版。每次补正提交时先分配一个草稿版号（例如 `v1`），Saga 中写入的分页器事件携带该版号，但该版尚未发布。

控制端在提交点为新版计算 `visible_edition_ids`：按**实际提交顺序**包含此前已发布版和当前版，而不是简单按草稿分配序号做 `seq <= N` 截断。这样即使：

1. 街口 A 的跨盘补正先提交但卡在中间；
2. 街口 B 的无关补正后提交并成功；

B 的新版试卷也不会因为 A 的事件序号更小而读到 A 的半成品。A 稍后提交时，其可见历史会包含已经提交的 B。

试卷请求一开始由 `ControlPlane.freeze_exam()` 解析并冻结：

- `issue_no` → 持久化的旧印发号版号；
- `unit_id` → 学习单元当前已提交版；
- `edition_id` → 显式已发布版。

未发布草稿版直接返回 `EditionNotPublished`。

### 2. 多格并行读取，无两盘共同锁

`ExamBuilder` 对去重后的格使用 `ThreadPoolExecutor` 并行查询。每个格通过 `Topology.pager_for_cell()` 只路由到一个分页器；每个读任务只调用一个 `Pager.read_cell()`。

`Pager.read_cell()` 在极短索引锁内复制不可变事件元组，随后释放锁；`slow_read_seconds` 模拟慢读时不持有分页器锁，也不持有控制端状态锁。写操作只使用该分页器自己的锁。系统中不存在跨两个分页器的共享锁或全局读锁。

试卷组装后还会校验同一 `corner_id` 不能出现在两个格中；启用 `verify_corr_id` 时会额外验证移动街口出现在目标格且不再出现在旧格、删除街口不再出现。

### 3. 跨盘补正 Saga 与复跑断点

一次移动补正的步骤为：

1. `CORRECTION_SUBMITTED`：控制端 journal 持久化请求、草稿版号和幂等键。
2. `CHECKPOINT:PLAN`：记录旧格/旧盘、目标格/目标盘、受影响单元。
3. `TARGET_WRITTEN`：向目标格所属分页器写 `UPSERT` 事件；`op_id={corr_id}:target`。
4. `SOURCE_REMOVED`：向旧格所属分页器写同版 `TOMBSTONE`；`op_id={corr_id}:source-remove`。旧版 `v0` 的原始事件永不修改或删除。
5. `COMMIT_CORRECTION`：控制端单文件追加/fsync 提交新版、街口最新索引、受影响单元当前指针。该事件是读者可见性切换点。

删除补正跳过目标写入，只写旧格墓碑。

所有分页器写操作按确定性 `op_id` 幂等。重试时若日志中已有该 `op_id`，分页器直接返回已存在事件并补存元数据，不会产生重复街口。控制端 `recover_pending()` 可从 journal 中最后 checkpoint 继续。

同一街口的补正由 `KeyedLocks` 按 `corner:{corner_id}` 串行；不同街口使用不同锁，因此不同格的新补正和读写可以并发。过期的 `expected_cell_id` 会得到 `ConflictError`，对应补正标记为 `FAILED`，不会覆盖已提交转籍。

### 4. 单分页器杀死/重启

每个分页器目录包含：

- 原生格式追加日志：数据条目；
- `metadata.json`：可重建的索引/操作清单；
- 写路径：追加编码帧 → `flush` → `os.fsync` 数据文件 → 故障点 → 更新内存索引 → 临时文件 + `os.replace` 原子写 `metadata.json` + fsync 目录。

测试用 `CrashPlan` 在以下窗口注入 `PagerCrash`：

- `after_data_before_metadata`：条目已 durable，元数据未落盘；
- `after_metadata_before_ack`：元数据已 durable，调用方未收到确认。

重启时 `Pager.open()` 扫描完整原生日志并重建索引和元数据。若崩溃发生在 `pager-b`，`pager-a` 仍可提交只涉及 `A1/A2` 的无关补正；恢复 `pager-b` 后再续跑中断的 C-ALPHA。

### 5. 三种中间状态可辨别

`GET /api/corrections/{id}` 或 `ControlPlane.correction_view()` 返回 `phase`：

| phase | 含义 |
| --- | --- |
| `NOT_EFFECTIVE` | 补正未开始或已失败；已提交位置不变 |
| `OLD_STILL_PRESENT` | 只有计划/旧侧状态；已发布版仍显示旧格，或目标条目尚未 durable |
| `NEW_TRANSFERRED_DURABLE` | 新格 `UPSERT` 已在分页器日志落盘，但控制端尚未提交发布 |
| `NEW_TRANSFERRED_AWAITING_COMMIT` | 目标写入和旧格墓碑均已 durable，只差控制端提交 |
| `COMMITTED` | 新版已发布，新试卷使用新版；旧印发号仍钉旧版 |
| `FAILED` | 请求冲突或不可恢复错误，补正未生效 |

`GET /api/corners/{id}` 还会聚合两个分页器中该街口的全部事件，便于教学演示“它在旧版哪里、新版是否已转籍、补正是否根本未生效”。

## 测试覆盖

需求逐条对照见 [`docs/REQUIREMENTS_TRACE.md`](docs/REQUIREMENTS_TRACE.md)。

```bash
./scripts/run_tests.sh
```

14 个测试覆盖：

- 两种磁盘格式和文件帧；
- 多格并行试卷、顺序结果一致性和校验和；
- 跨分页器移动、同分页器移动、删除；
- 新单元版与旧印发号 `v0` 并存；
- 幂等提交、过期期望格冲突；
- 阻塞在 `TARGET_WRITTEN` 时的阶段观察和读者冻结 `v0`；
- 6 个不同街口并发补正后的最终位置、无重复和重开持久化；
- 10 个慢读线程在补正中间态读取旧印发号；
- 慢读不持有分页器锁、不阻塞并发写入；
- 数据写入后/元数据前崩溃、元数据后/ACK 前崩溃；
- 单盘重启、整根目录重开、checkpoint 续跑和幂等；
- HTTP API 全链路及崩溃恢复端点。

## 代码地图

```text
carto/
  model.py        领域对象、版号、补正、试卷 DTO、阶段常量
  errors.py       领域/存储错误
  durable.py     fsync 与原子 JSON 替换
  journal.py      控制端 append-only checkpoint journal
  concurrency.py  按 key 锁与并行 map
  pagers.py       两种格式适配器、Pager、崩溃注入、版本化读取
  exam.py         版号冻结、并行多格查询、拼图一致性校验
  control.py      控制端 bootstrap、Saga、恢复、状态视图
  bootstrap.py    默认学校拓扑和示例数据
  server.py       stdlib ThreadingHTTPServer JSON API
  cli.py          init/exam/correct/recover/status/serve/demo
  demo.py         可运行的完整教学叙事
  distribution/   断网考场发卷、换场交接、教务事后核对
    room.py       每考场独立 SQLite：发卷/换场/接收/幂等/流水
    academy.py    教务独立库：乱序摄入、待核->确认、异常对账、已确认发卷查询
    handoff.py    签名交接信封（sha256 + HMAC）与文件读写
    cli.py        academy/room 命令行入口
    demo.py       可复跑的离线端到端叙事
    errors.py     发卷/交接/判卷领域错误
  grading.py       判卷、勘误历史、复核轮次、成绩批次与发布快照
  grading_cli.py   questions/sheet/rule/review/score/batch/publish/publication
  grading_server.py 判卷与成绩发布 JSON HTTP API（含模拟纸卷发卷端点）
  grading_demo.py 纸卷录入 -> 判卷 -> 勘误 -> 复核 -> 发布 的可复跑叙事
  makeup.py        补测轮次、预约、联组改签方案、凭证与到场（独立 makeup.db）
  makeup_cli.py    clock/round/book/cancel/scheme/checkin/events 命令行入口
  makeup_server.py 补测 JSON HTTP API（默认 :8020）
  makeup_demo.py   预约 -> 联组改签 -> 确认/拒绝/失效 -> 到场 -> 重启续办 叙事
tests/            unittest 测试（地图后台 14 + 发卷 34 + 判卷/发布 30 + 补测 28，共 106）
scripts/          测试、演示、服务启动脚本
```

## 断网考场发卷与换场交接（`carto.distribution`）

在地图后台之外新增一套**完全离线**的发卷子系统，模拟监考端与文件交接，全程不依赖网络、不共享存储，只用 Python 标准库（含 `sqlite3`）。

### 数据布局与自治边界

```text
<root>/
  academy/academy.db                 教务端自己的持久化库
  academy/bundle-inbox/              各考场事后上交的流水包
  rooms/<room_id>/room.db            每个考场独立的 SQLite（独立目录、独立锁）
  rooms/<room_id>/inbox/             收到的交接信封（本考场自己留存）
  rooms/<room_id>/outbox/            生成的交接信封
  rooms/<room_id>/bundles/           本考场独立上交流水
```

- 每个考场用各自的持久化数据运行；断网时不访问教务端，考场之间也不共享存储，只交换签名 JSON 交接文件。
- 登记时记录学生、初始考场、指定印发号（钉住的地图版），以及每个考场实有纸卷的唯一卷号与印发号。地图之后继续补正，手里的纸卷仍按登记时的印发号/地图版处理。

### 发卷四项同时核对（在一个 `BEGIN IMMEDIATE` 事务内）

`room issue` 必须同时满足，否则监考端当场得到明确拒绝原因：

1. 学生当前**由本考场负责**（换场交出后即停发）；
2. 请求的**印发号与登记相符**；
3. 纸卷**在本考场库存**且属于该印发号；
4. 纸卷**尚未发出**，且该学生尚未领卷。

数据库约束与事务共同保证：**一名学生只能领一张、同一卷号只能发一次**；发卷与换场争用同一学生时至多一项成功，未涉及学生继续办理。

### 调用方编号（幂等）

发卷、换场、接收都带 `--caller-ref`（调用方编号）：

- 同编号 + 同内容：重启或回复丢失后重放，取回**原结果或原交接文件**，不产生第二条流水；
- 同编号 + 不同内容：直接 `IdempotencyConflict` 拒绝；
- 被规则拒绝的调用不占用编号，可用同一编号修正后重试。

### 换场交接与文件重放

- `room transfer` 只允许**未领卷**学生；生成带 `sha256` 校验和 + HMAC 签名的信封文件，旧考场随即停发该生。
- `room receive` 校验信封种类、考试绑定、校验和、HMAC、目标考场，并按 `previous_handoff_id` 校验交接链；新考场接收后用**自己的库存**发卷，也可继续把学生交接到下一考场。
- 旧交接文件再次送达（哪怕换调用方编号）会被链头去重拒绝，**不能恢复已经交出的发卷资格**；篡改/伪造/错考试的信封一律拒绝。

### 教务事后核对（乱序、重传安全）

- 各考场可独立 `room export` 签名流水包，教务端 `academy ingest` 接收，**允许先收到发卷或后续换场、再收到先前交接**。
- 摄入按 `(考场, 事件 id)` 幂等；依据未齐的发卷显示 **待核 `PENDING_REVIEW`**，交接链补全后自动转 **已确认 `CONFIRMED`**，给出学生、卷号、印发号、实际发卷考场、钉住地图版和完整换场经过。
- 重传或改变到达顺序不会制造第二次发卷，也不会改掉已确认结果；双发、卷号复用、错库存、印发号不符、无 custody 等记为永久 **异常 `ANOMALY`**；从无发卷记录的学生显示 **未收到发卷记录 `NO_RECORD`**。

### 发卷子系统 CLI

```bash
# 1) 教务登记并下发各考场独立库（清单见 examples/distribution-manifest.json）
PYTHONPATH=. python3 -m carto.distribution.cli --root ./distdata \
  academy provision --manifest examples/distribution-manifest.json

# 2) 考场发卷（带调用方编号）
PYTHONPATH=. python3 -m carto.distribution.cli --root ./distdata \
  room issue --room R1 --caller-ref CALL-1 \
  --student-id S-001 --issue-no PRINT-2026-A --roll-no P-A-001

# 3) 换场：生成签名信封 -> 新考场接收 -> 用新考场库存发卷
PYTHONPATH=. python3 -m carto.distribution.cli --root ./distdata \
  room transfer --room R2 --caller-ref CALL-2 --student-id S-003 --to-room R3
PYTHONPATH=. python3 -m carto.distribution.cli --root ./distdata \
  room receive --room R3 --caller-ref CALL-3 --envelope <交接文件路径>

# 4) 各考场独立上交流水，教务端乱序摄入并核对
PYTHONPATH=. python3 -m carto.distribution.cli --root ./distdata room export --room R3
PYTHONPATH=. python3 -m carto.distribution.cli --root ./distdata academy ingest --bundle <流水包路径>
PYTHONPATH=. python3 -m carto.distribution.cli --root ./distdata academy student --student-id S-003
PYTHONPATH=. python3 -m carto.distribution.cli --root ./distdata academy roll --roll-no P-B-003
PYTHONPATH=. python3 -m carto.distribution.cli --root ./distdata academy summary
```

完整可复跑脚本：[`scripts/run_distribution_demo.sh`](scripts/run_distribution_demo.sh)；叙事演示：`python3 -m carto.distribution.demo`。

## 判卷、勘误、复核与成绩发布（`carto.grading`）

在发卷子系统之上新增**判卷与成绩发布**服务，考核点与题目原文逐句对应。数据与教务库同目录（`<root>/academy/grading.db`），只使用标准库 `sqlite3`。

### 概念与约束

- **题号/满分**：教务登记固定题号目录，每题有整数满分。
- **原始答卷**：教务录入卷号及逐题的**格号答案**，允许空答（`null`/空串即未答）。
  - 同一卷号的原始答卷**只登记一次**；原样重送（同内容）取回已有登记（`replayed=True`，不依赖调用方编号）；内容不同直接 `AnswerSheetConflict`。
  - 答卷可以先到；只有在教务端**确认该卷实际发给了某名学生**后（`issuance_state=CONFIRMED`），才按该笔发卷的**学生、印发号、钉住地图版**出分。未确认/待核/异常一律 `IssuanceNotConfirmed` / `PublicationNotReady`。
- **评分规则**：每个 `印发号 + 地图版` 独立一套规则；规则为不同格号规定 `0..满分` 的整数得分，未列出的格号与空答计 0。
  - 「改正地图本身」不会改已印纸卷的判分依据：规则挂在印发号钉住的地图版上，与新地图补正完全解耦。
  - 教务可更正**现有题的满分与格号给分关系**；每个更正生成一条不可变 `erratum`，旧规则仍可按 `rule_id` 查出（`rule show --rule-id ...`、`rule history`、`rule errata`）。
- **复核轮次**：老师就一份答卷的某一题提出复核，轮次快照展示**原答案、当时满分、当时自动给分**；教务可裁定 `0..满分` 的整数分作为该题实际得分。
  - 同一卷同一题同时只能有**一轮待裁定**（`ReviewAlreadyPending`）；已有效裁定的题不能再提（`ReviewAlreadyDecided`）。
  - 任一题存在待裁定/待重开复核时**不能出正式成绩**（`QuestionPendingReview`）；未申请复核的题按现行规则自动给分。
- **勘误使复核失效（含“即使改回原样”）**：若复核轮次**开启后**有任何勘误曾改变该题满分，或改变该原始答案当时的自动得分，则该轮裁定作废（`VOIDED`）；未完成的裁定也不能迟到生效（`ReviewNeedsReopen`）。即使后续勘误把规则改回原值，作废状态也不会复活——必须 `review reopen` 基于**现行规则**重开并裁定。
  - 只改了该题**其他答案**的给分时，本答卷的复核保持有效；与该题无关的勘误也不影响。
- **发布**：发布时指定本场一批卷号，**全部能出分**才能发布（缺答卷/缺已确认发卷/缺规则/待裁定 → 拒绝）。
  - 每个发布编号冻结该批学生与卷号、逐题分项与总分、每题采用的 `rule_id`/`rule_version` 及复核 `round_id`/裁定分，并用 sha256 校验；发布后按编号可永久查回原快照，后续规则/复核变化不改写它。
  - 准备一批可**分次**追加（`batch prepare` 多次），期间仍受理规则更正与复核。
  - 发布**默认严格**：在同一锁内按**现行依据**重算整批并与准备时依据比对，任何**生效且相关**的变化都拒绝发布（`PublicationBasisChanged`），绝不把不同时间的依据拼成一批；`--allow-changed-basis` 则显式接受现行依据并**整批一致**地使用。与本批无关（其他卷号/其他印发号/其他答案）的更正与复核不会阻止发布。
- **持久化**：`grading.db` 与教务 `academy.db` 均为 WAL + `synchronous=FULL`；重启后上一发布编号仍可查询，**未发布的准备批次**不可见（只能按 `batch_id` 查准备状态）。

### 判卷子系统 CLI

```bash
# 0) 先用发卷子系统模拟纸卷实发，并让教务确认发卷（判卷的前提）
PYTHONPATH=. python3 -m carto.distribution.cli --root ./distdata academy provision \
  --manifest examples/distribution-manifest.json --secret local-secret
PYTHONPATH=. python3 -m carto.distribution.cli --root ./distdata room issue --room R1 \
  --caller-ref I1 --student-id S-001 --issue-no PRINT-2026-A --roll-no P-A-001
#   ... room export / academy ingest（见发卷子系统 CLI）

# 1) 题目目录 + 原始答卷（允许空答；同卷只登记一次）
PYTHONPATH=. python3 -m carto.grading_cli --root ./distdata questions --spec 'Q1:5,Q2:4,Q3:3'
PYTHONPATH=. python3 -m carto.grading_cli --root ./distdata sheet register \
  --roll-no P-A-001 --answers '{"Q1":"7","Q2":"8","Q3":null}'

# 2) 每个印发号+地图版一套规则；未列格号与空答计零分
PYTHONPATH=. python3 -m carto.grading_cli --root ./distdata rule create \
  --issue-no PRINT-2026-A --edition v0 \
  --mappings '{"Q1":{"7":5,"8":2},"Q2":{"8":4},"Q3":{"10":3}}'

# 3) 复核 -> 裁定；勘误后旧裁定作废，须重开
PYTHONPATH=. python3 -m carto.grading_cli --root ./distdata review request \
  --roll-no P-A-001 --question Q2
PYTHONPATH=. python3 -m carto.grading_cli --root ./distdata review decide \
  --round-id RVW-P-A-001-Q2-r1 --score 4 --by teacher
PYTHONPATH=. python3 -m carto.grading_cli --root ./distdata rule correct \
  --issue-no PRINT-2026-A --edition v0 --full-scores '{"Q2":5}' --note "Q2 满分更正"
PYTHONPATH=. python3 -m carto.grading_cli --root ./distdata rule show \
  --rule-id RULE-PRINT-2026-A-v0-v1
PYTHONPATH=. python3 -m carto.grading_cli --root ./distdata review reopen \
  --round-id RVW-P-A-001-Q2-r1

# 4) 逐题自查（可见非正式）、分次准备、发布、按发布编号查回
PYTHONPATH=. python3 -m carto.grading_cli --root ./distdata score --roll-no P-A-001
PYTHONPATH=. python3 -m carto.grading_cli --root ./distdata batch prepare \
  --publication-no PUB-A-2026-1 --rolls P-A-001
PYTHONPATH=. python3 -m carto.grading_cli --root ./distdata publish \
  --publication-no PUB-A-2026-1
PYTHONPATH=. python3 -m carto.grading_cli --root ./distdata publication \
  --publication-no PUB-A-2026-1
```

完整可复跑脚本：[`scripts/run_grading_demo.sh`](scripts/run_grading_demo.sh)（叙事 + CLI 全链路）；叙事演示：`python3 -m carto.grading_demo`。

### 判卷 HTTP API（`carto.grading_server`，默认 :8010）

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| GET/POST | `/api/questions` | 题目目录 / 登记题目 |
| POST | `/api/answer-sheets` | 登记原始答卷（同卷一次；同内容重送返回原登记） |
| GET | `/api/answer-sheets/{roll}` | 查原始答卷 |
| POST | `/api/rules` | 建规则（印发号+地图版） |
| POST | `/api/rules/{issue}/{edition}/corrections` | 勘误（保留旧规则） |
| GET | `/api/rules/{rule_id}`、`/api/rules/{issue}/{edition}` | 旧/现行规则 |
| GET | `/api/errata`、`/api/errata/{id}` | 勘误记录 |
| POST | `/api/reviews` | 提复核（快照原答案/满分/自动给分） |
| GET | `/api/reviews/{roll}`、`/api/reviews/round/{id}` | 复核轮次 |
| POST | `/api/reviews/round/{id}/decide` | 裁定 `0..满分` 整数分 |
| POST | `/api/reviews/round/{id}/reopen` | 基于现行规则重开被作废轮次 |
| GET | `/api/scores/{roll}` | 逐题自查（待裁定也可查看） |
| POST | `/api/batches` | 创建/追加准备批次 |
| POST | `/api/publications` | 发布一批成绩（默认严格依据一致） |
| GET | `/api/publications/{no}`、`/api/batches/{id}` | 按发布编号查回 / 查准备批次 |
| GET | `/api/students/confirmed-issuance?roll_no=` | 教务已确认发卷（判卷门槛） |
| POST | `/api/rooms/{issue,transfer,receive,export}`、`/api/academy/ingest` | 模拟纸卷发卷与上交流水 |

## 补测预约与联组改签（`carto.makeup`）

在判卷/发布服务之上新增**补测（make-up）**服务，数据落在教务目录的独立库 `makeup.db`（与 `grading.db` 并列，WAL + `synchronous=FULL`），只使用标准库 `sqlite3`。办理时间用服务端**单调不减的整数分钟**模拟，每个写调用可带 `minute` 推进时钟，也可用 `clock` 显式推进。

### 轮次、名单与席位

- 教务开轮时指定一个**已存在的正式成绩发布编号**和整数**总分线**；系统从该发布快照中冻结“总分**严格低于**分数线”的学生名单。之后再发布新成绩（哪怕改了分）也**不改变本轮名单**。
- 每轮登记**至多 40 个**可单独预约席位，每席有唯一编号和所属场次的开场/结束分钟（`opens_at < closes_at`）。
- 到某席的开场分钟即停止该席的预约和改签；场次结束仍未到场的预约在该分钟失效（状态置 `EXPIRED` 并留痕），学生可改订其他未开场席位。
- 合资格且无有效预约的学生可预约一个空席；同一学生至多一个有效预约，**已到场不能再预约**；开场前可取消自己的预约。

### 联组改签方案（最大人数 + 字典序偏好）

- 教务一次提交一组**互不相同**的学生和各人按偏好排序的目标席。参与者必须持有**未开场**的有效预约、不在其他待确认方案中，且目标不得含自己的原席。
- 目标席可以是未开场的**空席**，也可以是同组**另一名获选学生腾出的原席**——允许互换与接力链；未参加者的席位永远不能被挤走。
- 求解器（`MakeupService._solve`）在一个服务锁 + 单事务内做带剪枝的回溯：先最大化改签人数；人数相同时按提交顺序逐人比较，越靠前的目标越优先，“不改签”排在其所有目标之后。无人能改签时**不产生任何方案或保留**（`scheme_created=false`）。
- 只为获选人生成**一份共同的待确认方案**，列出每人的原席与目标席；方案用到的空席被保留，别人不能再预约或改签。

### 截止、确认与一次性生效

- 实际截止分钟 = 教务指定截止与所有获选人原席、目标席开场分钟的**最早值**；在该分钟或之后不能建立方案，到该分钟方案即失效。
- 待确认期间原预约照常有效；其他不冲突的预约/改签照常办理。获选人可确认或拒绝，**重复确认不重复改变状态**。
- 只有**全部获选人在截止前确认**，才在单个事务内把所有旧预约置 `SUPERSEDED` 并插入新 `HELD` 预约——外部永远看不到部分改签。有人拒绝、取消原预约或到期，整组不生效并释放保留空席；取消只取消提出者本人的预约。失效方案收到的迟到确认不能影响新方案/新预约。

### 凭证与到场

- 每次预约和每次成功改签都签发新的**到场凭证编号**；部分确认不签发新凭证。
- 考务在席位 `[开场, 结束)` 窗口内凭**当前**凭证确认到场；重复办理同一次到场返回原记录（`replayed=true`）。改签生效后旧编号永久失效，即使以后又订回原席也不能用它到场。

### 持久化、并发与重启

- 所有写操作经同一把服务锁串行，并在 `BEGIN IMMEDIATE` 事务内落盘；序号由 `makeup_meta.id_seq` 在事务内单调分配，并发下不撞号，因此任何并发历史都能按一个先后顺序解释。
- 全部状态（轮次、名单、席位、预约、方案、确认、到场、事件流水）都是耐久 SQLite 行；重启后待确认方案可继续确认，到期方案/预约在下次写调用时按当前分钟清扫，不暴露任何半成品。

### 补测 CLI

```bash
# 推进模拟办理分钟（单调不减）
python3 -m carto.makeup_cli --root ./distdata clock 50

# 开轮：绑定正式发布编号 + 总分线 + 席位清单（JSON，最多 40 席）
python3 -m carto.makeup_cli --root ./distdata round-open \
  --publication-no PUB-A-2026-1 --cutoff 60 \
  --seats '[{"seat_no":"SEAT-1","session_label":"A","opens_at":100,"closes_at":130}]' \
  --round-id MAKEUP-1 --minute 10

# 查询轮次/名单/席位、当前预约
python3 -m carto.makeup_cli --root ./distdata round-show
python3 -m carto.makeup_cli --root ./distdata eligible
python3 -m carto.makeup_cli --root ./distdata seats
python3 -m carto.makeup_cli --root ./distdata reservations --all
python3 -m carto.makeup_cli --root ./distdata reservation --student-id S-002

# 预约 / 取消（--minute 可同时推进时钟）
python3 -m carto.makeup_cli --root ./distdata book --student-id S-002 --seat-no SEAT-1 --minute 20
python3 -m carto.makeup_cli --root ./distdata cancel --student-id S-002 --minute 30

# 联组改签：按提交顺序给每人的偏好目标；返回最大人数/字典序最优的共同方案
python3 -m carto.makeup_cli --root ./distdata scheme-create \
  --submissions '[{"student_id":"S-002","targets":["SEAT-3"]},{"student_id":"S-003","targets":["SEAT-1"]}]' \
  --deadline 180 --minute 40
python3 -m carto.makeup_cli --root ./distdata scheme-show --scheme-id SCH-00002
python3 -m carto.makeup_cli --root ./distdata scheme-list --pending-only
python3 -m carto.makeup_cli --root ./distdata scheme-confirm --scheme-id SCH-00002 --student-id S-002 --minute 50
python3 -m carto.makeup_cli --root ./distdata scheme-reject  --scheme-id SCH-00002 --student-id S-003 --minute 51

# 到场（窗口内凭当前凭证）、查询到场记录与事件流水
python3 -m carto.makeup_cli --root ./distdata checkin --student-id S-002 --voucher-no VCH-MAKEUP-1-00004 --minute 110
python3 -m carto.makeup_cli --root ./distdata checkins
python3 -m carto.makeup_cli --root ./distdata events
```

完整可复跑脚本：[`scripts/run_makeup_demo.sh`](scripts/run_makeup_demo.sh)；叙事演示：`python3 -m carto.makeup_demo`。

### 补测 HTTP API（`carto.makeup_server`，默认 :8020）

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| POST | `/api/makeup/clock` | 推进单调办理分钟 `{"minute": n}` |
| POST | `/api/makeup/round` | 开轮（发布编号 + 总分线 + 席位，可带 `minute`） |
| GET | `/api/makeup/round` | 当前轮次、时钟、席位、冻结名单 |
| GET | `/api/makeup/eligible`、`/api/makeup/seats` | 合资格名单 / 席位窗口 |
| POST | `/api/makeup/reservations` | 预约空席 `{student_id, seat_no, minute?}` |
| GET | `/api/makeup/reservations`（`?all=1` 含历史） | 当前/全部预约 |
| GET | `/api/makeup/reservations/student/{id}` | 某学生当前有效预约 |
| POST | `/api/makeup/reservations/student/{id}/cancel` | 开场前取消本人预约 |
| POST | `/api/makeup/schemes` | 提交联组改签，返回最优共同方案或 `scheme_created=false` |
| GET | `/api/makeup/schemes`（`?pending_only=1`）、`/api/makeup/schemes/{id}` | 方案及确认进度 |
| POST | `/api/makeup/schemes/{id}/confirmations` | 获选人确认（重复确认幂等） |
| POST | `/api/makeup/schemes/{id}/rejections` | 获选人拒绝（整组失效） |
| POST | `/api/makeup/checkins` | 凭当前凭证到场（重复返回原记录） |
| GET | `/api/makeup/checkins`、`/api/makeup/checkins/student/{id}` | 到场记录 |
| GET | `/api/makeup/events` | 耐久事件流水 |

## 实现边界

这是一个可运行的参考后台和可执行规格，不依赖外部数据库或消息队列。当前两个 Pager 是同一控制进程中的两个独立存储引擎/磁盘目录；它们已经具有独立格式、独立锁、独立故障恢复和独立数据文件。HTTP 层与 `ControlPlane`/`Pager` 边界清晰，后续可把 `Pager` 替换为两个独立进程或远程存储客户端，而无需改变 Saga、版号可见历史和试卷组装规则。
