# oss_loader 严格复审报告（by GLM，2026-08-06）

复审范围：`feature/phase-august-oss` 分支本周（2026-08-04 ~ 08-06）全部 30 个提交，聚焦八月阶段新数据源（火山 TOS `chat-api-log`）接入模块 `oss_loader/`。

复审方法：通读 `oss_loader/`（merge.py / sync.py / client.py / sample.py / archive.py / status.py / cli.py / config.py）+ 共享依赖 `claw_data_filter/importers/u2claw_response.py` + 全部测试；对 `merged/20260804.jsonl`（37,122 session / 9.8GB）和 `download/20260804/`（74,287 原始快照）做实测抽样验证；对照 `docs/phase_august/*` 设计意图与 `docs/data_format_unisound.txt` 规范。

## 总体结论

**数据完整性是达标的**——这是本周工作最扎实的部分。经实测：tool 结果 122,532 / 122,532+38 非空（99.97%），model 覆盖率 100%，纯垃圾空轮 0，reasoning（thought）逐快照提取 + 回灌剥离补偿覆盖全模型，失败快照（code!=0）按设计跳过。开发者经过 round-1 / round-2 两轮自审，关键字段丢失问题已基本闭环。

但仍有**若干一致性、性能与代码质量问题**，其中 1 项属于"格式转换的协议不一致"（影响下游训练语义）、1 项"性能结论基于错误的计时数据"、若干死代码与默认丢弃行为。按严重度分级如下。

## 严重度分级汇总

| 级别 | 编号 | 问题 | 位置 |
|---|---|---|---|
| 🔴 高 | F1 | Anthropic `tool_result` 块被并入 `User` 文本，与 OpenAI `tool` 角色走 `Tool` 字段不一致；混合消息结构被拼接 | merge.py:292-299, 773-785 |
| 🔴 高 | F2 | 计时数据错误：`merge_write` 含 parse、`total` 重复计数，"merge_write 占 57%"结论失真 | sync.py:179-233, 269 |
| 🟠 中 | F3 | JSON 解析失败默认丢弃为 `{}`（input_json_delta / tool_calls / tools），无日志 | merge.py:162-165, 850-854, 886-890 |
| 🟠 中 | F4 | CPU 密集阶段单线程，276 个 user 组本可跨组并行（plan 目标 #3 未达成） | sync.py:147-233 |
| 🟠 中 | F5 | 每文件 3 次磁盘读取（pass1 + pass2 + _reload_messages），tail 重读可避免 | sync.py:180-220 |
| 🟠 中 | F6 | 输出膨胀 9.8GB：system_prompt 与 tools 工具描述重复（决策 #8 未实现） | merge.py:743, 决策#8 |
| 🟡 低 | F7 | 死代码：`_align_message` / `_find_by_position` 全无调用方 | merge.py:612-659 |
| 🟡 低 | F8 | `sample.py` p75 选取在"距中位数的距离"排序后的列表上索引，并非长度 p75 | sample.py:52-64 |
| 🟡 低 | F9 | 潜在 O(n²)：reasoning 回收 fallback `_find_assistant_index` 无 start 下界 | merge.py:534, 689-717 |
| 🟡 低 | F10 | `_group_objects_by_user` 依赖 list 返回已排序，否则会话被静默切碎 | sync.py:47-62 |
| 🟡 低 | F11 | 设计漂移：sync 不集成 archive（"处理完即归档"未达）、跨天会话每日重复输出前缀 | sync.py / pipeline-design.md:11 |
| 🟡 低 | F12 | 规范符合度：缺 `query_source`/`scaffold`、多出非规范 `ext`、`domain="general"` vs 规范示例 `"Agent"` | merge.py:735-751 |
| 🟡 低 | F13 | 其余：`finish_reason` 算而不用、增量跳过返回 sessions=0、merge_session 重复注释/可合并循环、全失败快照仍合并 | merge.py / sync.py |

---

## 一、数据采集完整性

**结论：关键字段无实质性丢失。** 实测证据：

- tool 结果：全量 105,998 个 Tool 轮，122,532 / 122,570 条 tool 结果字符串非空（99.97%），仅 38 条空、37 个全空轮（可忽略）。
- reasoning（thought）：逐快照提取 + 回灌剥离补偿，u2 源数据实测 reasoning_content×4479 + reasoning×1357 + thinking 块×2415（1500 文件样本），均落在 `_extract_reasoning` 覆盖的 key 集合内；round-2 后全量 thought 轮 491,391。
- model：抽样 2000 条记录 assistant 轮空 model = 0（100% 覆盖）。
- 失败快照：31/400 的 `respose_content=None` 全部是 `code=100601` 的失败调用，按决策 #10 正确跳过输出重建，**非丢失**。
- 纯垃圾空轮：0。

