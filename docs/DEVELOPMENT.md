# 开发说明

本文面向本镜像仓库的维护者，说明同步流程、配置项与本地自测。安装包使用者请见根目录 README。

本仓库固定同步 `Coolapk-UWP/Coolapk-UWP`（Azure 构建定义 10、产物前缀 `CoolapkUWP`），这些值写死在 `.github/workflows/sync-releases.yml`，无需另行配置。

## 同步流程

工作流每小时调用一次公开的 Azure DevOps REST API，取最近若干个成功构建，按 tag `ado-<buildId>` 做幂等：已有且常规包齐全的 Release 直接跳过，缺失的 asset 会补齐。单次同步的流程为：下载 `MSIX Package` 产物 zip、解压、从 bundle 中解出各架构 appx 与资源包、为每个架构生成常规包、创建 Release 并上传 asset。

Release 的正文只记录提交说明与构建元信息，安装步骤和文件清单统一指向根目录 README，避免每个版本重复写大段说明。

Azure DevOps 不提供向我方仓库推送事件的 webhook，因此采用定时轮询；构建产物 zip 约 195 MiB，Azure DevOps 忽略单文件下载参数，脚本会整包下载后解压，GitHub Actions 的磁盘与时长足以完成。

## 保活

GitHub 会在公开仓库连续 60 天无活动时自动停用定时工作流。工作流自身的运行不算活动，因此仓库用两个文件产生真实的提交痕迹：

| 文件 | 更新方 | 时机 |
| --- | --- | --- |
| `.sync-state.json` | `scripts/keepalive.py` | 有新版本，或距上次打卡超过 `HEARTBEAT_DAYS` 天 |
| `snapshots/LATEST.md`、`snapshots/history/ado-*.md` | `scripts/sync.py` | 发布新版本时，写入该版 asset 清单与 SHA-256 |

工作流的最后一步会提交并推送这些文件。上游频繁发版时每次发版都有提交；长期不发版时每 7 天也有一次打卡提交，从而保证 60 天窗口内始终有活动。原始安装包本体不进入 git——Release 已是持久存储，把二进制塞进仓库会让历史永久膨胀；这里只保留可读清单与校验和。若工作流仍被停用（例如仓库被 fork），手动运行一次即可重新启用。

## 部署仓库

1. 新建一个仓库，把本目录内容推入，保持以下路径：

   ```
   .github/workflows/sync-releases.yml
   scripts/sync.py
   scripts/keepalive.py
   scripts/test_sync.py
   README.md
   docs/DEVELOPMENT.md
   ```

2. 在 **Settings → Actions → General** 勾选 **Read and write permissions**。
3. 在 Actions 页面手动运行工作流，先勾选 `dry_run` 试运行，核对日志中的安装包文件名与产品。
4. 确认无误后正式运行，或等待定时任务。

工作流写死的 Azure 参数：`AZURE_ORG=wherewhere`、`AZURE_PROJECT=6dd98078-6d2b-4e03-b844-789ee64b9685`、`AZURE_DEFINITION_ID=10`、`PRODUCT_FILTER=CoolapkUWP`。手动运行可填 `max_builds`（扫描最近几个构建，默认 10）与 `dry_run`（试运行不发布）。

## 配置项

在 **Settings → Secrets and variables → Actions → Variables** 中配置，均有默认值：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `UPLOAD_CERT` | `true` | 是否单独发布 `.cer` |
| `UPLOAD_SYMBOLS` | `false` | 是否单独上传 `.appxsym`（体积大，一般不需要） |
| `SPLIT_ARCH` | `true` | 按架构拆分：每个架构发一个常规包（含资源、依赖、证书、脚本，首次与更新通用），另加一个全架构 appx。建议开启 |
| `MAKE_INSTALL_KIT` | `true` | 未拆架构时的兜底：是否生成全架构一键安装套件 |
| `MAX_RETRIES` | `3` | asset 上传失败重试次数 |
| `SNAPSHOT_DIR` | `snapshots` | 保活快照清单目录，留空关闭 |
| `SNAPSHOT_KEEP` | `2` | 快照历史保留份数 |
| `HEARTBEAT_DAYS` | `7` | 无新版本时的打卡周期（天），须远小于 60 |

## 本地自测

```bash
GITHUB_REPOSITORY=dummy/repo GITHUB_TOKEN=dummy python3 scripts/test_sync.py
```

测试通过 mock 的 GitHub API 运行，不联网、不需要 Token，覆盖同步与保活的主要流程。
