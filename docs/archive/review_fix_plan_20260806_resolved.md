# oss_loader 复审修复计划（GLM review round-3）

> **归档说明**（2026-08-06）：F1-F13 全部闭环（含 F4 并行与 F12 scaffold/domain 实施），本文件归档至 `docs/archive/`。遗留项（M5 抽离规则设计、M6、F5、MINOR）见 `docs/phase_august/README.md` 里程碑状态。

来源：`docs/archive/review_by_glm_20260806_resolved.md`（2026-08-06 独立复审报告，13 项 F1-F13）。本文件记录**验证结论 → 修复计划 → 用户决策 → 执行状态**全链路，随实施进度更新。

## 验证结论（2026-08-06 逐条实测确认）

13 项全部成立，2 项修正：

| # | GLM 结论 | 验证结果 | 修正 |
|---|---|---|---|
| F1 | Anthropic tool_result 并入 User | ✅ 成立且更严重 | 纯 tool_result 的 user 消息直接成为**独立 User 轮**（400 文件抽样 17,286 User 轮中 2,536 ≈ 14.7% 疑似工具输出）；归因修正：**u2×21 / kimi-k3×1 / glm-5.2×110** 均含 user[tool_result]，非 glm 独有 |
| F2 | merge_write 含 parse、total 重复计数 | ✅ 成立 | sync.py:210 记 parse 后 `_t` 未重置；total=sum 计两遍 |
| F3 | 三处 json.loads 静默 `{}` | ✅ 成立 | merge.py:162-165 / 850-854 / 886-890 |
| F4 | CPU 单线程、跨 user 可并行 | ✅ 成立 | 主循环 276 组串行 |
| F5 | 每文件 3 次磁盘读 | ⚠️ 部分成立 | 第 3 次读（_reload_messages）仅对**失败结尾链**触发，非每文件；影响面小 |
| F6 | 输出膨胀、system_prompt 与 tools 重复 | ✅ 成立 | 抽样 500：96.5% 双字段记录含工具名重复 |
| F7 | 死代码 _align_message/_find_by_position | ✅ 成立 | 无任何调用方 |
| F8 | sample p75 在距离序上索引 | ✅ 成立 | 模拟：实现取 p75=2、真实应为 8（解释了 kimi-k3 全单轮样本问题） |
| F9 | reasoning 回收 fallback 无 start 下界 | ✅ 成立 | merge.py:534 |
| F10 | 依赖 list 排序 | ✅ 成立 | TOS/S3 语义保证排序但无防御 |
| F11 | sync 不集成 archive | ✅ 成立 | sync 从不调 archive_day |
| F12 | 缺 query_source/scaffold、多出 ext、domain 值 | ✅ 成立 | query_source/scaffold 规范已定义（Agentic 独有、可空）；ext 100% 记录携带；domain=general 为决策 #6 |
| F13 | 杂项 | ✅ 成立 | finish_reason 算而不用（0 处读取）；全失败兜底合并；增量跳过 sessions=0；类型标注失真 |

## 修复计划 v2（2026-08-06，含用户决策）

### P0 — 数据语义
- [x] **F1** tool_result 拆分：user content 拆块，tool_result→Tool 字段（多块合并列表，与 OpenAI role=tool 对齐）、text→User；纯 tool_result→纯 Tool 轮；混合→双锚轮（User+Tool+Assistant）；reusable_tool 双锚保护扩展至 Anthropic 路径；新增协议一致性端到端测试（同轨迹 OpenAI vs Anthropic → 同 dialog）✅ 4 测试
- [x] **F2** sync 计时修复：parse 记后重置 `_t`；total 独立全程计时；重跑后订正 pipeline-design.md "merge_write 57%" 结论 ✅

### P1 — 健壮性
- [x] **F3** JSON 容错：三处解析失败保留 raw 到兜底键 + logger.warning + 容错测试 ✅
- [x] **F13-全失败链**：跳过输出 + 统计记录（跳过的 session/快照数进 summary），不再兜底合并 ✅ 实测 745 链/754 快照
- [x] **F4** 跨 user 并行：用户确认后实施——ProcessPool 按 user 组（每 worker 下载并发 1，总并发=池大小），主进程串行写 merged；**全量验证 403.5s vs 串行 1527.4s（3.8x），指标与串行完全一致** ✅

