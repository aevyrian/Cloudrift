# FFmpeg 对应源码与构建记录

新 Linux amd64 镜像使用 [Debian Bookworm FFmpeg 7:5.1.9-0+deb12u1](https://packages.debian.org/source/bookworm/ffmpeg)。[锁定清单](../../tools/ffmpeg/debian-lock.json) 逐个记录命令行工具及八个 libav 配套包的二进制 SHA-256，也记录同版本的签名 .dsc、上游源码归档和签名文件、Debian 打包与补丁归档，以及 [Debian amd64 buildinfo](https://buildinfos.debian.net/buildinfo-pool/f/ffmpeg/ffmpeg_5.1.9-0+deb12u1_amd64.buildinfo) 的 SHA-256。buildinfo 给出二进制摘要和构建环境、依赖的精确版本；Debian 打包归档内的 `debian/rules`、`debian/control` 和补丁记录配置、脚本及依赖来源。它们是同一构建的可复核资料，不等于已实测逐字节重建。

- `python tools/debian_ffmpeg.py fetch-source <空目录>` 从 Debian 审核发布池或固定快照获取资料，并核对清单、.dsc 和 buildinfo 的对应关系。用 `check-source` 不联网复核同一目录。
- `python tools/debian_ffmpeg.py fetch-runtime <空目录>` 下载并校验固定的 amd64 运行包。用 `check-runtime` 不联网复核。Docker 从签名的 APT 快照解析其余动态依赖，保留 Debian 软件包自带许可文件，并记录镜像最终的软件包版本。
- 上述固定包可用于构建验证。完整公开镜像的依赖来源和分发材料尚未闭合，`python tools/verify_ffmpeg_source.py --runtime debian` 因此非零退出，CI 只构建和检查，不导出该公共安装镜像。软件 x264/AAC 构建冒烟测试与硬件编码器存在性检查不能代替 Intel 设备实测。
- 此前现网使用 [BtbN FFmpeg-Builds](https://github.com/BtbN/FFmpeg-Builds) 下载包，旧 [二进制清单](../../tools/ffmpeg/source-manifest.json) 和 [历史校验命令](../../tools/verify_ffmpeg_source.py) 仍保留。BtbN 对应完整源码未核验；不得拿 Debian 源码为 BtbN 包开闸。此次只修改后续新构建，不更换飞牛现网。
