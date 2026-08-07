# 八月阶段：OSS 数据接入与处理

本目录承载 2026-08 阶段（数据源切换为火山 TOS）的设计文档与任务规划。主计划见 `../phase_august_plan.md`，格式规范见 `../data_format_unisound.txt`（v260804，可能继续更新）。

## 阶段目标（摘自计划）

1. 适配新数据源（火山 TOS），执行类似任务：提取数据、清理去重、session 级前缀合并、整理到 Unisound 格式。
2. 新变化：session 合并时记录每一轮的 model 和 reasoning effort 信息。
3. 数据特点：产量大、存活短、重复多 → 流式处理模型，吞吐优先。
4. round feedback 本阶段跳过。
5. 独立 OSS loader CLI（人类可直接使用）；旧文档已归档至 `../archive/`。

## 已验证的数据事实（2026-08-04/05/06 实测）

- Bucket：`prod-chat-api-log`（login info 中 "chat-api-log" 为简称，真名见 Bucket 域名前缀）。
- 访问：tosutil 原生协议 + 外网端点 `tos-cn-shanghai.volces.com` 可用。**内网端点 `.ivolces.com` 不可达（决策：不再尝试）**——根因：桶在上海（cn-shanghai），本机在北京地域，火山云不支持跨地域内网互通。**方向：以外网直接下载推进**。S3 兼容端点签名后报 `InvalidPathAccess`，不使用。
- 对象路径：`maas-api-llm/chat-api-log/<YYYYMMDD>/<user_id>/<trace_id>.json`
- 规模（20260804）：74,287 个快照、25GB、276 个用户组；单文件 60KB~600KB（3 个源端损坏文件除外）。
- 每个 JSON = 一次 API 调用的完整日志：
  - 顶层：`id`(自增)、`trace_id`(文件名)、`user_id`、`model`、`code`(0=正常)、时间戳、token 统计（含 cache_read_tokens）
  - `request_param`：完整累积上下文 `messages`（system/user/assistant/tool）+ `tools`（**两种格式**：OpenAI 包装 `{type:function,...}` 与 glm 直接格式 `{name,input_schema}`）+ `stream`/`tool_choice`
  - `respose_content`：**四种形态**（2026-08-06 全量确认）：
    1. OpenAI 流式 chunk 列表（u2 等，delta.reasoning_content）
    2. OpenAI 完整 chat.completion dict（glm 等，message.reasoning_content）
    3. **Anthropic SSE 事件流**（32% 的 glm 快照，Claude Code 类：content_block_delta 的 text_delta/thinking_delta/input_json_delta）
    4. **Anthropic 非流式完整 message dict**（`{"type":"message",...}`，1.96% 的 glm 快照）
- **reasoning 字段命名随模型**：`reasoning_content`（glm-5.2/qwen3.7-plus/kimi-k3/u2-preview）vs `reasoning`（u2/u2-med/u2-tts）；Anthropic 消息用 content 块（thinking/tool_use/tool_result）。**回灌剥离**：reasoning 只存在于产生它的快照，后续快照回灌时被剥离 → 必须逐快照提取。
- 会话关系：**user_id 目录 ≠ 单会话**。长会话是多快照前缀链（a ⊂ b ⊂ c，逐次包含）；短请求同目录下是多个独立请求（前缀共享 0）。聚类必须靠消息前缀，不能按目录。工具轨迹常见 `assistant(tc) → tool → user 插话 → assistant`（tool 结果需双锚轮保留）。
- 模型不唯一：u2 / glm-5.2 / kimi-k3 / u2-med / qwen3.7-plus / u1-insuremed / u2-tts / u2-preview / u2-asr 等 9 种。system 是 40KB+ 模板（如 OpenClaw），含 markdown 格式工具描述（非结构化）+ 行为约束。

## 设计决策汇总（grill 拷问结论，2026-08-04；落实状态 2026-08-06）

