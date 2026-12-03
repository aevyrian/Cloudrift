import { useEffect, useState } from 'react';

export const deviceDefaults = {
  default_muted: true, volume: 100, auto_next: false, fullscreen: 'system', speed: '1',
  loop: false, gallery_swipe: true, comment_images: true, theme: 'dark', dense: false, motion: false, hotkeys: true,
} as const;
export type PreferenceKey = keyof typeof deviceDefaults;
export type Preferences = {
  -readonly [K in PreferenceKey]: K extends 'fullscreen' ? 'immersive' | 'system'
    : K extends 'theme' ? 'dark' | 'light' | 'system'
    : K extends 'speed' ? '0.75' | '1' | '1.25' | '1.5' | '2'
    : typeof deviceDefaults[K] extends boolean ? boolean : number;
};
const namespace = 'cloudrift.v2.device-preferences';
const changes = 'cloudrift:device-preferences';
let memory: Partial<Preferences> = {};
function allowed<K extends PreferenceKey>(key: K, value: unknown): value is Preferences[K] {
  if (key === 'fullscreen') return value === 'immersive' || value === 'system';
  if (key === 'theme') return value === 'dark' || value === 'light' || value === 'system';
  if (key === 'speed') return typeof value === 'string' && ['0.75', '1', '1.25', '1.5', '2'].includes(value);
  if (key === 'volume') return typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 100;
  return typeof value === 'boolean';
}
function getStore() {
  if (typeof window === 'undefined') return memory;
  try {
    const raw = JSON.parse(window.localStorage.getItem(namespace) || '{}');
    return raw && typeof raw === 'object' ? { ...raw, ...memory } as Partial<Preferences> : memory;
  } catch { return memory; }
}
export function getDevicePreferences(): Preferences {
  const raw = getStore();
  const result: Preferences = { ...deviceDefaults };
  for (const key of Object.keys(deviceDefaults) as PreferenceKey[]) {
    const value = raw[key];
    if (allowed(key, value)) Object.assign(result, { [key]: value });
  }
  return result;
}
export function updateDevicePreferences(values: Partial<Preferences>) {
  const next = { ...getDevicePreferences(), ...values };
  try { window.localStorage.setItem(namespace, JSON.stringify(next)); memory = {}; }
  catch { memory = next; }
  if (typeof window !== 'undefined') window.dispatchEvent(new Event(changes));
}
export function useDevicePreferences() {
  const [prefs, setPrefs] = useState(getDevicePreferences);
  useEffect(() => {
    const read = () => setPrefs(getDevicePreferences());
    const sync = (e: StorageEvent) => { if (e.key === namespace || e.key === null) read(); };
    window.addEventListener(changes, read); window.addEventListener('storage', sync);
    read();
    return () => { window.removeEventListener(changes, read); window.removeEventListener('storage', sync); };
  }, []);
  return prefs;
}
export function useDeviceAppearance() {
  const { theme, dense, motion } = useDevicePreferences();
  useEffect(() => {
    const root = document.documentElement;
    const system = window.matchMedia('(prefers-color-scheme: light)');
    const apply = () => {
      root.dataset.theme = theme === 'system' ? system.matches ? 'light' : 'dark' : theme;
      root.dataset.pcDense = String(dense); root.dataset.pcMotion = String(motion);
    };
    apply();
    system.addEventListener('change', apply);
    return () => system.removeEventListener('change', apply);
  }, [theme, dense, motion]);
}
