# 专项复审：reasoning_effort 提取逻辑（by GLM，2026-08-06）

复审对象：oss_loader 对 `reasoning_effort` 字段的提取实现、生效情况与效果。

> **后续**：核心问题已在 `1b8a17f` 修复（提取生效，覆盖率 0%→81%），核验见 [`review_reasoning_effort_fix.md`](./review_reasoning_effort_fix.md)（2026-08-07）。遗留一项精度隐患（纯工具轮归属走 loop-1 回退），P2。

## 结论（先说）

**未实现提取，输出全空，而源数据实际携带该信号——决策 #17 的前提（"源数据无该字段"）是错的。**

- **实现**：无任何提取逻辑。`reasoning_effort` 在两处硬编码为空串（`merge.py:809` 正常 assistant、`:843` 退化兜底）。
- **生效**：字段确实写进了输出（每轮 assistant 都带 `reasoning_effort` 键），但恒为 `""`。
- **效果**：**零**。实测输出 259,109 个 assistant 的 `reasoning_effort` **100% 为空**；Chosen/Rejected 带 `@effort` 后缀的记录 **0 条**。
- **但源数据有**：**29.8% 的快照（1,192/4,000）携带离散 effort 等级**，且 12 个用户的会话链**跨快照变化 effort**（如某用户链跨 {max, high, medium}）。信号真实存在，被系统性丢弃。

这是本轮（也是历轮）被遗漏的**关键字段提取缺口**——`reasoning_effort` 是规范为本类 log 数据专门新增的字段，数据里有，却一个值都没进输出。

---

## 一、实现情况：硬编码空串，无提取

```
oss_loader/merge.py:809   "reasoning_effort": "",     # 正常 assistant 轮
oss_loader/merge.py:843   "reasoning_effort": "",     # 退化兜底轮
```

全仓 `grep reasoning_effort` 仅这两处，都是字面量 `""`。`parse_snapshot` 不读任何 effort 相关字段；`merge_session`/`_build_dialog` 不传递任何 effort 信息。决策记录（`docs/phase_august/README.md` 决策 #17）原文：

> reasoning_effort | 源数据无该字段，**默认留空字符串** | ✅

该决策基于"源数据无该字段"的判断——**下文实测证明该判断不成立**。

---

## 二、源数据实测：effort 信号真实存在且多形态

扫描 4,000 个原始快照，`request_param` 中 effort/thinking 相关键的分布（按值分桶）：

### 形态 1：`output_config.effort`（最干净、最主要的离散等级）

| 模型 | 文件数 | 示例 |
|---|---|---|
| glm-5.2 | 599 | `{"effort": "high"}` |
| u2 | 81 | `{"effort": "high"}` |
| kimi-k3 | 12 | `{"effort": "xhigh"}` |

### 形态 2：`reasoning_effort`（OpenAI 风格顶层字符串）

| 模型 | 文件数 | 值分布 |
|---|---|---|
| glm-5.2 | 40 | high×21 / xhigh×8 / max×5 / medium×4 / none×1 / low×1 |
| u2 | 15 | xhigh×8 / high×7 |

### 形态 3：`thinking`（Anthropic 扩展思考配置）

| 模型 | 文件数 | 形态 |
|---|---|---|
| glm-5.2 | 606 | `{"type":"adaptive"}` (485) / `{"type":"enabled","budget_tokens":N}` (118) |
| u2 | 106 | 同上 |
| kimi-k3 | 12 | `{"type":"adaptive"}` |

（另有 `enable_thinking`/`think`/`chat_template_kwargs.enable_thinking` 为布尔开关，仅表 on/off，非等级。）

### 离散 effort 的总体规模与分布（output_config.effort 或 reasoning_effort，4,000 快照）

- **携带离散等级的快照：1,192 / 4,000 = 29.8%**
- 值分布：**high 773 / max 218 / xhigh 75 / medium 65 / low 59 / none 2**
- 按模型：glm-5.2 998、u2 172、kimi-k3 22

### effort 在会话链内会变化（→ 应按轮提取，非会话级常量）

- 90 个用户的快照带离散 effort；其中 **12 个用户的链跨快照使用不同 effort**
- 例：`q7Kp0q7mlxhv9rq` {max, high}；`xzII0qn7e650mcM` {medium, max, high}

这证明 effort 是**逐请求（逐快照/逐轮）**的，不是整个会话一个值——与 `model` 的逐轮语义完全一致，应当用同样的"逐快照→逐轮"映射来提取（见第四节）。

---

## 三、规范要求：本类数据正是该字段的目标场景

`docs/data_format_unisound.txt`（v260804）：

