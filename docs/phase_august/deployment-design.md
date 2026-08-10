# 服务化部署工作文档（deployment）

状态：**设计中**（2026-08-07 建立）。目标集群未到位，带宽待实测。本文档为工作文档，随实施推进更新。

## 0. 已知约束（实测）

- **OSS→本机（入口）**：~1MB/s 聚合（16 并发，=8Mbps），单连接 232KB/s，并发 32+ 读超时（2026-08-04 实测）。**下载是主瓶颈**：27GB/天 ≈ 7.5h 连续下载。
- **本机→远端（出口）**：未实测（目标集群未到位）。假设与入口同量级 ~1MB/s 保守规划；实际带宽待机器到位后 rsync 测速（见 §6）。
- **磁盘**：共享盘剩余 ~6.9T（99% 满，共享）；日新增 归档态 ~38GB/天。
- **时区**：机器 UTC；TOS 日期目录按北京日切分（request_time 北京时区，24h 持续产生，北京 24:00 后当日数据停止增长）。**服务脚本需显式计算北京日期**传 `--date`（`_default_date()` 默认 UTC 会差 8h）。

## 1. 架构总览：三服务解耦

```
OSS (TOS) ──高频增量──▶ downloader（每天 N 次，流量分摊到整天）
                              │  download/YYYYMMDD/（checkpoint 幂等）
                              ▼
                        merger（每日 1-2 次，读本地已下载文件）
                              │  merged/YYYYMMDD.jsonl + archive/YYYYMMDD.tar + samples/
                              ▼
                        syncer（rsync 推送，带宽待实测）
                              │
                              ▼
                        目标集群（待到位）
```

**解耦原则**：下载与合并分开调度——下载高频小批量（摊薄带宽占用），合并低频（1-2 次/天），同步最后（带宽实测后定频次/限速）。

## 2. 下载服务（downloader，高频增量）

- **频次**：每 30-60 分钟一次（systemd timer `OnCalendar=*-*-* *:00/30` 或 OnUnitActiveSec）。
- **动作**：`oss-loader download` 按北京日期前缀增量下载 + checkpoint（已有：对象级 `.ok` marker + 字节校验 + 指数退避重试 + 并发 16）。
- **目标**：把 27GB/天的下载流量（7.5h @1MB/s）摊到全天——平均占用 ~31% 下载带宽，高峰时段（北京 10-20 时）可通过跳过时段/降并发避让（待定参数）。
- **幂等**：checkpoint 全 skip 场景秒级完成，无重复流量。
- **数据完整性**：当日数据 24h 持续产生 → 下载器持续跟到北京 24:00 后（次日凌晨最后一批）。

## 3. 合并服务（merger，每日 1-2 次）

- **频次**：北京 01:30（完整）+ 可选 13:30（半程预览）。
- **动作**：`oss-loader sync --date <北京日期> --archive`——下载段因 checkpoint 全 skip（增量已由下载器完成），实际只做 parse→聚类→合并→抽样→归档。
- **幂等**：processed marker（对象数）+ 单实例锁 + 原子备份（已有）。对象数未变跳过；半程/完整两次跑因对象数变化自动重跑。
- **半程预览**（可选）：13:30 跑产出当天半程 merged（下游提前可用）；01:30 完整版覆盖（marker 重跑）。

## 4. 归档（并入合并服务）

- `--archive`：合并完成后 tar 原始快照（不压缩）→ `archive/YYYYMMDD.tar` → 删除 download 区小文件。
- **注意**：归档会删原始文件——仅当确认当日数据不再增长后执行（01:30 完整任务），半程任务不归档。
- 自动化运行期启用；开发期关闭（决策 2026-08-06）。

## 5. 同步服务（syncer，rsync）

- **方法**：rsync（用户决策）。增量传输（按日文件，只传新增日期）。
- **带宽**：**待实测**（目标集群到位后，1GB 测试文件往返测速，入口/出口各一次）。
  - 保守假设 1MB/s：merged 11GB ≈ 3.1h（12h 窗口 ✅）；全部 40GB ≈ 11.1h（⚠️ 超窗）。
  - 建议交付范围：**a) 仅 merged**（archive 本地留存，按需补传）；b) 全部待实测后定。
- **限速**：rsync `--bwlimit` 分时段（白天低/夜间高），参数待实测后定。
- **时点**：合并完成后触发（服务链），或独立 timer。

## 6. 自动化与守护方案（2026-08-07 环境核实）

