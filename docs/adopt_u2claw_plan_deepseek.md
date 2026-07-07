<!--
 * @Author: Liu Chang liuchang@unisound.com
 * @Date: 2026-05-07 18:00:00
 * @LastEditors: Liu Chang liuchang@unisound.com
 * @LastEditTime: 2026-05-07 18:00:00
 * @Description: u2claw数据适配实施计划
 *
 * Copyright (c) 2026 by UNISOUND CORPORATION, All Rights Reserved.
-->
# u2claw 数据适配实施计划

## 一、任务分析

### 1.1 现状总结

#### 已有 Pipeline 架构
```
source_dir(tar) → 解压 → items.jsonl → JSONLImporter → DuckDB(samples表)
  → SessionMerge(user turns 前缀去重) → RoundFeedback(LLM双级评分)
  → UnifiedExporter(openai_round_feedback) → UnisoundExport(unisound格式)
```

关键模块：
- **导入**: `JSONLImporter` 通过 `extract_import_fields_from_payload()` 解析 JSONL，支持 OpenAI/UniRouter/Anthropic 三种格式检测
- **Session Merge**: `session_merge.py` 基于 user turns 的前缀去重，将同一对话的多个分支合并
- **Round Feedback**: `processors/round_feedback.py` 使用 `asyncio.Semaphore` 控制 LLM 并发
- **Pipeline**: `pipeline/service.py` 监控 source_dir 中的 tar 归档，增量化处理
- **容器**: Docker 部署，cron/loop 调度，Streamlit Web UI

#### u2claw 数据特征（已调研确认）
| 维度 | 详情 |
|------|------|
| 数据量 | 17 个 JSONL 文件，581MB，4,160 条记录 |
| 文件格式 | 每日增量 JSONL（非 tar 压缩），命名 `u2claw_data_{start}_to_{end}.jsonl` |
| 消息结构 | **两种格式** — Apr29及以前：`messages` 为 list；Apr30起：`messages` 为 dict wrapper（含 API params） |
| 对话特征 | 多轮工具调用，平均37条消息/对话，最多230条 |
| 关键差异 | **所有对话在 messages 中不完整**，最后一轮 assistant 回复在 `response` 字段（流式 chunk 列表） |
| 重叠问题 | 待验证：同一对话可能跨天出现在多个文件中（需做 session merge） |
| 特殊内容 | 327条含 base64 内联图片；34条 "(session bootstrap)" 系统触发消息 |
| 模型分布 | MiniMax-M2.5, MiniMax-M2.7, mimo-v2.5-pro, mimo-v2-pro, qwen3.6-35b-a3b |

### 1.2 核心挑战

#### 挑战1：response 字段重建
u2claw 的 `messages` 数组**永远不包含最后一轮 assistant 文本回复**。最后一轮结果在 `response` 字段中，是 OpenAI 流式 chunk 列表。需要将 chunks 合并重建为完整的 assistant message：
- 收集所有 `delta.content` 片段拼接为 `content`
- 收集所有 `delta.reasoning_content` 片段拼接为 `reasoning_content`
- 收集所有 `delta.tool_calls` 合并为完整 `tool_calls`
- 处理 finish_reason（stop / tool_calls / length）

#### 挑战2：messages 双格式兼容
- Structure A (Apr29-): `{"messages": [...]}` — 直接 list
- Structure B (Apr30+): `{"messages": {"model": "...", "messages": [...], "tools": [...], ...}}` — dict wrapper

需要统一提取路径。

#### 挑战3：Session Merge 适用性
u2claw 数据是否需要在同一文件内做 session merge？是否跨文件做？需实际抽样验证对话重叠情况。Session merge 的算法（基于 user turns 前缀去重）理论上适用于 u2claw，但需要确认：
- u2claw 的 user 内容格式（content 为 list of parts，需 text 抽取逻辑一致）
- 是否存在跨天相同对话（冷启动时全量 merge 需覆盖历史数据）

#### 挑战4：Pipeline 架构适配
现有 pipeline 只监控 tar 归档文件，u2claw 是裸 JSONL 文件。需要：
- 新增 JSONL 直接监控能力（不依赖 tar 解压）
- 或者约定 u2claw 数据也打成 tar（增加上游负担）

#### 挑战5：LLM 并发共享
要求 u2claw 和 unirouter 的 round feedback 共用同一个 LLM 并发限制。目前 `asyncio.Semaphore` 是 per-processor 的，两个数据源如果分别跑 processor 则需要全局共享。

### 1.3 路径对比

| 维度 | 方案A：预处理转unirouter格式 | 方案B：原生导入+复用后续流程 |
|------|---------------------------|--------------------------|
| 数据流转 | u2claw→转换脚本→unirouter格式JSONL→tar→现有pipeline | u2claw JSONL→新Importer→DuckDB→SessionMerge→RoundFeedback→Export |
| 信息保真 | 需考虑转换是否丢失 response chunks 信息 | 原始数据完整保留在 raw_json |
| 存储开销 | 双份数据（原始+转换后） | 单份数据 |
| 开发量 | 小（独立脚本） | 中（需改造 import/pipeline） |
| 维护性 | 多一个转换步骤，运维复杂 | 统一 pipeline，维护简单 |
| Session merge | 需在转换时或之后做 | 可直接复用现有 session merge |