**唯一可商榷点（见 F1）**：Anthropic 协议的 tool 结果走了 `User` 字段而非 `Tool` 字段——内容保留了，但语义标签错位、协议间不一致，且 443 条"用户文本 + tool_result"混合消息被拼成一个 User 字符串（结构性信息损失）。

> 注：`finish_reason`（length/stop/tool_calls）在 `RebuiltTurn` 里被计算，但 `to_unisound_record` 从不输出（F13）。当前仅用于决定 thought-only 轮的去留。非关键字段，但"算了又丢"是浪费 + 丢失了可解释性元数据，建议要么输出到 `ext`，要么不计算。

---

## 二、不同来源协议的格式解析与转换（重点）

数据源混合 OpenAI 与 Anthropic 两套协议。`respose_content` 四种形态（OpenAI 流式 / OpenAI dict / Anthropic SSE / Anthropic message dict）解析均已实现且有测试覆盖，**响应侧解析是无损的**。问题集中在**请求侧 tool 结果的表示不一致**。

### F1（高）Anthropic `tool_result` 并入 `User`，与 OpenAI 走 `Tool` 不一致

实测 400 个原始文件中，message 角色分布：`tool` 角色 20,694 条 **且** `user` 消息含 `tool_result` content 块 15,083 条——两套表示并存：

- OpenAI 协议：`{role:"tool", content:"..."}` → `_build_dialog` 走 `role=="tool"` 分支 → `Tool` 字段（列表）。✅
- Anthropic 协议：`{role:"user", content:[{type:"tool_result", content:"..."}]}` → 走 `role=="user"` 分支 → `_extract_text` 把 tool_result 文本抽出 → 进 `User` 字段（字符串）。❌

`merge.py:292-299` 的 `_extract_text` 在 round-2 加了 tool_result 抽取（修复了"User 空 88.6%"），但抽出的文本被当作 **User 输入**，而不是 Tool 结果。后果：

1. **协议间不一致**：同一语义（工具执行结果）在 glm 会话里是 `User` 字段、在 u2 会话里是 `Tool` 字段。下游训练会把 glm 的工具输出当作用户发言学习。
2. **结构损失**：15,083 中 443 条是"用户真文本 + tool_result"混合消息，`_extract_text` 把两者 `"".join` 成一个 User 字符串，无法再区分哪段是用户输入、哪段是工具输出。
3. **双锚轮保护失效**：round-2 的双锚轮（`reusable_tool`，merge.py:767-814）只在 `role=="tool"` 时触发；Anthropic 的 user[tool_result] → user[文本] 连续两条 user 消息时，后者会覆盖前者 anchor，tool_result 被吞（此模式较少见，但路径存在）。

**修复建议**：在 `_build_dialog` 增加对 user 消息 content 块的识别——若 user 消息含 `tool_result` 块，应拆分：tool_result 块 → `Tool` 字段，剩余 text 块 → `User` 字段（或双锚轮）。即把 Anthropic 的 user[tool_result] 规约到与 OpenAI tool 角色相同的 `Tool` 表示，实现协议无关的统一输出。建议补一个端到端测试：同一段 agent 轨迹分别用 OpenAI 与 Anthropic 协议表达，断言输出 dialog 结构一致。

### F3（中）JSON 解析失败 → 默认丢弃为 `{}`，无日志

三处对工具参数做 `json.loads`，失败时静默置空字典：

- `merge.py:162-165`（Anthropic SSE `input_json_delta` 拼接后解析失败 → `arguments={}`）
- `merge.py:850-854`（`_convert_tool_calls` OpenAI arguments 字符串解析失败 → `{}`）
- `merge.py:886-890`（`_convert_tools` parameters 解析失败 → `{}`）

这是**典型的"默认丢弃"行为**：参数本来就存在（只是 JSON 不合法，例如被流式分片截断、或含未转义字符），却变成空对象且无任何 warning。对"参数不可丢"的训练数据，应至少保留原始字符串（放进一个 `_raw` 兜底键或 `ext`）并 `logger.warning`，便于事后回查。当前实现下，这类丢失不可观测。

