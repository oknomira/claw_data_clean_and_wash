# 流式处理管道设计（sync 主流程）

目标：对 TOS 每日新增快照做"下载 → 解析重建 → 会话合并 → 每日 JSONL → 原始归档"的流式处理，吞吐优先，控制小文件数量。

## 管道形态（边下边处理）

```
TOS 对象流 ──下载并发──▶ 解析重建 ──▶ 会话累积(内存) ──▶ merged/YYYYMMDD.jsonl (可重建)
                              │                    │
                              └── 处理完即归档 ──▶ archive/YYYYMMDD.tar (不压缩)
```

- 一个对象 = 一个快照文件 = 一次 API 调用日志。处理完立即进 tar 归档，本地不长期保留小文件。
- 会话状态维护在内存（以 user_id + 消息前缀为键的会话表），超阈值换出到 work/sessions/（JSON 落盘）。
- 按日落盘 merged JSONL：每行一个 session，**可重建**（跨天会话以最新快照为准重新生成该行）。

## 单对象处理（解析重建）

输入：快照 JSON（顶层元信息 + request_param + respose_content）

1. **元信息抽取**：`model`（本轮调用模型）、`code`（!=0 则跳过输出重建，保留文件）、`trace_id`、`user_id`、时间戳、token 统计。
2. **输出重建**：respose_content（OpenAI 流式 chunks）→ 本轮新增的 assistant 消息序列。**多轮 agent 循环**（assistant→tool→assistant... 一段输出）：
   - content 分片按序拼接 → `answer`；reasoning_content 分片按序拼接 → `thought`；
   - tool_calls 按 index 合并（同 index 增量拼接 arguments）→ `tool_calls`；
   - 现有 `claw_data_filter/importers/u2claw_response.py::reconstruct_final_assistant_message` 只重建**单条** assistant，需扩展为多轮输出重建（识别一段输出的边界：finish_reason 或下一段 tool 回填）。
3. **上下文**：request_param.messages（完整累积）用于前缀匹配聚类；本轮增量（重建输出 + 请求中的 tool 结果）用于会话累积。

## 会话合并

- **聚类键**：`user_id` + 消息前缀匹配（复用 `session_merge.py` 的候选分组/代表选择思路，但聚类键改为前缀，不按目录）。同目录多链各自独立；短请求（无共享前缀）自成会话。
- **累积**：会话表按 user_id + 前缀链组织；新快照若前缀包含已有会话 → 追加增量；否则开新链。
- **每轮字段**：`model` = 该增量所属快照的顶层 model；`reasoning_effort` = `""`（源数据无此字段，默认留空）；注入 user 消息（如 OpenClaw 引导语）保留进 dialog。
- **失败快照**：code!=0 跳过输出重建，不污染会话；原始文件照常归档。
- **输出**：会话"完成态"以最新快照为准（`request_param.messages` 全量 + 最新一轮重建输出对齐）。跨天会话：每天重建当天 JSONL 中该会话的行。

## Unisound 输出映射（v260804 规范，见 ../data_format_unisound.txt）

每日 merged/YYYYMMDD.jsonl，每行一个 session：

| 字段 | 取值 |
|---|---|
| id | trace_id |
| domain | general |
| task_describe | api_log（query 为英文时加 `-en` 后缀，沿用现有判断） |
| data_source | maas_service |
| Chosen / Rejected | 模型名（如 u2；单答案场景相等；须出现在 dialog[-1]） |
| system_prompt | 规则抽离：工具描述移出，行为约束保留（40KB 模板如 OpenClaw） |
| tools | request_param.tools 转换：`{"name": ..., "parameters": ...}` 列表（name/parameters 必须） |
| dialog | 每轮 User/Assistant 或 Tool/Assistant，turn_id 从 1，loss=true |
| dialog[].Assistant | `thought`（重建的 reasoning_content）、`answer`、`model`、`reasoning_effort`（空串）、`tool_calls`（arguments parse 成对象） |
| dialog[].Tool | 字符串列表（日志 tool 消息为纯文本，直接取 content） |
| query_source / scaffold | Agentic 可选；query_source 可填 "api_log"（待定），scaffold 留空 |

不输出 round_feedback（本阶段跳过）。

## reasoning 捕捉（2026-08-05 全模型验证）

**key 名变体**（两种都支持）：`reasoning_content`（glm-5.2/qwen3.7-plus/kimi-k3/u2-preview，流式 delta + 完整 message）+ `reasoning`（u2/u2-med/u2-tts）。u2-med 的 reasoning 字段恒为 None（源数据无推理，非漏捕捉）。