**环境事实**（实测）：本机是 k8s pod 容器；PID 1 = 平台托管的 supervisord 4.2.2（`/mlplatform/supervisord/supervisord.conf`，5 个平台程序，uptime 136 天）；**无 systemd、无 cron 二进制、无 include 段**（不能加 program）；`supervisorctl` 可用但只读平台程序。

### 方案对比

| 方案 | 可行性 | 说明 |
|---|---|---|
| systemd timer/service | ❌ 环境无 systemd | 若未来部署到有 systemd 的宿主机可用（等价设计） |
| cron | ❌ 无二进制；容器内安装重启丢失 | 不可靠 |
| 平台 supervisord 加 program | ⚠️ 需改平台配置 + 重启 supervisor（会重启 136 天 uptime 的平台服务） | 风险高，不采用 |
| **镜像化 + 容器编排** | ✅ **正式部署首选（2026-08-07 用户思路）** | 镜像内封装 supervisord，ENTRYPOINT=服务启动；k8s Deployment/CronJob 调度（见 §6.1） |
| **自研常驻 daemon + 自有 supervisor 实例** | ⏳ 当前开发环境过渡 | 镜像化前的本地运行形态（见下） |

### 6.1 正式部署形态：镜像化 + 容器编排（2026-08-07 用户决策方向）

**镜像**：`oss-pipeline`——基础镜像（python:3.13-slim）+ 依赖（tos SDK 等）+ `oss_loader/` 包 + 镜像内 supervisord 配置。**ENTRYPOINT = supervisord -n -c /etc/oss/supervisord.conf**（前台运行，PID 1 语义正确，孤儿进程回收）。**✅ 已实施并构建验证（2026-08-07，oss-pipeline:latest 162MB）**：`deploy/Dockerfile`（apt/pip 均走火山内网源）+ `deploy/supervisord.conf` + `scripts/build_image.sh`；冒烟验证 ENTRYPOINT 拉起 daemon、oss-loader 命令可用。

**镜像内 supervisord.conf 管理全部服务进程**（与宿主机/平台完全解耦）：

```ini
[supervisord]
nodaemon=true

[program:daemon]          # 常驻调度（下载轮询 30-60min + 每日合并 + rsync 触发）
command=oss-pipeline-daemon
autorestart=true
stdout_logfile=/dev/stdout   # 容器日志走 stdout（k8s 日志采集）
```

**两种部署形态**（镜像同一份，编排不同）：

| 形态 | 编排 | 说明 |
|---|---|---|
| **常驻 daemon** | k8s Deployment（replicas=1, restartPolicy=Always）+ PV | 镜像内 supervisord 守护 daemon；容器重启由 k8s 兜底（解决"supervisor 挂掉无人拉"的局限） |
| **定时任务** | k8s CronJob（每 30min 下载 / 每日 01:30 合并 / 合并后同步） | 单次任务容器（ENTRYPOINT 直接执行 `oss-loader ...`，任务进程即容器进程，无需 supervisord）；CronJob 提供调度 + 失败重试（backoffLimit） |

**数据与配置**：download/merged/archive/work 挂载持久卷（PV）；AK/SK 走 k8s Secret（env 注入，`TOS_AK`/`TOS_SK` 已支持）；限速参数经 env 传入。

**镜像化收益**：守护语义自包含（不依赖平台 supervisor/宿主机 systemd）；环境一致（开发/测试/生产同镜像）；k8s 原生调度/重启/监控。

### 本地过渡形态：`oss-pipeline-daemon`（自研常驻调度进程）

**结构**：调度 daemon（Python 3.13，asyncio/循环）由**自有 supervisor 实例**守护（独立配置/socket，不碰平台）——镜像化前的本地运行形态。

```
自有 supervisord（守护 daemon，autorestart=true）
   └─ oss-pipeline-daemon（常驻，2026-08-10 增强）
        ├─ 启动 init：数据目录为空（新部署）→ 逐日全量回填（download+merge+archive，marker 幂等，中断续跑；--skip-init 关闭）
        ├─ 下载轮询循环：每 30-60 分钟 tick（北京日期增量下载）
        ├─ 脚手架 probe：完整合并成功后触发（合并补拉昨日尾段使原始数据完整）→ work/reports/scaffold_probe_<date>.json（候选供 scaffold-probe skill 确认，名表不自动改；新脚手架次日合并生效）
        ├─ 每日合并调度：北京 01:30 完整 + 可选 13:30 半程（zoneinfo 算北京时刻）
        ├─ 合并完成后触发 rsync 同步
        ├─ 启动日志打印状态查看命令（oss-loader status / 心跳 / 锁 / 报告位置）
        ├─ 心跳文件（work/daemon.heartbeat，监控用）
        └─ TaskLock 互斥（work/task_lock/，每任务防重入；注意：异常退出（SIGKILL）会残留锁，超时 max_duration 后自动接管）
```

