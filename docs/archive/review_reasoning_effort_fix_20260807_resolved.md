# 复审：reasoning_effort 修复是否解决问题（by GLM，2026-08-07）

复审对象：提交 `1b8a17f feat: reasoning_effort extraction + Chosen@effort (review reasoning_effort)`，针对 `docs/review_reasoning_effort.md`（2026-08-06 专项复审）提出的问题。

复审方法：通读改动（`merge.py` effort 提取 + `effort_by_index` + `_build_dialog`/`to_unisound_record`、`sample.py` @ 拆分、`README` 决策更新、`TestReasoningEffort`）；对**新重建的** `merged/20260804.jsonl` 全量 + 随机原始快照抽样做实测；做**确定性逐轮归属核验**（重构会话，比对每轮 effort 与"产出该轮的快照"的 effort）。32 项 merge 测试通过。

## 结论（先说）

**核心问题已解决，提取生效，覆盖率 0%→81%。** 但发现一个**精度隐患（新发现，中危）**：99.1% 的 effort 轮走 loop-1 回退归属（未经 producer 对齐验证），根因是 `_align_output` 不能匹配 Anthropic 纯工具轮——对常量-effort 会话无害，对混合-effort 会话有精度损失。

---

## 一、逐条核对（review 提出的 6 点）

| review 提出 | 状态 | 证据 |
|---|---|---|
| **无提取逻辑**（硬编码 `""`） | ✅ 已解决 | `parse_snapshot`（merge.py:98-107）从 `output_config.effort`（主）→ `request_param.reasoning_effort`（备）→ `""` 提取，存 `Snapshot.effort`。thinking/enable_thinking 正确排除（布尔/adaptive，非离散等级）。 |
| **输出全空** | ✅ 已解决 | 全量输出 effort 非空轮 **0% → 81.2%**（glm-heavy 首 4000 记录抽样 96%）。 |
| **逐轮映射**（链内 effort 会变化） | 🟡 **已实现但不精确**（见第三节） | `effort_by_index` 仿 `model_by_index`（loop-1 setdefault + loop-2 rebuilt override + 末轮）；但 99.1% effort 轮走 loop-1 回退。 |
| **规范 :42 Chosen@effort 后缀** | ✅ 已解决 | `to_unisound_record`：`Model@effort`（末轮有 effort）/ `Model@default`（决策 B）；`sample.py:45` 按 `@` 前缀分组保持采样兼容。 |
| **值映射**（medium/xhigh vs 规范集） | ✅ 已决 | 决策 A：原样保留（high/max/medium/low/xhigh/none/minimal）。 |
| **测试** | ✅ 32 项通过 | `TestReasoningEffort` 覆盖 output_config 提取、reasoning_effort fallback 与优先级、逐轮归属（文本 answer happy path）、Chosen@default 后缀。 |

**评审的核心诉求（"effort 根本没提取"）已闭环。**

---

## 二、实测证据（修复后，20260804 全量重建）

- **覆盖率**：全量 2,455,968 assistant 轮，effort 非空 **1,995,220（81.2%）**。
- **值分布**：high 1,422,721 / max 371,981 / medium 121,085 / xhigh 38,927 / low 40,494 / none 7 / minimal 5。
- **Chosen 分布**（首 4000 记录抽样）：`glm-5.2@high` 1584 / `u2@default` 1075 / `glm-5.2@max` 451 / `u2-med@default` 381 / `u2@high` 279 / `glm-5.2@default` 212 / `kimi-k3@high|default|low` 各 2。
- **按模型 Chosen 计数**（全量）：glm-5.2 18,990 / u2 14,232 / u2-med 1,620 / kimi-k3 1,522 / qwen3.7-plus 121。
- **确定性逐轮归属核验**（重构 60 用户会话）：producer 对齐的 2,214 轮中 **0 错配**（loop-2 覆盖部分精确正确）。

---

## 三、精度隐患（新发现，中危）

### 现象：99.1% 的 effort 轮走 loop-1 回退，非 producer 对齐

按归属来源分解 effort 非空轮（重构 80 用户会话）：

| 模型 | loop-2（producer 对齐，精确） | loop-1（回退，未验证） |
|---|---|---|
| glm-5.2 | 848 | 105,506 |
| u2 | 103 | 5,453 |
| kimi-k3 | 19 | 301 |
| **合计** | **970（0.9%）** | **111,260（99.1%）** |

