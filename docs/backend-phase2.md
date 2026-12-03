# 后端第 2 期接入

所有新接口沿用管理员 Bearer 鉴权。旧 `/api/status` 和 `/api/library` 的字段和统计含义不变。

- `GET /api/auth/session` 回 `version`、`setup_required`、`capabilities`。已有密钥时可直接验证并加载作品，设置页仍单独读取旧状态统计。成功和 401 均为 `Cache-Control: no-store`。
- `GET /api/library/v2` 接受 `q`、`author_key`、`favorite`、`work_id`、`mode=latest|random|search`、`view=feed|gallery`、`cursor` 和 `limit`（默认 30，最多 100）。默认 `latest` 按本地写入行号倒序。随机推荐用首屏确定的行号上界与种子，可传 `seed` 复现旧推荐顺序。纯收藏按收藏时间及本地编号倒序。有筛选时优先按筛选查询。
- `work_id` 或 `q` 中的标准抖音 HTTPS 作品链接走主键直达，直接记录优先，歧义返回 422。不解析短链，不访问抖音。普通 `q` 保留描述、作者、精确编号、别名四路并集，以及 SQLite `LIKE` 的通配符和大小写规则。作者身份使用 `uid:…` / `sec_uid:…`；`author` 仅供旧界面的名称／旧编号筛选兼容，不等同身份匹配。
- 响应为 `{items,next_cursor,page_state}`，不提供总数。用原筛选和 `next_cursor` 继续，`limit` 可以调整。`more` 已看到下一条，`scan_pending` 表示扫描预算已到且可能有后续，即使本页为空也要继续。每次最多复核 2,048 条候选。`index_pending` 表示作者索引未就绪且全库身份关系无法在扫描预算内核对，可退避后使用返回的游标重试，`index_reason` 给出原因。只有 `end` 表示到尾。
- 不解析或修改游标，不跨筛选、视图、顺序、种子或库代次复用。签名、版本或上下文不符返回 `422 cursor_mismatch`，须从新查询开始。游标保留首屏上界，不保证跨请求固定快照，删除、重用行号或修改收藏与筛选字段仍会影响后续结果。
- `view=gallery` 只返回 `id`、`platform_work_id`、`title`、`author_name`、`author_key`、`type`、`duration_s`、`image_count`、`cover`、`favorite`。时长和封面只读已存元数据，图片数来自清单，均不探测文件。无法唯一确认原作编号的旧库项返回 `null`。进入播放器再调用 `GET /api/works/{work_id}` 获取和作品流相同的文件名及媒体接口，找不到回 404。
- `POST /api/works/availability` 接受 `{"ids":["7431234567890123400"]}`，每批最多 100 个 19 位字符串，结果保留顺序和重复项。兼容 `saved`、`needs_verification`、`not_downloaded` 三种状态。只读核验主／旧库和媒体，不发起下载或全盘扫描。

启动只安装主库变更钩子并启动后台线程，旧库用索引探测是否已有记录。旁库分别记录已消费变更序号与数据快照水位。只有回填完成、两者均与当前主库读快照一致，才使用旁库召回。文本仍由主库 `LIKE` 确认，旁库未就绪、短词或高密度候选转为有界主库扫描。作者索引未就绪时，只在预算内能核验全库的 UID/sec_uid 关系才回退，避免把同名或身份冲突的作品混入。在 `.env` 中设置 `APP_CATALOG_*`（模板见 `.env.example`），Compose 会传给应用。`APP_CATALOG_FTS=0` 只禁用 FTS，作者身份索引仍可用。旁库 `search_index.sqlite3` 可在停服后重建，主库、媒体和配置原样保留。合成数据可用 `python tools/benchmark_backend_phase2.py --rows 50000` 验证，无需连接 NAS。
