# FFmpeg 对应源码

镜像使用 [BtbN FFmpeg-Builds](https://github.com/BtbN/FFmpeg-Builds) 的 GPL 构建。固定二进制压缩包的名称、地址和 SHA256 见 [source-manifest.json](../../tools/ffmpeg/source-manifest.json)，与 [prepare_ffmpeg.py](../../tools/prepare_ffmpeg.py) 一致。

供应方的构建定义和 FFmpeg 仓库是追溯线索，不等同于已经核验的完整对应源码。当前状态为 `pending_verified_source_bundle`，没有记录未经核验的源码摘要。分发镜像前应归档并核验此二进制对应的 FFmpeg 源码、随附组件、补丁与构建脚本，再记录源码包文件名和 SHA256，最后运行 `python tools/verify_ffmpeg_source.py --source <bundle>`。只更改状态或提供其他版本的源码不能代替核验。
