export const senderScriptPath = '/douyin-send.user.js';

export const settingGroups = [
  { id: 'playback', label: '播放与手势', icon: 'play', description: '调整本机播放习惯、图集手势和视频转码加速。' },
  { id: 'download', label: '下载设置', icon: 'download', description: '设置下载账号、画质和下载节奏。' },
  { id: 'subscriptions', label: '订阅与更新', aliases: '追更与订阅', icon: 'bell', description: '查看每位博主多久检查一次新作品。' },
  { id: 'comments', label: '评论与账号', icon: 'chat', description: '选择怎样抓取评论，管理账号和暂停状态。' },
  { id: 'security', label: '安全与浏览器助手', aliases: '安全与 Sender 令牌', icon: 'link', description: '管理本站登录，以及浏览器助手的安装和连接。' },
  { id: 'storage', label: '存储与诊断', icon: 'drive', description: '管理下载目录，查看剩余空间，扫描旧库或导出诊断。' },
  { id: 'appearance', label: '外观与快捷键', icon: 'key', description: '调整本机的界面样式和播放快捷键。' },
  { id: 'about', label: '版本说明 / 关于', aliases: '关于 版本说明 关于本站', icon: 'clock', description: '查看本站与浏览器助手版本、快速用法和更新记录。' },
] as const;
export type Group = typeof settingGroups[number]['id'];
export type Setting = {
  key: string; label: string; description: string; group: Group; aliases?: string;
  scope: 'device' | 'server' | 'read'; default?: string | number | boolean;
};
export const settingRows: Setting[] = [
  { key: 'default_muted', label: '默认静音', description: '打开视频时默认静音。', aliases: '新播放器', group: 'playback', scope: 'device', default: true },
  { key: 'volume', label: '默认音量', description: '视频有声音时，默认用这个音量。', aliases: '默认播放音量 声音 解除静音', group: 'playback', scope: 'device', default: 100 },
  { key: 'auto_next', label: '自动播下一条', description: '当前视频播完后，自动播放已加载的下一条。', aliases: '播完自动连播 下一条 autoplay', group: 'playback', scope: 'device', default: false },
  { key: 'fullscreen', label: '默认全屏方式', description: '可只铺满网页，或优先使用系统全屏。不支持系统全屏时仍会铺满网页。', aliases: '默认全屏偏好 站内沉浸 浏览器全屏', group: 'playback', scope: 'device', default: 'system' },
  { key: 'speed', label: '默认播放速度', description: '新视频默认按这个速度播放。', aliases: '播放 倍速 倍率', group: 'playback', scope: 'device', default: '1' },
  { key: 'loop', label: '循环播放当前视频', description: '播完会从头再播，不会自动切到下一条。', aliases: '单片循环 播完切换', group: 'playback', scope: 'device', default: false },
  { key: 'gallery_swipe', label: '左右滑动翻图', description: '看图集时，左右滑动切换图片。', aliases: '图集滑动翻页', group: 'playback', scope: 'device', default: true },
  { key: 'transcode', label: '视频转码与硬件加速', description: '查看可同时转码的路数，选择新开始的转码是否使用硬件加速。', aliases: '转码并发与硬件加速 兼容转码 硬解 软件 VAAPI QSV', group: 'playback', scope: 'server' },
  { key: 'cookie_sync', label: 'Cookie 同步', description: '从装有浏览器助手的抖音页面同步登录状态。点本组标题右侧的按钮开始。', aliases: 'Sender 浏览器登录 下载账号 插件同步 交接', group: 'download', scope: 'server' },
  { key: 'cookie', label: '下载 Cookie', description: '已保存的 Cookie 不会显示。留空保留，要删除请点「清除 Cookie」。', aliases: '下载账号 登录配置 回显 清除', group: 'download', scope: 'server' },
  { key: 'quality_policy', label: '下载画质', description: '让系统自动选画质，或每次下载前自己确认。', aliases: 'confirm upstream 画质确认 自动优选 画质策略', group: 'download', scope: 'server' },
  { key: 'download_concurrency', label: '同时下载的文件数', description: '一次最多下载几个文件，可选 1 到 4。', aliases: '下载并发 下载文件并发 文件 并行 线程', group: 'download', scope: 'server' },
  { key: 'request_delay_seconds', label: '请求间隔', description: '两次请求抖音之间平均等多久，可设为 1.5 到 33.3 秒。', aliases: '请求平均间隔 等待 限流 节奏', group: 'download', scope: 'server' },
  { key: 'download_rules', label: '下载排队规则', description: '查看大任务何时放慢或延后、失败后何时重试。这些规则由系统自动执行。', aliases: '下载队列策略 降并发 补跑 自动去重 重试 延期', group: 'download', scope: 'read' },
  { key: 'author_frequency', label: '博主更新频率', description: '查看每位博主检查新作品的频率和时间。要修改频率或手动补齐，请到订阅页。', aliases: '逐博主追更周期 全局调度 调度 仅一次 星期 星标', group: 'subscriptions', scope: 'server' },
  { key: 'comment_channel', label: '评论抓取方式', description: '选择用浏览器助手或软件自带功能抓评论。更改方式不会启用大号。', aliases: '评论采集通道 站点通道 浏览器助手 后台 补评 下载评论', group: 'comments', scope: 'server' },
  { key: 'comment_accounts', label: '评论账号与暂停', description: '绑定小号、查看大小号状态，或手动暂停、解除暂停。', aliases: '评论账号与风控暂停 大小号 Cookie 风控 解停 验证 绑定', group: 'comments', scope: 'server' },
  { key: 'comment_images', label: '显示评论图片', description: '在评论面板里显示已保存的图片。', aliases: '评论抽屉 图片附件', group: 'comments', scope: 'device', default: true },
  { key: 'admin_key', label: '更换管理员密钥', description: '按要求输入两次新密钥。更换后，其他设备需重新登录。', aliases: '主密钥 安全 密码 授权 auth 强度校验 二次输入', group: 'security', scope: 'server' },
  { key: 'sender_tokens', label: '浏览器助手令牌', description: '用令牌把浏览器助手连到本站。新令牌只在创建或更换时显示一次。', aliases: 'Sender 独立令牌 凭据 签发 轮换 撤销 明文 插件 下载 工具 scoped-tokens 前缀 复制', group: 'security', scope: 'server' },
  { key: 'sender_install', label: '安装或更新浏览器助手', description: '先在浏览器装好脚本管理器，再打开本站的助手脚本。', aliases: '安装或更新 Sender ScriptCat 浏览器助手 插件连接', group: 'security', scope: 'read' },
  { key: 'logout', label: '退出登录', description: '退出当前浏览器的本站账号。', aliases: '退出本站 管理员会话', group: 'security', scope: 'device' },
  { key: 'download_dir', label: '下载目录', description: '新文件保存到媒体总目录下的指定位置。更改后，已有文件留在原处。', aliases: '媒体根目录 路径 媒体库 挂载', group: 'storage', scope: 'server' },
  { key: 'disk', label: '磁盘空间保护', description: '查看剩余空间，以及空间不足时暂停、空间够用后恢复下载的门槛。', aliases: '磁盘低水位 磁盘水位 恢复水位 低盘保护 低盘 磁盘空间 阈值', group: 'storage', scope: 'read' },
  { key: 'legacy', label: '旧库扫描', description: '查看、开始或停止扫描。扫描只读取旧库，不移动或修改文件。', aliases: '旧库索引 只读扫描 旧卷 遗留媒体', group: 'storage', scope: 'server' },
  { key: 'diagnostics', label: '导出诊断信息', description: '下载运行信息文件，不含密码、密钥或 Cookie。', aliases: '下载脱敏诊断 运行状态 版本 JSON 日志 diagnostics', group: 'storage', scope: 'read' },
  { key: 'theme', label: '界面主题', description: '这台设备可用深色、浅色，或跟随系统设置。', aliases: '夜间 色彩 深浅', group: 'appearance', scope: 'device', default: 'dark' },
  { key: 'dense', label: '紧凑排列作品', description: '缩小作品卡片之间的空隙。', aliases: '紧凑作品网格 留白 密度 布局', group: 'appearance', scope: 'device', default: false },
  { key: 'motion', label: '减少动画', description: '减少界面动画，不影响视频播放。', aliases: '减少动效 播放进度', group: 'appearance', scope: 'device', default: false },
  { key: 'hotkeys', label: '播放快捷键', description: '在播放器里用键盘操作，输入文字时不会触发。', aliases: '启用播放快捷键 空格 Ctrl+K 键盘 播放快捷键 Esc 表单', group: 'appearance', scope: 'device', default: true },
  { key: 'shortcuts', label: '查看快捷键', description: '查看搜索、播放、切换作品、翻图和返回的按键。', aliases: '快捷键速查 换片 Ctrl+K Meta+K Esc 上下方向键', group: 'appearance', scope: 'read' },
  { key: 'reset_device', label: '恢复默认外观与快捷键', description: '同时重置这台设备的界面外观和播放快捷键，不影响服务器配置或下载记录。', aliases: '恢复设备显示偏好 恢复外观默认值 重置 历史', group: 'appearance', scope: 'device' },
  { key: 'about_versions', label: '当前版本', description: 'Sender 显示本站提供的脚本版本，不是当前浏览器已安装的版本。', aliases: '版本号 网站版本 助手版本', group: 'about', scope: 'read' },
  { key: 'about_help', label: '快速使用', description: '从播放、下载和订阅开始。', aliases: '使用指引 帮助 入门', group: 'about', scope: 'read' },
  { key: 'about_changes', label: '更新说明', description: '近期改动摘要。', aliases: '更新日志 发布说明 变更记录', group: 'about', scope: 'read' },
];
export function findSettings(query: string) {
  const terms = query.toLowerCase().trim().split(/\s+/).filter(Boolean);
  return settingRows.filter(row => {
    const group = settingGroups.find(g => g.id === row.group);
    const text = [row.key, row.label, row.description, row.aliases, group?.label, group && 'aliases' in group ? group.aliases : ''].join(' ').toLowerCase();
    return terms.every(term => text.includes(term));
  });
}
export type DownloadDraft = { cookie?: string; quality_policy?: 'confirm' | 'upstream'; download_concurrency?: number; request_delay_seconds?: number };
export interface DownloadState extends Required<Omit<DownloadDraft, 'cookie'>> {
  cookie_configured: boolean; cookie_effective: boolean; cookie_account_status?: string; cookie_account_loading?: boolean;
  cookie_account?: { nickname?: string; unique_id?: string } | null;
  download_dir: string; media_root: string;
}
export function downloadPatch(draft: DownloadDraft): DownloadDraft {
  const { cookie, quality_policy, download_concurrency, request_delay_seconds } = draft;
  if (quality_policy !== undefined && !['confirm', 'upstream'].includes(quality_policy)) throw new Error('请选择有效画质策略。');
  if (download_concurrency !== undefined && (!Number.isInteger(download_concurrency) || download_concurrency < 1 || download_concurrency > 4)) {
    throw new Error('下载并发必须为 1–4。');
  }
  if (request_delay_seconds !== undefined && (!Number.isFinite(request_delay_seconds) || request_delay_seconds < 1.5 || request_delay_seconds > 33.3)) {
    throw new Error('请求间隔必须为 1.5–33.3 秒。');
  }
  return {
    ...(cookie?.trim() ? { cookie: cookie.trim() } : {}), ...(quality_policy !== undefined ? { quality_policy } : {}),
    ...(download_concurrency !== undefined ? { download_concurrency } : {}), ...(request_delay_seconds !== undefined ? { request_delay_seconds } : {}),
  };
}
export function readIssue(reply: { token?: unknown } | object) {
  if (!('token' in reply) || typeof reply.token !== 'string' || !reply.token.trim()) throw new Error('签发响应未包含可用令牌。');
  return reply.token;
}
