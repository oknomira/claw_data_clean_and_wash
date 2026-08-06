# OSS Loader CLI 设计

对火山 TOS 访问的一层封装：既作为流式 pipeline 的下载引擎，也是人类可直接使用的命令行工具（不用学 TOS 命令）。

## 定位与原则

- **独立使用**：不依赖现有 `claw_data_filter` 包；仓库内以独立包/模块组织（`oss_loader/`），可被 pipeline 复用。
- **原生协议**：使用 `tos` Python SDK（pip 包），端点 `tos-cn-shanghai.volces.com`（外网直下为正式方向；内网跨地域不可达已放弃，见 README）。
- **对象存储语义**：不做路径操作（无真实目录；`ls -d` 的"文件夹"是公共前缀，写对象时前缀自动成立）。rm 暂不提供（账号多半只读），如需要后续加。
- **凭据管理**：config 命令管理 endpoint/bucket/ak/sk；凭据来源 `oss_login_info.txt`（严格保密，不入库）；支持环境变量覆盖（如 `TOS_AK`/`TOS_SK`/`TOS_ENDPOINT`/`TOS_BUCKET`）。

## 命令集（已实现，2026-08-06，9 命令）

```
oss-loader config [--ak/--sk/--endpoint/--bucket/--show]  # 凭据/配置管理（~/.oss_loader/config，0600）
oss-loader ls [URL] [-d] [--limit]      # 列举：前缀浏览 + 目录模式；URL 支持相对数据根/bucket 前缀/tos:// 三种
oss-loader cat URL [--head] [--pretty]  # 查看对象
oss-loader download URL [--dest] [--workers] [--force] [--max-keys]  # 并发下载 + 对象级 checkpoint + 大小校验
oss-loader sync --date [--workers] [--force] [--no-sample] [--archive] [--max-parse-errors]  # 下载→重建→聚类→合并→抽样全流程（fcntl 单实例锁；--archive 归档原始文件，自动化运行期启用）
oss-loader sample --date [--per-model]  # 人工 review 抽样（每模型中位数 + p75 长样本，samples/<date>/）
oss-loader probe --date [--sample]      # 脚手架探查：已知分布 + 未知模板头部（LLM 辅助更新 SCAFFOLDS，见 skills/scaffold-probe）
oss-loader status [--date]              # 各日期 raw/merged/samples/archive 状态
oss-loader archive --date [--keep]      # 原始快照按日 tar（不压缩），成员数校验后删原文件
```

sync 的详细流程见 `pipeline-design.md`。

## 下载引擎要点（已实现）

- **并发**：`--workers` 控制并行度。**F4 起 sync 的 worker = 进程池大小**（跨 user 组并行 parse+merge，每 worker 内下载 1 流 → 总下载并发 = 池大小）。实测 16 稳定（32+ 跨地域链路读超时）。
- **断点续传**：对象级 `.ok` marker（`work/download_checkpoints/`）；**字节数校验**（实际大小 == 远程 size 才写 marker，截断传输不算完成）。
- **重试**：指数退避 3 次；失败对象计入 stats.failed 并报告。
- **单实例锁**：sync 持 fcntl 锁（`work/sync.lock`），并发实例快速失败（2026-08-06 双实例并发写坏 merged 的教训）。
- **备份**：写生产 merged 前原子 rename 旧文件为 `.bak`（copy2 半写风险已弃用）。
- **幂等**：marker 存在即跳过；processed marker（`work/processed/<date>.marker`）记录对象数，未变化跳过全量重跑。
- **内存有界 + 确定性输出（N1/N2）**：worker 把每组记录写入分片 `work/parts/<date>/<idx>_<user>.jsonl`，主进程按提交序分块拷贝进 merged 后删除分片——大 user（~1GB 记录）不整体进内存，两次 `--force` 输出字节级一致。

## 配置结构（LoaderConfig，~/.oss_loader/config JSON + env 覆盖）

```json
{
  "endpoint": "tos-cn-shanghai.volces.com",
  "region": "cn-shanghai",
  "bucket": "prod-chat-api-log",
  "ak": "...", "sk": "...",
  "download_dir": "./download",   // 原始快照（按日期子目录）
  "merged_dir": "./merged",       // 每日合并 JSONL
  "samples_dir": "./samples",     // 人工 review 抽样
  "archive_dir": "./archive",     // 按日 tar
  "work_dir": "./work"            // checkpoint/marker/锁/状态
}
```

env 覆盖：`TOS_ENDPOINT` / `TOS_REGION` / `TOS_BUCKET` / `TOS_AK` / `TOS_SK`。

## 与 tosutil 的关系

tosutil 仅作调试/人工对比工具，loader 不依赖它（不解析其文本输出）。
