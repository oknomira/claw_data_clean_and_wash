# OSS Loader CLI 设计

对火山 TOS 访问的一层封装：既作为流式 pipeline 的下载引擎，也是人类可直接使用的命令行工具（不用学 TOS 命令）。

## 定位与原则

- **独立使用**：不依赖现有 `claw_data_filter` 包；仓库内以独立包/模块组织（`oss_loader/`），可被 pipeline 复用。
- **原生协议**：使用 `tos` Python SDK（pip 包），端点 `tos-cn-shanghai.volces.com`（外网直下为正式方向；内网跨地域不可达已放弃，见 README）。
- **对象存储语义**：不做路径操作（无真实目录；`ls -d` 的"文件夹"是公共前缀，写对象时前缀自动成立）。rm 暂不提供（账号多半只读），如需要后续加。
- **凭据管理**：config 命令管理 endpoint/bucket/ak/sk；凭据来源 `oss_login_info.txt`（严格保密，不入库）；支持环境变量覆盖（如 `TOS_AK`/`TOS_SK`/`TOS_ENDPOINT`/`TOS_BUCKET`）。

## 命令集

```
oss-loader config    # 查看/设置配置（endpoint, bucket, region, ak, sk）
oss-loader ls [URL]  # 列举：支持前缀浏览与 -d 目录模式；人类可读输出（大小/时间）
oss-loader cat URL   # 查看单个对象内容（可选 --head 只看元信息）
oss-loader download URL [--dest dir] [--workers N] [--resume]   # 下载对象/前缀（断点续传）
oss-loader sync --date YYYYMMDD|--latest N --config <toml>      # 增量拉取+处理+合并全流程
oss-loader status    # 本地状态：已下载/已处理/已归档清单与进度
oss-loader archive --date YYYYMMDD [--dest dir]                 # 原始快照按日打 tar（不压缩）
```

sync 的详细流程见 `pipeline-design.md`；本设计聚焦 loader 自身的下载/列举能力。

## 下载引擎要点

- **并发**：`--workers` 控制并发对象数（tos SDK 线程池；网络 IO 为主，~16-32 可接受）。
- **断点续传**：本地 `work/download_state.jsonl` 记录每个对象的已下载字节/完成标记；中断后重跑只补未完成部分。
- **状态清单**：`work/` 下维护 processed/archived 记录，`status` 命令汇总（对象键 + 大小 + 下载时间 + 状态）。
- **重试**：对网络抖动按指数退避重试（SDK 自带部分重试，loader 补应用层）；失败对象标记 `failed` 并继续。
- **幂等**：同一对象重复下载覆盖；已处理（进 archive）的对象在清单中标记，sync 不再重复处理。

## 配置结构（sync 用 TOML，与目录结构联动）

```toml
[oss]
endpoint = "tos-cn-shanghai.volces.com"
bucket = "prod-chat-api-log"
prefix = "maas-api-llm/chat-api-log"

[paths]
download_dir = "..."   # 原始快照暂存（边下边处理，处理后进 archive）
merged_dir = "..."     # 每日合并 JSONL 输出
archive_dir = "..."    # 按日 tar（不压缩）
work_dir = "..."       # 状态清单/临时
log_dir = "..."

[download]
workers = 16
```

## 与 tosutil 的关系

tosutil 仅作调试/人工对比工具，loader 不依赖它（不解析其文本输出）。