- **:52 / :93**：`"reasoning_effort": ""  // 记录这一轮生成的reasoning effort ← 本版本新增字段，**主要用于log数据**，原SFT数据不必记录该字段`。本数据集 `data_source=maas_service`、`task_describe=api_log`，**正是 log 数据**——规范明确这是该字段的目标用途，却留空。
- **:42**：`区分不同Reasoning_Effort，Chosen采用模型名，最后一轮数据对应的Reasoning_Effort命名为：ModelName@none / @low / @high / @max ← 本版本新增规范`。即**当 effort 不同时，最后一轮的 Chosen/Rejected key 应带 `@effort` 后缀**。当前 Chosen/Rejected 恒为裸模型名（决策 #3），带后缀记录 **0 条**——对 12 条多 effort 会话也未生效。

> 注：数据里的等级集合 `{none, low, medium, high, xhigh, max}` 比规范后缀集 `{none, low, high, max}` 多了 `medium`/`xhigh`，存在粒度映射问题（见第四节），需设计决策，但不影响"应当提取"的结论。

---

## 四、为什么被遗漏 + 提取可行性

**为何遗漏**：effort 的主载体是嵌套字段 `request_param.output_config.effort`（dict 内的键），不是直观的顶层 `reasoning_effort`。round-3 的 `data_probe.md` 列出了 `request_param` 的键（含 `output_config`/`thinking`/`reasoning_effort`），但**只列键名、未展开值**，于是这个信号"看得见但没被识别"。决策 #17 在 08-04 基于当时的认知做出，此后三轮 review 均未复查该假设。

**提取可行性：高，低风险**。effort 是请求级（per-snapshot），与 `model` 同构——可直接复用已验证的"逐快照→逐轮"对齐机制：

1. `parse_snapshot` 增加提取：`effort = output_config.effort`（主）→ `reasoning_effort`（备）→ `""`；存到 `Snapshot.effort`。
2. `merge_session` 仿照 `model_by_index` 建 `effort_by_index`：在现有的两个循环里（per-snapshot entries 填充 + rebuilt-output 对齐覆盖）同步填 effort——即"snapshot k 产出的那一轮 = snapshot k 的 effort"，附加的最后一轮 = latest.effort。逻辑与 model 完全平行，约 15 行。
3. `_build_dialog`：`"reasoning_effort": session.effort_by_index.get(index, "")`。
4. （可选）`thinking` 形态归一：`{type:"adaptive"}`→可记 `"adaptive"` 或留空；`{type:"enabled",budget_tokens}`→表"开思考"但无等级。建议只对**离散等级**（output_config.effort / reasoning_effort）取值，adaptive/enabled 暂留空，避免与规范后缀集冲突。

**待定的设计点**（需用户决策，不阻塞提取本身）：
- **等级映射**：`medium`/`xhigh` 如何对齐规范 `{none,low,high,max}`？（medium→low 或 high？xhigh→high 或 max？或反向要求规范扩集）
- **Chosen@effort 后缀**（规范 :42）：是否对"最后一轮有非空 effort"的会话把 Chosen/Rejected 改为 `ModelName@effort`？与决策 #3"不写后缀"冲突。多 effort 会话仅 12 个，影响面小，但规范有要求。

---

## 五、影响与优先级

- **下游影响**：同一模型（如 glm-5.2）的 high-effort（深推理）与 low-effort（快答）输出在导出里**无法区分**——下游采样/训练拿到的是清一色裸 `glm-5.2`，丢失了 effort 这个关键分层维度。对 29.8% 的推理快照（glm/u2/kimi 的 reasoning 轮）尤其可惜。
- **严重度**：中-高（专项视角）。不是"已有字段丢值"，而是"规范定义了、数据里有的关键字段**整个没提取**"，且与用户反复强调的"字段完整性"主线直接相关。
- **优先级建议**：**P1**。修复低风险（复用 model 的逐轮映射）、收益明确（~30% 推理轮获得 effort 标签 + 规范 :42 后缀可对 12 条多 effort 会话生效）。建议：先实施提取（形态 1/2 离散等级），等级映射与 Chosen 后缀作为紧随的设计决策。

---

## 附：实测数据（2026-08-06，download/20260804，4,000 快照抽样 + 输出 3,000 记录抽样）

- 输出 assistant `reasoning_effort`：259,109 个采样，非空 0（100% 空）
- 输出 Chosen/Rejected 带 `@effort` 后缀：0 / 3,000
- 源数据离散 effort 快照占比：1,192 / 4,000 = **29.8%**
- 源数据 effort 值分布：high 773 / max 218 / xhigh 75 / medium 65 / low 59 / none 2
- 多 effort 会话链用户：12（effort 跨快照变化，证逐轮性）
- effort 主载体：`request_param.output_config.effort`（glm 599 / u2 81 / kimi 12）；次为 `request_param.reasoning_effort`（glm 40 / u2 15）；Anthropic 形态 `request_param.thinking`（glm 606 / u2 106 / kimi 12，多为 adaptive/enabled，非离散等级）
