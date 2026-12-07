# 短剧双盘去重、存量迁移与增量追更自动化系统

面向**公开仓库（Public）**设计的短剧自动化运维与同步工程：由 GitHub Actions 作为定时遥控器通过 SSH 触发 ARM64 VPS 上的独立后台任务，直接调用本地 OpenList HTTP API 与短剧源站接口，完成双盘联合去重、TG 防封号配额控制、三层优先级追更/迁移/补新、每日按日期归档提交以及 HTML 卡片战报邮件通知。

---

## 一、核心架构与业务规则

### 1. 公开仓库安全规范（强制）
- **零硬编码敏感信息**：源码、工作流与日志模板中绝不包含任何密码、Token、暗号（`SOURCE_APP_SECRET`）、邮箱授权码、VPS IP、SSH 用户、个人目录路径或接口域名。
- **全环境变量驱动**：所有运行配置与凭证均通过 VPS 本地的 `.env` 文件注入，GitHub Actions 仅通过仓库 `Secrets` 传递 SSH 连接参数。
- **严格 `.gitignore`**：自动忽略 `.env`、所有 `*.json` 状态账本（`manifest.json`、`daily_quota.json`、`api_profile.json`、`status.json`）、临时下载缓存目录、锁文件（`*.lock`、`*.pid`）与本地运行日志。
- **日志与外发脱敏**：日志器、每日归档生成器与邮件模块均内置自动脱敏过滤器，防止异常堆栈意外泄露密钥。

### 2. 双盘联合盘点与去重总账
每次运行同时扫描 OpenList 下的两个目录：
- **目标归档目录（新家）**：`OPENLIST_TARGET_DIR`（如 `/Teldrive[短剧]`，底层 TG 网盘）
- **存量待迁移目录（老家）**：`OPENLIST_LEGACY_DIR`（如 `/Person/duanju`，底层 OneDrive）

系统自动剥离文件夹名末尾的 `[连载中]`、`[已完结]`、`【更新中】` 等状态后缀，**统一全角/半角标点与多余空格**生成标准化比对键，合并生成本地总清单 `state/manifest.json`（始终保持一级剧集文件夹结构，不按分类拆多层子目录）。
- **判重铁律**：只要某部剧出现在新家或老家**任意一侧**，即视为已拥有，第三优先级新剧补齐阶段**严禁重复下载**。
- **统一存盘命名规范**：
  - 剧集文件夹严格命名为 `<正式剧名> [连载中]` 或 `<正式剧名> [已完结]`；当源站状态变为完结时，自动将原有 `[连载中]` 文件夹重命名为 `[已完结]`。
  - 视频文件严格统一为三位前导零编号：`第001集.mp4`、`第002集.mp4` ... `第099集.mp4`、`第100集.mp4`。
  - 每部剧文件夹内自动配套封面 `poster.jpg`（已存在不重复下载）与卡片式 `README.md`（顶部封面图、Markdown 表格记录连载状态/总集数/评分/分类标签/更新时间、底部剧情简介；每次追更后同步刷新）。
  - 迁移 OneDrive 老存货时优先按标准化剧名反查源站补全正式剧名、状态、封面与简介；若源站已下架查不到，则保留原剧名并默认标记 `[已完结]` 正常搬运，不阻断流程。

### 3. TG 网盘防封号红线（全天共享总闸门）
所有向目标归档盘写入的操作（连载追更、OneDrive 存量搬运、新剧入库）全天共享同一个持久化的北京时间配额账本（`state/daily_quota.json`）：
- **单日最大写入体积**：`<= DAILY_MAX_GB`（默认 `15 GB`）
- **单日最大写入视频数**：`<= DAILY_MAX_FILES`（默认 `80 集`）
- **写入并发与节奏**：默认 `1` 线程串行（上限允许 `1~2`），每写入 1 个文件随机停顿 `2~4` 秒。
- **写入前预判 & 限流熔断**：
  - 每次下载/写入前预判是否超出 `15 GB / 80 集` 上限，即将超出即安全收工；
  - 遇到 `420`、`429`、`FLOOD_WAIT` 或连续上传失败达阈值（默认 `3` 次），立即熔断退出并发送告警邮件，绝不高频重试。

### 4. 三层任务执行优先级
1. **第一优先级：连载剧追更与顺带合拢**
   - 对比 `manifest.json` 与源站接口，定位本地已有但源站有新集数的连载剧；
   - 若该剧旧集数仍留在 OneDrive，**优先将旧集数搬运合并至 TG 目标目录**并校验清理 OneDrive 原文件；
   - 再从源站串行低速下载缺失新集（每集间隔 `2~5` 秒），上传校验后立即删除本地临时文件。
2. **第二优先级：消化 OneDrive 老存货**
   - 若今日配额尚有余量，按序将 OneDrive 存量短剧逐集搬运至 TG 目标目录，校验无误后清理 OneDrive 源文件与空文件夹；
   - 若目标盘已存在同集且大小一致，直接校验并清理 OneDrive 冗余副本（不消耗 TG 写入配额）。
