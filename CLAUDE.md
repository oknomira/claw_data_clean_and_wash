# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

# 运行环境（very important!!!）

**用 uv 管理环境，使用位于 `@/kanas/nlp/liuchang/claw/claw_data_clean_and_wash/.venv` 的 venv**。
若该路径在当前机器上不存在（如全新环境），按 README 在仓库内初始化：`uv venv .venv && ./.venv/bin/pip install -e ".[dev]"`。

**使用 subagent 时，必须告知 subagent 运行环境信息**（venv 路径、LLM 环境变量、数据路径等）。

LLM 调用必需的环境变量（pressure-test / round-feedback / pipeline-run 前都要设置）：

```bash
export LLM_ENDPOINT=http://127.0.0.1:8000/v1
export LLM_MODEL_ID=qwen35
export LLM_API_KEY=dummy
```

# currentDate

Today's date is 2026-08-10.

# 常用命令

统一入口：`./.venv/bin/python -m claw_data_filter.cli`（或已安装的 `claw-filter`）。所有命令默认 `--db-path ./data.duckdb`，可用 `DB_PATH` 环境变量覆盖。

```bash
# 运行全量测试（pytest 已配 asyncio_mode=auto，无需 pytest-asyncio 标记）
./.venv/bin/pytest tests/ -v

# 运行单个测试文件 / 单个用例
./.venv/bin/pytest tests/test_u2claw_import.py -q
./.venv/bin/pytest tests/test_u2claw_import.py::TestU2ClawPayloadExtraction -q

# 常用 CLI 链路：import → pressure-test → session-merge → round-feedback → stats → filter
./.venv/bin/python -m claw_data_filter.cli --db-path data.duckdb import data/test_input_single.jsonl
./.venv/bin/python -m claw_data_filter.cli --db-path data.duckdb pressure-test
./.venv/bin/python -m claw_data_filter.cli --db-path data.duckdb session-merge --workers 4 --batch-size 512
./.venv/bin/python -m claw_data_filter.cli --db-path data.duckdb round-feedback --workers 16 --batch-size 20
./.venv/bin/python -m claw_data_filter.cli --db-path data.duckdb filter --session-merge-keep true --empty-response false --num-turns-min 3 --has-error false --export data/exported_round_feedback.jsonl --report data/export_report.json

# 单样本隔离复现（长样本/异常样本排查）
./.venv/bin/python -m claw_data_filter.cli --db-path data.duckdb round-feedback-sample --sample-uid <uid> --isolated-db-path data/isolated/sample.duckdb

# Web 页面（overview / filter / tables / detail）
DB_PATH=data.duckdb ./.venv/bin/streamlit run claw_data_filter/web/app.py --server.port 5000

# 手动执行一次增量 pipeline
./.venv/bin/python -m claw_data_filter.cli pipeline-run --config configs/autoprocess.pipeline.toml

# openai_round_feedback JSONL → Unisound JSONL 离线转换
./.venv/bin/python scripts/unisound_export.py convert --input data/exported_round_feedback.jsonl --output data/exported_unisound.jsonl --config configs/unisound_export.autoprocess.json --report data/exported_unisound.report.json
```

# oss_loader（八月阶段：火山 TOS 数据接入）

独立 CLI 工具（`oss-loader`），封装火山 TOS 访问 + 会话合并 + Unisound 输出。设计文档在 `docs/phase_august/`。

```bash
oss-loader config --ak <AK> --sk <SK>   # 凭据管理（~/.oss_loader/config，0600；env: TOS_AK/TOS_SK/TOS_ENDPOINT/TOS_BUCKET）
oss-loader ls [-d] <前缀>                # 列举（目录模式 -d）
oss-loader cat <对象> [--head|--pretty]  # 查看
oss-loader download <前缀> --dest <dir>  # 并发下载 + 对象级 checkpoint + 大小校验
oss-loader sync --date YYYYMMDD [--force] [--no-sample] [--archive] [--max-parse-errors]  # 下载→重建→聚类→合并→抽样（跨 user 组并行；fcntl 单实例锁；--archive 归档原始文件）
oss-loader sample --date YYYYMMDD       # 人工 review 抽样（每模型中位数 + p75 长样本）
oss-loader probe --date YYYYMMDD [--sample N]  # 脚手架探查（已知分布 + 未知模板头部；LLM 辅助更新 SCAFFOLDS，见 skills/scaffold-probe）
oss-loader status [--date]              # 各日期管道状态
oss-loader archive --date YYYYMMDD      # 原始快照按日 tar（不压缩）
oss-loader daemon                       # 常驻调度（下载轮询 30min + 每日合并 + rsync；env 见下）
```