| # | 决策点 | 结论 | 落实 |
|---|---|---|---|
| 1 | 会话聚类 | **前缀匹配聚类**（user_id + 消息前缀） | ✅ 严格包含 + 等长去重（M2 修复后） |
| 2 | 输出粒度 | **每日一个 JSONL**，每行一个完整 session | ✅ |
| 3 | Chosen/Rejected | ~~Chosen=Rejected=模型名~~ → **Model@effort** 后缀（决策 B）→ **v260807：Chosen=字典 `{effort: 答案键}`**（effort 空用 `default`），Rejected=答案键字符串；答案键=`Model@effort`/`Model@default`（格式更新 2026-08-07 覆盖） | ✅ |
| 4 | 跨天会话 | **每日文件可重建**：跨天会话以最新快照为准重新生成 | ✅ |
| 5 | thought 保留 | **逐快照重建**：reasoning_content→thought | ✅ 消息级提取 + 回灌剥离补偿 + 位置对齐 |
| 6 | 命名 | ~~`domain=general`，`task_describe=api_log`~~ → **v260807：domain 收束**（scaffold 或 tools → `GeneralAgent`；否则按轮数 `单轮`/`多轮`），**task_describe=`<模型名>-api_log`**（英文 query 加 `-en`） | ✅ |
| 7 | id | **trace_id** | ✅ |
| 8 | system_prompt | **规则抽离**：工具描述移出，行为约束保留 | ⚠️ **未实现**（M5 遗留：原样保留，与 tools 重复存储，非丢失） |
| 9 | 注入 user 消息 | 保留进 dialog | ✅ |
| 10 | 失败快照 | code!=0：跳过输出重建，保留原始文件 | ✅ |
| 11 | loader 技术栈 | **tos Python SDK**（原生协议） | ✅ |
| 12 | 目录结构 | download/ + merged/ + archive/ + samples/ + work/ + logs/ | ✅ |
| 13 | 调度 | `sync` 命令 + 可选定时 | ✅ fcntl 单实例锁 |
| 14 | 流式形态 | **边下边处理**，按用户流式 | ✅ 两遍解析 + add 后释放内存 |
| 15 | 去重语义 | **快照级去重** | ✅ 等长相同上下文 = 重复请求丢弃（duplicates_dropped） |
| 16 | CLI 命令集 | config / ls / cat / download / sync / sample / archive / status | ✅ 不做路径操作 |
| 17 | reasoning_effort | ~~源数据无该字段，默认留空~~ → **前提错误（GLM 专项复审 2026-08-06）**：源数据 29% 快照携带离散等级（output_config.effort 主 / reasoning_effort 备，thinking 为非等级配置）；已实现逐轮提取（原值保留，决策 A）+ Chosen@effort 后缀（决策 B）。全量验证：轮级非空率 81.2%，等级含 high/max/medium/low/xhigh/none/minimal | ✅ |
| 18 | 每轮 model | 该轮增量所属快照的顶层 model | ✅ 100% 覆盖 |

## 里程碑状态

1. ✅ **M1**（08-04）：tos SDK 接入 + config/ls/cat/download（并发 + checkpoint 断点续传）
2. ✅ **M2**（08-04）：sync 最小闭环（四格式重建 → 严格包含聚类 → 对齐合并 → 每日 JSONL）
3. ✅ **M3**（08-05）：人工 review 抽样（每模型中位数 + p75 长样本）、archive/status、增量 marker、实测计时
4. ✅ **Review round-1**（08-05）：SSE 格式、失败保护、每轮 model、对齐修复、tools 双格式、抽样策略
5. ✅ **Review round-2**（08-06）：第四种格式、M1 性能回归、tool 结果双锚轮、thought-only 链、坏文件容忍
6. ✅ **Review round-3**（08-06，GLM 独立复审 13 项 F1-F13 全部验证并修复）：F1 Anthropic tool_result 归入 Tool 字段（Tool 轮 105,998→224 万）、F2 计时修复（真实瓶颈 parse 67.2%）、F3 JSON 容错保留 raw、F13 全失败链跳过+统计（745 链）、F7-F10 代码质量、F11 --archive 开关、**F4 跨 user 并行（403.5s vs 串行 1527.4s，3.8x，指标一致）**、**F12 scaffold 提取 + domain 条件归类**、P2.5 探查（scaffold 文本可提取 + 部分工具注入确认，见 data_probe.md）、`oss-loader probe` 命令 + scaffold-probe skill（LLM 辅助发现新脚手架名）。详见 docs/archive/review_fix_plan_20260806_resolved.md
7. ✅ **Review round-3 二轮**（08-06，GLM 复审 N1-N6 全部验证并修复）：**N6 request_param.system fallback（system_prompt 空 40.4%→16.4%，domain Agent 11,268→14,439）**、**N1/N2 worker 分片 + 确定性输出（两次跑 md5 一致）**、N4 裸品牌名锚定（Codex/Copilot 短语化，Cursor 移除）、N5 reusable_tool 泄漏修复。详见 docs/archive/review_round3_fix_plan_20260806_resolved.md
8. ⏳ **遗留**：M5（system_prompt 工具抽离，抽离规则设计待做）、M6（排序稳定性）、F5（暂不做）、9 项 MINOR
9. ⏳ **M4**（后期）：manydata 交付路径 + rsync 同步服务

## 任务规划（更新）

1. ✅ **OSS loader CLI**：config/ls/cat/download/sync/sample/probe/status/archive 九命令 + 单实例锁
2. ✅ **快照重建模块**：四格式输出重建（OpenAI 流式/完整 dict/Anthropic SSE/Anthropic message dict）；"多轮 agent 循环重建"经实测**不需要**（单轮输出重建足够，review 确认）
3. ✅ **会话合并模块**：严格包含聚类 + 逐快照对齐 + 每日 JSONL 流式落盘
4. ✅ **Unisound 输出映射**：v260804 字段（含 tools 双格式、thought/answer、model/reasoning_effort、Tool 双锚轮）
5. ✅ **吞吐与内存**：两遍解析 + add 后释放（峰值 47GB → 2GB）、精确计时（merge_write/parse 占 88%）
6. ⏳ **M5/MINOR 清理**、**M4**（manydata 交付 + rsync）、**历史 7 天补跑**

## 环境备忘

- pip/uv 必须用火山内网镜像 `https://mirrors.ivolces.com/pypi/simple/`（公网不通；uv 全局配置在 `~/.config/uv/uv.toml`）
- TOS 凭据来源：`/fs/nlp/liuchang/oss_login_info.txt`（严格保密，不入库）；已配置到 tosutil（`/root/.tosutilconfig`），loader 凭据由 config 命令管理
