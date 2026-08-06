# oss_loader 复审 round-3（by GLM，2026-08-06）

复审对象：round-2 报告（`docs/archive/review_by_glm_20260806_resolved.md`，F1-F13）的修复提交 `daa63aa` / `cd75dde` / `a9fa508`。

复审方法：通读改动后的 `merge.py` / `sync.py` / `sample.py` / `scaffold.py` / `cli.py` + 新增测试；对**新重建的** `merged/20260804.jsonl`（36,487 session，F4 并行产出）和原始快照实测验证每条修复；运行 61 个测试全绿。

## 总体结论

**round-2 的 13 项问题里 11 项已正确闭环、2 项按用户决策延期（F5/F6-M5，有文档）**。F1（协议一致性）和 F2（计时）这两个 HIGH 项验证为**真正修好**：tool_result 现在跨协议都进 `Tool` 字段（Tool 轮 10.6 万→**224 万**，21×），parse 真实占比订正为 67.2%；F4 并行实测 3.8×（1527s→403s）。修复质量整体高，测试补齐到位。

但本轮发现 **6 个新问题（N1-N6）**，其中 2 个中等：
- **N1**：F4 并行让 worker 把单个大 user 的**全部**序列化记录攒在内存再 pickle 回主进程——最大 user 1,044MB、16 个 user >200MB，与 F4 自身要守的"流式/内存有界"设计相悖，且多 GB 的 pickle IPC 会抵消部分加速。
- **N6**：`parse_snapshot` 不读 `request_param.system`，导致 **28.6% 的 merged 记录 system_prompt 为空**（其中约 15.8% 快照的 system 只存在于该字段）——这是 round-2 探查 `data_probe.md` 已发现但未修的**字段丢失**，连带让这些会话的 scaffold/domain 判定失效。

---

## 一、上一轮问题解决情况（F1-F13）

| # | 状态 | 验证证据 |
|---|---|---|
| **F1** 协议不一致 | ✅ **修复并验证** | `_split_user_blocks`（merge.py:308）拆 user[tool_result]→Tool、text→User；端到端实测：原落到 User 的 tool 输出现在落 `Tool`；Tool 轮 105,998→**2,243,766**，双锚轮 2,403→57,751。新增 4 个协议一致性测试（同轨迹 OpenAI vs Anthropic → `assert a==b`）。query 检测也正确跳过纯 tool_result。|
| **F2** 计时错误 | ✅ **修复并验证** | worker 内 `_t` 在 parse 后重置（sync.py:112/126）；`total` 改为独立全程 `perf_counter()-total_start`（:400）。重跑订正：parse 67.2% 为真实瓶颈（原"merge_write 57%"是被污染结论）。|
| **F3** JSON 静默丢弃 | ✅ **修复** | 三处失败保留 `{"_raw_arguments": raw}` / `{"_raw_parameters": ...}` + `logger.warning`（merge.py:166-169/861-865/901-906），不再静默 `{}`。|
| **F4** 跨 user 并行 | ✅ **修复（引入 N1-N3）** | ProcessPool 按 user 组分发，主进程串行写；实测 3.8×（403s vs 1527s），计数指标与串行一致。但见下文 N1（内存/IPC）、N2（顺序）、N3（下载）。|
| **F5** 第三次磁盘读 | ⏸ **按决策延期** | 用户决策 #1：仅失败结尾链触发一次 reload，影响小，记入 README。合理。|
| **F6/M5** system 抽离 | ⏸ **按决策延期** | 用户决策 #2：先探查抽离规则（`data_probe.md` 确认"scaffold 按需挑选工具注入，不能按工具名删除"），再做。合理。|
| **F7** 死代码 | ✅ **删除** | `_align_message` / `_find_by_position` 已无（grep 确认）。|
| **F8** sample p75 | ✅ **修复** | p75 现从轮数排序的 `by_turns` 读取（sample.py:62），不再索引距离序列表。|
| **F9** O(n²) 下界 | ✅ **修复** | `_find_assistant_index` 加 `end` 参，reasoning 回收传 `end=span`（merge.py:564/670）。|
| **F10** 依赖 list 排序 | ✅ **修复** | `objects.sort(key=lambda o: o.key)`（sync.py:216）防御性排序。|
| **F11** sync 集成 archive | ✅ **修复** | `--archive` 开关（默认关，cli.py:173/sync.py:195），合用户决策 #3。|
| **F12** 规范符合度 | ✅ **修复（引入 N4）** | `query_source=""`、`scaffold` 头部匹配（scaffold.py）、domain 有 scaffold→`"Agent"`。实测 Agent 11,268 / general 25,219。见 N4 误报风险。|
| **F13** 杂项 | 🟡 **大部分修** | 全失败链跳过+计数（sync.py:136-150）；增量跳过回填真实 session 数（:233）；合并重复循环；`Snapshot.messages` 标注 `list\|None`。**未做**：`finish_reason` 仍"算而不用"（grep 确认 RebuiltTurn.finish_reason 存了但 `to_unisound_record` 从不读）——trivial。|