- 测速脚本：`scripts/speed_test_oss.py`（单连接 + 并发真实读 body，选部署机器用；凭据 TOS_AK/SK 或 ~/.oss_loader/config）。

- 数据源：bucket `prod-chat-api-log`（外网端点 `tos-cn-shanghai.volces.com`；内网跨地域不可达，已放弃）。对象路径 `maas-api-llm/chat-api-log/<YYYYMMDD>/<user_id>/<trace_id>.json`。
- 每个对象 = 一次 API 调用的完整日志：`request_param.messages`（完整累积上下文）+ `respose_content`（**四种形态**：OpenAI 流式 chunks / OpenAI 完整 dict / Anthropic SSE 流 / Anthropic 非流式 message dict）+ 顶层 `model`/`code`/`trace_id`。
- 核心模块：`oss_loader/merge.py`（parse_snapshot 四格式重建 / SessionBuilder 严格包含聚类+等长去重+内存释放 / merge_session 位置对齐+model 全覆盖 / to_unisound_record 双锚轮）、`oss_loader/scaffold.py`（SCAFFOLDS 名表 + extract_system_prompt + probe）。
- 关键机制（实测）：快照 k 的输出 = 重建(k)，出现在快照 k+1 的 messages 追加位置；user_id 目录≠单会话（前缀聚类）；OpenClaw 心跳消息原地更新（比较时归一化时间戳）；reasoning 字段随模型（reasoning_content vs reasoning）且**回灌剥离**（只在产生它的快照里，逐快照提取）；tool 结果后 user 插话用**双锚轮**（User+Tool+Assistant）保留；Anthropic user[tool_result] 拆分进 Tool 字段（F1）；system_prompt 从 messages fallback 到 request_param.system（跳过 x-anthropic-billing-header 注入，N6）；scaffold 检测（system prompt 头部 600 字符）。
- **输出格式 v260807**（data_format_unisound.txt 更新）：`domain` = scaffold 或 tools 非空 → `GeneralAgent`，否则按轮数 `单轮`/`多轮`；`Chosen` = **字典** `{effort: 答案键}`（effort 空用 `default`，答案键=`Model@effort`/`Model@default` 且必须在 dialog[-1] 出现）；`Rejected` = 答案键字符串；`task_describe` = `<最后轮模型>-api_log`（英文 query 加 `-en`）。
- 运行时目录（download/merged/samples/archive/work/）已 gitignore；sync 单实例锁（work/sync.lock）+ 生产 merged 原子备份（.bak）；sync 跨 user 组并行（`--workers`=进程池大小），worker 写分片（work/parts/）主进程按序合并——内存有界 + 输出确定性；**TaskLock**（work/task_lock/，daemon 各任务防重入：原子 O_EXCL 锁文件 + 超时过期抢占，PV 上 flock 不可靠的替代）。

### oss_loader 配置（`~/.oss_loader/config`，0600；env 覆盖）

模板（`oss-loader config --ak ... --sk ...` 可生成，或手写）：

```json
{
  "endpoint": "tos-cn-shanghai.volces.com",
  "region": "cn-shanghai",
  "bucket": "prod-chat-api-log",
  "ak": "...",
  "sk": "...",
  "download_dir": "./download",
  "merged_dir": "./merged",
  "archive_dir": "./archive",
  "samples_dir": "./samples",
  "work_dir": "./work",
  "scaffold_llm_baseurl": "http://<llm-host>/v1",
  "scaffold_llm_model": "<model>",
  "scaffold_llm_api_key": "<key>",
  "download_bwlimit_day_kbps": 102400,
  "download_bwlimit_night_kbps": 102400
}
```

- 文件位于 `~/.oss_loader/`（**非项目路径**，镜像打包天然不含凭据）；目录字段可省略用默认（`./download` 等，相对 cwd）。
- **env 覆盖优先级高于文件**：`TOS_ENDPOINT/TOS_REGION/TOS_BUCKET/TOS_AK/TOS_SK` + `SCAFFOLD_LLM_ENDPOINT/SCAFFOLD_LLM_MODEL_ID/SCAFFOLD_LLM_API_KEY` + `OSS_DOWNLOAD_BWLIMIT_DAY/OSS_DOWNLOAD_BWLIMIT_NIGHT`（KB/s）。
- **scaffold 发现用独立 LLM**（`SCAFFOLD_LLM_*`），与主 pipeline 的 LLM（`LLM_ENDPOINT/LLM_MODEL_ID/LLM_API_KEY`，round-feedback 等用）**分离**，两者模型可不同。
- **TOS 下载限速**（KB/s，daemon 按北京时段取 day/night，0=不限；CLI `--bwlimit-kbps` 手工覆盖）：默认 102400（≈100MB/s 上限，部署环境按需调小）。
- 容器部署时挂载：`-v $HOME/.oss_loader:/root/.oss_loader`（或全部用 env 注入）。