### 其余协议处理（均 OK，记录备查）

- `_rebuild_output`（merge.py:220-278）按 list/dict + `"type" in respose[0]` 分流四种形态，边界清晰；空/None 返回 None。
- `_extract_tool_calls_from_content` 处理 Anthropic assistant 的 `tool_use` 块；`_convert_tools` 兼容 OpenAI 包装式与 glm direct（`input_schema`→`parameters`）双格式。
- 多模态：`_extract_text` 对 OpenAI `image_url` 输出 `[image]` 占位，但对 Anthropic `image` 块**静默丢弃**（既不保留也不占位）。当前数据以文本为主，影响小，但属潜在默认丢弃点，建议与 `image_url` 一致处理。

---

## 三、性能

当前全量 20260804 约 15.5 分钟（930s），list 8.7% / parse 30.8% / merge_write 57.4%（**该比例来自错误计时，见 F2**）。真实瓶颈在 parse + 聚类合并（CPU），下载已不是瓶颈（全 skip）。

### F4（中）CPU 密集阶段单线程，跨 user 组可并行

`sync.py:147` 的主循环按 user 组**串行**处理 276 个组。不同 user 的会话彼此完全独立（聚类键含 user_id），是**天然可并行**的 embarrassingly parallel 场景。在 64 核机器上用 `ProcessPoolExecutor`（按 user 组分发，每组独立 `SessionBuilder`，结果回主进程写 merged）可期望 ~4-8x 加速，直接砍掉 parse+merge 的大部分 wall time。

这与八月计划目标 #3（"改建为流式处理模型，以固定处理单元，依赖并发吞吐"）直接相关——流式已实现，但**并发吞吐未实现**（M3 评估了 parse 内部并行，因 GIL 仅 1.3x 放弃；但跨 user 组并行不受 GIL 限制，是更对的并行维度）。建议优先实施。

> 注意：merged 写出需串行（单文件），可让 worker 返回序列化好的 record 字符串，主进程仅做 `write`；或每组写独立分片再 cat。

### F2（高，影响性能判断）计时数据错误

`sync.py:179` 设 `_t = perf_counter()`（parse 起点），`210` 记 `parse = now - _t`，但 `233` 记 `merge_write += now - _t`——**`_t` 在 parse 后从未重置**，因此 `merge_write` 实际 = parse + 真实 merge_write。进而 `269` 的 `total = sum(timings.values())` 把 parse 计了两遍。

后果：pipeline-design.md:96 据此得出"merge_write 57% 是最大头，优化应优先 merge_write"——**该结论被污染**：merge_write 里有一大块其实是 parse。真实的 merge_write 占比被高估，parse 被低估。任何基于此结论的优化排序都需要重测。

**修复**：在 `sync.py:211`（parse 记录后）插入 `_t = time.perf_counter()` 重置起点，让 merge_write 只计量 merge+write 段。

### F5（中）每文件 3 次磁盘读取

每个快照被读 3 次：(1) pass1 读 `request_time` 排序（`sync.py:189`）；(2) pass2 全量解析（`sync.py:202`）；(3) chain tail 的 `_reload_messages`（`sync.py:220`）。对大 user（上万快照）这是可观的 I/O。

- pass1 与 pass2 合并不现实（两遍是为 bound 内存）。
- 但 (3) 的 tail 重读**可避免**：`_release` 时对"chain tail"（仍需 full 消息做聚类比较的那条）保留其原始 payload 或 messages，不释放；只有被替换的旧 tail 才释放。tail 数量 = 活跃链数（远小于快照总数），内存代价可控。这样 merge 阶段无需再回读磁盘。

### F9（低）潜在 O(n²)：reasoning 回收 fallback 无 start 下界

`merge.py:528-536` 的 reasoning 回收：先用 `idx = msg_index`（位置直射，O(1)），失配时 fallback `_find_assistant_index(messages, content_text)`（`534`）——**该调用没传 `start`**，对整个 messages 做线性扫描，且 `_find_assistant_index` 内部还有第二次 prefix fallback 扫描（`709-717`）。对数百轮的长会话，若位置失配频繁（如心跳重写导致位移），单会话退化为 O(n²)。

位置直射通常命中（注释称心跳是原地重写不位移），所以实际开销可能不大，但 fallback 路径缺少 `start=snap._msg_count` 的下界保护。建议补上 `start` 下界（参照 `_align_output` 的 `672` 做法），把扫描限定在合理窗口。