3. **第三优先级：按今日剩余额度下载新剧**
   - **仅当第一、第二优先级全部完成且今日配额仍有余量时**触发；
   - 从源站筛选不在 `manifest.json` 中的新剧（单日候选上限 `DAILY_NEW_DRAMAS_MAX=10`），仅下载今日剩余 GB 与集数配额装得下的集数。

### 5. VPS 本地磁盘安全保护与快速快照
- 本地临时目录严格单集流式下载、传完即删，并受 `LOCAL_CACHE_MAX_GB=30` 及最小磁盘余量双重保护，避免撑爆约 `38 GB` 的 VPS 磁盘；
- 任务收工更新 `manifest.json` 时采用内存增量快照，无需再次全量重扫数百个 OneDrive 目录，大幅缩短收尾耗时并降低风控压力。

### 6. 源站 HLS 转封装与封面本地解密
- 播放接口（`POST /api/play`）返回 HLS（`.m3u8`）直连流时，自动调用系统 `ffmpeg` 无损转封装为标准 `.mp4`（`-c copy -movflags +faststart`）后再上传；
- 当源站封面代理返回拦截时，自动回退直连下载加密封面并在本地完成 `AES-128-CBC` 解密，还原有效 `poster.jpg` 后写入网盘。

### 7. 防 SSH 断线与防重入机制
- `scripts/run_detached.sh` 使用 `setsid nohup ...` 脱离 SSH 会话运行，Python 进程主动忽略 `SIGHUP`；
- 内核级非阻塞文件锁 `fcntl.flock`（`run/sync.lock`）+ 当日账本状态防重复拉起；
- GitHub Actions 触发后即使遇到 SSH 网络抖动或断线，**不会中止 VPS 后台任务，也不会拉起第二个同日任务**；VPS 完成任务后会独立发送战报邮件并提交推送每日归档日志。

---

## 二、目录结构

```text
.
├── .env.example                    # 环境变量配置模板（公开安全）
├── .gitignore                      # 严格忽略 .env / *.json / 临时目录 / 锁 / 本地日志
├── .github/
│   └── workflows/
│       └── daily_sync.yml          # GitHub Actions 定时触发与手动调度工作流
├── README.md                       # 项目说明与部署手册
├── requirements.txt                # Python 依赖
├── main.py                         # 主程序与 CLI 入口
├── scripts/
│   └── run_detached.sh             # VPS 脱离 SSH 会话启动与状态查询脚本
├── drama_sync/
│   ├── config.py                   # 环境变量加载与校验
│   ├── logger.py                   # 北京时间自动脱敏日志
│   ├── lock.py                     # flock 文件锁与状态快照
│   ├── utils.py                    # 剧名清洗、集数解析、磁盘与时间工具
│   ├── openlist_client.py          # OpenList HTTP API 客户端（支持 420/429 熔断）
│   ├── source_api.py               # 短剧源站客户端（UA 注入、ffmpeg HLS 转 MP4 与封面 AES 解密）
│   ├── inventory.py                # 双盘联合盘点与 manifest.json 生成
│   ├── quota.py                    # 按北京时间持久化的 daily_quota.json 配额账本
│   ├── sync_engine.py              # 三级同步调度引擎（含收工内存增量快照）
│   ├── history_logger.py           # 每日归档 history/YYYY-MM-DD.md 与 Git 保活推送
│   └── mailer.py                   # 北京时间 HTML 卡片战报邮件模块
├── history/                        # 每日按日期归档日志目录（自动推送 GitHub 保活）
└── tests/
    └── test_dry_run_e2e.py         # 本地端到端测试（模拟 OpenList 与源站）
```

---

## 三、VPS 部署步骤

> **提示**：若使用第五节的 **GitHub Actions 全托管调度**，下方安装 `git`、`ffmpeg`、创建 `.venv` 依赖环境、初始化 Git 仓库、同步代码及 `.env` 均会在首次触发时自动完成，无需手动上 VPS 部署；以下仅用于纯手动本地运行场景。

### 1. 安装系统依赖、克隆仓库并初始化 Python 环境
```bash
sudo apt-get update && sudo apt-get install -y git ffmpeg python3-venv
git clone <你的公开仓库地址> drama-sync
cd drama-sync
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
chmod +x scripts/run_detached.sh
```

### 2. 配置 `.env` 环境变量
```bash
cp .env.example .env
nano .env
```
按实际情况填写以下核心变量：
- **OpenList**：`OPENLIST_BASE_URL`、`OPENLIST_TOKEN`（或 `OPENLIST_USERNAME` + `OPENLIST_PASSWORD`）、`OPENLIST_TARGET_DIR`、`OPENLIST_LEGACY_DIR`
- **短剧源站**：`SOURCE_API_BASE`、`SOURCE_APP_SECRET`（脚本会在每次源站 API 与下载请求自动附带 `User-Agent: HGClient/${SOURCE_APP_SECRET}`）
- **配额阈值**：`DAILY_MAX_GB=15`、`DAILY_MAX_FILES=80`、`DAILY_NEW_DRAMAS_MAX=10`、`LOCAL_CACHE_MAX_GB=30`
- **邮件通知**：`SMTP_HOST`、`SMTP_PORT=465`、`SMTP_USE_SSL=true`、`SMTP_USER`、`SMTP_PASS`（QQ 邮箱填授权码）、`SMTP_TO`