# oss_loader 运行视角（本地调试 / 本地服务 / 容器部署）

## 本地调试运行（日常开发）

```bash
# 环境：仓库内 .venv（uv 管理，见上方运行环境）
./.venv/bin/python -m oss_loader.cli status                 # 各日期管道状态
./.venv/bin/python -m oss_loader.cli sync --date 20260804   # 增量/幂等（对象数未变则跳过）
./.venv/bin/python -m oss_loader.cli sync --date 20260804 --force  # 全量重建（~7 分钟）
./.venv/bin/python -m oss_loader.cli sync --date YYYYMMDD --max-keys 1500  # debug 模式（写 .debug.jsonl，不碰生产）
./.venv/bin/python -m oss_loader.cli sample --date 20260804 # 重跑抽样（会清理旧样本）
./.venv/bin/python -m oss_loader.cli probe --date 20260804  # 脚手架探查
./.venv/bin/python scripts/speed_test_oss.py --objects 30 --concurrency 16  # 选部署机测速
./.venv/bin/pytest tests/test_oss_loader*.py -q             # oss_loader 单测
```

## 本地服务部署（常驻调度，目标集群到位前）

```bash
# 常驻 daemon：下载轮询 30min（北京时区）+ 每日 01:30 完整合并（昨日+归档）+ 可选 13:30 半程
./.venv/bin/python -m oss_loader.cli daemon [--download-interval-min 30] [--merge-half]
# env 可覆盖：OSS_MERGE_FULL_TIME / OSS_MERGE_HALF / OSS_RSYNC_TARGET（未配则跳过同步）
#            OSS_RSYNC_BWLIMIT_DAY=3125（25Mbps）/ OSS_RSYNC_BWLIMIT_NIGHT=12800（100Mbps，KB/s）
# 任务互斥：TaskLock（work/task_lock/）——轮询触发时任务已在跑则跳过，绝不重复下载
# 守护：可用 nohup / 自有 supervisord 实例（deploy/supervisord.conf 参考）；本机无 systemd
```

## 容器部署（正式形态）

```bash
# 构建（apt/pip 已走火山内网源，本机 docker 可用）
IMAGE=oss-pipeline:latest ./scripts/build_image.sh          # 或 docker build -f deploy/Dockerfile -t oss-pipeline:latest .
# 运行（ENTRYPOINT=supervisord，镜像内守护 daemon；数据目录挂卷，凭据 env 注入）
docker run -d --name oss-pipeline \
  -v $PWD/download:/app/download -v $PWD/merged:/app/merged \
  -v $PWD/archive:/app/archive -v $PWD/work:/app/work \
  -e TOS_AK=... -e TOS_SK=... \
  -e OSS_RSYNC_TARGET=user@host:path \
  oss-pipeline:latest
# 正式编排（待部署环境）：k8s Deployment（常驻）/ CronJob（定时任务，每任务容器直接跑 oss-loader）
# 详见 docs/phase_august/deployment-design.md（含带宽实测待办、续接清单）
```

# 架构概览

面向 agent 对话数据的清洗工具：导入 → 去重 → LLM 评分 → 筛选导出 → 下游格式转换。

## 主数据流（两条链路）

1. **普通 JSONL 流程**：`JSONLImporter` 导入 DuckDB → `session-merge` 去掉重复会话快照 → `round-feedback` 生成双层判定 → `filter` 导出 `openai_round_feedback`。
2. **增量 pipeline**（`pipeline/service.py` 的 `PipelineService`）：扫描 `source_dir` 下新增 tar 包 → 递归解压 → 导入 → session merge → round feedback → 筛选导出 → Unisound 转换。配置在 `configs/*.pipeline.toml`（`PipelineConfig`，路径相对 config 文件所在目录解析）。单次运行状态写入 DuckDB 的 pipeline 表，日志写入 `log_dir`，fcntl 文件锁保证并发下只跑一个（`BlockingIOError` → 标记 skipped）。

## Route B 设计约束（重要）