**结论：采用方案B（原生导入+复用后续流程）**。理由：
1. 无损：`raw_json` 保留完整原始数据，`normalized_messages` 为标准化格式
2. 复用：session merge 和 round feedback 完全复用，仅需改造导入层
3. 增量友好：新增 JSONL 文件监控与原 tar 监控可共存
4. 统一运维：一个容器、一个 DuckDB、一个调度周期

---

## 二、架构设计

### 2.1 数据流设计

> **注**：当前 `_discover_source_files()` (service.py:292) 只通过 `_is_supported_source_archive()` (service.py:954) 匹配 tar/tgz 等归档后缀，**不支持 .jsonl**。`_process_source_file()` (service.py:356) 默认走解压→找 items.jsonl 路径。因此 JSONL 直读是一条需要全链路新增的分支。

```
u2claw_data/*.jsonl (每日增量)
  │
  ▼
PipelineService.run_once()
  │
  ├─ _discover_source_files() 【修改】新增 .jsonl 后缀匹配
  ├─ _process_source_file() 【修改】检测 .jsonl 后缀路由到新分支
  │     │
  │     ├─ _process_jsonl_source() 【新增】直接读取 JSONL（跳过解压）
  │     │     └─ JSONLImporter.import_lines_with_summary() 【复用】导入 DuckDB
  │     │           │
  │     │           └─ extract_import_fields_from_payload() 【修改】自动检测 u2claw 格式
  │     │                 ├─ extract_messages_from_payload() 支持 dict wrapper
  │     │                 ├─ reconstruct_final_assistant_message() 追加末轮 assistant
  │     │                 └─ extract_normalized_tools_from_payload() 支持 messages.tools 路径
  │     │
  │     └─ Post-processing 适配（extracted_dir 为 None, items_paths 指向源文件）
  │
  ├─ run_session_merge() 【复用】
  ├─ _run_round_feedback_for_samples() 【复用】
  └─ _export_file_result() 【复用】
       │
       ├─ UnifiedExporter → openai_round_feedback.jsonl
       └─ Unisound Export → unisound.jsonl
```

### 2.2 模块关系图

```
claw_data_filter/
├── models/
│   └── sample.py          # 【修改】新增 u2claw 格式检测和提取
├── importers/
│   ├── jsonl_importer.py  # 【复用】无需修改
│   └── u2claw_response.py # 【新增】response chunk 重建逻辑（格式适配，放在 importers/ 语义更准确）
├── pipeline/
│   ├── config.py           # 【修改】新增 JSONL source type 配置项
│   └── service.py          # 【修改】新增 JSONL 发现+处理；SourceFilePlan 新增 source_type 字段
├── session_merge.py        # 【复用】无需修改
├── processors/
│   └── round_feedback.py   # 【复用】无需修改（并发控制通过 pipeline 调度层保证）
└── llm/
    └── async_client.py     # 【复用】无需修改

configs/
├── u2claw_autoprocess.pipeline.toml  # 【新增】u2claw 专用配置
└── unisound_export.u2claw.json       # 【新增】u2claw → unisound 转换配置

docker/
└── entrypoint.sh           # 评估是否需要新增启动脚本（首阶段可不改）
```

---

## 三、详细设计

### 3.1 response 重建模块 (`importers/u2claw_response.py`)

> **文件位置说明**：response 重建是"导入时的格式适配"逻辑，而非通用数据模型，放在 `importers/` 下语义更准确。

#### 3.1.1 流式 chunk 格式分析

一个典型的 `response` 字段结构：
```json
[
  {"choices": [{"delta": {"role": "assistant", "content": ""}}], "finish_reason": null},
  {"choices": [{"delta": {"reasoning_content": "思考内容片段1"}}], "finish_reason": null},
  {"choices": [{"delta": {"reasoning_content": "思考内容片段2"}}], "finish_reason": null},
  {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_xxx", "function": {"name": "tool_name", "arguments": "参数"}}]}}], "finish_reason": null},
  {"choices": [{"delta": {}}], "finish_reason": "tool_calls"},
  {"choices": [], "usage": {"completion_tokens": 325, "prompt_tokens": 52414, "total_tokens": 52739}}
]
```

#### 3.1.2 重建算法

```python
def reconstruct_final_assistant_message(response_chunks: list[dict]) -> dict | None:
    """从流式response chunks重建最后一轮assistant消息.

    Returns:
        OpenAI格式的assistant消息dict, 如果没有有效内容则返回None:
        {
            "role": "assistant",
            "content": "拼接的文本内容" | None,
            "reasoning_content": "拼接的思考内容" | None,
            "tool_calls": [完整工具调用列表] | None
        }
    """
    content_parts = []
    reasoning_parts = []
    tool_calls_by_index = {}  # {index: {id, function_name, arguments_parts}}

    for chunk in response_chunks:
        choices = chunk.get("choices", [])
        if not choices:
            continue
        delta = choices[0].get("delta") or {}

        # 收集 content
        c = delta.get("content")
        if c:
            content_parts.append(c)

        # 收集 reasoning_content
        rc = delta.get("reasoning_content")
        if rc:
            reasoning_parts.append(rc)

        # 收集 tool_calls (分 index 累积)
        tc_list = delta.get("tool_calls") or []
        for tc in tc_list:
            idx = tc.get("index", 0)
            if idx not in tool_calls_by_index:
                tool_calls_by_index[idx] = {
                    "id": tc.get("id"),
                    "type": tc.get("type", "function"),
                    "function": {"name": None, "arguments": ""}
                }
            entry = tool_calls_by_index[idx]
            if tc.get("id"):
                entry["id"] = tc["id"]
            func = tc.get("function") or {}
            if func.get("name"):
                entry["function"]["name"] = func["name"]
            if func.get("arguments"):
                entry["function"]["arguments"] += func["arguments"]

    # 组装结果
    result = {"role": "assistant"}
    result["content"] = "".join(content_parts) or None
    result["reasoning_content"] = "".join(reasoning_parts) or None

    sorted_calls = [
        tool_calls_by_index[i] for i in sorted(tool_calls_by_index.keys())
    ]
    result["tool_calls"] = sorted_calls or None

    # 完全为空则返回 None
    if not any([result["content"], result["reasoning_content"], result["tool_calls"]]):
        return None

    return result
```