即：只有 0.9% 的 effort 轮经过 loop-2 的 producer 对齐（已验证 0 错配），其余 99.1% 走 loop-1 的 `setdefault`（取"最早包含该轮的快照"的 effort），**未经验证是否等于真正产出者 effort**。

### 根因：`_align_output` 不能匹配 Anthropic 纯工具轮

`_align_output`（merge.py:686）匹配 tool_call ID 时**只读 OpenAI 的 `m.get("tool_calls")` 字段**，没有用 `_extract_tool_calls_from_content` 处理 Anthropic 的 content-block `tool_use`。glm 的纯工具轮（空 answer、仅 tool_calls）因此文本匹配与 ID 匹配双双失败 → `_align_output` 返回 None → loop-2 跳过 → 退回 loop-1。

> 注：该 gap 同时影响 `thought_by_index` 与 `model_by_index` 在纯工具轮上的归属精度（既有问题）。model 因逐会话常量而不可见，thought 在工具轮上同样受影响。

### 可观测副作用：轮覆盖率 vs 快照 effort 率放大

| 模型 | 快照 effort 率（随机 3000） | 轮 effort 覆盖（全量） | 放大倍数 |
|---|---|---|---|
| glm-5.2 | 46.9% | 85.4% | 1.8× |
| **u2** | 10.9% | 45.5% | **4.2×** |
| **kimi-k3** | 7.7% | 58.5% | **7.6×** |
| u2-med | 0% | 0% | —（正确） |
| qwen3.7-plus | 0% | 0% | —（正确） |

### 为什么多数情况下仍可接受

effort 通常是**会话级常量**（实测多-effort 用户在单会话内 effort 不变；12 个多-effort 用户的差异出现在**跨会话**而非会话内）。loop-1 回退取"最早包含快照"的 effort ≈ 该会话 prevailing effort，对常量-effort 会话恰好正确。真正出错的是**会话内混合 effort**——而当前数据里这种会话极少。

### 对下游的影响

effort 标签"有且大致合理"，但不严格逐轮精确。若下游按 effort 精确筛选（如"只要真 high-effort u2 轮"），u2/kimi 会有约 3-7× 假阳性。对"按 effort 粗分层"的用途足够。

---

## 四、建议（非阻塞，P2）

1. **修 `_align_output` 的工具轮对齐**：tool_call ID 匹配时对 Anthropic 消息也走 `_extract_tool_calls_from_content(content)`（与 `_build_dialog:846` 一致），让 loop-2 覆盖纯工具轮。一改同时提升 effort / thought / model 在工具轮上的归属精度。
2. **补 Anthropic 纯工具轮的逐轮 effort 归属测试**：当前 `TestReasoningEffort` 只覆盖文本 answer 的 happy path，没覆盖 alignment-failure 分支。
3. （可选）评估 loop-1 回退的"最早包含快照"语义是否应改为"仅当会话 effort 一致时回填，否则留空"，避免对混合-effort 会话的早期轮过度标注。

---

## 五、总评

修复**解决了 review 提出的问题**：reasoning_effort 从"完全不提取（0% 覆盖）"到"81% 覆盖、真实离散值、Chosen@effort 后缀、采样兼容、决策文档同步、有测试"。核心诉求闭环。

唯一遗留是**逐轮归属在纯工具轮上靠 loop-1 回退而非精确 producer 对齐**——对常量-effort 会话（当前绝大多数）无害，对混合-effort 会话有精度损失。建议作为 P2 项（修 `_align_output` 的 Anthropic 工具轮匹配 + 补测试）收尾，不阻塞当前交付。

---

## 附：实测数据（2026-08-07）

- 全量输出：2,455,968 轮，effort 非空 1,995,220（81.2%）
- 值分布：high 1,422,721 / max 371,981 / medium 121,085 / xhigh 38,927 / low 40,494 / none 7 / minimal 5
- 归属核验：producer 对齐轮 0 错配；effort 轮归属 loop-2 0.9% / loop-1 99.1%
- 放大：glm 1.8× / u2 4.2× / kimi 7.6×（u2-med、qwen3.7-plus 正确为 0）
- 随机原始快照 effort 率：glm-5.2 46.9% / u2 10.9% / kimi-k3 7.7% / u2-med 0% / qwen3.7-plus 0%
- 测试：32 merge 测试通过（含 `TestReasoningEffort`）

---

## 六、Round-2 验证：`_align_output` Anthropic 工具轮修复（提交 `1baaa31`，2026-08-07）

