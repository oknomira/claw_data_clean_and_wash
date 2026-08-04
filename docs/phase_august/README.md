# 八月阶段：OSS 数据接入与处理

本目录承载 2026-08 阶段（数据源切换为火山 TOS）的设计文档与任务规划。主计划见 `../phase_august_plan.md`，格式规范见 `../data_format_unisound.txt`（v260804，可能继续更新）。

## 阶段目标（摘自计划）

1. 适配新数据源（火山 TOS），执行类似任务：提取数据、清理去重、session 级前缀合并、整理到 Unisound 格式。
2. 新变化：session 合并时记录每一轮的 model 和 reasoning effort 信息。
3. 数据特点：产量大、存活短、重复多 → 流式处理模型，吞吐优先。
4. round feedback 本阶段跳过。
5. 独立 OSS loader CLI（人类可直接使用）；旧文档已归档至 `../archive/`。

## 已验证的数据事实（2026-08-04 实测）

- Bucket：`prod-chat-api-log`（login info 中 "chat-api-log" 为简称，真名见 Bucket 域名前缀）。
- 访问：tosutil 原生协议 + 外网端点 `tos-cn-shanghai.volces.com` 可用。**内网端点 `.ivolces.com` 不可达（决策：不再尝试）**——根因：桶在上海（cn-shanghai），本机在北京地域，火山云不支持跨地域内网互通。**方向：以外网直接下载推进**。S3 兼容端点签名后报 `InvalidPathAccess`，不使用。
- 对象路径：`maas-api-llm/chat-api-log/<YYYYMMDD>/<user_id>/<trace_id>.json`
- 每个 JSON = 一次 API 调用的完整日志：
  - 顶层：`id`(自增)、`trace_id`(文件名)、`user_id`、`model`、`code`(0=正常)、时间戳、token 统计（含 cache_read_tokens）
  - `request_param`：完整累积上下文 `messages`（system/user/assistant/tool）+ `tools`（OpenAI 格式）+ `stream`/`tool_choice`
  - `respose_content`：OpenAI 流式 chunk 列表（含 `delta.reasoning_content`），与 u2claw `response` 字段同构；**一份日志的输出流可能含多轮 agent 循环**（assistant→tool→assistant...）
- 会话关系：**user_id 目录 ≠ 单会话**。长会话是多快照前缀链（a ⊂ b ⊂ c，逐次包含）；短请求同目录下是多个独立请求（前缀共享 0）。聚类必须靠消息前缀，不能按目录。
- 消息里 assistant **无** reasoning 字段（推理只在各自快照的 respose_content 中）→ 历史轮 thought 必须逐快照重建保留。
- 模型不唯一：抽样见到 u2 与 glm-5.2。system 是 40KB+ 模板（如 OpenClaw），含 markdown 格式工具描述（非结构化）+ 行为约束。
- 规模粗估：~213 用户目录/天，单长会话 ~60 快照/天，单文件 60KB~600KB。

## 设计决策汇总（grill 拷问结论，2026-08-04）

| # | 决策点 | 结论 |
|---|---|---|
| 1 | 会话聚类 | **前缀匹配聚类**（user_id + 消息前缀），复用/改造现有 `session_merge.py` 思路；同目录多链各自独立 |
| 2 | 输出粒度 | **每日一个 JSONL**，每行一个完整 session；文件数最少（~213 行/天） |
| 3 | Chosen/Rejected | **Chosen=Rejected=模型名**（日志顶层 model，如 u2）；单答案场景；不写 effort 后缀 |
| 4 | 跨天会话 | **每日文件可重建**：会话跨天继续累计，当天以最新快照为准重新生成该行 |
| 5 | thought 保留 | **逐快照重建**：每个快照的 respose_content 重建本轮输出（reasoning_content→thought），累积完整会话 |
| 6 | 命名 | `domain=general`，`task_describe=api_log`（英文 query 加 `-en` 后缀沿用），`data_source=maas_service` |
| 7 | id | **trace_id**（会话级、稳定、可溯源回 TOS 对象） |
| 8 | system_prompt | **规则抽离**：工具描述移出（tools 用 request_param.tools 结构化定义），行为约束保留 |
| 9 | 注入 user 消息 | 保留进 dialog（真实发往模型的消息，影响上下文） |
| 10 | 失败快照 | code!=0：跳过输出重建，保留原始文件供追溯 |
| 11 | loader 技术栈 | **tos Python SDK**（原生协议），不依赖 tosutil 子进程 |
| 12 | 目录结构 | 标准三段式：download/（原始快照）、merged/（每日 JSONL）、archive/（按日 tar 不压缩）、work/ + logs/ |
| 13 | 调度 | `sync` 命令 + 可选定时（cron/容器）；本阶段手动为主 |
| 14 | 流式形态 | **边下边处理**：下载→解析重建→合并到内存会话表→按日落盘；处理完即归档，不保留小文件 |
| 15 | 去重语义 | **快照级去重**（前缀合并 + 失败跳过），不做跨会话内容去重 |
| 16 | CLI 命令集 | ls / cat / download / sync / status / archive / config 七个；**不做路径操作**（对象存储虚拟路径，ls 已覆盖） |
| 17 | reasoning_effort | 源数据无该字段，**默认留空字符串**（格式规范明确"主要用于 log 数据"） |
| 18 | 每轮 model | 该轮增量所属快照的顶层 model（会话中途换模型则各轮分别记录） |

## 任务规划

1. **OSS loader CLI**（独立工具，见 `oss-loader-design.md`）：
   - tos SDK 接入验证（原生端点、并发下载、断点续传、列举）
   - config / ls / cat / download / status / archive 命令
   - sync 主流程（下载 → 解析 → 合并 → 归档，见 `pipeline-design.md`）
2. **快照重建模块**：respose_content 多轮输出重建（现有 `reconstruct_final_assistant_message` 只重建单条，需扩展为多轮 agent 循环重建）
3. **会话合并模块**：前缀聚类 + 逐快照累积 + 每日 JSONL 重建
4. **Unisound 输出映射**：v260804 规范字段落地（含 tools 抽离、thought/answer、model/reasoning_effort、Tool 消息字符串化）
5. **吞吐与内存**：会话表换出策略、并发下载参数、归档节奏
6. **交付与同步**（后期）：manydata 子路径落盘 + 定期 rsync 服务

## 环境备忘

- pip/uv 必须用火山内网镜像 `https://mirrors.ivolces.com/pypi/simple/`（公网不通；uv 全局配置在 `~/.config/uv/uv.toml`）
- TOS 凭据来源：`/fs/nlp/liuchang/oss_login_info.txt`（严格保密，不入库）；已配置到 tosutil（`/root/.tosutilconfig`），loader 凭据由 config 命令管理