#### 3.1.3 边界情况处理

| 场景 | 处理方式 |
|------|----------|
| `response` 为空列表 | 不追加 assistant message |
| 只有 reasoning_content 无 content | 保留 reasoning_content |
| finish_reason="length" | 正常拼接，标记截断（在 metadata 中记录） |
| tool_calls 跨多个 chunk 返回 | 按 index 分组累积 id + function.name + function.arguments |
| 首个 chunk 只有 role 无内容 | 跳过 role 信息，不影响拼接 |
| 末尾 usage chunk (choices=[]) | 正常跳过 |

### 3.2 格式检测和提取改造 (`models/sample.py`)

#### 3.2.1 现有 `extract_messages_from_payload()` 改造

当前逻辑：
```python
def extract_messages_from_payload(data):
    messages = data.get("messages")
    if isinstance(messages, list):
        return messages
    # unirouter 路径
    request = data.get("request")
    if isinstance(request, dict):
        body_json = request.get("bodyJson")
        if isinstance(body_json, dict):
            nested_messages = body_json.get("messages")
            if isinstance(nested_messages, list):
                return nested_messages
    return []
```

新增 u2claw 格式分支：
```python
def extract_messages_from_payload(data):
    messages = data.get("messages")
    # u2claw Structure B: messages 是 dict wrapper
    if isinstance(messages, dict):
        nested = messages.get("messages")
        if isinstance(nested, list):
            return nested
        return []
    if isinstance(messages, list):
        return messages
    # unirouter 路径 (不变)
    ...
```

#### 3.2.2 `extract_normalized_messages_from_payload()` 改造

u2claw 的 system prompt 在 messages 列表中已有（第一个 role="system"），但 Structure B 的 dict wrapper 中有 `tools` 字段也需要提取。

关键改动：从 u2claw 的 `response` 字段重建最后一个 assistant message 并追加到 normalized_messages。

新增函数（在 `importers/u2claw_response.py` 中）：
```python
def extract_u2claw_final_assistant(data: dict) -> dict | None:
    """从u2claw response重建并返回最后一个assistant消息."""
    response = data.get("response")
    if not isinstance(response, list) or not response:
        return None
    return reconstruct_final_assistant_message(response)
```

**重要设计决策**：
1. response 重建在 `extract_import_fields_from_payload()` 中进行，将重建的 assistant message 追加到 `normalized_messages` 末尾。这样后续 session merge 和 round feedback 逻辑完全不受影响——它们只看到完整的 messages 列表。
2. **防御性检查**：如果 `messages` 末尾已经是 `role="assistant"` 的消息（即原始数据已包含末轮 assistant），则不再追加，避免重复。判断依据：重建的 assistant 与 messages 最后一条 assistant 的 content 前缀是否一致。

#### 3.2.3 `extract_normalized_tools_from_payload()` 改造

u2claw Structure B 中 tools 在 `messages.tools` 路径下：
```python
def extract_normalized_tools_from_payload(data):
    body_json = extract_request_body_json(data)

    # u2claw: tools 在 messages dict wrapper 中
    messages = data.get("messages")
    if isinstance(messages, dict):
        tools = messages.get("tools")
        if isinstance(tools, list):
            return tools  # OpenAI 格式，直接返回

    # 原有逻辑
    tools = body_json.get("tools")
    ...
```

#### 3.2.4 `extract_source_metadata_from_payload()` 改造

u2claw 有特有的 metadata 字段（id, created_at, user_id, model_name 等）：
```python
# 在 first_non_empty 查询链中添加 u2claw 特有字段
"timestamp": first_non_empty(
    data.get("timestamp"), data.get("created_at"), request.get("timestamp")
),
"model_requested": first_non_empty(
    body_json.get("model"), data.get("model"), data.get("model_name")
),
"user_id": first_non_empty(data.get("user_id")),
"u2claw_id": first_non_empty(data.get("id")),  # 原始 u2claw conversation id
```

### 3.3 Pipeline 改造 (`pipeline/service.py` 和 `pipeline/config.py`)

> **当前状态确认**：`_is_supported_source_archive()` (service.py:954) 只匹配 `SOURCE_ARCHIVE_SUFFIXES`(tar/tgz/tbz2/txz)，不含 `.jsonl`。`_process_source_file()` (service.py:356) 默认走解压+找 items.jsonl 路径。JSONL 直读是一条**需要全链路新增**的分支，涉及文件发现、指纹计算、处理路由、状态记录和导出命名等多个环节。