**回灌剥离机制**（重要）：reasoning 只存在于**产生它的快照**的 messages 里，后续快照回灌时被剥离 → 必须逐快照提取（文本匹配 → 位置窗口匹配 → tool_call ID 匹配三级对齐），不能只读最新快照。消息级源计数被快照重复主导（glm 7.7 万条消息 ≈ 每轮被数百快照重复携带，轮级去重后 ~1-2 千轮）。

**验证结果**：qwen3.7-plus 98.9%、u2-preview/u2-tts 100%、u2 19.4%（4.85 万轮 vs 源轮级 ~4.6 万）、glm 0.4%（1 万轮 vs 源轮级 1-2 千）；u1-insuremed/u2-asr 无 reasoning。

**2026-08-05 review 修复后全量验证**（glm 抽样原 0.4% 是 SSE 格式未解析所致，已修）：
- **Anthropic-SSE 第三种响应格式**（占 glm 快照 32%，Claude Code 类会话）：thinking_delta → thought、input_json_delta → tool_calls、text_delta → answer；消息 content 块（tool_use/thinking）同样提取。
- 修复后全量：thought 轮 60,214 → **489,774**（8 倍）；tool_calls 轮 ~0 → **232 万**；model 覆盖 2.4% → **89.6%**（每轮挂源快照 model）；有 tools 的会话 74.5%（direct 格式 input_schema → parameters）；真垃圾空 turn（无 User/Tool/answer/tool_calls）仅 185（其余 77.5 万"空轮"均为有 tool_calls 的纯工具轮）；会话数 34,683 → 35,513（聚类严格包含修正误合并）。
- 失败保护：下载/解析失败不写 processed marker + CLI 非零退出；下载字节数校验后才写完成标记；源端损坏文件容忍（--max-parse-errors 默认 5，避免永久 --force 卡死）。

**2026-08-06 独立严格复审（round-2）修复与验证**：
- **第四种响应格式**：Anthropic 非流式 `{"type":"message"}` 完整 dict（1,456 个 glm 快照，692 条链恢复，670 条原本整丢）。
- **M1 性能回归**：per-user download 误传全量 objects（2,050 万次冗余 skip 检查，24 分钟/轮）→ 改传 keys，download 1,452s → 7.7s，总时长 61 → 38 分钟。
- **tool 结果双锚轮**（用户决策 2026-08-06）：`_extract_text` 提取 Anthropic tool_result 块（User 空文本 88.6% → 0.1%）；tool 结果后 user 插话时轮结构扩展为 User+Tool+Assistant 并存（Tool 结果轮 0 → 105,998，双锚轮 2,403）。
- **thought-only 链保留**：finish_reason=length 的纯推理轮（3-5KB reasoning/条，932 条链）不再被 empty-dialog 丢弃。
- 全量验证（20260804，review round-3 修复后 2026-08-06 重建）：36,487 会话（745 全失败链按决策 #10 跳过并统计）、**Tool 轮 2,243,766**（F1 把 Anthropic user[tool_result] 归入 Tool 字段——修复前仅 105,998 只含 OpenAI 协议）、双锚轮 57,751、User 轮 269,953（空文本 0.0%）、thought 479,096、tool_calls 226 万、model 100%、status=completed。
- 已知遗留：M5（system_prompt 工具描述抽离——**探查确认存在脚手架部分工具注入行为**，抽离规则设计见 data_probe.md）、M6（request_time 并列排序稳定性）、**F5**（失败结尾链第三次读盘，影响面小暂不做）、F12 占位（query_source/scaffold 空串待回填）、F4（跨 user 并行，parse 67.2% 确认后建议实施）、9 项 MINOR。

## 吞吐与资源

- **下载方向已定：外网直下**（跨地域内网不可达，见 README）。外网带宽是吞吐瓶颈：单文件 60KB-600KB、单日 ~213 会话 × 平均数十快照，需要实测带宽后定并发（`--workers` 可配），断点续传 + 失败重试是必需项。
- 下载并发 ~16（可配）；解析/重建 CPU 密集部分按 worker 池并行。
- 内存：会话表按需换出 work/sessions/；单日数据粗估：~213 会话、长会话 ~60 快照、单文件 60KB-600KB。
- 归档：按日 tar（不压缩），归档后从 download 区清理原始小文件。

## 里程碑

