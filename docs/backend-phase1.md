# Cloudrift 后端第 1 期接入说明

基线为 1.4.13（4f1c6a19f70e400783a06fd3fccaca0ca47beea4）。只改后端，未切换网站或 Sender。

## 下载任务

- 旧 GET /api/tasks 仍返回列表，summary=true 保留前五条预览和全部 preview_nicknames（含原顺序和重复值）。GET /api/tasks/{id} 仍返回完整对外预览。冷却期间，旧列表和详情为 queued 项保留「队列休息中，预计 HH:MM:SS 按顺序继续」提示。/api/tasks/v2 和 /api/tasks/v2/{id} 的 message 始终保留库内原文。
- 旧版和新版查询均增量返回 display_bucket、task_reason、pause_source、queue_resume_at、allowed_actions 和 row_version。retry_at 与 deferred_size 沿用原字段。有效冷却期间 queue_resume_at 为 Unix 秒，无冷却时为 0。任务原因是机器码（如 retry_scheduled、queue_cooldown、large_deferred、global_pause），中文原始原因可从 v2 的 message 读取。
- GET /api/tasks/v2 支持 bucket=active|queued|scheduled|confirmation|paused|history、offset、limit（默认 50，最高 100）与 since_version。正常结果有 version、not_modified=false、items、bucket_counts、total、next_offset、queue_paused、queue_resume_at、download_busy。items 只附一条预览，描述至多 160 字，无全量 preview_nicknames。history 在 v2 分页可见全部，旧列表仍只保留最近 300 条完成记录。
- 轮询相同 bucket、offset、limit 时带上 version 作为 since_version。没有变化只回 {version, not_modified:true}。版本为不透明字符串，数据改动、队列门槛变化及补跑到期都会使版本失效。不同页应分别保存版本，翻页期间遇到任务写入应从首屏刷新，本期不保证跨请求固定快照。
- pause_source 有 global、manual、rate_limit、configuration、legacy 或 null。单项继续不解除总开关。全局继续只解开本版本明确标为 global 的项，不解手动、限流或来源不清的旧暂停项。旧版没有来源记录，无法可靠区分时保守留在暂停，仍可按单项继续。仅自动回收有新版写入保护的中断配置暂停。此前遗留的配置暂停无法可靠识别来源时转为可单项继续的旧暂停，不自动放行。429 冷却独立于单项状态持久化，并保留较晚的截止时间。SQLite 暂时繁忙或锁定时，队列先用内存拦截领取，再重试写入。正在执行或已到期可领的任务优先于后台评论，全局暂停、账号门槛及持久冷却仍有效。
- POST /api/tasks/batch 保留 {action,ids}，也支持 {action,filter:{status,kind?}}。必须二选一，筛选状态必填，最多 1000 项，匹配超限不执行。筛选后仍在各项写入时复核状态和种类。删除只允许明确 ID。批量删除可传 terminal_only:true，单项 DELETE 可带 ?terminal_only=true，均只删除写入时仍为终态的记录。结果保留 changed 和同义的 applied（已提交），stopped 只列出实际停止的下载，skipped 给出状态冲突或不适用项目，failed 给出单项故障及阶段。状态已提交但未完成停止时，failed 同时标明 committed 和 stop_status（timeout 或 failed），后续项目仍会处理。删除记录不会删除已保存媒体。
- 删除页面选中的终态任务时，单项 DELETE 带 ?expected_version=<row_version>，批量删除带 expected_versions 对象（任务 ID → 页面看到的 row_version）。传版本即走终态删除，不会先取消任务。批量中未填版本的 ID 只校验终态。终态和已传版本均由同一 DELETE 语句核对。已更新的任务不会删除，单项返回 HTTP 409，批量其余项照常处理，版本冲突均在 skipped 中标记 reason=version_mismatch。row_version 是从 0 起的任务内单调整数，写入状态时递增（包括原版 1.4.13 进程的写入），不是 v2 列表顶层的 since_version 轮询令牌。不传版本且不设 terminal_only 保留旧版先取消再删除的行为。

## 兼容播放

- 兼容副本在媒体 GET 检查期间发布时，按成品提供正常 Range 响应。已开始走渐进读取的请求在打开时重新查找成品，已打开的流保留读进度并读完发布时补齐的尾部数据。

## 评论和配置

- GET /api/works/{work_id}/comments/status 返回 {work_id,can_save,status}。status 与旧查询一致，不返回 items，也不会清理会话或写数据库。作品身份及授权规则不变。旧评论分页、下载、浏览器会话和 Sender 路径不变。
- 分页附件一次按本页评论 ID 批读。评论状态按持久派生计数读取。批次使用待办部分索引和完成计数，不随已处理前缀增长重复扫描。
- 未知博主先落队或保存，再尽力补齐匿名昵称。重复提交带页面昵称时可在去重事务内补齐空预览。同一作者的 /user/ 与 /share/user/ 链接共用身份，匿名回填合并执行，且不覆盖已有有效昵称，不复用登录 Cookie。主事件循环上的配置、账户读取、媒体和缓存文件检查进入既有有界线程池，配置请求取消后仍会完成停下载与按来源收尾。停止超时由后台等待下载退出后再收尾，期间不领取新任务。追更跳过仍有未结束任务的博主，只在确实入队后推进下次检查。

所有库变更是启动时幂等附加列、表、索引和触发器，不搬移原表或改媒体。旧程序写入仍由 SQLite 维护派生数据。回退只切换程序，不删派生结构或业务数据。启停时先停止原进程，再启动目标版本。64 万作品全文搜索和游标翻页留待下一期。

**紧急回退到原版 1.4.13 的操作边界**。原版「全部继续」的 SQL 会把所有 `paused` 行恢复为排队，包括手动暂停、配置暂停以及来源不明的行。数据库兼容触发器不会拦截此明确指令，也无法在再升级时补救已被主动放行的任务。需要保留暂停意图时，不要在原版点击「全部继续」，只对已逐项核对的任务操作。原版「单项继续」也会解除队列总暂停开关，操作前请同时核对队列中已有的排队项。

本地合成压测运行 `python tools/benchmark_backend_phase1.py`。脚本只在当前目录生成临时库，退出自动清理。