#### 3.3.1 改造点一览

| 改造位置 | 当前行为 | 需要的改动 |
|----------|---------|-----------|
| `service.py:39-50` 常量 | `SOURCE_ARCHIVE_SUFFIXES` 仅含 tar 系后缀 | 新增 `SOURCE_JSONL_SUFFIXES = (".jsonl",)` |
| `service.py:954` `_is_supported_source_archive()` | 只匹配 archive 后缀 | 扩展为同时匹配 `.jsonl`，或新增 `_is_supported_source_file()` 统一入口 |
| `service.py:292` `_discover_source_files()` | 只扫描 archive 后缀文件 | JSONL 文件同样生成 `SourceFilePlan` 参与指纹+claim 流程 |
| `service.py:54` `SourceFilePlan` | 无 type 字段 | 新增 `source_type: str` 字段（`"tar"` / `"jsonl"`） |
| `service.py:356` `_process_source_file()` | 只有 tar 解压分支 | 新增 `if plan.source_type == "jsonl"` 路由到 JSONL 直读分支 |
| `service.py` 新增方法 | 无 | 新增 `_process_jsonl_source()` — 直接打开 JSONL 文件导入 |
| `service.py:946` `_fingerprint_file()` | 现有逻辑对 JSONL 适用 | 无需改动 |
| `service.py:960` `_safe_file_stem()` | 按 tar 后缀 stripping | 需支持 `.jsonl` 后缀 stripping |
| 状态表 `pipeline_source_files` | `extracted_dir` / `items_paths` 等字段 | 对 JSONL 源文件 `extracted_dir=None`, `items_paths=[源文件路径]` |
| 导出命名 `_export_file_result()` | 按 source_name stem 命名 | JSONL 的 stem 同样适用 |

#### 3.3.2 新增 `_process_jsonl_source()` 方法

```python
def _process_jsonl_source(self, run_id: str, plan: SourceFilePlan) -> ProcessedFileResult | None:
    """处理裸 JSONL 源文件（无需解压，直接导入）."""
    importer = JSONLImporter(self.config.paths.db_path)
    try:
        with plan.source_path.open("r", encoding="utf-8") as handle:
            import_summary = importer.import_lines_with_summary(
                handle,
                skip_errors=self.config.import_settings.skip_errors,
                workers=self.config.import_settings.workers,
                chunk_size=self.config.import_settings.chunk_size,
                max_pending_chunks=self.config.import_settings.max_pending_chunks,
                reconnect_every_chunks=self.config.import_settings.reconnect_every_chunks,
            )
    finally:
        importer.close()

    return ProcessedFileResult(
        source_path=plan.source_path,
        source_name=plan.source_name,
        extracted_dir=None,       # JSONL 无需解压目录
        items_paths=[plan.source_path],  # 源文件即 items 文件
        imported_sample_uids=import_summary.imported_sample_uids,
        imported_count=import_summary.imported_count,
    )
```

#### 3.3.3 `_process_source_file()` 路由逻辑

```python
def _process_source_file(self, run_id, plan):
    if plan.source_type == "jsonl":
        return self._process_jsonl_source(run_id, plan)
    else:
        # 原有 tar 解压+导入逻辑
        ...
```

### 3.4 共享 LLM 并发限制

#### 3.4.1 问题分析

需求要求 u2claw 和 unirouter 的 round feedback 共用同一个 LLM 并发限制。

当前 `RoundFeedbackProcessor` 的 semaphore 是实例级 (`round_feedback.py:759`: `self.semaphore = asyncio.Semaphore(self.max_concurrency)`)，仅在单进程单事件循环内有效。**模块级 asyncio.Semaphore 不能跨进程/跨容器生效**，因此不能用共享 Semaphore 对象来解决问题。

#### 3.4.2 方案（结论）：独立配置 + pipeline.lock 保证串行执行

首阶段采用最简单的可行方案：**u2claw 使用独立配置文件，通过调度层保证不与 unirouter 同时运行**。

```
同一宿主机:
  unirouter pipeline (config A) ──→ pipeline.lock ──→  RoundFeedback (Semaphore=N)
  u2claw pipeline   (config B) ──→ pipeline.lock ──→  RoundFeedback (Semaphore=N)
                                        ↑
                              只有一方能持有锁，自然串行
```

具体手段：
1. u2claw 使用独立的 pipeline TOML 配置（独立 DuckDB、独立 source_dir、独立 export_dir）
2. u2claw pipeline 配置中 `round_feedback.workers` 与 unirouter 保持一致（共享同一个 LLM endpoint 的预算语义）
3. 通过现有的 `pipeline.lock` (fcntl.flock LOCK_EX) 机制保证同一时间只有一个 pipeline run 在执行
4. 如果两个 pipeline 实例在同一容器中运行，通过 cron 错开调度时间（如 unirouter 每小时的 :00 和 :30，u2claw 每小时的 :15 和 :45）
5. 两个 pipeline 都配置相同的 `llm.endpoint`，共享 LLM 服务的实际处理能力

