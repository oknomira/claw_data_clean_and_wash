# u2claw 数据接入实施计划

## 1. 目标与结论

### 1.1 目标拆解

本任务的目标不是单纯把 u2claw 数据转成另一种 JSON 形状，而是要满足下面五个最终能力：

1. 无损保留 u2claw 原始信息，尤其是最后一轮流式 response 中拆散的 reasoning、content、tool_calls、usage 和请求级 metadata。
2. 转换结果能够进入当前仓库已经稳定运行的主链路：导入、session merge、round feedback、筛选导出、Unisound 转换。
3. 新数据源能够被现有自动增量 pipeline 持续监视、冷启动处理和容器化部署。
4. u2claw 与 unirouter 的 round feedback 共用同一套 LLM 并发预算和重试配置，避免重复建设并发控制。
5. 转换和导入过程支持并行处理，不能成为全流程瓶颈。

### 1.2 现状分析结论

结合当前代码实现，最合理的方案不是为 u2claw 单独再做一套 round feedback / export 流程，而是新增一个“u2claw 归一化接入层”，把 u2claw 原始 JSONL 转为当前 samples 运行时契约可接受的结构化 payload，再最大限度复用已有流程。

关键依据：

1. 当前主链路已经以结构化字段为运行时输入，不再依赖 raw_json 回放。可直接复用 [claw_data_filter/models/sample.py](claw_data_filter/models/sample.py#L403) 中的导入字段生成逻辑。
2. session merge 已经只依赖规范化后的 user turns，比对逻辑位于 [claw_data_filter/session_merge.py](claw_data_filter/session_merge.py#L1)，天然适合在 u2claw 归一化后复用。
3. 增量 pipeline 已经将导入、session merge、round feedback、导出、Unisound 转换串成统一编排，入口在 [claw_data_filter/pipeline/service.py](claw_data_filter/pipeline/service.py#L1)。
4. pipeline 配置已经将路径、导入并发、session merge、round feedback 和导出条件参数化，见 [claw_data_filter/pipeline/config.py](claw_data_filter/pipeline/config.py#L1)。

### 1.3 核心设计决策

采用“预转换 + 复用现有主链路”的方案：

1. 第一层新增 u2claw 适配器，负责将单条 u2claw 原始记录还原成标准 openai 风格 messages 和 tools，并补齐 source metadata。
2. 第二层在导入前或导入过程中调用适配器，将产出喂给现有 extract_import_fields_from_payload。
3. 第三层复用已有 session merge、round feedback、导出和 Unisound 转换。
4. 第四层在增量 pipeline 中增加 u2claw source type 或独立 pipeline 配置，复用同一批 LLM 配置与并发限制。

不建议优先采用“先独立实现 u2claw 专属 session merge，再局部复用后处理”的原因：

1. 会复制已有 session merge 规则，维护成本高。
2. 更容易出现与现有 exporter / round feedback 输入契约不一致的问题。
3. 无法自然共享现有 pipeline 运行状态表、调度逻辑和容器部署结构。

## 2. 需求分析与技术拆分

### 2.1 u2claw 数据难点

u2claw 相比当前已支持的 OpenAI / UniRouter 样本，新增了四类关键复杂度：

1. 最后一轮 assistant 不完整地存在于 response chunk 列表中，需要按 chunk 聚合。
2. reasoning_content 与 content 是分离字段，且 reasoning 可能多 chunk 拼接。
3. tool_calls 可能在 messages 已出现，也可能只在 response chunk 中逐步增量出现。
4. 原始记录外层 metadata 与 request 参数散落在顶层字段中，需要整理进入 source_metadata 才能保持可追溯性。
5. `messages` 本身存在至少两种结构：旧样本可能直接是 message list，新样本可能是包含 `model`、`messages`、`tools` 的 dict wrapper，提取逻辑必须兼容双格式。

### 2.2 无损转换的最低要求

计划实现时必须保证至少保留以下信息：

1. 原始顶层字段：id、created_at、user_id、model_name、request_id、token usage 等。
2. messages.messages 中历史轮次的 system / user / assistant / tool 内容。
3. response chunk 聚合后的最后一轮 assistant：content、reasoning_content、tool_calls、finish_reason、usage。
4. 请求级 tools 列表。
5. 能支持 source 定位、审计和错误排查的源路径、行号、偏移、来源类型。

### 2.3 推荐的统一中间表示

建议将单条 u2claw 原始记录转换成如下逻辑结构后，再喂给现有导入逻辑：

```json
{
  "messages": [
    {"role": "system", "content": "..."},
    {"role": "user", "content": [{"type": "text", "text": "..."}]},
    {"role": "assistant", "content": "...", "reasoning_content": "...", "tool_calls": [...]},
    {"role": "tool", "content": "...", "tool_call_id": "..."}
  ],
  "tools": [...],
  "metadata": {
    "source_type": "u2claw",
    "u2claw_record_id": 8455,
    "u2claw_user_id": 144,
    "u2claw_request_id": "20260503082841227802967gRhh0rVy",
    "u2claw_model_name": "mimo-v2.5-pro",
    "u2claw_usage": {...},
    "u2claw_raw_response_finish_reason": "tool_calls"
  }
}
```

这里的重点不是强行改变现有 Sample 模型，而是保证 extract_import_fields_from_payload 能够直接提取出：

1. normalized_messages
2. normalized_tools
3. normalized_user_turns
4. source_metadata
5. user_query / assistant_response / num_turns / num_tool_calls

## 3. 实现路径规划

### 3.1 推荐的总体路径

建议分为五个实现层次推进：

1. 适配层：实现 u2claw 原始记录到标准 payload 的无损归一化。
2. 导入层：让现有 importer 可以选择性应用 u2claw 适配器。
3. 编排层：让 pipeline 支持监控 u2claw 数据源，并执行冷启动和增量运行。
4. 部署层：增加对应配置、脚本与容器集成。
5. 验证层：覆盖 chunk 聚合、session merge、round feedback 共用并发、增量导入和端到端导出。

### 3.2 适配层方案

新增独立模块处理以下职责：

1. 识别 u2claw 顶层结构，避免污染现有 OpenAI / UniRouter / Anthropic 路径。
2. 从 messages.model / messages.messages / messages.tools 提取已有轮次与工具定义。
3. 从 response chunks 中重建最后一个 assistant 消息：
   - 依序拼接 content
   - 依序拼接 reasoning_content
   - 按 tool_call index / id 合并分片参数
   - 提取最终 finish_reason
   - 提取 usage
4. 判断最后一轮 assistant 是否已经存在于 messages.messages 中；若不存在则追加，若存在则按规则补全缺失字段，避免重复。
5. 整理 source_metadata 和 source locator 字段。

模块落点建议：

1. 默认将 normalizer 放在 `claw_data_filter/importers/` 下，而不是 `models/` 下，因为它本质上是导入期格式适配，而不是运行时领域模型。
2. `sample.py` 仍保留统一抽取入口，但 u2claw 的具体 chunk 重建和 payload 补全逻辑尽量委托给 importers 下的 normalizer，避免把 source-specific 解析细节堆到 sample model 中。

### 3.3 导入层方案

导入层建议保持现有 JSONLImporter 为主，只做有限扩展：

1. 在 importer 中增加 source_format 或 auto_detect 分支。
2. 对 u2claw 记录先调用 normalize_u2claw_payload，再调用 extract_import_fields_from_payload。
3. 保持现有批处理和并行导入框架不变，确保 u2claw 转换天然支持并行。

第一阶段默认不新增独立的 `U2ClawJSONLImporter`。更合理的最小实现是：

1. 继续复用现有 `JSONLImporter` 的并行分块、进度日志和 reconnect 机制。
2. 让 `extract_import_fields_from_payload` 或其前置 normalizer 自动识别 u2claw 格式。
3. 避免复制 importer 框架本身，减少维护面。

只有在以下任一条件出现时，才再考虑拆出独立 importer：

1. u2claw 需要与现有 JSONL import 完全不同的 I/O 约束或错误恢复策略。
2. normalizer 使 `sample.py` 抽取层变得过于复杂，已经影响其他 source 的可维护性。
3. 实测表明 u2claw 的导入性能或内存特征需要专门优化。

### 3.4 Session Merge 方案

session merge 不建议重写，直接复用现有实现，只补充两点：

1. 确保 u2claw 归一化后 user 消息文本提取规则与现有 user turn 抽取兼容。
2. 如发现 u2claw 的“同会话多快照”在首轮 user 文本相同但后续 assistant/tool 丢失模式上有特殊性，再仅在适配层补齐消息，不在 session merge 层加 source-specific 分支。

### 3.5 Pipeline 方案

增量 pipeline 有两个可选实现策略：

1. 单 pipeline 多 source type：在配置中声明 source_type=u2claw 或 input_format=u2claw，由同一个 PipelineService 根据配置选择 importer。
2. 独立配置复用同一 service：复制一份 pipeline 配置文件，仅替换 source_dir、db_path、export_dir 和 importer 类型。

建议当前计划仍以第 2 种作为第一阶段落地路径，但补充两个边界约束：

1. 对现有 unirouter pipeline 影响最小。
2. 部署与回滚边界更清晰。
3. 更容易验证“u2claw 与 unirouter 共用同一套 round feedback 配置，但数据源彼此隔离”。

同时明确下面两点：

1. “单 pipeline 多 data source 统一编排”是值得保留的后续演进方向，特别是在确认 u2claw 会持续增长、并且确实需要和 unirouter 长期共享同一个运行实例时。
2. 第一阶段不直接做多 data source 重构，因为这会同时扩大配置模型、source discovery、状态表语义、每源导出边界和 Web 展示范围，超出最小接入改造。

第一阶段需要明确的 pipeline 改造触点如下：

1. source discovery：当前 pipeline 只识别 archive 后缀，u2claw 接入需要新增 `.jsonl` 识别分支，而不是沿用 archive-only 判断。
2. process routing：当前主流程默认会解压并查找 `items.jsonl`，u2claw 需要新增“直接读取源 JSONL 并导入”的处理分支。
3. runtime bookkeeping：对于 JSONL source，`extracted_dir` 可以为空，`items_paths` 应直接指向源文件，避免状态表语义混乱。
4. source fingerprint：现有基于路径、文件大小和 mtime 的指纹逻辑原则上可直接复用，但需要在计划实施时确认 JSONL 更新方式是否符合该假设。
5. export naming：导出文件命名需确认对 `.jsonl` 源文件 stem 的处理是否与 archive 命名规则一致，避免产生异常文件名。

为了控制范围，第一阶段建议在 `pipeline/service.py` 中增加 JSONL 直读分支，而不是同时重构整个 pipeline config 模型。

### 3.6 LLM 并发共用方案

文档要求 u2claw 和 unirouter 共用同一个 LLM 并发限制。建议这样落地：

1. 不新建独立 round feedback worker 池实现。
2. 继续通过 pipeline config 中的 round_feedback.workers 和 llm 配置驱动处理。
3. 明确区分两种场景：
   - 同一 `PipelineService.run_once()` 内统一处理多个 source 时，现有 `RoundFeedbackProcessor` 单实例 semaphore 已足够。
   - 多个独立 pipeline 进程或容器并行运行时，模块级 `asyncio.Semaphore` 不能真正实现跨进程共享并发限制，因此不能作为正式方案依赖。
4. 第一阶段默认通过部署编排避免多个 round feedback 进程同时运行；如果后续确实需要并行多实例，再单独设计跨进程配额机制，而不是在当前接入阶段引入伪共享 semaphore。

这里再补一个当前代码层面的约束：

1. 现有 pipeline lock 是挂在各自配置对应的 `work_dir` 下的文件锁；如果 unirouter 和 u2claw 使用不同的 `work_dir`，它们拿到的是不同的锁，不能天然形成全局串行。
2. 因此，“两份独立配置 + 现有 lock 就自动满足共享 LLM 并发限制”这个前提并不成立，必须额外满足下面至少一个条件：
   - 两套 pipeline 显式共用同一个 lock 文件路径
   - 调度层确保两个 round feedback 进程不会并发运行
   - 后续升级为单 run 多 source 编排
3. 第一阶段计划里不把“全局并发共享”视为已由现有代码解决，而是把它列为部署约束和验收核查项。

## 4. 文件计划

### 4.1 建议新增文件

1. claw_data_filter/importers/u2claw_normalizer.py
   - 负责识别与无损归一化单条 u2claw 记录。
2. tests/test_u2claw_normalizer.py
   - 覆盖 chunk 聚合、tool call 合并、metadata 提取、去重追加。
3. tests/test_u2claw_import.py
   - 覆盖导入落库后的结构化字段、空响应、num_turns、工具调用计数。
4. configs/autoprocess.u2claw.pipeline.toml
   - u2claw 自动处理默认配置。
5. 可选：docs/u2claw_data_format.md
   - 记录归一化后的字段契约，便于维护。

### 4.2 建议修改文件

1. [claw_data_filter/cli.py](claw_data_filter/cli.py)
   - 新增 u2claw 导入命令，或给现有 import 命令增加 format 选项。
2. [claw_data_filter/pipeline/config.py](claw_data_filter/pipeline/config.py)
   - 增加 importer 类型或 source_format 配置。
3. [claw_data_filter/pipeline/service.py](claw_data_filter/pipeline/service.py)
   - 在处理 source file 时按配置选择普通 archive 流程或 u2claw JSONL 直读流程。
   - 明确处理 source discovery、route、state bookkeeping、导出命名和 lock 约束。
4. [claw_data_filter/models/sample.py](claw_data_filter/models/sample.py)
   - 仅在确有必要时补充对 reasoning_content / metadata 的保留逻辑；避免大改现有主流程。
5. [README.md](README.md)
   - 补充 u2claw 导入和自动处理说明。
6. Docker 相关脚本和配置
   - 按是否需要单独部署 u2claw pipeline 决定是否改动。

### 4.3 不建议修改的核心区域

以下模块应尽量复用，避免 source-specific 分叉：

1. [claw_data_filter/session_merge.py](claw_data_filter/session_merge.py)
2. round feedback 处理器
3. unified exporter
4. Unisound 转换脚本

## 5. 逐步开发计划

### 阶段 0：需求冻结与样本准备

目标：明确 u2claw 的真实样本边界。

任务：

1. 从 /kanas/nlp/liuchang/manydata/u2claw_data 抽取最小测试集。
2. 覆盖至少四类样本：
   - 纯文本结束
   - reasoning + 文本结束
   - tool_calls 结束
   - messages 中已含末轮 assistant，但 chunk 中仍有补充字段
3. 额外做三个事实确认，避免基于错误前提编码：
   - 统计 messages 中是否已经包含最后一轮 assistant，以及占比多少
   - 初步分析跨天重叠程度，确认 session merge 是否需要覆盖全历史
   - 确认 u2claw 是否持续增长，判断自动增量处理的优先级
4. 固化为测试输入样本，避免开发依赖大文件。

产出：

1. 最小测试数据集
2. 字段映射清单
3. 风险边界说明
4. 三项事实确认结果：末轮 assistant 存在性、跨天重叠程度、数据源增长预期

阶段验收：

1. 最小测试集已经覆盖双格式 messages 和四类结束形态。
2. 已能用样本回答“是否总是需要追加末轮 assistant”这个问题。
3. 已明确增量 pipeline 是首阶段必须项还是次阶段项。

### 阶段 1：实现 u2claw 归一化器

目标：完成单条记录无损还原。

任务：

1. 实现 chunk 聚合器。
2. 实现 tool_calls 参数分片合并。
3. 实现最后一轮 assistant 注入 / 补全规则。
4. 实现 metadata 映射与来源标识。
5. 编写纯单元测试。

阶段验收：

1. 输入单条 u2claw 记录，输出标准 payload。
2. 输出 messages 顺序稳定。
3. content / reasoning_content / tool_calls / usage 无丢失。
4. messages 已含末轮 assistant 时不会重复追加。

### 阶段 2：接入导入器

目标：使 u2claw 记录能落入 samples 表并生成正确派生字段。

任务：

1. 默认扩展现有 importer 抽取链路，而不是复制 importer 框架。
2. 接入 extract_import_fields_from_payload。
3. 校验 sample_uid、normalized_messages_json、normalized_tools_json、normalized_user_turns_json。
4. 校验 num_turns、expected_judgment_count、num_tool_calls、empty_response。

阶段验收：

1. 小样本导入成功。
2. 结构化字段可直接被 stats / web / exporter 消费。
3. 并行导入模式与普通 JSONL 一致。
4. old-style `messages=list` 和 new-style `messages=dict wrapper` 两种结构都能导入成功。

### 阶段 3：打通 session merge 与 round feedback

目标：确认无需重写后处理链路。

任务：

1. 对导入后的 u2claw 样本执行 session merge。
2. 验证同会话快照是否按预期合并。
3. 对 merge 后样本执行 round feedback。
4. 确认导出 openai_round_feedback 成功。

阶段验收：

1. session merge 标记结果符合预期。
2. round feedback 能完整跑通。
3. 导出文件可继续转换为 Unisound 格式。
4. 已确认 empty_response 与 tool_calls-only assistant 的语义符合预期。

### 阶段 4：接入自动增量 pipeline

目标：支持冷启动和持续增量处理。

任务：

1. 新增 u2claw pipeline 配置。
2. 在 pipeline service 中支持 JSONL 直读分支，而不是只走 archive 解压流程。
3. 验证冷启动时可全量处理 source_dir 内历史数据。
4. 验证第二次运行仅处理新增文件。
5. 确认 pipeline run lock 仍可避免并发重复执行。
6. 明确并验证当前部署下的 lock 作用域，确认它是否真的能覆盖 unirouter 与 u2claw 的并发关系。

阶段验收：

1. 新配置可独立执行 pipeline-run。
2. 运行状态能落在现有 pipeline_* 表中。
3. 导出路径和日志路径符合现有惯例。
4. 已明确当前阶段不依赖跨进程共享 semaphore 才能满足并发约束。
5. 已验证或明确说明：若使用独立 work_dir，则现有 lock 只保证各自 pipeline 串行，不保证两个 pipeline 之间串行。

### 阶段 5：容器与部署整合

目标：将 u2claw 自动处理纳入现有部署方式。

任务：

1. 评估是否需要新增单独脚本，或只增加新的 config 挂载入口。
2. 如需单独服务，新增对应启动脚本。
3. 验证 cron 调度、日志和 web 页面不受影响。
4. 校验与现有 unirouter 服务并存时不会突破 LLM 并发预算。

阶段验收：

1. 容器镜像可用。
2. 启动参数明确。
3. 不需要危险 Docker 操作即可部署。

## 6. 测试计划

### 6.1 单元测试

优先新增以下测试：

1. response chunk 聚合：多 chunk content / reasoning_content / tool_calls 合并正确。
2. finish_reason 与 usage 提取正确。
3. messages 已含末轮 assistant 时不重复追加。
4. messages 缺失末轮 assistant 时正确追加。
5. source metadata 保留顶层关键字段。
6. `messages=list` 与 `messages=dict wrapper` 两种结构都能正确提取。

### 6.2 导入层测试

1. u2claw 单条导入后 samples 表字段正确。
2. 并行导入与串行导入结果一致。
3. malformed 行在 skip_errors=true 时被跳过。
4. 工具调用样本的 num_tool_calls 与 empty_response 判断正确。
5. raw_json 与 normalized_messages 的语义一致，不会出现 session merge 看到的内容和 round feedback 看到的内容不一致。

### 6.3 流程集成测试

1. u2claw 导入 -> session merge -> round feedback -> export 的最小链路测试。
2. u2claw pipeline-run 的最小端到端测试。
3. 冷启动处理历史目录测试。
4. 二次运行仅处理新增文件测试。
5. JSONL source 在 pipeline 状态表中的字段语义测试：`extracted_dir`、`items_paths`、source 命名和导出命名符合预期。

### 6.4 回归测试范围

每个阶段至少执行下面这些回归：

1. 仅 importer 变更时：tests/test_jsonl_importer.py 与新增 u2claw importer 测试。
   - 当前默认不新增独立 importer，因此这里以 tests/test_jsonl_importer.py 与 tests/test_u2claw_import.py 为主。
2. pipeline 接入时：tests/test_pipeline_service.py。
3. session merge 相关调整时：tests/test_session_merge.py。
4. 命令入口调整时：CLI 相关测试。

### 6.5 真实数据验证

真实数据验证建议分两轮：

1. 小样本人工抽查：10 到 50 条，重点看末轮 assistant 和工具调用重建是否正确。
2. 小规模跑批验证：对一个有限目录执行完整 pipeline，检查导出质量和 session merge 效果。
3. 对真实样本做事实统计：末轮 assistant 已存在占比、跨天重叠样本占比、按日期的新增规模变化。

检查项：

1. 是否存在 assistant 末轮缺失。
2. reasoning_content 是否丢失。
3. tool_call 参数是否被截断或重复。
4. session merge 是否误合并不同会话。
5. Unisound 导出是否字段齐全。
6. 双格式 messages 的解析结果是否一致。
7. 独立配置部署下 lock 的实际作用域是否与并发假设一致。

## 7. Git 提交阶段计划

建议按功能边界分阶段提交，避免把适配、编排、部署和文档混在一次提交里。

### 提交阶段 A：u2claw 归一化核心

内容：

1. 新增 normalizer
2. 新增单元测试
3. 如有必要补充 sample metadata 保留逻辑

建议提交信息：

Add u2claw payload normalizer

### 提交阶段 B：u2claw 导入接入

内容：

1. 新增 importer 或扩展 import 命令
2. 新增导入测试
3. 补充 CLI 文档

建议提交信息：

Add u2claw JSONL importer

### 提交阶段 C：pipeline 集成

内容：

1. pipeline config 扩展
2. pipeline service 选择 importer
3. 新增 pipeline 集成测试

建议提交信息：

Integrate u2claw source into pipeline

### 提交阶段 D：部署与文档

内容：

1. 配置文件
2. 脚本或容器补充
3. README 和方案文档更新

建议提交信息：

Document and configure u2claw pipeline

### 提交阶段 E：真实数据验证修正

内容：

1. 基于真实样本暴露的问题修复
2. 测试补强
3. 验证记录回填

建议提交信息：

Fix edge cases in u2claw adoption

## 8. 风险与应对

### 8.1 主要风险

1. response chunk 格式可能并不完全稳定，尤其是 tool_calls.arguments 的分片形式。
2. u2claw messages 中的最后一轮 assistant 与 response 重建结果可能存在部分重复或冲突。
3. `messages` 双格式和末轮 assistant 存在性如果判断失真，会直接导致导入语义错误。
4. 如果同时运行 unirouter 和 u2claw 两套 pipeline，外层调度不当会造成 LLM 并发超配。
5. session merge 如果只依赖 user turns，极端情况下可能把结构相近但语义不同的会话快照合并。
6. JSONL 直读分支如果只补后缀判断而没有补全状态记录和导出命名，容易出现 pipeline 运行状态与实际处理结果不一致。

### 8.2 应对策略

1. 先用真实样本归纳 response chunk 的稳定模式，再冻结聚合逻辑。
2. 对“已存在末轮 assistant”的场景定义明确优先级规则并写测试。
3. 先在 Phase 0 用真实样本确认双格式占比、末轮 assistant 存在性和数据增长情况，再冻结提取规则。
4. 在部署层避免同时跑多个 round feedback 进程，不把模块级 semaphore 当作跨进程共享方案。
5. 把 session merge 风险先通过抽样验证量化；若确有问题，再单独调整归一化后的 user turn 提取，不直接修改 merge 算法主逻辑。
6. 对 JSONL pipeline 分支补齐完整的状态流测试，而不是只验证能否导入成功。

## 9. 建议的执行顺序

建议按下面顺序推进，能最快得到一个可验收的最小闭环：

1. 先完成 u2claw normalizer + 单元测试。
2. 再完成 importer 接入并验证导入字段正确。
3. 然后直接跑现有 session merge 与 round feedback，验证是否已足够。
4. 只有在主链路跑通后，再接入自动 pipeline 与容器层。
5. 最后基于真实样本做边缘修正和文档收尾。

这个顺序的好处是：可以尽早验证“复用现有 pipeline 是否成立”这个核心假设；如果这个假设被证伪，再及时调整为 source-specific 分支，而不会过早把时间投入到部署脚本和容器层。