### F6（中）输出膨胀 9.8GB，system_prompt 与 tools 重复

实测 5000 条样本：system_prompt 共 41MB、tools 共 139MB；2420 条"既有 system_prompt 又有 tools"的记录里 **2397 条 system_prompt 内含 tools 中的工具名**（重复指标）。外推全量：单日输出已从设计期估计的 2.78GB 膨胀到 **9.8GB（~3.5x）**，thought/tool_calls 恢复是主因，system_prompt 重复是次因。

这是决策 #8（system_prompt 规则抽离）未实现（M5 遗留）的直接代价：40KB 级 OpenClaw 系统模板里的工具描述同时存在于 `system_prompt` 和 `tools` 两个字段。非丢失（文档已注明），但对存储/下游传输是实打实的开销，且每日累计。建议把 M5 提优先级——抽离后单日可瘦身约 1-1.5GB。

### 其他性能点

- `_compare_key`（merge.py:450-456）对 Anthropic 消息返回 `(role, content_list)`，在 `_prefix_cover`/`_extends` 里逐条做 list 深比较，长会话上开销可观；且 Anthropic content 块顺序/格式微差会导致前缀提前断裂 → 会话切碎风险（见 F10）。
- `client.py:175` 每对象一次 `stat()` 累加字节数，可忽略。
- `sample.py` 对 9.8GB merged 跑两遍全读（~分钟级），median 选取下不可避免，可接受；但全量 json.loads 每行可考虑用 `orjson` 加速（见下）。

---

## 四、设计意图贯彻程度

整体**高度符合**八月目标：流式 per-user 处理 ✅、前缀聚类（非按目录）✅、四格式重建 ✅、逐轮 model ✅、reasoning_effort 留空 ✅、round-feedback 跳过 ✅、独立 CLI ✅、单实例锁 ✅。出现的漂移：

### F11（低）"处理完即归档"未实现 / 跨天会话重复

- pipeline-design.md:11 与 ASCII 图明确"处理完即进 tar 归档"，但 `sync_day` **不调用 archive**（`grep` 确认 sync.py/cli.py 的 sync 命令均无 archive 调用，`keep_raw=True` 硬编码默认）。raw 小文件会无限堆积，需人工跑 `archive`。与"流式处理、不留小文件"意图相悖。建议 sync 完成后自动 archive（或加 `--archive` 开关）。
- 跨天会话：sync 按日期前缀切分，跨午夜的长会话在 day1 文件里是"前缀态"、在 day2 文件里是"完整态"，**day1 的前缀记录每日重复输出**（非丢失，但下游去重负担）。设计写"可重建"，但未做跨天去重。低优先，记录。

### F12（低）规范符合度偏差

对照 `data_format_unisound.txt`（v260804）：

- 规范列有 `query_source`（:56）和 `scaffold`（:59），实现**完全省略**（pipeline-design.md:52 标注"可选/待定"）。若下游 schema 校验为必填会报错；建议至少输出空串。
- 实现额外加了 `ext`（user_id/trace_ids/snapshot_count/failed_snapshots），**规范未定义**。对溯源极有价值，但严格 schema 校验可能拒收。建议与下游确认是否允许扩展字段。
- `domain`：实现用 `"general"`（决策 #6），规范 agentic 示例用 `"Agent"`（:68）。api_log 数据本质是 agentic 工具对话，用 general 会丢失"这是 agent 数据"的采样信号——建议复核 domain 取值。

### 决策 #8 未实现（M5）

system_prompt 工具描述抽离未做（见 F6），文档已如实标注 ⚠️。属已知遗留，非隐性漂移。

---

## 五、代码质量

### F7（低）死代码：`_align_message` / `_find_by_position`

`merge.py:612-659` 定义了 `_align_message`（调用 `_find_by_position`）和 `_find_by_position`，但 `grep` 全仓 + tests **无任何调用方**（仅彼此互调）。这是早期"位置窗口对齐"方案的残留，后被 `_align_output` + `_snapshot_entries` 的直射逻辑取代。建议删除以降低认知负担（约 48 行）。

### F8（低）sample.py 的 p75 选取逻辑错误