此方案的优点：
- 不需要修改 `RoundFeedbackProcessor` 或 `AsyncLLMClient`
- 不需要引入跨进程并发原语
- LLM 并发自然受控（同时只有一方在调用）
- 部署简单：新增一个容器或用环境变量切换配置均可

#### 3.4.3 后续优化方向（非首阶段目标）

如果后续数据量增长导致串行执行成为瓶颈，可考虑：
- 统一 pipeline：单次 run 处理多个数据源 → 统一 session merge → 统一 round feedback → 按源导出
- 这需要改造 PipelineConfig、source discovery、状态表等，属于架构升级，当前不做

### 3.5 Session Merge 对 u2claw 的适用性

#### 3.5.1 重叠场景分析

u2claw 数据从 4月20日到5月6日共17天，每天一个文件。重叠可能发生在：
1. **同一天内**：同一对话的多次快照（类似 unirouter 场景）
2. **跨天**：对话在两天边界上产生，两天文件各有一部分

#### 3.5.2 验证策略

在开发阶段，先导入全部 4,160 条数据，运行 session merge（dry-run），分析：
- 有多少 group（shared first user turn）
- 有多少 exact duplicate / prefix merge
- 跨文件 overlap 的程度

根据结果调整 `min_prefix_turns` 参数。

#### 3.5.3 潜在问题

Session merge 依赖 `extract_real_user_turns()` 从 `raw_json` 或 `normalized_user_turns_json` 提取 user turns。u2claw 的 user content 格式是 `[{"type": "text", "text": "..."}]`，`_extract_text_parts()` 已经正确处理这种格式。✅

### 3.6 Pipeline 配置设计

新增 u2claw 专属配置段，与 unirouter 可以共存于同一 TOML：

```toml
# configs/u2claw_autoprocess.pipeline.toml
[paths]
source_dir = "/kanas/nlp/liuchang/manydata/u2claw_data"
unpack_dir = "/kanas/nlp/liuchang/manydata/u2claw_uncompress"  # JSONL 不需要解压
work_dir = "/kanas/nlp/liuchang/manydata/u2claw_in_process"
db_path = "/kanas/nlp/liuchang/manydata/u2claw_duckdb/incremental_pipeline.duckdb"
export_dir = "/kanas/nlp/liuchang/manydata/u2claw_unisound_format"
log_dir = "/kanas/nlp/liuchang/manydata/u2claw_in_process/logs"

[llm]
# 与 unirouter 共用同一个 LLM endpoint
endpoint = "http://127.0.0.1:8000/v1"
model_id = "qwen35"
timeout = 120.0
max_retries = 6
retry_base_delay = 10.0
retry_max_delay = 120.0

[import]
workers = 2
chunk_size = 4
max_pending_chunks = 2
reconnect_every_chunks = 25
skip_errors = true

[session_merge]
enabled = true
workers = 16
batch_size = 512
min_prefix_turns = 2

[round_feedback]
enabled = true
workers = 2
batch_size = 4

[export]
response_progress_rate = ""
user_satisfied_rate = ""
user_negative_feedback_rate = ""
empty_response = false
num_turns_min = 1
session_merge_keep = true
has_error = false
keep_intermediate = true
unisound_config_path = "configs/unisound_export.u2claw.json"

[schedule]
cron = "*/30 * * * *"

[web]
host = "0.0.0.0"
port = 8502  # 与 unirouter Web UI 端口区分
```

#### 3.6.1 单容器双 Pipeline 部署（首阶段）

首阶段采用最简方案：**独立配置文件 + cron 错开调度**，不改造 PipelineConfig 引入多 data_source 编排。

```
容器内:
  ├─ cron/loop → unirouter pipeline-run (config=autoprocess.pipeline.toml)
  │                 └─ pipeline.lock 互斥
  └─ cron/loop → u2claw pipeline-run   (config=u2claw_autoprocess.pipeline.toml)
                    └─ pipeline.lock 互斥
```

部署方式（二选一）：
- **方式1（推荐）**：新增容器，`CONFIG_PATH` 环境变量指向 `configs/u2claw_autoprocess.pipeline.toml`
- **方式2**：同一容器，新增 shell 脚本定时切换 CONFIG_PATH 调用 pipeline-run

#### 3.6.2 后续优化方向：统一多源编排（非首阶段）

如果后续需要统一管理（共享 DuckDB、统一 session merge），可考虑改造 PipelineConfig 新增 `data_sources` 配置段。但这涉及 `_discover_source_files`、状态表语义、导出命名、日志归属和 Web 展示边界的全面改造，属于架构升级，当前不做。

---

## 四、文件计划

### 4.1 新增文件

| 文件 | 用途 | 预估行数 |
|------|------|----------|
| `claw_data_filter/importers/u2claw_response.py` | Response chunk 重建逻辑（格式适配层） | ~120 |
| `configs/u2claw_autoprocess.pipeline.toml` | u2claw 管道配置 | ~50 |
| `configs/unisound_export.u2claw.json` | u2claw → unisound 转换配置 | ~30 |
| `tests/test_u2claw_response.py` | Response 重建单元测试 | ~200 |
| `tests/test_u2claw_import.py` | u2claw 导入集成测试 | ~150 |
| `tests/data/u2claw/` | 测试用 u2claw 样例数据（从真实数据抽样） | 10条+ |

### 4.2 修改文件

