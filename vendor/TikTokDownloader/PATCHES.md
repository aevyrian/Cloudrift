# 下载核心来源与修改

下载核心源自 [JoeanAmier/TikTokDownloader](https://github.com/JoeanAmier/TikTokDownloader) 固定提交 [`473c90ff70c663cfb69310fff2b8d5192f200661`](https://github.com/JoeanAmier/TikTokDownloader/tree/473c90ff70c663cfb69310fff2b8d5192f200661)。该副本随 Cloudrift 分发，并非未经修改的上游快照；原作者署名与 [GPL-3.0 许可](license) 保留。再分发时请同时保留适用的许可、来源和修改说明；其他依赖见根目录 [第三方说明](../../THIRD_PARTY_NOTICES.md)。

## 相对固定来源的源码变更

`src/` 仍有 124 个文件，没有新增或删除。工作树相对本分支 HEAD 修改 29 个源码文件。加上原先已偏离固定来源、而本轮未再修改的 `application/main_server.py`、`application/main_terminal.py`、`interface/account.py`，按既有清单合并为 32 个相对上游变更文件。本地未保存上游 Git 对象，固定来源的统计沿用原清单加本地 Git 差异。

波次 2B 修改以下 22 个 `src/` 文件：

| 文件 | 函数与变更 |
| --- | --- |
| `application/TikTokDownloader.py` | `__init__`、`__aenter__`、`__aexit__`、`check_settings`、`check_update`、`close` 接入嵌入配置、内存凭据、网关和日志，跳过 CLI 迁移与更新检查，嵌入引导周期任务由同一事件循环管理。 |
| `config/settings.py` | `read`、`__create`、`__check`、`update`、`without_secrets` 在嵌入模式统一留空凭据字段。 |
| `config/parameter.py` | `__init__`、`__check_proxy`、`set_proxy`、`close_client` 不创建裸客户端；`update_params`、`__get_tt_wid_params`、`__get_token_params` 经引导网关；`set_headers_cookie`、`set_download_headers`、`get_settings_data` 分离请求头和磁盘设置。 |
| `interface/template.py` | `API.__init__`、`set_temp_cookie`、`request_data_get/post` 及其代理变体经元数据网关，不追 3xx；请求及响应日志不含查询参数、正文或头。 |
| `interface/{comment,detail,detail_tiktok,hot,search,user}.py` | `check_response` 等解析失败路径不再记录整份平台正文。 |
| `link/{extractor,requester}.py` | `run`、`get_html_data` 与 `request_url*` 在嵌入模式拒绝自由文本和直连分支。 |
| `extract/extractor.py` | `__request_video_size`、`generate_original_quality_url` 限量探测，不持久化 CDN 签名落点；解析错误不记录响应对象。 |
| `downloader/download.py` | `request_file`、`__head_file`、`download_file`、`__adapter_headers` 经媒体网关并保留续传、限流和刷新判断；嵌入模式禁用 `run_live` 的 FFmpeg 裸出站。 |
| `module/tiktok_unofficial.py` | `request_data_get` 禁止嵌入模式访问第三方；`check_response` 不再记录响应正文。 |
| `manager/database.py`、`storage/manager.py` | `Database.__init__/compatible` 接收明确数据根；`RecordManager.run` 禁止嵌入模式移动父级 Data 目录。 |
| `record/{base,logger}.py`、`tools/console.py` | `BaseLogger`、`LoggerManager`、`ColorfulConsole` 支持脱敏回调，日志记录剥离异常栈、Rich 入口不输出 locals。 |
| `tools/{capture,session}.py` | 请求错误只记录异常类型；`request_params` 支持引导网关，`stream_media` 对丢失 Range 的终点进行一次有界的重新探测或续传。 |

同波次已有 7 个签名文件的许可标注变更，位于 `src/encrypt/{aBogus,douyin_params,sm3,tiktok_params,tiktok_sign,websign,xBogus}.py`。已移除未使用的 `static/js/` 文件 `X-Bogus.js`、`a_bogus.js`、`environment.js`、`runtime_bundler_34.js`、`sdk-glue.js`、`tiktok-web-params.js`、`webmssdk.es5.js`。

### 7×24 稳定性与防爆盘

| 文件 | 修改与原因 |
| --- | --- |
| `downloader/download.py` | 由嵌入调用方注入磁盘检查与写入错误映射，空间不足直接上抛并保留分片。完整长度核验后对原写入 FD 执行 `fsync`，成功才交给不覆盖发布。受控续传只采纳已同步的前缀，并核对强 ETag、媒体地址与总长度。不保存签名 URL 原文。 |
| `application/TikTokDownloader.py` | `service_mode=True` 停机不遍历清扫媒体空目录，避免拖延停机或删除用户目录。独立 CLI 保留原清扫行为。 |
| `record/logger.py` | 以固定文件名和按路径共享的轮转 handler 限制日志体积，单份 10 MiB，保留 5 份轮转。引用计数和关闭保护避免更换设置时重复写日志或意外重开已关闭文件，并沿用脱敏处理。 |

## 嵌入边界与代理矩阵

| 路径 | 代理与凭据 |
| --- | --- |
| Cloudrift 主下载 | 默认直连，或使用网关验证的 SOCKS5 地址。网关在本地验证并钉住目标 IP，不接受 HTTP(S) 代理、SOCKS5h 或未经授权的局域代理。请求级参数不能覆盖网关代理。 |
| 分享链、引导、媒体 | 使用同一出站策略，不携带 Cookie 或 Authorization。原画探测只读响应头。Wave 1 把 Range 连同其他头一起移除时，只对已校验的终点补一次有界 GET。 |
| 元数据 | 仅登记端点并显式启用 Cookie。不追跳转。匿名用户查询只携带新申请的访客 ttwid，不继承下载会话。 |
| 评论附件 | 不继承下载代理或 Cookie，仍仅允许 douyinpic.com，逐跳钉住公网 IP。 |
| TikTok / FFmpeg 直播 | Cloudrift 嵌入模式未开放这些网络用途，历史 TikTok 凭据只保留内存。 |
| 独立 CLI | 不注入 Cloudrift 网关或凭据时继续使用上游配置与代理路径，保留原有周期更新。 |

2B 的离线验收覆盖 `test_download_egress`、`test_core_secret_injection`、`test_redaction_sinks`，并回归 `test_download_flow`、`test_download_skip`、`test_live_photo`、`test_comment_assets`、`test_core_count`、`test_original_video_url`。

本地保留的上游 README 原文引用了未包含在本源码包中的文档图片。可在上游固定提交阅读 [中文 README](https://github.com/JoeanAmier/TikTokDownloader/blob/473c90ff70c663cfb69310fff2b8d5192f200661/README.md) 或 [英文 README](https://github.com/JoeanAmier/TikTokDownloader/blob/473c90ff70c663cfb69310fff2b8d5192f200661/README_EN.md)。
