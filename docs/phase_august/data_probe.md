# 数据探查：scaffold 可提取性与工具描述形态

来源：review round-3 修复计划 P2.5（`docs/archive/review_fix_plan_20260806_resolved.md`），用户决策 #2/#4 的前置探查。目的：(1) 判断 scaffold/query_source 能否从原始数据提取（F12 实现前提）；(2) 摸清 system_prompt 工具描述与 `request_param.tools` 的关系（M5 抽离规则设计前提）。

探查时间：2026-08-06。数据：`download/20260804/`（74,287 快照，跨模型随机抽样 500 + 300 文件）。

## 发现 1：scaffold 无结构化字段，但可从 system prompt 文本提取

- **顶层字段**（500 文件全有）：id / trace_id / code / user_id / model / response_id / request_ip / request_time / first_response_time / response_time / prompt_tokens / completion_tokens / cache_read_tokens / cache_write_tokens / total_tokens / create_time / createdate / request_param / respose_content。**无 scaffold / query_source 字段**。
- **request_param.metadata**（145/500 有）：仅 `user_id` 键，值为嵌套 JSON 字符串（device_id / account_uuid / **session_id**）。无脚手架信息；session_id 对跨会话聚类是潜在可用字段（当前未用）。
- **脚手架名可从 system prompt 前 8000 字符命中**：MCP 93 / Claude Code 70 / OpenClaw 29 / Codex 12 / Copilot 1（500 文件，可多重命中）。system prompt 模板前缀识别出 ≥8 种：通用助手（"You are a helpful assistant..."）、Claude Code agent 列表、OpenClaw（"You are a personal assistant running inside OpenClaw."，14+12）、opencode（18）、pi（10）、Trae IDE（10）、中文业务模板（30，如医疗质控）。

**结论**：scaffold 可提取——规则表 + system prompt 头部匹配（脚手架名通常出现在模板开头）。query_source 无语义来源字段，只能填数据来源名（如 `api_log`）或留空。

## 发现 2：system prompt 存在双来源，`request_param.system` 未被解析

- `request_param.system`（161/500）：108 个有该字段的文件中，55 个 messages 里同时有 system 消息、**53 个 messages 里没有 system 消息**——system 存在于 `request_param.system` 而 messages 无。
- `parse_snapshot` 只从 `messages` 提取 system_text → **这些快照的 system_prompt 输出为空**（候选修复点：system 字段作为 fallback；需验证 merged 中影响比例）。

## 发现 3：确认"scaffold 挑选部分工具注入描述"行为（用户决策 #2 的假设成立）

- 工具数分布跨度大：1~175 个（23/25/32/90/106/175 等大工具集常见）。
- 工具名在 system_prompt 中出现的比例（有 tools + 有 system prompt 的文件）：
  - 全部出现 13、**部分出现 大量**（24/25、2/13、11/12、8/23、13/26、13/30、13/30...）、全部不出现 33。
- **结论**：system_prompt 中的工具描述 ≠ 当前快照 `request_param.tools`——工具集随轮次动态变化（脚手架按需挑选注入）。**M5 抽离不能按"工具名在 system_prompt 中删除"实现**（会误删行为约束或删不干净）。

## 发现 4：工具描述 section 标记非结构化、多模板

命中标记：`## Tooling`(24) / `Available tools`(10) / `# Tools`(8) / `## Tools`(6) / `## 工具`(3) / `You have access to the following`(2)。无统一结构（markdown 段落 / 列表 / XML 混合）。

## 设计思路（供 M5 与 F12 实现参考）

1. **F12 scaffold/domain**：scaffold 提取 = 脚手架名表（`oss_loader/scaffold.py` 的 SCAFFOLDS）+ system prompt 头部（600 字符）匹配；匹配到 → scaffold 填真名、domain=`"Agent"`；未匹配 → scaffold 空串、domain 保持 `"general"`。**query_source 无来源语义字段，输出空串**（按用户决策"提取不到则留空"）。✅ 已实现（2026-08-06）。
2. **M5 抽离规则**：不能按工具名删除；候选方案 A：按模板 section 标记切分（per-template 规则，识别工具描述区段并删除、保留行为约束区段），需验证抽离后行为约束完整；方案 B：system_prompt 整体保留 + 删除冗余（评估后定）。抽离收益：单日瘦身 ~1-1.5GB（GLM 估计）。
3. **system_prompt 双来源**：`request_param.system` 作为 messages system 的 fallback 提取。**probe 实测 system gap 69/500（13.8%）**——messages 无 system 但 request_param.system 有的快照比例。✅ **已实现（N6，2026-08-06）**：`extract_system_prompt` fallback 读取（跳过 billing header 注入块），全量 system_prompt 空 40.4% → 16.4%，domain Agent 11,268 → 14,439。
4. **脚手架名表是数据不是代码**：`oss-loader probe --date --sample` 输出已知分布 + 未知模板头部；LLM 辅助发现新名后更新 SCAFFOLDS（流程见 `skills/scaffold-probe` skill）。

## probe 实测（2026-08-06，`oss-loader probe --date 20260804 --sample 500`）

- 已知脚手架：Claude Code 61（含 17 个模板变体：agent 列表/skills 注入）/ OpenClaw 30 / pi 17 / opencode 13 / Trae 10 / Hermes Agent 10（新加入）/ Codex 7。
- 未知模板头部 Top：无 system prompt 136 / "You are a helpful assistant that can interact with a computer." 70（通用助手模板，非脚手架）/ 医疗质控业务模板 24 / 其他 46+ 种。
- **待确认候选**：`"This conversation is powered by u2"`（u2 平台模板，是否算 agent 脚手架未定——保守不加）；Hermes Agent 已加。

## 遗留探查项

- 脚手架名表覆盖率随数据演进（skill scaffold-probe 负责持续更新；u2 平台模板待确认）
- 下游对 query_source 的取值预期（当前空串）
- 剩余 16.4% 空 system_prompt 的记录构成（确无 system vs 其他丢失路径）