| 文件 | 改动内容 | 风险级别 |
|------|----------|----------|
| `claw_data_filter/models/sample.py` | `extract_messages_from_payload()` 新增 dict wrapper 分支；`extract_normalized_tools_from_payload()` 新增 `messages.tools` 路径；`extract_import_fields_from_payload()` 追加重建的 assistant；`extract_source_metadata_from_payload()` 新增 u2claw 字段 | 中 |
| `claw_data_filter/pipeline/service.py` | `SourceFilePlan` (service.py:54) 新增 `source_type` 字段；`SOURCE_ARCHIVE_SUFFIXES` 常量区新增 JSONL 后缀；`_is_supported_source_archive()` 扩展/新增 `_is_supported_source_file()`；`_discover_source_files()` JSONL 纳入扫描；新增 `_process_jsonl_source()` 方法；`_process_source_file()` 添加 source_type 路由；`_safe_file_stem()` 支持 .jsonl | 中 |
| `claw_data_filter/pipeline/config.py` | 如需配置项新增（如 `source_format`），在 PipelineConfig 中增加可选字段 | 低 |

### 4.3 不修改的模块（复用）

以下模块无需任何改动：
- `claw_data_filter/importers/jsonl_importer.py` — 通用 JSONL 导入，不感知 u2claw
- `claw_data_filter/session_merge.py` — 基于 user turns，格式无关
- `claw_data_filter/processors/round_feedback.py` — 处理 normalized_messages，格式无关
- `claw_data_filter/exporters/unified_exporter.py` — 基于 DuckDB 结构化字段导出
- `claw_data_filter/llm/async_client.py` — LLM 客户端与格式无关

---

## 五、逐步开发计划

### Phase 0: 样本准备与假设验证（0.5天）

**目标**：在编码前固化测试样本，验证核心假设。

**任务**：

1. **抽取最小测试集**（10-15条），覆盖：
   - Structure A（messages=list）和 Structure B（messages=dict wrapper）
   - 至少四种结束类型：纯文本 stop、reasoning + 文本 stop、tool_calls 结束、response 为空
   - 含 base64 image 的 user content
   - 含 "(session bootstrap)" 消息

2. **三项事实确认**（避免基于错误前提编码）：
   - [ ] **末轮 assistant 存在性**：统计 4160 条中 messages 末尾已是 `role="assistant"` 的占比。如果存在，需要决定是"跳过追加"还是"用 response 覆盖/补全"。
   - [ ] **跨天重叠程度**：抽样分析同 user_id 的对话是否跨文件出现，初步评估 session merge 的必要性和覆盖范围（全历史 vs 仅当前文件）。
   - [ ] **数据源增长预期**：确认上游是否持续产出 u2claw 数据。如果停止增长，增量处理优先级可降低；如果持续增长，需确保自动增量 pipeline 可靠。

3. **验证核心假设**：
   - `_extract_text_parts()` 对 u2claw user content 格式 `[{"type":"text","text":"..."}]` 的兼容性 — 已有代码中验证
   - u2claw user content 是否有多余的 sender wrapper / timestamp 前缀需要 normalize

4. **固化为 `tests/data/u2claw/` 下的测试 fixtures**

**产出**：
- 最小测试数据集（可直接被测试引用）
- 字段映射清单
- 三项事实确认结果：末轮 assistant 存在性、跨天重叠程度、数据源增长预期
- 风险边界说明

**阶段验收**：
- 测试 fixtures 就绪，可直接被 `test_u2claw_response.py` 引用
- 已能用样本回答"是否总是需要追加末轮 assistant"
- 已明确增量 pipeline 是首阶段必须项还是可延后项
- 核心假设确认无误或已知风险已记录

### Phase 1: 核心数据转换层（1-2天）

#### Step 1.1: u2claw response 重建模块
- [ ] 创建 `claw_data_filter/importers/u2claw_response.py`
  - `reconstruct_final_assistant_message(response_chunks: list[dict]) -> dict | None`
  - 处理 content、reasoning_content、tool_calls 三种 delta 类型
  - 处理 finish_reason 标记
- [ ] 创建 `tests/test_u2claw_response.py`
  - 单个 chunk 测试用例
  - 多个 content chunks 拼接
  - tool_calls 跨 chunk 累积
  - reasoning_content 拼接
  - 空 response / 空 choices 边界
  - finish_reason 各种类型
  - 使用 Phase 0 准备的测试 fixtures

#### Step 1.2: 格式检测和提取改造
- [ ] 修改 `claw_data_filter/models/sample.py`
  - `extract_messages_from_payload()` 新增 dict wrapper 路径
  - `extract_normalized_tools_from_payload()` 新增 `messages.tools` 路径
  - `extract_import_fields_from_payload()` 追加重建的 assistant 到 normalized_messages
  - `extract_source_metadata_from_payload()` 新增 u2claw 元数据字段映射
  - 新增防御性检查：如 messages 末尾已是 assistant 则不重复追加
- [ ] 创建 `tests/test_u2claw_import.py`
  - Structure A 数据导入测试
  - Structure B 数据导入测试
  - 含 response 的完整流程测试
  - 空 response 测试
  - base64 image content 测试
  - **空 response 语义验证**：只有 tool_calls 的 assistant 不算 empty_response