samples 运行时改为**结构化字段驱动**：`normalized_messages_json` / `normalized_tools_json` / `normalized_user_turns_json` / `source_metadata_json` 是主运行时输入；`raw_json` 只作审计溯源，**不要**再引入 raw_json 运行时回放，也不提供 raw_json 导出。导出格式**只有** `openai_round_feedback`（schema `openai_round_feedback_v2`），实现见 `exporters/unified_exporter.py` 的 `UnifiedExporter`，CLI 和 Web 共用。

## 核心模块职责

- `models/sample.py` — 导入期格式归一化的唯一入口 `extract_import_fields_from_payload`：把 OpenAI / Anthropic / UniRouter（`request.bodyJson.messages`）/ u2claw 载荷统一成 OpenAI 兼容 messages，并计算 sample_uid（sha256）、num_turns、empty_response、has_error 等导入期字段。`Sample` 是 Pydantic 模型。
- `importers/jsonl_importer.py` — 并行导入（ProcessPoolExecutor + spawn 上下文），chunk 解析与 DB 写入分离；`_build_insert_row_from_payload` 直接调 `extract_import_fields_from_payload`，不再构造 Sample 对象。
- `importers/u2claw_response.py` — u2claw 的 `response` 字段是流式 chunk 列表，此模块负责重建最终 assistant 消息（聚合 content / reasoning_content / tool_calls，按 index 合并），并提取 finish_reason 与 usage。
- `storage/duckdb_store.py` — `DuckDBStore`，所有 SQL 都在这里。表：`samples`、`assistant_response_judgments`、`user_episode_judgments` + pipeline 状态表。含 schema 迁移逻辑（`_ensure_samples_table` 按列名回填旧表），改表结构时注意。
- `processors/round_feedback.py` — `TurnContextBuilder` 从 messages 切分出两类上下文：**response context**（assistant 回复单元）与 **episode context**（用户回合段），分别走两个 LLM judge（`ResponseProgressJudge` / `UserSatisfiedJudge`）。这是"双层判定"的语义来源。`RoundFeedbackProcessor` 负责批量消费。
- `session_merge.py` — 按用户 turn 前缀 hash 分组，选代表样本，其余标记 `merged`；运行在 round-feedback **之前**（round-feedback 会检查未 merge 样本并提示）。
- `llm/async_client.py` — httpx 异步客户端，OpenAI 兼容 `/chat/completions`。**注意：固定发送 `chat_template_kwargs={"enable_thinking": False}`**（为 Qwen/vLLM 关闭思考模式），改动需谨慎。
- `web/` — Streamlit 应用，`app.py` 里 query_params 是唯一路由源（`web/state/router.py`），页面在 `web/views/`，数据访问在 `web/services/`，DB 路径可在侧边栏运行时切换。
- `scripts/unisound_export.py` — openai_round_feedback → Unisound 格式的离线转换（`convert` / `validate-input` / `validate-output`），pipeline 直接 import 其函数复用。

## 处理状态机

round-feedback 是 claim/process 模型：`samples.processing_status` 为 `pending` → `processing` → `completed` / `failed`。`claim_unprocessed_samples` 领取批次，`reclaim_stale_processing_samples` 回收卡住超过 2 小时的样本（heartbeat 防误回收）。排查"卡住/漏跑"先看这两个。

## u2claw 输入格式

u2claw 有两类结构，导入时都要兼容：

- **Structure A**：`messages` 是普通 list，`response` 字段是流式 chunk（重建 assistant 终消息，见 `_append_u2claw_final_assistant` 的文本前缀/tool-call-id 去重）。
- **Structure B**：`messages` 是 dict 包装，内含嵌套 `messages` 与 `tools`。

回归验证：`tests/data/u2claw/` 有 12 个真实样本 fixture + `manifest.json`（结构/类别标注），对应 `tests/test_u2claw_import.py` 与 `configs/u2claw_verify.pipeline.toml`。改动导入逻辑时跑这些测试。

## 关键约定与坑

- **I/O 路径白名单**：`jsonl_importer` 与 `unified_exporter` 校验输入/输出路径必须在 cwd 下的 `data/` 或 `.` 内（`ALLOWED_IO_DIRS`），否则抛 ValueError。pipeline 内部路径不受此限。
- 导出时按 `expected_*_judgment_count` 校验判定完整性，缺判定的 response/episode 会导出 `llm_error: true` 或 None 值。
- 共享 CPU 预算函数 `_shared_cpu_budget`（70% 核数、带上限）在 cli.py 与 pipeline/config.py 中重复实现，改 worker 默认值时注意两处。
- 设计/实现文档在 `docs/superpowers/specs/` 与 `docs/superpowers/plans/`；格式口径见 `docs/export-format.md`、`docs/adopt_u2claw_data_format.md`。
