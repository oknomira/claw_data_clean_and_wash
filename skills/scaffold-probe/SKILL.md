---
name: scaffold-probe
description: 探查原始快照中的脚手架信息并更新 SCAFFOLDS 名表（LLM 辅助发现新脚手架名）。当数据源新增模板/模型、或需要重新评估 scaffold 覆盖率与 domain 归类时使用。
---

# scaffold-probe：脚手架探查与名表更新

## 背景

scaffold（脚手架 = 产生会话的 coding-agent 框架，如 OpenClaw / opencode / pi / Trae / Claude Code / Hermes Agent）在原始快照中**无结构化字段**（探查确认，见 `docs/phase_august/data_probe.md`），只能从 system prompt 模板头部检测。判定在 `oss_loader/scaffold.py` 的 `SCAFFOLDS` 表：命中 → `scaffold` 填名 + `domain="Agent"`；未命中 → 空 + `domain="general"`。

**domain 误判会污染下游训练**（非 agent 数据被标成 Agent），名表更新必须保守：不确定的一律不加。

## 流程

### 1. 运行探查（指定范围）

```bash
./.venv/bin/python -m oss_loader.cli probe --date <YYYYMMDD> [--sample N]
```

- `--date`：原始数据日期（`download/<date>/`）；对全部日期可逐日运行
- `--sample N`：抽样数（默认 500）；新数据量级小时可 `--sample 0` 全量（probe 会取全部）
- 运行环境：仓库内 `.venv`（uv 管理，venv 路径约定见 CLAUDE.md）；用 `./.venv/bin/python -m oss_loader.cli` 或已安装的 `oss-loader`

### 2. 分析未知模板（LLM 辅助）

输出中的 "unknown template heads" 是新脚手架候选。逐条分类：

- **新脚手架候选**：头部含脚手架声明句式——`You are ... inside <name>`、`operating inside <name>`、`in the <name> IDE`、`You are <name>, ...`（品牌化 agent 框架名）→ 加入名表
- **非脚手架**：业务 prompt（如"三级医疗机构中药处方质控医师…"）、系统注入片段（hook 上下文、skills 列表、system-reminder）→ 不加
- **模板变体**：与已知脚手架同一家族的漂移前缀（如 Claude Code 的 agent 列表注入）→ 加为已知脚手架的**新匹配模式**，不是新名字

### 3. 更新名表

编辑 `oss_loader/scaffold.py` 的 `SCAFFOLDS`：

- 顺序：锚定短语在前、品牌名在后（first match wins）
- **短通用词必须锚定完整句式**（如 `pi` → `"operating inside pi"`；裸 `"pi"` 会到处误报）
- 品牌名（Claude Code / Codex / Cursor）可以裸词，但注意其出现在工具描述里的误报风险

```python
("Hermes Agent", ("You are Hermes Agent", "# Hermes Agent Persona")),
```

### 4. 验证

```bash
./.venv/bin/pytest tests/test_oss_loader_scaffold.py -q      # 单测（含"裸词不匹配"回归）
./.venv/bin/python -m oss_loader.cli probe --date <YYYYMMDD>  # 重跑确认新名被识别
```

### 5. 记录

- 更新 `docs/phase_august/data_probe.md`（新增名、覆盖率变化、观察）
- domain=Agent 比例变化显著时：全量重建并记录新比例
- 更新本文件的"已知候选"表

## 已知候选（2026-08-06 probe，待确认）

| 候选 | 模板特征 | 状态 |
|---|---|---|
| Hermes Agent | "You are Hermes Agent, ..." / "# Hermes Agent Persona" | ✅ 已加入（Nous Research agent） |
| Claude Code 变体 | "Available agent types for the Agent tool:" / "The following skills are available for use with the Skill tool" | ✅ 已加入（漏检修复，44→61） |
| u2 平台 | "This conversation is powered by u2" | ⏳ 待确认（平台模板，是否 agent 脚手架未定；保守不加） |
| 通用助手 | "You are a helpful assistant that can interact with a computer."（70/500） | ⏳ 非脚手架（domain 保持 general） |

## 相关

- 探查数据与方法：`docs/phase_august/data_probe.md`
- 输出侧实现：`oss_loader/merge.py::to_unisound_record`（domain/scaffold/query_source 字段）
- 修复计划：`docs/archive/review_fix_plan_20260806_resolved.md`（F12，已归档闭环）