### P2 — 代码质量 + 已决事项
- [x] **F7** 删死代码（_align_message / _find_by_position）✅
- [x] **F8** sample p75 按轮数排序列表计算 + 测试 ✅ 回归测试
- [x] **F9** _find_assistant_index 补 end 下界（span 限定）✅
- [x] **F10** 分组前显式排序 ✅
- [x] **F13 部分**：合并重复循环/注释；增量跳过回填 merged 行数；Snapshot.messages 标注 `list | None` ✅
- [x] **F11** sync 加 `--archive` 开关（默认关）+ 文档注明"自动化运行期启用、开发期关闭" ✅
- [x] **F12**：query_source 空串；scaffold 从 system prompt 头部检测（SCAFFOLDS 名表，`oss_loader/scaffold.py`）；domain 有 scaffold → `"Agent"` 否则 general ✅ 全量 domain=Agent 分布见重建统计；`oss-loader probe` 命令 + scaffold-probe skill 留口（LLM 辅助发现新名）

### P2.5 — 数据探查（产出 data_probe.md，不写产品代码）
- [x] 探查 1（F12 前置）：scaffold/query_source 可提取性（顶层字段 / request_param / system prompt 脚手架标识）✅ 见 data_probe.md
- [x] 探查 2（M5 前置）：system_prompt 工具描述形态、与 request_param.tools 一致性、是否存在 scaffold 挑选部分工具注入描述的行为 ✅ 确认存在部分注入

### P3 — 记录不做
- [x] **F5**：不做，记录于 README 遗留清单（影响面小：仅失败结尾链触发一次 reload）✅ 待写入 README

## 用户决策记录（2026-08-06）

1. **F5**：暂不做，文档记录。
2. **F6/M5**：设计意图需抽离，但须先设计抽离规则、验证抽离部分与工具描述是否真实一致、是否存在 scaffold 挑选部分工具注入描述的行为。先抽样不同协议/模型来源/脚手架探查规律并记录，作为下一步工作；当前不做。
3. **F11**：同意加 `--archive` 开关。自动化运行期需自主归档（必要行为），开发期默认关，避免丢失下载原始文件。
4. **F12**：分情况——原始数据能提取 scaffold 则按真实情况填写，否则留空；domain 在**明确探查到 scaffold** 时标 `"Agent"`，否则保持 `"general"`（避免非 agent 数据错误归类污染下游训练）；ext 保留。
5. **F13 全失败链**：跳过输出，对跳过数量规模做统计和记录。

## 执行状态（更新日志）

| 日期 | 动作 | 状态 |
|---|---|---|
| 2026-08-06 | 验证 F1-F13 全部结论并修正 2 项 | ✅ |
| 2026-08-06 | 用户确认 v2 计划 + 5 项决策 | ✅ |
| 2026-08-06 | P0/P1/P2 全部代码修复完成（51 测试通过，含 5 新增） | ✅ |
| 2026-08-06 | P2.5 探查完成 → data_probe.md | ✅ |
| 2026-08-06 | 全量重建 20260804 + 计时订正（parse 67.2% 为真实瓶颈） | ✅ |
| 2026-08-06 | 用户确认 F4 实施 + F12 按探查实施 + scaffold-probe skill 留口 | ✅ |
| 2026-08-06 | F4 并行实施（3.8x）+ F12 scaffold/domain 实施 + skill + probe 命令 | ✅ |
| 2026-08-06 | F4+F12 全量重建验证（403.5s，指标与串行一致） | ✅ |

## 验证基准与修复后结果（20260804 全量）

修复前：74,287 快照 → 37,122 session / 9.8GB；Tool 轮 105,998；双锚轮 2,403；User 空文本 0.1%；计时（错误口径）merge_write 57.4%。

修复后（2026-08-06 重建）：74,287 快照 → **36,487 session**（-745 全失败链按决策跳过，754 快照）；duplicates 13,642；parse_errors 3（源端损坏容错）；计时（真实口径）total 1527.4s，**parse 1025.8s（67.2%）最大头**，merge_write 88.7s（5.8%），list 313.6s（本次网络慢）。F1 拆分效果见重建统计。