**阶段验收**：
- 单条 u2claw 记录输入 → 标准 payload 输出
- content / reasoning_content / tool_calls 无丢失
- sample_uid、normalized_messages_json、normalized_tools_json、normalized_user_turns_json 结构正确
- num_turns、expected_judgment_count、num_tool_calls、empty_response 派生字段正确

### Phase 2: Pipeline 集成（1天）

#### Step 2.1: Pipeline 改造
- [ ] 修改 `claw_data_filter/pipeline/service.py`
  - `SourceFilePlan` (service.py:54) 新增 `source_type: str` 字段
  - 常量区新增 `SOURCE_JSONL_SUFFIXES`
  - `_is_supported_source_archive()` 扩展为同时支持 `.jsonl`
  - `_discover_source_files()` JSONL 纳入扫描+指纹+claim 流程
  - 新增 `_process_jsonl_source()` 方法（直读 JSONL，跳过解压）
  - `_process_source_file()` 添加 source_type 路由
  - `_safe_file_stem()` 支持 `.jsonl` 后缀 stripping
  - `_export_file_result()` 适配 `extracted_dir=None` 的情况
- [ ] 修改 `claw_data_filter/pipeline/config.py`（仅在需要新配置项时）
  - 可选新增 `source_format` 或类似字段

#### Step 2.2: 配置准备
- [ ] 创建 `configs/u2claw_autoprocess.pipeline.toml`
- [ ] 创建 `configs/unisound_export.u2claw.json`（基于现有 unisound export config 修改 data_source）

**阶段验收**：
- `pipeline-run --config configs/u2claw_autoprocess.pipeline.toml` 可成功执行
- 导入数据落在独立 DuckDB 中
- 运行状态记录在 pipeline_* 表中正确
- 二次运行仅处理新增文件（增量正确）

### Phase 3: 端到端验证（1天）

#### Step 3.1: 全量数据导入与验证
- [ ] 使用 CLI 命令导入全部 4160 条 u2claw 数据
- [ ] 验证导入成功率和字段完整性
- [ ] 运行 session merge（dry-run），分析重叠情况
- [ ] 抽样运行 round feedback，验证 LLM 评分质量
- [ ] 运行 export，验证 openai_round_feedback 输出
- [ ] 运行 unisound export，验证 unisound 格式输出

#### Step 3.2: 边界情况排查
- [ ] 检查导入错误日志，修复问题
- [ ] 验证 tool_calls 重建的正确性（对比原始 chunk）
- [ ] 验证 reasoning_content 完整性
- [ ] 检查空 response 样本的处理
- [ ] **确认 empty_response 语义**：tool_calls-only assistant（有 tool_calls 无 text content）不算 empty_response；验证 `has_empty_response()` 在此场景下返回 False

#### Step 3.3: 数据一致性验证
- [ ] 抽样验证 raw_json 与 normalized_messages 的语义一致性：session merge 通过 raw_json 回退路径提取的 user turns，与通过 normalized_user_turns_json 读取的结果一致
- [ ] 验证 round feedback 看到的 normalized_messages 包含重建后的完整末轮 assistant

### Phase 4: 容器部署（0.5天）

#### Step 4.1: 容器配置
- [ ] 新增 Docker 运行脚本 `scripts/docker_run_u2claw_pipeline.sh`（`CONFIG_PATH` 指向 u2claw 配置）
- [ ] 验证容器内 cron/loop 调度和增量处理
- [ ] 验证与 unirouter 容器并存时 pipeline.lock 互斥（各自有独立 work_dir，不存在锁争用）
- [ ] 验证 LLM 并发：通过 cron 错开保证同时只有一个 pipeline 调用 LLM

**阶段验收**：
- 容器镜像可用
- 冷启动全量处理和后续增量均正常
- LLM 调用不会因两个 pipeline 同时运行而超限

---

## 六、测试计划

### 6.1 单元测试

| 测试模块 | 测试内容 | 用例数估计 |
|----------|----------|-----------|
| `test_u2claw_response.py` | chunk 重建各场景 | 15+ |
| `test_u2claw_import.py` | 格式检测、消息提取、元数据 | 12+ |
| `tests/test_sample.py` (扩展) | u2claw payload 的 import_fields 提取 | 5+ |

### 6.2 集成测试

| 测试场景 | 验证方法 |
|----------|----------|
| 全量导入 | 4160条全部成功导入，验证 record count |
| Session merge 正确性 | 对比 merge 前后 sample 数量，抽验 merge reason |
| **raw_json ↔ normalized 一致性** | **抽样验证 session merge 通过 raw_json 回退路径提取的 user turns 与通过 normalized_user_turns_json 读取的结果一致；确保 round feedback 和 session merge 看到的消息内容相同** |
| Round feedback 可用性 | 抽样 50 条运行 round feedback，验证评分结果格式 |
| Export 完整性 | 验证 export jsonl 格式和 unisound 格式正确性 |
| 增量导入 | 新增 JSONL 文件，验证仅处理新文件 |
| 重复导入幂等性 | 同文件再次导入，验证不重复（sample_uid 去重） |
| empty_response 语义 | 验证 tool_calls-only assistant 不算 empty_response |

### 6.3 回归测试

- [ ] 运行现有 152 个测试确保无回归
- [ ] 验证 unirouter pipeline 不受影响