针对第三节 P2 建议 #1/#2 的修复。复审方法：通读 `1baaa31` diff、运行全量测试、对修复后代码重做确定性归属测量（含三分类口径修正）。

### 修复内容（与建议一致，7 行）

`_align_output`（merge.py:690）tool_call ID 匹配改为：
```python
tool_calls = m.get("tool_calls") or _extract_tool_calls_from_content(m.get("content"))
```
即 OpenAI `tool_calls` 字段缺失时，回退读 Anthropic content-block `tool_use`。新增 `TestAnthropicToolTurnAlignment`：snap1(effort=high) 产出纯 tool_use 轮，snap2(effort=max) 回填该轮 → 断言该轮 effort=**high**（producer），非 max（backfill）。修复前该轮不对齐→错取 max。

### 验证项

| 项 | 结果 |
|---|---|
| 代码与建议一致 | ✅ merge.py:690 |
| 新测试覆盖 flagged 缺口 | ✅ `TestAnthropicToolTurnAlignment`（纯 tool_use 轮归属 producer） |
| 全量测试 | ✅ **294 passed**（merge 33，+1 新；零回归） |
| producer-effort 不变量 | ✅ chain-internal 对齐轮 973/973 匹配，0 错配 |
| 误匹配风险 | ✅ 低（仅 OpenAI 字段缺失时追加 fallback；tool ID 全局唯一，不破坏既有对齐） |

### 关键澄清：99.1% "回退"口径本身需修正

Round-1 把"非 loop-2 对齐"一律算作"loop-1 回退（可能错）"。Round-2 三分类复测发现口径不准，准确拆解（重构 80 用户会话）：

| 归类 | 占比 | 性质 |
|---|---|---|
| loop-2 对齐（chain 内部轮） | 0.9% | producer 已知，精确（973/973 0 错配） |
| appended 末轮（latest=producer） | ~0%（本数据 latest 多为 effort=""） | producer 已知，精确 |
| **loop-1 回退** | **99.1%** | **多为"记录链之前就存在的轮"**（在首快照初始 context 里，其真正产出者从未被记录 → effort 本不可知） |

即：99.1% 主要是**记录链之前的历史轮**（producer 不可知），loop-1 用"最早快照的 effort"做合理 best-effort——**这不是修复要解决的 bug，也无法精确化**（产出快照根本没被记录）。Round-1 把它一并归为"未验证回退"是口径偏严。

### 为什么修复实测不动大盘（commit message 诚实写了"81.2% 分布不变"）

1. **常量-effort 会话占绝大多数**（实测多-effort 用户在单会话内 effort 不变）→ 即使归属路径不同，值也一样。
2. **真实 glm 链内轮多带 answer 文本**（如 "Let me find..."），本就走文本对齐命中，不走修复的 tool-ID 路径；纯 tool 轮（空 answer）且链内、且跨 effort 的情况在本数据里罕见。

故 loop-2 占比实测几乎没变（970→973），但修复对**混合-effort 会话里的纯工具轮**（罕见但语义关键）从"错取下一个快照 effort"修正为"取真正产出者 effort"——测试已证明该路径修对。

### Round-2 结论

- **flagged 的 P2 缺口（`_align_output` Anthropic 工具轮对齐）已正确闭合**：代码、测试、回归均干净，与建议完全一致。
- **残留的 loop-1 回退（99%）是固有的 best-effort**（pre-chain 历史轮的 producer 不可知），非缺陷，无法也不必"修"。Round-1 第三节对它的定性偏严，以此为准。
- **effort 特性最终态**：提取生效（81% 覆盖）、链内轮精确归属（含修复后的 tool 轮路径）、pre-chain 轮 best-effort、Chosen@effort 后缀、294 测试通过。
- **effort 这条线到此收尾，无需再开修复轮次。**

### Round-2 实测补充（2026-08-07）

- 全量测试：294 passed（merge 33，含 `TestReasoningEffort` + `TestAnthropicToolTurnAlignment`）
- 三分类归属：loop-2 对齐 0.9% / appended 末轮 ~0% / loop-1 回退 99.1%（后者主体为 pre-chain 历史轮）
- producer-effort 不变量：chain-internal 对齐轮 973/973 匹配
- merged 文件已用修复后代码重建（2026-08-07 02:14），指标与修复前一致（36,487 sessions，effort 81.2% 非空）
