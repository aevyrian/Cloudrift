# Cloudrift · 抖音收藏库

[English](README.md) · 简体中文

**自托管的抖音媒体库。** 下载单个作品或博主作品，自主选择追更的博主，在自己的媒体库里播放已保存的视频、图集和实况。

[快速开始](#快速开始) · [安装 Sender](#安装-sender) · [版本树](docs/VERSIONS.md#简体中文)

## 核心能力

- **保存和播放媒体。** 搜索和收藏作品，连续刷视频，按实际可用情况播放原文件或兼容副本。
- **自主追更。** 按设定周期或手动检查博主更新。仅下载一次不会开启订阅。
- **管理下载队列。** 查看进度，从回执直达对应任务，暂停、继续或重试。删除任务记录不会删除已保存的媒体。
- **本地存档。** 可用配套脚本记录浏览历史。按需保存选定作品的评论和回复，并将已存快照导出为 JSON、CSV 或 ZIP。
- **复用已有媒体。** 以只读方式接入旧媒体目录，不搬动或重命名文件。

真实下载受抖音访问状态、作品权限和平台变化影响。已保存的评论是本地快照，不是线上实时镜像。

## 界面截图

截图来自使用合成演示数据的 CR-4 网页预览，不展示真实抖音账号，也不是 Apple 原生应用。

**桌面视频库 · 浅色主题 · 1440 px**

![Cloudrift 浅色桌面视频库](docs/screenshots/cr4-desktop-library.png)

**手机订阅页 · 深色主题 · 390 px**

![Cloudrift 深色手机订阅页](docs/screenshots/cr4-mobile-subscriptions.png)

## 快速开始

从新检出的仓库或解压后的源码根目录执行命令。两种方式都在启动后打开 `http://localhost:8090`，首次进入时创建管理员密钥。如需下载且需要抖音登录，请先在设置中配置你自己的抖音会话，再到 **任务 → 下载队列** 粘贴分享链接。下载完成的作品可在视频库观看。

### Docker Compose

使用带 Compose v2 的 Docker 和 Linux amd64 运行环境。首次无缓存构建需要联网获取基础镜像和依赖。请从当前源码构建，历史 v1.3.6 镜像不包含 CR-4 预览。

```sh
test -e .env || cp .env.example .env
docker compose up -d --build
docker compose ps
```

Compose 默认仅监听回环地址，应用数据放在 `./data`，下载媒体放在 `./media`。启动完成后，执行 `curl --fail --silent --show-error http://localhost:8090/health`，返回的 JSON 中 `status` 应为 `ok`。用 `docker compose down` 停止，不删除数据。升级前备份配置和数据，保留原有挂载，并阅读[迁移说明](docs/migration.md)。

### 本地运行，不使用 Docker

使用 Linux shell，准备 Python 3.12、Node.js 24（含 npm），并将媒体处理所需的 FFmpeg 和 ffprobe 放到 `PATH` 上。首次安装依赖需要联网。先构建前端，再由服务端提供当前界面。

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
npm ci --prefix frontend
npm run build --prefix frontend
APP_DATA=./data APP_MEDIA=./media python -m uvicorn app.main:make_app --factory --host localhost --port 8090 --no-access-log --no-proxy-headers
```

不同实例使用不同数据目录。本地服务按 Ctrl+C 停止，仅供本机使用时保持回环监听。远程访问请使用可信的 HTTPS 反向代理，不要暴露未初始化的实例。

## 安装 Sender

1. 安装可信的用户脚本管理器，例如脚本猫。在 Cloudrift 打开 **设置 → 安全与浏览器助手 → 安装或更新浏览器助手**，打开你自己实例提供的安装脚本。源码见 [`userscripts/douyin-send.user.js`](userscripts/douyin-send.user.js)。
2. 在同一设置组签发独立的 **Sender 令牌**。到助手的连接设置中填写网站源地址（协议、主机及必要的端口，不带路径）和新令牌。不要用管理员密钥代替 Sender 令牌。
3. 只授权连接到你信任的实例。不要在源码、截图或问题反馈中放入密钥或会话 Cookie。如果 Sender 令牌泄露，在设置中撤销或轮换后重新配对。
4. 打开抖音作品页或博主页，用 Sender 提交一次性下载，或主动开启追更。

**设置 → 关于**显示本站提供的 Sender 版本。浏览器实际安装的版本请在脚本管理器中查看。

## 架构

| 组件 | 职责 |
| --- | --- |
| [`frontend/`](frontend/) | React 和 Vite 网页界面，构建产物由后端提供。 |
| [`app/`](app/) | FastAPI 服务、下载与订阅任务、本地 SQLite 状态及媒体传输。 |
| [`userscripts/`](userscripts/) | 可选的 Sender 助手，将抖音页面操作连接到自己的实例。 |
| [`vendor/TikTokDownloader/`](vendor/TikTokDownloader/) | 随库提供的上游下载核心及本项目适配，无需另外检出。 |

Cloudrift 是独立的 GPL-3.0 项目。参见[许可证](LICENSE)、[第三方说明](THIRD_PARTY_NOTICES.md)、[打包说明](tools/README.md)和[更新记录](CHANGELOG.md)。
