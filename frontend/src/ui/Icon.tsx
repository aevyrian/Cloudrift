const paths = {
  play: 'm8 5 12 7-12 7z', grid: 'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z',
  clock: 'M12 7v5l3 2 M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0Z',
  heart: 'M20.8 4.6a5.5 5.5 0 0 0-7.8 0l-1 1-1-1a5.5 5.5 0 0 0-7.8 7.8l1 1L12 21l7.8-7.6 1-1a5.5 5.5 0 0 0 0-7.8Z',
  people: 'M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2 M13 7a4 4 0 1 1-8 0 4 4 0 0 1 8 0Z M17 3a4 4 0 0 1 0 8m5 10v-2a4 4 0 0 0-3-4',
  search: 'M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0Zm-2 5 5 5',
  queue: 'M4 5h16v14H4z M8 9h8m-8 3h8m-8 3h5',
  gear: 'M10 2h4l.7 3 2 .9 2.7-1.5 2 3.5-2.1 2.1v2.4l2.1 2.1-2 3.5L17 16.6l-2.3.9L14 21h-4l-.7-3.5-2.3-.9-2.4 1.4-2-3.5L4.7 12v-2L2.6 7.9l2-3.5 2.7 1.5 2-.9z M15 11.5a3 3 0 1 1-6 0 3 3 0 0 1 6 0Z',
  back: 'M19 12H5m6-6-6 6 6 6', close: 'M6 6l12 12M18 6 6 18', right: 'm9 5 7 7-7 7',
  pause: 'M9 5v14m6-14v14', sound: 'M3 9h4l5-4v14l-5-4H3z M16 9a4 4 0 0 1 0 6m2-8a7 7 0 0 1 0 10',
  mute: 'M3 9h4l5-4v14l-5-4H3z M16 10l5 5m0-5-5 5', expand: 'M9 4H4v5m11-5h5v5M4 15v5h5m11-5v5h-5',
  source: 'M14 4h6v6m0-6-8 8m6 1v7H4V6h7', up: 'm5 15 7-7 7 7', down: 'm5 9 7 7 7-7',
  more: 'M5 12h.01M12 12h.01M19 12h.01', download: 'M12 3v12m-5-5 5 5 5-5M4 17v4h16v-4',
  chat: 'M4 4h16v12h-9l-5 4v-4H4z M8 9h8m-8 3h5', alert: 'M12 3 2 21h20Zm0 6v4m0 4h.01',
};
export type IconName = keyof typeof paths;

export function Icon({ name }: { readonly name: IconName }) {
  return <svg className="icon" aria-hidden="true" focusable="false" viewBox="0 0 24 24"><path d={paths[name]} /></svg>;
}

export function BrandMark() {
  return <svg className="brandmark" aria-hidden="true" focusable="false" viewBox="0 0 32 32">
    <rect width="32" height="32" rx="8" fill="var(--accent)" />
    <path d="M13 8v16l12-8z" fill="var(--accent-text)" /><path d="M8 10v12" stroke="var(--accent-text)" strokeWidth="2" strokeLinecap="round" />
  </svg>;
}

