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
