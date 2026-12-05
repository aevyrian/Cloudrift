# Cloudrift version tree · 版本树

[English](#english) · [简体中文](#简体中文) · [English home](../README.md) · [中文首页](../README.zh-CN.md)

## English

### Public release

[v1.3.6](https://github.com/aevyrian/Cloudrift/releases/tag/v1.3.6) is the first independent public release, with site 1.3.6 and Sender 1.10.2. The release includes an installable source archive, a Linux amd64 Docker archive, the userscript, and checksums. Its release notes document the 1.3.6 tags on Docker Hub and GHCR. Those images predate the 1.4 source line and do not include the CR previews.

### Source lineage

```text
1.3.6 public release
  └─ 1.4.x source line
      └─ 1.4.13 baseline
          └─ CR-1 → CR-2 → CR-3 → CR-4 → CR-5 preview
```

| Source milestone | What changed |
| --- | --- |
| **1.4.13 baseline** | The 1.4 line added browsing history and offline comment archiving. The 1.4.13 base can fetch a known work by ID when the legacy library records a download but the file cannot be located. It retains the legacy records and media. The baseline carried Sender 1.13.12. |
| **CR-1 · download recovery** | Handles HTTP 429 with a cooldown and keeps manual pauses in effect. Retries keep the original work set and skip verified complete media. Malformed IDs remain parse warnings and are not treated as valid download targets. This source revision introduced Sender 1.13.13. |
| **CR-2 · task receipts** | Download, author-check, and retry receipts open the exact task by `task_id`. A paused retry no longer promises an automatic run. |
| **CR-3 · subscriptions and About** | Subscription cards keep their cover proportions and can fall back to a local video frame. Expired signed cover URLs are renewed only for the same verified work and asset. A refresh that cannot join the loaded window keeps the loaded entries and prompts a refresh. Download recovery fills only missing items in the original set. Settings → About distinguishes the site version from the Sender version served by the site. |
| **CR-4 · web preview and docs** | SwiftUI-inspired web preview and bilingual project documentation. This is not a native SwiftUI app and the CR label does not designate a published image or release. |
| **CR-5 · responsive playback preview** | Mobile vertical scroll snap, five navigation tabs, and a three-column cover wall. Desktop adds a wide theater with collapsible details. Downloads are grouped by status. This is a source preview only. |

The CR line builds on site **1.4.13**. Sender **1.13.13** is unchanged from CR-1 through this preview. For source changes outside these milestones, see the [changelog](../CHANGELOG.md).

## 简体中文

### 公开发行

[v1.3.6](https://github.com/aevyrian/Cloudrift/releases/tag/v1.3.6) 是首个独立公开发行版，包含网站 1.3.6 和 Sender 1.10.2。该发行版附有可安装的源码包、Linux amd64 Docker 镜像归档、用户脚本和校验文件。发行说明记录了 Docker Hub 和 GHCR 的 1.3.6 标签。这些镜像早于 1.4 源码线，不含 CR 预览。

### 源码版本树

```text
1.3.6 公开发行
  └─ 1.4.x 源码线
      └─ 1.4.13 基线
          └─ CR-1 → CR-2 → CR-3 → CR-4 → CR-5 预览
```

| 源码节点 | 变化 |
| --- | --- |
| **1.4.13 基线** | 1.4 系列加入浏览历史和离线评论存档。1.4.13 基线能在旧库有下载记录却找不到文件时，按已知作品 ID 补下载，保留旧库记录和媒体。该基线使用 Sender 1.13.12。 |
| **CR-1 · 下载恢复** | 遇到 HTTP 429 时进入冷却，保留手动暂停状态。补跑沿用原批次，只补仍需处理的作品，跳过核验完整的媒体。畸形 ID 保留为解析告警，不作为有效下载目标。本次源码修订引入 Sender 1.13.13。 |
| **CR-2 · 任务回执** | 下载、检查博主更新和重试的回执按 `task_id` 直达对应任务。暂停时不再承诺会自动补跑。 |
| **CR-3 · 订阅与关于** | 订阅卡片保持封面比例，可用本地视频帧补封面。短效封面链接到期后只为同一已验证作品和资源续签。刷新结果无法与已翻页窗口衔接时，保留已加载条目并提示刷新。下载恢复仅补原批次的缺项。设置 → 关于区分网站版本和本站提供的 Sender 版本。 |
| **CR-4 · 网页预览与文档** | 受 SwiftUI 启发的网页预览和双语项目文档，不是 SwiftUI 原生应用。CR 编号不代表已有公开镜像或发行版。 |
| **CR-5 · 双端播放预览** | 手机原生吸附切条、五栏导航、三列封面墙，桌面宽剧场配可折叠详情，下载按状态分段。仅为源码预览。 |

CR 系列以网站 **1.4.13** 为基础。Sender **1.13.13** 从 CR-1 到本次预览保持不变。其余源码变化见[更新记录](../CHANGELOG.md)。