`sample.py:52-55`：先按轮数 `sorted(entries, key=turns)`，取中位数后**又 `ordered.sort(key=(abs(turns-median), turns))` 重排**。随后 `:59` 的 `p75 = ordered[min(n-1, int(n*0.75))][1]` 是在**"距中位数距离"排序后的列表**上索引——得到的不是长度的 p75，而是中位数距离序的某元素。意图是"再抽一条更长的 p75 样本"，实际抽到的是任意元素。

影响有限（仅人工 review 抽样），但与注释/设计意图不符。**修复**：p75 应在"按轮数排序"的列表上算（重排前保留一份，或在 p75 计算时单独 sort）。

### F13 其余常规项

- **重复注释 + 可合并循环**：`merge_session` 的 `:499-516` 与 `:522-527` 是两段几乎相同的"Per-snapshot alignment"注释块，`:517-520`（填 model_by_index）与 `:528-536`（填 thought_by_index）两次遍历 `_snapshot_entries`，可合并为一次遍历。
- **全失败快照仍合并**：`merge_session:491-493`，`ok_snapshots` 为空时回退到全部（含失败）快照。决策 #10 是"跳过输出重建"，此处行为是"无 ok 快照时拿失败的兜底"。边缘情况，建议显式：全失败时是否输出？
- **增量跳过返回 sessions=0**：`sync.py:105-115` 命中 marker 跳过时 summary 里 `sessions=0`、`status="up_to_date"`，但文件其实有数万 session。`status` 命令另算行数无碍，但 sync 自身返回值误导。建议跳过时回读 merged 行数或标注"N/A"。
- **`Snapshot.messages` 类型标注为 `list` 却被赋 `None`**（`_release:414`）：运行时 OK（slots 不强制类型），但标注失真，建议改 `list | None`。
- **`orjson` 替换 `json`**：9.8GB 序列化 + 74k 次解析，`orjson` 比 stdlib json 快 2-4x 且原生支持 `ensure_ascii` 语义，是低风险高收益替换（parse/merge_write 两段都受益）。需确认火山内网镜像有该包。

### 测试

29 个用例全绿（0.24s），覆盖四格式解析、聚类、对齐、序列化的核心路径。**缺口**：无 F1 的协议一致性端到端测试（OpenAI vs Anthropic 同轨迹同输出）、无 F2 的计时正确性、无 F3 的 JSON 容错测试、无跨 user 并行的正确性测试。建议随修复补齐。

---

## 六、修复优先级建议

| 优先 | 编号 | 动作 | 理由 |
|---|---|---|---|
| P0 | F2 | sync.py:211 重置 `_t`，重测并订正 pipeline-design.md 的占比结论 | 错误数据正在误导后续优化排序 |
| P0 | F1 | `_build_dialog` 拆分 Anthropic user[tool_result] → `Tool` 字段，补协议一致性测试 | 影响下游训练语义 + 协议不一致 |
| P1 | F4 | 跨 user 组 ProcessPool 并行 parse+merge | 64 核当前单线程，最大吞吐提升点，契合 plan 目标 #3 |
| P1 | F3 | JSON 解析失败保留 raw + warning，不再静默 `{}` | 消除不可观测的默认丢弃 |
| P2 | F6 | 实现 M5（system_prompt 工具描述抽离） | 单日瘦身 ~1-1.5GB，每日累计 |
| P2 | F5 | 保留 chain tail payload，省去 _reload_messages 第三次读 | 大 user I/O |
| P2 | F7/F8/F13 | 删死代码、修 sample p75、合并循环、orjson | 代码质量 + 小幅提速 |
| P3 | F9/F10/F11/F12 | start 下界、断言 list 排序、sync 集成 archive、规范字段对齐 | 健壮性与符合度 |

---

## 附：实测数据快照（2026-08-06，基于 20260804 全量）

- 原始快照：74,287；merged：37,122 session / 9.8GB / 2,521,573 轮
- Tool 轮：105,998；双锚轮（User+Tool）：2,403；纯 Tool：103,595
- tool 结果非空率：122,532 / 122,570（99.97%）
- 原始 400 文件样本：tool 角色 20,694；user[tool_result] 块 15,083（纯 14,640 / 混合 443）
- 响应形态（400 样本）：openai_dict 142 / anthropic_sse 137 / openai_stream 79 / anthropic_message 11 / 失败(code!=0) 31
- 失败快照全部 code=100601，respose_content=None（按设计跳过，非丢失）
- 5000 记录：system_prompt 41MB、tools 139MB，2397/2420 存在工具名重复
- 测试：29 passed
