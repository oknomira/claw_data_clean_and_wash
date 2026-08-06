# oss_loader 复审 round-3 修复计划与跟踪

> **归档说明**（2026-08-06）：N1-N6 全部闭环并全量验证，本文件归档至 `docs/archive/`。遗留项见 `docs/phase_august/README.md` 里程碑状态。

来源：`docs/archive/review_by_glm_round3_20260806_resolved.md`（2026-08-06 GLM 复审，N1-N6）。本文件记录**验证结论 → 修复计划 → 执行状态**，随实施进度更新。前一轮（F1-F13）跟踪见 `docs/archive/review_fix_plan_20260806_resolved.md`。

## 验证结论（2026-08-06 实测）

| # | GLM 结论 | 验证结果 |
|---|---|---|
| N1 | F4 worker 攒全量记录 + GB 级 pickle IPC | ✅ 成立：q7Kp0q7mlxhv9rq 1,044MB / 16 个 user >200MB |
| N2 | as_completed 输出顺序非确定性 | ✅ 成立 |
| N3 | 每 worker 下载并发 1，倾斜日慢 | ✅ 成立（记录不做） |
| N4 | Codex/Copilot/Cursor 裸子串误报风险 | ✅ 成立（当前未观察到误报，防御性加固） |
| N5 | reusable_tool 跨连续 user 消息泄漏 | ✅ 成立（罕见路径，既有行为被 F1 放大） |
| N6 | request_param.system 未解析 → system_prompt 字段丢失 | ✅ **成立且更严重**：merged 抽样 40.4% 空（GLM 报 28.6%）；15.1% 快照 system 只在 request_param.system；形态 764/764 为 Anthropic text 块，Claude Code 首块为 billing header 注入（需跳过） |
| finish_reason | 算而不用 | ✅ 成立（保留收集不输出，注释说明） |

## 修复计划与状态

| 优先 | 项 | 动作 | 状态 |
|---|---|---|---|
| P0 | N6 | extract_system_prompt：messages 优先 + request_param.system fallback（字符串/Anthropic text 块列表，跳过 x-anthropic-billing-header 注入）；parse_snapshot 与 probe 统一 | ✅ |
| P1 | N1+N2 | worker 写按组分片 work/parts/<date>/<idx>_<user>.jsonl；主进程按提交序分块写 merged 后删分片（内存有界 + 确定性） | ✅ |
| P2 | N4 | Codex/Copilot/Cursor 裸词 → 锚定短语（探查形态后改；Cursor 无样本移除） | ✅ |
| P3 | N5 | 连续两条 user 文本清空 reusable_tool + 回归测试 | ✅ |
| P3 | N3/finish_reason | 记录，不改 | ✅ |

## 执行状态（更新日志）

| 日期 | 动作 | 状态 |
|---|---|---|
| 2026-08-06 | 验证 N1-N6（N6 实测 40.4% 空，更严重） | ✅ |
| 2026-08-06 | 用户确认修复计划 | ✅ |
| 2026-08-06 | N6/N1/N2/N4/N5 全部实施（288 测试通过） | ✅ |
| 2026-08-06 | 全量重建验证（见下） | ✅ |

## 验证结果（20260804 全量，修复后 2026-08-06 重建）

- **N6**：system_prompt 空 **40.4% → 16.4%**（剩余 ≈ 确实无 system 的快照）；domain **Agent 11,268 → 14,439**（+3,171 会话归位）；scaffold 检出面扩大（Claude Code 8,486→10,950、Copilot 1→424、pi 45→202）
- **N1/N2**：worker 不再攒记录（分片文件）；两次 debug 跑 md5 完全一致（确定性 ✅）；parts 用后清理
- 指标与修复前一致：36,487 sessions / duplicates 13,642 / failed_chains 745 / failed_groups 0
- 计时：total 427.1s（分片 I/O 开销 ~6% vs 403.5s）

修复前基准：36,487 session / 9.8GB；system_prompt 空 40.4%；domain Agent 11,268 / general 25,219；最大 user 记录 1,044MB。