1. ✅ M1（2026-08-04 完成）：tos SDK 接入（外网原生端点）+ `oss_loader` CLI：config/ls/cat/download（并发 + checkpoint 断点续传）。实测：单连接 ~232KB/s，并发 16 吞吐大幅提升；单日 ~3.6GB 粗估 15-20 分钟可下完。单测 17 个（`tests/test_oss_loader.py`）。入口 `oss-loader`。
2. ✅ M2（2026-08-04 完成）：sync 最小闭环：下载 → 双格式重建 → 前缀聚类（贪心 O(1) 快路径 + 心跳归一化）→ thought/model 对齐（文本 + tool_call ID）→ 每日 JSONL 流式落盘。全量 20260804：74,287 对象 → 34,683 会话 → 2.78GB，~18 分钟；9 种模型（u2/glm-5.2/kimi-k3/u2-med/qwen3.7-plus...）；thought 轮 21k（纯工具轮靠 tool_call ID 对齐）；空 dialog 0。
   - 实测网络：外网跨地域 ~1MB/s（16 并发），并发 32+ 读超时 → socket 超时调至 300s。
   - 性能教训：SDK download_file checkpoint 机制对小对象开销大（慢 15 倍）→ 自研流式落盘 + 对象级 marker；records 全量累积会内存爆炸 → 边 merge 边写；聚类 O(n²) → 贪心最后活跃链。
3. ✅ M3（2026-08-05 完成）：
   - **人工 review 抽样**：`oss-loader sample --date [--per-model N]`，每模型抽 dialog 轮数最接近中位数的 N 条，存 `samples/<date>/<model>-<n>.json` + manifest.json；sync 顺带生成（`--no-sample` 关闭）。20260804 实测：8 模型 15 样本。
   - **archive**：`oss-loader archive --date`，按日 tar（不压缩）原始快照，成员数校验后删除原文件；幂等。
   - **status**：`oss-loader status [--date]`，各日期 raw/merged/samples/archive 状态。
   - **增量跳过**：`work/processed/<date>.marker` 记录已处理对象数，对象数不变（历史日期）跳过全量重解析，`--force` 重跑；当天数据增长时每次重跑全量解析（~5 分钟可接受）。
   - 吞吐调优评估：解析 ThreadPool 仅 1.3x（GIL 限制），收益不抵复杂度，未实施。
   - **实测计时**（20260804 全量重跑；F2 计时修复后的真实口径，2026-08-06）：
     - 串行：1527.4s（25.5 分钟），parse 1025.8s（67.2%，真实最大头）/ merge_write 88.7s（5.8%）/ list 313.6s / sample 91.2s。**旧结论"merge_write 57.4% 为最大头"是计时 bug 的产物（parse 起点未重置），已废弃**。
     - **F4 跨 user 并行（16 worker）后：403.5s（6.7 分钟，3.8x）**，list 81.0s / sample 97.8s，parse+merge 并行化（聚合口径 parse 785.4s 为各 worker 之和，墙钟 ≈ 1/16）。指标与串行完全一致（36,487 sessions）。
   - 计时注意：并行版 timings 为各 worker 聚合值（之和），墙钟见 total。
4. M4（后期）：manydata 交付路径 + rsync 同步服务

## M3：人工 review 抽样机制（2026-08-05 新增）

**动机**：单日产出 2.78GB / 34,683 会话，人工无法整体 review。需要每模型抽 1-2 条**平均长度**样本单独存储，便于检查格式正确性（字段完整性、结构合理性）。

**设计**：
- **抽样维度**：按 `Chosen`（模型）分组，每模型抽 N 条（默认 2，可配置）。
- **"平均长度"定义**：dialog 轮数最接近该模型**中位数**的会话（中位数比均值稳健，避免长尾会话偏移）。若某模型会话数 < N，全取。
- **执行时机**：sync 写完当日 merged JSONL 后**顺带生成**；另提供独立命令 `oss-loader sample --date YYYYMMDD [--per-model N]` 可重跑（只读 merged，不重跑 sync）。
- **存储**：`samples/<date>/<model>-<n>.json`（每样本一个文件，人工直接打开），同时写 `samples/<date>/manifest.json`（模型、样本 id、轮数、大小、与 merged 中行号的对应关系）。
- **输出内容**：与 merged 中完全一致的 Unisound 记录（原样拷贝，不做二次加工）。
- **实现**：`oss_loader/sample.py`——读 merged JSONL（2.78GB 单遍 ~2 分钟），按模型收集（id, 轮数）→ 中位数选取 → 写文件。内存友好（只存 id+轮数，不存记录；选中后按行号二次读取）。

**M3 其余任务**：
1. `archive` 命令：按日 tar（不压缩）归档已处理原始快照，归档后清理 download 区小文件。
2. `status` 命令：显示各日期下载/处理/归档状态。
3. 增量处理标记：按日期记录 processed marker，sync 跳过已处理日期（当前每次 sync 全量重解析 20GB）。
4. 吞吐调优：解析/合并并行化（64 核机器当前单线程）。