**修复有效性结论：扎实。** F1 的效果尤其显著（tool 结果捕获量 20×），且未观察到 F1 造成的数据丢失——tool_result 字符串 12.3 万→**248 万**（升不降），turn 总数 2.52M→2.46M 的下降是结构性重锚（tool_result 从独立 User 轮并入 Tool 锚），非丢失。

---

## 二、修复引入的新问题

### N1（中）F4 并行：worker 攒全量记录 + 多 GB pickle IPC，违背内存有界设计

`_process_user_group`（sync.py:127-170）把该 user 的**所有**序列化记录存进 `records: list[str]` 再随返回值 pickle 回主进程。实测 per-user 记录体积：

- 最大 user `q7Kp0q7mlxhv9rq`：**1,044 MB / 1,564 session**
- Top-5：1044 / 884 / 760 / 467 / 449 MB；**16 个 user >200MB，3 个 >500MB**

后果：(a) worker 进程对大 user 持有 GB 级记录列表——这正是原设计 `_release`/两遍解析拼命压的"大 user"场景，F4 在"输出累积"维度把它放了回来；(b) 多 GB 的 result 经 ProcessPool 的 pickle 管道回传，序列化+IPC 耗时可能秒级，**部分抵消 3.8× 加速**；(c) 主进程 `_absorb` 收到时也短暂持有同量。注释（sync.py:7）称"records never accumulate beyond one group's worth"——对主进程成立，对 worker 不成立。

当前 54GB+ 机器不会 OOM，但这是**设计回退 + 大 user 性能税**。**修复建议**：worker 把记录写进**按组分片临时文件**（`work/parts/<user_id>.jsonl`）或经 queue 流式回传，返回值只带统计；主进程按序 cat 分片。这样既守内存有界，又顺带解决 N2。

### N2（低-中）F4 并行：输出顺序非确定性，破坏可复现性

主循环用 `as_completed`（sync.py:334）按**完成顺序**写 merged，而非提交顺序。两次 `--force` 重跑同一日，`merged/<date>.jsonl` 的**字节顺序不同** → 文件 hash 变化 → 无法用 diff/hash 判断"数据是否真的变了"；`sample.py` 的中位数 tie-break 依赖文件顺序 → **抽样也不可复现**。串行版是确定性的（key 排序的 user 组序）。对强调"可重建"的数据管道，可复现性有价值。**修复建议**：收集结果按 `groups` 提交序写出，或最后按 session id 排序。

### N6（中）`request_param.system` 未解析 → ~28.6% 记录 system_prompt 为空（字段丢失）

`parse_snapshot`（merge.py:90-96）只从 `messages` 取 system，**不读 `request_param.system`**。开发者自己的探查（`data_probe.md` 发现 2）已确认：53/108 个带 `request_param.system` 的文件，messages 里**没有** system 消息。实测：

- merged 6000 行抽样：**28.6% 记录 system_prompt 为空**
- 原始 800 文件：**15.8%（126）的 system 只存在于 `request_param.system`**（被 parse 丢失）；12.5% 确实无 system

即约 1/6 的会话丢了本应有的 system_prompt（用户强调"关键字段丢失不可接受"）。**连锁副作用**：F12 的 scaffold 检测依赖 system_prompt → 这部分会话即便来自 Claude Code/OpenClaw，也因 system_prompt 空 → scaffold 空 → domain 误判为 `general`（agent 数据被错分类，正是用户决策 #4 想避免的）。**修复极简**：`parse_snapshot` 在 messages 无 system 时 fallback 到 `request_param.system`（注意它可能是字符串或 OpenAI 的 messages 列表，需兼容）。建议本轮即修。

### N3（低）F4 下载：单流/worker，对倾斜日的大 user 变慢

每 worker `workers=1`（sync.py:87），总下载并发=池大小（16）。重跑全 skip 时无影响；但**全新下载**一个被某大 user 主导的日期时，该 user 仅 1 流下载、其余 worker 空闲，比串行版"每 user 16 流"慢。可接受（下载已非主瓶颈），记录。