### 6.4 性能基准

| 指标 | 目标 | 测量方法 |
|------|------|----------|
| 全量导入耗时 | < 5分钟 (4160条/581MB) | 单次导入计时 |
| Session merge 耗时 | < 2分钟 (4160条) | 计时 |
| Round feedback 吞吐 | 与 unirouter 相同 | 对比处理速度 |
| 增量检测延迟 | < 30秒 (调度间隔内) | 检查调度日志 |

---

## 七、Git 提交阶段

### Stage 1: 核心数据转换
```
feat: add u2claw response chunk reconstruction
- Add importers/u2claw_response.py with reconstruct_final_assistant_message()
- Handle content, reasoning_content, and tool_calls streaming chunks
- Handle finish_reason markers (stop/tool_calls/length)
- Add comprehensive unit tests
```

### Stage 2: 格式检测和提取
```
feat: add u2claw format detection and message extraction
- Support u2claw messages dict wrapper format (Structure B)
- Extract tools from messages.tools path
- Append reconstructed final assistant to normalized_messages
- Map u2claw-specific metadata fields
- Add import integration tests
```

### Stage 3: Pipeline 集成
```
feat: integrate u2claw JSONL processing into pipeline
- Add JSONL suffix support to source file discovery
- Add _process_jsonl_source() for direct JSONL import (skip tar extraction)
- Add source_type field to SourceFilePlan (service.py:54) for format routing
- Add u2claw pipeline configuration TOML
```

### Stage 4: 端到端验证与修复
```
fix: u2claw edge cases from full import validation
- Fix any issues found during 4160-record import
- Adjust session merge parameters for u2claw data
- Validate round feedback quality on u2claw samples
```

### Stage 5: 部署配置
```
chore: add u2claw container deployment scripts
- Add Docker run script for u2claw pipeline
- Add unisound export config for u2claw data source
- Document deployment procedure
```

---

## 八、风险和缓解

| 风险 | 影响 | 缓解措施 |
|------|------|----------|
| response chunk 格式不完全稳定 | 重建丢失信息 | 保留 raw_json；用真实数据归纳稳定模式再冻结聚合逻辑；单元测试覆盖各种 chunk 组合 |
| Session merge 逻辑不适用 u2claw | 数据重复或误合并 | 先 dry-run 分析实际重叠模式；必要时调整 min_prefix_turns |
| LLM 并发超限 | API 限流/超时 | 独立配置 + cron 错开调度；pipeline.lock 保证串行；两个 pipeline 配置相同 workers 数 |
| 内存占用过高 | OOM | u2claw 单条数据最大约 230 条消息，尚可控；注意 base64 image 占用 |
| unirouter pipeline 回归 | 现有功能受损 | 完整运行现有 152 个测试；改动集中在导入层 |
| raw_json 回退路径不一致 | 后续新增代码可能直读 raw_json 绕过 extraction 函数 | **设计约束**：所有从 raw_json 回读消息的路径必须走 `extract_messages_from_payload()` 或 `extract_import_fields_from_payload()`，不允许直接 `data["messages"]` 访问。当前两条回退路径 (session_merge.py:349 和 duckdb_store.py:710) 已通过此约束验证兼容 |

---

## 九、验收标准对照

| # | 验收标准 | 实现方式 |
|---|----------|----------|
| 1 | 转换无损 | raw_json 保留完整原始数据；normalized_messages 追加重建 assistant |
| 2 | 可走完后续流程 | 复用 session merge + round feedback + export；产出 unisound format |
| 3 | 容器集成，自动增量 | 新增 JSONL 监控；每日增量文件自动处理；冷启动全量处理 |
| 4 | 共享 LLM 并发限制 | 独立配置 + pipeline.lock 串行执行 + cron 错开调度；两个 pipeline 使用相同 LLM endpoint |
| 5 | 支持并行处理 | JSONL 导入使用 ProcessPoolExecutor；session merge 并行；round feedback 异步并发 |

---

## 十、开放问题

1. **u2claw 数据跨天重叠程度** — 需全量导入后运行 session merge 分析。如重叠严重，session merge 可合并；如不重叠，可降低 min_prefix_turns。

2. **"所有对话在 messages 中都不含末轮 assistant"的确定性** — 当前数据探索结论是 0 条以 assistant 结束。但 plan 中已加入防御性检查（如已存在则不重复追加）。全量导入后需再次确认此假设。

3. **u2claw 的 empty_response 语义** — 默认的 `has_empty_response()` 只看 messages 中是否有任意 role="assistant"。u2claw 中"只有 tool_calls 无 text content 的 assistant"应算作非空（`has_error` 可能要另行判断）。需在开发阶段明确语义并补测试。

4. **image 数据的处理** — u2claw 有 327 条含 base64 图片。Round feedback prompt 不需要图片，但需确保 `_extract_text_content()` 将 image 转为 `[image]` 占位符（已实现）。

5. **数据源是否会持续增长** — 当前 17 天 581MB，每日平均约 36MB/245 条。需确认上游是否持续产出以评估增量处理的重要性。

6. **是否需要新增容器** — 首阶段最简单的部署方式是新增一个容器运行 u2claw pipeline。也可在同一容器内用脚本切换 CONFIG_PATH 调用两次 pipeline-run。需根据实际资源情况决定。
