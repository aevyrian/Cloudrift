import { useEffect, useState } from 'react';
import { routeHref, section } from '../contracts.ts';
import { senderScriptPath } from './model.ts';

const metadataBytes = 2048;
const unavailable = '暂无法读取';

function versionLabel(value: string) {
  return value.length <= 128 && /^\d+\.\d+\.\d+(?:\.[0-9]+)?(?:-[a-z0-9-]+(?:\.[a-z0-9-]+)*)?(?:\+[a-z0-9-]+(?:\.[a-z0-9-]+)*)?$/i.test(value)
    ? value : undefined;
}

async function readSenderVersion(signal: AbortSignal) {
  const response = await fetch(senderScriptPath, {
    signal, credentials: 'omit', redirect: 'error', headers: { Range: `bytes=0-${metadataBytes - 1}` },
  });
  if (!response.ok || !response.body) return;
  const reader = response.body.getReader();
  const prefix = new Uint8Array(metadataBytes);
  let offset = 0;
  try {
    // Some proxies ignore Range. Never consume more than the metadata prefix.
    while (offset < metadataBytes) {
      const { value, done } = await reader.read();
      if (done) break;
      const chunk = value.subarray(0, metadataBytes - offset);
      prefix.set(chunk, offset);
      offset += chunk.length;
    }
  } finally {
    void reader.cancel().catch(() => {});
  }
  const source = new TextDecoder().decode(prefix.subarray(0, offset));
  const metadata = /^\/\/[ \t]+==UserScript==[ \t]*\r?\n([\s\S]*?)\r?\n\/\/[ \t]+==\/UserScript==[ \t]*(?:\r?\n|$)/.exec(source)?.[1];
  const version = metadata?.match(/^\/\/[ \t]+@version[ \t]+(\S+)[ \t]*\r?$/m)?.[1];
  return version ? versionLabel(version) : undefined;
}

export function AboutVersions({ siteVersion }: { siteVersion: string }) {
  const [sender, setSender] = useState<string | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    void readSenderVersion(controller.signal).catch(() => undefined).then(version => {
      if (!controller.signal.aborted) setSender(version ?? unavailable);
    });
    return () => controller.abort();
  }, []);
  return <dl className="pc-clean-list pc-stack pc-tight pc-about-versions">
    <div><dt className="muted">网站版本</dt><dd>{versionLabel(siteVersion) ?? unavailable}</dd></div>
    <div><dt className="muted">Sender 版本（本站提供）</dt><dd aria-live="polite">{sender ?? '读取中…'}</dd></div>
  </dl>;
}

export function AboutHelp() {
  return <div className="pc-stack">
    <ul className="pc-clean-list pc-stack pc-tight" role="list">
      <li>播放：在「视频库」查找已入库的作品，或在「刷视频」连续浏览。</li>
      <li>下载：从「下载」进入下载队列，提交作品链接、查看进度和结果。</li>
      <li>订阅：在「订阅」管理博主和检查频率，也可手动检查更新。</li>
    </ul>
    <a className="btn pc-fit pc-about-link" href={routeHref(section('settings', { group: 'security', item: 'sender_install' }))}>安装或更新浏览器助手</a>
  </div>;
}

export function AboutChanges() {
  return <ul className="pc-clean-list pc-stack pc-about-changes" role="list">
    <li><strong>CR-5</strong><span>网页预览。手机原生吸附切条、五栏导航和三列封面墙，桌面宽剧场配可折叠详情，下载按状态分段。Sender 与发布版本未变。</span></li>
    <li><strong>CR-4</strong><span>统一视频库、订阅、任务和设置的浅色与深色外观。窄屏保留主导航，设置按类别分组，原有播放与管理入口不变。</span></li>
    <li><strong>CR-3</strong><span>订阅新作品保持卡片比例，已入库视频可尝试使用本地预览补封面。新旧列表不能衔接时保留已翻页的内容，并提示刷新。设置增加版本说明、快速用法和原有助手更新入口的指引。</span></li>
    <li><strong>CR-2</strong><span>提交下载、检查博主更新或重试后，可从回执打开对应任务。暂停时不提示会自动补跑。</span></li>
    <li><strong>CR-1</strong><span>追更下载补跑沿用原任务批次，只补待处理作品，保留已下载文件。</span></li>
  </ul>;
}