### N4（低）F12 裸品牌名误报风险

`SCAFFOLDS`（scaffold.py:47-49）对 `Codex`/`Copilot`/`Cursor` 用**裸子串**匹配（头部 600 字符内出现即命中）。若某 system prompt 在前 600 字提到这些词（非自身脚手架），会误判 domain=`Agent`。当前数据未观察到短 prompt 误报（Agent 域记录 system_prompt 均 ≥200 字），但随 prompt 多样化是潜在风险。建议给这几个补锚定短语（如 `"You are Codex"` / `"GitHub Copilot"`），与 `pi` 的处理一致。

### N5（低，既有问题、被 F1 放大）reusable_tool 跨连续 user 消息泄漏

`_build_dialog` 的 `reusable_tool` 只在 assistant 出轮时清零（merge.py:822）；F1 给 Anthropic user[tool_result] 也置了 `reusable_tool`，若出现 `user[tool_result] → user[text] → user[text] → assistant`（连续多条 user 无 assistant 间隔），旧 tool_result 会泄漏进后面某轮的 Tool 字段。该模式罕见，且 F1 前 `role==tool` 路径就有同样行为，非纯新引入。低优先。

---

## 三、其他常规项

- **`finish_reason` 算而不用**：F13 未处理项。`RebuiltTurn.finish_reason` 收集了 stop_reason/finish_reason（merge.py:155/268/280），但 `to_unisound_record` 从不读取、也不进 `ext`。要么输出到 `ext`（可解释性元数据），要么不计算。trivial。
- **多模态**：round-1 提的"Anthropic image 块静默丢弃"已顺手修——`_extract_text` 对 `image` 类型也输出 `[image]`（merge.py:294）。✓
- **`detect_scaffold` 每记录调用**：600 字符 × ≤10 模式的子串扫，cheap，并行 worker 内运行，无性能问题。
- **并行 timing 口径**：F4 后 `timing_seconds` 的各阶段是**跨 worker 累加的 CPU 时间**，可能 > `total`（wall）。非 bug，但读报告者可能困惑（parse 1025s vs total 403s）。建议输出注明"summed CPU-time across workers"。
- **F1 后 turn 数下降（2.52M→2.46M）**：已确认是 tool_result 从独立 User 轮并入 Tool 锚的结构性变化，非丢失（tool_result 字符串 12.3 万→248 万）。
- **测试**：61 passed（新增 32）。F1 协议一致性、F8 p75 回归、F12 domain、scaffold probe 均有覆盖。缺口：N1（大 user 内存）无测试、N6（request_param.system fallback）无测试、N2（顺序确定性）无测试。

---

## 四、修复优先级建议（round-3）

| 优先 | 编号 | 动作 | 理由 |
|---|---|---|---|
| **P0** | **N6** | `parse_snapshot` fallback 读 `request_param.system` | 字段丢失（~1/6 会话 system_prompt 空）+ 连带 scaffold/domain 误判；修复极简 |
| P1 | N1 | worker 写按组分片临时文件，返回值只带统计 | 守内存有界 + 消除多 GB pickle IPC，顺带解决 N2 |
| P1 | N2 | 输出按提交序或 session id 排序 | 可复现性 + 抽样稳定性 |
| P2 | N4 | Codex/Copilot/Cursor 补锚定短语 | 降低 domain=Agent 误报 |
| P3 | N3/N5/finish_reason | 记录或 trivial 修复 | 低优先 |

---

## 附：实测数据（2026-08-06，基于 F4 并行重建的 20260804）

- 重建：74,287 快照 → 36,487 session（-745 全失败链跳过）；duplicates 13,642；parse_errors 3
- 计时（并行）：total 403.5s（串行基线 1527.4s，3.8×）；串行口径 parse 1025.8s（67.2%）
- F1 效果：Tool 轮 105,998→**2,243,766**；双锚轮 2,403→57,751；tool_result 字符串 122,570→**2,482,115**（empty 仅 38）；empty-User 轮 126
- F12：domain Agent 11,268 / general 25,219；scaffold Claude Code 8,486 / OpenClaw 2,300 / Hermes 246 / 其余 <100
- N6：merged 6000 行抽样 system_prompt 空 28.6%；原始 800 文件 system 仅在 request_param.system 占 15.8%
- N1：最大 user 记录体积 1,044MB / 1,564 session；16 个 user >200MB
- 测试：61 passed（+32 新增）
