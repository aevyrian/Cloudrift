import { useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import { ApiError } from '../core/api/client.ts';
import { ADMIN_KEY_RULES, validateNewKey } from '../core/session/session.ts';
import type { SessionController, SessionSnapshot } from '../core/session/session.ts';
import { useDeviceAppearance } from '../features/settings/preferences.ts';
import { BrandMark } from '../ui/Icon.tsx';
import { Skeleton } from '../ui/primitives.tsx';

export function AuthScreen({ snapshot, controller }: { readonly snapshot: SessionSnapshot; readonly controller: SessionController }) {
  useDeviceAppearance();
  const [error, setError] = useState<unknown>();
  const [busy, setBusy] = useState(false);
  const [showPassword, setShowPassword] = useState(false);
  const [now, setNow] = useState(Date.now);
  const problem = error ?? snapshot.error;
  const retryAt = problem instanceof ApiError ? problem.retryAt : undefined;
  const remaining = retryAt ? Math.max(0, Math.ceil((retryAt - now) / 1000)) : 0;

  useEffect(() => setShowPassword(false), [snapshot.phase]);
  useEffect(() => {
    if (!retryAt || remaining <= 0) return;
    const handle = setTimeout(() => setNow(Date.now()), Math.min(1000, Math.max(1, retryAt - Date.now())));
    return () => clearTimeout(handle);
  }, [retryAt, remaining, now]);

  const setup = snapshot.phase === 'setup';
  const passwordType = showPassword ? 'text' : 'password';
  const feedback = problem instanceof Error && <p className="auth-error" role="alert">{problem.message}{remaining > 0 ? ' 请在倒计时结束后重试。' : ''}</p>;
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || remaining) return;
    const form = event.currentTarget;
    const values = new FormData(form);
    const key = String(values.get('key') ?? '');
    try {
      setBusy(true);
      setError(undefined);
      if (setup) {
        const reason = validateNewKey(key, String(values.get('confirm') ?? ''));
        if (reason) throw new Error(reason);
        await controller.setup(key);
      } else {
        await controller.login(key);
      }
      form.reset();
    } catch (failure) {
      setNow(Date.now());
      setError(failure);
      if (setup && failure instanceof ApiError && failure.status === 409) {
        await controller.start();
      }
    } finally {
      setBusy(false);
    }
  }

  return <main className="auth">
    <div className="auth-backdrop" aria-hidden="true">
      {Array.from({ length: 36 }, (_, index) => <span className="auth-cover" key={index} />)}
    </div>
    <section className="auth-panel" aria-labelledby="auth-title">
      <header className="auth-header">
        <div className="brand auth-brand"><BrandMark />Cloudrift</div>
        <div className="auth-heading">
          <h1 id="auth-title">{setup ? '初始化管理员' : '登录视频库'}</h1>
          <p className="muted">{setup ? '设置管理员密钥，用于登录本地视频库。' : '使用管理员密钥登录本地视频库。'}</p>
        </div>
      </header>
      {snapshot.phase === 'checking' ? <div className="auth-loading" aria-busy="true">
        <p>正在检查站点连接…</p><Skeleton variant="row" />
      </div> : snapshot.phase === 'unavailable' ? <>
        {feedback}
        <button type="button" className="btn primary" disabled={remaining > 0} onClick={() => { setError(undefined); setNow(Date.now()); void controller.start(); }}>{remaining > 0 ? remaining + ' 秒后可再试' : '重新连接'}</button>
      </> : <form className="auth-form" key={snapshot.phase} onSubmit={submit} aria-busy={busy}>
          <div className="auth-key">
            <label>管理员密钥<input name="key" type={passwordType} autoComplete={setup ? 'new-password' : 'current-password'}
              autoCapitalize="none" autoCorrect="off" spellCheck={false}
              className="field" minLength={setup ? 6 : 1} maxLength={setup ? 20 : 4096} required
              aria-describedby={setup ? 'key-rules' : undefined} /></label>
            {setup && <p id="key-rules" className="muted small">{ADMIN_KEY_RULES}</p>}
          </div>
          {setup && <label>再输入一次密钥<input name="confirm" type={passwordType} autoComplete="new-password"
            autoCapitalize="none" autoCorrect="off" spellCheck={false} className="field" maxLength={20} required /></label>}
          <button className="row auth-password-toggle" type="button" role="switch" aria-checked={showPassword}
            onClick={() => setShowPassword(shown => !shown)}>
            <span>显示密码</span><span className="auth-password-switch" aria-hidden="true" />
          </button>
          {feedback}
          <button className="btn primary" type="submit" disabled={busy || remaining > 0}>
            {remaining > 0 ? remaining + ' 秒后可再试' : busy ? '正在验证…' : setup ? '初始化并登录' : '登录'}
          </button>
        </form>}
    </section>
  </main>;
}

