# Cloudrift 运维与三端同步

## 目录树

- app：服务端、旧版兼容静态入口。
- frontend：React/Vite 源码、锁文件及前端测试。
- userscripts：唯一 Sender 源文件。
- vendor 和 licenses：第三方依赖、许可和补丁。
- tests、tools、docs、.github/workflows：回归、打包、操作文档和 CI。

数据库、媒体、实际环境变量、发布凭据、本机及 NAS 备份不参与 Git 同步。实际连接参数保存在受限的仓外配置。

## 更新

1. 在干净分支更新源码，验证 Python、Node 和前端构建后的测试。向本仓库提交 PR，由维护者合并。
2. 固定合并 SHA。运行 python tools/package_image.py --ref SHA --source-only 及 --docker-context NEW_DIR，由后者的 Dockerfile 构建。禁止使用旧 crane 拼层发布。
3. 记录源码 SHA、站点与 Sender 版本、产物大小和 SHA-256、源码包及 context 清单、镜像 ID、发布类型。CI 不连接家庭 NAS。
4. 使用受控渠道发布。Sender 热更新前备份运行文件、真实构建副本及重建镜像标签，记录旧哈希、所有权和权限。原子替换并同步重建镜像；站点级更新先完成新镜像隔离验收。
5. 以同一产物 SHA-256 核对 HTTP 下载接口、运行容器脚本、宿主机构建副本和 Compose 实际选用的重建镜像，另检查站点健康、版本和首页前端资源。ScriptCat 启用版本及真实页面显示单独验收。

回滚仅恢复本次修改的程序文件和镜像标签，再复核旧哈希和健康。不要回滚数据或媒体卷。GitHub 如需回退则单独提交 revert PR，不直接强推或在飞牛反向覆盖源码树。