### 3. 配置 VPS 本地 Git 推送权限（每日归档保活）
确保 VPS 本地仓库已配置好具备推送权限的 SSH Deploy Key 或 HTTPS Token（保存在系统 Git 凭据存储中，勿写入仓库文件），且设置好提交身份：
```bash
git config user.name "drama-sync-bot"
git config user.email "bot@users.noreply.github.com"
```

---

## 四、验收与常用命令

### 1. 探测源站 `/api/*` 路径与字段结构
```bash
.venv/bin/python3 main.py --probe-api
```
若源站采用非标准路由或需要指定流清晰度/代理策略，可将探测结果或已知参数填入 `.env`（或 GitHub Secrets）中的 `SOURCE_API_CATALOG_PATHS`、`SOURCE_API_DETAIL_PATHS`、`SOURCE_API_PLAY_PATHS`、`SOURCE_API_SEARCH_PATHS`、`SOURCE_STREAM_QUALITY`（默认 `main`）、`SOURCE_USE_PROXY_M3U8`（默认 `false`）、`SOURCE_CATALOG_MAX_PAGES`（默认 `20`，第三优先级新剧不足时会自动按游标按需向后翻页）。

### 2. 执行演习测试（`--dry-run`）
只扫描双盘、查询源站并输出今日三级任务执行计划与预计配额消耗，**不下载视频、不写入网盘、不删源文件、不生成正式归档日志**：
```bash
.venv/bin/python3 main.py --dry-run
```

### 3. 测试邮件发送（`--test-mail`）
单独测试 SMTP HTML 战报发送，或与 `--dry-run` 联用发送真实盘点后的演习战报：
```bash
.venv/bin/python3 main.py --test-mail
# 或联用演习：
.venv/bin/python3 main.py --dry-run --test-mail
```

### 4. 后台脱离 SSH 正式启动与状态查看
```bash
bash scripts/run_detached.sh start
bash scripts/run_detached.sh status
```
`status` 会同时展示当前锁状态、`run/status.json` 进度摘要以及当日运行日志 `logs/sync_YYYY-MM-DD.log` 的最新 25~30 行实时输出。

---

## 五、GitHub Actions 接入方法（支持全量 Secrets 自动同步 `.env`）

工作流 [`.github/workflows/daily_sync.yml`](.github/workflows/daily_sync.yml) 支持**无需登录 VPS 手动建 `.env`**：每次运行前会自动在内存生成 `.env` 并通过加密 SSH 标准输入安全同步至 VPS 的 `VPS_PROJECT_DIR/.env`（权限 `600`，不在日志与命令行参数中暴露明文）；若 VPS 缺少 `git`、`ffmpeg`、仓库代码或 `.venv` 虚拟环境，工作流也会自动安装并初始化。

1. 在仓库页面进入 **Settings → Secrets and variables → Actions → New repository secret**，添加以下 Secrets：
   - **VPS 连接参数**：`VPS_HOST`、`VPS_PORT`（默认 `22`）、`VPS_USER`、`VPS_SSH_KEY`、`VPS_PROJECT_DIR`
   - **OpenList 参数**：`OPENLIST_BASE_URL`、`OPENLIST_TARGET_DIR`（如 `/Teldrive[短剧]`）、`OPENLIST_LEGACY_DIR`（如 `/Person/duanju`）、`OPENLIST_TOKEN`（或改用 `OPENLIST_USERNAME` + `OPENLIST_PASSWORD`）
   - **短剧源站参数**：`SOURCE_API_BASE`、`SOURCE_APP_SECRET`
   - **GitHub 每日归档回推参数（推荐）**：`GH_PUSH_TOKEN`（GitHub PAT，需具备该仓库读写权限，用于 VPS 自动将每日 `history/YYYY-MM-DD.md` 推回本仓库；注意 Secret 名称不能以 `GITHUB_` 开头，请命名为 `GH_PUSH_TOKEN`）
   - **配额与邮件参数（可选或建议配置）**：`DAILY_MAX_GB`（默认 `15`）、`DAILY_MAX_FILES`（默认 `80`）、`SMTP_HOST`、`SMTP_PORT`、`SMTP_USER`、`SMTP_PASS`、`SMTP_TO`
2. 工作流触发方式：
   - **每日定时**：北京时间每日 `03:23` 错峰自动触发，并于 `11:33` 自动兜底检查（若已完成则跳过）；
   - **手动调度**：支持在 GitHub Actions 页面通过 `Run workflow` 手动选择 `sync`、`dry-run`、`test-mail`、`probe-api` 或 `status`。