- **守护**：自有 supervisord（`oss-supervisord.conf`，独立 socket/日志）——daemon 崩溃自动拉起；daemon 自身异常捕获不退出（调度循环 try/except）
- **局限**：自有 supervisor 若挂掉无外部拉起（容器内无 init 管理）——通过心跳监控兜底；正式部署迁移 k8s CronJob（每任务独立 pod，天然重启语义）
- **时区**：机器 UTC；daemon 内用 `zoneinfo("Asia/Shanghai")` 计算北京时刻；`--date` 传北京日期

### 调度时刻（与 §2/§3 一致）

| 任务 | 频次 | 北京时刻 |
|---|---|---|
| 下载轮询 | 30-60 min | 全天 |
| 合并（完整） | 每日 1 次 | 01:30 |
| 合并（半程，可选） | 每日 1 次 | 13:30 |
| rsync 同步 | 合并成功后 | — |

## 7. 待办 / 备忘

- [ ] **目标集群到位**（机器/网络路径/账号）
- [ ] **出口带宽实测**：rsync 1GB 测试文件往返测速（入口/出口），记录真实数字 → 定交付范围（a/b）+ 限速参数
- [x] **实施 oss-pipeline-daemon**：调度 daemon + TaskLock 互斥（§6 本地过渡形态，已实现 `oss_loader/daemon.py` + `lock.py`，11 测试）
- [x] **实施镜像化**：Dockerfile + supervisord + build 脚本（§6.1）——镜像构建验证通过（2026-08-07）
- [ ] k8s 编排清单（Deployment/CronJob + PV + Secret）——待部署环境确认
- [ ] 下载器避让参数（高峰时段限流/暂停）——待带宽画像确认
- [ ] 历史 9 天回填计划（07-30~08-07，131GB ≈ 36h 下载）——建议回填时下载器全量跑 + 合并逐日
- [ ] 磁盘保留策略（archive 本地留存窗口、merged .bak 轮转）
- [ ] 半程预览（13:30）是否启用——待下游延迟需求确认
- [ ] 正式部署环境确认（镜像仓库/集群/存储类）

## 8. 续接清单（2026-08-07 建立，下周资源到位后继续）

**环境事实（当前开发机）**：k8s pod 容器；PID 1 = 平台 supervisord（勿动）；无 systemd/cron；docker daemon 可用（火山 registry mirror + `mirrors.ivolces.com` apt/pip 内网源）；venv `.venv`（`@/kanas/.../claw_data_clean_and_wash/.venv` 约定见 CLAUDE.md）；TOS 凭据在 `~/.oss_loader/config`（AK/SK 也可用 env `TOS_AK/TOS_SK`）；git remote = github oknomira（推送需代理 `source /fs/nlp/liuchang/use_ecs_proxy.sh`）。

**关键命令**：
- 全量重建：`./.venv/bin/python -m oss_loader.cli sync --date YYYYMMDD --force`
- 镜像构建：`./scripts/build_image.sh`（IMAGE=oss-pipeline:latest 已验证可构建）
- 本地 daemon：`oss-loader daemon`（env: OSS_RSYNC_TARGET 等）

**待办（按优先级）**：
1. 目标集群到位 → **1GB 测试文件 rsync 往返测速**（入口/出口）→ 定交付范围（a 仅 merged / b 全部）+ 限速参数（OSS_RSYNC_BWLIMIT_DAY/NIGHT）
2. k8s 编排清单（Deployment/CronJob + PV + Secret）——部署环境确认后
3. 历史 9 天回填（07-30~08-07，131GB ≈ 36h 下载；回填建议下载器全量 + 合并逐日）
4. 磁盘保留策略（archive 留存窗口、merged .bak 轮转）
5. 半程预览（13:30）开关确认

## 9. 相关文档

- 流程/内存/格式：`pipeline-design.md`；CLI：`oss-loader-design.md`；数据事实：`README.md`（docs/phase_august/）
- 带宽历史实测：`pipeline-design.md` M1/M3 段（~1MB/s 入口）
